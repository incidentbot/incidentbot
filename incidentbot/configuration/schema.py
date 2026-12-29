"""
Config schema models — Pydantic BaseModel classes that define the shape of
config.yaml. Imported by settings.py to build the root Settings class.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Section(BaseModel):
    """A part of the config. A misspelled setting is an error, not a surprise."""

    model_config = ConfigDict(extra="forbid")


# ── Jobs ──────────────────────────────────────────────────────────────────────


class ScrapeForAgingIncidentsJob(Section):
    enabled: bool = True
    interval_days: int = 2
    max_age_days: int = 7
    ignore_statuses: list[str] = []


class Jobs(Section):
    scrape_for_aging_incidents: ScrapeForAgingIncidentsJob = Field(
        default_factory=ScrapeForAgingIncidentsJob
    )


# ── Reminders ─────────────────────────────────────────────────────────────────


class Conditions(Section):
    """Conditions that must all be true for a reminder or automation to fire."""

    no_roles_claimed: bool = False
    severity_is: list[str] | None = None
    status_is: list[str] | None = None
    status_is_final: bool = False
    is_security_incident: bool | None = None


class ReminderAction(Section):
    type: Literal["send_update", "snooze", "dismiss"]
    label: str | None = None
    intervals: list[int] | None = None  # minutes, for snooze only


class Reminder(Section):
    id: str
    message: str
    interval_minutes: int = Field(ge=1)
    once: bool = False
    conditions: Conditions | None = None
    include_role_buttons: bool = False
    actions: list[ReminderAction] = []
    enabled: bool = True

    @field_validator("id")
    @classmethod
    def _id_no_dots(cls, v: str) -> str:
        if "." in v:
            raise ValueError(
                "reminder id must not contain dots (used in action_id routing)"
            )
        return v


# ── Automations ───────────────────────────────────────────────────────────────


class AutomationAction(Section):
    type: Literal["invite_group", "page_pagerduty", "post_message"]
    name: str | None = None  # invite_group: group name
    escalation_policy: str | None = None  # page_pagerduty: policy name or ID
    priority: Literal["low", "high"] = "low"
    message: str | None = None  # post_message: text


class Automation(Section):
    id: str
    trigger: Literal[
        "on_open", "on_severity_change", "on_status_change", "on_final_status"
    ]
    conditions: Conditions | None = None
    actions: list[AutomationAction] = []
    enabled: bool = True


# ── Options ───────────────────────────────────────────────────────────────────


class AdditionalWelcomeMessage(Section):
    message: str
    pin: bool | None = False


class Options(Section):
    additional_welcome_messages: list[AdditionalWelcomeMessage] | None = None
    channel_name_prefix: str | None = "inc"
    channel_name_date_format: str | None = "YYYY-MM-DD"
    channel_name_use_date_prefix: bool | None = False
    meeting_link: str | None = None
    pin_meeting_link_to_channel: bool = False
    show_most_recent_incidents_app_home_limit: int = 5
    timezone: str = "UTC"
    updates_in_threads: bool | None = False


# ── Matrix ────────────────────────────────────────────────────────────────────


class Matrix(Section):
    """Only read with ``platform: matrix``. The access token is never in here."""

    homeserver: str | None = None
    user_id: str | None = None
    device_id: str = "INCIDENTBOT"
    # Where incidents are announced. An owner can choose another room in chat.
    digest_room_id: str | None = None
    # Where people's browsers reach the bot, for widgets.
    widget_base_url: str | None = None
    # Only if the homeserver answers other servers at another address.
    federation_url: str | None = None


# ── Root-level config objects ─────────────────────────────────────────────────


class Link(Section):
    title: str
    url: str


class RoleDefinition(Section):
    description: str
    is_lead: bool | None = False


class StatusDefinition(Section):
    initial: bool | None = False
    final: bool | None = False
