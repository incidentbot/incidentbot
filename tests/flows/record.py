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
    "declare_modal_security",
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
]

ALICE, BOB = "U0ALICE", "U0BOB"
DECLARE = "incident.declare_incident_modal."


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
        LOG_LEVEL="ERROR",
    )


def normalise(value):
    """Replace anything that changes from run to run."""
    text = json.dumps(value, sort_keys=True)
    text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?", "<TIME>", text)
    text = re.sub(r"\d{10}\.\d{7,}", "<EPOCH>", text)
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

    def _open(self, action: str, **kwargs) -> dict:
        self.bot.click(action, ALICE, **kwargs)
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
                DECLARE + "set_description": description,
                DECLARE + "set_components": "Checkout API",
                DECLARE + "set_impact": "Some orders fail",
                DECLARE + "set_severity": "sev2",
            }
            | {DECLARE + key: value for key, value in values.items()},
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

    def declare_modal_security(self):
        self.bot.click(
            DECLARE + "set_security_type",
            ALICE,
            selected="true",
            view={"id": "V1", "hash": "h"},
        )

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
        self.bot.submit(view, ALICE, {"incident.set_this_severity": severity})

    def set_severity(self):
        self._severity("sev1")

    def set_same_severity(self):
        self._severity("sev1")

    def status_modal(self):
        self.bot.click("incident.set_this_status_modal", ALICE, self.channel)

    def _status(self, status: str):
        view = self._open("incident.set_this_status_modal", channel=self.channel)
        self.bot.submit(view, ALICE, {"incident.set_this_status": status})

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
                "add_event_date": "2030-01-02",
                "add_event_time": "03:04",
                "add_event_text": "Turned off the new cache",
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
                "incident.update_modal.select_incident": f"<#{self.channel}>",
                "incident.update_modal.set_impacted_resources": "Checkout API",
                "incident.update_modal.set_message": "We found the cause.",
            },
        )

    def help(self):
        self.bot.click("incident.get_help_for_this_incident", ALICE, self.channel)

    def reminder_fires(self):
        from incidentbot.incident.reminders import run_reminder

        run_reminder(self.channel, "comms_reminder")
        run_reminder(self.channel, "role_watcher")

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
        self._declare("Billing job stuck", set_private="true")

    def declare_security_incident(self):
        self.channel = self._declare("Leaked test key", set_security_type="true")

    def slack_error_on_status_change(self):
        self.slack.fail = {"chat.update": "message_not_found"}
        self._status("identified")
        self.slack.fail = {}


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
        from incidentbot.startup import init_platform
        from incidentbot.slack.client import (
            store_slack_channel_list_db,
            store_slack_user_list_db,
        )
        from incidentbot.slack.handler import app

        SQLModel.metadata.create_all(engine)
        store_slack_channel_list_db()
        store_slack_user_list_db()
        init_platform()

        scenarios = Scenarios(Driver(app, slack), slack)
        slack.take()
        output = {}
        for name in SEQUENCE:
            getattr(scenarios, name)()
            output[name] = normalise(slack.take())

    json.dump(output, sys.stdout)


if __name__ == "__main__":
    main()
