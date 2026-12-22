"""The order of the rows on a profile's Silo start screen and library pages.

Each time SiloTrack's rows are synced (daily, and when "Til dig" gets a new
mix every hour), the visible rows of a page are put in a new order:
SiloTrack's personal rows, the preset's rows and the server's built-in rows
alike.

The order works like a streaming service's front page:

- "Fortsæt med at se" stays first, then the watchlist, "Senest udgivet",
  the month's own row ("Jul i Silo"); a time-limited row ("Efter X") and
  "Til dig" follow straight after;
- every row gets a score: how personal and timely it is, what time of day
  and week it is (date night on Friday and Saturday evening, short films in
  the morning, family films at weekends, the seasonal row in December), and
  how well a "Til dig" row has done (titles started from it);
- the rows are then picked one by one, best score first, but a row of the
  same kind as the one just above it loses points, so personal rows,
  popular rows, Danish rows, new titles and themes take turns instead of
  sitting in a block;
- a row's score also counts how well its first titles match the user's
  taste, against their other rows (a row of thrillers ranks higher for a
  thriller fan than the same row does for someone else);
- how a row has done is a Thompson draw from its start rate, not a fixed
  number: rows that have been shown little swing more, so they get tried
  higher up now and then, and proven rows settle where they belong;
- a row that shows the same titles, or the same genres, as the row just
  above loses points too, so neighbouring rows look different;
- the themed rows lower down get an hourly shuffle, so the bottom of the
  page changes too;
- rows the user hid or removed keep that and go last.

If the user moves rows around in Silo themselves, the order they chose is
kept: the page is left alone until the start screen is reset from
SiloTrack (the preset is applied again).
"""

import datetime
import hashlib
import logging
import math
import random
from collections import Counter

from django.utils import timezone

logger = logging.getLogger(__name__)

# Kinds of row; two of a kind next to each other lose points
NOW = "now"  # continue, new episodes: things already under way
PERSONAL = "personal"  # picked for this user
MINE = "mine"  # the user's own: watchlist, lists, favourites
SOCIAL = "social"  # what others on SiloTrack watch
LOCAL = "local"  # Danish and Nordic
FRESH = "fresh"  # new on the server or in the world
THEME = "theme"  # moods, genres, eras, formats, collections
TAIL = "tail"  # audiobooks, random picks: always at the bottom

SAME_AS_ABOVE = 25  # points lost for being the same kind as the row above
SAME_AS_TWO_ABOVE = 10
PERSONAL_GAP = 4  # a personal row is due again after this many other rows
PERSONAL_DUE = 10
JITTER = {THEME: 9, FRESH: 4, LOCAL: 4, SOCIAL: 3}
# Rows pinned at the top, in this order when there: continue watching,
# the watchlist, "Senest udgivet", the month's own row ("Jul i Silo",
# December and October only), "Efter X", then "Til dig" (on a library page
# "Film/Serier til dig")
PINNED = ("continue", "watchlist", "released", "season", "after", "foryou")
# Kinds that count as one for spacing: the user's own rows are personal too
FAMILY = {MINE: PERSONAL}

