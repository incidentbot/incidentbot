"""Approve, Edit and Discard: how a person decides what a client asked for."""

from incidentbot.chat import views
from incidentbot.chat.message import Message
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
    message = _message(it, _load(it, number), warning)
    if not it.message_ts or it.body.get("container", {}).get("is_ephemeral"):
        it.reply(message)
        return
    it.edit_message(message)


def _message(it: Interaction, proposal: db.Proposal, warning=None) -> Message:
    incident = _incident(it, proposal)
    with it.session() as session:
        subjects = queries.subjects(session, proposal)
    return views.proposal(proposal, incident, subjects, warning=warning)


@action("proposal.review")
def review(it: Interaction) -> None:
    """From App Home, where a proposal is only a line."""
    it.reply(_message(it, _load(it, int(it.value))))


@action("proposal.approve")
def approve(it: Interaction) -> None:
    number, version, revision = it.value.split(":")
    command = c.ApproveProposal(
        proposal_id=int(number),
        seen_version=int(version),
        seen_revision=int(revision) if revision else None,
    )
    try:
        it.run(command)
    except Changed as change:
        _show(it, int(number), change.changes)
        it.reply(
            f"{change} So nothing was done. Check what is new, then approve, edit or "
            "discard it."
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


def _choices(command: str, name: str) -> list[tuple[str, str]] | None:
    match name:
        case "workaround_status":
            return WORKAROUNDS
        case "status" if command == c.RecordWorkaround.__name__:
            return WORKAROUNDS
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


WORKAROUNDS = [
    ("available", "There is one"),
    ("none", "There is none"),
    ("unknown", "Not known yet"),
]

# Shown in the message, but not something to retype.
_FIXED = {
    "addon",
    "action",
    "params",
    "entry_id",
    "incident_id",
    "key",
    "kind",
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
        if choices := _choices(proposal.command, name):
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
