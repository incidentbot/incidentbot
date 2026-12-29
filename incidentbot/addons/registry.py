"""Loads the add-ons that are turned on, and speaks to the core for them."""

from importlib import import_module
from typing import Any

from pydantic import ValidationError

from incidentbot.addons.base import Action, Addon, Field, Problem
from incidentbot.core import extensions, outbox
from incidentbot.core.errors import CoreError, NotFound, Unavailable
from incidentbot.core.proposals import explain
from incidentbot.logging import logger
from incidentbot.models.database import IncidentRecord

MODULES = {
    "confluence": "incidentbot.addons.confluence",
    "context_lookup": "incidentbot.addons.context_lookup",
    "gitlab": "incidentbot.addons.gitlab",
    "jira": "incidentbot.addons.jira",
    "matrix": "incidentbot.addons.matrix",
    "pagerduty": "incidentbot.addons.pagerduty",
    "phare": "incidentbot.addons.phare",
    "statuspage": "incidentbot.addons.statuspage",
    "webhooks": "incidentbot.addons.webhooks",
    "zoom": "incidentbot.addons.zoom",
}


class Registry:
    def __init__(self) -> None:
        self.addons: dict[str, Addon] = {}
        self.problems: dict[str, list[Problem]] = {}

    def load(self, sections: dict[str, dict[str, Any] | None]) -> None:
        """Import what is enabled, and nothing else. Problems are collected."""
        for name, section in sections.items():
            if name not in MODULES:
                known = ", ".join(MODULES)
                self._problem(
                    name,
                    f"There is no add-on called {name}.",
                    f"Fix the name under addons in the config. Known: {known}.",
                )
                continue
            if not (section or {}).get("enabled"):
                continue
            try:
                module = import_module(MODULES[name])
            except ImportError as error:
                self._problem(
                    name,
                    f"The add-on {name} needs a package that is not installed: "
                    f"{error.name}.",
                    "Use the Docker image, or run: poetry install --all-extras",
                )
                continue
            try:
                addon = module.addon(section)
            except ValidationError as error:
                self._problem(
                    name,
                    f"The settings of {name} are not right. {explain(error)}",
                    f"Fix addons.{name} in the config.",
                )
                continue
            for variable in addon.missing():
                self._problem(
                    name,
                    f"{addon.title} needs {variable}, which is not set.",
                    f"Set {variable} in the environment, or turn {name} off.",
                )
            if name not in self.problems:
                self.addons[name] = addon

    def _problem(self, name: str, what: str, fix: str) -> None:
        self.problems.setdefault(name, []).append(Problem(what, fix, stops=True))

    def subscribe(self) -> None:
        for addon in self.addons.values():
            outbox.subscribe(addon)

    # ── For people and clients ────────────────────────────────────────────────

    def offered(self, incident: IncidentRecord) -> list[tuple[Addon, Action]]:
        return [
            (addon, action)
            for addon in self.addons.values()
            for action in addon.actions()
            if not action.hidden and action.offered(incident)
        ]

    def find(self, addon: str, action: str) -> tuple[Addon, Action]:
        found = self.addons.get(addon)
        if found is None:
            raise NotFound(f"The add-on {addon} is not turned on.")
        wanted = found.action(action)
        if wanted is None:
            raise NotFound(f"{found.title} has no action called {action}.")
        return found, wanted

    def form(
        self, addon: str, action: str, incident: IncidentRecord, user_id: str | None
    ) -> list[Field]:
        """What to fill in, with the choices the other service has right now."""
        found, wanted = self.find(addon, action)
        found.refuse_unless_allowed(user_id)
        try:
            return wanted.form(incident)
        except CoreError:
            raise
        except Exception as error:
            logger.exception("could not build an add-on's form", error=error)
            raise Unavailable(
                f"{found.title} did not answer. The bot's logs say more."
            ) from error

    # ── For the core (see core.extensions) ────────────────────────────────────

    def check_action(
        self, addon: str, action: str, params: dict[str, Any], user_id: str | None
    ) -> tuple[dict[str, Any], str]:
        found, wanted = self.find(addon, action)
        found.refuse_unless_allowed(user_id)
        return found.check_params(wanted, params), wanted.summary

    def postmortem_writer(
        self, *, for_incident: IncidentRecord | None = None
    ) -> str | None:
        for addon in self.addons.values():
            if not addon.writes_postmortems:
                continue
            if for_incident is None or addon.writes_unasked(for_incident):
                return addon.name
        return None

    def postmortem_syncer(self) -> str | None:
        return next((a.name for a in self.addons.values() if a.syncs_postmortems), None)

    def meeting_link(self, channel_name: str) -> str | None:
        for addon in self.addons.values():
            if hasattr(addon, "meeting_link"):
                return addon.meeting_link(channel_name)
        return None

    def on_call(self) -> list[extensions.OnCall]:
        asked = [a for a in self.addons.values() if hasattr(a, "on_call")]
        if not asked:
            return extensions.NoExtensions().on_call()
        found = []
        for addon in asked:
            try:
                found += addon.on_call()
            except Exception as error:
                logger.exception("could not read who is on call", error=error)
                raise Unavailable(
                    f"{addon.title} did not say who is on call. The bot's logs say more."
                ) from error
        return sorted(found, key=lambda o: (o.team.lower(), o.level, o.person))


_registry = Registry()


def current() -> Registry:
    return _registry


def start(sections: dict[str, dict[str, Any] | None]) -> Registry:
    global _registry
    _registry = Registry()
    _registry.load(sections)
    _registry.subscribe()
    extensions.use(_registry)
    return _registry
