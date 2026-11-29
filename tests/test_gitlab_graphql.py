"""
GitLab GraphQL calls made through the real python-gitlab / gql client stack.

The HTTP layer is replaced with an httpx.MockTransport so these tests catch
changes in how python-gitlab and gql pass variables and shape responses.
"""
import json
from unittest.mock import PropertyMock, patch

import gitlab
import httpx
import pytest

from incidentbot.gitlab.api import GitLabApi


def make_api(response_data: dict) -> tuple[GitLabApi, list[dict]]:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": response_data})

    api = GitLabApi.__new__(GitLabApi)  # skip REST auth in __init__
    api._project = None
    api.gitlabgql = gitlab.GraphQL(
        url="https://gitlab.example.com",
        token="test-token",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return api, sent


@pytest.fixture()
def project_path():
    with patch.object(
        GitLabApi, "project_path", new_callable=PropertyMock
    ) as prop:
        prop.return_value = "group/project"
        yield prop


def test_set_incident_severity_sends_variables(project_path):
    api, sent = make_api(
        {"issueSetSeverity": {"errors": [], "issue": {"iid": "7"}}}
    )

    assert api.set_incident_severity(issue_iid=7, severity="HIGH") is True
    assert sent[0]["variables"] == {
        "iid": "7",
        "severity": "HIGH",
        "projectPath": "group/project",
    }


def test_set_incident_severity_reports_graphql_errors(project_path):
    api, _ = make_api({"issueSetSeverity": {"errors": ["not allowed"]}})

    assert api.set_incident_severity(issue_iid=7, severity="HIGH") is False


def test_add_issue_resource_link_sends_variables():
    api, sent = make_api(
        {"issuableResourceLinkCreate": {"errors": [], "issuableResourceLink": {}}}
    )

    assert api.add_issue_resource_link(
        issue_id=42, link="https://example.com/x", title="Slack"
    ) is True
    assert sent[0]["variables"] == {
        "input": {
            "id": "gid://gitlab/Issue/42",
            "link": "https://example.com/x",
            "linkText": "Slack",
            "linkType": "general",
        }
    }


def test_add_issue_resource_link_reports_graphql_errors():
    api, _ = make_api({"issuableResourceLinkCreate": {"errors": ["bad link"]}})

    assert api.add_issue_resource_link(issue_id=42, link="https://x") is False
