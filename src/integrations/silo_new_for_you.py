"""New on Silo for you: titles Silo added lately that match the user's taste.

Silo's "recently added" list is per user: only the libraries the user can
see, without what they have already watched or marked "Not interested".
Each title is scored by how well its genres match the genres of what the
user has watched in Silo, with SiloTrack's own scores counting extra.
Titles the user already tracks in SiloTrack are left out.

Genres are compared in Silo's own names on both sides, so it works whatever
language TMDB answers SiloTrack in.
"""

import html
import logging
import math
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.text import format_lazy, slugify
from django.utils.translation import pgettext_lazy

from app.models import TV, MediaTypes, Movie
from integrations import silo

logger = logging.getLogger(__name__)

TASTE_CACHE = 12 * 60 * 60
CARDS_CACHE = 3 * 60 * 60
FAILED_CACHE = 10 * 60
HISTORY_CARDS = 300
RECENT_LIMIT = 50  # Silo's maximum
GOOD_SCORE = 7
BAD_SCORE = 4
MIN_HISTORY = 3  # Below this the taste says too little: show nothing
RATING_WEIGHT = 0.03
CATALOG_LIMIT = 200
# Silo's own "recently added" list is refused for keys without a scope that
# covers it (the sync keys): then the catalog is read newest first instead
REFUSED_KEY = "silo-recently-added-refused"
REFUSED_SECONDS = 6 * 60 * 60

GENRES_DA = {
    "action": pgettext_lazy("genre", "action"),
    "action & adventure": pgettext_lazy("genre", "action og eventyr"),
    "adventure": pgettext_lazy("genre", "eventyr"),
    "animation": pgettext_lazy("genre", "animation"),
    "comedy": pgettext_lazy("genre", "komedie"),
    "crime": pgettext_lazy("genre", "krimi"),
    "documentary": pgettext_lazy("genre", "dokumentar"),
    "drama": pgettext_lazy("genre", "drama"),
    "family": pgettext_lazy("genre", "familie"),
    "fantasy": pgettext_lazy("genre", "fantasy"),
    "history": pgettext_lazy("genre", "historie"),
    "horror": pgettext_lazy("genre", "gys"),
    "kids": pgettext_lazy("genre", "børn"),
    "music": pgettext_lazy("genre", "musik"),
    "mystery": pgettext_lazy("genre", "mysterier"),
    "reality": pgettext_lazy("genre", "reality"),
    "romance": pgettext_lazy("genre", "romantik"),
    "science fiction": pgettext_lazy("genre", "science fiction"),
    "sci-fi & fantasy": pgettext_lazy("genre", "sci-fi og fantasy"),
    "thriller": pgettext_lazy("genre", "thriller"),
    "war": pgettext_lazy("genre", "krig"),
    "war & politics": pgettext_lazy("genre", "krig og politik"),
    "western": pgettext_lazy("genre", "western"),
}


def genre_da(name):
    """A Silo genre in Danish, when there is a common translation."""
    return GENRES_DA.get(name.lower(), name)


def _genres(card):
    return {
        genre.strip().lower() for genre in card.get("genres") or [] if genre.strip()
    }


def _scores(user):
    """SiloTrack scores by (Silo type, TMDB ID)."""
    scores = {}
    for model, kind in ((Movie, "movie"), (TV, "series")):
        for media_id, score in model.objects.filter(
            user=user,
            item__source="tmdb",
            score__isnull=False,
        ).values_list("item__media_id", "score"):
            scores[(kind, str(media_id))] = float(score)
    return scores


