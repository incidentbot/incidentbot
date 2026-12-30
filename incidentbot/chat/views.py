"""Builds every message about an incident."""

from datetime import timedelta

from incidentbot.chat.message import (
    Button,
    Buttons,
    Confirm,
    Divider,
    Fields,
    Header,
    Message,
    Note,
    Part,
    Text,
    clip,
    esc,
    split,
)
from incidentbot.chat.port import current
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import extensions
from incidentbot.core.errors import CoreError
from incidentbot.core.extensions import OnCall
from incidentbot.core.handlers import is_final, title
from incidentbot.models.database import (
    IncidentEvent,
    IncidentParticipant,
    IncidentRecord,
    Proposal,
    Report,
    ServiceProfile,
)

ARCHIVE = Button(
    "Archive Channel",
    "incident.archive_incident_channel",
    style="danger",
    confirm=Confirm(
        "Archive this channel?",
        "This will archive the incident channel. Make sure the incident is resolved "
        "and a postmortem has been created if needed.",
        "Archive",
        danger=True,
    ),
)


def icon(name: str) -> str:
    found = settings.icons.get(settings.platform, {}).get(name, "")
    return f"{found} " if found else ""


def mention(user_id: str | None, name: str | None = None) -> str:
    return current().mention(user_id) if user_id else esc(name or "Incident Bot")


def link_buttons() -> list[Button]:
    return [Button(link.title, url=link.url) for link in settings.links or []]


def tag(name: str) -> str:
    """An incident's name for people: INC-12."""
    return name.upper()


# ── Describing an incident ────────────────────────────────────────────────────


def topic(incident: IncidentRecord, participants: list[IncidentParticipant]) -> str:
    parts = [
        f"Severity: {incident.severity.upper()}",
        f"Status: {incident.status.title()}",
    ]
    # Whoever took over last, if the one before did not leave the role.
    if lead := max(
        (p for p in participants if p.is_lead), key=lambda p: p.id, default=None
    ):
        parts.append(f"{title(lead.role)}: {mention(lead.user_id, lead.user_name)}")
    return " | ".join(parts)


def _components_and_impact(incident: IncidentRecord) -> Fields:
    return Fields(
        [
            f"{icon('components')}*Components:*\n{esc(incident.components)}",
            f"{icon('impact')}*Impact:*\n{esc(incident.impact or 'None')}",
        ]
    )


def _status_and_severity(incident: IncidentRecord) -> Fields:
    done = " :white_check_mark:" if is_final(incident.status) else ""
    return Fields(
        [
            f"{icon('status')}*Status:*\n{incident.status.title()}{done}",
            f"{icon('severity')}*Severity:*\n{incident.severity.upper()}",
        ]
    )


def workaround_line(incident: IncidentRecord) -> str:
    match incident.workaround_status:
        case "available":
            return f"*Workaround:* {esc(incident.workaround)}"
        case "none":
            return "*Workaround:* There is none"
        case _:
            return "*Workaround:* Not known yet"


CONTACTS = {
    "logs": "Can view logs",
    "release": "Can release",
    "rollback": "Can roll back",
}


def contact_lines(contacts: dict | None) -> list[str]:
    contacts = contacts or {}
    return [f"*{CONTACTS[k]}:* {esc(contacts[k])}" for k in CONTACTS if contacts.get(k)]


def digest(
    incident: IncidentRecord, *, details: bool, postmortem: str | None = None
) -> Message:
    """The announcement others see. Without details, it names no cause or system."""
    suffix = f" [{incident.status.title()}] :tada:" if is_final(incident.status) else ""
    parts: list[Part] = [Header(tag(incident.slug) + suffix)]
    buttons = [Button("Join Channel", "incident.join_channel", str(incident.id))]
    if details:
        parts += [Text(esc(incident.description)), Divider()]
        if incident.channel_id:
            where = current().channel_link(incident.channel_id)
            parts.append(Text(f"{icon('channel')}*Channel:* {where}"))
        parts += [_components_and_impact(incident), _status_and_severity(incident)]
        if incident.meeting_link:
            buttons.append(Button("Join Meeting", url=incident.meeting_link))
        if postmortem:
            buttons.append(Button("View Postmortem", url=postmortem, style="primary"))
    else:
        parts += [
            _status_and_severity(incident),
            Note("Details are only shown to people with access to incidents."),
        ]
    parts += [Buttons(buttons), Divider()]
    return Message("A new incident has been declared!", parts)


