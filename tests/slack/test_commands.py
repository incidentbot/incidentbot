"""Every command, typed the way people type it."""

import pytest

from incidentbot.chat.port import current
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core.handlers import is_final
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import person
from tests.slack.conftest import ALICE, CAROL, OWNER
from tests.slack.test_flows import rows, said


@pytest.fixture
def typed(bot, workspace, incident):
    """Type a command in an incident's channel. Returns everything Slack was told."""
    number, channel = incident()

    def type_(text: str, user: str = ALICE) -> str:
        workspace.take()
        bot.command(text, user, channel)
        return str(workspace.calls)

    type_.id, type_.channel = number, channel
    return type_


def entries() -> list[tuple]:
    return [(e.kind, e.certainty, e.text) for e in rows(db.IncidentEvent)]


@pytest.mark.parametrize(
    ("text", "certainty", "finding"),
    [
        ("finding It is DNS", "suspected", "It is DNS"),
        ("finding confirmed It is DNS", "confirmed", "It is DNS"),
        ("finding Confirmed: it is DNS", "confirmed", "it is DNS"),
        ("finding ruled_out The network", "ruled_out", "The network"),
        ("finding confirmed", "suspected", "confirmed"),
    ],
)
def test_findings(typed, text, certainty, finding):
    typed(text)
    assert entries()[-1] == ("finding", certainty, finding)


def test_notes(typed):
    typed("note Traffic is back")
    assert ("note", None, "Traffic is back") in entries()
    assert "Say what to note" in typed("note")


def test_a_workaround(typed, bot):
    typed("workaround Use the old page")
    row = rows(db.IncidentRecord)[0]
    assert (row.workaround, row.workaround_status) == ("Use the old page", "available")
    bot.click("incident.no_workaround", ALICE, typed.channel)
    assert rows(db.IncidentRecord)[0].workaround_status == "none"


def test_a_reminder(typed):
    typed("remind 15 Check the error rate")
    (mine,) = [r for r in rows(db.IncidentReminder) if r.message]
    assert (mine.interval_minutes, mine.message, mine.once) == (
        15,
        "Check the error rate",
        True,
    )
    for wrong in ("remind soon Check", "remind 15"):
        assert "For example" in typed(wrong)


@pytest.mark.parametrize(
    ("text", "form"),
    [
        ("status", "set_this_status"),
        ("severity", "set_this_severity"),
        ("workaround", "What can people do in the meantime?"),
        ("finding", "Add a finding"),
        ("remind", "Set a reminder"),
        ("update", "What should they know?"),
        ("draft", "Save as a draft"),
    ],
)
def test_without_the_details_a_form_opens(typed, bot, text, form):
    typed(text)
    view = str(bot.opened_modal())
    assert form.lower() in view.lower()


def test_status_and_severity(typed):
    assert "is now *SEV1*" in typed("severity SEV1")
    assert "is now" not in typed("severity sev1")
    assert "Choose one of" in typed("severity terrible") + typed("status done")
    typed("status Identified")
    typed("resolve")
    row = rows(db.IncidentRecord)[0]
    assert (row.severity, is_final(row.status)) == ("sev1", True)


def test_an_unknown_command(typed):
    assert "I don't know the command `dance`" in typed("dance")


def test_commands_need_an_incident(bot, workspace, incident):
    bot.command("resolve", ALICE)
    assert "within an incident channel" in said(workspace)[-1]


def test_a_reporter_is_told_what_they_can_do(typed, bot):
    assert "You can report a problem" in typed("resolve", CAROL)
    help_ = typed("help", CAROL)
    assert "report" in help_ and "resolve" not in help_
    # Anything else they type is taken as the start of a report.
    typed("the login page is blank", CAROL)
    assert "the login page is blank" in str(bot.opened_modal())


# ── The timeline ──────────────────────────────────────────────────────────────


def change(bot, typed, entry_id: str, to: str) -> None:
    bot.click("incident.change_event", ALICE, typed.channel, value=entry_id)
    bot.submit(bot.opened_modal(), ALICE, {"change": to})


def test_an_entry_can_be_changed_and_removed(typed, bot, workspace):
    typed("finding It is DNS")
    entry = str(next(e.id for e in rows(db.IncidentEvent) if e.kind == "finding"))
    change(bot, typed, entry, "confirmed")
    assert ("finding", "confirmed", "It is DNS") in entries()
    change(bot, typed, entry, "remove")
    assert ("finding", "confirmed", "It is DNS") not in entries()
    bot.click("incident.change_event", ALICE, typed.channel, value=entry)
    assert "That entry is gone." in said(workspace)[-1]


def test_a_note_cannot_be_marked_as_confirmed(typed, bot):
    typed("note Traffic is back")
    entry = str(next(e.id for e in rows(db.IncidentEvent) if e.kind == "note"))
    bot.click("incident.change_event", ALICE, typed.channel, value=entry)
    assert "Mark as" not in str(bot.opened_modal())


def test_a_long_timeline_says_what_is_left_out(typed, bot, workspace):
    for number in range(25):
        note = c.AddTimelineEntry(incident_id=typed.id, text=f"Note {number}")
        execute(note, person(ALICE))
    workspace.take()
    bot.click("incident.view_events", ALICE, typed.channel)
    shown = str(workspace.calls)
    assert "Note 24" in shown and "Note 0'" not in shown
    assert "older events are not shown" in shown


# ── The channel ───────────────────────────────────────────────────────────────


def test_groups_are_found_by_name_or_id(workspace):
    workspace.usergroups["S0ONCALL"] = {"handle": "oncall", "users": [CAROL, ALICE]}
    for name in ("oncall", "S0ONCALL"):
        assert current().group_by_name(name) == sorted([ALICE, CAROL])
    assert current().group_by_name("nobody") == []


def test_a_resolved_incident_takes_no_reminders(typed):
    typed("resolve")
    assert "resolved, so it has no reminders" in typed("remind 5 Look again")


def test_the_owner_from_the_environment_cannot_be_removed(workspace):
    fixed = c.RevokeAccess(subject_type="user", subject_id=OWNER, level="owner")
    with pytest.raises(Exception, match="OWNER_USER_IDS"):
        execute(fixed, person(OWNER))
    assert OWNER in settings.owner_user_ids
