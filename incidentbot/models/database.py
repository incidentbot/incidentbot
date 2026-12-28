import uuid

from datetime import datetime
from incidentbot.configuration.settings import settings
from pydantic import NaiveDatetime
from sqlalchemy import DateTime, event, func, text, UniqueConstraint
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlmodel import (
    create_engine,
    Column,
    Field,
    ForeignKey,
    JSON,
    LargeBinary,
    Relationship,
    SQLModel,
)

engine = create_engine(
    settings.DATABASE_URI,
    echo_pool=True,
    pool_pre_ping=True,
)


@event.listens_for(engine, "connect")
def _use_utc(connection, _):
    """Times without a zone are read as UTC, so the database has to write them so."""
    if engine.dialect.name == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
        connection.commit()


def db_verify():
    """
    Verify database is reachable
    """
    try:
        conn = engine.connect()
        conn.close()
        return True
    except Exception:
        return False


"""
Tables
"""


class ApplicationData(SQLModel, table=True):
    created_at: NaiveDatetime = Field(
        sa_column_kwargs={
            "server_default": text("CURRENT_TIMESTAMP"),
        }
    )
    data: str | None = None
    deletable: bool | None = None
    description: str | None = None
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    json_data: dict | None = Field(sa_column=Column(JSON), default_factory=dict)
    name: str
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )


class IncidentRecord(SQLModel, table=True):
    __tablename__ = "incidentrecord"

    additional_comms_channel: bool | None = None
    additional_comms_channel_id: str | None = None
    additional_comms_channel_link: str | None = None
    boilerplate_message_ts: str | None = None
    channel_id: str | None = None
    channel_name: str | None = None
    components: str | None = None
    created_at: NaiveDatetime = Field(
        sa_column_kwargs={
            "server_default": text("CURRENT_TIMESTAMP"),
        }
    )
    created_by: str | None = None
    created_by_name: str | None = None
    description: str | None = None
    digest_message_ts: str | None = None
    events: list["IncidentEvent"] = Relationship(
        back_populates="incident",
        sa_relationship_kwargs={
            "primaryjoin": "IncidentEvent.parent == IncidentRecord.id",
            "foreign_keys": "[IncidentEvent.parent]",
            "cascade": "all, delete-orphan",
        },
    )
    has_private_channel: bool | None = False
    id: int = Field(primary_key=True)
    impact: str | None = None
    is_security_incident: bool | None = None
    last_update_sent: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
        )
    )
    link: str | None = None
    meeting_link: str | None = None
    # Who can view logs, release and roll back: {"logs": [...], "release": [...],
    # "rollback": [...]}, each a list of people as written by the team.
    release_contacts: dict | None = Field(
        sa_column=Column(MutableDict.as_mutable(JSON)), default_factory=dict
    )
    resolved_at: NaiveDatetime | None = None
    # Marked private by a person, or a security incident. Separate from
    # has_private_channel, because v3 makes every incident channel private.
    restricted: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("false")}
    )
    # Goes up with every change, so an approval can tell what it was based on.
    revision: int = Field(default=0, sa_column_kwargs={"server_default": text("0")})
    roles: dict | None = Field(
        sa_column=Column(MutableDict.as_mutable(JSON)), default_factory=dict
    )
    roles_all: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    severity: str | None = None
    severities: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    service_id: int | None = Field(
        default=None, foreign_key="serviceprofile.id", ondelete="SET NULL"
    )
    slug: str | None = None
    status: str | None = None
    statuses: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    tags: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    workaround: str | None = None
    # unknown, none or available
    workaround_status: str = Field(
        default="unknown", sa_column_kwargs={"server_default": text("'unknown'")}
    )


