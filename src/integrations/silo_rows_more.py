"""More of SiloTrack's own Silo start screen rows (integrations.silo_collections).

- "occasion": a row for the time it is (the rows are filled every hour):
  short episodes in the day, short and light titles on a weeknight, cosy
  films on Friday, the big films on Saturday, something light on Sunday,
  family films on weekend mornings and something gripping late at night;
- "unfinished": series and films the user started and left a while ago;
- "actor" / "director": more with the actor or from the director who turns
  up most in what the user watched and planned (people they do not follow:
  those have "Nyt fra folk du følger");
- "top10": today's ten most talked-about and watched titles in the world
  (TMDB's trending list with Trakt's trending and most watched) that Silo has;
- "hot": what is hot right now (SiloTrack, TMDB and Trakt) that fits the user.

Each returns (name, [content ids]) or None, like silo_collections.wanted.
"""

import datetime
import logging
import math
import random

from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from integrations import silo_catalog

logger = logging.getLogger(__name__)

ROW_SIZE = 50
MIN_TITLES = 4
PERSON_MIN_TITLES = 8  # "Mere fra Paul Feig" with four films looked bare

# The evening's row, by weekday (Monday 0); where may use t and s (app.discover)
_GENRE_IN = "t.idx IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
_GENRE_NOT = "t.idx NOT IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
WEEKNIGHT = {
    "name": gettext_noop("Kort og godt til en hverdagsaften"),
    "where": "coalesce(t.runtime, 0) > 0 AND ((t.media_type = 'movie' AND t.runtime BETWEEN 60 AND 100) "
    "OR (t.media_type = 'tv' AND t.runtime <= 30)) AND coalesce(t.rating, 0) >= 6.3",
}
OCCASIONS = {
    0: WEEKNIGHT,
    1: WEEKNIGHT,
    2: WEEKNIGHT,
    3: WEEKNIGHT,
    4: {
        "name": gettext_noop("Hyggelige film til fredag"),
        "where": "t.media_type = 'movie' AND t.vote_count >= 500 AND coalesce(t.rating, 0) >= 6.6 "
        "AND coalesce(t.runtime, 0) BETWEEN 85 AND 135 AND "
        + _GENRE_NOT.format("'horror', 'war', 'documentary'"),
    },
    5: {
        "name": gettext_noop("Lørdagsaften: de store film"),
        "where": "t.media_type = 'movie' AND coalesce(t.runtime, 0) >= 120 AND coalesce(t.rating, 0) >= 7.3 "
        "AND t.vote_count >= 1000",
    },
    6: {
        "name": gettext_noop("Søndagshygge"),
        "where": _GENRE_IN.format("'comedy', 'family', 'animation', 'romance'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller', 'war', 'crime'")
        + " AND coalesce(t.rating, 0) >= 6.5",
    },
}

SKIP_POOL = 6  # the evening row picks from this many times the row when other rows' titles are left out
UNFINISHED_AFTER = datetime.timedelta(
    days=21
)  # left this long, a series counts as unfinished
PERSON_MIN = 3  # a person counts as recurring in this many of the user's titles
PERSON_POOL = 15  # the row turns among this many of the most recurring
PERSON_REST_DAYS = 7  # someone shown in the row waits this many days before coming back
PERSON_HISTORY_SECONDS = 40 * 86400
CAST_BILLING = 4  # actors billed this high count
TRENDING_PAGES = 3
TRENDING_SECONDS = 6 * 60 * 60
TOP = 10


