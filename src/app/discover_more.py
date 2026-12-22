"""Opdag's personal rows and tools: today's pick, theme rows, "Fordi du så",
"Til jer to", why a title is suggested, the quick taste test and the user's
Opdag settings (welcome, genres never shown, saved filter sets)."""

import datetime
import json
import logging
import math
import random
import re
import threading
import time
from collections import OrderedDict

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from app import ai_text, discover, impressions, taste_model
from integrations import silo_catalog

logger = logging.getLogger(__name__)

ROW_SIZE = 18
THEME_ROWS = 8  # "Fordi du kan lide …" rows, drawn anew every few hours
THEME_POOL = 30  # ... from this many of the themes and moods that fit best
THEME_AGAIN = 0.15  # a theme shown in the last window is this much less likely
MOOD_MIN_SEEN = 3  # a mood counts for the user from this many titles seen
MOOD_SURE = (
    12  # ... and fully from this many (a rare tag seen three times is no strong taste)
)
RECENT_TITLES = 30  # the latest titles watched, for where their taste is heading
RECENT_WEIGHT = 0.6  # of a theme's score; the rest is overall taste
THEME_MIN = 6  # a theme row needs this many titles
BECAUSE_ROWS = 3  # "Fordi du så …" rows
BECAUSE_DAYS = 60  # what counts as watched lately
BECAUSE_RECENT = 10  # of the latest watches, the rows turn among this many
BECAUSE_FROM = 6  # rated lower than this, a title does not lead a row
RATED_FROM = 8  # "Fordi du gav X" uses titles rated this or better
TWO_MIN = 55  # "Til jer to": both must match at least this well
QUICK_TEST_SIZE = 10
SAVED_MAX = 8
PICK_POOL = 12


def _cards(found, ctx, extra=""):
    return discover.cards(
        [t for t, _m in found], ctx, extra, known={t.content_id: m for t, m in found}
    )


def _daily(user, salt=""):
    return random.Random(f"{user.id}-{timezone.localdate()}-{salt}")


ROTATE_HOURS = 1  # the rows turn this often (with the hourly snapshot and Silo rows), so Opdag keeps moving
IMPRESSION_HOURS = (
    4  # a card on the screen counts once per this many hours (app.impressions)
)


def rotation_slot():
    now = timezone.localtime()
    return f"{now.date()}-{now.hour // ROTATE_HOURS}"


def impression_slot():
    """The window a card on the screen counts once in: longer than the rows' hour, so a
    user who looks at Opdag often is not told the same titles are being ignored."""
    now = timezone.localtime()
    return f"{now.date()}-i{now.hour // IMPRESSION_HOURS}"


def _turn(user, salt=""):
    """A random order that holds for a few hours, then turns."""
    return random.Random(f"{user.id}-{rotation_slot()}-{salt}")


# One title, one row ------------------------------------------------------------

CLAIMS_KEY = "opdag-claims:{user_id}:{slot}"
CLAIM_MIN = 8  # a row keeps titles shown elsewhere rather than drop under this many


def _card_id(card):
    return getattr(getattr(card, "title", None), "content_id", None)


def claim(user, section, cards):
    """The cards of one row less those another row on Opdag shows already.

    The rows load side by side, so each notes what it showed (for this
    window of a few hours) and the next one to load keeps clear of it. A
    row that would get too short keeps some repeats at its end.
    """
    from django.core.cache import cache

    cards = list(cards or ())
    if not cards:
        return cards
    key = CLAIMS_KEY.format(user_id=user.id, slot=rotation_slot())
    claims = cache.get(key) or {}
    taken = {cid for other, ids in claims.items() if other != section for cid in ids}
    kept = [c for c in cards if _card_id(c) not in taken]
    if len(kept) < min(CLAIM_MIN, len(cards)):
        kept += [c for c in cards if _card_id(c) in taken][
            : min(CLAIM_MIN, len(cards)) - len(kept)
        ]
    claims[section] = [_card_id(c) for c in kept]
    cache.set(key, claims, ROTATE_HOURS * 3600)
    return kept


# Today's pick -----------------------------------------------------------------


def daily_pick(user):
    """One strong suggestion for today, with a backdrop: (card, reasons) or None."""
    ctx = discover.context(user)
    lift, lift_params, _label = discover.moment(ctx)
    pool = discover.scored_titles(
        user,
        ctx,
        "NOT s.seen AND NOT s.planned AND t.backdrop <> '' AND t.image <> '' AND t.vote_count >= 50",
        lift_params,
        order=f"s.exact + 100 * ({lift}) DESC, t.popularity DESC",
        limit=PICK_POOL,
    )
    if not pool:
        return None
    title, found = _daily(user, "pick").choice(pool)
    card = discover.cards([title], ctx, known={title.content_id: found})[0]
    return {"card": card, "why": why(user, title, ctx, limit=3)}


# Rows ---------------------------------------------------------------------------

TOP_SHOWN = 18  # "Bedste match til dig" shows this many; other rows skip them
TOP_FIXED = 8  # the very best always lead the row
TOP_POOL = 60  # the rest turn every few hours among this many


def best_match(user, ctx=None):
    """[(title, match)] for "Bedste match til dig": the best few, then a turning handful."""
    ctx = ctx or discover.context(user)
    where, params = discover._where(discover.Filters())
    lift, lift_params, _label = discover.moment(ctx)
    found = discover.scored_titles(
        user,
        ctx,
        where,
        {**params, **lift_params},
        order=f"s.exact + 100 * ({lift}) DESC, t.popularity DESC",
        limit=TOP_POOL,
    )
    found = impressions.reorder(user, found)  # shown often, never opened: further down
    lead = min(TOP_FIXED, TOP_SHOWN)
    # The lead: the best, kept to the user's own mix and not all of one kind
    fixed = [
        (t, round(score * 100))
        for t, score in taste_model.diversify(
            [(t, m / 100) for t, m in found[: lead * 3]],
            lead,
            spread=0.85,
            target=taste_model.mix(ctx),
        )
    ]
    taken = {t.content_id for t, _m in fixed}
    rest = [f for f in found if f[0].content_id not in taken]
    order = {t.content_id: n for n, (t, _m) in enumerate(rest)}
    picked = _turn(user, "best").sample(rest, min(len(rest), TOP_SHOWN - lead))
    return fixed + sorted(picked, key=lambda f: order[f[0].content_id])


def best_match_cards(user):
    ctx = discover.context(user)
    return _cards(best_match(user, ctx), ctx)


_TOP_IDS_LOCK = threading.Lock()
_TOP_IDS_CACHE: OrderedDict = OrderedDict()
_TOP_IDS_MAX = 256


def _top_ids(user, ctx):
    """The content ids in "Bedste match til dig" right now (memoized per context stamp & rotation slot)."""
    key = (
        user.id,
        getattr(ctx, "stamp", ""),
        rotation_slot(),
        discover.MEDIA_SCOPE.get(),
    )
    with _TOP_IDS_LOCK:
        cached = _TOP_IDS_CACHE.get(key)
        if cached is not None:
            _TOP_IDS_CACHE.move_to_end(key)
            return cached
    ids = tuple(t.content_id for t, _m in best_match(user, ctx))
    with _TOP_IDS_LOCK:
        _TOP_IDS_CACHE[key] = ids
        _TOP_IDS_CACHE.move_to_end(key)
        while len(_TOP_IDS_CACHE) > _TOP_IDS_MAX:
            _TOP_IDS_CACHE.popitem(last=False)
    return ids


def _skip_sql(where, params, skip):
    if not skip:
        return where, params
    return f"{where} AND t.content_id NOT IN (SELECT unnest(strs($skip_ids)))", {
        **params,
        "skip_ids": sorted(skip),
    }


def preset_row(user, key, limit=ROW_SIZE):
    """The first titles of one of discover.PRESETS, as cards."""
    ctx = discover.context(user)
    filters = discover.Filters(preset=key)
    where, params = discover._where(filters)
    if key != "planlagt":
        where, params = _skip_sql(where, params, _top_ids(user, ctx))
    found = discover.scored_titles(
        user, ctx, where, params, order=discover.order_of(filters), limit=limit * 3
    )
    if (
        key not in ("boble", "planlagt")
        and discover.order_of(filters) == discover.ORDERS["match"]
    ):
        found = impressions.reorder(user, found)
    if key == "boble":
        # A new handful every few hours from the best rated
        _turn(user, key).shuffle(found)
    return _cards(found[:limit], ctx)


def recent_watches(user):
    """[(when, (type, tmdb id), status, score)] of what the user watched, newest first."""
    from django.db.models import Max

    from app.models import TV, Movie

    watched = [
        (when, ("movie", str(media_id)), status, score)
        for media_id, when, status, score in Movie.objects.filter(
            user=user, item__source="tmdb"
        )
        .exclude(status="Planning")
        .annotate(when=Max("end_date"))
        .values_list("item__media_id", "when", "status", "score")
        if when
    ] + [
        (when, ("tv", str(media_id)), status, score)
        for media_id, when, status, score in TV.objects.filter(
            user=user, item__source="tmdb"
        )
        .annotate(when=Max("seasons__episodes__end_date"))
        .values_list("item__media_id", "when", "status", "score")
        if when
    ]
    watched.sort(key=lambda w: w[0], reverse=True)
    seen = set()
    return [w for w in watched if not (w[1] in seen or seen.add(w[1]))]


def recent_titles(user, limit=RECENT_TITLES, *, liked_only=False):
    """The Silo titles the user watched last, newest first.

    liked_only: leave out what they dropped or rated low (BECAUSE_FROM).
    """
    keys = [
        key
        for _when, key, status, score in recent_watches(user)
        if not liked_only
        or (status != "Dropped" and (score is None or score >= BECAUSE_FROM))
    ][: limit * 2]
    index = silo_catalog.lookup_many(keys)
    return [index[key] for key in keys if key in index][:limit]


