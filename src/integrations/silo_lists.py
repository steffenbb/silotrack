"""Ratings and the watchlist, kept in step between Silo and SiloTrack.

Ratings go both ways, latest change winning: Silo ratings newer than the
user's bookmark are copied into scores during the sync, and a score changed
here is sent to Silo right away. Silo rates 1-10 in whole steps; a score of
0 or none here removes the Silo rating.

The watchlist: titles on the Silo watchlist are added here as Planning when
they are not tracked yet, planned titles taken off the Silo watchlist are
taken off here, and a title set to Planning here is put on the Silo
watchlist, when the Silo library has it.

Changes that come from Silo carry `_from_silo`, so the save signal does not
send them straight back.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import app
from app.models import TV, MediaTypes, Movie, Sources, Status
from integrations import silo

logger = logging.getLogger(__name__)

# Silo's TMDB-to-content-ID index, shared by a user's pushes for a while
CONTENT_ID_CACHE_SECONDS = 24 * 60 * 60
MISSING_CACHE_SECONDS = 60 * 60

MODELS = {MediaTypes.MOVIE.value: Movie, MediaTypes.TV.value: TV}
SILO_TYPES = {"movie": MediaTypes.MOVIE.value, "series": MediaTypes.TV.value}


def _tracked(user, media_type, tmdb_id):
    """Return the user's newest entry for a TMDB movie or series, or None."""
    return (
        MODELS[media_type]
        .objects.filter(
            user=user,
            item__media_id=str(tmdb_id),
            item__source=Sources.TMDB.value,
            item__media_type=media_type,
        )
        .order_by("-created_at")
        .first()
    )


def _save_from_silo(instance, **fields):
    for field, value in fields.items():
        setattr(instance, field, value)
    # Marks only this save as coming from Silo; later saves are sent as usual
    instance._from_silo = True
    try:
        instance.save()
    finally:
        del instance._from_silo


def pull_ratings(user, client, *, full=False):
    """Copy Silo ratings newer than the bookmark into scores; return counts."""
    counts = {}
    since = None if full else user.silo_ratings_synced_until
    newest = None
    for entry in client.paginate("/ratings"):
        rated_at = parse_datetime(entry.get("rated_at") or "")
        if rated_at and since and rated_at <= since:
            break
        newest = newest or rated_at
        try:
            item = client.item(entry["item_id"])
        except silo.SiloNotFoundError:
            continue
        media_type = SILO_TYPES.get(item.get("type"))
        if not media_type or not item.get("tmdb_id"):
            counts["not a movie or series"] = counts.get("not a movie or series", 0) + 1
            continue
        instance = _tracked(user, media_type, item["tmdb_id"])
        if instance is None:
            counts["not tracked"] = counts.get("not tracked", 0) + 1
            continue
        score = Decimal(entry["rating"])
        if instance.score != score:
            _save_from_silo(instance, score=score)
            counts["rated"] = counts.get("rated", 0) + 1

    if newest and (since is None or newest > since):
        user.silo_ratings_synced_until = newest
        user.save(update_fields=["silo_ratings_synced_until"])
    return counts


UNPLAN_AFTER = timedelta(
    hours=1
)  # a title planned here just now may not be on the Silo watchlist yet


def _unplan_removed(user, client, on_watchlist):
    """Take titles off Planning that were taken off the Silo watchlist; return how many.

    A planned title here goes onto the Silo watchlist (push), so one Silo has
    but not on the watchlist was taken off there. Titles Silo does not have,
    rated titles and ones planned in the last hour stay.
    """
    removed = 0
    since = timezone.now() - UNPLAN_AFTER
    for media_type, model in MODELS.items():
        planned = model.objects.filter(
            user=user,
            status=Status.PLANNING.value,
            item__source=Sources.TMDB.value,
            created_at__lt=since,
        ).select_related("item")
        for entry in planned:
            if (media_type, entry.item.media_id) in on_watchlist or entry.score:
                continue
            if content_id_for(client, media_type, entry.item.media_id) is None:
                continue
            entry._from_silo = True
            entry.delete()
            removed += 1
    if removed:
        logger.info(
            "Took %d titles off Planning for %s: off the Silo watchlist", removed, user
        )
    return removed


def pull_watchlist(user, client):
    """Make Planning follow the Silo watchlist; return counts.

    Silo watchlist titles not tracked here are added as Planning, and planned
    titles taken off the Silo watchlist are taken off here (_unplan_removed).
    """
    counts = {}
    on_watchlist = set()
    complete = True
    try:
        cards = list(client.paginate("/watchlist"))
    except Exception:
        logger.warning("Could not read the Silo watchlist of %s", user, exc_info=True)
        return {"failed": 1}
    for card in cards:
        media_type = SILO_TYPES.get(card.get("type"))
        tmdb_id = card.get("tmdb_id")
        if media_type and not tmdb_id:
            complete = False  # it may be one planned here: take nothing off
        if not media_type or not tmdb_id:
            continue
        on_watchlist.add((media_type, str(tmdb_id)))
        if _tracked(user, media_type, tmdb_id) is not None:
            continue
        try:
            metadata = app.providers.services.get_media_metadata(
                media_type,
                str(tmdb_id),
                Sources.TMDB.value,
            )
        except Exception:  # noqa: BLE001
            logger.warning("No TMDB metadata for watchlist title %s", tmdb_id)
            counts["failed"] = counts.get("failed", 0) + 1
            continue
        item, _ = app.models.Item.objects.get_or_create(
            media_id=str(tmdb_id),
            source=Sources.TMDB.value,
            media_type=media_type,
            defaults={"title": metadata["title"], "image": metadata["image"]},
        )
        instance = MODELS[media_type](
            item=item, user=user, status=Status.PLANNING.value
        )
        _save_from_silo(instance)
        counts["planned"] = counts.get("planned", 0) + 1
    if complete:
        removed = _unplan_removed(user, client, on_watchlist)
        if removed:
            counts["unplanned"] = removed
    return counts


