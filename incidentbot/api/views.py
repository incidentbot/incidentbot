"""What the API and MCP show of the record. Anything not named here stays inside."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlmodel import Session

from incidentbot.addons import registry
from incidentbot.addons.base import Action, Addon, Field
from incidentbot.chat import views
from incidentbot.core import access, extensions, queries
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Conflict, CoreError
from incidentbot.core.handlers import is_final
from incidentbot.models import database as db


def utc(moment: datetime | None) -> datetime | None:
    if moment is None or moment.tzinfo:
        return moment and moment.astimezone(UTC)
    return moment.replace(tzinfo=UTC)


class Who(BaseModel):
    user_id: str | None
    name: str | None
    # The client that acted for them, if one did.
    client: str | None = None


class Me(BaseModel):
    user_id: str
    name: str | None
    access: str  # none, reporter, manager or owner
    client: str
    scopes: list[str]

    @classmethod
    def of(cls, session: Session, actor: Actor) -> "Me":
        return cls(
            user_id=actor.user_id,
            name=actor.name,
            access=access.level_of(session, actor.user_id).name.lower(),
            client=actor.client,
            scopes=sorted(actor.scopes),
        )


class Workaround(BaseModel):
    status: str  # unknown, none or available
    text: str | None


class Contacts(BaseModel):
    logs: str | None = None
    release: str | None = None
    rollback: str | None = None


class Channel(BaseModel):
    id: str
    name: str | None
    link: str | None


class Incident(BaseModel):
    id: int
    slug: str | None
    description: str | None
    components: str | None
    impact: str | None
    status: str | None
    is_resolved: bool
    severity: str | None
    is_private: bool
    is_security_incident: bool
    service_id: int | None
    workaround: Workaround
    contacts: Contacts
    channel: Channel | None
    meeting_link: str | None
    created_by: Who
    created_at: datetime
    resolved_at: datetime | None
    # Goes up with every change.
    revision: int

    @classmethod
    def of(cls, row: db.IncidentRecord, **extra: Any):
        channel = row.channel_id and Channel(
            id=row.channel_id, name=row.channel_name, link=row.link
        )
        return cls(
            **row.model_dump(
                include={
                    "id",
                    "slug",
                    "description",
                    "components",
                    "impact",
                    "status",
                    "severity",
                    "service_id",
                    "meeting_link",
                    "revision",
                }
            ),
            is_resolved=is_final(row.status),
            is_private=bool(row.restricted or row.is_security_incident),
            is_security_incident=bool(row.is_security_incident),
            workaround=Workaround(status=row.workaround_status, text=row.workaround),
            contacts=Contacts(**(row.release_contacts or {})),
            channel=channel or None,
            created_by=Who(user_id=row.created_by, name=row.created_by_name),
            created_at=utc(row.created_at),
            resolved_at=utc(row.resolved_at),
            **extra,
        )


class IncidentPage(BaseModel):
    incidents: list[Incident]
    next_cursor: str | None


class Role(BaseModel):
    role: str
    user_id: str
    name: str
    is_lead: bool

    @classmethod
    def of(cls, row: db.IncidentParticipant) -> "Role":
        return cls(
            role=row.role, user_id=row.user_id, name=row.user_name, is_lead=row.is_lead
        )


class IncidentDetail(Incident):
    roles: list[Role]
    postmortem_url: str | None

    @classmethod
    def load(cls, session: Session, actor: Actor, incident_id: int) -> "IncidentDetail":
        row = queries.incident(session, actor, incident_id)
        people = queries.participants(session, actor, incident_id)
        return cls.of(
            row,
            roles=[Role.of(p) for p in people],
            postmortem_url=queries.postmortem_url(session, incident_id),
        )


class Entry(BaseModel):
    id: str
    kind: str  # event, note, finding, workaround or update
    text: str | None
    title: str | None
    certainty: str | None  # confirmed, suspected or ruled_out, for findings
    happened_at: datetime
    added_at: datetime
    added_by: str | None
    approved_by: str | None
    has_image: bool

    @classmethod
    def of(cls, row: db.IncidentEvent) -> "Entry":
        return cls(
            id=str(row.id),
            kind=row.kind,
            text=row.text,
            title=row.title,
            certainty=row.certainty,
            happened_at=queries.happened_at(row),
            added_at=utc(row.created_at),
            added_by=row.user,
            approved_by=row.approved_by,
            has_image=row.image is not None,
        )


class Reminder(BaseModel):
    key: str
    message: str | None  # none for a reminder that comes from the config
    minutes: int
    repeat: bool
    next_at: datetime

    @classmethod
    def of(cls, row: db.IncidentReminder) -> "Reminder":
        return cls(
            key=row.key,
            message=row.message,
            minutes=row.interval_minutes,
            repeat=not row.once,
            next_at=utc(row.next_at),
        )


class Choice(BaseModel):
    value: str  # what to send
    label: str


class ActionField(BaseModel):
    name: str
    label: str
    kind: str  # text, long, choice, choices (several) or yes (true or false)
    required: bool
    # Empty where the other service has to be asked. The form has them.
    choices: list[Choice]


class AddonAction(BaseModel):
    addon: str
    action: str
    summary: str
    params: list[ActionField]

    @classmethod
    def of(cls, addon: Addon, action: Action, form: list[Field]) -> "AddonAction":
        return cls(
            addon=addon.name,
            action=action.name,
            summary=action.summary,
            params=[
                ActionField(
                    name=f.name,
                    label=f.label,
                    kind=f.kind,
                    required=f.required and f.kind != "yes",
                    choices=[Choice(value=v, label=label) for v, label in f.choices],
                )
                for f in form
            ],
        )


def addon_actions(row: db.IncidentRecord) -> list[AddonAction]:
    return [
        AddonAction.of(addon, action, addon.fields(action))
        for addon, action in registry.current().offered(row)
    ]


def addon_form(
    session: Session, actor: Actor, incident_id: int, addon: str, action: str
) -> AddonAction:
    """One action with its choices filled in, which asks the other service."""
    row = queries.incident(session, actor, incident_id)
    found, wanted = registry.current().find(addon, action)
    if wanted.hidden or not wanted.offered(row):
        raise Conflict(f"{found.title} does not offer that for this incident now.")
    form = registry.current().form(addon, action, row, actor.user_id)
    return AddonAction.of(found, wanted, form)


class Report(BaseModel):
    id: int
    status: str  # new, opened or closed
    description: str
    impact: str | None
    service_id: int | None
    reported_by: Who
    reply: str | None
    incident_id: int | None
    created_at: datetime
    decided_at: datetime | None

    @classmethod
    def of(cls, session: Session, actor: Actor, row: db.Report) -> "Report":
        incident_id = row.incident_id
        if incident_id is not None:
            try:
                queries.incident(session, actor, incident_id)
            except CoreError:
                incident_id = None  # not even that there is one
        return cls(
            **row.model_dump(
                include={
                    "id",
                    "status",
                    "description",
                    "impact",
                    "service_id",
                    "reply",
                }
            ),
            reported_by=Who(
                user_id=row.reporter_id,
                name=row.reporter_name,
                client=row.reporter_client,
            ),
            incident_id=incident_id,
            created_at=utc(row.created_at),
            decided_at=utc(row.decided_at),
        )


class Proposal(BaseModel):
    id: int
    status: str  # pending, approved or discarded
    summary: str
    incident_id: int | None
    details: dict[str, Any]
    reason: str | None
    proposed_by: Who
    created_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    edited_by: str | None
    result: dict[str, Any] | None
    # The incident changed after this was written, so read it again.
    is_stale: bool

    @classmethod
    def of(cls, session: Session, actor: Actor, row: db.Proposal) -> "Proposal":
        stale = False
        if row.status == "pending" and row.incident_id is not None:
            incident = queries.incident(session, actor, row.incident_id)
            stale = incident.revision != row.revision
        return cls(
            id=row.id,
            status=row.status,
            summary=views.proposal_summary(row),
            incident_id=row.incident_id,
            details={k: v for k, v in row.payload.items() if k != "incident_id"},
            reason=row.reason,
            proposed_by=Who(
                user_id=row.proposed_by,
                name=row.proposed_by_name,
                client=row.proposed_by_client,
            ),
            created_at=utc(row.created_at),
            decided_by=row.decided_by_name,
            decided_at=utc(row.decided_at),
            edited_by=row.edited_by_name,
            result=row.result,
            is_stale=stale,
        )


class Service(BaseModel):
    id: int
    name: str
    contacts: str | None
    logs: str | None
    release: str | None
    rollback: str | None
    known_workarounds: str | None
    notes: str | None

    @classmethod
    def of(cls, row: db.ServiceProfile) -> "Service":
        return cls(**row.model_dump(include=set(cls.model_fields)))


class OnCall(BaseModel):
    team: str
    level: int  # 1 is paged first
    person: str

    @classmethod
    def of(cls, one: extensions.OnCall) -> "OnCall":
        return cls(team=one.team, level=one.level, person=one.person)


class Metrics(BaseModel):
    open: int
    resolved: int
    by_severity: dict[str, int]
    mean_seconds_to_resolve: float | None
    # Resolved before the time was recorded, so left out of the mean.
    resolved_without_time: int

    @classmethod
    def of(cls, found: queries.Metrics) -> "Metrics":
        mean = found.mean_time_to_resolve
        return cls(
            open=found.open,
            resolved=found.resolved,
            by_severity=found.by_severity,
            mean_seconds_to_resolve=mean.total_seconds() if mean is not None else None,
            resolved_without_time=found.resolved_without_time,
        )
