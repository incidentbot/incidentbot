"""What the bot says is wrong, and what it does on a schedule."""

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse
from sqlmodel import Session, select

from incidentbot import checks, jobs, startup
from incidentbot.configuration.schema import StatusDefinition
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import outbox
from incidentbot.core.service import execute
from incidentbot.models import database as db
from incidentbot.slack import setup
from tests.core.conftest import OWNER


def said(problems) -> str:
    return " ".join(f"{p.what} {p.fix}" for p in problems)


# ── Before anything runs ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "fine"),
    [
        ("https://incidents.example.com", True),
        ("https://incidents.example.com/", True),
        ("http://localhost:3000", True),
        ("http://incidents.example.com", False),
        ("https://incidents.example.com/bot", False),
        ("https://someone@incidents.example.com", False),
        ("incidents.example.com", False),
    ],
)
def test_the_public_address(monkeypatch, url, fine):
    monkeypatch.setattr(settings, "PUBLIC_URL", url)
    assert ("PUBLIC_URL" not in said(checks.needed())) == fine


def test_some_status_has_to_be_final(monkeypatch):
    monkeypatch.setattr(settings, "statuses", {"open": StatusDefinition(initial=True)})
    assert "No status is final" in said(checks.needed())


def test_a_database_that_was_not_prepared(monkeypatch):
    from sqlalchemy import create_engine

    monkeypatch.setattr(db, "engine", create_engine("sqlite://"))
    (problem,) = checks.database()
    assert "alembic upgrade head" in problem.fix and problem.stops


# ── Once it runs ──────────────────────────────────────────────────────────────


def test_a_healthy_bot_has_an_owner(workspace):
    assert checks.database() == [] and checks.ownership() == []


def test_nobody_owns_it(workspace, monkeypatch):
    monkeypatch.setattr(settings, "OWNER_USER_IDS", "")
    with Session(db.engine) as session:
        for grant in session.exec(select(db.AccessGrant)):
            session.delete(grant)
        session.commit()
    assert "has no owner" in said(checks.ownership())
    monkeypatch.setattr(settings, "platform", "matrix")
    assert "@alice:example.com" in said(checks.ownership())


def test_groups_that_let_nobody_in(workspace, monkeypatch):
    for group in ("S0EMPTY", "S0BROKEN"):
        grant = c.GrantAccess(subject_type="group", subject_id=group, level="manager")
        execute(grant, OWNER)

    def members(group):
        if group == "S0BROKEN":
            raise RuntimeError("no_such_subteam")
        return frozenset()

    monkeypatch.setattr(workspace, "group_members", members)
    text = said(checks.ownership())
    assert "S0EMPTY has access to incidents, but is empty" in text
    assert "S0BROKEN has access to incidents, but is not readable" in text


def test_web_settings(workspace, monkeypatch):
    assert checks.web() == []
    execute(c.ChangePreferences(changes={"mcp_enabled": True}), OWNER)
    monkeypatch.setattr(settings, "PUBLIC_URL", "https://incidents.example.com")
    monkeypatch.setattr(checks, "find_spec", lambda name: None)
    fields = settings.model_fields_set - {"SECRET_KEY"}
    monkeypatch.setattr(settings, "__pydantic_fields_set__", fields)
    text = said(checks.web())
    assert "SECRET_KEY is not set" in text
    assert "the mcp package is not installed" in text
    assert "nobody can sign in" in text


def test_a_check_that_breaks_does_not_hide_the_others(workspace, monkeypatch):
    def broken():
        raise KeyError("oops")

    monkeypatch.setattr(checks, "needed", lambda: [])
    monkeypatch.setattr(checks, "platform", broken)
    found = dict(checks.everything())
    assert "could not finish" in said(found["Slack"])
    assert "Deliveries" in found


def test_it_stops_where_the_rest_could_not_work(monkeypatch):
    stop = checks.Problem("No database.", "Start it.", stops=True)
    monkeypatch.setattr(checks, "needed", lambda: [])
    monkeypatch.setattr(checks, "database", lambda: [stop])
    assert [name for name, _ in checks.everything()] == ["Settings", "Database"]


