"""
Connects to Matrix.

Nothing here loads matrix-nio until ``start`` or the check runs, so an installation
that uses Slack does not need it.
"""

_client = None


def start() -> None:
    global _client
    from incidentbot.chat import port
    from incidentbot.core import directory
    from incidentbot.matrix import commands, widgets
    from incidentbot.matrix.client import connect
    from incidentbot.matrix.directory import MatrixDirectory
    from incidentbot.matrix.port import MatrixPort

    _client = connect()
    people = MatrixDirectory(_client)
    chat = MatrixPort(_client, people)
    directory.use(people)
    port.use(chat)
    chat.join_digest()
    widgets.refresh()
    _client.listen(commands.Listener(chat).hear)


def stop() -> None:
    if _client is not None:
        _client.close()
