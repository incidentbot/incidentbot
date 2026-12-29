"""
Settings, from three places: the environment, the optional config file, and .env.

Secrets only ever come from the environment. Each add-on reads its own, and only when
it is turned on. Choices owners make in the app live in the database instead, see
``core.preferences``.
"""

import os
import secrets
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, computed_field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)
from sqlalchemy import URL

from incidentbot.configuration.convert import leftovers
from incidentbot.configuration.schema import (
    Automation,
    Conditions,
    Jobs,
    Link,
    Matrix,
    Options,
    Reminder,
    ReminderAction,
    RoleDefinition,
    StatusDefinition,
)


class OldConfig(Exception):
    """The config file was written for v2."""


def refuse_v2(path: str | None = None) -> None:
    """Stop before anything else, above all before the database is migrated."""
    file = Path(path or os.getenv("CONFIG_FILE_PATH", "config.yaml"))
    if not file.is_file():
        return
    if found := leftovers(yaml.safe_load(file.read_text())):
        raise OldConfig(
            f"{file} was written for Incident Bot v2: it still has "
            f"{', '.join(found)}. Nothing was changed. Convert it with "
            f"`python -m incidentbot convert-config {file}` and read "
            "docs/upgrading-to-v3.md."
        )


refuse_v2()


_DEFAULT_REMINDERS: list[Reminder] = [
    Reminder(
        id="comms_reminder",
        message="Time to send a status update?",
        interval_minutes=30,
        actions=[
            ReminderAction(type="send_update", label="Send Update"),
            ReminderAction(type="snooze", intervals=[30, 60, 90]),
            ReminderAction(type="dismiss", label="Stop Reminders"),
        ],
    ),
    Reminder(
        id="role_watcher",
        message="No roles have been assigned yet — please review and claim as needed.",
        interval_minutes=10,
        once=True,
        conditions=Conditions(no_roles_claimed=True),
        include_role_buttons=True,
        actions=[ReminderAction(type="dismiss", label="Dismiss")],
    ),
]