# SiloTrack's own rows by their kind in users.SiloCollection
MANAGED = {
    "after": (PERSONAL, 95),
    "foryou": (PERSONAL, 92),
    "foryou-movie": (PERSONAL, 92),
    "foryou-tv": (PERSONAL, 92),
    "because": (PERSONAL, 80),
    "taste": (PERSONAL, 76),  # "Mere som X og Y": one of the user's taste groups
    "friends": (SOCIAL, 74),
    "season": (THEME, 60),
    "top": (SOCIAL, 58),
    "list": (MINE, 64),
    # The rows from Opdag
    "theme": (THEME, 66),
    "gems": (THEME, 56),
    "kort": (THEME, 52),
    "klassikere": (THEME, 50),
    "boble": (THEME, 48),
    "new": (FRESH, 72),
    "popular": (SOCIAL, 70),
    "people": (FRESH, 60),
    "two": (SOCIAL, 62),
    "series": (MINE, 66),
    "top10": (SOCIAL, 73),
    "hot": (FRESH, 69),
    "occasion": (THEME, 64),
    "unfinished": (MINE, 78),
    "actor": (PERSONAL, 67),
    "director": (PERSONAL, 63),
    "released": (FRESH, 70),
    "danish": (LOCAL, 62),
    "listed": (PERSONAL, 74),
    "rewatch": (MINE, 50),
    "binge": (THEME, 62),
    "mini": (THEME, 61),
    "truestory": (THEME, 58),
    "books": (THEME, 57),
    "awards": (THEME, 59),
    # Library pages only: in place of Silo's "Bedst bedømte", "80'erne", "90'erne", "Dokumentarer"
    "toprated": (THEME, 60),
    "eighties": (THEME, 47),
    "nineties": (THEME, 49),
    "docs": (THEME, 54),
}
# A numbered row of a kind ("Fordi du så" 2 and 3, the fourth theme ...)
# starts this many points lower for each step down
NUMBERED_STEP = 4

# Silo's row types (built in, or a recipe)
TYPES = {
    "continue_watching": (NOW, 100),
    "returning_shows": (NOW, 84),
    "watchlist": (MINE, 76),
    "favorites": (MINE, 46),
    "forgotten_favorites": (MINE, 42),
    "recommended_for_you": (PERSONAL, 62),
    "because_you_watched": (PERSONAL, 70),
    "taste_match": (PERSONAL, 72),
    "similar_users_liked": (PERSONAL, 63),
    "profile_activity_feed": (SOCIAL, 68),
    "trending_on_server": (SOCIAL, 66),
    "most_watched": (SOCIAL, 62),
    "new_to_library": (FRESH, 69),
    "recently_released": (FRESH, 63),
    "trending_discover": (FRESH, 56),
    "critically_acclaimed": (THEME, 46),
    "hidden_gems": (THEME, 47),
    "seasonal_themed": (THEME, 50),
    "genre_roulette": (THEME, 45),
    "mood_collection": (THEME, 46),
    "short_watches": (THEME, 44),
    "format_showcase": (THEME, 36),
    "editorial_spotlight": (THEME, 40),
    "anniversaries": (THEME, 38),
    "collection_posters": (THEME, 48),
    "next_in_series": (TAIL, 10),
    "random": (TAIL, 5),
}

# The preset's rows by their Danish title, where the type alone says too little
TITLES = {
    "Det ser andre på Silo lige nu": (SOCIAL, 78),
    "Populært på Silo denne måned": (SOCIAL, 64),
    "Nyeste afsnit": (NOW, 80),
    "Nye afsnit denne uge": (NOW, 80),
    "Nye sæsoner": (NOW, 82),
    "Dansk": (LOCAL, 73),
    "Danske film": (LOCAL, 60),
    "Danske serier": (LOCAL, 60),
    "Danske klassikere": (LOCAL, 48),
    "Nordisk": (LOCAL, 50),
    "Nordic noir": (LOCAL, 52),
    "Nyeste film": (FRESH, 66),
    "Bedst bedømte": (THEME, 46),
    "Flere samlinger": (THEME, 34),
    "Fortsæt med at lytte": (TAIL, 12),
    "Tilfældige forslag": (TAIL, 5),
    "Dokumentarer": (THEME, 40),
    "Dokumentarserier": (THEME, 40),
}

