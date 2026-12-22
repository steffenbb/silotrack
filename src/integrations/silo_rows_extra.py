"""Still more of SiloTrack's own Silo rows (integrations.silo_collections).

- "released": "Senest udgivet", films and series by release date, newest
  first (a series by its first episode), up to today;
- "danish": "Danske film" / "Danske serier" on the library pages, newest first;
- "rewatch": "Se dem igen", what the user loved a couple of years ago;
- "listed": "Fordi du tilføjede X til din liste", like something they put on
  their list lately;
- "binge" / "mini": finished series to binge, and one-season miniseries;
- "truestory" / "books" / "awards": based on a true story, on a book, prize
  winners (TMDB keywords).

Release dates, seasons and whether a series has ended come from TMDB, cached
for weeks (the catalog has only the year). Each row returns (name, [content
ids]) or None, like silo_collections.wanted; media_type keeps a row to films
("movie") or series ("tv") for the library pages.
"""

import datetime
import logging
import random

from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _

from integrations import silo_catalog

logger = logging.getLogger(__name__)

ROW_SIZE = 50
MIN_TITLES = 4
FACTS_SECONDS = 21 * 24 * 60 * 60
FACTS_MISSING_SECONDS = 2 * 24 * 60 * 60
FACTS_FETCH = 160  # TMDB look-ups at most in one go (the rest come next sync)
RELEASED_CANDIDATES = 160
RELEASED_YEARS = (
    1  # "Senest udgivet" looks at titles from this year and this many before
)
DANISH_CANDIDATES = 160
REWATCH_SCORE = 8  # of 10
REWATCH_AFTER = (730, 365)  # days since watched: two years, else one
LISTED_SEEDS = 5
BINGE_CANDIDATES = 200
MINI_CANDIDATES = 400  # one-season series are few among the best matches
MINI_MIN_RATING = 6.8
MINI_EPISODES = 12
# Wanted look: a poster, and votes or attention enough to be more than filler
QUALITY_SQL = "coalesce(t.image, '') <> '' AND (coalesce(t.vote_count, 0) >= 15 OR coalesce(t.popularity, 0) >= 8)"
SKIP_GENRES_SQL = "NOT list_has_any(coalesce(t.genres, []::VARCHAR[]), ['Reality', 'Talk', 'News', 'Soap'])"

KEYWORD_MIN = {"awards": 10}  # fewer prize winners than this: no row (four looked bare)
# Taste-ranked rows in place of Silo's own on the library pages (silo_preset.RETIRED_LIBRARY_ROWS):
# its "Bedst bedømte" was obscure titles with few votes, "80'erne" / "90'erne" anything of the decade
TOPRATED_VOTES = {"movie": 1500, "tv": 300}
TOPRATED_RATING = 7.5
DECADE_VOTES = {"movie": 300, "tv": 100}
DOCS_VOTES = 30

KEYWORD_ROWS = {
    "truestory": (
        "based on true story",
        "based on a true story",
        "biography",
        "true crime",
    ),
    "books": (
        "based on novel or book",
        "based on young adult novel",
        "based on short story",
        "based on memoir or autobiography",
    ),
    "awards": (
        "oscar winner",
        "academy award winner",
        "oscar (award)",
        "academy award",
        "palme d'or",
        "golden globe winner",
        "cannes film festival",
        "golden lion",
        "golden bear",
        "bafta winner",
    ),
}


def _heading(kind, media_type):
    films, series = media_type == "movie", media_type == "tv"
    return {
        "released": _("Senest udgivet"),
        "rewatch": _("Film du kan se igen")
        if films
        else _("Serier du kan se igen")
        if series
        else _("Se dem igen"),
        "truestory": (
            _("Film baseret på en sand historie")
            if films
            else _("Serier baseret på en sand historie")
            if series
            else _("Baseret på en sand historie")
        ),
        "books": (
            _("Film baseret på en bog")
            if films
            else _("Serier baseret på en bog")
            if series
            else _("Baseret på en bog")
        ),
        "awards": _("Prisvindende film") if films else _("Prisvindere"),
    }[kind]


# TMDB facts ---------------------------------------------------------------------