def user_themes(user, ctx=None):
    """The themes that fit the user now: [(key, label, score, recent)], best first.

    A theme scores by how much of what they watched lately it covers (the
    newest counting most) and by the taste model's weights for its words,
    so the rows follow where their viewing is heading. recent: mostly from
    lately, for the heading.
    """
    ctx = ctx or discover.context(user)
    taste = {}
    recent = {}
    lately = recent_titles(user, liked_only=True)
    for key, (label, words) in discover.THEMES.items():
        weight = sum(max(0.0, ctx.taste.get(f"k:{word}", 0.0)) for word in words)
        if weight > 0:
            taste[key] = (str(label), weight)
        wanted = set(words)
        hits = sum(
            1 / (1 + position / 10)
            for position, title in enumerate(lately)
            if wanted & {k.lower() for k in title.keywords}
        )
        if hits:
            recent[key] = (str(label), hits)
    top_taste = max((w for _l, w in taste.values()), default=0) or 1
    top_recent = max((h for _l, h in recent.values()), default=0) or 1
    found = []
    for key in taste.keys() | recent.keys():
        label = (taste.get(key) or recent.get(key))[0]
        from_taste = taste.get(key, ("", 0))[1] / top_taste
        from_recent = recent.get(key, ("", 0))[1] / top_recent
        score = RECENT_WEIGHT * from_recent + (1 - RECENT_WEIGHT) * from_taste
        found.append((key, label, score, from_recent > from_taste))
    found.sort(key=lambda f: f[2], reverse=True)
    return found


# Moods (integrations.tags) as they read after "Fordi du kan lide …"
MOOD_PHRASES = {
    "hyggelig": gettext_lazy("hygge"),
    "feelgood": gettext_lazy("feel-good"),
    "moerk": gettext_lazy("mørke historier"),
    "tankevaekkende": gettext_lazy("noget tankevækkende"),
    "uhygge": gettext_lazy("uhygge"),
    "romantisk": gettext_lazy("romantik"),
    "sjov": gettext_lazy("humor"),
    "nervepirrende": gettext_lazy("spænding"),
    "roerende": gettext_lazy("rørende historier"),
    "inspirerende": gettext_lazy("inspirerende historier"),
    "actionfyldt": gettext_lazy("action"),
    "episk": gettext_lazy("det episke"),
    "gaadefuld": gettext_lazy("mysterier"),
    "skaev": gettext_lazy("det skæve og finurlige"),
    "melankolsk": gettext_lazy("det melankolske"),
    "nostalgisk": gettext_lazy("nostalgi"),
    "barsk": gettext_lazy("det barske"),
    "eventyr": gettext_lazy("eventyr og ekspeditioner"),
    "dyr": gettext_lazy("dyr"),
    "natur": gettext_lazy("naturen"),
    "rejser": gettext_lazy("rejser"),
    "kunst": gettext_lazy("kunst og kunstnere"),
    "fremtid": gettext_lazy("fremtiden"),
    # What a story is about
    "sandhistorie": gettext_lazy("sande historier"),
    "krimi": gettext_lazy("krimi og efterforskning"),
    "rummet": gettext_lazy("rummet"),
    "sport": gettext_lazy("sport"),
    "musik": gettext_lazy("musik"),
    "kup": gettext_lazy("kup og røverier"),
    "spioner": gettext_lazy("spioner"),
    "historisk": gettext_lazy("historiske fortællinger"),
    "krig": gettext_lazy("krig"),
    "jura": gettext_lazy("retssager og advokater"),
    "hospital": gettext_lazy("hospitaler og læger"),
    "mad": gettext_lazy("mad"),
    "overlevelse": gettext_lazy("kampen for at overleve"),
    "haevn": gettext_lazy("hævn"),
    "politik": gettext_lazy("politik og magt"),
    "superhelte": gettext_lazy("superhelte"),
    "tidsrejser": gettext_lazy("tidsrejser"),
    "magi": gettext_lazy("magi"),
    "monstre": gettext_lazy("monstre"),
    "katastrofe": gettext_lazy("katastrofer"),
    "opvaekst": gettext_lazy("opvækst"),
    "venskab": gettext_lazy("venskab"),
    "familieliv": gettext_lazy("familieliv"),
    "overnaturligt": gettext_lazy("det overnaturlige"),
    "atmosfaerisk": gettext_lazy("det atmosfæriske"),
    "visuel": gettext_lazy("det visuelt imponerende"),
    "satirisk": gettext_lazy("satire og sort humor"),
    "psykologisk": gettext_lazy("det psykologiske"),
    "bander": gettext_lazy("bander og mafia"),
    "rumvaesner": gettext_lazy("rumvæsner"),
}
# A tag crossed with a genre ("mørke krimier"): (tag, genre key) -> what the row is about
TAG_GENRES = {
    ("moerk", "crime"): gettext_lazy("mørke krimier"),
    ("moerk", "drama"): gettext_lazy("mørke dramaer"),
    ("barsk", "crime"): gettext_lazy("barske krimier"),
    ("gaadefuld", "crime"): gettext_lazy("gådefulde krimier"),
    ("hyggelig", "comedy"): gettext_lazy("hyggelige komedier"),
    ("hyggelig", "family"): gettext_lazy("hyggelige familiefilm"),
    ("feelgood", "comedy"): gettext_lazy("feel-good komedier"),
    ("skaev", "comedy"): gettext_lazy("skæve komedier"),
    ("romantisk", "comedy"): gettext_lazy("romantiske komedier"),
    ("roerende", "drama"): gettext_lazy("rørende dramaer"),
    ("melankolsk", "drama"): gettext_lazy("melankolske dramaer"),
    ("sandhistorie", "drama"): gettext_lazy("dramaer efter virkeligheden"),
    ("sandhistorie", "crime"): gettext_lazy("sande krimihistorier"),
    ("krimi", "documentary"): gettext_lazy("true crime-dokumentarer"),
    ("historisk", "drama"): gettext_lazy("historiske dramaer"),
    ("tankevaekkende", "scifi"): gettext_lazy("tankevækkende science fiction"),
    ("actionfyldt", "scifi"): gettext_lazy("science fiction med action"),
    ("episk", "fantasy"): gettext_lazy("episk fantasy"),
    ("uhygge", "mystery"): gettext_lazy("uhyggelige mysterier"),
    ("nervepirrende", "drama"): gettext_lazy("nervepirrende dramaer"),
    ("atmosfaerisk", "horror"): gettext_lazy("atmosfæriske gysere"),
    ("atmosfaerisk", "scifi"): gettext_lazy("atmosfærisk science fiction"),
    ("psykologisk", "thriller"): gettext_lazy("psykologiske thrillere"),
    ("psykologisk", "drama"): gettext_lazy("psykologiske dramaer"),
    ("satirisk", "comedy"): gettext_lazy("satiriske komedier"),
    ("bander", "crime"): gettext_lazy("gangsterhistorier"),
    ("visuel", "scifi"): gettext_lazy("visuelt imponerende science fiction"),
}
# A mood and the keyword theme (discover.THEMES) about the same: only one of them makes a row
TAG_THEME_TWINS = {
    "sandhistorie": "sande",
    "kup": "kup",
    "haevn": "haevn",
    "venskab": "venskab",
    "opvaekst": "opvaekst",
    "tidsrejser": "tidsrejser",
    "rummet": "rummet",
    "superhelte": "superhelte",
    "sport": "sport",
    "overlevelse": "overlevelse",
    "magi": "magi",
    "spioner": "spioner",
    "politik": "politik",
    "musik": "musik",
    "katastrofe": "katastrofer",
    "familieliv": "familieliv",
    "mad": "mad",
    "jura": "advokater",
    "hospital": "laeger",
    "monstre": "monstre",
    "overnaturligt": "overnaturligt",
    "kunst": "kunst",
    "dyr": "dyr",
    "natur": "natur",
    "rejser": "rejser",
    "historisk": "historie",
    "krimi": "efterforskning",
    "krig": "krig",
    "satirisk": "satire",
    "psykologisk": "psykologisk",
    "bander": "mafia",
    "rumvaesner": "rumvaesner",
}
TAG_GENRE_SEP = "."  # mood key of a crossing: MOOD_PREFIX + tag + "." + genre
MOOD_PREFIX = "mood-"

# Genre rows from where and when the user's titles are from ("koreanske
# thrillere", "90'er-komedier"), as Netflix's rows: the user's genres crossed
# with their countries and decades
COMBO_PREFIX = "combo-"
COMBO_GENRES = {
    "action": gettext_lazy("action"),
    "comedy": gettext_lazy("komedier"),
    "crime": gettext_lazy("krimier"),
    "documentary": gettext_lazy("dokumentarer"),
    "drama": gettext_lazy("dramaer"),
    "horror": gettext_lazy("gysere"),
    "thriller": gettext_lazy("thrillere"),
    "romance": gettext_lazy("romantiske historier"),
    "scifi": gettext_lazy("science fiction"),
    "fantasy": gettext_lazy("fantasy"),
    "mystery": gettext_lazy("mysterier"),
    "animation": gettext_lazy("animation"),
    "family": gettext_lazy("familiefilm"),
    "war": gettext_lazy("krigsfilm"),
    "history": gettext_lazy("historiske film"),
    "adventure": gettext_lazy("eventyrfilm"),
}
COMBO_COUNTRIES = {
    "DK": gettext_lazy("danske"),
    "SE": gettext_lazy("svenske"),
    "NO": gettext_lazy("norske"),
    "GB": gettext_lazy("britiske"),
    "KR": gettext_lazy("koreanske"),
    "JP": gettext_lazy("japanske"),
    "FR": gettext_lazy("franske"),
    "ES": gettext_lazy("spanske"),
    "DE": gettext_lazy("tyske"),
    "IT": gettext_lazy("italienske"),
    "IS": gettext_lazy("islandske"),
    "FI": gettext_lazy("finske"),
    "AU": gettext_lazy("australske"),
    "IE": gettext_lazy("irske"),
    "IN": gettext_lazy("indiske"),
}
# Named as films ("eventyrfilm"): films only, so the row holds what it says
COMBO_FILMS = ("family", "war", "history", "adventure")
COMBO_DECADES = range(1960, 2020, 10)
COMBO_MIN = 0.15  # how much a genre, country or decade must weigh in the user's taste
COMBO_TOP = (
    0.8  # the best combination scores this (a theme or mood that fits well still leads)
)


