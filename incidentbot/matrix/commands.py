"""
The !incident commands.

Every one is registered here with the access it needs, and all of them go through the
core. The homeserver vouches for who sent a message.
"""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sqlmodel import Session

from incidentbot.chat import views
from incidentbot.chat.message import Message, Text, clip, esc
from incidentbot.configuration.settings import settings
from incidentbot.core import access, preferences, queries
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Changed, CoreError, Denied, Invalid, NotFound
from incidentbot.core.policy import SCOPES
from incidentbot.core.proposals import explain
from incidentbot.core.service import Result, execute
from incidentbot.logging import logger
from incidentbot.matrix.port import MatrixPort
from incidentbot.models import database as db

PREFIX = "!incident"
FAILED = "Something went wrong. Nothing more was done. The bot's logs say more."
_ID = re.compile(r"(?:[a-z]+-)?(\d+)", re.IGNORECASE)


@dataclass
class Call:
    """One command one person sent."""

    chat: MatrixPort
    room_id: str
    sender: str
    event_id: str
    rest: str  # everything after the command's name
    level: Level = Level.NONE
    # Save a draft for someone to approve, instead of doing it.
    draft: bool = False
    incident: db.IncidentRecord | None = None

    @property
    def actor(self) -> Actor:
        return Actor.person(
            self.sender, self.chat.directory.name(self.sender), "matrix"
        )

    def session(self) -> Session:
        return Session(db.engine, expire_on_commit=False)

    def run(self, command: c.Command) -> Result:
        return execute(
            command,
            self.actor,
            idempotency_key=f"matrix:{self.event_id}",
            propose=self.draft,
        )

    def reply(self, answer: str | Message) -> None:
        """
        Answer where only the right people can read it.

        That is the incident's own room, when the answer is about that incident, and
        otherwise the bot's private room with this person. Any other room may have
        more people in it later, who could read back.
        """
        message = Message(esc(answer)) if isinstance(answer, str) else answer
        if self.incident and self.incident.channel_id == self.room_id:
            self.chat.post(self.room_id, message)
        else:
            self.chat.tell(self.sender, message)

    def word(self, what: str) -> str:
        """Take the next word."""
        first, _, self.rest = self.rest.partition(" ")
        self.rest = self.rest.strip()
        if not first:
            raise Invalid(f"Say {what}.")
        return first

    def text(self, what: str) -> str:
        if not self.rest:
            raise Invalid(f"Say {what}.")
        return self.rest

    def number(self, what: str) -> int:
        found = _ID.fullmatch(self.word(what))
        if not found:
            raise Invalid(f"Say {what}, as a number.")
        return int(found[1])


@dataclass(frozen=True)
class Command:
    name: str
    usage: str
    about: str
    level: Level
    run: Callable[[Call], None] = field(repr=False)
    # About one incident. In its room, the ID can be left out.
    incident: bool = False
    # Takes free text, so in the incident's room a leading number is part of it.
    free: bool = False


COMMANDS: dict[str, Command] = {}


def command(
    name: str,
    usage: str,
    about: str,
    level: Level = Level.MANAGER,
    **options: bool,
):
    def register(run: Callable[[Call], None]):
        COMMANDS[name] = Command(name, usage, about, level, run, **options)
        return run

    return register


# ── Receiving ─────────────────────────────────────────────────────────────────


def find(body: str) -> tuple[Command | None, str, bool] | None:
    """The command in a message, what follows it, and whether it is a draft."""
    words = body.strip().split(None, 1)
    if not words or words[0] != PREFIX:
        return None
    rest = words[1].strip() if len(words) > 1 else "help"
    draft = bool(re.match(r"draft\s", rest, re.IGNORECASE))
    if draft:
        rest = rest[5:].strip()
    # Names have one word or two, such as "access add".
    for pattern in (r"(\S+\s+\S+)", r"(\S+)"):
        if match := re.match(pattern, rest):
            name = " ".join(match[1].lower().split())
            if name in COMMANDS:
                return COMMANDS[name], rest[match.end() :].strip(), draft
    return None, rest, draft


