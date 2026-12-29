"""What each command does to the record. Permission checks happened before this."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlmodel import Session, col, select, update

from incidentbot.configuration.settings import settings
from incidentbot.core import (
    access,
    directory,
    extensions,
    policy,
    preferences,
    proposals,
    tokens,
)
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor, Kind
from incidentbot.core.clock import now
from incidentbot.core.errors import Conflict, Denied, Invalid, NotFound
from incidentbot.core.outbox import emit
from incidentbot.models import database as db

REPORTS_PER_HOUR = 10


@dataclass
class Context:
    session: Session
    actor: Actor
    incident: db.IncidentRecord | None = None
    # Set when a person approved this on the actor's behalf.
    approver: Actor | None = None

    def emit(self, name: str, payload: dict | None = None, to: str | None = None):
        emit(
            self.session,
            name,
            self.actor,
            payload,
            incident_id=self.incident.id if self.incident else None,
            to=to,
        )

    def touch(self) -> None:
        self.incident.revision += 1
        self.session.add(self.incident)

    def log(self, text: str | None, kind: str = "event", **fields) -> db.IncidentEvent:
        """Add to the incident's timeline, with who did it and who approved it."""
        entry = db.IncidentEvent(
            parent=self.incident.id,
            incident_slug=self.incident.slug,
            kind=kind,
            text=text,
            actor_kind=self.actor.kind.value,
            actor_id=self.actor.user_id,
            actor_client=self.actor.client,
            via=self.actor.via,
            approved_by=self.approver.name if self.approver else None,
            **{
                "source": "user" if kind != "event" else "system",
                "user": self.actor.label,
                "message_ts": str(datetime.now(UTC).timestamp()),
            }
            | fields,
        )
        self.session.add(entry)
        self.session.flush()
        return entry


HANDLERS: dict[type[c.Command], Callable[[Context, Any], dict[str, Any]]] = {
    c.ApproveProposal: proposals.approve,
    c.EditProposal: proposals.edit,
    c.DiscardProposal: proposals.discard,
}
_VALIDATORS: dict[type[c.Command], Callable[[Context, Any], None]] = {}


def handles(command: type[c.Command]):
    def register(handler):
        HANDLERS[command] = handler
        return handler

    return register


def validates(*commands: type[c.Command]):
    def register(check):
        for command in commands:
            _VALIDATORS[command] = check
        return check

    return register


def validate(ctx: Context, command: c.Command) -> None:
    """Catch mistakes when something is proposed, not only when it is approved."""
    if check := _VALIDATORS.get(type(command)):
        check(ctx, command)


def is_final(status: str | None) -> bool:
    definition = settings.statuses.get(status or "")
    return bool(definition and definition.final)


def title(name: str) -> str:
    return name.replace("_", " ").title()


# ── Opening ───────────────────────────────────────────────────────────────────


@validates(c.OpenIncident)
def _check_open(ctx: Context, command: c.OpenIncident) -> None:
    if command.severity and command.severity not in settings.severities:
        raise Invalid(_choices("severity", settings.severities))
    if command.workaround_status == "available" and not command.workaround:
        raise Invalid("Describe the workaround, so that people can use it.")
    if command.service_id:
        _service(ctx.session, command.service_id)
    if command.report_id:
        _open_report(ctx.session, command.report_id)


