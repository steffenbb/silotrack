"""Search Opdag by mood, in the user's own words ("noget hyggeligt med hunde").

The words are read by the same model as the plots (Cloudflare bge-m3,
which reads Danish and English alike), shortened the same way, and compared
with every plot: the closest plots win, nudged by the user's match.

When Cloudflare can't answer (not set up, today's allowance used up, slow
or failing; integrations.workers_ai) a word search over titles, plots and
keywords takes over, with Danish mood words turned into the English words
TMDB uses. The page says so with a small note; it never shows an error.
"""

import functools
import itertools
import logging
import re

from django.utils.translation import gettext_lazy as _

from integrations import catalog_store

logger = logging.getLogger(__name__)

NEAREST = 1500  # closest plots in the whole catalog; of those, the user's own Silo titles are shown
MATCH_NUDGE = 0.0015  # per match point, added to the closeness (0..1)
WORD_ALONE = 2  # word points that bring in a title the plots did not (a word only in the plot is not enough)
WORD_LIFT = 0.01  # per word point (a word in the title 3, keywords 2, plot 1), added to the closeness
KNOWN_LIFT = 0.04  # at most, for a title many have rated (log of TMDB's votes, full at KNOWN_VOTES)
KNOWN_VOTES = 10_000
SHORT_MINUTES = 40  # a film shorter than this is a short film ...
SHORT_DROP = 0.08  # ... and gives way, unless the search asks for one
SHORT_WORDS = ("kort", "short", "minutter", "minutes")
MAX_CHARS = 80
WORDS_KEPT = 8
EXAMPLES = (
    _("Feel-good til fredag"),
    _("Mørk nordisk krimi"),
    _("Noget med rumrejser"),
    _("Hyggelig julefilm"),
    _("Sand historie om sport"),
)

# Danish mood words -> the English words TMDB's plots and keywords use
WORDS = {
    "hyggelig": ["cozy", "heartwarming", "friendship", "family"],
    "hyggeligt": ["cozy", "heartwarming", "friendship", "family"],
    "sjov": ["comedy", "funny"],
    "sjovt": ["comedy", "funny"],
    "morsom": ["comedy", "funny"],
    "uhyggelig": ["horror", "ghost", "haunted"],
    "uhyggeligt": ["horror", "ghost", "haunted"],
    "gyser": ["horror"],
    "mørk": ["dark", "violence", "crime"],
    "mørkt": ["dark", "violence", "crime"],
    "krimi": ["detective", "murder", "police"],
    "mord": ["murder"],
    "jul": ["christmas"],
    "julefilm": ["christmas"],
    "rummet": ["space", "astronaut"],
    "rumrejser": ["space", "spaceship", "astronaut"],
    "hund": ["dog"],
    "hunde": ["dog"],
    "kat": ["cat"],
    "katte": ["cat"],
    "heste": ["horse"],
    "kærlighed": ["love", "romance"],
    "romantisk": ["romance", "love"],
    "krig": ["war"],
    "sand": ["true story", "biography"],
    "historie": ["history", "true story"],
    "fodbold": ["football", "soccer"],
    "musik": ["music", "band", "singer"],
    "magi": ["magic", "wizard"],
    "drager": ["dragon"],
    "familie": ["family"],
    "børn": ["children", "kids"],
    "venskab": ["friendship"],
    "rejse": ["journey", "road trip"],
    "zombier": ["zombie"],
    "vampyrer": ["vampire"],
    "nordisk": ["scandinavia", "denmark", "sweden", "norway"],
    "dansk": ["denmark", "danish"],
    "drab": ["murder", "drab"],
    "drabssag": ["murder", "drab"],
    "seriemorder": ["serial killer", "seriemorder"],
    "seriemordere": ["serial killer", "seriemorder"],
    "efterforskning": ["investigation", "efterforskning"],
    "politi": ["police", "politi"],
    "fængsel": ["prison", "fængsel"],
    "svindel": ["fraud", "con artist", "svindel"],
    "kult": ["cult", "kult"],
    "atmosfærisk": ["atmospheric", "moody"],
    "stemningsfuld": ["atmospheric", "moody"],
    "stemningsfulde": ["atmospheric", "moody"],
    "flot": ["visually stunning", "cinematography"],
    "smuk": ["visually stunning", "beautiful"],
    "smukke": ["visually stunning", "beautiful"],
    "satire": ["satire", "black comedy"],
    "satirisk": ["satire", "black comedy"],
    "sort": ["black comedy", "dark comedy"],
    "psykologisk": ["psychological thriller", "mental illness", "obsession"],
    "psykologiske": ["psychological thriller", "mental illness", "obsession"],
    "bander": ["gang", "gangster", "organized crime"],
    "bande": ["gang", "gangster", "organized crime"],
    "mafia": ["mafia", "gangster", "organized crime"],
    "gangster": ["gangster", "mafia"],
    "gangstere": ["gangster", "mafia"],
    "rumvæsner": ["alien", "extraterrestrial", "alien invasion"],
    "aliens": ["alien", "extraterrestrial"],
    "ufo": ["ufo", "alien"],
    "spion": ["spy", "espionage"],
    "spioner": ["spy", "espionage"],
    "kup": ["heist", "robbery"],
    "røveri": ["heist", "robbery"],
    "hævn": ["revenge"],
    "superhelte": ["superhero"],
    "superhelt": ["superhero"],
    "tidsrejser": ["time travel"],
    "dinosaurer": ["dinosaur"],
    "spøgelser": ["ghost", "haunted house"],
    "monstre": ["monster", "creature"],
    "hekse": ["witch"],
    "mad": ["cooking", "food", "chef"],
    "madlavning": ["cooking", "chef"],
    "hospital": ["hospital", "doctor"],
    "læger": ["doctor", "hospital"],
    "advokater": ["lawyer", "courtroom"],
    "retssag": ["trial", "courtroom"],
    "politik": ["politics", "politician"],
    "sport": ["sports"],
    "boksning": ["boxing"],
    "opvækst": ["coming of age"],
    "teenagere": ["teenager", "high school"],
    "gymnasiet": ["high school"],
    "katastrofe": ["disaster"],
    "katastrofer": ["disaster"],
    "overlevelse": ["survival"],
    "natur": ["nature", "wilderness"],
    "havet": ["ocean", "sea"],
    "dyr": ["animal", "wildlife"],
    "eventyr": ["adventure", "quest"],
    "rørende": ["emotional", "touching"],
    "sørgelig": ["sad", "grief"],
    "trist": ["sad", "grief"],
    "inspirerende": ["inspirational", "underdog"],
    "nostalgisk": ["nostalgia"],
    "barsk": ["violence", "brutality"],
    "brutal": ["violence", "brutality"],
    "skæv": ["quirky", "absurd"],
    "skøre": ["quirky", "absurd"],
    "mystisk": ["mystery", "secret"],
    "mysterier": ["mystery"],
    "gådefuld": ["mystery", "twist ending"],
    "twist": ["twist ending", "plot twist"],
    "romcom": ["romantic comedy"],
}
STOP = {
    "og",
    "med",
    "om",
    "en",
    "et",
    "noget",
    "til",
    "der",
    "som",
    "i",
    "på",
    "af",
    "the",
    "a",
    "an",
    "and",
    "with",
    "about",
    "film",
    "serie",
}


