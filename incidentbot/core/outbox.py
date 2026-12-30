"""
Tells the rest of the bot what happened, reliably.

A change and its event are saved in one transaction. Afterwards each subscriber
(the chat platform, each add-on, automations) gets its own delivery, which is
retried by itself. A failure in one never undoes the change or holds up another.

A subscriber does its outside calls through ``Delivery.step`` or ``attempt``, which
remember what is already done. A retry then carries on where it stopped, and a call
that may already have gone through is reported instead of being repeated.
"""

import http.client
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.error import URLError

import requests
from sqlalchemy import exists, update
from sqlalchemy.orm import aliased
from sqlmodel import Session, col, delete, or_, select

from incidentbot.core.actor import Actor
from incidentbot.core.clock import now
from incidentbot.logging import logger
from incidentbot.models import database as db

RETRY_AFTER = [
    timedelta(seconds=10),
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=30),
]
# A claim this old belongs to a process that stopped. Longer than any one call.
STALE_CLAIM = timedelta(minutes=10)
KEEP_HISTORY = timedelta(days=30)


class Permanent(Exception):
    """Trying again cannot help."""


@dataclass(frozen=True)
class Event:
    id: int
    uid: uuid.UUID
    name: str
    incident_id: int | None
    actor: dict[str, Any]
    payload: dict[str, Any]
    created_at: datetime


class Subscriber:
    name: str
    events: frozenset[str] = frozenset()

    def handle(self, event: Event, delivery: "Delivery") -> None:
        raise NotImplementedError

    def gave_up(self, event: Event) -> None:
        """Called once, when the last retry has failed."""


_subscribers: dict[str, Subscriber] = {}


def subscribe(subscriber: Subscriber) -> None:
    _subscribers[subscriber.name] = subscriber


def unsubscribe_all() -> None:
    _subscribers.clear()


def emit(
    session: Session,
    name: str,
    actor: Actor,
    payload: dict[str, Any] | None = None,
    incident_id: int | None = None,
    to: str | None = None,
) -> None:
    """Record an event as part of the caller's transaction. ``to`` picks one reader."""
    event = db.OutboxEvent(
        name=name,
        actor=actor.as_dict(),
        payload=payload or {},
        incident_id=incident_id,
        created_at=now(),
    )
    session.add(event)
    session.flush()
    for subscriber in _subscribers.values():
        wanted = subscriber.name == to if to else name in subscriber.events
        if wanted:
            session.add(
                db.OutboxDelivery(
                    event_id=event.id,
                    subscriber=subscriber.name,
                    next_attempt_at=now(),
                )
            )


def _may_have_worked(error: Exception) -> bool:
    """True when a request was sent but the answer never came."""
    if isinstance(error, requests.ConnectTimeout):
        return False
    if isinstance(error, URLError):
        return isinstance(error.reason, TimeoutError)
    return isinstance(
        error,
        (
            TimeoutError,
            ConnectionResetError,
            requests.ReadTimeout,
            http.client.RemoteDisconnected,
        ),
    )


