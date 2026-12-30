"""Sends reminders that are due, and asks about incidents that linger."""

from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select

from incidentbot.chat import views
from incidentbot.chat.port import current
from incidentbot.chat.subscriber import is_private
from incidentbot.configuration.settings import settings
from incidentbot.core.clock import now
from incidentbot.core.conditions import met
from incidentbot.core.handlers import is_final
from incidentbot.logging import logger
from incidentbot.models import database as db


def send_due() -> int:
    """Send every reminder whose time has come. Returns how many were sent."""
    sent = 0
    while (claimed := _claim()) is not None:
        reminder_id, incident, message = claimed
        if message is None:
            continue
        try:
            current().post(incident.channel_id, message)
            sent += 1
        except Exception as error:
            logger.exception("could not send a reminder", error=error)
            _retry(reminder_id)
    return sent


def _claim():
    """Take one due reminder and move it on, so that no other process sends it."""
    r = db.IncidentReminder
    with Session(db.engine, expire_on_commit=False) as session:
        row = session.exec(
            select(r)
            .where(r.active, r.next_at <= now())
            .order_by(r.next_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if row is None:
            return None
        incident = session.get(db.IncidentRecord, row.incident_id)
        definition = next((d for d in settings.reminders if d.id == row.key), None)
        known = row.message is not None or (definition and definition.enabled)
        message = None
        # Updates about private incidents are not sent, so do not ask for them.
        pointless = (
            definition
            and is_private(incident)
            and any(a.type == "send_update" for a in definition.actions)
        )
        if is_final(incident.status) or not known or pointless:
            row.active = False
        else:
            row.next_at = now() + timedelta(minutes=row.interval_minutes)
            applies = definition is None or met(
                session, definition.conditions, incident
            )
            if incident.channel_id and applies:
                text = row.message or definition.message
                message = views.reminder(row.key, text, definition)
                row.active = not row.once
        session.add(row)
        session.commit()
        return row.id, incident, message


def _retry(reminder_id: int) -> None:
    with Session(db.engine) as session:
        row = session.get(db.IncidentReminder, reminder_id)
        row.active, row.next_at = True, now() + timedelta(minutes=1)
        session.add(row)
        session.commit()


def ask_about_aging() -> None:
    """Remind the digest channel of incidents that have been open for long."""
    job = settings.jobs.scrape_for_aging_incidents
    today = datetime.now(UTC).replace(tzinfo=None)
    i = db.IncidentRecord
    with Session(db.engine) as session:
        old = [
            row
            for row in session.exec(
                select(i)
                .where(i.created_at < today - timedelta(days=job.max_age_days))
                .order_by(i.id)
            )
            if not is_final(row.status)
            and row.status not in job.ignore_statuses
            and not is_private(row)
        ]
        channel = current().digest_channel() if old else None
        if channel is None:
            return
        ages = [today - row.created_at for row in old[:20]]
        message = views.aging(old[:20], job.max_age_days, ages)
    current().post(channel["id"], message)
