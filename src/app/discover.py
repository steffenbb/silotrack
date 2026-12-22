"""Opdag: finding something to watch.

Everything here reads the local copy of Silo (integrations.silo_catalog,
a DuckDB file) and the user's own titles, so it answers in milliseconds:

- the user's taste: genres, decades, languages, countries and directors
  weighted by their own ratings (and taste picks);
- a match score for every title in their Silo, from its quality, how well
  it fits that taste and what friends gave it;
- filters that combine (type, genre, decade, length, language, friends);
- SiloTrack's top lists, friends' favourites and hidden gems;
- film collections the user is part way through.

Titles marked Not interested never show, and titles the user has seen only
show when asked for.
"""

import contextlib
import contextvars
import datetime
import logging
import math
import random
import threading
import uuid
from collections import Counter, OrderedDict, defaultdict
from dataclasses import MISSING, dataclass, field, fields
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Avg, Count
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from app import not_interested, stats_cache, taste_model
from app.models import TV, Movie, Status, TastePick
from integrations import catalog_store, silo_catalog
from integrations import tags as _tags

logger = logging.getLogger(__name__)

CONTEXT_SECONDS = 10 * 60
RECENT_DAYS = (
    120  # what they liked lately, for the mix rows are held to (taste_model.mix)
)
RESULTS_SECONDS = 5 * 60
TOP_SECONDS = 30 * 60
PAGE_SIZE = 30
FRIEND_GOOD = 8
TOP_MIN_VOTES = {"year": 2, "all": 3}
# Bayesian prior: titles with few votes lean towards an ordinary rating
PRIOR_VOTES = 300
PRIOR_RATING = 6.5
NEW_DAYS = 30
REASON_FROM = 55  # Cards this good say which liked title they are like
NORDIC = ("sv", "no", "nb", "nn", "fi", "is")

# Genre filters: one key for the film and series names Silo uses
GENRES = {
    "action": (_("Action"), {"Action", "Action & Adventure"}, 28, 10759),
    "adventure": (_("Eventyr"), {"Adventure", "Action & Adventure"}, 12, 10759),
    "animation": (_("Animation"), {"Animation"}, 16, 16),
    "comedy": (_("Komedie"), {"Comedy"}, 35, 35),
    "crime": (_("Krimi"), {"Crime"}, 80, 80),
    "documentary": (_("Dokumentar"), {"Documentary"}, 99, 99),
    "drama": (_("Drama"), {"Drama"}, 18, 18),
    "family": (_("Familie"), {"Family", "Kids"}, 10751, 10751),
    "fantasy": (_("Fantasy"), {"Fantasy", "Sci-Fi & Fantasy"}, 14, 10765),
    "history": (_("Historie"), {"History"}, 36, None),
    "horror": (_("Gys"), {"Horror"}, 27, None),
    "music": (_("Musik"), {"Music"}, 10402, None),
    "mystery": (_("Mysterie"), {"Mystery"}, 9648, 9648),
    "romance": (_("Romantik"), {"Romance"}, 10749, None),
    "scifi": (
        _("Science fiction"),
        {"Science Fiction", "Sci-Fi & Fantasy"},
        878,
        10765,
    ),
    "thriller": (_("Thriller"), {"Thriller"}, 53, None),
    "war": (_("Krig"), {"War", "War & Politics"}, 10752, 10768),
    "western": (_("Western"), {"Western"}, 37, 37),
}
GENRE_OF_NAME = {}
GENRE_KEYS_OF_NAME = {}  # a series genre may be two of ours ("Action & Adventure")
GENRE_OF_TERM = {}  # a taste term's genre ("g:science fiction") to its key
for _key, (_label, _names, _movie, _tv) in GENRES.items():
    for _name in _names:
        GENRE_OF_NAME.setdefault(_name, _key)
        GENRE_KEYS_OF_NAME.setdefault(_name, []).append(_key)
        if " & " not in _name and _name != "Kids":
            GENRE_OF_TERM.setdefault(_name.lower(), _key)

LANGUAGES = {
    "da": _("Dansk"),
    "nordic": _("Nordisk"),
    "en": _("Engelsk"),
}
COUNTRY_NAMES = {
    "DK": _("Danmark"),
    "SE": _("Sverige"),
    "NO": _("Norge"),
    "FI": _("Finland"),
    "IS": _("Island"),
    "US": _("USA"),
    "GB": _("Storbritannien"),
    "FR": _("Frankrig"),
    "DE": _("Tyskland"),
    "IT": _("Italien"),
    "ES": _("Spanien"),
    "JP": _("Japan"),
    "KR": _("Sydkorea"),
    "CA": _("Canada"),
    "AU": _("Australien"),
    "IE": _("Irland"),
    "NL": _("Holland"),
    "BE": _("Belgien"),
    "IN": _("Indien"),
    "MX": _("Mexico"),
    "CN": _("Kina"),
    "HK": _("Hongkong"),
    "NZ": _("New Zealand"),
    "PL": _("Polen"),
}
LENGTHS = {
    "short": (_("Kort"), 0, 90, 0, 35),
    "medium": (_("Mellem"), 90, 130, 35, 55),
    "long": (_("Lang"), 130, 10_000, 55, 10_000),
}
SORTS = {
    "match": _("Bedste match"),
    "rating": _("Bedst bedømt"),
    "new": _("Nyt i Silo"),
    "year": _("Nyeste udgivelser"),
    "random": _("Tilfældig"),
}
# Ready-made selections: Opdag's mood chips and its rows' "Se alle" pages.
# where may use t (c.titles) and s (the scores table); order replaces "best
# match" when the user has not picked another sort.
_GENRE_IN = "t.idx IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
_GENRE_NOT = "t.idx NOT IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
PRESETS = {
    "kort": {
        "label": _("Kort i aften"),
        "heading": _("Under 100 minutter"),
        "where": "coalesce(t.runtime, 0) > 0 AND ((t.media_type = 'movie' AND t.runtime BETWEEN 60 AND 100) "
        "OR (t.media_type = 'tv' AND t.runtime <= 30))",
    },
    "let": {
        "label": _("Noget let"),
        "where": _GENRE_IN.format("'comedy', 'animation', 'family', 'romance'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller', 'war', 'crime'"),
    },
    "spaending": {
        "label": _("Spænding"),
        "where": _GENRE_IN.format("'thriller', 'mystery', 'crime'")
        + " AND "
        + _GENRE_NOT.format("'family', 'animation'"),
    },
    "familie": {
        "label": _("Hele familien"),
        "where": _GENRE_IN.format("'family', 'animation'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller'"),
    },
    "dokumentar": {
        "label": _("Dokumentar"),
        "where": _GENRE_IN.format("'documentary'"),
    },
    "klassikere": {
        "label": _("Klassikere"),
        "heading": _("Klassikere du mangler"),
        "where": "coalesce(t.year, 9999) < 1996 AND t.vote_count >= 800 AND t.rating >= 7.4",
        "order": "s.exact + t.quality * 20 DESC",
    },
    "nordisk": {
        "label": _("Nordisk"),
        "where": "t.language IN ('da', 'sv', 'no', 'nb', 'nn', 'fi', 'is')",
    },
    "verden": {
        "label": _("Fra hele verden"),
        "where": "t.language NOT IN ('', 'en', 'da', 'sv', 'no', 'nb', 'nn', 'fi', 'is')",
    },
    # Rows only: no chip
    "boble": {
        "label": _("Ud af din boble"),
        # Out of the bubble, not into animation (Skjulte perler has plenty of that)
        "where": "s.aff < 0.05 AND t.rating >= 7.3 AND t.vote_count >= 300 AND "
        + _GENRE_NOT.format("'animation', 'family'"),
        "order": "t.quality DESC, t.vote_count DESC",
        "row_only": True,
    },
    "planlagt": {
        "label": _("Fra din Planlagt-liste"),
        "where": "s.planned",
        "row_only": True,
    },
}
# Tags (integrations.tags): chips from the plot vectors, with rules to fall back on
for _key in _tags.CHIPS:
    PRESETS[f"tag-{_key}"] = {
        "label": _tags.TAGS[_key]["label"],
        "tag": _key,
        "where": _tags.TAGS[_key]["fallback"],
        "theme": _key in _tags.THEME_CHIPS,
    }
MOODS = [
    key
    for key, preset in PRESETS.items()
    if not preset.get("row_only") and not preset.get("theme")
]
THEME_PRESETS = [key for key, preset in PRESETS.items() if preset.get("theme")]


def preset_where(key):
    """SQL on t and s for a preset; a tag's titles when the catalog has tags, else its rule."""
    preset = PRESETS[key]
    if preset.get("tag"):
        return _tags.where(preset["tag"])
    return preset["where"]