def taste(user, client):
    """Genre weights from the user's Silo history: {genre: share}, summing to 1."""
    key = f"silo-taste-{user.id}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    scores = _scores(user)
    weights = Counter()
    seen = set()
    for number, card in enumerate(client.paginate("/history", limit=100)):
        if number >= HISTORY_CARDS:
            break
        # A series counts once, however many episodes were watched
        title = card.get("series_id") or card.get("content_id")
        if not title or title in seen:
            continue
        seen.add(title)
        kind = "movie" if card.get("type") == "movie" else "series"
        score = scores.get((kind, str(card.get("tmdb_id") or "")))
        weight = 1.0
        if score is not None and score >= GOOD_SCORE:
            weight = 1.0 + (score - GOOD_SCORE + 1) / 2
        elif score is not None and score <= BAD_SCORE:
            weight = -1.0
        for genre in _genres(card):
            weights[genre] += weight
    positive = {genre: weight for genre, weight in weights.items() if weight > 0}
    total = sum(positive.values())
    result = (
        {genre: weight / total for genre, weight in positive.items()}
        if len(seen) >= MIN_HISTORY and total
        else {}
    )
    cache.set(key, result, TASTE_CACHE)
    return result


def _tracked(user):
    tracked = set()
    for model, kind in ((Movie, "movie"), (TV, "series")):
        tracked |= {
            (kind, str(media_id))
            for media_id in model.objects.filter(
                user=user, item__source="tmdb"
            ).values_list("item__media_id", flat=True)
        }
    return tracked


def _absolute(url):
    if url and url.startswith("/"):
        return f"{settings.SILO_URL}{url}"
    return url or ""


def _card(card, matched):
    kind = card.get("type")
    tmdb_id = str(card.get("tmdb_id") or "")
    silo_url = f"{settings.SILO_URL}/item/{card['content_id']}"
    url = silo_url
    if tmdb_id:
        media_type = MediaTypes.MOVIE.value if kind == "movie" else MediaTypes.TV.value
        url = reverse(
            "media_details",
            args=["tmdb", media_type, tmdb_id, slugify(card.get("title") or "") or "-"],
        )
    return {
        # Silo sends some titles HTML-encoded ("I&#x27;m")
        "title": html.unescape(card.get("title") or ""),
        "year": card.get("year") or "",
        "image": _absolute(card.get("poster_url")),
        "url": url,
        "silo_url": silo_url,
        "content_id": str(card["content_id"]),
        "kind": pgettext_lazy("media kind", "film")
        if kind == "movie"
        else pgettext_lazy("media kind", "serie"),
        "reason": format_lazy(
            ", ".join(["{}"] * len(matched[:2])),
            *[genre_da(genre) for genre in matched[:2]],
        ),
        "added_at": card.get("added_at") or "",
    }


def _from_catalog(client, days):
    """The newest titles in the catalog, as Silo's recently added list would be."""
    since = timezone.now() - timedelta(days=days)
    cards = client.get(
        "/catalog",
        type="video",
        sort="-added_at",
        limit=CATALOG_LIMIT,
        poster_width=240,
        skip_total="true",
    ).get("items", [])
    fresh = []
    for card in cards:
        added_at = parse_datetime(card.get("added_at") or "")
        if added_at is None or added_at < since:
            continue
        state = card.get("user_state") or {}
        # Already seen, started, or marked Not interested
        if (
            state.get("played")
            or state.get("watched_count")
            or state.get("not_interested")
        ):
            continue
        fresh.append(card)
    return fresh


def recently_added(client, days):
    """Titles Silo added in the last days that the profile has not watched."""
    if not cache.get(REFUSED_KEY):
        try:
            return client.get(
                "/recommendations/recently-added",
                days=days,
                limit=RECENT_LIMIT,
                poster_width=240,
            ).get("items", [])
        except silo.SiloAuthError:
            cache.set(REFUSED_KEY, "1", REFUSED_SECONDS)
    return _from_catalog(client, days)


# Ranked by the taste model: titles below these are mostly filler (a wrestling
# show, an old exploitation film) that only matched on "comedy, drama"
MODEL_MIN_VOTES = {"movie": 80, "tv": 30}
MODEL_SKIP_GENRES = ("Reality", "Talk", "News", "Soap", "Sport", "Children")
MODEL_QUALITY = 15  # match points a title of the best quality gains
MODEL_MIN_PCT = (
    85  # among the user's own top 15 %: the same bar for long and short histories
)
MODEL_MIN_HISTORY = 5


