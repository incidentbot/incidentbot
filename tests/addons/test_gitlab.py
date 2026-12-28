import pytest

from incidentbot.addons.gitlab import relabel
from incidentbot.core import commands as c
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.addons.samples import SAMPLES
from tests.chat.conftest import delivery_to, load, retry, rows
from tests.core.conftest import ALICE

API = "https://gitlab.example.com/api/v4/projects/42"
JSON = {"Content-Type": "application/json"}  # the client looks at it
ISSUE = {
    "id": 700,
    "iid": 7,
    "project_id": 42,
    "web_url": "https://gitlab.example.com/ops/issues/7",
    "labels": ["incident", "status::investigating"],
}


@pytest.fixture
def gitlab(turn_on, requests_mock, monkeypatch):
    """GitLab's REST answers, and a list of what goes to its GraphQL side."""
    from incidentbot.addons import gitlab as module

    asked = []

    class GraphQL:
        def __init__(self, **options):
            assert options["token"] == "test"

        def execute(self, query, variable_values):
            asked.append(variable_values)
            return {}

    monkeypatch.setattr(module.gitlab, "GraphQL", GraphQL)
    requests_mock.get(
        API, json={"id": 42, "path_with_namespace": "ops/shop"}, headers=JSON
    )
    requests_mock.post(f"{API}/issues", json=ISSUE, headers=JSON)
    requests_mock.get(f"{API}/issues", json=[ISSUE], headers=JSON)
    requests_mock.put(f"{API}/issues/7", json=ISSUE, headers=JSON)

    def on(**section):
        turn_on({"gitlab": {"project_id": 42} | section}, SAMPLES["gitlab"][1])
        return asked

    return on


def sent(requests_mock, method):
    return [r.json() for r in requests_mock.request_history if r.method == method]


def create(incident):
    params = {"summary": "Checkout", "description": "Slow"}
    command = c.RunAddonAction(
        incident_id=incident.id, addon="gitlab", action="create_issue", params=params
    )
    execute(command, ALICE)


SEVERITIES = [{"incident_severity": "sev1", "gitlab_severity": "CRITICAL"}]
STATUSES = [
    {"incident_status": "investigating", "gitlab_labels": ["status::investigating"]},
    {
        "incident_status": "resolved",
        "gitlab_status": "close",
        "gitlab_labels": ["status::resolved"],
    },
]


def test_an_incident_gets_severity_and_links(
    gitlab, chat, open_incident, requests_mock
):
    asked = gitlab(severity_mapping=SEVERITIES, status_mapping=STATUSES, labels=["x"])
    incident = open_incident(severity="sev1")
    create(incident)
    (made,) = sent(requests_mock, "POST")
    assert made["labels"] == ["x", incident.channel_name, "status::investigating"]
    assert made["issue_type"] == "incident"
    assert made["confidential"] is False
    severity, link = asked
    assert severity == {
        "iid": "7",
        "severity": "CRITICAL",
        "projectPath": "ops/shop",
    }
    assert link["input"]["id"] == "gid://gitlab/Issue/700"
    assert link["input"]["link"] == incident.link
    assert ISSUE["web_url"] in chat.said_in(incident.channel_id)[-1]
    assert rows(db.GitlabIssueRecord)[0].iid == "7"


@pytest.mark.parametrize("kind", ["restricted", "is_security_incident"])
def test_issues_of_private_incidents_are_confidential(
    gitlab, open_incident, requests_mock, kind
):
    gitlab(security_labels=["security"])
    create(open_incident(**{kind: True}))
    (made,) = sent(requests_mock, "POST")
    assert made["confidential"] is True
    assert ("security" in made["labels"]) == (kind == "is_security_incident")


def test_private_incidents_get_no_automatic_issue(gitlab, open_incident, requests_mock):
    gitlab(auto_create_incident=True)
    open_incident(restricted=True)
    assert sent(requests_mock, "POST") == []
    open_incident()
    assert len(sent(requests_mock, "POST")) == 1