# Words in a mood search that are really filters ("kort dansk krimi fra 90'erne")
DECADE_WORDS = {
    "tresserne": 1960,
    "halvfjerdserne": 1970,
    "firserne": 1980,
    "halvfemserne": 1990,
    "nullerne": 2000,
    "halvtredserne": 1950,
}
TYPE_WORDS = {
    "film": "movie",
    "filmen": "movie",
    "filmene": "movie",
    "movie": "movie",
    "movies": "movie",
    "serie": "tv",
    "serien": "tv",
    "serier": "tv",
    "tv-serie": "tv",
    "tv-serier": "tv",
    "miniserie": "tv",
    "series": "tv",
    "show": "tv",
}
LENGTH_WORDS = {
    "kort": "short",
    "korte": "short",
    "short": "short",
    "lang": "long",
    "lange": "long",
    "long": "long",
}
LANG_WORDS = {
    "dansk": "da",
    "danske": "da",
    "danish": "da",
    "nordisk": "nordic",
    "nordiske": "nordic",
    "skandinavisk": "nordic",
    "skandinaviske": "nordic",
    "nordic": "nordic",
    "engelsksproget": "en",
    "engelsksprogede": "en",
}
COUNTRY_WORDS = {
    "svensk": "SE",
    "norsk": "NO",
    "finsk": "FI",
    "islandsk": "IS",
    "amerikansk": "US",
    "britisk": "GB",
    "engelsk": "GB",
    "fransk": "FR",
    "tysk": "DE",
    "italiensk": "IT",
    "spansk": "ES",
    "japansk": "JP",
    "koreansk": "KR",
    "sydkoreansk": "KR",
    "indisk": "IN",
    "mexicansk": "MX",
    "irsk": "IE",
    "australsk": "AU",
    "canadisk": "CA",
    "kinesisk": "CN",
    "polsk": "PL",
    "hollandsk": "NL",
    "belgisk": "BE",
}
_DECADE = re.compile(r"^(?:19|20)?(\d)0(?:['’]?erne|['’]?s)$")
EPISODE_WORDS = {"afsnit", "episoder", "episode"}
# Words that are a genre ("dansk true crime dokumentar"): a filter, the rest is the plot
GENRE_WORDS = {
    "dokumentar": "documentary",
    "dokumentarer": "documentary",
    "dokumentarfilm": "documentary",
    "dokumentarserie": "documentary",
    "dokumentarserier": "documentary",
    "dokumentarfilmen": "documentary",
    "documentary": "documentary",
    "documentaries": "documentary",
    "docu": "documentary",
    "animation": "animation",
    "animeret": "animation",
    "animerede": "animation",
    "tegnefilm": "animation",
    "western": "western",
    "westerns": "western",
}
TYPO_CUTOFF = 0.8  # how alike a misspelt word must be to a known word ("dokumetar" -> "dokumentar")
TYPO_MIN = 5  # shorter words are left alone: too many short words are alike


