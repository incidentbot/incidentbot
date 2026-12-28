"""App Home: reporting for everyone, incidents for managers, settings for owners."""

from slack_sdk.errors import SlackApiError

from incidentbot import checks
from incidentbot.addons import registry
from incidentbot.chat import views
from incidentbot.chat.message import (
    Button,
    Buttons,
    Confirm,
    Divider,
    Fields,
    Header,
    Note,
    Part,
    Text,
    clip,
    esc,
)
from incidentbot.configuration.settings import settings
from incidentbot.core import access, preferences, queries
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.errors import Conflict, Invalid
from incidentbot.core.policy import SCOPES
from incidentbot.slack import forms, render, setup
from incidentbot.slack.app import (
    Interaction,
    action,
    directory,
    event,
    notice,
    view,
)
from incidentbot.slack.client import client, error_code, user_groups
from incidentbot.slack.incidents import declare_view, incident_list
from incidentbot.version import APP_VERSION

ROOT = settings.root_slash_command
DOCS = "https://docs.incidentbot.io/"


def publish(it: Interaction) -> None:
    with it.session() as session:
        level = access.level_of(session, it.user_id)
        parts = _home(it, session, level)
    parts.append(Note(f"Version {APP_VERSION}  ·  <{DOCS}|Documentation>"))
    client.views_publish(
        user_id=it.user_id,
        view={"type": "home", "blocks": render.blocks(parts, limit=100)},
    )


# Everyone may open App Home. What it shows depends on who they are.
@event("app_home_opened", level=Level.NONE)
def opened(it: Interaction) -> None:
    if it.body["event"].get("tab", "home") == "home":
        publish(it)


def _home(it: Interaction, session, level: Level) -> list[Part]:
    person = directory.person(it.user_id)
    parts: list[Part] = []
    if person and person.is_workspace_owner and not access.owners(session):
        parts += [
            Header("Welcome to Incident Bot"),
            Text(
                "Nobody owns this bot yet, so only reports work. As an owner of this "
                "Slack workspace, you can set it up."
            ),
            Buttons([Button("Set Up Incident Bot", "setup.claim", style="primary")]),
            Divider(),
        ]
    if level is Level.NONE:
        return [*parts, Text("You cannot use Incident Bot in this workspace.")]
    if level is Level.REPORTER:
        return [
            *parts,
            Text(
                "Is something not working? Tell the team. "
                f"You can also use `{ROOT} report` anywhere in Slack."
            ),
            Buttons([Button("Report a Problem", "report.form", style="primary")]),
        ]

    chosen = preferences.load(session)
    if level is Level.OWNER and not chosen.setup_finished:
        parts += _checklist(it, session, chosen)
    parts += [
        Text(f"Declare a new incident below or use `{ROOT}` anywhere in Slack."),
        Buttons(
            [
                Button("Declare Incident", "declare_incident_modal", style="danger"),
                Button("Report a Problem", "report.form"),
            ]
        ),
        Divider(),
    ]
    limit = settings.options.show_most_recent_incidents_app_home_limit
    page = queries.incidents(session, it.actor, open=True, limit=limit)
    parts += incident_list(page.items, ":fire: Open incidents")
    parts += _waiting(it, session)
    if chosen.api_enabled or chosen.mcp_enabled:
        parts += _clients(it, session)
    if level is Level.OWNER:
        parts += _owner(session, chosen)
    return parts


def _waiting(it: Interaction, session) -> list[Part]:
    """What someone has to decide."""
    parts: list[Part] = []
    for report in queries.reports(session, it.actor, limit=5):
        parts.append(
            Text(
                f"📣 *Report #{report.id}* {esc(clip(report.description, 150))}",
                Button("Open Incident", "report.open_incident", str(report.id)),
            )
        )
    for item in queries.pending_proposals(session, it.actor, limit=5):
        who = item.proposed_by_client or item.proposed_by_name or "Someone"
        parts.append(
            Text(
                f"📝 *{esc(who)}* wants to {views.proposal_summary(item)}",
                Button("Review", "proposal.review", str(item.id)),
            )
        )
    return [Divider(), Header("Waiting for you"), *parts] if parts else []


