import pytest
from sqlmodel import Session, select

from incidentbot.addons import registry
from incidentbot.chat import port
from incidentbot.chat.automations import Automations
from incidentbot.chat.subscriber import ChatSubscriber
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import directory, extensions, outbox
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import ALICE, OWNER, FakeDirectory
from tests.databases import engine_for
from tests.fake_chat import FakeChat


@pytest.fixture
def chat(monkeypatch) -> FakeChat:
    """A bot with an owner and two managers, on a made-up chat platform."""
    fake = FakeChat()
    monkeypatch.setattr(port, "_chat", fake)
    monkeypatch.setattr(directory, "_directory", FakeDirectory())
    monkeypatch.setattr(extensions, "_extensions", extensions.NoExtensions())
    monkeypatch.setattr(registry, "_registry", registry.Registry())
    monkeypatch.setattr(settings, "OWNER_USER_IDS", "U0OWNER")
    monkeypatch.setattr(outbox.dispatcher, "inline", True)
    monkeypatch.setattr(outbox, "_subscribers", {})
    outbox.subscribe(ChatSubscriber())
    outbox.subscribe(Automations())
    with engine_for("sqlite") as engine:
        monkeypatch.setattr(db, "engine", engine)
        for user in ("U0ALICE", "U0BOB"):
            grant = c.GrantAccess(subject_type="user", subject_id=user, level="manager")
            execute(grant, OWNER)
        yield fake


@pytest.fixture
def open_incident(chat):
    def open(**fields) -> db.IncidentRecord:
        fields = {"description": "Checkout is slow", "components": "Checkout"} | fields
        return load(execute(c.OpenIncident(**fields), ALICE).data["incident_id"])

    return open


def load(incident_id: int) -> db.IncidentRecord:
    with Session(db.engine, expire_on_commit=False) as session:
        return session.get(db.IncidentRecord, incident_id)


def rows(kind) -> list:
    with Session(db.engine, expire_on_commit=False) as session:
        return list(session.exec(select(kind)))


def retry() -> None:
    """Run everything that waits for another try, without the wait."""
    with Session(db.engine) as session:
        for delivery in session.exec(select(db.OutboxDelivery)):
            delivery.next_attempt_at = delivery.next_attempt_at.replace(year=2020)
            session.add(delivery)
        session.commit()
    outbox.dispatcher.drain()


def delivery_to(subscriber: str) -> db.OutboxDelivery:
    """The latest delivery to an add-on."""
    return [d for d in rows(db.OutboxDelivery) if d.subscriber == subscriber][-1]
