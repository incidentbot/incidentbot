"""How to reach Matrix: the ``matrix`` section of the config, and the environment."""

from functools import cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from incidentbot.addons.base import Problem
from incidentbot.configuration.schema import Matrix
from incidentbot.configuration.settings import settings


class _Env(BaseSettings):
    """Read only when the bot runs on Matrix. These win over the config."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="MATRIX_",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    access_token: str | None = None
    homeserver: str | None = None
    user_id: str | None = None
    device_id: str | None = None
    digest_room_id: str | None = None
    widget_base_url: str | None = None
    federation_url: str | None = None


class Connection(Matrix):
    access_token: str | None = Field(default=None, repr=False)


def load() -> Connection:
    found = _Env().model_dump(exclude_none=True)
    return Connection(**settings.matrix.model_dump() | found)


@cache
def current() -> Connection:
    return load()


def missing() -> list[Problem]:
    config = load()
    return [
        Problem(
            f"Matrix needs MATRIX_{name.upper()}, which is not set.",
            f"Set MATRIX_{name.upper()} in the environment, or use platform: slack.",
            stops=True,
        )
        for name in ("homeserver", "user_id", "access_token")
        if not getattr(config, name)
    ]