# ── Setup ─────────────────────────────────────────────────────────────────────


def _checklist(it: Interaction, session, chosen: preferences.Preferences) -> list[Part]:
    grants = queries.grants(session, it.actor)
    managers = [g for g in grants if g.level == "manager"]
    announced = setup.find_channel(chosen.digest_channel or settings.digest_channel)

    def step(done: bool, text: str, button: Button) -> Text:
        mark = ":white_check_mark:" if done else ":white_large_square:"
        return Text(f"{mark} {text}", button)

    return [
        Header("Set up Incident Bot"),
        step(True, "*An owner.* That's you.", Button("Change", "setup.access")),
        step(
            bool(managers),
            "*Who can see and manage incidents?* Everyone else can only report "
            "problems.",
            Button("Choose", "setup.access"),
        ),
        step(
            bool(chosen.review_channel),
            "*Where does your team review reports?* It has to be a private channel.",
            Button("Choose", "setup.settings")
            if chosen.review_channel
            else Button("Create #incident-review", "setup.channel.review"),
        ),
        step(
            announced is not None,
            "*Where are incidents announced?* Details stay out of a public channel "
            "unless you allow them.",
            Button("Choose", "setup.settings")
            if announced
            else Button(
                f"Create #{settings.digest_channel}"[:75], "setup.channel.digest"
            ),
        ),
        step(
            False,
            "*Does everything work?* The check says what is wrong and how to fix it.",
            Button("Run the Check", "setup.check"),
        ),
        step(
            False,
            "*Try it out.* Open a test incident, then resolve it.",
            Button("Open a Test Incident", "setup.test"),
        ),
        Buttons(
            [
                Button("Other Settings", "setup.settings"),
                Button("Finish Setup", "setup.finish", style="primary"),
            ]
        ),
        Divider(),
    ]


@action("setup.claim", level=Level.REPORTER)
def claim(it: Interaction) -> None:
    it.run(c.ClaimOwnership())
    publish(it)


@action("setup.channel.review", level=Level.OWNER)
def create_review(it: Interaction) -> None:
    _create_channel(it, "review_channel", "incident-review", private=True)


@action("setup.channel.digest", level=Level.OWNER)
def create_digest(it: Interaction) -> None:
    name = settings.digest_channel.lstrip("#")
    _create_channel(it, "digest_channel", name, private=False)


def _create_channel(it: Interaction, setting: str, name: str, *, private: bool):
    try:
        channel = setup.create_channel(name, private=private, invite=it.user_id)
    except SlackApiError as error:
        if error_code(error) != "name_taken":
            raise
        raise Conflict(
            f"There is already a channel called {name}. Invite me to it, then choose it "
            "in Settings."
        ) from error
    it.run(c.ChangePreferences(changes={setting: channel}))
    publish(it)


@action("setup.check", level=Level.OWNER)
def run_check(it: Interaction) -> None:
    it.open_slowly("Check", _results)


def _results() -> dict:
    parts: list[Part] = []
    for name, problems in checks.everything():
        if not problems:
            parts.append(Text(f":white_check_mark: *{name}*"))
        for problem in problems:
            parts.append(
                Text(
                    f":x: *{name}:* {esc(clip(problem.what, 1000))}\n"
                    f"*Fix:* {esc(problem.fix)}"
                )
            )
    return forms.modal("notice", "Check", render.blocks(parts, limit=100), submit=None)


@action("setup.test", level=Level.OWNER)
def test_incident(it: Interaction) -> None:
    it.open(
        declare_view(
            it, description="Test incident, please ignore", components="Nothing"
        )
    )


@action("setup.finish", level=Level.OWNER)
def finish(it: Interaction) -> None:
    it.run(c.ChangePreferences(changes={"setup_finished": True}))
    publish(it)


# ── Owner settings ────────────────────────────────────────────────────────────


