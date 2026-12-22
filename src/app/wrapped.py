"""SiloTrack Wrapped: a user's year in films and series.

Built from SiloTrack's history. Runtimes, genres and countries come from
the TMDB details SiloTrack already has cached; titles without them count
with an average runtime, so hours are shown as an estimate ("ca.").
"""

import re
from collections import Counter

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Count
from django.utils import timezone
from django.utils.translation import pgettext_lazy

from app.models import Episode, MediaTypes, Movie, Sources

MOVIE_MINUTES = 110
EPISODE_MINUTES = 45
CACHE_SECONDS = 6 * 60 * 60
MONTHS = [
    pgettext_lazy("month", "jan"),
    pgettext_lazy("month", "feb"),
    pgettext_lazy("month", "mar"),
    pgettext_lazy("month", "apr"),
    pgettext_lazy("month", "maj"),
    pgettext_lazy("month", "jun"),
    pgettext_lazy("month", "jul"),
    pgettext_lazy("month", "aug"),
    pgettext_lazy("month", "sep"),
    pgettext_lazy("month", "okt"),
    pgettext_lazy("month", "nov"),
    pgettext_lazy("month", "dec"),
]
WEEKDAYS = [
    pgettext_lazy("weekday", "mandag"),
    pgettext_lazy("weekday", "tirsdag"),
    pgettext_lazy("weekday", "onsdag"),
    pgettext_lazy("weekday", "torsdag"),
    pgettext_lazy("weekday", "fredag"),
    pgettext_lazy("weekday", "lørdag"),
    pgettext_lazy("weekday", "søndag"),
]
DANISH_HINTS = ("denmark", "danmark", "danish", "dansk")


PERCENTILE_CACHE_SECONDS = 60 * 60


def _metadata_key(media_type, media_id):
    return f"{Sources.TMDB.value}_{media_type}_{media_id}"


def _metadata(media_type, media_id):
    return cache.get(_metadata_key(media_type, media_id)) or {}


def _metadata_many(pairs):
    """Fetch TMDB metadata for many (media_type, media_id) pairs in one cache.get_many call."""
    key_for = {(mt, str(mid)): _metadata_key(mt, mid) for mt, mid in pairs}
    if not key_for:
        return {}
    found = cache.get_many(list(set(key_for.values())))
    return {pair: (found.get(key) or {}) for pair, key in key_for.items()}


def _minutes(runtime_text):
    """Minutes from TMDB's readable runtime ("2h 15m"), or None."""
    if not runtime_text:
        return None
    text = str(runtime_text)
    hours = re.search(r"(\d+)\s*h", text)
    minutes = re.search(r"(\d+)\s*m", text)
    total = (int(hours.group(1)) * 60 if hours else 0) + (
        int(minutes.group(1)) if minutes else 0
    )
    return total or None


def _is_danish(metadata):
    details = metadata.get("details") or {}
    text = " ".join(
        str(details.get(key) or "") for key in ("country", "languages")
    ).lower()
    return any(hint in text for hint in DANISH_HINTS)


def years_with_history(user):
    """Years the user has watched something in, newest first."""
    years = {
        d.year
        for d in Movie.objects.filter(user=user, end_date__isnull=False).dates(
            "end_date", "year"
        )
    }
    years |= {
        d.year
        for d in Episode.objects.filter(
            related_season__user=user,
            end_date__isnull=False,
        ).dates("end_date", "year")
    }
    return sorted(years, reverse=True)


