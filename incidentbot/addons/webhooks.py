"""
Sends signed events about incidents to other systems.

Requests follow https://www.standardwebhooks.com, so receivers can check them with an
existing library. Nothing is sent until an owner turns webhooks on in the app, and
private and security incidents stay out unless an owner includes them too.
"""

import base64
import binascii
import hashlib
import hmac
import json
import time
from datetime import UTC
from typing import Literal, get_args
from urllib.parse import urlparse
from uuid import UUID

import requests
from pydantic import BaseModel, ConfigDict, field_validator
from sqlmodel import Session

from incidentbot.addons.base import (
    TIMEOUT,
    Addon,
    AddonConfig,
    Problem,
    calling,
    variable,
)
from incidentbot.api.views import Entry, Incident
from incidentbot.core import preferences
from incidentbot.core.outbox import Delivery, Event
from incidentbot.models import database as db

Name = Literal[
    "incident.opened",
    "incident.status_changed",
    "incident.severity_changed",
    "incident.details_changed",
    "incident.workaround_recorded",
    "incident.contacts_changed",
    "incident.role_assigned",
    "incident.role_removed",
    "incident.update_posted",
    "incident.timeline_added",
    "postmortem.created",
]


def is_local(url: str) -> bool:
    return urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}


def must_be_safe(url: str) -> str:
    parts = urlparse(url)
    if not parts.hostname or parts.username or parts.password:
        raise ValueError("must be a full address, without a username or password")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_local(url)):
        raise ValueError("must start with https://")
    return url


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    # Which events to send. Leave out for all of them.
    events: list[Name] | None = None
    # The environment variable that holds the signing secret.
    secret_env: str = "WEBHOOK_SECRET"

    _safe = field_validator("url")(must_be_safe)


class Config(AddonConfig):
    endpoints: list[Endpoint]

    @field_validator("endpoints")
    @classmethod
    def _named_once(cls, found: list[Endpoint]) -> list[Endpoint]:
        if not found:
            raise ValueError("needs at least one endpoint")
        if len({e.name for e in found}) != len(found):
            raise ValueError("every endpoint needs a name of its own")
        return found


def _key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        return base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    return secret.encode()


def sign(secret: str, id: str, timestamp: int, body: bytes) -> str:
    signed = f"{id}.{timestamp}.".encode() + body
    digest = hmac.new(_key(secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


class Webhooks(Addon):
    name = "webhooks"
    title = "Webhooks"
    events = frozenset(get_args(Name))

    def missing(self) -> list[str]:
        names = dict.fromkeys(e.secret_env for e in self.config.endpoints)
        return [name for name in names if not variable(name)]

    def check(self) -> list[Problem]:
        problems = []
        for name in dict.fromkeys(e.secret_env for e in self.config.endpoints):
            try:
                strong = len(_key(variable(name))) >= 24
            except binascii.Error:
                strong = False
            if not strong:
                problems.append(
                    Problem(
                        f"{name} is not a good signing secret.",
                        "Use at least 24 random characters, such as the output of "
                        "`openssl rand -hex 32`, and give the receiver the same value.",
                    )
                )
        return problems

    def handle(self, event: Event, delivery: Delivery) -> None:
        with Session(db.engine) as session:
            incident = session.get(db.IncidentRecord, event.incident_id)
            chosen = preferences.load(session)
            if incident is None or not self._may_send(incident, chosen):
                return
            data = {
                "incident": Incident.of(incident).model_dump(mode="json"),
                "change": event.payload,
            }
            if entry_id := event.payload.get("entry_id"):
                entry = session.get(db.IncidentEvent, UUID(entry_id))
                if entry is None:  # removed since
                    return
                data["change"] = {"entry": Entry.of(entry).model_dump(mode="json")}
        body = {
            "type": event.name,
            "timestamp": event.created_at.replace(
                tzinfo=event.created_at.tzinfo or UTC
            ).isoformat(),
            "actor": event.actor,
            "data": data,
        }
        content = json.dumps(body, separators=(",", ":")).encode()
        for endpoint in self.config.endpoints:
            if endpoint.events is None or event.name in endpoint.events:
                delivery.attempt(
                    endpoint.name,
                    lambda e=endpoint: self._send(e, str(event.uid), content),
                    # The receiver can tell a repeat by its webhook-id.
                    repeatable=True,
                )

    @staticmethod
    def _may_send(incident: db.IncidentRecord, chosen: preferences.Preferences) -> bool:
        """By what the incident is now, not what it was when this happened."""
        if not chosen.webhooks_enabled:
            return False
        if incident.is_security_incident:  # these count as restricted too
            return chosen.webhooks_include_security
        return not incident.restricted or chosen.webhooks_include_restricted

    def _send(self, endpoint: Endpoint, id: str, content: bytes) -> None:
        now = int(time.time())
        with calling(endpoint.name):
            answer = requests.post(
                endpoint.url,
                data=content,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "incidentbot",
                    "webhook-id": id,
                    "webhook-timestamp": str(now),
                    "webhook-signature": sign(
                        variable(endpoint.secret_env), id, now, content
                    ),
                },
                timeout=TIMEOUT,
                # A redirect could carry the content somewhere nobody chose.
                allow_redirects=False,
            )
            if answer.is_redirect:
                raise requests.HTTPError("it answered with a redirect", response=answer)
            answer.raise_for_status()


def addon(section: dict) -> Webhooks:
    return Webhooks(Config(**section))
