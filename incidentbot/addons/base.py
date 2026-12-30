"""
What an add-on is.

Subclass ``Addon`` in a module of its own, name it in ``registry.MODULES``, and it can
be turned on under ``addons:`` in the config. An add-on

- says what settings it takes (``Config``) and what secrets it needs (``Env``),
- reacts to events, in methods named after them: ``on_incident_ready``,
- may offer ``actions``, which people use from chat, the API and MCP alike,
- may write postmortems or create meetings.

Everything it does happens after the change is saved. Calls to the other service go
through ``delivery.step``, so a retry never repeats one that worked.
"""

import os
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import requests
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlmodel import Session

from incidentbot.chat.message import Message, clip
from incidentbot.chat.port import current
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Denied, Invalid
from incidentbot.core.outbox import Delivery, Event, Permanent, Subscriber
from incidentbot.core.service import execute
from incidentbot.models import database as db

TIMEOUT = (5, 30)


@dataclass(frozen=True)
class Problem:
    """Something wrong with the setup, and what to do about it."""

    what: str
    fix: str
    # The bot cannot start like this.
    stops: bool = False


class AddonConfig(BaseModel):
    """An add-on's section in the config. Typos are errors, not surprises."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class Permissions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Chat groups, by name, whose members may use the add-on. Empty means everyone
    # who can manage incidents.
    groups: list[str] | None = None


class AddonEnv(BaseSettings):
    """An add-on's secrets, read from the environment only when it is enabled."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )


def variable(name: str) -> str | None:
    """A secret whose name the config chooses, from the environment or .env."""
    return os.getenv(name) or dotenv_values(".env").get(name) or None


Choices = list[tuple[str, str]]  # (value, label)


@dataclass(frozen=True)
class Field:
    """One thing to fill in before an action runs."""

    name: str
    label: str
    kind: Literal["text", "long", "choice", "choices", "yes"] = "text"
    required: bool = True
    initial: Any = None
    choices: Choices = field(default_factory=list)
    hint: str | None = None


@dataclass(frozen=True)
class Action:
    """Something people can ask an add-on to do for an incident."""

    name: str
    label: str
    summary: str  # finishes "wants to …"
    run: Callable[[db.IncidentRecord, dict[str, Any], str, Delivery], None]
    # The form may ask the other service for choices, so it is built when needed.
    form: Callable[[db.IncidentRecord], list[Field]] = lambda incident: []
    offered: Callable[[db.IncidentRecord], bool] = lambda incident: True
    # Left out of menus. Automations use these.
    hidden: bool = False


def is_private(incident: db.IncidentRecord) -> bool:
    return bool(incident.restricted or incident.is_security_incident)


def ticket_label(incident: db.IncidentRecord) -> str:
    """
    Marks an incident's tickets, so they can be found again. The channel's name says
    what a private incident is about, and more people see labels than the ticket.
    """
    if is_private(incident):
        return incident.slug
    return incident.channel_name or incident.slug


def ticket_labels(incident: db.IncidentRecord) -> list[str]:
    """What its tickets may be marked with. v2 always used the channel's name."""
    new = ticket_label(incident)
    return list(dict.fromkeys([new, incident.channel_name or new]))


def _causes(error: BaseException) -> Iterator[BaseException]:
    seen: BaseException | None = error
    while seen is not None:
        if isinstance(seen, BaseExceptionGroup):  # from async client libraries
            seen = seen.exceptions[0]
            continue
        yield seen
        seen = seen.__cause__ or seen.__context__


def _status(error: BaseException) -> int | None:
    """The HTTP status, however this client library reports it."""
    for cause in _causes(error):
        for holder in (cause, getattr(cause, "response", None)):
            for name in ("response_code", "status_code"):
                if isinstance(code := getattr(holder, name, None), int):
                    return code
    return None


def _lost(error: BaseException) -> bool:
    """True when the request may have arrived, but the answer did not."""
    for cause in _causes(error):
        if isinstance(cause, requests.ConnectTimeout):
            return False
        if type(cause).__name__ in {
            "BrokenPipeError",
            "ConnectionResetError",
            "ReadTimeout",
            "ReadError",
            "RemoteDisconnected",
            "RemoteProtocolError",
            "TimeoutError",
            "WriteError",
        }:
            return True
    return False


@contextmanager
def calling(service: str, *, creates: bool = False) -> Iterator[None]:
    """
    Sort a client library's errors into the outbox's terms.

    A clear "no" is not worth repeating. With ``creates``, a call that may have gone
    through is not repeated either, so nothing is created twice.
    """
    try:
        yield
    except Permanent:
        raise
    except Exception as error:
        code = _status(error)
        if code is None:
            if _lost(error):
                raise TimeoutError(f"{service} did not answer in time") from error
            raise
        message = f"{service} answered {code}: {clip(str(error), 300)}"
        if code in {408, 425, 429, 503}:
            raise RuntimeError(message) from error
        if code >= 500:
            kind = TimeoutError if creates else RuntimeError
            raise kind(message) from error
        raise Permanent(message) from error


