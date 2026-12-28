from urllib.parse import parse_qs, urlparse

import pytest
import requests

from incidentbot.core import commands as c
from incidentbot.core.errors import Denied, Invalid
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.addons.samples import ATLASSIAN
from tests.chat.conftest import delivery_to, load, retry, rows
from tests.core.conftest import ALICE

SITE = "https://example.atlassian.net"
ISSUES = f"{SITE}/rest/api/2/issue"
FORM = {"summary": "Checkout is slow", "description": "Since noon", "issue_type": "Bug"}


@pytest.fixture
def jira(turn_on, requests_mock):
    def on(**settings):
        requests_mock.post(ISSUES, json={"key": "OPS-7"})
        section = {"project": "OPS", "issue_types": ["Bug", "Task"]} | settings
        return turn_on({"jira": section}, ATLASSIAN).addons["jira"]

    return on


def ask(incident, **changes):
    command = c.RunAddonAction(
        incident_id=incident.id,
        addon="jira",
        action="create_issue",
        params=FORM | changes,
    )
    return execute(command, ALICE)


def sent(requests_mock, method="POST"):
    return [r for r in requests_mock.request_history if r.method == method]


def test_an_issue_is_created_and_shared(jira, chat, open_incident, requests_mock):
    jira(labels=["incident"])
    incident = open_incident()
    ask(incident, summary="Checkout <!channel>\nis slow")
    fields = sent(requests_mock)[0].json()["fields"]
    assert fields["project"] == {"key": "OPS"}
    assert fields["summary"] == "Checkout <!channel> is slow"
    assert fields["labels"] == ["incident", incident.channel_name]
    said = chat.said_in(incident.channel_id)[-1]
    assert f"[View Issue]({SITE}/browse/OPS-7)" in said
    assert "&lt;!channel&gt;" in said
    assert chat.pins[-1][0] == incident.channel_id
    assert rows(db.JiraIssueRecord)[0].url == f"{SITE}/browse/OPS-7"


def test_a_retry_does_not_create_a_second_issue(
    jira, chat, open_incident, requests_mock
):
    jira()
    incident = open_incident()
    chat.failing["post"] = ConnectionError("Slack is down")
    ask(incident)
    chat.failing.clear()
    retry()
    assert len(sent(requests_mock)) == 1
    assert "OPS-7" in chat.said_in(incident.channel_id)[-1]


def test_an_answer_that_never_came_is_not_asked_for_again(
    jira, chat, open_incident, requests_mock
):
    jira()
    incident = open_incident()
    requests_mock.post(ISSUES, exc=requests.ReadTimeout)
    ask(incident)
    retry()
    assert len(sent(requests_mock)) == 1
    assert delivery_to("jira").status == "failed"
    assert "I could not create a Jira issue" in chat.said_in(incident.channel_id)[-1]


@pytest.mark.parametrize("status", [401, 400, 404])
def test_a_refusal_is_not_repeated(jira, chat, open_incident, requests_mock, status):
    jira()
    incident = open_incident()
    requests_mock.post(ISSUES, status_code=status, json={"errorMessages": ["no"]})
    ask(incident)
    assert delivery_to("jira").status == "failed"
    assert str(status) in delivery_to("jira").last_error


def test_a_busy_service_is_tried_again(jira, chat, open_incident, requests_mock):
    jira()
    incident = open_incident()
    requests_mock.post(ISSUES, [{"status_code": 429}, {"json": {"key": "OPS-8"}}])
    ask(incident)
    assert delivery_to("jira").status == "pending"
    retry()
    assert "OPS-8" in chat.said_in(incident.channel_id)[-1]


def test_choices_are_checked(jira, open_incident):
    jira()
    incident = open_incident()
    with pytest.raises(Invalid, match="Issue type must be one of: Bug, Task"):
        ask(incident, issue_type="Epic")
    with pytest.raises(Invalid, match="Issue summary is missing"):
        ask(incident, summary="")


def test_only_the_chosen_groups_may_use_it(jira, chat, open_incident, requests_mock):
    jira(permissions={"groups": ["sre"]})
    incident = open_incident()
    with pytest.raises(Denied):
        ask(incident)
    assert sent(requests_mock) == []
    chat.groups["sre"] = ["U0ALICE"]
    ask(incident)
    assert len(sent(requests_mock)) == 1


def test_automatic_issues(jira, open_incident, requests_mock):
    jira(auto_create_issue=True, auto_create_issue_type="Task")
    open_incident()
    assert sent(requests_mock)[0].json()["fields"]["issuetype"] == {"name": "Task"}


@pytest.mark.parametrize("kind", ["restricted", "is_security_incident"])
def test_private_incidents_get_no_automatic_issue(
    jira, open_incident, requests_mock, kind
):
    jira(auto_create_issue=True)
    open_incident(**{kind: True})
    assert sent(requests_mock) == []


def test_unless_the_config_says_so(jira, open_incident, requests_mock):
    jira(auto_create_issue=True, include_private_incidents=True)
    open_incident(is_security_incident=True)
    assert len(sent(requests_mock)) == 1


def test_a_status_moves_the_issue(jira, open_incident, requests_mock):
    mapping = [{"incident_status": "resolved", "jira_status": "Done"}]
    jira(status_mapping=mapping)
    incident = open_incident()
    issues = [
        {"key": "OPS-7", "fields": {"status": {"name": "To Do"}}},
        {"key": "OPS-8", "fields": {"status": {"name": "Done"}}},
    ]
    search = requests_mock.get(f"{SITE}/rest/api/2/search/jql", json={"issues": issues})
    steps = [
        {"id": "4", "name": "Finish", "to": {"name": "Done"}},
        {"id": "5", "name": "Start", "to": {"name": "In Progress"}},
    ]
    requests_mock.get(f"{ISSUES}/OPS-7/transitions", json={"transitions": steps})
    moved = requests_mock.post(f"{ISSUES}/OPS-7/transitions", status_code=204)
    execute(c.SetStatus(incident_id=incident.id, status="identified"), ALICE)
    assert not search.called
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    asked = parse_qs(urlparse(search.last_request.url).query)["jql"][0]
    assert asked == f'project = "OPS" AND labels IN ("{incident.channel_name}")'
    assert moved.call_count == 1  # OPS-8 is where it should be
    assert moved.last_request.json() == {"transition": {"id": "4"}}


def test_an_impossible_move_keeps_the_status(jira, open_incident, requests_mock):
    jira(status_mapping=[{"incident_status": "resolved", "jira_status": "Done"}])
    incident = open_incident()
    found = {"issues": [{"key": "OPS-7", "fields": {"status": {"name": "To Do"}}}]}
    requests_mock.get(f"{SITE}/rest/api/2/search/jql", json=found)
    requests_mock.get(f"{ISSUES}/OPS-7/transitions", json={"transitions": []})
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    assert load(incident.id).status == "resolved"