@handles(c.OpenIncident)
def open_incident(ctx: Context, command: c.OpenIncident) -> dict[str, Any]:
    _check_open(ctx, command)
    service = command.service_id and _service(ctx.session, command.service_id)
    contacts = {
        name: getattr(command, name) or (getattr(service, name) if service else None)
        for name in ("logs", "release", "rollback")
    }
    incident = db.IncidentRecord(
        additional_comms_channel=command.additional_comms_channel,
        components=command.components,
        created_by=ctx.actor.user_id,
        created_by_name=ctx.actor.name,
        description=command.description,
        impact=command.impact,
        is_security_incident=command.is_security_incident,
        restricted=command.restricted or command.is_security_incident,
        release_contacts={k: v for k, v in contacts.items() if v},
        roles_all=list(settings.roles),
        service_id=command.service_id,
        severity=command.severity or list(settings.severities)[-1],
        severities=list(settings.severities),
        status=_initial_status(),
        statuses=list(settings.statuses),
        workaround=command.workaround,
        workaround_status=command.workaround_status,
        revision=1,
    )
    ctx.session.add(incident)
    ctx.session.flush()
    incident.slug = f"{settings.options.channel_name_prefix}-{incident.id}"
    ctx.incident = incident

    ctx.log(f"The incident was reported by {ctx.actor.label}")
    if command.workaround:
        ctx.log(command.workaround, "workaround")

    if command.report_id:
        report = _open_report(ctx.session, command.report_id)
        report.status = "opened"
        report.incident_id = incident.id
        report.decided_by = (ctx.approver or ctx.actor).user_id
        report.decided_at = now()
        ctx.session.add(report)
        # In full, because the description is short.
        ctx.log(f"Opened from a report by {report.reporter_name}: {report.description}")
        # Not tied to the incident, so thanking someone never holds up its channel.
        emit(
            ctx.session,
            "report.opened",
            ctx.actor,
            {"report_id": report.id, "incident_id": incident.id},
        )

    _start_reminders(ctx)
    ctx.emit(
        "incident.opened",
        {"approved_by": ctx.approver.user_id if ctx.approver else None},
    )
    return {"incident_id": incident.id, "slug": incident.slug}


def _initial_status() -> str:
    names = list(settings.statuses)
    return next((n for n in names if settings.statuses[n].initial), names[0])


# ── Status, severity and details ──────────────────────────────────────────────


@validates(c.SetStatus)
def _check_status(ctx: Context, command: c.SetStatus) -> None:
    if command.status not in settings.statuses:
        raise Invalid(_choices("status", settings.statuses))


@handles(c.SetStatus)
def set_status(ctx: Context, command: c.SetStatus) -> dict[str, Any]:
    _check_status(ctx, command)
    incident, before = ctx.incident, ctx.incident.status
    if before == command.status:
        return {"changed": False, "status": before}

    incident.status = command.status
    final = is_final(command.status)
    if final and not is_final(before):
        # The database's clock, like created_at, so durations are exact.
        incident.resolved_at = func.current_timestamp()
        _stop_reminders(ctx)
    elif not final and is_final(before):
        incident.resolved_at = None
        _start_reminders(ctx)

    ctx.touch()
    ctx.log(f"The incident status was changed to {command.status}")
    ctx.emit(
        "incident.status_changed",
        {"from": before, "to": command.status, "final": final},
    )
    writer = final and extensions.current().postmortem_writer(for_incident=ctx.incident)
    if writer and not _postmortem(ctx):
        ctx.emit("postmortem.requested", to=writer)
    return {"changed": True, "status": command.status}


@validates(c.SetSeverity)
def _check_severity(ctx: Context, command: c.SetSeverity) -> None:
    if command.severity not in settings.severities:
        raise Invalid(_choices("severity", settings.severities))


@handles(c.SetSeverity)
def set_severity(ctx: Context, command: c.SetSeverity) -> dict[str, Any]:
    _check_severity(ctx, command)
    before = ctx.incident.severity
    if before == command.severity:
        return {"changed": False, "severity": before}
    ctx.incident.severity = command.severity
    ctx.touch()
    ctx.log(f"The incident severity was changed to {command.severity.upper()}")
    ctx.emit("incident.severity_changed", {"from": before, "to": command.severity})
    return {"changed": True, "severity": command.severity}


@validates(c.UpdateDetails)
def _check_details(ctx: Context, command: c.UpdateDetails) -> None:
    if not command.model_dump(exclude={"incident_id"}, exclude_none=True):
        raise Invalid("Say what to change.")
    if command.service_id:
        _service(ctx.session, command.service_id)