def details(incident: IncidentRecord, service: ServiceProfile | None) -> Message:
    """The card at the top of the channel. Edited in place as things change."""
    lines = [workaround_line(incident), *contact_lines(incident.release_contacts)]
    if service:
        lines.insert(0, f"*Service:* {esc(service.name)}")
    buttons = [Button("Edit Details", "incident.edit_details", str(incident.id))]
    return Message(
        "Incident details have been posted to an incident channel.",
        [
            Divider(),
            Header(tag(incident.slug)),
            Text(esc(incident.description)),
            _components_and_impact(incident),
            Text("\n".join(lines)),
            Buttons(buttons + link_buttons()),
            Divider(),
        ],
    )


def describe(
    incident: IncidentRecord,
    participants: list[IncidentParticipant],
    postmortem: str | None,
) -> Message:
    parts: list[Part] = [
        Header(tag(incident.slug)),
        Text(esc(incident.description)),
        Divider(),
        _components_and_impact(incident),
        _status_and_severity(incident),
        Text(
            "\n".join(
                [workaround_line(incident), *contact_lines(incident.release_contacts)]
            )
        ),
    ]
    if participants:
        parts.append(
            Text(
                "\n".join(
                    f"👤 *{title(p.role)}:* {mention(p.user_id, p.user_name)}"
                    for p in participants
                )
            )
        )
    if postmortem:
        parts.append(Text(f"{icon('postmortem')}<{postmortem}|Postmortem>"))
    return Message(f"{tag(incident.slug)}: {esc(incident.description)}", parts)


def service_card(service: ServiceProfile) -> Message:
    named = {
        "Contacts": service.contacts,
        **{CONTACTS[k]: getattr(service, k) for k in CONTACTS},
        "Known workarounds": service.known_workarounds,
        "Notes": service.notes,
    }
    lines = [f"*{label}:* {esc(value)}" for label, value in named.items() if value]
    return Message(
        f"What we know about {esc(service.name)}",
        [
            Header(f"📇 {service.name}"),
            Text("\n".join(lines) or "Nothing has been recorded for this service yet."),
        ],
    )


def on_call(people: list[OnCall]) -> Message:
    teams: dict[str, list[str]] = {}
    for one in people:
        teams.setdefault(one.team, []).append(f"{one.level}. {esc(one.person)}")
    lines = [f"*{esc(team)}*\n" + "\n".join(who) for team, who in teams.items()]
    text = "\n\n".join(lines) or "Nobody is on call."
    return Message(
        "Who is on call",
        [Header("📟 Who is on call right now?"), *(Text(t) for t in split(text))],
    )


# ── Opening messages ──────────────────────────────────────────────────────────


def _role_buttons() -> list[Button]:
    return [
        Button(
            f"👤 Join as {title(role)}",
            f"incident.join_this_incident_{role}",
            f"join_this_incident_{role}",
        )
        for role in settings.roles
    ]


def welcome(incident: IncidentRecord) -> Message:
    return Message(
        "Welcome to this incident channel.",
        [
            Text(
                "A new incident is active. *Claim a role* to coordinate the response."
            ),
            Buttons(_role_buttons()),
            Buttons(
                [Button("🛟 Get Help", "incident.get_help_for_this_incident")]
                + [Button(f"🔗 {x.title}", url=x.url) for x in settings.links or []]
            ),
        ],
    )


def first_questions(incident: IncidentRecord) -> Message | None:
    """Ask early for what matters most: a workaround, and who can act."""
    parts: list[Part] = []
    if incident.workaround_status == "unknown":
        parts += [
            Text("*Is there a workaround?* People may be able to carry on right now."),
            Buttons(
                [
                    Button(
                        "Record a workaround", "incident.workaround", style="primary"
                    ),
                    Button("There is none", "incident.no_workaround"),
                ]
            ),
        ]
    known = incident.release_contacts or {}
    if not all(known.get(key) for key in CONTACTS):
        parts += [
            Text(
                "*Who can view logs, release and roll back?* Find out before you need them."
            ),
            Buttons([Button("Name them", "incident.release_contacts")]),
        ]
    return Message("Two questions to settle first.", parts) if parts else None