class Delivery:
    """One subscriber working through one event."""

    def __init__(self, id: int, steps: dict[str, Any], attempts: int = 0) -> None:
        self.id = id
        self.attempts = attempts  # earlier ones, that failed
        self.steps = dict(steps)
        self.errors: list[Exception] = []

    def step(self, name: str, call: Callable[[], Any], *, repeatable: bool = False):
        """
        Do something once, and return its result, now or from an earlier attempt.

        The result must fit in JSON. Mark calls that are harmless to repeat, such as
        setting a topic, as ``repeatable``.
        """
        previous = self.steps.get(name)
        if previous and previous["state"] == "done":
            return previous["result"]
        if previous and previous["state"] == "unknown":
            return None
        if previous and previous["state"] == "started":
            # The process stopped between making the call and noting the result.
            self._unknown(name)
            return None

        if not repeatable:
            self._save(name, "started")
        try:
            result = call()
        except Exception as error:
            if not repeatable and _may_have_worked(error):
                self._unknown(name)
                return None
            self.steps.pop(name, None)
            self._write()
            raise
        self._save(name, "done", result)
        return result

    def attempt(self, name: str, call: Callable[[], Any], *, repeatable: bool = False):
        """Like ``step``, but lets the steps after it run even if this one fails."""
        try:
            return self.step(name, call, repeatable=repeatable)
        except Permanent as error:
            logger.warning("skipped a step", step=name, error=str(error))
            self._save(name, "done")
        except Exception as error:
            logger.warning("a step failed and will be retried", step=name, error=error)
            self.errors.append(error)
        return None

    @contextmanager
    def part(self, name: str) -> Iterator[None]:
        """
        Keep a failure in here from stopping what comes after. For a group of steps:
        one ``attempt`` around them all would hide those that still have to be retried.
        """
        try:
            yield
        except Permanent as error:
            logger.warning("skipped a part", part=name, error=str(error))
        except Exception as error:
            logger.warning("a part failed and will be retried", part=name, error=error)
            self.errors.append(error)

    def _unknown(self, name: str) -> None:
        logger.error(
            "a call was interrupted and may or may not have worked; not repeating it",
            step=name,
            delivery=self.id,
        )
        self._save(name, "unknown")

    def _save(self, name: str, state: str, result: Any = None) -> None:
        self.steps[name] = {"state": state, "result": result}
        self._write()

    def _write(self) -> None:
        with Session(db.engine) as session:
            session.execute(
                update(db.OutboxDelivery)
                .where(col(db.OutboxDelivery.id) == self.id)
                .values(steps=dict(self.steps), claimed_at=now())
            )
            session.commit()