@handles(c.UpdateDetails)
def update_details(ctx: Context, command: c.UpdateDetails) -> dict[str, Any]:
    _check_details(ctx, command)
    wanted = command.model_dump(exclude={"incident_id"}, exclude_none=True)
    changed = [k for k, v in wanted.items() if (getattr(ctx.incident, k) or "") != v]
    if not changed:
        return {"changed": []}
    for name in changed:
        setattr(ctx.incident, name, wanted[name] or None)
    ctx.touch()
    for name in changed:
        if name == "service_id":
            ctx.log(
                f"The service was set to {_service(ctx.session, wanted[name]).name}"
            )
        else:
            ctx.log(f"The incident {name} was updated to {wanted[name] or 'nothing'}")
    ctx.emit("incident.details_changed", {"fields": changed})
    return {"changed": changed}


# ── Roles ─────────────────────────────────────────────────────────────────────


@validates(c.AssignRole)
def _check_role(ctx: Context, command: c.AssignRole) -> None:
    if command.role not in settings.roles:
        raise Invalid(_choices("role", settings.roles))
    if access.level_of(ctx.session, command.user_id) < Level.MANAGER:
        raise Invalid(
            "That person does not have access to incidents. An owner can give it to them."
        )


@handles(c.AssignRole)
def assign_role(ctx: Context, command: c.AssignRole) -> dict[str, Any]:
    _check_role(ctx, command)
    if _participant(ctx, command.role, command.user_id):
        return {"changed": False}
    person = directory.current().person(command.user_id)
    lead = bool(settings.roles[command.role].is_lead)
    ctx.session.add(
        db.IncidentParticipant(
            parent=ctx.incident.id,
            role=command.role,
            is_lead=lead,
            user_id=person.id,
            user_name=person.name,
        )
    )
    ctx.touch()
    ctx.log(f"{person.name} joined the incident as {title(command.role)}")
    ctx.emit(
        "incident.role_assigned",
        {"role": command.role, "user_id": person.id, "lead": lead},
    )
    return {"changed": True}


@handles(c.RemoveRole)
def remove_role(ctx: Context, command: c.RemoveRole) -> dict[str, Any]:
    participant = _participant(ctx, command.role, command.user_id)
    if participant is None:
        return {"changed": False}
    ctx.session.delete(participant)
    ctx.touch()
    ctx.log(f"{participant.user_name} left the incident as {title(command.role)}")
    ctx.emit(
        "incident.role_removed",
        {
            "role": command.role,
            "user_id": command.user_id,
            "lead": participant.is_lead,
        },
    )
    return {"changed": True}


def _participant(ctx: Context, role: str, user_id: str):
    return ctx.session.exec(
        select(db.IncidentParticipant).where(
            db.IncidentParticipant.parent == ctx.incident.id,
            db.IncidentParticipant.role == role,
            db.IncidentParticipant.user_id == user_id,
        )
    ).first()


# ── Workaround, contacts and updates ──────────────────────────────────────────


@validates(c.RecordWorkaround)
def _check_workaround(ctx: Context, command: c.RecordWorkaround) -> None:
    if command.status == "available" and not command.text:
        raise Invalid("Describe the workaround, so that people can use it.")


@handles(c.RecordWorkaround)
def record_workaround(ctx: Context, command: c.RecordWorkaround) -> dict[str, Any]:
    _check_workaround(ctx, command)
    ctx.incident.workaround_status = command.status
    ctx.incident.workaround = command.text
    ctx.touch()
    words = {
        "available": command.text,
        "none": "There is no workaround",
        "unknown": "It is not known whether there is a workaround",
    }
    ctx.log(words[command.status], "workaround")
    ctx.emit("incident.workaround_recorded", {"status": command.status})
    return {"status": command.status}


@validates(c.SetReleaseContacts)
def _check_contacts(ctx: Context, command: c.SetReleaseContacts) -> None:
    if (command.logs, command.release, command.rollback) == (None, None, None):
        raise Invalid("Name at least one person.")


