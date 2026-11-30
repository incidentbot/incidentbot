"""
PagerDuty paging and resolving through the real ``pagerduty`` client.

The HTTP layer is replaced with a mock transport, so these tests exercise
whatever response type the installed pagerduty library returns. That is
what broke in 2026.06.01 (#797), when pagerduty 6 stopped returning
``requests.Response`` and ``response.ok`` disappeared.
"""
import json
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pagerduty import RestApiV2Client

from incidentbot.pagerduty import api as pd_api

try:  # pagerduty >= 7 is built on httpx2
    import httpx2 as httpx_mod
except ImportError:  # pragma: no cover - pagerduty 6 used httpx
    import httpx as httpx_mod

POLICIES = {
    "escalation_policies": [
        {"id": "EP1", "name": "Ops", "services": [{"id": "SVC1"}]},
    ],
    "limit": 100, "offset": 0, "more": False, "total": 1,
}


def make_client(responses: dict, sent: list) -> RestApiV2Client:
    def handler(request):
        body = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, body))
        status, payload = responses[(request.method, request.url.path)]
        response = httpx_mod.Response(status, json=payload)
        response.elapsed = timedelta(milliseconds=5)  # a real transport sets this
        return response

    return RestApiV2Client(
        "test-token",
        default_from="bot@example.com",
        transport=httpx_mod.MockTransport(handler),
    )


@pytest.fixture()
def no_db():
    with patch.object(pd_api, "Session", MagicMock()):
        yield


def test_page_creates_incident_and_returns_link(no_db):
    sent = []
    client = make_client({
        ("GET", "/escalation_policies"): (200, POLICIES),
        ("POST", "/incidents"): (201, {"incident": {"html_url": "https://pd.example/incidents/PI1"}}),
    }, sent)
    with (
        patch.object(pd_api.PagerDutyInterface, "session", return_value=client),
        patch.dict(sys.modules, {"incidentbot.slack.client": SimpleNamespace(slack_workspace_id="T1")}),
    ):
        link = pd_api.PagerDutyInterface(escalation_policy="Ops").page(
            channel_id="C1", channel_name="inc-1", paging_user="auto", priority="high",
        )

    assert link == "https://pd.example/incidents/PI1"
    method, path, body = sent[-1]
    assert (method, path) == ("POST", "/incidents")
    assert body["incident"]["service"]["id"] == "SVC1"
    assert body["incident"]["escalation_policy"]["id"] == "EP1"
    assert body["incident"]["urgency"] == "high"


@pytest.mark.parametrize("status, logged", [(200, "info"), (400, "error")])
def test_resolve_puts_resolved_status(status, logged):
    sent = []
    client = make_client({("PUT", "/incidents/PI1"): (status, {"incident": {"id": "PI1"}})}, sent)
    with (
        patch.object(pd_api.PagerDutyInterface, "session", return_value=client),
        patch.object(pd_api, "logger") as logger,
    ):
        pd_api.PagerDutyInterface().resolve("PI1")

    assert sent == [("PUT", "/incidents/PI1", {"incident": {
        "type": "incident",
        "status": "resolved",
        "resolution": "This incident has been resolved via the incident management process.",
    }})]
    getattr(logger, logged).assert_called_once()
