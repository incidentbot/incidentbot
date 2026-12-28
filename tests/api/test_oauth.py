"""Signing in, with a made-up Slack."""

import base64
import hashlib
import re
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from incidentbot.api import oauth
from incidentbot.api.main import create_app
from incidentbot.core import commands as c
from incidentbot.core import policy, queries, tokens
from incidentbot.core.clock import now
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.api.conftest import BASE, turn
from tests.core.conftest import ALICE

BACK = "http://127.0.0.1:8123/callback"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .rstrip(b"=")
    .decode()
)


class FakeSlack:
    """Answers the code with whoever is signed in to Slack."""

    def __init__(self):
        self.user, self.claims, self.nonce = "U0ALICE", {}, None

    def openid_connect_token(self, **sent):
        assert sent["redirect_uri"] == f"{BASE}/oauth/slack/callback"
        claims = {
            "iss": "https://slack.com",
            "aud": "sample-client-id",
            "exp": time.time() + 300,
            "nonce": self.nonce,
            "https://slack.com/team_id": "T0SAMPLE",
            "https://slack.com/user_id": self.user,
        } | self.claims
        claims = {k: v for k, v in claims.items() if v is not None}
        return {"id_token": jwt.encode(claims, "k" * 32, "HS256")}


@pytest.fixture
def slack(monkeypatch):
    fake = FakeSlack()
    monkeypatch.setattr(oauth, "WebClient", lambda: fake)
    monkeypatch.setattr(oauth, "_team", lambda: "T0SAMPLE")
    for name in ("registrations", "all_registrations", "logins"):
        limit = getattr(oauth, name)
        monkeypatch.setattr(oauth, name, oauth.Limit(limit.times, limit.seconds))
    return fake


@pytest.fixture
def site(workspace, configure, slack):
    configure(
        PUBLIC_URL=BASE,
        SLACK_CLIENT_ID="sample-client-id",
        SLACK_CLIENT_SECRET="sample-client-secret",
        SECRET_KEY="sample-key",
    )
    turn(api_enabled=True, mcp_enabled=True)

    def browser():
        return TestClient(app, base_url=BASE, follow_redirects=False)

    app = create_app()
    return browser


def register(web, **changes):
    sent = {
        "client_name": "Sample editor",
        "redirect_uris": [BACK],
        "token_endpoint_auth_method": "none",
    } | changes
    return web.post("/register", json=sent)


def query(response) -> dict[str, str]:
    location = urlsplit(response.headers["location"])
    return {k: v[0] for k, v in parse_qs(location.query).items()}


def authorize(web, client_id, **changes):
    sent = {
        "client_id": client_id,
        "redirect_uri": BACK,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "from-the-client",
        "resource": f"{BASE}/mcp",
    } | changes
    return web.get("/authorize", params={k: v for k, v in sent.items() if v})


def consent(web, response, answer="yes"):
    page = web.get(response.headers["location"])
    form = dict(re.findall(r"name=(login|key) value='([^']*)'", page.text))
    return page, web.post("/oauth/consent", data=form | {"answer": answer})


def sign_in(web, slack, client_id, **changes):
    """Everything up to the way back to the client."""
    _, to_slack = consent(web, authorize(web, client_id, **changes))
    asked = query(to_slack)
    slack.nonce = slack.nonce or asked["nonce"]
    back = web.get(
        "/oauth/slack/callback", params={"code": "slack-code", "state": asked["state"]}
    )
    slack.nonce = None
    return back


def exchange(web, client_id, code, **changes):
    sent = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": BACK,
        "code_verifier": VERIFIER,
    } | changes
    return web.post("/token", data=sent)


def refresh(web, client_id, refresh_token, **changes):
    sent = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    } | changes
    return web.post("/token", data=sent)


def me(web, answer):
    headers = {"Authorization": f"Bearer {answer['access_token']}"}
    return web.get("/api/v3/me", headers=headers)


