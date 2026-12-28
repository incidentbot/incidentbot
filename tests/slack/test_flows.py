"""What the recorded scenarios in tests/flows do not show."""

import pytest
from slack_sdk.errors import SlackApiError
from sqlmodel import Session, select

from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import outbox, preferences
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Invalid
from incidentbot.core.policy import SCOPES
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import person
from tests.slack.conftest import ALICE, BOB, CAROL, OWNER

FORM = {"description": "Checkout is slow", "components": "Checkout"}


def rows(kind):
    with Session(db.engine, expire_on_commit=False) as session:
        return list(session.exec(select(kind)))


def said(slack) -> list[str]:
    return [c["args"]["text"] for c in slack.take() if "text" in c["args"]]


def choose(**changes) -> None:
    execute(c.ChangePreferences(changes=changes), person(OWNER))


def client_asks(command) -> str:
    alice = Actor.for_client("Test client", ALICE, "Alice", "mcp", frozenset(SCOPES))
    return str(execute(command, alice).data["proposal_id"])


# ── The first owner ───────────────────────────────────────────────────────────


@pytest.fixture
def no_owner(slack, monkeypatch):
    monkeypatch.setattr(settings, "OWNER_USER_IDS", "")
    return slack


def home(bot, slack, user: str) -> str:
    slack.take()
    bot.event({"type": "app_home_opened", "user": user, "tab": "home"})
    return str(slack.take()[-1]["args"]["view"])


def test_a_workspace_owner_can_take_charge(bot, no_owner):
    assert "setup.claim" in home(bot, no_owner, OWNER)
    bot.click("setup.claim", OWNER)
    assert [(g.subject_id, g.level) for g in rows(db.AccessGrant)] == [(OWNER, "owner")]
    assert "Set up Incident Bot" in home(bot, no_owner, OWNER)


def test_nobody_else_can_take_charge(bot, no_owner):
    assert "setup.claim" not in home(bot, no_owner, ALICE)
    bot.click("setup.claim", ALICE)
    assert "Only an owner of this Slack workspace" in said(no_owner)[-1]
    assert rows(db.AccessGrant) == []


def test_claiming_asks_slack_again(bot, no_owner):
    home(bot, no_owner, OWNER)  # remembered as an owner of the workspace
    no_owner.users[OWNER]["is_owner"] = False
    bot.click("setup.claim", OWNER)
    assert rows(db.AccessGrant) == []


def test_there_is_nothing_to_claim_once_there_is_an_owner(bot, no_owner, monkeypatch):
    monkeypatch.setattr(settings, "OWNER_USER_IDS", ALICE)
    bot.click("setup.claim", OWNER)
    assert "already has an owner" in said(no_owner)[-1]


# ── Setup ─────────────────────────────────────────────────────────────────────


def test_setup_makes_the_channels_and_stores_them(bot, workspace):
    del workspace.channels["C0REVIEW"]
    bot.click("setup.channel.review", OWNER)
    channel = preferences.load().review_channel
    assert workspace.channels[channel]["is_private"]
    assert OWNER in workspace.channels[channel]["members"]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"is_private": False}, "It is public"),
        ({"members": []}, "Invite Incident Bot"),
        ({"is_ext_shared": True}, "People outside your workspace"),
        ({"is_archived": True}, "It is archived"),
    ],
)
def test_the_review_channel_must_be_safe(bot, workspace, change, why):
    bot.click("setup.settings", OWNER)
    workspace.channels["C0REVIEW"] |= change
    answer = bot.submit(bot.opened_modal(), OWNER, {"review_channel": "C0REVIEW"})
    assert why in answer.body
    assert '"review_channel"' in answer.body  # shown at that field
    assert preferences.load().review_channel is None


def test_owners_choose_who_manages(bot, workspace):
    workspace.usergroups["S0ONCALL"] = {"handle": "oncall", "users": [CAROL]}
    bot.click("setup.access", OWNER)
    bot.submit(
        bot.opened_modal(), OWNER, {"managers": [ALICE, CAROL], "groups": ["S0ONCALL"]}
    )
    held = {(g.subject_id, g.level) for g in rows(db.AccessGrant)}
    assert held == {(ALICE, "manager"), (CAROL, "manager"), ("S0ONCALL", "manager")}


