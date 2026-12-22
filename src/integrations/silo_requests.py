"""Requests follow-through: a filled request lands on Planlagt.

Silo pushes "Dit ønske er klar" itself; this makes the title wait on
Planlagt here (and so on the Silo watchlist, through the list sync), so
the user finds it again. Each request is handled once.
"""

import logging
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import silo

logger = logging.getLogger(__name__)

READY = {"available", "completed", "partially_available"}
# Older requests were from before this existed
RECENT = timedelta(days=60)
KIND = "request-filled"


def follow_up(user):
    """Put the user's newly filled requests on Planlagt; return how many."""
    from app import discover
    from app.models import TV, HomeDismissal, Movie

    client = silo.client_for(user)
    if client is None:
        return 0
    try:
        items = client.requests_mine()
    except silo.SiloError as error:
        logger.info("Silo requests for %s: %s", user.id, error)
        return 0
    handled = set(
        HomeDismissal.objects.filter(user=user, kind=KIND).values_list("key", flat=True)
    )
    oldest = timezone.now() - RECENT
    planned = 0
    for item in items:
        state = item.get("state") or item.get("outcome") or item.get("status") or ""
        media_type = "movie" if item.get("media_type") == "movie" else "tv"
        tmdb_id = str(item.get("tmdb_id") or "")
        key = f"{media_type}-{tmdb_id}"
        if state not in READY or not tmdb_id.isdigit() or key in handled:
            continue
        created = parse_datetime(item.get("created_at") or "")
        HomeDismissal.objects.get_or_create(user=user, kind=KIND, key=key)
        if created and created < oldest:
            continue
        model = Movie if media_type == "movie" else TV
        if model.objects.filter(
            user=user, item__source="tmdb", item__media_id=tmdb_id
        ).exists():
            continue
        if discover.plan(user, media_type, tmdb_id):
            planned += 1
    return planned
