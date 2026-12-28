"""The Slack Web API client, and small helpers for reading from it."""

from collections.abc import Callable, Iterable, Iterator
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

# Refusals worth another try, because Slack recovers or someone fixes the token. Any
# other is a clear no, and repeating it would only hold up what comes next.
PASSING = {
    "accesslimited",
    "fatal_error",
    "internal_error",
    "invalid_auth",
    "not_authed",
    "ratelimited",
    "rate_limited",
    "request_timeout",
    "service_unavailable",
    "team_added_to_org",
    "token_expired",
    "token_revoked",
}


def error_code(error: SlackApiError) -> str:
    try:
        return error.response.get("error") or ""
    except AttributeError:
        return ""


def call(method: Callable, /, *, _expected: Iterable[str] = (), **arguments: Any):
    """
    Call Slack, and sort failures into those worth another try and those not. Codes in
    ``_expected`` are left as they are, for the caller to deal with.
    """
    try:
        return method(**arguments)
    except SlackApiError as error:
        code = error_code(error)
        if code and code not in PASSING and code not in _expected:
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


def user_groups() -> list[dict[str, Any]]:
    """Empty on Slack plans that do not have them."""
    try:
        return client.usergroups_list().get("usergroups") or []
    except SlackApiError as error:
        if error_code(error) in {"plan_upgrade_required", "paid_teams_only"}:
            return []
        raise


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
