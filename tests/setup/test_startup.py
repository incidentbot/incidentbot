"""Starting the bot, and saying why it cannot."""

from types import SimpleNamespace

import pytest

from incidentbot import checks, startup
from incidentbot.addons.base import Problem


@pytest.fixture()
def broken(monkeypatch):
    def refuse():
        raise RuntimeError("invalid_auth")

    said = []
    monkeypatch.setattr(startup, "load", lambda: None)
    monkeypatch.setattr(startup, "stop_if_broken", lambda: None)
    monkeypatch.setattr(startup, "_platform", lambda: SimpleNamespace(start=refuse))
    monkeypatch.setattr(
        startup.logger, "fatal", lambda what, fix: said.append((what, fix))
    )
    return said


def test_a_refused_token_is_explained(broken, monkeypatch):
    refused = Problem("Slack refused the bot token.", "Copy it again.", stops=True)
    monkeypatch.setattr(checks, "slack", lambda: [refused])
    with pytest.raises(startup.CannotStart):
        startup.start()
    assert broken == [("Slack refused the bot token.", "Copy it again.")]


def test_anything_else_is_not_hidden(broken, monkeypatch):
    monkeypatch.setattr(checks, "slack", lambda: [])
    with pytest.raises(RuntimeError, match="invalid_auth"):
        startup.start()
    assert broken == []
