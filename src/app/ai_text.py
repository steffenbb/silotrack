"""Short Danish texts written by a Cloudflare language model, kept so each is written once.

"Hvad skete der sidst?": a spoiler-free recap of a season up to the episode the user
reached, from TMDB's episode summaries. "Hvorfor?": one sentence on why a suggestion
fits, from the facts the Hvorfor sheet already shows. Both are extras: when Cloudflare
cannot answer they are simply left out, and the page shows what it showed before.
"""

import contextlib
import contextvars
import hashlib
import logging
import re

from django.core.cache import cache
from django.utils import translation

logger = logging.getLogger(__name__)

RECAP_KEY = "ai-recap-{lang}-{tmdb_id}-{season}-{upto}"
RECAP_SECONDS = 180 * 24 * 60 * 60  # episode summaries do not change
WHY_KEY = "ai-why-{lang}-{user}-{digest}"
WHY_SECONDS = 7 * 24 * 60 * 60
ROW_KEY = "ai-row-2-{lang}-{digest}"
ROW_SECONDS = (
    120 * 24 * 60 * 60
)  # a row's heading means the same for everyone, for long
FAILED_SECONDS = 60 * 60  # an answer that failed is not asked again for an hour
EPISODE_CHARS = 400
NAME_KEY = "ai-taste-name-3-{lang}-{digest}"
NAME_SECONDS = 30 * 24 * 60 * 60  # a taste group's name, until its titles change
NAME_TITLES = 8  # the group's most liked titles the name is written from
NAME_ROW = 6  # and the row's first suggestions, so the name fits what is shown
NAME_CHARS = 48
NAME_NEURONS = 80  # about what one name costs (Mistral Small, ~1500 tokens in)
NAME_WORDS = (2, 7)
# Empty words the model reaches for despite being asked not to (they say nothing about a group)
NAME_FILLER = re.compile(
    r"^(eventyrlig\w*|spændende|fantastisk\w*|episk\w*|adventurous|exciting|amazing|epic)$",
    re.IGNORECASE,
)
# Names are written only in background work (the Opdag snapshot, the Silo rows):
# a page shows one when it is written, and the plain heading until then
BACKGROUND = contextvars.ContextVar("ai_text_background", default=False)
LANGUAGES = {"da": "dansk", "en": "English"}

SYSTEM = {
    "da": "Du skriver kort, naturligt og korrekt dansk til en app om film og serier. "
    "Svar kun med selve teksten, uden overskrift.",
    "en": "You write short, natural English for an app about films and series. "
    "Reply with the text only, no heading.",
}


def model():
    """The model for these texts (the one that wrote the best Danish in the comparison)."""
    from integrations import workers_ai

    return workers_ai.TEXT_MODEL


def _language():
    lang = (translation.get_language() or "da")[:2]
    return lang if lang in LANGUAGES else "da"


def _clean(text):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    return text.strip().strip('"').strip()


def _write(prompt, max_tokens, lang):
    from integrations import workers_ai

    if not workers_ai.can_ask():
        return None
    try:
        answer, _usage = workers_ai.ask(
            model(), SYSTEM[lang], prompt, max_tokens=max_tokens, feature="text"
        )
    except workers_ai.Unavailable as error:
        logger.info("Text not written: %s", error)
        return None
    return _clean(answer) or None


def episodes(tmdb_id, season):
    """[(number, name, overview)] of a season from TMDB (cached by the provider)."""
    from app.providers import tmdb

    data = tmdb.tv_with_seasons(tmdb_id, [season]).get(f"season/{season}") or {}
    return [
        (e.get("episode_number"), e.get("name") or "", e.get("overview") or "")
        for e in data.get("episodes") or []
    ]


