"""What was saved gets announced: once, in order, and in spite of failures."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
import requests
from sqlmodel import Session, select

from incidentbot.core import commands as c
from incidentbot.core import outbox
from incidentbot.core.clock import now
from incidentbot.core.outbox import Permanent, Subscriber
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import ALICE


class Flaky(Subscriber):
    name = "flaky"
    events = frozenset({"incident.opened", "incident.status_changed"})

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = []
        self.gave_up_on = []

    def handle(self, event, delivery):
        delivery.step("before", lambda: self.calls.append("before"))
        delivery.step("call", self.call)
        delivery.step("after", lambda: self.calls.append("after"))

    def call(self):
        self.calls.append("call")
        if self.errors:
            raise self.errors.pop(0)
        return {"answer": 42}

    def gave_up(self, event):
        self.gave_up_on.append(event.name)


def make_due():
    with Session(db.engine) as session:
        for row in session.exec(select(db.OutboxDelivery)):
            row.next_attempt_at = now() - timedelta(seconds=1)
            session.add(row)
        session.commit()
    outbox.dispatcher.drain()


def deliveries(subscriber="flaky"):
    with Session(db.engine) as session:
        return session.exec(
            select(db.OutboxDelivery)
            .where(db.OutboxDelivery.subscriber == subscriber)
            .order_by(db.OutboxDelivery.id)
        ).all()


@pytest.fixture
def flaky(workspace):
    def install(*errors):
        subscriber = Flaky(*errors)
        outbox.subscribe(subscriber)
        return subscriber

    return install


def test_a_failing_subscriber_loses_nothing(flaky, open_incident, recorder):
    flaky(*[ValueError("nope")] * 10)
    id = open_incident()
    execute(c.SetStatus(incident_id=id, status="resolved"), ALICE)
    with Session(db.engine) as session:
        assert session.get(db.IncidentRecord, id).status == "resolved"
    assert recorder.names() == ["incident.opened", "incident.status_changed"]


def test_a_retry_does_not_repeat_finished_steps(flaky, open_incident):
    subscriber = flaky(ValueError("nope"))
    open_incident()
    assert subscriber.calls == ["before", "call"]
    make_due()
    assert subscriber.calls == ["before", "call", "call", "after"]
    assert deliveries()[0].status == "done"


@pytest.mark.parametrize(
    "error", [TimeoutError(), requests.ReadTimeout(), ConnectionResetError()]
)
def test_a_call_that_may_have_worked_is_not_repeated(error, flaky, open_incident):
    subscriber = flaky(error)
    open_incident()
    make_due()
    assert subscriber.calls == ["before", "call", "after"]
    assert deliveries()[0].steps["call"]["state"] == "unknown"


def test_a_call_cut_off_by_a_crash_is_not_repeated(flaky, open_incident):
    class Crash(BaseException):
        pass

    subscriber = flaky(Crash())
    with pytest.raises(Crash):
        open_incident()
    assert deliveries()[0].status == "sending"

    with Session(db.engine) as session:
        row = session.exec(
            select(db.OutboxDelivery).where(db.OutboxDelivery.subscriber == "flaky")
        ).one()
        row.claimed_at = now() - timedelta(hours=1)
        session.add(row)
        session.commit()
    outbox.dispatcher.drain()
    assert subscriber.calls == ["before", "call", "after"]
    assert deliveries()[0].status == "done"


def test_giving_up_after_the_last_retry(flaky, open_incident):
    subscriber = flaky(*[ValueError("nope")] * 99)
    open_incident()
    for _ in range(10):
        make_due()
    assert subscriber.calls.count("call") == len(outbox.RETRY_AFTER) + 1
    assert subscriber.gave_up_on == ["incident.opened"]
    with Session(db.engine) as session:
        (delivery, event) = outbox.failures(session)[0]
        assert (delivery.last_error, event.name) == ("nope", "incident.opened")


def test_a_permanent_error_is_not_retried(flaky, open_incident):
    subscriber = flaky(Permanent("no such channel"))
    open_incident()
    make_due()
    assert subscriber.calls == ["before", "call"]
    assert deliveries()[0].status == "failed"


def test_events_of_an_incident_stay_in_order(flaky, open_incident):
    subscriber = flaky(ValueError("nope"))
    first = open_incident()
    execute(c.SetStatus(incident_id=first, status="identified"), ALICE)
    # The second event waits for the first. Another incident does not.
    assert [d.status for d in deliveries()] == ["pending", "pending"]
    open_incident()
    assert [d.status for d in deliveries()] == ["pending", "pending", "done"]
    make_due()
    assert [d.status for d in deliveries()] == ["done"] * 3
    assert subscriber.calls.count("after") == 3


@pytest.mark.postgres
@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
def test_many_workers_deliver_each_event_once(flaky, open_incident, monkeypatch):
    subscriber = flaky()
    monkeypatch.setattr(outbox.dispatcher, "notify", lambda: None)
    for _ in range(6):
        open_incident()

    def work(_):
        while outbox.dispatcher.run_one():
            pass

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(work, range(6)))
    assert subscriber.calls.count("call") == 6
    assert {d.status for d in deliveries()} == {"done"}


def test_old_history_is_cleaned_up_but_unfinished_work_is_not(flaky, open_incident):
    flaky(ValueError("nope"))
    open_incident()
    open_incident()
    with Session(db.engine) as session:
        for event in session.exec(select(db.OutboxEvent)):
            event.created_at = now() - timedelta(days=60)
            session.add(event)
        session.commit()
    outbox.clean_up()
    with Session(db.engine) as session:
        assert len(session.exec(select(db.OutboxEvent)).all()) == 1


# The SQLite tests share one connection, which two workers cannot.
@pytest.mark.postgres
@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
def test_workers_deliver_in_the_background(flaky, open_incident, monkeypatch):
    subscriber = flaky()
    monkeypatch.setattr(outbox.dispatcher, "inline", False)
    outbox.dispatcher.start(workers=2)
    try:
        open_incident()
        until = time.monotonic() + 5
        while "after" not in subscriber.calls and time.monotonic() < until:
            time.sleep(0.01)
    finally:
        outbox.dispatcher.stop()
    assert subscriber.calls == ["before", "call", "after"]


def test_an_event_that_arrives_as_a_worker_goes_to_sleep_is_not_missed(monkeypatch):
    dispatcher, tries = outbox.Dispatcher(), []

    def run_one():
        tries.append(1)
        if len(tries) == 1:
            dispatcher.notify()  # just after this worker found nothing
        else:
            dispatcher._stopping = True
        return False

    monkeypatch.setattr(dispatcher, "run_one", run_one)
    monkeypatch.setattr(
        dispatcher._wake, "wait", lambda timeout: pytest.fail("it went to sleep")
    )
    dispatcher._work()
    assert len(tries) == 2


def test_a_worker_survives_a_database_that_goes_away(monkeypatch):
    dispatcher, tries = outbox.Dispatcher(), []

    def run_one():
        tries.append(1)
        if len(tries) == 1:
            raise ConnectionError("the database is away")
        dispatcher._stopping = True
        return False

    monkeypatch.setattr(dispatcher, "run_one", run_one)
    monkeypatch.setattr(dispatcher._wake, "wait", lambda timeout: None)
    dispatcher._work()
    assert len(tries) == 2


def test_one_failing_part_does_not_stop_the_next(flaky, open_incident):
    subscriber, done = flaky(), []

    def handle(event, delivery):
        with delivery.part("first"):
            raise ValueError("try again")
        with delivery.part("second"):
            raise Permanent("never mind")
        with delivery.part("third"):
            done.append(event.name)

    subscriber.handle = handle
    open_incident()
    assert done == ["incident.opened"]
    # Only what may still work is tried again.
    (delivery,) = deliveries()
    assert delivery.status == "pending" and delivery.last_error == "try again"