def _owner(session, chosen: preferences.Preferences) -> list[Part]:
    def on(value: bool) -> str:
        return "on" if value else "off"

    loaded = ", ".join(a.title for a in registry.current().addons.values()) or "none"
    review = f"<#{chosen.review_channel}>" if chosen.review_channel else "not set"
    parts: list[Part] = [
        Divider(),
        Header("Owner settings"),
        Fields(
            [
                f"*Review channel:* {review}",
                f"*API:* {on(chosen.api_enabled)}",
                f"*MCP:* {on(chosen.mcp_enabled)}",
                f"*Add-ons:* {loaded}",
            ]
        ),
        Buttons(
            [
                Button("Who Has Access", "setup.access"),
                Button("Settings", "setup.settings"),
                Button("Services", "service.list"),
                Button("Run the Check", "setup.check"),
            ]
        ),
    ]
    if failed := checks.deliveries():
        parts.append(Text(f":warning: {esc(clip(failed[0].what, 500))}"))
    return parts


def _user_groups() -> list[tuple[str, str]]:
    groups = user_groups()
    return [(g["id"], f"@{g['handle']} ({g['name']})") for g in groups]


@action("setup.access", level=Level.OWNER)
def show_access(it: Interaction) -> None:
    it.open_slowly("Who has access", lambda: _access_form(it))


def _access_form(it: Interaction) -> dict:
    with it.session() as session:
        grants = queries.grants(session, it.actor)

    def named(kind: str, level: str) -> list[str]:
        return [
            g.subject_id for g in grants if (g.subject_type, g.level) == (kind, level)
        ]

    fixed = ", ".join(f"<@{u}>" for u in sorted(settings.owner_user_ids))
    blocks = [
        forms.words(
            "*Owners* change settings and see everything. *Managers* see and manage "
            "incidents. Everyone else in the workspace can only report problems."
        )
    ]
    if fixed:
        blocks.append(
            forms.words(f"Always owners, set by whoever runs the bot: {fixed}")
        )
    blocks += [
        forms.people("owners", "Owners", initial=named("user", "owner")),
        forms.people("managers", "Managers", initial=named("user", "manager")),
    ]
    held = named("group", "manager")
    groups = _user_groups()
    # Keep a group that was removed from Slack in the list, so it can be taken out.
    groups += [(g, f"{g} (no longer in Slack)") for g in held if g not in dict(groups)]
    if groups:
        blocks.append(
            forms.multi_select("groups", "Manager groups", groups, initial=held)
        )
    return forms.modal("setup.access", "Who has access", blocks)


@view("setup.access", level=Level.OWNER)
def submit_access(it: Interaction) -> None:
    before, after = forms.initial(it.view), it.fields
    changes = []
    for name, kind, level in (
        ("owners", "user", "owner"),
        ("managers", "user", "manager"),
        ("groups", "group", "manager"),
    ):
        # Only what this person changed, in case someone else is editing too.
        old, new = set(before.get(name) or []), set(after.get(name) or [])
        changes += [(c.GrantAccess, kind, s, level) for s in sorted(new - old)]
        changes += [(c.RevokeAccess, kind, s, level) for s in sorted(old - new)]
    # Give before taking away, so replacing the only owner works.
    changes.sort(key=lambda change: change[0] is c.RevokeAccess)
    for command, kind, subject, level in changes:
        it.run(command(subject_type=kind, subject_id=subject, level=level))
    it.afterwards(lambda: publish(it))


SWITCHES = [
    ("public_digest_details", "Show details of incidents in a public digest channel"),
    ("public_incident_channels", "Make channels for ordinary incidents public"),
    ("guests_can_report", "Let guests report problems"),
    ("api_enabled", "Turn on the API"),
    ("mcp_enabled", "Turn on MCP, for AI clients"),
    ("webhooks_enabled", "Send incident events to the webhooks in the config"),
    ("webhooks_include_restricted", "Include private incidents in webhooks"),
    ("webhooks_include_security", "Include security incidents in webhooks"),
    ("context_lookup_enabled", "Look up related context when an incident opens"),
]
_NEEDS_ADDON = {"webhooks": "webhooks", "context": "context_lookup"}


