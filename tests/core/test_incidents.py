"""The record: saved first, saved once, and complete."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from incidentbot.core import commands as c
from incidentbot.core import outbox, queries
from incidentbot.core.errors import Changed, Conflict, Denied, Invalid, NotFound
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import ALICE, BOB, OWNER, client


def get(incident_id) -> db.IncidentRecord:
    with Session(db.engine) as session:
        return session.get(db.IncidentRecord, incident_id)


def timeline(incident_id, actor=ALICE) -> list[db.IncidentEvent]:
    with Session(db.engine) as session:
        return queries.timeline(session, actor, incident_id)


def test_opening_records_who_and_what(open_incident, recorder):
    id = open_incident(impact="Orders fail", workaround_status="none")
    incident = get(id)
    assert incident.slug == f"inc-{id}"
    assert (incident.status, incident.severity) == ("investigating", "sev4")
    assert (incident.created_by, incident.created_by_name) == ("U0ALICE", "U0ALICE")
    assert incident.workaround_status == "none"
    entry = timeline(id)[0]
    assert (entry.actor_kind, entry.actor_id, entry.via) == (
        "person",
        "U0ALICE",
        "slack",
    )
    assert recorder.names() == ["incident.opened"]


def test_resolving_records_the_real_time(open_incident, session):
    id = open_incident()
    execute(c.SetStatus(incident_id=id, status="resolved"), ALICE)
    resolved_at = get(id).resolved_at
    assert abs(resolved_at - get(id).created_at) < timedelta(seconds=30)

    # A later change must not move it, as updated_at would.
    execute(c.AddTimelineEntry(incident_id=id, text="Follow-up"), ALICE)
    assert get(id).resolved_at == resolved_at
    assert queries.metrics(session, ALICE).mean_time_to_resolve < timedelta(seconds=30)

    execute(c.SetStatus(incident_id=id, status="monitoring"), ALICE)
    assert get(id).resolved_at is None


def test_the_mean_ignores_incidents_without_a_resolved_time(open_incident, session):
    id = open_incident()
    execute(c.SetStatus(incident_id=id, status="resolved"), ALICE)
    row = session.get(db.IncidentRecord, id)
    row.resolved_at = None
    session.add(row)
    session.commit()
    metrics = queries.metrics(session, ALICE)
    assert metrics.mean_time_to_resolve is None
    assert metrics.resolved_without_time == 1


def test_setting_the_same_value_changes_nothing(open_incident, recorder):
    id = open_incident()
    recorder.heard.clear()
    before = get(id).revision
    for command in (
        c.SetStatus(incident_id=id, status="investigating"),
        c.SetSeverity(incident_id=id, severity="sev4"),
    ):
        assert execute(command, ALICE).data["changed"] is False
    assert recorder.heard == []
    assert get(id).revision == before


@pytest.mark.parametrize(
    "command",
    [
        lambda id: c.SetStatus(incident_id=id, status="on fire"),
        lambda id: c.SetSeverity(incident_id=id, severity="sev99"),
        lambda id: c.AssignRole(incident_id=id, role="chef", user_id="U0BOB"),
        lambda id: c.AssignRole(incident_id=id, role="scribe", user_id="U0NOBODY"),
        lambda id: c.RecordWorkaround(incident_id=id, status="available"),
        lambda id: c.UpdateDetails(incident_id=id),
    ],
)
def test_mistakes_are_caught_when_done_and_when_proposed(command, open_incident):
    id = open_incident()
    for actor in (ALICE, client("U0ALICE")):
        with pytest.raises(Invalid):
            execute(command(id), actor)


def test_findings_start_as_suspected(open_incident):
    id = open_incident()
    done = execute(
        c.AddTimelineEntry(incident_id=id, kind="finding", text="A bad index?"),
        client("U0ALICE"),
    )
    assert done.data["certainty"] == "suspected"
    entry_id = done.data["entry_id"]
    execute(
        c.SetCertainty(incident_id=id, entry_id=entry_id, certainty="confirmed"), BOB
    )
    entry = next(e for e in timeline(id) if str(e.id) == entry_id)
    assert entry.certainty == "confirmed"
    assert (entry.actor_kind, entry.actor_client) == ("client", "Test client")


def test_a_finding_belongs_to_its_incident(open_incident):
    first, second = open_incident(), open_incident()
    entry = execute(c.AddTimelineEntry(incident_id=first, text="x"), ALICE).data[
        "entry_id"
    ]
    with pytest.raises(NotFound):
        execute(c.RemoveTimelineEntry(incident_id=second, entry_id=entry), ALICE)


def test_removing_an_entry_leaves_a_trace(open_incident):
    id = open_incident()
    entry = execute(c.AddTimelineEntry(incident_id=id, text="oops"), ALICE)
    execute(
        c.RemoveTimelineEntry(incident_id=id, entry_id=entry.data["entry_id"]), ALICE
    )
    texts = [e.text for e in timeline(id)]
    assert "oops" not in texts
    assert texts[-1].startswith("Removed a timeline entry")


def test_the_timeline_is_in_the_order_things_happened(open_incident):
    id = open_incident()
    execute(
        c.AddTimelineEntry(
            incident_id=id, text="Deploy went out", occurred_at=datetime(2020, 1, 1, 9)
        ),
        ALICE,
    )
    first = timeline(id)[0]
    assert first.text == "Deploy went out"
    assert queries.happened_at(first) == datetime(2020, 1, 1, 9, tzinfo=UTC)


def test_a_message_is_captured_once(open_incident):
    id = open_incident()
    pin = c.CaptureMessage(incident_id=id, message_ts="1700000000.1", text="Look here")
    assert execute(pin, ALICE).data["created"] is True
    assert execute(pin, BOB).data["created"] is False


def test_updates_to_private_incidents_are_not_announced(open_incident):
    id = open_incident(restricted=True)
    with pytest.raises(Invalid):
        execute(c.PostUpdate(incident_id=id, message="x"), ALICE)


def test_a_service_profile_fills_in_who_can_release(workspace, open_incident):
    service = execute(
        c.SaveService(name="Checkout", release="Alice", rollback="Bob"), OWNER
    ).data["service_id"]
    id = open_incident(service_id=service, rollback="Carol")
    assert get(id).release_contacts == {"release": "Alice", "rollback": "Carol"}
    with pytest.raises(Conflict):
        execute(c.SaveService(name="checkout"), OWNER)
    execute(c.DeleteService(service_id=service), OWNER)


# ── Repeats ───────────────────────────────────────────────────────────────────


def test_a_repeated_request_opens_one_incident(workspace, recorder):
    command = c.OpenIncident(description="Checkout is slow", components="Checkout")
    first = execute(command, ALICE, idempotency_key="k1")
    again = execute(command, ALICE, idempotency_key="k1")
    assert again.replayed and again.data == first.data
    assert recorder.names() == ["incident.opened"]

    other = c.OpenIncident(description="Something else", components="Checkout")
    with pytest.raises(Conflict):
        execute(other, ALICE, idempotency_key="k1")
    # Keys are private to whoever sends them.
    assert not execute(other, BOB, idempotency_key="k1").replayed


def test_a_refused_request_does_not_use_up_its_key(workspace, open_incident):
    id = open_incident()
    bad = c.SetSeverity(incident_id=id, severity="sev99")
    with pytest.raises(Invalid):
        execute(bad, ALICE, idempotency_key="k2")
    good = c.SetSeverity(incident_id=id, severity="sev1")
    assert execute(good, ALICE, idempotency_key="k2").data["changed"]


def test_a_repeated_proposal_is_made_once(workspace, open_incident, session):
    command = c.SetStatus(incident_id=open_incident(), status="resolved")
    for _ in range(2):
        execute(command, client("U0ALICE"), idempotency_key="k3")
    assert len(queries.pending_proposals(session, ALICE)) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
def test_simultaneous_repeats_open_one_incident(workspace, recorder, monkeypatch):
    monkeypatch.setattr(outbox.dispatcher, "notify", lambda: None)
    command = c.OpenIncident(description="Checkout is slow", components="Checkout")
    with ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(lambda _: execute(command, ALICE, idempotency_key="k"), range(8))
        )
    assert len({r.data["incident_id"] for r in results}) == 1
    assert sum(not r.replayed for r in results) == 1
    with Session(db.engine) as session:
        assert len(session.exec(select(db.IncidentRecord)).all()) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
def test_simultaneous_changes_are_all_kept(open_incident, monkeypatch):
    id = open_incident()
    monkeypatch.setattr(outbox.dispatcher, "notify", lambda: None)
    before = get(id).revision
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda n: execute(
                    c.AddTimelineEntry(incident_id=id, text=str(n)), ALICE
                ),
                range(16),
            )
        )
    assert get(id).revision == before + 16


# ── Proposals ─────────────────────────────────────────────────────────────────


@pytest.fixture
def proposal(open_incident):
    id = open_incident()
    result = execute(
        c.SetStatus(incident_id=id, status="resolved"),
        client("U0ALICE"),
        reason="Error rate is back to normal",
    )
    assert result.proposed
    return id, result.data["proposal_id"]


def test_approving_does_it_and_records_both(proposal, recorder):
    id, proposal_id = proposal
    assert get(id).status == "investigating"
    execute(c.ApproveProposal(proposal_id=proposal_id), BOB)
    assert get(id).status == "resolved"
    entry = timeline(id)[-1]
    assert (entry.actor_kind, entry.actor_client) == ("client", "Test client")
    assert entry.approved_by == "U0BOB"
    assert recorder.names()[-2:] == ["incident.status_changed", "proposal.decided"]


def test_a_client_cannot_approve_even_with_its_users_access(proposal):
    id, proposal_id = proposal
    for user in ("U0ALICE", "U0OWNER"):
        for command in (
            c.ApproveProposal(proposal_id=proposal_id),
            c.EditProposal(proposal_id=proposal_id, changes={"status": "monitoring"}),
            c.DiscardProposal(proposal_id=proposal_id),
        ):
            with pytest.raises(Denied):
                execute(command, client(user))
    assert get(id).status == "investigating"
    # The person behind the client can, in chat.
    execute(c.ApproveProposal(proposal_id=proposal_id), ALICE)


def test_a_proposal_is_decided_once(proposal):
    _, proposal_id = proposal
    execute(c.DiscardProposal(proposal_id=proposal_id), BOB)
    for command in (
        c.ApproveProposal(proposal_id=proposal_id),
        c.EditProposal(proposal_id=proposal_id, changes={}),
    ):
        with pytest.raises(Conflict, match="already discarded by U0BOB"):
            execute(command, ALICE)


def test_approving_warns_when_the_incident_has_changed(proposal):
    id, proposal_id = proposal
    execute(c.AddTimelineEntry(incident_id=id, text="Errors are back"), BOB)
    with pytest.raises(Changed) as caught:
        execute(c.ApproveProposal(proposal_id=proposal_id), BOB)
    assert "Errors are back" in caught.value.changes
    assert get(id).status == "investigating"

    seen = caught.value.revision
    execute(c.ApproveProposal(proposal_id=proposal_id, seen_revision=seen), BOB)
    assert get(id).status == "resolved"


def test_editing_then_approving(proposal, session):
    id, proposal_id = proposal
    with pytest.raises(Invalid):
        execute(
            c.EditProposal(proposal_id=proposal_id, changes={"status": "nope"}), BOB
        )
    with pytest.raises(Invalid):
        execute(
            c.EditProposal(proposal_id=proposal_id, changes={"incident_id": 9}), BOB
        )
    execute(
        c.EditProposal(proposal_id=proposal_id, changes={"status": "monitoring"}), BOB
    )
    execute(c.ApproveProposal(proposal_id=proposal_id), BOB)
    assert get(id).status == "monitoring"
    row = session.get(db.Proposal, proposal_id)
    assert (row.proposed_by, row.edited_by, row.decided_by) == (
        "U0ALICE",
        "U0BOB",
        "U0BOB",
    )


def test_a_client_can_ask_to_open_an_incident(workspace, session):
    asked = execute(
        c.OpenIncident(description="Checkout is slow", components="Checkout"),
        client("U0ALICE"),
    )
    assert asked.proposed
    assert queries.incidents(session, ALICE).items == []
    execute(c.ApproveProposal(proposal_id=asked.data["proposal_id"]), BOB)
    assert len(queries.incidents(session, ALICE).items) == 1


def test_people_can_save_drafts(open_incident):
    id = open_incident()
    draft = execute(c.PostUpdate(incident_id=id, message="Hi"), ALICE, propose=True)
    assert draft.proposed
    execute(c.ApproveProposal(proposal_id=draft.data["proposal_id"]), ALICE)
    with pytest.raises(Denied):
        execute(c.SaveService(name="x"), OWNER, propose=True)


@pytest.mark.postgres
@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
def test_two_people_approving_at_once(proposal, monkeypatch):
    id, proposal_id = proposal
    monkeypatch.setattr(outbox.dispatcher, "notify", lambda: None)

    def approve(actor):
        try:
            execute(c.ApproveProposal(proposal_id=proposal_id), actor)
            return "approved"
        except Conflict:
            return "too late"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, [ALICE, BOB])) == ["approved", "too late"]
    changes = [e for e in timeline(id) if "status was changed" in (e.text or "")]
    assert len(changes) == 1


# ── Reports ───────────────────────────────────────────────────────────────────


def test_a_report_becomes_an_incident_once(workspace, recorder, session):
    from tests.core.conftest import NOBODY

    report = execute(c.SubmitReport(description="Cannot pay"), NOBODY).data["report_id"]
    assert queries.report(session, NOBODY, report).description == "Cannot pay"
    with pytest.raises(Denied):
        queries.reports(session, NOBODY)
    opened = execute(
        c.OpenIncident(description="Payments", components="Pay", report_id=report),
        ALICE,
    )
    session.expire_all()
    row = queries.report(session, ALICE, report)
    assert (row.status, row.incident_id) == ("opened", opened.data["incident_id"])
    for command in (
        c.OpenIncident(description="Again", components="Pay", report_id=report),
        c.CloseReport(report_id=report, reply="No"),
    ):
        with pytest.raises(Conflict):
            execute(command, BOB)


def test_reports_are_limited(workspace):
    from tests.core.conftest import NOBODY

    for number in range(10):
        execute(c.SubmitReport(description=f"Problem {number}"), NOBODY)
    with pytest.raises(Conflict):
        execute(c.SubmitReport(description="One more"), NOBODY)


# ── Searching ─────────────────────────────────────────────────────────────────


def test_search_and_pages(open_incident, session):
    for name in ("apple", "beet", "corn", "dill", "elder"):
        open_incident(description=f"Problem {name}")
    hidden = open_incident(ALICE, description="Problem secret", restricted=True)
    seen, cursor = [], None
    while True:
        page = queries.incidents(session, BOB, limit=2, cursor=cursor)
        seen += [i.id for i in page.items]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(seen) == 5 and hidden not in seen
    assert seen == sorted(seen, reverse=True)
    assert len(queries.incidents(session, BOB, search="problem CORN").items) == 1
    assert queries.incidents(session, BOB, search="%").items == []