def _combo_label(genre, place):
    if place.isdigit():
        return _("%(decade)s'er-%(genre)s") % {
            "decade": place[2:],
            "genre": COMBO_GENRES[genre],
        }
    return _("%(country)s %(genre)s") % {
        "country": COMBO_COUNTRIES[place],
        "genre": COMBO_GENRES[genre],
    }


def user_combos(user, ctx=None):
    """Genres crossed with the user's countries and decades: [(key, label, score, False)], best first."""
    ctx = ctx or discover.context(user)
    genres = {
        g: w
        for g, w in (ctx.genres or {}).items()
        if g in COMBO_GENRES and w >= COMBO_MIN
    }
    places = {
        c: w
        for c, w in (ctx.countries or {}).items()
        if c in COMBO_COUNTRIES and w >= COMBO_MIN
    }
    places |= {
        str(d): w
        for d, w in (ctx.decades or {}).items()
        if int(d) in COMBO_DECADES and w >= COMBO_MIN
    }
    found = [
        (f"{COMBO_PREFIX}{genre}-{place}", gw * pw)
        for genre, gw in genres.items()
        for place, pw in places.items()
    ]
    best = max((score for _k, score in found), default=0) or 1
    result = [
        (
            key,
            _combo_label(*key.removeprefix(COMBO_PREFIX).split("-", 1)),
            COMBO_TOP * score / best,
            False,
        )
        for key, score in found
    ]
    result.sort(key=lambda f: f[2], reverse=True)
    return result


def user_moods(user, ctx=None):
    """The moods that fit the user: [(key, label, score, False)], best first.

    How much more of what they liked (the taste model's weights: ratings,
    how far they got, how lately; what they dropped or rated low counts
    against) has the mood than their Silo as a whole; the best fit scores
    0.9, so a strong theme can still lead.
    Keys are MOOD_PREFIX + the tag. None when the catalog has no tags yet.
    """
    from integrations import tags

    if not tags.available():
        return []
    ctx = ctx or discover.context(user)
    store, table = discover.scores(ctx)
    if store is None:
        return []
    # What the user liked, by how much and how lately (the taste model's weights,
    # dropped and low-rated titles counting against): not merely what they saw
    liked = [(cid, w) for cid, w in (taste_model.taste(user).signals or ()) if w]
    liked_all = sum(w for _c, w in liked if w > 0)
    if not liked_all:
        return []
    sig = (
        "(SELECT t.idx, l.w FROM (SELECT unnest(strs($ids)) AS content_id, unnest(nums($ws)) AS w) l "
        "JOIN c.titles t USING (content_id))"
    )
    params = {"ids": [c for c, _w in liked], "ws": [float(w) for _c, w in liked]}
    wanted = sorted(MOOD_PHRASES)
    # (tag, the liked weight with it less the disliked, how many liked titles have it, titles in the user's Silo with it)
    rows = store.rows(
        f"SELECT g.tag, sum(l.w), count(*) FILTER (WHERE l.w > 0) FROM c.title_tags g JOIN {sig} l USING (idx) "
        "WHERE g.keep AND g.tag IN (SELECT unnest(strs($moods))) GROUP BY g.tag",
        {**params, "moods": wanted},
    )
    # The tags crossed with a genre ("mørke krimier") count the same way
    crosses = [f"{tag}{TAG_GENRE_SEP}{genre}" for tag, genre in TAG_GENRES]
    rows += store.rows(
        f"SELECT g.tag || '{TAG_GENRE_SEP}' || k.key AS cross, sum(l.w), count(*) FILTER (WHERE l.w > 0) "
        f"FROM c.title_tags g JOIN c.title_genres k USING (idx) JOIN {sig} l USING (idx) "
        "WHERE g.keep AND g.tag || $sep || k.key IN (SELECT unnest(strs($crosses))) GROUP BY 1",
        {**params, "sep": TAG_GENRE_SEP, "crosses": crosses},
    )
    counts = dict(
        store.rows(
            f"SELECT g.tag, count(*) FROM c.title_tags g JOIN {table} s USING (idx) "
            "WHERE g.keep AND g.tag IN (SELECT unnest(strs($moods))) GROUP BY g.tag",
            {"moods": wanted},
        )
    )
    counts |= dict(
        store.rows(
            f"SELECT g.tag || '{TAG_GENRE_SEP}' || k.key, count(*) "
            f"FROM c.title_tags g JOIN c.title_genres k USING (idx) JOIN {table} s USING (idx) "
            "WHERE g.keep AND g.tag || $sep || k.key IN (SELECT unnest(strs($crosses))) GROUP BY 1",
            {"sep": TAG_GENRE_SEP, "crosses": crosses},
        )
    )
    all_titles = store.rows(f"SELECT count(*) FROM {table} s")[0][0] or 0
    if not all_titles:
        return []
    lifts = {}
    for tag, net, liked_n in rows:
        count = counts.get(tag) or 0
        if not count or liked_n < MOOD_MIN_SEEN or (net or 0) <= 0:
            continue
        lift = (net / liked_all) / (count / all_titles)
        if lift > 1:
            lifts[tag] = lift * math.sqrt(min(1.0, liked_n / MOOD_SURE))
    best = max(lifts.values(), default=0)
    if best <= 0:
        return []
    found = [
        (f"{MOOD_PREFIX}{tag}", mood_phrase(tag), 0.9 * lift / best, False)
        for tag, lift in lifts.items()
    ]
    found.sort(key=lambda f: f[2], reverse=True)
    return found


def mood_phrase(tag):
    """What a mood row is about: a tag ("hygge") or a tag crossed with a genre ("mørke krimier")."""
    tag, _sep, genre = tag.partition(TAG_GENRE_SEP)
    return TAG_GENRES[(tag, genre)] if genre else MOOD_PHRASES[tag]


def _filters_for(key):
    """Opdag's filters for a theme or a mood (MOOD_PREFIX)."""
    if key.startswith(MOOD_PREFIX):
        tag, _sep, genre = key.removeprefix(MOOD_PREFIX).partition(TAG_GENRE_SEP)
        return discover.Filters(preset=f"tag-{tag}", genre=genre)
    if key.startswith(COMBO_PREFIX):
        genre, place = key.removeprefix(COMBO_PREFIX).split("-", 1)
        kind = (
            "movie"
            if genre in COMBO_FILMS and discover.MEDIA_SCOPE.get() is None
            else ""
        )
        if place.isdigit():
            return discover.Filters(type=kind, genre=genre, decade=int(place))
        return discover.Filters(type=kind, genre=genre, country=place)
    return discover.Filters(theme=key)


THEME_ORDER_KEY = "opdag-theme-order:{user_id}:{slot}"
THEME_STATS_KEY = "silo-theme-stats:{user_id}"
THEME_STATS_DAYS = 14  # half-life of the counts
THEME_STATS_ENOUGH = (
    5  # first-screen titles shown before a theme's own rate is drawn from
)
THEME_PRIOR = 20  # how many titles' worth the user's average rate counts as
THEME_FACTOR = (0.4, 2.5)  # the most a theme's draw moves its weight


def theme_stats(user_id):
    """{"slots": {row: theme key}, "themes": {theme key: [shown, started, when]}}: how each
    theme did in the user's Silo rows, by theme not by row (fading, see count_theme)."""
    from django.core.cache import cache

    return cache.get(THEME_STATS_KEY.format(user_id=user_id)) or {
        "slots": {},
        "themes": {},
    }


def _faded(entry, now):
    shown, started, when = entry
    fade = 0.5 ** (max(0.0, now - when) / (THEME_STATS_DAYS * 86400))
    return [shown * fade, started * fade, now]


def count_theme(user_id, row, theme, shown, started):
    """Count a Silo theme row's sync: titles started go to the theme the row had
    before (they were shown by it), titles newly shown to the theme it has now."""
    from django.core.cache import cache

    stats = theme_stats(user_id)
    now = timezone.now().timestamp()
    before = stats["slots"].get(row)
    themes = stats["themes"]
    if started and before:
        entry = _faded(themes.get(before, [0.0, 0.0, now]), now)
        entry[1] += started
        themes[before] = entry
    if shown:
        entry = _faded(themes.get(theme, [0.0, 0.0, now]), now)
        entry[0] += shown
        themes[theme] = entry
    stats["slots"][row] = theme
    cache.set(THEME_STATS_KEY.format(user_id=user_id), stats, None)


