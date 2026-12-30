"""What the bot does on a schedule."""

from collections.abc import Callable
from importlib.util import find_spec
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from incidentbot.chat import reminders
from incidentbot.configuration.settings import settings
from incidentbot.core import outbox
from incidentbot.logging import logger

_scheduler: BackgroundScheduler | None = None


def _logged(job: Callable) -> Callable[[], None]:
    def run() -> None:
        try:
            job()
        except Exception as error:
            logger.exception("a scheduled job failed", job=job.__name__, error=error)

    return run


def forget_old_state() -> None:
    outbox.clean_up()
    if settings.can_sign_in and find_spec("mcp"):
        from incidentbot.api import oauth

        oauth.clean_up()


def start() -> None:
    global _scheduler
    _scheduler = BackgroundScheduler(timezone=ZoneInfo(settings.options.timezone))
    # Due times are in the database, so nothing is lost when the bot restarts.
    _scheduler.add_job(
        _logged(reminders.send_due), "interval", seconds=30, id="reminders"
    )
    _scheduler.add_job(_logged(forget_old_state), "interval", hours=6, id="clean_up")
    aging = settings.jobs.scrape_for_aging_incidents
    if aging.enabled:
        _scheduler.add_job(
            _logged(reminders.ask_about_aging),
            "interval",
            days=aging.interval_days,
            id="aging",
        )
    _scheduler.start()


def stop() -> None:
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
