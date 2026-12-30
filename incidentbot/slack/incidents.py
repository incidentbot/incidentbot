"""Slash commands, buttons and modals for incidents."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from incidentbot.chat import views
from incidentbot.chat.message import (
    Button,
    Buttons,
    Divider,
    Header,
    Message,
    Note,
    Part,
    Text,
    clip,
    esc,
)
from incidentbot.chat.port import current
from incidentbot.chat.subscriber import clock, is_private, local_time
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import extensions, queries
from incidentbot.core.access import Level
from incidentbot.core.errors import CoreError, Denied, Invalid, NotFound
from incidentbot.core.handlers import is_final, title
from incidentbot.logging import logger
from incidentbot.models import database as db
from incidentbot.slack import addons, forms, pins, reports
from incidentbot.slack.app import (
    Interaction,
    action,
    command,
    directory,
    event,
    notice,
    view,
)
from incidentbot.slack.client import client
from incidentbot.version import APP_VERSION

ROOT = settings.root_slash_command
CERTAINTIES = (
    ("suspected", "Suspected"),
    ("confirmed", "Confirmed"),
    ("ruled_out", "Ruled out"),
)

HELP = [
    ("report", "Report a problem. Anyone can."),
    ("open", "Open an incident."),
    ("list", "List open incidents."),
    ("this", "Everything you can do with this incident."),
    ("status <status>", "Change the status."),
    ("severity <severity>", "Change the severity."),
    ("role", "Take or give a role."),
    ("workaround <text>", "Record a workaround."),
    ("finding <text>", "Record what you suspect. Start with `confirmed` if you know."),
    ("note <text>", "Add a note to the timeline."),
    ("oncall", "See who is on call."),
    ("update", "Send an update to people outside the incident."),
    ("draft", "Write an update for someone else to approve."),
    ("remind <minutes> <text>", "Remind this channel."),
    ("resolve", "Mark the incident as resolved."),
    ("postmortem", "Create a postmortem."),
]


def help_message(level: Level) -> Message:
    known = HELP if level >= Level.MANAGER else HELP[:1]
    lines = "\n".join(f"`{ROOT} {name}` {what}" for name, what in known)
    parts: list[Part] = [Header(":ring_buoy: Help"), Text(lines)]
    if level >= Level.MANAGER:
        parts.append(
            Note(
                "Outside an incident's channel, name it first: "
                f"`{ROOT} {settings.options.channel_name_prefix}-12 status`."
            )
        )
    return Message("How to use Incident Bot", parts)


# ── The slash command ─────────────────────────────────────────────────────────


@command(ROOT, level=Level.REPORTER)
def root(it: Interaction) -> None:
    words = (it.body.get("text") or "").strip()
    name, _, rest = words.partition(" ")
    name, rest = name.lower(), rest.strip()

    if it.level < Level.MANAGER:
        # The only thing they can do, so do not make them pick it from a menu.
        if name == "help":
            it.reply(help_message(it.level))
        elif not rest and name in (IN_INCIDENT | ANYWHERE).keys() - {"", "report"}:
            raise Denied(
                "You do not have access to incidents. You can report a problem with "
                f"`{ROOT} report`."
            )
        else:
            reports.open_form(it, rest if name in {"", "report"} else words)
        return

    prefix = re.escape(settings.options.channel_name_prefix)
    if named := re.fullmatch(rf"{prefix}-(\d+)", name):
        with it.session() as session:
            it.incident = queries.incident(session, it.actor, int(named.group(1)))
        name, _, rest = rest.partition(" ")
        name, rest = name.lower() or "this", rest.strip()
    elif name in IN_INCIDENT or name in {"update", "draft"}:
        with it.session() as session:
            here = queries.incident_in(session, it.channel_id)
            if here:
                it.incident = queries.incident(session, it.actor, here.id)

    if name in IN_INCIDENT:
        if it.incident is None:
            raise Invalid(
                f"The `{name}` command should only be used from within an incident "
                f"channel. Elsewhere, name the incident first: "
                f"`{ROOT} {settings.options.channel_name_prefix}-12 {name}`."
            )
        IN_INCIDENT[name](it, rest)
    elif name in ANYWHERE:
        ANYWHERE[name](it, rest)
    else:
        raise Invalid(f"I don't know the command `{esc(name)}`. Try `{ROOT} help`.")


def _main_menu(it: Interaction, _: str) -> None:
    it.reply(
        Message(
            "Application main menu.",
            [
                Text("What would you like to do?"),
                Buttons(
                    [
                        Button(
                            "Declare Incident", "declare_incident_modal", style="danger"
                        ),
                        Button("List Incidents", "incident.list_incidents"),
                        Button("Send Incident Update", "incident_update_modal"),
                        Button("Report a Problem", "report.form"),
                    ]
                ),
                Note(
                    f"Tip: Run `{ROOT} this` from inside an incident channel for "
                    f"incident-specific options, or `{ROOT} help` for all commands."
                ),
            ],
        )
    )


def _this_menu(it: Interaction, _: str) -> None:
    def button(label: str, action_id: str) -> Button:
        return Button(label, action_id)

    parts: list[Part] = [
        Buttons(
            [
                button("Describe", "incident.describe_this_incident"),
                button("Set Severity", "incident.set_this_severity_modal"),
                button("Set Status", "incident.set_this_status_modal"),
                button("Responders", "incident.view_responders"),
                button("Assign Role", "incident.assign_role"),
            ]
        ),
        Buttons(
            [
                button("Record Workaround", "incident.workaround"),
                button("Add Finding", "incident.add_finding"),
                button("Release Contacts", "incident.release_contacts"),
                button("Send Update", "incident_update_modal"),
                button("Set Reminder", "incident.set_reminder"),
            ]
        ),
        Buttons(
            [
                button("Events", "incident.view_events"),
                button("Postmortem", "incident.sync_or_create_postmortem"),
                button("Get Help", "incident.get_help_for_this_incident"),
                *addons.buttons(it.incident),
            ]
        ),
        Divider(),
        Buttons([views.ARCHIVE]),
    ]
    it.reply(Message("Options for managing this incident.", parts))


# ── Opening an incident ───────────────────────────────────────────────────────


def _service_choices(it: Interaction) -> list[tuple[str, str]]:
    with it.session() as session:
        return [(str(s.id), s.name) for s in queries.services(session, it.actor)]


def _severity_choices() -> list[tuple[str, str]]:
    return [
        (name, f"{name.upper()}: {about.replace('This signifies ', '')}")
        for name, about in settings.severities.items()
    ]


def declare_view(
    it: Interaction,
    report: db.Report | None = None,
    description: str | None = None,
    components: str | None = None,
) -> dict:
    services = _service_choices(it)
    chosen = str(report.service_id) if report and report.service_id else None
    blocks = [
        forms.text(
            "description",
            "Description",
            placeholder="A brief description of the problem.",
            initial=" ".join(report.description.split()) if report else description,
            limit=200,
        ),
        forms.text(
            "components",
            "Components",
            placeholder="Components impacted by the problem. (comma-separated)",
            initial=components,
            limit=200,
        ),
        forms.text(
            "impact",
            "Impact",
            placeholder="Any known impact the problem is causing for users.",
            initial=report and report.impact,
            optional=True,
            long=True,
            limit=1000,
        ),
        forms.select(
            "severity",
            "Severity",
            _severity_choices(),
            initial=list(settings.severities)[-1],
        ),
        forms.select(
            "workaround_status",
            "Is there a workaround?",
            [
                ("unknown", "Not known yet"),
                ("available", "Yes, described below"),
                ("none", "No"),
            ],
            initial="unknown",
        ),
        forms.text("workaround", "Workaround", long=True, optional=True, limit=2000),
    ]
    if services:
        blocks.append(
            forms.select(
                "service_id",
                "Service or customer",
                services,
                initial=chosen,
                optional=True,
                hint="Fills in who can view logs, release and roll back.",
            )
        )
    else:
        blocks += contact_fields({})
    blocks.append(
        forms.checks(
            "options",
            "Options",
            [
                ("is_security_incident", "This is a security incident"),
                ("restricted", "Only show it to people in its channel"),
                ("additional_comms_channel", "Create an additional comms channel"),
            ],
        )
    )
    return forms.modal(
        "declare_incident_modal",
        "Declare Incident",
        blocks,
        submit="Start",
        meta={"report": report.id if report else None},
    )


@action("declare_incident_modal")
def show_declare(it: Interaction, _: str = "") -> None:
    it.open(declare_view(it))


@view("declare_incident_modal")
def declare(it: Interaction) -> dict:
    fields = dict(it.fields)
    for name in fields.pop("options") or []:
        fields[name] = True
    if fields.get("service_id"):
        fields["service_id"] = int(fields["service_id"])
    fields["report_id"] = it.meta.get("report")
    made = it.run(c.OpenIncident(**fields)).data
    return notice(
        "Incident opened",
        f":white_check_mark: *{made['slug'].upper()}* is open. I'm setting up its "
        "channel and will add you to it in a moment.",
    )


# ── Status and severity ───────────────────────────────────────────────────────


def _about(incident: db.IncidentRecord) -> dict:
    return forms.words(
        f"*{incident.slug.upper()}*\n{esc(incident.description)}\n"
        f"{views.icon('components')}*Components:* {esc(incident.components)}\n"
        f"{views.icon('impact')}*Impact:* {esc(incident.impact or 'None')}"
    )


def _meta(it: Interaction) -> dict:
    return {"incident": it.incident.id}


def _set_status(it: Interaction, wanted: str) -> None:
    if not wanted:
        show_status(it)
        return
    status = wanted.lower()
    changed = it.run(c.SetStatus(incident_id=it.incident.id, status=status)).data
    it.reply(
        f"The status is now *{status.title()}*."
        if changed["changed"]
        else f"The status was already *{status.title()}*."
    )


@action("incident.set_this_status_modal", incident=True)
def show_status(it: Interaction) -> None:
    choices = [(name, name.title()) for name in settings.statuses]
    it.open(
        forms.modal(
            "incident.set_this_status_modal",
            "Set status",
            [
                _about(it.incident),
                forms.select("status", "Status", choices, initial=it.incident.status),
            ],
            submit="Done",
            meta=_meta(it),
        )
    )


@view("incident.set_this_status_modal", incident=True)
def submit_status(it: Interaction) -> None:
    it.run(c.SetStatus(incident_id=it.incident.id, **it.fields))


def _set_severity(it: Interaction, wanted: str) -> None:
    if not wanted:
        show_severity(it)
        return
    severity = wanted.lower()
    changed = it.run(c.SetSeverity(incident_id=it.incident.id, severity=severity)).data
    it.reply(
        f"The severity is now *{severity.upper()}*."
        if changed["changed"]
        else f"The severity was already *{severity.upper()}*."
    )


@action("incident.set_this_severity_modal", incident=True)
def show_severity(it: Interaction) -> None:
    it.open(
        forms.modal(
            "incident.set_this_severity_modal",
            "Set severity",
            [
                _about(it.incident),
                forms.select(
                    "severity",
                    "Severity",
                    _severity_choices(),
                    initial=it.incident.severity,
                ),
            ],
            submit="Done",
            meta=_meta(it),
        )
    )


@view("incident.set_this_severity_modal", incident=True)
def submit_severity(it: Interaction) -> None:
    it.run(c.SetSeverity(incident_id=it.incident.id, **it.fields))


def _resolve(it: Interaction, _: str) -> None:
    final = next((n for n in settings.statuses if is_final(n)), None)
    if final is None:
        raise Invalid("The config has no final status, so nothing can be resolved.")
    _set_status(it, final)


@action("incident.edit_details", incident=True)
def show_details(it: Interaction) -> None:
    incident, services = it.incident, _service_choices(it)
    blocks = [
        forms.text(
            "description", "Description", initial=incident.description, limit=500
        ),
        forms.text("components", "Components", initial=incident.components, limit=500),
        forms.text(
            "impact", "Impact", initial=incident.impact, long=True, optional=True
        ),
    ]
    if services:
        blocks.append(
            forms.select(
                "service_id",
                "Service or customer",
                services,
                initial=str(incident.service_id),
                optional=True,
            )
        )
    it.open(
        forms.modal("incident.edit_details", "Edit details", blocks, meta=_meta(it))
    )


@view("incident.edit_details", incident=True)
def submit_details(it: Interaction) -> None:
    fields = dict(it.fields)
    if fields.get("service_id"):
        fields["service_id"] = int(fields["service_id"])
    if it.incident.impact and not fields.get("impact"):
        fields["impact"] = ""  # they emptied it
    it.run(c.UpdateDetails(incident_id=it.incident.id, **fields))


# ── Roles ─────────────────────────────────────────────────────────────────────


@action(re.compile(r"^incident\.join_this_incident_"), incident=True)
def join(it: Interaction) -> None:
    role = it.action["action_id"].removeprefix("incident.join_this_incident_")
    done = it.run(
        c.AssignRole(incident_id=it.incident.id, role=role, user_id=it.user_id)
    )
    if not done.data["changed"]:
        it.reply(f"You have already joined this incident as *{title(role)}*.")


@action("incident.leave_this_incident", incident=True)
def leave(it: Interaction) -> None:
    role = it.value.removeprefix("leave_this_incident_as_")
    done = it.run(
        c.RemoveRole(incident_id=it.incident.id, role=role, user_id=it.user_id)
    )
    if not done.data["changed"]:
        it.reply(f"You are not *{title(role)}* for this incident.")


@action("incident.remove_from_role", incident=True)
def remove_from_role(it: Interaction) -> None:
    user, _, role = it.value.partition(":")
    it.run(c.RemoveRole(incident_id=it.incident.id, role=role, user_id=user))


@action("incident.assign_role", incident=True)
def show_assign(it: Interaction, _: str = "") -> None:
    it.open(
        forms.modal(
            "incident.assign_role",
            "Assign a role",
            [
                forms.select("role", "Role", [(r, title(r)) for r in settings.roles]),
                forms.person("user_id", "Person", initial=it.user_id),
            ],
            submit="Assign",
            meta=_meta(it),
        )
    )


@view("incident.assign_role", incident=True)
def submit_assign(it: Interaction) -> None:
    it.run(c.AssignRole(incident_id=it.incident.id, **it.fields))


@action("incident.view_responders", incident=True)
def responders(it: Interaction) -> None:
    with it.session() as session:
        people = queries.participants(session, it.actor, it.incident.id)
    parts: list[Part] = [
        Header(f":fire: Responders for {it.incident.slug.upper()}"),
        Divider(),
        Text(
            "These people are currently responding to this incident."
            if people
            else "No responders have claimed any roles for this incident."
        ),
    ]
    for person in people:
        mine = person.user_id == it.user_id
        parts.append(
            Text(
                f"> <@{person.user_id}> is currently *{title(person.role)}*",
                Button(
                    "Leave",
                    "incident.leave_this_incident",
                    f"leave_this_incident_as_{person.role}",
                )
                if mine
                else Button(
                    "Remove",
                    "incident.remove_from_role",
                    f"{person.user_id}:{person.role}",
                ),
            )
        )
    it.reply(Message("Responders list.", parts))


# ── Workaround and who can act ────────────────────────────────────────────────


def _workaround(it: Interaction, text: str) -> None:
    if text:
        it.run(c.RecordWorkaround(incident_id=it.incident.id, text=text))
    else:
        show_workaround(it)


@action("incident.workaround", incident=True)
def show_workaround(it: Interaction) -> None:
    it.open(
        forms.modal(
            "incident.workaround",
            "Record a workaround",
            [
                forms.text(
                    "text",
                    "What can people do in the meantime?",
                    initial=it.incident.workaround,
                    long=True,
                    limit=3000,
                )
            ],
            meta=_meta(it),
        )
    )


@view("incident.workaround", incident=True)
def submit_workaround(it: Interaction) -> None:
    it.run(c.RecordWorkaround(incident_id=it.incident.id, **it.fields))


@action("incident.no_workaround", incident=True)
def no_workaround(it: Interaction) -> None:
    it.run(c.RecordWorkaround(incident_id=it.incident.id, status="none"))


def contact_fields(known: dict) -> list[dict]:
    return [
        forms.text(
            key,
            f"Who {label[0].lower()}{label[1:]}?",
            initial=known.get(key),
            optional=True,
            limit=500,
        )
        for key, label in views.CONTACTS.items()
    ]


@action("incident.release_contacts", incident=True)
def show_contacts(it: Interaction) -> None:
    it.open(
        forms.modal(
            "incident.release_contacts",
            "Who can act",
            contact_fields(it.incident.release_contacts or {}),
            meta=_meta(it),
        )
    )


@view("incident.release_contacts", incident=True)
def submit_contacts(it: Interaction) -> None:
    known = it.incident.release_contacts or {}
    # None means unchanged, so say which ones they emptied.
    fields = {k: v or ("" if known.get(k) else None) for k, v in it.fields.items()}
    if any(v is not None for v in fields.values()):
        it.run(c.SetReleaseContacts(incident_id=it.incident.id, **fields))


# ── Timeline ──────────────────────────────────────────────────────────────────


def _note(it: Interaction, text: str) -> None:
    if not text:
        raise Invalid(f"Say what to note, for example `{ROOT} note Traffic is back`.")
    it.run(c.AddTimelineEntry(incident_id=it.incident.id, text=text))


def _finding(it: Interaction, text: str) -> None:
    if not text:
        show_finding(it)
        return
    first, _, rest = text.partition(" ")
    certainty = first.lower().rstrip(":")
    if certainty in {name for name, _ in CERTAINTIES} and rest:
        text = rest
    else:
        certainty = "suspected"
    it.run(
        c.AddTimelineEntry(
            incident_id=it.incident.id, kind="finding", text=text, certainty=certainty
        )
    )


@action("incident.add_finding", incident=True)
def show_finding(it: Interaction) -> None:
    it.open(
        forms.modal(
            "incident.add_finding",
            "Add a finding",
            [
                forms.text("text", "What did you find?", long=True, limit=3000),
                forms.select(
                    "certainty", "How sure is it?", CERTAINTIES, initial="suspected"
                ),
            ],
            submit="Add",
            meta=_meta(it),
        )
    )


@view("incident.add_finding", incident=True)
def submit_finding(it: Interaction) -> None:
    it.run(c.AddTimelineEntry(incident_id=it.incident.id, kind="finding", **it.fields))


@action("incident.add_event_modal", incident=True)
def show_add_event(it: Interaction) -> None:
    now = local_time()
    it.open(
        forms.modal(
            "incident.add_event_modal",
            "Add Event",
            [
                forms.date("date", "Date", initial=f"{now:%Y-%m-%d}"),
                forms.time(
                    "time",
                    f"Time ({settings.options.timezone})",
                    initial=f"{now:%H:%M}",
                ),
                forms.text("text", "Description", long=True, limit=3000),
            ],
            submit="Add",
            meta=_meta(it),
        )
    )


@view("incident.add_event_modal", incident=True)
def submit_event(it: Interaction) -> None:
    fields = it.fields
    when = datetime.strptime(f"{fields['date']} {fields['time']}", "%Y-%m-%d %H:%M")
    it.run(
        c.AddTimelineEntry(
            incident_id=it.incident.id,
            kind="event",
            text=fields["text"],
            occurred_at=when.replace(tzinfo=ZoneInfo(settings.options.timezone)),
        )
    )


SHOWN_EVENTS = 20


@action("incident.view_events", incident=True)
def show_events(it: Interaction) -> None:
    with it.session() as session:
        entries = queries.timeline(session, it.actor, it.incident.id)
        parts: list[Part] = [
            Header(f"Events - {it.incident.slug.upper()}"),
            Buttons([Button("Add Entry", "incident.add_event_modal", style="primary")]),
            Divider(),
        ]
        if not entries:
            parts.append(Text("No events recorded for this incident."))
        for entry in entries[-SHOWN_EVENTS:]:
            sure = f" _{entry.certainty.replace('_', ' ')}_" if entry.certainty else ""
            by = f" by {esc(entry.user)}" if entry.user else ""
            approved = (
                f", approved by {esc(entry.approved_by)}" if entry.approved_by else ""
            )
            # Slack limits a message as a whole too. Change shows all of it.
            body = clip(entry.text or entry.title or "no description", 400)
            parts.append(
                Text(
                    f"*{clock(queries.happened_at(entry))}*{by}{approved} "
                    f"[{entry.kind}]{sure}\n{esc(body)}",
                    Button("Change", "incident.change_event", str(entry.id)),
                )
            )
        if len(entries) > SHOWN_EVENTS:
            parts.append(
                Note(
                    f"Showing the {SHOWN_EVENTS} most recent events. "
                    f"{len(entries) - SHOWN_EVENTS} older events are not shown."
                )
            )
    it.reply(Message("Incident events.", parts))


@action("incident.change_event", incident=True)
def show_change_event(it: Interaction) -> None:
    with it.session() as session:
        entry = next(
            (
                e
                for e in queries.timeline(session, it.actor, it.incident.id)
                if str(e.id) == it.value
            ),
            None,
        )
    if entry is None:
        raise NotFound("That entry is gone.")
    choices = [("remove", "Remove it from the timeline")]
    if entry.kind == "finding":
        choices = [
            (n, f"Mark as {label.lower()}") for n, label in CERTAINTIES
        ] + choices
    it.open(
        forms.modal(
            "incident.change_event",
            "Change an entry",
            [
                forms.words(f">{esc(clip(entry.text or entry.title or '', 500))}"),
                forms.select("change", "What should change?", choices),
            ],
            meta=_meta(it) | {"entry": str(entry.id)},
        )
    )


@view("incident.change_event", incident=True)
def submit_change_event(it: Interaction) -> None:
    target = {"incident_id": it.incident.id, "entry_id": it.meta["entry"]}
    change = it.fields["change"]
    if change == "remove":
        it.run(c.RemoveTimelineEntry(**target))
    else:
        it.run(c.SetCertainty(**target, certainty=change))


@action("incident.delete_event", incident=True)
def delete_event(it: Interaction) -> None:
    """The button on event lists sent before v3."""
    it.run(c.RemoveTimelineEntry(incident_id=it.incident.id, entry_id=it.value))
    it.reply("Event deleted.")


@event("reaction_added")
def pin(it: Interaction) -> None:
    happened = it.body["event"]
    if happened["reaction"] != settings.pin_content_reacji:
        return
    if happened["item"].get("type") != "message":
        return
    with it.session() as session:
        incident = queries.incident_in(session, it.channel_id)
        if incident is None:
            return
        queries.incident(session, it.actor, incident.id)  # raises without access
    ts = happened["item"]["ts"]
    message = pins.message_at(it.channel_id, ts)
    if message is None:
        problems = ["I can only pin messages in the channel, not replies in a thread."]
    else:
        try:
            _, problems = pins.capture(incident.id, message, it.actor, directory)
        except Exception as error:
            logger.exception("could not pin a message", error=error)
            problems = ["Something went wrong. The bot's logs say more."]
    if problems:
        text = f":wave: I was unable to pin that message. {' '.join(problems)}"
        current().tell_in_channel(it.channel_id, it.user_id, text)
        return
    if not any(r["name"] == "white_check_mark" for r in message.get("reactions") or []):
        client.reactions_add(
            channel=it.channel_id, name="white_check_mark", timestamp=ts
        )


# ── Updates to others ─────────────────────────────────────────────────────────


def _update_form(it: Interaction, draft: bool) -> None:
    here = it.incident
    with it.session() as session:
        if here is None:
            here = queries.incident_in(session, it.channel_id)
        if here and is_private(here):
            raise Invalid(
                "This incident is private, so updates are not sent to the digest "
                "channel. Tell the people who need to know yourself."
            )
        found = queries.incidents(
            session, it.actor, open=True, private=False, limit=100
        ).items
    choices = [(str(i.id), f"{i.slug.upper()}: {i.description}") for i in found]
    if not choices:
        it.reply("There are currently no open incidents to send an update about.")
        return
    it.open(
        forms.modal(
            "incident_update_modal",
            "Send an update",
            [
                forms.words(
                    "This goes to people outside the incident, in the digest channel. "
                    "Check it against the latest messages first."
                ),
                forms.select(
                    "incident_id",
                    "Incident",
                    choices,
                    initial=str(here.id) if here else None,
                ),
                forms.text("message", "What should they know?", long=True, limit=3000),
                forms.text(
                    "confirmed",
                    "What do we know for sure?",
                    long=True,
                    optional=True,
                    limit=2000,
                ),
                forms.text(
                    "suspected",
                    "What do we only suspect?",
                    long=True,
                    optional=True,
                    limit=2000,
                ),
                forms.text(
                    "impacted_resources",
                    "Impacted resources",
                    placeholder="e.g. API, Authentication, Dashboards",
                    optional=True,
                    limit=300,
                ),
                forms.checks(
                    "draft",
                    "Approval",
                    [("draft", "Save as a draft for someone to approve")],
                    initial=["draft"] if draft else [],
                ),
            ],
            submit="Send",
        )
    )


@action("incident_update_modal")
def show_update(it: Interaction, _: str = "") -> None:
    _update_form(it, draft=False)


def _draft(it: Interaction, _: str) -> None:
    _update_form(it, draft=True)


@view("incident_update_modal")
def submit_update(it: Interaction) -> dict | None:
    fields = dict(it.fields)
    draft = bool(fields.pop("draft"))
    # An older form names the incident by its channel. Ask for a fresh one.
    if not (fields.get("incident_id") or "").isdigit():
        raise Invalid("Please open this form again.")
    fields["incident_id"] = int(fields["incident_id"])
    it.run(c.PostUpdate(**fields), propose=draft)
    if not draft:
        return None
    return notice(
        "Draft saved", "It is waiting in the incident's channel for someone to approve."
    )


# ── Reminders ─────────────────────────────────────────────────────────────────


def _remind(it: Interaction, text: str) -> None:
    minutes, _, message = text.partition(" ")
    if not text:
        show_reminder(it)
    elif minutes.isdigit() and message:
        _set_reminder(it, int(minutes), message, False)
    else:
        raise Invalid(f"For example: `{ROOT} remind 15 Check the error rate`.")


def _set_reminder(it: Interaction, minutes: int, message: str, repeat: bool) -> None:
    it.run(
        c.SetReminder(
            incident_id=it.incident.id, minutes=minutes, message=message, repeat=repeat
        )
    )
    when = clock(local_time() + timedelta(minutes=minutes))
    current().post(
        it.incident.channel_id,
        Message(f"⏰ <@{it.user_id}> set a reminder for {when}: {esc(message)}"),
    )


@action("incident.set_reminder", incident=True)
def show_reminder(it: Interaction) -> None:
    it.open(
        forms.modal(
            "incident.set_reminder",
            "Set a reminder",
            [
                forms.text("message", "Remind this channel to", limit=500),
                forms.number("minutes", "In how many minutes?", low=1, high=10080),
                forms.checks("repeat", "Repeat", [("yes", "Keep reminding us")]),
            ],
            submit="Set",
            meta=_meta(it),
        )
    )


@view("incident.set_reminder", incident=True)
def submit_reminder(it: Interaction) -> None:
    fields = it.fields
    _set_reminder(it, int(fields["minutes"]), fields["message"], bool(fields["repeat"]))


def _drop_message(it: Interaction) -> None:
    if it.message_ts:
        client.chat_delete(channel=it.channel_id, ts=it.message_ts)


@action(re.compile(r"^reminder\.snooze\."), incident=True)
def snooze(it: Interaction) -> None:
    # reminder.snooze.{key}.{minutes}; keys never contain dots.
    _, _, key, minutes = it.action["action_id"].split(".")
    it.run(c.SnoozeReminder(incident_id=it.incident.id, key=key, minutes=int(minutes)))
    current().post(
        it.channel_id,
        Message(
            ":white_check_mark: Got it. I'll remind the channel again in "
            f"*{minutes} minutes*."
        ),
    )
    _drop_message(it)


@action(re.compile(r"^reminder\.dismiss\."), incident=True)
def dismiss(it: Interaction) -> None:
    _, _, key = it.action["action_id"].split(".")
    it.run(c.StopReminder(incident_id=it.incident.id, key=key))
    current().post(
        it.channel_id,
        Message(":white_check_mark: Got it. I've stopped this reminder."),
    )
    _drop_message(it)


# ── Postmortem, export and archive ────────────────────────────────────────────


def _postmortem(it: Interaction, _: str = "") -> None:
    done = it.run(c.CreatePostmortem(incident_id=it.incident.id)).data
    if done["requested"]:
        it.reply("I'm writing the postmortem and will post it in the channel.")
        return
    link = f"<{done['url']}|Open the postmortem>"
    if extensions.current().postmortem_syncer():
        it.run(c.SyncPostmortem(incident_id=it.incident.id))
        it.reply(f"{link}. I'm adding pinned messages to it now.")
    else:
        it.reply(link)


@action("incident.generate_postmortem", incident=True)
def generate_postmortem(it: Interaction) -> None:
    _postmortem(it)


@action("incident.sync_or_create_postmortem", incident=True)
def sync_or_create_postmortem(it: Interaction) -> None:
    _postmortem(it)


@action("incident.sync_postmortem", incident=True)
def sync_postmortem(it: Interaction) -> None:
    it.run(c.SyncPostmortem(incident_id=it.incident.id))
    it.reply("Pinned-content sync has started. This can take a minute.")


@action("incident.export_chat_logs", incident=True)
def export(it: Interaction) -> None:
    it.run(c.ExportChannel(incident_id=it.incident.id))


@action("incident.archive_incident_channel", incident=True)
def archive(it: Interaction) -> None:
    it.run(c.ArchiveChannel(incident_id=it.incident.id))


# ── Looking ───────────────────────────────────────────────────────────────────


def incident_list(items: list[db.IncidentRecord], heading: str) -> list[Part]:
    parts: list[Part] = [Header(heading), Divider()]
    if not items:
        parts.append(Text("No open incidents."))
    for incident in items:
        where = f" <#{incident.channel_id}>" if incident.channel_id else ""
        parts.append(
            Text(
                f"*{incident.slug.upper()}* {esc(incident.description)}\n"
                f":rotating_light: *{incident.severity.upper()}* *|* "
                f":fire_extinguisher: *{incident.status.title()}* *|* "
                f"{views.workaround_line(incident)}{where}",
                Button("Join Channel", "incident.join_channel", str(incident.id)),
            )
        )
    return parts


@action("incident.list_incidents")
def list_incidents(it: Interaction, _: str = "") -> None:
    limit = 20
    with it.session() as session:
        page = queries.incidents(session, it.actor, open=True, limit=limit)
    parts = incident_list(page.items, ":fire: Incidents")
    if page.next_cursor:
        parts.append(Note(f"Only the {limit} most recent are shown."))
    it.reply(Message("Open incidents.", parts))


def _on_call(it: Interaction) -> Message:
    with it.session() as session:
        return views.on_call(queries.on_call(session, it.actor))


def show_on_call(it: Interaction, _: str = "") -> None:
    it.reply(_on_call(it))


@action("incident.join_channel")
def join_channel(it: Interaction) -> None:
    """Channels are private, so the bot lets in the people who may see them."""
    with it.session() as session:
        incident = queries.incident(session, it.actor, int(it.value))
    if not incident.channel_id:
        raise Invalid("The channel is not ready yet. Try again in a moment.")
    current().invite(incident.channel_id, [it.user_id])
    it.reply(f"You're in <#{incident.channel_id}>.")


@action("incident.describe_this_incident", incident=True)
def describe(it: Interaction) -> None:
    with it.session() as session:
        people = queries.participants(session, it.actor, it.incident.id)
        url = queries.postmortem_url(session, it.incident.id)
    it.reply(views.describe(it.incident, people, url))


@action("incident.get_help_for_this_incident")
def show_help(it: Interaction, _: str = "") -> None:
    it.reply(help_message(it.level))


@action("dismiss_message")
def dismiss_message(it: Interaction) -> None:
    client.chat_delete(channel=it.channel_id, ts=it.value)


@event("app_mention", level=Level.REPORTER)
def mention(it: Interaction) -> None:
    words = it.body["event"]["text"].split()[1:]
    if not words:
        return
    match words[0].lower():
        case "pager" | "oncall":
            try:
                message = _on_call(it)
            except CoreError as error:
                message = Message(str(error))
            it.reply(message)  # only to them: not everyone here may know
            return
        case "ping":
            text = "pong"
        case "version":
            text = f"I am currently running version: {APP_VERSION}"
        case "help":
            text = f"Use my slash command! `{ROOT}`"
        case _:
            text = f"I only answer to my slash command. Try `{ROOT} help`."
    current().post(it.channel_id, Message(text))


IN_INCIDENT = {
    "finding": _finding,
    "note": _note,
    "postmortem": _postmortem,
    "remind": _remind,
    "resolve": _resolve,
    "role": show_assign,
    "severity": _set_severity,
    "status": _set_status,
    "this": _this_menu,
    "workaround": _workaround,
}
ANYWHERE = {
    "": _main_menu,
    "draft": _draft,
    "help": show_help,
    "list": list_incidents,
    "oncall": show_on_call,
    "open": show_declare,
    "report": reports.open_form,
    "update": show_update,
}
