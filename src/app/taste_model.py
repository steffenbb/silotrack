"""SiloTrack's taste model: what to suggest to whom, from Silo's catalog.

Every title in Silo is a weighted bag of what it is made of: its
director(s) and lead actors, genres, keywords, film series, language,
country, decade and the words of its plot. Rare things weigh more than
common ones (two films sharing an unusual keyword are closer than two
dramas), and each bag is scaled to length one, so comparing two titles is
one sum over what they share (cosine similarity). The bags are worked out
when the catalog file is built (integrations.catalog_build) and live there
as a table; everything here is a query on it.

A user's taste is the same kind of bag: the titles they liked pull it
towards them, titles they disliked, dropped or marked "Ikke interesseret"
push it away. Recent viewing weighs more than old, and Silo favourites
count strongly. Comparing the taste with every title gives how well each
fits (app.discover's scores).

What gets suggested also uses what people with similar ratings on
SiloTrack liked, how well rated the title is, friends' ratings and how new
it is in Silo. Rows are then spread out (not ten films by one director,
a film series from the first part not seen), get a couple of good picks
just outside the usual taste, and "Til dig" rows get a new mix every
hour that stays the same within the hour.
"""

import logging
import math
import random
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import catalog_build, catalog_store, silo_catalog

logger = logging.getLogger(__name__)

# How titles are made into bags lives with the build
WEIGHTS = catalog_build.WEIGHTS
SUGGEST_MIN_VOTES = catalog_build.SUGGEST_MIN_VOTES
RICH_PARTS = catalog_build.RICH_PARTS
PROFILE_TERMS = 400
SEEDS_KEPT = 40
SIGNALS_KEPT = 150  # liked and disliked titles the link and plot scores start from
PLOT_INTERESTS = 4  # a taste's plots as at most this many centres (k-means)
REASON_MIN = 0.18

# "Til dig" gets a new mix every few hours, from the taste as it is then. Equal to
# silo_collections.PACE_PRIME, so each push at a busy user's pace brings a new mix
# while costing Silo no extra calls (pushes follow each user's pace, not this window).
ROTATION_HOURS = 3
POOL = 140
EXPLORE = 2
BEST_FIRST = 4
BEST_KEPT = 2  # of those, the best this many stay each window (the others are the best not shown last window)
SHOWN_AGAIN = 0.5  # a title in last window's mix is drawn this much less often
FRESH_LIFT = 0.05
FRESH_DAYS = 42

PROFILE_SECONDS = 30 * 60
SILO_SIGNALS_SECONDS = (
    6 * 60 * 60
)  # Silo's favourites and given-up films, read again every few hours
EVAL_KEY = "taste-model-evaluation"
LIKED_SHARE = (
    0.3  # a user's strongest share of what they watched counts as liked in the check
)
EVAL_MIN_LIKED = 4  # titles a user needs to be checked (a series is one title)

# A taste as (term, weight) rows, from liked and disliked titles
TASTE_SQL = """
WITH signal AS (SELECT unnest(strs($ids)) AS content_id, unnest(nums($weights)) AS weight)
SELECT terms.term, sum(CASE WHEN s.weight > 0 THEN s.weight ELSE s.weight * 0.7 END * v.value) AS pull
FROM signal s JOIN c.titles t USING (content_id) JOIN c.vec v USING (idx) JOIN c.terms USING (term_id)
GROUP BY terms.term
ORDER BY abs(pull) DESC, terms.term
LIMIT $limit
"""
# Every model title's raw fit with a taste ($tk, $tw), scaled down for thin titles
RAW_SQL = """
WITH taste AS (SELECT unnest(strs($tk)) AS term, unnest(nums($tw)) AS w),
raw AS (
    SELECT v.idx, sum(taste.w * v.value) * any_value(tv.damp) AS raw
    FROM taste JOIN c.terms USING (term) JOIN c.vec v USING (term_id) JOIN c.title_vectors tv USING (idx)
    WHERE v.m GROUP BY v.idx
)
"""
# How alike each pair of the titles $a and $b is
PAIRS_SQL = """
WITH a AS (
    SELECT t.content_id, v.term_id, v.value FROM c.titles t JOIN c.vec v USING (idx)
    WHERE t.content_id IN (SELECT unnest(strs($a)))
),
b AS (
    SELECT t.content_id, v.term_id, v.value FROM c.titles t JOIN c.vec v USING (idx)
    WHERE t.content_id IN (SELECT unnest(strs($b)))
)
SELECT a.content_id, b.content_id, sum(a.value * b.value)
FROM a JOIN b USING (term_id)
WHERE a.content_id <> b.content_id
GROUP BY a.content_id, b.content_id
"""


def _store():
    return catalog_store.get()


def info():
    """{"titles", "terms", "seconds", "at"} of the catalog file pages read, or None."""
    found = catalog_store.info()
    if not found:
        return None
    return {
        **found,
        "at": parse_datetime(found["at"])
        if isinstance(found.get("at"), str)
        else found.get("at"),
    }


def similarities(a, b):
    """{(content id, content id): 0..1} how alike titles of a are to titles of b."""
    store = _store()
    a, b = sorted(set(a)), sorted(set(b))
    if store is None or not a or not b:
        return {}
    return {(x, y): value for x, y, value in store.rows(PAIRS_SQL, {"a": a, "b": b})}


SIMILAR_BLEND = {
    "term": 0.5,
    "plot": 0.25,
    "link": 0.25,
}  # before the check has tuned a blend


def similar_blend():
    """How similar() weighs its parts: as the tuned blend weighs them in a match.

    What titles are made of (fit and the simple parts), what their plots are
    about, and the links, in the shares the check (tune()) found work best
    for finding what users watch next.
    """
    stored = _stored_blend(BLEND_KEY)
    if not stored:
        return dict(SIMILAR_BLEND)
    term = stored["w_aff"] * (stored["a_fit"] + stored["a_simple"])
    plot = stored["w_aff"] * stored["a_plot"]
    link = stored["w_link"]
    total = term + plot + link
    if total <= 0:
        return dict(SIMILAR_BLEND)
    # Never one part alone: each keeps at least a tenth
    shares = {
        k: max(0.1, v / total)
        for k, v in (("term", term), ("plot", plot), ("link", link))
    }
    total = sum(shares.values())
    return {k: v / total for k, v in shares.items()}


def similar(content_id, limit=40):
    """[(content id, 0..1)] the model's titles most like one title, best first.

    What they are made of (people, genres, keywords), what their plots are
    about, and TMDB's "people who liked this also liked", together.
    """
    store = _store()
    if store is None:
        return []
    pool = limit * 3
    term = dict(
        store.rows(
            """
            WITH this AS (
                SELECT v.term_id, v.value FROM c.vec v JOIN c.titles t USING (idx) WHERE t.content_id = $id
            )
            SELECT t.content_id, sum(this.value * v.value) * any_value(tv.damp) AS alike
            FROM this JOIN c.vec v USING (term_id) JOIN c.title_vectors tv USING (idx) JOIN c.titles t USING (idx)
            WHERE v.m AND t.content_id <> $id
            GROUP BY t.content_id ORDER BY alike DESC, t.content_id LIMIT $limit
            """,
            {"id": content_id, "limit": pool},
        ),
    )
    plot = dict(plot_similar(content_id, pool))
    links = dict(linked(content_id))

    def scaled(found):
        top = max(found.values(), default=0) or 1.0
        low = min(found.values(), default=0) if len(found) > 1 else 0.0
        return {k: max(0.0, (v - low) / ((top - low) or 1.0)) for k, v in found.items()}

    term_s, plot_s = scaled(term), scaled(plot)
    weights = similar_blend()
    if not plot:
        weights["term"] += weights.pop("plot")
    if not links:
        weights["term"] += weights.pop("link")
    total = {}
    for cid in set(term) | set(plot) | set(links):
        total[cid] = (
            weights["term"] * term_s.get(cid, 0.0)
            + weights.get("plot", 0.0) * plot_s.get(cid, 0.0)
            + weights.get("link", 0.0) * links.get(cid, 0.0)
        )
    best = sorted(total.items(), key=lambda e: (-e[1], e[0]))[:limit]
    return [(cid, round(value, 4)) for cid, value in best if value > 0]


# Plots -------------------------------------------------------------------------------------


def plot_vectors(content_ids, table="title_plot"):
    """{content id: numpy vector} of the titles' plots (those that have one).

    table="title_ml": their MovieLens factors instead (films MovieLens knows, or placed among them).
    """
    import numpy as np

    store = _store()
    ids = sorted(set(content_ids))
    if store is None or not ids or not catalog_store.has_table_in(store, table):
        return {}
    rows = store.rows(
        f"SELECT t.content_id, p.v FROM c.{table} p JOIN c.titles t USING (idx) "
        "WHERE t.content_id IN (SELECT unnest(strs($ids)))",
        {"ids": ids},
    )
    return {cid: np.asarray(v, dtype=np.float32) for cid, v in rows}


def _centres(vectors, weights, k):
    """Weighted k-means: up to k centres, each scaled to length one."""
    import numpy as np

    k = max(1, min(k, len(vectors)))
    order = np.argsort(-weights)
    centres = vectors[order[:1]].copy()
    # Spread the starting centres: each next one far from those taken
    while len(centres) < k:
        near = (vectors @ centres.T).max(1)
        centres = np.vstack([centres, vectors[int(np.argmin(near))]])
    for _round in range(8):
        groups = np.argmax(vectors @ centres.T, axis=1)
        for g in range(k):
            members = groups == g
            if members.any():
                centres[g] = (vectors[members] * weights[members, None]).sum(0)
        centres /= np.maximum(np.linalg.norm(centres, axis=1, keepdims=True), 1e-6)
    return centres


RATED_MIN = 3  # liked films with MovieLens factors needed for "rated like you"