def _theme_draws(user_id, keys, rng):
    """{theme key: factor} for themes shown enough: a Thompson draw of the theme's
    start rate over the user's average, so a theme that gets watched comes back
    more and one that never does fades, while one shown little keeps a chance."""
    stats = theme_stats(user_id)["themes"]
    if not stats:
        return {}
    shown_all = sum(entry[0] for entry in stats.values())
    started_all = sum(entry[1] for entry in stats.values())
    if shown_all < THEME_STATS_ENOUGH or not started_all:
        return {}
    average = started_all / shown_all
    low, high = THEME_FACTOR
    draws = {}
    for key in keys:
        entry = stats.get(key)
        if not entry or entry[0] < THEME_STATS_ENOUGH:
            continue
        shown, started = entry[0], min(entry[1], entry[0])
        rate = rng.betavariate(
            average * THEME_PRIOR + started,
            (1 - average) * THEME_PRIOR + shown - started,
        )
        draws[key] = max(low, min(high, rate / average))
    return draws


def _previous_slot():
    then = timezone.localtime() - datetime.timedelta(hours=ROTATE_HOURS)
    return f"{then.date()}-{then.hour // ROTATE_HOURS}"


COMBO_SHARE = 2  # of a window's theme rows, at least this many are genre rows ("koreanske thrillere")
COMBO_MAX = 3  # ... and at most this many, no two of the same decade, country or genre


def _with_combos(ordered, rows):
    """The order with the best genre rows moved up, so each window has COMBO_SHARE of them."""
    shown = [t for t in ordered[:rows] if t[0].startswith(COMBO_PREFIX)]
    later = [t for t in ordered[rows:] if t[0].startswith(COMBO_PREFIX)]
    wanted = later[: max(0, COMBO_SHARE - len(shown))]
    if not wanted:
        return ordered
    rest = [t for t in ordered if t not in wanted]
    for n, combo in enumerate(wanted):
        rest.insert(min(len(rest), 1 + n * 3), combo)  # second and fifth row
    return rest


def _theme_order(user, themes, rows=THEME_ROWS):
    """The themes and moods in this window's order: a draw from the best
    fitting, the better the likelier, those shown in the last window less
    likely. Kept for the window, so Opdag and Silo show the same rows.
    """
    from django.core.cache import cache

    by_key = {t[0]: t for t in themes}
    key = THEME_ORDER_KEY.format(user_id=user.id, slot=rotation_slot())
    kept = cache.get(key)
    if kept is not None:
        ordered = [by_key[k] for k in kept if k in by_key]
        return ordered + [t for t in themes if t[0] not in set(kept)]
    last = set(
        (
            cache.get(THEME_ORDER_KEY.format(user_id=user.id, slot=_previous_slot()))
            or []
        )[:rows]
    )
    pool = list(themes[:THEME_POOL])
    rng = _turn(user, "themes")
    draws = _theme_draws(user.id, [t[0] for t in pool], rng)
    weights = [
        max(0.05, t[2]) ** 1.5
        * (THEME_AGAIN if t[0] in last else 1)
        * draws.get(t[0], 1)
        for t in pool
    ]
    ordered = []
    while pool:
        position = rng.choices(range(len(pool)), weights=weights, k=1)[0]
        ordered.append(pool.pop(position))
        weights.pop(position)
    ordered += themes[THEME_POOL:]
    ordered = _with_combos(ordered, rows)
    cache.set(key, [t[0] for t in ordered], 2 * ROTATE_HOURS * 3600)
    return ordered


def themes_and_moods(user, ctx=None):
    """user_themes, user_moods and user_combos together, best fit first."""
    ctx = ctx or discover.context(user)
    try:
        moods = user_moods(user, ctx)
    except Exception:
        logger.warning("Could not work out moods for %s", user.id, exc_info=True)
        moods = []
    themes = {t[0]: t for t in user_themes(user, ctx)}
    merged = []
    for key, label, score, recent in moods:
        twin = themes.pop(TAG_THEME_TWINS.get(key.removeprefix(MOOD_PREFIX), ""), None)
        # The tag says it better than keywords: one row, as well placed as the better of the two
        merged.append(
            (key, label, max(score, twin[2]), recent or twin[3])
            if twin
            else (key, label, score, recent)
        )
    return sorted(
        [*themes.values(), *merged, *user_combos(user, ctx)],
        key=lambda t: t[2],
        reverse=True,
    )


# How a theme row is cut. Each window draws one per row (the same in Opdag and
# Silo), and the row's heading says which, so "Højt bedømt: humor" is just that.
# The titles are always the user's best matches within the cut; "order" then
# sorts them for the heading (rating, newest), else best match first.
# where: SQL over t; query: Opdag's "Se alle" filters that show the same cut.
SLANT_SHORT = (
    "coalesce(t.runtime, 0) > 0 AND ((t.media_type = 'movie' AND t.runtime <= 100) "
    "OR (t.media_type = 'tv' AND t.runtime <= 30))"
)
SLANTS = {
    "match": {"weight": 5.0},
    "rating": {
        "weight": 1.2,
        "heading": gettext_lazy("Højt bedømt: %(theme)s"),
        "where": "t.vote_count >= 300 AND t.rating >= 7.2",
        "order": lambda t: -(t.rating or 0),
        "query": {"sort": "rating"},
    },
    "new": {
        "weight": 1.0,
        "heading": gettext_lazy("Nyt i Silo: %(theme)s"),
        "where": "t.added_at >= current_date - INTERVAL 120 DAY",
        "order": lambda t: (
            -(t.added_at.timestamp() if hasattr(t.added_at, "timestamp") else 0)
        ),
        "query": {"sort": "new"},
    },
    "year": {
        "weight": 0.8,
        "heading": gettext_lazy("Fra de seneste år: %(theme)s"),
        "where": "coalesce(t.year, 0) >= year(current_date) - 3",
        "order": lambda t: -(t.year or 0),
        "query": {"sort": "year"},
    },
    "tv": {
        "weight": 0.8,
        "heading": gettext_lazy("Kun serier: %(theme)s"),
        "where": "t.media_type = 'tv'",
        "query": {"type": "tv"},
    },
    "movie": {
        "weight": 0.8,
        "heading": gettext_lazy("Kun film: %(theme)s"),
        "where": "t.media_type = 'movie'",
        "query": {"type": "movie"},
    },
    "short": {
        "weight": 0.6,
        "heading": gettext_lazy("Kort og godt: %(theme)s"),
        "where": SLANT_SHORT,
        "query": {"length": "short"},
    },
}
SLANT_FIRST = 1  # the first row of a window is always the plain best match
# (No "older gems" or "overlooked gems" cut: "Klassikere du mangler" and
# "Skjulte perler" are rows of their own on the same screen.)
# A month's own row ("Jul i Silo", "Uhyggelig oktober") leaves out the themes it is about
SEASON_THEMES = {12: ("jul",), 10: ("mood-uhygge",)}
SEASON_GENRES = {10: ("horror",)}


def theme_heading(label, recent, slant="match"):
    """The row's heading: what it is cut by, and the theme."""
    if slant != "match":
        return str(SLANTS[slant]["heading"]) % {"theme": label}
    if recent:
        return _("Du har set %(theme)s på det seneste") % {"theme": label}
    return _("Fordi du kan lide %(theme)s") % {"theme": label}


def _slants(user, key, recent, position, used):
    """The cuts to try for a row, the drawn one first and best match last."""
    if recent or position < SLANT_FIRST:
        return ["match"]
    # On a library page every row is films (or series) already
    scoped = discover.MEDIA_SCOPE.get() is not None
    choices = [
        k
        for k in SLANTS
        if (k == "match" or k not in used)
        and SLANTS[k]["weight"] > 0
        and not (scoped and k in ("tv", "movie"))
    ]
    if not choices:
        return ["match"]
    drawn = _turn(user, f"slant-{key}").choices(
        choices, weights=[SLANTS[k]["weight"] for k in choices], k=1
    )[0]
    return [drawn] if drawn == "match" else [drawn, "match"]


def _slant_titles(user, ctx, where, params, slant, size):
    cut = SLANTS[slant]
    if "where" in cut:
        where = f"({where}) AND {cut['where']}"
    found = impressions.reorder(
        user, discover.scored_titles(user, ctx, where, params, limit=size * 2)
    )[:size]
    if "order" in cut:
        found.sort(key=lambda f: cut["order"](f[0]))
    return found


# A theme row's titles carry its TMDB keywords, but one keyword is thin evidence: "true
# crime" sits on crime dramas, "satire" on plain comedies. Where a checked tag says the same
# (integrations.tags), most of the row must have it too, or the row is narrowed to the
# titles that do, or dropped.
THEME_TAGS = {
    "true_crime": ("sandhistorie", "krimi"),
    "sande": ("sandhistorie",),
    "satire": ("satirisk",),
    "superhelte": ("superhelte",),
    "opvaekst": ("opvaekst",),
    "venskab": ("venskab",),
    "tidsrejser": ("tidsrejser",),
    "rummet": ("rummet",),
    "rumvaesner": ("rumvaesner",),
    "kup": ("kup",),
    "spioner": ("spioner",),
    "haevn": ("haevn",),
    "politik": ("politik",),
    "overlevelse": ("overlevelse",),
    "katastrofer": ("katastrofe",),
    "magi": ("magi",),
    "monstre": ("monstre",),
    "musik": ("musik",),
    "sport": ("sport",),
    "mad": ("mad",),
    "familieliv": ("familieliv",),
    "kunst": ("kunst",),
    "psykologisk": ("psykologisk",),
    "bander": ("bander",),
    "krig": ("krig",),
    "laeger": ("hospital",),
    "advokater": ("jura",),
    "retssal": ("jura",),
    "overnaturligt": ("overnaturligt",),
}
THEME_TAG_SHARE = 0.6  # of a theme row's titles must carry the theme's tags


def _theme_tag_sql(key):
    """SQL for the checked tags a theme's titles should have, or None."""
    from integrations import tags

    keys = [k for k in THEME_TAGS.get(key, ()) if k in tags.TAGS]
    if not keys or not tags.available():
        return None
    return " AND ".join(f"({tags.where(k)})" for k in keys)


