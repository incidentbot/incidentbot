"""Checks the Matrix side."""

from incidentbot.addons import registry
from incidentbot.addons.base import Problem
from incidentbot.configuration.settings import settings
from incidentbot.matrix.directory import USER_ID, server_of


def check() -> list[Problem]:
    from incidentbot.matrix.client import connect

    config = registry.current().addons["matrix"].config
    client = connect()
    try:
        return [*_signed_in(client, config), *_the_rest(client, config)]
    except _Stop as stop:
        return [stop.problem]
    finally:
        client.close()


class _Stop(Exception):
    def __init__(self, problem: Problem) -> None:
        self.problem = problem


def _signed_in(client, config) -> list[Problem]:
    try:
        found = client.whoami()
    except Exception as error:
        raise _Stop(
            Problem(
                f"The homeserver did not accept the bot's sign-in: {error}",
                "Check MATRIX_HOMESERVER, and get a new access token for the bot's "
                "account if needed.",
                stops=True,
            )
        ) from error
    if found == config.user_id:
        return []
    return [
        Problem(
            f"The access token belongs to {found}, not {config.user_id}.",
            f"Set MATRIX_USER_ID to {found}, or use the right token.",
            stops=True,
        )
    ]


def _the_rest(client, config) -> list[Problem]:
    problems = []
    if not config.digest_room_id:
        problems.append(
            Problem(
                "No room is set for announcements.",
                "Set MATRIX_DIGEST_ROOM_ID to a room's internal ID, or send "
                "!incident set digest_channel <room ID>.",
            )
        )
    else:
        try:
            client.join(config.digest_room_id)
            if client.state(config.digest_room_id, "m.room.encryption", {}):
                problems.append(
                    Problem(
                        "The room for announcements is encrypted, so the bot cannot "
                        "read commands there.",
                        "Use a room without encryption. It cannot be turned off later.",
                    )
                )
        except Exception as error:
            problems.append(
                Problem(
                    f"The bot cannot join {config.digest_room_id}: {error}",
                    "Invite the bot to the room, and check the room's ID.",
                )
            )
    ours = server_of(config.user_id)
    problems += [
        Problem(
            f"OWNER_USER_IDS has {owner}, which is not a Matrix ID on {ours}.",
            f"Write it in full, such as @alice:{ours}.",
        )
        for owner in sorted(settings.owner_user_ids)
        if not USER_ID.fullmatch(owner) or server_of(owner) != ours
    ]
    url = config.widget_base_url
    if url and not url.startswith("https://") and "://localhost" not in url:
        problems.append(
            Problem(
                "The widget address does not use HTTPS, so Matrix clients refuse it.",
                "Put the bot behind HTTPS, and set MATRIX_WIDGET_BASE_URL to that "
                "address.",
            )
        )
    return problems
