"""Saves messages people mark with the pin emoji."""

import re
from collections.abc import Iterator

import requests

from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core.actor import Actor
from incidentbot.core.service import execute
from incidentbot.logging import logger
from incidentbot.models import database as db
from incidentbot.slack.client import channel_info, client, identity, pages
from incidentbot.slack.directory import SlackDirectory

MAX_IMAGE_BYTES = 10 * 1024 * 1024


def history(channel_id: str) -> Iterator[dict]:
    """Every message in a channel, newest first."""
    return pages(
        client.conversations_history, "messages", channel=channel_id, limit=200
    )


def message_at(channel_id: str, ts: str) -> dict | None:
    found = client.conversations_history(
        channel=channel_id, inclusive=True, oldest=ts, limit=1
    )["messages"]
    return found[0] if found and found[0]["ts"] == ts else None


def readable(text: str, directory: SlackDirectory) -> str:
    """Replace Slack's IDs and link markup with what people see."""

    def channel(match: re.Match) -> str:
        try:
            return f"#{channel_info(match.group(1))['name']}"
        except Exception:
            return match.group(0)

    text = re.sub(r"<#([A-Z0-9]+)(?:\|[^>]*)?>", channel, text)
    text = re.sub(r"<(https?://[^|>]+)(?:\|[^>]+)?>", r"\1", text)
    text = re.sub(
        r"<@([A-Z0-9]+)(?:\|[^>]*)?>",
        lambda m: f"@{directory.name(m.group(1))}",
        text,
    )
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").strip()


def _download(file: dict) -> bytes | None:
    """Fetch an image. Slack asks for the bot's token, so only Slack gets it."""
    url = file.get("url_private") or ""
    if not url.startswith("https://files.slack.com/"):
        logger.warning("not fetching a file from outside Slack", file=file.get("id"))
        return None
    if (file.get("size") or 0) > MAX_IMAGE_BYTES:
        logger.warning("an image is too large to save", file=file.get("id"))
        return None
    try:
        answer = requests.get(
            url,
            headers={"Authorization": f"Bearer {settings.SLACK_BOT_TOKEN}"},
            timeout=(5, 30),
        )
        answer.raise_for_status()
        return answer.content
    except requests.RequestException as error:
        logger.exception("could not download an image", error=error)
        return None


def capture(
    incident_id: int, message: dict, actor: Actor, directory: SlackDirectory
) -> tuple[int, list[str]]:
    """Save one message. Returns how many entries are new, and any problems."""
    base = {"incident_id": incident_id, "message_ts": message["ts"]}
    author = directory.name(message["user"]) if message.get("user") else None
    saved, problems = 0, []

    for file in message.get("files") or []:
        name = file.get("name") or file.get("title") or "unknown"
        if not settings.enable_pinned_images:
            problems.append("Attaching images is currently disabled.")
        elif not (file.get("mimetype") or "").startswith("image/"):
            problems.append(
                "It looks like that's not an image. I can currently only attach images."
            )
        elif (content := _download(file)) is None:
            problems.append(f"I was unable to pin image {name}. Please try again.")
        else:
            command = c.CaptureMessage(
                **base,
                author=author,
                image=content,
                mimetype=file["mimetype"],
                title=name,
            )
            saved += execute(command, actor).data["created"]

    text = readable(message.get("text") or "", directory)
    if text:
        command = c.CaptureMessage(**base, author=author, text=text)
        saved += execute(command, actor).data["created"]
    return saved, problems


def _marked(message: dict) -> bool:
    if message.get("pinned_to"):
        return True
    names = {r.get("name") for r in message.get("reactions") or []}
    return settings.pin_content_reacji in names


def collect(incident: db.IncidentRecord, directory: SlackDirectory) -> int:
    """Save marked messages the bot missed, for example while it was down."""
    if not incident.channel_id:
        return 0
    robot, found = Actor.system("Incident Bot"), 0
    for message in history(incident.channel_id):
        if message.get("user") == identity()["user_id"] or not _marked(message):
            continue
        found += capture(incident.id, message, robot, directory)[0]
    return found
