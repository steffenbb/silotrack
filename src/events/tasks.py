import logging
import uuid

from celery import shared_task
from django.core.cache import cache

from events import notifications
from events.calendar.main import fetch_releases

logger = logging.getLogger(__name__)


# A full reload holds this lock, so only one runs at a time for everyone
# (or per user). The lease is renewed after every saved chunk, so a job
# killed by a restart frees it within LOCK_SECONDS.
FULL_RELOAD_LOCK = "calendar-reload-all"
LOCK_SECONDS = 15 * 60


def _user_lock(user):
    return f"calendar-reload-user-{user.id}"


@shared_task(name="Reload calendar")
def reload_calendar(user=None, items_to_process=None):
    """Refresh the calendar with latest dates for all users (or one, or items)."""
    if items_to_process:
        # A few titles that just changed: quick, may run alongside anything
        return fetch_releases(user=user, items_to_process=items_to_process)

    if cache.get(FULL_RELOAD_LOCK):
        logger.info("A calendar reload for all users is running; skipping")
        return "Skipped: a calendar reload for all users is already running."
    lock = _user_lock(user) if user else FULL_RELOAD_LOCK
    token = uuid.uuid4().hex
    if not cache.add(lock, token, LOCK_SECONDS):
        logger.info("A calendar reload for the same users is running; skipping")
        return "Skipped: the same calendar reload is already running."

    def renew():
        cache.set(lock, token, LOCK_SECONDS)

    try:
        if user:
            logger.info("Reloading calendar for user: %s", user.username)
        else:
            logger.info("Reloading calendar for all users")
        return fetch_releases(user=user, on_chunk=renew)
    finally:
        if cache.get(lock) == token:
            cache.delete(lock)


@shared_task(name="Send release notifications")
def send_release_notifications():
    """Send notifications for recently released media."""
    logger.info("Starting recent release notification task")

    return notifications.send_releases()


@shared_task(name="Send daily digest")
def send_daily_digest_notifications():
    """Send daily digest of today's releases."""
    logger.info("Starting daily digest task")

    return notifications.send_daily_digest()