def build(user, year):
    """Return the user's Wrapped numbers for a year (cached for hours)."""
    key = f"wrapped-{user.id}-{year}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    start = timezone.make_aware(timezone.datetime(year, 1, 1))
    end = timezone.make_aware(timezone.datetime(year + 1, 1, 1))

    movies = list(
        Movie.objects.filter(user=user, end_date__gte=start, end_date__lt=end)
        .select_related("item")
        .order_by("end_date"),
    )
    episodes = list(
        Episode.objects.filter(
            related_season__user=user,
            end_date__gte=start,
            end_date__lt=end,
        )
        .select_related("item", "related_season__related_tv__item")
        .order_by("end_date"),
    )

    minutes = 0
    estimated = False
    genres = Counter()
    danish = 0
    titles_counted = 0
    per_month = [0] * 12
    per_weekday = [0] * 7
    per_day = Counter()
    binge = Counter()

    series_counts = Counter()
    series_items = {}
    for episode in episodes:
        tv_item = episode.related_season.related_tv.item
        series_counts[tv_item.id] += 1
        series_items[tv_item.id] = tv_item
        local = timezone.localtime(episode.end_date)
        per_month[local.month - 1] += 1
        per_weekday[local.weekday()] += 1
        per_day[local.date()] += 1
        binge[(local.date(), tv_item.id)] += 1

    meta_pairs = [(MediaTypes.MOVIE.value, m.item.media_id) for m in movies] + [
        (MediaTypes.TV.value, tv_item.media_id) for tv_item in series_items.values()
    ]
    meta_by_pair = _metadata_many(meta_pairs)

    for movie in movies:
        metadata = meta_by_pair.get(
            (MediaTypes.MOVIE.value, str(movie.item.media_id)), {}
        )
        runtime = _minutes((metadata.get("details") or {}).get("runtime"))
        if runtime is None:
            estimated = True
        minutes += runtime or MOVIE_MINUTES
        genres.update(metadata.get("genres") or [])
        if metadata:
            titles_counted += 1
            danish += _is_danish(metadata)
        local = timezone.localtime(movie.end_date)
        per_month[local.month - 1] += 1
        per_weekday[local.weekday()] += 1
        per_day[local.date()] += 1

    minutes += len(episodes) * EPISODE_MINUTES
    estimated = estimated or bool(episodes)

    for tv_id, tv_item in series_items.items():
        metadata = meta_by_pair.get((MediaTypes.TV.value, str(tv_item.media_id)), {})
        genres.update(dict.fromkeys(metadata.get("genres") or [], series_counts[tv_id]))
        if metadata:
            titles_counted += 1
            danish += _is_danish(metadata)

    top_series = [
        {
            "title": series_items[tv_id].title,
            "image": series_items[tv_id].image,
            "count": count,
        }
        for tv_id, count in series_counts.most_common(5)
    ]
    rated_movies = sorted(
        (m for m in movies if m.score),
        key=lambda m: (m.score, m.end_date),
        reverse=True,
    )
    seen_ids = set()
    top_movies = []
    for movie in rated_movies + movies[::-1]:
        if movie.item_id in seen_ids:
            continue
        seen_ids.add(movie.item_id)
        top_movies.append(
            {
                "title": movie.item.title,
                "image": movie.item.image,
                "score": movie.score,
            },
        )
        if len(top_movies) == 5:
            break

    busiest = per_day.most_common(1)
    longest_binge = binge.most_common(1)
    total = len(movies) + len(episodes)
    watched_days = len(per_day)

    # Longest run of days in a row with something watched
    streak = best = 0
    previous = None
    for day in sorted(per_day):
        streak = streak + 1 if previous and (day - previous).days == 1 else 1
        best = max(best, streak)
        previous = day

    result = {
        "year": year,
        "total": total,
        "movies": len(movies),
        "unique_movies": len({m.item_id for m in movies}),
        "episodes": len(episodes),
        "series": len(series_counts),
        "hours": round(minutes / 60),
        "days_equivalent": round(minutes / 60 / 24, 1),
        "estimated": estimated,
        "top_series": top_series,
        "top_movies": top_movies,
        "top_genres": [name for name, _count in genres.most_common(3)],
        "danish_percent": round(100 * danish / titles_counted)
        if titles_counted
        else None,
        "per_month": [
            {"label": MONTHS[i], "count": c} for i, c in enumerate(per_month)
        ],
        "month_max": max(per_month) or 1,
        "best_month": MONTHS[per_month.index(max(per_month))] if total else "",
        "favourite_weekday": WEEKDAYS[per_weekday.index(max(per_weekday))]
        if total
        else "",
        "busiest_day": busiest[0][0] if busiest else None,
        "busiest_count": busiest[0][1] if busiest else 0,
        "binge_title": series_items[longest_binge[0][0][1]].title
        if longest_binge
        else "",
        "binge_count": longest_binge[0][1] if longest_binge else 0,
        "binge_day": longest_binge[0][0][0] if longest_binge else None,
        "watched_days": watched_days,
        "best_streak": best,
        "first": _first_or_last(movies, episodes, first=True),
        "last": _first_or_last(movies, episodes, first=False),
        "percentile": _percentile(user, start, end, total),
        "phases": _yearly_phases(user, year, movies=movies, episodes=episodes),
    }
    if result["percentile"] is not None:
        result["top_percent"] = max(1, 100 - result["percentile"])
    cache.set(key, result, CACHE_SECONDS)
    return result


def _yearly_phases(user, year, *, movies=None, episodes=None):
    from app import phases

    return phases.yearly_phases(user, year, movies=movies, episodes=episodes)


def _first_or_last(movies, episodes, *, first):
    candidates = []
    if movies:
        movie = movies[0] if first else movies[-1]
        candidates.append((movie.end_date, movie.item.title))
    if episodes:
        episode = episodes[0] if first else episodes[-1]
        candidates.append(
            (episode.end_date, episode.related_season.related_tv.item.title),
        )
    if not candidates:
        return None
    when, title = (min if first else max)(candidates)
    return {"title": title, "date": timezone.localtime(when).date()}


def _percentile(user, start, end, total):
    """The share of SiloTrack users who watched less than this user."""
    if not total:
        return None
    cache_key = f"wrapped-counts-{start.year}"
    cached_counts = cache.get(cache_key)
    if cached_counts is None:
        counts = Counter()
        for row in (
            Movie.objects.filter(end_date__gte=start, end_date__lt=end)
            .values("user")
            .annotate(n=Count("id"))
        ):
            counts[row["user"]] += row["n"]
        for row in (
            Episode.objects.filter(end_date__gte=start, end_date__lt=end)
            .values("related_season__user")
            .annotate(n=Count("id"))
        ):
            counts[row["related_season__user"]] += row["n"]
        active_users = get_user_model().objects.filter(is_active=True).count()
        cached_counts = (dict(counts), active_users)
        cache.set(cache_key, cached_counts, PERCENTILE_CACHE_SECONDS)
    counts, active_users = cached_counts
    if active_users < 3:
        return None
    below = sum(1 for uid, n in counts.items() if uid != user.id and n < total)
    below += max(0, active_users - len(counts))  # Users who watched nothing
    return min(99, round(100 * below / max(active_users - 1, 1)))


def default_year():
    """The year Wrapped shows: this year from December, else last year."""
    today = timezone.localdate()
    return today.year if today.month == 12 else today.year - 1
