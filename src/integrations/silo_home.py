"""Home page rows built from Silo and SiloTrack data.

- New episodes: series the user follows where Silo has the next episode.
- Rate it: titles the user finished lately and has not rated yet.
- Popular on SiloTrack: what SiloTrack users watched this week, as
  counts only (never who).
- Because you watched: TMDB recommendations for the user's recent
  favourites, only titles Silo has and the user has not tracked. Built by a
  background job, since it takes dozens of Silo lookups.
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Max
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import pgettext_lazy

from app.models import TV, Episode, MediaTypes, Movie, Status
from integrations import silo, silo_catalog, silo_lists, silo_title

logger = logging.getLogger(__name__)

NEW_EPISODES_CACHE = 20 * 60
NEW_EPISODES_KEEP = 24 * 60 * 60
NEW_EPISODES_THREADS = 6
NEW_EPISODES_LOOKBACK = timedelta(days=120)
NEW_EPISODES_SERIES = 15
NEW_EPISODES_SHOWN = 10

RATE_LOOKBACK = timedelta(days=10)
RATE_SHOWN = 3
RATE_SKIP_SECONDS = 180 * 24 * 60 * 60

POPULAR_CACHE = 30 * 60
POPULAR_WINDOW = timedelta(days=7)
POPULAR_SHOWN = 12

BECAUSE_CACHE = 2 * 60 * 60
BECAUSE_LOOKBACK = timedelta(days=90)
BECAUSE_SEEDS = 2
BECAUSE_POOL = 6
LOW_SCORE = 6
BECAUSE_CHECKED = 20
BECAUSE_SHOWN = 12
GOOD_SCORE = 7


def _details_url(item):
    return reverse(
        "media_details",
        args=[item.source, item.media_type, item.media_id, slugify(item.title) or "-"],
    )


def _absolute(url):
    if url and url.startswith("/"):
        return f"{settings.SILO_URL}{url}"
    return url or ""


def _new_episodes_key(user_id):
    return f"silo-new-episodes-{user_id}"


def new_episodes_building_key(user_id):
    """Set while the row is rebuilt in the background, so it runs once."""
    return f"silo-new-episodes-building-{user_id}"


def new_episodes(user):
    """Series the user follows with an unwatched next episode in Silo.

    The row is kept for a day: after NEW_EPISODES_CACHE it is still shown at
    once while a background task builds it again, so nobody waits for Silo.
    """
    if silo.client_for(user) is None:
        return []
    saved = cache.get(_new_episodes_key(user.id))
    if saved is None:
        return build_new_episodes(user)
    if time.time() - saved["at"] >= NEW_EPISODES_CACHE:
        from integrations import tasks

        if cache.add(new_episodes_building_key(user.id), "1", 5 * 60):
            tasks.silo_refresh_new_episodes.delay(user.id)
    return saved["cards"]


def _thread_client(client):
    """A client of its own for a worker thread (its item memory is not shared)."""
    if isinstance(client, silo.SiloClient):
        return silo.SiloClient(client.api_key, client.profile_id, user=client.user)
    return client


def _new_episode_card(client, tv, last):
    """One series' card, or None. Only calls Silo, so it can run in a thread."""
    try:
        content_id = silo_lists.content_id_for(
            client,
            MediaTypes.TV.value,
            tv.item.media_id,
        )
        if not content_id:
            return None
        item = client.item(content_id)
        unplayed = (item.get("user_state") or {}).get("unplayed_count") or 0
        if not unplayed or not last:
            return None
        upcoming = silo_title.next_episode(client, content_id, last)
    except silo.SiloError as error:
        logger.info("New episodes for %s: %s", tv.item.title, error)
        return None
    if not upcoming:
        return None
    return {
        "title": tv.item.title,
        "poster_url": _absolute(item.get("poster_url")) or tv.item.image,
        "season": upcoming["season_number"],
        "episode": upcoming.get("episode_number"),
        "episode_title": upcoming.get("title") or "",
        "unplayed": unplayed,
        "watch_url": f"{settings.SILO_URL}/watch/"
        f"{upcoming.get('content_id') or upcoming.get('id')}",
    }


