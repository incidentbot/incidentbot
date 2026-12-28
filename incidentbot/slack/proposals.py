"""Approve, Edit and Discard: how a person decides what a client asked for."""

from incidentbot.chat import views
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.errors import Changed, Conflict, Invalid
from incidentbot.core.handlers import title
from incidentbot.models import database as db
from incidentbot.slack import forms
from incidentbot.slack.app import Interaction, action, view


def _incident(it: Interaction, proposal: db.Proposal) -> db.IncidentRecord | None:
    if proposal.incident_id is None:
        return None
    with it.session() as session:
        return queries.incident(session, it.actor, proposal.incident_id)


def _load(it: Interaction, number: int) -> db.Proposal:
    with it.session() as session:
        return queries.proposal(session, it.actor, number)


def _show(it: Interaction, number: int, warning: list[str] | None = None) -> None:
    """Redraw the message that was clicked. Copies elsewhere are redrawn by the core."""
    proposal = _load(it, number)
    if not it.message_ts or it.body.get("container", {}).get("is_ephemeral"):
        it.reply(views.proposal(proposal, _incident(it, proposal), warning=warning))
        return
    it.edit_message(views.proposal(proposal, _incident(it, proposal), warning=warning))


@action("proposal.review")
def review(it: Interaction) -> None:
    """From App Home, where a proposal is only a line."""
    proposal = _load(it, int(it.value))
    it.reply(views.proposal(proposal, _incident(it, proposal)))


@action("proposal.approve")
def approve(it: Interaction) -> None:
    number, _, seen = it.value.partition(":")
    command = c.ApproveProposal(
        proposal_id=int(number), seen_revision=int(seen) if seen else None
    )
    try:
        it.run(command)
    except Changed as change:
        _show(it, int(number), change.changes)
        it.reply(
            "The incident changed after this was written, so nothing was done. Check "
            "it against what is new, then approve, edit or discard it."
        )
        return
    except Conflict:
        _show(it, int(number))
        raise
    _show(it, int(number))


@action("proposal.discard")
def discard(it: Interaction) -> None:
    number = int(it.value)
    try:
        it.run(c.DiscardProposal(proposal_id=number))
    finally:
        _show(it, number)


def _choices(name: str) -> list[tuple[str, str]] | None:
    match name:
        case "status":
            return [(s, s.title()) for s in settings.statuses]
        case "severity":
            return [(s, s.upper()) for s in settings.severities]
        case "role":
            return [(r, title(r)) for r in settings.roles]
        case "certainty":
            return [
                ("confirmed", "Confirmed"),
                ("suspected", "Suspected"),
                ("ruled_out", "Ruled out"),
            ]
    return None


# Shown in the message, but not something to retype.
_FIXED = {
    "addon",
    "action",
    "params",
    "entry_id",
    "incident_id",
    "key",
    "report_id",
    "service_id",
}


@action("proposal.edit")
def show_edit(it: Interaction) -> None:
    proposal = _load(it, int(it.value))
    if proposal.status != "pending":
        raise Conflict(f"This was already {proposal.status}.")
    kind = c.BY_NAME[proposal.command]
    blocks = []
    for name, field in kind.model_fields.items():
        value = proposal.payload.get(name)
        if name in _FIXED:
            continue
        label = views.LABELS.get(name, name.replace("_", " ").capitalize())
        if choices := _choices(name):
            blocks.append(forms.select(name, label, choices, initial=value))
        elif name == "user_id":
            blocks.append(forms.person(name, label, initial=value))
        elif value is None or isinstance(value, str):
            blocks.append(
                forms.text(
                    name,
                    label,
                    initial=value,
                    long=True,
                    optional=not field.is_required(),
                )
            )
    if not blocks:
        raise Invalid("There is nothing to edit here. Approve or discard it.")
    summary = views.proposal_summary(proposal)
    it.open(
        forms.modal(
            "proposal.edit",
            "Edit the proposal",
            [forms.words(f"*{summary[0].upper()}{summary[1:]}*"), *blocks],
            meta={"proposal": proposal.id},
        )
    )


@view("proposal.edit")
def submit_edit(it: Interaction) -> None:
    it.run(c.EditProposal(proposal_id=it.meta["proposal"], changes=it.fields))
