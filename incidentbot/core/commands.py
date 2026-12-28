"""Everything that can be done to the shared record, as typed requests."""

from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ShortText = Annotated[Text, StringConstraints(max_length=500)]
# The most a Slack form can hold, so whoever approves it can also edit it.
LongText = Annotated[Text, StringConstraints(max_length=3000)]
Optional = Annotated[str, StringConstraints(strip_whitespace=True, max_length=3000)]
People = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]


def _plausible(moment: datetime) -> datetime:
    # Times near either end of the calendar cannot be moved between time zones.
    if not 2000 <= moment.year <= 2100:
        raise ValueError("has to be between the years 2000 and 2100")
    return moment


Moment = Annotated[datetime, AfterValidator(_plausible)]
Certainty = Literal["confirmed", "suspected", "ruled_out"]
WorkaroundStatus = Literal["unknown", "none", "available"]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Shown to the people who approve it: "wants to <summary>".
    summary: ClassVar[str] = ""

    @property
    def target(self) -> int | None:
        return getattr(self, "incident_id", None)


class IncidentCommand(Command):
    incident_id: int


# ── Incidents ─────────────────────────────────────────────────────────────────


class OpenIncident(Command):
    summary: ClassVar = "open an incident"

    description: ShortText
    components: ShortText
    impact: Optional | None = None
    severity: str | None = None
    is_security_incident: bool = False
    restricted: bool = False
    additional_comms_channel: bool = False
    service_id: int | None = None
    workaround_status: WorkaroundStatus = "unknown"
    workaround: Optional | None = None
    logs: People | None = None
    release: People | None = None
    rollback: People | None = None
    report_id: int | None = None


class SetStatus(IncidentCommand):
    summary: ClassVar = "change the status"
    status: str


class SetSeverity(IncidentCommand):
    summary: ClassVar = "change the severity"
    severity: str


class UpdateDetails(IncidentCommand):
    summary: ClassVar = "change the incident's details"
    description: ShortText | None = None
    components: ShortText | None = None
    impact: Optional | None = None  # empty text clears it
    service_id: int | None = None


class AssignRole(IncidentCommand):
    summary: ClassVar = "assign a role"
    role: str
    user_id: str


class RemoveRole(IncidentCommand):
    summary: ClassVar = "remove someone from a role"
    role: str
    user_id: str


class RecordWorkaround(IncidentCommand):
    summary: ClassVar = "record a workaround"
    status: WorkaroundStatus = "available"
    text: LongText | None = None


class SetReleaseContacts(IncidentCommand):
    summary: ClassVar = "record who can view logs, release and roll back"
    # Empty text clears one.
    logs: People | None = None
    release: People | None = None
    rollback: People | None = None


class PostUpdate(IncidentCommand):
    summary: ClassVar = "post an update"
    message: LongText
    # Kept apart so readers can tell what is known from what is likely.
    # Shorter, because Slack also limits a message as a whole.
    confirmed: Annotated[Optional, StringConstraints(max_length=2000)] | None = None
    suspected: Annotated[Optional, StringConstraints(max_length=2000)] | None = None
    impacted_resources: People | None = None


# ── Timeline ──────────────────────────────────────────────────────────────────


class AddTimelineEntry(IncidentCommand):
    summary: ClassVar = "add to the timeline"
    kind: Literal["event", "note", "finding"] = "note"
    text: Annotated[Text, StringConstraints(max_length=8000)]
    certainty: Certainty | None = None
    occurred_at: Moment | None = None


class CaptureMessage(IncidentCommand):
    """A chat message someone pinned. Only chat platforms send this."""

    summary: ClassVar = "save a pinned message"
    message_ts: str
    text: str | None = None
    author: str | None = None
    image: bytes | None = Field(default=None, repr=False, exclude=True)
    mimetype: str | None = None
    title: str | None = None


class SetCertainty(IncidentCommand):
    summary: ClassVar = "change how certain a finding is"
    entry_id: str
    certainty: Certainty


