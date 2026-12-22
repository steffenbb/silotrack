"""New seasons in Silo of series the user has finished.

Once a day each connected user's finished series are compared with Silo:
when Silo has a season beyond the last one the user watched, Home shows a
card and, if Silo got it since the last check, a push goes out.

The very first check of a series only notes what Silo has (and shows the
card when a newer season is already there), so nobody gets a burst of
pushes for seasons that came long ago.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.text import slugify
from django.utils.translation import gettext as _

from app.models import TV, Episode, MediaTypes, Season, Status
from integrations import silo, silo_lists

logger = logging.getLogger(__name__)

# Shared between users: a series' seasons in Silo change rarely
SEASONS_CACHE = 23 * 60 * 60
THREADS = 2
SHOWN = 10


def _seasons_key(content_id):
    return f"silo-season-count-{content_id}"


def _client_for_thread(client):
    if isinstance(client, silo.SiloClient):
        return silo.SiloClient(client.api_key, client.profile_id, user=client.user)
    return client


def silo_highest_season(client, tmdb_id):
    """The highest regular season Silo has of a TMDB series, or None.

    Only talks to Silo and the cache, so it can run in a thread.
    """
    try:
        content_id = silo_lists.content_id_for(client, MediaTypes.TV.value, tmdb_id)
        if not content_id:
            return None
        key = _seasons_key(content_id)
        highest = cache.get(key)
        if highest is None:
            numbers = [
                int(season.get("season_number") or 0)
                for season in client.seasons(content_id)
                if season.get("episode_count", 1)
            ]
            highest = max([n for n in numbers if n > 0], default=0)
            cache.set(key, highest, SEASONS_CACHE)
    except silo.SiloError as error:
        logger.info("Seasons in Silo for tmdb %s: %s", tmdb_id, error)
        return None
    return highest or None


def watched_highest_season(tv):
    """The last regular season the user watched an episode of, or finished."""
    watched = Episode.objects.filter(
        related_season__related_tv=tv, related_season__item__season_number__gt=0
    ).aggregate(highest=Max("related_season__item__season_number"))["highest"]
    if watched:
        return watched
    return Season.objects.filter(
        related_tv=tv,
        status=Status.COMPLETED.value,
        item__season_number__gt=0,
    ).aggregate(highest=Max("item__season_number"))["highest"]


def check_user(user):
    """Compare the user's finished series with Silo; return the new alerts.

    Pushes go out for seasons Silo got since the last check.
    """
    # Imported here: users.models imports integrations at import time
    from integrations import silo_catalog
    from users.models import NewSeasonAlert

    if silo.is_rate_limited():
        return []
    client = silo.client_for(user)
    if client is None:
        return []
    tvs = list(
        TV.objects.filter(
            user=user,
            status=Status.COMPLETED.value,
            item__source="tmdb",
        ).select_related("item"),
    )
    # The database and local catalog are read/warmed here; the threads only talk to Silo
    watched = {tv.id: watched_highest_season(tv) for tv in tvs}
    tvs = [tv for tv in tvs if watched[tv.id]]
    if not tvs:
        return []
    silo_catalog.has_index(user)
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        in_silo = list(
            pool.map(
                lambda tv: silo_highest_season(
                    _client_for_thread(client), tv.item.media_id
                ),
                tvs,
            ),
        )
    rows = {
        row.item_id: row
        for row in NewSeasonAlert.objects.filter(
            user=user, item__in=[tv.item for tv in tvs]
        )
    }
    fresh = []
    now = timezone.now()
    for tv, highest in zip(tvs, in_silo, strict=True):
        if not highest:
            continue
        last = watched[tv.id]
        row = rows.get(tv.item_id)
        newer = highest > last
        if row is None:
            NewSeasonAlert.objects.create(
                user=user,
                item=tv.item,
                seen_season=highest,
                season=last + 1 if newer else None,
                alerted_at=now if newer else None,
            )
            continue
        if newer and highest > row.seen_season:
            row.season = last + 1
            row.alerted_at = now
            row.dismissed = False
            fresh.append(row)
        elif not newer:
            row.season = None
        row.seen_season = highest
        row.save()
    if fresh:
        _push(user, fresh)
    return fresh


def _details_url(item):
    return reverse(
        "media_details",
        args=[item.source, item.media_type, item.media_id, slugify(item.title) or "-"],
    )


def _push(user, rows):
    from users import push

    with translation.override(user.ui_language):
        if len(rows) == 1:
            row = rows[0]
            title = _("New season in Silo")
            body = _("%(title)s season %(season)s is ready to watch.") % {
                "title": row.item.title,
                "season": row.season,
            }
            url = _details_url(row.item)
        else:
            title = _("New seasons in Silo")
            body = ", ".join(row.item.title for row in rows[:4])
            url = "/"
        push.notify(user, "episodes", title, body, url)


def alerts(user):
    """The Home card's series: a new season waiting, not closed, still finished."""
    # Imported here: users.models imports integrations at import time
    from users.models import NewSeasonAlert

    rows = (
        NewSeasonAlert.objects.filter(user=user, season__isnull=False, dismissed=False)
        .select_related("item")
        .order_by("-alerted_at")
    )
    finished = set(
        TV.objects.filter(
            user=user,
            status=Status.COMPLETED.value,
            item__in=[row.item for row in rows],
        ).values_list("item_id", flat=True),
    )
    return [
        {"row": row, "url": _details_url(row.item)}
        for row in rows
        if row.item_id in finished
    ][:SHOWN]


def dismiss(user, alert_id):
    """Close one card; it comes back only for a later season."""
    # Imported here: users.models imports integrations at import time
    from users.models import NewSeasonAlert

    NewSeasonAlert.objects.filter(user=user, id=alert_id).update(dismissed=True)
