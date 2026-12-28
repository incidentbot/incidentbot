"""What the core asks of add-ons, without knowing any of them."""

from typing import Any, Protocol


class Extensions(Protocol):
    def check_action(
        self, addon: str, action: str, params: dict[str, Any], user_id: str | None
    ) -> tuple[dict[str, Any], str]:
        """Return cleaned params and a description, or raise a ``CoreError``."""

    def postmortem_writer(self, *, automatic: bool = False) -> str | None:
        """The add-on to write a postmortem, if one is set up."""

    def postmortem_syncer(self) -> str | None: ...


class NoExtensions:
    def check_action(self, addon, action, params, user_id):
        from incidentbot.core.errors import NotFound

        raise NotFound(f"There is no add-on called {addon}.")

    def postmortem_writer(self, *, automatic: bool = False) -> str | None:
        return None

    def postmortem_syncer(self) -> str | None:
        return None


_extensions: Extensions = NoExtensions()


def use(extensions: Extensions) -> None:
    global _extensions
    _extensions = extensions


def current() -> Extensions:
    return _extensions
