"""The Slack app people create has to match what the code uses."""

from pathlib import Path

import pytest
import yaml

from incidentbot.configuration.settings import settings
from incidentbot.slack import run  # noqa: F401  registers every handler
from incidentbot.slack.app import REGISTERED
from incidentbot.slack.setup import SCOPES

MANIFEST = yaml.safe_load((Path(__file__).parents[2] / "manifest.yaml").read_text())


def test_permissions():
    assert set(MANIFEST["oauth_config"]["scopes"]["bot"]) == SCOPES
    assert "user" not in MANIFEST["oauth_config"]["scopes"]


@pytest.mark.parametrize(
    ("kind", "declared"),
    [
        ("event", MANIFEST["settings"]["event_subscriptions"]["bot_events"]),
        ("command", [s["command"] for s in MANIFEST["features"]["slash_commands"]]),
    ],
)
def test_events_and_commands(kind, declared):
    assert set(declared) == {r.id for r in REGISTERED if r.kind == kind}
    assert settings.root_slash_command == "/incidentbot"


def test_shortcuts():
    declared = {s["callback_id"] for s in MANIFEST["features"]["shortcuts"]}
    # The other one pages a team, which needs the PagerDuty add-on.
    handled = {r.id for r in REGISTERED if r.kind == "shortcut"}
    assert handled - declared == {"pager"}
    assert declared <= handled