def _theme_held(user, ctx, key, where, params, slant, size, found):
    """found when most of it carries the theme's tags; else the titles that do, from a
    narrower search; [] when too few do."""
    sql = _theme_tag_sql(key)
    if sql is None or len(found) < THEME_MIN:
        return found
    if _theme_share([t for t, _m in found], (sql, {})) >= THEME_TAG_SHARE:
        return found
    return _slant_titles(user, ctx, f"({where}) AND {sql}", params, slant, size)


def claimed_tags(names):
    """The tags row names claim ("Superheltefilm med humor" -> superhelte), NAME_THEMES."""
    return {
        key
        for name in names
        for words, key in NAME_THEMES
        if words.search(str(name or ""))
    }


def _avoided(key, avoid):
    """Whether a theme or mood says what a row above it on the page already says: avoid holds
    theme keys and tags other rows are about (a taste row's tags and the tags its name claims)."""
    if not avoid:
        return False
    if key in avoid:
        return True
    if key.startswith(MOOD_PREFIX):
        return key.removeprefix(MOOD_PREFIX).partition(TAG_GENRE_SEP)[0] in avoid
    wanted = THEME_TAGS.get(key)
    return bool(wanted) and set(wanted) <= avoid


def theme_rows(user, rows=THEME_ROWS, size=ROW_SIZE, skip=(), avoid=frozenset()):
    """ "Fordi du kan lide …" rows from the themes and moods that fit the user now.

    Each row is cut a way of its own this window (SLANTS): best match, high
    rated, new in Silo, only series ...; "heading" says which. Themes avoid
    names (_avoided) leave the page to the rows that already say them.
    """
    ctx = discover.context(user)
    shown = set(_top_ids(user, ctx)) | set(skip)
    result = []
    used = set()
    combos = []  # (genre, place) of the genre rows taken: few, and each decade or country once
    for key, label, _score, recent in _theme_order(
        user, themes_and_moods(user, ctx), rows
    )[: rows * 3 + len(avoid)]:
        month = timezone.localdate().month
        if key in SEASON_THEMES.get(month, ()) or _avoided(key, avoid):
            continue
        if key.startswith(COMBO_PREFIX):
            genre, place = key.removeprefix(COMBO_PREFIX).split("-", 1)
            if genre in SEASON_GENRES.get(month, ()):
                continue
            if len(combos) >= COMBO_MAX or any(
                place == p or genre == g for g, p in combos
            ):
                continue
        filters = _filters_for(key)
        where, params = _skip_sql(*discover._where(filters), shown)
        for slant in _slants(user, key, recent, len(result), used):
            found = _slant_titles(user, ctx, where, params, slant, size)
            if len(found) >= THEME_MIN:
                break
        found = _theme_held(user, ctx, key, where, params, slant, size, found)
        if len(found) >= THEME_MIN:
            if key.startswith(COMBO_PREFIX):
                combos.append(tuple(key.removeprefix(COMBO_PREFIX).split("-", 1)))
            used.add(slant)
            shown |= {t.content_id for t, _m in found}
            result.append(
                {
                    "key": key,
                    "label": label,
                    "recent": recent,
                    "slant": slant,
                    "heading": theme_heading(label, recent, slant),
                    "cards": _cards(found, ctx),
                    "query": filters.query(**SLANTS[slant].get("query", {})),
                }
            )
        if len(result) == rows:
            break
    return result


TASTE_ROWS = 3  # rows from the user's taste groups (taste_model.interests)
TASTE_POOL = 2  # a taste row draws its titles from this many times its size ...
TASTE_FIXED = 4  # ... keeping its best few in place, so it turns every hour without losing its point
TASTE_LOOSER = 0.8  # a group too narrow for a row tries again this much less close
# Themes an AI name can claim ("Romantiske komedier med julestemning"): the words, and the
# tag the row's titles must then carry. A group with a few Christmas films among many
# romances got a Christmas name over a row of plain romances; now the row is narrowed to
# the theme or the name dropped.
NAME_THEMES = (
    (re.compile(r"\bjul|christmas|xmas|\bnisse", re.IGNORECASE), "jul"),
    (re.compile(r"\bkrig|\bwar\b|wartime", re.IGNORECASE), "krig"),
    (re.compile(r"superhelt|superhero", re.IGNORECASE), "superhelte"),
    (re.compile(r"\bsport|fodbold|football|boksning|boxing", re.IGNORECASE), "sport"),
    (re.compile(r"\brummet|\brumfart|\bspace\b", re.IGNORECASE), "rummet"),
    (re.compile(r"\bhævn|\brevenge|\bvigilante", re.IGNORECASE), "haevn"),
    (re.compile(r"\bkup\b|røveri|\bheist", re.IGNORECASE), "kup"),
    (re.compile(r"\bspion|\bspy\b|\bspies\b|espionage", re.IGNORECASE), "spioner"),
    (re.compile(r"tidsrejs|time travel", re.IGNORECASE), "tidsrejser"),
    (re.compile(r"rumvæsen|\baliens?\b", re.IGNORECASE), "rumvaesner"),
    (re.compile(r"satir|satire", re.IGNORECASE), "satirisk"),
    (
        re.compile(
            r"sande? historie|true stor|true crime|virkelige begivenheder|real events",
            re.IGNORECASE,
        ),
        "sandhistorie",
    ),
    (re.compile(r"opvækst|coming.of.age", re.IGNORECASE), "opvaekst"),
    (re.compile(r"overnaturlig|supernatural", re.IGNORECASE), "overnaturligt"),
    (re.compile(r"\bmonstr|\bmonster", re.IGNORECASE), "monstre"),
    (
        re.compile(r"\bmagi|\bmagic|troldmænd|hekse|\bwitch|wizard", re.IGNORECASE),
        "magi",
    ),
    (re.compile(r"\bkatastrof|disaster", re.IGNORECASE), "katastrofe"),
    (re.compile(r"overlevelse|\bsurviv", re.IGNORECASE), "overlevelse"),
)
NAME_THEME_SHARE = (
    0.5  # a name's theme holds when at least this share of the row has it
)
# Genres an AI name can claim ("Mørke nordiske krimier"): the words, and discover.GENRES' key.
# The row's first screen must then be mostly that genre, or the name says more than it holds.
NAME_GENRES = (
    (re.compile(r"\bkrimi|\bcrime\b|detektiv", re.IGNORECASE), "crime"),
    (re.compile(r"komedi|comedy|comedies|sitcom", re.IGNORECASE), "comedy"),
    (re.compile(r"dokumentar|documentar", re.IGNORECASE), "documentary"),
    (re.compile(r"\bgys|\bhorror", re.IGNORECASE), "horror"),
    (re.compile(r"romanti|romance|kærlighed", re.IGNORECASE), "romance"),
    (re.compile(r"sci-?fi|science fiction|science-fiction", re.IGNORECASE), "scifi"),
    (re.compile(r"\bfantasy", re.IGNORECASE), "fantasy"),
    (re.compile(r"\bwestern", re.IGNORECASE), "western"),
    (re.compile(r"animer|animation|animated|tegnefilm", re.IGNORECASE), "animation"),
    (re.compile(r"thriller", re.IGNORECASE), "thriller"),
)
NAME_GENRE_FIRST = 10  # the titles a name's genre is checked on: the row's first screen


def name_genres_hold(name, titles):
    """Whether every genre name claims is the genre of most of the first titles."""
    first = [t for t in titles if t is not None][:NAME_GENRE_FIRST]
    if not first:
        return True
    keys = [set(discover.genre_keys(t)) for t in first]
    for words, key in NAME_GENRES:
        if (
            key in discover.GENRES
            and words.search(name or "")
            and sum(key in k for k in keys) / len(first) < NAME_THEME_SHARE
        ):
            return False
    return True


def _name_theme(name):
    """(SQL over t, params) every title must meet for what name claims, or None."""
    from integrations import tags

    parts, params = [], {}
    for words, key in NAME_THEMES:
        if not words.search(name or ""):
            continue
        if (
            key in discover.THEME_WHERE
        ):  # Christmas: keywords and titles as well as the tag
            sql, more = discover.THEME_WHERE[key]()
            params |= more
        elif tags.available():
            sql = tags.where(key)
        else:
            continue
        parts.append(f"({sql})")
    return (" AND ".join(parts), params) if parts else None


def _theme_share(found, theme):
    """The share of found (titles) that meets theme (SQL, params); 1.0 without a catalog."""
    from integrations import catalog_store

    store = catalog_store.get()
    if store is None or not found:
        return 1.0
    sql, params = theme
    ids = [t.content_id for t in found]
    have = store.rows(
        f"SELECT count(*) FROM c.titles t WHERE t.content_id IN (SELECT unnest(strs($ids))) AND {sql}",
        {**params, "ids": ids},
    )[0][0]
    return (have or 0) / len(ids)


# A group's tags: what most of its liked titles have that few titles in general do
# (from the plot, TMDB keywords, MovieLens and Trakt: integrations.tags). Its row favours
# titles that have them too, on top of being close in plot.
GROUP_TAG_SHARE = 0.4  # of the group's liked titles at least
GROUP_TAG_LIFT = 3.0  # times as common as in the catalog at least
GROUP_TAGS = 3
GROUP_TAG_BONUS = 6.0  # match points for a title with all of the group's tags


