"""A chat platform that writes down what it is asked to do."""

from collections import Counter

from incidentbot.chat.message import (
    Button,
    Buttons,
    Fields,
    Header,
    Message,
    Note,
    Text,
)


def words(message: Message) -> str:
    """Everything a message says, as one text."""
    said = [message.text]
    for part in message.parts:
        match part:
            case Header(text) | Note(text) | Text(text):
                said.append(text)
            case Fields(items):
                said += items
            case Buttons(items):
                said += [f"[{b.label}]({b.url or b.action})" for b in items]
    return "\n".join(said)


def buttons(message: Message) -> list[Button]:
    return [b for p in message.parts if isinstance(p, Buttons) for b in p.items]


class FakeChat:
    name = "fake"

    def __init__(self) -> None:
        self.channels: dict[str, dict] = {"C0DIGEST": {"private": False, "people": []}}
        self.posts: list[tuple[str, Message]] = []
        self.edits: list[tuple[str, str, Message]] = []
        self.pins: list[tuple[str, str]] = []
        self.bookmarks: list[tuple[str, str, str]] = []
        self.told: list[tuple[str, Message]] = []
        self.groups: dict[str, list[str]] = {}
        self.calls: Counter = Counter()
        # Method names that fail, and the error each raises.
        self.failing: dict[str, Exception] = {}

    def _call(self, name: str) -> None:
        self.calls[name] += 1
        if error := self.failing.get(name):
            raise error

    def said_in(self, channel: str) -> list[str]:
        return [words(m) for c, m in self.posts if c == channel]

    def mention(self, user_id):
        return f"<@{user_id}>"

    def channel_link(self, channel_id):
        return f"<#{channel_id}>"

    def create_channel(self, name, private):
        self._call("create_channel")
        id = f"C{len(self.channels)}"
        self.channels[id] = {"name": name, "private": private, "people": []}
        return {"id": id, "name": name, "link": f"https://chat.example/{id}"}

    def set_topic(self, channel_id, topic):
        self._call("set_topic")
        self.channels[channel_id]["topic"] = topic

    def invite(self, channel_id, user_ids):
        self._call("invite")
        self.channels[channel_id]["people"] += user_ids

    def make_admin(self, channel_id, user_id):
        self._call("make_admin")

    def post(self, channel_id, message, thread=None):
        self._call("post")
        self.posts.append((channel_id, message))
        return f"m{len(self.posts)}"

    def edit(self, channel_id, ref, message):
        self._call("edit")
        self.edits.append((channel_id, ref, message))

    def pin(self, channel_id, ref):
        self._call("pin")
        self.pins.append((channel_id, ref))

    def bookmark(self, channel_id, title, url):
        self._call("bookmark")
        self.bookmarks.append((channel_id, title, url))

    def archive(self, channel_id):
        self._call("archive")
        self.channels[channel_id]["archived"] = True

    def upload(self, channel_id, filename, title, content, comment):
        self._call("upload")
        return f"https://chat.example/files/{filename}"

    def tell(self, user_id, message):
        self._call("tell")
        self.told.append((user_id, message))

    def tell_in_channel(self, channel_id, user_id, text):
        self._call("tell_in_channel")
        self.told.append((user_id, Message(text)))

    def digest_channel(self):
        return {"id": "C0DIGEST", "private": self.channels["C0DIGEST"]["private"]}

    def is_private(self, channel_id):
        return self.channels[channel_id]["private"]

    def group_by_name(self, name):
        return self.groups.get(name, [])

    def transcript(self, incident):
        return "09:00 Alice: Checkout is slow"

    def collect_pins(self, incident):
        self._call("collect_pins")
        return 0

    def on_ready(self, incident):
        self._call("on_ready")
