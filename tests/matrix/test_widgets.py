import re
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import select

from incidentbot.api import errors
from incidentbot.api.routes.widget import router
from incidentbot.configuration.settings import settings
from incidentbot.core import queries
from incidentbot.core.actor import Actor
from incidentbot.matrix import widgets
from incidentbot.models import database as db
from tests.matrix.homeserver import ALICE, BOB, DIGEST, NOBODY, OWNER, STRANGER

STATE = "im.vector.modular.widgets"


@pytest.fixture
def web(chat):
    app = FastAPI()
    app.include_router(router)
    errors.install(app)
    return TestClient(app)


@pytest.fixture
def on(send):
    send(OWNER, "!incident set widgets on")


@pytest.fixture
def openid(requests_mock):
    """What the homeserver says about a proof. Proofs are named after people."""

    def answer(request, context):
        proof = request.qs["access_token"][0]
        if not proof.startswith("@"):
            context.status_code = 401
            return {"errcode": "M_UNKNOWN_TOKEN"}
        return {"sub": proof}

    requests_mock.get(
        "https://matrix.example.com/_matrix/federation/v1/openid/userinfo", json=answer
    )
    return requests_mock


def room_token(server, room: str) -> str:
    shown = [v for (kind, _), v in server.rooms[room].state.items() if kind == STATE]
    return re.search(r"token=(.+)$", shown[0]["url"])[1]


@pytest.fixture
def sign_in(web, server, openid):
    def sign_in(user: str, room: str = DIGEST, name="example.com", token=None):
        return web.post(
            "/widget/session",
            json={
                "token": token or room_token(server, room),
                "openid_token": user,
                "server_name": name,
            },
        )

    return sign_in


@pytest.fixture
def page(web, sign_in):
    """Someone looking at a widget."""

    def page(user: str, room: str = DIGEST):
        session = sign_in(user, room).json()["session"]
        headers = {"X-Widget-Session": session}

        def act(action, key=None, **fields):
            return web.post(
                "/widget/api/action",
                headers=headers | {"Idempotency-Key": key or uuid.uuid4().hex},
                json={"action": action, "fields": fields},
            )

        return lambda: web.get("/widget/api/state", headers=headers), act

    return page


# ── Off until an owner turns them on ──────────────────────────────────────────


def test_off_by_default(web, server, opened):
    incident = opened()
    for path in ("", "/widget.js", "/api/state"):
        assert web.get(f"/widget{path}").status_code == 404
    assert web.post("/widget/session", json={}).status_code == 404
    assert web.post("/widget/api/action", json={}).status_code == 404
    for room in (DIGEST, incident.channel_id):
        assert not [k for k in server.rooms[room].state if k[0] == STATE]


def test_only_on_matrix(web, on, monkeypatch):
    monkeypatch.setattr(settings, "platform", "slack")
    assert web.get("/widget").status_code == 404


def test_turning_them_on_and_off_changes_the_rooms(send, server, opened, web):
    before = opened()
    send(OWNER, "!incident set widgets on")
    after = opened()
    rooms = (DIGEST, before.channel_id, after.channel_id)
    for room in rooms:
        assert room_token(server, room)
    send(OWNER, "!incident set widgets off")
    for room in rooms:
        assert all(
            v == {} for (k, _), v in server.rooms[room].state.items() if k == STATE
        )


def test_the_page_itself_holds_nothing(web, on, opened):
    opened()
    page = web.get("/widget")
    assert "Checkout" not in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    script = web.get("/widget/widget.js").text
    assert "innerHTML" not in script and '"*"' not in script
    assert web.get("/widget/widget.html").status_code == 422


# ── Who is looking ────────────────────────────────────────────────────────────


def test_a_proof_from_another_server_is_not_even_checked(sign_in, on, openid):
    assert sign_in(ALICE, name="elsewhere.example").status_code == 403
    assert not openid.called


@pytest.mark.parametrize("proof", ["wrong", STRANGER, "@gone:example.com"])
def test_a_proof_must_name_someone_here(sign_in, on, proof):
    assert sign_in(proof).status_code == 403


def test_a_homeserver_that_does_not_answer_signs_nobody_in(sign_in, on, openid):
    openid.get(requests_mock_any(), exc=requests.ConnectTimeout)
    answer = sign_in(ALICE)
    assert answer.status_code == 403 and ALICE not in answer.text


def requests_mock_any():
    return re.compile("https://matrix.example.com/.*")


def test_a_made_up_room_token_is_refused(sign_in, on):
    forged = jwt.encode(
        {"aud": "widget-room", "room": DIGEST}, "guess" * 10, algorithm="HS256"
    )
    assert sign_in(ALICE, token=forged).status_code == 403


