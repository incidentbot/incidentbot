from urllib.parse import parse_qs

import pytest
import requests

from incidentbot.addons import atlassian, registry
from tests.addons.samples import ATLASSIAN

CLOUD_ID = "12345678-1234-5678-1234-567812345678"
TOKENS = "https://auth.atlassian.com/oauth/token"
GATEWAY = "https://api.atlassian.com/ex/jira/" + CLOUD_ID
OAUTH = {
    "ATLASSIAN_API_URL": "https://example.atlassian.net",
    "ATLASSIAN_CLOUD_ID": CLOUD_ID,
    "ATLASSIAN_CLIENT_ID": "client",
    "ATLASSIAN_CLIENT_SECRET": "secret",
}


@pytest.fixture
def env(monkeypatch):
    atlassian._oauth_auth.cache_clear()

    def build(values: dict[str, str]) -> atlassian.AtlassianEnv:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        return atlassian.AtlassianEnv()

    return build


def test_basic_auth_uses_the_site(env, requests_mock):
    requests_mock.get("https://example.atlassian.net/rest/api/2/project/A", json={})
    env(ATLASSIAN).client("jira").get("rest/api/2/project/A")
    assert requests_mock.last_request.headers["Authorization"].startswith("Basic ")


def test_a_cloud_id_uses_the_gateway(env, requests_mock):
    requests_mock.get(f"{GATEWAY}/rest/api/2/project/A", json={})
    settings = env(ATLASSIAN | {"ATLASSIAN_CLOUD_ID": CLOUD_ID})
    settings.client("jira").get("rest/api/2/project/A")
    assert settings.site == "https://example.atlassian.net"


def test_oauth_is_shared_and_renewed_before_it_expires(env, requests_mock, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(atlassian, "monotonic", lambda: clock[0])
    answers = [
        {"json": {"access_token": t, "expires_in": 3600, "token_type": "Bearer"}}
        for t in ("first", "second")
    ]
    tokens = requests_mock.post(TOKENS, answers)
    requests_mock.get(f"{GATEWAY}/x", json={})
    settings = env(OAUTH)

    def used() -> str:
        settings.client("jira").get("x")
        return requests_mock.last_request.headers["Authorization"]

    assert [used(), used()] == ["Bearer first"] * 2
    assert parse_qs(tokens.last_request.text)["grant_type"] == ["client_credentials"]
    clock[0] += 3571
    assert used() == "Bearer second"


@pytest.mark.parametrize(
    "answer",
    [
        {"status_code": 401, "text": "secret"},
        {"exc": requests.ConnectTimeout("secret")},
        {"json": {}},
        {"json": {"access_token": "x\ny", "expires_in": 60, "token_type": "Bearer"}},
        {"json": {"access_token": "x", "expires_in": True, "token_type": "Bearer"}},
        {"json": {"access_token": "x", "expires_in": 60, "token_type": "mac"}},
    ],
)
def test_oauth_fails_closed_without_giving_away_the_answer(env, requests_mock, answer):
    requests_mock.post(TOKENS, **answer)
    with pytest.raises(RuntimeError) as error:
        env(OAUTH).client("jira").get("x")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("url", ["http://api.atlassian.com/x", "https://example.com/x"])
def test_oauth_tokens_only_go_to_the_gateway(requests_mock, url):
    requests_mock.get(url)
    with pytest.raises(ValueError, match="gateway"):
        requests.get(url, auth=atlassian.AtlassianOAuth("a", "b"), timeout=1)
    assert not requests_mock.called


@pytest.mark.parametrize("gone", ["ATLASSIAN_CLIENT_SECRET", "ATLASSIAN_CLOUD_ID"])
def test_oauth_needs_all_its_settings(env, gone):
    assert env({k: v for k, v in OAUTH.items() if k != gone}).missing() == [gone]


def test_a_malformed_cloud_id_is_reported(monkeypatch):
    for name, value in (ATLASSIAN | {"ATLASSIAN_CLOUD_ID": "nope"}).items():
        monkeypatch.setenv(name, value)
    loaded = registry.Registry()
    loaded.load({"jira": {"enabled": True, "project": "OPS"}})
    assert "ATLASSIAN_CLOUD_ID" in loaded.problems["jira"][0].what