def recap(tmdb_id, season, upto, series_title=""):
    """A recap of the season up to episode upto (nothing after it), or None."""
    lang = _language()
    key = RECAP_KEY.format(lang=lang, tmdb_id=tmdb_id, season=season, upto=upto)
    found = cache.get(key)
    if found is not None:
        return found or None
    try:
        shown = [e for e in episodes(tmdb_id, season) if e[0] and e[0] <= upto and e[2]]
    except Exception:
        logger.exception("Episodes for the recap of %s S%s", tmdb_id, season)
        return None
    if not shown:
        cache.set(key, "", FAILED_SECONDS)
        return None
    lines = "\n".join(
        f"Episode {n} ({name}): {text[:EPISODE_CHARS]}" for n, name, text in shown
    )
    if lang == "da":
        prompt = (
            f"Skriv på dansk en kort opsummering (3-5 sætninger) af hvad der er sket i {series_title or 'serien'} "
            f"sæson {season} til og med afsnit {upto}, så seeren kan huske det, før de ser videre. "
            "Brug kun det, der står herunder, og nævn personerne ved navn.\n\n" + lines
        )
    else:
        prompt = (
            f"Write a short recap (3-5 sentences) of what has happened in {series_title or 'the series'} "
            f"season {season} up to and including episode {upto}, so the viewer remembers before watching on. "
            "Use only what is below, and name the characters.\n\n" + lines
        )
    text = _write(prompt, 260, lang)
    cache.set(key, text or "", RECAP_SECONDS if text else FAILED_SECONDS)
    return text


def why_sentence(user, title, why):
    """One sentence on why the title fits the user, from the Hvorfor facts, or None."""
    lang = _language()
    facts = []
    if why.get("like"):
        facts.append(f"It is like {why['like'].title}, which they liked.")
    if why.get("also"):
        facts.append(f"People who liked {why['also'].title} also liked it.")
    if why.get("points"):
        facts.append(
            "It has what they usually like: "
            + ", ".join(str(p) for p in why["points"])
            + "."
        )
    if why.get("friends"):
        facts.append(
            f"Friends {', '.join(why['friends']['names'])} rated it {why['friends']['avg']} of 10."
        )
    if not facts:
        return None
    overview = (getattr(title, "overview", "") or "")[:500]
    digest = hashlib.sha1(  # noqa: S324 - a cache key
        f"{title.content_id}|{'|'.join(facts)}".encode(),
    ).hexdigest()[:16]
    key = WHY_KEY.format(lang=lang, user=user.pk, digest=digest)
    found = cache.get(key)
    if found is not None:
        return found or None
    if lang == "da":
        prompt = (
            f"Skriv én sætning (højst 30 ord) direkte til brugeren om hvorfor de vil kunne lide "
            f"{title.title} ({getattr(title, 'year', '') or ''}). Byg kun på disse fakta, og find ikke på noget:\n"
            + "\n".join(facts)
            + (f"\n\nHandling: {overview}" if overview else "")
        )
    else:
        prompt = (
            f"Write one sentence (at most 30 words) to the user on why they will like "
            f"{title.title} ({getattr(title, 'year', '') or ''}). Use only these facts, invent nothing:\n"
            + "\n".join(facts)
            + (f"\n\nPlot: {overview}" if overview else "")
        )
    text = _write(prompt, 80, lang)
    cache.set(key, text or "", WHY_SECONDS if text else FAILED_SECONDS)
    return text


def row_description(heading, *, write=True):
    """One short line under a row's heading ("Højt bedømt: humor"), or None.

    Shared by everyone, so each heading is written once per language. With
    write=False only a line already written is given (for pages that must
    not wait for the model).
    """
    lang = _language()
    heading = " ".join(str(heading or "").split())
    if not heading:
        return None
    digest = hashlib.sha1(heading.lower().encode()).hexdigest()[:16]  # noqa: S324 - a cache key
    key = ROW_KEY.format(lang=lang, digest=digest)
    found = cache.get(key)
    if found is not None or not write:
        return found or None
    if lang == "da":
        prompt = (
            f"En række film og serier i en streamingapp har overskriften «{heading}». "
            "Skriv én kort, indbydende sætning (højst 16 ord) der fortæller hvad rækken byder på. "
            "Hold dig strengt til det overskriften siger: nævn ikke bedømmelser, priser, popularitet "
            "eller hvor nye titlerne er, medmindre overskriften selv gør. Nævn ingen titler, "
            "og brug ikke ordet «række»."
        )
    else:
        prompt = (
            f"A row of films and series in a streaming app is headed “{heading}”. "
            "Write one short, inviting sentence (at most 16 words) on what the row offers. "
            "Keep strictly to what the heading says: do not mention ratings, awards, popularity or "
            "how new the titles are unless the heading does. Name no titles, and do not use the word “row”."
        )
    text = _write(prompt, 60, lang)
    if text:
        text = text.splitlines()[0].strip()
    cache.set(key, text or "", ROW_SECONDS if text else FAILED_SECONDS)
    return text


@contextlib.contextmanager
def background():
    """Texts that take a model call may be written inside this (a background job, not a page)."""
    token = BACKGROUND.set(True)
    try:
        yield
    finally:
        BACKGROUND.reset(token)


