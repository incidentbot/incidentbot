import pytest
from sqlmodel import select

from incidentbot.core import commands as c
from incidentbot.core import extensions, preferences, queries, tokens
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor
from incidentbot.core.policy import SCOPES
from incidentbot.core.service import execute
from incidentbot.matrix.commands import COMMANDS, find
from incidentbot.models import database as db
from tests.matrix.homeserver import (
    ALICE,
    BOB,
    BOT,
    DIGEST,
    NOBODY,
    OWNER,
    STRANGER,
)

SYSTEM = Actor.system("test")


def fresh(session, incident):
    session.expire_all()
    return session.get(db.IncidentRecord, incident.id)


# ── Who may do what ───────────────────────────────────────────────────────────


@pytest.fixture
def record(engine):
    """Everything in the database, to prove that nothing changed."""

    def record():
        skip = {"applicationdata"}  # remembers private rooms
        with engine.connect() as connection:
            return {
                name: connection.exec_driver_sql(f'select * from "{name}"').fetchall()
                for name in db.SQLModel.metadata.tables
                if name not in skip
            }

    return record


@pytest.mark.parametrize("name", COMMANDS)
def test_every_command_refuses_people_below_it(name, send, server, opened, record):
    wanted = COMMANDS[name].level
    incident = opened(description="Secret outage")
    senders = {Level.MANAGER: [NOBODY], Level.OWNER: [NOBODY, ALICE]}.get(wanted, [])
    before = record()
    for user in senders:
        send(user, f"!incident {name} 1 something else")
        [answer] = server.told(user)
        assert "do not have access" in answer or "Only an owner" in answer
        assert "secret" not in answer.lower() and incident.slug not in answer
    assert record() == before


@pytest.mark.parametrize("name", COMMANDS)
def test_people_from_other_servers_get_no_answer(name, send, server, record):
    before = record()
    send(STRANGER, f"!incident {name} 1 something")
    assert record() == before
    assert server.said(DIGEST) == [f"!incident {name} 1 something"]
    assert set(server.rooms) == {DIGEST}


def test_the_bot_and_other_messages_are_ignored(chat, server):
    from incidentbot.matrix.commands import Listener

    listener = Listener(chat)
    listener.hear(DIGEST, server.write(DIGEST, BOT, "!incident list"))
    listener.hear(DIGEST, server.write(DIGEST, ALICE, "* !incident list"))
    listener.hear(DIGEST, server.write(DIGEST, ALICE, "!incidental damage"))
    listener._pool.shutdown()
    assert len(server.said(DIGEST)) == 3 and set(server.rooms) == {DIGEST}


def test_hearing_a_message_twice_does_it_once(chat, server, session):
    from incidentbot.matrix.commands import Listener

    text = "!incident open Checkout | Orders fail"
    event = server.write(DIGEST, ALICE, text)
    for _ in range(2):
        listener = Listener(chat)
        listener.hear(DIGEST, event)
        listener._pool.shutdown()
    assert len(session.exec(select(db.IncidentRecord)).all()) == 1


# ── Where answers go ──────────────────────────────────────────────────────────


def test_a_list_is_never_shown_in_a_shared_room(send, server, opened):
    incident = opened()
    for room in (DIGEST, incident.channel_id):
        before = len(server.said(room))
        send(ALICE, "!incident list", room)
        assert len(server.said(room)) == before + 1  # only the command itself
    assert sum("Checkout is slow" in t for t in server.told(ALICE)) == 2


def test_an_answer_about_an_incident_stays_in_its_own_room(send, server, opened):
    one, two = opened(), opened(description="Search is down")
    send(ALICE, "!incident status", one.channel_id)
    assert "Checkout is slow" in server.said(one.channel_id)[-1]
    send(ALICE, "!incident status 2", one.channel_id)
    assert "Search" not in server.said(one.channel_id)[-1]
    assert "Search is down" in server.told(ALICE)[-1]
    assert two.id == 2


def test_a_room_with_others_is_not_private(send, server, opened):
    opened()
    server.room("!three:example.com", {BOT, ALICE, NOBODY})
    send(ALICE, "!incident list", "!three:example.com")
    assert server.said("!three:example.com") == ["!incident list"]


def test_a_hidden_incident_looks_like_one_that_does_not_exist(send, server, opened):
    opened(restricted=True)
    send(BOB, "!incident resolve 1")
    send(BOB, "!incident resolve 99")
    first, second = server.told(BOB)
    assert first == second


def test_tokens_are_only_shown_in_private(send, server):
    server.room("!three:example.com", {BOT, ALICE, NOBODY})
    send(ALICE, "!incident token create Laptop | read, write", "!three:example.com")
    assert len(server.said("!three:example.com")) == 1
    token = server.told(ALICE)[-1].splitlines()[-1]
    actor = tokens.actor_for(token, "api")
    assert (actor.user_id, actor.client) == (ALICE, "Laptop")
    assert actor.scopes == {"incidents:read", "incidents:write"}
    send(ALICE, "!incident token list")
    number = server.told(ALICE)[-1].split("`")[1]
    send(BOB, f"!incident token revoke {number}")
    assert tokens.actor_for(token, "api")
    send(ALICE, f"!incident token revoke {number}")
    assert tokens.actor_for(token, "api") is None


