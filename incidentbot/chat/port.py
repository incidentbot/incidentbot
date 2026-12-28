"""What the bot needs from a chat platform."""

from typing import Protocol

from incidentbot.chat.message import Message
from incidentbot.models.database import IncidentRecord


class Unavailable(Exception):
    """No chat platform is connected."""


class Chat(Protocol):
    """
    Every method raises when it fails. ``outbox.Permanent`` means a retry cannot help.
    Results are plain JSON, because the outbox stores them.
    """

    name: str

    def mention(self, user_id: str) -> str: ...

    def channel_link(self, channel_id: str) -> str: ...

    def create_channel(self, name: str, private: bool) -> dict[str, str]:
        """Return its id, name and link. Reuses a channel left by an earlier try."""

    def set_topic(self, channel_id: str, topic: str) -> None: ...

    def invite(self, channel_id: str, user_ids: list[str]) -> None: ...

    def make_admin(self, channel_id: str, user_id: str) -> None: ...

    def post(
        self, channel_id: str, message: Message, thread: str | None = None
    ) -> str: ...

    def edit(self, channel_id: str, ref: str, message: Message) -> None: ...

    def pin(self, channel_id: str, ref: str) -> None: ...

    def bookmark(self, channel_id: str, title: str, url: str) -> None: ...

    def archive(self, channel_id: str) -> None: ...

    def upload(
        self, channel_id: str, filename: str, title: str, content: str, comment: str
    ) -> str | None:
        """Share a text file and return a link to it."""

    def tell(self, user_id: str, message: Message) -> None:
        """Send someone a private message."""

    def tell_in_channel(self, channel_id: str, user_id: str, text: str) -> None:
        """Say something only one person in a channel can see, where possible."""

    def digest_channel(self) -> dict | None:
        """The id of the announcements channel and whether it is private."""

    def is_private(self, channel_id: str) -> bool: ...

    def group_by_name(self, name: str) -> list[str]: ...

    def transcript(self, incident: IncidentRecord) -> str: ...

    def collect_pins(self, incident: IncidentRecord) -> int:
        """Save pinned messages the bot missed. Returns how many."""

    def on_ready(self, incident: IncidentRecord) -> None:
        """Anything special to the platform once the channel exists."""


_chat: Chat | None = None


def use(chat: Chat | None) -> None:
    global _chat
    _chat = chat


def current() -> Chat:
    if _chat is None:
        raise Unavailable("No chat platform is connected.")
    return _chat