@handles(c.SetReleaseContacts)
def set_release_contacts(ctx: Context, command: c.SetReleaseContacts) -> dict[str, Any]:
    _check_contacts(ctx, command)
    contacts = command.model_dump(exclude={"incident_id"}, exclude_none=True)
    known = (ctx.incident.release_contacts or {}) | contacts
    ctx.incident.release_contacts = {k: v for k, v in known.items() if v}
    ctx.touch()
    names = {"logs": "view logs", "release": "release", "rollback": "roll back"}
    for key, people in contacts.items():
        ctx.log(f"Can {names[key]}: {people or 'nobody named'}")
    ctx.emit("incident.contacts_changed")
    return {"release_contacts": dict(ctx.incident.release_contacts)}


@validates(c.PostUpdate)
def _check_update(ctx: Context, command: c.PostUpdate) -> None:
    if ctx.incident.restricted or ctx.incident.is_security_incident:
        raise Invalid(
            "This incident is private, so updates are not sent to the digest channel."
        )


@handles(c.PostUpdate)
def post_update(ctx: Context, command: c.PostUpdate) -> dict[str, Any]:
    _check_update(ctx, command)
    ctx.incident.last_update_sent = datetime.now(UTC).replace(tzinfo=None)
    ctx.touch()
    parts = [command.message]
    if command.confirmed:
        parts.append(f"Confirmed: {command.confirmed}")
    if command.suspected:
        parts.append(f"Suspected: {command.suspected}")
    entry = ctx.log("\n".join(parts), "update")
    ctx.emit(
        "incident.update_posted",
        command.model_dump(exclude={"incident_id"}, exclude_none=True)
        | {"approved_by": ctx.approver.user_id if ctx.approver else None},
    )
    return {"entry_id": str(entry.id)}


# ── Timeline ──────────────────────────────────────────────────────────────────


def _wall_clock(moment: datetime | None) -> datetime | None:
    """Timeline times are stored as local time in the configured timezone."""
    if moment is None or moment.tzinfo is None:
        return moment
    return moment.astimezone(ZoneInfo(settings.options.timezone)).replace(tzinfo=None)


@validates(c.AddTimelineEntry)
def _check_new_entry(ctx: Context, command: c.AddTimelineEntry) -> None:
    if command.certainty and command.kind != "finding":
        raise Invalid("Only findings can be confirmed, suspected or ruled out.")


@handles(c.AddTimelineEntry)
def add_timeline_entry(ctx: Context, command: c.AddTimelineEntry) -> dict[str, Any]:
    _check_new_entry(ctx, command)
    certainty = command.certainty
    if command.kind == "finding":
        # Nothing is a fact until someone says so.
        certainty = certainty or "suspected"
    entry = ctx.log(
        command.text,
        command.kind,
        certainty=certainty,
        source="user",
        timestamp=_wall_clock(command.occurred_at),
    )
    ctx.touch()
    if ctx.actor.kind is not Kind.SYSTEM:
        # What the bot itself did is already plain to see in the channel.
        ctx.emit("incident.timeline_added", {"entry_id": str(entry.id)})
    return {"entry_id": str(entry.id), "certainty": certainty}


@handles(c.CaptureMessage)
def capture_message(ctx: Context, command: c.CaptureMessage) -> dict[str, Any]:
    e = db.IncidentEvent
    seen = ctx.session.exec(
        select(e.id).where(
            e.parent == ctx.incident.id,
            e.source == "pin",
            e.message_ts == command.message_ts,
            e.title == command.title,
        )
    ).first()
    if seen:
        return {"created": False, "entry_id": str(seen)}
    entry = ctx.log(
        command.text,
        "note",
        source="pin",
        image=command.image,
        mimetype=command.mimetype,
        title=command.title,
        message_ts=command.message_ts,
        user=command.author or ctx.actor.label,
    )
    ctx.touch()
    return {"created": True, "entry_id": str(entry.id)}


@validates(c.SetCertainty)
def _check_certainty(ctx: Context, command: c.SetCertainty) -> None:
    if _entry(ctx, command.entry_id).kind != "finding":
        raise Invalid("Only findings can be confirmed, suspected or ruled out.")


@validates(c.RemoveTimelineEntry)
def _check_entry(ctx: Context, command: c.RemoveTimelineEntry) -> None:
    _entry(ctx, command.entry_id)