def build_new_episodes(user):
    """Ask Silo about the series watched lately, several at a time, and keep it."""
    client = silo.client_for(user)
    if client is None:
        return []
    since = timezone.now() - NEW_EPISODES_LOOKBACK
    recent = (
        Episode.objects.filter(
            related_season__user=user,
            end_date__gte=since,
        )
        .values("related_season__related_tv")
        .annotate(last=Max("end_date"))
        .order_by("-last")[:NEW_EPISODES_SERIES]
    )
    tv_ids = [row["related_season__related_tv"] for row in recent]
    tvs = {tv.id: tv for tv in TV.objects.filter(id__in=tv_ids).select_related("item")}
    # The database is read here; the threads below only talk to Silo
    jobs = [
        (tvs[tv_id], silo_title.last_watched_episode(user, tvs[tv_id].item.media_id))
        for tv_id in tv_ids
        if tv_id in tvs and tvs[tv_id].item.source == "tmdb"
    ]
    with ThreadPoolExecutor(max_workers=NEW_EPISODES_THREADS) as pool:
        found = list(
            pool.map(lambda job: _new_episode_card(_thread_client(client), *job), jobs),
        )
    cards = [card for card in found if card][:NEW_EPISODES_SHOWN]
    cache.set(
        _new_episodes_key(user.id),
        {"at": time.time(), "cards": cards},
        NEW_EPISODES_KEEP,
    )
    return cards


def _skipped_key(user):
    return f"rate-skipped-{user.id}"


def skip_rating(user, media_type, media_pk):
    """Stop asking about a title."""
    skipped = cache.get(_skipped_key(user)) or set()
    skipped.add(f"{media_type}:{media_pk}")
    cache.set(_skipped_key(user), skipped, RATE_SKIP_SECONDS)


def rating_prompts(user):
    """Movies and series finished lately that the user has not rated.

    One card per title: a rewatch is a play of its own, so a title watched
    twice would otherwise ask twice. A title is left out when any of its
    plays has a score or was skipped, so rating or skipping the latest play
    does not bring an older one up.
    """
    since = timezone.now() - RATE_LOOKBACK
    skipped = cache.get(_skipped_key(user)) or set()
    prompts = []
    for media_type, model, kind in (("movie", Movie, "filmen"), ("tv", TV, "serien")):
        plays = model.objects.filter(user=user)
        done_items = set(
            plays.filter(score__isnull=False).values_list("item_id", flat=True),
        )
        done_items |= {
            item_id
            for pk, item_id in plays.values_list("pk", "item_id")
            if f"{media_type}:{pk}" in skipped
        }
        for media, when in _recently_finished(user, model, since):
            if media.item_id in done_items:
                continue
            done_items.add(media.item_id)  # the latest play only
            prompts.append(
                {
                    "media_type": media_type,
                    "pk": media.pk,
                    "title": media.item.title,
                    "image": media.item.image,
                    "kind": kind,
                    "when": when,
                },
            )
    prompts.sort(key=lambda p: p["when"], reverse=True)
    return prompts[:RATE_SHOWN]


def _recently_finished(user, model, since):
    """(play, finished at) for movies or series finished lately, newest first."""
    if model is Movie:
        movies = (
            Movie.objects.filter(
                user=user,
                status=Status.COMPLETED.value,
                end_date__gte=since,
                score__isnull=True,
            )
            .select_related("item")
            .order_by("-end_date")[:20]
        )
        return [(movie, movie.end_date) for movie in movies]
    # Series with a season finished lately: its latest episode was watched
    # in the window and the season is now completed
    recent = (
        Episode.objects.filter(
            related_season__user=user,
            related_season__status=Status.COMPLETED.value,
            related_season__related_tv__score__isnull=True,
            end_date__gte=since,
        )
        .values("related_season__related_tv")
        .annotate(last=Max("end_date"))
        .order_by("-last")[:20]
    )
    tvs = TV.objects.select_related("item").in_bulk(
        [row["related_season__related_tv"] for row in recent],
    )
    return [
        (tvs[row["related_season__related_tv"]], row["last"])
        for row in recent
        if row["related_season__related_tv"] in tvs
    ]


def rate(user, media_type, media_pk, score):
    """Save the user's 1-10 score; the Silo sync sends it on to Silo."""
    model = Movie if media_type == "movie" else TV
    media = model.objects.filter(user=user, pk=media_pk).first()
    if media is None:
        return None
    media.score = score
    media.save()
    return media


def popular(limit=POPULAR_SHOWN):
    """What SiloTrack users watched most this week: counts, never who."""
    cached = cache.get(f"popular-on-silotrack-2-{limit}")
    if cached is not None:
        return cached
    since = timezone.now() - POPULAR_WINDOW
    scores = {}

    movies = (
        Movie.objects.filter(end_date__gte=since)
        .values("item")
        .annotate(viewers=Count("user", distinct=True), plays=Count("id"))
    )
    for row in movies:
        scores[("movie", row["item"])] = (row["viewers"], row["plays"])

    episodes = (
        Episode.objects.filter(end_date__gte=since)
        .values("related_season__related_tv__item")
        .annotate(
            viewers=Count("related_season__user", distinct=True),
            plays=Count("id"),
        )
    )
    for row in episodes:
        scores[("tv", row["related_season__related_tv__item"])] = (
            row["viewers"],
            row["plays"],
        )

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    from app.models import Item

    items = Item.objects.in_bulk([item_id for (_kind, item_id), _v in ranked])
    rows = []
    for (kind, item_id), (viewers, plays) in ranked:
        item = items.get(item_id)
        if item is None:
            continue
        rows.append(
            {
                "title": item.title,
                "image": item.image,
                "url": _details_url(item),
                "source": item.source,
                "media_type": kind,
                "media_id": item.media_id,
                "viewers": viewers,
                "plays": plays,
                "kind": pgettext_lazy("media kind", "film")
                if kind == "movie"
                else pgettext_lazy("media kind", "serie"),
            },
        )
    cache.set(f"popular-on-silotrack-2-{limit}", rows, POPULAR_CACHE)
    return rows