def roles_panel(
    incident: IncidentRecord, participants: list[IncidentParticipant]
) -> Message:
    parts: list[Part] = [Header(f"👥  Roles — {tag(incident.slug)}"), Divider()]
    for role in settings.roles:
        holders = [p for p in participants if p.role == role]
        names = "  ".join(mention(p.user_id, p.user_name) for p in holders)
        join = Button(
            "Join", f"incident.join_this_incident_{role}", f"join_this_incident_{role}"
        )
        parts.append(Text(f"*{title(role)}*\n{names or '_Open_'}", join))
        if holders:
            leave = Button(
                f"Leave {title(role)}",
                "incident.leave_this_incident",
                f"leave_this_incident_as_{role}",
            )
            parts.append(Buttons([leave]))
    parts += [
        Divider(),
        Note(
            "Click *Join* to claim a role. *Leave* only applies to roles you "
            "currently hold."
        ),
    ]
    return Message("Role assignments for this incident.", parts)


# ── Changes ───────────────────────────────────────────────────────────────────


def by_line(actor: dict, approved_by: str | None = None) -> str:
    """Who did it, spelled out when a client was involved."""
    if actor["kind"] == "system":
        return esc(actor.get("name") or "Incident Bot")
    who = mention(actor["user_id"], actor.get("name"))
    if actor["kind"] == "client":
        who = f"{esc(actor['client'])} for {who}"
    if approved_by:
        who += f", approved by {mention(approved_by)}"
    return who


def status_changed(status: str) -> Message:
    return Message(
        f"The incident status has been changed to {status}.",
        [
            Header(f"{icon('status')}Status Update"),
            Text(f"The incident status has changed to *{status.title()}*."),
        ],
    )


def severity_changed(severity: str) -> Message:
    meaning = settings.severities.get(severity, "")
    return Message(
        f"The incident severity has been changed to {severity}.",
        [
            Header(f"{icon('severity')}Severity Update"),
            Text(
                f"The incident severity has changed to *{severity.upper()}*. {meaning}"
            ),
        ],
    )


def role_changed(user_id: str, role: str, joined: bool) -> Message:
    verb = "joined" if joined else "left"
    text = f"{mention(user_id)} has {verb} this incident as *{title(role)}*."
    return Message(text, [Header(f"{icon('role')}Role Update"), Text(text)])


def workaround_recorded(incident: IncidentRecord, by: str) -> Message:
    text = f"🩹 {workaround_line(incident)}"
    return Message(text, [Text(text), Note(f"Recorded by {by}")])


def timeline_added(entry: IncidentEvent, when: str) -> Message:
    label = f" ({entry.certainty.replace('_', ' ')})" if entry.certainty else ""
    kind = {"finding": "Finding", "note": "Note"}.get(entry.kind, "Timeline")
    text = f"> *{when}* {kind}{label}: {esc(entry.text)}\n_Added by {esc(entry.user)}_"
    return Message(f"{kind} added: {esc(entry.text)}", [Text(text)])


def _long(text: str) -> list[Part]:
    return [Text(piece) for piece in split(text)]


def update(incident: IncidentRecord, payload: dict, by: str, when: str) -> Message:
    """An update for people outside the incident. Facts and guesses stay apart."""
    where = (
        current().channel_link(incident.channel_id)
        if incident.channel_id
        else tag(incident.slug)
    )
    fields = [f"*Incident:*\n {icon('channel')}{where}", f"*Posted At:*\n {when}"]
    if payload.get("impacted_resources"):
        fields.append(f"*Impacted Resources:*\n {esc(payload['impacted_resources'])}")
    fields.append(f"*Sent By:*\n {by}")
    parts: list[Part] = [
        Header(f"{icon('update')}Incident Update"),
        Fields(fields),
        *_long(f"*Current Status*\n {esc(payload['message'])}"),
    ]
    if payload.get("confirmed"):
        parts += _long(f"*What we know*\n {esc(payload['confirmed'])}")
    if payload.get("suspected"):
        parts += _long(
            f"*What we suspect, not confirmed*\n {esc(payload['suspected'])}"
        )
    parts.append(
        Note(
            "This update was provided by the incident management team in response to "
            "an ongoing incident."
        )
    )
    text = f"Incident update for {where}: {esc(payload['message'])}"
    return Message(text, parts)