@functools.lru_cache(maxsize=1)
def _vocabulary():
    from integrations import tags

    words = (
        set(WORDS)
        | set(TYPE_WORDS)
        | set(LANG_WORDS)
        | set(COUNTRY_WORDS)
        | set(GENRE_WORDS)
    )
    words |= set(DECADE_WORDS) | set(LENGTH_WORDS) | EPISODE_WORDS
    words |= {str(t["label"]).lower() for t in tags.TAGS.values()}
    words |= {
        "true",
        "crime",
        "krimi",
        "dokumentar",
        "historie",
        "kærlighed",
        "venskab",
        "familie",
    }
    return frozenset(w for w in words if " " not in w)


def fix_typos(text):
    """The search with misspelt known words put right ("dansk dokumetar om drap" -> "dansk dokumentar om drab").

    Only known search words are put right: names and plot words are left as written.
    """
    import difflib

    vocabulary = _vocabulary()
    out = []
    for word in (text or "").split():
        bare = word.lower().strip('.,!?;:"()')
        if len(bare) >= TYPO_MIN and bare not in vocabulary and not bare.isdigit():
            close = difflib.get_close_matches(bare, vocabulary, n=1, cutoff=TYPO_CUTOFF)
            if close:
                word = close[0]
        out.append(word)
    return " ".join(out)


def _country(word):
    return COUNTRY_WORDS.get(word) or (
        COUNTRY_WORDS.get(word[:-1]) if word.endswith("e") else None
    )


# Negative-cue genre lookup (Danish & English) for "uden gys", "no romance", "ikke animation"
EXCLUDE_GENRE_WORDS = {
    "action": "action",
    "eventyr": "adventure",
    "adventure": "adventure",
    "animation": "animation",
    "animeret": "animation",
    "animerede": "animation",
    "tegnefilm": "animation",
    "komedie": "comedy",
    "komedier": "comedy",
    "comedy": "comedy",
    "krimi": "crime",
    "krimier": "crime",
    "crime": "crime",
    "dokumentar": "documentary",
    "dokumentarer": "documentary",
    "documentary": "documentary",
    "drama": "drama",
    "familie": "family",
    "børn": "family",
    "børnefilm": "family",
    "family": "family",
    "kids": "family",
    "fantasy": "fantasy",
    "historie": "history",
    "historisk": "history",
    "history": "history",
    "gys": "horror",
    "gyser": "horror",
    "gysere": "horror",
    "uhygge": "horror",
    "horror": "horror",
    "musik": "music",
    "musical": "music",
    "music": "music",
    "mysterie": "mystery",
    "mysterier": "mystery",
    "mystery": "mystery",
    "romantik": "romance",
    "romantisk": "romance",
    "kærlighed": "romance",
    "romance": "romance",
    "scifi": "scifi",
    "sci-fi": "scifi",
    "science fiction": "scifi",
    "thriller": "thriller",
    "thrillere": "thriller",
    "krig": "war",
    "krigsfilm": "war",
    "war": "war",
    "western": "western",
    "westerns": "western",
}

# Hybrid subgenre phrases -> multiple genre keys (ANDed in SQL)
HYBRID_GENRES = (
    (
        re.compile(
            r"\b(?:rom-?com|romantic\s+comed(?:y|ies)|romantisk(?:e)?\s+komedie(?:r)?)\b",
            re.IGNORECASE,
        ),
        ("romance", "comedy"),
    ),
    (
        re.compile(r"\b(?:sci-?fi\s+(?:horror|gys(?:er)?))\b", re.IGNORECASE),
        ("scifi", "horror"),
    ),
    (
        re.compile(r"\b(?:sci-?fi\s+thriller(?:s|e)?)\b", re.IGNORECASE),
        ("scifi", "thriller"),
    ),
    (
        re.compile(
            r"\b(?:action[- ]?comed(?:y|ies)|actionkomedie(?:r)?)\b", re.IGNORECASE
        ),
        ("action", "comedy"),
    ),
    (
        re.compile(
            r"\b(?:dark\s+comed(?:y|ies)|black\s+comed(?:y|ies)|sort(?:e)?\s+komedie(?:r)?)\b",
            re.IGNORECASE,
        ),
        ("comedy", "drama"),
    ),
    (
        re.compile(
            r"\b(?:horror[- ]?comed(?:y|ies)|gyserkomedie(?:r)?)\b", re.IGNORECASE
        ),
        ("horror", "comedy"),
    ),
    (re.compile(r"\b(?:buddy\s+cop)\b", re.IGNORECASE), ("action", "comedy", "crime")),
    (
        re.compile(
            r"\b(?:crime\s+thriller(?:s)?|krimithriller(?:e|s)?)\b", re.IGNORECASE
        ),
        ("crime", "thriller"),
    ),
    (
        re.compile(r"\b(?:heist(?:\s+films?|\s+movies?)?|kupfilm)\b", re.IGNORECASE),
        ("crime", "thriller"),
    ),
)

