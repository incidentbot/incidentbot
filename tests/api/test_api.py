"""The HTTP API: who gets in, what they see, and what happens to what they ask."""

import subprocess
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from incidentbot.addons import registry
from incidentbot.addons.base import Action, Addon, AddonConfig, Field
from incidentbot.api import door, errors
from incidentbot.api.main import create_app
from incidentbot.api.routes import v3
from incidentbot.chat import port
from incidentbot.core import commands as c
from incidentbot.core import extensions, policy, tokens
from incidentbot.core.clock import now
from incidentbot.core.extensions import OnCall
from incidentbot.core.policy import Client
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.api.conftest import BASE, turn
from tests.fake_chat import FakeChat
from tests.core.conftest import ALICE, BOB, OWNER
from tests.core.test_permissions import EXAMPLES


def error_code(response) -> str:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert body["error"]["message"]
    return body["error"]["code"]


# ── Getting in ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/api/v3/me", "/api/v3/nothing", "/api/v1", "/mcp"])
def test_what_is_off_does_not_seem_to_exist(web, token, path):
    turn(api_enabled=False, mcp_enabled=False)
    headers = {"Authorization": f"Bearer {token()}"}
    off = [web.get(path), web.get(path, headers=headers), web.post(path)]
    nothing = web.get("/nothing-here")
    assert {r.status_code for r in off} == {404}
    assert {r.text for r in off} == {nothing.text}
    assert "www-authenticate" not in off[0].headers


def test_api_and_mcp_are_separate_choices(web):
    turn(api_enabled=True, mcp_enabled=False)
    assert web.get("/api/v3/me").status_code == 401
    assert web.post("/mcp").status_code == 404
    turn(api_enabled=False, mcp_enabled=True)
    assert web.get("/api/v3/me").status_code == 404
    assert web.post("/mcp").status_code == 401


def test_health_needs_no_token(web, monkeypatch):
    turn(api_enabled=False, mcp_enabled=False)
    assert web.get("/health").json() == {"healthy": True}
    monkeypatch.setattr("incidentbot.api.main.db_verify", lambda: True)
    assert web.get("/ready").json() == {"ready": True}
    monkeypatch.setattr("incidentbot.api.main.db_verify", lambda: False)
    assert web.get("/ready").status_code == 503


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Bearer ", "Basic dTpw", "Bearer xyz", "Bearer ibt_wrong"],
)
@pytest.mark.parametrize("path", ["/api/v3/me", "/api/v3/incidents", "/mcp"])
def test_only_a_token_gets_in(web, header, path):
    headers = {} if header is None else {"Authorization": header}
    response = web.get(path, headers=headers)
    assert response.status_code == 401
    assert error_code(response) == "unauthenticated"
    assert response.headers["www-authenticate"].startswith("Bearer ")


def test_a_token_only_works_in_the_header(web, token):
    made = token()
    assert web.get(f"/api/v3/me?access_token={made}").status_code == 401
    assert web.get("/api/v3/me", headers={"X-Api-Key": made}).status_code == 401


def test_expired_and_revoked_tokens_stop_working(web, token, session):
    old = token(lifetime=timedelta(seconds=-1))
    revoked = token()
    row = tokens.find(session, revoked)
    row.revoked_at = now()
    session.add(row)
    session.commit()
    for made in (old, revoked):
        headers = {"Authorization": f"Bearer {made}"}
        assert web.get("/api/v3/me", headers=headers).status_code == 401


def test_wrong_tokens_are_slowed_down_but_good_ones_are_not(web, token):
    wrong = [
        web.get("/api/v3/me", headers={"Authorization": f"Bearer ibt_{n}"}).status_code
        for n in range(105)
    ]
    assert wrong == [401] * 100 + [429] * 5
    good = web.get("/api/v3/me", headers={"Authorization": f"Bearer {token()}"})
    assert good.status_code == 200