@handles(c.SetCertainty)
def set_certainty(ctx: Context, command: c.SetCertainty) -> dict[str, Any]:
    _check_certainty(ctx, command)
    entry = _entry(ctx, command.entry_id)
    if entry.certainty == command.certainty:
        return {"changed": False}
    entry.certainty = command.certainty
    ctx.session.add(entry)
    ctx.touch()
    ctx.log(f"Marked as {command.certainty.replace('_', ' ')}: {entry.text}")
    ctx.emit("incident.timeline_added", {"entry_id": str(entry.id)})
    return {"changed": True}


@handles(c.RemoveTimelineEntry)
def remove_timeline_entry(
    ctx: Context, command: c.RemoveTimelineEntry
) -> dict[str, Any]:
    entry = _entry(ctx, command.entry_id)
    ctx.session.delete(entry)
    ctx.touch()
    # Leaves a trace, so the record cannot be quietly rewritten.
    ctx.log(f"Removed a timeline entry added by {entry.user}")
    ctx.emit("incident.timeline_removed", {"entry_id": command.entry_id})
    return {"entry_id": command.entry_id}


def _entry(ctx: Context, entry_id: str) -> db.IncidentEvent:
    try:
        entry = ctx.session.get(db.IncidentEvent, uuid.UUID(entry_id))
    except ValueError:
        entry = None
    if entry is None or entry.parent != ctx.incident.id:
        raise NotFound("There is no such timeline entry on this incident.")
    return entry


# ── Postmortem ────────────────────────────────────────────────────────────────


def _postmortem(ctx: Context) -> db.PostmortemRecord | None:
    return ctx.session.exec(
        select(db.PostmortemRecord).where(db.PostmortemRecord.parent == ctx.incident.id)
    ).first()


@handles(c.CreatePostmortem)
def create_postmortem(ctx: Context, command: c.CreatePostmortem) -> dict[str, Any]:
    existing = _postmortem(ctx)
    if existing:
        return {"url": existing.url, "requested": False}
    # Without an add-on, the chat platform posts the document as a file.
    writer = extensions.current().postmortem_writer() or "chat"
    ctx.emit("postmortem.requested", to=writer)
    return {"url": None, "requested": True}


@handles(c.SyncPostmortem)
def sync_postmortem(ctx: Context, command: c.SyncPostmortem) -> dict[str, Any]:
    existing = _postmortem(ctx)
    if existing is None:
        raise Invalid("No postmortem exists yet. Create one first.")
    syncer = extensions.current().postmortem_syncer()
    if syncer is None:
        raise Invalid("Adding pinned messages later only works with Confluence.")
    ctx.emit("postmortem.sync_requested", {"url": existing.url}, to=syncer)
    return {"url": existing.url}


@handles(c.RecordPostmortem)
def record_postmortem(ctx: Context, command: c.RecordPostmortem) -> dict[str, Any]:
    existing = _postmortem(ctx)
    if existing:
        return {"url": existing.url}
    ctx.session.add(db.PostmortemRecord(parent=ctx.incident.id, url=command.url))
    ctx.touch()
    ctx.log("Postmortem generated")
    ctx.emit("postmortem.created", {"url": command.url, "provider": command.provider})
    return {"url": command.url}


# ── Reminders ─────────────────────────────────────────────────────────────────


def _start_reminders(ctx: Context) -> None:
    """Set up the reminders from the config."""
    for reminder in settings.reminders:
        if not reminder.enabled:
            continue
        row = _reminder(ctx, reminder.id) or db.IncidentReminder(
            incident_id=ctx.incident.id,
            key=reminder.id,
            interval_minutes=reminder.interval_minutes,
            next_at=now(),
        )
        row.active, row.once = True, reminder.once
        row.next_at = now() + timedelta(minutes=reminder.interval_minutes)
        ctx.session.add(row)