# Time of day and week: (title, when, points). "when" is a set of
# (part of day, weekend?) pairs; part of day is the eight-hour window the
# sync runs in, in Danish time: night (01-09), day (09-17), evening (17-01)
EVENING, DAY, NIGHT = "evening", "day", "night"
FRIDAY_SATURDAY = {(EVENING, "fri"), (EVENING, "sat")}
WEEKEND_DAY = {(DAY, "sat"), (DAY, "sun")}
TIMED = [
    ("Date night", FRIDAY_SATURDAY, 22),
    ("Familiefilmaften", FRIDAY_SATURDAY | WEEKEND_DAY, 18),
    ("Fredagshygge for hele familien", {(EVENING, "fri"), *WEEKEND_DAY}, 18),
    ("Animation for hele familien", WEEKEND_DAY, 14),
    (
        "På kanten af sædet",
        {(EVENING, d) for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")},
        8,
    ),
    ("Hjernevridere", {(EVENING, d) for d in ("sat", "sun")}, 8),
    ("Efter midnat", {(EVENING, d) for d in ("fri", "sat")}, 10),
    ("Kort og godt", {(NIGHT, d) for d in ("mon", "tue", "wed", "thu", "fri")}, 14),
    (
        "Under 90 minutter",
        {(NIGHT, d) for d in ("mon", "tue", "wed", "thu", "fri")},
        12,
    ),
    ("Hyggegensyn", {(NIGHT, "sun"), (DAY, "sun")}, 12),
    ("Stille søndag", {(DAY, "sun"), (NIGHT, "sun")}, 16),
    ("Feel-good", {(EVENING, "sun"), (EVENING, "mon")}, 8),
    ("Nyeste afsnit", {(DAY, d) for d in ("mon", "tue", "wed", "thu", "fri")}, 4),
    ("Dokumentarer", {(DAY, d) for d in ("sat", "sun")}, 8),
    (
        "Under 100 minutter",
        {(NIGHT, d) for d in ("mon", "tue", "wed", "thu", "fri")},
        14,
    ),
    ("Klassikere du mangler", {(EVENING, "sun"), (DAY, "sun")}, 10),
]
# Finer windows now that the rows are ordered every hour (Danish time): extra
# points on top of TIMED for the hours a row fits best
MORNING, MIDDAY, AFTERNOON, PRIME, LATE, SMALL_HOURS = (
    "morning",
    "midday",
    "afternoon",
    "prime",
    "late",
    "small",
)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri")
EVERY_DAY = (*WEEKDAYS, "sat", "sun")
TIMED_HOURS = [
    ("Date night", {(PRIME, "fri"), (PRIME, "sat")}, 8),
    ("Familiefilmaften", {(AFTERNOON, "sat"), (AFTERNOON, "sun"), (PRIME, "fri")}, 6),
    ("Animation for hele familien", {(MORNING, "sat"), (MORNING, "sun")}, 8),
    (
        "Efter midnat",
        {(LATE, d) for d in EVERY_DAY} | {(SMALL_HOURS, d) for d in EVERY_DAY},
        8,
    ),
    ("På kanten af sædet", {(LATE, d) for d in EVERY_DAY}, 6),
    (
        "Kort og godt",
        {(MIDDAY, d) for d in WEEKDAYS} | {(MORNING, d) for d in WEEKDAYS},
        6,
    ),
    ("Under 90 minutter", {(PRIME, d) for d in ("mon", "tue", "wed", "thu")}, 6),
    ("Nyeste afsnit", {(AFTERNOON, d) for d in WEEKDAYS}, 4),
    ("Stille søndag", {(MORNING, "sun"), (MIDDAY, "sun")}, 6),
    ("Feel-good", {(PRIME, "sun"), (PRIME, "mon")}, 4),
]
SEASON_BOOST = {12: 12, 10: 10}  # the seasonal rows in December and October
ROTATE_HOURS = (
    1  # the order's shuffle turns with Opdag's rows (discover_more.ROTATE_HOURS)
)
STARTED_GOOD = 0.08  # a "Til dig" row where this share of titles got started
STARTED_SHOWN_ENOUGH = (
    30  # first-screen showings (SiloCollection.shown_recent) before a row is judged
)
LEARNED_POINTS = (
    12  # the most a row moves for how it does (two rows of the same kind are 25 apart)
)
FIRST_SCREEN = 10  # titles of a row seen before scrolling (silo_collections.SEEN_FIRST)
RELEVANCE_POINTS = (
    10  # the most a row moves for how well its first titles match the user
)
RELEVANCE_PER_MATCH = 0.5  # points per match point (0..100) over the user's middle row
OVERLAP_POINTS = 20  # lost by a row whose first titles are all in the row above
ALIKE_POINTS = 12  # lost by a row whose genres are the same as the row above


def _signature(row):
    """What identifies a row from one sync to the next."""
    config = row.get("config") or row.get("user_config") or {}
    if config.get("user_collection_id"):
        return f"c:{config['user_collection_id']}"
    if row.get("section_id"):
        return f"s:{row['section_id']}"
    return f"t:{row.get('section_type') or row.get('user_section_type') or ''}:{row.get('title') or ''}"


def _danish_title(title):
    from integrations import silo_preset

    for danish, english in silo_preset.EN_TITLES.items():
        if title == english:
            return danish
    return title


def part_of_day(now=None):
    """('evening' | 'day' | 'night', 'mon'..'sun') for Danish local time."""
    local = timezone.localtime(now or timezone.now())
    # The night window starts at 01:00; before that it is still the evening
    shifted = local - datetime.timedelta(hours=1)
    hour = shifted.hour
    part = NIGHT if hour < 8 else DAY if hour < 16 else EVENING
    return part, ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[shifted.weekday()]


def hour_of_day(now=None):
    """(part of the day in the finer windows, 'mon'..'sun') for Danish local time.

    The day turns at 02:00: a Friday's late film is still Friday's.
    """
    local = timezone.localtime(now or timezone.now())
    shifted = local - datetime.timedelta(hours=2)
    hour = local.hour
    part = (
        LATE
        if hour < 2
        else SMALL_HOURS
        if hour < 6
        else MORNING
        if hour < 10
        else MIDDAY
        if hour < 14
        else AFTERNOON
        if hour < 18
        else PRIME
        if hour < 22
        else LATE
    )
    return part, ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[shifted.weekday()]


# Silo's own row types of the retired start screen rows, for rows renamed by
# hand: (type, config key, values); None matches any config
RETIRED_TYPES = (
    ("genre_roulette", None, None),
    ("short_watches", None, None),
    ("hidden_gems", None, None),
    ("forgotten_favorites", None, None),
    ("profile_activity_feed", None, None),
    ("format_showcase", "format", ("4k",)),
    ("most_watched", "window", ("week",)),
    ("editorial_spotlight", "subject_type", ("director", "actor")),
    (
        "mood_collection",
        "mood",
        (
            "feel_good",
            "edge_of_seat",
            "mind_bending",
            "date_night",
            "comfort",
            "after_midnight",
        ),
    ),
)


def retired(row, sections=None):
    """Whether a start screen row is one of silo_preset.RETIRED_HOME_ROWS.

    By its title (Danish or English), or for a row the preset added, by its
    type. Silo's built-in rows are never retired by type.
    """
    from integrations import silo_preset

    section = (sections or {}).get(str(row.get("section_id") or row.get("id") or ""))
    section_type, config = _type_and_config(row, sections)
    if config.get("user_collection_id") or ((section or {}).get("config") or {}).get(
        "user_collection_id"
    ):
        return False  # SiloTrack's own rows and the user's lists ("Skjulte perler" from Opdag)
    titles = {
        row.get("title") or "",
        row.get("user_title") or "",
        (section or {}).get("title") or "",
    }
    if {_danish_title(t) for t in titles if t} & set(silo_preset.RETIRED_HOME_ROWS):
        return True
    if section_type in silo_preset.RETIRED_HOME_TYPES:
        return True  # Silo's own "Because you watched": SiloTrack's "Fordi du så" rows do it
    added = row.get("is_user_added") or (section or {}).get("is_custom")
    if not added:
        return False
    for kind, key, values in RETIRED_TYPES:
        if section_type == kind and (key is None or config.get(key) in values):
            return True
    return False


def _jitter(seed, signature, kind):
    spread = JITTER.get(kind, 0)
    if not spread:
        return 0
    digest = hashlib.blake2b(f"{seed}|{signature}".encode(), digest_size=4).digest()
    return (int.from_bytes(digest, "big") / 0xFFFFFFFF * 2 - 1) * spread


def _type_and_config(row, sections):
    """A row's type and config; a server row's come from the page's sections.

    The profile's overrides of a server row only name its section_id, so the
    type ("continue_watching", ...) is looked up in sections (section_id ->
    the section as /profile/sections/settings lists it).
    """
    config = row.get("config") or row.get("user_config") or {}
    section_type = row.get("section_type") or row.get("user_section_type") or ""
    section = (sections or {}).get(str(row.get("section_id") or ""))
    if section:
        section_type = section_type or section.get("section_type") or ""
        config = {**(section.get("config") or {}), **config}
    return section_type, config


def pin(row, links, sections=None):
    """Which of PINNED a row is, or None."""
    section_type, config = _type_and_config(row, sections)
    title = _danish_title(row.get("title") or "")
    collection = str(config.get("user_collection_id") or "")
    link = links.get(collection) if collection else None
    if title == "Fortsæt med at se" or (
        section_type == "continue_watching"
        and config.get("continue_type") != "listening"
        and title != "Fortsæt med at lytte"
    ):
        return "continue"
    if title == "Din huskeliste" or section_type == "watchlist":
        return "watchlist"
    if link is not None and link.kind in ("released", "season", "after"):
        return link.kind
    if link is not None and link.kind.startswith("foryou"):
        return "foryou"
    return None


def classify(row, links, sections=None):
    """(kind, base score) of a row. links: collection id -> SiloCollection."""
    section_type, config = _type_and_config(row, sections)
    collection = config.get("user_collection_id")
    if collection:
        link = links.get(str(collection))
        # A library page's row ("movie.theme") ranks as its start screen row ("theme")
        managed = link.kind.rpartition(".")[2] if link is not None else None
        if link is not None and managed in MANAGED:
            kind, base = MANAGED[managed]
            key = str(getattr(link, "key", "") or "")
            number = int(key) if key.isdigit() and link.kind != "list" else 1
            return kind, base - NUMBERED_STEP * (number - 1)
        return MANAGED["list"]
    title = _danish_title(row.get("title") or "")
    if title in TITLES:
        return TITLES[title]
    if (
        section_type == "continue_watching"
        and config.get("continue_type") == "listening"
    ):
        return TAIL, 12
    if section_type in TYPES:
        return TYPES[section_type]
    return THEME, 42


def _score(
    row, kind, base, link, when, month, seed, average=None, hour=None, pooled=None
):
    title = _danish_title(row.get("title") or "")
    signature = _signature(row)
    rng = None
    if link is not None and average:
        rng = random.Random(f"{seed}|{signature}")
    # A row with a start rate to draw from explores through the draw; the rest keep the shuffle
    drawn = rng is not None and started_rate(link, pooled) is not None
    score = base + (0 if drawn else _jitter(seed, signature, kind))
    for name, times, points in TIMED:
        if title == name and when in times:
            score += points
    for name, times, points in TIMED_HOURS:
        if title == name and hour in times:
            score += points
    if (link is not None and link.kind.rpartition(".")[2] == "season") or row.get(
        "section_type"
    ) == "seasonal_themed":
        score += SEASON_BOOST.get(month, 0)
    score += learned(link, average, pooled, rng)
    return score


LOOK_HALF_AT = (
    6  # a row this far down the page is looked at half as much as the top row
)
LOOK_LEAST = 0.15
PRIOR_SHOWN = (
    20  # every row type's rate over all users counts as this many showings of the row
)
POOLED_KEY = "silo-row-rates-pooled"
POOLED_SECONDS = 60 * 60


def looked_at(position):
    """How much of the attention the top row gets a row this far down gets (position-based model)."""
    if position is None:
        return 1.0
    return max(LOOK_LEAST, 1 / (1 + position / LOOK_HALF_AT))


def pooled_rates():
    """{row kind: start rate over every user's rows of that kind}, plus "" for all rows (kept an hour).

    A new user's rows, and rows shown little, are judged by these until their own counts say more.
    """
    from django.core.cache import cache

    found = cache.get(POOLED_KEY)
    if found is not None:
        return found
    from users.models import SiloCollection

    totals = {}
    for kind, shown, started in (
        SiloCollection.objects.exclude(kind__in=("layout", "list"))
        .filter(
            shown_recent__gt=0,
        )
        .values_list("kind", "shown_recent", "started_recent")
    ):
        base = kind.rpartition(".")[2]
        for key in (base, ""):
            s, t = totals.get(key, (0.0, 0.0))
            totals[key] = (s + shown, t + min(started, shown))
    found = {
        key: started / shown
        for key, (shown, started) in totals.items()
        if shown >= STARTED_SHOWN_ENOUGH
    }
    cache.set(POOLED_KEY, found, POOLED_SECONDS)
    return found


def started_rate(link, pooled=None):
    """The share of a row's first-screen titles the user started (showings weighed by how far
    down the row sat), drawn towards its kind's rate over all users while it has shown little;
    None when neither says anything yet."""
    if link is None:
        return None
    pooled = pooled_rates() if pooled is None else pooled
    prior = pooled.get(link.kind.rpartition(".")[2], pooled.get(""))
    if prior is None:
        if link.shown_recent < STARTED_SHOWN_ENOUGH:
            return None
        return link.started_recent / link.shown_recent
    return (link.started_recent + PRIOR_SHOWN * prior) / (
        link.shown_recent + PRIOR_SHOWN
    )


def drawn_rate(link, pooled=None, rng=None):
    """A draw from what a row's start rate may be (Thompson sampling), or None.

    Beta(started + prior share, not started + the rest), the prior being the
    kind's rate over all users as PRIOR_SHOWN showings. Little shown: wide
    draws; much shown: the row's own rate.
    """
    if link is None:
        return None
    pooled = pooled_rates() if pooled is None else pooled
    prior = pooled.get(link.kind.rpartition(".")[2], pooled.get(""))
    shown = max(0.0, float(link.shown_recent or 0))
    started = min(shown, max(0.0, float(link.started_recent or 0)))
    if prior is None:
        if shown < STARTED_SHOWN_ENOUGH:
            return None
        alpha, beta = started + 1, shown - started + 1
    else:
        alpha = started + PRIOR_SHOWN * prior + 0.5
        beta = shown - started + PRIOR_SHOWN * (1 - prior) + 0.5
    return (rng or random).betavariate(alpha, beta)


def learned(link, average=None, pooled=None, rng=None):
    """Points for how a row does: rows the user starts titles from more than their others go up.

    Against the user's own average over their rows (some start many titles
    from Silo, some few), at most LEARNED_POINTS either way; with no average
    yet, the plain threshold.
    """
    rate = (
        started_rate(link, pooled)
        if rng is None or not average
        else drawn_rate(link, pooled, rng)
    )
    if rate is None:
        return 0
    if not average:
        return 6 if rate >= STARTED_GOOD else -8 if not link.started_count else 0
    return max(
        -LEARNED_POINTS,
        min(LEARNED_POINTS, round((rate / average - 1) * LEARNED_POINTS)),
    )


def _alike(one, other):
    """0..1: how alike two rows' first screens are, (overlap, genre likeness)."""
    if not one or not other:
        return 0.0, 0.0
    a, b = one["ids"], other["ids"]
    overlap = len(a & b) / min(len(a), len(b)) if a and b else 0.0
    ga, gb = one["genres"], other["genres"]
    dot = sum(v * gb.get(k, 0) for k, v in ga.items())
    norm = math.sqrt(sum(v * v for v in ga.values())) * math.sqrt(
        sum(v * v for v in gb.values())
    )
    return overlap, (dot / norm if norm else 0.0)


def order(rows, links=None, now=None, seed="", sections=None, facts=None):
    """The rows in their new order (the same dicts, positions renumbered).

    Rows the user hid or removed go last, in their old order. facts:
    collection id -> {"points": relevance points, "ids": first titles,
    "genres": Counter} (row_facts), for SiloTrack's own rows.
    """
    links = links or {}
    facts = facts or {}
    now = now or timezone.now()
    when = part_of_day(now)
    hour = hour_of_day(now)
    month = timezone.localtime(now).month
    local = timezone.localtime(now)
    seed = f"{seed}|{local.date().isoformat()}|{local.hour // ROTATE_HOURS}"
    rows = sorted(rows, key=lambda r: r.get("position", 0))
    visible = [r for r in rows if not (r.get("hidden") or r.get("removed"))]
    away = [r for r in rows if r.get("hidden") or r.get("removed")]

    pooled = pooled_rates() if links else {}
    rates = [
        r
        for r in (started_rate(link, pooled) for link in links.values())
        if r is not None
    ]
    average = sum(rates) / len(rates) if len(rates) >= 3 else None
    scored = []
    for row in visible:
        kind, base = classify(row, links, sections)
        _type, config = _type_and_config(row, sections)
        collection = str(config.get("user_collection_id") or "")
        link = links.get(collection)
        fact = facts.get(collection) if collection else None
        score = _score(row, kind, base, link, when, month, seed, average, hour, pooled)
        if fact:
            score += fact.get("points", 0)
        scored.append((row, kind, score, link, fact))

    def pinned(item):
        which = pin(item[0], links, sections)
        return None if which is None else PINNED.index(which)

    top = []
    for item in sorted(
        (item for item in scored if pinned(item) is not None), key=pinned
    ):
        if pinned(item) not in [pinned(t) for t in top]:
            top.append(item)
    rest = [item for item in scored if item not in top]
    tail = sorted((item for item in rest if item[1] == TAIL), key=lambda item: -item[2])
    pool = [item for item in rest if item[1] != TAIL]

    result = list(top)
    since_personal = 0
    while pool:
        above = [FAMILY.get(item[1], item[1]) for item in result[-2:]]
        above_facts = [item[4] for item in result[-2:]]

        def adjusted(
            item, above=above, above_facts=above_facts, since_personal=since_personal
        ):
            score = item[2]
            for weight, fact in zip(
                (0.5, 1.0)[2 - len(above_facts) :], above_facts, strict=True
            ):
                overlap, alike = _alike(item[4], fact)
                score -= weight * (OVERLAP_POINTS * overlap + ALIKE_POINTS * alike)
            family = FAMILY.get(item[1], item[1])
            if above and family == above[-1]:
                score -= SAME_AS_ABOVE
            if len(above) > 1 and family == above[-2]:
                score -= SAME_AS_TWO_ABOVE
            if item[1] in (PERSONAL, MINE) and since_personal >= PERSONAL_GAP:
                score += PERSONAL_DUE
            return score

        best = max(pool, key=adjusted)
        pool.remove(best)
        result.append(best)
        since_personal = 0 if best[1] in (PERSONAL, MINE) else since_personal + 1
    result += tail

    ordered = [item[0] for item in result] + away
    for position, row in enumerate(ordered):
        row["position"] = position
    return ordered


def _record(user, scope):
    from users.models import SiloCollection

    return SiloCollection.objects.filter(user=user, kind="layout", key=scope).first()


def moved_by_user(user, scope, rows):
    """True when the visible rows are not in the order SiloTrack last left them."""
    record = _record(user, scope)
    if record is None or record.error == "manual":
        return record is not None
    last = list(record.members or ())
    if not last:
        return False
    now_order = [
        _signature(r)
        for r in sorted(rows, key=lambda r: r.get("position", 0))
        if not (r.get("hidden") or r.get("removed"))
    ]
    known = set(last)
    common_now = [s for s in now_order if s in known]
    common_last = [s for s in last if s in set(common_now)]
    if common_now != common_last:
        record.error = "manual"
        record.save(update_fields=["error"])
        logger.info(
            "Silo rows for %s on %s were rearranged by hand; leaving them",
            user.id,
            scope,
        )
        return True
    return False


def remember(user, scope, rows):
    """Keep the visible order just written, to notice a change by hand later."""
    from users.models import SiloCollection

    signatures = [
        _signature(r) for r in rows if not (r.get("hidden") or r.get("removed"))
    ]
    SiloCollection.objects.update_or_create(
        user=user,
        kind="layout",
        key=scope,
        defaults={"members": signatures, "error": "", "synced_at": timezone.now()},
    )


def forget(user):
    """The start screen was reset: arrange the rows again from the next sync."""
    from users.models import SiloCollection

    SiloCollection.objects.filter(user=user, kind="layout").delete()


def arrange(user, rows, scope, links, sections=None):
    """Put the rows in a new order for this sync, or None to leave them.

    rows: the page's overrides. scope: "home" or "library-<id>".
    sections: section_id -> the page's section (for server rows' types).
    """
    if moved_by_user(user, scope, rows):
        return None
    try:
        facts = row_facts(user, rows, links, sections)
    except Exception:
        logger.exception("Row facts for %s on %s", user.id, scope)
        facts = {}
    return order(rows, links, seed=f"{user.id}|{scope}", sections=sections, facts=facts)


def row_facts(user, rows, links, sections=None):
    """{collection id: {"points", "ids", "genres"}} for SiloTrack's visible rows.

    points: how well the row's first titles match the user (discover's
    match, 0..100) against their middle row, RELEVANCE_PER_MATCH a point and
    at most RELEVANCE_POINTS either way. Rows SiloTrack picked for the user
    ("Til dig", "Fordi du så") are about them already and get none.
    """
    from app import discover
    from integrations import silo_catalog

    firsts = {}
    for row in rows:
        if row.get("hidden") or row.get("removed"):
            continue
        _type, config = _type_and_config(row, sections)
        collection = str(config.get("user_collection_id") or "")
        link = links.get(collection) if collection else None
        if link is None or link.kind in ("layout", "list"):
            continue
        ids = [
            str(c) for c in (getattr(link, "members", None) or ())[:FIRST_SCREEN] if c
        ]
        if ids:
            firsts[collection] = (link, ids)
    if not firsts:
        return {}
    every = {c for _link, ids in firsts.values() for c in ids}
    titles = silo_catalog.get_many(list(every))
    ctx = discover.context(user)
    found = discover.matches(ctx, every) if ctx.weight_total else {}
    facts, means = {}, {}
    for collection, (link, ids) in firsts.items():
        genres = Counter()
        for cid in ids:
            title = titles.get(cid)
            if title is not None:
                genres.update(discover.genre_keys(title))
        facts[collection] = {"points": 0, "ids": set(ids), "genres": genres}
        scored = [found[cid][0] for cid in ids if cid in found]
        managed = link.kind.rpartition(".")[2]
        if len(scored) >= 3 and MANAGED.get(managed, (None,))[0] != PERSONAL:
            means[collection] = sum(scored) / len(scored)
    if len(means) >= 3:
        middle = sorted(means.values())[len(means) // 2]
        for collection, mean in means.items():
            points = (mean - middle) * RELEVANCE_PER_MATCH
            facts[collection]["points"] = max(
                -RELEVANCE_POINTS, min(RELEVANCE_POINTS, points)
            )
    return facts