def test_an_access_form_only_changes_what_was_changed(bot, workspace):
    bot.click("setup.access", OWNER)
    form = bot.opened_modal()
    # Someone else adds Carol while the form is open.
    grant = c.GrantAccess(subject_type="user", subject_id=CAROL, level="manager")
    execute(grant, person(OWNER))
    bot.submit(form, OWNER, {"managers": [ALICE]})
    assert {g.subject_id for g in rows(db.AccessGrant)} == {ALICE, CAROL}


def test_the_check_runs_in_app_home(bot, workspace):
    bot.click("setup.check", OWNER)
    page = str(bot.opened_modal())
    assert "No review channel is set" in page
    assert "Choose a private channel for your team in App Home." in page


def test_a_token_is_shown_once_and_can_be_revoked(bot, workspace):
    choose(api_enabled=True)
    bot.click("token.create", ALICE)
    answer = bot.submit(bot.opened_modal(), ALICE, {"client_name": "My script"})
    token = rows(db.ApiToken)[0]
    assert "ibt_" in answer.body
    assert "ibt_" not in str(rows(db.CommandLog)) + str(rows(db.OutboxEvent))
    bot.click("token.revoke", BOB, value=str(token.id))
    assert rows(db.ApiToken)[0].revoked_at is None
    bot.click("token.revoke", ALICE, value=str(token.id))
    assert rows(db.ApiToken)[0].revoked_at


# ── Reports ───────────────────────────────────────────────────────────────────


def report(bot, user: str = CAROL) -> None:
    bot.command("report", user)
    bot.submit(bot.opened_modal(), user, {"description": "Login is broken"})


def test_without_a_review_channel_owners_are_told_in_private(bot, workspace):
    report(bot)
    posts = [c for c in workspace.take() if c["method"] == "chat.postMessage"]
    assert [p["args"]["channel"] for p in posts] == [OWNER]


def test_a_review_channel_made_public_later_is_not_used(bot, workspace):
    choose(review_channel="C0REVIEW")
    workspace.channels["C0REVIEW"]["is_private"] = False
    report(bot)
    posts = [c for c in workspace.take() if c["method"] == "chat.postMessage"]
    assert [p["args"]["channel"] for p in posts] == [OWNER]


def test_guests_can_report_only_when_an_owner_allows_it(bot, workspace):
    bot.command("report", "U0GUEST")
    assert "cannot use Incident Bot" in said(workspace)[-1]
    choose(guests_can_report=True)
    report(bot, "U0GUEST")
    assert len(rows(db.Report)) == 1
    bot.command("report", "U0EXT")
    assert "cannot use Incident Bot" in said(workspace)[-1]


def test_a_report_is_decided_once(bot, workspace):
    report(bot)
    bot.click("report.close", ALICE, value="1")
    form = bot.opened_modal()
    bot.submit(form, ALICE, {"reply": "Fixed"})
    answer = bot.submit(form, BOB, {"reply": "Not a problem"})
    assert "already closed" in answer.body
    assert rows(db.Report)[0].reply == "Fixed"


# ── Trouble ───────────────────────────────────────────────────────────────────


def test_a_form_sent_twice_opens_one_incident(bot, workspace):
    bot.click("declare_incident_modal", ALICE)
    form = bot.opened_modal()
    first = bot.submit(form, ALICE, FORM)
    again = bot.submit(form, ALICE, FORM, repeat=True)
    assert first.body == again.body
    assert len(rows(db.IncidentRecord)) == 1


def test_an_incident_is_kept_when_slack_fails(bot, workspace):
    workspace.fail = {"conversations.create": "internal_error"}
    bot.click("declare_incident_modal", ALICE)
    bot.submit(bot.opened_modal(), ALICE, FORM)
    assert rows(db.IncidentRecord)[0].channel_id is None

    workspace.fail = {}
    with Session(db.engine) as session:
        for delivery in session.exec(select(db.OutboxDelivery)):
            delivery.next_attempt_at = delivery.next_attempt_at.replace(year=2020)
            session.add(delivery)
        session.commit()
    outbox.dispatcher.drain()
    assert rows(db.IncidentRecord)[0].channel_id


