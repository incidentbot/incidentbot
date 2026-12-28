"""A made-up homeserver that answers like matrix-nio does, without any network."""

from types import SimpleNamespace

import nio

BOT = "@bot:example.com"
OWNER, ALICE, BOB, NOBODY = (
    f"@{n}:example.com" for n in ("olive", "alice", "bob", "noel")
)
STRANGER = "@sam:elsewhere.example"
DIGEST = "!digest:example.com"


class Homeserver:
    """Stands in for nio.AsyncClient."""

    def __init__(self) -> None:
        self.access_token = self.device_id = ""
        self.names = {
            BOT: "Incident Bot",
            OWNER: "Olive Owner",
            ALICE: "Alice Ash",
            BOB: "Bob Birch",
            NOBODY: "Noel Nobody",
        }
        self.rooms: dict[str, SimpleNamespace] = {}
        self.fail: dict[str, tuple[str, str] | Exception] = {}
        self.calls: list[tuple[str, tuple, dict]] = []
        self.syncs: list = []
        self._count = 0
        self.room(DIGEST, {BOT, ALICE, OWNER, NOBODY})

    # ── For tests ─────────────────────────────────────────────────────────────

    def room(self, room_id: str, people: set[str], rule: str = "invite", **state):
        room = SimpleNamespace(
            id=room_id,
            name="",
            members=dict.fromkeys(people, "join"),
            events=[],
            state={
                ("m.room.join_rules", ""): {"join_rule": rule},
                ("m.room.power_levels", ""): {"users": {BOT: 100}, "invite": 0},
            }
            | state,
        )
        self.rooms[room_id] = room
        return room

    def said(self, room_id: str) -> list[str]:
        """The text of every message sent there, edits included."""
        return [e.source["content"]["body"] for e in self.rooms[room_id].events]

    def private_room(self, user: str) -> str | None:
        """The bot's own room with someone, once nobody else is in it."""
        for id, room in self.rooms.items():
            if room.name == "Incident Bot" and set(room.members) == {BOT, user}:
                return id
        return None

    def told(self, user: str) -> list[str]:
        room = self.private_room(user)
        return self.said(room) if room else []

    def write(self, room_id: str, sender: str, body: str, ts: int = 1_700_000_000_000):
        self._count += 1
        event = nio.RoomMessageText.from_dict(
            {
                "type": "m.room.message",
                "event_id": f"$e{self._count}",
                "sender": sender,
                "origin_server_ts": ts,
                "content": {"msgtype": "m.text", "body": body},
            }
        )
        self.rooms[room_id].events.append(event)
        return event

    # ── What nio offers ───────────────────────────────────────────────────────

    def __getattribute__(self, name):
        found = object.__getattribute__(self, name)
        if name.startswith("_") or name not in _API:
            return found

        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            problem = self.fail.get(name)
            if isinstance(problem, Exception):
                raise problem
            if problem and name == "room_get_state_event":
                return self._no_state(*problem)
            if problem:
                return nio.ErrorResponse(problem[1], problem[0])
            return found(*args, **kwargs)

        return call

    @staticmethod
    def _refuse(code: str = "M_FORBIDDEN"):
        return nio.ErrorResponse("no", code)

    @staticmethod
    def _no_state(code: str = "M_FORBIDDEN", message: str = "no"):
        """What nio really does: the error comes back as the room's state."""
        body = {"errcode": code, "error": message}
        answer = nio.RoomGetStateEventResponse(body, "", "", "")
        answer.transport_response = SimpleNamespace(status=403)
        return answer

    def whoami(self):
        return nio.WhoamiResponse(BOT, "DEVICE", False)

    def close(self):
        return None

    def sync(self, timeout=0):
        return self.syncs.pop(0) if self.syncs else self._refuse("M_UNKNOWN")

    def get_profile(self, user_id):
        if user_id not in self.names:
            return self._refuse("M_NOT_FOUND")
        return nio.ProfileGetResponse(self.names[user_id], None, {})

    def room_create(self, name, invite, initial_state, power_level_override, **_):
        self._count += 1
        room = self.room(f"!r{self._count}:example.com", {BOT})
        room.name = name
        room.members |= dict.fromkeys(invite, "invite")
        for item in initial_state:
            room.state[(item["type"], "")] = item["content"]
        room.state[("m.room.power_levels", "")] |= power_level_override or {}
        return nio.RoomCreateResponse(room.id)

    def _inside(self, room_id):
        room = self.rooms.get(room_id)
        return room if room and room.members.get(BOT) == "join" else None

    def join(self, room_id):
        if room_id not in self.rooms:
            return self._refuse()
        self.rooms[room_id].members[BOT] = "join"
        return nio.JoinResponse(room_id)

    def room_invite(self, room_id, user_id):
        if not (room := self._inside(room_id)):
            return self._refuse()
        room.members.setdefault(user_id, "invite")
        return nio.RoomInviteResponse()

    def joined_members(self, room_id):
        if not (room := self._inside(room_id)):
            return self._refuse()
        return nio.JoinedMembersResponse(
            [
                nio.RoomMember(u, self.names.get(u, u), "")
                for u, m in room.members.items()
                if m == "join"
            ],
            room_id,
        )

    def room_get_state(self, room_id):
        if not (room := self._inside(room_id)):
            return self._refuse()
        members = [
            {"type": "m.room.member", "state_key": u, "content": {"membership": m}}
            for u, m in room.members.items()
        ]
        return nio.RoomGetStateResponse(members, room_id)

    def room_get_state_event(self, room_id, kind, key=""):
        if not (room := self._inside(room_id)):
            return self._no_state()
        if (kind, key) not in room.state:
            return self._no_state("M_NOT_FOUND")
        return nio.RoomGetStateEventResponse(
            room.state[(kind, key)], kind, key, room_id
        )

    def room_put_state(self, room_id, kind, content, state_key=""):
        if not (room := self._inside(room_id)):
            return self._refuse()
        room.state[(kind, state_key)] = content
        return nio.RoomPutStateResponse("$state", room_id)

    def room_send(self, room_id, kind, content):
        if not self._inside(room_id):
            return self._refuse()
        self._count += 1
        source = {
            "type": kind,
            "event_id": f"$m{self._count}",
            "sender": BOT,
            "origin_server_ts": 1_700_000_000_000,
            "content": content,
        }
        event = SimpleNamespace(
            event_id=source["event_id"],
            sender=BOT,
            body=content["body"],
            server_timestamp=source["origin_server_ts"],
            source=source,
        )
        self.rooms[room_id].events.append(event)
        return nio.RoomSendResponse(event.event_id, room_id)

    def room_get_event(self, room_id, event_id):
        for event in self.rooms[room_id].events:
            if event.event_id == event_id:
                response = nio.RoomGetEventResponse()
                response.event = event
                return response
        return self._refuse("M_NOT_FOUND")

    def room_messages(self, room_id, start=None, limit=10):
        """Two at a time, so that paging is exercised."""
        events = self.rooms[room_id].events[::-1]
        at = int(start or 0)
        more = str(at + 2) if at + 2 < len(events) else None
        return nio.RoomMessagesResponse(room_id, events[at : at + 2], str(at), more)

    def upload(self, data, **_):
        self.uploaded = data.read()
        return nio.UploadResponse("mxc://example.com/file"), None


_API = {
    name
    for name in vars(Homeserver)
    if not name.startswith("_") and hasattr(nio.AsyncClient, name) and name != "rooms"
}
