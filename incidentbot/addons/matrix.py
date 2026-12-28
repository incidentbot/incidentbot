"""
Matrix as the chat platform, instead of Slack.

This holds its settings and keeps the widgets in step with the owner's choice. The
connection itself is in ``incidentbot/matrix``.
"""

from incidentbot.addons.base import Addon, AddonConfig, AddonEnv, Problem
from incidentbot.configuration.settings import settings
from incidentbot.core.outbox import Delivery, Event


class MatrixConfig(AddonConfig):
    homeserver: str | None = None
    user_id: str | None = None
    device_id: str = "INCIDENTBOT"
    # Where incidents are announced. An owner can choose another room in chat.
    digest_room_id: str | None = None
    # Where people's browsers reach the bot, for widgets.
    widget_base_url: str | None = None
    # Only if the homeserver answers other servers at another address.
    federation_url: str | None = None


class MatrixEnv(AddonEnv):
    MATRIX_ACCESS_TOKEN: str | None = None
    # These win over the config.
    MATRIX_HOMESERVER: str | None = None
    MATRIX_USER_ID: str | None = None
    MATRIX_DEVICE_ID: str | None = None
    MATRIX_DIGEST_ROOM_ID: str | None = None
    MATRIX_WIDGET_BASE_URL: str | None = None
    MATRIX_FEDERATION_URL: str | None = None


class MatrixAddon(Addon):
    name = "matrix"
    title = "Matrix"
    Config = MatrixConfig
    Env = MatrixEnv
    events = frozenset({"preferences.changed"})

    def __init__(self, config: MatrixConfig) -> None:
        super().__init__(config)
        found = self.env.model_dump(exclude_none=True, exclude={"MATRIX_ACCESS_TOKEN"})
        self.config = config.model_copy(
            update={k.removeprefix("MATRIX_").lower(): v for k, v in found.items()}
        )

    def missing(self) -> list[str]:
        values = {
            "MATRIX_HOMESERVER": self.config.homeserver,
            "MATRIX_USER_ID": self.config.user_id,
            "MATRIX_ACCESS_TOKEN": self.env.MATRIX_ACCESS_TOKEN,
        }
        return [name for name, value in values.items() if not value]

    def check(self) -> list[Problem]:
        if settings.platform == "matrix":
            return []  # incidentbot.matrix.setup checks the rest
        return [
            Problem(
                "Matrix is turned on, but the bot runs on Slack.",
                "Set platform: matrix in the config, or remove addons.matrix.",
            )
        ]

    def handle(self, event: Event, delivery: Delivery) -> None:
        if settings.platform == "matrix" and _concerns_widgets(event):
            from incidentbot.matrix import widgets

            delivery.step("widgets", widgets.refresh, repeatable=True)


def _concerns_widgets(event: Event) -> bool:
    return bool({"widgets_enabled", "digest_channel"} & set(event.payload["keys"]))


def addon(section: dict) -> MatrixAddon:
    return MatrixAddon(MatrixConfig(**section))
