"""The one way to change anything."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from incidentbot.core import access, policy, proposals
from incidentbot.core import commands as c
from incidentbot.core.actor import Actor
from incidentbot.core.clock import now
from incidentbot.core.errors import Changed, Conflict, Denied, NotFound
from incidentbot.core.handlers import HANDLERS, Context
from incidentbot.core.outbox import dispatcher
from incidentbot.core.policy import Client
from incidentbot.models import database as db

# Their result holds a secret, so it is never stored for replay.
_SECRET_RESULT = (c.CreateToken,)


@dataclass(frozen=True)
class Result:
    status: str  # done or proposed
    data: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False

    @property
    def proposed(self) -> bool:
        return self.status == "proposed"


def execute(
    command: c.Command,
    actor: Actor,
    *,
    idempotency_key: str | None = None,
    propose: bool = False,
    reason: str | None = None,
    seen_revision: int | None = None,
) -> Result:
    """
    Check, apply and record a command, then let everyone else know.

    A client's request that needs a person's approval comes back as ``proposed``.
    People can pass ``propose`` to save a draft. With an ``idempotency_key``, a
    repeat of the same request returns the first result and changes nothing. With
    ``seen_revision``, an incident that has moved on since is left alone.
    """
    # Objects stay readable after the commit.
    with Session(db.engine, expire_on_commit=False) as session:
        decision = policy.decide(session, actor, command)
        incident = _incident(session, actor, command.target)

        log = None
        if idempotency_key and not isinstance(command, _SECRET_RESULT):
            log, earlier = _claim(session, actor, command, idempotency_key, propose)
            if earlier:
                return Result(earlier["status"], earlier["data"], replayed=True)

        if incident is not None:
            # From here, changes to one incident happen one at a time.
            session.refresh(incident, with_for_update=True)
            if seen_revision not in (None, incident.revision):
                raise Changed(
                    incident.revision,
                    [],
                    "The incident changed since you read it: it is now at revision "
                    f"{incident.revision}. Read it again, and check your text "
                    "against it.",
                )

        context = Context(session, actor, incident)
        if propose or decision is Client.PROPOSE:
            if type(command).__name__ not in c.BY_NAME:
                raise Denied("That cannot be saved as a draft.")
            result = Result("proposed", proposals.create(context, command, reason))
        else:
            result = Result("done", HANDLERS[type(command)](context, command))

        if log is not None:
            log.result = {"status": result.status, "data": result.data}
            session.add(log)
        session.commit()

    dispatcher.notify()
    return result


def _incident(
    session: Session, actor: Actor, incident_id: int | None
) -> db.IncidentRecord | None:
    if incident_id is None:
        return None
    incident = session.get(db.IncidentRecord, incident_id)
    if incident is None or not access.can_see(session, actor, incident):
        raise NotFound("There is no such incident, or you do not have access to it.")
    return incident


def _claim(
    session: Session, actor: Actor, command: c.Command, key: str, propose: bool
) -> tuple[db.CommandLog, dict | None]:
    """Take the key, or return what the first request with it did."""

    def digest(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()

    # A key belongs to whoever sent it, so nobody can read or block another's.
    name = digest(actor.kind, actor.user_id, actor.client, actor.via, key)
    fingerprint = digest(type(command).__name__, command.model_dump(), propose)
    log = db.CommandLog(key=name, fingerprint=fingerprint, created_at=now())
    try:
        # Postgres makes a second request wait here until the first has finished.
        session.add(log)
        session.flush()
        return log, None
    except IntegrityError:
        # Nothing else has been written yet, so there is nothing to lose.
        session.rollback()
        first = session.get(db.CommandLog, name)
        if first.fingerprint != fingerprint:
            raise Conflict(
                "That request key was already used for something else."
            ) from None
        return first, first.result