def group_tags(members):
    """{tag: share of members with it} for the tags that set a group of liked titles apart."""
    from integrations import catalog_store

    store = catalog_store.get()
    if (
        store is None
        or not members
        or not catalog_store.has_table_in(store, "title_tags")
    ):
        return {}

    def rates():
        total = store.rows("SELECT count(*) FROM c.titles")[0][0] or 1
        return {
            tag: n / total
            for tag, n in store.rows(
                "SELECT tag, count(*) FROM c.title_tags WHERE keep GROUP BY tag"
            )
        }

    base = store.memo("tag-rates", rates)
    rows = store.rows(
        "WITH m AS (SELECT idx FROM c.titles WHERE content_id IN (SELECT unnest(strs($ids)))) "
        "SELECT (SELECT count(*) FROM m), g.tag, count(*) FROM c.title_tags g JOIN m USING (idx) "
        "WHERE g.keep GROUP BY g.tag",
        {"ids": list(members)},
    )
    if not rows:
        return {}
    known = rows[0][0] or 1
    found = {
        tag: n / known
        for _k, tag, n in rows
        if n / known >= GROUP_TAG_SHARE
        and n / known >= GROUP_TAG_LIFT * base.get(tag, 1.0)
    }
    best = sorted(found.items(), key=lambda e: (-e[1], e[0]))[:GROUP_TAGS]
    return dict(best)


def _group_titles(user, ctx, group, shown, size, near, theme=None, tags=None):
    """Unseen titles about what the group is about, best match first (theme: and meeting it;
    tags: {tag: weight} the group's tags, which lift the titles that have them)."""
    sql, params = theme or ("true", {})
    where, params = _skip_sql(
        f"NOT s.seen AND t.suggestable AND pl.near >= $near AND {sql}",
        {**params, "cv": json.dumps(group["centre"]), "near": near},
        shown,
    )
    # Only the plots of titles in the user's Silo are compared (not the whole catalog)
    join = (
        "JOIN (SELECT p.idx, array_inner_product(p.v, cen.cv) AS near FROM c.title_plot p, cen "
        "WHERE p.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id)) pl USING (idx)"
    )
    order = "s.exact DESC"
    if tags:
        total = sum(tags.values())
        join += (
            " LEFT JOIN (SELECT g.idx, sum(w.w) AS gt FROM c.title_tags g "
            "JOIN (SELECT unnest(strs($gtags)) AS tag, unnest(nums($gw)) AS w) w USING (tag) "
            "WHERE g.keep GROUP BY g.idx) gt USING (idx)"
        )
        params |= {
            "gtags": list(tags),
            "gw": [w / total for w in tags.values()],
            "gbonus": GROUP_TAG_BONUS,
        }
        order = "s.exact + $gbonus * coalesce(gt.gt, 0) DESC"
    return impressions.reorder(
        user,
        discover.scored_titles(
            user,
            ctx,
            where,
            params,
            order=order,
            limit=size,
            with_sql="WITH cen AS (SELECT from_json($cv, '[\"DOUBLE\"]')::FLOAT[128] AS cv)",
            join=join,
        ),
    )


def _taste_turn(user, groups):
    """[(number, group)] in this window's order: the biggest first, the others drawn
    (bigger ones likelier), so the rows after it turn between the user's tastes."""
    numbered = list(enumerate(groups, 1))
    if len(numbered) <= 2:
        return numbered
    head, rest = numbered[0], numbered[1:]
    rng = _turn(user, "taste")
    ordered = []
    while rest:
        n = rng.choices(
            range(len(rest)), weights=[max(g["weight"], 1e-6) for _n, g in rest], k=1
        )[0]
        ordered.append(rest.pop(n))
    return [head, *ordered]


def _turn_titles(user, key, found, size):
    """size of found (best first): the best few kept, the rest a draw for this window, in match order."""
    if len(found) <= size:
        return found
    fixed, rest = found[:TASTE_FIXED], found[TASTE_FIXED:]
    order = {id(f): n for n, f in enumerate(rest)}
    picked = _turn(user, key).sample(rest, size - len(fixed))
    return fixed + sorted(picked, key=lambda f: order[id(f)])


