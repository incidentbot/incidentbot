"""
Plays every scenario against the real Slack app and prints the Slack calls made.

It runs in its own process because the app reads its settings at import time.
"""

import json
import os
import re
import sys
from unittest.mock import patch

SEQUENCE = [
    "menu_outside_incident",
    "menu_this_outside_incident",
    "unknown_command",
    "declare_modal",
    "declare_incident",
    "home_tab",
    "list_incidents",
    "menu_inside_incident",
    "describe",
    "join_lead_role",
    "join_same_role_twice",
    "join_second_role",
    "responders",
    "leave_role",
    "severity_modal",
    "set_severity",
    "set_same_severity",
    "status_modal",
    "set_status",
    "add_event_modal",
    "add_event",
    "view_events",
    "pin_message",
    "update_modal",
    "send_update",
    "help",
    "reminder_fires",
    "reminder_snooze",
    "reminder_dismiss",
    "mention_ping",
    "mention_help",
    "mention_unknown",
    "export_logs",
    "resolve",
    "archive",
    "declare_private_incident",
    "declare_security_incident",
    "slack_error_on_status_change",
    # New in v3
    "home_for_owner_before_setup",
    "settings_form",
    "access_form",
    "service_form",
    "home_for_owner",
    "home_for_reporter",
    "home_for_guest",
    "reporter_menu",
    "report_sent",
    "report_closed",
    "report_opened",
    "open_with_service",
    "workaround",
    "release_contacts",
    "finding",
    "edit_details",
    "set_reminder",
    "assign_role",
    "client_note",
    "client_proposal",
    "stale_proposal",
    "edit_proposal",
    "discard_proposal",
    "draft_update",
    "postmortem_file",
    "refused_click",
    "token_form",
]

OWNER, ALICE, BOB, CAROL = "U0OWNER", "U0ALICE", "U0BOB", "U0CAROL"


def configure() -> None:
    os.environ.update(
        IS_TEST_ENVIRONMENT="true",
        CONFIG_FILE_PATH="/nonexistent/config.yaml",
        POSTGRES_DB="x",
        POSTGRES_HOST="x",
        POSTGRES_PASSWORD="x",
        POSTGRES_PORT="5432",
        POSTGRES_USER="x",
        SLACK_BOT_TOKEN="xoxb-test",
        SLACK_APP_TOKEN="xapp-test",
        OWNER_USER_IDS="U0OWNER",
        LOG_LEVEL="ERROR",
    )


def normalise(value):
    """Replace anything that changes from run to run."""
    text = json.dumps(value, sort_keys=True)
    text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?", "<TIME>", text)
    text = re.sub(r"\d{10}\.\d{7,}", "<EPOCH>", text)
    text = re.sub(r'"initial_(date|time)": "[^"]+"', r'"initial_\1": "<NOW>"', text)
    text = re.sub(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<UUID>", text
    )
    text = re.sub(r"Version [^ ]+", "Version <VERSION>", text)
    return json.loads(text)


