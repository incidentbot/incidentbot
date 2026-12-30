"""Asks the homeserver who people are. The core decides what that allows."""

import re
from typing import TYPE_CHECKING

from incidentbot.cache import Cache
from incidentbot.core.directory import Person
from incidentbot.logging import logger

if TYPE_CHECKING:
    from incidentbot.matrix.client import MatrixClient

USER_ID = re.compile(r"@[^\s:]+:\S+")


def server_of(user_or_room: str) -> str:
    """The homeserver in an ID such as @alice:example.com."""
    return user_or_room.partition(":")[2]


class MatrixDirectory:
    def __init__(self, client: "MatrixClient") -> None:
        self._client = client
        self._server = server_of(client.user_id)
        # Short, so that leaving a room takes effect within a minute.
        self._people = Cache(60)
        self._rooms = Cache(30)

    def person(self, user_id: str, *, fresh: bool = False) -> Person | None:
        if not USER_ID.fullmatch(user_id):
            return None
        if server_of(user_id) != self._server:
            # Nobody here can vouch for people on another homeserver.
            return Person(user_id, user_id, is_external=True)
        name = self._people.get(
            user_id, lambda: self._client.profile_name(user_id), fresh
        )
        if name is None:
            return None
        return Person(user_id, name, is_bot=user_id == self._client.user_id)

    def channel_members(self, channel_id: str) -> frozenset[str]:
        return self._rooms.get(
            channel_id, lambda: frozenset(self._client.members(channel_id))
        )

    def group_members(self, group_id: str) -> frozenset[str]:
        """
        Matrix has no groups, so a room stands in for one: giving a room access gives it
        to everyone in that room. Only while it is private, because its admins can open
        it to anyone later.
        """

        def load() -> frozenset[str]:
            if not self._client.is_private(group_id):
                logger.warning("a room with access is not private", room=group_id)
                return frozenset()
            return self.channel_members(group_id)

        return self._rooms.get(("group", group_id), load)

    def name(self, user_id: str) -> str:
        """For showing only, so a failed lookup is not worth stopping for."""
        try:
            person = self.person(user_id)
        except Exception:
            return user_id
        return person.name if person else user_id
