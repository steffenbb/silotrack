""" "Did you finish?": films Silo stopped just before the end.

Players often stop during the credits, so Silo keeps the film as "in
progress" at 88-96 %. Home asks once; yes marks it watched in Silo and
records it here, no (or closing the card) never asks about it again.
"""

import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import silo, silo_catalog

logger = logging.getLogger(__name__)

LOW, HIGH = 0.85, 0.97
# Give people the evening to finish it themselves
QUIET = timedelta(hours=6)
TOO_OLD = timedelta(days=30)
CACHE_SECONDS = 10 * 60
SHOWN = 2


def _key(user):
    return f"silo-finish-{user.id}"


def candidates(user):
    """Up to two films to ask about: [{"title": Title, "percent", "entry"}]."""
    from app.models import HomeDismissal

    found = cache.get(_key(user))
    if found is None:
        found = _read(user)
        cache.set(_key(user), found, CACHE_SECONDS)
    closed = set(
        HomeDismissal.objects.filter(user=user, kind="finish").values_list(
            "key", flat=True
        )
    )
    by_id = silo_catalog.get_many(content_id for content_id, _p, _u in found)
    result = []
    for content_id, percent, updated_at in found:
        title = by_id.get(content_id)
        if content_id in closed or title is None:
            continue
        result.append({"title": title, "percent": percent, "updated_at": updated_at})
        if len(result) == SHOWN:
            break
    return result


def _read(user):
    client = silo.client_for(user)
    if client is None:
        return []
    try:
        entries = (
            client.get("/progress", status="in_progress", limit=100).get("items") or []
        )
    except silo.SiloError as error:
        logger.info("Silo progress for %s: %s", user.id, error)
        return []
    now = timezone.now()
    by_id = silo_catalog.get_many(entry.get("media_item_id") for entry in entries)
    found = []
    for entry in entries:
        duration = float(entry.get("duration_seconds") or 0)
        if entry.get("completed") or not duration:
            continue
        share = float(entry.get("position_seconds") or 0) / duration
        updated_at = parse_datetime(entry.get("updated_at") or "")
        if not (LOW <= share < HIGH) or updated_at is None:
            continue
        if not (now - TOO_OLD < updated_at < now - QUIET):
            continue
        title = by_id.get(entry["media_item_id"])
        if title is None or title.media_type != "movie":
            continue
        found.append(
            (entry["media_item_id"], round(share * 100), updated_at.isoformat())
        )
    return found


def confirm(user, content_id):
    """Yes, finished: mark it watched in Silo and record it here."""
    from integrations import silo_sync

    client = silo.client_for(user)
    if client is None:
        return False
    entry = next(
        (c for c in candidates(user) if c["title"].content_id == content_id), None
    )
    watched_at = parse_datetime(entry["updated_at"]) if entry else timezone.now()
    try:
        client.post(f"/watched/{content_id}", {})
    except silo.SiloError as error:
        logger.info("Silo mark watched %s for %s: %s", content_id, user.id, error)
        return False
    silo_sync._record(
        user, client, content_id, {"played": True, "watched_at": watched_at}
    )
    close(user, content_id)
    return True


def close(user, content_id):
    """Don't ask about this film again."""
    from app.models import HomeDismissal

    HomeDismissal.objects.get_or_create(user=user, kind="finish", key=content_id[:120])
    cache.delete(_key(user))