class Scenarios:
    def __init__(self, driver, slack) -> None:
        self.bot = driver
        self.slack = slack
        self.channel = ""

    def _open(self, action: str, user: str = ALICE, **kwargs) -> dict:
        self.bot.click(action, user, **kwargs)
        view = self.bot.opened_modal()
        self.slack.take()
        return view

    def _declare(self, description: str, **values) -> str:
        known = set(self.slack.channels)
        view = self._open("declare_incident_modal")
        self.bot.submit(
            view,
            ALICE,
            {
                "description": description,
                "components": "Checkout API",
                "impact": "Some orders fail",
                "severity": "sev2",
            }
            | values,
        )
        return next(iter(set(self.slack.channels) - known))

    def menu_outside_incident(self):
        self.bot.command("", ALICE)

    def menu_this_outside_incident(self):
        self.bot.command("this", ALICE)

    def unknown_command(self):
        self.bot.command("dance", ALICE)

    def declare_modal(self):
        self.bot.click("declare_incident_modal", ALICE)

    def declare_incident(self):
        self.channel = self._declare("Checkout is slow")

    def home_tab(self):
        self.bot.event({"type": "app_home_opened", "user": ALICE, "tab": "home"})

    def list_incidents(self):
        self.bot.click("incident.list_incidents", ALICE)

    def menu_inside_incident(self):
        self.bot.command("this", ALICE, self.channel)

    def describe(self):
        self.bot.click("incident.describe_this_incident", ALICE, self.channel)

    def _join(self, role: str, user: str = ALICE):
        self.bot.click(
            f"incident.join_this_incident_{role}",
            user,
            self.channel,
            value=f"join_this_incident_{role}",
        )

    def join_lead_role(self):
        self._join("incident_commander")

    def join_same_role_twice(self):
        self._join("incident_commander")

    def join_second_role(self):
        self._join("scribe", BOB)

    def responders(self):
        self.bot.click("incident.view_responders", ALICE, self.channel)

    def leave_role(self):
        self.bot.click(
            "incident.leave_this_incident",
            BOB,
            self.channel,
            value="leave_this_incident_as_scribe",
        )

    def severity_modal(self):
        self.bot.click("incident.set_this_severity_modal", ALICE, self.channel)

    def _severity(self, severity: str):
        view = self._open("incident.set_this_severity_modal", channel=self.channel)
        self.bot.submit(view, ALICE, {"severity": severity})

    def set_severity(self):
        self._severity("sev1")

    def set_same_severity(self):
        self._severity("sev1")

    def status_modal(self):
        self.bot.click("incident.set_this_status_modal", ALICE, self.channel)

    def _status(self, status: str):
        view = self._open("incident.set_this_status_modal", channel=self.channel)
        self.bot.submit(view, ALICE, {"status": status})

    def set_status(self):
        self._status("identified")

    def add_event_modal(self):
        self.bot.click("incident.add_event_modal", ALICE, self.channel)

    def add_event(self):
        view = self._open("incident.add_event_modal", channel=self.channel)
        self.bot.submit(
            view,
            ALICE,
            {
                "date": "2030-01-02",
                "time": "03:04",
                "text": "Turned off the new cache",
            },
        )

    def view_events(self):
        self.bot.click("incident.view_events", ALICE, self.channel)

    def pin_message(self):
        self.slack.channels[self.channel]["messages"].append(
            {
                "ts": "1700000099.000001",
                "user": BOB,
                "text": "Look at <#C0GENERAL|general> <https://example.com/a|this> <@U0ALICE>",
            }
        )
        self.bot.event(
            {
                "type": "reaction_added",
                "user": ALICE,
                "reaction": "pushpin",
                "item": {
                    "type": "message",
                    "channel": self.channel,
                    "ts": "1700000099.000001",
                },
            }
        )
        self.bot.click("incident.view_events", ALICE, self.channel)

    def update_modal(self):
        self.bot.click("incident_update_modal", ALICE)

    def send_update(self):
        view = self._open("incident_update_modal")
        self.bot.submit(
            view,
            ALICE,
            {
                "incident_id": "1",
                "impacted_resources": "Checkout API",
                "message": "We found the cause.",
            },
        )

    def help(self):
        self.bot.click("incident.get_help_for_this_incident", ALICE, self.channel)

    def reminder_fires(self):
        from incidentbot.chat.reminders import send_due

        make_reminders_due()
        send_due()

    def reminder_snooze(self):
        self.bot.click("reminder.snooze.comms_reminder.60", ALICE, self.channel)

    def reminder_dismiss(self):
        self.bot.click("reminder.dismiss.comms_reminder", ALICE, self.channel)

    def _mention(self, text: str):
        self.bot.event(
            {
                "type": "app_mention",
                "user": ALICE,
                "text": f"<@U0BOT> {text}",
                "channel": "C0GENERAL",
                "ts": "1700000050.000001",
            }
        )

    def mention_ping(self):
        self._mention("ping")

    def mention_help(self):
        self._mention("help")

    def mention_unknown(self):
        self._mention("dance please")

    def export_logs(self):
        self.bot.click("incident.export_chat_logs", ALICE, self.channel)

    def resolve(self):
        self._status("resolved")

    def archive(self):
        self.bot.click("incident.archive_incident_channel", ALICE, self.channel)

    def declare_private_incident(self):
        self._declare("Billing job stuck", options=["restricted"])

    def declare_security_incident(self):
        self.channel = self._declare(
            "Leaked test key", options=["is_security_incident"]
        )

    def slack_error_on_status_change(self):
        self.slack.fail = {"chat.update": "message_not_found"}
        self._status("identified")
        self.slack.fail = {}

    # ── New in v3 ─────────────────────────────────────────────────────────────

    def _home(self, user: str):
        self.bot.event({"type": "app_home_opened", "user": user, "tab": "home"})

    def home_for_owner_before_setup(self):
        self._home(OWNER)

    def settings_form(self):
        self.bot.click("setup.settings", OWNER)
        view = self.bot.opened_modal()
        values = {"review_channel": "C0REVIEW", "digest_channel": "C0DIGEST"}
        self.bot.submit(view, OWNER, values | {"switches": ["api_enabled"]})

    def access_form(self):
        self.bot.click("setup.access", OWNER)
        self.bot.submit(self.bot.opened_modal(), OWNER, {})

    def service_form(self):
        view = self._open("service.edit", OWNER, value="new")
        self.bot.submit(
            view,
            OWNER,
            {
                "name": "Checkout",
                "contacts": "The payments team",
                "logs": "Bob",
                "release": "Alice, Bob",
                "rollback": "Alice",
                "known_workarounds": "Orders can be taken by phone",
            },
        )
        self.bot.click("service.list", OWNER)

    def home_for_owner(self):
        self.bot.click("setup.finish", OWNER)

    def home_for_reporter(self):
        self._home(CAROL)

    def home_for_guest(self):
        self._home("U0GUEST")

    def reporter_menu(self):
        self.bot.command("list", CAROL)
        self.bot.command("status page is down", CAROL)

    def _report(self, text: str):
        self.bot.command("report", CAROL)
        self.bot.submit(self.bot.opened_modal(), CAROL, {"description": text})

    def report_sent(self):
        self._report("Invoices show <the wrong> total")

    def report_closed(self):
        view = self._open("report.close", value="1")
        self.bot.submit(view, ALICE, {"reply": "That is a preview, not an invoice."})

    def report_opened(self):
        self._report("I cannot log in")
        self.slack.take()
        self.bot.click("report.open_incident", ALICE, "C0REVIEW", value="2")
        self.bot.submit(self.bot.opened_modal(), ALICE, {"components": "Login"})

    def open_with_service(self):
        known = set(self.slack.channels)
        view = self._open("declare_incident_modal")
        self.bot.submit(
            view,
            ALICE,
            {"description": "Cards declined", "components": "Payments"}
            | {"service_id": "1"},
        )
        self.channel = next(iter(set(self.slack.channels) - known))

    def workaround(self):
        self.bot.command("workaround Take orders by phone", ALICE, self.channel)

    def release_contacts(self):
        view = self._open("incident.release_contacts", channel=self.channel)
        self.bot.submit(view, ALICE, {"release": "Carol"})

    def finding(self):
        self.bot.command(
            "finding confirmed The bank rejects our key", ALICE, self.channel
        )
        self.bot.command("finding It may have expired", ALICE, self.channel)

    def edit_details(self):
        view = self._open("incident.edit_details", channel=self.channel)
        self.bot.submit(view, ALICE, {"impact": "Nobody can pay by card"})

    def set_reminder(self):
        self.bot.command("remind 15 Check the error rate", ALICE, self.channel)

    def assign_role(self):
        view = self._open("incident.assign_role", channel=self.channel)
        self.bot.submit(view, ALICE, {"role": "scribe", "user_id": BOB})

    def _client(self, command, **options):
        from incidentbot.core.actor import Actor
        from incidentbot.core.policy import SCOPES
        from incidentbot.core.service import execute

        actor = Actor.for_client(
            "Test client", ALICE, "Alice Ash", "mcp", frozenset(SCOPES)
        )
        return execute(command, actor, **options)

    def client_note(self):
        from incidentbot.core import commands as c

        self._client(c.AddTimelineEntry(incident_id=5, text="Errors began at <noon>"))

    def _propose(self, **fields) -> str:
        from incidentbot.core import commands as c

        fields = {"message": "Cards work again."} | fields
        done = self._client(
            c.PostUpdate(incident_id=5, **fields), reason="The error rate is zero"
        )
        return str(done.data["proposal_id"])

    def client_proposal(self):
        number = self._propose(confirmed="The key was replaced")
        self.bot.click("proposal.approve", ALICE, self.channel, value=f"{number}:1:")

    def stale_proposal(self):
        age_timeline()
        self.stale = self._propose()
        self.bot.command("severity sev1", BOB, self.channel)
        self.slack.take()
        self.bot.click(
            "proposal.approve", ALICE, self.channel, value=f"{self.stale}:1:"
        )

    def edit_proposal(self):
        view = self._open("proposal.edit", channel=self.channel, value=self.stale)
        self.bot.submit(view, ALICE, {"message": "Most cards work again."})

    def discard_proposal(self):
        self.bot.click("proposal.discard", ALICE, self.channel, value=self.stale)

    def draft_update(self):
        self.bot.command("draft", ALICE, self.channel)
        self.bot.submit(
            self.bot.opened_modal(), ALICE, {"message": "We are looking into it."}
        )

    def postmortem_file(self):
        self.bot.command("postmortem", ALICE, self.channel)

    def refused_click(self):
        self.bot.click("incident.set_this_status_modal", CAROL, self.channel)

    def token_form(self):
        self.bot.click("token.create", ALICE)


