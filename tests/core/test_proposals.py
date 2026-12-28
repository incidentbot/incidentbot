"""Who sees a proposal, and what someone who approves it has seen."""

import pytest

from incidentbot.core import commands as c
from incidentbot.core import outbox, queries
from incidentbot.core.errors import Changed, Denied, Invalid, NotFound
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import ALICE, BOB, OWNER, client, person

CLIENT = client("U0ALICE")


def propose(actor=CLIENT, **fields) -> int:
    fields = {"description": "Leaked key", "components": "Auth"} | fields
    return execute(c.OpenIncident(**fields), actor).data["proposal_id"]


@pytest.mark.parametrize("kind", ["restricted", "is_security_incident"])
def test_few_people_see_a_private_proposal(workspace, session, kind):
    number = propose(**{kind: True})
    for actor in (OWNER, ALICE, CLIENT):
        assert queries.proposal(session, actor, number)
        assert queries.pending_proposals(session, actor)
    for actor in (BOB, client("U0BOB")):
        assert queries.pending_proposals(session, actor) == []
        with pytest.raises(NotFound):
            queries.proposal(session, actor, number)

    execute(c.ApproveProposal(proposal_id=number), OWNER)
    session.expire_all()
    with pytest.raises(NotFound):
        queries.proposal(session, BOB, number)
    assert queries.proposal(session, CLIENT, number)


def test_an_edit_has_to_be_seen_before_someone_else_approves(workspace, session):
    number = propose()
    edit = c.EditProposal(proposal_id=number, changes={"severity": "sev1"})
    execute(edit, ALICE)
    with pytest.raises(Changed, match="edited"):
        execute(c.ApproveProposal(proposal_id=number), OWNER)
    assert session.get(db.Proposal, number).status == "pending"
    execute(c.ApproveProposal(proposal_id=number, seen_version=2), OWNER)


def test_whoever_edited_it_has_seen_it(workspace):
    number = propose()
    execute(c.EditProposal(proposal_id=number, changes={"severity": "sev1"}), ALICE)
    execute(c.ApproveProposal(proposal_id=number), ALICE)


def test_an_edit_does_not_hide_that_the_incident_changed(open_incident):
    id = open_incident()
    number = execute(c.PostUpdate(incident_id=id, message="Fine"), CLIENT).data[
        "proposal_id"
    ]
    execute(c.SetSeverity(incident_id=id, severity="sev1"), BOB)
    execute(c.EditProposal(proposal_id=number, changes={"message": "Better"}), ALICE)
    with pytest.raises(Changed):
        execute(c.ApproveProposal(proposal_id=number, seen_version=2), OWNER)


def test_nothing_is_done_in_the_name_of_someone_who_lost_access(workspace, session):
    number = propose(is_security_incident=True)
    execute(
        c.RevokeAccess(subject_type="user", subject_id="U0ALICE", level="manager"),
        OWNER,
    )
    with pytest.raises(Denied, match="no longer has access"):
        execute(c.ApproveProposal(proposal_id=number), OWNER)
    execute(c.DiscardProposal(proposal_id=number), OWNER)


@pytest.mark.parametrize(
    "command",
    [
        lambda id: c.SetReleaseContacts(incident_id=id),
        lambda id: c.StopReminder(incident_id=id, key="nope"),
        lambda id: c.SetCertainty(
            incident_id=id, entry_id="nope", certainty="confirmed"
        ),
        lambda id: c.RemoveTimelineEntry(incident_id=id, entry_id="nope"),
    ],
)
def test_what_can_never_work_is_refused_at_once(open_incident, command):
    with pytest.raises((Invalid, NotFound)):
        execute(command(open_incident()), CLIENT)


def test_a_draft_based_on_old_facts_is_refused_but_its_repeat_is_not(open_incident):
    id = open_incident()
    draft = c.PostUpdate(incident_id=id, message="Fine")
    first = execute(draft, CLIENT, idempotency_key="k", seen_revision=1)
    execute(c.SetSeverity(incident_id=id, severity="sev1"), BOB)
    again = execute(draft, CLIENT, idempotency_key="k", seen_revision=1)
    assert again.replayed and again.data == first.data
    with pytest.raises(Changed):
        execute(draft, CLIENT, idempotency_key="other", seen_revision=1)


def test_nobody_takes_over_while_owners_cannot_be_looked_up(workspace, monkeypatch):
    lookup = workspace.person

    def flaky(user_id, *, fresh=False):
        if user_id == "U0OWNER":
            raise TimeoutError
        return lookup(user_id, fresh=fresh)

    monkeypatch.setattr(workspace, "person", flaky)
    with pytest.raises(Denied, match="already has an owner"):
        execute(c.ClaimOwnership(), person("U0WSOWNER"))


def test_someone_who_left_cannot_read_their_report(workspace, session):
    from dataclasses import replace

    execute(c.SubmitReport(description="Slow"), person("U0NOBODY"))
    gone = replace(workspace.people["U0NOBODY"], is_deactivated=True)
    workspace.people["U0NOBODY"] = gone
    with pytest.raises(Denied):
        queries.report(session, person("U0NOBODY"), 1)


@pytest.mark.parametrize("when", ["9999-12-31T23:00:00", "0001-01-01T00:00:00Z"])
def test_impossible_times_are_refused(when):
    with pytest.raises(ValueError, match="between the years"):
        c.AddTimelineEntry(incident_id=1, text="x", occurred_at=when)


def test_turning_an_add_on_off_drops_what_waited_for_it(open_incident, session):
    open_incident()
    delivery = session.get(db.OutboxDelivery, 1)
    delivery.status = "pending"
    session.add(delivery)
    session.commit()
    outbox.unsubscribe_all()
    outbox._forget_absent()
    session.refresh(delivery)
    assert delivery.status == "failed"