# ── Slack ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def slack(monkeypatch):
    """Slack's answers to the two tokens."""
    state = {"scopes": ",".join(setup.SCOPES), "refuse": set()}

    def answer(self, api_method, **kwargs):
        ok = api_method not in state["refuse"]
        response = SlackResponse(
            client=self,
            http_verb="POST",
            api_url=api_method,
            req_args={},
            data={"ok": ok} if ok else {"ok": False, "error": "invalid_auth"},
            headers={"x-oauth-scopes": state["scopes"]},
            status_code=200,
        )
        if not ok:
            raise SlackApiError("refused", response)
        return response

    monkeypatch.setattr("slack_sdk.web.base_client.BaseClient.api_call", answer)
    monkeypatch.setattr(setup, "channels", lambda: [])
    return state


def test_tokens_that_work(slack):
    assert checks.slack() == []


@pytest.mark.parametrize(
    ("method", "token"),
    [("auth.test", "SLACK_BOT_TOKEN"), ("apps.connections.open", "SLACK_APP_TOKEN")],
)
def test_a_refused_token_is_named(slack, method, token):
    slack["refuse"].add(method)
    (problem,) = checks.slack()
    assert token in problem.fix and problem.stops


def test_missing_permissions_are_named(slack):
    slack["scopes"] = ",".join(setup.SCOPES - {"pins:write"})
    assert "lacks permissions: pins:write." in said(checks.slack())


# ── Starting, stopping and the schedule ───────────────────────────────────────


@pytest.fixture
def scheduled(monkeypatch):
    yield
    jobs.stop()
    monkeypatch.undo()


def test_the_schedule(scheduled, monkeypatch):
    aging = settings.jobs.scrape_for_aging_incidents
    for on in (True, False):
        monkeypatch.setattr(aging, "enabled", on)
        jobs.start()
        ids = {job.id for job in jobs._scheduler.get_jobs()}
        assert ids == {"reminders", "clean_up"} | ({"aging"} if on else set())
        jobs.stop()
    jobs.start()


def test_a_failing_job_does_not_end_the_schedule():
    def broken():
        raise RuntimeError("the database is away")

    jobs._logged(broken)()


def test_old_state_is_forgotten(workspace, monkeypatch):
    from incidentbot.api import oauth

    cleaned = []
    monkeypatch.setattr(outbox, "clean_up", lambda: cleaned.append("outbox"))
    monkeypatch.setattr(oauth, "clean_up", lambda: cleaned.append("sign-ins"))
    monkeypatch.setattr(type(settings), "can_sign_in", False)
    jobs.forget_old_state()
    monkeypatch.setattr(type(settings), "can_sign_in", True)
    jobs.forget_old_state()
    assert cleaned == ["outbox", "outbox", "sign-ins"]


def test_everything_starts_and_stops(workspace, monkeypatch):
    done = []

    class Platform:
        start = staticmethod(lambda: done.append("platform started"))
        stop = staticmethod(lambda: done.append("platform stopped"))

    monkeypatch.setattr(startup, "load", lambda: None)
    monkeypatch.setattr(startup, "stop_if_broken", lambda: None)
    monkeypatch.setattr(startup, "_platform", lambda: Platform)
    monkeypatch.setattr(outbox.dispatcher, "inline", False)
    startup.start()
    try:
        assert len(outbox.dispatcher._threads) == 4
        assert jobs._scheduler.running
    finally:
        startup.stop()
    assert done == ["platform started", "platform stopped"]
    assert outbox.dispatcher._threads == [] and not jobs._scheduler.running


def test_only_matrix_has_widgets_and_needs_its_own_settings(monkeypatch):
    monkeypatch.setattr(outbox, "_subscribers", {})
    monkeypatch.setattr(startup.registry, "start", lambda sections: None)
    startup.load()
    assert "matrix_widgets" not in outbox._subscribers
    monkeypatch.setattr(settings, "platform", "matrix")
    for name in ("HOMESERVER", "USER_ID", "ACCESS_TOKEN"):
        monkeypatch.delenv(f"MATRIX_{name}", raising=False)
    startup.load()
    assert "matrix_widgets" in outbox._subscribers
    text = said(checks.needed())
    assert "MATRIX_ACCESS_TOKEN" in text and "SLACK_BOT_TOKEN" not in text