def from_model(user, *, days=14, limit=10, media_type=None):
    """[(Title, match)] of what Silo added lately, best fit first, or None when the
    taste model cannot say (no catalog, or too little watched)."""
    from app import discover

    ctx = discover.context(user)
    if len(ctx.seen) < MODEL_MIN_HISTORY:
        return None
    where = (
        "NOT s.seen AND NOT s.planned AND t.suggestable "
        "AND coalesce(t.vote_count, 0) >= CASE t.media_type WHEN 'movie' THEN $min_movie ELSE $min_tv END "
        "AND epoch(t.added_at) >= $since "
        "AND NOT list_has_any(coalesce(t.genres, []::VARCHAR[]), strs($skip_genres)) "
        "AND coalesce(s.pct, 0) >= $min_pct"
    )
    params = {
        "min_movie": MODEL_MIN_VOTES["movie"],
        "min_tv": MODEL_MIN_VOTES["tv"],
        "since": (timezone.now() - timedelta(days=days)).timestamp(),
        "skip_genres": list(MODEL_SKIP_GENRES),
        "min_pct": MODEL_MIN_PCT,
    }
    if media_type:
        where += " AND t.media_type = $media_type"
        params["media_type"] = media_type
    store, _table = discover.scores(ctx)
    if store is None:
        return None
    return discover.scored_titles(
        user,
        ctx,
        where,
        params,
        order=f"s.exact + {MODEL_QUALITY} * t.quality DESC",
        limit=limit,
    )


def _model_card(title, match):
    genres = [g for g in title.genres if g][:2]
    return _card(
        {
            "type": "movie" if title.media_type == "movie" else "series",
            "tmdb_id": title.tmdb_id,
            "content_id": title.content_id,
            "title": title.title,
            "year": title.year,
            "poster_url": title.image,
            "added_at": title.added_at.isoformat()
            if hasattr(title.added_at, "isoformat")
            else "",
        },
        [g.lower() for g in genres],
    ) | {"match": match}


def build(user, *, days=14, limit=10):
    """Score Silo's recently added titles for the user; return cards, best first.

    With the catalog, the taste model ranks them (its own match, a quality
    floor); without, they are scored by genre against the Silo history.
    """
    try:
        found = from_model(user, days=days, limit=limit)
    except Exception:
        logger.warning(
            "New for you by the taste model failed for %s", user.id, exc_info=True
        )
        found = None
    if found is not None:
        return [_model_card(title, match) for title, match in found]
    client = silo.client_for(user)
    if client is None:
        return []
    likes = taste(user, client)
    if not likes:
        return []
    added = recently_added(client, days)
    tracked = _tracked(user)
    ranked = []
    for card in added:
        if card.get("type") not in ("movie", "series") or not card.get("content_id"):
            continue
        if (card["type"], str(card.get("tmdb_id") or "")) in tracked:
            continue
        genres = _genres(card)
        if not genres:
            continue
        matched = sorted(
            (genre for genre in genres if genre in likes),
            key=lambda genre: likes[genre],
            reverse=True,
        )
        if not matched:
            continue
        # Dividing by the square root keeps titles with many genres from
        # winning only by having many
        fit = sum(likes[genre] for genre in matched) / math.sqrt(len(genres))
        rating = float(card.get("rating_tmdb") or 0)
        ranked.append((fit + RATING_WEIGHT * rating / 10, card, matched))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    return [_card(card, matched) for _score, card, matched in ranked[:limit]]


def new_for_you(user, *, days=14, limit=10):
    """Cached cards for the Home row; [] when Silo cannot be asked."""
    key = f"silo-new-for-you-5-{user.id}-{days}-{limit}"  # 5: ranked by the taste model, no wrestling
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        cards = build(user, days=days, limit=limit)
    except silo.SiloError as error:
        logger.info("New for you for %s: %s", user.username, error)
        cache.set(key, [], FAILED_CACHE)
        return []
    cache.set(key, cards, CARDS_CACHE)
    return cards
