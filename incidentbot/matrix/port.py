"""Matrix, as the rest of the bot sees it."""

import re
import threading
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from incidentbot.addons import registry
from incidentbot.chat.message import Message
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import preferences, provisioning
from incidentbot.core.actor import Actor
from incidentbot.core.service import execute
from incidentbot.logging import logger
from incidentbot.matrix import render, widgets
from incidentbot.matrix.client import MatrixClient, Refused
from incidentbot.matrix.directory import MatrixDirectory, server_of
from incidentbot.models import database as db

ADMIN = 100  # what Matrix clients call an admin


class MatrixPort:
    name = "matrix"

    def __init__(self, client: MatrixClient, directory: MatrixDirectory) -> None:
        self.client = client
        self.directory = directory
        self._private_rooms = threading.Lock()

    def mention(self, user_id: str) -> str:
        return render.person_link(user_id)

    def _link(self, room_id: str, event_id: str = "") -> str:
        event = f"/{event_id}" if event_id else ""
        return f"{render.TO}{room_id}{event}?via={server_of(self.client.user_id)}"

    def channel_link(self, channel_id: str) -> str:
        return f"<{self._link(channel_id)}|incident room>"

    # ── Rooms ─────────────────────────────────────────────────────────────────

    def create_channel(self, name: str, private: bool) -> dict[str, str]:
        # A retry after a lost answer can leave an empty room behind. Nobody is in
        # it but the bot, so nothing leaks.
        room = self.client.create_room(name, private=private)
        return {"id": room, "name": name, "link": self._link(room)}

    def set_topic(self, channel_id: str, topic: str) -> None:
        self.client.set_state(
            channel_id, "m.room.topic", {"topic": render.plain(topic)}
        )

    def invite(self, channel_id: str, user_ids: list[str]) -> None:
        present = self.client.in_or_invited(channel_id)
        for user in user_ids:
            if user not in present:
                self.client.invite(channel_id, user)

    def make_admin(self, channel_id: str, user_id: str) -> None:
        levels = self.client.state(channel_id, "m.room.power_levels")
        users = dict(levels.get("users") or {})
        if users.get(user_id, 0) < ADMIN:
            levels["users"] = users | {user_id: ADMIN}
            self.client.set_state(channel_id, "m.room.power_levels", levels)

    def bookmark(self, channel_id: str, title: str, url: str) -> None:
        """Matrix has no bookmarks, so this is a pinned message."""
        ref = self.post(channel_id, Message(f"🔖 {title}: {url}"))
        self.pin(channel_id, ref)

    def archive(self, channel_id: str) -> None:
        """Matrix cannot archive a room, so this makes it read-only."""
        levels = self.client.state(channel_id, "m.room.power_levels")
        if levels.get("events_default") != ADMIN:
            self.post(channel_id, Message("This room is archived and now read-only."))
            levels["events_default"] = ADMIN
            self.client.set_state(channel_id, "m.room.power_levels", levels)

    def is_private(self, channel_id: str) -> bool:
        """Invite-only, unreadable from outside, and only our own people in it."""
        rule = self.client.state(channel_id, "m.room.join_rules", {})
        history = self.client.state(channel_id, "m.room.history_visibility", {})
        ours = server_of(self.client.user_id)
        return (
            rule.get("join_rule", "invite") == "invite"
            and history.get("history_visibility") != "world_readable"
            and all(server_of(u) == ours for u in self.client.in_or_invited(channel_id))
        )

    @staticmethod
    def digest_room() -> str | None:
        config = registry.current().addons["matrix"].config
        return preferences.load().digest_channel or config.digest_room_id

    def digest_channel(self) -> dict | None:
        room = self.digest_room()
        if room is None:
            return None
        try:
            private = self.is_private(room)
        except Exception as error:
            # Better to say too little there than nothing at all.
            logger.warning("could not read the digest room", room=room, error=error)
            private = False
        return {"id": room, "private": private}

    def join_digest(self) -> None:
        if room := self.digest_room():
            try:
                self.client.join(room)
            except Exception as error:
                logger.error("could not join the digest room", room=room, error=error)

    # ── Messages ──────────────────────────────────────────────────────────────

    def post(self, channel_id: str, message: Message, thread: str | None = None) -> str:
        content = render.content(message)
        if thread:
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": thread,
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": thread},
            }
        return self.client.send(channel_id, content)

    def edit(self, channel_id: str, ref: str, message: Message) -> None:
        content = render.content(message)
        self.client.send(
            channel_id,
            content
            | {
                "body": f"* {content['body']}",
                "m.new_content": content,
                "m.relates_to": {"rel_type": "m.replace", "event_id": ref},
                # An edit is not news for anyone.
                "m.mentions": {},
            },
        )

    def pin(self, channel_id: str, ref: str) -> None:
        pinned = self.client.state(channel_id, "m.room.pinned_events", {})
        refs = pinned.get("pinned") or []
        if ref not in refs:
            self.client.set_state(
                channel_id, "m.room.pinned_events", {"pinned": [*refs, ref]}
            )

    def upload(
        self, channel_id: str, filename: str, title: str, content: str, comment: str
    ) -> str | None:
        kind = "text/markdown" if filename.endswith(".md") else "text/plain"
        url = self.client.upload(filename, content, f"{kind}; charset=utf-8")
        ref = self.client.send(
            channel_id,
            {
                "msgtype": "m.file",
                "body": filename,
                "filename": filename,
                "url": url,
                "info": {"mimetype": kind, "size": len(content.encode())},
            },
        )
        self.post(channel_id, Message(comment))
        return self._link(channel_id, ref)

    # ── Private messages ──────────────────────────────────────────────────────

    def is_only(self, room_id: str, user_id: str) -> bool:
        """Whether a room holds this person and the bot, with nobody else invited."""
        try:
            return self.client.in_or_invited(room_id) == {user_id, self.client.user_id}
        except Refused:
            return False  # the bot is not in it any more

    def private_room(self, user_id: str) -> str:
        with self._private_rooms:
            key = f"private_room_{user_id}"
            room = provisioning.remember(key)
            if room is None or not self.is_only(room, user_id):
                room = self.client.create_room(
                    "Incident Bot", invite=[user_id], direct=True
                )
                provisioning.remember(key, room)
            return room

    def tell(self, user_id: str, message: Message) -> None:
        self.post(self.private_room(user_id), message)

    def tell_in_channel(self, channel_id: str, user_id: str, text: str) -> None:
        """Matrix has no such messages, so it goes to the person's private room."""
        self.tell(user_id, Message(text))

    # ── Reading ───────────────────────────────────────────────────────────────

    def group_by_name(self, name: str) -> list[str]:
        """A group is a room here, named by its ID."""
        if not name.startswith("!"):
            return []
        members = self.directory.group_members(name)
        return sorted(members - {self.client.user_id})

    def transcript(self, incident: db.IncidentRecord) -> str:
        zone = ZoneInfo(settings.options.timezone)
        lines = [f"Matrix room history for incident {incident.channel_name}"]
        for event in self.client.history(incident.channel_id):
            if text := _text(event):
                when = datetime.fromtimestamp(event.server_timestamp / 1000, zone)
                who = self.directory.name(event.sender)
                lines.append(f"* {when:%Y-%m-%d %H:%M:%S %Z} {who}: {text}")
        return "\n".join(lines) + "\n"

    def collect_pins(self, incident: db.IncidentRecord) -> int:
        room = incident.channel_id
        if not room:
            return 0
        found = 0
        pinned = self.client.state(room, "m.room.pinned_events", {})
        for ref in pinned.get("pinned") or []:
            try:
                event = self.client.event(room, ref)
            except Refused:
                continue  # removed, or from before the bot could read along
            if event.sender == self.client.user_id or not (text := _text(event)):
                continue
            entry = c.CaptureMessage(
                incident_id=incident.id,
                # When it was sent, which is where it belongs in the timeline.
                message_ts=f"{event.server_timestamp / 1000:.3f}",
                text=text,
                author=self.directory.name(event.sender),
            )
            found += execute(entry, Actor.system("Incident Bot")).data["created"]
        return found

    def on_ready(self, incident: db.IncidentRecord) -> None:
        if preferences.load().widgets_enabled:
            widgets.register_controls(self.client, incident)


def _text(event: Any) -> str:
    text = getattr(event, "body", None) or ""
    # An edit repeats the message with a star in front.
    return re.sub(r"^\* ", "", text).strip()
