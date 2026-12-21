"""Search Opdag by mood, in the user's own words ("noget hyggeligt med hunde").

The words are read by the same model as the plots (Cloudflare bge-m3,
which reads Danish and English alike), shortened the same way, and compared
with every plot: the closest plots win, nudged by the user's match.

When Cloudflare can't answer (not set up, today's allowance used up, slow
or failing; integrations.workers_ai) a word search over titles, plots and
keywords takes over, with Danish mood words turned into the English words
TMDB uses. The page says so with a small note; it never shows an error.
"""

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
STOP = {"og", "med", "om", "en", "et", "noget", "til", "der", "som", "i", "på", "af", "the", "a", "an", "and", "with", "about", "film", "serie"}


# Words in a mood search that are really filters ("kort dansk krimi fra 90'erne")
DECADE_WORDS = {
    "tresserne": 1960, "halvfjerdserne": 1970, "firserne": 1980, "halvfemserne": 1990,
    "nullerne": 2000, "halvtredserne": 1950,
}
TYPE_WORDS = {
    "film": "movie", "filmen": "movie", "filmene": "movie", "movie": "movie", "movies": "movie",
    "serie": "tv", "serien": "tv", "serier": "tv", "tv-serie": "tv", "tv-serier": "tv",
    "miniserie": "tv", "series": "tv", "show": "tv",
}
LENGTH_WORDS = {"kort": "short", "korte": "short", "short": "short", "lang": "long", "lange": "long", "long": "long"}
LANG_WORDS = {
    "dansk": "da", "danske": "da", "danish": "da",
    "nordisk": "nordic", "nordiske": "nordic", "skandinavisk": "nordic", "skandinaviske": "nordic", "nordic": "nordic",
    "engelsksproget": "en", "engelsksprogede": "en",
}
COUNTRY_WORDS = {
    "svensk": "SE", "norsk": "NO", "finsk": "FI", "islandsk": "IS", "amerikansk": "US",
    "britisk": "GB", "engelsk": "GB", "fransk": "FR", "tysk": "DE", "italiensk": "IT", "spansk": "ES",
    "japansk": "JP", "koreansk": "KR", "sydkoreansk": "KR", "indisk": "IN", "mexicansk": "MX",
    "irsk": "IE", "australsk": "AU", "canadisk": "CA", "kinesisk": "CN", "polsk": "PL",
    "hollandsk": "NL", "belgisk": "BE",
}
_DECADE = re.compile(r"^(?:19|20)?(\d)0(?:['’]?erne|['’]?s)$")
EPISODE_WORDS = {"afsnit", "episoder", "episode"}
# Words that are a genre ("dansk true crime dokumentar"): a filter, the rest is the plot
GENRE_WORDS = {
    "dokumentar": "documentary", "dokumentarer": "documentary", "dokumentarfilm": "documentary",
    "dokumentarserie": "documentary", "dokumentarserier": "documentary", "dokumentarfilmen": "documentary",
    "documentary": "documentary", "documentaries": "documentary", "docu": "documentary",
    "animation": "animation", "animeret": "animation", "animerede": "animation", "tegnefilm": "animation",
    "western": "western", "westerns": "western",
}
TYPO_CUTOFF = 0.8  # how alike a misspelt word must be to a known word ("dokumetar" -> "dokumentar")
TYPO_MIN = 5  # shorter words are left alone: too many short words are alike


def _vocabulary():
    from integrations import tags  # noqa: PLC0415

    words = set(WORDS) | set(TYPE_WORDS) | set(LANG_WORDS) | set(COUNTRY_WORDS) | set(GENRE_WORDS)
    words |= set(DECADE_WORDS) | set(LENGTH_WORDS) | EPISODE_WORDS
    words |= {str(t["label"]).lower() for t in tags.TAGS.values()}
    words |= {"true", "crime", "krimi", "dokumentar", "historie", "kærlighed", "venskab", "familie"}
    return {w for w in words if " " not in w}


def fix_typos(text):
    """The search with misspelt known words put right ("dansk dokumetar om drap" -> "dansk dokumentar om drab").

    Only known search words are put right: names and plot words are left as written.
    """
    import difflib  # noqa: PLC0415

    vocabulary = _vocabulary()
    out = []
    for word in (text or "").split():
        bare = word.lower().strip(".,!?;:\"()")
        if len(bare) >= TYPO_MIN and bare not in vocabulary and not bare.isdigit():
            close = difflib.get_close_matches(bare, vocabulary, n=1, cutoff=TYPO_CUTOFF)
            if close:
                word = close[0]
        out.append(word)
    return " ".join(out)


def _country(word):
    return COUNTRY_WORDS.get(word) or (COUNTRY_WORDS.get(word[:-1]) if word.endswith("e") else None)