def pull(user, *, full=False, watchlist=True):
    """Pull ratings (and, with watchlist=True, the watchlist) for a user."""
    client = silo.client_for(user)
    if client is None:
        return {}
    counts = {}
    if user.silo_sync_ratings:
        counts |= pull_ratings(user, client, full=full)
    if watchlist and user.silo_sync_watchlist:
        counts |= pull_watchlist(user, client)
    return counts


def content_id_for(client, media_type, tmdb_id, user=None):
    """Return the Silo content ID of a TMDB movie or series, or None.

    Checks the local Silo catalog index first (0 Silo calls). When the user's
    catalog is indexed and the title is absent, returns None immediately.
    Otherwise falls back to cached direct ID lookups against Silo.
    Accepts either a SiloClient or a User as the first argument.
    """
    from integrations import silo_catalog

    if (
        user is None
        and not isinstance(client, silo.SiloClient)
        and getattr(client, "is_authenticated", False)
        and hasattr(client, "silo_profile_id")
    ):
        user = client
        client = None
    elif user is None:
        user = getattr(client, "user", None)

    if user is not None:
        indexed = silo_catalog.find(user, media_type, tmdb_id)
        if indexed is not None:
            return indexed.content_id
        if silo_catalog.has_index(user):
            return None

    key = f"silo-content-id-{media_type}-{tmdb_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached or None

    if client is None and user is not None:
        client = silo.client_for(user)
    if client is None:
        return None

    content_id = None
    for candidate in _candidate_ids(media_type, tmdb_id):
        try:
            client.item(candidate)
        except silo.SiloNotFoundError:
            continue
        content_id = candidate
        break
    # Titles can be added to Silo later, so a miss is remembered for less long
    cache.set(
        key,
        content_id or "",
        CONTENT_ID_CACHE_SECONDS if content_id else MISSING_CACHE_SECONDS,
    )
    return content_id


def _candidate_ids(media_type, tmdb_id):
    if media_type == MediaTypes.MOVIE.value:
        return [f"movie-tmdb-{tmdb_id}"]
    candidates = []
    try:
        tvdb_id = app.providers.tmdb.tv(str(tmdb_id)).get("tvdb_id")
    except Exception:  # noqa: BLE001
        logger.warning("No TMDB metadata for series %s", tmdb_id)
        tvdb_id = None
    if tvdb_id:
        candidates.append(f"series-tvdb-{tvdb_id}")
    candidates.append(f"series-tmdb-{tmdb_id}")
    return candidates


def push(user, media_type, tmdb_id):
    """Send the current score and Planning status of a title to Silo."""
    client = silo.client_for(user)
    if client is None:
        return "not connected"
    instance = _tracked(user, media_type, tmdb_id)
    if instance is None:
        return "not tracked"
    content_id = content_id_for(client, media_type, tmdb_id)
    if content_id is None:
        return "not in Silo"

    done = []
    if user.silo_sync_ratings:
        if instance.score:
            rating = max(1, min(10, round(instance.score)))
            client.put(f"/ratings/{content_id}", {"rating": rating})
            done.append("rated")
        else:
            client.delete(f"/ratings/{content_id}")
            done.append("unrated")
    if user.silo_sync_watchlist and instance.status == Status.PLANNING.value:
        client.put(f"/watchlist/{content_id}")
        done.append("watchlisted")
    return ",".join(done) or "nothing"


@receiver(post_save, sender=Movie)
@receiver(post_save, sender=TV)
def send_changes_to_silo(sender, instance, created, **kwargs):  # noqa: ARG001
    """Queue a push when a score or the Planning status changes here."""
    if getattr(instance, "_from_silo", False):
        return
    user = instance.user
    if not (user.silo_api_key and user.silo_profile_id):
        return
    if instance.item.source != Sources.TMDB.value:
        return
    score_changed = user.silo_sync_ratings and (
        (created and instance.score) or instance.tracker.has_changed("score")
    )
    planned = (
        user.silo_sync_watchlist
        and instance.status == Status.PLANNING.value
        and (created or instance.tracker.has_changed("status"))
    )
    if not (score_changed or planned):
        return

    from django.db import transaction

    from integrations import tasks

    media_type = instance.item.media_type
    tmdb_id = instance.item.media_id
    transaction.on_commit(
        lambda: tasks.silo_push_title.delay(user.id, media_type, tmdb_id),
    )
