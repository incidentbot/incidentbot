"""Changes that wait for a person to approve them."""

from typing import Any

from pydantic import ValidationError
from sqlmodel import Session, col, select, update

from incidentbot.core import access, policy
from incidentbot.core import commands as c
from incidentbot.core.actor import Actor, Kind
from incidentbot.core.clock import now
from incidentbot.core.errors import Changed, Conflict, Denied, Invalid, NotFound
from incidentbot.core.outbox import emit
from incidentbot.models import database as db


def create(context, command: c.Command, reason: str | None) -> dict[str, Any]:
    from incidentbot.core.handlers import validate

    validate(context, command)
    actor, incident = context.actor, context.incident
    proposal = db.Proposal(
        command=type(command).__name__,
        payload=command.model_dump(mode="json", exclude_none=True),
        incident_id=command.target,
        revision=incident.revision if incident else None,
        reason=reason,
        status="pending",
        proposed_by=actor.user_id,
        proposed_by_name=actor.name,
        proposed_by_client=actor.client,
        proposed_by_kind=actor.kind.value,
        via=actor.via,
        created_at=now(),
    )
    context.session.add(proposal)
    context.session.flush()
    emit(
        context.session,
        "proposal.created",
        actor,
        {"proposal_id": proposal.id},
        incident_id=command.target,
    )
    return {"proposal_id": proposal.id, "summary": command.summary}


def load(session: Session, actor: Actor, proposal_id: int) -> db.Proposal:
    """Get a proposal the actor may see."""
    proposal = session.get(db.Proposal, proposal_id)
    missing = NotFound("There is no such proposal, or you do not have access to it.")
    if proposal is None:
        raise missing
    if not can_see(session, actor, proposal, access.level_of(session, actor.user_id)):
        raise missing
    return proposal


def is_private(proposal: db.Proposal) -> bool:
    """Whether it asks to open an incident that few people may know about."""
    wanted = proposal.payload
    return bool(wanted.get("restricted") or wanted.get("is_security_incident"))


def can_see(
    session: Session, actor: Actor, proposal: db.Proposal, level: access.Level
) -> bool:
    if level < access.Level.MANAGER:
        return False
    about = proposal.incident_id or (proposal.result or {}).get("incident_id")
    if about is not None:
        incident = session.get(db.IncidentRecord, about)
        return incident is not None and access.can_see(session, actor, incident, level)
    if is_private(proposal):
        return level is access.Level.OWNER or proposal.proposed_by == actor.user_id
    return True


def command_of(proposal: db.Proposal) -> c.Command:
    return c.BY_NAME[proposal.command](**proposal.payload)


def changes_since(session: Session, proposal: db.Proposal) -> list[str]:
    """What the timeline gained after the proposal was written."""
    entries = session.exec(
        select(db.IncidentEvent)
        .where(db.IncidentEvent.parent == proposal.incident_id)
        .order_by(
            col(db.IncidentEvent.created_at).desc(),
            col(db.IncidentEvent.message_ts).desc(),  # finer than some databases' clock
        )
        .limit(50)
    ).all()
    written = proposal.created_at.replace(tzinfo=None, microsecond=0)
    recent = [
        e.text or e.title or "An image" for e in entries if e.created_at >= written
    ]
    return recent[:5] or ["The incident's details changed."]


