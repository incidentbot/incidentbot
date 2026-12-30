import pytest
import requests

from incidentbot.core import commands as c
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.addons.samples import SAMPLES
from tests.chat.conftest import delivery_to, retry, rows
from tests.core.conftest import ALICE
from tests.fake_chat import buttons, words

PAGE = "https://api.statuspage.io/v1/pages/page1"
PHARE = "https://api.phare.io/uptime"


def act(incident, addon, action, **params):
    command = c.RunAddonAction(
        incident_id=incident.id, addon=addon, action=action, params=params
    )
    return execute(command, ALICE)


# ── Statuspage ────────────────────────────────────────────────────────────────

UPDATE = {
    "body": "We are looking",
    "status": "investigating",
    "updated_at": "2026-01-01",
    "affected_components": [
        {"code": "c1", "new_status": "partial_outage"},
    ],
}
MADE = {
    "id": "sp1",
    "name": "Payments",
    "status": "investigating",
    "shortlink": "https://stspg.io/1",
    "incident_updates": [UPDATE],
}
START = {
    "name": "Payments",
    "body": "We are looking",
    "impact": "major",
    "component_status": "partial_outage",
    "components": ["API"],
}


@pytest.fixture
def statuspage(turn_on, requests_mock):
    components = [{"name": "API", "id": "c1"}, {"name": "Site", "id": "c2"}]
    requests_mock.get(f"{PAGE}/components", json=components)
    requests_mock.post(f"{PAGE}/incidents", json=MADE)
    section, env = SAMPLES["statuspage"]
    return turn_on({"statuspage": section}, env)


def test_starting_a_statuspage_incident(statuspage, chat, open_incident, requests_mock):
    incident = open_incident()
    prompt = next(m for _, m in chat.posts if "prompt" in m.text)
    assert "Start Statuspage Incident" in words(prompt)
    act(incident, "statuspage", "create", **START)
    body = requests_mock.last_request.json()["incident"]
    assert body["components"] == {"c1": "partial_outage"}
    assert body["impact_override"] == "major"
    # The prompt became the card.
    _, ref, card = chat.edits[-1]
    assert chat.posts[int(ref[1:]) - 1][1] is prompt
    assert "We are looking" in words(card)
    assert [b.label for b in buttons(card)] == [
        "Update Incident",
        "View Incident",
        "Open Statuspage",
    ]


def test_resolving_only_touches_what_the_incident_affected(
    statuspage, open_incident, requests_mock
):
    incident = open_incident()
    act(incident, "statuspage", "create", **START)
    patch = requests_mock.patch(f"{PAGE}/incidents/sp1", json=MADE)
    act(incident, "statuspage", "update", status="resolved", message="Fixed")
    assert patch.last_request.json()["incident"] == {
        "status": "resolved",
        "body": "Fixed",
        "components": {"c1": "operational"},
    }
    assert rows(db.StatuspageIncidentRecord)[0].status == "resolved"


def test_a_second_statuspage_incident_is_refused(
    statuspage, chat, open_incident, requests_mock
):
    incident = open_incident()
    act(incident, "statuspage", "create", **START)
    act(incident, "statuspage", "create", **START)
    assert len([r for r in requests_mock.request_history if r.method == "POST"]) == 1
    assert "I could not start a Statuspage" in chat.said_in(incident.channel_id)[-1]


def test_a_lost_answer_is_not_published_twice(statuspage, open_incident, requests_mock):
    incident = open_incident()
    made = requests_mock.post(f"{PAGE}/incidents", exc=requests.ReadTimeout)
    act(incident, "statuspage", "create", **START)
    retry()
    assert made.call_count == 1
    assert delivery_to("statuspage").status == "failed"


def test_an_unknown_component_is_refused(statuspage, open_incident, requests_mock):
    act(open_incident(), "statuspage", "create", **START | {"components": ["Moon"]})
    assert "no component called Moon" in delivery_to("statuspage").last_error


# ── Phare ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def phare(turn_on, requests_mock):
    pages = {
        "1": {"data": [{"name": "API", "id": 1}], "links": {"next": "more"}},
        "2": {"data": [{"name": "Site", "id": 2}], "links": {"next": None}},
    }
    requests_mock.get(
        f"{PHARE}/monitors", json=lambda request, _: pages[request.qs["page"][0]]
    )
    made = {"id": 9, "title": "Slow", "state": "investigating", "url": "https://p/9"}
    requests_mock.post(f"{PHARE}/incidents", json=made)
    requests_mock.post(f"{PHARE}/incidents/9/updates", json={})
    return turn_on({"phare": {}}, SAMPLES["phare"][1] | {"PHARE_PROJECT_ID": "3"})


FORM = {
    "title": "Slow",
    "description": "Checkout is slow",
    "impact": "partial_outage",
    "monitors": ["Site"],
}


def calls(requests_mock, method="POST"):
    history = [r for r in requests_mock.request_history if r.method == method]
    return [
        (r.path.removeprefix("/uptime/"), r.json() if r.body else None) for r in history
    ]


def test_starting_a_phare_incident(phare, chat, open_incident, requests_mock):
    act(open_incident(), "phare", "create", **FORM)
    (path, body), (update, said) = calls(requests_mock)
    assert (path, body["monitors"]) == ("incidents", [2])  # from the second page
    assert body["exclude_from_downtime"] is False
    assert (update, said["state"]) == ("incidents/9/updates", "investigating")
    assert requests_mock.last_request.headers["X-Phare-Project-Id"] == "3"


def test_updating_and_resolving_a_phare_incident(
    phare, chat, open_incident, requests_mock
):
    incident = open_incident()
    act(incident, "phare", "create", **FORM)
    requests_mock.post(f"{PHARE}/incidents/9", json={})
    requests_mock.post(f"{PHARE}/incidents/9/recover", status_code=204)
    act(
        incident,
        "phare",
        "update",
        status="identified",
        message="Found it",
        impact="major_outage",
    )
    act(incident, "phare", "update", status="resolved", message="Fixed")
    assert calls(requests_mock)[2:] == [
        ("incidents/9/updates", {"state": "identified", "content": "Found it"}),
        ("incidents/9", {"impact": "major_outage"}),
        ("incidents/9/recover", None),
    ]
    card = words(chat.edits[-1][2])
    assert "Found it" in card and "Fixed" in card
    assert rows(db.PhareIncidentRecord)[0].state == "resolved"


def test_a_failed_first_update_keeps_the_phare_incident(
    phare, open_incident, requests_mock
):
    requests_mock.post(f"{PHARE}/incidents/9/updates", status_code=400)
    act(open_incident(), "phare", "create", **FORM)
    assert rows(db.PhareIncidentRecord)[0].upstream_id == 9
    assert delivery_to("phare").status == "done"
