"""Finds what is wrong with an installation, and says how to fix it."""

from collections.abc import Callable, Iterator
from importlib.util import find_spec
from urllib.parse import urlsplit

from sqlalchemy import inspect, text
from sqlmodel import Session, select

from incidentbot.addons import registry
from incidentbot.addons.base import Problem
from incidentbot.configuration.settings import settings
from incidentbot.core import access, directory, outbox, preferences
from incidentbot.logging import logger
from incidentbot.models import database as db


def _is_origin(url: str) -> bool:
    parts = urlsplit(url)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    bare = parts.path in {"", "/"} and not (parts.query or parts.fragment or "@" in url)
    return bool(parts.hostname) and bare and parts.scheme in {"https", local and "http"}


def needed() -> list[Problem]:
    """What the bot cannot start without. Asks no other service."""
    problems = []
    if settings.platform == "slack":
        for name, prefix, where in (
            (
                "SLACK_BOT_TOKEN",
                "xoxb-",
                "OAuth & Permissions, after installing the app",
            ),
            ("SLACK_APP_TOKEN", "xapp-", "Basic Information, under App-Level Tokens"),
        ):
            value = getattr(settings, name) or ""
            if not value.startswith(prefix):
                state = "is not set" if not value else f"does not start with {prefix}"
                problems.append(
                    Problem(
                        f"{name} {state}.",
                        f"Copy it from your Slack app's settings: {where}.",
                        stops=True,
                    )
                )
    else:
        from incidentbot.matrix import config

        problems += config.missing()
    if settings.SECRET_KEY == "change-me-to-a-stable-secret":
        problems.append(
            Problem(
                "SECRET_KEY is the example from v2, which anyone can look up.",
                "Set it to the output of `openssl rand -hex 32`.",
                stops=True,
            )
        )
    if settings.PUBLIC_URL and not _is_origin(settings.PUBLIC_URL):
        problems.append(
            Problem(
                f"PUBLIC_URL is {settings.PUBLIC_URL}, which cannot be used.",
                "Use an address that starts with https:// and has nothing after the "
                "host name, such as https://incidents.example.com.",
                stops=True,
            )
        )
    if not any(s.final for s in settings.statuses.values()):
        problems.append(
            Problem(
                "No status is final, so no incident could ever be resolved.",
                "Set final: true on one of the statuses in the config.",
                stops=True,
            )
        )
    for found in registry.current().problems.values():
        problems += found
    return problems


def database() -> list[Problem]:
    try:
        with db.engine.connect() as connection:
            connection.execute(text("select 1"))
            tables = inspect(connection).get_table_names()
    except Exception as error:
        reason = str(getattr(error, "orig", error)).strip().splitlines()[0]
        return [
            Problem(
                f"Could not connect to the database: {reason}",
                "Check the POSTGRES_ variables, and that the database is running.",
                stops=True,
            )
        ]
    if "outboxevent" not in tables:
        return [
            Problem(
                "The database has not been prepared for v3.",
                "Run `alembic upgrade head`. The Docker image does this when it starts.",
                stops=True,
            )
        ]
    return []


def ownership() -> list[Problem]:
    with Session(db.engine) as session:
        if access.owners(session):
            return _groups(session)
    how = (
        "Have a Slack workspace owner open the bot's App Home and choose Set Up "
        "Incident Bot, or set OWNER_USER_IDS to a Slack user ID."
        if settings.platform == "slack"
        else "Set OWNER_USER_IDS to a full Matrix ID, such as @alice:example.com."
    )
    return [Problem("Incident Bot has no owner, so nobody can manage incidents.", how)]


def _groups(session: Session) -> list[Problem]:
    problems = []
    for grant in session.exec(
        select(db.AccessGrant).where(db.AccessGrant.subject_type == "group")
    ):
        try:
            why = "" if directory.current().group_members(grant.subject_id) else "empty"
        except Exception as error:
            why = f"not readable ({error})"
        if why:
            problems.append(
                Problem(
                    f"The group {grant.subject_id} has access to incidents, but is {why}.",
                    "Fix the group, or take it out under Who has access.",
                )
            )
    return problems


def slack() -> list[Problem]:
    from incidentbot.slack import setup

    return setup.check()


def matrix() -> list[Problem]:
    from incidentbot.matrix import setup

    return setup.check()


def platform() -> list[Problem]:
    return matrix() if settings.platform == "matrix" else slack()


def addons() -> list[Problem]:
    return [p for a in registry.current().addons.values() for p in a.check()]


def web() -> list[Problem]:
    chosen = preferences.load()
    problems = []
    on = chosen.api_enabled or chosen.mcp_enabled or chosen.widgets_enabled
    if on and "SECRET_KEY" not in settings.model_fields_set:
        problems.append(
            Problem(
                "SECRET_KEY is not set, so sign-ins and widgets break on a restart.",
                "Set it to a long random value, such as the output of "
                "`openssl rand -hex 32`.",
            )
        )
    if chosen.mcp_enabled and not find_spec("mcp"):
        problems.append(
            Problem(
                "MCP is turned on, but the mcp package is not installed.",
                "Install the mcp extra, or use the Docker image, which has it.",
            )
        )
    url = settings.PUBLIC_URL
    if url and settings.platform == "slack" and not settings.can_sign_in:
        problems.append(
            Problem(
                "PUBLIC_URL is set, but SLACK_CLIENT_ID or SLACK_CLIENT_SECRET is not, "
                "so nobody can sign in.",
                "Copy both from your Slack app's Basic Information page.",
            )
        )
    return problems


def deliveries() -> list[Problem]:
    with Session(db.engine) as session:
        return [
            Problem(
                f"{delivery.subscriber} missed {event.name} on "
                f"{event.created_at:%Y-%m-%d %H:%M} UTC: {delivery.last_error}",
                "Fix the cause. The incident itself was saved.",
            )
            for delivery, event in outbox.failures(session)
        ]


def everything() -> Iterator[tuple[str, list[Problem]]]:
    """Run every check in order, and stop where the rest could not work."""
    steps: list[tuple[str, Callable[[], list[Problem]]]] = [
        ("Settings", needed),
        ("Database", database),
        (settings.platform.capitalize(), platform),
        ("Owner", ownership),
        ("Add-ons", addons),
        ("API and MCP", web),
        ("Deliveries", deliveries),
    ]
    for name, step in steps:
        try:
            problems = step()
        except Exception as error:
            logger.debug("a check failed", check=name, error=error)
            problems = [
                Problem(
                    f"This check could not finish: {error}",
                    "Fix the problems above first, then run the check again.",
                )
            ]
        yield name, problems
        if any(p.stops for p in problems):
            return
