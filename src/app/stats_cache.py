"""Keep a user's Statistik numbers for a while, until their media changes.

The numbers are built from every title and episode the user tracked, which
took ~0.7 s on each visit. They are kept per user, date range and language
for STATS_SECONDS, and forgotten as soon as one of the user's titles or
episodes is saved or deleted. Bulk imports skip those signals, so after one
the numbers can be up to STATS_SECONDS old.
"""

import uuid

from django.core.cache import cache
from django.db.models.signals import post_delete, post_save
from django.utils import translation

STATS_SECONDS = 10 * 60


def _version_key(user_id):
    return f"stats-version-{user_id}"


def forget(user_id):
    """Make the user's kept numbers stale.

    A random version, not a counter: a counter could repeat after the cache
    is cleared and bring old numbers back.
    """
    if user_id is None:
        return
    cache.set(_version_key(user_id), uuid.uuid4().hex, None)


def key(user, query):
    """Cache key for the numbers of one user, range (the query) and language."""
    version = cache.get(_version_key(user.id))
    if version is None:
        version = uuid.uuid4().hex
        cache.set(_version_key(user.id), version, None)
    joined = user.date_joined.timestamp() if user.date_joined else 0
    return f"stats:{user.id}:{joined}:{version}:{translation.get_language()}:{query}"


def _user_id(instance):
    user_id = getattr(instance, "user_id", None)
    if user_id is not None:
        return user_id
    # An episode belongs to a season; use it only if it is already loaded,
    # so saving many episodes costs no extra queries
    season = instance._state.fields_cache.get("related_season")
    return getattr(season, "user_id", None)


def _changed(sender, instance, **kwargs):  # noqa: ARG001
    from app import opdag_snapshot

    user_id = _user_id(instance)
    forget(user_id)
    opdag_snapshot.note_change(user_id)


def connect():
    """Forget a user's numbers whenever one of their titles changes."""
    from app.models import Episode, Media

    for model in [Episode, *Media.__subclasses__()]:
        for sub in [model, *model.__subclasses__()]:
            post_save.connect(
                _changed, sender=sub, dispatch_uid=f"stats-{sub.__name__}-save"
            )
            post_delete.connect(
                _changed, sender=sub, dispatch_uid=f"stats-{sub.__name__}-del"
            )
