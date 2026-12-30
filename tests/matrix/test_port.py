from types import SimpleNamespace

import nio
import pytest

from incidentbot.chat.message import Message
from incidentbot.core.outbox import Permanent
from incidentbot.matrix import setup
from incidentbot.cache import Cache
from incidentbot.matrix.client import MatrixClient
from tests.matrix.homeserver import (
    ALICE,
    BOB,
    BOT,
    DIGEST,
    NOBODY,
    OWNER,
    STRANGER,
)

LEVELS = ("m.room.power_levels", "")
PINS = ("m.room.pinned_events", "")


@pytest.mark.parametrize("code", ["M_FORBIDDEN", "M_NOT_FOUND"])
def test_a_clear_no_is_not_retried(chat, server, code):
    server.fail["room_send"] = (code, "no")
    with pytest.raises(Permanent):
        chat.post(DIGEST, Message("hello"))


@pytest.mark.parametrize(
    "problem, kind",
    [
        (("M_LIMIT_EXCEEDED", "slow down"), RuntimeError),
        (("M_UNKNOWN", "oops"), RuntimeError),
        (TimeoutError(), TimeoutError),
    ],
)
def test_other_failures_raise_and_can_be_retried(chat, server, problem, kind):
    server.fail["room_send"] = problem
    with pytest.raises(kind) as caught:
        chat.post(DIGEST, Message("hello"))
    assert not isinstance(caught.value, Permanent)


@pytest.mark.parametrize(
    "change",
    [
        lambda chat: chat.make_admin(DIGEST, ALICE),
        lambda chat: chat.pin(DIGEST, "$new"),
        lambda chat: chat.archive(DIGEST),
    ],
)
@pytest.mark.parametrize("code", ["M_FORBIDDEN", "M_UNKNOWN"])
def test_a_failed_read_never_overwrites_the_room(chat, server, change, code):
    server.rooms[DIGEST].state[PINS] = {"pinned": ["$old"]}
    before = dict(server.rooms[DIGEST].state)
    server.fail["room_get_state_event"] = (code, "no")
    with pytest.raises(Exception, match="Matrix refused"):
        change(chat)
    assert server.rooms[DIGEST].state == before


def test_pins_and_admins_are_added_to_what_is_there(chat, server):
    chat.pin(DIGEST, "$one")
    chat.pin(DIGEST, "$two")
    chat.pin(DIGEST, "$two")
    chat.make_admin(DIGEST, ALICE)
    state = server.rooms[DIGEST].state
    assert state[PINS] == {"pinned": ["$one", "$two"]}
    assert state[LEVELS] == {"users": {BOT: 100, ALICE: 100}, "invite": 0}


@pytest.mark.parametrize("private, rule", [(True, "invite"), (False, "public")])
def test_new_rooms(chat, server, private, rule):
    made = chat.create_channel("inc-1", private)
    state = server.rooms[made["id"]].state
    assert state[("m.room.join_rules", "")] == {"join_rule": rule}
    assert state[("m.room.guest_access", "")] == {"guest_access": "forbidden"}
    # Others cannot let themselves in from another homeserver.
    assert server.calls[-1][2]["federate"] is private


@pytest.mark.parametrize(
    "rule, people, state, private",
    [
        ("invite", {BOT, ALICE}, {}, True),
        ("public", {BOT, ALICE}, {}, False),
        ("restricted", {BOT}, {}, False),
        ("invite", {BOT, STRANGER}, {}, False),
        ("invite", {BOT}, {"history_visibility": "world_readable"}, False),
    ],
)
def test_what_counts_as_private(chat, server, rule, people, state, private):
    room = server.room(DIGEST, people, rule)
    room.state[("m.room.history_visibility", "")] = state
    assert chat.is_private(DIGEST) is private
    assert chat.digest_channel() == {"id": DIGEST, "private": private}


def test_an_unreadable_digest_room_counts_as_public(chat, server):
    server.fail["room_get_state_event"] = ("M_UNKNOWN", "oops")
    assert chat.digest_channel() == {"id": DIGEST, "private": False}


def test_a_public_digest_room_gets_no_details(chat, server, opened):
    server.room(DIGEST, {BOT}, "public")
    opened()
    assert "Checkout" not in "".join(server.said(DIGEST))
    assert "INC-1" in "".join(server.said(DIGEST)).upper()


@pytest.mark.parametrize("flag", ["restricted", "is_security_incident"])
def test_private_incidents_are_never_announced(chat, server, opened, flag):
    opened(**{flag: True})
    assert server.said(DIGEST) == []


def test_private_messages_reuse_a_room_only_while_nobody_else_is_in_it(chat, server):
    chat.tell(ALICE, Message("one"))
    first = server.private_room(ALICE)
    chat.tell(ALICE, Message("two"))
    assert server.said(first) == ["one", "two"]
    # Only invited, so they could still come in and read along.
    server.rooms[first].members[BOB] = "invite"
    chat.tell(ALICE, Message("three"))
    assert server.told(ALICE) == ["three"]
    assert server.private_room(ALICE) != first


