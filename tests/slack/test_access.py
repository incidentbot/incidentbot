"""Every way in from Slack refuses the people it should."""

import pytest
from sqlmodel import Session, select

from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.service import execute
from incidentbot.models import database as db
from incidentbot.slack.app import REGISTERED, app
from tests.core.conftest import person
from tests.slack.conftest import ALICE, BOB, CAROL, OWNER

GUEST, EXTERNAL, GONE = "U0GUEST", "U0EXT", "U0GONE"
BELOW = {
    Level.NONE: [],
    Level.REPORTER: [GUEST, EXTERNAL, GONE],
    Level.MANAGER: [GUEST, EXTERNAL, GONE, CAROL],
    Level.OWNER: [GUEST, EXTERNAL, GONE, CAROL, ALICE],
}
CASES = [(item, user) for item in REGISTERED for user in BELOW[item.level]]
REFUSALS = (
    "You cannot use Incident Bot",
    "You do not have access to incidents",
    "Only an owner of Incident Bot",
)


def everything() -> list[tuple]:
    """Every row in every table, to see that nothing changed."""
    with db.engine.connect() as connection:
        return [
            (table.name, tuple(row))
            for table in db.SQLModel.metadata.sorted_tables
            for row in connection.execute(select(table)).all()
        ]


def example(pattern: str) -> str:
    """An action ID that a pattern accepts."""
    for start, id in {
        "^incident\\.join": "incident.join_this_incident_scribe",
        "^reminder\\.snooze": "reminder.snooze.comms_reminder.30",
        "^reminder\\.dismiss": "reminder.dismiss.comms_reminder",
        "^addon": "addon.open.jira.create_issue",
    }.items():
        if pattern.startswith(start):
            return id
    return pattern


def send(bot, item, user: str, channel: str):
    match item.kind:
        case "action":
            return bot.click(example(item.id), user, channel, value="1")
        case "command":
            return bot.command("status resolved", user, channel)
        case "event":
            return bot.event(
                {
                    "type": item.id,
                    "user": user,
                    "channel": channel,
                    "text": "<@U0BOT> ping",
                    "tab": "home",
                    "reaction": "pushpin",
                    "item": {"type": "message", "channel": channel, "ts": "1.0"},
                }
            )
        case "shortcut":
            return bot.shortcut(item.id, user)
        case "view":
            return bot.submit_raw(item.id, user, {"incident": 1})


def test_every_listener_comes_through_the_one_door():
    # Two more only tell Slack that a click on a link arrived.
    assert len(app._listeners) == len(REGISTERED) + 2


@pytest.mark.parametrize(
    ("item", "user"), CASES, ids=[f"{i.kind}-{i.id}-{u}" for i, u in CASES]
)
def test_refused_below_its_level(item, user, bot, slack, incident):
    _, channel = incident()
    before = everything()

    answer = send(bot, item, user, channel)

    assert everything() == before
    said = []
    for call in slack.take():
        if call["method"] == "users.info":
            continue
        # Nothing but a word to the person themselves.
        assert call["method"] in {"chat.postEphemeral", "chat.postMessage"}
        assert user in (call["args"].get("user"), call["args"].get("channel"))
        said.append(call["args"]["text"])
    if item.kind == "view":
        said.append(answer.body)
    if item.kind == "event":
        assert not said  # people did not ask the bot anything
    else:
        assert any(refusal in said[-1] for refusal in REFUSALS)


NEEDS_INCIDENT = [r for r in REGISTERED if r.incident]


@pytest.mark.parametrize("item", NEEDS_INCIDENT, ids=lambda i: f"{i.kind}-{i.id}")
def test_a_manager_cannot_reach_someone_elses_private_incident(
    item, bot, slack, incident
):
    _, channel = incident(restricted=True)
    before = everything()

    answer = send(bot, item, BOB, channel)

    assert everything() == before
    calls = [c for c in slack.take() if not c["method"].startswith("conversations.")]
    text = str(calls) + str(answer.body)
    assert "There is no such incident, or you do not have access to it." in text
    assert "Checkout" not in text


def test_people_with_access_are_let_in(bot, slack, incident):
    _, channel = incident()
    bot.click("incident.set_this_status_modal", BOB, channel)
    assert bot.opened_modal()["callback_id"] == "incident.set_this_status_modal"


def test_losing_access_takes_effect_at_once(bot, slack, incident):
    _, channel = incident()
    revoke = c.RevokeAccess(subject_type="user", subject_id=BOB, level="manager")
    execute(revoke, person(OWNER))
    slack.take()

    bot.command("list", BOB, channel)

    assert "do not have access" in slack.take()[-1]["args"]["text"]


def test_a_group_can_manage_incidents(bot, slack, workspace):
    slack.usergroups["S0ONCALL"] = {"handle": "oncall", "users": [CAROL, GUEST]}
    grant = c.GrantAccess(subject_type="group", subject_id="S0ONCALL", level="manager")
    execute(grant, person(OWNER))
    slack.take()

    bot.command("list", CAROL)
    assert slack.take()[-1]["args"]["text"] == "Open incidents."
    # Groups are edited by people who do not think about incidents, so a guest in
    # one still needs to be named.
    bot.command("list", GUEST)
    assert "cannot use Incident Bot" in slack.take()[-1]["args"]["text"]


def test_slack_being_down_means_no(bot, slack, incident):
    _, channel = incident()
    slack.fail = {"users.info": "internal_error"}
    from incidentbot.slack.app import directory

    directory._people.clear()
    bot.command("status resolved", ALICE, channel)
    with Session(db.engine) as session:
        assert session.exec(select(db.IncidentRecord)).one().status == "investigating"
