"""What Opdag has shown a user without them opening it, and which kinds of
rows they open from, so rows do not keep offering the same titles and the
rows that work for someone move up.

Only cards that were on the screen count (the page reports them as they
come into view, at most once per rotation of the rows, see
discover_more.IMPRESSION_HOURS). Showings fade: one counts half after
FADE_DAYS, so a title shown a lot a month ago is offered afresh. Opening a
title's page clears it and counts for the row it was opened from.
"""

import random
import time

from django.core.cache import cache

KEEP_DAYS = 21
FADE_DAYS = 5  # a showing counts half after this long
FREE_SHOWINGS = 3  # shown this often (faded), nothing happens yet
POINTS_PER_SHOWING = 3  # then it drops this much per showing …
MOST_POINTS = 15  # … up to this
MOST_KEPT = 800

# Rows Opdag may move up or down; the rest keep their place
LEARNED_ROWS = (
    "new-for-you",
    "themes",
    "rated",
    "two",
    "friends",
    "kort",
    "klassikere",
    "gems",
    "boble",
    "popular",
)
ROW_FADE_DAYS = 30
ROWS_SECONDS = 120 * 24 * 60 * 60
PRIOR_OPENED = 1.0  # every row starts as if opened once in twenty showings
PRIOR_SHOWN = 20.0
EXPLORE = 0.35
PAGE_ORDER = 0.01


def _key(user):
    return f"opdag-shown-{user.id}"


def _rows_key(user):
    return f"opdag-rows-{user.id}"


def _load(user):
    found = cache.get(_key(user))
    return found if isinstance(found, dict) else {}


def _faded(value, when, now, days):
    return value * 0.5 ** (max(0.0, now - when) / (days * 86400))


def record(user, content_ids, slot, row=None):
    """Count titles that came into view in this rotation slot (once per slot)."""
    ids = [c for c in dict.fromkeys(content_ids) if c]
    if not ids:
        return
    shown = _load(user)
    now = time.time()
    new = 0
    for cid in ids:
        count, last_slot, when = shown.get(cid, (0.0, "", now))
        if last_slot == slot:
            continue
        shown[cid] = (_faded(count, when, now, FADE_DAYS) + 1, slot, now)
        new += 1
    if len(shown) > MOST_KEPT:
        shown = dict(
            sorted(shown.items(), key=lambda kv: kv[1][2], reverse=True)[:MOST_KEPT]
        )
    cache.set(_key(user), shown, KEEP_DAYS * 24 * 60 * 60)
    if row and new:
        _count_row(user, row, shown=new)


def opened(user, content_id, row=None):
    """The user opened the title: it starts afresh, and its row did its job."""
    shown = _load(user)
    if content_id in shown:
        del shown[content_id]
        cache.set(_key(user), shown, KEEP_DAYS * 24 * 60 * 60)
    silo = cache.get(_silo_key(user))
    if isinstance(silo, dict) and content_id in silo:
        del silo[content_id]
        cache.set(_silo_key(user), silo, KEEP_DAYS * 24 * 60 * 60)
    if row:
        _count_row(user, row, opened=1)


def _silo_key(user):
    return f"silo-shown-{user.id}"


# Passing a title over says something only when the user chose from those rows: one who
# started something from them lately (picked_from_rows) passed the rest over; one who
# only watches what they search for may never have looked. Then a showing counts this much.
CHOOSING_DAYS = 3
NOT_CHOOSING_WEIGHT = 0.34


def _choosing_key(user):
    return f"silo-row-picked-{user.id}"


def picked_from_rows(user):
    """The user started a title from one of their Silo rows: they choose from them."""
    cache.set(_choosing_key(user), time.time(), CHOOSING_DAYS * 24 * 60 * 60)


def choosing(user):
    """Whether the user started something from their Silo rows in the last CHOOSING_DAYS."""
    return cache.get(_choosing_key(user)) is not None


