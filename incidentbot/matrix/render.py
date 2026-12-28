"""Turns a message into plain text and HTML for Matrix."""

import re
from html import escape
from urllib.parse import quote, unquote

from incidentbot.chat.message import (
    Button,
    Buttons,
    Fields,
    Header,
    Message,
    Note,
    Text,
)

TO = "https://matrix.to/#/"

_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|([^>]*))?>")
_PERSON = re.compile(rf"<{re.escape(TO)}(@[^|>]+)\|")
_BOLD = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_ITALIC = re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_CODE = re.compile(r"`([^`\n]+)`")
_EMOJI = {
    ":fire:": "🔥",
    ":fire_extinguisher:": "🧯",
    ":hourglass_flowing_sand:": "⏳",
    ":rotating_light:": "🚨",
    ":tada:": "🎉",
    ":warning:": "⚠️",
    ":wave:": "👋",
    ":white_check_mark:": "✅",
    ":x:": "❌",
}

# Matrix has no buttons, so each one becomes the command that does the same.
_HINTS = {
    "incident.add_event_modal": "note <text>",
    "incident.archive_incident_channel": "archive",
    "incident.edit_details": "details <description|components|impact> <text>",
    "incident.export_chat_logs": "export",
    "incident.generate_postmortem": "postmortem",
    "incident.get_help_for_this_incident": "help",
    "incident.join_channel": "enter {value}",
    "incident.leave_this_incident": "leave <role>",
    "incident.no_workaround": "workaround none",
    "incident.release_contacts": "contacts <logs|release|rollback> <who>",
    "incident.sync_postmortem": "postmortem sync",
    "incident.workaround": "workaround <text>",
    "incident_update_modal": "update <message>",
    "proposal.approve": "approve {value}",
    "proposal.discard": "discard {value}",
    "proposal.edit": "edit {value} <field> <text>",
    "report.close": "close-report {value} <reply>",
    "report.open_incident": "accept {value} <components>",
}


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def person_link(user_id: str) -> str:
    return f"<{TO}{quote(user_id, safe='@:')}|{user_id}>"


def hint(button: Button) -> str | None:
    """The command that does what a button would."""
    action = button.action or ""
    if action.startswith("incident.join_this_incident_"):
        return "!incident join <role>"
    if match := re.fullmatch(r"reminder\.snooze\.(.+)\.\d+", action):
        return f"!incident snooze {match[1]} <minutes>"
    if match := re.fullmatch(r"reminder\.dismiss\.(.+)", action):
        return f"!incident stop {match[1]}"
    known = _HINTS.get(action)
    if known is None:
        return None
    # An approval may carry the revision it was shown with.
    value = (button.value or "").replace(":", " ").strip()
    return "!incident " + known.replace("{value}", value)


def _emoji(text: str) -> str:
    return re.sub(r":[a-z_]+:", lambda m: _EMOJI.get(m[0], m[0]), text)


def plain(markup: str) -> str:
    """The light markup without any formatting."""

    def link(match: re.Match) -> str:
        url, label = match[1], match[2]
        if not label or url.startswith(TO + "@"):
            return label or url
        return f"{label} ({url})"

    # Links first: they may hold characters that mean something else outside them.
    text = _LINK.sub(link, markup)
    for pattern in (_BOLD, _ITALIC):
        text = pattern.sub(r"\1", text)
    return unescape(_emoji(text))


def html(markup: str) -> str:
    """The light markup as HTML. Whatever is not markup is escaped."""
    return "<br>".join(_line(line) for line in markup.replace("\0", "").split("\n"))


def _line(line: str) -> str:
    # A quote starts with a real ">". One that a person typed was escaped before.
    if line.startswith(">"):
        return f"<blockquote>{_line(line[1:].strip())}</blockquote>"
    links: list[str] = []

    def keep(match: re.Match) -> str:
        url = escape(unescape(match[1]))
        label = escape(unescape(match[2] or match[1]))
        links.append(f'<a href="{url}">{label}</a>')
        return f"\0{len(links) - 1}\0"

    text = escape(unescape(_emoji(_LINK.sub(keep, line))))
    text = _CODE.sub(r"<code>\1</code>", text)
    text = _BOLD.sub(r"<b>\1</b>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    return re.sub(r"\0(\d+)\0", lambda m: links[int(m[1])], text)


def _parts(message: Message) -> tuple[list[tuple[str, str]], list[str]]:
    """Pairs of plain text and HTML, and the commands that stand in for buttons."""
    if not message.parts:
        return [(plain(message.text), html(message.text))], []
    pairs: list[tuple[str, str]] = []
    hints: list[str] = []

    def buttons(items: list[Button]) -> None:
        for item in items:
            if item.url:
                markup = f"<{item.url}|{item.label.replace('>', '')}>"
                pairs.append((plain(markup), html(markup)))
            elif (found := hint(item)) and found not in hints:
                hints.append(found)

    for part in message.parts:
        match part:
            case Header(text):
                text = _emoji(text)
                pairs.append((text, f"<h4>{escape(text)}</h4>"))
            case Text(text, button):
                pairs.append((plain(text), html(text)))
                buttons([button] if button else [])
            case Fields(items):
                pairs += [(plain(item), html(item)) for item in items]
            case Note(text):
                pairs.append((plain(text), f"<i>{html(text)}</i>"))
            case Buttons(items):
                buttons(items)
    return pairs, hints


def content(message: Message) -> dict[str, object]:
    pairs, hints = _parts(message)
    text = "\n".join(p for p, _ in pairs)
    formatted = "".join(h if h.startswith("<h4>") else f"<p>{h}</p>" for _, h in pairs)
    if hints:
        text += "\n\nYou can send:\n" + "\n".join(hints)
        listed = "<br>".join(f"<code>{escape(h)}</code>" for h in hints)
        formatted += f"<p>You can send:<br>{listed}</p>"
    everything = message.text + "".join(
        "\n".join(p.items) if isinstance(p, Fields) else getattr(p, "text", "")
        for p in message.parts
    )
    return {
        "msgtype": "m.text",
        "body": text,
        "format": "org.matrix.custom.html",
        "formatted_body": formatted,
        # Newer clients only notify the people named here.
        "m.mentions": {
            "user_ids": sorted({unquote(u) for u in _PERSON.findall(everything)})
        },
    }