def resolved(
    incident: IncidentRecord, postmortem: str | None, can_sync: bool
) -> Message:
    if postmortem:
        first = [Button("View Postmortem", url=postmortem, style="primary")]
        if can_sync:
            first.append(Button("Sync Pinned Content", "incident.sync_postmortem"))
    else:
        first = [
            Button(
                "Generate Postmortem", "incident.generate_postmortem", style="primary"
            )
        ]
    return Message(
        "The incident has been resolved.",
        [
            Header(":white_check_mark: Incident Resolved"),
            Text(
                f":tada: This incident has been marked as *{incident.status.title()}*."
            ),
            Text("Use *Generate Postmortem* to create a postmortem document."),
            Buttons(first),
            Buttons(
                [
                    Button(
                        "Export Chat Logs", "incident.export_chat_logs", style="primary"
                    ),
                    ARCHIVE,
                    *link_buttons(),
                ]
            ),
        ],
    )


def postmortem_created(url: str) -> Message:
    return Message(
        url,
        [
            Header(f"{icon('postmortem')}Incident Postmortem"),
            Text(
                "A starter postmortem has been composed based on data gathered during "
                "this incident."
            ),
            Buttons([Button("View Postmortem", url=url, style="primary")]),
        ],
    )


# ── Reminders ─────────────────────────────────────────────────────────────────