def approve(context, command: c.ApproveProposal) -> dict[str, Any]:
    from incidentbot.core.handlers import HANDLERS, Context

    session, approver = context.session, context.actor
    if approver.kind is not Kind.PERSON:
        # The policy already refuses this. It matters enough to say twice.
        raise Denied("Only a person can approve a proposal, in chat.")

    proposal = load(session, approver, command.proposal_id)
    _decide(session, proposal, approver, "approved")
    if (
        proposal.version != command.seen_version
        and proposal.edited_by != approver.user_id
    ):
        raise Changed(
            None,
            [f"{proposal.edited_by_name} edited the proposal."],
            "This was edited since you saw it.",
        )

    wanted = command_of(proposal)
    if policy.decide(session, approver, wanted) is not policy.Client.ALLOW:
        raise Denied("You cannot approve this.")

    incident = None
    if proposal.incident_id is not None:
        incident = session.get(
            db.IncidentRecord, proposal.incident_id, with_for_update=True
        )
        if incident.revision not in (proposal.revision, command.seen_revision):
            raise Changed(incident.revision, changes_since(session, proposal))

    proposer = Actor(
        Kind(proposal.proposed_by_kind),
        proposal.via,
        proposal.proposed_by,
        proposal.proposed_by_name,
        proposal.proposed_by_client,
    )
    if (
        proposer.kind is not Kind.SYSTEM
        and access.level_of(session, proposer.user_id) < access.Level.MANAGER
    ):
        raise Denied(
            f"{proposal.proposed_by_name} no longer has access to incidents, so this "
            "cannot be done in their name. Discard it."
        )
    data = HANDLERS[type(wanted)](
        Context(session, proposer, incident, approver=approver), wanted
    )
    proposal.result = data
    session.add(proposal)
    emit(
        session,
        "proposal.decided",
        approver,
        {"proposal_id": proposal.id},
        incident_id=proposal.incident_id,
    )
    return {"proposal_id": proposal.id, "result": data}


def discard(context, command: c.DiscardProposal) -> dict[str, Any]:
    proposal = load(context.session, context.actor, command.proposal_id)
    _decide(context.session, proposal, context.actor, "discarded")
    emit(
        context.session,
        "proposal.decided",
        context.actor,
        {"proposal_id": proposal.id},
        incident_id=proposal.incident_id,
    )
    return {"proposal_id": proposal.id}


def edit(context, command: c.EditProposal) -> dict[str, Any]:
    from incidentbot.core.handlers import Context, validate

    session = context.session
    proposal = load(session, context.actor, command.proposal_id)
    session.refresh(proposal, with_for_update=True)
    _must_be_pending(proposal)
    if "incident_id" in command.changes:
        raise Invalid("A proposal cannot be moved to another incident.")
    try:
        edited = c.BY_NAME[proposal.command](**(proposal.payload | command.changes))
    except ValidationError as error:
        raise Invalid(explain(error)) from error

    incident = None
    if proposal.incident_id is not None:
        incident = session.get(db.IncidentRecord, proposal.incident_id)
    validate(Context(session, context.actor, incident), edited)
    proposal.payload = edited.model_dump(mode="json", exclude_none=True)
    proposal.version += 1
    proposal.edited_by = context.actor.user_id
    proposal.edited_by_name = context.actor.name
    session.add(proposal)
    emit(
        session,
        "proposal.edited",
        context.actor,
        {"proposal_id": proposal.id},
        incident_id=proposal.incident_id,
    )
    return {"proposal_id": proposal.id}


def explain(error: ValidationError) -> str:
    """Turn a validation error into one plain sentence per problem."""
    return " ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'request'}: {e['msg']}."
        for e in error.errors(include_input=False, include_url=False)
    )


def _decide(session: Session, proposal: db.Proposal, actor: Actor, status: str) -> None:
    """Move it on from pending. Of two people deciding at once, one wins."""
    won = session.execute(
        update(db.Proposal)
        .where(col(db.Proposal.id) == proposal.id, col(db.Proposal.status) == "pending")
        .values(
            status=status,
            decided_by=actor.user_id,
            decided_by_name=actor.name,
            decided_at=now(),
        )
    )
    session.refresh(proposal)
    if won.rowcount != 1:
        _must_be_pending(proposal)


def _must_be_pending(proposal: db.Proposal) -> None:
    if proposal.status != "pending":
        raise Conflict(
            f"This was already {proposal.status} by {proposal.decided_by_name}."
        )
