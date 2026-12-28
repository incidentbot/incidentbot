"""When chat refuses something, someone hears about it, and nothing else waits."""

import pytest
from sqlmodel import Session

from incidentbot.chat.message import split
from incidentbot.core import commands as c
from incidentbot.core import outbox
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.chat.conftest import load, retry, rows
from tests.core.conftest import ALICE, BOB, NOBODY, OWNER, client
from tests.fake_chat import buttons, words

REFUSED = outbox.Permanent("Slack refused: is_archived")


@pytest.fixture
def review(chat):
    chat.channels["C0REVIEW"] = {"private": True, "people": []}
    execute(c.ChangePreferences(changes={"review_channel": "C0REVIEW"}), OWNER)


def told(chat, user):
    return [words(m) for u, m in chat.told if u == user]


def give_up():
    for _ in outbox.RETRY_AFTER:
        retry()


@pytest.fixture
def post_fails_in(chat, monkeypatch):
    def fail(channel, error=REFUSED):
        post = type(chat).post

        def refuse(self, channel_id, message, thread=None):
            if channel_id == channel:
                raise error
            return post(self, channel_id, message, thread)

        monkeypatch.setattr(type(chat), "post", refuse)

    return fail


def test_owners_get_a_report_the_review_channel_refuses(chat, review, post_fails_in):
    post_fails_in("C0REVIEW")
    execute(c.SubmitReport(description="Search is slow"), NOBODY)
    assert any("Search is slow" in text for text in told(chat, "U0OWNER"))


def test_owners_hear_when_the_review_channel_stays_down(chat, review, post_fails_in):
    post_fails_in("C0REVIEW", ConnectionError("down"))
    execute(c.SubmitReport(description="Search is slow"), NOBODY)
    give_up()
    assert any("A report is waiting" in text for text in told(chat, "U0OWNER"))


def test_thanking_the_reporter_does_not_hold_up_the_incident(chat):
    execute(c.SubmitReport(description="Search is slow"), NOBODY)
    chat.failing["tell"] = ConnectionError("down")
    done = execute(
        c.OpenIncident(description="Search", components="Search", report_id=1), ALICE
    )
    assert load(done.data["incident_id"]).channel_id


def test_a_change_that_keeps_failing_stops_holding_up_the_rest(
    chat, open_incident, monkeypatch
):
    incident = open_incident()
    post = type(chat).post

    def refuse(self, channel_id, message, thread=None):
        if "SEV1" in words(message):
            raise ConnectionError("down")
        return post(self, channel_id, message, thread)

    monkeypatch.setattr(type(chat), "post", refuse)
    execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    execute(c.SetStatus(incident_id=incident.id, status="identified"), ALICE)
    assert not any("Identified" in t for t in chat.said_in(incident.channel_id))
    retry()
    assert any("Identified" in t for t in chat.said_in(incident.channel_id))


def test_paging_starts_when_the_chat_platform_is_down(chat, open_incident):
    chat.failing["create_channel"] = ConnectionError("down")
    open_incident()
    ready = [e for e in rows(db.OutboxEvent) if e.name == "incident.ready"]
    assert ready == []  # once may be a hiccup
    retry()
    retry()
    assert [e.name for e in rows(db.OutboxEvent)].count("incident.ready") == 1


def test_a_refusing_digest_channel_does_not_empty_the_incident_channel(
    chat, open_incident
):
    chat.failing["digest_channel"] = REFUSED
    incident = open_incident()
    assert len(chat.said_in(incident.channel_id)) > 3


def test_people_hear_when_an_update_was_not_posted(chat, open_incident, post_fails_in):
    incident = open_incident()
    post_fails_in("C0DIGEST")
    execute(c.PostUpdate(incident_id=incident.id, message="Fixed"), ALICE)
    assert "could not post it" in chat.said_in(incident.channel_id)[-1]


def test_people_hear_when_an_update_may_not_have_been_posted(
    chat, open_incident, post_fails_in
):
    incident = open_incident()
    post_fails_in("C0DIGEST", TimeoutError())
    execute(c.PostUpdate(incident_id=incident.id, message="Fixed"), ALICE)
    assert "may not have been posted" in chat.said_in(incident.channel_id)[-1]


def test_asking_twice_writes_one_postmortem(chat, open_incident):
    incident = open_incident()
    chat.failing["upload"] = ConnectionError("down")
    execute(c.CreatePostmortem(incident_id=incident.id), ALICE)
    execute(c.CreatePostmortem(incident_id=incident.id), BOB)
    chat.failing.clear()
    before = chat.calls["upload"]
    retry()
    retry()
    assert chat.calls["upload"] == before + 1
    assert len(rows(db.PostmortemRecord)) == 1


# ── What an approver sees ─────────────────────────────────────────────────────