# Themes: TMDB keywords grouped under a name, for "Fordi du kan lide …" rows.
# A user's strongest themes come from the taste model's keyword weights.
THEMES = {
    "efterforskning": (
        _("efterforskning"),
        (
            "detective",
            "investigation",
            "police detective",
            "private detective",
            "whodunit",
        ),
    ),
    "seriemordere": (_("seriemordere"), ("serial killer", "psychopath")),
    "kup": (_("kup og røverier"), ("heist", "bank robbery", "robbery", "thief")),
    "haevn": (_("hævn"), ("revenge", "vigilante")),
    "venskab": (_("venskab"), ("friendship", "best friend", "buddy")),
    "opvaekst": (_("opvækst"), ("coming of age", "teenager", "high school")),
    "dystopi": (
        _("dystopier"),
        ("dystopia", "totalitarian regime", "post-apocalyptic future"),
    ),
    "tidsrejser": (_("tidsrejser"), ("time travel", "time loop")),
    "rummet": (
        _("rummet"),
        ("space", "outer space", "spaceship", "astronaut", "space travel"),
    ),
    "rumvaesner": (
        _("rumvæsner"),
        (
            "alien",
            "alien invasion",
            "extraterrestrial",
            "ufo",
            "first contact",
            "alien life-form",
        ),
    ),
    "superhelte": (
        _("superhelte"),
        ("superhero", "based on comic", "marvel cinematic universe (mcu)"),
    ),
    "krig": (_("Anden Verdenskrig"), ("world war ii", "nazi", "holocaust")),
    "sande": (_("sande historier"), ("based on true story", "biography", "true crime")),
    "sport": (_("sport"), ("sports", "football (soccer)", "boxing", "basketball")),
    "jul": (_("jul"), ("christmas", "santa claus")),
    "overlevelse": (_("overlevelse"), ("survival", "stranded", "wilderness")),
    "ai": (
        _("kunstig intelligens"),
        (
            "artificial intelligence (a.i.)",
            "robot",
            "android",
            "artificial intelligence",
        ),
    ),
    "magi": (
        _("magi og eventyr"),
        ("magic", "wizard", "witch", "sword and sorcery", "dragon"),
    ),
    "zombier": (_("zombier"), ("zombie", "zombie apocalypse")),
    "vampyrer": (_("vampyrer"), ("vampire",)),
    "spoegelser": (
        _("spøgelser"),
        ("ghost", "haunted house", "possession", "supernatural"),
    ),
    "psykologisk": (
        _("psykologiske thrillere"),
        (
            "psychological thriller",
            "mind game",
            "paranoia",
            "obsession",
            "unreliable narrator",
        ),
    ),
    "konspiration": (_("konspirationer"), ("conspiracy", "cover-up", "whistleblower")),
    "spioner": (_("spioner"), ("spy", "secret agent", "cia", "espionage")),
    "kampsport": (_("kampsport"), ("martial arts", "kung fu")),
    "mafia": (
        _("mafia og gangstere"),
        (
            "mafia",
            "gangster",
            "organized crime",
            "drug cartel",
            "drug dealer",
            "mob boss",
            "yakuza",
        ),
    ),
    "faengsel": (_("fængsler"), ("prison", "prison escape")),
    "retssal": (_("retssale"), ("courtroom", "lawyer", "trial")),
    "politik": (
        _("politik og magt"),
        ("politics", "politician", "election", "president"),
    ),
    "musik": (
        _("musik"),
        ("musician", "band", "music", "singer", "rock and roll", "musical"),
    ),
    "roadtrip": (_("road trips"), ("road trip", "road movie")),
    "romcom": (
        _("romantiske komedier"),
        ("romcom", "romantic comedy", "wedding", "falling in love"),
    ),
    "satire": (
        _("satire og sort humor"),
        (
            "satire",
            "dark comedy",
            "black comedy",
            "parody",
            "mockumentary",
            "political satire",
        ),
    ),
    "historie": (
        _("historiske dramaer"),
        (
            "period drama",
            "historical drama",
            "19th century",
            "18th century",
            "historical fiction",
        ),
    ),
    "middelalder": (
        _("middelalder og vikinger"),
        ("medieval", "middle ages", "vikings (norsemen)", "knight"),
    ),
    "anime": (_("anime"), ("anime", "based on manga")),
    "dinosaurer": (_("dinosaurer"), ("dinosaur",)),
    "katastrofer": (
        _("katastrofer"),
        ("natural disaster", "disaster", "apocalypse", "end of the world"),
    ),
    "boeger": (
        _("bøger på skærmen"),
        ("based on novel or book", "based on young adult novel"),
    ),
    "smaaby": (_("livet i en lille by"), ("small town", "village", "countryside")),
    "familieliv": (
        _("familieliv"),
        (
            "family relationships",
            "dysfunctional family",
            "father son relationship",
            "mother daughter relationship",
        ),
    ),
    "mad": (_("mad"), ("cooking", "chef", "restaurant", "food")),
    # More themes, so rows can follow where someone's viewing is heading
    "hackere": (
        _("hackere og cyberkrig"),
        ("hacker", "computer hacker", "cyberpunk", "cyber attack"),
    ),
    "nordic_noir": (
        _("nordisk noir"),
        ("nordic noir", "scandinavian noir", "scandinavia"),
    ),
    "true_crime": (
        _("true crime"),
        ("true crime", "cold case", "real crime"),
    ),  # "murder investigation" let in fictional thrillers
    "advokater": (_("advokater og jura"), ("lawyer", "attorney", "legal drama")),
    "laeger": (
        _("læger og hospitaler"),
        ("doctor", "hospital", "medical drama", "surgeon"),
    ),
    "politi": (
        _("politiets hverdag"),
        ("police", "police officer", "cop", "police procedural"),
    ),
    "brandmaend": (_("redningsfolk"), ("firefighter", "paramedic", "rescue")),
    "militaer": (
        _("soldater og missioner"),
        ("soldier", "military", "special forces", "navy seal"),
    ),
    "vietnam": (_("Vietnamkrigen"), ("vietnam war",)),
    "koldkrig": (_("den kolde krig"), ("cold war", "kgb", "soviet union")),
    "vesten": (_("det vilde vesten"), ("wild west", "cowboy", "gunslinger", "outlaw")),
    "rumfart": (
        _("rumfart og astronauter"),
        ("astronaut", "nasa", "space mission", "spacecraft"),
    ),
    "robotter": (_("robotter"), ("robot", "android", "cyborg")),
    "parallelle": (
        _("parallelle verdener"),
        ("parallel world", "alternate reality", "multiverse"),
    ),
    "monstre": (_("monstre"), ("monster", "creature", "giant monster", "kaiju")),
    "overnaturligt": (
        _("det overnaturlige"),
        ("supernatural", "witch", "demon", "possession"),
    ),
    "slashere": (_("slasher-gys"), ("slasher", "masked killer")),
    "kulter": (_("sekter og kulter"), ("cult", "religious cult", "sect")),
    "isolation": (
        _("isolation og fangenskab"),
        ("isolation", "kidnapping", "hostage", "trapped"),
    ),
    "flugt": (_("flugt og jagt"), ("escape", "manhunt", "on the run", "fugitive")),
    "bedrag": (_("bedrag og svindel"), ("con artist", "con man", "scam", "fraud")),
    "narko": (
        _("narko og karteller"),
        ("drug cartel", "drug dealer", "drug trafficking", "cocaine"),
    ),
    "bander": (_("bander"), ("gang", "street gang", "organized crime")),
    "finans": (
        _("penge og Wall Street"),
        ("wall street", "stock market", "banker", "money"),
    ),
    "arbejdsplads": (
        _("livet på arbejdspladsen"),
        ("workplace", "office", "boss", "coworker"),
    ),
    "kunst": (_("kunst og kunstnere"), ("artist", "painter", "painting", "art")),
    "forfattere": (_("forfattere"), ("writer", "novelist", "author")),
    "film_om_film": (
        _("film om film og tv"),
        ("filmmaking", "hollywood", "movie business", "television producer"),
    ),
    "rock": (
        _("rockstjerner og bands"),
        ("rock band", "rock and roll", "musician", "concert"),
    ),
    "dans": (_("dans"), ("dance", "dancing", "ballet", "dancer")),
    "fodbold": (_("fodbold"), ("football", "soccer")),
    "boksning": (
        _("boksning og kamp"),
        ("boxing", "boxer", "fight", "mixed martial arts"),
    ),
    "racerbiler": (
        _("biler og racerløb"),
        ("car race", "racing", "street racing", "formula one"),
    ),
    "dyr": (_("dyr"), ("dog", "animal", "horse", "cat")),
    "natur": (_("natur og vildmark"), ("nature", "wilderness", "jungle", "mountain")),
    "havet": (_("havet"), ("ocean", "sea", "ship", "submarine", "shark")),
    "rejser": (
        _("rejser og eventyr"),
        ("travel", "journey", "expedition", "treasure hunt"),
    ),
    "skattejagt": (_("skattejagt"), ("treasure", "treasure hunt", "archaeologist")),
    "kongelige": (
        _("kongelige og hoffet"),
        ("royalty", "queen", "king", "monarchy", "royal family"),
    ),
    "antikken": (
        _("antikken"),
        ("ancient rome", "ancient greece", "ancient egypt", "gladiator"),
    ),
    "1800tallet": (
        _("1800-tallet"),
        ("19th century", "victorian england", "period drama"),
    ),
    "forelskelse": (
        _("forelskelse"),
        ("love at first sight", "first love", "falling in love"),
    ),
    "utroskab": (
        _("utroskab og hemmeligheder"),
        ("infidelity", "affair", "secret", "betrayal"),
    ),
    "aegteskab": (
        _("parforhold og skilsmisse"),
        ("marriage", "divorce", "relationship", "married couple"),
    ),
    "foraeldre": (
        _("forældre og børn"),
        (
            "father son relationship",
            "mother daughter relationship",
            "parenting",
            "single mother",
        ),
    ),
    "soeskende": (_("søskende"), ("siblings", "brother", "sister", "twins")),
    "aeldre": (_("livet senere"), ("old age", "retirement", "elderly", "grief")),
    "mental": (
        _("psyken"),
        ("mental illness", "depression", "psychiatrist", "therapy"),
    ),
    "afhaengighed": (_("afhængighed"), ("addiction", "alcoholism", "drug addiction")),
    "religion": (_("tro og religion"), ("religion", "priest", "faith", "church")),
    "skole": (
        _("skole og universitet"),
        ("school", "college", "university", "teacher"),
    ),
    "sitcom": (_("sitcoms"), ("sitcom", "workplace comedy", "family comedy")),
    "mockumentary": (_("mockumentary"), ("mockumentary", "found footage")),
    "realityshows": (
        _("reality og konkurrencer"),
        ("reality", "competition", "game show", "talent show"),
    ),
    "naturdokumentar": (
        _("naturdokumentarer"),
        ("nature documentary", "wildlife", "planet earth"),
    ),
    "tegneserier": (
        _("baseret på tegneserier"),
        (
            "based on comic",
            "based on graphic novel",
            "marvel cinematic universe",
            "dc comics",
        ),
    ),
    "spil": (_("baseret på spil"), ("based on video game", "video game")),
    "remake": (_("genindspilninger"), ("remake", "reboot")),
}

STATUS_WEIGHT = {
    Status.COMPLETED.value: 0.6,
    Status.IN_PROGRESS.value: 0.4,
    Status.PAUSED.value: 0.0,
    Status.DROPPED.value: -1.0,
    Status.PLANNING.value: 0.15,
}


def genre_keys(title):
    """The genre filter keys of a title."""
    return {key for name in title.genres for key in GENRE_KEYS_OF_NAME.get(name, ())}