def heading_members(group, count=12):
    """The group's titles to name its row after: the most liked of those near its middle.

    The row is filled from the group's middle, so a favourite out at its edge (two
    Christmas films in a group of romantic comedies) would promise a row it is not.
    """
    typical = group.get("typical") or group["members"]
    middle = set(typical[: max(3, len(typical) // 2)])
    return [cid for cid in group["members"] if cid in middle][:count]


def taste_heading(names):
    """A taste group row's heading from the titles it grew out of (when no AI name is ready)."""
    if len(names) >= 2:
        return _("Mere som %(first)s og %(second)s") % {
            "first": names[0],
            "second": names[1],
        }
    return _("Mere som %(title)s") % {"title": names[0]}


def taste_rows(user, rows=TASTE_ROWS, size=ROW_SIZE, skip=()):
    """Rows from the user's taste groups: each the titles about what one group of
    liked titles is about, best match first (Netflix splits a taste the same way).

    [{"key", "heading", "members", "cards", ...}] like theme_rows, biggest group first.
    """
    started = time.monotonic()
    ctx = discover.context(user)
    shown = set(_top_ids(user, ctx)) | set(skip)
    scope = discover.MEDIA_SCOPE.get()
    result = []
    groups = taste_model.interests(user)
    from integrations import tags as tags_module

    for number, group in _taste_turn(user, groups):
        tags = group_tags(group["members"])
        pool = size * TASTE_POOL
        found = _group_titles(user, ctx, group, shown, pool, group["near"], tags=tags)
        if len(found) < THEME_MIN:
            found = _group_titles(
                user, ctx, group, shown, pool, group["near"] * TASTE_LOOSER, tags=tags
            )
        if len(found) < THEME_MIN:
            continue
        found = _turn_titles(user, f"taste-{number}", found, size)
        typical = group.get("typical") or group["members"]
        named_from = heading_members(group)
        members = silo_catalog.get_many(named_from + typical[: ai_text.NAME_TITLES])
        names = [
            members[cid].title
            for cid in named_from
            if cid in members and (scope is None or members[cid].media_type == scope)
        ][:3] or [members[cid].title for cid in named_from[:3] if cid in members]
        if not names:
            continue
        # The AI's name for the group when written ("Mørke nordiske krimier"), else the titles it grew from
        named = ai_text.taste_name(
            [members.get(cid) for cid in typical[: ai_text.NAME_TITLES]],
            row=[t for t, _m in found[: ai_text.NAME_ROW]],
            traits=[
                str(tags_module.TAGS[tag]["label"]).lower()
                for tag in tags
                if tag in tags_module.TAGS
            ],
        )
        theme = _name_theme(named)
        if theme and _theme_share([t for t, _m in found], theme) < NAME_THEME_SHARE:
            # The name claims more than the row holds: the row narrowed to it, else the plain heading
            themed = _group_titles(
                user, ctx, group, shown, size, group["near"] * TASTE_LOOSER, theme, tags
            )
            if len(themed) < THEME_MIN:
                themed = _group_titles(
                    user,
                    ctx,
                    group,
                    shown,
                    size,
                    group["near"] * TASTE_LOOSER**2,
                    theme,
                    tags,
                )
            if len(themed) >= THEME_MIN:
                found = themed[:size]
            else:
                logger.info("Taste row name %r dropped: its row lacks the theme", named)
                named = None
        if named and not name_genres_hold(named, [t for t, _m in found]):
            logger.info(
                "Taste row name %r dropped: its first titles are not that genre", named
            )
            named = None
        shown |= {t.content_id for t, _m in found}
        result.append(
            {
                "key": f"taste-{number}",
                "label": named or names[0],
                "recent": False,
                "slant": "best",
                "heading": named or taste_heading(names),
                "members": named_from,
                "tags": sorted(set(tags) | claimed_tags([named])),
                "cards": _cards(found, ctx),
                "query": "",
            }
        )
        if len(result) == rows:
            break
    logger.info(
        "Taste rows for %s (%s): %d of %d groups in %.1f s",
        user.id,
        scope or "all",
        len(result),
        len(groups),
        time.monotonic() - started,
    )
    return result


def _because_seeds(user, ctx):
    """[(key, score or None)] to build "Fordi du så …" rows from, best candidates first.

    Mostly what they watched lately (not dropped, not rated low), the newest
    counting most and turning every few hours; favourites they rated highly
    fill in when they have watched little lately.
    """
    lately = timezone.now() - datetime.timedelta(days=BECAUSE_DAYS)
    recent = [
        (key, score)
        for when, key, status, score in recent_watches(user)
        if when >= lately
        and status != "Dropped"
        and (score is None or score >= BECAUSE_FROM)
    ][:BECAUSE_RECENT]
    rng = _turn(user, "because")
    # The newest few lead (in a turning order), then the rest of the recent ones
    newest, older = recent[:BECAUSE_ROWS], recent[BECAUSE_ROWS:]
    rng.shuffle(newest)
    rng.shuffle(older)
    ordered = [*newest, *older]
    favourites = [
        (key, score) for key, score in ctx.scores.items() if score >= RATED_FROM
    ]
    rng.shuffle(favourites)
    taken = {key for key, _s in ordered}
    return ordered + [f for f in favourites if f[0] not in taken]


def _alike_titles(user, ctx, seed, shown=(), limit=ROW_SIZE, media_type=None):
    """Titles in the user's Silo most like seed, unseen and not marked, best first."""
    media_type = media_type or discover.MEDIA_SCOPE.get()
    closeness = dict(taste_model.similar(seed.content_id, limit=max(60, limit * 3)))
    # What people actually watched next after it ranks with the closest alike titles
    top = max(closeness.values(), default=0.0) or 1.0
    for cid, lift in taste_model.watched_next(seed.content_id):
        if cid != seed.content_id:
            closeness[cid] = max(
                closeness.get(cid, 0.0), top * (NEXT_FLOOR + (1 - NEXT_FLOOR) * lift)
            )
    alike = sorted(closeness, key=lambda cid: -closeness[cid])
    visible = silo_catalog.visible_among(user, alike)
    titles = silo_catalog.get_many(
        [cid for cid in alike if cid in visible and cid not in shown]
    )
    never = set(discover.never_genres(user))
    found = [
        titles[cid]
        for cid in alike
        if cid in titles
        and (titles[cid].media_type, titles[cid].tmdb_id) not in ctx.seen
        and (titles[cid].media_type, titles[cid].tmdb_id) not in ctx.blocked
        and titles[cid].image
        and (media_type is None or titles[cid].media_type == media_type)
        and not set(discover.genre_keys(titles[cid])) & never
    ]
    if not discover.is_wrestling(seed):
        # Like a documentary, a wrestling show is "alike" on its words alone
        if not discover.watches_wrestling(ctx):
            found = [t for t in found if not discover.is_wrestling(t)]
        found = [t for t, _m in discover.few_wrestling([(t, None) for t in found])]
    closeness = _less_popular_lead(seed, found, closeness)
    found = _with_evidence(seed, found, closeness)
    return _closest_for_user(user, ctx, found, closeness)[:limit]


# A title far better known than the seed is "alike" to nearly everything (TMDB's
# links and what people watched next lean on hits): it counts that much less
# alike, as RP3beta divides by popularity (Christoffel et al. 2015; Dacrema et al. 2019)
ALIKE_POP_BETA = 0.25
ALIKE_POP_PAD = 500  # votes added to both, so small titles are not over-judged
# Evidence (Netflix: a row needs support): a title is in a "Fordi du så" row when it
# shares a genre with the seed, or is very close to it anyway
ALIKE_FLOOR = 0.35  # of the closest title's closeness, at least
ALIKE_STRONG = 0.7  # this close needs no shared genre
BECAUSE_MIN = 8  # titles a "Fordi du så" row needs after the evidence check


def _less_popular_lead(seed, found, closeness):
    """closeness with each title damped by how much better known than the seed it is."""
    seed_votes = (seed.vote_count or 0) + ALIKE_POP_PAD
    out = dict(closeness)
    for title in found:
        votes = (title.vote_count or 0) + ALIKE_POP_PAD
        if votes > seed_votes:
            out[title.content_id] = (
                closeness.get(title.content_id, 0.0)
                * (seed_votes / votes) ** ALIKE_POP_BETA
            )
    return out


def _with_evidence(seed, found, closeness):
    """The titles of found that are alike enough to the seed to be shown as like it."""
    top = max((closeness.get(t.content_id, 0.0) for t in found), default=0.0)
    if top <= 0:
        return found
    genres = set(discover.genre_keys(seed))
    kept = []
    for title in found:
        near = closeness.get(title.content_id, 0.0) / top
        if near < ALIKE_FLOOR:
            continue
        if (
            near >= ALIKE_STRONG
            or not genres
            or genres & set(discover.genre_keys(title))
        ):
            kept.append(title)
    return kept


NEXT_FLOOR = 0.6  # the weakest film people watched next counts as this share of the closest alike title
ALIKE_OWN_SHARE = 0.4  # of a "Fordi du så" title's place: how well it matches the user (the rest: how alike)


def _closest_for_user(user, ctx, found, closeness):
    """The alike titles, the closest and best for this user first, those shown often unopened further down.

    How alike a title is leads (the row is about the seed); the user's own
    match decides among those about as alike, so of two films like X the one
    more to their taste comes first.
    """
    try:
        match = discover.matches(ctx, [t.content_id for t in found])
    except Exception:
        logger.info("Matches for an alike row of %s", user.id, exc_info=True)
        match = {}
    top = max((closeness.get(t.content_id, 0.0) for t in found), default=0.0) or 1.0
    scored = [
        (
            t,
            100
            * (
                (1 - ALIKE_OWN_SHARE) * closeness.get(t.content_id, 0.0) / top
                + ALIKE_OWN_SHARE * (match.get(t.content_id, (50,))[0] or 50) / 100
            ),
        )
        for t in found
    ]
    scored.sort(key=lambda e: e[1], reverse=True)
    return [t for t, _m in impressions.reorder(user, scored)]


BECAUSE_POOL = 16
SEED_MIN_VOTES = 150


def rated_rows(user, rows=BECAUSE_ROWS, size=ROW_SIZE):
    """ "Fordi du så X" rows: titles like ones the user watched lately (or rated highly)."""
    ctx = discover.context(user)
    scope = discover.MEDIA_SCOPE.get()
    seeds = [
        seed
        for seed in _because_seeds(user, ctx)
        if scope is None or seed[0][0] == scope
    ][:BECAUSE_POOL]
    index = silo_catalog.lookup_many([key for key, _s in seeds])
    # A little-known seed (a small documentary) has few close titles: well-known ones lead
    seeds.sort(
        key=lambda s: (
            index.get(s[0]) is not None
            and (index[s[0]].vote_count or 0) < SEED_MIN_VOTES
        )
    )
    shown = set(_top_ids(user, ctx))
    finished = just_finished(user)
    result = []
    for key, score in seeds:
        seed = index.get(key)
        # The series just finished has a row of its own ("Efter X")
        if seed is None or (finished and seed.content_id == finished.content_id):
            continue
        picked = _alike_titles(user, ctx, seed, shown, limit=size)
        if len(picked) < max(THEME_MIN, BECAUSE_MIN):
            continue  # too little like it: another seed
        shown |= {t.content_id for t in picked}
        if score is not None and score >= RATED_FROM:
            score = int(score) if score == int(score) else score
        else:
            score = None
        result.append(
            {"seed": seed, "score": score, "cards": discover.cards(picked, ctx)}
        )
        if len(result) == rows:
            break
    return result


# Efter X: the weeks after finishing a series ----------------------------------------

AFTER_DAYS = 18  # a finished series gets its row for this long
AFTER_SERIES_SHARE = 0.6  # of the row: series first, a few films after


def just_finished(user, now=None):
    """The Silo title of the series the user finished lately (the newest), or None.

    Finished: marked completed, or watched to the end, its last episode
    within AFTER_DAYS; not one they rated low or gave up on.
    """
    from app.models import Status

    now = now or timezone.now()
    since = now - datetime.timedelta(days=AFTER_DAYS)
    for when, key, status, score in recent_watches(user):
        if when < since:
            break
        if (
            key[0] != "tv"
            or status != Status.COMPLETED.value
            or (score is not None and score < BECAUSE_FROM)
        ):
            continue
        found = silo_catalog.lookup_many([key]).get(key)
        if found is not None:
            return found
    return None


def after_row(user, size=ROW_SIZE):
    """{"seed": Title, "cards"} for "Efter X", or None when nothing was finished lately."""
    seed = just_finished(user)
    if seed is None:
        return None
    ctx = discover.context(user)
    series = _alike_titles(user, ctx, seed, limit=size, media_type="tv")
    films = _alike_titles(user, ctx, seed, limit=size, media_type="movie")
    lead = round(size * AFTER_SERIES_SHARE)
    picked = series[:lead] + films[: size - min(lead, len(series))]
    picked += [t for t in series[lead:] if len(picked) < size]
    if len(picked) < THEME_MIN:
        return None
    return {"seed": seed, "cards": discover.cards(picked[:size], ctx)}


# Til jer to -----------------------------------------------------------------------


def friends_for_two(user):
    """Friends who share what they watch: [(id, name)]."""
    from friends import services as friends

    return [
        (friend.id, friends.display_name(friend))
        for friend in friends.friends_of(user)
        if friend.share_with_friends
    ]


def for_two(user, friend, limit=ROW_SIZE):
    """Titles in the user's Silo neither has seen, that suit both, best first.

    Each card's badge says how well it suits the friend.
    """
    from friends import services as friends

    if not friend.share_with_friends or not friends.are_friends(user, friend):
        return []
    ctx = discover.context(user)
    theirs = discover.context(friend)
    _store, their_table = discover.scores(theirs)
    if their_table is None:
        return []
    found = discover.scored_titles(
        user,
        ctx,
        f"NOT s.seen AND NOT f.seen AND t.image <> '' AND s.match >= {TWO_MIN} AND f.match >= {TWO_MIN} "
        "AND t.mkey NOT IN (SELECT unnest(strs($their_blocked)))",
        {"their_blocked": discover._mkeys(theirs.blocked)},
        order="least(s.match, f.match) * 2 + s.match + f.match DESC",
        limit=limit,
        join=f"JOIN {their_table} f USING (idx)",
    )
    if not found:
        return []
    theirs_match = discover.matches(theirs, [t.content_id for t, _m in found])
    name = friends.display_name(friend)
    result = _cards(found, ctx)
    for card in result:
        their = theirs_match.get(card.title.content_id)
        if their:
            card.extra = f"{name} {their[0]}%"
    return result


# Why ------------------------------------------------------------------------------

WHY_SQL = """
WITH taste AS (SELECT unnest(strs($tk)) AS term, unnest(nums($tw)) AS w)
SELECT tm.term, v.value * taste.w AS pull
FROM c.titles t JOIN c.vec v USING (idx) JOIN c.terms tm USING (term_id) JOIN taste ON taste.term = tm.term
WHERE t.content_id = $id AND v.m
ORDER BY pull DESC
LIMIT 20
"""
LANGUAGE_NAMES = {
    "da": gettext_lazy("dansk"),
    "en": gettext_lazy("engelsk"),
    "sv": gettext_lazy("svensk"),
    "no": gettext_lazy("norsk"),
    "nb": gettext_lazy("norsk"),
    "fi": gettext_lazy("finsk"),
    "is": gettext_lazy("islandsk"),
    "fr": gettext_lazy("fransk"),
    "de": gettext_lazy("tysk"),
    "es": gettext_lazy("spansk"),
    "it": gettext_lazy("italiensk"),
    "ja": gettext_lazy("japansk"),
    "ko": gettext_lazy("koreansk"),
    "zh": gettext_lazy("kinesisk"),
}


def _split_genres(genres):
    """A title's genres as taste terms name them ("Action & Adventure": action, adventure)."""
    from integrations import catalog_build

    return {
        part
        for name in genres
        for part in catalog_build.GENRE_PARTS.get(name, [name.lower()])
    }


def _term_label(term, title):
    """A taste term of the title in words, or "" for terms not worth saying."""
    kind, _sep, value = term.partition(":")
    if kind == "g":
        key = discover.GENRE_OF_NAME.get(
            next((g for g in title.genres if g.lower() == value), ""), ""
        )
        key = key or (
            discover.GENRE_OF_TERM.get(value, "")
            if value in _split_genres(title.genres)
            else ""
        )
        return (
            _("genren %(genre)s") % {"genre": str(discover.GENRES[key][0]).lower()}
            if key
            else ""
        )
    if kind == "d":
        name = next((n for pid, n in title.directors if str(pid) == value), "")
        return _("%(name)s bag kameraet") % {"name": name} if name else ""
    if kind == "c":
        name = next((n for pid, n in title.cast if str(pid) == value), "")
        return _("%(name)s medvirker") % {"name": name} if name else ""
    if kind == "s":
        return (
            _("filmserien %(name)s") % {"name": title.collection_name}
            if title.collection_name
            else ""
        )
    if kind == "k":
        for label, words in discover.THEMES.values():
            if value in words:
                return _("temaet %(theme)s") % {"theme": label}
        return _("temaet “%(theme)s”") % {"theme": value}
    if kind == "x":
        phrase = MOOD_PHRASES.get(value)
        return _("%(tag)s, som du ofte ser") % {"tag": phrase} if phrase else ""
    if kind == "l" and value in LANGUAGE_NAMES:
        return _("%(language)s tale") % {"language": LANGUAGE_NAMES[value]}
    if kind == "y" and value.isdigit():
        return _("%(decade)s'erne") % {"decade": int(value) * 10}
    if kind == "n" and value in discover.COUNTRY_NAMES:
        return _("fra %(country)s") % {"country": discover.COUNTRY_NAMES[value]}
    return ""


def why(user, title, ctx=None, limit=5):
    """Why the title is suggested: {"match", "points": [text], "like", "friends", "rating"}."""
    from integrations import catalog_store

    ctx = ctx or discover.context(user)
    points = []
    store = catalog_store.get()
    if store is not None and ctx.taste:
        try:
            rows = store.rows(
                WHY_SQL,
                {
                    "tk": list(ctx.taste),
                    "tw": list(ctx.taste.values()),
                    "id": title.content_id,
                },
            )
        except Exception:
            logger.exception("Why for %s", title.content_id)
            rows = []
        for term, pull in rows:
            label = _term_label(term, title) if pull > 0 else ""
            if label and label not in points:
                points.append(label)
            if len(points) == limit:
                break
    avg, names = discover.friends_score(title, ctx)
    found = discover.matches(ctx, [title.content_id]).get(title.content_id)
    liked = [cid for cid, _w in ctx.seeds]
    also = sorted(
        taste_model.liked_also(liked, [title.content_id]),
        key=lambda e: (e[2], liked.index(e[0])),
    )
    also_title = silo_catalog.get(also[0][0]) if also else None
    return {
        "also": also_title,
        "match": found[0] if found else discover.match(title, ctx),
        "points": points,
        "like": taste_model.reason(ctx.seeds, title.content_id) if ctx.seeds else None,
        "friends": {"avg": round(avg, 1), "names": names} if avg else None,
        "rating": title.rating,
        "votes": title.vote_count,
        "picked": (title.media_type, title.tmdb_id) in _picked_keys(user),
    }


def _picked_keys(user):
    from app.models import TastePick

    return set(TastePick.objects.filter(user=user).values_list("media_type", "tmdb_id"))


# Quick taste test ---------------------------------------------------------------


def quick_test_title(user, skip=()):
    """A well known title in the user's Silo to say yes or no to, or None.

    Titles they track, picked or marked are left out; the order is a daily
    shuffle of the most watched titles, so most are ones they will know.
    """
    ctx = discover.context(user)
    picked = {f"{m}:{t}" for m, t in _picked_keys(user)}
    tracked = {f"{m}:{t}" for m, t in ctx.tracked}
    pool = discover.scored_titles(
        user,
        ctx,
        "t.image <> '' AND t.vote_count >= 1500 AND t.mkey NOT IN (SELECT unnest(strs($known))) "
        "AND t.content_id NOT IN (SELECT unnest(strs($skip)))",
        {"known": sorted(picked | tracked), "skip": [str(s) for s in skip]},
        order="t.vote_count DESC",
        limit=80,
    )
    if not pool:
        return None
    rng = _turn(user, f"test-{len(skip)}")
    title, _match = rng.choice(pool[:40])
    return title


# Opdag settings -----------------------------------------------------------------


def prefs(user):
    """The user's Opdag settings (a copy)."""
    return dict(user.discover_prefs or {})


def _save(user, values):
    user.discover_prefs = values
    user.save(update_fields=["discover_prefs"])
    discover.forget_context(user)


def welcome_once(user):
    """True the first time the user opens Opdag (and remembers it was shown)."""
    values = prefs(user)
    if values.get("welcomed"):
        return False
    values["welcomed"] = True
    _save(user, values)
    return True


def toggle_never(user, genre):
    """Show or never show a genre; return whether it is now never shown."""
    if genre not in discover.GENRES:
        return False
    values = prefs(user)
    never = [g for g in values.get("never", []) if g in discover.GENRES]
    if genre in never:
        never.remove(genre)
    else:
        never.append(genre)
    values["never"] = never
    _save(user, values)
    return genre in never


def smart_list_key(name):
    """Stable short key for a saved SmartList name (for SiloCollection.key)."""
    import hashlib

    return hashlib.sha256((name or "").strip().casefold().encode()).hexdigest()[:16]


def saved_filters(user):
    """[{"name", "query", "in_silo", "key"}] the user saved."""
    out = []
    for entry in prefs(user).get("saved", []):
        name = entry.get("name", "")
        out.append(
            {
                "name": name,
                "query": entry.get("query", ""),
                "in_silo": bool(entry.get("in_silo", False)),
                "key": smart_list_key(name),
            }
        )
    return out


def save_filters(user, name, query, *, in_silo=None):
    """Keep a filter set under a name (replacing one with that name)."""
    name = name.strip()[:40]
    if not name or not query:
        return
    values = prefs(user)
    existing = next((s for s in values.get("saved", []) if s.get("name") == name), None)
    sync_silo = (
        bool(existing.get("in_silo", False))
        if in_silo is None and existing
        else bool(in_silo)
    )
    saved = [s for s in values.get("saved", []) if s.get("name") != name]
    saved.insert(0, {"name": name, "query": query[:500], "in_silo": sync_silo})
    values["saved"] = saved[:SAVED_MAX]
    _save(user, values)
    if sync_silo:
        from integrations import silo_collections

        silo_collections.set_smart_list_in_silo(user, name, enabled=True)


def toggle_saved_silo(user, name):
    """Toggle whether a saved SmartList syncs as a live Silo collection row. Returns new bool or None."""
    name = (name or "").strip()
    values = prefs(user)
    saved = list(values.get("saved", []))
    new_state = None
    for entry in saved:
        if entry.get("name") == name:
            new_state = not bool(entry.get("in_silo", False))
            entry["in_silo"] = new_state
            break
    if new_state is None:
        return None
    values["saved"] = saved
    _save(user, values)
    from integrations import silo_collections

    silo_collections.set_smart_list_in_silo(user, name, enabled=new_state)
    return new_state


def delete_filters(user, name):
    """Forget a saved filter set (and schedule removal of its Silo row if synced)."""
    values = prefs(user)
    values["saved"] = [s for s in values.get("saved", []) if s.get("name") != name]
    _save(user, values)
    from integrations import silo_collections

    silo_collections.set_smart_list_in_silo(user, name, enabled=False)


def smart_list_items(user, query, limit=30):
    """Evaluate a saved SmartList query against the user's current Silo catalog, returning content IDs.

    Titles watched since are dropped automatically (unless the SmartList explicitly saved seen=1),
    and newly arriving matching titles appear on the next sync.
    """
    from urllib.parse import parse_qs

    raw = parse_qs(query or "", keep_blank_values=False)
    flat = {k: v[0] for k, v in raw.items() if v}
    flat.pop("page", None)
    filters = discover.Filters.from_query(flat)
    if filters.where == "missing":
        return []
    ctx = discover.context(user)
    plan = (
        discover.mood_plan(
            filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity
        )
        if (filters.mood or filters.seed_id)
        else None
    )
    where, params = discover._where(filters, plan=plan)
    if filters.sort == "random":
        params["seed"] = f"{user.id}-{timezone.localdate()}"
    use_plan_join = plan is not None and filters.sort == "match"
    join = plan["join"] if use_plan_join else ""
    if use_plan_join and plan.get("join_params"):
        params = {**params, **plan["join_params"]}
    found = discover.scored_titles(
        user,
        ctx,
        where,
        params,
        order=discover.order_of(filters, plan=plan),
        limit=limit,
        join=join,
    )
    return [title.content_id for title, _match in found]


def hidden_titles(user, limit=24):
    """The titles the user marked Not interested, newest first."""
    from app.models import NotInterested

    return list(NotInterested.objects.filter(user=user).order_by("-created_at")[:limit])