def test_unexpected_errors_say_nothing_about_themselves(send, server, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(queries, "incidents", broken)
    send(ALICE, "!incident list")
    assert "hunter2" not in "".join(server.told(ALICE))
    assert "went wrong" in server.told(ALICE)[-1]


# ── The v2 form, with the ID first ────────────────────────────────────────────


@pytest.mark.parametrize("id", ["1", "INC-1"])
def test_the_v2_commands_still_work(send, session, opened, id):
    incident = opened()
    send(ALICE, f"!incident join {id} Incident Commander")
    send(ALICE, f"!incident severity {id} SEV1")
    send(ALICE, f"!incident resolve {id}")
    found = fresh(session, incident)
    assert (found.severity, found.status) == ("sev1", "resolved")
    [role] = queries.participants(session, SYSTEM, incident.id)
    assert (role.role, role.user_id) == ("incident_commander", ALICE)


def test_in_the_room_the_id_is_not_needed(send, server, session, opened):
    incident = opened()
    room = incident.channel_id
    send(BOB, "!incident severity sev2", room)
    send(BOB, "!incident status identified", room)
    send(BOB, "!incident join scribe", room)
    send(BOB, "!incident leave scribe", room)
    send(BOB, "!incident workaround Use the phone line", room)
    send(BOB, "!incident contacts release Dana", room)
    send(BOB, "!incident details impact 5 orders an hour", room)
    # A leading number is part of what someone writes.
    send(BOB, "!incident note 5 servers are down", room)
    send(BOB, "!incident finding confirmed The cache is full", room)
    found = fresh(session, incident)
    assert (found.severity, found.status) == ("sev2", "identified")
    assert found.workaround == "Use the phone line"
    assert found.release_contacts == {"release": "Dana"}
    assert found.impact == "5 orders an hour"
    entries = queries.timeline(session, SYSTEM, incident.id)
    assert "5 servers are down" in [e.text for e in entries]
    assert [e.certainty for e in entries if e.kind == "finding"] == ["confirmed"]
    assert queries.participants(session, SYSTEM, incident.id) == []


def test_outside_a_room_the_incident_must_be_named(send, server, opened):
    opened()
    send(ALICE, "!incident note Something")
    assert "Say which incident" in server.told(ALICE)[-1]


# ── The rest ──────────────────────────────────────────────────────────────────


def test_help_shows_only_what_someone_can_do(send, server):
    send(NOBODY, "!incident")
    send(OWNER, "!incident help")
    assert "!incident report" in server.told(NOBODY)[-1]
    assert "resolve" not in server.told(NOBODY)[-1]
    assert "!incident access add" in server.told(OWNER)[-1]


def test_a_report_becomes_an_incident(send, server, session):
    send(NOBODY, "!incident report I cannot pay")
    assert "I cannot pay" in server.told(OWNER)[-1]
    send(ALICE, "!incident reports")
    assert "I cannot pay" in server.told(ALICE)[-1]
    send(ALICE, "!incident accept 1 Payments | severity: sev1")
    [incident] = session.exec(select(db.IncidentRecord)).all()
    assert (incident.description, incident.severity) == ("I cannot pay", "sev1")
    assert "working on it" in server.told(NOBODY)[-1]


def test_a_report_is_closed_with_a_reply(send, server):
    send(NOBODY, "!incident report I cannot pay")
    send(ALICE, "!incident close-report 1 Try again now")
    assert "Try again now" in server.told(NOBODY)[-1]


def test_open_understands_its_parts(send, session):
    send(
        ALICE,
        "!incident open Checkout, API | Orders fail | severity: 1 | security",
    )
    [incident] = session.exec(select(db.IncidentRecord)).all()
    assert incident.components == "Checkout, API"
    assert incident.severity == "sev1"
    assert incident.is_security_incident


def test_a_clients_proposal_waits_for_a_person(send, server, session, opened):
    incident = opened()
    client = Actor.for_client("Helper", ALICE, None, "mcp", frozenset(SCOPES))
    execute(c.SetStatus(incident_id=1, status="resolved"), client)
    room = incident.channel_id
    assert "!incident approve 1" in server.said(room)[-1]
    # It changed after the proposal was written, so approving asks again.
    send(BOB, "!incident severity sev1", room)
    send(ALICE, "!incident approve 1", room)
    assert fresh(session, incident).status != "resolved"
    again = server.said(room)[-1].split("!incident approve ")[1].splitlines()[0]
    send(ALICE, f"!incident approve {again}", room)
    assert fresh(session, incident).status == "resolved"


def test_a_draft_can_be_edited_and_discarded(send, server, session, opened):
    room = opened().channel_id
    send(ALICE, "!incident draft update We found it", room)
    assert not any("We found it" in t for t in server.said(DIGEST))
    send(BOB, "!incident edit 1 message We fixed it", room)
    assert "We fixed it" in server.said(room)[-1]
    send(BOB, "!incident discard 1", room)
    assert session.get(db.Proposal, 1).status == "discarded"


def test_an_update_keeps_facts_apart(send, server, opened):
    room = opened().channel_id
    send(ALICE, "!incident update Slow orders | suspected: the cache", room)
    said = server.said(DIGEST)[-1]
    assert "What we suspect, not confirmed" in said and "the cache" in said


def test_reminders(send, server, session, opened):
    room = opened().channel_id
    send(ALICE, "!incident remind 30 repeat Call Dana", room)
    key = server.said(room)[-1].split()[-1]
    send(ALICE, f"!incident snooze {key} 60", room)
    send(ALICE, f"!incident stop {key}", room)
    row = session.exec(
        select(db.IncidentReminder).where(db.IncidentReminder.key == key)
    ).one()
    assert (row.message, row.active) == ("Call Dana", False)


def test_a_postmortem_arrives_as_a_file(send, server, opened):
    room = opened().channel_id
    send(ALICE, "!incident postmortem", room)
    assert "Checkout is slow" in server.uploaded.decode()
    send(ALICE, "!incident postmortem", room)
    assert "already exists" in server.said(room)[-1]


def test_enter_invites_only_people_who_may_see_it(send, server, opened):
    room = opened(restricted=True).channel_id
    send(BOB, "!incident enter 1")
    assert BOB not in server.rooms[room].members
    send(OWNER, "!incident enter 1")
    assert OWNER in server.rooms[room].members


# ── Owner settings ────────────────────────────────────────────────────────────


def test_a_room_can_be_given_access(send, server, chat):
    server.room("!sre:example.com", {BOT, NOBODY})
    send(OWNER, "!incident access add !sre:example.com")
    send(NOBODY, "!incident list")
    assert "Open incidents" in server.told(NOBODY)[-1]
    send(OWNER, "!incident access remove !sre:example.com")
    send(NOBODY, "!incident list")
    assert "do not have access" in server.told(NOBODY)[-1]


@pytest.mark.parametrize(
    "rule, people", [("public", {BOT}), ("invite", {BOT, STRANGER}), ("invite", set())]
)
def test_an_open_room_cannot_be_given_access(send, server, session, rule, people):
    server.room("!open:example.com", people, rule)
    send(OWNER, "!incident access add !open:example.com")
    assert len(session.exec(select(db.AccessGrant)).all()) == 2  # Alice and Bob
    send(OWNER, f"!incident access add {STRANGER}")
    assert len(session.exec(select(db.AccessGrant)).all()) == 2


def test_the_review_room_must_be_private(send, server):
    server.room("!open:example.com", {BOT}, "public")
    send(OWNER, "!incident set review_channel !open:example.com")
    assert preferences.load().review_channel is None
    server.room("!team:example.com", {BOT, OWNER})
    send(OWNER, "!incident set review_channel !team:example.com")
    assert preferences.load().review_channel == "!team:example.com"


def test_switches(send, server):
    send(OWNER, "!incident set api on")
    assert preferences.load().api_enabled
    send(OWNER, "!incident set api off")
    assert not preferences.load().api_enabled
    send(OWNER, "!incident set api maybe")
    send(OWNER, "!incident set nonsense on")
    assert "The settings are" in server.told(OWNER)[-1]
    assert not preferences.load().api_enabled


def test_who_is_on_call(send, server, monkeypatch):
    class Pager(extensions.NoExtensions):
        def on_call(self):
            return [extensions.OnCall("Ops", 1, "Dana")]

    send(ALICE, "!incident oncall")
    assert "No add-on" in server.told(ALICE)[-1]
    monkeypatch.setattr(extensions, "_extensions", Pager())
    send(ALICE, "!incident oncall")
    assert "Dana" in server.told(ALICE)[-1]


def test_saving_a_service_keeps_what_was_not_mentioned(send, server, session):
    send(OWNER, "!incident service save Payments | release: Dana | logs: Eve")
    send(OWNER, "!incident service save payments | logs: Finn")
    [service] = session.exec(select(db.ServiceProfile)).all()
    assert (service.release, service.logs) == ("Dana", "Finn")
    send(ALICE, "!incident service list Payments")
    assert "Can release: Dana" in server.told(ALICE)[-1]


@pytest.mark.parametrize(
    "body, name, rest, draft",
    [
        ("!incident", "help", "", False),
        ("!incident  STATUS  resolved", "status", "resolved", False),
        ("!incident postmortem sync", "postmortem sync", "", False),
        ("!incident postmortem 12", "postmortem", "12", False),
        ("!incident draft update  a  b", "update", "a  b", True),
    ],
)
def test_reading_a_command(body, name, rest, draft):
    found, left, drafted = find(body)
    assert (found.name, left, drafted) == (name, rest, draft)


def test_status_outside_a_room_lists_incidents(send, server, opened):
    opened()
    send(ALICE, "!incident status")
    assert "Open incidents" in server.told(ALICE)[-1]
