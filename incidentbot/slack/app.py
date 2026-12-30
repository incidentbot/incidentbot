"""
The only door from Slack into the bot.

Listeners are registered here with the access they need, managers unless they say
otherwise. The check runs before the listener does, and the core checks every change
again. ``REGISTERED`` lets a test prove that nothing slipped past.
"""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from pydantic import ValidationError
from slack_bolt import App
from slack_sdk.webhook import WebhookClient
from sqlmodel import Session

from incidentbot.chat.message import Message
from incidentbot.configuration.settings import settings
from incidentbot.core import access, queries
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor
from incidentbot.core.errors import CoreError, Denied, Invalid, NotFound
from incidentbot.core.outbox import Permanent
from incidentbot.core.proposals import explain
from incidentbot.core.service import Result, execute
from incidentbot.logging import logger
from incidentbot.models import database as db
from incidentbot.slack import forms, render
from incidentbot.slack.client import call, client
from incidentbot.slack.directory import SlackDirectory

directory = SlackDirectory()
app = App(
    client=client,
    # The token is checked at start-up, where a problem can be explained.
    token_verification_enabled=False,
    process_before_response=False,
)

FAILED = "Something went wrong, and nothing was changed. The bot's logs say more."


@dataclass(frozen=True)
class Registered:
    kind: str
    id: str
    level: Level
    incident: bool


REGISTERED: list[Registered] = []


class Interaction:
    """One thing one person did in Slack."""

    def __init__(self, kind: str, body: dict[str, Any], level: Level) -> None:
        self.kind = kind
        self.body = body
        self.level = level
        self.incident: db.IncidentRecord | None = None
        self._afterwards: list[Callable[[], Any]] = []

    @cached_property
    def user_id(self) -> str:
        user = self.body.get("user")
        event = self.body.get("event") or {}
        return (
            ((user or {}).get("id") if isinstance(user, dict) else user)
            or self.body.get("user_id")
            or event.get("user", "")
        )

    @cached_property
    def actor(self) -> Actor:
        return Actor.person(self.user_id, directory.name(self.user_id), "slack")

    @cached_property
    def channel_id(self) -> str | None:
        event = self.body.get("event") or {}
        return (
            (self.body.get("channel") or {}).get("id")
            or self.body.get("channel_id")
            or event.get("channel")
            or (event.get("item") or {}).get("channel")
        )

    @cached_property
    def action(self) -> dict[str, Any]:
        return (self.body.get("actions") or [{}])[0]

    @property
    def value(self) -> str:
        chosen = self.action.get("selected_option") or self.action
        return chosen.get("value") or ""

    @cached_property
    def view(self) -> dict[str, Any]:
        return self.body.get("view") or {}

    @cached_property
    def fields(self) -> dict[str, Any]:
        return forms.values(self.view)

    @cached_property
    def meta(self) -> dict[str, Any]:
        try:
            meta = json.loads(self.view.get("private_metadata") or "{}")
        except ValueError:
            return {}
        return meta if isinstance(meta, dict) else {}

    @property
    def message_ts(self) -> str | None:
        return (self.body.get("message") or {}).get("ts")

    # ── Answering ─────────────────────────────────────────────────────────────

    def reply(self, answer: str | Message) -> None:
        """Say something only this person sees."""
        message = Message(answer) if isinstance(answer, str) else answer
        content = render.message(message)
        if self.incident and self.incident.channel_id != self.channel_id:
            content["blocks"] = _marked(content.get("blocks", []), self.incident)
        if url := self.body.get("response_url"):
            # Works in channels the bot is not in, and in direct messages.
            how = {"response_type": "ephemeral", "replace_original": False}
            answered = WebhookClient(url).send_dict(content | how)
            if answered.status_code != 200:
                logger.error("Slack refused an answer", reason=answered.body)
                refused = "Slack did not accept the answer. The bot's logs say more."
                WebhookClient(url).send_dict({"text": refused} | how)
        elif self.channel_id:
            call(
                client.chat_postEphemeral,
                channel=self.channel_id,
                user=self.user_id,
                **content,
            )
        else:
            call(
                client.chat_postMessage,
                channel=self.user_id,
                **content,
            )

    def open(self, view: dict[str, Any]):
        # From inside a modal, a new one goes on top of it.
        method = (
            client.views_push
            if self.view.get("type") == "modal"
            else (client.views_open)
        )
        return method(trigger_id=self.body["trigger_id"], view=view)

    def open_slowly(self, title: str, build: Callable[[], dict[str, Any]]) -> None:
        """
        Open a form that takes a while to fill in.

        Slack allows three seconds to open something, so this shows a page that says
        to wait, and then replaces it.
        """
        shown = self.open(notice(title, "One moment…"))
        try:
            page = build()
        except Exception as error:
            page = notice(title, problem(error))
        client.views_update(view_id=shown["view"]["id"], view=page)

    def afterwards(self, task: Callable[[], Any]) -> None:
        """Do something once Slack has its answer, which it wants within 3 seconds."""
        self._afterwards.append(task)

    def finish(self) -> None:
        for task in self._afterwards:
            try:
                task()
            except Exception as error:
                logger.exception("a follow-up to an interaction failed", error=error)

    def edit_message(self, message: Message) -> None:
        call(
            client.chat_update,
            channel=self.channel_id,
            ts=self.message_ts,
            **render.message(message),
        )

    # ── Acting ────────────────────────────────────────────────────────────────

    def _key(self, command: c.Command) -> str | None:
        """Names this one click, so that Slack sending it twice does no harm."""
        if self.kind == "view":
            base = self.view.get("id")
        elif self.kind == "action":
            base = f"{self.action.get('action_id')}:{self.action.get('action_ts')}"
        elif self.kind == "event":
            base = self.body.get("event_id")
        else:
            base = self.body.get("trigger_id")
        # One click can do several things, and each is done once.
        what = f"{type(command).__name__}:{command.model_dump_json()}"
        digest = hashlib.sha256(what.encode()).hexdigest()
        return f"{self.kind}:{base}:{digest}" if base else None

    def run(self, command: c.Command, **options: Any) -> Result:
        key = self._key(command)
        return execute(command, self.actor, idempotency_key=key, **options)

    def session(self) -> Session:
        return Session(db.engine, expire_on_commit=False)


