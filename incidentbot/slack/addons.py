"""Shows any add-on's actions as buttons and forms, without knowing the add-on."""

import re

from incidentbot.addons import registry
from incidentbot.addons.base import Action, Addon, Field
from incidentbot.chat.message import Button, esc
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.errors import CoreError
from incidentbot.logging import logger
from incidentbot.models.database import IncidentRecord
from incidentbot.slack import forms
from incidentbot.slack.app import Interaction, action, notice, shortcut, view

# Buttons on messages from before v3.
OLD_BUTTONS = {
    "incident_create_gitlab_incident_modal": ("gitlab", "create_issue"),
    "incident_create_jira_issue_modal": ("jira", "create_issue"),
    "pager": ("pagerduty", "page_policy"),
    "phare_incident_modal": ("phare", "create"),
    "phare_incident_update_modal": ("phare", "update"),
    "statuspage_incident_modal": ("statuspage", "create"),
    "statuspage_incident_update_modal": ("statuspage", "update"),
}


def buttons(incident: IncidentRecord) -> list[Button]:
    return [
        Button(action.label, f"addon.open.{addon.name}.{action.name}")
        for addon, action in registry.current().offered(incident)
    ]


def _input(spec: Field) -> dict:
    choices = spec.choices
    match spec.kind:
        case "choice":
            return forms.select(
                spec.name,
                spec.label,
                choices,
                initial=spec.initial,
                optional=not spec.required,
                hint=spec.hint,
            )
        case "choices":
            return forms.multi_select(spec.name, spec.label, choices)
        case "yes":
            return forms.checks(spec.name, spec.label, [("yes", spec.label)])
    return forms.text(
        spec.name,
        spec.label,
        initial=spec.initial,
        long=spec.kind == "long",
        optional=not spec.required,
        hint=spec.hint,
    )


def _form(it: Interaction, addon: Addon, wanted: Action) -> dict:
    blocks = []
    if it.incident is None:
        with it.session() as session:
            found = queries.incidents(session, it.actor, open=True, limit=100).items
        if not found:
            return notice(wanted.label, "There are no open incidents.")
        blocks.append(
            forms.select(
                "incident_id",
                "Incident",
                [(str(i.id), f"{i.slug.upper()}: {i.description}") for i in found],
            )
        )
        incident = found[0]
    else:
        incident = it.incident
        about = f"*{incident.slug.upper()}* {esc(incident.description)}"
        blocks.append(forms.words(about))
    for spec in wanted.form(incident):
        if spec.kind in {"choice", "choices"} and not spec.choices:
            if spec.required:
                return notice(
                    wanted.label, f"{addon.title} has nothing to choose from."
                )
            continue
        blocks.append(_input(spec))
    return forms.modal(
        "addon.run",
        wanted.label,
        blocks,
        submit="Submit",
        meta={
            "incident": it.incident.id if it.incident else None,
            "addon": addon.name,
            "action": wanted.name,
        },
    )


def _open(it: Interaction, addon_name: str, action_name: str) -> None:
    addon, wanted = registry.current().find(addon_name, action_name)
    addon.refuse_unless_allowed(it.user_id)

    def build() -> dict:
        try:
            return _form(it, addon, wanted)
        except CoreError:
            raise
        except Exception as error:
            logger.exception("could not build an add-on's form", error=error)
            text = f"{addon.title} did not answer. The bot's logs say more."
            return notice(wanted.label, text)

    it.open_slowly(wanted.label, build)


@action(re.compile(r"^addon\.open\."), incident=True)
def open_form(it: Interaction) -> None:
    _, _, addon, name = it.action["action_id"].split(".")
    _open(it, addon, name)


def _old(id: str) -> None:
    @action(id, incident=True)
    def open_old(it: Interaction) -> None:
        _open(it, *OLD_BUTTONS[id])


for _id in OLD_BUTTONS:
    _old(_id)


@shortcut("pager")
def page(it: Interaction) -> None:
    _open(it, "pagerduty", "page_policy")


@view("addon.run")
def run(it: Interaction) -> dict:
    params = dict(it.fields)
    incident = it.meta.get("incident") or params.pop("incident_id", None)
    addon, wanted = registry.current().find(it.meta["addon"], it.meta["action"])
    for spec in addon.fields(wanted):
        if spec.kind == "yes":
            params[spec.name] = bool(params.get(spec.name))
    it.run(
        c.RunAddonAction(
            incident_id=int(incident),
            addon=addon.name,
            action=wanted.name,
            params=params,
        )
    )
    return notice(
        wanted.label,
        ":white_check_mark: On it. I'll post the result in the incident's channel.",
    )