def facts(keys):
    """{(media type, tmdb id): {"date", "seasons", "episodes", "status"}} from TMDB, cached.

    A film's date is its release; a series' its first episode. Titles TMDB
    does not answer for are left out.
    """
    from app.providers import services, tmdb

    keys = list(dict.fromkeys(keys))
    cache_keys = {key: f"tmdb-facts-1-{key[0]}-{key[1]}" for key in keys}
    cached = cache.get_many(list(cache_keys.values()))
    found = {}
    fetched = 0
    for key in keys:
        value = cached.get(cache_keys[key])
        if value is None:
            if fetched >= FACTS_FETCH:
                continue
            fetched += 1
            value = {}
            try:
                answer = services.api_request(
                    "tmdb",
                    "GET",
                    f"{tmdb.base_url}/{key[0]}/{key[1]}",
                    params=tmdb.base_params,
                )
                value = {
                    "date": answer.get("release_date")
                    or answer.get("first_air_date")
                    or "",
                    "seasons": answer.get("number_of_seasons") or 0,
                    "episodes": answer.get("number_of_episodes") or 0,
                    "status": answer.get("status") or "",
                }
            except Exception as error:  # noqa: BLE001 - left out until next time
                logger.info("TMDB facts for %s: %s", key, error)
            cache.set(
                cache_keys[key],
                value,
                FACTS_SECONDS if value else FACTS_MISSING_SECONDS,
            )
        if value:
            found[key] = value
    return found


SKIP_POOL = (
    6  # rows that leave out other rows' titles pick from this many times the row
)


def _candidates(user, where, params, order, limit, seen_too=True):
    """[(Title, match)] from the user's Silo titles (app.discover.scored_titles)."""
    from app import discover

    ctx = discover.context(user)
    if not seen_too:
        where = f"NOT s.seen AND ({where})"
    return discover.scored_titles(user, ctx, where, params, order=order, limit=limit)


def _by_date(titles, today=None):
    """Titles with a known date up to today, newest first."""
    today = (today or timezone.localdate()).isoformat()
    known = facts([(t.media_type, t.tmdb_id) for t in titles])
    dated = [
        (known[(t.media_type, t.tmdb_id)]["date"], t)
        for t in titles
        if (t.media_type, t.tmdb_id) in known
        and known[(t.media_type, t.tmdb_id)]["date"]
    ]
    dated = [(date, t) for date, t in dated if date <= today]
    dated.sort(key=lambda entry: entry[0], reverse=True)
    return [t for _date, t in dated]


# The rows --------------------------------------------------------------------------


def released(user, media_type=None):
    """ "Senest udgivet": films and series released lately, newest first (seen ones too)."""
    year = timezone.localdate().year
    where = f"coalesce(t.year, 0) >= $since AND {QUALITY_SQL} AND {SKIP_GENRES_SQL}"
    titles = []
    for kind in (media_type,) if media_type else ("movie", "tv"):
        titles += [
            t
            for t, _m in _candidates(
                user,
                f"{where} AND t.media_type = $kind",
                {"since": year - RELEASED_YEARS, "kind": kind},
                "t.year DESC, t.popularity DESC",
                RELEASED_CANDIDATES,
            )
        ]
    ids = [t.content_id for t in _by_date(titles)][:ROW_SIZE]
    return _heading("released", media_type), ids


def danish(user, media_type):
    """ "Danske film" / "Danske serier": Danish titles, newest first."""
    titles = [
        t
        for t, _m in _candidates(
            user,
            f"t.language = 'da' AND t.media_type = $kind AND coalesce(t.image, '') <> '' AND {SKIP_GENRES_SQL}",
            {"kind": media_type},
            "t.year DESC NULLS LAST, t.popularity DESC",
            DANISH_CANDIDATES,
        )
    ]
    name = _("Danske film") if media_type == "movie" else _("Danske serier")
    return name, [t.content_id for t in _by_date(titles)][:ROW_SIZE]