def notice(title: str, text: str) -> dict[str, Any]:
    """A page that only says something."""
    return forms.modal("notice", title, [forms.words(text)], submit=None)


Handler = Callable[[Interaction], Any]


_ABOUT = re.compile(r"about-incident-(\d+)-\d+")


def _marked(blocks: list[dict], incident: db.IncidentRecord) -> list[dict]:
    """
    Name the incident on everything that can be clicked. An answer shown outside the
    incident's channel must not act on whichever incident that other channel is for.
    """
    return [
        block | {"block_id": f"about-incident-{incident.id}-{number}"}
        if block["type"] == "actions" or "accessory" in block
        else block
        for number, block in enumerate(blocks)
    ]


def _named(it: Interaction) -> int | None:
    found = _ABOUT.fullmatch(it.action.get("block_id") or "")
    return int(found[1]) if found else None


def _incident_for(it: Interaction, session: Session) -> db.IncidentRecord:
    """Find the incident from the modal, the message or the channel. Check access."""
    wanted = it.meta.get("incident") or _named(it)
    if wanted is None:
        found = queries.incident_in(session, it.channel_id)
        if found is None:
            raise NotFound("Use this in an incident's channel.")
        wanted = found.id
    return queries.incident(session, it.actor, int(wanted))


def _admit(kind: str, body: dict[str, Any], level: Level, incident: bool):
    """Check who this is before anything else happens."""
    it = Interaction(kind, body, Level.NONE)
    with it.session() as session:
        it.level = access.level_of(session, it.user_id)
        if it.level < level:
            raise Denied(_refusal(level, it.level))
        if incident or _named(it):
            it.incident = _incident_for(it, session)
    return it


def _refusal(needed: Level, held: Level) -> str:
    if held is Level.NONE:
        return "You cannot use Incident Bot in this workspace."
    if needed is Level.OWNER:
        return "Only an owner of Incident Bot can do that."
    return (
        "You do not have access to incidents. You can report a problem with "
        f"`{settings.root_slash_command} report`."
    )