class Settings(BaseSettings):
    # ── In the config file ────────────────────────────────────────────────────

    # Each add-on checks its own section. See incidentbot/addons.
    addons: dict[str, dict[str, Any] | None] = Field(default_factory=dict)
    digest_channel: str = "incidents"
    enable_pinned_images: bool = True
    icons: dict[str, dict[str, str]] = {
        "slack": {
            "channel": ":slack:",
            "components": ":jigsaw:",
            "description": ":mag_right:",
            "impact": ":chart_with_upwards_trend:",
            "meeting": ":busts_in_silhouette:",
            "postmortem": ":book:",
            "role": ":bust_in_silhouette:",
            "status": ":fire_extinguisher:",
            "stopwatch": ":stopwatch:",
            "severity": ":rotating_light:",
            "task": ":ballot_box_with_check:",
            "update": ":incoming_envelope:",
        },
    }
    jobs: Jobs = Field(default_factory=Jobs)
    reminders: list[Reminder] = Field(default_factory=lambda: list(_DEFAULT_REMINDERS))
    automations: list[Automation] = Field(default_factory=list)
    links: list[Link] | None = None
    matrix: Matrix = Field(default_factory=Matrix)
    options: Options = Field(default_factory=Options)
    pin_content_reacji: str = "pushpin"
    platform: Literal["slack", "matrix"] = "slack"
    roles: dict[str, RoleDefinition] = {
        "incident_commander": {
            "description": "The Incident Commander is the decision maker during a major incident, delegating tasks and listening to input from subject matter experts in order to bring the incident to resolution. They become the highest ranking individual on any major incident call, regardless of their day-to-day rank. Their decisions made as commander are final.\n\nYour job as an Incident Commander is to listen to the call and to watch the incident Slack room in order to provide clear coordination, recruiting others to gather context and details. You should not be performing any actions or remediations, checking graphs, or investigating logs. Those tasks should be delegated.\n\nAn IC should also be considering next steps and backup plans at every opportunity, in an effort to avoid getting stuck without any clear options to proceed and to keep things moving towards resolution.\n\nMore information: https://response.pagerduty.com/training/incident_commander/",
            "is_lead": True,
        },
        "scribe": {
            "description": "The purpose of the Scribe is to maintain a timeline of key events during an incident, documenting actions, and keeping track of any follow-up items that will need to be addressed.\n\nMore information: https://response.pagerduty.com/training/scribe/",
        },
        "subject_matter_expert": {
            "description": "A Subject Matter Expert (SME) is a domain expert or designated owner of a component or service that is part of the software stack. These are critical members of the incident response process that play pivotal roles in identifying and resolving individual components of impacted ecosystems.\n\nMore information: https://response.pagerduty.com/training/subject_matter_expert/",
        },
        "communications_liaison": {
            "description": "The purpose of the Communications Liaison is to be the primary individual in charge of notifying our customers of the current conditions, and informing the Incident Commander of any relevant feedback from customers as the incident progresses.\n\nIt's important for the rest of the command staff to be able to focus on the problem at hand, rather than worrying about crafting messages to customers.\nYour job as Communications Liaison is to listen to the call, watch the incident Slack room, and track incoming customer support requests, keeping track of what's going on and how far the incident is progressing (still investigating vs close to resolution).\n\nThe Incident Commander will instruct you to notify customers of the incident and keep them updated at various points throughout the call. You will be required to craft the message, gain approval from the IC, and then disseminate that message to customers.\n\nMore information: https://response.pagerduty.com/training/customer_liaison/",
        },
    }
    root_slash_command: str = "/incidentbot"
    severities: dict[str, str] = {
        "sev1": "This signifies a critical production scenario that impacts most or all users with a major impact on SLAs. This is an all-hands-on-deck scenario that requires swift action to restore operation. Customers must be notified.",
        "sev2": "This signifies a significant production degradation scenario impacting a large portion of users.",
        "sev3": "This signifies a minor production scenario that may or may not result in degradation. This situation is worth coordination to resolve quickly but does not indicate a critical loss of service for users.",
        "sev4": "This signifies an ongoing investigation. This incident has not been promoted to SEV3 yet, indicating there may be little to no impact, but the situation warrants a closer look. This is diagnostic in nature. This is the default setting for a new incident.",
    }
    statuses: dict[str, StatusDefinition] = {
        "investigating": {"initial": True},
        "identified": {},
        "monitoring": {},
        "resolved": {"final": True},
    }

    @property
    def config_file(self) -> str | None:
        file = Path(self.model_config["yaml_file"])
        return str(file) if file.is_file() else None

    # ── In the environment ────────────────────────────────────────────────────

    # Signs widget links and sign-in state. Set it, or both stop working on restart.
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(32))

    POSTGRES_DB: str
    POSTGRES_HOST: str
    POSTGRES_PASSWORD: str
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def DATABASE_URI(self) -> str:
        # Built from parts, so that any character may be in the password.
        return URL.create(
            "postgresql+psycopg",
            username=self.POSTGRES_USER,
            password=self.POSTGRES_PASSWORD,
            host=self.POSTGRES_HOST,
            port=self.POSTGRES_PORT,
            database=self.POSTGRES_DB,
        ).render_as_string(hide_password=False)

    SLACK_APP_TOKEN: str | None = None
    SLACK_BOT_TOKEN: str | None = None

    # Chat user IDs that always own the bot, separated by commas. For first setup
    # and for recovery when an owner leaves.
    OWNER_USER_IDS: str = ""

    @property
    def owner_user_ids(self) -> frozenset[str]:
        return frozenset(i.strip() for i in self.OWNER_USER_IDS.split(",") if i.strip())

    # Where people reach the bot over HTTPS, for signing in to the API and MCP. Not
    # needed for Slack itself.
    PUBLIC_URL: str | None = None
    # From the Slack app's Basic Information page, for Sign in with Slack.
    SLACK_CLIENT_ID: str | None = None
    SLACK_CLIENT_SECRET: str | None = None

    @property
    def can_sign_in(self) -> bool:
        """Whether clients can sign people in, rather than only take tokens."""
        ready = self.PUBLIC_URL and self.SLACK_CLIENT_ID and self.SLACK_CLIENT_SECRET
        return self.platform == "slack" and bool(ready)

    # Websites that may call the API from a browser, separated by commas.
    CORS_ORIGINS: str = ""

    @property
    def cors_origins(self) -> list[str]:
        return [
            o.strip().rstrip("/") for o in self.CORS_ORIGINS.split(",") if o.strip()
        ]

    TRUSTED_PROXIES: str = ""

    @property
    def trusted_proxies(self) -> list[str]:
        return [p.strip() for p in self.TRUSTED_PROXIES.split(",") if p.strip()]

    ENABLE_API_DOCS: bool = False
    LOG_LEVEL: str = "INFO"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        hide_input_in_errors=True,
        extra="ignore",
        yaml_file=os.getenv("CONFIG_FILE_PATH", "config.yaml"),
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            env_settings,
            YamlConfigSettingsSource(settings_cls),
            dotenv_settings,
        )


class UnknownSetting(Exception):
    """The config file has something in it that means nothing."""


def refuse_unknown(path: str | None = None) -> None:
    """Ignoring a misspelled section would quietly run on the defaults."""
    file = Path(path or os.getenv("CONFIG_FILE_PATH", "config.yaml"))
    if not file.is_file():
        return
    known = {name for name in Settings.model_fields if name.islower()}
    for name in yaml.safe_load(file.read_text()) or {}:
        if name in known:
            continue
        near = get_close_matches(str(name), known, 1)
        hint = f" Did you mean {near[0]}?" if near else ""
        if str(name).isupper():
            hint = " Secrets and connections go in the environment or .env."
        raise UnknownSetting(f"{file} has an unknown setting: {name}.{hint}")


refuse_unknown()
settings = Settings()
