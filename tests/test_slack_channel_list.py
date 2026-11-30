"""
get_channel_list only asks Slack for private channels when
options.include_private_channels is set (#770).
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_mock_settings = MagicMock()
_mock_settings.SLACK_BOT_TOKEN = "xoxb-test"
_mock_settings.IS_TEST_ENVIRONMENT = True
_mock_settings.LOG_LEVEL = "INFO"
_mock_settings.DATABASE_URI = "sqlite:///:memory:"

with (
    patch("incidentbot.configuration.settings.settings", _mock_settings),
    patch("sqlmodel.create_engine", return_value=MagicMock()),
    patch("slack_sdk.WebClient", return_value=MagicMock()),
):
    from incidentbot.slack import client as slack_client


@pytest.fixture()
def web_client(monkeypatch):
    web = MagicMock()
    web.conversations_list.side_effect = [
        {"channels": [{"id": "C1", "name": "a"}], "response_metadata": {"next_cursor": "next"}},
        {"channels": [{"id": "G2", "name": "b"}], "response_metadata": {"next_cursor": ""}},
    ]
    monkeypatch.setattr(slack_client, "slack_web_client", web)
    return web


@pytest.mark.parametrize(
    "options, expected",
    [
        (None, "public_channel"),
        (SimpleNamespace(include_private_channels=False), "public_channel"),
        (SimpleNamespace(include_private_channels=True), "public_channel,private_channel"),
    ],
)
def test_channel_types_follow_option_on_every_page(monkeypatch, web_client, options, expected):
    monkeypatch.setattr(slack_client, "settings", SimpleNamespace(options=options))

    channels = slack_client.get_channel_list()

    assert [c["id"] for c in channels] == ["C1", "G2"]
    assert [c.kwargs["types"] for c in web_client.conversations_list.call_args_list] == [
        expected,
        expected,
    ]
