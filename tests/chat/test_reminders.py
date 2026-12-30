from datetime import timedelta

import pytest
from sqlmodel import Session, select

from incidentbot.chat import reminders
from incidentbot.configuration.schema import Automation
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core.clock import now
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.chat.conftest import load, rows
from tests.core.conftest import ALICE
from tests.fake_chat import buttons


def due(key: str | None = None) -> None:
    with Session(db.engine) as session:
        for row in session.exec(select(db.IncidentReminder)):
            if key in (None, row.key):
                row.next_at = now()
                session.add(row)
        session.commit()


def row(key: str) -> db.IncidentReminder:
    return next(r for r in rows(db.IncidentReminder) if r.key == key)


def test_nothing_is_sent_early(chat, open_incident):
    open_incident()
    assert reminders.send_due() == 0


def test_a_reminder_repeats(chat, open_incident):
    incident = open_incident()
    due("comms_reminder")
    assert reminders.send_due() == 1
    message = chat.posts[-1][1]
    assert chat.posts[-1][0] == incident.channel_id
    assert "Time to send a status update?" in message.text
    assert "Send Update" in [b.label for b in buttons(message)]
    assert (
        row("comms_reminder").next_at > row("comms_reminder").created_at
        if hasattr(row("comms_reminder"), "created_at")
        else True
    )
    assert reminders.send_due() == 0
    assert row("comms_reminder").active


def test_nobody_is_asked_for_updates_that_are_never_sent(chat, open_incident):
    open_incident(is_security_incident=True)
    due("comms_reminder")
    assert reminders.send_due() == 0
    assert row("comms_reminder").active is False


def test_the_role_reminder_stops_when_someone_takes_a_role(chat, open_incident):
    incident = open_incident()
    execute(
        c.AssignRole(incident_id=incident.id, role="scribe", user_id="U0ALICE"), ALICE
    )
    due("role_watcher")
    assert reminders.send_due() == 0


def test_reminders_end_with_the_incident(chat, open_incident):
    incident = open_incident()
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)
    due()
    assert reminders.send_due() == 0
    assert not any(r.active for r in rows(db.IncidentReminder))


def test_a_reminder_removed_from_the_config_ends(chat, open_incident, monkeypatch):
    open_incident()
    monkeypatch.setattr(settings, "reminders", [])
    due()
    assert reminders.send_due() == 0


def test_a_failed_reminder_is_tried_again(chat, open_incident):
    open_incident()
    due("comms_reminder")
    chat.failing["post"] = ConnectionError("down")
    assert reminders.send_due() == 0
    waiting = row("comms_reminder").next_at
    assert row("comms_reminder").active
    assert waiting.replace(tzinfo=None) < (now() + timedelta(minutes=2)).replace(
        tzinfo=None
    )


# ── Aging ─────────────────────────────────────────────────────────────────────


def age(incident_id: int, days: int) -> None:
    with Session(db.engine) as session:
        incident = session.get(db.IncidentRecord, incident_id)
        incident.created_at -= timedelta(days=days)
        session.add(incident)
        session.commit()


def test_old_open_incidents_are_pointed_out(chat, open_incident):
    old, new = open_incident(), open_incident()
    done, secret = open_incident(), open_incident(restricted=True)
    execute(c.SetStatus(incident_id=done.id, status="resolved"), ALICE)
    for incident in (old, done, secret):
        age(incident.id, 9)
    reminders.ask_about_aging()
    said = chat.said_in("C0DIGEST")[-1].lower()
    assert old.slug in said
    assert not any(i.slug in said for i in (new, done, secret))


def test_no_old_incidents_no_message(chat, open_incident):
    open_incident()
    before = len(chat.posts)
    reminders.ask_about_aging()
    assert len(chat.posts) == before


# ── Automations ───────────────────────────────────────────────────────────────


@pytest.fixture
def automate(chat, monkeypatch):
    def on(trigger, actions, **conditions):
        automation = Automation(
            id="test", trigger=trigger, actions=actions, conditions=conditions or None
        )
        monkeypatch.setattr(settings, "automations", [automation])

    return on


SAY = [{"type": "post_message", "message": "Check the status page"}]
INVITE = [{"type": "invite_group", "name": "sre"}]


def said(chat, incident) -> int:
    return "\n".join(chat.said_in(incident.channel_id)).count("Check the status page")


@pytest.mark.parametrize(
    ("trigger", "after"),
    [
        ("on_open", [1, 1, 1, 1]),
        ("on_severity_change", [0, 1, 1, 1]),
        ("on_status_change", [0, 0, 1, 2]),
        ("on_final_status", [0, 0, 0, 1]),
    ],
)
def test_triggers(chat, automate, open_incident, trigger, after):
    automate(trigger, SAY)
    incident = open_incident()
    seen = [said(chat, incident)]
    for change in (
        c.SetSeverity(incident_id=incident.id, severity="sev1"),
        c.SetStatus(incident_id=incident.id, status="identified"),
        c.SetStatus(incident_id=incident.id, status="resolved"),
    ):
        execute(change, ALICE)
        seen.append(said(chat, incident))
    assert seen == after


def test_conditions(chat, automate, open_incident):
    automate("on_open", SAY, severity_is=["sev1"])
    assert said(chat, open_incident(severity="sev3")) == 0
    assert said(chat, open_incident(severity="sev1")) == 1


def test_inviting_a_group(chat, automate, open_incident):
    chat.groups["sre"] = ["U0BOB", "U0CAROL"]
    automate("on_open", INVITE)
    incident = open_incident()
    assert chat.channels[incident.channel_id]["people"] == [
        "U0ALICE",
        "U0BOB",
        "U0CAROL",
    ]


def test_a_group_only_joins_a_private_incident_when_that_was_meant(
    chat, automate, open_incident
):
    chat.groups["sre"] = ["U0BOB"]
    automate("on_open", INVITE)
    secret = open_incident(is_security_incident=True)
    assert "U0BOB" not in chat.channels[secret.channel_id]["people"]
    automate("on_open", INVITE, is_security_incident=True)
    secret = open_incident(is_security_incident=True)
    assert "U0BOB" in chat.channels[secret.channel_id]["people"]


def test_a_broken_automation_does_not_stop_the_next_action(
    chat, automate, open_incident
):
    page = {"type": "page_pagerduty", "escalation_policy": "Ops"}  # not turned on
    automate("on_open", [page, *SAY])
    incident = open_incident()
    assert said(chat, incident) == 1
    assert load(incident.id).status == "investigating"