def test_a_long_draft_is_shown_whole(chat, open_incident):
    incident = open_incident()
    long = " ".join(f"word{n}&" for n in range(330))
    short = " ".join(f"word{n}&" for n in range(130, 330))
    draft = c.PostUpdate(
        incident_id=incident.id, message=long, confirmed=short, suspected=short
    )
    execute(draft, client("U0ALICE"))
    shown = chat.said_in(incident.channel_id)[-1].replace("\n", " ")
    assert shown.count("word329&amp;") == 3
    assert "…" not in shown


@pytest.mark.parametrize("text", ["&" * 5000, "a b\n" * 2000, "x" * 2901, "", "short"])
def test_splitting_loses_nothing(text):
    from incidentbot.chat.message import esc

    pieces = split(esc(text))
    assert "".join(pieces) == esc(text)
    assert all(len(p) <= 2900 for p in pieces)
    assert all(p.count("&") == p.count(";") for p in pieces)


def test_ids_are_shown_as_what_they_stand_for(chat, open_incident, review):
    execute(c.SaveService(name="Payments"), OWNER)
    incident = open_incident()
    note = execute(
        c.AddTimelineEntry(incident_id=incident.id, text="We rolled back"), ALICE
    )
    for command, words_shown in (
        (c.UpdateDetails(incident_id=incident.id, service_id=1), "Payments"),
        (
            c.RemoveTimelineEntry(
                incident_id=incident.id, entry_id=note.data["entry_id"]
            ),
            "We rolled back",
        ),
    ):
        execute(command, client("U0ALICE"))
        assert words_shown in chat.said_in(incident.channel_id)[-1]
    execute(c.SubmitReport(description="Search is slow"), NOBODY)
    execute(c.CloseReport(report_id=1, reply="Known"), client("U0ALICE"))
    assert "Search is slow" in chat.said_in("C0REVIEW")[-1]


# ── Private proposals ─────────────────────────────────────────────────────────

SECRET = {
    "description": "Leaked key",
    "components": "Auth",
    "is_security_incident": True,
}


def test_a_private_proposal_goes_to_owners_only(chat, review):
    execute(c.OpenIncident(**SECRET), client("U0ALICE"))
    assert not any("Leaked key" in text for text in chat.said_in("C0REVIEW"))
    assert any("Leaked key" in text for text in told(chat, "U0OWNER"))
    assert any("Leaked key" in text for text in told(chat, "U0ALICE"))
    assert told(chat, "U0BOB") == []


def test_a_proposal_made_private_is_taken_out_of_the_review_channel(chat, review):
    execute(
        c.OpenIncident(**SECRET | {"is_security_incident": False}), client("U0ALICE")
    )
    assert "Leaked key" in chat.said_in("C0REVIEW")[-1]
    execute(c.EditProposal(proposal_id=1, changes={"restricted": True}), ALICE)
    channel, _, message = chat.edits[-1]
    assert channel == "C0REVIEW"
    assert "Leaked key" not in words(message)
    assert any("Leaked key" in text for text in told(chat, "U0OWNER"))


def test_the_button_says_which_version_it_is_for(chat, review):
    execute(c.OpenIncident(description="Slow", components="Search"), client("U0ALICE"))
    execute(c.EditProposal(proposal_id=1, changes={"description": "Down"}), ALICE)
    message = chat.edits[-1][2]
    assert "1:2:" in [b.value for b in buttons(message)]


def test_reminders_for_incidents_from_v2(chat, open_incident):
    from incidentbot.core.handlers import adopt_open_incidents

    incident = open_incident()
    expected = {r.key for r in rows(db.IncidentReminder)}
    assert expected
    with Session(db.engine) as session:
        for row in rows(db.IncidentReminder):
            session.delete(session.merge(row))
        session.commit()
    adopt_open_incidents()
    adopt_open_incidents()
    now = rows(db.IncidentReminder)
    assert sorted(r.key for r in now) == sorted(expected)
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    adopt_open_incidents()
    assert not any(r.active for r in rows(db.IncidentReminder))


def test_a_long_report_does_not_push_the_reply_out(chat, review):
    execute(c.SubmitReport(description="word " * 590), NOBODY)
    execute(c.CloseReport(report_id=1, reply="Already fixed"), ALICE)
    (answer,) = told(chat, "U0NOBODY")
    assert "Already fixed" in answer and len(answer) < 1000


def test_the_whole_report_is_in_the_timeline(chat):
    report = "It broke. " * 50 + "Only for Safari."
    execute(c.SubmitReport(description=report), NOBODY)
    execute(c.OpenIncident(description="Slow", components="Web", report_id=1), ALICE)
    assert any("Only for Safari." in e.text for e in rows(db.IncidentEvent))


def test_clearing_something_is_shown_and_done(chat, open_incident):
    incident = open_incident(impact="Orders fail", logs="Ann")
    execute(c.UpdateDetails(incident_id=incident.id, impact=""), client("U0ALICE"))
    assert "*Impact:* nothing" in chat.said_in(incident.channel_id)[-1]
    execute(c.UpdateDetails(incident_id=incident.id, impact=""), ALICE)
    execute(c.SetReleaseContacts(incident_id=incident.id, logs=""), ALICE)
    after = load(incident.id)
    assert after.impact is None and after.release_contacts == {}
