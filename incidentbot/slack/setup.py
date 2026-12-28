"""Checks the Slack side, and creates the channels the bot needs."""

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from sqlmodel import Session

from incidentbot.addons.base import Problem
from incidentbot.configuration.settings import settings
from incidentbot.core import preferences
from incidentbot.models import database as db
from incidentbot.slack.client import (
    channel_info,
    client,
    error_code,
    find_channel,
)

# What manifest.yaml asks for. A test keeps the two the same.
SCOPES = {
    "app_mentions:read",
    "bookmarks:write",
    "channels:history",
    "channels:join",
    "channels:manage",
    "channels:read",
    "chat:write",
    "commands",
    "files:read",
    "files:write",
    "groups:history",
    "groups:read",
    "groups:write",
    "im:write",
    "pins:write",
    "reactions:read",
    "reactions:write",
    "usergroups:read",
    "users:read",
}


def check() -> list[Problem]:
    try:
        answer = client.auth_test()
    except SlackApiError as error:
        return [
            Problem(
                f"Slack refused the bot token: {error_code(error)}.",
                "Copy SLACK_BOT_TOKEN again from OAuth & Permissions. If the app was "
                "removed, install it again.",
                stops=True,
            )
        ]
    problems = []
    granted = answer.headers.get("x-oauth-scopes") or answer.headers.get(
        "X-OAuth-Scopes", ""
    )
    held = {scope.strip() for scope in granted.split(",") if scope.strip()}
    if held and (lacking := sorted(SCOPES - held)):
        problems.append(
            Problem(
                f"The Slack app lacks permissions: {', '.join(lacking)}.",
                "Update the app from manifest.yaml, then reinstall it to the workspace.",
            )
        )
    try:
        WebClient().apps_connections_open(app_token=settings.SLACK_APP_TOKEN)
    except SlackApiError as error:
        problems.append(
            Problem(
                f"Slack refused the app-level token: {error_code(error)}.",
                "Create an app-level token with the connections:write scope under Basic "
                "Information, and set SLACK_APP_TOKEN to it. Socket Mode must be on.",
                stops=True,
            )
        )
        return problems
    return problems + channels()


def channels() -> list[Problem]:
    with Session(db.engine) as session:
        chosen = preferences.load(session)
    problems = []
    digest = chosen.digest_channel or settings.digest_channel
    if find_channel(digest) is None:
        problems.append(
            Problem(
                f"There is no channel {digest} for announcements, or it is private and "
                "the bot is not in it.",
                "Choose one in App Home, or invite the bot to it.",
            )
        )
    if not chosen.review_channel:
        problems.append(
            Problem(
                "No review channel is set, so owners get reports in private messages.",
                "Choose a private channel for your team in App Home.",
            )
        )
    elif why := unfit(chosen.review_channel, private=True):
        problems.append(Problem(f"The review channel: {why}", "Fix that in App Home."))
    return problems


def unfit(channel_id: str, *, private: bool = False) -> str | None:
    """Why the bot cannot use a channel, or None if it can. Joins public ones."""
    invite = "Invite Incident Bot to the channel first, with /invite."
    try:
        info = channel_info(channel_id, fresh=True)
    except SlackApiError as error:
        if error_code(error) == "channel_not_found":
            return invite
        raise
    if info.get("is_archived"):
        return "It is archived. Choose another one."
    if info.get("is_ext_shared"):
        return "People outside your workspace are in it. Choose another one."
    if private and not info.get("is_private"):
        return "It is public, so anyone could read along. Choose a private one."
    if not info.get("is_member"):
        if info.get("is_private"):
            return invite
        client.conversations_join(channel=channel_id)
    return None


def create_channel(name: str, *, private: bool, invite: str) -> str:
    """Make a channel and add the person who asked. Returns its ID."""
    channel = client.conversations_create(name=name, is_private=private)["channel"]
    client.conversations_invite(channel=channel["id"], users=invite)
    return channel["id"]
