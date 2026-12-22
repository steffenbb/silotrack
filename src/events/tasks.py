import logging
import uuid

from celery import shared_task
from django.contrib.auth import get_user_model
from django.core.cache import cache

from app.models import Item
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
def reload_calendar(user=None, items_to_process=None, *, user_id=None, item_ids=None):
    """Refresh the calendar with latest dates for all users (or one, or items)."""
    if user is None and user_id is not None:
        user = get_user_model().objects.filter(id=user_id).first()
        if user is None:
            logger.info("Skipping calendar reload for unknown user_id=%s", user_id)
            return "Skipped: user not found."
    elif isinstance(user, int):
        user = get_user_model().objects.filter(id=user).first()
        if user is None:
            return "Skipped: user not found."

    if items_to_process is None and item_ids is not None:
        items_by_id = Item.objects.in_bulk(item_ids)
        items_to_process = [items_by_id[i] for i in item_ids if i in items_by_id]
        if not items_to_process:
            return "No items to process"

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
