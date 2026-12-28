import base64
import hashlib
import hmac

import pytest

from incidentbot.addons import registry
from incidentbot.addons.webhooks import sign
from incidentbot.core import commands as c
from incidentbot.core.service import execute
from tests.addons.samples import SAMPLES
from tests.chat.conftest import delivery_to, retry
from tests.core.conftest import ALICE, OWNER

URL = "https://hooks.example.com/in"
SECRET = SAMPLES["webhooks"][1]["WEBHOOK_SECRET"]


def choose(**changes):
    execute(c.ChangePreferences(changes=changes), OWNER)


@pytest.fixture
def hook(turn_on, requests_mock):
    turn_on({"webhooks": SAMPLES["webhooks"][0]}, SAMPLES["webhooks"][1])
    return requests_mock.post(URL)


def heard(hook) -> list[str]:
    return [r.json()["type"] for r in hook.request_history]


def test_nothing_is_sent_until_an_owner_turns_it_on(hook, open_incident):
    open_incident()
    assert not hook.called


def test_events_are_signed_and_carry_the_incident(hook, open_incident):
    choose(webhooks_enabled=True)
    incident = open_incident()
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    assert heard(hook) == ["incident.opened", "incident.status_changed"]
    request = hook.last_request
    body = request.json()
    assert body["data"]["incident"]["slug"] == incident.slug
    assert body["data"]["incident"]["is_resolved"] is True
    assert body["data"]["change"]["to"] == "resolved"
    assert body["actor"]["user_id"] == "U0ALICE"
    signed = ".".join(
        [
            request.headers["webhook-id"],
            request.headers["webhook-timestamp"],
            request.body.decode(),
        ]
    )
    digest = hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).digest()
    expected = "v1," + base64.b64encode(digest).decode()
    assert request.headers["webhook-signature"] == expected


def test_the_signature_matches_the_published_example():
    # From the Standard Webhooks specification.
    assert (
        sign(
            "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
            "msg_p5jXN8AQM9LWM0D4loKWxJek",
            1614265330,
            b'{"test": 2432232314}',
        )
        == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    )


def test_timeline_entries_come_with_their_text(hook, open_incident):
    choose(webhooks_enabled=True)
    entry = c.AddTimelineEntry(
        incident_id=open_incident().id,
        kind="finding",
        text="Pool was full",
        certainty="confirmed",
    )
    execute(entry, ALICE)
    sent = hook.last_request.json()["data"]["change"]["entry"]
    assert (sent["text"], sent["certainty"]) == ("Pool was full", "confirmed")


@pytest.mark.parametrize(
    ("kind", "switch"),
    [
        ({"restricted": True}, "webhooks_include_restricted"),
        ({"is_security_incident": True}, "webhooks_include_security"),
    ],
)
def test_private_incidents_stay_out_by_default(hook, open_incident, kind, switch):
    choose(webhooks_enabled=True)
    open_incident(**kind)
    assert not hook.called
    choose(**{switch: True})
    open_incident(**kind)
    assert heard(hook) == ["incident.opened"]


def test_a_retry_has_the_same_id_and_skips_who_has_it(
    turn_on, open_incident, requests_mock
):
    other = "https://other.example.com/in"
    endpoints = [{"name": "a", "url": URL}, {"name": "b", "url": other}]
    turn_on({"webhooks": {"endpoints": endpoints}}, SAMPLES["webhooks"][1])
    choose(webhooks_enabled=True)
    first = requests_mock.post(URL)
    second = requests_mock.post(other, [{"status_code": 500}, {"status_code": 204}])
    open_incident()
    retry()
    assert first.call_count == 1
    ids = [r.headers["webhook-id"] for r in second.request_history]
    assert len(ids) == 2 and len(set(ids)) == 1


def test_only_the_chosen_events(turn_on, open_incident, requests_mock):
    endpoint = {"name": "a", "url": URL, "events": ["incident.severity_changed"]}
    turn_on({"webhooks": {"endpoints": [endpoint]}}, SAMPLES["webhooks"][1])
    choose(webhooks_enabled=True)
    hook = requests_mock.post(URL)
    incident = open_incident()
    execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    assert heard(hook) == ["incident.severity_changed"]


def test_redirects_are_not_followed(turn_on, open_incident, requests_mock):
    turn_on({"webhooks": SAMPLES["webhooks"][0]}, SAMPLES["webhooks"][1])
    choose(webhooks_enabled=True)
    elsewhere = requests_mock.post("https://evil.example/")
    requests_mock.post(
        URL, status_code=307, headers={"Location": "https://evil.example/"}
    )
    open_incident()
    assert not elsewhere.called
    assert delivery_to("webhooks").status in {"failed", "done"}


@pytest.mark.parametrize(
    "url",
    ["http://hooks.example.com/", "https://user:pw@hooks.example.com/", "ftp://x/"],
)
def test_addresses_that_are_not_safe_are_refused(monkeypatch, url):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    loaded = registry.Registry()
    endpoints = [{"name": "a", "url": url}]
    loaded.load({"webhooks": {"enabled": True, "endpoints": endpoints}})
    assert "endpoints" in loaded.problems["webhooks"][0].what
    assert "pw" not in loaded.problems["webhooks"][0].what


def test_a_weak_secret_is_pointed_out(turn_on):
    loaded = turn_on({"webhooks": SAMPLES["webhooks"][0]}, {"WEBHOOK_SECRET": "short"})
    problems = loaded.addons["webhooks"].check()
    assert "not a good signing secret" in problems[0].what
    assert "short" not in problems[0].what