DAYTIME = {
    "name": gettext_noop("Et afsnit eller to"),
    "where": "t.media_type = 'tv' AND coalesce(t.runtime, 0) BETWEEN 15 AND 50 AND coalesce(t.rating, 0) >= 6.8",
}
WEEKEND_MORNING = {
    "name": gettext_noop("Weekendmorgen for hele familien"),
    "where": _GENRE_IN.format("'family', 'animation'")
    + " AND "
    + _GENRE_NOT.format("'horror', 'thriller', 'war'")
    + " AND coalesce(t.rating, 0) >= 6.5",
    "tags": ("boernevenlig",),
}
LATE = {
    "name": gettext_noop("Sent oppe: noget der holder dig vågen"),
    "where": _GENRE_IN.format("'thriller', 'mystery', 'horror'")
    + " AND coalesce(t.rating, 0) >= 6.5 "
    "AND coalesce(t.runtime, 0) <= 130",
    "tags": ("nervepirrende", "gaadefuld", "uhygge"),
}
# With tags in the catalog the evening rows lean on them too (integrations.tags)
OCCASION_TAGS = {
    "Hyggelige film til fredag": ("hyggelig", "feelgood", "sjov", "eventyr"),
    "Søndagshygge": ("hyggelig", "feelgood"),
}
OCCASION_AVOID = {"Kort og godt til en hverdagsaften": ("moerk", "barsk", "krig")}


def occasion_for(now=None):
    """The occasion (a dict of OCCASIONS and the rest) for this hour."""
    now = timezone.localtime(now) if now else timezone.localtime()
    weekday, hour = now.weekday(), now.hour
    if hour >= 23 or hour < 4:
        return LATE
    if weekday in (5, 6) and hour < 12:
        return WEEKEND_MORNING
    if weekday < 5 and hour < 15:
        return DAYTIME
    return OCCASIONS[weekday]


OCCASION_TAG_LIFT = 8  # match points a title with the occasion's tags is moved up


def _occasion_sql(found):
    """(where, order) on t and s for an occasion; with tags in the catalog, titles with its
    tags join the row and come first, and its avoided tags are left out."""
    from integrations import tags

    where, order = found["where"], "s.exact DESC"
    if not tags.available():
        return where, order
    wanted = found.get("tags") or OCCASION_TAGS.get(found["name"], ())
    if wanted:
        listed = ", ".join(f"'{t}'" for t in wanted)
        tagged = (
            f"t.idx IN (SELECT idx FROM c.title_tags WHERE keep AND tag IN ({listed}))"
        )
        if "tags" in found:
            where = f"({where}) OR ({tagged} AND coalesce(t.rating, 0) >= 6.5 AND coalesce(t.runtime, 0) <= 140)"
        order = f"s.exact + CASE WHEN {tagged} THEN {OCCASION_TAG_LIFT} ELSE 0 END DESC"
    avoid = OCCASION_AVOID.get(found["name"], ())
    if avoid:
        listed = ", ".join(f"'{t}'" for t in avoid)
        where = f"({where}) AND t.idx NOT IN (SELECT idx FROM c.title_tags WHERE keep AND tag IN ({listed}))"
    return where, order


def occasion(user, now=None, skip=(), media_type=None):
    """The row for this hour; skip: titles other rows on the page show, media_type: a library page's."""
    from app import discover

    ctx = discover.context(user)
    evening = OCCASIONS[
        timezone.localtime(now).weekday() if now else timezone.localdate().weekday()
    ]
    now_row = occasion_for(now)
    titles = []
    for found in (now_row, evening) if now_row is not evening else (now_row,):
        where, order = _occasion_sql(found)
        where, params = f"NOT s.seen AND ({where})", {}
        if media_type:
            where += " AND t.media_type = $kind"
            params["kind"] = media_type
        limit = ROW_SIZE * SKIP_POOL if skip else ROW_SIZE
        titles = discover.scored_titles(
            user, ctx, where, params, order=order, limit=limit
        )
        if len(titles) >= MIN_TITLES * 3:
            break  # else (series only, on the films page) the evening's own row
    skip = set(skip)
    return _(found["name"]), [
        t.content_id for t, _m in titles if t.content_id not in skip
    ][:ROW_SIZE]