def _switches() -> list[tuple[str, str]]:
    """Leave out switches for add-ons that are not set up."""
    loaded = registry.current().addons
    return [
        (name, label)
        for name, label in SWITCHES
        if (addon := _NEEDS_ADDON.get(name.split("_")[0])) is None or addon in loaded
    ]


@action("setup.settings", level=Level.OWNER)
def show_settings(it: Interaction) -> None:
    it.open_slowly("Settings", lambda: _settings_form(it))


def _settings_form(it: Interaction) -> dict:
    with it.session() as session:
        chosen = preferences.load(session)
    found = setup.find_channel(chosen.digest_channel or settings.digest_channel)
    switches = _switches()
    return forms.modal(
        "setup.settings",
        "Settings",
        [
            forms.channel(
                "review_channel",
                "Review channel",
                kinds=["private"],
                initial=chosen.review_channel,
                hint="Where your team sees reports. Invite Incident Bot to it first.",
            ),
            forms.channel(
                "digest_channel",
                "Digest channel",
                kinds=["public", "private"],
                initial=found and found["id"],
                hint="Where incidents are announced. Private and security incidents "
                "never are.",
            ),
            forms.checks(
                "switches",
                "Options",
                switches,
                initial=[n for n, _ in switches if getattr(chosen, n)],
            ),
        ],
    )


@view("setup.settings", level=Level.OWNER)
def submit_settings(it: Interaction) -> None:
    fields = it.fields
    for name in ("review_channel", "digest_channel"):
        private = name == "review_channel"
        if fields[name] and (why := setup.unfit(fields[name], private=private)):
            raise Invalid(why, field=name)
    on = set(fields["switches"] or [])
    changes = {name: name in on for name, _ in _switches()}
    with it.session() as session:
        before = preferences.load(session)
    for name in ("review_channel", "digest_channel"):
        old = getattr(before, name)
        if fields[name] is None and old and _cannot_see(it.user_id, old):
            continue  # Slack shows it empty to them, so they did not clear it
        changes[name] = fields[name]
    it.run(c.ChangePreferences(changes=changes))
    it.afterwards(lambda: publish(it))


def _cannot_see(user_id: str, channel_id: str) -> bool:
    try:
        return setup.unfit(
            channel_id, private=True
        ) is None and user_id not in directory.channel_members(channel_id)
    except Exception:
        return True


# ── Services ──────────────────────────────────────────────────────────────────


@action("service.list", level=Level.OWNER)
def show_services(it: Interaction) -> None:
    it.open(_services(it))


def _services(it: Interaction) -> dict:
    with it.session() as session:
        services = queries.services(session, it.actor)
    parts: list[Part] = [
        Text(
            "For each service or customer, note who to call, who can release, and "
            "workarounds that helped before. It is shown when an incident opens."
        ),
        Buttons([Button("Add a Service", "service.edit", "new", style="primary")]),
    ]
    parts += [
        Text(f"*{esc(s.name)}*", Button("Edit", "service.edit", str(s.id)))
        for s in services[:90]
    ]
    page = render.blocks(parts, limit=100)
    return forms.modal("notice", "Services", page, submit=None)


def _refresh_services(it: Interaction) -> None:
    """The list is still open underneath the form."""
    if below := it.view.get("previous_view_id"):
        client.views_update(view_id=below, view=_services(it))


SERVICE_FIELDS = [
    ("contacts", "Contacts"),
    ("logs", "Who can view logs?"),
    ("release", "Who can release?"),
    ("rollback", "Who can roll back?"),
    ("known_workarounds", "Known workarounds"),
    ("notes", "Notes"),
]


@action("service.edit", level=Level.OWNER)
def show_service(it: Interaction) -> None:
    service = None
    if it.value != "new":
        with it.session() as session:
            service = queries.service(session, it.actor, int(it.value))
    blocks = [forms.text("name", "Name", initial=service and service.name, limit=100)]
    blocks += [
        forms.text(
            name,
            label,
            initial=service and getattr(service, name),
            long=True,
            optional=True,
            limit=2000,
        )
        for name, label in SERVICE_FIELDS
    ]
    if service:
        remove = Button(
            "Delete this service",
            "service.delete",
            str(service.id),
            style="danger",
            confirm=Confirm(
                "Delete this service?",
                f"What is recorded about {service.name} will be gone. Incidents stay.",
                "Delete",
                danger=True,
            ),
        )
        blocks += render.blocks([Buttons([remove])])
    it.open(
        forms.modal(
            "service.edit",
            "Service",
            blocks,
            meta={"service": service.id if service else None},
        )
    )