def test_a_limit_ends(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(door.time, "monotonic", lambda: clock[0])
    limit = door.Limit(2, 60)
    assert [limit.reached("a") for _ in range(3)] == [False, False, True]
    assert not limit.reached("b")
    clock[0] = 61
    assert not limit.reached("a")


def test_losing_access_ends_what_a_token_can_do(api, open_incident):
    incident_id = open_incident()
    assert api("GET", f"/incidents/{incident_id}").status_code == 200
    execute(
        c.RevokeAccess(subject_type="user", subject_id="U0ALICE", level="manager"),
        OWNER,
    )
    refused = api("GET", f"/incidents/{incident_id}")
    assert refused.status_code == 403
    assert error_code(refused) == "denied"


def test_people_who_left_and_guests_are_refused(api, open_incident):
    open_incident()
    for user in ("U0GONE", "U0GUEST", "U0EXT", "U0BOT", "U0NOBODY"):
        assert api("GET", "/incidents", user=user).status_code == 403
    for user in ("U0GONE", "U0GUEST", "U0EXT", "U0BOT"):
        report = api("POST", "/reports", user=user, json={"description": "Slow"})
        assert report.status_code == 403


def test_cross_origin_requests_need_a_configured_website(web, configure):
    asking = {"Origin": "https://status.example.com"}
    assert (
        "access-control-allow-origin" not in web.get("/health", headers=asking).headers
    )
    configure(CORS_ORIGINS="https://status.example.com")
    allowed = TestClient(create_app(), base_url=BASE).get("/health", headers=asking)
    assert allowed.headers["access-control-allow-origin"] == asking["Origin"]
    assert "access-control-allow-credentials" not in allowed.headers


def test_docs_are_off_unless_turned_on(web, configure):
    assert web.get("/api/v3/docs").status_code == 404
    assert web.get("/docs").status_code == 404
    configure(ENABLE_API_DOCS=True)
    shown = TestClient(create_app(), base_url=BASE)
    assert shown.get("/api/v3/docs").status_code == 200
    assert "/api/v3/incidents" in shown.get("/api/v3/openapi.json").json()["paths"]


# ── Writing ───────────────────────────────────────────────────────────────────

# These are refused at once when no add-on can do them.
NEEDS_ADDONS = {c.CreatePostmortem, c.SyncPostmortem, c.RunAddonAction}
_BY_COMMAND = {command: (method, path) for method, path, command, *_ in v3.WRITES}


def _send(api, command, incident_id, fields=None, **kwargs):
    method, path = _BY_COMMAND[command]
    fields = dict(EXAMPLES[command]) | (fields or {})
    in_path = {k: v for k, v in fields.items() if f"{{{k}}}" in path}
    body = {k: v for k, v in fields.items() if k not in in_path}
    path = path.format(incident_id=incident_id, **in_path)
    return api(method, path, json=body, **kwargs)


def test_there_is_a_route_for_what_clients_may_do_and_no_other():
    allowed = {k for k, rule in policy.RULES.items() if rule.client is not Client.DENY}
    assert set(_BY_COMMAND) == allowed
    assert not {c.ApproveProposal, c.EditProposal, c.DiscardProposal} & allowed


@pytest.mark.parametrize("command", _BY_COMMAND, ids=lambda k: k.__name__)
def test_a_write_does_what_the_table_says(command, api, open_incident):
    incident_id = open_incident()
    # So that every example is about something that is there.
    at = {"incident_id": incident_id}
    finding = c.AddTimelineEntry(**at, kind="finding", text="x")
    entry_id = execute(finding, ALICE).data["entry_id"]
    execute(c.SetReminder(**at, message="x", minutes=5), ALICE)
    execute(c.AssignRole(**at, role="scribe", user_id="U0BOB"), ALICE)
    execute(c.SubmitReport(description="x"), ALICE)
    key = api("GET", f"/incidents/{incident_id}/reminders").json()[-1]["key"]
    there = {
        c.SetCertainty: {"entry_id": entry_id},
        c.RemoveTimelineEntry: {"entry_id": entry_id},
        c.SnoozeReminder: {"key": key},
        c.StopReminder: {"key": key},
        c.AssignRole: {"role": "incident_commander", "user_id": "U0BOB"},
        c.RemoveRole: {"user_id": "U0BOB"},
    }
    response = _send(api, command, incident_id, there.get(command), user="U0OWNER")
    if command in NEEDS_ADDONS and response.status_code != 202:
        assert error_code(response) in {"not_found", "conflict", "invalid"}
        return
    if policy.RULES[command].client is Client.PROPOSE:
        assert (response.status_code, response.json()["status"]) == (202, "proposed")
        assert response.json()["proposal"]["proposal_id"]
    else:
        assert (response.status_code, response.json()["status"]) == (201, "done")


@pytest.mark.parametrize("command", _BY_COMMAND, ids=lambda k: k.__name__)
def test_a_write_needs_its_scope_and_the_access(command, api, open_incident):
    incident_id = open_incident()
    others = set(policy.SCOPES) - {policy.RULES[command].scope}
    assert _send(api, command, incident_id, scopes=tuple(others)).status_code == 403
    if policy.RULES[command].level > policy.Level.REPORTER:
        assert _send(api, command, incident_id, user="U0NOBODY").status_code == 403


def test_nobody_can_decide_a_proposal_here(api, open_incident):
    incident_id = open_incident()
    made = api("PUT", f"/incidents/{incident_id}/status", json={"status": "identified"})
    path = f"/proposals/{made.json()['proposal']['proposal_id']}"
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert api(method, path).status_code == 405
        for word in ("approve", "edit", "discard"):
            assert api(method, f"{path}/{word}").status_code == 404
    assert api("GET", path).json()["status"] == "pending"


def test_a_proposal_can_be_followed(api, open_incident):
    incident_id = open_incident()
    made = api(
        "PUT",
        f"/incidents/{incident_id}/status",
        json={"status": "identified", "reason": "The cause is known"},
    )
    proposal_id = made.json()["proposal"]["proposal_id"]
    waiting = api("GET", f"/proposals?incident_id={incident_id}").json()
    assert [p["id"] for p in waiting] == [proposal_id]
    assert waiting[0]["reason"] == "The cause is known"
    assert waiting[0]["details"] == {"status": "identified"}
    assert waiting[0]["proposed_by"]["client"] == "Sample client"
    assert api("GET", f"/incidents/{incident_id}").json()["status"] == "investigating"

    execute(c.ApproveProposal(proposal_id=proposal_id), BOB)
    decided = api("GET", f"/proposals/{proposal_id}").json()
    assert (decided["status"], decided["decided_by"]) == ("approved", "U0BOB")
    assert api("GET", f"/incidents/{incident_id}").json()["status"] == "identified"


def test_sending_a_write_again_changes_nothing(api, open_incident, session):
    incident_id = open_incident()
    before = len(session.exec(select(db.IncidentEvent)).all())
    path, sent = f"/incidents/{incident_id}/timeline", {"text": "Restarted a worker"}
    headers = {"Idempotency-Key": "one"}
    first = api("POST", path, json=sent, headers=headers)
    again = api("POST", path, json=sent, headers=headers)
    assert first.json() == again.json()
    assert "idempotent-replayed" not in first.headers
    assert again.headers["idempotent-replayed"] == "true"
    session.expire_all()
    assert len(session.exec(select(db.IncidentEvent)).all()) == before + 1
    other = api("POST", path, json={"text": "Something else"}, headers=headers)
    assert other.status_code == 409


# ── Reading ───────────────────────────────────────────────────────────────────


def test_me(api):
    me = api("GET", "/me", scopes=(policy.READ,)).json()
    assert me == {
        "user_id": "U0ALICE",
        "name": "Alice Ash",
        "access": "manager",
        "client": "Sample client",
        "scopes": [policy.READ],
    }


def test_an_incident_in_full(api, open_incident):
    incident_id = open_incident(workaround="Use the old page", release="Bob")
    execute(
        c.AssignRole(incident_id=incident_id, role="scribe", user_id="U0BOB"), ALICE
    )
    found = api("GET", f"/incidents/{incident_id}").json()
    assert found["description"] == "Checkout is slow"
    assert found["workaround"]["text"] == "Use the old page"
    assert found["contacts"]["release"] == "Bob"
    assert found["created_by"]["user_id"] == "U0ALICE"
    assert [r["user_id"] for r in found["roles"] if r["role"] == "scribe"] == ["U0BOB"]
    assert datetime.fromisoformat(found["created_at"]).utcoffset() == timedelta(0)
    assert abs(datetime.fromisoformat(found["created_at"]) - now()) < timedelta(hours=1)


def test_finding_incidents(api, open_incident):
    ids = [open_incident(description=f"Sample {n}") for n in range(3)]
    execute(c.SetStatus(incident_id=ids[0], status="resolved"), ALICE)

    def find(query):
        return api("GET", f"/incidents{query}").json()

    assert [i["id"] for i in find("")["incidents"]] == ids[::-1]
    assert [i["id"] for i in find("?state=resolved")["incidents"]] == ids[:1]
    assert [i["id"] for i in find("?state=open&search=sample+1")["incidents"]] == [
        ids[1]
    ]
    first = find("?limit=2")
    rest = find(f"?limit=2&cursor={first['next_cursor']}")
    assert [i["id"] for i in first["incidents"] + rest["incidents"]] == ids[::-1]
    assert rest["next_cursor"] is None


def test_private_incidents_look_like_missing_ones(api, open_incident):
    hidden = open_incident(restricted=True)
    missing = api("GET", "/incidents/9999", user="U0BOB")
    for path in ("", "/timeline", "/roles", "/reminders", "/actions"):
        response = api("GET", f"/incidents/{hidden}{path}", user="U0BOB")
        assert response.status_code == 404
        assert error_code(response) == "not_found"
    assert api("GET", f"/incidents/{hidden}", user="U0BOB").text == missing.text
    assert api("GET", "/incidents", user="U0BOB").json()["incidents"] == []
    note = {"text": "x"}
    path = f"/incidents/{hidden}/timeline"
    assert api("POST", path, user="U0BOB", json=note).status_code == 404
    assert api("GET", f"/incidents/{hidden}").status_code == 200


def test_a_report_does_not_give_away_a_private_incident(api, open_incident):
    sent = api("POST", "/reports", user="U0NOBODY", json={"description": "Slow"})
    report_id = sent.json()["result"]["report_id"]
    open_incident(restricted=True, report_id=report_id)
    for user in ("U0NOBODY", "U0BOB"):
        assert (
            api("GET", f"/reports/{report_id}", user=user).json()["incident_id"] is None
        )
    assert api("GET", f"/reports/{report_id}").json()["incident_id"]


def test_a_reporter_sees_only_their_own_report(api, open_incident):
    mine = api("POST", "/reports", user="U0NOBODY", json={"description": "Slow"})
    other = api("POST", "/reports", json={"description": "Also slow"})
    mine, other = (r.json()["result"]["report_id"] for r in (mine, other))
    assert api("GET", f"/reports/{mine}", user="U0NOBODY").status_code == 200
    assert api("GET", f"/reports/{other}", user="U0NOBODY").status_code in (403, 404)
    assert api("GET", "/reports", user="U0NOBODY").status_code == 403
    assert len(api("GET", "/reports").json()) == 2


@pytest.mark.parametrize("path", ["/services", "/metrics", "/proposals", "/options"])
def test_the_rest_can_be_read(api, open_incident, path):
    open_incident()
    assert api("GET", path).status_code == 200


def test_nothing_internal_is_shown(api, open_incident):
    incident_id = open_incident()
    shown = api("GET", f"/incidents/{incident_id}").text
    shown += api("GET", f"/incidents/{incident_id}/timeline").text
    for internal in ("message_ts", "digest", "fingerprint", "token", "dedupe"):
        assert internal not in shown


class Pager(Addon):
    name, title = "pager", "Pager"

    def on_call(self):
        return [OnCall("Ops", 1, "Dana")]

    def actions(self):
        def form(incident):
            teams = [("a", "Team A")] if incident else []
            return [Field("team", "Team", kind="choice", choices=teams)]

        return [
            Action("page", "Page", "page a team", run=None, form=form),
            Action("other", "Other", "x", run=None, hidden=True),
        ]


def test_addon_actions_are_listed_and_wait_for_a_person(
    api, open_incident, monkeypatch
):
    addons = registry.Registry()
    addons.addons["pager"] = Pager(AddonConfig(enabled=True))
    monkeypatch.setattr(registry, "_registry", addons)
    monkeypatch.setattr(extensions, "_extensions", addons)
    path = f"/incidents/{open_incident()}/actions"
    (listed,) = api("GET", path).json()
    assert (listed["addon"], listed["action"]) == ("pager", "page")
    assert listed["params"][0]["choices"] == []  # that takes a call to the pager
    form = api("GET", f"{path}/pager/page").json()
    assert form["params"][0]["choices"] == [{"value": "a", "label": "Team A"}]
    asked = api("POST", f"{path}/pager/page", json={"params": {"team": "a"}})
    assert asked.status_code == 202
    wrong = api("POST", f"{path}/pager/page", json={"params": {}})
    assert error_code(wrong) == "invalid"
    assert error_code(api("POST", f"{path}/pager/nope")) == "not_found"
    # Nothing to fill in for what is not offered, does not exist or is not theirs.
    assert api("GET", f"{path}/pager/other").status_code == 409
    assert api("GET", f"{path}/pager/nope").status_code == 404
    assert api("GET", f"{path}/pager/page", user="U0NOBODY").status_code == 403


def test_a_form_says_when_the_other_service_is_down_or_not_for_you(
    api, open_incident, monkeypatch
):
    class Broken(Pager):
        def actions(self):
            def form(incident):
                raise ConnectionError("pager.example.com timed out")

            return [Action("page", "Page", "page a team", run=None, form=form)]

    broken = Broken(AddonConfig(enabled=True))
    monkeypatch.setattr(registry, "_registry", registry.Registry())
    registry.current().addons["pager"] = broken
    path = f"/incidents/{open_incident()}/actions/pager/page"
    down = api("GET", path)
    assert down.status_code == 503
    assert "did not answer" in down.text and "example.com" not in down.text
    monkeypatch.setattr(port, "_chat", FakeChat())  # where nobody is in a group
    broken.allowed_groups = lambda: ["pagers"]
    assert api("GET", path).status_code == 403


# ── Errors ────────────────────────────────────────────────────────────────────


def test_every_error_has_one_shape(api, web, open_incident, monkeypatch):
    incident_id = open_incident()
    path = f"/incidents/{incident_id}"
    assert error_code(api("GET", "/nothing")) == "not_found"
    assert error_code(api("DELETE", path)) == "method_not_allowed"
    assert error_code(api("GET", "/incidents/abc")) == "invalid"
    assert (
        error_code(api("PUT", f"{path}/status", json={"status": "nope"})) == "invalid"
    )
    assert error_code(api("PUT", f"{path}/status", json={"nope": 1})) == "invalid"
    assert error_code(api("PUT", f"{path}/status")) == "invalid"
    odd = api("POST", f"{path}/timeline", json={"text": "x", "certainty": "confirmed"})
    assert error_code(odd) == "invalid"
    broken = api(
        "PUT",
        f"{path}/status",
        content="{",
        headers={"Content-Type": "application/json"},
    )
    assert error_code(broken) == "invalid"

    def fail(*_, **__):
        raise RuntimeError("a secret detail")

    monkeypatch.setattr(v3.queries, "metrics", fail)
    failed = api("GET", "/metrics")
    assert (failed.status_code, error_code(failed)) == (500, "error")
    assert "secret" not in failed.text


def test_what_was_sent_is_not_repeated_in_an_error(api):
    refused = api("POST", "/reports", json={"description": ["pasted-secret"]})
    assert refused.status_code == 422
    assert "pasted-secret" not in refused.text


def test_a_huge_request_is_refused(api):
    long = {"description": "x" * (door.MAX_BODY + 1)}
    refused = api("POST", "/reports", json=long)
    assert (refused.status_code, error_code(refused)) == (413, "too_large")


def test_every_kind_of_refusal_has_a_status():
    def kinds(kind):
        return {kind.code}.union(*map(kinds, kind.__subclasses__()))

    from incidentbot.core.errors import CoreError

    assert kinds(CoreError) - {CoreError.code} <= set(errors.STATUS)


def test_it_starts_without_the_mcp_package():
    code = (
        "import sys, importlib.util as u\n"
        "real = u.find_spec\n"
        "u.find_spec = lambda n, *a: None if n == 'mcp' else real(n, *a)\n"
        "from incidentbot.api.main import app\n"
        "assert 'mcp' not in sys.modules\n"
        "assert app.openapi()['paths']\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# ── Input nobody should send ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "incidents?cursor=²",
        "incidents?cursor=abc",
        "incidents?cursor=99999999999999999999",
        "incidents?service_id=99999999999999999999",
        "incidents/99999999999999999999",
        "reports/99999999999999999999",
    ],
)
def test_strange_values_are_refused_politely(web, token, path):
    answer = web.get(f"/api/v3/{path}", headers={"Authorization": f"Bearer {token()}"})
    assert answer.status_code == 422, answer.text