@pytest.fixture
def signed_in(site, slack):
    web = site()
    client_id = register(web).json()["client_id"]
    code = query(sign_in(web, slack, client_id))["code"]
    return web, client_id, exchange(web, client_id, code).json()


def test_a_client_finds_its_way(site):
    web = site()
    refused = web.post("/mcp")
    where = re.search(
        r'resource_metadata="([^"]+)"', refused.headers["www-authenticate"]
    )
    resource = web.get(where[1]).json()
    assert resource["resource"] == f"{BASE}/mcp"
    server = web.get("/.well-known/oauth-authorization-server").json()
    assert resource["authorization_servers"] == [server["issuer"]] == [BASE]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["authorization_response_iss_parameter_supported"] is True


def test_signing_in(site, slack, session):
    web = site()
    client_id = register(web).json()["client_id"]
    page, to_slack = consent(web, authorize(web, client_id))
    assert "Sample editor" in page.text and "127.0.0.1:8123" in page.text
    for words in policy.SCOPES.values():
        assert words in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    cookie = page.headers["set-cookie"].lower()
    assert all(x in cookie for x in ("httponly", "secure", "samesite=lax"))

    assert to_slack.headers["location"].startswith(
        "https://slack.com/openid/connect/authorize?"
    )
    asked = query(to_slack)
    assert (asked["scope"], asked["team"]) == ("openid", "T0SAMPLE")
    slack.nonce = asked["nonce"]
    back = web.get(
        "/oauth/slack/callback", params={"code": "x", "state": asked["state"]}
    )
    assert back.headers["location"].startswith(BACK)
    returned = query(back)
    assert (returned["state"], returned["iss"]) == ("from-the-client", BASE)

    answer = exchange(web, client_id, returned["code"]).json()
    assert answer["expires_in"] <= 3600
    shown = me(web, answer).json()
    assert (shown["user_id"], shown["client"]) == ("U0ALICE", "Sample editor")
    assert set(shown["scopes"]) == set(policy.SCOPES)

    # Nothing that works is stored as it is.
    kept = " ".join(f"{r.key} {r.data}" for r in session.exec(select(db.OAuthRecord)))
    for secret in (answer["access_token"], answer["refresh_token"], returned["code"]):
        assert secret not in kept


def test_a_person_can_say_no(site):
    web = site()
    client_id = register(web).json()["client_id"]
    _, back = consent(web, authorize(web, client_id), answer="no")
    assert back.headers["location"].startswith(BACK)
    assert query(back)["error"] == "access_denied"


def test_the_name_a_client_gives_cannot_change_the_page(site):
    web = site()
    name = "<script>alert(1)</script>"
    client_id = register(web, client_name=name).json()["client_id"]
    page = web.get(authorize(web, client_id).headers["location"])
    assert "<script" not in page.text and "&lt;script" in page.text


def test_a_link_from_someone_else_does_not_work(site, slack):
    attacker, victim = site(), site()
    client_id = register(attacker).json()["client_id"]
    # The attacker agrees, and sends the rest of the way to the victim.
    _, to_slack = consent(attacker, authorize(attacker, client_id))
    asked = query(to_slack)
    slack.nonce = asked["nonce"]
    sent = {"code": "x", "state": asked["state"]}
    assert victim.get("/oauth/slack/callback", params=sent).status_code == 400

    # The attacker's own form is worth nothing in another browser either.
    page = attacker.get(authorize(attacker, client_id).headers["location"])
    form = dict(re.findall(r"name=(login|key) value='([^']*)'", page.text))
    victim.get(authorize(victim, client_id).headers["location"])  # has a cookie
    refused = victim.post("/oauth/consent", data=form | {"answer": "yes"})
    assert refused.status_code == 400


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://evil.example.net"},
        {"aud": "another-app"},
        {"exp": 1},
        {"nonce": "another"},
        {"nonce": None},
        {"https://slack.com/team_id": "T0OTHER"},
        {"https://slack.com/team_id": None},
        {"https://slack.com/user_id": None},
    ],
    ids=str,
)
def test_what_slack_says_is_checked(site, slack, claims):
    web = site()
    client_id = register(web).json()["client_id"]
    slack.claims = claims
    refused = sign_in(web, slack, client_id)
    assert refused.status_code == 403
    assert "location" not in refused.headers