def test_a_mistake_shows_in_the_form(bot, workspace):
    bot.click("declare_incident_modal", ALICE)
    form = bot.opened_modal()
    answer = bot.submit(form, ALICE, FORM | {"workaround_status": "available"})
    assert '"response_action": "errors"' in answer.body
    assert rows(db.IncidentRecord) == []


def test_text_cannot_ping_or_pose_as_a_link(bot, workspace):
    choose(public_digest_details=True)
    bot.click("declare_incident_modal", ALICE)
    bad = "<!channel> <https://evil.example|your bank>"
    bot.submit(bot.opened_modal(), ALICE, FORM | {"description": bad})
    sent = str(workspace.take())
    assert "<!channel>" not in sent
    assert "<https://evil.example" not in sent


@pytest.mark.parametrize(
    "options", [{"restricted": True}, {"is_security_incident": True}]
)
def test_private_incidents_are_not_announced(bot, workspace, incident, options):
    number, channel = incident(**options)
    bot.command("status identified", ALICE, channel)
    with pytest.raises(Invalid):
        execute(c.PostUpdate(incident_id=number, message="x"), person(ALICE))
    assert "C0DIGEST" not in {c["args"].get("channel") for c in workspace.take()}


def test_an_unanswered_request_to_slack_is_reported_not_repeated(
    bot, workspace, incident
):
    number, channel = incident()
    real = workspace.api_call

    def lost(client, api_method, **kwargs):
        if api_method == "chat.postMessage":
            raise TimeoutError
        return real(client, api_method, **kwargs)

    workspace.api_call = lost
    execute(c.PostUpdate(incident_id=number, message="All clear"), person(ALICE))
    steps = [d.steps for d in rows(db.OutboxDelivery) if "update" in (d.steps or {})]
    assert steps[-1]["update"]["state"] == "unknown"


# ── Commands ──────────────────────────────────────────────────────────────────


def test_commands_work_from_anywhere_by_name(bot, workspace, incident):
    number, _ = incident()
    bot.command(f"inc-{number} status identified", BOB)
    assert rows(db.IncidentRecord)[0].status == "identified"
    bot.command(f"inc-{number} resolve", BOB)
    assert rows(db.IncidentRecord)[0].status == "resolved"


def test_a_manager_joins_a_private_channel_from_the_list(bot, workspace, incident):
    number, channel = incident()
    assert BOB not in workspace.channels[channel]["members"]
    bot.click("incident.join_channel", BOB, value=str(number))
    assert BOB in workspace.channels[channel]["members"]


# ── Proposals ─────────────────────────────────────────────────────────────────


def test_a_client_only_opens_an_incident_once_someone_approves(bot, workspace):
    choose(review_channel="C0REVIEW")
    number = client_asks(c.OpenIncident(**FORM))
    assert rows(db.IncidentRecord) == []
    bot.click("proposal.approve", BOB, "C0REVIEW", value=f"{number}:1:")
    opened = rows(db.IncidentRecord)[0]
    # Both are let in: the person the client works for, and whoever approved.
    assert {ALICE, BOB} <= set(workspace.channels[opened.channel_id]["members"])


def test_approving_twice_does_it_once(bot, workspace, incident):
    incident_id, channel = incident()
    number = client_asks(c.PostUpdate(incident_id=incident_id, message="All clear"))
    workspace.take()
    bot.click("proposal.approve", ALICE, channel, value=f"{number}:1:")
    bot.click("proposal.approve", BOB, channel, value=f"{number}:1:")
    calls = workspace.take()
    posts = [
        c
        for c in calls
        if c["method"] == "chat.postMessage" and c["args"]["channel"] == "C0DIGEST"
    ]
    assert len(posts) == 1
    assert "already approved" in str(calls)


def test_a_proposal_for_a_private_incident_stays_there(bot, workspace, incident):
    choose(review_channel="C0REVIEW")
    incident_id, channel = incident(restricted=True)
    workspace.take()
    client_asks(c.SetStatus(incident_id=incident_id, status="resolved"))
    assert {c["args"]["channel"] for c in workspace.take()} == {channel}