def rewatch(user, media_type=None, now=None):
    """ "Se dem igen": titles the user rated highly and watched a couple of years ago or more."""
    from app.models import TV, Movie, Status

    now = now or timezone.now()
    models = [(Movie, "movie"), (TV, "tv")]
    loved = []
    for model, kind in models:
        if media_type and kind != media_type:
            continue
        for entry in model.objects.filter(
            user=user,
            score__gte=REWATCH_SCORE,
            status=Status.COMPLETED.value,
            item__source="tmdb",
        ).select_related("item"):
            when = entry.end_date or entry.start_date or entry.created_at
            loved.append((float(entry.score), when, (kind, str(entry.item.media_id))))
    for days in REWATCH_AFTER:
        before = now - datetime.timedelta(days=days)
        picked = [entry for entry in loved if entry[1] and entry[1] <= before]
        if len(picked) >= MIN_TITLES:
            break
    found = silo_catalog.find_many(user, [key for _s, _w, key in picked])
    replay = _replay([t.content_id for t in found.values()])
    # Best rated first; among those the ones people watch again (Trakt's plays
    # per watcher), then the longest since
    picked.sort(
        key=lambda entry: (
            -entry[0],
            -replay.get(found[entry[2]].content_id, 1.0) if entry[2] in found else 0.0,
            entry[1],
        )
    )
    ids = [found[key].content_id for _s, _w, key in picked if key in found]
    return _heading("rewatch", media_type), list(dict.fromkeys(ids))[:ROW_SIZE]


REPLAY_STEP = (
    0.1  # plays per watcher are compared in steps this big (1.3 and 1.34 are alike)
)


def _replay(content_ids):
    """{content id: Trakt's plays per watcher, rounded} where Trakt knows enough watchers."""
    from users.models import SiloTitle

    return {
        cid: round(plays / watchers / REPLAY_STEP) * REPLAY_STEP
        for cid, plays, watchers in SiloTitle.objects.filter(
            content_id__in=list(content_ids),
            trakt_watchers__gte=50,
        ).values_list("content_id", "trakt_plays", "trakt_watchers")
        if watchers
    }


def listed_rows(user, media_type=None, now=None):
    """[(name, ids)] of "Fordi du tilføjede X til din liste": like titles put on the list lately."""
    from app import discover, discover_more
    from app.models import TV, Movie, Status

    planned = []
    for model, kind in ((Movie, "movie"), (TV, "tv")):
        if media_type and kind != media_type:
            continue
        planned += [
            (entry.created_at, (kind, str(entry.item.media_id)))
            for entry in model.objects.filter(
                user=user, status=Status.PLANNING.value, item__source="tmdb"
            )
            .select_related("item")
            .order_by("-created_at")[: LISTED_SEEDS * 2]
        ]
    planned.sort(key=lambda entry: entry[0], reverse=True)
    seeds = [key for _at, key in planned[: LISTED_SEEDS * 2]]
    # The newest lead, in an order that turns daily
    rng = random.Random(
        f"{user.id}-listed-{(now or timezone.now()).date()}-{media_type}"
    )
    newest = seeds[:LISTED_SEEDS]
    rng.shuffle(newest)
    index = silo_catalog.lookup_many(newest)
    ctx = discover.context(user)
    rows = []
    for key in newest:
        seed = index.get(key)
        if seed is None:
            continue
        titles = [
            t
            for t in discover_more._alike_titles(user, ctx, seed, limit=ROW_SIZE * 2)
            if (t.media_type, t.tmdb_id) not in ctx.planned
        ][:ROW_SIZE]
        if len(titles) >= MIN_TITLES:
            rows.append(
                (
                    _("Fordi du tilføjede %(title)s til din liste")
                    % {"title": seed.title},
                    [t.content_id for t in titles],
                )
            )
    return rows


def binge(user):
    """ "Serier du kan binge": finished, well liked series of a few seasons, best fit first."""
    candidates = _candidates(
        user,
        "t.media_type = 'tv' AND coalesce(t.rating, 0) >= 7.8 AND coalesce(t.vote_count, 0) >= 300",
        {},
        "s.exact DESC",
        BINGE_CANDIDATES,
        seen_too=False,
    )
    known = facts([(t.media_type, t.tmdb_id) for t, _m in candidates])
    ids = [
        t.content_id
        for t, _m in candidates
        if (fact := known.get((t.media_type, t.tmdb_id)))
        and fact["status"] in ("Ended", "Canceled")
        and fact["seasons"] >= 2
        and fact["episodes"] >= MINI_EPISODES
    ]
    return _("Serier du kan binge"), ids[:ROW_SIZE]


