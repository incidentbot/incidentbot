"""Turns neutral messages into Slack blocks, within Slack's limits."""

import re
from typing import Any

from incidentbot.chat.message import (
    Button,
    Buttons,
    Divider,
    Fields,
    Header,
    Message,
    Note,
    Part,
    Text,
    clip,
)

Block = dict[str, Any]


def plain(text: str, limit: int = 150) -> Block:
    return {"type": "plain_text", "text": clip(text, limit), "emoji": True}


def mrkdwn(text: str, limit: int = 3000) -> Block:
    return {"type": "mrkdwn", "text": clip(text, limit)}


def button(item: Button) -> Block:
    label = re.sub(r"\W+", "_", item.label.lower()).strip("_")
    block: Block = {
        "type": "button",
        "text": plain(item.label, 75),
        "action_id": item.action or f"link.{label}",
    }
    if item.value is not None:
        block["value"] = item.value
    if item.url:
        block["url"] = item.url
    if item.style:
        block["style"] = item.style
    if item.confirm:
        block["confirm"] = {
            "title": plain(item.confirm.title, 100),
            "text": mrkdwn(item.confirm.text, 300),
            "confirm": plain(item.confirm.button, 30),
            "deny": plain("Cancel", 30),
        } | ({"style": "danger"} if item.confirm.danger else {})
    return block


def _part(part: Part) -> list[Block]:
    match part:
        case Header():
            return [{"type": "header", "text": plain(part.text)}]
        case Text():
            block: Block = {"type": "section", "text": mrkdwn(part.text or " ")}
            if part.button:
                block["accessory"] = button(part.button)
            return [block]
        case Fields():
            return [
                {
                    "type": "section",
                    "fields": [mrkdwn(f, 2000) for f in part.items[start : start + 10]],
                }
                for start in range(0, len(part.items), 10)
            ]
        case Buttons():
            items = [button(b) for b in part.items]
            seen: set[str] = set()
            for number, item in enumerate(items):
                # Slack refuses two buttons with the same ID in one row.
                if item["action_id"] in seen:
                    item["action_id"] += f".{number}"
                seen.add(item["action_id"])
            return [
                {"type": "actions", "elements": items[start : start + 25]}
                for start in range(0, len(items), 25)
            ]
        case Note():
            return [{"type": "context", "elements": [mrkdwn(part.text)]}]
        case Divider():
            return [{"type": "divider"}]


def blocks(parts: list[Part], limit: int = 50) -> list[Block]:
    made = [block for part in parts for block in _part(part)]
    if len(made) > limit:
        made = [*made[: limit - 1], *_part(Note("There is more than fits here."))]
    return made


def message(item: Message) -> dict[str, Any]:
    """The arguments of chat.postMessage and its relatives."""
    arguments: dict[str, Any] = {"text": clip(item.text, 3000)}
    if item.parts:
        arguments["blocks"] = blocks(item.parts)
    return arguments