def test_the_fake_fails_like_slack(workspace):
    from incidentbot.slack.client import client

    workspace.fail = {"chat.postMessage": "is_archived"}
    with pytest.raises(SlackApiError):
        client.chat_postMessage(channel="C0GENERAL", text="x")


# ── Which incident a click is about ───────────────────────────────────────────


def _blocks(slack) -> list[dict]:
    return [b for call in slack.take() for b in call["args"].get("blocks") or []]


def test_a_menu_shown_elsewhere_acts_on_the_incident_it_named(bot, workspace, incident):
    first, _ = incident()
    second, other = incident(description="Search is down")
    workspace.take()
    bot.command(f"inc-{first} this", ALICE, other)
    menu = _blocks(workspace)
    block = next(
        b["block_id"]
        for b in menu
        for e in b.get("elements", [])
        if e.get("action_id") == "incident.archive_incident_channel"
    )
    bot.click("incident.archive_incident_channel", ALICE, other, block=block)
    asked = [e for e in rows(db.OutboxEvent) if e.name == "channel.archive_requested"]
    assert [e.incident_id for e in asked] == [first]


def test_naming_an_incident_does_not_get_around_access(bot, workspace, incident):
    number, _ = incident(is_security_incident=True)
    workspace.take()
    bot.click(
        "incident.describe_this_incident", BOB, block=f"about-incident-{number}-1"
    )
    assert "do not have access" in said(workspace)[-1]


def test_a_private_incident_does_not_offer_updates(bot, workspace, incident):
    _, channel = incident(restricted=True)
    incident(description="Search is down")
    workspace.take()
    bot.click("incident_update_modal", ALICE, channel)
    assert "This incident is private" in said(workspace)[-1]


def test_someone_can_be_taken_out_of_a_role(bot, workspace, incident):
    number, channel = incident()
    assign = c.AssignRole(incident_id=number, role="scribe", user_id=BOB)
    execute(assign, person(ALICE))
    bot.click("incident.remove_from_role", ALICE, channel, value=f"{BOB}:scribe")
    assert rows(db.IncidentParticipant) == []


def test_a_proposed_workaround_can_be_edited(bot, workspace, incident):
    number, channel = incident()
    asked = client_asks(c.RecordWorkaround(incident_id=number, text="Use the old page"))
    bot.click("proposal.edit", ALICE, channel, value=asked)
    bot.submit(bot.opened_modal(), ALICE, {"text": "Use the new page"})
    assert rows(db.Proposal)[0].payload["text"] == "Use the new page"


# ── Slack plans and settings ──────────────────────────────────────────────────


def test_access_can_be_given_without_user_groups(bot, workspace):
    workspace.fail["usergroups.list"] = "plan_upgrade_required"
    bot.click("setup.access", OWNER)
    bot.submit(bot.opened_modal(), OWNER, {"managers": [ALICE, BOB, CAROL]})
    assert CAROL in {g.subject_id for g in rows(db.AccessGrant)}


def test_a_channel_the_owner_cannot_see_is_not_cleared_by_accident(bot, workspace):
    choose(review_channel="C0REVIEW")
    assert OWNER not in workspace.channels["C0REVIEW"]["members"]
    bot.click("setup.settings", OWNER)
    bot.submit(bot.opened_modal(), OWNER, {"review_channel": None})
    assert preferences.load().review_channel == "C0REVIEW"


def test_every_token_can_be_revoked(bot, workspace):
    choose(api_enabled=True)
    for number in range(12):
        execute(
            c.CreateToken(
                client_name=f"Client {number}", days=30, scopes=["incidents:read"]
            ),
            person(ALICE),
        )
    assert "See All 12" in home(bot, workspace, ALICE)
    bot.click("token.all", ALICE)
    assert str(bot.opened_modal()).count("'token.revoke'") == 12


def test_the_topic_names_whoever_took_the_lead_last(bot, workspace, incident):
    number, _ = incident()
    for user in (ALICE, BOB):
        lead = c.AssignRole(incident_id=number, role="incident_commander", user_id=user)
        execute(lead, person(ALICE))
    topics = [
        call["args"]["topic"]
        for call in workspace.take()
        if call["method"] == "conversations.setTopic"
    ]
    assert BOB in topics[-1] and ALICE not in topics[-1]
