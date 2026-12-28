"""Puts the pieces together, and takes them apart again."""

from incidentbot import checks, jobs
from incidentbot.addons import registry
from incidentbot.chat.automations import Automations
from incidentbot.chat.subscriber import ChatSubscriber
from incidentbot.configuration.settings import settings
from incidentbot.core import handlers, outbox
from incidentbot.logging import logger
from incidentbot.version import APP_VERSION


class CannotStart(RuntimeError):
    """What is wrong has been logged, with how to fix it."""


def load() -> None:
    """Load the add-ons, and say who hears about what happens."""
    outbox.unsubscribe_all()
    outbox.subscribe(ChatSubscriber())
    outbox.subscribe(Automations())
    sections = dict(settings.addons)
    if settings.platform == "matrix":
        # It cannot be off, and its settings may all be in the environment.
        sections["matrix"] = {**(sections.get("matrix") or {}), "enabled": True}
    registry.start(sections)


def stop_if_broken() -> None:
    """Say everything that is wrong at once, rather than one thing per restart."""
    _stop_for([p for p in checks.needed() if p.stops] or checks.database())


def _stop_for(problems: list[checks.Problem]) -> None:
    for problem in problems:
        logger.fatal(problem.what, fix=problem.fix)
    if problems:
        # Not sys.exit: in the server's start-up thread, that would hang it.
        raise CannotStart


def _platform():
    if settings.platform == "matrix":
        from incidentbot import matrix

        return matrix
    from incidentbot.slack import run

    return run


def start() -> None:
    load()
    stop_if_broken()
    try:
        _platform().start()
    except Exception:
        # Usually a wrong token. The check can say which one.
        _stop_for([p for p in checks.platform() if p.stops])
        raise
    handlers.adopt_open_incidents()
    outbox.dispatcher.start()
    jobs.start()
    for problem in checks.ownership():
        logger.warning(problem.what, fix=problem.fix)
    logger.info(
        "started",
        version=APP_VERSION,
        platform=settings.platform,
        addons=sorted(registry.current().addons),
        timezone=settings.options.timezone,
        config_file=settings.config_file or "none, using the defaults",
    )


def stop() -> None:
    _platform().stop()
    jobs.stop()
    outbox.dispatcher.stop()