def understand(text):
    """The filters hidden in a mood search, and the words left for the plots.

    {"rest": "krimi", "type": "", "decade": 1990, "length": "short", "lang": "da", "country": ""};
    plain rules, so it works without Cloudflare too.
    """
    found = {"type": "", "decade": None, "length": "", "lang": "", "country": "", "genre": ""}
    kept = []
    types = set()
    words = fix_typos(text).split()
    bares = [w.lower().strip(".,!?;:\"()") for w in words]
    skip = set()
    for n, word in enumerate(words):
        bare = bares[n]
        if n in skip:
            continue
        ahead = n + 1  # the next word that is not a language or country ("korte danske film")
        while ahead < len(words) and (bares[ahead] in LANG_WORDS or _country(bares[ahead])):
            ahead += 1
        after = bares[ahead] if ahead < len(words) else ""
        if bare == "fra" and n + 1 < len(words) and (_DECADE.match(bares[n + 1]) or bares[n + 1] in DECADE_WORDS):
            continue
        country = _country(bare)
        decade = _DECADE.match(bare)
        if bare in TYPE_WORDS:
            types.add(TYPE_WORDS[bare])
        elif decade:
            digit = int(decade.group(1))
            found["decade"] = 2000 + digit * 10 if digit <= 2 else 1900 + digit * 10  # noqa: PLR2004 - 00, 10, 20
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
    # Little words left at the ends ("serier med korte afsnit" -> "med")
    while kept and kept[-1].lower() in STOP:
        kept.pop()
    while kept and kept[0].lower() in STOP:
        kept.pop(0)
    understood = any(found[k] for k in ("type", "decade", "length", "lang", "country", "genre"))
    found["rest"] = " ".join(kept) if understood else clean(" ".join(words))
    return found


def clean(text):
    """The search as kept in the address (short, one line)."""
    return " ".join((text or "").split())[:MAX_CHARS]


def _shortening(store):
    import numpy as np  # noqa: PLC0415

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
    import numpy as np  # noqa: PLC0415

    from integrations import workers_ai  # noqa: PLC0415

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
    plain = [w for w in re.findall(r"[\wæøå-]+", text.lower())]
    kept = [w for w in plain if w not in STOP and len(w) >= 3]  # noqa: PLR2004
    for first, second in zip(kept, kept[1:]):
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


def plan(text):
    """{"where", "params", "order", "join", "simple"} for a mood search; where uses t, order t and s.

    The closest plots and the titles that have the words (in the title, the
    keywords or the plot) are both found, the closest first. simple: True when
    the word search stands in for the model.
    """
    text = clean(fix_typos(text))
    vector = _vector(text) if text else None
    words = _words(text) if text else []
    params = {}
    score = _word_score(words, params) if words else "0"
    if vector is not None:
        size = len(vector)
        params["mood_v"] = vector
        closeness = f"coalesce(array_inner_product(mp.v, nums($mood_v)::FLOAT[{size}]), 0)"
        return {
            "where": f"(t.idx IN (SELECT idx FROM c.title_plot ORDER BY array_inner_product(v, nums($mood_v)::FLOAT[{size}]) "
            f"DESC LIMIT {NEAREST}) OR ({score}) >= {WORD_ALONE})",
            "params": params,
            "order": f"{closeness} + {WORD_LIFT} * least(({score}), 12) + {MATCH_NUDGE} * s.exact"
            f" + {_known_and_short(text)} DESC",
            "join": "LEFT JOIN c.title_plot mp ON mp.idx = t.idx",
            "simple": False,
        }
    if not words:
        return {"where": "false", "params": {}, "order": "s.exact DESC", "join": "", "simple": True}
    return {
        "where": f"({score}) > 0",
        "params": params,
        "order": f"({score}) * 10 + s.match / 10 DESC",
        "join": "",
        "simple": True,
    }


def _known_and_short(text):
    """SQL: a lift for well-known titles, and a drop for short films unless the search asks for one.

    A plot that reads like the search is often a little-known title or a
    7-minute short; among the close ones, those people know come first.
    """
    known = f"{KNOWN_LIFT} * least(1.0, ln(1 + greatest(coalesce(t.vote_count, 0), 0)) / ln(1 + {KNOWN_VOTES}))"
    lowered = text.lower()
    if any(word in lowered for word in SHORT_WORDS):
        return known
    short = (
        f"CASE WHEN t.media_type = 'movie' AND coalesce(t.runtime, 0) BETWEEN 1 AND {SHORT_MINUTES - 1} "
        f"THEN {SHORT_DROP} ELSE 0 END"
    )
    return f"{known} - {short}"


TITLE_ALIKE = 0.9  # how alike a title must be to the search to be offered for a misspelt name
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
    except Exception:  # noqa: BLE001 - a suggestion is never worth a failed search
        logger.warning("No title suggestion for %r", query, exc_info=True)
        return ""
    if not found or max(found[0][2], found[0][3]) < TITLE_ALIKE:
        return ""
    title, title_da, alike, alike_da = found[0]
    if query in (title.lower(), (title_da or "").lower()):
        return ""
    return title_da if title_da and alike_da > alike else title
