"""
A chat message without any platform's format.

Text uses Slack's light markup (``*bold*``, ``_italic_``, ``<url|label>``), which the
other platforms translate. Anything a person or client wrote must go through ``esc``
first, so that it cannot ping a channel or pass itself off as a link.
"""

from dataclasses import dataclass, field


def esc(text: object) -> str:
    return (
        str(text if text is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def split(text: str, limit: int = 2900) -> list[str]:
    """Cut escaped text into pieces that fit in one part each, losing nothing."""
    pieces = []
    while len(text) > limit:
        end = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit)) + 1
        if end < limit // 2:
            end = limit
            # Not in the middle of something like &amp;
            start = text.rfind("&", end - 5, end)
            if start != -1 and ";" not in text[start:end]:
                end = start
        pieces.append(text[:end])
        text = text[end:]
    return [*pieces, text]


@dataclass(frozen=True)
class Confirm:
    title: str
    text: str
    button: str
    danger: bool = False


@dataclass(frozen=True)
class Button:
    label: str
    action: str | None = None
    value: str | None = None
    url: str | None = None
    style: str | None = None  # primary or danger
    confirm: Confirm | None = None


@dataclass(frozen=True)
class Header:
    text: str  # plain text, no markup


@dataclass(frozen=True)
class Text:
    text: str
    button: Button | None = None


@dataclass(frozen=True)
class Fields:
    items: list[str]


@dataclass(frozen=True)
class Buttons:
    items: list[Button]


@dataclass(frozen=True)
class Note:
    text: str


@dataclass(frozen=True)
class Divider:
    pass


Part = Header | Text | Fields | Buttons | Note | Divider


@dataclass(frozen=True)
class Message:
    # Shown in notifications, and where the parts cannot be.
    text: str
    parts: list[Part] = field(default_factory=list)