class RemoveTimelineEntry(IncidentCommand):
    summary: ClassVar = "remove a timeline entry"
    entry_id: str


# ── Postmortem, reminders, channel, add-ons ───────────────────────────────────


class CreatePostmortem(IncidentCommand):
    summary: ClassVar = "create a postmortem"


class SyncPostmortem(IncidentCommand):
    summary: ClassVar = "add pinned messages to the postmortem"


class RecordPostmortem(IncidentCommand):
    """Sent by whichever add-on wrote the document."""

    url: str
    provider: str


class SetReminder(IncidentCommand):
    summary: ClassVar = "set a reminder"
    message: ShortText
    minutes: Annotated[int, Field(ge=1, le=60 * 24 * 7)]
    repeat: bool = False


class SnoozeReminder(IncidentCommand):
    summary: ClassVar = "snooze a reminder"
    key: str
    minutes: Annotated[int, Field(ge=1, le=60 * 24 * 7)]


class StopReminder(IncidentCommand):
    summary: ClassVar = "stop a reminder"
    key: str


class ExportChannel(IncidentCommand):
    summary: ClassVar = "export the channel's messages"


class ArchiveChannel(IncidentCommand):
    summary: ClassVar = "archive the incident channel"


class RunAddonAction(IncidentCommand):
    summary: ClassVar = "use an add-on"
    addon: str
    action: str
    params: dict[str, Any] = {}


# ── Reports ───────────────────────────────────────────────────────────────────


class SubmitReport(Command):
    summary: ClassVar = "report a problem"
    description: LongText
    impact: Optional | None = None
    service_id: int | None = None


class CloseReport(Command):
    summary: ClassVar = "close a report"
    report_id: int
    reply: LongText


# ── Proposals ─────────────────────────────────────────────────────────────────


class ApproveProposal(Command):
    proposal_id: int
    # What the approver was looking at. Without these, it is the original proposal and
    # the incident as it was then.
    seen_version: int = 1
    seen_revision: int | None = None


class EditProposal(Command):
    proposal_id: int
    changes: dict[str, Any]


class DiscardProposal(Command):
    proposal_id: int


# ── Owner settings ────────────────────────────────────────────────────────────


class ClaimOwnership(Command):
    """A chat workspace owner taking charge when the bot has no owner."""


class GrantAccess(Command):
    subject_type: Literal["user", "group"]
    subject_id: str
    level: Literal["owner", "manager"]


class RevokeAccess(Command):
    subject_type: Literal["user", "group"]
    subject_id: str
    level: Literal["owner", "manager"]


class ChangePreferences(Command):
    changes: dict[str, Any]


class SaveService(Command):
    service_id: int | None = None
    name: ShortText
    contacts: Optional | None = None
    logs: Optional | None = None
    release: Optional | None = None
    rollback: Optional | None = None
    known_workarounds: Optional | None = None
    notes: Optional | None = None


class DeleteService(Command):
    service_id: int


class CreateToken(Command):
    client_name: ShortText
    kind: Literal["personal", "automation"] = "personal"
    scopes: list[str]
    days: Annotated[int, Field(ge=1, le=366)] = 90


class RevokeToken(Command):
    token_id: str


BY_NAME: dict[str, type[Command]] = {
    c.__name__: c
    for c in (
        OpenIncident,
        SetStatus,
        SetSeverity,
        UpdateDetails,
        AssignRole,
        RemoveRole,
        RecordWorkaround,
        SetReleaseContacts,
        PostUpdate,
        AddTimelineEntry,
        SetCertainty,
        RemoveTimelineEntry,
        CreatePostmortem,
        SyncPostmortem,
        SetReminder,
        SnoozeReminder,
        StopReminder,
        ExportChannel,
        ArchiveChannel,
        RunAddonAction,
        CloseReport,
    )
}
"""Commands that can wait as proposals. The rest run now or not at all."""