def unfinished(user, now=None):
    """Series (and films) in progress that the user has not touched for a while, last watched first."""
    from django.db.models import Max

    from app.models import TV, Episode, Movie, Status

    now = now or timezone.now()
    series = list(
        TV.objects.filter(user=user, status=Status.IN_PROGRESS.value).select_related(
            "item"
        )
    )
    last = dict(
        Episode.objects.filter(related_season__related_tv__in=series)
        .values("related_season__related_tv")
        .annotate(last=Max("end_date"))
        .values_list("related_season__related_tv", "last"),
    )
    left = [
        (last.get(tv.id) or tv.created_at, ("tv", str(tv.item.media_id)))
        for tv in series
        if now - (last.get(tv.id) or tv.created_at) >= UNFINISHED_AFTER
    ]
    left += [
        (movie.start_date or movie.created_at, ("movie", str(movie.item.media_id)))
        for movie in Movie.objects.filter(
            user=user, status=Status.IN_PROGRESS.value
        ).select_related("item")
        if now - (movie.start_date or movie.created_at) >= UNFINISHED_AFTER
    ]
    left.sort(key=lambda entry: entry[0], reverse=True)
    found = silo_catalog.find_many(user, [key for _at, key in left])
    return _("Du nåede ikke at se dem færdig"), [
        found[key].content_id for _at, key in left if key in found
    ][:ROW_SIZE]


PEOPLE_SQL = """
WITH mine AS (
    SELECT unnest(strs($seen)) AS mkey, 1.0 AS w
    UNION ALL SELECT unnest(strs($planned)) AS mkey, 0.6 AS w
)
SELECT p.person, any_value(p.name) AS name, sum(m.w) AS w, count(DISTINCT p.idx) AS n
FROM mine m JOIN c.titles t ON t.mkey = m.mkey JOIN c.title_people p ON p.idx = t.idx
WHERE p.role = $role AND (p.role = 'd' OR p.pos <= $billing)
GROUP BY p.person HAVING count(DISTINCT p.idx) >= $least
ORDER BY w DESC, n DESC LIMIT 40
"""


def recurring_people(user, role, ctx=None):
    """[(person id, name, weight, titles)] of the actors ("c") or directors ("d") who turn up most
    in what the user watched and planned, people they follow left out."""
    from app import discover
    from app.models import FollowedPerson

    ctx = ctx or discover.context(user)
    store, _table = discover.scores(ctx)
    if store is None:
        return []
    params = {
        "seen": discover._mkeys(ctx.seen),
        "planned": discover._mkeys(ctx.planned),
        "role": role,
        "billing": CAST_BILLING,
        "least": PERSON_MIN,
    }
    followed = set(
        FollowedPerson.objects.filter(user=user).values_list("person_id", flat=True)
    )
    return [
        (str(row[0]), row[1], float(row[2]), int(row[3]))
        for row in store.rows(PEOPLE_SQL, params)
        if str(row[0]) not in followed
    ]


def person_row(user, role, memo=None, salt=""):
    """ "Mere med X" (an actor) or "Mere fra X" (a director): their titles in Silo the user has not seen."""
    from app import discover

    memo = {} if memo is None else memo
    ctx = discover.context(user)
    people = recurring_people(user, role, ctx)[:PERSON_POOL]
    if not people:
        return None
    # A new face every day: the day's draw, the more recurring the likelier (the square root,
    # so the top few don't win most days), and no one shown the last PERSON_REST_DAYS days
    # (salt: the film page draws apart from the start screen)
    today = timezone.localdate()
    history_key = f"person-row-{user.id}-{role}{salt}"
    history = dict(cache.get(history_key) or {})
    rested = {
        p
        for p, d in history.items()
        if d != today.isoformat()
        and (today - datetime.date.fromisoformat(d)).days < PERSON_REST_DAYS
    }
    rng = random.Random(f"{user.id}-{role}-{today}{salt}")
    order = []
    pool = [p for p in people if p[0] not in rested]
    while pool:
        pick = rng.choices(
            range(len(pool)), weights=[math.sqrt(p[2]) for p in pool], k=1
        )[0]
        order.append(pool.pop(pick))
    # Today's face stays all day; the rested ones only if no one else has enough titles
    order.sort(key=lambda p: history.get(p[0]) != today.isoformat())
    order += [p for p in people if p[0] in rested]
    taken = memo.setdefault("people", set())
    for person, name, _w, _n in order:
        if person in taken:
            continue
        titles = discover.scored_titles(
            user,
            ctx,
            "NOT s.seen AND t.idx IN (SELECT idx FROM c.title_people WHERE person = $person AND role = $role)",
            {"person": str(person), "role": role},
            limit=ROW_SIZE,
        )
        if len(titles) >= PERSON_MIN_TITLES:
            taken.add(person)
            if history.get(person) != today.isoformat():
                history[person] = today.isoformat()
                cache.set(history_key, history, PERSON_HISTORY_SECONDS)
            heading = _("Mere med %(name)s") if role == "c" else _("Mere fra %(name)s")
            return heading % {"name": name}, [t.content_id for t, _m in titles]
    return None