def _valid_name(text, titles):
    """The model's heading cleaned up, or None when it is not a short heading of its own."""
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    line = re.sub(
        r"^(overskrift|heading|titel|title)\s*:\s*", "", line, flags=re.IGNORECASE
    )
    line = line.strip().strip("\"'«»“”*").rstrip(".!:").strip()
    line = " ".join(
        w for w in line.split() if not NAME_FILLER.match(w)
    )  # "Eventyrlige animationer" -> "Animationer"
    words = line.split()
    if not (NAME_WORDS[0] <= len(words) <= NAME_WORDS[1]) or len(line) > NAME_CHARS:
        return None
    lowered = line.lower()
    if any(len(t.title) > 3 and t.title.lower() in lowered for t in titles):
        return None  # a heading of its own, not a title of the group
    return line[0].upper() + line[1:]


def taste_name(titles, *, row=(), write=None, traits=()):
    """A short heading for a group of liked titles that belong together, or None.

    "Mørke nordiske krimier", "Skæve familiekomedier": what they have in common
    with row (the suggestions shown under the heading), from their genres,
    keywords and plots. Written once per group (titles) and language;
    write: may ask the model now (default: inside background() only);
    traits: what most of the titles share (tag names, from discover_more.group_tags).
    """
    titles = [t for t in titles if t is not None][:NAME_TITLES]
    if len(titles) < 3:
        return None
    lang = _language()
    digest = hashlib.sha1(
        "|".join(sorted(t.content_id for t in titles)).encode(),
        usedforsecurity=False,
    ).hexdigest()[:16]
    key = NAME_KEY.format(lang=lang, digest=digest)
    found = cache.get(key)
    if found is not None or not (BACKGROUND.get() if write is None else write):
        return (
            found and _valid_name(found, titles)
        ) or None  # cleaned again: names kept from before a rule
    from integrations import workers_ai

    if workers_ai.background_left() < NAME_NEURONS:
        return None  # the day's background share is spent: the plain heading, a name another day
    taken = {t.content_id for t in titles}
    row = [t for t in row if t is not None and t.content_id not in taken][:NAME_ROW]
    liked = titles[: NAME_TITLES - len(row) // 2] if row else titles

    def lines(group):
        return "\n".join(
            f"- {t.title_en} ({t.year or ''}): {', '.join(t.genres[:3])}; {', '.join(t.keywords[:6])}. "
            f"{(t.overview_en or '')[:140]}"
            for t in group
        )

    if lang == "da":
        prompt = (
            "En bruger har set og kunnet lide disse film og serier, som hører sammen:\n"
            + lines(liked)
            + "\n\n"
            + ("Under overskriften foreslår vi:\n" + lines(row) + "\n\n" if row else "")
            + (
                "Det de fleste af titlerne har tilfælles: "
                + ", ".join(traits)
                + ".\n\n"
                if traits
                else ""
            )
            + "Giv rækken en kort, præcis overskrift på korrekt, naturligt dansk (2-6 ord) til en "
            "streamingapp, i stil med «Mørke nordiske krimier» eller «Skæve komedier om familier». "
            "Beskriv hvad titlerne har tilfælles: genre, stemning, emne eller sted. Overskriften skal passe "
            "på de fleste af forslagene, ikke kun på nogle af de sete titler. Brug ikke tomme ord "
            "som eventyrlig, spændende, fantastisk eller episk. Nævn ingen titler, personer eller årstal. "
            "Svar kun med overskriften."
        )
    else:
        prompt = (
            "A user watched and liked these films and series, which belong together:\n"
            + lines(liked)
            + "\n\n"
            + ("Under the heading we suggest:\n" + lines(row) + "\n\n" if row else "")
            + (
                "What most of the titles share: " + ", ".join(traits) + ".\n\n"
                if traits
                else ""
            )
            + "Give the row a short, precise heading (2-6 words) for a streaming app, like "
            "“Dark Nordic crime” or “Quirky family comedies”. Say what the titles have in common: genre, "
            "mood, subject or place. The heading must fit most of the suggestions, not only some of "
            "the watched titles. Avoid empty words like adventurous, exciting, amazing or epic. "
            "Name no titles, people or years. Reply with the heading only."
        )
    text = _valid_name(_write(prompt, 24, lang), [*titles, *row])
    cache.set(key, text or "", NAME_SECONDS if text else FAILED_SECONDS)
    return text