class Dispatcher:
    def __init__(self) -> None:
        # Tests set this, so everything has happened when execute() returns.
        self.inline = False
        self._wake = threading.Condition()
        self._notified = 0
        self._stopping = False
        self._threads: list[threading.Thread] = []
        self._draining = threading.local()

    def start(self, workers: int = 4) -> None:
        self._stopping = False
        _forget_absent()
        for number in range(workers):
            thread = threading.Thread(
                target=self._work, name=f"outbox-{number}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stopping = True
        with self._wake:
            self._wake.notify_all()
        for thread in self._threads:
            thread.join(timeout=10)
        self._threads.clear()

    def notify(self) -> None:
        if self.inline:
            self.drain()
            return
        with self._wake:
            self._notified += 1
            self._wake.notify_all()

    def _work(self) -> None:
        while not self._stopping:
            seen = self._notified
            try:
                if self.run_one():
                    continue
            except Exception as error:
                logger.exception("could not read the outbox", error=error)
            with self._wake:
                # Something may have arrived since this worker looked.
                if self._notified == seen and not self._stopping:
                    self._wake.wait(timeout=5)

    def drain(self) -> None:
        """Run everything that is due. Safe to call from inside a handler."""
        if getattr(self._draining, "active", False):
            return
        self._draining.active = True
        try:
            while self.run_one():
                pass
        finally:
            self._draining.active = False

    def run_one(self) -> bool:
        """Claim and run the next delivery. Returns False when none is due."""
        claimed = self._claim(_subscribers)
        if claimed is None:
            return False
        delivery_id, subscriber_name, event, steps, attempts = claimed
        subscriber = _subscribers[subscriber_name]
        delivery = Delivery(delivery_id, steps, attempts)
        try:
            subscriber.handle(event, delivery)
            if delivery.errors:
                raise delivery.errors[0]
        except Exception as error:
            self._failed(delivery_id, subscriber, event, attempts, error)
        else:
            self._finish(delivery_id, "done")
        return True

    @staticmethod
    def _claim(names: Iterable[str]):
        d, e = db.OutboxDelivery, db.OutboxEvent
        earlier, earlier_event = aliased(d), aliased(e)
        # Within an incident, each subscriber sees events in the order they happened. One
        # that keeps failing stops holding up the rest, except for the first, because
        # nothing can be said about an incident before it has a channel.
        blocked = exists().where(
            earlier.event_id == earlier_event.id,
            earlier.subscriber == d.subscriber,
            earlier_event.incident_id == e.incident_id,
            earlier_event.id < e.id,
            col(earlier.status).in_(["pending", "sending"]),
            or_(earlier.attempts < 2, earlier_event.name == "incident.opened"),
        )
        with Session(db.engine) as session:
            session.execute(
                update(d)
                .where(col(d.status) == "sending", d.claimed_at < now() - STALE_CLAIM)
                .values(status="pending", attempts=d.attempts + 1)
            )
            session.commit()
            while True:
                row = session.exec(
                    select(d, e)
                    .join(e, d.event_id == e.id)
                    .where(
                        d.status == "pending",
                        d.next_attempt_at <= now(),
                        col(d.subscriber).in_(list(names)),
                        or_(e.incident_id == None, ~blocked),  # noqa: E711
                    )
                    .order_by(d.id)
                    .limit(1)
                ).first()
                if row is None:
                    return None
                delivery, event = row
                found = (
                    delivery.id,
                    delivery.subscriber,
                    Event(
                        event.id,
                        event.uid,
                        event.name,
                        event.incident_id,
                        event.actor,
                        event.payload,
                        event.created_at,
                    ),
                    delivery.steps,
                    delivery.attempts,
                )
                won = session.execute(
                    update(d)
                    .where(col(d.id) == delivery.id, col(d.status) == "pending")
                    .values(status="sending", claimed_at=now())
                )
                session.commit()
                if won.rowcount == 1:
                    return found
                # Another worker took it. Look again.

    def _failed(self, id, subscriber, event, attempts, error) -> None:
        final = isinstance(error, Permanent) or attempts >= len(RETRY_AFTER)
        logger.error(
            "gave up on a delivery" if final else "a delivery failed, will retry",
            subscriber=subscriber.name,
            event_name=event.name,
            incident_id=event.incident_id,
            attempt=attempts + 1,
            error=error,
            exc_info=error,
        )
        if final:
            self._finish(id, "failed", str(error))
            try:
                subscriber.gave_up(event)
            except Exception as problem:
                logger.exception("cleaning up after a failure failed", error=problem)
            return
        with Session(db.engine) as session:
            session.execute(
                update(db.OutboxDelivery)
                .where(col(db.OutboxDelivery.id) == id)
                .values(
                    status="pending",
                    attempts=attempts + 1,
                    last_error=str(error)[:1000],
                    next_attempt_at=now() + RETRY_AFTER[attempts],
                )
            )
            session.commit()

    @staticmethod
    def _finish(id: int, status: str, error: str | None = None) -> None:
        with Session(db.engine) as session:
            session.execute(
                update(db.OutboxDelivery)
                .where(col(db.OutboxDelivery.id) == id)
                .values(status=status, last_error=error and error[:1000])
            )
            session.commit()


def _forget_absent() -> None:
    """
    Drop what is still waiting for an add-on that was turned off. Turning it back on
    much later must not page people about an incident that is long over.
    """
    d = db.OutboxDelivery
    with Session(db.engine) as session:
        session.execute(
            update(d)
            .where(
                col(d.status).in_(["pending", "sending"]),
                col(d.subscriber).not_in(list(_subscribers)),
            )
            .values(status="failed", last_error="The add-on was turned off.")
        )
        session.commit()


dispatcher = Dispatcher()


def failures(session: Session, limit: int = 5):
    """The latest deliveries that did not go through, for owners to see."""
    d, e = db.OutboxDelivery, db.OutboxEvent
    return session.exec(
        select(d, e)
        .join(e, d.event_id == e.id)
        .where(d.status == "failed")
        .order_by(col(d.id).desc())
        .limit(limit)
    ).all()


def clean_up() -> None:
    """Forget old deliveries and old request keys."""
    before = now() - KEEP_HISTORY
    unfinished = select(db.OutboxDelivery.event_id).where(
        col(db.OutboxDelivery.status).in_(["pending", "sending"])
    )
    with Session(db.engine) as session:
        session.execute(
            delete(db.OutboxEvent).where(
                col(db.OutboxEvent.created_at) < before,
                col(db.OutboxEvent.id).not_in(unfinished),
            )
        )
        session.execute(
            delete(db.CommandLog).where(col(db.CommandLog.created_at) < before)
        )
        session.commit()