class Listener:
    def __init__(self, chat: MatrixPort) -> None:
        self._chat = chat
        # Commands call the homeserver, so they must not run on the thread that
        # reads from it.
        self._pool = ThreadPoolExecutor(4, thread_name_prefix="matrix-command")

    def hear(self, room_id: str, event: Any) -> None:
        if event.sender != self._chat.client.user_id and find(event.body):
            # Hearing the same event twice is harmless: its ID is the request's key.
            self._pool.submit(
                self.answer, room_id, event.sender, event.event_id, event.body
            )

    def answer(self, room_id: str, sender: str, event_id: str, body: str) -> None:
        wanted, rest, draft = find(body)
        call = Call(self._chat, room_id, sender, event_id, rest, draft=draft)
        try:
            _run(call, wanted)
        except Exception as error:
            text = _problem(error)
            if text is not None:
                try:
                    call.reply(text)
                except Exception as failure:
                    logger.exception("could not answer on Matrix", error=failure)


def _problem(error: Exception) -> str | None:
    if isinstance(error, Silent):
        return None
    if isinstance(error, CoreError):
        return str(error)
    if isinstance(error, ValidationError):
        return explain(error)
    logger.exception("a Matrix command failed", error=error)
    return FAILED


class Silent(Exception):
    """Not worth an answer."""


def _run(call: Call, wanted: Command | None) -> None:
    with call.session() as session:
        call.level = access.level_of(session, call.sender)
    if call.level is Level.NONE:
        # Answering would open a private room with anyone who asks.
        logger.info("ignored a command from someone without access", user=call.sender)
        raise Silent
    if wanted is None:
        raise Invalid("I don't know that command. Send !incident help for a list.")
    if call.level < wanted.level:
        raise Denied(
            "Only an owner of Incident Bot can do that."
            if wanted.level is Level.OWNER
            else "You do not have access to incidents. You can report a problem with "
            f"{PREFIX} report."
        )
    if wanted.incident:
        call.incident = _incident(call, wanted)
    wanted.run(call)


def _incident(call: Call, wanted: Command) -> db.IncidentRecord:
    with call.session() as session:
        here = queries.incident_in(session, call.room_id)
        first, _, rest = call.rest.partition(" ")
        named = _ID.fullmatch(first)
        if named and not (here and wanted.free):
            call.rest = rest.strip()
            return queries.incident(session, call.actor, int(named[1]))
        if here is None:
            raise Invalid(
                f"Say which incident: {PREFIX} {wanted.name} <id> "
                f"{wanted.usage}".strip()
            )
        return queries.incident(session, call.actor, here.id)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _change(call: Call, command: c.Command, unchanged: str | None = None) -> None:
    """Do it. The incident's room hears about it by itself."""
    result = call.run(command)
    if result.proposed:
        call.reply("Saved as a draft. Someone has to approve it.")
    elif unchanged and not result.data.get("changed", True):
        call.reply(unchanged)
    elif call.incident is None or call.incident.channel_id != call.room_id:
        call.reply("Done.")