def _wait(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{minutes}m"
    return f"{hours}h{rest:02d}m" if rest else f"{hours}h"


def reminder(key: str, message: str, definition=None) -> Message:
    """``definition`` is the reminder's config, or None for one a person set."""
    buttons: list[Button] = []
    if definition is None:
        buttons = [
            Button("Snooze 30m", f"reminder.snooze.{key}.30", "30"),
            Button("Stop", f"reminder.dismiss.{key}", "dismiss"),
        ]
        message = f"⏰ {esc(message)}"
    else:
        for action in definition.actions:
            match action.type:
                case "send_update":
                    label = action.label or "Send Update"
                    buttons.append(
                        Button(label, "incident_update_modal", style="primary")
                    )
                case "snooze":
                    buttons += [
                        Button(
                            f"Snooze {_wait(m)}", f"reminder.snooze.{key}.{m}", str(m)
                        )
                        for m in action.intervals or []
                    ]
                case "dismiss":
                    label = action.label or "Dismiss"
                    buttons.append(Button(label, f"reminder.dismiss.{key}", "dismiss"))
        if definition.include_role_buttons:
            buttons += _role_buttons()
    return Message(message, [Text(message), *([Buttons(buttons)] if buttons else [])])


def aging(incidents: list[IncidentRecord], days: int, ages: list[timedelta]) -> Message:
    parts: list[Part] = [
        Text(
            f":wave: Hi there! The following incidents have been open for {days} days. "
            "Let's double check them and make sure their statuses are up to date. "
            ":hourglass_flowing_sand:"
        ),
        Divider(),
    ]
    for incident, age in zip(incidents, ages, strict=True):
        parts.append(
            Text(
                f"*{tag(incident.slug)}* | {incident.severity.upper()} | "
                f"{incident.status.title()} | open for {age.days} days"
            )
        )
    return Message(f"{len(incidents)} incidents have been open for a while.", parts)


# ── Reports and proposals ─────────────────────────────────────────────────────


def report(item: Report, service: str | None, slug: str | None = None) -> Message:
    who = mention(item.reporter_id, item.reporter_name)
    if item.reporter_client:
        who = f"{esc(item.reporter_client)} for {who}"
    parts: list[Part] = [
        Header(f"📣 Report #{item.id}"),
        *_long(esc(item.description)),
    ]
    extra = []
    if item.impact:
        extra.append(f"*Impact:*\n{esc(item.impact)}")
    if service:
        extra.append(f"*Service:*\n{esc(service)}")
    if extra:
        parts.append(Fields(extra))
    parts.append(Note(f"Reported by {who}"))
    match item.status:
        case "new":
            parts.append(
                Buttons(
                    [
                        Button(
                            "Open Incident",
                            "report.open_incident",
                            str(item.id),
                            style="danger",
                        ),
                        Button("Close with a Reply", "report.close", str(item.id)),
                    ]
                )
            )
        case "opened":
            parts.append(
                Text(
                    f":white_check_mark: {mention(item.decided_by)} opened "
                    f"*{tag(slug or 'an incident')}* from this."
                )
            )
        case "closed":
            parts.append(
                Text(f"Closed by {mention(item.decided_by)}: {esc(item.reply)}")
            )
    return Message(f"New report from {who}", parts)


LABELS = {
    "entry_id": "Entry",
    "key": "Reminder",
    "report_id": "Report",
    "service_id": "Service",
    "impacted_resources": "Impacted resources",
    "is_security_incident": "Security incident",
    "user_id": "Person",
    "occurred_at": "Happened at",
    **CONTACTS,
}
_HIDDEN = {"incident_id", "additional_comms_channel"}


def proposal_summary(item: Proposal) -> str:
    """Finishes "wants to …"."""
    if item.command == c.RunAddonAction.__name__:
        try:
            _, summary = extensions.current().check_action(
                item.payload["addon"],
                item.payload["action"],
                item.payload.get("params") or {},
                None,
            )
            return summary
        except CoreError:
            return f"use the add-on {item.payload['addon']}"
    return c.BY_NAME[item.command].summary


def proposal_lines(item: Proposal, subjects: dict[str, str]) -> list[str]:
    lines = []
    payload = dict(item.payload)
    if item.command == c.RunAddonAction.__name__:
        payload = payload.get("params") or {}
    for key, value in payload.items():
        if key in _HIDDEN or value in (None, False, []):
            continue
        if value == "":
            value = "nothing"  # it will be cleared
        value = subjects.get(key, value)
        if isinstance(value, list):
            value = ", ".join(map(str, value))
        shown = mention(value) if key == "user_id" else esc(value)
        label = LABELS.get(key, key.replace("_", " ").capitalize())
        lines.append(f"*{label}:* {shown}")
    return lines


def proposal(
    item: Proposal,
    incident: IncidentRecord | None,
    subjects: dict[str, str],
    *,
    warning: list[str] | None = None,
) -> Message:
    """``subjects`` comes from ``queries.subjects``. Nothing may be left out here."""
    summary = proposal_summary(item)
    who = mention(item.proposed_by, item.proposed_by_name)
    if item.proposed_by_client:
        who = f"{esc(item.proposed_by_client)} for {who}"
    about = f" on *{tag(incident.slug)}*" if incident else ""
    parts: list[Part] = [Text(f"📝 {who} wants to {summary}{about}")]
    if lines := proposal_lines(item, subjects):
        parts += _long("\n".join(lines))
    if item.reason:
        parts.append(Text(f"*Why:* {esc(clip(item.reason, 1000))}"))
    if warning:
        changed = "\n".join(f"• {esc(clip(line, 200))}" for line in warning)
        parts.append(Text(f":warning: *This changed since it was written:*\n{changed}"))
    if item.status == "pending":
        seen = incident.revision if warning and incident else ""
        approve = f"{item.id}:{item.version}:{seen}"
        parts.append(
            Buttons(
                [
                    Button(
                        "Approve anyway" if warning else "Approve",
                        "proposal.approve",
                        approve,
                        style="primary",
                    ),
                    Button("Edit", "proposal.edit", str(item.id)),
                    Button("Discard", "proposal.discard", str(item.id)),
                ]
            )
        )
    else:
        verb = "Approved" if item.status == "approved" else "Discarded"
        parts.append(Note(f"{verb} by {mention(item.decided_by)}"))
    if item.edited_by:
        parts.append(Note(f"Edited by {mention(item.edited_by)}"))
    return Message(f"{who} wants to {summary}{about}", parts)
