"""
Choices an owner makes in the app, stored in the database.

The defaults are the private ones. Each choice says what it opens up.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter
from sqlmodel import Session, select

from incidentbot.core.clock import now
from incidentbot.core.errors import Invalid
from incidentbot.models import database as db


class Preferences(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Where the team sees reports and proposals that have no incident channel.
    review_channel: str | None = None
    # Where open incidents are announced. Falls back to digest_channel in the config.
    digest_channel: str | None = None
    # Show descriptions and impact in a public digest channel.
    public_digest_details: bool = False
    # Make channels for ordinary incidents public.
    public_incident_channels: bool = False
    # Let guests report problems. They still see nothing else.
    guests_can_report: bool = False
    api_enabled: bool = False
    mcp_enabled: bool = False
    widgets_enabled: bool = False
    # Send incident events to the webhooks set in the config.
    webhooks_enabled: bool = False
    webhooks_include_security: bool = False
    webhooks_include_restricted: bool = False
    # Look up related context when an incident opens.
    context_lookup_enabled: bool = False
    setup_finished: bool = False


def load(session: Session | None = None) -> Preferences:
    def read(s: Session) -> Preferences:
        rows = s.exec(select(db.WorkspaceSetting)).all()
        return Preferences(**{row.key: row.value for row in rows})

    if session:
        return read(session)
    with Session(db.engine) as own:
        return read(own)


def save(session: Session, changes: dict[str, Any], user_id: str) -> None:
    for key, value in changes.items():
        field = Preferences.model_fields.get(key)
        if field is None:
            raise Invalid(f"There is no setting called {key}.")
        try:
            value = TypeAdapter(field.annotation).validate_python(value, strict=True)
        except ValueError as error:
            raise Invalid(f"{value!r} is not a valid value for {key}.") from error
        row = session.get(db.WorkspaceSetting, key) or db.WorkspaceSetting(
            key=key, updated_at=now(), value=None
        )
        row.value, row.updated_at, row.updated_by = value, now(), user_id
        session.add(row)
