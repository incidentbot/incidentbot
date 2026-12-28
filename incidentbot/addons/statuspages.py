"""What Statuspage and Phare have in common: a public notice, kept in step."""

from typing import Any

from sqlmodel import Session, select

from incidentbot.addons.base import Action, Addon, Choices, Field
from incidentbot.chat.message import (
    Button,
    Buttons,
    Divider,
    Fields,
    Header,
    Message,
    Part,
    Text,
    clip,
    esc,
)
from incidentbot.chat.port import current
from incidentbot.core import provisioning
from incidentbot.core.outbox import Permanent
from incidentbot.models import database as db

STATES: Choices = [
    ("investigating", "Investigating"),
    ("identified", "Identified"),
    ("monitoring", "Monitoring"),
    ("resolved", "Resolved"),
]
SHOWN_UPDATES = 10


class StatusPages(Addon):
    events = frozenset({"incident.ready"})
    Record: type

    def _create_form(self, incident) -> list[Field]: ...

    def _update_form(self, incident) -> list[Field]: ...

    def _create(self, incident, params: dict[str, Any], by: str, delivery) -> None: ...

    def _update(self, incident, params: dict[str, Any], by: str, delivery) -> None: ...

    def home(self) -> str:
        """Where people manage the page."""

    def state(self, record) -> str: ...

    def link(self, record) -> str | None: ...

    def history(self, record) -> list[tuple[str, str, str]]:
        """Past updates, oldest first: what was said, the state, and when."""

    # ── Shared ────────────────────────────────────────────────────────────────

    def actions(self) -> list[Action]:
        return [
            Action(
                "create",
                f"Start {self.title} Incident",
                f"start a {self.title} incident, which the public can see",
                run=self._create,
                form=self._create_form,
                offered=lambda incident: self.record(incident) is None,
            ),
            Action(
                "update",
                f"Update {self.title}",
                f"update the {self.title} incident, which the public can see",
                run=self._update,
                form=self._update_form,
                offered=lambda incident: self.record(incident) is not None,
            ),
        ]

    def record(self, incident):
        with Session(db.engine, expire_on_commit=False) as session:
            return session.exec(
                select(self.Record).where(self.Record.parent == incident.id)
            ).first()

    def need_none(self, incident, delivery) -> None:
        """Two people can fill in the form at once. Only one page should result."""
        if self.record(incident) and "incident" not in delivery.steps:
            raise Permanent(f"this incident already has a {self.title} incident")

    def need_record(self, incident):
        record = self.record(incident)
        if record is None:
            raise Permanent(f"this incident has no {self.title} incident yet")
        return record

    def _open(self, label: str, action: str) -> Button:
        return Button(label, f"addon.open.{self.name}.{action}", style="primary")

    def _home_button(self) -> Button:
        return Button(f"Open {self.title}", url=self.home())

    def _prompt_name(self, incident) -> str:
        return f"{self.name}_prompt_{incident.id}"

    def on_incident_ready(self, event, incident, delivery) -> None:
        message = Message(
            f"{self.title} prompt has been posted to an incident.",
            [
                Divider(),
                Text(
                    f"*{self.title}*: To start a {self.title} incident, use the prompt "
                    "here. In order to use this feature, you'll need to have access "
                    "rights."
                ),
                Buttons(
                    [
                        self._open(f"Start {self.title} Incident", "create"),
                        self._home_button(),
                    ]
                ),
                Divider(),
            ],
        )
        if ref := self.say(delivery, incident, "prompt", message):
            provisioning.remember(self._prompt_name(incident), ref)

    def card(self, record) -> Message:
        state = self.state(record).replace("_", " ").title()
        parts: list[Part] = [
            Divider(),
            Text(
                f"A {self.title} incident has been created. Use the options here to "
                "manage it."
            ),
            Text(f"*Name*: {esc(record.name)}\n*Status*: {state}"),
            Header(":loudspeaker: Updates"),
        ]
        for said, was, when in self.history(record)[-SHOWN_UPDATES:]:
            parts += [
                Fields(
                    [
                        f"*Message:* {esc(clip(said, 1500))}",
                        f"*Status:* {esc(was.replace('_', ' ').title())}",
                        f"*Time:* {esc(when)}",
                    ]
                ),
                Divider(),
            ]
        buttons = [self._open("Update Incident", "update")]
        if link := self.link(record):
            buttons.append(Button("View Incident", url=link, style="primary"))
        parts += [Buttons([*buttons, self._home_button()]), Divider()]
        return Message(f"{self.title} incident is now {state}.", parts)

    def show(self, incident, delivery) -> None:
        """Turn the prompt into the card, or redraw the card."""
        record = self.record(incident)
        ref = record.message_ts or provisioning.remember(self._prompt_name(incident))
        if ref and incident.channel_id:
            delivery.attempt(
                "card",
                lambda: current().edit(incident.channel_id, ref, self.card(record)),
                repeatable=True,
            )
        else:
            ref = self.say(delivery, incident, "card", self.card(record))
        if ref and record.message_ts != ref:
            record.message_ts = ref
            self.save(record)

    def pick(self, known: dict[str, Any], names: list[str] | None, what: str) -> list:
        """Turn names people picked into the other service's IDs."""
        for name in names or []:
            if name not in known:
                raise Permanent(f"{self.title} has no {what} called {name}")
        return [known[name] for name in names or []]