def age_timeline() -> None:
    """Set what is recorded so far apart from what comes next. SQLite counts seconds."""
    from datetime import timedelta

    from sqlmodel import Session, select

    from incidentbot.models import database as db

    with Session(db.engine) as session:
        for entry in session.exec(select(db.IncidentEvent)):
            entry.created_at -= timedelta(hours=1)
            session.add(entry)
        session.commit()


def make_reminders_due() -> None:
    from sqlmodel import Session, select

    from incidentbot.core.clock import now
    from incidentbot.models import database as db

    with Session(db.engine) as session:
        for reminder in session.exec(select(db.IncidentReminder)):
            reminder.next_at = now()
            session.add(reminder)
        session.commit()


def main() -> None:
    configure()

    import requests
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, create_engine

    from tests.flows.driver import Driver
    from tests.flows.fake_slack import FakeSlack

    slack = FakeSlack()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    def no_network(*args, **kwargs):
        raise AssertionError("a scenario tried to use the network")

    with (
        patch(
            "slack_sdk.web.base_client.BaseClient.api_call",
            lambda self, api_method, **kwargs: slack.api_call(
                self, api_method, **kwargs
            ),
        ),
        patch(
            "slack_sdk.web.base_client.BaseClient._upload_file",
            lambda self, **kwargs: type("R", (), {"status": 200, "body": "OK"})(),
        ),
        patch("sqlmodel.create_engine", return_value=engine),
        patch.object(requests, "get", no_network),
        patch.object(requests, "post", no_network),
    ):
        from incidentbot import startup
        from incidentbot.core import commands as c
        from incidentbot.core.actor import Actor
        from incidentbot.core.outbox import dispatcher
        from incidentbot.core.service import execute
        from incidentbot.slack import run
        from incidentbot.slack.app import app

        SQLModel.metadata.create_all(engine)
        startup.load()
        run.use()
        dispatcher.inline = True
        olive = Actor.person("U0OWNER", "Olive Owner", "slack")
        for user in (ALICE, BOB):
            grant = c.GrantAccess(subject_type="user", subject_id=user, level="manager")
            execute(grant, olive)

        scenarios = Scenarios(Driver(app, slack), slack)
        slack.take()
        output = {}
        for name in SEQUENCE:
            getattr(scenarios, name)()
            output[name] = normalise(slack.take())

    json.dump(output, sys.stdout)


if __name__ == "__main__":
    main()