def trending():
    """[(media type, tmdb id)] of today's trending films and series on TMDB, in TMDB's order."""
    key = f"tmdb-trending-day-{timezone.localdate()}"
    found = cache.get(key)
    if found is not None:
        return found
    from app.providers import services, tmdb

    found = []
    try:
        for page in range(1, TRENDING_PAGES + 1):
            answer = services.api_request(
                "tmdb",
                "GET",
                f"{tmdb.base_url}/trending/all/day",
                params={**tmdb.base_params, "page": page},
            )
            found += [
                (entry["media_type"], str(entry["id"]))
                for entry in answer.get("results") or []
                if entry.get("media_type") in ("movie", "tv")
            ]
    except Exception as error:  # noqa: BLE001 - the row waits for the next sync
        logger.info("TMDB trending: %s", error)
        return []
    cache.set(key, found, TRENDING_SECONDS)
    return found


RANK_FUSION_K = 10  # how fast a lower place counts less when the lists are mixed


def fused(*lists):
    """The keys of several best-first lists in one order: each place counts 1 / (k + place) (reciprocal rank fusion)."""
    score = {}
    for keys in lists:
        for place, key in enumerate(dict.fromkeys(keys), 1):
            score[key] = score.get(key, 0.0) + 1 / (RANK_FUSION_K + place)
    return sorted(score, key=lambda key: -score[key])


def top10(user):
    """ "Top 10 i dag": what the world talks about (TMDB's trending today) and watches
    (Trakt's trending and most watched this week) together; the first ten Silo has."""
    from integrations import trakt

    keys = fused(trending(), trakt.charts_now())
    found = silo_catalog.find_many(user, keys)
    ids = [found[key].content_id for key in keys if key in found]
    return _("Top 10 i dag"), list(dict.fromkeys(ids))[:TOP]


HOT_POOL = 150  # hot titles to choose among
HOT_MIN_MATCH = 58  # a hot title must fit the user at least this well
HOT_SHARE = 0.4  # of a title's place: how hot it is (the rest: how well it fits)


def hot(user):
    """ "Hot lige nu til dig": what is watched and talked about now (on SiloTrack, TMDB
    and Trakt, discover.hot_keys) that fits the user, the hottest good fits first."""
    from app import discover

    heat = discover.hot_keys()
    if not heat:
        return None
    ctx = discover.context(user)
    titles = discover.scored_titles(
        user,
        ctx,
        "NOT s.seen AND t.mkey IN (SELECT unnest(strs($hot)))",
        {"hot": list(heat)},
        limit=HOT_POOL,
    )
    good = [(t, m) for t, m in titles if (m or 0) >= HOT_MIN_MATCH]
    if len(good) < MIN_TITLES:
        return None
    good.sort(
        key=lambda e: (
            (1 - HOT_SHARE) * (e[1] or 0) / 100
            + HOT_SHARE * heat.get(f"{e[0].media_type}:{e[0].tmdb_id}", 0)
        ),
        reverse=True,
    )
    return _("Hot lige nu til dig"), [t.content_id for t, _m in good][:ROW_SIZE]
