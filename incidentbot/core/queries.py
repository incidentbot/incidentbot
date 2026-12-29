"""Reading the record. Everything here returns only what the caller may see."""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, func, or_, select

from incidentbot.configuration.settings import settings
from incidentbot.core import access, extensions, policy, proposals
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor, Kind
from incidentbot.core.errors import Denied, Invalid, NotFound
from incidentbot.core.handlers import is_final
from incidentbot.models import database as db


def _reader(session: Session, actor: Actor) -> Level:
    """Check that the caller may read incidents at all, and return their level."""
    if actor.kind is Kind.SYSTEM:
        return Level.OWNER
    level = access.level_of(session, actor.user_id)
    if level < Level.MANAGER:
        raise Denied(
            "You do not have access to incidents. An owner can give it to you."
        )
    if actor.kind is Kind.CLIENT and policy.READ not in actor.scopes:
        raise Denied(f"This token does not have the {policy.READ} scope.")
    return level


def incident(session: Session, actor: Actor, incident_id: int) -> db.IncidentRecord:
    level = _reader(session, actor)
    row = session.get(db.IncidentRecord, incident_id)
    if row is None or not access.can_see(session, actor, row, level):
        raise NotFound("There is no such incident, or you do not have access to it.")
    return row


def incident_in(session: Session, channel_id: str | None) -> db.IncidentRecord | None:
    """The incident a channel belongs to. Does not check access."""
    if not channel_id:
        return None
    return session.exec(
        select(db.IncidentRecord).where(db.IncidentRecord.channel_id == channel_id)
    ).first()


@dataclass(frozen=True)
class Page:
    items: list
    next_cursor: str | None


def incidents(
    session: Session,
    actor: Actor,
    *,
    open: bool | None = None,
    search: str | None = None,
    severity: str | None = None,
    service_id: int | None = None,
    private: bool = True,
    limit: int = 20,
    cursor: str | None = None,
) -> Page:
    """Newest first. The cursor is the last incident ID already returned."""
    level = _reader(session, actor)
    i = db.IncidentRecord
    query = select(i).order_by(col(i.id).desc())
    final = [name for name in settings.statuses if is_final(name)]
    if open is not None:
        closed = col(i.status).in_(final)
        query = query.where(~closed if open else closed)
    if not private:
        query = query.where(~i.restricted, ~i.is_security_incident)
    if severity:
        query = query.where(i.severity == severity)
    if service_id:
        query = query.where(i.service_id == service_id)
    for word in (search or "").split():
        # icontains escapes % and _, so a search cannot act as a pattern.
        query = query.where(
            or_(
                *(
                    col(field).icontains(word, autoescape=True)
                    for field in (i.slug, i.description, i.components, i.impact)
                )
            )
        )

    found: list[db.IncidentRecord] = []
    last = _cursor(cursor)
    while len(found) <= limit:
        step = query.where(i.id < last) if last else query
        rows = session.exec(step.limit(limit + 1)).all()
        found += [r for r in rows if access.can_see(session, actor, r, level)]
        if len(rows) <= limit:
            break
        last = rows[-1].id
    more = len(found) > limit
    items = found[:limit]
    return Page(items, str(items[-1].id) if more else None)


def _cursor(value: str | None) -> int | None:
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise Invalid("The cursor is not one from an earlier answer.")
    return int(value)


def happened_at(entry: db.IncidentEvent) -> datetime:
    """When a timeline entry happened, in UTC."""
    if entry.timestamp:
        zone = ZoneInfo(settings.options.timezone)
        return entry.timestamp.replace(tzinfo=zone).astimezone(UTC)
    if entry.source == "pin" and entry.message_ts:
        # A pinned message belongs where it was sent, not where it was pinned.
        try:
            return datetime.fromtimestamp(float(entry.message_ts), UTC)
        except ValueError:
            pass
    return entry.created_at.replace(tzinfo=UTC)


def timeline(
    session: Session, actor: Actor, incident_id: int
) -> list[db.IncidentEvent]:
    incident(session, actor, incident_id)
    entries = session.exec(
        select(db.IncidentEvent).where(db.IncidentEvent.parent == incident_id)
    ).all()
    return sorted(entries, key=happened_at)


def participants(
    session: Session, actor: Actor, incident_id: int
) -> list[db.IncidentParticipant]:
    incident(session, actor, incident_id)
    return list(
        session.exec(
            select(db.IncidentParticipant)
            .where(db.IncidentParticipant.parent == incident_id)
            .order_by(db.IncidentParticipant.id)
        )
    )


def postmortem_url(session: Session, incident_id: int) -> str | None:
    return session.exec(
        select(db.PostmortemRecord.url).where(db.PostmortemRecord.parent == incident_id)
    ).first()


def reports(
    session: Session, actor: Actor, *, status: str | None = "new", limit: int = 50
) -> list[db.Report]:
    _reader(session, actor)
    query = select(db.Report).order_by(col(db.Report.id).desc()).limit(limit)
    if status:
        query = query.where(db.Report.status == status)
    return list(session.exec(query))


def report(session: Session, actor: Actor, report_id: int) -> db.Report:
    """Managers can read any report. Everyone else can read only their own."""
    row = session.get(db.Report, report_id)
    own = row is not None and row.reporter_id == actor.user_id
    if (
        own
        and (actor.kind is Kind.PERSON or policy.REPORT in actor.scopes)
        and access.level_of(session, actor.user_id) >= access.Level.REPORTER
    ):
        return row
    _reader(session, actor)
    if row is None:
        raise NotFound("There is no such report.")
    return row