def test_a_private_room_someone_left_is_replaced(chat, server):
    chat.tell(ALICE, Message("one"))
    del server.rooms[server.private_room(ALICE)].members[ALICE]
    chat.tell(ALICE, Message("two"))
    assert server.told(ALICE) == ["two"]


def test_people_cannot_bring_others_into_a_private_room(chat, server):
    room = server.rooms[chat.private_room(ALICE)]
    assert room.state[LEVELS]["invite"] == 100
    assert room.state[("m.room.history_visibility", "")] == {
        "history_visibility": "invited"
    }


def test_an_edit_replaces_the_message_and_notifies_nobody(chat, server):
    ref = chat.post(DIGEST, Message("one"))
    chat.edit(DIGEST, ref, Message(f"two {chat.mention(ALICE)}"))
    content = server.rooms[DIGEST].events[-1].source["content"]
    assert content["m.relates_to"] == {"rel_type": "m.replace", "event_id": ref}
    assert content["m.new_content"]["body"] == f"two {ALICE}"
    assert content["m.mentions"] == {}


def test_the_topic_has_no_markup(chat, server):
    chat.set_topic(DIGEST, f"Severity: SEV1 | Lead: {chat.mention(ALICE)}")
    topic = server.rooms[DIGEST].state[("m.room.topic", "")]["topic"]
    assert topic == f"Severity: SEV1 | Lead: {ALICE}"


def test_archiving_makes_the_room_read_only(chat, server):
    chat.archive(DIGEST)
    chat.archive(DIGEST)
    assert server.rooms[DIGEST].state[LEVELS]["events_default"] == 100
    assert len(server.said(DIGEST)) == 1


def test_an_uploaded_file_is_linked_inside_the_room(chat, server):
    link = chat.upload(DIGEST, "a.md", "A", "# Héllo", "Here it is")
    assert server.uploaded == "# Héllo".encode()
    file, comment = server.rooms[DIGEST].events
    assert file.source["content"]["msgtype"] == "m.file"
    assert comment.body == "Here it is"
    assert file.event_id in link and link.startswith("https://matrix.to/")


def test_the_transcript_is_complete_and_in_order(chat, server, opened):
    incident = opened()
    room = incident.channel_id
    server.rooms[room].events.clear()
    for number in range(5):
        server.write(room, ALICE, f"message {number}")
    lines = chat.transcript(incident).splitlines()[1:]
    assert [line[-1] for line in lines] == list("01234")
    assert "Alice Ash: message 0" in lines[0]


def test_pinned_messages_are_saved_once_and_not_the_bots_own(chat, server, opened):
    incident = opened()
    ref = server.write(incident.channel_id, BOB, "It was the cache").event_id
    chat.pin(incident.channel_id, ref)
    chat.pin(incident.channel_id, chat.post(incident.channel_id, Message("mine")))
    chat.pin(incident.channel_id, "$removed")
    assert chat.collect_pins(incident) == 1
    assert chat.collect_pins(incident) == 0


# ── People ────────────────────────────────────────────────────────────────────


def test_the_directory(chat, server):
    people = chat.directory
    assert people.person(ALICE).name == "Alice Ash"
    assert people.person(BOT).is_bot
    assert people.person(STRANGER).is_external
    assert people.person("@gone:example.com") is None
    assert people.person("alice") is None
    assert not people.person(OWNER).is_workspace_owner
    assert people.group_members(DIGEST) == {BOT, ALICE, OWNER, NOBODY}
    assert chat.group_by_name(DIGEST) == sorted({ALICE, OWNER, NOBODY})
    assert chat.group_by_name("sre") == []


def test_a_failed_lookup_raises_so_the_core_refuses(chat, server):
    server.fail["get_profile"] = ("M_UNKNOWN", "oops")
    with pytest.raises(RuntimeError):
        chat.directory.person("@new:example.com")


# ── Listening ─────────────────────────────────────────────────────────────────


def _invitation(sender):
    event = nio.InviteMemberEvent(
        {}, sender, BOT, "invite", None, {"membership": "invite"}, None
    )
    return SimpleNamespace(invite_state=[event])


def _sync(join=None, invite=None):
    rooms = SimpleNamespace(
        join={
            room: SimpleNamespace(timeline=SimpleNamespace(events=events))
            for room, events in (join or {}).items()
        },
        invite=invite or {},
    )
    return SimpleNamespace(rooms=rooms, transport_response=None)


def test_only_new_messages_and_invitations_from_home_count(server):
    import threading

    for room in ("!home:example.com", "!far:elsewhere.example"):
        server.room(room, set())
    old = server.write(DIGEST, ALICE, "!incident list")
    new = server.write(DIGEST, ALICE, "!incident help")
    server.syncs = [
        _sync(
            {DIGEST: [old]},
            {
                "!home:example.com": _invitation(ALICE),
                "!far:elsewhere.example": _invitation(STRANGER),
            },
        ),
        _sync({DIGEST: [new, SimpleNamespace(body="!incident list")]}),
    ]
    heard, done = [], threading.Event()
    client = MatrixClient("https://matrix.example.com", BOT, "token", api=server)
    client.listen(lambda room, event: (heard.append(event.event_id), done.set()))
    assert done.wait(5)
    client.close()
    assert heard == [new.event_id]
    assert server.rooms["!home:example.com"].members == {BOT: "join"}
    assert server.rooms["!far:elsewhere.example"].members == {}