def adopt_open_incidents() -> None:
    """Give reminders to open incidents that have none, such as those from v2."""
    r, i = db.IncidentReminder, db.IncidentRecord
    with Session(db.engine) as session:
        for incident in session.exec(
            select(i).where(
                col(i.resolved_at).is_(None), col(i.id).not_in(select(r.incident_id))
            )
        ):
            if not is_final(incident.status):
                _start_reminders(Context(session, Actor.system("start"), incident))
        session.commit()


def _stop_reminders(ctx: Context) -> None:
    ctx.session.execute(
        update(db.IncidentReminder)
        .where(col(db.IncidentReminder.incident_id) == ctx.incident.id)
        .values(active=False)
    )


def _reminder(ctx: Context, key: str) -> db.IncidentReminder | None:
    return ctx.session.exec(
        select(db.IncidentReminder).where(
            db.IncidentReminder.incident_id == ctx.incident.id,
            db.IncidentReminder.key == key,
        )
    ).first()


@handles(c.SetReminder)
def set_reminder(ctx: Context, command: c.SetReminder) -> dict[str, Any]:
    if is_final(ctx.incident.status):
        raise Invalid("This incident is resolved, so it has no reminders.")
    key = f"custom-{uuid.uuid4().hex[:8]}"
    ctx.session.add(
        db.IncidentReminder(
            incident_id=ctx.incident.id,
            key=key,
            message=command.message,
            interval_minutes=command.minutes,
            once=not command.repeat,
            next_at=now() + timedelta(minutes=command.minutes),
            created_by=ctx.actor.user_id,
        )
    )
    return {"key": key, "minutes": command.minutes, "repeat": command.repeat}


@validates(c.SnoozeReminder, c.StopReminder)
def _check_reminder(ctx: Context, command) -> None:
    _need_reminder(ctx, command.key)


@handles(c.SnoozeReminder)
def snooze_reminder(ctx: Context, command: c.SnoozeReminder) -> dict[str, Any]:
    row = _need_reminder(ctx, command.key)
    row.active = True
    row.next_at = now() + timedelta(minutes=command.minutes)
    ctx.session.add(row)
    return {"key": row.key, "minutes": command.minutes}


@handles(c.StopReminder)
def stop_reminder(ctx: Context, command: c.StopReminder) -> dict[str, Any]:
    row = _need_reminder(ctx, command.key)
    row.active = False
    ctx.session.add(row)
    return {"key": row.key}


def _need_reminder(ctx: Context, key: str) -> db.IncidentReminder:
    if is_final(ctx.incident.status):
        raise Invalid("This incident is resolved, so it has no reminders.")
    row = _reminder(ctx, key)
    if row is None:
        raise NotFound("There is no such reminder on this incident.")
    return row


# ── Channel and add-ons ───────────────────────────────────────────────────────


@handles(c.ExportChannel)
def export_channel(ctx: Context, command: c.ExportChannel) -> dict[str, Any]:
    ctx.log(f"Incident channel text log was exported by {ctx.actor.label}")
    ctx.emit("channel.export_requested", to="chat")
    return {}


@handles(c.ArchiveChannel)
def archive_channel(ctx: Context, command: c.ArchiveChannel) -> dict[str, Any]:
    ctx.log("The incident channel was archived")
    ctx.emit("channel.archive_requested", to="chat")
    return {}


@validates(c.RunAddonAction)
def _check_action(ctx: Context, command: c.RunAddonAction) -> None:
    extensions.current().check_action(
        command.addon, command.action, command.params, _asker(ctx)
    )


@handles(c.RunAddonAction)
def run_addon_action(ctx: Context, command: c.RunAddonAction) -> dict[str, Any]:
    params, summary = extensions.current().check_action(
        command.addon, command.action, command.params, _asker(ctx)
    )
    ctx.emit(
        "addon.action_requested",
        {"action": command.action, "params": params, "asked_by": ctx.actor.label},
        to=command.addon,
    )
    return {"requested": summary}


def _asker(ctx: Context) -> str | None:
    """Whose permissions an add-on checks. For a proposal, the approver's."""
    return (ctx.approver or ctx.actor).user_id


# ── Reports ───────────────────────────────────────────────────────────────────