def rated_taste(found, table="title_ml"):
    """{"pos": [centre], "neg": [centre]} where a user's liked films sit in MovieLens' ratings.

    As plot_taste, on the films' MovieLens factors: up to PLOT_INTERESTS
    centres of what they liked (people who loved Festen and people who loved
    Toy Story are different crowds), and one of what they turned away from.
    Empty for those who have liked too few films MovieLens knows.
    table="title_cw": the same on the co-watch map (integrations.cowatch_map), films and series.
    """
    import numpy as np

    liked = [(cid, w) for cid, w in found if w > 0.2]
    disliked = [(cid, w) for cid, w in found if w < -0.2]
    vectors = plot_vectors([cid for cid, _w in liked + disliked], table=table)
    result = {}
    have = [(vectors[cid], w) for cid, w in liked if cid in vectors]
    if len(have) >= RATED_MIN:
        matrix = np.vstack([v for v, _w in have])
        weights = np.array([w for _v, w in have], dtype=np.float32)
        k = min(PLOT_INTERESTS, 1 + len(have) // 6)
        result["pos"] = [
            [round(float(x), 5) for x in c] for c in _centres(matrix, weights, k)
        ]
        against = [(vectors[cid], -w) for cid, w in disliked if cid in vectors]
        if len(against) >= 2:
            centre = sum(v * w for v, w in against)
            centre /= max(float(np.linalg.norm(centre)), 1e-6)
            result["neg"] = [[round(float(x), 5) for x in centre]]
    return result


def plot_taste(found):
    """{"pos": [centre], "neg": [centre]} a user's plot interests, from signals.

    What they liked as up to four centres (a taste is rarely one thing: dark
    crime and family comedy do not average into anything), and what they
    turned away from as one. Empty when no plots are known yet.
    """
    import numpy as np

    liked = [(cid, w) for cid, w in found if w > 0.2]
    disliked = [(cid, w) for cid, w in found if w < -0.2]
    vectors = plot_vectors([cid for cid, _w in liked + disliked])
    result = {}
    have = [(vectors[cid], w) for cid, w in liked if cid in vectors]
    if have:
        matrix = np.vstack([v for v, _w in have])
        weights = np.array([w for _v, w in have], dtype=np.float32)
        k = min(PLOT_INTERESTS, 1 + len(have) // 6)
        result["pos"] = [
            [round(float(x), 5) for x in c] for c in _centres(matrix, weights, k)
        ]
    against = [(vectors[cid], -w) for cid, w in disliked if cid in vectors]
    if len(against) >= 2:
        centre = sum(v * w for v, w in against)
        centre /= max(float(np.linalg.norm(centre)), 1e-6)
        result["neg"] = [[round(float(x), 5) for x in centre]]
    return result


INTEREST_GROUPS = (
    6  # a taste split into at most this many groups (k-means on the plots) ...
)
INTEREST_MIN = 5  # ... of at least this many liked titles each
INTEREST_SHARE = 0.8  # a group holding more of the liked titles than this is the whole taste (Til dig), not a part
INTEREST_NEAR = 0.85  # a title belongs with a group when this close: a share of how close its own titles are


def interests(user, every=False):
    """The user's taste as groups of liked titles alike in what they are about, the biggest first.

    [{"centre": [128 floats], "members": [content ids, most liked first],
    "typical": [the same, closest to the middle first], "weight": summed weight,
    "near": how close a title must be to belong, "lift": how much it stands out,
    "share": its part of the liked titles}]
    Someone who loves both dark Nordic crime and animated family films gets
    two groups, not one blurred middle. Empty while too few liked titles
    have a plot vector.
    """
    import numpy as np

    liked = [(cid, w) for cid, w in taste(user).signals if w > 0.2]
    vectors = plot_vectors([cid for cid, _w in liked])
    have = [(cid, w) for cid, w in liked if cid in vectors]
    if len(have) < 2 * INTEREST_MIN:
        return []
    matrix = np.vstack([vectors[cid] for cid, _w in have])
    weights = np.array([w for _cid, w in have], dtype=np.float32)
    centres = _centres(matrix, weights, min(INTEREST_GROUPS, len(have) // INTEREST_MIN))
    closeness = matrix @ centres.T
    groups = np.argmax(closeness, axis=1)
    found = []
    for g, centre in enumerate(centres):
        members = np.flatnonzero(groups == g)
        if len(members) < INTEREST_MIN:
            continue
        close = closeness[members, g]
        others = np.flatnonzero(groups != g)
        # How much closer its titles are to its middle than the user's other liked titles are:
        # small for a leftover of unrelated titles k-means had to put somewhere
        lift = float(
            np.median(close) - (np.median(closeness[others, g]) if len(others) else 0.0)
        )
        # Most liked first; the closest to the group's middle first among equals
        order = members[np.lexsort((-close, -weights[members]))]
        found.append(
            {
                "centre": [round(float(x), 5) for x in centre],
                "members": [have[i][0] for i in order],
                # The group's most typical titles (closest to its middle): what its name is written from
                "typical": [have[i][0] for i in members[np.argsort(-close)]],
                "weight": round(float(weights[members].sum()), 3),
                "near": round(float(np.median(close)) * INTEREST_NEAR, 4),
                "lift": round(lift, 4),
                "share": round(len(members) / len(have), 3),
            }
        )
    found.sort(key=lambda group: -group["weight"])
    # every: the loose leftovers too (to look at them)
    return (
        found
        if every
        else [group for group in found if group["share"] <= INTEREST_SHARE]
    )


def plot_similar(content_id, limit=40):
    """[(content id, cosine)] the titles whose plots are most like this one's."""
    store = _store()
    if store is None:
        return []
    return store.rows(
        """
        WITH this AS (SELECT p.v FROM c.title_plot p JOIN c.titles t USING (idx) WHERE t.content_id = $id)
        SELECT t.content_id, array_inner_product(p.v, this.v) AS alike
        FROM c.title_plot p, this, c.titles t WHERE t.idx = p.idx AND t.content_id <> $id
        ORDER BY alike DESC, t.content_id LIMIT $limit
        """,
        {"id": content_id, "limit": limit},
    )


LINK_REASON = 0.6  # as alike as this for "Fordi du kunne lide", when TMDB links the two


def liked_also(sources, targets):
    """[(source, target, place)] where TMDB says people who liked source also liked target."""
    store = _store()
    sources, targets = sorted(set(sources)), sorted(set(targets))
    if store is None or not sources or not targets:
        return []
    return store.rows(
        """
        SELECT s.content_id, d.content_id, l.pos FROM c.links l
        JOIN c.titles s ON s.idx = l.src JOIN c.titles d ON d.idx = l.dst
        WHERE s.content_id IN (SELECT unnest(strs($a))) AND d.content_id IN (SELECT unnest(strs($b)))
        """,
        {"a": sources, "b": targets},
    )


def linked(content_id, limit=None):
    """[(content id, 0..1)] "people who liked this also liked" (TMDB's, Trakt's and
    MovieLens' in turn, integrations.catalog_build), best first; all the catalog keeps."""
    from integrations.catalog_build import LINKS_KEPT

    limit = limit or LINKS_KEPT
    store = _store()
    if store is None:
        return []
    return [
        (cid, 1 / (1 + 0.12 * (pos - 1)))
        for cid, pos in store.rows(
            """
            SELECT d.content_id, l.pos FROM c.titles s JOIN c.links l ON l.src = s.idx
            JOIN c.titles d ON d.idx = l.dst WHERE s.content_id = $id ORDER BY l.pos LIMIT $limit
            """,
            {"id": content_id, "limit": limit},
        )
    ]


def watched_next(content_id, limit=30):
    """[(content id, 0..1)] the films people watched next after this one (MovieLens), best first.

    Empty for series, films MovieLens lacks, and before the catalog has them.
    """
    store = _store()
    if store is None:
        return []
    try:
        found = store.rows(
            """
            SELECT d.content_id, n.lift FROM c.titles s JOIN c.title_next n ON n.src = s.idx
            JOIN c.titles d ON d.idx = n.dst WHERE s.content_id = $id ORDER BY n.lift DESC LIMIT $limit
            """,
            {"id": content_id, "limit": limit},
        )
    except Exception:  # noqa: BLE001 - a catalog from before title_next
        return []
    top = max((lift for _cid, lift in found), default=0.0) or 1.0
    return [(cid, lift / top) for cid, lift in found]


# How the parts of a match are weighed: set by the check (tune()), these until then
BLEND_KEY = "taste-model-blend"
BLEND_DEFAULT = {
    "w_quality": 0.32,
    "w_aff": 0.40,
    "w_friends": 0.10,
    "w_link": 0.18,
    "a_fit": 0.5,
    "a_plot": 0.25,
    "a_simple": 0.25,
    # Rated like you (MovieLens' factors): off until the check finds it helps
    "a_cf": 0.0,
    # The share of popularity in a long history's match (a new user's is
    # discover.POP_LIGHT; between the two by how much they have watched)
    "w_pop": 0.03,
    # The same for series: the check found popularity alone ranks the series
    # people go on to watch better than the taste does, while it is no help
    # for films; so each kind has its own share
    "w_pop_tv": 0.03,
    # Series or films as the user watches them: a series-watcher's series
    # ahead of films that fit as well (off until the check finds it helps)
    "w_kind": 0.0,
    # The taste parts' mix for series: as films' until the check finds a better one
    "a_fit_tv": 0.5,
    "a_plot_tv": 0.25,
    "a_simple_tv": 0.25,
    "a_cf_tv": 0.0,
}


PERSONAL_BLEND_KEY = "taste-model-blend-user-{user_id}"
PERSONAL_MIN_HIDDEN = (
    40  # hidden titles a user needs in the check to be given a blend of their own
)


def _stored_blend(key):
    found = cache.get(key)
    weights = dict((found or {}).get("weights") or {})
    # A blend from before a weight was added keeps its own values and gets the new one's default
    if not weights or not set(weights) <= set(BLEND_DEFAULT):
        return None
    # A blend from before series had their own popularity share: series start where films are
    weights.setdefault("w_pop_tv", weights.get("w_pop", BLEND_DEFAULT["w_pop"]))
    # ... and from before series had their own taste mix: they start with films'
    for part, series in TV_AFF.items():
        weights.setdefault(series, weights.get(part, BLEND_DEFAULT[part]))
    return {**BLEND_DEFAULT, **weights}


def blend(user_id=None):
    """The weights matches are made of now ({name: value}, BLEND_DEFAULT's keys).

    With user_id, the user's own blend when the check found one that ranks
    their own hidden titles better (users with a long history), else everyone's.
    """
    if user_id is not None:
        own = _stored_blend(PERSONAL_BLEND_KEY.format(user_id=user_id))
        if own is not None:
            return own
    return _stored_blend(BLEND_KEY) or dict(BLEND_DEFAULT)


def blend_params(user_id=None):
    """blend() as SQL parameters for discover.SCORES_SQL."""
    return {key: float(value) for key, value in blend(user_id).items()}


def rarity(term):
    """How rare a part is (higher is rarer), or None when it says nothing (too common or alone)."""
    store = _store()
    found = (
        store.rows("SELECT rarity FROM c.terms WHERE term = $term", {"term": term})
        if store
        else []
    )
    return found[0][0] if found else None


# A user's taste ---------------------------------------------------------------------------


def _age_weight(when, *, rated=True):
    """Recent viewing counts more.

    A rating halves every 18 months, never under a third. Plain viewing
    history fades more slowly (halves every three years, never under 0.6):
    for people who never rate it is all there is, and imported history is
    mostly old.
    """
    if when is None:
        return 0.7
    days = max(0, (timezone.now() - when).days)
    if rated:
        return max(0.35, 0.5 ** (days / 540))
    return max(0.6, 0.5 ** (days / 1080))


def episodes_watched(user):
    """{tmdb id of a series: episodes the user has watched of it}."""
    from django.db.models import Count

    from app.models import Episode

    return {
        str(row["related_season__related_tv__item__media_id"]): row["n"]
        for row in Episode.objects.filter(
            related_season__related_tv__user=user,
            related_season__related_tv__item__source="tmdb",
        )
        .values("related_season__related_tv__item__media_id")
        .annotate(n=Count("item", distinct=True))
    }


def series_pace(user):
    """{tmdb id of a series: (episodes watched, days from first to last, last watched)}."""
    from django.db.models import Count, Max, Min

    from app.models import Episode

    found = {}
    for row in (
        Episode.objects.filter(
            related_season__related_tv__user=user,
            related_season__related_tv__item__source="tmdb",
        )
        .values("related_season__related_tv__item__media_id")
        .annotate(
            n=Count("item", distinct=True), first=Min("end_date"), last=Max("end_date")
        )
    ):
        first, last = row["first"], row["last"]
        days = (last - first).total_seconds() / 86400 if first and last else None
        found[str(row["related_season__related_tv__item__media_id"])] = (
            row["n"],
            days,
            last,
        )
    return found


BINGE_EPISODES = 6  # this many episodes ...
BINGE_PER_DAY = 1.5  # ... at this pace or faster is a binge: a strong like
BINGE_LIFT = 1.5
EARLY_DROP = 2  # given up after this many episodes or fewer: a clear no
EARLY_DROP_WEIGHT = -1.0
STALLED_DAYS = 45  # started, one or two episodes, nothing since: a mild no
STALLED_WEIGHT = -0.35
PILOT_DAYS = 30  # only the first episode, nothing since for this long: a clearer no
PILOT_WEIGHT = -0.45
# Films started in Silo and left (its /progress): stopped early is a no, as on Netflix
PEEK_SECONDS = 120  # a start this short says nothing (a look, a wrong click)
EARLY_STOP_SHARE = 0.25  # stopped in the first quarter ...
EARLY_STOP_DAYS = 7  # ... and not picked up again for a week
EARLY_STOP_WEIGHT = -0.6
LEFT_SHARE = 0.5  # stopped before the middle ...
LEFT_DAYS = 21  # ... and left for three weeks
LEFT_WEIGHT = -0.3
MAYBE_DONE_SHARE = (
    0.85  # from here on it may be finished ("Har du set den færdig?" asks)
)
STARTED_FILM_DAYS = (
    21  # a film in progress counts as a like only this long after it was started
)


def series_weight(status, weight, pace, now=None):
    """The taste weight of a series without a rating, from how it was watched.

    A binge (many episodes in few days) is a strong like; given up after
    one or two episodes is a clear no, and a series started and left
    after one or two episodes for weeks a mild one.
    """
    from app.models import Status

    episodes, days, last = pace or (0, None, None)
    now = now or timezone.now()
    if episodes and episodes <= EARLY_DROP:
        if status == Status.DROPPED.value:
            return EARLY_DROP_WEIGHT
        if status in (Status.IN_PROGRESS.value, Status.PAUSED.value) and last:
            idle = (now - last).days
            if episodes == 1 and idle > PILOT_DAYS:
                return PILOT_WEIGHT
            if idle > STALLED_DAYS:
                return STALLED_WEIGHT
    if weight > 0:
        weight *= depth(episodes)
        if (
            episodes >= BINGE_EPISODES
            and days is not None
            and episodes / max(days, 1.0) >= BINGE_PER_DAY
        ):
            weight *= BINGE_LIFT
    return weight


def binged(pace):
    """Whether a series' (episodes, days, last) is a binge."""
    episodes, days, _last = pace or (0, None, None)
    return (
        episodes >= BINGE_EPISODES
        and days is not None
        and episodes / max(days, 1.0) >= BINGE_PER_DAY
    )


def depth(episodes):
    """How much a series without a rating says: a few episodes little, a binge a lot.

    0.6 for one or two episodes, about 1.1 at seven, 1.8 from about 130.
    """
    if not episodes:
        return 1.0
    return max(0.6, min(1.8, 0.6 + 0.17 * math.log2(episodes)))


def stopped_weight(position, duration, idle_days):
    """The taste weight of a film started in Silo and not finished: 0 when it says nothing.

    Stopped in the first quarter and left for a week is a clear no; stopped
    before the middle and left for three weeks a milder one. A short look,
    or a film stopped near the end, says nothing.
    """
    if not duration or position < PEEK_SECONDS:
        return 0.0
    share = position / duration
    if share >= MAYBE_DONE_SHARE:
        return 0.0
    if share < EARLY_STOP_SHARE and idle_days >= EARLY_STOP_DAYS:
        return EARLY_STOP_WEIGHT
    if share < LEFT_SHARE and idle_days >= LEFT_DAYS:
        return LEFT_WEIGHT
    return 0.0


def silo_signals(user):
    """{content id: weight} from Silo: favourites, and films given up early.

    Read with the user's API key and kept for a few hours; empty when Silo
    cannot be asked.
    """
    from integrations import silo

    key = f"taste-silo-signals-2:{user.id}"
    found = cache.get(key)
    if found is not None:
        return found
    found = {}
    client = silo.client_for(user)
    if client is not None:
        try:
            body = client.get("/favorites", limit=200) or {}
            for item in body.get("items") or []:
                found[str(item.get("content_id"))] = 0.9
            from django.utils.dateparse import parse_datetime

            body = client.get("/progress", status="in_progress", limit=200) or {}
            entries = [e for e in body.get("items") or [] if not e.get("completed")]
            films = silo_catalog.get_many(str(e.get("media_item_id")) for e in entries)
            now = timezone.now()
            for entry in entries:
                content_id = str(entry.get("media_item_id"))
                title = films.get(content_id)
                if title is None or title.media_type != "movie":
                    continue  # episodes: the series' own signals (series_weight) say it
                when = parse_datetime(entry.get("updated_at") or "")
                if when is None:
                    continue
                weight = stopped_weight(
                    float(entry.get("position_seconds") or 0),
                    float(entry.get("duration_seconds") or 0),
                    (now - when).days,
                )
                if weight:
                    found.setdefault(content_id, weight)
        except silo.SiloError as error:
            logger.info("Silo taste signals for %s: %s", user.id, error)
    cache.set(key, found, SILO_SIGNALS_SECONDS)
    return found


def signals(user, leave_out=frozenset(), *, with_dates=False):
    """[(content id, weight)] of everything that says something about taste.

    leave_out: content ids to act as if the user had never seen (the check).
    with_dates: also {content id: when last watched} ((list, dict)).
    """
    from app import not_interested
    from app.models import TV, Movie, Status, TastePick

    status_weight = {
        Status.COMPLETED.value: 0.45,
        Status.IN_PROGRESS.value: 0.3,
        Status.PAUSED.value: 0.0,
        Status.DROPPED.value: -0.6,
        Status.PLANNING.value: 0.15,
    }
    found = defaultdict(float)
    latest = {}
    rows = [
        ("movie", media_id, status, score, ended, created, started)
        for media_id, status, score, ended, created, started in Movie.objects.filter(
            user=user,
            item__source="tmdb",
        ).values_list(
            "item__media_id", "status", "score", "end_date", "created_at", "start_date"
        )
    ] + [
        ("tv", media_id, status, score, None, created, None)
        for media_id, status, score, created in TV.objects.filter(
            user=user,
            item__source="tmdb",
        ).values_list("item__media_id", "status", "score", "created_at")
    ]
    picks = list(
        TastePick.objects.filter(user=user).values_list("media_type", "tmdb_id")
    )
    marked = list(not_interested.keys(user))
    by_tmdb = silo_catalog.lookup_many(
        [(m, str(i)) for m, i, *_rest in rows]
        + [(m, str(i)) for m, i in picks + marked],
    )
    pace = series_pace(user)
    now = timezone.now()
    for media_type, media_id, status, score, ended, created, started in rows:
        title = by_tmdb.get((media_type, str(media_id)))
        if title is None:
            continue
        if score is not None:
            weight = max(-1.0, min(1.0, (float(score) - 6.0) / 3.0))
            if media_type == "tv" and binged(pace.get(str(media_id))) and weight > 0:
                weight = min(1.0, weight * BINGE_LIFT)
        else:
            # Most people never rate: what they watched, and how far they got, is the taste
            weight = status_weight.get(status, 0.0)
            if media_type == "movie" and status == Status.IN_PROGRESS.value:
                # Started lately: a like; left half-seen for weeks: nothing (Silo's progress says more)
                begun = started or created
                if begun is not None and (now - begun).days > STARTED_FILM_DAYS:
                    weight = 0.0
            if media_type == "tv":
                weight = series_weight(status, weight, pace.get(str(media_id)))
                ended = ended or (pace.get(str(media_id)) or (0, None, None))[2]
        # A rewatch is a second row: it adds up, as it should
        found[title.content_id] += weight * _age_weight(
            ended or created, rated=score is not None
        )
        when = ended or created
        if when is not None and (
            title.content_id not in latest or when > latest[title.content_id]
        ):
            latest[title.content_id] = when
    for media_type, tmdb_id in picks:
        title = by_tmdb.get((media_type, str(tmdb_id)))
        if title is not None:
            found[title.content_id] += 0.8
    for content_id, weight in silo_signals(user).items():
        found[content_id] += weight
    for media_type, tmdb_id in marked:
        title = by_tmdb.get((media_type, str(tmdb_id)))
        if title is not None:
            found[title.content_id] = min(found[title.content_id], 0) - 1.0
    result = [
        (cid, max(-1.5, min(1.5, w)))
        for cid, w in found.items()
        if w and cid not in leave_out
    ]
    return (result, latest) if with_dates else result


@dataclass
class Taste:
    """A user's taste as the model sees it."""

    vector: dict  # term -> weight
    seeds: list  # [(content id, weight)] liked most, for "Fordi du kunne lide …"
    strength: float  # how much we know: the sum of the weights
    signals: list = field(
        default_factory=list
    )  # [(content id, weight)] the strongest, both ways
    vector_tv: dict = field(
        default_factory=dict
    )  # term -> weight from their series ({}: too few, use vector)


def taste(user):
    """The user's Taste, kept for half an hour (and until their titles change)."""
    from app import stats_cache

    key = stats_cache.key(user, "taste-model-7")
    store = _store()
    version = store.name if store else None
    found = cache.get(key)
    if found is not None and found[0] == version:
        return found[1]
    built = build_taste(user)
    cache.set(key, (version, built), PROFILE_SECONDS)
    return built


def forget_taste(user):
    """Work out the user's taste again on next use (a new mark, say)."""
    from app import stats_cache

    cache.delete(stats_cache.key(user, "taste-model-7"))
    stats_cache.forget(user.id)


def vector(found, limit=PROFILE_TERMS):
    """({term: weight} scaled to length one, strength) from [(content id, weight)]."""
    store = _store()
    if store is None or not found:
        return {}, 0.0
    ids = [cid for cid, _w in found]
    weights = [float(w) for _cid, w in found]
    rows = store.rows(TASTE_SQL, {"ids": ids, "weights": weights, "limit": limit})
    norm = math.sqrt(sum(v * v for _t, v in rows)) or 1.0
    known = {
        row[0]
        for row in store.rows(
            "SELECT DISTINCT t.content_id FROM c.titles t JOIN c.title_vectors USING (idx) "
            "WHERE t.content_id IN (SELECT unnest(strs($ids)))",
            {"ids": ids},
        )
    }
    strength = sum(abs(w) for cid, w in found if cid in known)
    return capped_broad({t: v / norm for t, v in rows}), strength


# Genre, kind, decade, language and country are in most of what anyone
# watches: summed over a long history they fill the taste, and titles made of
# little else (genre-stacked children's series) fit best. Capped, the people,
# keywords, plot words and tags someone keeps coming back to lead.
BROAD_PREFIXES = ("g:", "t:", "y:", "l:", "n:")
BROAD_MAX = 0.2  # of the taste vector's length squared


def capped_broad(terms, most=None):
    """terms (length one) with the broad terms scaled down to at most BROAD_MAX of it."""
    most = BROAD_MAX if most is None else most
    broad = sum(v * v for t, v in terms.items() if t.startswith(BROAD_PREFIXES))
    rest = sum(v * v for t, v in terms.items() if not t.startswith(BROAD_PREFIXES))
    if broad <= most * (broad + rest) or not rest:
        return terms
    scale = math.sqrt(most * rest / ((1 - most) * broad))
    found = {
        t: v * scale if t.startswith(BROAD_PREFIXES) else v for t, v in terms.items()
    }
    norm = math.sqrt(sum(v * v for v in found.values())) or 1.0
    return {t: v / norm for t, v in found.items()}


# A long history's taste is mostly years old: what they liked lately is mixed
# in as a profile of its own, so a new interest (true crime this autumn) is
# not drowned by thousands of older titles. Short histories are recent anyway.
RECENT_DAYS = 90
RECENT_FROM = 150  # titles with a weight before the recent profile is mixed in
RECENT_MIN = 5  # liked titles lately needed for it
RECENT_SHARE = 0.3  # of the taste vector
RECENT_SIGNALS = 30  # of SIGNALS_KEPT (links, plots): the newest liked ones


# "Because you just watched": the newest few liked titles lead the links and
# plot interests (session kNN, recency weighted), the newest most
SESSION_TITLES = 5
SESSION_LIFT = 1.0  # the newest one's weight doubled ...
SESSION_DECAY = 0.7  # ... each older one lifted this much less


def _session(found, latest):
    """[(content id, weight)] found with the newest liked titles lifted, and those ids."""
    newest = [cid for cid, _w in _recent(found, latest)[:SESSION_TITLES]]
    lift = {
        cid: 1 + SESSION_LIFT * SESSION_DECAY**rank for rank, cid in enumerate(newest)
    }
    return [(cid, w * lift.get(cid, 1.0)) for cid, w in found], newest


def _recent(found, latest, now=None):
    """[(content id, weight)] liked lately, newest first."""
    since = (now or timezone.now()) - timedelta(days=RECENT_DAYS)
    recent = [
        (cid, w)
        for cid, w in found
        if w > 0 and latest.get(cid) and _aware(latest[cid]) >= since
    ]
    return sorted(recent, key=lambda e: _aware(latest[e[0]]), reverse=True)


def _aware(when):
    """A date or datetime as an aware datetime (end dates may be either)."""
    import datetime as _dt

    if not isinstance(when, _dt.datetime):
        when = _dt.datetime.combine(when, _dt.time())
    return when if timezone.is_aware(when) else timezone.make_aware(when)


def _mixed(long_terms, recent_terms, share):
    terms = defaultdict(float)
    for term, value in long_terms.items():
        terms[term] += (1 - share) * value
    for term, value in recent_terms.items():
        terms[term] += share * value
    kept = dict(sorted(terms.items(), key=lambda e: -abs(e[1]))[:PROFILE_TERMS])
    norm = math.sqrt(sum(v * v for v in kept.values())) or 1.0
    return {t: v / norm for t, v in kept.items()}


def build_taste(user, leave_out=frozenset()):
    """Work out the user's Taste now (leave_out: content ids to act as unseen)."""
    found, latest = signals(user, leave_out, with_dates=True)
    terms, strength = vector(found)
    recent = _recent(found, latest) if len(found) >= RECENT_FROM else []
    if len(recent) >= RECENT_MIN:
        recent_terms, _s = vector(recent)
        if recent_terms:
            terms = _mixed(terms, recent_terms, RECENT_SHARE)
    seeds = sorted((e for e in found if e[1] > 0.3), key=lambda e: e[1], reverse=True)[
        :SEEDS_KEPT
    ]
    lifted, session = _session(found, latest)
    by_id = dict(lifted)
    strongest = sorted(lifted, key=lambda e: (-abs(e[1]), e[0]))[
        : SIGNALS_KEPT - (RECENT_SIGNALS if recent else 0)
    ]
    taken = {cid for cid, _w in strongest}
    # The newest few always lead the links and plot interests
    strongest += [(cid, by_id[cid]) for cid in session if cid not in taken]
    if recent:
        # The plot interests and links start from what they liked lately too
        taken = {cid for cid, _w in strongest}
        strongest += [(cid, by_id[cid]) for cid, _w in recent if cid not in taken][
            :RECENT_SIGNALS
        ]
    return Taste(
        vector=terms,
        seeds=seeds,
        strength=strength,
        signals=strongest,
        vector_tv=series_vector(found, terms),
    )


# Series get a taste of their own: what someone watches as series is often
# another thing than their films (family films, adult sitcoms), and a long
# history's broad genres otherwise fit genre-stacked series best
TV_TASTE_MIN = 5  # liked series needed
TV_TASTE_ALL_SHARE = (
    0.2  # of the whole taste mixed in, for what the series alone do not show
)


def series_vector(found, terms):
    """{term: weight} from the series in found, a little of the whole taste mixed in; {} with too few."""
    store = _store()
    liked = [cid for cid, w in found if w > 0]
    if store is None or len(liked) < TV_TASTE_MIN:
        return {}
    ids = [cid for cid, _w in found]
    series = {
        row[0]
        for row in store.rows(
            "SELECT content_id FROM c.titles WHERE media_type = 'tv' AND content_id IN (SELECT unnest(strs($ids)))",
            {"ids": ids},
        )
    }
    picked = [(cid, w) for cid, w in found if cid in series]
    if sum(1 for _cid, w in picked if w > 0) < TV_TASTE_MIN:
        return {}
    series_terms, _strength = vector(picked)
    return _mixed(series_terms, terms, TV_TASTE_ALL_SHARE) if series_terms else {}


def reasons(seeds, content_ids):
    """{content id: Title} the liked title most like each one ("Fordi du kunne lide …").

    seeds: [(content id, weight)], a Taste's seeds; titles with no seed
    alike enough are left out.
    """
    order = {cid: position for position, (cid, _w) in enumerate(seeds)}
    if not order or not content_ids:
        return {}
    best = {}
    found = similarities(list(order), content_ids)
    # TMDB's "people who liked this also liked" makes a seed a good reason too
    for seed, target, pos in liked_also(list(order), content_ids):
        found[(seed, target)] = max(
            found.get((seed, target), 0.0), LINK_REASON - 0.01 * pos
        )
    for (seed, target), value in found.items():
        if value <= REASON_MIN:
            continue
        current = best.get(target)
        # The most alike; on a tie, the seed liked most
        if current is None or (value, -order[seed]) > (current[1], -order[current[0]]):
            best[target] = (seed, value)
    titles = silo_catalog.get_many(seed for seed, _v in best.values())
    return {
        target: titles[seed] for target, (seed, _v) in best.items() if seed in titles
    }


def reason(seeds, content_id):
    """The liked title most like this one (a Title), or None."""
    return reasons(seeds, [content_id]).get(content_id)


# Suggestions -------------------------------------------------------------------------------


def suggestable(title):
    """Known well enough to suggest: a poster and enough TMDB votes."""
    if (title.language or "") in catalog_build.NORDIC_LANGUAGES:
        return bool(title.image) and (
            title.vote_count or 0
        ) >= catalog_build.NORDIC_MIN_VOTES.get(title.media_type, 8)
    return bool(title.image) and (title.vote_count or 0) >= SUGGEST_MIN_VOTES.get(
        title.media_type, 40
    )


# The user's suggestable, unseen titles scored, a film series standing in by
# the first part not seen (with the best score of its parts)
RANKED_WITH = """
WITH cand AS (
    SELECT t.idx, t.collection_id, coalesce(t.year, 9999)::BIGINT * 1000000 + t.idx AS position,
        s.exact / 100.0 + CASE WHEN t.added_at IS NULL THEN 0.0
            ELSE $lift * greatest(0.0, 1 - ($now - epoch(t.added_at)) / 86400 / $days) END
            + {moment} AS score
    FROM c.titles t JOIN {table} s USING (idx)
    WHERE t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id)
      AND t.suggestable AND NOT s.seen
      AND t.mkey NOT IN (SELECT unnest(strs($blocked)))
      AND ($type = '' OR t.media_type = $type)
),
firsts AS (SELECT collection_id, arg_min(idx, position) AS first FROM cand WHERE collection_id <> '' GROUP BY 1),
ranked AS (
    SELECT CASE WHEN c.collection_id <> '' THEN f.first ELSE c.idx END AS idx, max(c.score) AS score
    FROM cand c LEFT JOIN firsts f USING (collection_id) GROUP BY 1
)
"""


def ranked(user, media_type=None, limit=POOL):
    """[(Title, score 0..1)] the best suggestions for the user, best first.

    Only what they can watch in Silo and have not seen, planned around
    their "Ikke interesseret" marks; films in a series replaced by the
    first part not seen.
    """
    from app import discover

    ctx = discover.context(user)
    store, table = discover.scores(ctx)
    if store is None:
        return []
    moment, moment_params, _label = discover.moment(ctx)
    rows = store.rows(
        RANKED_WITH.format(table=table, moment=moment)
        + f"SELECT {catalog_store.TITLE_COLUMNS}, r.score FROM ranked r JOIN c.titles t USING (idx) "
        "ORDER BY r.score DESC, t.idx LIMIT $limit",
        {
            **moment_params,
            "user_id": user.id,
            "blocked": discover._mkeys(ctx.blocked),
            "type": media_type or "",
            "lift": FRESH_LIFT,
            "days": FRESH_DAYS,
            "now": timezone.now().timestamp(),
            "limit": limit,
        },
    )
    return [(catalog_store._as_title(row[:-1]), row[-1]) for row in rows]


CALIBRATION = 0.6  # how hard a row is pulled towards the user's own mix
CALIBRATION_SLACK = 0.2  # a genre may be this much over its share before it costs
SAME_DIRECTOR = 0.7  # as alike as this, at least, when made by the same director
SAME_SERIES = 0.85


RECENT_MIX = (
    0.5  # how much of the genre mix a row is held to comes from what they liked lately
)
RECENT_MIX_FROM = 3.0  # liked weight in the last discover.RECENT_DAYS before it counts


def _shares(weights):
    liked = {k: v for k, v in (weights or {}).items() if v > 0}
    total = sum(liked.values())
    return {k: v / total for k, v in liked.items()} if total else {}


def mix(ctx):
    """{"genres": {key: share}, "types": {"movie": share, "tv": share}} of what the user likes.

    Half from all they liked (old titles fading), half from what they liked
    lately once there is enough of it: taste drifts, and a mix held to all
    time keeps serving last year's phase (calibration as Steck 2018, with
    the recency its critics asked for).
    """
    genres = _shares(ctx.genres)
    recent = getattr(ctx, "genres_recent", None) or {}
    if genres and sum(v for v in recent.values() if v > 0) >= RECENT_MIX_FROM:
        lately = _shares(recent)
        genres = {
            k: (1 - RECENT_MIX) * genres.get(k, 0.0) + RECENT_MIX * lately.get(k, 0.0)
            for k in set(genres) | set(lately)
        }
    return {"genres": genres, "types": dict(getattr(ctx, "media_share", None) or {})}


def _overshoot(counts, picked, title, target):
    """How far over the user's own mix a row gets with this title in it."""
    from app import discover

    if not target or picked < 3:
        return 0.0
    over = 0.0
    genres = target.get("genres") or {}
    if genres:
        for key in discover.genre_keys(title):
            share = (counts["g:" + key] + 1) / (picked + 1)
            over += max(0.0, share - genres.get(key, 0.0) - CALIBRATION_SLACK)
    types = target.get("types") or {}
    if types:
        share = (counts["t:" + title.media_type] + 1) / (picked + 1)
        over += max(0.0, share - types.get(title.media_type, 0.0) - CALIBRATION_SLACK)
    return over


def diversify(entries, size, *, spread=0.75, target=None):
    """Pick size entries: good ones, not too alike, in the user's own mix.

    Maximal marginal relevance: each pick is held against the picks before
    it, by what the titles are made of, what their plots are about, the same
    director or film series. target (mix()) pulls the row towards the
    genres and the films/series share the user likes, so a row is not ten
    of one kind even when one kind scores best.
    """
    from app import discover

    pool = list(entries)
    ids = [t.content_id for t, _s in pool]
    alike = similarities(ids, ids)
    plots = plot_vectors(ids)
    picked, counts = [], Counter()

    def near(title, other):
        value = alike.get((title.content_id, other.content_id), 0.0)
        a, b = plots.get(title.content_id), plots.get(other.content_id)
        if a is not None and b is not None:
            value = max(value, 0.9 * float(a @ b))
        if {p for p, _n in title.directors} & {p for p, _n in other.directors}:
            value = max(value, SAME_DIRECTOR)
        if title.collection_id and title.collection_id == other.collection_id:
            value = max(value, SAME_SERIES)
        return value

    while pool and len(picked) < size:
        best, best_value = None, None
        for position, (title, score) in enumerate(pool):
            closest = max((near(title, p) for p, _s in picked), default=0.0)
            value = spread * score - (1 - spread) * closest
            value -= CALIBRATION * _overshoot(counts, len(picked), title, target)
            if best_value is None or value > best_value:
                best, best_value = position, value
        title, score = pool.pop(best)
        picked.append((title, score))
        for key in discover.genre_keys(title):
            counts["g:" + key] += 1
        counts["t:" + title.media_type] += 1
    return picked


def slot(now=None):
    """The number of the current window (ROTATION_HOURS long)."""
    now = now or timezone.now()
    return int(now.timestamp() // (ROTATION_HOURS * 3600))


def rotation(user, media_type=None, size=20, previous=(), now=None, skip=()):
    """Content ids for a "Til dig" row in this window (ROTATION_HOURS).

    The best few not shown in the last window come first, then a draw
    weighted towards better matches, and a couple of good titles from just
    outside the user's usual taste. The same window always gives the same
    row; the next window gives a new one.
    """
    from app import discover

    skip = set(skip)
    # As many to choose among as without the titles other rows show
    entries = [
        e
        for e in ranked(user, media_type, limit=POOL + len(skip))
        if e[0].content_id not in skip
    ]
    if not entries:
        return []
    from app import impressions

    tired = impressions.penalties(user)
    if tired:
        # Shown often in Opdag or on Silo's first screen, never started: further down
        entries = sorted(
            ((t, max(0.0, s - tired.get(t.content_id, 0) / 100)) for t, s in entries),
            key=lambda e: e[1],
            reverse=True,
        )
    window = slot(now)
    rng = random.Random(f"{user.id}:{media_type}:{window}")
    previous = set(previous)
    # The very best keep their place hour after hour (the impression penalty
    # moves one passed over too often); the rest of the head is the best not
    # shown last hour, and last hour's titles are drawn less often
    anchors = entries[:BEST_KEPT]
    fresh = [e for e in entries[BEST_KEPT:] if e[0].content_id not in previous]
    head = anchors + fresh[: BEST_FIRST - len(anchors)]
    taken = {t.content_id for t, _s in head}
    rest = [e for e in entries if e[0].content_id not in taken]
    drawn = []
    weights = [
        max(0.01, score) ** 3 * (SHOWN_AGAIN if t.content_id in previous else 1.0)
        for t, score in rest
    ]
    while rest and len(drawn) < size * 2:
        position = rng.choices(range(len(rest)), weights=weights, k=1)[0]
        drawn.append(rest.pop(position))
        weights.pop(position)
    ctx = discover.context(user)
    chosen = diversify(
        head + drawn,
        size - explore_count(user),
        target=mix(ctx) if not media_type else {"genres": mix(ctx)["genres"]},
    )
    ids = [t.content_id for t, _s in chosen]
    # Outside the usual: well rated, not a close taste match; the hot ones likelier
    store, table = discover.scores(ctx)
    outside = store.rows(
        f"SELECT t.content_id, t.mkey, t.quality FROM c.titles t JOIN {table} s USING (idx) "
        "WHERE t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id) "
        "AND t.suggestable AND NOT s.seen AND t.quality > 0.6 AND s.fit > -0.1 AND s.fit < 0.35 "
        "AND ($type = '' OR t.media_type = $type) "
        "AND t.mkey NOT IN (SELECT unnest(strs($blocked))) "
        "AND t.content_id NOT IN (SELECT unnest(strs($skip))) "
        "ORDER BY t.content_id",
        {
            "user_id": user.id,
            "type": media_type or "",
            "blocked": discover._mkeys(ctx.blocked),
            "skip": sorted(set(ids) | previous | skip),
        },
    )
    heat = discover.hot_keys()
    picks = []
    weights = [
        (quality or 0) ** 2 + EXPLORE_HOT * heat.get(mkey, 0.0)
        for _c, mkey, quality in outside
    ]
    pool = [cid for cid, _m, _q in outside]
    while pool and len(picks) < explore_count(user):
        n = rng.choices(range(len(pool)), weights=weights, k=1)[0]
        picks.append(pool.pop(n))
        weights.pop(n)
    remember_explore(user, picks)
    for position, content_id in enumerate(picks):
        # Spread through the row's first screen, not at the end
        ids.insert(min(len(ids), EXPLORE_AT + position * EXPLORE_EVERY), content_id)
    return ids[:size]


EXPLORE_HOT = 1.0  # how much being hot now counts for an outside pick (quality squared is at most 1)
EXPLORE_AT = 4  # the first outside pick's place (0-based), the next ...
EXPLORE_EVERY = 4  # ... this many places later: all on the first screen
EXPLORE_KEY = "explore-picks:{user_id}"
EXPLORE_STATS_KEY = "explore-stats:{user_id}"
EXPLORE_KEPT_DAYS = 14
EXPLORE_HALF_DAYS = 21  # what outside picks did counts half after this long
EXPLORE_ENOUGH = 30  # first-screen showings before the count changes
EXPLORE_MORE = 0.05  # started this often: one more outside pick
EXPLORE_LESS = 0.01  # started this seldom: one fewer


def remember_explore(user, content_ids):
    """Keep which titles were outside picks, to count later whether they got started."""
    if not content_ids:
        return
    key = EXPLORE_KEY.format(user_id=user.id)
    found = cache.get(key) or {}
    now = time.time()
    found = {
        cid: when
        for cid, when in found.items()
        if now - when < EXPLORE_KEPT_DAYS * 86400
    }
    found.update(dict.fromkeys(content_ids, now))
    cache.set(key, found, EXPLORE_KEPT_DAYS * 86400)


def explore_picks(user):
    """The content ids that were outside picks lately."""
    return set(cache.get(EXPLORE_KEY.format(user_id=user.id)) or ())


def explore_stats(user):
    """(shown, started) of the outside picks, faded to now."""
    shown, started, when = cache.get(EXPLORE_STATS_KEY.format(user_id=user.id)) or (
        0.0,
        0.0,
        time.time(),
    )
    fade = 0.5 ** (max(0.0, time.time() - when) / (EXPLORE_HALF_DAYS * 86400))
    return shown * fade, started * fade


def count_explore(user, shown, started):
    """Add what the outside picks on the first screen did (silo_collections._count_started)."""
    if not shown and not started:
        return
    old_shown, old_started = explore_stats(user)
    cache.set(
        EXPLORE_STATS_KEY.format(user_id=user.id),
        (old_shown + shown, old_started + started, time.time()),
        None,
    )


def explore_count(user):
    """How many outside picks "Til dig" gets: EXPLORE, one more for a user who starts
    them, one fewer for one who never does (once they have been shown enough)."""
    shown, started = explore_stats(user)
    if shown < EXPLORE_ENOUGH:
        return EXPLORE
    rate = started / shown
    if rate >= EXPLORE_MORE:
        return EXPLORE + 1
    if rate < EXPLORE_LESS:
        return max(1, EXPLORE - 1)
    return EXPLORE


# How well it works -----------------------------------------------------------------------


EVAL_HISTORY_KEY = "taste-model-evaluation-history"
EVAL_HISTORY_KEPT = 16
TUNE_MIN_GAIN = 0.03  # a new blend must find this share more hidden titles to be taken
TUNE_MIN_HIDDEN = 12  # and the check must have hidden at least this many


def liked_dates(user):
    """{content id: when the user watched it} for what they tracked (None when unknown)."""
    from app.models import TV, Movie

    found = {}
    rows = [
        (("movie", str(media_id)), ended or created)
        for media_id, ended, created in Movie.objects.filter(
            user=user, item__source="tmdb"
        ).values_list(
            "item__media_id",
            "end_date",
            "created_at",
        )
    ]
    pace = series_pace(user)
    rows += [
        (
            ("tv", str(media_id)),
            (pace.get(str(media_id)) or (0, None, None))[2] or created,
        )
        for media_id, created in TV.objects.filter(
            user=user, item__source="tmdb"
        ).values_list(
            "item__media_id",
            "created_at",
        )
    ]
    by_key = silo_catalog.lookup_many([key for key, _w in rows])
    for key, when in rows:
        title = by_key.get(key)
        if title is not None and when is not None:
            found[title.content_id] = max(when, found.get(title.content_id, when))
    return found


PLAYS_SINCE_SHOWN_DAYS = (
    7  # tracked this long after it was last shown in Silo still counts as a play
)
PASSED_SHOWINGS = 2.0  # shown this often (faded) and never started: passed over


def silo_plays(user):
    """(played, passed): titles shown on a Silo row's first screen that the user
    then started, and those shown at least PASSED_SHOWINGS times and left.

    What people did with what they were offered, the second thing the check
    measures: a blend should put what they started above what they passed.
    """
    from app.models import TV, Movie

    shown = cache.get(f"silo-shown-{user.id}")  # app.impressions.record_silo
    if not isinstance(shown, dict) or not shown:
        return set(), set()
    tracked = {
        ("movie", str(media_id)): created
        for media_id, created in Movie.objects.filter(
            user=user, item__source="tmdb"
        ).values_list(
            "item__media_id",
            "created_at",
        )
    }
    tracked.update(
        {
            ("tv", str(media_id)): created
            for media_id, created in TV.objects.filter(
                user=user, item__source="tmdb"
            ).values_list(
                "item__media_id",
                "created_at",
            )
        }
    )
    by_id = silo_catalog.get_many(list(shown))
    now = time.time()
    played, passed = set(), set()
    for cid, (count, _day, when) in shown.items():
        title = by_id.get(cid)
        if title is None:
            continue
        created = tracked.get((title.media_type, str(title.tmdb_id)))
        if created is not None:
            if created.timestamp() >= when - PLAYS_SINCE_SHOWN_DAYS * 86400:
                played.add(cid)
        elif count * 0.5 ** (max(0.0, now - when) / (5 * 86400)) >= PASSED_SHOWINGS:
            passed.add(cid)
    return played, passed


def _held_out(user, positive, hidden_share):
    """The liked titles to hide: the most recently watched (a split in time).

    Predicting what someone watched last from what they watched before is
    what suggestions have to do; hiding at random lets the model peek at the
    future. Titles with no date (picks, Silo favourites) are never hidden.
    """
    import hashlib

    dates = liked_dates(user)
    liked = [
        cid
        for cid, _w in positive[: max(EVAL_MIN_LIKED, int(len(positive) * LIKED_SHARE))]
    ]
    dated = sorted(
        (cid for cid in liked if cid in dates), key=lambda cid: dates[cid], reverse=True
    )
    if len(dated) < EVAL_MIN_LIKED:
        # Too little dated history: fall back to a fixed shuffle
        dated = sorted(
            liked,
            key=lambda cid: hashlib.md5(
                f"{user.id}:{cid}".encode(), usedforsecurity=False
            ).hexdigest(),
        )
    return set(dated[: max(1, int(len(liked) * hidden_share))])


EVAL_SQL = """
SELECT t.content_id, s.quality, s.fit, s.plot, s.has_plot, s.simple, s.friendly, s.link, s.fresh, s.penalty,
       t.popularity,
       CASE WHEN t.added_at IS NULL THEN 0.0
            ELSE $lift * greatest(0.0, 1 - ($now - epoch(t.added_at)) / 86400 / $days) END AS new_lift,
       s.aff, s.pop, s.cf, s.has_cf, (t.media_type = 'tv')::DOUBLE AS is_tv,
       coalesce(epoch(t.added_at), 0.0) AS added, s.near
FROM c.titles t JOIN {table} s USING (idx)
WHERE t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id)
  AND t.suggestable AND NOT s.seen AND t.mkey NOT IN (SELECT unnest(strs($blocked)))
"""


def _scores(parts, weights, has_taste, watched=None):
    """Every candidate's score under a blend, as discover.SCORES_SQL and RANKED_WITH make it.

    watched: how many titles the user has seen (popularity's share of the match).
    """
    import numpy as np

    from app import discover

    (
        q,
        fit,
        plot,
        has_plot,
        simple,
        friendly,
        link,
        fresh,
        penalty,
        _pop,
        new_lift,
        aff,
        pop,
        cf,
        has_cf,
    ) = parts[:15]
    is_tv = _is_tv(parts)
    kind = _kind(parts)
    if has_taste:
        # A part a title has no vector for gives its share to fit
        def part(name):
            """A taste part's weight per candidate: series' own, films' for films."""
            film = weights.get(name, 0.0)
            return np.where(is_tv > 0.5, weights.get(TV_AFF[name], film), film)

        aff = (
            part("a_fit") * fit
            + part("a_simple") * simple
            + part("a_plot") * np.where(has_plot > 0.5, plot, fit)
            + part("a_cf") * np.where(has_cf > 0.5, cf, fit)
        ).clip(-1, 1)
        base = (
            weights["w_quality"] * q
            + weights["w_aff"] * (aff + 1) / 2
            + weights["w_friends"] * friendly
            + weights["w_link"] * (0.5 + 0.5 * link)
            + weights.get("w_kind", 0.0) * kind
        )
    else:
        base = 0.45 * q + 0.4 * (aff + 1) / 2 + 0.15 * friendly
    seen = discover.TRUST_AT if watched is None else watched
    share = np.where(
        is_tv > 0.5,
        discover.pop_share(seen, weights.get("w_pop_tv", weights.get("w_pop", 0.0))),
        discover.pop_share(seen, weights.get("w_pop", 0.0)),
    )
    match = (((1 - share) * base + share * pop + fresh) * 100 + 8 - penalty).clip(1, 99)
    return match / 100 + new_lift


# Learning the blend ------------------------------------------------------------------------
# The check's hidden titles (liked, watched lately) against the rest of what
# each user could be suggested: a logistic regression on the parts a match is
# made of says how much each part should weigh. Weights stay positive and keep
# the shape of the match (discover.SCORES_SQL), so the learned blend is used
# exactly as a hand-set one; it is only taken when it also ranks titles it
# did not learn from better (two halves, each judged by the other).
LEARN_NEGATIVES = 3000  # candidates per user the hidden titles are weighed against
LEARN_HARD = 0.67  # share of them from the current top LEARN_TOP: the choice is among good titles
LEARN_TOP = 1500
LEARN_STEPS = 400
LEARN_RATE = 0.5
LEARN_L2 = 1e-3
LEARN_POP_MAX = 0.2
# Series: popularity alone has done better than the taste (in the check,
# each taste part alone found series no better than chance), so it may weigh far more
LEARN_POP_TV_MAX = 0.9
LEARN_KIND_MAX = (
    0.3  # series or films as the user watches them: never more than this of the match
)
BASE_PARTS = (
    "w_quality",
    "w_aff",
    "w_friends",
    "w_link",
    "w_kind",
)  # the match's parts, summing to 1


def _is_tv(parts):
    """1 for a series, 0 for a film, per candidate (all films for parts from before series were told apart)."""
    import numpy as np

    return parts[15] if len(parts) > 15 else np.zeros(len(parts[0]))


def _kind(parts):
    """How much of what the user likes is of each candidate's kind (discover.kind_tv), 0.5 when not known."""
    import numpy as np

    return parts[16] if len(parts) > 16 else np.full(len(parts[0]), 0.5)


def with_kind(parts, share_tv):
    """parts with the kind column (index 16) for a user who likes share_tv series."""
    import numpy as np

    is_tv = _is_tv(parts)
    return [*parts[:16], np.where(is_tv > 0.5, share_tv, 1 - share_tv), *parts[16:]]


def _features(parts):
    """The parts of a match as columns: fit, plot, simple, quality, friends, links, popularity, rated like you.

    Popularity is two columns, films' and series', as each kind has its own share.
    """
    import numpy as np

    (
        q,
        fit,
        plot,
        has_plot,
        simple,
        friendly,
        link,
        _fresh,
        _penalty,
        _p,
        _new,
        _aff,
        pop,
        cf,
        has_cf,
    ) = parts[:15]
    is_tv = _is_tv(parts)
    plot = np.where(has_plot > 0.5, plot, fit)
    cf = np.where(has_cf > 0.5, cf, fit)
    film = 1 - is_tv
    return np.column_stack(
        [
            fit / 2 * film,
            plot / 2 * film,
            simple / 2 * film,
            q,
            friendly,
            0.5 + 0.5 * link,
            pop * film,
            cf / 2 * film,
            pop * is_tv,
            _kind(parts),
            # Series' own taste mix
            fit / 2 * is_tv,
            plot / 2 * is_tv,
            simple / 2 * is_tv,
            cf / 2 * is_tv,
        ]
    )


def _fit_logistic(x, y, weight, *, scaled=True):
    """Non-negative logistic regression coefficients (projected gradient descent).

    scaled=False: features are differences (pairs), kept centred on zero.
    """
    import numpy as np

    mean, scale = x.mean(axis=0), x.std(axis=0) + 1e-9
    if not scaled:
        mean = np.zeros(x.shape[1])
    z = (x - mean) / scale
    coef = np.zeros(x.shape[1])
    bias = 0.0
    total = weight.sum()
    for _ in range(LEARN_STEPS):
        p = 1 / (1 + np.exp(-(z @ coef + bias)))
        error = (p - y) * weight
        coef -= LEARN_RATE * (z.T @ error / total + LEARN_L2 * coef)
        bias -= LEARN_RATE * error.sum() / total
        # A part may count for nothing, never against: on the original scale too
        coef = np.maximum(coef, 0.0)
    return coef / scale


def _to_blend(coef):
    """A blend (BLEND_DEFAULT's keys) from coefficients of _features' columns, or None."""
    c_fit, c_plot, c_simple, c_q, c_f, c_l, c_pop, c_cf, c_pop_tv, c_kind, *series = (
        float(c) for c in coef
    )
    c_fit_tv, c_plot_tv, c_simple_tv, c_cf_tv = series or (
        c_fit,
        c_plot,
        c_simple,
        c_cf,
    )
    c_aff = c_fit + c_plot + c_simple + c_cf
    c_aff_tv = c_fit_tv + c_plot_tv + c_simple_tv + c_cf_tv
    # A check with one kind only says nothing of the other's mix: it takes this one's
    if c_aff_tv <= 0:
        c_fit_tv, c_plot_tv, c_simple_tv, c_cf_tv, c_aff_tv = (
            c_fit,
            c_plot,
            c_simple,
            c_cf,
            c_aff,
        )
    if c_aff <= 0:
        c_fit, c_plot, c_simple, c_cf, c_aff = (
            c_fit_tv,
            c_plot_tv,
            c_simple_tv,
            c_cf_tv,
            c_aff_tv,
        )
    if c_aff <= 0:
        return None
    # One w_aff for both kinds: each kind's own mix is a shape; the strength is their average
    c_aff, c_aff_raw = (c_aff + c_aff_tv) / 2, c_aff
    total = c_aff + c_q + c_f + c_l + c_kind
    if total <= 0:
        return None
    # _features halves fit, plot and simple as (aff + 1) / 2 does: w_aff * a_x = c_x
    return {
        "w_quality": round(c_q / total, 3),
        "w_aff": round(c_aff / total, 3),
        "w_friends": round(c_f / total, 3),
        "w_link": round(c_l / total, 3),
        "a_fit": round(c_fit / c_aff_raw, 3),
        "a_plot": round(c_plot / c_aff_raw, 3),
        "a_simple": round(c_simple / c_aff_raw, 3),
        "a_cf": round(c_cf / c_aff_raw, 3),
        "a_fit_tv": round(c_fit_tv / c_aff_tv, 3),
        "a_plot_tv": round(c_plot_tv / c_aff_tv, 3),
        "a_simple_tv": round(c_simple_tv / c_aff_tv, 3),
        "a_cf_tv": round(c_cf_tv / c_aff_tv, 3),
        "w_pop": round(min(LEARN_POP_MAX, c_pop / total), 3),
        "w_pop_tv": round(min(LEARN_POP_TV_MAX, c_pop_tv / total), 3),
        "w_kind": round(min(LEARN_KIND_MAX, c_kind / total), 3),
    }


AFF_PARTS = ("a_fit", "a_plot", "a_simple", "a_cf")
TV_AFF = {
    "a_fit": "a_fit_tv",
    "a_plot": "a_plot_tv",
    "a_simple": "a_simple_tv",
    "a_cf": "a_cf_tv",
}
AFF_PARTS_TV = tuple(TV_AFF.values())
SEARCH_TRIES = (
    60  # random steps around the current blend, judged on the hits themselves
)
SEARCH_STEP = 0.25  # each weight moved up to this share


def search_blend(current, value, masks, seed=0):
    """The blend near current that finds the most hidden titles (in masks), by random steps.

    value(weights, masks): how well a blend does (higher is better).
    """
    import numpy as np

    rng = np.random.default_rng(seed)
    best = dict(current)
    best_value = value(best, masks)
    for _ in range(SEARCH_TRIES):
        trial = {
            k: max(0.0, v * (1 + rng.uniform(-SEARCH_STEP, SEARCH_STEP)))
            for k, v in best.items()
        }
        if not best.get(
            "a_cf"
        ):  # a part that is off is tried a little, else it could never come on
            trial["a_cf"] = rng.choice([0.0, rng.uniform(0.0, SEARCH_STEP / 2)])
        if not best.get("a_cf_tv"):
            trial["a_cf_tv"] = rng.choice([0.0, rng.uniform(0.0, SEARCH_STEP / 2)])
        if not best.get("w_kind"):
            trial["w_kind"] = rng.choice([0.0, rng.uniform(0.0, LEARN_KIND_MAX / 2)])
        trial["w_kind"] = min(LEARN_KIND_MAX, trial.get("w_kind", 0.0))
        trial["w_pop"] = min(LEARN_POP_MAX, trial["w_pop"])
        # Series' share is also tried well above where it is: small steps would take many checks to get there
        tv = min(LEARN_POP_TV_MAX, trial.get("w_pop_tv", trial["w_pop"]))
        trial["w_pop_tv"] = round(
            float(
                min(
                    LEARN_POP_TV_MAX,
                    rng.choice([tv, rng.uniform(tv, LEARN_POP_TV_MAX)]),
                )
            ),
            3,
        )
        trial["w_pop"] = round(float(trial["w_pop"]), 3)
        w = sum(trial.get(k, 0.0) for k in BASE_PARTS)
        a = sum(trial[k] for k in AFF_PARTS)
        a_tv = sum(trial.get(k, 0.0) for k in AFF_PARTS_TV)
        if w <= 0 or a <= 0 or a_tv <= 0:
            continue
        for k in AFF_PARTS_TV:
            trial[k] = round(trial.get(k, 0.0) / a_tv, 3)
        for k in BASE_PARTS:
            trial[k] = round(trial[k] / w, 3)
        for k in AFF_PARTS:
            trial[k] = round(trial[k] / a, 3)
        trial_value = value(trial, masks)
        if trial_value > best_value:
            best, best_value = trial, trial_value
    return best


PAIRS_ABOVE = (
    60  # each hidden title against this many titles the current blend put above it
)


def learn_pairs(checked, train_masks, current, seed=0):
    """A blend from pairs (RankNet): each hidden title should beat the titles ranked above it, or None."""
    import numpy as np

    rng = np.random.default_rng(seed)
    diffs = []
    for n, (parts, mask, has_taste, _pool, watched, *_own) in enumerate(checked):
        positive = mask if train_masks is None else train_masks[n]
        if not has_taste or not positive.any():
            continue
        features = _features(parts)
        is_tv = _is_tv(parts)
        score = _scores(parts, current, has_taste, watched)
        order = np.argsort(-score, kind="stable")
        rank = np.empty(len(score), dtype=np.int64)
        rank[order] = np.arange(len(score))
        for pos in np.flatnonzero(positive):
            above = order[: rank[pos]]
            above = above[
                ~mask[above] & (is_tv[above] == is_tv[pos])
            ]  # the titles of its own kind above it
            if not len(above):
                continue
            # The nearest above matter most; a few from further up too
            pick = np.concatenate(
                [
                    above[-PAIRS_ABOVE // 2 :],
                    rng.choice(above, min(len(above), PAIRS_ABOVE // 2)),
                ]
            )
            diffs.append(features[pos] - features[pick])
    if not diffs:
        return None
    x = np.vstack(diffs)
    # Both ways round, so the fit needs no bias
    x = np.vstack([x, -x])
    y = np.concatenate([np.ones(len(x) // 2), np.zeros(len(x) // 2)])
    return _to_blend(_fit_logistic(x, y, np.ones(len(y)), scaled=False))


def learn_blend(checked, train_masks=None, seed=0, current=None):
    """The blend a logistic regression finds from the check's users, or None.

    checked: [(parts, hidden mask, has taste, pool, watched)]; train_masks:
    which hidden titles to learn from (all when None).
    """
    import numpy as np

    rng = np.random.default_rng(seed)
    xs, ys, ws = [], [], []
    for n, (parts, mask, has_taste, _pool, _watched, *_own) in enumerate(checked):
        if not has_taste:
            continue
        positive = mask if train_masks is None else train_masks[n]
        if not positive.any():
            continue
        features = _features(parts)
        negatives = np.flatnonzero(~mask)
        if len(negatives) > LEARN_NEGATIVES:
            hard_n = int(LEARN_NEGATIVES * LEARN_HARD) if current else 0
            hard = np.array([], dtype=np.int64)
            if hard_n:
                # What the current blend ranks high and the user did not pick
                order = np.argsort(
                    -_scores(parts, current, has_taste, _watched), kind="stable"
                )
                top = order[~mask[order]][:LEARN_TOP]
                hard = rng.choice(top, min(hard_n, len(top)), replace=False)
            rest = np.setdiff1d(negatives, hard)
            easy = rng.choice(
                rest, min(len(rest), LEARN_NEGATIVES - len(hard)), replace=False
            )
            negatives = np.concatenate([hard, easy])
        positives = np.flatnonzero(positive)
        xs += [features[positives], features[negatives]]
        ys += [np.ones(len(positives)), np.zeros(len(negatives))]
        # Each user's hidden titles weigh as much as their negatives
        ws += [
            np.full(len(positives), len(negatives) / len(positives)),
            np.ones(len(negatives)),
        ]
    if not xs:
        return None
    return _to_blend(
        _fit_logistic(np.vstack(xs), np.concatenate(ys), np.concatenate(ws))
    )


def _ranks(scores, hidden_mask, kinds=None):
    """1-based places of the hidden candidates when sorted by score (best first).

    kinds (1 for a series, 0 for a film, per candidate): each placed among
    its own kind, as the rows show them: the series and film rows hold one
    kind, and the mixed "Til dig" row keeps each kind to the user's own share.
    """
    import numpy as np

    order = np.argsort(-scores, kind="stable")
    place = np.empty(len(scores), dtype=np.int64)
    if kinds is None:
        place[order] = np.arange(1, len(scores) + 1)
    else:
        for kind in np.unique(kinds):
            same = order[kinds[order] == kind]
            place[same] = np.arange(1, len(same) + 1)
    return place[hidden_mask]


def _blends():
    """The blends the check tries: around the defaults, never far."""
    found = []
    for quality in (0.24, 0.32, 0.40):
        for link in (0.10, 0.18, 0.26):
            for plot in (0.10, 0.25, 0.40):
                for cf in (0.0, 0.15):  # rated like you: off, or a share taken from fit
                    found.append(
                        {
                            "w_quality": quality,
                            "w_link": link,
                            "w_friends": 0.10,
                            "w_aff": round(1 - quality - link - 0.10, 2),
                            "a_plot": plot,
                            "a_simple": 0.25,
                            "a_cf": cf,
                            "a_fit": round(0.75 - plot - cf, 2),
                        }
                    )
    return found


def _learned(checked, current, value):
    """learn_blend's blend when it ranks hidden titles it did not learn from better than current, else None.

    The hidden titles are split in two; a blend learned from each half is
    judged on the other half, against the current blend on the same half.
    value(weights, masks): how well a blend does on those hidden titles.
    """
    import numpy as np

    rng = np.random.default_rng(7)
    halves = []
    for _parts, mask, *_rest in checked:
        side = rng.random(len(mask)) < 0.5
        halves.append((mask & side, mask & ~side))
    # Learned alone, and half way between it and the current blend
    values = {"learned": 0, "mixed": 0, "pairs": 0, "pairs_mixed": 0, "search": 0}
    current_value = 0
    for train, judge in ((0, 1), (1, 0)):
        train_masks = [h[train] for h in halves]
        blend_half = learn_blend(checked, train_masks, seed=train, current=current)
        pairs_half = learn_pairs(checked, train_masks, current, seed=train)
        masks = [h[judge] for h in halves]
        for name, candidate in (
            ("learned", blend_half),
            ("mixed", blend_half and _halfway(current, blend_half)),
            ("pairs", pairs_half),
            ("pairs_mixed", pairs_half and _halfway(current, pairs_half)),
            ("search", search_blend(current, value, train_masks, seed=train)),
        ):
            # A way of learning that found nothing on a half is out
            values[name] = (
                None
                if candidate is None or values[name] is None
                else values[name] + value(candidate, masks)
            )
        current_value += value(current, masks)
    values = {name: found for name, found in values.items() if found is not None}
    best = max(values, key=values.get)
    logger.info(
        "Learned blend on unseen halves: %s against %s for the current one",
        values,
        current_value,
    )
    if values[best] <= current_value:
        return None
    if best == "search":
        return search_blend(current, value, None)
    if best.startswith("pairs"):
        learned = learn_pairs(checked, None, current)
    else:
        learned = learn_blend(checked, current=current)
    if learned is None:
        return None
    return learned if best in ("learned", "pairs") else _halfway(current, learned)


def _halfway(one, other):
    return {
        key: round((one.get(key, BLEND_DEFAULT[key]) + other[key]) / 2, 3)
        for key in BLEND_DEFAULT
    }


def evaluate(users, hidden_share=0.2, top=50, *, tune=True):
    """Hide each user's latest liked titles and see where suggestions rank them.

    A user's liked titles are their own strongest 30 % of what they
    watched (at least four): ratings, Silo favourites, rewatches and binges
    count most, so users who never rate are checked too. The most recently
    watched fifth is hidden: left out of everything (taste, plots, links,
    genres, what they have seen), and the titles are ranked as "Til dig"
    ranks them, and, to compare, by TMDB popularity alone.

    With tune, the blend of quality, taste, plot, links and friends that
    finds the most hidden titles in the top 20 and 50 is taken for
    everyone, when it is clearly better than the one in use.

    Returns {"users", "hidden", "found" (top 50), "found_20", "found_500",
    "median" (percent of the pool ranked above the middle hidden title),
    "baseline" ({"found", "found_20", "median"} by popularity), "unknown",
    "rate", "rate_20", "per_user", "blend", "tuned", "when"}; kept for the
    admin page, with a history of earlier checks.
    """
    import statistics
    import uuid

    import numpy as np

    from app import discover

    hidden_total = unknown = counted = 0
    places, base_places, per_user, checked = [], [], [], []
    kinds = []  # per checked user: the hidden films and the hidden series, apart
    plays = []  # per checked user: (started from a Silo row, shown there and passed over)
    store = _store()
    current = blend()
    for user in users if store is not None else ():
        positive = sorted(
            ((cid, w) for cid, w in signals(user) if w > 0), key=lambda e: (-e[1], e[0])
        )
        if len(positive) < EVAL_MIN_LIKED:
            continue
        hidden_ids = _held_out(user, positive, hidden_share)
        keys = set()
        hidden_series = set()
        for cid in hidden_ids:
            found = silo_catalog.get(cid)
            if found is not None:
                keys.add((found.media_type, str(found.tmdb_id)))
                if found.media_type == "tv":
                    hidden_series.add(cid)
        played, passed = silo_plays(user)
        for cid in played - hidden_ids:
            found = silo_catalog.get(cid)
            if found is not None:
                keys.add((found.media_type, str(found.tmdb_id)))
        ctx = discover.build_context(user, leave_out=frozenset(keys))
        ctx.table = f"scores_check_{int(user.id)}"
        ctx.stamp = uuid.uuid4().hex
        # The scores live in the store that made them: a catalog file rebuilt
        # during this long check gives the next users a new store
        scores_store, table = discover.scores(ctx)
        rows = (scores_store or store).rows(
            EVAL_SQL.format(table=table),
            {
                "user_id": user.id,
                "blocked": discover._mkeys(ctx.blocked),
                "lift": FRESH_LIFT,
                "days": FRESH_DAYS,
                "now": timezone.now().timestamp(),
            },
        )
        hidden_total += len(hidden_ids)
        if not rows:
            unknown += len(hidden_ids)
            continue
        ids = [row[0] for row in rows]
        parts = [
            np.array([row[n] for row in rows], dtype=np.float64)
            for n in range(1, len(rows[0]))
        ]
        parts = with_kind(parts, discover.kind_tv(ctx))
        mask = np.array([cid in hidden_ids for cid in ids])
        ranked_ids = {cid for cid, m in zip(ids, mask, strict=True) if m}
        unknown += len(hidden_ids) - len(ranked_ids)
        has_taste = bool(ctx.taste)
        pool = len(ids)
        watched = len(ctx.seen)
        own = blend(user.id)
        mine = _ranks(_scores(parts, own, has_taste, watched), mask, _is_tv(parts))
        popular = _ranks(parts[9], mask, _is_tv(parts))
        checked.append((parts, mask, has_taste, pool, watched, own, user.id))
        series_mask = np.array([cid in hidden_series for cid in ids])
        kinds.append({"movie": mask & ~series_mask, "tv": mask & series_mask})
        plays.append(
            (
                np.array([cid in played for cid in ids]),
                np.array([cid in passed for cid in ids]),
            )
        )
        places += [100 * p / pool for p in mine]
        base_places += [100 * p / pool for p in popular]
        # The table is in the store that made it (a newer file when the catalog was rebuilt meanwhile)
        why = _why_unranked(
            scores_store or store, table, user, ctx, hidden_ids - ranked_ids
        )
        held_back = _held_back(scores_store or store, hidden_ids - ranked_ids)
        per_user.append(
            {
                "name": user.get_username(),
                "titles": len(positive),
                "hidden": len(hidden_ids),
                "ranked": len(mine),
                "found_20": int((mine <= 20).sum()),
                "found": int((mine <= top).sum()),
                "median": round(statistics.median(100 * p / pool for p in mine), 1)
                if len(mine)
                else None,
                "pool": pool,
                "own_blend": own != current,
                "silo": _silo_read(user),
                "why": why,
                # Hidden titles never suggested for their votes or poster: which, and of what kind
                "held_back": held_back,
                "series_fit": _series_fit(
                    scores_store or store, ctx, ids, parts, series_mask
                ),
            }
        )
        counted += 1

    def totals(weights=None, popularity=False, masks=None):
        """(top 20, top 50, top 500) over everyone; weights None: each user's own blend."""
        found_20 = found_50 = found_500 = 0
        for n, (parts, mask, has_taste, _pool, watched, own, _uid) in enumerate(
            checked
        ):
            score = (
                parts[9]
                if popularity
                else _scores(parts, weights or own, has_taste, watched)
            )
            ranks = _ranks(score, mask if masks is None else masks[n], _is_tv(parts))
            found_20 += int((ranks <= 20).sum())
            found_50 += int((ranks <= top).sum())
            found_500 += int((ranks <= 500).sum())
        return found_20, found_50, found_500

    found_20, found_total, found_500 = totals()
    pop_20, pop_50, _pop_500 = totals(popularity=True)
    shares = []
    for parts, mask, has_taste, _pool, watched, own, _uid in checked:
        if mask.any():
            ranks = _ranks(_scores(parts, own, has_taste, watched), mask, _is_tv(parts))
            shares.append(float((ranks <= top).sum()) / float(mask.sum()))
    baseline = {
        "found_20": pop_20,
        "found": pop_50,
        "median": round(statistics.median(base_places), 1) if base_places else None,
    }
    by_type = _by_type(checked, kinds, totals, current)
    tuned = None
    personal = {}
    if tune and checked and hidden_total >= TUNE_MIN_HIDDEN:
        mine_value = _value(checked, current)
        best, best_value = None, mine_value
        for weights in _blends():
            weights = {
                **weights,
                # The grid is around films' taste mix: series keep theirs
                **{k: current[k] for k in AFF_PARTS_TV if k in current},
                "w_pop": current.get("w_pop", BLEND_DEFAULT["w_pop"]),
                "w_pop_tv": current.get(
                    "w_pop_tv", current.get("w_pop", BLEND_DEFAULT["w_pop_tv"])
                ),
                "w_kind": 0.0,
            }
            weights_value = _value(checked, weights)
            if weights_value > best_value:
                best, best_value = weights, weights_value
        learned = _learned(checked, current, lambda w, masks: _value(checked, w, masks))
        if learned is not None:
            learned_value = _value(checked, learned)
            if learned_value > best_value:
                best, best_value = learned, learned_value
        if (
            best is not None
            and best_value >= mine_value * (1 + TUNE_MIN_GAIN) + TUNE_MIN_STEP
            and _wins_resampled(checked, best, current) >= TUNE_MIN_WINS
            and _plays_allow(checked, plays, best, current)
        ):
            cache.set(
                BLEND_KEY,
                {
                    "weights": best,
                    "when": timezone.now(),
                    "gain": best_value - mine_value,
                },
                None,
            )
            f20, f50, _f500 = totals(best)
            tuned = {
                "weights": best,
                "found_20": f20,
                "found": f50,
                "learned": best is learned,
            }
        personal = _tune_personal(checked, best or current)
    result = {
        "users": counted,
        "hidden": hidden_total,
        "found": found_total,
        "found_20": found_20,
        "found_500": found_500,
        "unknown": unknown,
        "median": round(statistics.median(places), 1) if places else None,
        "rate": round(100 * found_total / hidden_total, 1) if hidden_total else None,
        "rate_20": round(100 * found_20 / hidden_total, 1) if hidden_total else None,
        # Each user counted alike: the average of their own share found in the top 50
        "rate_users": round(100 * sum(shares) / len(shares), 1) if shares else None,
        "rate_users_ci": _interval(shares),
        # What the first screen of "Til dig" would show (head kept, the rest drawn), not the plain ranking
        "shipped_10": _shipped(checked),
        **_page_and_debiased(checked, top),
        "personal": personal,
        "baseline": baseline,
        "by_type": by_type,
        "plays": _plays_summary(checked, plays, current),
        "per_user": sorted(per_user, key=lambda u: -u["titles"]),
        "blend": current,
        "tuned": tuned,
        "split": "time",
        "when": timezone.now(),
    }
    cache.set(EVAL_KEY, result, 60 * 24 * 60 * 60)
    history = cache.get(EVAL_HISTORY_KEY) or []
    history.insert(
        0,
        {
            k: result[k]
            for k in (
                "when",
                "users",
                "hidden",
                "found",
                "found_20",
                "median",
                "rate",
                "rate_20",
                "rate_users",
                "rate_users_ci",
                "shipped_10",
                "page_18",
                "page_found",
                "debiased",
                "baseline",
                "tuned",
                "by_type",
                "plays",
            )
        },
    )
    cache.set(EVAL_HISTORY_KEY, history[:EVAL_HISTORY_KEPT], None)
    return result


CF_PROBE = 0.25  # the share of taste "watched/rated like you" is given in the probe
KIND_PROBE = 0.15  # the share of the match "series or films as the user watches them" is given in the probe


def _with_kind(weights, share=KIND_PROBE):
    """weights with "series or films as the user watches them" at share of the match, the other parts scaled down."""
    rest = sum(weights.get(k, 0.0) for k in BASE_PARTS if k != "w_kind") or 1.0
    scaled = {
        k: weights.get(k, 0.0) * (1 - share) / rest for k in BASE_PARTS if k != "w_kind"
    }
    return {**weights, **scaled, "w_kind": share}


def _with_cf(weights, share=CF_PROBE):
    """weights with "watched/rated like you" at share of the taste, the other taste parts scaled down."""
    found = dict(weights)
    for parts, cf in ((AFF_PARTS, "a_cf"), (AFF_PARTS_TV, "a_cf_tv")):
        others = [k for k in parts if k != cf]
        rest = (
            sum(found.get(k, found.get(k.removesuffix("_tv"), 0.0)) for k in others)
            or 1.0
        )
        for k in others:
            found[k] = (
                found.get(k, found.get(k.removesuffix("_tv"), 0.0)) * (1 - share) / rest
            )
        found[cf] = share
    return found


# Each part of a match alone, as the check's columns hold it: which of them
# finds the titles people go on to watch (one kind at a time)
PART_PROBES = {
    "quality": 0,
    "fit": 1,
    "plot": 2,
    "simple": 4,
    "link": 6,
    "new": 10,
    "aff": 11,
    "pop": 12,
    "cf": 13,
    "added": 17,
    "near": 18,
    "link+near": (6, 18),
}


def _parts_alone(checked, masks):
    """{part: found in the top 50} ranking each user's candidates by one part alone."""
    found = {}
    for name, column in PART_PROBES.items():
        count = 0
        for (parts, *_rest), mask in zip(checked, masks, strict=True):
            columns = column if isinstance(column, tuple) else (column,)
            if max(columns) < len(parts) and mask.any():
                score = sum(parts[c] for c in columns)
                count += int((_ranks(score, mask, _is_tv(parts)) <= 50).sum())
        found[name] = count
    return found


POP_TV_PROBES = (
    0.35,
    0.5,
    0.7,
    0.9,
)  # series' popularity share tried in the check, to see the curve


def _by_type(checked, kinds, totals, current):
    """Films and series apart: how many were hidden and found (top 20 / 50), now and in two probes.

    "cf": with "watched/rated like you" given CF_PROBE of the taste (MovieLens
    for films, the co-watch map for series), "popular": by popularity alone.
    A series-heavy check can hide that a part helps one kind and not the other.
    """
    if not checked:
        return {}
    found = {}
    for kind in ("movie", "tv"):
        masks = [k[kind] for k in kinds]
        hidden = int(sum(m.sum() for m in masks))
        if not hidden:
            continue
        now_20, now_50, _ = totals(current, masks=masks)
        cf_20, cf_50, _ = totals(_with_cf(current), masks=masks)
        kind_20, kind_50, _ = totals(_with_kind(current), masks=masks)
        _pop_20, pop_50, _ = totals(popularity=True, masks=masks)
        found[kind] = {
            "hidden": hidden,
            "found_20": now_20,
            "found": now_50,
            "cf_found_20": cf_20,
            "cf_found": cf_50,
            "pop_found": pop_50,
            "kind_found_20": kind_20,
            "kind_found": kind_50,
            "alone": _parts_alone(checked, masks),
            # Each share as [top 20, top 50] (it moves films too: they share the ranking)
            "pop_tv": {
                str(share): list(
                    totals({**current, "w_pop_tv": share}, masks=masks)[:2]
                )
                for share in POP_TV_PROBES
            },
        }
    return found


PLAYS_MIN = 10  # started titles needed before the plays can stop a new blend
PLAYS_SLACK = 0.02  # a new blend may do this much worse on them, not more


def _plays_value(checked, plays, weights=None, popularity=False):
    """(how often a started title scores above a passed one, started, passed) over everyone.

    Pairs within each user; 0.5 is chance. weights None: each user's own blend.
    """
    import numpy as np

    above = pairs = started = left = 0
    for (parts, _mask, has_taste, _pool, watched, own, _uid), (played, passed) in zip(
        checked, plays, strict=True
    ):
        if not played.any() or not passed.any():
            continue
        score = (
            parts[9]
            if popularity
            else _scores(parts, weights or own, has_taste, watched)
        )
        passed_scores, started_scores = np.sort(score[passed]), score[played]
        # For each started title: the passed ones below it (ties count half)
        lower = np.searchsorted(passed_scores, started_scores, side="left")
        upper = np.searchsorted(passed_scores, started_scores, side="right")
        above += float((lower + 0.5 * (upper - lower)).sum())
        pairs += len(started_scores) * len(passed_scores)
        started += len(started_scores)
        left += len(passed_scores)
    return (above / pairs if pairs else None), started, left


def _plays_summary(checked, plays, _current):
    """For the admin page: the plays measured with the blend in use and by popularity alone."""
    value, started, left = _plays_value(checked, plays)
    popular, _s, _l = _plays_value(checked, plays, popularity=True)
    return {
        "started": started,
        "passed": left,
        "share": round(100 * value, 1) if value is not None else None,
        "popular": round(100 * popular, 1) if popular is not None else None,
    }


def _plays_allow(checked, plays, best, current):
    """Whether a new blend keeps what people actually started from Silo where it was."""
    new, started, _left = _plays_value(checked, plays, best)
    old, _s, _l = _plays_value(checked, plays, current)
    if new is None or old is None or started < PLAYS_MIN:
        return True
    return new >= old - PLAYS_SLACK


TUNE_MIN_STEP = 0.002  # and gain at least this much (the value is a share, see _value)
TUNE_MIN_WINS = 0.8  # and win in this share of the checks with the users drawn again (not one heavy user's luck)
RESAMPLES = 400
SHIPPED_DRAWS = 5  # the first screen is drawn this many times and averaged


def _user_values(checked, weights):
    """Each checked user's own value of a blend (as _value counts it), None where nothing was hidden."""
    values = []
    for parts, mask, has_taste, _pool, watched, *_own in checked:
        hidden = int(mask.sum())
        if not hidden:
            values.append(None)
            continue
        ranks = _ranks(_scores(parts, weights, has_taste, watched), mask, _is_tv(parts))
        values.append((int((ranks <= 20).sum()) + int((ranks <= 50).sum())) / hidden)
    return values


def _wins_resampled(checked, new, old, seed=0):
    """The share of resamples of the users (drawn with replacement) in which new beats old on average."""
    rng = random.Random(seed)
    pairs = [
        (a, b)
        for a, b in zip(
            _user_values(checked, new), _user_values(checked, old), strict=True
        )
        if a is not None
    ]
    if not pairs:
        return 0.0
    wins = 0
    for _ in range(RESAMPLES):
        drawn = [pairs[rng.randrange(len(pairs))] for _p in pairs]
        wins += sum(a - b for a, b in drawn) > 0
    return wins / RESAMPLES


def _interval(shares, seed=0):
    """[low, high]: where the per-user average lands in 90 % of resamples of the users (percent)."""
    if len(shares) < 2:
        return None
    rng = random.Random(seed)
    means = sorted(
        sum(shares[rng.randrange(len(shares))] for _s in shares) / len(shares)
        for _ in range(RESAMPLES)
    )
    return [
        round(100 * means[int(0.05 * RESAMPLES)], 1),
        round(100 * means[int(0.95 * RESAMPLES) - 1], 1),
    ]


PAGE_TITLES = (
    18  # the start screen's first three rows of six, films and series together
)
DEBIAS_POWER = 0.5  # a hidden title counts 1 / (popularity + DEBIAS_FLOOR) ** this


DEBIAS_FLOOR = 0.05


def _aligned(score, is_tv):
    """Scores with each kind's best (discover.TYPE_ALIGN_Q) lifted to the other's, as SCORES_SQL aligns them."""
    import numpy as np

    from app import discover

    tv = is_tv > 0.5
    if not tv.any() or tv.all():
        return score
    q = discover.TYPE_ALIGN_Q
    top_tv, top_film = np.quantile(score[tv], q), np.quantile(score[~tv], q)
    return score + np.where(
        tv, max(0.0, top_film - top_tv), max(0.0, top_tv - top_film)
    )


def _page_and_debiased(checked, top=50):
    """{"page_18": share of users with a hidden title on their first page (top PAGE_TITLES of
    films and series together), "page_found": hidden titles there, "debiased": percent of
    hidden titles in the top 50 when each counts less the better known it is}.

    The popularity of then is not kept, so the debiased rate stands in: a check that
    finds only the hits a user watched says little (Steck's unbiased recall).
    """
    import numpy as np

    with_page = page_found = users = 0
    weight_found = weight_all = 0.0
    for parts, mask, has_taste, _pool, watched, own, _uid in checked:
        if not mask.any():
            continue
        users += 1
        is_tv = _is_tv(parts)
        score = _scores(parts, own, has_taste, watched)
        mixed = _ranks(_aligned(score, is_tv), mask)
        hits = int((mixed <= PAGE_TITLES).sum())
        page_found += hits
        with_page += hits > 0
        ranks = _ranks(score, mask, is_tv)
        weights = (
            1.0 / (np.clip(parts[9][mask], 0, None) + DEBIAS_FLOOR) ** DEBIAS_POWER
        )
        weight_all += float(weights.sum())
        weight_found += float(weights[ranks <= top].sum())
    return {
        "page_18": round(100 * with_page / users, 1) if users else None,
        "page_found": page_found,
        "debiased": round(100 * weight_found / weight_all, 1) if weight_all else None,
    }


def _shipped(checked, screen=10):
    """Per user on average, the percent of hidden titles on "Til dig"'s first screen as
    rotation() makes it: the best BEST_FIRST, then a draw by score cubed from the pool."""
    import numpy as np

    shares = []
    for n, (parts, mask, has_taste, _pool, watched, own, _uid) in enumerate(checked):
        hidden = int(mask.sum())
        if not hidden:
            continue
        score = _scores(parts, own, has_taste, watched)
        order = np.argsort(-score, kind="stable")[:POOL]
        found = 0.0
        for draw in range(SHIPPED_DRAWS):
            rng = random.Random(f"{n}:{draw}")
            head = list(order[:BEST_FIRST])
            rest = list(order[BEST_FIRST:])
            weights = [max(0.01, float(score[i])) ** 3 for i in rest]
            while rest and len(head) < screen - EXPLORE:
                k = rng.choices(range(len(rest)), weights=weights, k=1)[0]
                head.append(rest.pop(k))
                weights.pop(k)
            found += int(mask[head].sum())
        shares.append(found / SHIPPED_DRAWS / min(hidden, screen))
    return round(100 * sum(shares) / len(shares), 1) if shares else None


def _value(checked, weights, masks=None):
    """How well a blend does, each user counted alike: the average over users of
    the share of their hidden titles in the top 20 and in the top 50 (0..2).

    A user with hundreds of hidden titles counts as much as one with five,
    so a blend is not tuned for the heaviest user alone.
    """
    shares = []
    for n, (parts, mask, has_taste, _pool, watched, *_own) in enumerate(checked):
        positive = mask if masks is None else masks[n]
        hidden = int(positive.sum())
        if not hidden:
            continue
        ranks = _ranks(
            _scores(parts, weights, has_taste, watched), positive, _is_tv(parts)
        )
        shares.append((int((ranks <= 20).sum()) + int((ranks <= 50).sum())) / hidden)
    return sum(shares) / len(shares) if shares else 0.0


def _tune_personal(checked, everyone):
    """Give users with a long history a blend of their own when it ranks their own
    hidden titles better, also those it did not learn from; drop it when not.

    {user id: gain} for the users given one.
    """
    found = {}
    for entry in checked:
        _parts, mask, has_taste, _pool, _watched, _own, user_id = entry
        key = PERSONAL_BLEND_KEY.format(user_id=user_id)
        if not has_taste or int(mask.sum()) < PERSONAL_MIN_HIDDEN:
            cache.delete(key)
            continue
        alone = [entry]
        learned = _learned(
            alone, everyone, lambda w, masks, alone=alone: _value(alone, w, masks)
        )
        base = _value(alone, everyone)
        gain = (_value(alone, learned) - base) if learned is not None else 0.0
        if learned is not None and gain >= base * TUNE_MIN_GAIN + TUNE_MIN_STEP:
            cache.set(
                key, {"weights": learned, "when": timezone.now(), "gain": gain}, None
            )
            found[user_id] = round(gain, 4)
        else:
            cache.delete(key)
    return found


def evaluation_history():
    """Earlier checks, newest first (the latest included)."""
    return cache.get(EVAL_HISTORY_KEY) or []


def _silo_read(user):
    """How many titles were read from the user's Silo, and when in full (or "never")."""
    from users.models import SiloVisible

    found = (
        SiloVisible.objects.filter(user=user)
        .values_list("content_ids", "full_at")
        .first()
    )
    if found is None:
        return "never read"
    ids, full_at = found
    return f"{len(ids or ())} read" + (
        f", in full {full_at:%d.%m %H:%M}" if full_at else ", never in full"
    )


def _pool_size(store, table, user, ctx):
    """How many titles the user can be suggested at all."""
    from app import discover

    return store.rows(
        f"SELECT count(*) FROM c.titles t JOIN {table} s USING (idx) "
        "WHERE t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id) AND t.suggestable AND NOT s.seen "
        "AND t.mkey NOT IN (SELECT unnest(strs($blocked)))",
        {"user_id": user.id, "blocked": discover._mkeys(ctx.blocked)},
    )[0][0]


def _why_unranked(store, table, user, ctx, content_ids):
    """{reason: count} for hidden titles the check could not rank."""
    from app import discover

    if not content_ids:
        return {}
    rows = {
        row[0]: row[1:]
        for row in store.rows(
            f"SELECT t.content_id, t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id), "
            f"t.suggestable, t.mkey IN (SELECT unnest(strs($blocked))), s.seen "
            f"FROM c.titles t JOIN {table} s USING (idx) WHERE t.content_id IN (SELECT unnest(strs($ids)))",
            {
                "user_id": user.id,
                "blocked": discover._mkeys(ctx.blocked),
                "ids": sorted(content_ids),
            },
        )
    }
    why = Counter()
    for cid in content_ids:
        found = rows.get(cid)
        if found is None:
            why["not in catalog"] += 1
        elif not found[0]:
            why["not in their Silo"] += 1
        elif not found[1]:
            why["too few votes or no poster"] += 1
        elif found[2]:
            why["not interested"] += 1
        elif found[3]:
            why["still seen"] += 1
        else:
            why["other"] += 1
    return dict(why)


HELD_BACK_SHOWN = 25


SERIES_FIT_SHOWN = 6


def _series_fit(store, ctx, ids, parts, series_mask):
    """Why the taste profile finds a user's series or not: its strongest terms, the
    series it fits best, where the hidden series land on fit, and what they are made of."""
    try:
        return _series_fit_now(store, ctx, ids, parts, series_mask)
    except Exception:
        logger.exception("Series fit look failed")
        return None


def _series_fit_now(store, ctx, ids, parts, series_mask):
    import numpy as np

    is_tv = _is_tv(parts) > 0
    if not series_mask.any() or not is_tv.any():
        return None
    fit = parts[1]
    order = [i for i in np.argsort(-fit) if is_tv[i]]
    place = {i: n + 1 for n, i in enumerate(order)}
    hidden = sorted(place[i] for i in np.flatnonzero(series_mask))
    taste = sorted(ctx.taste.items(), key=lambda e: -abs(e[1]))
    shown = [ids[i] for i in order[:SERIES_FIT_SHOWN]]
    worst = [ids[i] for i in np.flatnonzero(series_mask)][:SERIES_FIT_SHOWN]
    names = dict(
        store.rows(
            "SELECT content_id, title FROM c.titles WHERE content_id IN (SELECT unnest(strs($ids)))",
            {"ids": shown + worst},
        )
    )
    made_of = {}
    for cid, term, value in store.rows(
        """
        SELECT t.content_id, terms.term, v.value FROM c.titles t JOIN c.vec v USING (idx) JOIN c.terms USING (term_id)
        WHERE t.content_id IN (SELECT unnest(strs($ids))) ORDER BY v.value DESC
        """,
        {"ids": worst},
    ):
        made_of.setdefault(cid, []).append((term, value))
    in_taste = set(ctx.taste)
    return {
        "taste_terms": [[t, round(w, 3)] for t, w in taste[:15]],
        "taste_tv_share": round(sum(w * w for t, w in taste if t == "t:tv"), 4),
        "top_fit": [names.get(cid, cid) for cid in shown],
        "hidden_places": hidden[:30],
        "series_pool": len(order),
        "hidden_made_of": [
            {
                "title": names.get(cid, cid),
                "fit": round(float(fit[ids.index(cid)]), 4),
                "terms": [t for t, _v in made_of.get(cid, [])[:10]],
                "shared": sum(1 for t, _v in made_of.get(cid, []) if t in in_taste),
                "terms_total": len(made_of.get(cid, [])),
            }
            for cid in worst
        ],
    }


def _held_back(store, content_ids):
    """Hidden titles not suggestable (too few votes or no poster): {"movie": n, "tv": n, "titles": [...]}."""
    found = {"movie": 0, "tv": 0, "titles": []}
    if not content_ids:
        return found
    held = {
        row[0]
        for row in store.rows(
            "SELECT content_id FROM c.titles WHERE NOT suggestable AND content_id IN (SELECT unnest(strs($ids)))",
            {"ids": sorted(content_ids)},
        )
    }
    for cid in sorted(held):
        title = silo_catalog.get(cid)
        if title is None:
            continue
        found[title.media_type] = found.get(title.media_type, 0) + 1
        if len(found["titles"]) < HELD_BACK_SHOWN:
            found["titles"].append(
                f"{title.media_type} · {title.title_en} ({title.year or '?'}) · {title.vote_count or 0} votes"
                f" · {title.language or '?'}{'' if title.image else ' · no poster'}"
            )
    return found


def last_evaluation():
    """The latest evaluate() result, or None."""
    return cache.get(EVAL_KEY)
