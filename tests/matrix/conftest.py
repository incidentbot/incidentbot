import pytest
from sqlmodel import Session

from incidentbot.addons.matrix import MatrixAddon, MatrixConfig
from incidentbot.addons.registry import Registry
from incidentbot.chat import port
from incidentbot.chat.subscriber import ChatSubscriber
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import directory, extensions, outbox
from incidentbot.core.actor import Actor
from incidentbot.core.service import execute
from incidentbot.matrix.client import MatrixClient
from incidentbot.matrix.commands import Listener
from incidentbot.matrix.directory import MatrixDirectory
from incidentbot.matrix.port import MatrixPort
from incidentbot.models import database as db
from tests.databases import engine_for
from tests.matrix.homeserver import ALICE, BOB, BOT, DIGEST, OWNER, Homeserver


@pytest.fixture
def engine(monkeypatch):
    with engine_for("sqlite") as engine:
        monkeypatch.setattr(db, "engine", engine)
        yield engine


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def server():
    return Homeserver()


@pytest.fixture
def client(server):
    client = MatrixClient("https://matrix.example.com", BOT, "token", api=server)
    yield client
    client.close()


@pytest.fixture
def addon(monkeypatch):
    from incidentbot.addons import registry

    addon = MatrixAddon(
        MatrixConfig(
            enabled=True,
            homeserver="https://matrix.example.com",
            user_id=BOT,
            digest_room_id=DIGEST,
            widget_base_url="https://bot.example.com",
        )
    )
    loaded = Registry()
    loaded.addons["matrix"] = addon
    monkeypatch.setattr(registry, "_registry", loaded)
    monkeypatch.setattr(extensions, "_extensions", loaded)
    return addon


@pytest.fixture
def chat(client, addon, engine, monkeypatch):
    """The bot on Matrix, with an owner, and Alice and Bob as managers."""
    people = MatrixDirectory(client)
    chat = MatrixPort(client, people)
    monkeypatch.setattr(settings, "platform", "matrix")
    monkeypatch.setattr(settings, "OWNER_USER_IDS", OWNER)
    monkeypatch.setattr(
        settings, "SECRET_KEY", "for tests only, and long enough to sign"
    )
    monkeypatch.setattr(directory, "_directory", people)
    monkeypatch.setattr(port, "_chat", chat)
    monkeypatch.setattr(outbox, "_subscribers", {})
    monkeypatch.setattr(outbox.dispatcher, "inline", True)
    outbox.subscribe(ChatSubscriber())
    outbox.subscribe(addon)
    for user in (ALICE, BOB):
        execute(
            c.GrantAccess(subject_type="user", subject_id=user, level="manager"),
            Actor.person(OWNER, None, "matrix"),
        )
    return chat


@pytest.fixture
def send(chat, server):
    """Send a message as someone, and wait for the bot to be done with it."""
    listener = Listener(chat)

    def send(user: str, text: str, room: str = DIGEST):
        event = server.write(room, user, text)
        listener.answer(room, user, event.event_id, text)
        return event

    return send


@pytest.fixture
def opened(chat):
    """Open an incident as Alice, and return it."""

    def opened(user: str = ALICE, **fields) -> db.IncidentRecord:
        fields = {"description": "Checkout is slow", "components": "Checkout"} | fields
        made = execute(c.OpenIncident(**fields), Actor.person(user, None, "matrix"))
        with Session(db.engine) as session:
            return session.get(db.IncidentRecord, made.data["incident_id"])

    return opened