@pytest.mark.parametrize("user", ["U0GUEST", "U0EXT", "U0GONE", "U0BOT", "U0UNKNOWN"])
def test_people_who_may_not_use_the_bot_are_refused(site, slack, user):
    web = site()
    client_id = register(web).json()["client_id"]
    slack.user = user
    assert sign_in(web, slack, client_id).status_code == 403


def test_someone_without_access_can_only_report(site, slack):
    web = site()
    client_id = register(web).json()["client_id"]
    slack.user = "U0NOBODY"
    code = query(sign_in(web, slack, client_id))["code"]
    assert exchange(web, client_id, code).json()["scope"] == policy.REPORT
    asked = {"scope": f"{policy.READ} {policy.WRITE}"}
    assert sign_in(web, slack, client_id, **asked).status_code == 403


def test_a_state_works_once(site, slack):
    web = site()
    client_id = register(web).json()["client_id"]
    _, to_slack = consent(web, authorize(web, client_id))
    asked = query(to_slack)
    slack.nonce = asked["nonce"]
    sent = {"code": "x", "state": asked["state"]}
    assert web.get("/oauth/slack/callback", params=sent).status_code == 303
    assert web.get("/oauth/slack/callback", params=sent).status_code == 400


@pytest.mark.parametrize(
    "uris",
    [
        ["http://example.net/callback"],
        ["https://user:pass@example.net/callback"],
        ["https://example.net/callback#part"],
        ["javascript:alert(1)"],
        ["editor://callback"],
        [BACK] * 11,
        [],
    ],
    ids=str,
)
def test_where_a_client_may_send_people(site, uris):
    refused = register(site(), redirect_uris=uris)
    assert refused.status_code == 400
    assert register(site(), redirect_uris=["https://example.net/back"]).is_success


def test_the_way_back_must_be_registered(site):
    web = site()
    client_id = register(web).json()["client_id"]
    for uri in (BACK + "/more", "https://evil.example.net/callback"):
        refused = authorize(web, client_id, redirect_uri=uri)
        assert refused.status_code == 400
        assert "location" not in refused.headers


@pytest.mark.parametrize(
    "changes",
    [
        {"resource": "https://another.example.net/mcp"},
        {"scope": "everything"},
        {"code_challenge": None},
        {"code_challenge_method": "plain"},
    ],
    ids=str,
)
def test_a_wrong_request_goes_nowhere(site, changes):
    web = site()
    client_id = register(web).json()["client_id"]
    response = authorize(web, client_id, **changes)
    assert response.status_code == 400 or "error" in query(response)


def test_registering_is_limited(site):
    web = site()
    answers = [register(web).status_code for _ in range(21)]
    assert answers == [201] * 20 + [429]


def test_a_code_needs_its_verifier_and_its_client(site, slack):
    web = site()
    client_id, other = (register(web).json()["client_id"] for _ in range(2))
    code = query(sign_in(web, slack, client_id))["code"]
    assert exchange(web, client_id, code, code_verifier="w" * 64).status_code == 400
    assert exchange(web, other, code).status_code == 400
    assert exchange(web, client_id, code, redirect_uri=BACK + "x").status_code == 400
    assert exchange(web, client_id, code).status_code == 200


def test_a_code_that_comes_back_ends_the_sign_in(site, slack):
    web = site()
    client_id = register(web).json()["client_id"]
    code = query(sign_in(web, slack, client_id))["code"]
    answer = exchange(web, client_id, code).json()
    assert me(web, answer).status_code == 200
    assert exchange(web, client_id, code).status_code == 400
    assert me(web, answer).status_code == 401


