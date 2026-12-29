"""The one table of who may do what."""

from dataclasses import dataclass
from enum import StrEnum

from sqlmodel import Session

from incidentbot.core import access
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor, Kind
from incidentbot.core.errors import Denied


class Client(StrEnum):
    """What happens when a client asks, given its person has the access."""

    ALLOW = "allow"
    PROPOSE = "propose"  # waits for a person to approve it
    DENY = "deny"


@dataclass(frozen=True)
class Rule:
    level: Level
    client: Client = Client.DENY
    scope: str | None = None
    system: bool = False


READ, WRITE, REPORT = "incidents:read", "incidents:write", "reports:write"
SCOPES = {
    READ: "Read incidents and their timelines",
    WRITE: "Add notes and findings, and ask for changes",
    REPORT: "Report a problem",
}

_propose = Rule(Level.MANAGER, Client.PROPOSE, WRITE)
_propose_or_system = Rule(Level.MANAGER, Client.PROPOSE, WRITE, system=True)
_note = Rule(Level.MANAGER, Client.ALLOW, WRITE, system=True)
_people = Rule(Level.MANAGER)
_owners = Rule(Level.OWNER)

RULES: dict[type[c.Command], Rule] = {
    c.OpenIncident: _propose,
    c.SetStatus: _propose,
    c.SetSeverity: _propose,
    c.UpdateDetails: _propose,
    c.AssignRole: _propose,
    c.RemoveRole: _propose,
    c.RecordWorkaround: _propose,
    c.SetReleaseContacts: _propose,
    c.PostUpdate: _propose,
    c.AddTimelineEntry: _note,
    c.CaptureMessage: Rule(Level.MANAGER, system=True),
    c.SetCertainty: _propose,
    c.RemoveTimelineEntry: _propose,
    c.CreatePostmortem: _propose_or_system,
    c.SyncPostmortem: _propose,
    c.RecordPostmortem: Rule(Level.OWNER, system=True),
    c.SetReminder: _propose,
    c.SnoozeReminder: _propose,
    c.StopReminder: _propose,
    c.ExportChannel: _propose,
    c.ArchiveChannel: _propose,
    c.RunAddonAction: _propose_or_system,
    c.SubmitReport: Rule(Level.REPORTER, Client.ALLOW, REPORT),
    c.CloseReport: _propose,
    c.ApproveProposal: _people,
    c.EditProposal: _people,
    c.DiscardProposal: _people,
    c.ClaimOwnership: Rule(Level.REPORTER),  # the handler checks the rest
    c.GrantAccess: _owners,
    c.RevokeAccess: _owners,
    c.ChangePreferences: _owners,
    c.SaveService: _owners,
    c.DeleteService: _owners,
    c.CreateToken: _people,  # an automation token needs an owner, see the handler
    c.RevokeToken: _people,  # your own, or any if you are an owner
}


def decide(session: Session, actor: Actor, command: c.Command) -> Client:
    """Return ALLOW or PROPOSE, or raise ``Denied``."""
    rule = RULES.get(type(command))
    if rule is None:
        raise Denied("That is not something Incident Bot can do.")

    if actor.kind is Kind.SYSTEM:
        if rule.system:
            return Client.ALLOW
        raise Denied("Only a person can do that.")

    if access.level_of(session, actor.user_id) < rule.level:
        raise Denied(_refusal(rule.level))

    if actor.kind is Kind.PERSON:
        return Client.ALLOW

    if rule.client is Client.DENY:
        raise Denied("Only a person can do that, in chat.")
    if rule.scope not in actor.scopes:
        raise Denied(f"This token does not have the {rule.scope} scope.")
    if _vouches(command):
        return Client.PROPOSE
    return rule.client


def _vouches(command: c.Command) -> bool:
    """A client may say what it suspects. That something is sure, a person says."""
    return isinstance(command, c.AddTimelineEntry) and (
        command.certainty not in (None, "suspected")
    )


def _refusal(level: Level) -> str:
    if level is Level.OWNER:
        return "Only an owner of Incident Bot can do that."
    if level is Level.MANAGER:
        return "You do not have access to incidents. An owner can give it to you."
    return "You cannot use Incident Bot in this workspace."
