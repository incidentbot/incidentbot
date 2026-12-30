"""Runs the automations from the config when an incident opens or changes."""

from sqlmodel import Session

from incidentbot.chat.message import Message
from incidentbot.chat.port import current
from incidentbot.chat.subscriber import is_private
from incidentbot.configuration.schema import Automation, AutomationAction
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core.actor import Actor
from incidentbot.core.conditions import met
from incidentbot.core.outbox import Delivery, Event, Subscriber
from incidentbot.core.service import execute
from incidentbot.logging import logger
from incidentbot.models import database as db

ACTOR = Actor.system("Automation")


class Automations(Subscriber):
    name = "automations"
    events = frozenset(
        {"incident.ready", "incident.status_changed", "incident.severity_changed"}
    )

    def handle(self, event: Event, delivery: Delivery) -> None:
        with Session(db.engine, expire_on_commit=False) as session:
            incident = session.get(db.IncidentRecord, event.incident_id)
            if incident is None:
                return
            due = [
                a
                for a in settings.automations
                if a.enabled
                and self._triggered(a.trigger, event)
                and met(session, a.conditions, incident)
            ]
        for automation in due:
            for number, action in enumerate(automation.actions):
                step = f"{automation.id} {number}"
                delivery.attempt(
                    step,
                    lambda a=automation, x=action: self._run(a, x, incident),
                )

    @staticmethod
    def _triggered(trigger: str, event: Event) -> bool:
        match trigger:
            case "on_open":
                return event.name == "incident.ready"
            case "on_severity_change":
                return event.name == "incident.severity_changed"
            case "on_status_change":
                return event.name == "incident.status_changed"
            case "on_final_status":
                return bool(event.payload.get("final"))
        return False

    def _run(self, automation: Automation, action: AutomationAction, incident) -> None:
        match action.type:
            case "invite_group":
                self._invite(automation, action, incident)
            case "page_pagerduty":
                execute(
                    c.RunAddonAction(
                        incident_id=incident.id,
                        addon="pagerduty",
                        action="page_policy",
                        params={
                            "escalation_policy": action.escalation_policy,
                            "priority": action.priority,
                        },
                    ),
                    ACTOR,
                )
            case "post_message":
                if incident.channel_id:
                    current().post(incident.channel_id, Message(action.message))

    @staticmethod
    def _invite(automation: Automation, action: AutomationAction, incident) -> None:
        if not incident.channel_id:
            return
        meant = automation.conditions and automation.conditions.is_security_incident
        if is_private(incident) and not meant:
            logger.info(
                "not inviting a group to a private incident",
                automation=automation.id,
                incident=incident.slug,
            )
            return
        members = current().group_by_name(action.name)
        if not members:
            logger.warning("group not found or empty", group=action.name)
            return
        current().invite(incident.channel_id, members)
        execute(
            c.AddTimelineEntry(
                incident_id=incident.id,
                kind="event",
                text=f"Group {action.name} was invited via automation",
            ),
            ACTOR,
        )