def problem(error: Exception) -> str:
    if isinstance(error, CoreError):
        return str(error)
    if isinstance(error, ValidationError):
        return explain(error)
    if isinstance(error, Permanent):
        logger.warning("Slack refused something", error=str(error))
        return f"That did not work. {error}."
    logger.exception("a Slack interaction failed", error=error)
    return FAILED


def _register(kind: str, id: str | re.Pattern, level: Level, incident: bool) -> None:
    name = id.pattern if isinstance(id, re.Pattern) else id
    REGISTERED.append(Registered(kind, name, level, incident))


def action(
    id: str | re.Pattern, *, level: Level = Level.MANAGER, incident: bool = False
):
    """A button or menu. With ``incident``, the person must be able to see it."""

    def register(handler: Handler) -> Handler:
        _register("action", id, level, incident)

        @app.action(id)
        def listener(ack, body):
            ack()
            _guarded("action", body, level, incident, handler)

        return handler

    return register


def shortcut(id: str, *, level: Level = Level.MANAGER):
    def register(handler: Handler) -> Handler:
        _register("shortcut", id, level, False)

        @app.shortcut(id)
        def listener(ack, body):
            ack()
            _guarded("shortcut", body, level, False, handler)

        return handler

    return register


def command(name: str, *, level: Level):
    def register(handler: Handler) -> Handler:
        _register("command", name, level, False)

        @app.command(name)
        def listener(ack, body):
            ack()
            _guarded("command", body, level, False, handler)

        return handler

    return register


def _guarded(kind, body, level, incident, handler) -> None:
    try:
        it = _admit(kind, body, level, incident)
        handler(it)
        it.finish()
    except Exception as error:
        text = problem(error)
        try:
            Interaction(kind, body, Level.NONE).reply(text)
        except Exception as second:
            logger.warning("could not tell someone about a problem", error=second)


def view(id: str, *, level: Level = Level.MANAGER, incident: bool = False):
    """
    A submitted modal. The listener runs before Slack hears back, so a mistake shows
    inside the form and nothing typed is lost. It may return another view to show.
    """

    def register(handler: Handler) -> Handler:
        _register("view", id, level, incident)

        @app.view(id)
        def listener(ack, body):
            try:
                it = _admit("view", body, level, incident)
                following = handler(it)
            except Exception as error:
                _show_problem(ack, body["view"], error)
                return
            if following:
                ack(response_action="update", view=following)
            else:
                ack()
            it.finish()

        return handler

    return register


def _show_problem(ack, shown: dict[str, Any], error: Exception) -> None:
    text = problem(error)
    fields = {b.get("block_id") for b in shown["blocks"] if b["type"] == "input"}
    if isinstance(error, ValidationError):
        by_field = {
            str(e["loc"][0]): e["msg"]
            for e in error.errors(include_url=False, include_input=False)
            if e["loc"] and str(e["loc"][0]) in fields
        }
        if by_field:
            ack(response_action="errors", errors=by_field)
            return
    # A refusal is not about any one field, but Slack can only show it on one.
    named = error.field if isinstance(error, Invalid) else None
    field = named if named in fields else forms.first_input(shown)
    if field and isinstance(error, CoreError):
        ack(response_action="errors", errors={field: text})
        return
    ack(response_action="update", view=notice("Incident Bot", text))


def event(name: str, *, level: Level = Level.MANAGER):
    """
    Something that happened in Slack. People without access get no answer, because
    most events are not a request to the bot.
    """

    def register(handler: Handler) -> Handler:
        _register("event", name, level, False)

        @app.event(name)
        def listener(body):
            try:
                handler(_admit("event", body, level, False))
            except CoreError as error:
                logger.debug("ignored an event", event_name=name, reason=str(error))
            except Exception as error:
                logger.exception("an event failed", event_name=name, error=error)

        return handler

    return register


@app.error
def _unexpected(error):
    logger.exception("Slack sent something the bot could not handle", error=error)


@app.action(
    re.compile(
        r"^(link\.|view_postmortem$|view_upstream_incident$"
        r"|(jira|gitlab)\.view_issue$|(phare|statuspage)\.(open|view_incident)$"
        r"|incident\.(join_meeting|clicked_|add_on_call_to_channel$))"
    )
)
def _link(ack):
    """Slack reports clicks on links too. There is nothing to do."""
    ack()


@app.event("message")
def _message():
    """Installs from before v3 still send these. The bot does not read them."""
