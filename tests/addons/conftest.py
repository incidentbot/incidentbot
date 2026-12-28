import socket

import pytest

from incidentbot.addons import registry
from tests.chat.conftest import chat, open_incident  # noqa: F401


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Whatever a test forgets to answer fails at once, instead of leaving here."""

    def refuse(host, *args, **kwargs):
        raise socket.gaierror(f"tests cannot reach {host}")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr("time.sleep", lambda seconds: None)


@pytest.fixture
def turn_on(chat, monkeypatch):  # noqa: F811
    """Load add-ons as the bot does, with these settings and secrets."""

    def load(sections: dict, env: dict[str, str]):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        loaded = registry.start(
            {name: {"enabled": True} | s for name, s in sections.items()}
        )
        assert loaded.problems == {}
        return loaded

    return load