@handles(c.SubmitReport)
def submit_report(ctx: Context, command: c.SubmitReport) -> dict[str, Any]:
    r = db.Report
    recent = ctx.session.exec(
        select(func.count())
        .select_from(r)
        .where(
            r.reporter_id == ctx.actor.user_id,
            r.created_at > now() - timedelta(hours=1),
        )
    ).one()
    if recent >= REPORTS_PER_HOUR:
        raise Conflict("You have sent many reports in the last hour. Try again later.")
    if command.service_id:
        _service(ctx.session, command.service_id)
    report = db.Report(
        description=command.description,
        impact=command.impact,
        service_id=command.service_id,
        reporter_id=ctx.actor.user_id,
        reporter_name=ctx.actor.name,
        reporter_client=ctx.actor.client,
        status="new",
        via=ctx.actor.via,
        created_at=now(),
    )
    ctx.session.add(report)
    ctx.session.flush()
    ctx.emit("report.submitted", {"report_id": report.id})
    return {"report_id": report.id}


@validates(c.CloseReport)
def _check_close(ctx: Context, command: c.CloseReport) -> None:
    _open_report(ctx.session, command.report_id)


@handles(c.CloseReport)
def close_report(ctx: Context, command: c.CloseReport) -> dict[str, Any]:
    report = _open_report(ctx.session, command.report_id)
    report.status, report.reply = "closed", command.reply
    report.decided_by = (ctx.approver or ctx.actor).user_id
    report.decided_at = now()
    ctx.session.add(report)
    ctx.emit("report.closed", {"report_id": report.id})
    return {"report_id": report.id}


def _open_report(session: Session, report_id: int) -> db.Report:
    report = session.get(db.Report, report_id, with_for_update=True)
    if report is None:
        raise NotFound("There is no such report.")
    if report.status != "new":
        raise Conflict(f"This report was already {report.status}.")
    return report


# ── Owner settings ────────────────────────────────────────────────────────────


@handles(c.ClaimOwnership)
def claim_ownership(ctx: Context, command: c.ClaimOwnership) -> dict[str, Any]:
    if access.has_owner(ctx.session):
        raise Denied("Incident Bot already has an owner. Ask them for access.")
    # Asked now, never from a cache: this is what the whole setup rests on.
    person = directory.current().person(ctx.actor.user_id, fresh=True)
    if person is None or not person.is_workspace_owner:
        raise Denied(
            "Only an owner of this Slack workspace can set up Incident Bot. Whoever "
            "runs it can also name an owner with OWNER_USER_IDS."
        )
    _grant(ctx, "user", person.id, "owner")
    return {"owner": person.id}


@handles(c.GrantAccess)
def grant_access(ctx: Context, command: c.GrantAccess) -> dict[str, Any]:
    if command.subject_type == "group":
        if command.level == "owner":
            raise Invalid("Owners are named one by one, not as a group.")
    else:
        person = directory.current().person(command.subject_id)
        if person is None or person.is_bot or person.is_deactivated:
            raise Invalid("There is no such person in this workspace.")
        if person.is_external:
            raise Invalid("People from other workspaces cannot be given access.")
        if person.is_guest and command.level == "owner":
            raise Invalid("A guest cannot be an owner.")
    _grant(ctx, command.subject_type, command.subject_id, command.level)
    return command.model_dump()


def _grant(ctx: Context, subject_type: str, subject_id: str, level: str) -> None:
    if _find_grant(ctx, subject_type, subject_id, level):
        return
    ctx.session.add(
        db.AccessGrant(
            subject_type=subject_type,
            subject_id=subject_id,
            level=level,
            granted_by=ctx.actor.user_id,
            created_at=now(),
        )
    )
    ctx.session.flush()
    ctx.emit(
        "access.changed",
        {"change": "granted", "subject_id": subject_id, "level": level},
    )


def _find_grant(ctx: Context, subject_type: str, subject_id: str, level: str):
    g = db.AccessGrant
    return ctx.session.exec(
        select(g).where(
            g.subject_type == subject_type, g.subject_id == subject_id, g.level == level
        )
    ).first()