@view("service.edit", level=Level.OWNER)
def submit_service(it: Interaction) -> None:
    it.run(c.SaveService(service_id=it.meta["service"], **it.fields))
    it.afterwards(lambda: _refresh_services(it))


@action("service.delete", level=Level.OWNER)
def delete_service(it: Interaction) -> None:
    it.run(c.DeleteService(service_id=int(it.value)))
    client.views_update(view_id=it.view["id"], view=notice("Service", "Deleted."))
    _refresh_services(it)


# ── Clients and tokens ────────────────────────────────────────────────────────


def _clients(it: Interaction, session) -> list[Part]:
    tokens = queries.tokens(session, it.actor)
    text = "Let an AI client or script work with incidents for you. "
    if settings.can_sign_in:
        text += f"Add `{settings.PUBLIC_URL.rstrip('/')}/mcp` to it, and sign in. "
    text += "It can read and take notes. A person approves everything else."
    parts: list[Part] = [
        Divider(),
        Header("AI clients and tokens"),
        Text(text, Button("Create a Token", "token.create")),
        *_tokens(it, tokens[:10]),
    ]
    if len(tokens) > 10:
        parts.append(Buttons([Button(f"See All {len(tokens)}", "token.all")]))
    return parts


@action("token.all")
def all_tokens(it: Interaction) -> None:
    with it.session() as session:
        tokens = queries.tokens(session, it.actor)
    parts = _tokens(it, tokens[:99])
    if len(tokens) > 99:
        parts.append(Note("Revoke some to see the rest."))
    it.open(
        forms.modal("notice", "Tokens", render.blocks(parts, limit=100), submit=None)
    )


def _tokens(it: Interaction, tokens) -> list[Part]:
    parts: list[Part] = []
    for token in tokens:
        ends = f"until {token.expires_at:%Y-%m-%d}" if token.expires_at else "no end"
        whose = (
            ""
            if token.user_id == it.user_id
            else f" for {esc(token.user_name or token.user_id)}"
        )
        parts.append(
            Text(
                f"*{esc(token.client_name)}*{whose} ({token.kind}, {ends})",
                Button(
                    "Revoke",
                    "token.revoke",
                    str(token.id),
                    style="danger",
                    confirm=Confirm(
                        "Revoke this token?",
                        "Whatever uses it stops working right away.",
                        "Revoke",
                        danger=True,
                    ),
                ),
            )
        )
    return parts


@action("token.create")
def show_token(it: Interaction) -> None:
    kinds = [("personal", "For me, or an AI client of mine")]
    if it.level is Level.OWNER:
        kinds.append(("automation", "For an automation of the team"))
    it.open(
        forms.modal(
            "token.create",
            "Create a token",
            [
                forms.text("client_name", "What will use it?", limit=100),
                forms.select("kind", "Kind", kinds, initial="personal"),
                forms.checks(
                    "scopes", "It may", list(SCOPES.items()), initial=["incidents:read"]
                ),
                forms.number(
                    "days", "Days until it expires", low=1, high=366, initial=90
                ),
            ],
            submit="Create",
        )
    )


@view("token.create")
def submit_token(it: Interaction) -> dict:
    fields = dict(it.fields)
    fields["scopes"] = fields["scopes"] or []
    made = it.run(c.CreateToken(**fields)).data
    it.afterwards(lambda: publish(it))
    text = (
        "Copy it now. It is not shown again, and anyone who has it can act as "
        f"the client.\n```{made['token']}```"
        if made.get("token")
        else "It was created, but can only be shown once. Create another one."
    )
    return notice("Your token", text)


@action("token.revoke")
def revoke_token(it: Interaction) -> None:
    it.run(c.RevokeToken(token_id=it.value))
    publish(it)
