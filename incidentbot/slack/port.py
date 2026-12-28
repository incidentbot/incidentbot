"""Slack, as the rest of the bot sees it."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from slack_sdk.errors import SlackApiError
from sqlmodel import Session, select

from incidentbot.chat.message import Message
from incidentbot.configuration.settings import settings
from incidentbot.core import preferences
from incidentbot.logging import logger
from incidentbot.models import database as db
from incidentbot.slack import pins, render
from incidentbot.slack.client import (
    call,
    channel_info,
    client,
    error_code,
    find_channel,
    identity,
    pages,
)
from incidentbot.slack.directory import SlackDirectory


class SlackPort:
    name = "slack"

    def __init__(self, directory: SlackDirectory) -> None:
        self._directory = directory

    def mention(self, user_id: str) -> str:
        return f"<@{user_id}>"

    def channel_link(self, channel_id: str) -> str:
        return f"<#{channel_id}>"

    # ── Channels ──────────────────────────────────────────────────────────────

    def create_channel(self, name: str, private: bool) -> dict[str, str]:
        for attempt in range(1, 10):
            wanted = name if attempt == 1 else f"{name}-{attempt}"
            try:
                made = call(
                    client.conversations_create,
                    name=wanted,
                    is_private=private,
                    _expected={"name_taken"},
                )
                return self._made(made["channel"])
            except SlackApiError as error:
                if error_code(error) != "name_taken":
                    raise
            if ours := self._left_behind(wanted, private):
                return self._made(ours)
            # Someone else's channel. Never post an incident into it.
        raise RuntimeError(f"every channel name like {name} is taken")

    @staticmethod
    def _made(channel: dict) -> dict[str, str]:
        link = f"{identity()['url']}/archives/{channel['id']}"
        return {"id": channel["id"], "name": channel["name"], "link": link}

    @staticmethod
    def _left_behind(name: str, private: bool) -> dict | None:
        """A channel the bot made on an earlier try but never got to use."""
        for channel in pages(
            client.conversations_list,
            "channels",
            exclude_archived=True,
            limit=1000,
            types="private_channel" if private else "public_channel",
        ):
            if channel["name"] != name:
                continue
            if channel.get("creator") != identity()["user_id"]:
                return None
            with Session(db.engine) as session:
                i = db.IncidentRecord
                used = session.exec(
                    select(i.id).where(i.channel_id == channel["id"])
                ).first()
            return None if used else channel
        return None

    def set_topic(self, channel_id: str, topic: str) -> None:
        call(client.conversations_setTopic, channel=channel_id, topic=topic[:250])

    def invite(self, channel_id: str, user_ids: list[str]) -> None:
        present = self._directory.channel_members(channel_id)
        missing = [u for u in user_ids if u not in present]
        present_already = {"already_in_channel", "cant_invite_self"}
        for user in missing:
            try:
                call(
                    client.conversations_invite,
                    channel=channel_id,
                    users=user,
                    _expected=present_already,
                )
            except SlackApiError as error:
                if error_code(error) not in present_already:
                    raise

    def make_admin(self, channel_id: str, user_id: str) -> None:
        """Slack channels have no such thing."""

    def bookmark(self, channel_id: str, title: str, url: str) -> None:
        emoji = settings.icons.get("slack", {}).get("meeting")
        call(
            client.bookmarks_add,
            channel_id=channel_id,
            title=title,
            type="link",
            link=url,
            emoji=emoji,
        )

    def archive(self, channel_id: str) -> None:
        call(client.conversations_archive, channel=channel_id)

    def is_private(self, channel_id: str) -> bool:
        # Asked every time: a channel can be made public after it was chosen.
        try:
            info = channel_info(channel_id, fresh=True)
        except SlackApiError as error:
            if error_code(error) == "channel_not_found":
                return False  # deleted, or the bot was removed from it
            raise
        if info.get("is_archived"):
            return False
        return bool(info.get("is_private")) and not info.get("is_ext_shared")

    def digest_channel(self) -> dict | None:
        with Session(db.engine) as session:
            chosen = preferences.load(session).digest_channel
        channel = find_channel(chosen or settings.digest_channel)
        if channel is None:
            logger.warning(
                "the digest channel does not exist, or the bot is not in it",
                channel=chosen or settings.digest_channel,
            )
            return None
        if not channel.get("is_private") and not channel.get("is_member"):
            call(client.conversations_join, channel=channel["id"])
            channel["is_member"] = True
        return {
            "id": channel["id"],
            "private": bool(channel.get("is_private"))
            and not channel.get("is_ext_shared"),
        }

    # ── Messages ──────────────────────────────────────────────────────────────

    def post(self, channel_id: str, message: Message, thread: str | None = None) -> str:
        extra = {"thread_ts": thread} if thread else {}
        sent = call(
            client.chat_postMessage,
            channel=channel_id,
            unfurl_links=False,
            **render.message(message),
            **extra,
        )
        return sent["ts"]

    def edit(self, channel_id: str, ref: str, message: Message) -> None:
        call(client.chat_update, channel=channel_id, ts=ref, **render.message(message))

    def pin(self, channel_id: str, ref: str) -> None:
        try:
            call(
                client.pins_add,
                channel=channel_id,
                timestamp=ref,
                _expected={"already_pinned"},
            )
        except SlackApiError as error:
            if error_code(error) != "already_pinned":
                raise

    def tell(self, user_id: str, message: Message) -> None:
        self.post(user_id, message)

    def tell_in_channel(self, channel_id: str, user_id: str, text: str) -> None:
        call(client.chat_postEphemeral, channel=channel_id, user=user_id, text=text)

    def upload(
        self, channel_id: str, filename: str, title: str, content: str, comment: str
    ) -> str | None:
        answer = call(
            client.files_upload_v2,
            channel=channel_id,
            content=content,
            filename=filename,
            title=title,
            initial_comment=comment,
        )
        file = answer.get("file") or {}
        if file.get("id") and not file.get("permalink"):
            file = client.files_info(file=file["id"]).get("file") or {}
        return file.get("permalink")

    # ── Reading ───────────────────────────────────────────────────────────────

    def group_by_name(self, name: str) -> list[str]:
        for group in client.usergroups_list().get("usergroups") or []:
            if name in {group["handle"], group["id"]}:
                return sorted(self._directory.group_members(group["id"]))
        return []

    def transcript(self, incident: db.IncidentRecord) -> str:
        zone = ZoneInfo(settings.options.timezone)
        lines = [f"Slack channel history for incident {incident.channel_name}"]
        for item in reversed(list(pins.history(incident.channel_id))):
            text = item.get("text") or ""
            if not text or "This content can't be displayed." in text:
                continue
            who = item.get("user")
            name = self._directory.name(who) if who else item.get("username", "A bot")
            when = datetime.fromtimestamp(float(item["ts"]), zone)
            text = re.sub(
                r"<@([A-Z0-9]+)(?:\|[^>]*)?>",
                lambda m: f"@{self._directory.name(m.group(1))}",
                text,
            )
            lines.append(f"* {when:%Y-%m-%d %H:%M:%S %Z} {name}: {text}")
        return "\n".join(lines) + "\n"

    def collect_pins(self, incident: db.IncidentRecord) -> int:
        return pins.collect(incident, self._directory)

    def on_ready(self, incident: db.IncidentRecord) -> None:
        pass
