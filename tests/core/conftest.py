import pytest
from sqlmodel import Session

from incidentbot.core import commands as c
from incidentbot.core import directory, extensions, outbox
from incidentbot.core.actor import Actor
from incidentbot.core.directory import Person
from incidentbot.core.outbox import Subscriber
from incidentbot.core.policy import SCOPES
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.databases import engine_for


class FakeDirectory:
    """A made-up workspace."""

    def __init__(self) -> None:
        self.people = {
            p.id: p
            for p in (
                Person("U0OWNER", "Olive Owner"),
                Person("U0ALICE", "Alice Ash"),
                Person("U0BOB", "Bob Birch"),
                Person("U0CAROL", "Carol Cole"),
                Person("U0NOBODY", "Noel Nobody"),
                Person("U0WSOWNER", "Wes Workspace", is_workspace_owner=True),
                Person("U0GUEST", "Gail Guest", is_guest=True),
                Person("U0EXT", "Ed External", is_external=True),
                Person("U0BOT", "A Bot", is_bot=True),
                Person("U0GONE", "Gus Gone", is_deactivated=True),
            )
        }
        self.groups: dict[str, set[str]] = {}
        self.channels: dict[str, set[str]] = {}
        self.broken = False

    def person(self, user_id, *, fresh=False):
        if self.broken:
            raise ConnectionError("Slack is down")
        return self.people.get(user_id)

    def group_members(self, group_id):
        return frozenset(self.groups.get(group_id, ()))

    def channel_members(self, channel_id):
        return frozenset(self.channels.get(channel_id, ()))


class Recorder(Subscriber):
    """Hears everything, so tests can ask what was announced."""

    name = "recorder"
    events = frozenset(
        {
            "incident.opened",
            "incident.status_changed",
            "incident.severity_changed",
            "incident.details_changed",
            "incident.update_posted",
            "proposal.created",
            "proposal.decided",
            "report.submitted",
            "report.closed",
            "access.changed",
        }
    )

    def __init__(self):
        self.heard = []

    def handle(self, event, delivery):
        self.heard.append((event.name, event.payload))

    def names(self):
        return [name for name, _ in self.heard]


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def engine(request, monkeypatch):
    with engine_for(request.param) as engine:
        monkeypatch.setattr(db, "engine", engine)
        yield engine


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def people(monkeypatch):
    fake = FakeDirectory()
    monkeypatch.setattr(directory, "_directory", fake)
    return fake


@pytest.fixture
def recorder(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(outbox, "_subscribers", {"recorder": recorder})
    monkeypatch.setattr(outbox.dispatcher, "inline", True)
    monkeypatch.setattr(extensions, "_extensions", extensions.NoExtensions())
    return recorder


def person(user_id: str) -> Actor:
    return Actor.person(user_id, None, "slack")


def client(user_id: str, scopes=frozenset(SCOPES)) -> Actor:
    return Actor.for_client("Test client", user_id, None, "mcp", frozenset(scopes))


OWNER = person("U0OWNER")
ALICE, BOB, NOBODY = person("U0ALICE"), person("U0BOB"), person("U0NOBODY")


@pytest.fixture
def workspace(engine, people, recorder, monkeypatch):
    """An owner named by the deployer, and Alice and Bob as managers."""
    from incidentbot.configuration.settings import settings

    monkeypatch.setattr(settings, "OWNER_USER_IDS", "U0OWNER")
    for user in ("U0ALICE", "U0BOB"):
        execute(
            c.GrantAccess(subject_type="user", subject_id=user, level="manager"), OWNER
        )
    recorder.heard.clear()
    return people


@pytest.fixture
def open_incident(workspace):
    def open(actor=ALICE, **fields) -> int:
        fields = {"description": "Checkout is slow", "components": "Checkout"} | fields
        return execute(c.OpenIncident(**fields), actor).data["incident_id"]

    return open
