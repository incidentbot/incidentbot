"""What the core asks of add-ons, without knowing any of them."""

from dataclasses import dataclass
from typing import Any, Protocol

from incidentbot.core.errors import NotFound


@dataclass(frozen=True)
class OnCall:
    """Someone who can be paged now. Level 1 is paged first."""

    team: str
    level: int
    person: str


class Extensions(Protocol):
    def check_action(
        self, addon: str, action: str, params: dict[str, Any], user_id: str | None
    ) -> tuple[dict[str, Any], str]:
        """Return cleaned params and a description, or raise a ``CoreError``."""

    def postmortem_writer(self, *, for_incident: Any = None) -> str | None:
        """
        The add-on to write a postmortem, if one is set up.

        With ``for_incident``, only one that writes them unasked when it is resolved.
        """

    def postmortem_syncer(self) -> str | None: ...

    def meeting_link(self, channel_name: str) -> str | None:
        """Create a meeting, if an add-on can."""

    def on_call(self) -> list[OnCall]:
        """Who is on call now, or raise a ``CoreError``."""


class NoExtensions:
    def check_action(self, addon, action, params, user_id):
        raise NotFound(f"There is no add-on called {addon}.")

    def postmortem_writer(self, *, for_incident: Any = None) -> str | None:
        return None

    def postmortem_syncer(self) -> str | None:
        return None

    def meeting_link(self, channel_name: str) -> str | None:
        return None

    def on_call(self) -> list[OnCall]:
        raise NotFound("No add-on that knows who is on call is turned on.")


_extensions: Extensions = NoExtensions()


def use(extensions: Extensions) -> None:
    global _extensions
    _extensions = extensions


def current() -> Extensions:
    return _extensions