def test_refreshing_replaces_both_tokens(signed_in, session):
    web, client_id, first = signed_in
    second = refresh(web, client_id, first["refresh_token"]).json()
    assert me(web, first).status_code == 401
    assert me(web, second).status_code == 200
    assert len(session.exec(select(db.ApiToken)).all()) == 1


def test_a_refresh_can_only_ask_for_less(signed_in):
    web, client_id, answer = signed_in
    less = refresh(web, client_id, answer["refresh_token"], scope=policy.READ).json()
    assert less["scope"] == policy.READ
    more = refresh(web, client_id, less["refresh_token"], scope=" ".join(policy.SCOPES))
    assert more.status_code == 400


def test_a_refresh_token_that_comes_back_ends_the_sign_in(signed_in):
    web, client_id, first = signed_in
    second = refresh(web, client_id, first["refresh_token"]).json()
    assert refresh(web, client_id, first["refresh_token"]).status_code == 400
    assert me(web, second).status_code == 401
    assert refresh(web, client_id, second["refresh_token"]).status_code == 400


def test_a_person_can_see_and_end_a_sign_in(signed_in, session):
    web, client_id, answer = signed_in
    (row,) = queries.tokens(session, ALICE)
    assert (row.kind, row.client_name) == ("oauth", "Sample editor")
    execute(c.RevokeToken(token_id=str(row.id)), ALICE)
    assert me(web, answer).status_code == 401
    assert refresh(web, client_id, answer["refresh_token"]).status_code == 400


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_a_client_can_end_its_own_sign_in(signed_in, which):
    web, client_id, answer = signed_in
    other = register(web).json()["client_id"]
    sent = {"token": answer[which], "client_secret": ""}
    web.post("/revoke", data=sent | {"client_id": other})
    assert me(web, answer).status_code == 200
    assert web.post("/revoke", data=sent | {"client_id": client_id}).is_success
    assert me(web, answer).status_code == 401
    assert refresh(web, client_id, answer["refresh_token"]).status_code == 400


def test_a_sign_in_does_not_last_for_ever(signed_in, session):
    web, client_id, answer = signed_in
    row = session.exec(select(db.ApiToken)).one()
    row.created_at = now() - oauth.SIGN_IN_TIME
    session.add(row)
    session.commit()
    assert refresh(web, client_id, answer["refresh_token"]).status_code == 400


def test_cleaning_up(signed_in, session):
    web, _, answer = signed_in
    for record in session.exec(select(db.OAuthRecord)):
        if record.kind == "spent":
            record.expires_at = now() - timedelta(seconds=1)
            session.add(record)
    session.commit()
    oauth.clean_up()
    session.expire_all()
    kinds = {r.kind for r in session.exec(select(db.OAuthRecord))}
    assert kinds == {"client", "refresh"}
    assert me(web, answer).status_code == 200

    row = tokens.find(session, answer["access_token"])
    row.expires_at = now() - oauth.REFRESH_TIME - timedelta(days=1)
    session.add(row)
    session.commit()
    oauth.clean_up()
    session.expire_all()
    assert queries.tokens(session, ALICE) == []


SIGN_IN_PATHS = (
    "/authorize",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource/mcp",
    "/oauth/consent",
)


@pytest.mark.parametrize("path", SIGN_IN_PATHS)
def test_sign_in_is_not_there_when_it_is_not_set_up(web, path):
    assert web.get(path).status_code == 404


@pytest.mark.parametrize("path", SIGN_IN_PATHS)
def test_sign_in_is_not_there_when_it_is_turned_off(site, path):
    assert site().get(path).status_code != 404
    turn(api_enabled=False, mcp_enabled=False)
    assert site().get(path).status_code == 404