def test_limits_can_count_callers_behind_a_proxy(configure):
    from incidentbot.api import main

    seen = []

    async def app(scope, receive, send):
        seen.append(scope["client"][0])

    async def call(client):
        scope = {
            "type": "http",
            "client": (client, 1),
            "headers": [(b"x-forwarded-for", b"203.0.113.9")],
        }
        await main.behind_proxies(app)(scope, None, None)

    import asyncio

    asyncio.run(call("10.0.0.5"))
    configure(TRUSTED_PROXIES="10.0.0.5")
    asyncio.run(call("10.0.0.5"))
    asyncio.run(call("198.51.100.7"))  # not a proxy we know
    assert seen == ["10.0.0.5", "203.0.113.9", "198.51.100.7"]


def test_who_is_on_call(api, monkeypatch):
    assert api("GET", "/on-call").status_code == 404
    pager = Pager(AddonConfig(enabled=True))
    monkeypatch.setattr(registry, "_registry", registry.Registry())
    registry.current().addons["pager"] = pager
    monkeypatch.setattr(extensions, "_extensions", registry.current())
    assert api("GET", "/on-call").json() == [
        {"team": "Ops", "level": 1, "person": "Dana"}
    ]
    assert api("GET", "/on-call", user="U0NOBODY").status_code == 403
    pager.on_call = lambda: 1 / 0
    assert api("GET", "/on-call").status_code == 503