def _because_key(user):
    return f"silo-because-3-{user.id}"  # 2: only titles with a poster; 3: fresh once after the taste check


def because_you_watched(user):
    """Cached rows for the user, or None while the job has not built them."""
    return cache.get(_because_key(user))


def because_building_key(user_id):
    """Cache key held while the job builds the user's rows."""
    return f"silo-because-building-{user_id}"


def _seeds(user):
    """Titles to base rows on: (media_type, tmdb_id, title), best first.

    Well rated recent watches and the user's taste picks; titles they rated
    low never count. The order turns a little each day, so the rows change.
    """
    from app.models import TastePick

    since = timezone.now() - BECAUSE_LOOKBACK
    candidates = []
    for movie in (
        Movie.objects.filter(user=user, end_date__gte=since, item__source="tmdb")
        .select_related("item")
        .order_by("-end_date")[:30]
    ):
        candidates.append(
            (
                movie.score,
                movie.end_date,
                MediaTypes.MOVIE.value,
                movie.item.media_id,
                movie.item.title,
            )
        )
    recent = (
        Episode.objects.filter(related_season__user=user, end_date__gte=since)
        .values("related_season__related_tv")
        .annotate(last=Max("end_date"))
        .order_by("-last")[:20]
    )
    tvs = TV.objects.select_related("item").in_bulk(
        [row["related_season__related_tv"] for row in recent],
    )
    for row in recent:
        tv = tvs.get(row["related_season__related_tv"])
        if tv and tv.item.source == "tmdb":
            candidates.append(
                (
                    tv.score,
                    row["last"],
                    MediaTypes.TV.value,
                    tv.item.media_id,
                    tv.item.title,
                )
            )
    for pick in TastePick.objects.filter(user=user).order_by("-created_at")[:10]:
        candidates.append(
            (8, pick.created_at, pick.media_type, pick.tmdb_id, pick.title)
        )

    def weight(candidate):
        score, when, *_rest = candidate
        days = max(0, (timezone.now() - when).days)
        rated = float(score) if score is not None else 6.5
        return rated * 2 - days / 15

    candidates = [c for c in candidates if c[0] is None or float(c[0]) >= LOW_SCORE]
    candidates.sort(key=weight, reverse=True)
    unique = []
    for _score, _when, media_type, tmdb_id, title in candidates:
        key = (media_type, str(tmdb_id))
        if key not in {(m, t) for m, t, _ in unique}:
            unique.append((media_type, str(tmdb_id), title))
    # The best few, turned by the day
    best = unique[:BECAUSE_POOL]
    if best:
        turn = timezone.localdate().toordinal() % len(best)
        best = best[turn:] + best[:turn]
    return best[:BECAUSE_SEEDS]


def build_because_you_watched(user):
    """Work out and cache the rows; return them.

    The suggestions come from the user's Silo titles (integrations.
    silo_catalog), so everything shown can be played at once and skips
    what they saw, planned away or marked "Ikke interesseret".
    """
    from app import discover
    from app.providers import services

    if not silo_catalog.has_index(user):
        return []
    rows = []
    shown = set()
    for media_type, tmdb_id, title in _seeds(user):
        try:
            metadata = services.get_media_metadata(media_type, tmdb_id, "tmdb")
        except Exception as error:  # noqa: BLE001
            logger.info("No TMDB recommendations for %s: %s", title, error)
            continue
        recommendations = [
            {"media_type": media_type, "media_id": rec.get("media_id")}
            for rec in (metadata.get("related") or {}).get("recommendations") or []
        ]
        cards = [
            card
            for card in discover.more_like_this(
                user, media_type, tmdb_id, recommendations, limit=BECAUSE_SHOWN + 6
            )
            # Titles not yet filled in from TMDB have no poster yet
            if card.title.content_id not in shown
            and not card.planned
            and card.title.image
        ][:BECAUSE_SHOWN]
        shown |= {card.title.content_id for card in cards}
        if len(cards) >= 3:
            seed_url = reverse(
                "media_details",
                args=["tmdb", media_type, tmdb_id, slugify(title) or "-"],
            )
            rows.append({"seed": title, "seed_url": seed_url, "cards": cards})
    cache.set(_because_key(user), rows, BECAUSE_CACHE)
    return rows
