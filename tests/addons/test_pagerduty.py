import json
from datetime import timedelta

import httpx2
import pytest
from pagerduty import RestApiV2Client
from sqlmodel import Session

from incidentbot.chat import port
from incidentbot.configuration.schema import Automation
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.errors import Denied, NotFound, Unavailable
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.addons.samples import SAMPLES
from tests.chat.conftest import delivery_to, retry, rows
from tests.core.conftest import ALICE, person

POLICIES = [
    {"id": "EP1", "name": "Ops", "services": [{"id": "SVC1"}]},
    {"id": "EP2", "name": "Empty", "services": []},
]


SHIFTS = [
    {
        "escalation_policy": {"summary": team},
        "escalation_level": level,
        "user": {"summary": person},
        "start": None,
        "end": None,
    }
    for team, level, person in [
        ("Web", 1, "Carol"),
        ("Ops", 2, "Bob"),
        ("Ops", 1, "Alice"),
        ("Ops", 1, "Alice"),  # in two schedules
    ]
]


class Service:
    """PagerDuty, as seen by its own client library."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict | None]] = []
        self.status, self.reads = 201, 200

    def answer(self, request):
        body = json.loads(request.content) if request.content else None
        self.sent.append((request.method, request.url.path, body))
        match request.method:
            case "GET":
                page = {"limit": 100, "offset": 0, "more": False, "total": 2}
                found = {"escalation_policies": POLICIES, "oncalls": SHIFTS}
                status, payload = self.reads, page | found
            case "POST":
                status = self.status
                url = "https://pd.example/incidents/PI1"
                payload = {"incident": {"html_url": url}}
            case _:
                status, payload = 200, {"incident": {"id": "PI1"}}
        response = httpx2.Response(status, json=payload)
        response.elapsed = timedelta(milliseconds=5)
        return response

    def pages(self) -> list[dict]:
        return [b["incident"] for m, _, b in self.sent if m == "POST"]


@pytest.fixture
def pagerduty(turn_on, monkeypatch):
    from incidentbot.addons import pagerduty as module

    service = Service()
    monkeypatch.setattr(
        module.PagerDuty,
        "_client",
        lambda self: RestApiV2Client(
            self.env.PAGERDUTY_API_TOKEN,
            default_from=self.env.PAGERDUTY_API_USERNAME,
            transport=httpx2.MockTransport(service.answer),
        ),
    )

    def on(**section):
        turn_on({"pagerduty": section}, SAMPLES["pagerduty"][1])
        return service

    return on


def page(incident, policy="Ops", priority="high"):
    params = {"escalation_policy": policy, "priority": priority}
    command = c.RunAddonAction(
        incident_id=incident.id, addon="pagerduty", action="page_policy", params=params
    )
    return execute(command, ALICE)


def test_paging_a_team_and_resolving_the_page(pagerduty, chat, open_incident):
    service = pagerduty()
    incident = open_incident()
    page(incident)
    (sent,) = service.pages()
    assert sent["service"]["id"] == "SVC1"
    assert sent["escalation_policy"]["id"] == "EP1"
    assert sent["urgency"] == "high"
    assert "*Ops* has been paged" in chat.said_in(incident.channel_id)[-1]
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    method, path, body = service.sent[-1]
    assert (method, path) == ("PUT", "/incidents/PI1")
    assert body["incident"]["status"] == "resolved"


def test_policies_are_paged_when_an_incident_opens(pagerduty, open_incident):
    service = pagerduty(auto_page_policies=["EP1", "Missing", "Empty"])
    open_incident()
    assert [p["escalation_policy"]["id"] for p in service.pages()] == ["EP1"]


def test_teams_picked_before_v3_are_still_paged(pagerduty, open_incident):
    service = pagerduty()
    with Session(db.engine) as session:
        row = db.ApplicationData(name="auto_page_teams", json_data={"teams": ["Ops"]})
        session.add(row)
        session.commit()
    open_incident()
    assert len(service.pages()) == 1


def test_a_page_gives_nothing_away_about_a_private_incident(
    pagerduty, chat, open_incident
):
    service = pagerduty()
    page(open_incident(restricted=True, description="Stolen laptop"))
    assert "stolen" not in json.dumps(service.pages()).lower()


def test_a_retry_does_not_page_twice(pagerduty, chat, open_incident):
    service = pagerduty(auto_page_policies=["Ops"])
    real = chat.post

    def post(channel, message, thread=None):
        if "has been paged" in message.text:
            raise ConnectionError("Slack is down")
        return real(channel, message, thread)

    chat.post = post
    incident = open_incident()
    assert delivery_to("pagerduty").status == "pending"
    chat.post = real
    retry()
    assert len(service.pages()) == 1
    assert "has been paged" in chat.said_in(incident.channel_id)[-1]


def test_an_automation_can_page(pagerduty, open_incident, monkeypatch):
    service = pagerduty()
    automation = Automation(
        id="page",
        trigger="on_severity_change",
        conditions={"severity_is": ["sev1"]},
        actions=[{"type": "page_pagerduty", "escalation_policy": "EP1"}],
    )
    monkeypatch.setattr(settings, "automations", [automation])
    incident = open_incident()
    assert service.pages() == []
    execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    assert len(service.pages()) == 1
    assert rows(db.PagerDutyIncidentRecord)[0].parent == incident.id
    assert port.current()


def on_call(actor=ALICE):
    with Session(db.engine) as session:
        return queries.on_call(session, actor)


def test_who_is_on_call(pagerduty):
    pagerduty()
    assert [(o.team, o.level, o.person) for o in on_call()] == [
        ("Ops", 1, "Alice"),
        ("Ops", 2, "Bob"),
        ("Web", 1, "Carol"),
    ]


def test_who_is_on_call_needs_access_and_pagerduty(pagerduty, chat):
    with pytest.raises(NotFound, match="No add-on"):
        on_call()
    service = pagerduty()
    with pytest.raises(Denied):
        on_call(person("U0NOBODY"))
    assert service.sent == []
    service.reads = 403
    with pytest.raises(Unavailable, match="PagerDuty did not say"):
        on_call()