def decade_of(year):
    """1990 for 1994; None without a year."""
    return (year // 10) * 10 if year else None


# The user ------------------------------------------------------------------------


@dataclass
class Context:
    """What discovery needs to know about a user, kept for a few minutes."""

    tracked: set = field(default_factory=set)  # every (type, tmdb id) they track
    leave_out: frozenset = frozenset()  # (type, tmdb id) the taste model's check hides
    seen: set = field(default_factory=set)  # watched or watching
    planned: set = field(default_factory=set)
    scores: dict = field(default_factory=dict)  # their own ratings
    blocked: set = field(default_factory=set)  # Not interested
    friends: dict = field(default_factory=dict)  # key -> [(name, score)]
    genres: dict = field(default_factory=dict)  # genre key -> -1..1
    decades: dict = field(default_factory=dict)
    languages: dict = field(default_factory=dict)
    countries: dict = field(default_factory=dict)
    directors: dict = field(default_factory=dict)  # tmdb id -> (name, weight, count)
    weight_total: float = 0.0
    taste: dict = field(
        default_factory=dict
    )  # term -> weight, the taste model's profile
    taste_tv: dict = field(
        default_factory=dict
    )  # the same from their series, for series ({}: taste)
    signals: list = field(
        default_factory=list
    )  # [(content id, weight)] liked and disliked, strongest
    plot: dict = field(
        default_factory=dict
    )  # {"pos": [centroid], "neg": [centroid]} plot interests
    rated: dict = field(
        default_factory=dict
    )  # the same in MovieLens' ratings (films): rated like you
    watched: dict = field(
        default_factory=dict
    )  # the same on the co-watch map (films and series)
    seeds: list = field(default_factory=list)  # [(content id, weight)] liked most
    user_id: int | None = None
    stamp: str = ""  # changes whenever the Context is worked out again
    table: str = ""  # the scores table's name, when not the user's own (the check)
    animation_share: float | None = (
        None  # of what they liked, how much is animated (None: too little known)
    )
    anime_share: float | None = None  # ... and how much is anime (animated, Japanese)
    media_share: dict = field(
        default_factory=dict
    )  # {"movie": share, "tv": share} of what they liked
    genres_recent: dict = field(
        default_factory=dict
    )  # genre key -> weight liked in the last RECENT_DAYS


def _normalize(weights):
    if not weights:
        return {}
    top = max(abs(v) for v in weights.values()) or 1
    return {key: value / top for key, value in weights.items()}


def _friend_scores(user):
    from friends import services as friends

    sharing = [
        friend for friend in friends.friends_of(user) if friend.share_with_friends
    ]
    if not sharing:
        return {}
    names = {friend.id: friends.display_name(friend) for friend in sharing}
    found = defaultdict(list)
    for model, media_type in ((Movie, "movie"), (TV, "tv")):
        for user_id, media_id, score in model.objects.filter(
            user__in=sharing,
            item__source="tmdb",
            score__isnull=False,
        ).values_list("user_id", "item__media_id", "score"):
            found[(media_type, str(media_id))].append((names[user_id], float(score)))
    return dict(found)


def _silo_favourites(user):
    """{(type, tmdb id): weight} of the titles the user liked in Silo itself (favourites, positive only)."""
    try:
        liked = {cid: w for cid, w in taste_model.silo_signals(user).items() if w > 0}
    except Exception:
        logger.info("Silo favourites for %s", user.id, exc_info=True)
        return {}
    titles = silo_catalog.get_many(liked)
    return {(t.media_type, str(t.tmdb_id)): liked[cid] for cid, t in titles.items()}


def build_context(user, leave_out=frozenset()):
    """Work out the user's taste and what they have done.

    leave_out: (type, tmdb id) keys to act as if the user had never seen or
    rated (the taste model's check); such a Context is not kept.
    """
    ctx = Context(
        user_id=user.id, stamp=uuid.uuid4().hex, leave_out=frozenset(leave_out)
    )
    genres, decades, languages, countries = Counter(), Counter(), Counter(), Counter()
    genres_recent = Counter()
    lately = timezone.now() - datetime.timedelta(days=RECENT_DAYS)
    liked_total = liked_animated = liked_anime = 0.0
    liked_types = Counter()
    directors = {}
    rows = [
        ("movie", str(media_id), status, score, ended or created)
        for media_id, status, score, ended, created in Movie.objects.filter(
            user=user,
            item__source="tmdb",
        ).values_list("item__media_id", "status", "score", "end_date", "created_at")
    ] + [
        ("tv", str(media_id), status, score, created)
        for media_id, status, score, created in TV.objects.filter(
            user=user,
            item__source="tmdb",
        ).values_list("item__media_id", "status", "score", "created_at")
    ]
    picks = TastePick.objects.filter(user=user).values_list("media_type", "tmdb_id")
    rows += [
        (media_type, str(tmdb_id), "pick", None, None) for media_type, tmdb_id in picks
    ]
    # Silo's favourites (a heart on the TV) count as liked now: they have no date
    silo_liked = _silo_favourites(user)
    seen_rows = {(r[0], r[1]) for r in rows}
    rows += [
        (m, t, "silo", None, None) for m, t in silo_liked if (m, t) not in seen_rows
    ]
    index = silo_catalog.lookup_many((m, t) for m, t, *_rest in rows)
    pace = taste_model.series_pace(user)
    for media_type, tmdb_id, status, score, when in rows:
        key = (media_type, tmdb_id)
        if key in leave_out:
            continue
        if status not in ("pick", "silo"):
            ctx.tracked.add(key)
            if status == Status.PLANNING.value:
                ctx.planned.add(key)
            elif status != Status.DROPPED.value:
                ctx.seen.add(key)
        if score is not None:
            ctx.scores[key] = float(score)
            weight = (float(score) - 5.5) / 2
        elif status == "pick":
            weight = 1.0
        elif status == "silo":
            weight = silo_liked[key]
        else:
            weight = STATUS_WEIGHT.get(status, 0)
            if media_type == "tv":
                weight = taste_model.series_weight(status, weight, pace.get(tmdb_id))
        title = index.get(key)
        if title is None or not weight:
            continue
        ctx.weight_total += abs(weight)
        if status not in ("pick", "silo"):
            # What they watched lately says more about their taste now (as in the taste model)
            if media_type == "tv":
                when = (pace.get(tmdb_id) or (0, None, None))[2] or when
            weight *= taste_model._age_weight(when, rated=score is not None)
            if weight > 0 and when is not None and when >= lately:
                for genre in genre_keys(title):
                    genres_recent[genre] += weight
        if weight > 0:
            liked_total += weight
            liked_types[media_type] += weight
            if "animation" in genre_keys(title):
                liked_animated += weight
                if title.language == "ja":
                    liked_anime += weight
        for genre in genre_keys(title):
            genres[genre] += weight
        if title.year:
            decades[decade_of(title.year)] += weight
        if title.language:
            languages[title.language] += weight
        for country in title.countries[:2]:
            countries[country] += weight
        for person_id, name in title.directors:
            found = directors.get(person_id, (name, 0.0, 0))
            directors[person_id] = (name, found[1] + weight, found[2] + 1)
    if liked_total:
        ctx.media_share = {k: v / liked_total for k, v in liked_types.items()}
    if liked_total >= ANIMATION_KNOWN:
        ctx.animation_share = liked_animated / liked_total
        ctx.anime_share = liked_anime / liked_total
    ctx.genres = _normalize(genres)
    ctx.genres_recent = dict(genres_recent)
    ctx.decades = _normalize(decades)
    ctx.languages = _normalize(languages)
    ctx.countries = _normalize(countries)
    ctx.directors = directors
    ctx.blocked = set(not_interested.keys(user))
    ctx.friends = _friend_scores(user)
    try:
        if leave_out:
            left_out = {
                t.content_id for t in silo_catalog.lookup_many(leave_out).values()
            }
            found = taste_model.build_taste(user, left_out)
        else:
            found = taste_model.taste(user)
        ctx.taste = found.vector
        ctx.taste_tv = getattr(found, "vector_tv", None) or {}
        ctx.seeds = found.seeds
        ctx.signals = found.signals
        ctx.plot = taste_model.plot_taste(found.signals)
        ctx.rated = taste_model.rated_taste(found.signals)
        ctx.watched = taste_model.rated_taste(found.signals, table="title_cw")
    except Exception:
        # The simple taste above still works without the model
        logger.exception("Taste model for %s", user.id)
    # Kinds of stories picked in "Din smag": they count from the first visit
    picked = picked_tags(user)
    signal_count = len(ctx.signals or ())
    ctx.taste = with_picked_tags(ctx.taste or {}, picked, signal_count)
    if ctx.taste_tv:
        ctx.taste_tv = with_picked_tags(ctx.taste_tv, picked, signal_count)
    return ctx


def context(user):
    """The user's Context, kept until their titles change (on Opdag: the snapshot, app.opdag_snapshot)."""
    from app import opdag_snapshot

    if opdag_snapshot.FROZEN.get():
        found = opdag_snapshot.context(user, build_context)
        if found is not None:
            return found
    key = stats_cache.key(user, "discover-context-5")
    found = cache.get(key)
    if found is None:
        found = build_context(user)
        cache.set(key, found, CONTEXT_SECONDS)
    # Marks made since are seen at once
    found.blocked = set(not_interested.keys(user))
    return found


def forget_context(user):
    """Rebuild the user's Context on the next visit."""
    cache.delete(stats_cache.key(user, "discover-context-5"))
    # Rows kept from the old context (views_discover) go too
    stats_cache.forget(user.id)


# Scoring --------------------------------------------------------------------------


def quality(title):
    """0..1 from the title's rating, trusting ratings with many votes more.

    The catalog file's quality column (TMDB's and Trakt's ratings, each by its
    votes, integrations.catalog_build) when the title came from it; else the
    same sum over TMDB's rating alone.
    """
    if getattr(title, "quality", None) is not None:
        return title.quality
    if not title.rating:
        return 0.35
    # Not looked up on TMDB yet (no votes known): the rating counts for little
    votes = title.vote_count or 0
    rating = (title.rating * votes + PRIOR_RATING * PRIOR_VOTES) / (votes + PRIOR_VOTES)
    return max(0.0, min(1.0, (rating - 5.0) / 3.5))


def friends_score(title, ctx):
    """The friends' average rating of a title and their names, or (None, [])."""
    found = ctx.friends.get((title.media_type, title.tmdb_id)) or []
    if not found:
        return None, []
    return sum(score for _name, score in found) / len(found), [
        name for name, _s in found
    ]


# Every title's match for one user, worked out in the catalog file: how well
# it fits their taste (affinity: genres, decades, languages and directors
# they rate well, and the taste model's fit), its quality, friends' ratings,
# what people like them liked and whether it is new in Silo.
SCORES_SQL = """
WITH
 g AS (SELECT unnest(strs($gk)) AS key, unnest(nums($gw)) AS w),
 dec AS (SELECT unnest(ints($dk)) AS decade, unnest(nums($dw)) AS w),
 lang AS (SELECT unnest(strs($lk)) AS language, unnest(nums($lw)) AS w),
 dir AS (SELECT unnest(strs($pk)) AS person, unnest(nums($pw)) AS w),
 fr AS (SELECT unnest(strs($fk)) AS mkey, unnest(nums($fw)) AS avg),
 hot AS (SELECT unnest(strs($hk)) AS mkey, unnest(nums($hw)) AS w),
 seen AS (SELECT DISTINCT unnest(strs($seen)) AS mkey),
 planned AS (SELECT DISTINCT unnest(strs($planned)) AS mkey),
 -- Two tastes in one pass: the whole one for films, the series' own for series
 taste_all AS (SELECT unnest(strs($tk)) AS term, unnest(nums($tw)) AS w),
 taste_tv AS (SELECT unnest(strs($tk_tv)) AS term, unnest(nums($tw_tv)) AS w),
 taste AS (
    SELECT term, coalesce(a.w, 0.0) AS w, coalesce(s.w, 0.0) AS w_tv
    FROM taste_all a FULL OUTER JOIN taste_tv s USING (term)
 ),
 raw2 AS (
    SELECT v.idx, sum(taste.w * v.value) * any_value(tv.damp) AS raw,
           sum(taste.w_tv * v.value) * any_value(tv.damp) AS raw_tv
    FROM taste JOIN c.terms USING (term) JOIN c.vec v USING (term_id) JOIN c.title_vectors tv USING (idx)
    WHERE v.m GROUP BY v.idx
 ),
 raw AS (
    SELECT r.idx, CASE WHEN t.media_type = 'tv' THEN r.raw_tv ELSE r.raw END AS raw, t.media_type = 'tv' AS is_tv
    FROM raw2 r JOIN c.titles t USING (idx)
 ),
 fit AS (SELECT idx, raw / nullif(max(abs(raw)) OVER (PARTITION BY is_tv), 0) AS fit FROM raw),
 has AS (SELECT count(*) > 0 AS fit FROM raw),
 -- TMDB's "people who liked this also liked", from what the user liked
 -- (and away from what they did not); a link back counts half
 sig AS (SELECT unnest(strs($sk)) AS content_id, unnest(nums($sw)) AS w),
 sidx AS (SELECT t.idx, s.w FROM sig s JOIN c.titles t USING (content_id)),
 lk AS (
    SELECT idx, sum(w / (1 + 0.12 * (pos - 1))) AS raw FROM (
        SELECT l.dst AS idx, l.pos, s.w FROM sidx s JOIN c.links l ON l.src = s.idx
        UNION ALL
        SELECT l.src AS idx, l.pos, 0.5 * s.w FROM sidx s JOIN c.links l ON l.dst = s.idx
    ) GROUP BY idx
 ),
 link AS (SELECT idx, raw / nullif(max(abs(raw)) OVER (), 0) AS link FROM lk),
 -- Close to titles they liked one by one: each title's nearest by plot
 -- (integrations.plot_neighbours), summed over what they liked (and away from what not)
 nr AS (SELECT a.other AS idx, sum(s.w * a.a) AS raw FROM sidx s JOIN c.title_alike a ON a.idx = s.idx GROUP BY a.other),
 -- Neighbours of everything are the hits: each counts less the better known it is
 -- (RP3beta's popularity damping), so the near ones are near for what they are
 nd AS (
    SELECT n.idx, t.media_type = 'tv' AS is_tv,
        n.raw / power(1 + greatest(coalesce(t.popularity, 0), 0), $near_beta) AS raw
    FROM nr n JOIN c.titles t USING (idx)
 ),
 near AS (
    SELECT idx, raw / nullif(max(abs(raw)) OVER (PARTITION BY is_tv), 0) AS near FROM nd
 ),
 -- What the plot is about: nearest of the user's few plot "interests",
 -- less what is like the plots they turned away from. The centres go in as
 -- one list per title, not joined to every title and grouped back: no big
 -- group tables (DuckDB broke under memory pressure making them)
 cents AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($pc, '[["DOUBLE"]]'))::FLOAT[128] AS cv)),
 negc AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($nc, '[["DOUBLE"]]'))::FLOAT[128] AS cv)),
 pr AS (
    SELECT p.idx, list_max(list_transform(cents.cvs, x -> array_inner_product(p.v, x)))
        - 0.5 * greatest(0.0, coalesce(list_max(list_transform(negc.cvs, x -> array_inner_product(p.v, x))), 0.0)) AS raw
    FROM c.title_plot p, cents, negc WHERE cents.cvs IS NOT NULL
 ),
 plot AS (
    SELECT idx, greatest(-1.0, least(1.0,
        (raw - avg(raw) OVER ()) / nullif(max(raw) OVER () - avg(raw) OVER (), 0))) AS plot
    FROM pr
 ),
 -- Rated like you (MovieLens): films near the user's centres in how 200,000
 -- people rated them, less near what they turned away from; films only
 rc AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($rc, '[["DOUBLE"]]'))::FLOAT[64] AS cv)),
 rn AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($rn, '[["DOUBLE"]]'))::FLOAT[64] AS cv)),
 rr AS (
    SELECT m.idx, list_max(list_transform(rc.cvs, x -> array_inner_product(m.v, x)))
        - 0.5 * greatest(0.0, coalesce(list_max(list_transform(rn.cvs, x -> array_inner_product(m.v, x))), 0.0)) AS raw
    FROM c.title_ml m, rc, rn WHERE rc.cvs IS NOT NULL
 ),
 cf AS (
    SELECT idx, greatest(-1.0, least(1.0,
        (raw - avg(raw) OVER ()) / nullif(max(raw) OVER () - avg(raw) OVER (), 0))) AS cf
    FROM rr
 ),
 -- Watched like you: the same on what titles are watched alongside (Trakt,
 -- TMDB and MovieLens' links as one map), for series and the films MovieLens lacks
 wc AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($wc, '[["DOUBLE"]]'))::FLOAT[64] AS cv)),
 wn AS (SELECT list(cv) AS cvs FROM (SELECT unnest(from_json($wn, '[["DOUBLE"]]'))::FLOAT[64] AS cv)),
 wr AS (
    SELECT w.idx, list_max(list_transform(wc.cvs, x -> array_inner_product(w.v, x)))
        - 0.5 * greatest(0.0, coalesce(list_max(list_transform(wn.cvs, x -> array_inner_product(w.v, x))), 0.0)) AS raw
    FROM c.title_cw w, wc, wn WHERE wc.cvs IS NOT NULL
 ),
 cw AS (
    SELECT idx, greatest(-1.0, least(1.0,
        (raw - avg(raw) OVER ()) / nullif(max(raw) OVER () - avg(raw) OVER (), 0))) AS cw
    FROM wr
 ),
 gk AS (SELECT k.idx, avg(coalesce(g.w, 0)) AS v FROM c.title_genres k LEFT JOIN g USING (key) GROUP BY k.idx),
 dirs AS (
    SELECT p.idx, max(d.w) AS v FROM c.title_people p JOIN dir d USING (person) WHERE p.role = 'd' GROUP BY p.idx
 ),
 -- The user's own level of how well known (per kind): the titles they watch. A title
 -- far better known than that gets less for it (calibrated popularity: one who
 -- watches small Nordic series is not served the year's biggest hits for being big)
 plevel AS (
    SELECT t.media_type = 'tv' AS is_tv,
        quantile_cont(least(1.0, ln(1 + greatest(coalesce(t.popularity, 0), 0)) / ln(1 + $pop_top)), $pop_level_q) AS lvl
    FROM c.titles t WHERE t.mkey IN (SELECT unnest(strs($seen)))
    GROUP BY 1 HAVING count(*) >= $pop_level_min
 ),
 parts AS (
    SELECT t.idx, t.mkey, t.quality, t.added_at, t.language,
        t.idx IN (SELECT idx FROM c.title_genres WHERE key = 'animation') AS animated,
        CASE WHEN $has_genres THEN gk.v END AS gv,
        CASE WHEN $has_decades AND coalesce(t.year, 0) <> 0 THEN 0.5 * coalesce(dec.w, 0) END AS dv,
        CASE WHEN $has_languages AND t.language <> '' THEN 0.6 * coalesce(lang.w, 0) END AS lv,
        CASE WHEN dirs.v IS NOT NULL THEN greatest(-1.0, least(1.0, dirs.v / 2)) END AS pv,
        coalesce(fit.fit, 0.0) AS fit, fr.avg AS friends_avg,
        coalesce(link.link, 0.0) AS link, coalesce(near.near, 0.0) AS near, plot.plot AS plot, coalesce(cf.cf, cw.cw) AS cf, t.suggestable,
        -- How well known: TMDB popularity, and what is watched on SiloTrack and trending on TMDB now
        least(1.0, ln(1 + greatest(coalesce(t.popularity, 0), 0)) / ln(1 + $pop_top)) * 0.6
            + 0.4 * coalesce(hot.w, 0.0)
            - $pop_over * greatest(0.0, least(1.0, ln(1 + greatest(coalesce(t.popularity, 0), 0)) / ln(1 + $pop_top))
                                         - coalesce(plevel.lvl, 1.0)) AS pop
    FROM c.titles t
    LEFT JOIN plevel ON plevel.is_tv = (t.media_type = 'tv')
    LEFT JOIN hot ON hot.mkey = t.mkey
    LEFT JOIN gk USING (idx)
    LEFT JOIN dec ON dec.decade = (t.year // 10) * 10
    LEFT JOIN lang ON lang.language = t.language
    LEFT JOIN dirs USING (idx)
    LEFT JOIN fit USING (idx)
    LEFT JOIN fr ON fr.mkey = t.mkey
    LEFT JOIN link USING (idx)
    LEFT JOIN near USING (idx)
    LEFT JOIN plot USING (idx)
    LEFT JOIN cf USING (idx)
    LEFT JOIN cw USING (idx)
 ),
 summed AS (
    SELECT *,
        coalesce(gv, 0) + coalesce(dv, 0) + coalesce(lv, 0) + coalesce(pv, 0) AS total,
        (gv IS NOT NULL)::INTEGER + (dv IS NOT NULL)::INTEGER + (lv IS NOT NULL)::INTEGER
            + (pv IS NOT NULL)::INTEGER AS n
    FROM parts
 ),
 simple AS (
    SELECT *, CASE WHEN n > 0 THEN greatest(-1.0, least(1.0, total / n * 1.6)) ELSE 0.0 END AS simple FROM summed
 ),
 aff AS (
    SELECT s.*, has.fit AS has_fit,
        CASE WHEN has.fit THEN greatest(-1.0, least(1.0,
                 -- a part a title has no vector for gives its share to fit
                 -- series have their own mix of the taste parts (the check found
                 -- some parts that serve films say nothing about series)
                 CASE WHEN s.mkey LIKE 'tv:%' THEN $a_fit_tv ELSE $a_fit END * s.fit
                 + CASE WHEN s.mkey LIKE 'tv:%' THEN $a_simple_tv ELSE $a_simple END * s.simple
                 + CASE WHEN s.mkey LIKE 'tv:%' THEN $a_plot_tv ELSE $a_plot END * coalesce(s.plot, s.fit)
                 + CASE WHEN s.mkey LIKE 'tv:%' THEN $a_cf_tv ELSE $a_cf END * coalesce(s.cf, s.fit)))
             ELSE s.simple END AS aff,
        CASE WHEN coalesce(s.friends_avg, 0) <> 0 THEN (s.friends_avg - 5) / 5 ELSE 0.4 END AS friendly,
        CASE WHEN epoch(s.added_at) > $new_since THEN 0.03 ELSE 0 END AS fresh,
        CASE WHEN s.animated THEN $animation_penalty + CASE WHEN s.language = 'ja' THEN $anime_penalty ELSE 0 END
             ELSE 0 END AS penalty,
        -- series and films each have their own share of popularity
        CASE WHEN s.mkey LIKE 'tv:%' THEN $pop_share_tv ELSE $pop_share END AS ps,
        -- How much of what the user likes is of this kind (series or films)
        CASE WHEN s.mkey LIKE 'tv:%' THEN $kind_tv ELSE 1 - $kind_tv END AS kind
    FROM simple s, has
 ),
 -- A user who has watched little leans on what is good and well known
 -- (pop_share: much for a new user, little for one with a long history)
 unrounded AS (
    SELECT *, greatest(1.0, least(99.0,
        ((1 - ps) * CASE WHEN has_fit
              THEN $w_quality * quality + $w_aff * (aff + 1) / 2 + $w_friends * friendly
                   + $w_link * (0.5 + 0.5 * link) + $w_kind * kind
              ELSE 0.45 * quality + 0.4 * (aff + 1) / 2 + 0.15 * friendly END
         + ps * pop + fresh) * 100 + 8 - penalty)) AS exact
    FROM aff
 ),
 -- Series and films each scored their own way (a series' match leans far more on how
 -- well known it is) end up on different scales: the best series sat ten or more points
 -- under the best films, so every row ordered by match filled with films. Each kind's
 -- best (its top TYPE_ALIGN_Q among what can be suggested) is lifted to the same level,
 -- then each leans by how much of that kind the user likes (kind_tv; 0.5 = no lean).
 tops AS (
    SELECT quantile_cont(exact, $align_q) FILTER (WHERE mkey NOT LIKE 'tv:%') AS top_movie,
           quantile_cont(exact, $align_q) FILTER (WHERE mkey LIKE 'tv:%') AS top_tv
    FROM unrounded WHERE suggestable AND mkey NOT IN (SELECT mkey FROM seen)
 ),
 aligned AS (
    SELECT u.* REPLACE (greatest(1.0, least(99.0, u.exact
        + CASE WHEN u.mkey LIKE 'tv:%'
               THEN coalesce(greatest(tops.top_movie - tops.top_tv, 0.0), 0.0) + $kind_lean * ($kind_tv - 0.5)
               ELSE coalesce(greatest(tops.top_tv - tops.top_movie, 0.0), 0.0) - $kind_lean * ($kind_tv - 0.5) END
    )) AS exact)
    FROM unrounded u, tops
 ),
 m AS (
    SELECT *, round_even(exact, 0)::SMALLINT AS match, mkey IN (SELECT mkey FROM seen) AS seen
    FROM aligned
 )
SELECT idx, aff::FLOAT AS aff, fit::FLOAT AS fit, friends_avg::FLOAT AS friends_avg, match, seen,
    -- The match before rounding: ranks the many titles that share a whole match
    exact::FLOAT AS exact,
    mkey IN (SELECT mkey FROM planned) AS planned,
    -- 4-byte numbers: a user's scores for the whole catalog stay near 13 MB
    quality::FLOAT AS quality, link::FLOAT AS link, coalesce(plot, 0.0)::FLOAT AS plot, plot IS NOT NULL AS has_plot,
    coalesce(cf, 0.0)::FLOAT AS cf, cf IS NOT NULL AS has_cf,
    simple::FLOAT AS simple, friendly::FLOAT AS friendly, fresh::FLOAT AS fresh, penalty::FLOAT AS penalty,
    pop::FLOAT AS pop, near::FLOAT AS near,
    -- Where the title stands among what the user can be suggested (0..100): the
    -- same for a heavy user whose matches all sit at 60-75 and a new one
    CASE WHEN suggestable AND NOT seen
         THEN round(100 * percent_rank() OVER (PARTITION BY suggestable AND NOT seen ORDER BY match))
    END::SMALLINT AS pct
FROM m
"""


# Animation and anime fit many categories, but plenty of people rarely watch
# them: unless they are a usual part of what the user likes, they lose match
# points. Someone at or above the "usual" share loses nothing.
ANIMATION_USUAL = 0.12  # share of liked titles that are animated
ANIMATION_PENALTY = 18  # match points at most
ANIME_USUAL = 0.06
ANIME_PENALTY = 12  # on top, for anime
ANIMATION_KNOWN = 3.0  # liked weight needed to judge; below it, half the penalty


def animation_penalty(share, usual, most):
    """Match points an animated title loses for a user who liked this share of them."""
    if share is None:
        return most / 2
    return round(most * max(0.0, 1 - share / usual), 1)


# Tags picked in "Din smag": a share of the strongest part of the taste, less
# as the history grows (TAG_PICK_FADE liked or seen titles halve it)
TAG_PICK_SHARE = 0.6
TAG_PICK_FADE = 15


def picked_tags(user):
    """The tags the user picked as kinds of stories they like."""
    from app.models import TasteTag

    return [
        tag
        for tag in TasteTag.objects.filter(user=user).values_list("tag", flat=True)
        if tag in _tags.TAGS
    ]


def with_picked_tags(vector, tags, history=0):
    """The taste vector with the picked tags ("x:<tag>", see catalog_build) added."""
    if not tags:
        return vector
    top = max((abs(w) for w in vector.values()), default=0.0) or 1.0
    weight = top * TAG_PICK_SHARE / (1 + history / TAG_PICK_FADE)
    found = dict(vector)
    for tag in tags:
        found[f"x:{tag}"] = found.get(f"x:{tag}", 0.0) + weight
    return found


NO_ML_SQL = "(SELECT NULL::INTEGER AS idx, NULL::FLOAT[64] AS v WHERE false)"
NO_ALIKE_SQL = "(SELECT NULL::INTEGER AS idx, NULL::INTEGER AS other, NULL::FLOAT AS a WHERE false)"


def _scores_sql(store):
    """SCORES_SQL; a catalog file made before MovieLens' vectors (or the co-watch map) has no "rated like you"."""
    sql = SCORES_SQL
    if not catalog_store.has_table_in(store, "title_ml"):
        sql = sql.replace("c.title_ml", NO_ML_SQL)
    if not catalog_store.has_table_in(store, "title_cw"):
        sql = sql.replace("c.title_cw", NO_ML_SQL)
    if not catalog_store.has_table_in(store, "title_alike"):
        sql = sql.replace("c.title_alike", NO_ALIKE_SQL)
    return sql


def _mkeys(keys):
    return [f"{m}:{t}" for m, t in keys]


def scores(ctx):
    """(Store, table) holding every title's match for the user of ctx: idx, aff,
    fit, friends_avg, match, seen, planned. (None, None) before Silo is read.

    Worked out once per Context and kept in this process for a few users.
    """
    store = catalog_store.get()
    if store is None:
        return None, None
    friends = {
        f"{m}:{t}": sum(s for _n, s in found) / len(found)
        for (m, t), found in ctx.friends.items()
        if found
    }
    directors = {
        person: weight for person, (_name, weight, _count) in ctx.directors.items()
    }
    params = {
        "gk": list(ctx.genres),
        "gw": list(ctx.genres.values()),
        "dk": [int(k) for k in ctx.decades],
        "dw": list(ctx.decades.values()),
        "lk": list(ctx.languages),
        "lw": list(ctx.languages.values()),
        "pk": [str(k) for k in directors],
        "pw": list(directors.values()),
        "fk": list(friends),
        "fw": list(friends.values()),
        "sk": [cid for cid, _w in ctx.signals],
        "sw": [w for _cid, w in ctx.signals],
        "pc": ctx.plot.get("pos") or [],
        "nc": ctx.plot.get("neg") or [],
        "rc": ctx.rated.get("pos") or [],
        "rn": ctx.rated.get("neg") or [],
        "wc": ctx.watched.get("pos") or [],
        "wn": ctx.watched.get("neg") or [],
        "seen": _mkeys(ctx.seen),
        "planned": _mkeys(ctx.planned),
        "tk": list(ctx.taste),
        "tw": list(ctx.taste.values()),
        "tk_tv": list(_series_taste(ctx)),
        "tw_tv": list(_series_taste(ctx).values()),
        "has_genres": bool(ctx.genres),
        "has_decades": bool(ctx.decades),
        "has_languages": bool(ctx.languages),
        "new_since": (timezone.now() - timedelta(days=NEW_DAYS)).timestamp(),
        "animation_penalty": animation_penalty(
            ctx.animation_share, ANIMATION_USUAL, ANIMATION_PENALTY
        ),
        "anime_penalty": animation_penalty(ctx.anime_share, ANIME_USUAL, ANIME_PENALTY),
        **hot_params(
            getattr(ctx, "leave_out", ())
        ),  # a Context kept from before has none
        **taste_model.blend_params(ctx.user_id),
    }
    params["pop_share"] = pop_share(len(ctx.seen), params.pop("w_pop"))
    params["pop_share_tv"] = pop_share(len(ctx.seen), params.pop("w_pop_tv"))
    # The mix this time of day for the user's own rows; the check keeps the plain share
    params["kind_tv"] = kind_tv(ctx) if ctx.table else slot_kind_tv(ctx)
    params["pop_level_q"] = POP_LEVEL_Q
    params["pop_level_min"] = POP_LEVEL_MIN
    params["pop_over"] = POP_OVER
    params["near_beta"] = NEAR_BETA
    params["align_q"] = TYPE_ALIGN_Q
    params["kind_lean"] = KIND_LEAN
    table = store.table(
        ctx.table or f"scores_{int(ctx.user_id)}", ctx.stamp, _scores_sql(store), params
    )
    return store, table


# Series and films brought to one scale (SCORES_SQL "aligned"): each kind's best
# this share of what can be suggested lines up, then the user's own mix leans it
TYPE_ALIGN_Q = 0.99
KIND_LEAN = 16  # match points between all films and all series liked (half each way)


def _series_taste(ctx):
    """The taste series are scored with: their own when known, else the whole one."""
    return getattr(ctx, "taste_tv", None) or ctx.taste


# Films or series by the time of day: many watch series on weeknights and a film on
# Saturday. The share of series in what the user watched in this slot (weekday or
# weekend, day, evening or night) over the last SLOT_DAYS, pulled towards their
# overall share by SLOT_PRIOR watches' worth (calibrated, so it never runs away from it).
SLOT_DAYS = 120
SLOT_PRIOR = 8
SLOT_SECONDS = 6 * 60 * 60


def time_slot(moment=None):
    """("weekend" or "weekday", "day", "evening" or "night") of a local time."""
    local = timezone.localtime(moment or timezone.now())
    hour = local.hour
    part = "night" if hour < 6 or hour >= 23 else ("evening" if hour >= 17 else "day")
    weekend = local.weekday() >= 5 or (local.weekday() == 4 and part != "day")
    return ("weekend" if weekend else "weekday", part)


def slot_watches(user_id):
    """{slot: [films, series sittings]} of the last SLOT_DAYS (a series sitting: one show on one day)."""
    key = f"discover-slot-watches-{user_id}"
    found = cache.get(key)
    if found is not None:
        return found
    from app.models import Episode

    since = timezone.now() - timedelta(days=SLOT_DAYS)
    found = {}
    for end in Movie.objects.filter(user_id=user_id, end_date__gte=since).values_list(
        "end_date", flat=True
    ):
        found.setdefault("|".join(time_slot(end)), [0, 0])[0] += 1
    sittings = set()
    for show, end in Episode.objects.filter(
        related_season__related_tv__user_id=user_id,
        end_date__gte=since,
    ).values_list("related_season__related_tv_id", "end_date"):
        local = timezone.localtime(end)
        slot = "|".join(time_slot(end))
        if (show, local.date(), slot) not in sittings:
            sittings.add((show, local.date(), slot))
            found.setdefault(slot, [0, 0])[1] += 1
    cache.set(key, found, SLOT_SECONDS)
    return found


def slot_kind_tv(ctx, moment=None):
    """kind_tv for now: the user's mix in this time slot, shrunk to their overall one."""
    base = kind_tv(ctx)
    try:
        films, series = slot_watches(ctx.user_id).get(
            "|".join(time_slot(moment)), (0, 0)
        )
    except Exception:
        logger.info("Slot mix for %s failed", ctx.user_id, exc_info=True)
        return base
    return round((series + SLOT_PRIOR * base) / (films + series + SLOT_PRIOR), 3)


def kind_tv(ctx):
    """The share of series in what the user liked (films the rest), 0.5 when not known."""
    tv = ctx.media_share.get("tv", 0.0)
    movie = ctx.media_share.get("movie", 0.0)
    return tv / (tv + movie) if tv + movie > 0 else 0.5


# Wrestling shows read as "Action, Drama" and match many tastes: only for
# those who watch wrestling, and never more than WRESTLING_MAX in one row
WRESTLING = "^(WWE|AEW|NXT|IMPACT!)|Wrestl|Ultimate Fighter"
WRESTLING_MAX = 1


def is_wrestling(title):
    import re

    return bool(re.search(WRESTLING, title.title or "", re.IGNORECASE))


def watches_wrestling(ctx):
    """True when the user has watched any wrestling show (kept on the Context)."""
    found = getattr(ctx, "_wrestling", None)
    if found is None:
        found = False
        store, table = scores(ctx)
        if store is not None:
            found = bool(
                store.rows(
                    f"SELECT count(*) FROM {table} s JOIN c.titles t USING (idx) "
                    "WHERE s.seen AND regexp_matches(coalesce(t.title, ''), $pattern, 'i')",
                    {"pattern": WRESTLING},
                )[0][0]
            )
        with contextlib.suppress(AttributeError):
            ctx._wrestling = found
    return found


def wrestling_sql(ctx):
    """SQL on t that leaves wrestling out for users who never watch it (else true)."""
    if watches_wrestling(ctx):
        return "true"
    return f"NOT regexp_matches(coalesce(t.title, ''), '{WRESTLING}', 'i')"


def few_wrestling(found):
    """[(Title, match)] with at most WRESTLING_MAX wrestling shows, the best kept."""
    kept, wrestling = [], 0
    for entry in found:
        if is_wrestling(entry[0]):
            wrestling += 1
            if wrestling > WRESTLING_MAX:
                continue
        kept.append(entry)
    return kept


# Popularity for users with little history -----------------------------------------
POP_TOP = (
    400.0  # TMDB popularity that counts as fully known (most titles sit far below)
)
# The user's own popularity level (SCORES_SQL "plevel"): this share of what they watched
# of a kind is at most this well known; above it a title's popularity counts POP_OVER less
POP_LEVEL_Q = 0.8
POP_LEVEL_MIN = 15  # titles of a kind watched before the level is the user's own
POP_OVER = 1.2
NEAR_BETA = (
    0.15  # how much a neighbour's popularity damps it (power of 1 + TMDB popularity)
)
POP_LIGHT = (
    0.35  # share of the match that is popularity for a user who has watched nothing
)
TRUST_AT = 150  # titles watched at which the taste is trusted fully (the learned w_pop is left)
HOT_SECONDS = 60 * 60


def trust(watched):
    """0..1: how much a history of this many titles says (logarithmic: the first ones say most)."""
    return min(1.0, math.log1p(max(0, watched)) / math.log1p(TRUST_AT))


def pop_share(watched, learned):
    """The share of the match that is popularity: POP_LIGHT for a new user, the learned w_pop for a heavy one."""
    t = trust(watched)
    return round(POP_LIGHT * (1 - t) + learned * t, 4)


def hot_keys():
    """{mkey: 0..1} watched on SiloTrack this week, trending on TMDB today and on Trakt, best first."""
    on_silotrack, elsewhere = hot_parts()
    found = dict(on_silotrack)
    for key, value in elsewhere.items():
        found[key] = max(found.get(key, 0.0), value)
    return found


def hot_parts():
    """({mkey: 0..1} watched on SiloTrack this week, {mkey: 0..1} trending on TMDB today and on Trakt)."""
    found = cache.get("discover-hot-2")
    if found is not None:
        return found
    on_silotrack, elsewhere = {}, {}
    try:
        from integrations import silo_home

        rows = silo_home.popular(limit=40)
        for n, row in enumerate(rows):
            on_silotrack[f"{row['media_type']}:{row['media_id']}"] = round(
                1.0 - 0.5 * n / max(1, len(rows)), 3
            )
    except Exception:
        logger.info("Popular on SiloTrack for the scores failed", exc_info=True)
    # TMDB trending as the rows job fetched it today (never fetched from here)
    trending = cache.get(f"tmdb-trending-day-{timezone.localdate()}") or []
    for n, (media_type, tmdb_id) in enumerate(trending):
        key = f"{media_type}:{tmdb_id}"
        elsewhere[key] = max(
            elsewhere.get(key, 0.0), round(0.8 - 0.4 * n / max(1, len(trending)), 3)
        )
    # Trakt's trending and most watched this week (read by the Trakt task, never from here)
    from integrations import trakt

    charts = cache.get(trakt.CHARTS_KEY) or []
    for n, (media_type, tmdb_id) in enumerate(charts):
        key = f"{media_type}:{tmdb_id}"
        elsewhere[key] = max(
            elsewhere.get(key, 0.0), round(0.8 - 0.4 * n / max(1, len(charts)), 3)
        )
    found = (on_silotrack, elsewhere)
    cache.set("discover-hot-2", found, HOT_SECONDS)
    return found


def hot_params(leave_out=()):
    """The scores' "hot now" as SQL parameters.

    leave_out: (type, tmdb id) keys the taste model's check hides. What is
    watched on SiloTrack counts the user's own latest plays, and the hidden
    titles are just those: for them only TMDB's and Trakt's trending count.
    """
    found = hot_keys()
    if leave_out:
        _on_silotrack, elsewhere = hot_parts()
        for media_type, tmdb_id in leave_out:
            key = f"{media_type}:{tmdb_id}"
            if key in found:
                found = {**found, key: elsewhere.get(key, 0.0)}
    return {"hk": list(found), "hw": list(found.values()), "pop_top": POP_TOP}


HIDDEN_SQL = (
    "t.mkey NOT IN (SELECT unnest(strs($blocked))) "
    "AND t.idx NOT IN (SELECT idx FROM c.title_genres WHERE key IN (SELECT unnest(strs($never))))"
)


# Rows for a library page ("Film", "Serier") are worked out inside
# media_scope("movie"/"tv"): every scored_titles() query then keeps to that type
MEDIA_SCOPE = contextvars.ContextVar("media_scope", default=None)


@contextlib.contextmanager
def media_scope(media_type):
    """Keep the titles scored_titles() gives to films ("movie") or series ("tv")."""
    if media_type not in (None, "movie", "tv"):
        msg = f"Unknown media type {media_type!r}"
        raise ValueError(msg)
    token = MEDIA_SCOPE.set(media_type)
    try:
        yield
    finally:
        MEDIA_SCOPE.reset(token)


def _scope_sql():
    scope = MEDIA_SCOPE.get()
    return f" AND t.media_type = '{scope}'" if scope else ""


def never_genres(user):
    """Genre keys the user never wants suggested ("Aldrig vis mig")."""
    prefs = getattr(user, "discover_prefs", None) or {}
    return [g for g in prefs.get("never", []) if g in GENRES]


def _hidden_params(user, ctx):
    return {
        "user_id": user.id,
        "blocked": _mkeys(ctx.blocked),
        "never": never_genres(user),
    }


def scored_titles(
    user,
    ctx,
    where="true",
    params=None,
    order="s.exact DESC",
    limit=None,
    offset=0,
    with_sql="",
    join="",
):
    """[(Title, match)] of the user's Silo titles, from the scores table (as s).

    where may use t (c.titles) and s; titles marked Not interested, and of
    genres the user never wants shown, are left out.
    with_sql: a WITH clause the condition can use; join: more tables joined.
    """
    store, table = scores(ctx)
    if store is None:
        return []
    params = {**(params or {}), **_hidden_params(user, ctx)}
    fan = watches_wrestling(ctx)
    if not fan:
        where = f"({where}) AND {wrestling_sql(ctx)}"
    capped = fan and limit and not offset
    page = (
        f" LIMIT {int(limit) + (3 if capped else 0)} OFFSET {int(offset)}"
        if limit
        else ""
    )
    # Sort only the title numbers, then read the full titles of the page: sorting
    # thousands of titles with their overviews, cast and keywords is slow and
    # can run DuckDB out of memory. ORDER BY with LIMIT keeps only the best
    # rows while it reads (a window over every title would hold them all)
    picked = (
        "SELECT idx, match, row_number() OVER () AS rn FROM ("
        f"SELECT t.idx, s.match FROM c.titles t JOIN {table} s USING (idx) {join} "
        f"WHERE {silo_catalog.VISIBLE_SQL} AND {HIDDEN_SQL} AND ({where}){_scope_sql()} "
        f"ORDER BY {order}, t.content_id{page})"
    )
    sql = (
        f"{with_sql} SELECT {catalog_store.TITLE_COLUMNS}, p.match FROM ({picked}) p "
        "JOIN c.titles t USING (idx) ORDER BY p.rn"
    )
    found = [
        (catalog_store._as_title(row[:-1]), row[-1]) for row in store.rows(sql, params)
    ]
    # A wrestling fan still gets at most WRESTLING_MAX of them in a row
    return few_wrestling(found)[: int(limit)] if capped else found


def scored_count(user, ctx, where="true", params=None):
    """How many of the user's Silo titles scored_titles() would give without a limit."""
    store, table = scores(ctx)
    if store is None:
        return 0
    params = {**(params or {}), **_hidden_params(user, ctx)}
    sql = (
        f"SELECT count(*) FROM c.titles t JOIN {table} s USING (idx) "
        f"WHERE {silo_catalog.VISIBLE_SQL} AND {HIDDEN_SQL} AND ({where}){_scope_sql()}"
    )
    return store.rows(sql, params)[0][0]


def matches(ctx, content_ids):
    """{content id: (match, affinity, fit)} for these titles."""
    ids = sorted({c for c in content_ids if c})
    store, table = scores(ctx)
    if store is None or not ids:
        return {}
    return {
        row[0]: row[1:]
        for row in store.rows(
            f"SELECT t.content_id, s.match, s.aff, s.fit FROM c.titles t JOIN {table} s USING (idx) "
            "WHERE t.content_id IN (SELECT unnest(strs($ids)))",
            {"ids": ids},
        )
    }


def _unscored(title):
    # Before the catalog file has the title: its quality alone, as for a stranger
    return max(
        1, min(99, round((0.45 * quality(title) + 0.4 * 0.5 + 0.15 * 0.4) * 100 + 8))
    )


def match(title, ctx):
    """0..100: how much the user will probably like the title."""
    found = matches(ctx, [title.content_id]).get(title.content_id)
    return found[0] if found else _unscored(title)


@dataclass
class Card:
    """A title as discovery shows it."""

    title: object
    match: int
    friends_avg: float | None = None
    friends: list = field(default_factory=list)
    seen: bool = False
    planned: bool = False
    in_silo: bool = True
    extra: str = ""
    seeds: list = field(default_factory=list, repr=False)

    because_found: object = field(default=None, repr=False)
    because_done: bool = field(default=False, repr=False)

    def __setstate__(self, state):
        """Cards cached by an older version get the fields added since."""
        for f in fields(self):
            if f.name not in state:
                state[f.name] = (
                    f.default_factory() if f.default is MISSING else f.default
                )
        self.__dict__.update(state)

    @property
    def because(self):
        """The liked title this one is most like ("Fordi du kunne lide …"), or None."""
        if not self.because_done:
            self.because_done = True
            if self.seeds and not self.seen and self.match >= REASON_FROM:
                self.because_found = taste_model.reason(
                    self.seeds, self.title.content_id
                )
        return self.because_found

    @property
    def friends_line(self):
        """'Anna og Bo: 8,5' style text, or empty."""
        if not self.friends:
            return ""
        names = self.friends[:2]
        more = len(self.friends) - len(names)
        text = ", ".join(names)
        if more:
            text += f" +{more}"
        return text


def card(title, ctx, extra=""):
    """A discovery card for one of the user's Silo titles."""
    return cards([title], ctx, extra)[0]


def cards(titles, ctx, extra="", known=None):
    """Discovery cards for the user's Silo titles, worked out together.

    known: {content id: match} already looked up.
    """
    titles = list(titles)
    found = dict(known or {})
    missing = [t.content_id for t in titles if t.content_id not in found]
    if missing:
        found.update({cid: m[0] for cid, m in matches(ctx, missing).items()})
    result = []
    for title in titles:
        key = (title.media_type, title.tmdb_id)
        avg, names = friends_score(title, ctx)
        result.append(
            Card(
                title=title,
                match=found.get(title.content_id) or _unscored(title),
                friends_avg=round(avg, 1) if avg else None,
                friends=names,
                seen=key in ctx.seen,
                planned=key in ctx.planned,
                extra=extra,
                seeds=ctx.seeds,
            ),
        )
    # "Fordi du kunne lide …" for all of them in one look
    asking = [c for c in result if ctx.seeds and not c.seen and c.match >= REASON_FROM]
    if asking:
        reasons = taste_model.reasons(ctx.seeds, [c.title.content_id for c in asking])
        for found_card in asking:
            found_card.because_found = reasons.get(found_card.title.content_id)
            found_card.because_done = True
    return result


# Filters ---------------------------------------------------------------------------


@dataclass
class Filters:
    """The filters of the Opdag page, read from its address."""

    type: str = ""
    genre: str = ""
    decade: int | None = None
    length: str = ""
    lang: str = ""
    country: str = ""
    friends: bool = False
    seen: bool = False
    sort: str = "match"
    where: str = "silo"
    page: int = 1
    everything: bool = False
    preset: str = ""  # a key of PRESETS
    theme: str = ""  # a key of THEMES
    mood: str = (
        ""  # a mood search in the user's own words (app.mood_search), filters taken out
    )
    asked: str = ""  # the mood search as written, when filters were taken out of it
    understood: tuple = ()  # the filters read from it ("decade", "lang", ...)
    extra_genres: tuple = ()  # additional ANDed genres from hybrid subgenres ("rom-com", "sci-fi horror")
    exclude_genres: tuple = ()  # negated genres ("uden gys", "no romance")
    exclude_words: tuple = ()  # negated plot/keyword words ("without violence")
    seed_title: str = ""  # display title of a resolved seed anchor ("som Severance")
    seed_id: str = ""  # content_id of the resolved seed anchor
    year_min: int | None = None
    year_max: int | None = None
    max_minutes: int | None = None
    min_rating: float | None = None
    obscurity: str = ""  # "", "hidden", or "mainstream"

    @classmethod
    def from_query(cls, query):
        """Read the filters, ignoring anything unknown."""
        decade = query.get("decade", "")
        page = query.get("page", "1")
        sort = query.get("sort", "match")
        return cls(
            type=query.get("type") if query.get("type") in ("movie", "tv") else "",
            genre=query.get("genre") if query.get("genre") in GENRES else "",
            decade=int(decade)
            if decade.isdigit() and 1900 <= int(decade) <= 2100
            else None,
            length=query.get("length") if query.get("length") in LENGTHS else "",
            lang=query.get("lang") if query.get("lang") in LANGUAGES else "",
            country=(query.get("country") or "").upper()[:2],
            friends=query.get("friends") == "1",
            seen=query.get("seen") == "1",
            sort=sort if sort in SORTS else "match",
            where="missing" if query.get("where") == "missing" else "silo",
            page=max(1, min(50, int(page))) if page.isdigit() else 1,
            everything=query.get("all") == "1",
            preset=query.get("vis") if query.get("vis") in PRESETS else "",
            theme=query.get("tema") if query.get("tema") in THEMES else "",
            mood=_clean_mood(query.get("stemning")),
        )._understood()

    def _understood(self):
        """Filters said in the mood search ("kort dansk krimi fra 90'erne") become filters.

        Filters picked in the sheet win; the words left are what the plots are
        compared with. The box keeps what the user wrote (asked).
        """
        if not self.mood:
            return self
        from app import mood_search

        found = mood_search.understand(self.mood)
        taken = []
        for name in ("type", "decade", "length", "lang", "country", "genre"):
            if found[name] and not getattr(self, name):
                setattr(self, name, found[name])
                taken.append(name)
        if found["extra_genres"]:
            extras = tuple(
                g for g in found["extra_genres"] if g in GENRES and g != self.genre
            )
            if extras:
                self.extra_genres = extras
                taken.append("extra_genres")
        if found["exclude_genres"]:
            excl_g = tuple(g for g in found["exclude_genres"] if g in GENRES)
            if excl_g:
                self.exclude_genres = excl_g
                taken.append("exclude_genres")
        if found["exclude_words"]:
            self.exclude_words = tuple(found["exclude_words"])
            taken.append("exclude_words")
        if found["year_min"] is not None:
            self.year_min = found["year_min"]
            taken.append("year_min")
        if found["year_max"] is not None:
            self.year_max = found["year_max"]
            taken.append("year_max")
        if found["max_minutes"] is not None:
            self.max_minutes = found["max_minutes"]
            taken.append("max_minutes")
        if found["min_rating"] is not None:
            self.min_rating = found["min_rating"]
            taken.append("min_rating")
        if found["obscurity"]:
            self.obscurity = found["obscurity"]
            taken.append("obscurity")
        rest = found["rest"]
        if found["seed_title"]:
            resolved = mood_search.resolve_seed(
                found["seed_title"], media_type=self.type
            )
            if resolved is not None:
                self.seed_id, self.seed_title, _idx = resolved
                taken.append("seed_title")
            else:
                rest = f"{found['seed_title']} {rest}".strip()
        if taken:
            self.asked, self.mood, self.understood = self.mood, rest, tuple(taken)
        return self

    @property
    def understood_labels(self):
        """What the mood search was read as, for the note under the box."""
        labels = []
        year_range_emitted = False
        for name in self.understood:
            if name == "type":
                labels.append(_("Film") if self.type == "movie" else _("Serier"))
            elif name == "decade":
                labels.append(f"{self.decade}'erne")
            elif name == "length":
                labels.append(LENGTHS[self.length][0])
            elif name == "lang":
                labels.append(LANGUAGES[self.lang])
            elif name == "country":
                labels.append(COUNTRY_NAMES.get(self.country, self.country))
            elif name == "genre":
                labels.append(GENRES[self.genre][0])
            elif name == "extra_genres":
                for g in self.extra_genres:
                    labels.append(GENRES[g][0])
            elif name == "exclude_genres":
                for g in self.exclude_genres:
                    labels.append(f"{_('Uden')} {str(GENRES[g][0]).lower()}")
            elif name == "exclude_words":
                for w in self.exclude_words:
                    labels.append(f"{_('Uden')} {w}")
            elif name == "seed_title" and self.seed_title:
                labels.append(f"{_('Ligner')} {self.seed_title}")
            elif name in ("year_min", "year_max"):
                if year_range_emitted:
                    continue
                if self.year_min is not None and self.year_max is not None:
                    labels.append(f"{self.year_min}–{self.year_max}")
                    year_range_emitted = True
                elif self.year_min is not None:
                    labels.append(f"{_('Efter')} {self.year_min}")
                elif self.year_max is not None:
                    labels.append(f"{_('Før')} {self.year_max}")
            elif name == "max_minutes" and self.max_minutes is not None:
                labels.append(f"{_('Under')} {self.max_minutes} min")
            elif name == "min_rating" and self.min_rating is not None:
                labels.append(f"{_('Mindst')} {self.min_rating:g}")
            elif name == "obscurity":
                labels.append(
                    _("Skjulte perler") if self.obscurity == "hidden" else _("Populære")
                )
        return labels

    @property
    def active(self):
        """Whether anything is filtered (the page then shows results only)."""
        return any(
            (
                self.type,
                self.genre,
                self.decade,
                self.length,
                self.lang,
                self.country,
                self.friends,
                self.seen,
                self.where != "silo",
                self.sort != "match",
                self.everything,
                self.preset,
                self.theme,
                self.mood,
                self.extra_genres,
                self.exclude_genres,
                self.exclude_words,
                self.seed_id,
                self.year_min,
                self.year_max,
                self.max_minutes,
                self.min_rating,
                self.obscurity,
            ),
        )

    def query(self, **change):
        """The address query for these filters with some changed."""
        values = {
            "type": self.type,
            "genre": self.genre,
            "decade": self.decade or "",
            "length": self.length,
            "lang": self.lang,
            "country": self.country,
            "friends": "1" if self.friends else "",
            "seen": "1" if self.seen else "",
            "sort": "" if self.sort == "match" else self.sort,
            "where": "" if self.where == "silo" else self.where,
            "all": "1" if self.everything else "",
            "vis": self.preset,
            "tema": self.theme,
            "stemning": self.asked or self.mood,
        }
        for (
            name
        ) in self.understood:  # read from the words again, not fixed in the address
            if name in values:
                values[name] = ""
        values.update(change)
        from urllib.parse import urlencode

        return urlencode(
            {k: v for k, v in values.items() if v not in ("", None, False)}
        )

    def cache_part(self):
        """These filters as text, for cache keys."""
        return self.query(page=self.page)


def _where(filters, *, plan=None):
    """(SQL condition on t and s, params) for the filters."""
    parts, params = ["t.image <> ''"], {}
    if not filters.seen:
        parts.append("NOT s.seen")
    if filters.type:
        parts.append("t.media_type = $type")
        params["type"] = filters.type
    if filters.genre:
        parts.append("t.idx IN (SELECT idx FROM c.title_genres WHERE key = $genre)")
        params["genre"] = filters.genre
    for n, extra_genre in enumerate(filters.extra_genres):
        key = f"extra_g{n}"
        parts.append(f"t.idx IN (SELECT idx FROM c.title_genres WHERE key = ${key})")
        params[key] = extra_genre
    if filters.exclude_genres:
        parts.append(
            "t.idx NOT IN (SELECT idx FROM c.title_genres WHERE key IN (SELECT unnest(strs($excl_genres))))"
        )
        params["excl_genres"] = list(filters.exclude_genres)
    if filters.exclude_words:
        from app import mood_search

        excl_sql = mood_search.exclude_words_where(filters.exclude_words, params)
        if excl_sql:
            parts.append(f"({excl_sql})")
    if filters.decade:
        parts.append("(t.year // 10) * 10 = $decade")
        params["decade"] = filters.decade
    if filters.year_min is not None:
        parts.append("coalesce(t.year, 0) >= $year_min")
        params["year_min"] = filters.year_min
    if filters.year_max is not None:
        parts.append("coalesce(t.year, 9999) <= $year_max")
        params["year_max"] = filters.year_max
    if filters.length:
        _label, movie_min, movie_max, ep_min, ep_max = LENGTHS[filters.length]
        parts.append(
            "coalesce(t.runtime, 0) > 0 AND CASE WHEN t.media_type = 'movie' "
            "THEN t.runtime >= $movie_min AND t.runtime < $movie_max "
            "ELSE t.runtime >= $ep_min AND t.runtime < $ep_max END",
        )
        params.update(
            movie_min=movie_min, movie_max=movie_max, ep_min=ep_min, ep_max=ep_max
        )
    if filters.max_minutes is not None:
        parts.append("coalesce(t.runtime, 0) > 0 AND t.runtime <= $max_minutes")
        params["max_minutes"] = filters.max_minutes
    if filters.min_rating is not None:
        parts.append("coalesce(t.rating, 0) >= $min_rating")
        params["min_rating"] = filters.min_rating
    if filters.lang == "nordic":
        parts.append("t.language IN (SELECT unnest(strs($nordic)))")
        params["nordic"] = list(NORDIC)
    elif filters.lang:
        parts.append("t.language = $lang")
        params["lang"] = filters.lang
    if filters.country:
        parts.append("list_contains(t.countries, $country)")
        params["country"] = filters.country
    if filters.friends:
        parts.append("coalesce(s.friends_avg, 0) >= 7")
    if filters.preset:
        parts.append(f"({preset_where(filters.preset)})")
    if filters.seed_id:
        parts.append("t.content_id <> $seed_id")
        params["seed_id"] = filters.seed_id
    if filters.mood or filters.seed_id:
        if plan is None:
            plan = mood_plan(
                filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity
            )
        parts.append(f"({plan['where']})")
        params.update(plan["params"])
    if filters.theme in THEME_WHERE:
        where, theme_params = THEME_WHERE[filters.theme]()
        parts.append(where)
        params.update(theme_params)
    elif filters.theme:
        parts.append(THEME_SQL)
        params["theme_words"] = list(THEMES[filters.theme][1])
    return " AND ".join(parts), params


THEME_SQL = (
    "list_has_any(list_transform(t.keywords, lambda x: lower(x)), strs($theme_words))"
)

# Christmas: TMDB puts "christmas" on any film with a Christmas scene (Little
# Women, Eyes Wide Shut), so one keyword is not enough. A title that says so
# counts; otherwise a few Christmas signals must come together: a strong
# keyword counts 2, a weak one 1, "christmas" with "holiday" 1 more, and the
# overview mentioning Christmas 2. Three or more is a Christmas title.
CHRISTMAS_TITLE = (
    r"christmas|xmas|x-mas|\bsanta\b|grinch|krampus|\bnavidad\b|\bnatale\b|weihnacht|\bkerstmis\b|"
    r"\bno[eë]l\b|\bjul\b|\bjule(n|ns|kalender|aften|dag|stjerne\w*|mand\w*|tr[æa]\w*|"
    r"hjerte\w*|gave\w*|[øo]nske\w*|eventyr\w*|fest\w*|ferie\w*)?\b|\bnisse\w*"
)
CHRISTMAS_STRONG = (
    "santa claus",
    "christmas eve",
    "christmas tree",
    "christmas spirit",
    "christmas music",
    "christmas carol",
    "christmas carols",
    "christmas romance",
    "christmas movie",
    "christmas gift",
    "christmas present",
    "christmas morning",
    "christmas lights",
    "christmas holiday",
    "christmas special",
    "christmas comedy",
    "christmas village",
    "saving christmas",
    "father christmas",
    "mrs. claus",
    "north pole",
    "elves",
    "santa's elves",
    "reindeer",
    "advent calendar",
    "nativity",
    "grinch",
    "krampus",
    "xmas",
    "nisse",
    "jul",
    "julekalender",
)
CHRISTMAS_WEAK = (
    "christmas",
    "holiday",
    "holiday season",
    "christmas party",
    "christmas horror",
    "santa hat",
)
CHRISTMAS_SQL = (
    "((regexp_matches(lower(t.title), $xmas_title) AND NOT regexp_matches(lower(t.title), $xmas_not)) OR ("
    "2 * len(list_intersect(list_transform(t.keywords, lambda x: lower(x)), strs($xmas_strong)))"
    " + len(list_intersect(list_transform(t.keywords, lambda x: lower(x)), strs($xmas_weak)))"
    " + CASE WHEN list_contains(list_transform(t.keywords, lambda x: lower(x)), 'christmas')"
    " AND list_has_any(list_transform(t.keywords, lambda x: lower(x)), ['holiday', 'holiday season'])"
    " THEN 1 ELSE 0 END"
    " + CASE WHEN regexp_matches(lower(coalesce(t.overview, '')), 'christmas|\\bjul(en|eaften)?\\b')"
    " THEN 2 ELSE 0 END) >= 3)"
)
CHRISTMAS_PARAMS = {
    "xmas_title": CHRISTMAS_TITLE,
    # Places and names, not Santa Claus
    "xmas_not": r"santa (clarita|fe|monica|barbara|cruz|maria|ana|rosa|teresa|evita|lucia|marta|sangre)\b",
    "xmas_strong": list(CHRISTMAS_STRONG),
    "xmas_weak": list(CHRISTMAS_WEAK),
}


def christmas_where():
    """(SQL over t, params): whether a title is about Christmas.

    The check reads every title's keywords and plot, seconds for the whole
    catalog, so it is made once per catalog file and then only looked up.
    """
    store = catalog_store.get()
    if store is None:
        return CHRISTMAS_SQL, CHRISTMAS_PARAMS
    sql = f"SELECT t.idx FROM c.titles t WHERE {CHRISTMAS_SQL}"
    if store.has_table("title_tags"):
        # Plots very close to "a Christmas story" (integrations.tags) count too
        sql += " UNION SELECT idx FROM c.title_tags WHERE tag = 'jul' AND keep"
    name = store.fixed("christmas_titles", sql, CHRISTMAS_PARAMS)
    return f"t.idx IN (SELECT idx FROM {name})", {}


# Themes whose titles need more than one keyword in common
THEME_WHERE = {"jul": christmas_where}


def _clean_mood(text):
    from app import mood_search

    return mood_search.clean(text)


_MOOD_PLANS_LOCK = threading.Lock()
_MOOD_PLANS: OrderedDict = OrderedDict()


def mood_plan(text, *, seed_id="", obscurity=""):
    """app.mood_search.plan(), kept a minute: the count and the page ask for the same search."""
    import time

    from app import mood_search

    store = catalog_store.get()
    key = (
        text,
        seed_id,
        obscurity,
        store.name if store else None,
        int(time.time() // 60),
    )
    with _MOOD_PLANS_LOCK:
        found = _MOOD_PLANS.get(key)
        if found is not None:
            _MOOD_PLANS.move_to_end(key)
            return found
    found = mood_search.plan(text, seed_id=seed_id, obscurity=obscurity)
    with _MOOD_PLANS_LOCK:
        _MOOD_PLANS[key] = found
        _MOOD_PLANS.move_to_end(key)
        while len(_MOOD_PLANS) > 200:
            _MOOD_PLANS.popitem(last=False)
    return found


def order_of(filters, *, plan=None):
    """The ORDER BY of the filters' results."""
    if (filters.mood or filters.seed_id) and filters.sort == "match":
        if plan is None:
            plan = mood_plan(
                filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity
            )
        return plan["order"]
    if filters.obscurity == "hidden" and filters.sort == "match":
        return (
            "s.exact * 0.5 + 60 * (1.0 - least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(10001)))"
            " * greatest(0.5, coalesce(t.quality, 0.5)) DESC, coalesce(t.vote_count, 0) ASC"
        )
    if filters.obscurity == "mainstream" and filters.sort == "match":
        return (
            "s.exact + 15 * least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(10001)) DESC, "
            "t.popularity DESC"
        )
    if (
        filters.sort == "match"
        and filters.preset
        and PRESETS[filters.preset].get("order")
    ):
        return PRESETS[filters.preset]["order"]
    return ORDERS[filters.sort]


# Now: a small nudge for what suits the moment (in match points / 100), so the
# rows lean towards shorter films on a weeknight, family films on a Friday
# evening and the season's own titles, without leaving the user's taste
MOMENT_LIFT = 0.04


def _tagged(tags):
    """SQL on t: the title has one of these tags (False when the catalog has none)."""
    if not _tags.available():
        return "false"
    listed = ", ".join(f"'{tag}'" for tag in tags if tag in _tags.TAGS)
    return f"t.idx IN (SELECT idx FROM c.title_tags WHERE keep AND tag IN ({listed}))"


LIGHT_TAGS = ("hyggelig", "feelgood", "sjov")
HEAVY_TAGS = ("moerk", "barsk", "krig", "melankolsk")


def moment(ctx=None, now=None):
    """(SQL over t giving 0..MOMENT_LIFT, params, label) for the time it is now.

    label is a short key for what is nudged ("weeknight", "friday",
    "weekend", "late", "christmas", "october") or "" when nothing is. The
    nudge is small next to the taste (a few match points): the same titles,
    in a slightly different order for the evening it is.
    """
    now = timezone.localtime(now) if now else timezone.localtime()
    weekday, hour, month = now.weekday(), now.hour, now.month
    parts, params, labels = [], {}, []
    if month == 12:
        christmas, christmas_params = christmas_where()
        parts.append(f"CASE WHEN {christmas} THEN {MOMENT_LIFT} ELSE 0 END")
        params |= christmas_params
        labels.append("christmas")
    elif month == 10 and ctx is not None and (ctx.genres or {}).get("horror", 0) > 0:
        parts.append(
            f"CASE WHEN list_contains(t.genres, 'Horror') THEN {MOMENT_LIFT * 0.75} ELSE 0 END"
        )
        labels.append("october")
    light, heavy = _tagged(LIGHT_TAGS), _tagged(HEAVY_TAGS)
    if hour >= 23 or hour < 4:
        parts.append(
            f"CASE WHEN {_tagged(('nervepirrende', 'gaadefuld', 'uhygge'))} THEN {MOMENT_LIFT * 0.5} "
            f"WHEN t.media_type = 'movie' AND t.runtime >= 150 THEN {-MOMENT_LIFT * 0.5} ELSE 0 END",
        )
        labels.append("late")
    elif (weekday == 4 and hour >= 16) or (weekday == 5 and hour < 14):
        parts.append(
            f"CASE WHEN ({light} OR list_has_any(t.genres, ['Family', 'Comedy'])) "
            f"AND NOT list_contains(t.genres, 'Horror') THEN {MOMENT_LIFT * 0.75} ELSE 0 END",
        )
        labels.append("friday")
    elif (weekday == 5 and 14 <= hour < 23) or (weekday == 6 and 10 <= hour < 17):
        parts.append(
            f"CASE WHEN t.media_type = 'movie' AND coalesce(t.runtime, 0) >= 90 THEN {MOMENT_LIFT * 0.6} ELSE 0 END",
        )
        labels.append("weekend")
    elif weekday in (6, 0, 1, 2, 3) and 17 <= hour < 23:
        parts.append(
            f"CASE WHEN t.media_type = 'movie' AND coalesce(t.runtime, 0) BETWEEN 1 AND 105 THEN {MOMENT_LIFT * 0.6} "
            f"WHEN t.media_type = 'movie' AND t.runtime >= 150 THEN {-MOMENT_LIFT * 0.6} ELSE 0 END"
            f" + CASE WHEN {light} THEN {MOMENT_LIFT * 0.4} WHEN {heavy} THEN {-MOMENT_LIFT * 0.3} ELSE 0 END",
        )
        labels.append("weeknight")
    if not parts:
        return "0", {}, ""
    return f"least({MOMENT_LIFT * 1.5}, {' + '.join(parts)})", params, "+".join(labels)


ORDERS = {
    "rating": "t.quality DESC, t.vote_count DESC",
    "new": "t.added_at DESC NULLS LAST",
    "year": "coalesce(t.year, 0) DESC, t.popularity DESC",
    "random": "hash(t.content_id || $seed)",
    "match": "s.exact DESC, t.popularity DESC",
}


def results(user, filters):
    """(cards on this page, how many in all) for the user's Silo titles."""
    ctx = context(user)
    plan = (
        mood_plan(filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity)
        if (filters.mood or filters.seed_id)
        else None
    )
    where, params = _where(filters, plan=plan)
    total = scored_count(user, ctx, where, params)
    title_params = dict(params)
    if filters.sort == "random":
        title_params["seed"] = f"{user.id}-{timezone.localdate()}"
    use_plan_join = plan is not None and filters.sort == "match"
    join = plan["join"] if use_plan_join else ""
    if use_plan_join and plan.get("join_params"):
        title_params.update(plan["join_params"])
    found = scored_titles(
        user,
        ctx,
        where,
        title_params,
        order=order_of(filters, plan=plan),
        limit=PAGE_SIZE,
        offset=(filters.page - 1) * PAGE_SIZE,
        join=join,
    )
    return cards(
        [t for t, _m in found], ctx, known={t.content_id: m for t, m in found}
    ), total


def surprise(user, filters, skip=()):
    """One title for tonight from the filters, good matches more likely."""
    ctx = context(user)
    where, params = _where(filters)
    if skip:
        where += " AND t.content_id NOT IN (SELECT unnest(strs($skip)))"
        params["skip"] = [str(c) for c in skip]
    pool = scored_titles(user, ctx, where, params, limit=60)
    if not pool:
        return None
    weights = [max(1, m - 40) ** 2 for _t, m in pool]
    title, found = random.choices(pool, weights=weights, k=1)[0]
    return cards([title], ctx, known={title.content_id: found})[0]


# Not in Silo -----------------------------------------------------------------------


def missing(user, filters):
    """(cards, total) of TMDB titles not in the user's Silo, to request."""
    from app import people
    from app.providers import services, tmdb

    ctx = context(user)
    kind = filters.type or "movie"
    params = {
        "sort_by": "vote_average.desc"
        if filters.sort == "rating"
        else "popularity.desc",
        "vote_count.gte": 150,
        "page": filters.page,
    }
    if filters.genre:
        genre_id = GENRES[filters.genre][2 if kind == "movie" else 3]
        if genre_id is None:
            return [], 0
        params["with_genres"] = genre_id
    if filters.decade:
        field_name = "primary_release_date" if kind == "movie" else "first_air_date"
        params[f"{field_name}.gte"] = f"{filters.decade}-01-01"
        params[f"{field_name}.lte"] = f"{filters.decade + 9}-12-31"
    if filters.lang == "da":
        params["with_original_language"] = "da"
    elif filters.lang == "nordic":
        params["with_original_language"] = "|".join(("da", *NORDIC))
    elif filters.lang == "en":
        params["with_original_language"] = "en"
    if filters.country:
        params["with_origin_country"] = filters.country
    if filters.sort == "year":
        params["sort_by"] = (
            "primary_release_date.desc" if kind == "movie" else "first_air_date.desc"
        )
    key = f"tmdb-discover-{kind}-{sorted(params.items())}"
    answer = cache.get(key)
    if answer is None:
        try:
            answer = services.api_request(
                "tmdb",
                "GET",
                f"{tmdb.base_url}/discover/{kind}",
                params={**tmdb.base_params, **params},
            )
        except Exception as error:  # noqa: BLE001
            logger.info("TMDB discover: %s", error)
            return [], 0
        cache.set(key, answer, 6 * 60 * 60)
    cards = []
    entries = answer.get("results") or []
    in_silo = silo_catalog.find_many(user, [(kind, str(e["id"])) for e in entries])
    for entry in entries:
        tmdb_id = str(entry["id"])
        if (kind, tmdb_id) in ctx.blocked or (kind, tmdb_id) in in_silo:
            continue
        if not filters.seen and (kind, tmdb_id) in ctx.seen:
            continue
        credit = people._credit({**entry, "media_type": kind}, "")
        cards.append(credit)
    return cards, int(answer.get("total_results") or 0)


# Rows -------------------------------------------------------------------------------


def taste_profile(user):
    """The user's taste for the "Din smag" box, strongest first."""
    from django.utils.translation import gettext as gettext_now

    ctx = context(user)

    def top(weights, limit, label):
        best = sorted(
            ((k, v) for k, v in weights.items() if v > 0.15),
            key=lambda kv: kv[1],
            reverse=True,
        )[:limit]
        return [
            {"key": k, "label": label(k), "strength": round(v * 100)} for k, v in best
        ]

    directors = sorted(
        (
            (pid, name, weight, count)
            for pid, (name, weight, count) in ctx.directors.items()
            if count >= 2 and weight > 0
        ),
        key=lambda d: d[2],
        reverse=True,
    )[:6]
    language_labels = {"da": gettext_now("Dansk"), "en": gettext_now("Engelsk")}
    return {
        "ready": ctx.weight_total >= 3,
        "genres": top(ctx.genres, 6, lambda k: str(GENRES[k][0])),
        "decades": top(ctx.decades, 4, lambda k: f"{k}'erne"),
        "languages": top(
            {
                k: v
                for k, v in ctx.languages.items()
                if k in ("da", "en") or k in NORDIC
            },
            3,
            lambda k: language_labels.get(k) or str(LANGUAGES["nordic"]),
        ),
        "countries": top(ctx.countries, 4, lambda k: str(COUNTRY_NAMES.get(k, k))),
        "directors": [
            {"id": pid, "name": name, "count": count}
            for pid, name, _w, count in directors
        ],
    }


def _top_rows(period):
    year = timezone.localdate().year
    found = []
    for model, media_type in ((Movie, "movie"), (TV, "tv")):
        rows = model.objects.filter(item__source="tmdb", score__isnull=False)
        if period == "year":
            rows = rows.filter(end_date__year=year)
        found += [
            (
                media_type,
                str(row["item__media_id"]),
                row["item__title"],
                row["item__image"],
                float(row["avg"]),
                row["n"],
            )
            for row in rows.values("item__media_id", "item__title", "item__image")
            .annotate(avg=Avg("score"), n=Count("user", distinct=True))
            .filter(n__gte=TOP_MIN_VOTES[period])
        ]
    if not found:
        return []
    mean = sum(r[4] * r[5] for r in found) / sum(r[5] for r in found)
    prior = 2
    ranked = sorted(
        found,
        key=lambda r: (r[4] * r[5] + mean * prior) / (r[5] + prior),
        reverse=True,
    )
    return ranked[:40]


def silotrack_top(user, period="all", limit=20):
    """SiloTrack's best rated titles: [{...}] with average and votes."""
    from app import people

    key = f"discover-top-{period}-{timezone.localdate().year}"
    rows = cache.get(key)
    if rows is None:
        rows = _top_rows(period)
        cache.set(key, rows, TOP_SECONDS)
    ctx = context(user)
    result = []
    in_silo = silo_catalog.find_many(user, [(r[0], r[1]) for r in rows])
    for media_type, tmdb_id, title, image, avg, votes in rows:
        if (media_type, tmdb_id) in ctx.blocked:
            continue
        found = in_silo.get((media_type, tmdb_id))
        result.append(
            {
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "title": title,
                "image": (found.image if found and found.image else image),
                "avg": round(avg, 1),
                "votes": votes,
                "url": people.title_url(media_type, tmdb_id, title),
                "silo": found,
                "seen": (media_type, tmdb_id) in ctx.seen,
                "mine": ctx.scores.get((media_type, tmdb_id)),
            },
        )
        if len(result) == limit:
            break
    return result


def friends_favourites(user, limit=20):
    """Titles friends rated well that the user has not seen, best first."""
    from app import people

    ctx = context(user)
    found = []
    for (media_type, tmdb_id), scores in ctx.friends.items():
        good = [(name, score) for name, score in scores if score >= FRIEND_GOOD]
        if (
            not good
            or (media_type, tmdb_id) in ctx.seen
            or (media_type, tmdb_id) in ctx.blocked
        ):
            continue
        found.append((media_type, tmdb_id, good))
    found.sort(
        key=lambda f: (len(f[2]), sum(s for _n, s in f[2]) / len(f[2])), reverse=True
    )
    titles = {
        (m, t): title
        for m, t, title in _item_titles([(m, t) for m, t, _g in found[: limit * 2]])
    }
    result = []
    in_silo = silo_catalog.find_many(user, list(titles))
    for media_type, tmdb_id, good in found:
        item = titles.get((media_type, tmdb_id))
        if item is None:
            continue
        silo_title = in_silo.get((media_type, tmdb_id))
        result.append(
            {
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "title": item[0],
                "image": (
                    silo_title.image if silo_title and silo_title.image else item[1]
                ),
                "url": people.title_url(media_type, tmdb_id, item[0]),
                "avg": round(sum(s for _n, s in good) / len(good), 1),
                "names": [n for n, _s in good],
                "silo": silo_title,
            },
        )
        if len(result) == limit:
            break
    return result


def _item_titles(keys):
    from app.models import Item

    by_type = defaultdict(list)
    for media_type, tmdb_id in keys:
        by_type[media_type].append(tmdb_id)
    for media_type, ids in by_type.items():
        for media_id, title, image in Item.objects.filter(
            source="tmdb",
            media_type=media_type,
            media_id__in=ids,
        ).values_list("media_id", "title", "image"):
            yield media_type, str(media_id), (title, image)


GEM_MAX_VOTES = 4000  # TMDB votes; above this a film is well known, not hidden
GEM_MAX_VOTES_TV = 1500


def hidden_gems(user, limit=18):
    """Well rated titles in the user's Silo that hardly anyone here watched."""
    ctx = context(user)
    watched = [f"{m}:{t}" for (m, t), n in _silotrack_watch_counts().items() if n > 1]
    found = scored_titles(
        user,
        ctx,
        "NOT s.seen AND NOT s.planned AND t.rating >= 7.2 AND t.vote_count >= 150 "
        # hidden: not something nearly everyone has heard of (Coco, Your Name)
        f"AND t.vote_count <= CASE WHEN t.media_type = 'tv' THEN {GEM_MAX_VOTES_TV} ELSE {GEM_MAX_VOTES} END "
        "AND t.mkey NOT IN (SELECT unnest(strs($watched)))",
        {"watched": watched},
        order="t.quality * 2 + (s.aff + 1) / 2 - least(t.popularity, 80) / 160 DESC",
        limit=max(60, limit * 2),
    )
    # A new handful each day
    random.Random(f"{user.id}-{timezone.localdate()}").shuffle(found)
    found = found[:limit]
    return cards([t for t, _m in found], ctx, known={t.content_id: m for t, m in found})


def _silotrack_watch_counts():
    key = "discover-watch-counts"
    found = cache.get(key)
    if found is None:
        found = {}
        for model, media_type in ((Movie, "movie"), (TV, "tv")):
            for media_id, n in (
                model.objects.filter(item__source="tmdb")
                .exclude(status=Status.PLANNING.value)
                .values_list("item__media_id")
                .annotate(n=Count("user", distinct=True))
            ):
                found[(media_type, str(media_id))] = n
        cache.set(key, found, TOP_SECONDS)
    return found


# Collections -------------------------------------------------------------------------


COLLECTIONS_SECONDS = 6 * 60 * 60


def _collections_key(user):
    return stats_cache.key(user, "discover-collections")


def collections_in_progress(user):
    """Film collections the user has started, or None while being worked out."""
    return cache.get(_collections_key(user))


def build_collections(user, limit=12):
    """Work out and keep the collections the user is part way through."""
    from app import people

    ctx = context(user)
    index = silo_catalog.lookup_many(k for k in ctx.seen if k[0] == "movie")
    collection_ids = []
    for media_type, tmdb_id in sorted(ctx.seen):
        title = index.get((media_type, tmdb_id))
        if (
            media_type == "movie"
            and title
            and title.collection_id
            and title.collection_id not in collection_ids
        ):
            collection_ids.append(title.collection_id)
    found_collections = []
    today = timezone.localdate().isoformat()
    for collection_id in collection_ids:
        found = people.collection(collection_id)
        if not found or len(found["parts"]) < 2:
            continue
        parts = [p for p in found["parts"] if p["year"] and str(p["year"]) <= today[:4]]
        seen = [p for p in parts if ("movie", p["tmdb_id"]) in ctx.seen]
        if not seen or len(seen) == len(parts):
            continue
        upcoming = next(
            (
                p
                for p in parts
                if ("movie", p["tmdb_id"]) not in ctx.seen
                and ("movie", p["tmdb_id"]) not in ctx.blocked
            ),
            None,
        )
        if upcoming is None:
            continue
        found_collections.append((found, parts, seen, upcoming))
    in_silo = silo_catalog.find_many(
        user, [("movie", f[3]["tmdb_id"]) for f in found_collections]
    )
    rows = []
    for found, parts, seen, upcoming in found_collections:
        silo_title = in_silo.get(("movie", str(upcoming["tmdb_id"])))
        rows.append(
            {
                "id": found["id"],
                "name": found["name"],
                "seen": len(seen),
                "total": len(parts),
                "percent": round(len(seen) * 100 / len(parts)),
                "next": upcoming,
                "next_number": parts.index(upcoming) + 1,
                "silo": silo_title,
                "image": (
                    silo_title.image
                    if silo_title and silo_title.image
                    else upcoming["image"]
                ),
            },
        )
    # Closest to finished first, those in Silo before the rest
    rows.sort(key=lambda r: (r["silo"] is not None, r["percent"]), reverse=True)
    rows = rows[:limit]
    cache.set(_collections_key(user), rows, COLLECTIONS_SECONDS)
    return rows


def collection_box(user, collection_id, current_tmdb_id=None):
    """A collection with each film's state, for a title page."""
    from app import people

    found = people.collection(collection_id)
    if not found or len(found["parts"]) < 2:
        return None
    ctx = context(user)
    parts = []
    in_silo = silo_catalog.find_many(
        user, [("movie", p["tmdb_id"]) for p in found["parts"]]
    )
    for number, part in enumerate(found["parts"], start=1):
        key = ("movie", part["tmdb_id"])
        parts.append(
            {
                **part,
                "number": number,
                "seen": key in ctx.seen,
                "current": part["tmdb_id"] == str(current_tmdb_id),
                "silo": in_silo.get(("movie", str(part["tmdb_id"]))),
            },
        )
    seen = sum(1 for p in parts if p["seen"])
    upcoming = next((p for p in parts if not p["seen"] and not p["current"]), None)
    return {
        "id": found["id"],
        "name": found["name"],
        "parts": parts,
        "seen": seen,
        "total": len(parts),
        "percent": round(seen * 100 / len(parts)),
        "next": upcoming,
    }


# Title pages ----------------------------------------------------------------------


def more_like_this(user, media_type, tmdb_id, recommendations, limit=14):
    """TMDB's recommendations for a title, only those in the user's Silo and unseen.

    The taste model's most similar Silo titles fill up the row.
    """
    ctx = context(user)
    shown = {(media_type, str(tmdb_id))}
    found = []
    wanted = [
        ((rec.get("media_type") or media_type), str(rec.get("media_id")))
        for rec in recommendations or []
    ]
    in_silo = silo_catalog.find_many(user, wanted)
    for key in wanted:
        if key in shown or key in ctx.seen or key in ctx.blocked:
            continue
        title = in_silo.get(key)
        if title and title.image:
            shown.add(key)
            found.append(title)
        if len(found) == limit:
            return cards(found, ctx)
    # The taste model: same director, actors, keywords, series and plot words.
    # The 80 most alike in the user's Silo, then the best of those for them
    alike = scored_titles(
        user,
        ctx,
        "t.media_type = $type AND t.suggestable AND NOT s.seen AND t.mkey NOT IN (SELECT unnest(strs($shown)))",
        {"mkey": f"{media_type}:{tmdb_id}", "type": media_type, "shown": _mkeys(shown)},
        order="0.6 * a.alike + 0.2 * t.quality + 0.2 * (s.aff + 1) / 2 DESC",
        limit=limit - len(found),
        with_sql=_alike_sql(),
        join="JOIN alike a ON a.idx = t.idx",  # the 80 alike only, not a lookup per title
    )
    return cards(found, ctx) + cards(
        [t for t, _m in alike], ctx, known={t.content_id: m for t, m in alike}
    )


# The 80 titles in the user's Silo most like the one with mkey $mkey: what
# they are made of and, when known, what their plots are about
ALIKE_SQL = """
WITH src AS (SELECT idx FROM c.titles WHERE mkey = $mkey LIMIT 1),
mine AS (SELECT idx FROM c.visible WHERE user_id = $user_id),
this AS (SELECT v.term_id, v.value FROM c.vec v WHERE v.idx = (SELECT idx FROM src)),
term AS (
    SELECT v.idx, sum(this.value * v.value) * any_value(tv.damp) AS a
    FROM this JOIN c.vec v USING (term_id) JOIN c.title_vectors tv USING (idx)
    WHERE v.m AND v.idx IN (SELECT idx FROM mine) AND v.idx <> (SELECT idx FROM src)
    GROUP BY v.idx
),
pv AS (SELECT v FROM c.title_plot WHERE idx = (SELECT idx FROM src)),
near AS (SELECT other AS idx, a FROM c.title_alike WHERE idx = (SELECT idx FROM src)),
plot AS (
    -- The nightly list (integrations.plot_neighbours) when the title is in it ...
    SELECT idx, a FROM near WHERE idx IN (SELECT idx FROM mine)
    UNION ALL
    -- ... else compared with every plot now (a title newer than the last night)
    SELECT p.idx, array_inner_product(p.v, pv.v) AS a FROM c.title_plot p, pv
    WHERE NOT EXISTS (SELECT 1 FROM near)
    AND p.idx IN (SELECT idx FROM mine) AND p.idx <> (SELECT idx FROM src)
),
joined AS (
    SELECT idx, max(ta) AS ta, max(pa) AS pa FROM (
        SELECT idx, a / nullif((SELECT max(a) FROM term), 0) AS ta, 0.0 AS pa FROM term
        UNION ALL
        SELECT idx, 0.0, greatest(0.0, a) / nullif((SELECT max(a) FROM plot), 0) FROM plot
    ) GROUP BY idx
),
alike AS (
    SELECT idx, CASE WHEN (SELECT count(*) FROM pv) > 0 THEN 0.65 * coalesce(ta, 0) + 0.35 * coalesce(pa, 0) ELSE coalesce(ta, 0) END AS alike
    FROM joined ORDER BY alike DESC, idx LIMIT 80
)
"""


NEAR_SQL = "near AS (SELECT other AS idx, a FROM c.title_alike WHERE idx = (SELECT idx FROM src)),"
NO_NEAR_SQL = "near AS (SELECT NULL::INTEGER AS idx, NULL::FLOAT AS a WHERE false),"


def _alike_sql():
    """ALIKE_SQL; a catalog file made before the nightly list existed compares every plot live."""
    store = catalog_store.get()
    if store is not None and catalog_store.has_table_in(store, "title_alike"):
        return ALIKE_SQL
    return ALIKE_SQL.replace(NEAR_SQL, NO_NEAR_SQL)


def made_by(user, media_type, tmdb_id, makers, limit=14):
    """Other titles in the user's Silo by the people who made this one."""
    ctx = context(user)
    rows = []
    for maker in makers[:3]:
        found = [
            title
            for title in silo_catalog.by_person(user, maker["id"], directed=True)
            if (title.media_type, title.tmdb_id) != (media_type, str(tmdb_id))
            and (title.media_type, title.tmdb_id) not in ctx.blocked
        ]
        if found:
            made = cards(found, ctx)
            made.sort(key=lambda c: (c.seen, -(c.title.year or 0)))
            rows.append({"maker": maker, "cards": made[:limit]})
    return rows


def person_titles(user, person):
    """A person's titles split into in the user's Silo and elsewhere."""
    ctx = context(user)
    in_silo = silo_catalog.find_many(
        user,
        [(c["media_type"], c["tmdb_id"]) for c in [*person["made"], *person["acted"]]],
    )

    def rows(credit_list):
        result = []
        for credit in credit_list:
            key = (credit["media_type"], str(credit["tmdb_id"]))
            if key in ctx.blocked:
                continue
            found = in_silo.get(key)
            result.append(
                {
                    **credit,
                    "silo": found,
                    "seen": key in ctx.seen,
                    "planned": key in ctx.planned,
                    "mine": ctx.scores.get(key),
                    "image": credit["image"] or (found.image if found else ""),
                },
            )
        return result

    made = rows(person["made"])
    acted = rows(person["acted"])
    every = {(c["media_type"], c["tmdb_id"]): c for c in made + acted}
    return {
        "made": made,
        "acted": [c for c in acted if c["vote_count"] >= 10 or c["silo"] or c["seen"]],
        "in_silo": sum(1 for c in every.values() if c["silo"]),
        "seen": sum(1 for c in every.values() if c["seen"]),
        "total": len(every),
    }


def score_bar(value):
    """A 0..100 width for a 0..10 rating."""
    return max(0, min(100, round((value or 0) * 10)))


def log_votes(votes):
    """Votes as a short number: 1,2k."""
    if votes >= 1000:
        return f"{votes / 1000:.1f}k".replace(".", ",")
    return str(votes)


# Planlagt ------------------------------------------------------------------------


def plan(user, media_type, tmdb_id):
    """Put a TMDB film or series on the user's Planlagt; False if TMDB failed.

    Titles the user already tracks are left as they are.
    """
    from app.models import Item
    from app.providers import services

    model = Movie if media_type == "movie" else TV
    item = Item.objects.filter(
        source="tmdb", media_type=media_type, media_id=str(tmdb_id)
    ).first()
    if item is None:
        try:
            metadata = services.get_media_metadata(media_type, str(tmdb_id), "tmdb")
        except Exception:
            logger.exception("Could not read TMDB for %s %s", media_type, tmdb_id)
            return False
        item, _created = Item.objects.get_or_create(
            source="tmdb",
            media_type=media_type,
            media_id=str(tmdb_id),
            season_number=None,
            defaults={"title": metadata["title"], "image": metadata["image"]},
        )
    if not model.objects.filter(user=user, item=item).exists():
        model.objects.create(user=user, item=item, status=Status.PLANNING.value)
    forget_context(user)
    return True