@handles(c.RevokeAccess)
def revoke_access(ctx: Context, command: c.RevokeAccess) -> dict[str, Any]:
    grant = _find_grant(ctx, command.subject_type, command.subject_id, command.level)
    if grant is None:
        if command.level == "owner" and command.subject_id in settings.owner_user_ids:
            raise Invalid("This owner is set with OWNER_USER_IDS. Change it there.")
        return {"changed": False}
    ctx.session.delete(grant)
    ctx.session.flush()
    if command.level == "owner" and not access.owners(ctx.session):
        raise Invalid("Incident Bot needs an owner. Add another one first.")
    ctx.emit(
        "access.changed",
        {"change": "revoked", "subject_id": command.subject_id, "level": command.level},
    )
    return {"changed": True}


@handles(c.ChangePreferences)
def change_preferences(ctx: Context, command: c.ChangePreferences) -> dict[str, Any]:
    preferences.save(ctx.session, command.changes, ctx.actor.user_id)
    ctx.session.flush()
    ctx.emit("preferences.changed", {"keys": sorted(command.changes)})
    return preferences.load(ctx.session).model_dump()


@handles(c.SaveService)
def save_service(ctx: Context, command: c.SaveService) -> dict[str, Any]:
    s = db.ServiceProfile
    row = (
        _service(ctx.session, command.service_id) if command.service_id else s(name="")
    )
    taken = ctx.session.exec(
        select(s).where(func.lower(s.name) == command.name.lower(), s.id != row.id)
    ).first()
    if taken:
        raise Conflict(f"There is already a service called {taken.name}.")
    for name, value in command.model_dump(exclude={"service_id"}).items():
        setattr(row, name, value)
    row.updated_at, row.updated_by = now(), ctx.actor.user_id
    ctx.session.add(row)
    ctx.session.flush()
    return {"service_id": row.id}


@handles(c.DeleteService)
def delete_service(ctx: Context, command: c.DeleteService) -> dict[str, Any]:
    ctx.session.delete(_service(ctx.session, command.service_id))
    return {"service_id": command.service_id}


def _service(session: Session, service_id: int) -> db.ServiceProfile:
    service = session.get(db.ServiceProfile, service_id)
    if service is None:
        raise NotFound("There is no such service.")
    return service


@handles(c.CreateToken)
def create_token(ctx: Context, command: c.CreateToken) -> dict[str, Any]:
    if ctx.actor.kind is not Kind.PERSON:
        raise Denied("Only a person can create a token, in chat.")
    is_owner = access.level_of(ctx.session, ctx.actor.user_id) is Level.OWNER
    if command.kind == "automation" and not is_owner:
        raise Denied("Only an owner of Incident Bot can create automation tokens.")
    unknown = set(command.scopes) - set(policy.SCOPES)
    if unknown or not command.scopes:
        raise Invalid(_choices("scope", policy.SCOPES))
    token, row = tokens.issue(
        ctx.session,
        kind=command.kind,
        client_name=command.client_name,
        user_id=ctx.actor.user_id,
        user_name=ctx.actor.name,
        created_by=ctx.actor.user_id,
        scopes=command.scopes,
        lifetime=timedelta(days=command.days),
    )
    return {"token": token, "token_id": str(row.id)}


@handles(c.RevokeToken)
def revoke_token(ctx: Context, command: c.RevokeToken) -> dict[str, Any]:
    try:
        row = ctx.session.get(db.ApiToken, uuid.UUID(command.token_id))
    except ValueError:
        row = None
    mine = row is not None and row.user_id == ctx.actor.user_id
    if row is None or not (
        mine or access.level_of(ctx.session, ctx.actor.user_id) is Level.OWNER
    ):
        raise NotFound("There is no such token.")
    if row.revoked_at is None:
        row.revoked_at, row.revoked_by = now(), ctx.actor.user_id
        ctx.session.add(row)
    return {"token_id": command.token_id}


def _choices(name: str, options) -> str:
    return f"Unknown {name}. Choose one of: {', '.join(options)}."