def record_silo(user, content_ids):
    """Titles on the first screen of a Silo row while the user watches there: once a day each.

    Seen titles leave the rows, so one that stays shown day after day is
    one the user passes over; it counts like an Opdag card that was not opened
    (in full when the user chose something else from the rows lately, see choosing).
    """
    ids = [c for c in dict.fromkeys(content_ids) if c]
    if not ids:
        return
    weight = 1.0 if choosing(user) else NOT_CHOOSING_WEIGHT
    shown = cache.get(_silo_key(user))
    shown = shown if isinstance(shown, dict) else {}
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    for cid in ids:
        count, last_day, when = shown.get(cid, (0.0, "", now))
        if last_day != day:
            shown[cid] = (_faded(count, when, now, FADE_DAYS) + weight, day, now)
    if len(shown) > MOST_KEPT:
        shown = dict(
            sorted(shown.items(), key=lambda kv: kv[1][2], reverse=True)[:MOST_KEPT]
        )
    cache.set(_silo_key(user), shown, KEEP_DAYS * 24 * 60 * 60)


def penalties(user):
    """{content id: match points to take off} for titles shown often, never opened.

    Showings in Opdag and on Silo's first screen count together.
    """
    now = time.time()
    cutoff = now - KEEP_DAYS * 24 * 60 * 60
    silo = cache.get(_silo_key(user))
    counts = {}
    for store in (_load(user), silo if isinstance(silo, dict) else {}):
        for cid, (count, _slot, when) in store.items():
            if when >= cutoff:
                counts[cid] = counts.get(cid, 0.0) + _faded(count, when, now, FADE_DAYS)
    return {
        cid: min(MOST_POINTS, round(POINTS_PER_SHOWING * (count - FREE_SHOWINGS), 1))
        for cid, count in counts.items()
        if count > FREE_SHOWINGS
    }


def reorder(user, found):
    """[(title, match)] sorted by match less the penalty, keeping the shown match."""
    tired = penalties(user)
    if not tired:
        return found
    return sorted(
        found, key=lambda f: (f[1] or 0) - tired.get(f[0].content_id, 0), reverse=True
    )


# Which rows work for this user ------------------------------------------------------------


def _count_row(user, row, shown=0, opened=0):
    if row not in LEARNED_ROWS:
        return
    rows = cache.get(_rows_key(user)) or {}
    now = time.time()
    s, o, when = rows.get(row, (0.0, 0.0, now))
    rows[row] = (
        _faded(s, when, now, ROW_FADE_DAYS) + shown,
        _faded(o, when, now, ROW_FADE_DAYS) + opened,
        now,
    )
    cache.set(_rows_key(user), rows, ROWS_SECONDS)


def row_stats(user):
    """{row: (shown, opened)} faded to now, for the rows Opdag learns about."""
    now = time.time()
    return {
        row: (_faded(s, when, now, ROW_FADE_DAYS), _faded(o, when, now, ROW_FADE_DAYS))
        for row, (s, o, when) in (cache.get(_rows_key(user)) or {}).items()
    }


POOLED_ROWS_KEY = "opdag-rows-pooled"
POOLED_ROWS_SECONDS = 60 * 60
POOLED_ENOUGH = 40  # showings over all users before a row's pooled rate is used


def pooled_row_rates():
    """{row: share of showings opened from, over all users} (kept an hour), for rows shown enough."""
    found = cache.get(POOLED_ROWS_KEY)
    if found is not None:
        return found
    from django.contrib.auth import get_user_model

    user_ids = list(
        get_user_model().objects.filter(is_active=True).values_list("id", flat=True)
    )
    keys = [_rows_key(SimpleUser(user_id)) for user_id in user_ids]
    stored_all = cache.get_many(keys) if keys else {}
    now = time.time()
    totals = {}
    for stored in stored_all.values():
        if not stored:
            continue
        for row, (s_raw, o_raw, when) in stored.items():
            shown = _faded(s_raw, when, now, ROW_FADE_DAYS)
            opened = _faded(o_raw, when, now, ROW_FADE_DAYS)
            s, o = totals.get(row, (0.0, 0.0))
            totals[row] = (s + shown, o + min(opened, shown))
    found = {row: o / s for row, (s, o) in totals.items() if s >= POOLED_ENOUGH}
    cache.set(POOLED_ROWS_KEY, found, POOLED_ROWS_SECONDS)
    return found


