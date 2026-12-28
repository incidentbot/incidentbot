"""
The Matrix API, for code that is not asynchronous.

Calls run on an event loop in a thread of its own. Every failure raises: ``Permanent``
when the homeserver said no, so that nothing is repeated in vain.
"""

import asyncio
import io
import threading
from collections.abc import Callable
from typing import Any

import nio
from aiohttp import ServerDisconnectedError

from incidentbot.addons import registry
from incidentbot.core.outbox import Permanent
from incidentbot.logging import logger
from incidentbot.matrix.directory import server_of

# Asking again cannot change these answers.
_FINAL = {"M_FORBIDDEN", "M_NOT_FOUND", "M_INVALID_PARAM", "M_TOO_LARGE"}


class Refused(Permanent):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def connect() -> "MatrixClient":
    addon = registry.current().addons["matrix"]
    config = addon.config
    return MatrixClient(
        config.homeserver,
        config.user_id,
        addon.env.MATRIX_ACCESS_TOKEN,
        config.device_id,
    )


class MatrixClient:
    def __init__(
        self,
        homeserver: str,
        user_id: str,
        access_token: str,
        device_id: str = "INCIDENTBOT",
        api: Any = None,
    ) -> None:
        self.user_id = user_id
        self._api = api or nio.AsyncClient(
            homeserver,
            user_id,
            # The outbox decides about retries, not the library.
            config=nio.AsyncClientConfig(
                max_limit_exceeded=0, max_timeouts=0, request_timeout=25
            ),
        )
        self._api.access_token = access_token
        self._api.device_id = device_id
        self._loop = asyncio.new_event_loop()
        self._listening = None
        threading.Thread(
            target=self._loop.run_forever, daemon=True, name="matrix"
        ).start()

    def close(self) -> None:
        async def stop() -> None:
            if self._listening:
                self._listening.cancel()
            await self._api.close()

        try:
            asyncio.run_coroutine_threadsafe(stop(), self._loop).result(timeout=10)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        async def call():
            return await getattr(self._api, method)(*args, **kwargs)

        try:
            answer = asyncio.run_coroutine_threadsafe(call(), self._loop).result(30)
        except ServerDisconnectedError as error:
            # The homeserver may have done it before it hung up.
            raise ConnectionResetError("the homeserver hung up") from error
        return self._checked(method, answer)

    @staticmethod
    def _checked(method: str, answer: Any) -> Any:
        # An upload answers with a pair.
        found = answer[0] if isinstance(answer, tuple) else answer
        code, text = None, None
        if isinstance(found, nio.ErrorResponse):
            code, text = found.status_code, found.message
        elif getattr(found.transport_response, "status", 200) >= 400:
            # The library hands over a refused state read as if it were the state.
            body = getattr(found, "content", None) or {}
            code, text = body.get("errcode"), body.get("error")
        else:
            return found
        message = f"Matrix refused {method}: {code} {text}"
        if code in _FINAL:
            raise Refused(code, message)
        raise RuntimeError(message)

    # ── Rooms ─────────────────────────────────────────────────────────────────

    def whoami(self) -> str:
        return self._call("whoami").user_id

    def create_room(
        self,
        name: str,
        *,
        private: bool = True,
        invite: list[str] | None = None,
        direct: bool = False,
    ) -> str:
        def state(kind: str, **content: str) -> dict[str, Any]:
            return {"type": kind, "state_key": "", "content": content}

        # In a direct room, whoever joins later cannot read what came before.
        history = "invited" if direct else "shared"
        return self._call(
            "room_create",
            name=name,
            # People from other homeservers must be invited; never let them walk in.
            federate=private,
            is_direct=direct,
            invite=invite or [],
            initial_state=[
                state("m.room.join_rules", join_rule="invite" if private else "public"),
                state("m.room.guest_access", guest_access="forbidden"),
                state("m.room.history_visibility", history_visibility=history),
            ],
            power_level_override={"invite": 100} if direct else None,
        ).room_id

    def join(self, room_id: str) -> None:
        self._call("join", room_id)

    def invite(self, room_id: str, user_id: str) -> None:
        self._call("room_invite", room_id, user_id)

    def is_private(self, room_id: str) -> bool:
        """Invite-only, unreadable from outside, and only our own people in it."""
        rule = self.state(room_id, "m.room.join_rules", {})
        history = self.state(room_id, "m.room.history_visibility", {})
        ours = server_of(self.user_id)
        return (
            rule.get("join_rule", "invite") == "invite"
            and history.get("history_visibility") != "world_readable"
            and all(server_of(u) == ours for u in self.in_or_invited(room_id))
        )

    def members(self, room_id: str) -> dict[str, str]:
        """Everyone in the room, and their names."""
        found = self._call("joined_members", room_id).members
        return {m.user_id: m.display_name or m.user_id for m in found}

    def in_or_invited(self, room_id: str) -> set[str]:
        return {
            event["state_key"]
            for event in self._call("room_get_state", room_id).events
            if event["type"] == "m.room.member"
            and event["content"].get("membership") in {"join", "invite"}
        }

    def state(self, room_id: str, kind: str, default: dict | None = None) -> dict:
        """
        Read one setting of a room.

        Only a clear "there is none" gives the default. Anything else raises, so that
        a failed read is never mistaken for an empty value and written back.
        """
        try:
            return dict(self._call("room_get_state_event", room_id, kind).content)
        except Refused as error:
            if error.code != "M_NOT_FOUND" or default is None:
                raise
            return default

    def set_state(self, room_id: str, kind: str, content: dict, key: str = "") -> None:
        self._call("room_put_state", room_id, kind, content, state_key=key)

    # ── Messages ──────────────────────────────────────────────────────────────

    def send(self, room_id: str, content: dict[str, Any]) -> str:
        return self._call("room_send", room_id, "m.room.message", content).event_id

    def upload(self, filename: str, content: str, mimetype: str) -> str:
        data = content.encode()
        return self._call(
            "upload",
            io.BytesIO(data),
            content_type=mimetype,
            filename=filename,
            filesize=len(data),
        ).content_uri

    def event(self, room_id: str, event_id: str) -> Any:
        return self._call("room_get_event", room_id, event_id).event

    def history(self, room_id: str) -> list[Any]:
        """Every event in the room, oldest first."""
        found: list[Any] = []
        start = None
        while True:
            page = self._call("room_messages", room_id, start=start, limit=500)
            found += page.chunk
            if not page.chunk or not page.end or page.end == start:
                return found[::-1]
            start = page.end

    # ── People ────────────────────────────────────────────────────────────────

    def profile_name(self, user_id: str) -> str | None:
        """Someone's name, or None if the homeserver does not know them."""
        try:
            return self._call("get_profile", user_id).displayname or user_id
        except Refused as error:
            if error.code == "M_NOT_FOUND":
                return None
            raise

    # ── Listening ─────────────────────────────────────────────────────────────

    def listen(self, hear: Callable[[str, Any], None]) -> None:
        """Call ``hear`` with each new message. It must not wait for anything."""

        async def begin() -> None:
            self._listening = asyncio.ensure_future(self._sync(hear))

        asyncio.run_coroutine_threadsafe(begin(), self._loop).result(timeout=10)

    async def _sync(self, hear: Callable[[str, Any], None]) -> None:
        caught_up = False
        while True:
            try:
                answer = await self._api.sync(timeout=30000 if caught_up else 0)
                self._checked("sync", answer)
                for room_id, invitation in answer.rooms.invite.items():
                    try:
                        await self._answer(room_id, invitation)
                    except Exception as error:
                        # What was said in other rooms still has to be heard.
                        logger.warning(
                            "could not join a room", room=room_id, error=str(error)
                        )
                # What was said before the bot started is not for it to act on.
                if caught_up:
                    for room_id, room in answer.rooms.join.items():
                        for event in room.timeline.events:
                            if isinstance(event, nio.RoomMessageText):
                                hear(room_id, event)
                caught_up = True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.exception("could not read from Matrix", error=error)
                await asyncio.sleep(5)

    async def _answer(self, room_id: str, invitation: Any) -> None:
        """Join when someone on the bot's own homeserver asks. Leave the rest."""
        inviters = {
            event.sender
            for event in invitation.invite_state
            if isinstance(event, nio.InviteMemberEvent)
            and event.state_key == self.user_id
        }
        if any(server_of(i) == server_of(self.user_id) for i in inviters):
            self._checked("join", await self._api.join(room_id))
        else:
            logger.warning("ignored an invitation from another server", room=room_id)