def test_a_room_token_is_not_a_session(web, server, on):
    token = room_token(server, DIGEST)
    for value in (token, "", "nonsense"):
        answer = web.get("/widget/api/state", headers={"X-Widget-Session": value})
        assert answer.status_code == 401


def test_a_session_expires(web, on):
    old = widgets._sign(
        "widget-session",
        room=DIGEST,
        sub=ALICE,
        exp=datetime.now(UTC) - timedelta(seconds=1),
    )
    answer = web.get("/widget/api/state", headers={"X-Widget-Session": old})
    assert answer.status_code == 401


def test_turning_widgets_off_ends_sessions(page, send, on):
    state, act = page(ALICE)
    assert state().status_code == 200
    send(OWNER, "!incident set widgets off")
    assert state().status_code == 404
    assert act("report", description="x").status_code == 404


def test_losing_access_takes_effect_at_once(page, send, on):
    state, act = page(BOB)
    send(OWNER, f"!incident access remove {BOB}")
    assert state().json() == {"page": "report"}
    answer = act("open", description="x", components="y")
    assert answer.status_code == 403


# ── What they can see and do ──────────────────────────────────────────────────


def test_someone_without_access_can_only_report(page, session, on, opened):
    incident = opened()
    state, act = page(NOBODY)
    assert state().json() == {"page": "report"}
    assert act("open", description="x", components="y").status_code == 403
    assert act("report", description="I cannot pay").status_code == 200
    [report] = session.exec(select(db.Report)).all()
    assert (report.reporter_id, report.via) == (NOBODY, "widget")

    state, act = page(NOBODY, incident.channel_id)
    assert state().status_code == 403 and "Checkout" not in state().text
    assert act("status", status="resolved").status_code == 403


def test_a_private_incident_is_hidden_from_other_managers(page, on, opened):
    room = opened(restricted=True).channel_id
    state, act = page(BOB, room)
    assert state().status_code == 404
    assert act("severity", severity="sev1").status_code == 404


def test_the_room_of_no_incident_shows_nothing(web, chat, on, sign_in, server):
    server.room("!other:example.com", {ALICE})
    token = widgets._sign("widget-room", room="!other:example.com")
    session = sign_in(ALICE, token=token).json()["session"]
    answer = web.get("/widget/api/state", headers={"X-Widget-Session": session})
    assert answer.status_code == 404


def test_managing_an_incident(page, session, on, opened):
    incident = opened()
    state, act = page(ALICE, incident.channel_id)
    assert act("join", role="scribe").status_code == 200
    assert act("severity", severity="sev1").status_code == 200
    assert act("workaround", text="Use the phone").status_code == 200
    assert act("status", status="nonsense").status_code == 422
    shown = state().json()
    assert shown["incident"]["severity"] == "sev1"
    assert shown["incident"]["workaround"] == "Use the phone"
    assert shown["incident"]["roles"] == [
        {"role": "scribe", "name": "Alice Ash", "me": True}
    ]
    assert [s["value"] for s in shown["options"]["severities"]] == list(
        settings.severities
    )
    assert act("leave", role="scribe").status_code == 200
    entries = queries.timeline(session, Actor.system("test"), incident.id)
    changed = next(e for e in entries if "severity was changed" in e.text)
    assert (changed.actor_id, changed.via) == (ALICE, "widget")


def test_a_page_cannot_reach_another_incident_or_person(page, session, on, opened):
    one, two = opened(), opened(description="Search is down")
    _, act = page(ALICE, one.channel_id)
    answer = act("severity", severity="sev1", incident_id=two.id)
    assert answer.status_code == 200
    assert session.get(db.IncidentRecord, two.id).severity != "sev1"
    act("join", role="scribe", user_id=BOB)
    [role] = queries.participants(session, Actor.system("test"), one.id)
    assert role.user_id == ALICE
    assert act("open", description="x", components="y").status_code == 422


def test_sending_twice_opens_one_incident(page, session, on):
    _, act = page(ALICE)
    for _ in range(2):
        answer = act("open", key="same-key-1", description="x", components="y")
        assert answer.status_code == 200
    assert len(session.exec(select(db.IncidentRecord)).all()) == 1
    assert act("open", key="short", description="x").status_code == 422


def test_importing_the_routes_does_not_load_matrix():
    import subprocess
    import sys

    code = (
        "import sys, incidentbot.api.routes.widget, incidentbot.addons.matrix, "
        "incidentbot.matrix, incidentbot.matrix.setup; assert 'nio' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