class Addon(Subscriber):
    name: str
    title: str
    Config: type[AddonConfig] = AddonConfig
    Env: type[AddonEnv] = AddonEnv
    # Set to be asked for these. See ``core.extensions``.
    writes_postmortems = False
    syncs_postmortems = False

    def __init__(self, config: AddonConfig) -> None:
        self.config = config
        self.env = self.Env()

    # ── To fill in ────────────────────────────────────────────────────────────

    def missing(self) -> list[str]:
        """Names of the environment variables that are needed but not set."""
        return []

    def check(self) -> list[Problem]:
        """Try the connection. Only called when nothing is ``missing``."""
        return []

    def actions(self) -> list[Action]:
        return []

    def allowed_groups(self) -> list[str] | None:
        permissions = getattr(self.config, "permissions", None)
        return permissions.groups if permissions else None

    def writes_unasked(self, incident: db.IncidentRecord) -> bool:
        """Whether to write a postmortem as soon as an incident is resolved."""
        return False

    # ── Provided ──────────────────────────────────────────────────────────────

    def action(self, name: str) -> Action | None:
        return next((a for a in self.actions() if a.name == name), None)

    def check_params(self, action: Action, params: dict[str, Any]) -> dict[str, Any]:
        """
        Check what was filled in against the fixed part of the form.

        Choices that come from the other service are checked when the action runs,
        because that means a call to it.
        """
        fields = {f.name: f for f in self.fields(action)}
        if unknown := set(params) - set(fields):
            raise Invalid(f"{action.label} has no field called {sorted(unknown)[0]}.")
        clean: dict[str, Any] = {}
        for name, spec in fields.items():
            value = params.get(name)
            if value in (None, "", []):
                if spec.required and spec.kind != "yes":
                    raise Invalid(f"{spec.label} is missing.")
                clean[name] = False if spec.kind == "yes" else None
                continue
            wanted = {"choices": list, "yes": bool}.get(spec.kind, str)
            if not isinstance(value, wanted):
                raise Invalid(f"{spec.label} is not in the right form.")
            if spec.kind == "choices" and not all(isinstance(v, str) for v in value):
                raise Invalid(f"{spec.label} is not in the right form.")
            if spec.kind == "choice" and spec.choices:
                known = [v for v, _ in spec.choices]
                if value not in known:
                    raise Invalid(f"{spec.label} must be one of: {', '.join(known)}.")
            clean[name] = value
        return clean

    def fields(self, action: Action) -> list[Field]:
        """The form without anything that needs the other service or an incident."""
        return action.form(None)

    def handle(self, event: Event, delivery: Delivery) -> None:
        with Session(db.engine, expire_on_commit=False) as session:
            incident = session.get(db.IncidentRecord, event.incident_id)
            if incident is None:
                return
            session.expunge(incident)
            if (
                event.name == "postmortem.requested"
                and not delivery.steps
                and queries.postmortem_url(session, incident.id)
            ):
                return  # two people asked
        if event.name == "addon.action_requested":
            action = self.action(event.payload["action"])
            action.run(
                incident, event.payload["params"], event.payload["asked_by"], delivery
            )
            return
        getattr(self, "on_" + event.name.replace(".", "_"))(event, incident, delivery)

    def gave_up(self, event: Event) -> None:
        """Say so in the channel when something people asked for did not happen."""
        what = {"postmortem.requested": "write the postmortem"}.get(event.name)
        if event.name == "addon.action_requested":
            what = self.action(event.payload["action"]).summary
        if what is None:
            return
        with Session(db.engine) as session:
            incident = session.get(db.IncidentRecord, event.incident_id)
            channel = incident and incident.channel_id
        if channel:
            text = (
                f":warning: I could not {what}. Check {self.title} before trying "
                "again, in case it did go through. The bot's logs say more."
            )
            current().post(channel, Message(text))

    # ── Helpers for add-ons ───────────────────────────────────────────────────

    def create(self, delivery: Delivery, step: str, call: Callable[[], Any]) -> Any:
        """Make something at the other service, at most once."""

        def guarded():
            with calling(self.title, creates=True):
                return call()

        made = delivery.step(step, guarded)
        if made is None:
            raise Permanent(f"it is not known whether {self.title} did it")
        return made

    def say(
        self,
        delivery: Delivery,
        incident: db.IncidentRecord,
        step: str,
        message: Message,
        *,
        pin: bool = False,
    ) -> str | None:
        channel = incident.channel_id
        if not channel:
            return None
        ref = delivery.attempt(step, lambda: current().post(channel, message))
        if ref and pin:
            delivery.attempt(
                f"pin {step}", lambda: current().pin(channel, ref), repeatable=True
            )
        return ref

    @staticmethod
    def save(record: Any) -> None:
        """Store a record. Doing it again on a retry changes nothing."""
        with Session(db.engine) as session:
            session.merge(record)
            session.commit()

    @staticmethod
    def record_id(url: str) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_URL, url)

    def log(self, incident: db.IncidentRecord, text: str) -> None:
        execute(
            c.AddTimelineEntry(incident_id=incident.id, kind="event", text=text),
            Actor.system(self.title),
        )

    def postmortem_done(self, incident: db.IncidentRecord, url: str) -> None:
        execute(
            c.RecordPostmortem(incident_id=incident.id, url=url, provider=self.name),
            Actor.system(self.title),
        )

    @staticmethod
    def people_and_timeline(incident: db.IncidentRecord):
        system = Actor.system("Incident Bot")
        with Session(db.engine, expire_on_commit=False) as session:
            return (
                queries.participants(session, system, incident.id),
                queries.timeline(session, system, incident.id),
            )

    def refuse_unless_allowed(self, user_id: str | None) -> None:
        groups = self.allowed_groups()
        if not groups or user_id is None:
            return
        if not any(user_id in current().group_by_name(group) for group in groups):
            raise Denied(f"You don't have permission to use {self.title}.")