def test_a_status_closes_and_relabels(gitlab, open_incident, requests_mock):
    gitlab(status_mapping=STATUSES)
    incident = open_incident()
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    (changed,) = sent(requests_mock, "PUT")
    assert changed["state_event"] == "close"
    assert changed["labels"] == ["incident", "status::resolved"]


def test_relabel_replaces_only_the_same_scope():
    assert relabel(["a", "status::x", "team::ops"], ["status::y", "a"]) == [
        "a",
        "team::ops",
        "status::y",
    ]


def test_a_postmortem_is_a_note_on_the_issue(gitlab, open_incident, requests_mock):
    gitlab(auto_create_postmortem=True)
    incident = open_incident(description="Slow | checkout")
    for text, certainty in (("Pool was full", "confirmed"), ("DNS?", "suspected")):
        entry = c.AddTimelineEntry(
            incident_id=incident.id, kind="finding", text=text, certainty=certainty
        )
        execute(entry, ALICE)
    note = c.AddTimelineEntry(incident_id=incident.id, kind="note", text="/close @all")
    execute(note, ALICE)
    notes = requests_mock.post(f"{API}/issues/7/notes", json={"id": 1}, headers=JSON)
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    body = notes.last_request.json()["body"]
    assert "### ✅ Confirmed\n\n- Pool was full" in body
    assert "### ❔ Suspected\n\n- DNS?" in body
    assert "Slow \\| checkout" in body
    assert "| close @\u200ball |" in body  # neither a command nor a ping
    assert rows(db.PostmortemRecord)[0].url == ISSUE["web_url"] + "#note_1"


def test_a_failed_postmortem_can_be_asked_for_again(
    gitlab, chat, open_incident, requests_mock
):
    gitlab()
    incident = open_incident()
    requests_mock.get(f"{API}/issues", json=[], headers=JSON)
    execute(c.CreatePostmortem(incident_id=incident.id), ALICE)
    assert delivery_to("gitlab").status == "failed"
    assert "I could not write the postmortem" in chat.said_in(incident.channel_id)[-1]
    requests_mock.get(f"{API}/issues", json=[ISSUE], headers=JSON)
    requests_mock.post(f"{API}/issues/7/notes", json={"id": 2}, headers=JSON)
    execute(c.CreatePostmortem(incident_id=incident.id), ALICE)
    assert len(rows(db.PostmortemRecord)) == 1


def test_graphql_goes_through_the_real_client(turn_on, open_incident, requests_mock):
    """Catches changes in how python-gitlab passes variables on."""
    import json
    from unittest.mock import patch

    import gitlab as library
    import httpx

    seen = []

    def answer(request):
        seen.append(json.loads(request.content))
        errors = {"issueSetSeverity": {"errors": ["not allowed"]}}
        return httpx.Response(200, json={"data": errors})

    real = library.GraphQL
    client = httpx.Client(transport=httpx.MockTransport(answer))
    requests_mock.get(
        API, json={"id": 42, "path_with_namespace": "ops/shop"}, headers=JSON
    )
    requests_mock.get(f"{API}/issues", json=[ISSUE], headers=JSON)
    requests_mock.put(f"{API}/issues/7", json=ISSUE, headers=JSON)
    section = {"project_id": 42, "severity_mapping": SEVERITIES}
    turn_on({"gitlab": section}, SAMPLES["gitlab"][1])
    incident = open_incident()
    with patch(
        "incidentbot.addons.gitlab.gitlab.GraphQL",
        lambda **options: real(**options, client=client),
    ):
        execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    assert seen[0]["variables"]["severity"] == "CRITICAL"
    assert load(incident.id).severity == "sev1"
    retry()
    assert len(seen) == 1  # a refusal is not repeated


def test_a_label_does_not_say_what_a_private_incident_is_about(
    gitlab, open_incident, requests_mock
):
    gitlab(auto_create_incident=True, include_private_incidents=True)
    open_incident(is_security_incident=True, description="Leaked key")
    (made,) = sent(requests_mock, "POST")
    assert "inc-1" in made["labels"]
    assert not any("leaked" in label for label in made["labels"])
