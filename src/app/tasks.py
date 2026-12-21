import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from app.models import UserMessage
from integrations import memory_guard

logger = logging.getLogger(__name__)


@shared_task(name="Cleanup user messages")
def cleanup_user_messages():
    """Delete shown user messages older than the configured retention window."""
    cutoff = timezone.now() - timedelta(days=settings.USER_MESSAGE_RETENTION_DAYS)
    deleted_count, _ = UserMessage.objects.filter(
        shown_at__isnull=False,
        shown_at__lt=cutoff,
    ).delete()

    logger.info("Deleted %s old shown user messages.", deleted_count)

    return deleted_count


@shared_task(name="Silo: not interested")
def not_interested_to_silo(user_id, media_type, tmdb_id, marked):
    """Set or clear a title's Not interested mark in the user's Silo."""
    from django.contrib.auth import get_user_model  # noqa: PLC0415

    from app import not_interested  # noqa: PLC0415

    user = get_user_model().objects.filter(id=user_id).first()
    if user is None:
        return False
    return not_interested.push_to_silo(user, media_type, tmdb_id, marked=marked)


WARM_ASK_EVERY = 10 * 60  # Home asks for a first snapshot at most this often per user
WARM_ACTIVE_SECONDS = 14 * 24 * 60 * 60  # users seen on Home this recently get snapshots
WARM_ACTIVE_KEY = "opdag-warm-active"


def ask_warm_discover(user):
    """From Home: note the user as active, and have a first Opdag snapshot made if they have none.

    Later snapshots are only made every hour (refresh_opdag), never
    because of something the user did (app.opdag_snapshot).
    """
    from django.conf import settings  # noqa: PLC0415
    from django.core.cache import cache  # noqa: PLC0415

    import time  # noqa: PLC0415

    from app import opdag_snapshot  # noqa: PLC0415

    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return  # tests: not on every Home visit
    seen = cache.get(WARM_ACTIVE_KEY) or {}
    now = time.time()
    if now - seen.get(user.id, 0) > 60 * 60:  # noqa: PLR2004 - written at most hourly per user
        seen = {uid: at for uid, at in seen.items() if now - at < WARM_ACTIVE_SECONDS}
        seen[user.id] = now
        cache.set(WARM_ACTIVE_KEY, seen, WARM_ACTIVE_SECONDS)
    if not opdag_snapshot.has_snapshot(user) and cache.add(f"opdag-warm-asked-{user.id}", "1", WARM_ASK_EVERY):
        warm_discover.delay([user.id])


@shared_task(name="Opdag: warm rows")
def warm_discover(user_ids):
    """Make users' Opdag snapshots, rows included, so the page shows them at once.

    One user at a time, in page order; the catalog is let go afterwards so
    the worker gives its memory back.
    """
    from django.conf import settings  # noqa: PLC0415
    from django.contrib.auth import get_user_model  # noqa: PLC0415
    from django.core.cache import cache  # noqa: PLC0415
    from django.utils import translation  # noqa: PLC0415

    from app import opdag_snapshot, views_discover  # noqa: PLC0415
    from integrations import catalog_store, silo_catalog  # noqa: PLC0415

    done = 0
    try:
        for user in get_user_model().objects.filter(id__in=user_ids):
            lock = f"opdag-warming-{user.id}"
            if not cache.add(lock, "1", 15 * 60) or not silo_catalog.has_index(user):
                continue
            language = user.language if user.language != "auto" else (user.browser_language or settings.LANGUAGE_CODE)
            try:
                with translation.override(language):
                    done += opdag_snapshot.refresh(user, views_discover.WARM_ORDER)
            except Exception:
                logger.warning("Could not make the Opdag snapshot of user %s", user.id, exc_info=True)
            finally:
                cache.delete(lock)
    finally:
        if not getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
            catalog_store.release()
    return done


@shared_task(name="Opdag: refresh after a change")
def refresh_opdag_user(user_id):
    """A user's snapshot, made again after they rated or watched (app.opdag_snapshot.note_change)."""
    from django.core.cache import cache  # noqa: PLC0415

    from app import opdag_snapshot  # noqa: PLC0415

    wait = opdag_snapshot.wait_before_refresh(user_id)
    if wait > 5:  # noqa: PLR2004 - changed again meanwhile, or made too lately: later
        refresh_opdag_user.apply_async([user_id], countdown=int(wait) + 1)
        return f"again in {int(wait)} s"
    cache.delete(opdag_snapshot.QUEUED_KEY.format(user_id=user_id))
    return warm_discover([user_id])


@shared_task(name="Opdag: refresh snapshots")
@memory_guard.heavy()
def refresh_opdag():
    """Every hour: new Opdag snapshots for every recently active user, then the Silo rows."""
    from app import opdag_snapshot  # noqa: PLC0415

    users = opdag_snapshot.active_user_ids()
    result = {"users": len(users), "rows": warm_discover(users)}
    # Silo's rows follow at once, from the same fresh taste (and the same hour's theme order)
    from integrations import tasks as integration_tasks  # noqa: PLC0415

    integration_tasks.silo_collections_for_you.delay()
    return result


@shared_task(name="Opdag: collections")
def discover_collections(user_id):
    """Work out the film collections a user is part way through."""
    from django.contrib.auth import get_user_model  # noqa: PLC0415
    from django.core.cache import cache  # noqa: PLC0415

    from app import discover  # noqa: PLC0415

    lock = f"discover-collections-building-{user_id}"
    if not cache.add(lock, "1", 10 * 60):
        return "already running"
    try:
        user = get_user_model().objects.filter(id=user_id).first()
        if user is None:
            return "no user"
        return len(discover.build_collections(user))
    finally:
        cache.delete(lock)


@shared_task(name="Taste model: build")
def taste_model_build():
    """Build the catalog file, which holds the taste model (kept for queued jobs)."""
    from integrations import catalog_store  # noqa: PLC0415

    return catalog_store.build()
