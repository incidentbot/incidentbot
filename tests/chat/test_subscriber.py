"""Keeping chat in step, on any platform."""

import pytest

from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import outbox
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.chat.conftest import delivery_to, load, retry, rows
from tests.core.conftest import ALICE, BOB, NOBODY, OWNER, client
from tests.fake_chat import buttons, words


def choose(**changes):
    execute(c.ChangePreferences(changes=changes), OWNER)


def test_opening_an_incident(chat, open_incident):
    incident = open_incident()
    channel = chat.channels[incident.channel_id]
    assert channel["name"] == "inc-1-checkout-is-slow"
    assert channel["private"] is True
    assert channel["people"] == ["U0ALICE"]
    (announced,) = chat.said_in("C0DIGEST")
    assert "Checkout is slow" not in announced  # anyone can read that channel
    said = "\n".join(chat.said_in(incident.channel_id))
    assert "workaround" in said.lower()
    assert "roll back" in said.lower()


def test_details_go_to_a_private_digest_channel(chat, open_incident):
    chat.channels["C0DIGEST"]["private"] = True
    open_incident()
    assert "Checkout is slow" in chat.said_in("C0DIGEST")[0]


@pytest.mark.parametrize(
    ("public", "restricted", "private"),
    [(False, False, True), (True, False, False), (True, True, True)],
)
def test_who_can_find_the_channel(chat, open_incident, public, restricted, private):
    choose(public_incident_channels=public)
    incident = open_incident(restricted=restricted)
    assert chat.channels[incident.channel_id]["private"] is private


def test_nothing_is_done_twice_after_a_failure(chat, open_incident):
    chat.failing["set_topic"] = ConnectionError("down")
    incident = open_incident()
    assert delivery_to("chat").status == "pending"
    before = len(chat.posts)
    chat.failing.clear()
    retry()
    assert delivery_to("chat").status == "done"
    assert len(chat.posts) == before
    assert chat.calls["create_channel"] == 1
    assert chat.channels[incident.channel_id]["topic"]


def test_a_change_during_an_outage_arrives_in_order(chat, open_incident):
    incident = open_incident()
    chat.failing["post"] = ConnectionError("down")
    execute(c.SetStatus(incident_id=incident.id, status="identified"), ALICE)
    execute(c.SetSeverity(incident_id=incident.id, severity="sev1"), ALICE)
    assert load(incident.id).severity == "sev1"
    chat.failing.clear()
    retry()
    retry()
    status, severity = chat.said_in(incident.channel_id)[-2:]
    assert "Identified" in status and "SEV1" in severity


def test_a_channel_that_cannot_be_made_does_not_stop_everything(chat, open_incident):
    chat.failing["create_channel"] = outbox.Permanent("no more channels")
    incident = open_incident()
    assert incident.channel_id is None
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    assert load(incident.id).status == "resolved"


def test_an_update_names_its_author_and_approver(chat, open_incident):
    incident = open_incident()
    update = c.PostUpdate(
        incident_id=incident.id,
        message="Cards work again",
        confirmed="The pool was full",
        suspected="A slow query",
    )
    number = execute(update, client("U0ALICE")).data["proposal_id"]
    assert "Cards work again" not in "".join(chat.said_in("C0DIGEST"))
    execute(c.ApproveProposal(proposal_id=number), BOB)
    said = chat.said_in("C0DIGEST")[-1]
    assert "*What we know*\n The pool was full" in said
    assert "*What we suspect, not confirmed*\n A slow query" in said
    assert "U0ALICE" in said and "U0BOB" in said


def test_a_role_comes_with_an_explanation(chat, open_incident):
    incident = open_incident()
    execute(c.AssignRole(incident_id=incident.id, role="scribe", user_id="U0BOB"), BOB)
    assert "U0BOB" in chat.channels[incident.channel_id]["people"]
    user, message = chat.told[-1]
    assert user == "U0BOB"
    assert "Scribe" in message.text and "timeline" in message.text


def test_a_postmortem_without_an_addon_is_a_file(chat, open_incident):
    incident = open_incident()
    workaround = c.RecordWorkaround(
        incident_id=incident.id, status="available", text="Pay by phone"
    )
    execute(workaround, ALICE)
    execute(c.CreatePostmortem(incident_id=incident.id), ALICE)
    assert chat.calls["collect_pins"] == 1
    assert rows(db.PostmortemRecord)[0].url.endswith("inc-1-postmortem.md")


def test_a_service_profile_is_shown(chat, open_incident):
    profile = c.SaveService(
        name="Payments",
        contacts="@payments",
        rollback="Bob",
        known_workarounds="Pay by phone",
    )
    number = execute(profile, OWNER).data["service_id"]
    incident = open_incident(service_id=number)
    said = "\n".join(chat.said_in(incident.channel_id))
    assert "Payments" in said and "Pay by phone" in said and "Bob" in said


def test_new_owners_are_announced_to_the_others(chat):
    grant = c.GrantAccess(subject_type="user", subject_id="U0ALICE", level="owner")
    execute(grant, OWNER)
    assert [user for user, _ in chat.told] == ["U0ALICE"]


# ── Reports ───────────────────────────────────────────────────────────────────


def report(text="Login is broken"):
    return execute(c.SubmitReport(description=text), NOBODY).data["report_id"]


def test_a_report_goes_to_the_team_and_back(chat):
    chat.channels["C0REVIEW"] = {"private": True, "people": []}
    choose(review_channel="C0REVIEW")
    number = report("Login <!channel>")
    (_, asked), *_ = [(ch, m) for ch, m in chat.posts if ch == "C0REVIEW"]
    assert "&lt;!channel&gt;" in words(asked)
    assert any(b.action.startswith("report.") for b in buttons(asked) if b.action)
    execute(c.CloseReport(report_id=number, reply="It was planned work"), ALICE)
    user, told = chat.told[-1]
    assert user == "U0NOBODY" and "It was planned work" in told.text
    assert chat.edits[-1][0] == "C0REVIEW"


@pytest.mark.parametrize("setup", ["no channel", "a public one"])
def test_reports_never_go_where_everyone_reads(chat, setup):
    if setup == "a public one":
        chat.channels["C0REVIEW"] = {"private": False, "people": []}
        choose(review_channel="C0REVIEW")
    report()
    assert chat.posts == []
    assert [user for user, _ in chat.told] == ["U0OWNER"]


def test_the_reporter_is_not_told_which_incident(chat):
    number = report()
    execute(
        c.OpenIncident(description="Stolen key", components="x", report_id=number),
        ALICE,
    )
    _, told = next(t for t in reversed(chat.told) if t[0] == "U0NOBODY")
    assert "Stolen" not in told.text and "inc" not in told.text.lower()


def test_words_from_people_cannot_ping(chat, open_incident):
    choose(public_digest_details=True)
    bad = "<!channel> <@U0BOB> <https://evil.example|bank>"
    incident = open_incident(description=bad, components=bad)
    note = c.AddTimelineEntry(incident_id=incident.id, kind="note", text=bad)
    execute(note, client("U0ALICE"))
    execute(c.PostUpdate(incident_id=incident.id, message=bad), ALICE)
    execute(c.UpdateDetails(incident_id=incident.id, impact=bad), ALICE)
    said = "\n".join(words(m) for _, m in chat.posts)
    said += "\n".join(words(m) for *_, m in chat.edits)
    assert "<!channel>" not in said
    assert "<https://evil.example" not in said
    assert settings.digest_channel