_SEED_RE = re.compile(
    r"(?:^|[\s,])(?P<cue>ligesom|minder\s+om|similar\s+to|(?:noget|film|serier?|movies?|shows?|something)\s+(?:som|like)|\bsom|\blike)\s+"
    r"(?P<title>[^,;]+?)(?=\s+(?:men|uden|ikke|ingen|efter|før|fra|under|mellem|over|mindst|but|without|no|not|after|before|since|from|between)\b|[,.]|$)",
    re.IGNORECASE,
)
_NON_SEED_STARTERS = {
    "er",
    "har",
    "kan",
    "vil",
    "skal",
    "bliver",
    "handler",
    "foregår",
    "viser",
    "jeg",
    "vi",
    "du",
    "man",
    "der",
    "ikke",
    "også",
    "bare",
    "lidt",
    "meget",
    "godt",
    "is",
    "are",
    "has",
    "have",
    "can",
    "will",
    "about",
    "i",
    "we",
    "you",
    "not",
    "just",
}
_NEG_RE = re.compile(
    r"\b(?:uden|ikke|ingen|without|no|not)\s+(?:for\s+|meget\s+|alt\s+for\s+|too\s+)?(?P<term>science\s+fiction|sci-?fi|[\wæøå-]+)",
    re.IGNORECASE,
)
_YEAR_RANGE_RE = re.compile(
    r"\b(?:(?:mellem|between)\s+)?(19\d{2}|20\d{2})\s*(?:[-–]|og|and|til|to)\s*(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)
_YEAR_MIN_RE = re.compile(
    r"\b(?:efter|after|siden|since|fra|from)\s+(19\d{2}|20\d{2})\b", re.IGNORECASE
)
_YEAR_MAX_RE = re.compile(
    r"\b(?:før|before|indtil|until)\s+(19\d{2}|20\d{2})\b", re.IGNORECASE
)
_MAX_MIN_RE = re.compile(
    r"\b(?:under|max|maks|højst|at\s+most)\s+(\d{1,3})\s*(?:min(?:utter|utes)?)\b",
    re.IGNORECASE,
)
_MAX_HOUR_RE = re.compile(
    r"\b(?:under|max|maks|højst|at\s+most)\s+(\d(?:[.,]\d)?)\s*(?:timer?|hours?)\b",
    re.IGNORECASE,
)
_MIN_RATING_NUM_RE = re.compile(
    r"\b(?:mindst|over|min\.?|at\s+least|above)\s+([5-9](?:[.,]\d)?)\b", re.IGNORECASE
)
_HIGH_RATING_RE = re.compile(
    r"\b(?:højt\s+bedømt(?:e)?|godt\s+bedømt(?:e)?|bedst\s+bedømte|highly\s+rated|top\s+rated|critically\s+acclaimed)\b",
    re.IGNORECASE,
)
_HIDDEN_RE = re.compile(
    r"\b(?:skjult(?:e)?\s+perle(?:r)?|undervurderet|undervurderede|ukendt(?:e)?|hidden\s+gems?|obscure|underrated|under\s+the\s+radar)\b",
    re.IGNORECASE,
)
_MAINSTREAM_RE = re.compile(
    r"\b(?:populær(?:e)?|mainstream|blockbusters?|kendt(?:e)?|popular)\b", re.IGNORECASE
)


def _strip_span(text, match):
    return (text[: match.start()] + " " + text[match.end() :]).strip()


def resolve_seed(name, media_type=""):
    """Resolve a seed title string ("Severance", "Prisoners") to (content_id, display_title, idx) or None."""
    query = " ".join((name or "").lower().split())
    if len(query) < 2:
        return None
    store = catalog_store.get()
    if store is None:
        return None
    type_sql = " AND media_type = $type" if media_type in ("movie", "tv") else ""
    params = {"q": query, **({"type": media_type} if type_sql else {})}
    try:
        exact = store.rows(
            f"SELECT content_id, title, title_da, idx FROM c.titles "
            f"WHERE (lower(title) = $q OR lower(coalesce(title_da, '')) = $q){type_sql} "
            f"ORDER BY coalesce(vote_count, 0) DESC, popularity DESC LIMIT 1",
            params,
        )
        if exact:
            cid, title, title_da, idx = exact[0]
            return (
                cid,
                (title_da or title) if query == (title_da or "").lower() else title,
                idx,
            )
        if len(query) < TITLE_MIN_CHARS:
            return None
        fuzzy = store.rows(
            f"SELECT content_id, title, title_da, idx, "
            f"greatest(jaro_winkler_similarity(lower(title), $q), "
            f"jaro_winkler_similarity(lower(coalesce(title_da, '')), $q)) AS sim "
            f"FROM c.titles "
            f"WHERE (abs(length(title) - length($q)) <= 4 "
            f"OR (title_da IS NOT NULL AND abs(length(title_da) - length($q)) <= 4)){type_sql} "
            f"ORDER BY sim DESC, coalesce(vote_count, 0) DESC LIMIT 1",
            params,
        )
    except Exception:
        logger.warning("Seed title lookup failed for %r", name, exc_info=True)
        return None
    if not fuzzy or fuzzy[0][4] < 0.88:
        return None
    cid, title, title_da, idx, _sim = fuzzy[0]
    return cid, title, idx


def understand(text):
    """The filters hidden in a mood search, and the words left for the plots.

    Extracts type, decade, year_min/year_max, length/max_minutes, lang, country,
    genre/extra_genres, negative cues (exclude_genres, exclude_words), seed_title
    ("som Severance" / "like Prisoners"), min_rating, and obscurity ("hidden"/"mainstream").
    Plain rules, so it works without Cloudflare too.
    """
    found = {
        "type": "",
        "decade": None,
        "length": "",
        "lang": "",
        "country": "",
        "genre": "",
        "extra_genres": (),
        "exclude_genres": (),
        "exclude_words": (),
        "seed_title": "",
        "year_min": None,
        "year_max": None,
        "max_minutes": None,
        "min_rating": None,
        "obscurity": "",
    }
    work = " ".join((text or "").split())

    # 1. Seed title ("som Severance", "ligesom Dark", "like Prisoners") — before typo-fixing
    seed_match = _SEED_RE.search(work)
    if seed_match:
        candidate = seed_match.group("title").strip(" \"'.,!?")
        first_word = candidate.split()[0].lower() if candidate.split() else ""
        if (
            candidate
            and first_word not in _NON_SEED_STARTERS
            and len(candidate.split()) <= 6
        ):
            found["seed_title"] = candidate
            # Keep any leading type word ("film som X" -> keep "film")
            cue = seed_match.group("cue").strip().lower()
            prefix = (
                cue.split()[0] if " " in cue and cue.split()[0] in TYPE_WORDS else ""
            )
            work = (
                work[: seed_match.start()] + f" {prefix} " + work[seed_match.end() :]
            ).strip()

    # 2. Negative cues ("uden gys", "ikke animation", "without violence", "no romance")
    excl_genres, excl_words = [], []
    while True:
        neg = _NEG_RE.search(work)
        if not neg:
            break
        term = neg.group("term").lower().strip('.,!?;:"()')
        if term in EXCLUDE_GENRE_WORDS:
            gkey = EXCLUDE_GENRE_WORDS[term]
            if gkey not in excl_genres:
                excl_genres.append(gkey)
        elif term and term not in STOP:
            if term not in excl_words:
                excl_words.append(term)
        work = _strip_span(work, neg)
    found["exclude_genres"] = tuple(excl_genres)
    found["exclude_words"] = tuple(excl_words)

    # 3. Year ranges ("1990-2005", "efter 2015", "før 1995")
    yr_range = _YEAR_RANGE_RE.search(work)
    if yr_range:
        y1, y2 = int(yr_range.group(1)), int(yr_range.group(2))
        found["year_min"], found["year_max"] = min(y1, y2), max(y1, y2)
        work = _strip_span(work, yr_range)
    yr_min = _YEAR_MIN_RE.search(work)
    if yr_min:
        found["year_min"] = int(yr_min.group(1))
        work = _strip_span(work, yr_min)
    yr_max = _YEAR_MAX_RE.search(work)
    if yr_max:
        found["year_max"] = int(yr_max.group(1))
        work = _strip_span(work, yr_max)

    # 4. Runtime caps ("under 90 min", "under 2 timer")
    mm = _MAX_MIN_RE.search(work)
    if mm:
        found["max_minutes"] = int(mm.group(1))
        work = _strip_span(work, mm)
    else:
        mh = _MAX_HOUR_RE.search(work)
        if mh:
            found["max_minutes"] = round(float(mh.group(1).replace(",", ".")) * 60)
            work = _strip_span(work, mh)

    # 5. Rating qualifiers ("mindst 8", "højt bedømt")
    rn = _MIN_RATING_NUM_RE.search(work)
    if rn:
        found["min_rating"] = float(rn.group(1).replace(",", "."))
        work = _strip_span(work, rn)
    elif m := _HIGH_RATING_RE.search(work):
        found["min_rating"] = 7.5
        work = _strip_span(work, m)

    # 6. Obscurity intent ("skjulte perler" / "hidden gem" vs "mainstream")
    hm = _HIDDEN_RE.search(work)
    if hm:
        found["obscurity"] = "hidden"
        work = _strip_span(work, hm)
    else:
        pm = _MAINSTREAM_RE.search(work)
        if pm:
            found["obscurity"] = "mainstream"
            work = _strip_span(work, pm)

    # 7. Hybrid subgenre phrases ("rom-com", "sci-fi horror", "dark comedy", "heist")
    extra_genres = []
    for pattern, gkeys in HYBRID_GENRES:
        hm_g = pattern.search(work)
        if hm_g:
            for gk in gkeys:
                if gk not in extra_genres:
                    extra_genres.append(gk)
            work = _strip_span(work, hm_g)
    found["extra_genres"] = tuple(extra_genres)

    # 8. Word-level filters (existing behavior: type, decade, length, genre, lang, country)
    kept = []
    types = set()
    words = fix_typos(work).split()
    bares = [w.lower().strip('.,!?;:"()') for w in words]
    skip = set()
    for n, word in enumerate(words):
        bare = bares[n]
        if n in skip:
            continue
        ahead = (
            n + 1
        )  # the next word that is not a language or country ("korte danske film")
        while ahead < len(words) and (
            bares[ahead] in LANG_WORDS or _country(bares[ahead])
        ):
            ahead += 1
        after = bares[ahead] if ahead < len(words) else ""
        if (
            bare == "fra"
            and n + 1 < len(words)
            and (_DECADE.match(bares[n + 1]) or bares[n + 1] in DECADE_WORDS)
        ):
            continue
        country = _country(bare)
        decade = _DECADE.match(bare)
        if bare in TYPE_WORDS:
            types.add(TYPE_WORDS[bare])
        elif decade:
            digit = int(decade.group(1))
            found["decade"] = 2000 + digit * 10 if digit <= 2 else 1900 + digit * 10
        elif bare in DECADE_WORDS:
            found["decade"] = DECADE_WORDS[bare]
        elif bare in LENGTH_WORDS and (after in TYPE_WORDS or after in EPISODE_WORDS):
            # Only "korte film", "lange serier", "korte afsnit": "en lang rejse" is a plot
            found["length"] = LENGTH_WORDS[bare]
            if after in EPISODE_WORDS:
                skip.add(n + 1)
                types.add("tv")
        elif bare in GENRE_WORDS:
            found["genre"] = GENRE_WORDS[bare]
        elif bare in LANG_WORDS:
            found["lang"] = LANG_WORDS[bare]
        elif country:
            found["country"] = country
        else:
            kept.append(word)
    if len(types) == 1:
        found["type"] = types.pop()
    # Little words left at the ends ("serier med korte afsnit" -> "med", "som X men" -> "men")
    edge_stop = STOP | {"men", "but", "mere", "more"}
    while kept and kept[-1].lower().strip(".,!?;:") in edge_stop:
        kept.pop()
    while kept and kept[0].lower().strip(".,!?;:") in edge_stop:
        kept.pop(0)
    understood = any(
        found[k]
        for k in (
            "type",
            "decade",
            "length",
            "lang",
            "country",
            "genre",
            "extra_genres",
            "exclude_genres",
            "exclude_words",
            "seed_title",
            "year_min",
            "year_max",
            "max_minutes",
            "min_rating",
            "obscurity",
        )
    )
    found["rest"] = " ".join(kept) if understood else clean(" ".join(words))
    return found


def clean(text):
    """The search as kept in the address (short, one line)."""
    return " ".join((text or "").split())[:MAX_CHARS]


def _shortening(store):
    import numpy as np

    def make():
        if not store.has_table("plot_shorten"):
            return None
        found = store.rows("SELECT mean, components FROM c.plot_shorten")
        if not found:
            return None
        mean = np.frombuffer(found[0][0], dtype=np.float32)
        return mean, np.frombuffer(found[0][1], dtype=np.float32).reshape(len(mean), -1)

    return store.memo("plot_shorten", make)


def _vector(text):
    """The search as a shortened plot vector, or None (then the word search is used)."""
    import numpy as np

    from integrations import workers_ai

    store = catalog_store.get()
    if store is None:
        return None
    shortening = _shortening(store)
    if shortening is None:
        return None
    try:
        full = workers_ai.embed_query(text)
    except workers_ai.Unavailable as error:
        logger.info("Mood search falls back to words: %s", error)
        return None
    mean, components = shortening
    short = (np.asarray(full, dtype=np.float32) - mean) @ components
    short /= max(float(np.linalg.norm(short)), 1e-6)
    return [round(float(x), 6) for x in short]


def _words(text):
    """The words looked for in titles, keywords and plots: two words together first ("true crime")."""
    found = []
    plain = re.findall(r"[\wæøå-]+", text.lower())
    kept = [w for w in plain if w not in STOP and len(w) >= 3]
    for first, second in itertools.pairwise(kept):
        found.append(f"{first} {second}")
    for word in kept:
        found.extend(WORDS.get(word, [word]))
    unique = list(dict.fromkeys(found))
    return unique[:WORDS_KEPT]


def _word_score(words, params):
    """SQL scoring titles, keywords and plots (English and Danish) for the words."""
    scores = []
    for number, word in enumerate(words):
        key = f"mood_w{number}"
        params[key] = word
        weight = 2 if " " in word else 1  # "true crime" counts for more than "crime"
        scores.append(
            f"{weight} * (CASE WHEN contains(lower(t.title), ${key}) OR contains(lower(coalesce(t.title_da, '')), ${key}) "
            f"THEN 3 ELSE 0 END"
            f" + CASE WHEN contains(lower(array_to_string(t.keywords, '|')), ${key}) THEN 2 ELSE 0 END"
            f" + CASE WHEN contains(lower(coalesce(t.overview, '')), ${key}) "
            f"OR contains(lower(coalesce(t.overview_da, '')), ${key}) THEN 1 ELSE 0 END)",
        )
    return " + ".join(scores)


def exclude_words_where(exclude_words, params):
    """SQL condition excluding titles matching any negated word (expanded via WORDS)."""
    expanded = []
    for word in exclude_words or ():
        expanded.extend(WORDS.get(word.lower(), [word.lower()]))
    unique = list(dict.fromkeys(expanded))[:12]
    if not unique:
        return ""
    checks = []
    for n, word in enumerate(unique):
        key = f"excl_w{n}"
        params[key] = word
        checks.append(
            f"NOT (contains(lower(t.title), ${key}) OR contains(lower(coalesce(t.title_da, '')), ${key}) "
            f"OR contains(lower(array_to_string(t.keywords, '|')), ${key}) "
            f"OR contains(lower(coalesce(t.overview, '')), ${key}) "
            f"OR contains(lower(coalesce(t.overview_da, '')), ${key}))",
        )
    return " AND ".join(checks)


def seed_similar_scores(seed_id, limit=120):
    """Map of content_id -> similarity score for a resolved seed title, using taste_model.similar()."""
    if not seed_id:
        return {}
    found = []
    try:
        from app import taste_model

        found = taste_model.similar(seed_id, limit=limit)
    except Exception:
        logger.warning("Seed similarity lookup failed for %r", seed_id, exc_info=True)
    if found:
        return {cid: float(score) for cid, score in found if cid != seed_id}
    # Fallback when vectors/links are absent for the seed: rank by shared genre overlap
    store = catalog_store.get()
    if store is None:
        return {}
    try:
        rows = store.rows(
            """
            WITH seed_g AS (
                SELECT g.key FROM c.title_genres g JOIN c.titles t USING (idx) WHERE t.content_id = $id
            )
            SELECT t.content_id, count(*)::DOUBLE / greatest((SELECT count(*) FROM seed_g), 1) AS overlap
            FROM c.title_genres g JOIN seed_g USING (key) JOIN c.titles t USING (idx)
            WHERE t.content_id <> $id
            GROUP BY t.content_id
            ORDER BY overlap DESC, max(t.quality) DESC
            LIMIT $limit
            """,
            {"id": seed_id, "limit": limit},
        )
    except Exception:
        logger.warning("Seed genre fallback failed for %r", seed_id, exc_info=True)
        return {}
    return {cid: round(float(score), 4) for cid, score in rows if score > 0}


def plan(text, *, seed_id="", obscurity=""):
    """{"where", "params", "order", "join", "simple"} for a mood search; where uses t, order t and s.

    The closest plots and the titles that have the words (in the title, the
    keywords or the plot) are both found, the closest first. When seed_id is set,
    candidates similar to the seed title (via taste_model.similar) anchor the search.
    simple: True when the word search stands in for the model.
    """
    text = clean(fix_typos(text))
    vector = _vector(text) if text else None
    words = _words(text) if text else []
    params = {}
    score = _word_score(words, params) if words else "0"

    seed_scores = seed_similar_scores(seed_id) if seed_id else {}
    seed_sql = "0"
    seed_where = ""
    seed_join = ""
    join_params = {}
    if seed_scores:
        ordered_items = list(seed_scores.items())
        params["seed_ids"] = [cid for cid, _sc in ordered_items]
        top_items = ordered_items[:80]
        join_params["seed_rank_ids"] = [cid for cid, _sc in top_items]
        join_params["seed_rank_scores"] = [float(sc) for _cid, sc in top_items]
        seed_join = (
            "LEFT JOIN (SELECT unnest(strs($seed_rank_ids)) AS content_id, "
            "unnest(nums($seed_rank_scores)) AS sc) seed_s ON seed_s.content_id = t.content_id"
        )
        seed_sql = "coalesce(seed_s.sc, 0)"
        seed_where = "t.content_id IN (SELECT unnest(strs($seed_ids)))"

    known_short = _known_and_short(text, obscurity=obscurity)
    if vector is not None:
        size = len(vector)
        params["mood_v"] = vector
        closeness = (
            f"coalesce(array_inner_product(mp.v, nums($mood_v)::FLOAT[{size}]), 0)"
        )
        base_where = (
            f"(t.idx IN (SELECT idx FROM c.title_plot ORDER BY array_inner_product(v, nums($mood_v)::FLOAT[{size}]) "
            f"DESC LIMIT {NEAREST}) OR ({score}) >= {WORD_ALONE})"
        )
        where = f"({seed_where} OR {base_where})" if seed_where else base_where
        order = (
            f"{seed_sql} * 1.4 + {closeness} + {WORD_LIFT} * least(({score}), 12) "
            f"+ {MATCH_NUDGE} * s.exact + {known_short} DESC"
        )
        join_sql = f"LEFT JOIN c.title_plot mp ON mp.idx = t.idx {seed_join}".strip()
        return {
            "where": where,
            "params": params,
            "order": order,
            "join": join_sql,
            "join_params": join_params,
            "simple": False,
        }
    if seed_where and not words:
        return {
            "where": seed_where,
            "params": params,
            "order": f"{seed_sql} * 100 + s.exact + {known_short} * 10 DESC",
            "join": seed_join,
            "join_params": join_params,
            "simple": False,
        }
    if seed_where and words:
        return {
            "where": f"({seed_where} OR ({score}) > 0)",
            "params": params,
            "order": f"{seed_sql} * 40 + ({score}) * 10 + s.match / 10 + {known_short} * 10 DESC",
            "join": seed_join,
            "join_params": join_params,
            "simple": True,
        }
    if not words:
        return {
            "where": "false",
            "params": {},
            "order": "s.exact DESC",
            "join": "",
            "join_params": {},
            "simple": True,
        }
    return {
        "where": f"({score}) > 0",
        "params": params,
        "order": f"({score}) * 10 + s.match / 10 + {known_short} * 10 DESC",
        "join": "",
        "join_params": {},
        "simple": True,
    }


def _known_and_short(text, *, obscurity=""):
    """SQL: a lift for well-known titles (or hidden gems when obscurity='hidden'), and a drop for short films.

    A plot that reads like the search is often a little-known title or a
    7-minute short; among the close ones, those people know come first.
    """
    if obscurity == "hidden":
        # Boost well-rated lesser-known titles rather than mainstream blockbusters
        known = (
            f"{KNOWN_LIFT * 1.5} * (1.0 - least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(1 + {KNOWN_VOTES})))"
            f" * coalesce(t.quality, 0.5)"
        )
    elif obscurity == "mainstream":
        known = f"{KNOWN_LIFT * 2.0} * least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(1 + {KNOWN_VOTES}))"
    else:
        known = f"{KNOWN_LIFT} * least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(1 + {KNOWN_VOTES}))"
    lowered = text.lower()
    if any(word in lowered for word in SHORT_WORDS):
        return known
    short = (
        f"CASE WHEN t.media_type = 'movie' AND coalesce(t.runtime, 0) BETWEEN 1 AND {SHORT_MINUTES - 1} "
        f"THEN {SHORT_DROP} ELSE 0 END"
    )
    return f"{known} - {short}"


TITLE_ALIKE = (
    0.9  # how alike a title must be to the search to be offered for a misspelt name
)
TITLE_MIN_CHARS = 4


def closest_title(query, media_type):
    """The catalog title nearest a misspelt name ("braking bad" -> "Breaking Bad"), or "".

    Danish titles count too; "" when the search is already a title or nothing is close.
    """
    query = " ".join((query or "").lower().split())
    if len(query) < TITLE_MIN_CHARS or media_type not in ("movie", "tv"):
        return ""
    store = catalog_store.get()
    if store is None:
        return ""
    try:
        found = store.rows(
            "SELECT title, title_da, jaro_winkler_similarity(lower(title), $q) AS a, "
            "jaro_winkler_similarity(lower(coalesce(title_da, '')), $q) AS b "
            "FROM c.titles WHERE media_type = $type ORDER BY greatest(a, b) DESC, popularity DESC LIMIT 1",
            {"q": query, "type": media_type},
        )
    except Exception:
        logger.warning("No title suggestion for %r", query, exc_info=True)
        return ""
    if not found or max(found[0][2], found[0][3]) < TITLE_ALIKE:
        return ""
    title, title_da, alike, alike_da = found[0]
    if query in (title.lower(), (title_da or "").lower()):
        return ""
    return title_da if title_da and alike_da > alike else title
