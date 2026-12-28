import pytest
from sqlmodel import Session

from incidentbot import startup
from incidentbot.addons import registry
from incidentbot.chat import port
from incidentbot.core import commands as c
from incidentbot.core import directory, extensions, outbox
from incidentbot.core.service import execute
from incidentbot.models import database as db
from incidentbot.slack import client as slack_client
from incidentbot.slack import run
from incidentbot.slack.app import app
from incidentbot.slack.app import directory as people
from tests.core.conftest import person
from tests.databases import engine_for
from tests.flows.driver import Driver
from tests.flows.fake_slack import FakeSlack

OWNER, ALICE, BOB, CAROL = "U0OWNER", "U0ALICE", "U0BOB", "U0CAROL"


@pytest.fixture
def slack(monkeypatch):
    """The real app, against a made-up Slack and an empty database."""
    fake = FakeSlack()
    monkeypatch.setattr(
        "slack_sdk.web.base_client.BaseClient.api_call",
        lambda self, api_method, **kwargs: fake.api_call(self, api_method, **kwargs),
    )
    monkeypatch.setattr(
        "slack_sdk.web.base_client.BaseClient._upload_file",
        lambda self, **kwargs: type("Sent", (), {"status": 200, "body": "OK"})(),
    )
    monkeypatch.setattr(directory, "_directory", people)
    monkeypatch.setattr(port, "_chat", None)
    monkeypatch.setattr(extensions, "_extensions", extensions.current())
    monkeypatch.setattr(registry, "_registry", registry.current())
    monkeypatch.setattr(outbox, "_subscribers", {})
    monkeypatch.setattr(outbox.dispatcher, "inline", True)
    slack_client.identity.cache_clear()
    slack_client._channels.clear()
    for cache in (people._people, people._groups, people._channels):
        cache.clear()
    with engine_for("sqlite") as engine:
        monkeypatch.setattr(db, "engine", engine)
        startup.load()
        run.use()
        yield fake


@pytest.fixture
def bot(slack):
    return Driver(app, slack)


@pytest.fixture
def workspace(slack, monkeypatch):
    """Olive owns the bot, Alice and Bob are managers, Carol is nobody special."""
    from incidentbot.configuration.settings import settings

    monkeypatch.setattr(settings, "OWNER_USER_IDS", OWNER)
    for user in (ALICE, BOB):
        execute(
            c.GrantAccess(subject_type="user", subject_id=user, level="manager"),
            person(OWNER),
        )
    slack.take()
    return slack


@pytest.fixture
def incident(workspace, bot):
    """An open incident, as (id, channel)."""

    def open(**options):
        command = c.OpenIncident(
            **{"description": "Checkout is slow", "components": "Checkout"} | options
        )
        number = execute(command, person(ALICE)).data["incident_id"]
        workspace.take()
        with Session(db.engine) as session:
            return number, session.get(db.IncidentRecord, number).channel_id

    return open
