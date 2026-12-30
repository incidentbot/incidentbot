"""Records where an incident lives in chat, and says when it is ready."""

from typing import Any

from sqlmodel import Session, select

from incidentbot.core.actor import Actor
from incidentbot.core.outbox import dispatcher, emit
from incidentbot.models import database as db

_FIELDS = {
    "additional_comms_channel_id",
    "additional_comms_channel_link",
    "boilerplate_message_ts",
    "channel_id",
    "channel_name",
    "digest_message_ts",
    "has_private_channel",
    "link",
    "meeting_link",
}


def record(incident_id: int, **fields: Any) -> None:
    unknown = set(fields) - _FIELDS
    if unknown:
        raise ValueError(f"not a chat field: {sorted(unknown)}")
    with Session(db.engine) as session:
        incident = session.get(db.IncidentRecord, incident_id)
        for name, value in fields.items():
            setattr(incident, name, value)
        session.add(incident)
        session.commit()


def ready(incident_id: int) -> None:
    """
    Tell add-ons they can start.

    Chat calls this when the channel is set up, and also when it gives up, so paging
    never waits for a chat platform that is down.
    """
    with Session(db.engine) as session:
        session.get(db.IncidentRecord, incident_id, with_for_update=True)
        event = db.OutboxEvent
        said = session.exec(
            select(event.id).where(
                event.incident_id == incident_id, event.name == "incident.ready"
            )
        ).first()
        if said is None:
            emit(session, "incident.ready", Actor.system("chat"), None, incident_id)
        session.commit()
    dispatcher.notify()


def role_panel(channel_id: str, ref: str | None = None) -> str | None:
    """Get, or set, the message that shows who holds which role."""
    return remember(f"role_panel_{channel_id}", ref)


def remember(name: str, ref: str | None = None) -> str | None:
    """Get, or set, where a message is that will be edited later."""
    with Session(db.engine) as session:
        row = session.exec(
            select(db.ApplicationData).where(db.ApplicationData.name == name)
        ).first()
        if ref is None:
            return (row.json_data or {}).get("ts") if row else None
        row = row or db.ApplicationData(name=name)
        row.json_data = {"ts": ref}
        session.add(row)
        session.commit()
        return ref