def proposal(session: Session, actor: Actor, proposal_id: int) -> db.Proposal:
    _reader(session, actor)
    return proposals.load(session, actor, proposal_id)


def subjects(session: Session, proposal: db.Proposal) -> dict[str, str]:
    """What the IDs in a proposal stand for, so people can tell what they approve."""
    ids, found = proposal.payload, {}
    if service_id := ids.get("service_id"):
        row = session.get(db.ServiceProfile, service_id)
        found["service_id"] = row.name if row else "One that was deleted"
    if report_id := ids.get("report_id"):
        row = session.get(db.Report, report_id)
        if row:
            who = row.reporter_name or row.reporter_id
            found["report_id"] = f"#{row.id} from {who}: {row.description}"
    if entry_id := ids.get("entry_id"):
        row = session.get(db.IncidentEvent, uuid.UUID(entry_id))
        found["entry_id"] = (
            row.text or row.title or "An image" if row else "One that was removed"
        )
    if key := ids.get("key"):
        r = db.IncidentReminder
        row = session.exec(
            select(r).where(r.incident_id == proposal.incident_id, r.key == key)
        ).first()
        configured = {item.id: item.message for item in settings.reminders}
        found["key"] = (row and row.message) or configured.get(key, key)
    return found


def pending_proposals(
    session: Session, actor: Actor, *, incident_id: int | None = None, limit: int = 50
) -> list[db.Proposal]:
    level = _reader(session, actor)
    p = db.Proposal
    query = select(p).where(p.status == "pending").order_by(col(p.id).desc())
    if incident_id is not None:
        incident(session, actor, incident_id)
        query = query.where(p.incident_id == incident_id)
    visible = []
    for row in session.exec(query.limit(200)):
        if proposals.can_see(session, actor, row, level):
            visible.append(row)
    return visible[:limit]


def services(session: Session, actor: Actor) -> list[db.ServiceProfile]:
    _reader(session, actor)
    return list(
        session.exec(select(db.ServiceProfile).order_by(db.ServiceProfile.name))
    )


def service(session: Session, actor: Actor, service_id: int) -> db.ServiceProfile:
    _reader(session, actor)
    row = session.get(db.ServiceProfile, service_id)
    if row is None:
        raise NotFound("There is no such service.")
    return row


def on_call(session: Session, actor: Actor) -> list[extensions.OnCall]:
    """Asks the other service each time, so it can take a moment."""
    _reader(session, actor)
    return extensions.current().on_call()


def reminders(
    session: Session, actor: Actor, incident_id: int
) -> list[db.IncidentReminder]:
    incident(session, actor, incident_id)
    r = db.IncidentReminder
    return list(
        session.exec(
            select(r).where(r.incident_id == incident_id, r.active).order_by(r.next_at)
        )
    )


def tokens(session: Session, actor: Actor) -> list[db.ApiToken]:
    """A person's own tokens, or all of them for an owner."""
    if actor.kind is not Kind.PERSON:
        raise Denied("Only a person can list tokens, in chat.")
    level = _reader(session, actor)
    t = db.ApiToken
    query = select(t).where(t.revoked_at == None).order_by(col(t.created_at).desc())  # noqa: E711
    if level is not Level.OWNER:
        query = query.where(t.user_id == actor.user_id)
    return list(session.exec(query))


def grants(session: Session, actor: Actor) -> list[db.AccessGrant]:
    """Who was given access, for owners. Owners set by the deployer are not here."""
    if access.level_of(session, actor.user_id) is not Level.OWNER:
        raise Denied("Only an owner of Incident Bot can see that.")
    if actor.kind is not Kind.PERSON:
        raise Denied("Only a person can see that, in chat.")
    return list(session.exec(select(db.AccessGrant).order_by(db.AccessGrant.id)))


@dataclass(frozen=True)
class Metrics:
    open: int
    resolved: int
    by_severity: dict[str, int]
    mean_time_to_resolve: timedelta | None
    # Resolved before v3 recorded the time, so left out of the mean.
    resolved_without_time: int


def metrics(session: Session, actor: Actor, days: int | None = None) -> Metrics:
    level = _reader(session, actor)
    i = db.IncidentRecord
    query = select(i)
    if days:
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
        query = query.where(i.created_at >= since)
    rows = [r for r in session.exec(query) if access.can_see(session, actor, r, level)]
    done = [r for r in rows if is_final(r.status)]
    timed = [r.resolved_at - r.created_at for r in done if r.resolved_at]
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.severity] = counts.get(row.severity, 0) + 1
    return Metrics(
        open=len(rows) - len(done),
        resolved=len(done),
        by_severity=counts,
        mean_time_to_resolve=sum(timed, timedelta()) / len(timed) if timed else None,
        resolved_without_time=len(done) - len(timed),
    )


def digest_name(session: Session) -> str:
    from incidentbot.core import preferences

    return preferences.load(session).digest_channel or settings.digest_channel


def open_count(session: Session) -> int:
    i = db.IncidentRecord
    final = [name for name in settings.statuses if is_final(name)]
    return session.exec(
        select(func.count()).select_from(i).where(col(i.status).not_in(final))
    ).one()
