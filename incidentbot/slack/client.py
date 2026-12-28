"""The Slack Web API client, and small helpers for reading from it."""

from collections.abc import Callable, Iterator
from functools import lru_cache
from typing import Any

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

from incidentbot.cache import Cache
from incidentbot.configuration.settings import settings
from incidentbot.core.outbox import Permanent

# Slack's default handler also repeats requests after a lost connection. That can post
# a message twice, so only "slow down" answers are retried here.
client = WebClient(
    token=settings.SLACK_BOT_TOKEN,
    retry_handlers=[RateLimitErrorRetryHandler(max_retry_count=2)],
)

# Errors that another try will not fix.
PERMANENT = {
    "account_inactive",
    "already_archived",
    "cannot_dm_bot",
    "cant_update_message",
    "channel_not_found",
    "edit_window_closed",
    "invalid_blocks",
    "is_archived",
    "message_not_found",
    "messages_tab_disabled",
    "missing_scope",
    "msg_too_long",
    "not_in_channel",
    "restricted_action",
    "user_disabled",
    "user_not_found",
}


def error_code(error: SlackApiError) -> str:
    try:
        return error.response.get("error") or ""
    except AttributeError:
        return ""


def call(method: Callable, /, **arguments: Any):
    """Call Slack, and sort failures into those worth another try and those not."""
    try:
        return method(**arguments)
    except SlackApiError as error:
        code = error_code(error)
        if code in PERMANENT:
            raise Permanent(f"Slack refused: {code}") from error
        if getattr(error.response, "status_code", 0) >= 500:
            # Slack may have done it before it broke.
            raise TimeoutError("Slack did not say whether it worked") from error
        raise


def pages(method: Callable, key: str, /, **arguments: Any) -> Iterator[Any]:
    """Go through every page of a list."""
    cursor = None
    while True:
        extra = {"cursor": cursor} if cursor else {}
        answer = method(**arguments, **extra)
        yield from answer.get(key) or []
        cursor = (answer.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return


@lru_cache(maxsize=1)
def identity() -> dict[str, str]:
    """Who the bot is, and in which workspace."""
    answer = client.auth_test()
    return {
        "user_id": answer["user_id"],
        "team_id": answer["team_id"],
        "team": answer.get("team", ""),
        "url": answer["url"].rstrip("/"),
    }


_channels = Cache(300)


def channel_info(channel_id: str, *, fresh: bool = False) -> dict[str, Any]:
    return _channels.get(
        channel_id,
        lambda: dict(client.conversations_info(channel=channel_id)["channel"]),
        fresh,
    )


def find_channel(name_or_id: str) -> dict[str, Any] | None:
    """Look a channel up by its ID or name. Private ones only if the bot is in them."""

    def load() -> dict[str, Any] | None:
        wanted = name_or_id.lstrip("#").lower()
        for channel in pages(
            client.conversations_list,
            "channels",
            exclude_archived=True,
            limit=1000,
            types="public_channel,private_channel",
        ):
            if channel["id"] == name_or_id or channel["name"].lower() == wanted:
                return dict(channel)
        return None

    return _channels.get(("find", name_or_id), load)