class SimpleUser:
    """Just an id, for reading a user's stored counts."""

    def __init__(self, user_id):
        self.id = user_id


def row_order(user, slot):
    """{row: position} for the rows Opdag learns about, best first.

    Each row's chance of being opened from is drawn from what is known of
    it (a damped Thompson sample): a row that works rises, a row seldom
    opened from sinks but still gets a turn now and then. The draw holds for the rotation slot, so
    the page does not reshuffle on every load.
    """
    stats = row_stats(user)
    pooled = pooled_row_rates()
    rng = random.Random(f"{user.id}-{slot}-rows")
    draws = {}
    for position, row in enumerate(LEARNED_ROWS):
        shown, opened = stats.get(row, (0.0, 0.0))
        # The prior: how often everyone opens from this row, as PRIOR_SHOWN showings
        prior = min(0.95, max(0.01, pooled.get(row, PRIOR_OPENED / PRIOR_SHOWN)))
        alpha = PRIOR_SHOWN * prior + opened
        beta = PRIOR_SHOWN * (1 - prior) + max(0.0, shown - opened)
        mean = alpha / (alpha + beta)
        # A damped draw: mostly what is known, a little chance; the page's
        # own order counts until a row's numbers say otherwise
        draws[row] = (
            mean
            + EXPLORE * (rng.betavariate(alpha, beta) - mean)
            - position * PAGE_ORDER
        )
    ordered = sorted(LEARNED_ROWS, key=lambda r: -draws[r])
    return {row: number for number, row in enumerate(ordered)}


# A row's first screen, turned every hour -------------------------------------------------

FRESH_HEAD = 3  # the row's best few stay where they are (until passed over too often)
FRESH_SCREEN = 10  # what a TV shows of a row before the user scrolls
FRESH_POOL = 24  # the rest of the first screen is drawn from this many
FRESH_POINTS = 60  # a row's first title is this many match points ahead of its last


def freshen(user, row, ids, slot):
    """A row's titles with its first screen turned for this hour.

    ids: best first, as the row's own order has them. Titles shown often
    without being opened (in Opdag or on Silo's first screen, penalties())
    move down as if that many places worse; then the best FRESH_HEAD keep the
    lead and the rest of the first screen is a draw from the next FRESH_POOL,
    the better placed the likelier, so the row stays about what it is about
    but does not show the same ten titles all day. Below the first screen,
    the row's own order.
    """
    ids = list(dict.fromkeys(i for i in ids if i))
    if len(ids) <= FRESH_HEAD + 1:
        return ids
    tired = penalties(user)
    step = FRESH_POINTS / max(1, len(ids) - 1)
    placed = sorted(
        ((cid, 100 - n * step - tired.get(cid, 0)) for n, cid in enumerate(ids)),
        key=lambda e: e[1],
        reverse=True,
    )
    order = [cid for cid, _p in placed]
    head, pool = order[:FRESH_HEAD], order[FRESH_HEAD : FRESH_HEAD + FRESH_POOL]
    rng = random.Random(f"{user.id}|{row}|{slot}")
    weights = [1 / (1 + n / 4) for n in range(len(pool))]
    drawn = []
    while pool and len(head) + len(drawn) < FRESH_SCREEN:
        n = rng.choices(range(len(pool)), weights=weights, k=1)[0]
        drawn.append(pool.pop(n))
        weights.pop(n)
    first = head + drawn
    return first + [cid for cid in order if cid not in set(first)]
