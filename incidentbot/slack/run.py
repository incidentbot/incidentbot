"""Connects to Slack."""

from slack_bolt.adapter.socket_mode import SocketModeHandler

from incidentbot.chat import port
from incidentbot.configuration.settings import settings
from incidentbot.core import directory
from incidentbot.slack import addons, home, incidents, proposals, reports  # noqa: F401
from incidentbot.slack.app import app
from incidentbot.slack.app import directory as people
from incidentbot.slack.port import SlackPort

_socket: SocketModeHandler | None = None


def use() -> None:
    directory.use(people)
    port.use(SlackPort(people))


def start() -> None:
    global _socket
    use()
    _socket = SocketModeHandler(app, settings.SLACK_APP_TOKEN)
    _socket.connect()


def stop() -> None:
    if _socket is not None:
        _socket.close()