class IncidentEvent(SQLModel, table=True):
    __tablename__ = "incidentevent"

    # Who added this: person, client or system. For a client, actor_id is the
    # person it acted for and actor_client names the client.
    actor_client: str | None = None
    actor_id: str | None = None
    actor_kind: str | None = None
    # The person who approved this, when it began as a proposal.
    approved_by: str | None = None
    # confirmed, suspected or ruled_out, for findings
    certainty: str | None = None
    created_at: NaiveDatetime = Field(
        sa_column_kwargs={
            "server_default": text("CURRENT_TIMESTAMP"),
        }
    )
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    image: bytes | None = Field(sa_column=Column(LargeBinary))
    incident: IncidentRecord | None = Relationship(
        back_populates="events",
        sa_relationship_kwargs={
            "primaryjoin": "IncidentEvent.parent == IncidentRecord.id",
            "foreign_keys": "[IncidentEvent.parent]",
        },
    )
    incident_slug: str | None = None
    # event, note, finding, workaround or update
    kind: str = Field(
        default="event", sa_column_kwargs={"server_default": text("'event'")}
    )
    message_ts: str | None = None
    mimetype: str | None = None
    parent: int = Field(
        sa_column=Column(
            "parent",
            ForeignKey("incidentrecord.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    source: str
    text: str | None = None
    timestamp: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
        )
    )
    title: str | None = None
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    user: str | None = None
    # slack, matrix, api, mcp, widget or system
    via: str | None = None


class IncidentParticipant(SQLModel, table=True):
    created_at: NaiveDatetime = Field(
        sa_column_kwargs={
            "server_default": text("CURRENT_TIMESTAMP"),
        }
    )
    id: int = Field(primary_key=True)
    is_lead: bool
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    role: str
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    user_id: str
    user_name: str


class JiraIssueRecord(SQLModel, table=True):
    key: str = Field(default=None, primary_key=True)
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    status: str | None = None
    team: str | None = None
    url: str | None = None


class GitlabIssueRecord(SQLModel, table=True):
    id: str = Field(default=None, primary_key=True)  # GitLab Issue ID (globally unique)
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    iid: str | None = None  # GitLab Issue IID (project-scoped unique)
    status: str | None = None
    url: str | None = None


class PagerDutyIncidentRecord(SQLModel, table=True):
    created_at: NaiveDatetime = Field(
        sa_column_kwargs={
            "server_default": text("CURRENT_TIMESTAMP"),
        }
    )
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    url: str | None = None


class PostmortemRecord(SQLModel, table=True):
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    url: str | None = None


class StatuspageIncidentRecord(SQLModel, table=True):
    channel_id: str | None = None
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    message_ts: str | None = None
    name: str | None = None
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    shortlink: str | None = None
    status: str | None = None
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    updates: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    upstream_id: str


class PhareIncidentRecord(SQLModel, table=True):
    channel_id: str | None = None
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    message_ts: str | None = None
    name: str | None = None
    parent: int = Field(
        foreign_key="incidentrecord.id", ondelete="CASCADE", exclude=True
    )
    state: str | None = None
    updated_at: NaiveDatetime | None = Field(
        sa_column=Column(
            DateTime(),
            onupdate=func.now(),
        )
    )
    updates: list | None = Field(
        sa_column=Column(MutableList.as_mutable(JSON)), default_factory=list
    )
    upstream_id: int
    url: str | None = None


class ServiceProfile(SQLModel, table=True):
    """What responders need to know about one service or customer."""

    contacts: str | None = None
    id: int | None = Field(default=None, primary_key=True)
    known_workarounds: str | None = None
    links: list | None = Field(sa_column=Column(JSON), default_factory=list)
    logs: str | None = None
    name: str = Field(unique=True)
    notes: str | None = None
    release: str | None = None
    rollback: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


class AccessGrant(SQLModel, table=True):
    """A person or group that an owner gave a level of access."""

    __table_args__ = (UniqueConstraint("subject_type", "subject_id", "level"),)

    created_at: datetime
    granted_by: str | None = None
    id: int | None = Field(default=None, primary_key=True)
    level: str  # owner or manager
    subject_id: str
    subject_type: str  # user or group


class WorkspaceSetting(SQLModel, table=True):
    """A choice an owner made in the app. It wins over config.yaml."""

    key: str = Field(primary_key=True)
    updated_at: datetime
    updated_by: str | None = None
    value: dict | list | str | int | bool | None = Field(sa_column=Column(JSON))


class Report(SQLModel, table=True):
    """A problem someone reported, before anyone decides it is an incident."""

    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    description: str
    id: int | None = Field(default=None, primary_key=True)
    impact: str | None = None
    incident_id: int | None = Field(
        default=None, foreign_key="incidentrecord.id", ondelete="SET NULL"
    )
    message_ts: str | None = None
    message_channel: str | None = None
    reply: str | None = None
    reporter_client: str | None = None
    reporter_id: str
    reporter_name: str | None = None
    service_id: int | None = Field(
        default=None, foreign_key="serviceprofile.id", ondelete="SET NULL"
    )
    status: str = "new"  # new, opened or closed
    via: str


class Proposal(SQLModel, table=True):
    """A command waiting for a person to approve it."""

    command: str
    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    decided_by_name: str | None = None
    edited_by: str | None = None
    edited_by_name: str | None = None
    id: int | None = Field(default=None, primary_key=True)
    incident_id: int | None = Field(
        default=None, foreign_key="incidentrecord.id", ondelete="CASCADE", index=True
    )
    message_channel: str | None = None
    message_ts: str | None = None
    payload: dict = Field(sa_column=Column(JSON, nullable=False))
    proposed_by: str | None = None
    proposed_by_client: str | None = None
    proposed_by_kind: str
    proposed_by_name: str | None = None
    reason: str | None = None
    result: dict | None = Field(sa_column=Column(JSON), default=None)
    revision: int | None = None  # the incident's revision when this was written
    status: str = Field(default="pending", index=True)  # approved or discarded
    version: int = 1  # goes up with each edit
    via: str


class ApiToken(SQLModel, table=True):
    """A token for an API or MCP client. Only its hash is stored."""

    client_name: str
    created_at: datetime
    created_by: str
    expires_at: datetime | None = None
    id: uuid.UUID = Field(primary_key=True, default_factory=uuid.uuid4)
    kind: str  # personal, automation or oauth
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    scopes: list = Field(sa_column=Column(JSON, nullable=False))
    token_hash: str = Field(unique=True)
    # The person it acts for. Their access applies on every request.
    user_id: str = Field(index=True)
    user_name: str | None = None


class OAuthRecord(SQLModel, table=True):
    """MCP sign-in state: registered clients, pending logins, codes and tokens."""

    created_at: datetime
    data: dict = Field(sa_column=Column(JSON, nullable=False))
    expires_at: datetime | None = Field(default=None, index=True)
    key: str = Field(primary_key=True)  # a hash, for anything secret
    kind: str = Field(primary_key=True)  # client, login, code, refresh or spent


class CommandLog(SQLModel, table=True):
    """Remembers a request's result, so repeating the request is harmless."""

    created_at: datetime = Field(index=True)
    fingerprint: str
    key: str = Field(primary_key=True)
    result: dict | None = Field(sa_column=Column(JSON), default=None)


class OutboxEvent(SQLModel, table=True):
    """Something that happened, saved in the same transaction as the change."""

    actor: dict = Field(sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(index=True)
    # Ids only go up, so they also give the order.
    id: int | None = Field(default=None, primary_key=True)
    incident_id: int | None = Field(
        default=None, foreign_key="incidentrecord.id", ondelete="CASCADE", index=True
    )
    name: str
    payload: dict = Field(sa_column=Column(JSON, nullable=False))
    uid: uuid.UUID = Field(default_factory=uuid.uuid4, unique=True)


class OutboxDelivery(SQLModel, table=True):
    """One subscriber's progress with one event."""

    __table_args__ = (UniqueConstraint("event_id", "subscriber"),)

    attempts: int = 0
    claimed_at: datetime | None = None
    event_id: int = Field(foreign_key="outboxevent.id", ondelete="CASCADE")
    id: int | None = Field(default=None, primary_key=True)
    last_error: str | None = None
    next_attempt_at: datetime = Field(index=True)
    status: str = Field(default="pending", index=True)
    steps: dict = Field(sa_column=Column(JSON, nullable=False), default_factory=dict)
    subscriber: str


class IncidentReminder(SQLModel, table=True):
    """A reminder for one incident. Kept here so a restart does not lose it."""

    __table_args__ = (UniqueConstraint("incident_id", "key"),)

    active: bool = True
    created_by: str | None = None
    id: int | None = Field(default=None, primary_key=True)
    incident_id: int = Field(foreign_key="incidentrecord.id", ondelete="CASCADE")
    interval_minutes: int
    key: str  # the id of a reminder in the config, or custom-<n>
    message: str | None = None  # set for custom reminders
    next_at: datetime = Field(index=True)
    once: bool = False