def mini(user):
    """ "Miniserier til en weekend": finished one-season series, best fit first."""
    candidates = _candidates(
        user,
        "t.media_type = 'tv' AND coalesce(t.rating, 0) >= $rating AND coalesce(t.vote_count, 0) >= 60",
        {"rating": MINI_MIN_RATING},
        "s.exact DESC",
        MINI_CANDIDATES,
        seen_too=False,
    )
    known = facts([(t.media_type, t.tmdb_id) for t, _m in candidates])
    ids = [
        t.content_id
        for t, _m in candidates
        if (fact := known.get((t.media_type, t.tmdb_id)))
        and fact["status"] == "Ended"
        and fact["seasons"] == 1
        and 2 <= fact["episodes"] <= MINI_EPISODES
    ]
    return _("Miniserier til en weekend"), ids[:ROW_SIZE]


def keyword_row(user, kind, media_type=None, skip=()):
    """ "Baseret på en sand historie" / "Baseret på en bog" / "Prisvindere": best fit first."""
    where = "list_has_any(coalesce(t.keywords, []::VARCHAR[]), strs($words)) AND coalesce(t.vote_count, 0) >= 50"
    params = {"words": list(KEYWORD_ROWS[kind])}
    if kind == "awards":
        where += " AND t.media_type = 'movie'"
    elif media_type:
        where += " AND t.media_type = $kind"
        params["kind"] = media_type
    found = _candidates(
        user,
        where,
        params,
        "s.exact DESC",
        ROW_SIZE * SKIP_POOL if skip else ROW_SIZE,
        seen_too=False,
    )
    if len(found) < KEYWORD_MIN.get(kind, 0):
        return None
    return _heading(kind, media_type), _unskipped(found, skip)


def toprated(user, media_type, skip=()):
    """ "Højt bedømte film/serier til dig": widely praised titles the user has not seen, best fit first."""
    found = _candidates(
        user,
        "t.media_type = $kind AND coalesce(t.rating, 0) >= $rating AND coalesce(t.vote_count, 0) >= $votes",
        {
            "kind": media_type,
            "rating": TOPRATED_RATING,
            "votes": TOPRATED_VOTES[media_type],
        },
        "s.exact DESC",
        ROW_SIZE * SKIP_POOL,
        seen_too=False,
    )
    name = (
        _("Højt bedømte film til dig")
        if media_type == "movie"
        else _("Højt bedømte serier til dig")
    )
    return name, _unskipped(found, skip)


def decade(user, media_type, start, skip=()):
    """ "Film fra 80'erne til dig": the decade's titles of some standing, best fit first."""
    found = _candidates(
        user,
        "t.media_type = $kind AND coalesce(t.year, 0) BETWEEN $start AND $start + 9 "
        f"AND coalesce(t.vote_count, 0) >= $votes AND coalesce(t.rating, 0) >= 6.3 AND {SKIP_GENRES_SQL}",
        {"kind": media_type, "start": start, "votes": DECADE_VOTES[media_type]},
        "s.exact + 10 * t.quality DESC",
        ROW_SIZE * SKIP_POOL,
        seen_too=False,
    )
    tens = f"{start % 100:02d}"
    name = (
        _("Film fra %(tens)s'erne til dig")
        if media_type == "movie"
        else _("Serier fra %(tens)s'erne til dig")
    ) % {"tens": tens}
    return name, _unskipped(found, skip)


def docs(user, media_type, skip=()):
    """ "Dokumentarer til dig" / "Dokumentarserier til dig": best fit first, with a quality floor."""
    found = _candidates(
        user,
        "t.media_type = $kind AND list_contains(coalesce(t.genres, []::VARCHAR[]), 'Documentary') "
        f"AND coalesce(t.vote_count, 0) >= $votes AND {QUALITY_SQL}",
        {"kind": media_type, "votes": DOCS_VOTES},
        "s.exact + 10 * t.quality DESC",
        ROW_SIZE * SKIP_POOL,
        seen_too=False,
    )
    name = (
        _("Dokumentarer til dig")
        if media_type == "movie"
        else _("Dokumentarserier til dig")
    )
    return name, _unskipped(found, skip)


def _unskipped(found, skip):
    """Up to ROW_SIZE content ids, those other rows on the page show left out."""
    skip = set(skip)
    return [t.content_id for t, _m in found if t.content_id not in skip][:ROW_SIZE]