def _pieces(text: str, names: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Split "a | b | logs: c" into what is unnamed and what is named."""
    plain, named = [], {}
    for piece in (p.strip() for p in text.split("|")):
        label, colon, value = piece.partition(":")
        key = names.get(label.strip().lower())
        if colon and key:
            named[key] = value.strip()
        elif piece:
            plain.append(piece)
    return plain, named


def _pick(value: str, known: Any, what: str) -> str:
    """Match a name the way people type it: "Scribe", "incident commander"."""
    wanted = value.lower().replace(" ", "_").replace("-", "_")
    found = [k for k in known if k.lower() == wanted] or [
        k for k in known if wanted and wanted in k.lower()
    ]
    if len(found) != 1:
        raise Invalid(f"The {what} must be one of: {', '.join(known)}.")
    return found[0]


def _lines(heading: str, lines: list[str], empty: str) -> Message:
    return Message(heading, [Text(f"*{heading}*"), Text("\n".join(lines) or empty)])


# ── For everyone ──────────────────────────────────────────────────────────────


@command("help", "", "Show this list", Level.REPORTER)
def show_help(call: Call) -> None:
    lines = [
        f"`{PREFIX} {x.name}{' ' + x.usage if x.usage else ''}` {x.about}"
        for x in COMMANDS.values()
        if x.level <= call.level
    ]
    text = "\n".join(lines).replace("<", "&lt;").replace(">", "&gt;")
    parts = [Text("*What I can do*"), Text(text)]
    if call.level >= Level.MANAGER:
        parts.append(
            Text(
                "In an incident's room, leave out its ID. Elsewhere, put it first: "
                f"`{PREFIX} resolve 12`. Start with `{PREFIX} draft` to have someone "
                "approve it first."
            )
        )
    call.reply(Message("What I can do", parts))


@command("report", "<what is wrong>", "Tell the team about a problem", Level.REPORTER)
def report(call: Call) -> None:
    made = call.run(c.SubmitReport(description=call.text("what is wrong"))).data
    call.reply(
        f"The team has your report (#{made['report_id']}). I'll message you when they "
        "have looked at it."
    )


# ── Finding and opening ───────────────────────────────────────────────────────


@command("list", "", "Show open incidents")
def show_incidents(call: Call) -> None:
    with call.session() as session:
        page = queries.incidents(session, call.actor, open=True)
    lines = [
        f"*{i.slug.upper()}* {esc(i.description)} ({i.severity.upper()}, "
        f"{i.status.title()})"
        + (f" {call.chat.channel_link(i.channel_id)}" if i.channel_id else "")
        for i in page.items
    ]
    if page.next_cursor:
        lines.append(f"Only the {len(page.items)} most recent are shown.")
    call.reply(_lines("Open incidents", lines, "There are none."))


@command(
    "open",
    "<components> | <what is happening> [| severity: sev2] [| private | security]",
    "Open an incident",
)
def open_incident(call: Call) -> None:
    fields = _opening(call.text("the components and what is happening"))
    if "description" not in fields:
        raise Invalid(f"Write it like this: {PREFIX} {_usage('open')}")
    _open(call, fields)


def _usage(name: str) -> str:
    return f"{name} {COMMANDS[name].usage}"


def _opening(text: str) -> dict[str, Any]:
    plain, fields = _pieces(text, {"severity": "severity", "impact": "impact"})
    flags = {"private": "restricted", "security": "is_security_incident"}
    fields |= {flags[p.lower()]: True for p in plain[1:] if p.lower() in flags}
    plain = plain[:1] + [p for p in plain[1:] if p.lower() not in flags]
    if "severity" in fields:
        fields["severity"] = _pick(fields["severity"], settings.severities, "severity")
    return fields | dict(zip(("components", "description"), plain, strict=False))


def _open(call: Call, fields: dict[str, Any]) -> None:
    result = call.run(c.OpenIncident(**fields))
    if result.proposed:
        call.reply("Saved as a draft. Someone has to approve it.")
    else:
        call.reply(
            f"{result.data['slug'].upper()} is open. I'll invite you to its room in a "
            "moment."
        )


@command("enter", "", "Get invited to an incident's room", incident=True)
def enter(call: Call) -> None:
    if not call.incident.channel_id:
        raise Invalid("The room is not ready yet. Try again in a moment.")
    call.chat.invite(call.incident.channel_id, [call.sender])
    link = call.chat.channel_link(call.incident.channel_id)
    call.reply(Message(f"You're invited to the {link}."))


# ── Managing an incident ──────────────────────────────────────────────────────


@command("status", "[new status]", "Show an incident, or change its status")
def status(call: Call) -> None:
    with call.session() as session:
        inside = queries.incident_in(session, call.room_id)
    if inside is None and not call.rest:
        show_incidents(call)
        return
    call.incident = _incident(call, COMMANDS["status"])
    if call.rest:
        chosen = _pick(call.rest, settings.statuses, "status")
        _set_status(call, chosen)
        return
    with call.session() as session:
        people = queries.participants(session, call.actor, call.incident.id)
        url = queries.postmortem_url(session, call.incident.id)
    call.reply(views.describe(call.incident, people, url))


def _set_status(call: Call, chosen: str) -> None:
    _change(
        call,
        c.SetStatus(incident_id=call.incident.id, status=chosen),
        f"It is already {chosen}.",
    )


@command("resolve", "", "Mark an incident as resolved", incident=True)
def resolve(call: Call) -> None:
    _set_status(call, next(n for n, s in settings.statuses.items() if s.final))


@command("severity", "<severity>", "Change the severity", incident=True)
def severity(call: Call) -> None:
    chosen = _pick(call.text("the severity"), settings.severities, "severity")
    _change(
        call,
        c.SetSeverity(incident_id=call.incident.id, severity=chosen),
        f"It is already {chosen.upper()}.",
    )


def _role(call: Call, kind: type[c.Command], unchanged: str) -> None:
    role = _pick(call.text("which role"), settings.roles, "role")
    wanted = kind(incident_id=call.incident.id, role=role, user_id=call.sender)
    _change(call, wanted, unchanged)


@command("join", "<role>", "Take a role", incident=True)
def join(call: Call) -> None:
    _role(call, c.AssignRole, "You already have that role.")


@command("leave", "<role>", "Give up a role", incident=True)
def leave(call: Call) -> None:
    _role(call, c.RemoveRole, "You do not have that role.")


@command(
    "details",
    "<description|components|impact> <text>",
    "Correct what is written about it",
    incident=True,
    free=True,
)
def details(call: Call) -> None:
    names = ("description", "components", "impact")
    name = _pick(call.word("what to change"), names, "detail")
    _change(
        call,
        c.UpdateDetails(
            incident_id=call.incident.id, **{name: call.text(f"the {name}")}
        ),
    )


@command(
    "workaround",
    "<text, or none>",
    "Record how people can carry on",
    incident=True,
    free=True,
)
def workaround(call: Call) -> None:
    text = call.text("the workaround, or none")
    known = {"none": "none", "unknown": "unknown"}.get(text.lower(), "available")
    _change(
        call,
        c.RecordWorkaround(
            incident_id=call.incident.id,
            status=known,
            text=text if known == "available" else None,
        ),
    )


@command(
    "contacts",
    "<logs|release|rollback> <who>",
    "Record who can view logs, release and roll back",
    incident=True,
    free=True,
)
def contacts(call: Call) -> None:
    kind = _pick(call.word("logs, release or rollback"), views.CONTACTS, "kind")
    who = call.text("who")
    _change(call, c.SetReleaseContacts(incident_id=call.incident.id, **{kind: who}))


@command("note", "<text>", "Add a note to the timeline", incident=True, free=True)
def note(call: Call) -> None:
    text = call.text("what to note")
    _change(call, c.AddTimelineEntry(incident_id=call.incident.id, text=text))


@command(
    "finding",
    "<confirmed|suspected|ruled_out> <text>",
    "Add a finding, and how certain it is",
    incident=True,
    free=True,
)
def finding(call: Call) -> None:
    word = call.word("how certain it is, then what you found")
    certainty = _pick(word, ("confirmed", "suspected", "ruled_out"), "certainty")
    _change(
        call,
        c.AddTimelineEntry(
            incident_id=call.incident.id,
            kind="finding",
            certainty=certainty,
            text=call.text("what you found"),
        ),
    )


@command(
    "update",
    "<message> [| confirmed: …] [| suspected: …] [| affected: …]",
    "Post an update to the digest room",
    incident=True,
    free=True,
)
def update(call: Call) -> None:
    names = {
        "confirmed": "confirmed",
        "suspected": "suspected",
        "affected": "impacted_resources",
    }
    plain, named = _pieces(call.text("the update"), names)
    message = " | ".join(plain)
    _change(call, c.PostUpdate(incident_id=call.incident.id, message=message, **named))


@command(
    "remind",
    "<minutes> [repeat] <text>",
    "Set a reminder in the room",
    incident=True,
    free=True,
)
def remind(call: Call) -> None:
    minutes = call.number("in how many minutes")
    again = bool(re.match(r"repeat\s", call.rest, re.IGNORECASE))
    if again:
        call.word("")
    result = call.run(
        c.SetReminder(
            incident_id=call.incident.id,
            minutes=minutes,
            repeat=again,
            message=call.text("what to remind you of"),
        )
    )
    if result.proposed:
        call.reply("Saved as a draft. Someone has to approve it.")
        return
    call.reply(
        f"I'll remind this incident's room {'every' if again else 'in'} {minutes} "
        f"minutes. To stop it: {PREFIX} stop {result.data['key']}"
    )


@command("snooze", "<reminder> <minutes>", "Delay a reminder", incident=True, free=True)
def snooze(call: Call) -> None:
    key, minutes = call.word("which reminder"), call.number("for how many minutes")
    call.run(c.SnoozeReminder(incident_id=call.incident.id, key=key, minutes=minutes))
    call.reply(f"I'll remind you again in {minutes} minutes.")


@command("stop", "<reminder>", "Stop a reminder", incident=True, free=True)
def stop(call: Call) -> None:
    call.run(c.StopReminder(incident_id=call.incident.id, key=call.word("which one")))
    call.reply("Stopped.")


@command("postmortem", "", "Create a postmortem", incident=True)
def create_postmortem(call: Call) -> None:
    result = call.run(c.CreatePostmortem(incident_id=call.incident.id))
    if result.proposed:
        call.reply("Saved as a draft. Someone has to approve it.")
    elif url := result.data["url"]:
        call.reply(Message(f"It already exists: {url}"))
    else:
        call.reply("I'm writing it. It will be in the incident's room shortly.")


@command(
    "postmortem sync", "", "Add new pinned messages to the postmortem", incident=True
)
def sync_postmortem(call: Call) -> None:
    _change(call, c.SyncPostmortem(incident_id=call.incident.id))


@command("export", "", "Share the room's messages as a file", incident=True)
def export(call: Call) -> None:
    _change(call, c.ExportChannel(incident_id=call.incident.id))


@command("archive", "", "Make the incident's room read-only", incident=True)
def archive(call: Call) -> None:
    _change(call, c.ArchiveChannel(incident_id=call.incident.id))


# ── Deciding ──────────────────────────────────────────────────────────────────


def _proposal(call: Call, number: int) -> db.Proposal:
    with call.session() as session:
        found = queries.proposal(session, call.actor, number)
        if found.incident_id:
            # The answer is about this incident, which decides where it may go.
            call.incident = queries.incident(session, call.actor, found.incident_id)
    return found


def _show_proposal(call: Call, number: int, warning: list[str] | None = None) -> None:
    found = _proposal(call, number)
    with call.session() as session:
        subjects = queries.subjects(session, found)
    call.reply(views.proposal(found, call.incident, subjects, warning=warning))


@command("proposals", "[id]", "Show what is waiting for approval")
def show_proposals(call: Call) -> None:
    if call.rest:
        _show_proposal(call, call.number("which one"))
        return
    with call.session() as session:
        found = queries.pending_proposals(session, call.actor)
    lines = [
        f"*{p.id}* {esc(p.proposed_by_client or p.proposed_by_name or 'Someone')} wants "
        f"to {views.proposal_summary(p)}: `{PREFIX} proposals {p.id}`"
        for p in found
    ]
    call.reply(_lines("Waiting for approval", lines, "Nothing."))


@command("approve", "<id>", "Approve a proposal")
def approve(call: Call) -> None:
    number = call.number("which one")
    # What they were shown. The message with the proposal has the command to send.
    version = call.number("the version") if call.rest else 1
    seen = call.number("the revision") if call.rest else None
    _proposal(call, number)
    try:
        call.run(
            c.ApproveProposal(
                proposal_id=number, seen_version=version, seen_revision=seen
            )
        )
    except Changed as change:
        _show_proposal(call, number, change.changes)
        return
    call.reply(f"You approved proposal {number}.")


@command("discard", "<id>", "Turn a proposal down")
def discard(call: Call) -> None:
    number = call.number("which one")
    _proposal(call, number)
    call.run(c.DiscardProposal(proposal_id=number))
    call.reply(f"You discarded proposal {number}.")


@command("edit", "<id> <field> <text>", "Change a proposal before approving it")
def edit(call: Call) -> None:
    number, name = call.number("which one"), call.word("which field").lower()
    call.run(
        c.EditProposal(proposal_id=number, changes={name: call.text("the new text")})
    )
    _show_proposal(call, number)


@command("reports", "", "Show reports nobody has answered")
def reports(call: Call) -> None:
    with call.session() as session:
        found = queries.reports(session, call.actor)
    lines = [f"*#{r.id}* {esc(clip(r.description, 300))}" for r in found]
    lines += [
        f"Answer with `{PREFIX} accept &lt;id&gt; &lt;components&gt;` or "
        f"`{PREFIX} close-report &lt;id&gt; &lt;reply&gt;`."
    ] * bool(found)
    call.reply(_lines("Reports", lines, "There are none."))


@command(
    "accept",
    "<id> <components> [| what is happening] [| severity: sev2]",
    "Open an incident from a report",
)
def accept(call: Call) -> None:
    number = call.number("which report")
    fields = _opening(call.text("which components are affected"))
    with call.session() as session:
        found = queries.report(session, call.actor, number)
    fields.setdefault("description", clip(" ".join(found.description.split()), 500))
    fields.setdefault("impact", found.impact)
    _open(call, fields | {"report_id": number, "service_id": found.service_id})


@command("close-report", "<id> <reply>", "Close a report and answer its sender")
def close_report(call: Call) -> None:
    number = call.number("which report")
    reply = call.text("what the sender should know")
    _change(call, c.CloseReport(report_id=number, reply=reply))


# ── Services ──────────────────────────────────────────────────────────────────

SERVICE_FIELDS = {
    "contacts": "contacts",
    "logs": "logs",
    "release": "release",
    "rollback": "rollback",
    "workarounds": "known_workarounds",
    "notes": "notes",
}


def _service(call: Call, name: str) -> db.ServiceProfile | None:
    with call.session() as session:
        found = queries.services(session, call.actor)
    return next((s for s in found if s.name.lower() == name.lower()), None)


@command("oncall", "", "See who is on call")
def show_on_call(call: Call) -> None:
    with call.session() as session:
        found = queries.on_call(session, call.actor)
    call.reply(views.on_call(found))


@command("service list", "[name]", "Show who to call and what helped before")
def show_services(call: Call) -> None:
    if call.rest:
        found = _service(call, call.rest)
        if found is None:
            raise NotFound("There is no such service.")
        call.reply(views.service_card(found))
        return
    with call.session() as session:
        names = [esc(s.name) for s in queries.services(session, call.actor)]
    call.reply(_lines("Services", names, "None are recorded."))


@command(
    "service save",
    "<name> | contacts: … | logs: … | release: … | rollback: … | workarounds: …",
    "Record what responders need to know about a service",
    Level.OWNER,
)
def save_service(call: Call) -> None:
    plain, named = _pieces(call.text("the service's name"), SERVICE_FIELDS)
    if len(plain) != 1:
        raise Invalid(f"Write it like this: {PREFIX} {_usage('service save')}")
    known = _service(call, plain[0])
    kept = {n: getattr(known, n) for n in SERVICE_FIELDS.values()} if known else {}
    call.run(
        c.SaveService(
            service_id=known.id if known else None, name=plain[0], **(kept | named)
        )
    )
    call.reply(f"Saved {plain[0]}.")


# ── Owner settings ────────────────────────────────────────────────────────────


@command("access list", "", "Show who has access", Level.OWNER)
def show_access(call: Call) -> None:
    with call.session() as session:
        grants = queries.grants(session, call.actor)
    lines = [
        f"{esc(user)}: owner, set by whoever runs the bot"
        for user in sorted(settings.owner_user_ids)
    ]
    lines += [f"{esc(g.subject_id)}: {g.level}" for g in grants]
    call.reply(_lines("Who has access", lines, "Nobody."))


def _subject(call: Call) -> dict[str, str]:
    subject = call.word("whose access, as @person:server or !room:server")
    if subject[0] not in "@!":
        raise Invalid("Name a person as @person:server, or a room as !room:server.")
    level = call.rest.lower() or "manager"
    kind = "user" if subject[0] == "@" else "group"
    return {"subject_type": kind, "subject_id": subject, "level": level}


@command(
    "access add",
    "<@person:server or !room:server> [manager|owner]",
    "Give a person, or everyone in a room, access",
    Level.OWNER,
)
def add_access(call: Call) -> None:
    wanted = c.GrantAccess(**_subject(call))
    if wanted.subject_type == "group":
        try:
            private = call.chat.is_private(wanted.subject_id)
        except Exception as error:
            raise Invalid("I am not in that room. Invite me to it first.") from error
        if not private:
            raise Invalid(
                "Anyone can get into that room. Choose one that is invite-only and has "
                "only people from your own server."
            )
    call.run(wanted)
    call.reply(f"{wanted.subject_id} now has access as {wanted.level}.")


@command(
    "access remove",
    "<@person:server or !room:server> [manager|owner]",
    "Take access away",
    Level.OWNER,
)
def remove_access(call: Call) -> None:
    wanted = c.RevokeAccess(**_subject(call))
    changed = call.run(wanted).data.get("changed", True)
    who = wanted.subject_id
    call.reply(
        f"{who} no longer has access as {wanted.level}."
        if changed
        else f"{who} did not have access as {wanted.level}."
    )


@command("settings", "", "Show the settings", Level.OWNER)
def show_settings(call: Call) -> None:
    words = {True: "on", False: "off", None: "not set"}
    lines = [
        f"{name}: {words[value] if value in words else esc(value)}"
        for name, value in preferences.load().model_dump().items()
        if name not in _UNUSED
    ]
    call.reply(_lines("Settings", lines, ""))


# Matrix has no guests, and setup needs no wizard here.
_UNUSED = {"guests_can_report", "setup_finished"}


@command("set", "<setting> <on|off|room ID|none>", "Change a setting", Level.OWNER)
def change_setting(call: Call) -> None:
    known = set(preferences.Preferences.model_fields) - _UNUSED
    short = {n.removesuffix("_enabled"): n for n in known}
    name = call.word("which setting").lower()
    name = short.get(name, name)
    if name not in known:
        raise Invalid(f"The settings are: {', '.join(sorted(known))}.")
    text = call.text("the new value")
    value = {"on": True, "off": False, "none": None}.get(text.lower(), text)
    if name in {"review_channel", "digest_channel"} and value is not None:
        _check_room(call, str(value), private=name == "review_channel")
    call.run(c.ChangePreferences(changes={name: value}))
    call.reply(f"{name} is now {text}.")


def _check_room(call: Call, room: str, *, private: bool) -> None:
    try:
        call.chat.client.join(room)
        fits = not private or call.chat.is_private(room)
    except Exception as error:
        raise Invalid("I am not in that room. Invite me to it first.") from error
    if not fits:
        raise Invalid(
            "Others could read along there. Choose an invite-only room with only people "
            "from your own server."
        )


# ── Tokens ────────────────────────────────────────────────────────────────────

_SHORT_SCOPES = {
    "read": "incidents:read",
    "write": "incidents:write",
    "report": "reports:write",
}


@command("token list", "", "Show your tokens")
def show_tokens(call: Call) -> None:
    with call.session() as session:
        found = queries.tokens(session, call.actor)
    lines = [
        f"{esc(t.client_name)} for {esc(t.user_name or t.user_id)}, "
        f"until {t.expires_at:%Y-%m-%d}: `{t.id}`"
        for t in found
    ]
    call.reply(_lines("Tokens", lines, "There are none."))


@command(
    "token create",
    "<name> [| read, write, report]",
    "Create a token for an AI client or script",
)
def create_token(call: Call) -> None:
    name, _, wanted = call.text("what will use it").partition("|")
    scopes = [w for w in re.split(r"[,\s]+", wanted.lower()) if w] or ["read"]
    made = call.run(
        c.CreateToken(
            client_name=name, scopes=[_SHORT_SCOPES.get(s, s) for s in scopes]
        )
    ).data
    allowed = ", ".join(SCOPES[_SHORT_SCOPES.get(s, s)].lower() for s in scopes)
    # No incident is involved, so this can only go to the private room.
    call.reply(
        f"Here is the token. It lets the client: {allowed}. Copy it now, then remove "
        f"this message, because anyone who has it can use it.\n{made['token']}"
    )


@command("token revoke", "<token ID>", "Stop a token from working")
def revoke_token(call: Call) -> None:
    call.run(c.RevokeToken(token_id=call.word("which token")))
    call.reply("It no longer works.")