def test_starting_connects_everything(chat, server, monkeypatch):
    import time

    from incidentbot import matrix
    from incidentbot.chat import port

    del server.rooms[DIGEST].members[BOT]
    event = server.write(DIGEST, ALICE, "!incident help")
    server.syncs = [_sync(), _sync({DIGEST: [event]})]
    fresh = MatrixClient("https://matrix.example.com", BOT, "token", api=server)
    monkeypatch.setattr("incidentbot.matrix.client.connect", lambda: fresh)
    monkeypatch.setattr(matrix, "_client", None)
    matrix.start()
    try:
        deadline = time.monotonic() + 5
        while not server.told(ALICE) and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        matrix.stop()
    assert port.current().client is fresh
    assert server.rooms[DIGEST].members[BOT] == "join"
    assert "What I can do" in server.told(ALICE)[-1]


# ── The check ─────────────────────────────────────────────────────────────────


@pytest.fixture
def check(chat, server, monkeypatch):
    def check():
        fresh = MatrixClient("https://matrix.example.com", BOT, "token", api=server)
        monkeypatch.setattr("incidentbot.matrix.client.connect", lambda: fresh)
        return setup.check()

    return check


def test_a_good_setup_has_no_problems(check):
    assert check() == []


def test_a_bad_token_stops_the_bot(check, server):
    server.fail["whoami"] = ("M_UNKNOWN_TOKEN", "Invalid token")
    [problem] = check()
    assert problem.stops and "did not accept" in problem.what


def test_each_problem_comes_with_a_fix(check, server, connection, monkeypatch):
    from incidentbot.configuration.settings import settings

    server.room(DIGEST, {BOT}).state[("m.room.encryption", "")] = {"algorithm": "x"}
    connection.widget_base_url = "http://bot.example.com"
    monkeypatch.setattr(settings, "OWNER_USER_IDS", f"alice,{STRANGER},{OWNER}")
    problems = check()
    assert [p.what.split()[0] for p in problems] == [
        "The",
        "OWNER_USER_IDS",
        "OWNER_USER_IDS",
        "The",
    ]
    assert all(p.fix for p in problems) and not any(p.stops for p in problems)


def test_an_unreachable_digest_room_is_a_problem(check, server):
    del server.rooms[DIGEST]
    [problem] = check()
    assert "cannot join" in problem.what


def test_the_environment_wins_and_missing_values_are_named(monkeypatch):
    from incidentbot.configuration.schema import Matrix
    from incidentbot.configuration.settings import settings
    from incidentbot.matrix import config

    def named():
        return [p.what.split()[2].rstrip(",") for p in config.missing()]

    monkeypatch.setitem(config._Env.model_config, "env_file", None)
    monkeypatch.setattr(settings, "matrix", Matrix())
    for name in ("HOMESERVER", "USER_ID", "ACCESS_TOKEN"):
        monkeypatch.delenv(f"MATRIX_{name}", raising=False)
    assert named() == [
        "MATRIX_HOMESERVER",
        "MATRIX_USER_ID",
        "MATRIX_ACCESS_TOKEN",
    ]
    monkeypatch.setenv("MATRIX_HOMESERVER", "https://env.example.com")
    monkeypatch.setenv("MATRIX_ACCESS_TOKEN", "secret-value")
    monkeypatch.setattr(
        settings, "matrix", Matrix(homeserver="https://yaml.example.com")
    )
    assert config.load().homeserver == "https://env.example.com"
    assert config.load().access_token == "secret-value"
    assert named() == ["MATRIX_USER_ID"]
    assert "secret-value" not in repr(config.load())


def test_a_room_gives_access_only_while_it_is_private(chat, server):
    directory = chat.directory
    server.room("!ops:example.com", {BOT, ALICE})
    assert directory.group_members("!ops:example.com") == {BOT, ALICE}
    directory._rooms = Cache(30)
    server.room("!ops:example.com", {BOT, ALICE}, "public")
    assert directory.group_members("!ops:example.com") == frozenset()


def test_a_failed_invitation_does_not_drop_what_was_said(server):
    import threading

    new = server.write(DIGEST, ALICE, "!incident help")
    server.fail["join"] = ("M_FORBIDDEN", "gone")
    server.syncs = [
        _sync(),
        _sync({DIGEST: [new]}, {"!home:example.com": _invitation(ALICE)}),
    ]
    heard, done = [], threading.Event()
    client = MatrixClient("https://matrix.example.com", BOT, "token", api=server)
    client.listen(lambda room, event: (heard.append(event.event_id), done.set()))
    assert done.wait(5)
    client.close()
    assert len(heard) == 1
