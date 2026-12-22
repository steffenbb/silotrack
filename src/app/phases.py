"""Explicit Viewing Phases: detect cohesive temporal streaks in watch history.

Identifies short-lived thematic or franchise runs ("90'er-science fiction",
"Nordisk krimi", "Gys", or a film-series marathon) inside 14-day windows.
A phase stays active while the user has watched something matching it within
the last 14 days and closes automatically after 14 days of inactivity.

Used in two places:
- Opdag ("Lige nu er du inde i …"): surfaces unwatched Silo titles matching an
  active viewing phase.
- Year Wrapped ("Årets faser"): builds a chronological timeline of the year's
  viewing phases.
"""

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta

from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _

from app import discover, stats_cache
from app.models import Episode, MediaTypes, Movie
from integrations import silo_catalog

logger = logging.getLogger(__name__)

WINDOW_DAYS = 14  # max gap between watches in a phase, and inactivity close threshold
MAX_PHASE_DAYS = 35  # cap a single phase window so long streaks split naturally
MIN_TITLES = 3  # distinct titles needed to call a streak a viewing phase
MIN_GENRE_SHARE = 0.6  # share of distinct titles in window sharing the phase genre
MIN_MODIFIER_SHARE = 0.6  # share needed to qualify a decade/language/country modifier
MIN_DECADE_ONLY_SHARE = 0.75
MIN_PLOT_COHESION = 0.45  # average pairwise cosine similarity for a plot-driven phase
CACHE_SECONDS = 30 * 60

# Broad genres that co-occur on almost everything get a slight tie-break discount
GENERIC_GENRE_WEIGHT = {"drama": 0.82}

# Country adjectives (Danish) for phase labels like "Koreansk thriller"
COUNTRY_ADJECTIVES = {
    "DK": _("Dansk"),
    "SE": _("Svensk"),
    "NO": _("Norsk"),
    "JP": _("Japansk"),
    "KR": _("Koreansk"),
    "FR": _("Fransk"),
    "GB": _("Britisk"),
    "DE": _("Tysk"),
    "IT": _("Italiensk"),
    "ES": _("Spansk"),
}


@dataclass
class _WatchEvent:
    media_type: str
    media_id: str
    title: str
    day: date
    content_id: str = ""
    genres: frozenset = frozenset()
    decade: int | None = None
    language: str = ""
    countries: tuple = ()
    collection_id: str = ""
    keywords: tuple = ()


def _genre_keys_from_names(names):
    keys = set()
    for name in names or ():
        keys.update(discover.GENRE_KEYS_OF_NAME.get(name, ()))
    return frozenset(keys)


def _decade_from_metadata(metadata):
    details = metadata.get("details") or {}
    for field in ("release_date", "first_air_date", "year"):
        raw = str(details.get(field) or "")
        if len(raw) >= 4 and raw[:4].isdigit():
            return discover.decade_of(int(raw[:4]))
    return None


def _lang_from_metadata(metadata):
    details = metadata.get("details") or {}
    raw = str(
        details.get("languages") or details.get("original_language") or ""
    ).lower()
    if "danish" in raw or "dansk" in raw or raw == "da":
        return "da"
    if any(
        w in raw
        for w in ("swedish", "svensk", "norwegian", "norsk", "finnish", "icelandic")
    ):
        return "sv"
    if "korean" in raw:
        return "ko"
    if "japanese" in raw:
        return "ja"
    return ""


def _watch_events(user, *, start=None, end=None, movies=None, episodes=None):
    """Completed movie watches and per-day TV series sittings, enriched with catalog/TMDB metadata."""
    from app import wrapped

    if movies is None:
        movies_qs = Movie.objects.filter(
            user=user, end_date__isnull=False
        ).select_related("item")
        if start is not None:
            movies_qs = movies_qs.filter(end_date__gte=start)
        if end is not None:
            movies_qs = movies_qs.filter(end_date__lt=end)
        movies = movies_qs.order_by("end_date")
    if episodes is None:
        episodes_qs = Episode.objects.filter(
            related_season__user=user,
            end_date__isnull=False,
        ).select_related("item", "related_season__related_tv__item")
        if start is not None:
            episodes_qs = episodes_qs.filter(end_date__gte=start)
        if end is not None:
            episodes_qs = episodes_qs.filter(end_date__lt=end)
        episodes = episodes_qs.order_by("end_date")

    raw = []
    for movie in movies:
        day = timezone.localtime(movie.end_date).date()
        raw.append(("movie", str(movie.item.media_id), movie.item.title, day))

    seen_sittings = set()
    for episode in episodes:
        tv_item = episode.related_season.related_tv.item
        day = timezone.localtime(episode.end_date).date()
        sitting = (str(tv_item.media_id), day)
        if sitting in seen_sittings:
            continue
        seen_sittings.add(sitting)
        raw.append(("tv", str(tv_item.media_id), tv_item.title, day))

    if not raw:
        return []

    catalog_index = {}
    try:
        catalog_index = silo_catalog.lookup_many((m, mid) for m, mid, _t, _d in raw)
    except Exception:
        logger.debug("Catalog lookup unavailable for viewing phases", exc_info=True)

    missing_pairs = [
        (MediaTypes.MOVIE.value if m == "movie" else MediaTypes.TV.value, mid)
        for m, mid, _t, _d in raw
        if (m, mid) not in catalog_index
    ]
    meta_by_pair = wrapped._metadata_many(missing_pairs) if missing_pairs else {}

    events = []
    for media_type, media_id, title_text, day in raw:
        cat = catalog_index.get((media_type, media_id))
        if cat is not None:
            events.append(
                _WatchEvent(
                    media_type=media_type,
                    media_id=media_id,
                    title=cat.title or title_text,
                    day=day,
                    content_id=cat.content_id,
                    genres=frozenset(discover.genre_keys(cat)),
                    decade=discover.decade_of(cat.year),
                    language=cat.language or "",
                    countries=tuple(cat.countries or ()),
                    collection_id=cat.collection_id or "",
                    keywords=tuple(cat.keywords or ()),
                ),
            )
            continue
        mt = MediaTypes.MOVIE.value if media_type == "movie" else MediaTypes.TV.value
        meta = meta_by_pair.get((mt, media_id), {})
        events.append(
            _WatchEvent(
                media_type=media_type,
                media_id=media_id,
                title=title_text,
                day=day,
                genres=_genre_keys_from_names(meta.get("genres")),
                decade=_decade_from_metadata(meta),
                language=_lang_from_metadata(meta),
            ),
        )
    events.sort(key=lambda e: (e.day, e.media_type, e.media_id))
    return events


def _split_bursts(events):
    """Split sorted events wherever consecutive watches are more than WINDOW_DAYS apart."""
    if not events:
        return []
    bursts = [[events[0]]]
    for event in events[1:]:
        if (event.day - bursts[-1][-1].day).days > WINDOW_DAYS:
            bursts.append([event])
        else:
            bursts[-1].append(event)
    return bursts


def _unique_titles(events):
    """Deduplicate events by (media_type, media_id), keeping chronological order."""
    seen = set()
    unique = []
    for event in events:
        key = (event.media_type, event.media_id)
        if key not in seen:
            seen.add(key)
            unique.append(event)
    return unique


def _plot_cohesion(events, vectors):
    """Average pairwise cosine similarity of plot vectors for events that have one, or 0.0."""
    import numpy as np

    vecs = [
        vectors[e.content_id]
        for e in events
        if e.content_id and e.content_id in vectors
    ]
    if len(vecs) < MIN_TITLES:
        return 0.0
    mat = np.stack(vecs)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 1e-6, norms, 1.0)
    unit = mat / norms
    sim = unit @ unit.T
    n = len(vecs)
    triu = np.triu_indices(n, k=1)
    return float(np.mean(sim[triu])) if len(triu[0]) else 0.0


def _franchise_label(events):
    """Short human label for a franchise streak from its titles (longest shared prefix or first title)."""
    titles = [e.title for e in events if e.title]
    if not titles:
        return _("Filmserie-maraton")
    words_list = [t.replace(":", " ").replace("-", " ").split() for t in titles]
    prefix = []
    for group in zip(*words_list, strict=False):
        if len({w.casefold() for w in group}) == 1:
            prefix.append(group[0])
        else:
            break
    base = " ".join(prefix).strip(" :-–")
    if len(base) >= 3:
        return _("%(name)s-maraton") % {"name": base}
    return _("%(name)s-maraton") % {"name": titles[0]}


def _phase_query(*, genre="", decade=None, lang="", country=""):
    return discover.Filters(
        genre=genre, decade=decade, lang=lang, country=country
    ).query()


def _format_label(*, genre="", decade=None, lang="", country=""):
    """Build a natural Danish/localized label like "90'er-science fiction" or "Nordisk krimi"."""
    genre_label = str(discover.GENRES[genre][0]) if genre in discover.GENRES else ""
    if genre == "animation" and (lang == "ja" or country == "JP"):
        return _("Anime")
    prefix = ""
    if lang == "da":
        prefix = str(_("Dansk"))
    elif lang == "nordic":
        prefix = str(_("Nordisk"))
    elif country in COUNTRY_ADJECTIVES:
        prefix = str(COUNTRY_ADJECTIVES[country])
    if decade and genre_label:
        short_dec = f"{decade % 100:02d}'er" if decade >= 1920 else f"{decade}'erne"
        base = f"{short_dec}-{genre_label.lower()}"
        return f"{prefix} {base}".strip() if prefix else base
    if prefix and genre_label:
        return f"{prefix} {genre_label.lower()}"
    if genre_label:
        return genre_label
    if decade:
        return f"{decade}'erne"
    if prefix:
        return prefix
    return _("Tema-fase")


def _evaluate_window(events, vectors):
    """Describe the strongest cohesive phase in a window of events, or None."""
    unique = _unique_titles(events)
    if len(unique) < MIN_TITLES:
        return None
    n = len(unique)
    cohesion = _plot_cohesion(unique, vectors)

    # 1. Dominant genre check
    genre_counts = Counter()
    for e in unique:
        for g in e.genres:
            if g in discover.GENRES:
                genre_counts[g] += 1

    best_genre, best_count, best_score = "", 0, 0.0
    for g, cnt in genre_counts.items():
        if cnt < MIN_TITLES:
            continue
        share = cnt / n
        if share < MIN_GENRE_SHARE and not (
            share >= 0.5 and cohesion >= MIN_PLOT_COHESION
        ):
            continue
        weighted = share * GENERIC_GENRE_WEIGHT.get(g, 1.0)
        if weighted > best_score or (weighted == best_score and cnt > best_count):
            best_genre, best_count, best_score = g, cnt, weighted

    # 2. Dominant decade check (modifier or standalone if very strong)
    matching = [e for e in unique if best_genre in e.genres] if best_genre else unique
    m = len(matching)

    decades = Counter(e.decade for e in matching if e.decade)
    top_decade, dec_cnt = decades.most_common(1)[0] if decades else (None, 0)
    use_decade = (
        top_decade
        if top_decade
        and dec_cnt / m >= (MIN_MODIFIER_SHARE if best_genre else MIN_DECADE_ONLY_SHARE)
        else None
    )

    # 3. Language / Nordic / Country modifier
    langs = Counter(e.language for e in matching if e.language)
    use_lang = ""
    use_country = ""
    if langs.get("da", 0) / m >= MIN_MODIFIER_SHARE:
        use_lang = "da"
    elif (
        sum(langs.get(code, 0) for code in ("da", *discover.NORDIC)) / m
        >= MIN_MODIFIER_SHARE
    ):
        use_lang = "nordic"
    else:
        countries = Counter(
            c for e in matching for c in e.countries[:1] if c and c != "US"
        )
        top_country, c_cnt = countries.most_common(1)[0] if countries else ("", 0)
        if top_country in COUNTRY_ADJECTIVES and c_cnt / m >= MIN_MODIFIER_SHARE:
            use_country = top_country

    if best_genre:
        kind = "genre"
        strength = round(max(best_count / n, cohesion), 3)
        matched_events = matching
    elif use_decade and len(unique) >= 4:
        kind = "decade"
        strength = round(dec_cnt / n, 3)
        matched_events = [e for e in unique if e.decade == use_decade]
    elif cohesion >= MIN_PLOT_COHESION:
        kind = "theme"
        strength = round(cohesion, 3)
        matched_events = unique
    else:
        return None

    label = _format_label(
        genre=best_genre, decade=use_decade, lang=use_lang, country=use_country
    )
    key = f"{kind}:{best_genre}:{use_decade or ''}:{use_lang or use_country}"
    return {
        "key": key,
        "kind": kind,
        "label": label,
        "genre": best_genre,
        "decade": use_decade,
        "lang": use_lang,
        "country": use_country,
        "collection_id": "",
        "start_date": events[0].day,
        "end_date": events[-1].day,
        "count": len(matched_events),
        "titles": [e.title for e in matched_events[:4]],
        "seed_ids": [e.content_id for e in matched_events if e.content_id],
        "cohesion": strength,
        "query": _phase_query(
            genre=best_genre, decade=use_decade, lang=use_lang, country=use_country
        ),
    }


def _extract_burst_phases(burst, vectors):
    """Find franchise and thematic/genre phases within a single contiguous watch burst."""
    phases = []
    used_indices = set()

    # Pass A: Franchise / film-series runs (>= MIN_TITLES distinct films in the same collection_id)
    by_col = {}
    for idx, event in enumerate(burst):
        if event.collection_id:
            by_col.setdefault(event.collection_id, []).append((idx, event))
    for col_id, pairs in by_col.items():
        unique_col = _unique_titles([e for _i, e in pairs])
        if len(unique_col) < MIN_TITLES:
            continue
        col_events = [e for _i, e in pairs]
        phases.append(
            {
                "key": f"franchise:{col_id}",
                "kind": "franchise",
                "label": _franchise_label(unique_col),
                "genre": next(iter(unique_col[0].genres), ""),
                "decade": None,
                "lang": "",
                "country": "",
                "collection_id": col_id,
                "start_date": col_events[0].day,
                "end_date": col_events[-1].day,
                "count": len(unique_col),
                "titles": [e.title for e in unique_col[:4]],
                "seed_ids": [e.content_id for e in unique_col if e.content_id],
                "cohesion": 1.0,
                "query": _phase_query(genre=next(iter(unique_col[0].genres), "")),
            }
        )
        used_indices.update(i for i, _e in pairs)

    # Pass B: Thematic / genre / decade phases on remaining events
    remaining = [e for i, e in enumerate(burst) if i not in used_indices]
    i = 0
    while i < len(remaining):
        best = None
        best_end = i
        j = i
        while (
            j < len(remaining)
            and (remaining[j].day - remaining[i].day).days <= MAX_PHASE_DAYS
        ):
            window = remaining[i : j + 1]
            candidate = _evaluate_window(window, vectors)
            if candidate is not None and (
                best is None
                or (candidate["count"], candidate["cohesion"])
                >= (best["count"], best["cohesion"])
            ):
                best = candidate
                best_end = j
            j += 1
        if best is not None:
            phases.append(best)
            i = best_end + 1
        else:
            i += 1

    phases.sort(key=lambda p: (p["start_date"], p["end_date"]))
    return phases


def _merge_adjacent(phases):
    """Merge consecutive phases with the same key separated by at most WINDOW_DAYS."""
    if not phases:
        return []
    merged = [dict(phases[0])]
    for phase in phases[1:]:
        prev = merged[-1]
        if (
            prev["key"] == phase["key"]
            and (phase["start_date"] - prev["end_date"]).days <= WINDOW_DAYS
        ):
            prev["end_date"] = max(prev["end_date"], phase["end_date"])
            prev["count"] += phase["count"]
            combined_titles = list(dict.fromkeys([*prev["titles"], *phase["titles"]]))
            prev["titles"] = combined_titles[:4]
            prev["seed_ids"] = list(
                dict.fromkeys([*prev["seed_ids"], *phase["seed_ids"]])
            )
            prev["cohesion"] = max(prev["cohesion"], phase["cohesion"])
        else:
            merged.append(dict(phase))
    return merged


def detect_phases(user, *, start=None, end=None, now=None, movies=None, episodes=None):
    """Detect all viewing phases for a user in [start, end], sorted chronologically.

    A phase is marked active=True iff its last watch is within WINDOW_DAYS of `now`.
    """
    events = _watch_events(user, start=start, end=end, movies=movies, episodes=episodes)
    if len(events) < MIN_TITLES:
        return []

    vectors = {}
    cids = [e.content_id for e in events if e.content_id]
    if cids:
        try:
            from app import taste_model

            vectors = taste_model.plot_vectors(cids)
        except Exception:
            logger.debug("Plot vectors unavailable for viewing phases", exc_info=True)

    raw_phases = []
    for burst in _split_bursts(events):
        raw_phases.extend(_extract_burst_phases(burst, vectors))

    phases = _merge_adjacent(raw_phases)
    today = timezone.localtime(now).date() if now else timezone.localdate()
    for phase in phases:
        phase["active"] = 0 <= (today - phase["end_date"]).days <= WINDOW_DAYS
    return phases


def active_phase(user, *, now=None):
    """The user's currently active viewing phase (within the last 14 days), or None."""
    reference = now or timezone.now()
    if now is None:
        key = stats_cache.key(user, "active-phase-1")
        cached = cache.get(key)
        if cached is not None:
            return cached or None
    lookback = reference - timedelta(days=MAX_PHASE_DAYS + WINDOW_DAYS)
    found = detect_phases(
        user, start=lookback, end=reference + timedelta(days=1), now=reference
    )
    active = [p for p in found if p["active"]]
    chosen = active[-1] if active else None
    if now is None:
        cache.set(
            stats_cache.key(user, "active-phase-1"), chosen or False, CACHE_SECONDS
        )
    return chosen


def phase_cards(user, limit=18, *, now=None):
    """{"phase", "cards", "query"} for Opdag's active viewing phase row, or None."""
    phase = active_phase(user, now=now)
    if phase is None:
        return None
    ctx = discover.context(user)
    titles = []
    if phase["kind"] == "franchise" and phase["collection_id"]:
        in_col = [
            t
            for t in silo_catalog.by_collection(user, phase["collection_id"])
            if (t.media_type, t.tmdb_id) not in ctx.seen
            and (t.media_type, t.tmdb_id) not in ctx.blocked
        ]
        titles.extend(in_col)

    if len(titles) < limit and (
        phase["genre"] or phase["decade"] or phase["lang"] or phase["country"]
    ):
        filters = discover.Filters(
            genre=phase["genre"],
            decade=phase["decade"],
            lang=phase["lang"],
            country=phase["country"],
        )
        where, params = discover._where(filters)
        if titles:
            where += " AND t.content_id NOT IN (SELECT unnest(strs($have_ids)))"
            params["have_ids"] = [t.content_id for t in titles]
        found = discover.scored_titles(
            user, ctx, where, params, limit=limit - len(titles)
        )
        titles.extend(t for t, _m in found)

    if len(titles) < 4 and phase["seed_ids"]:
        from app import taste_model

        sim_ids = []
        for seed in phase["seed_ids"][:3]:
            for cid, _score in taste_model.similar(seed, limit=12):
                if cid not in sim_ids and cid not in phase["seed_ids"]:
                    sim_ids.append(cid)
        if sim_ids:
            found = discover.scored_titles(
                user,
                ctx,
                "NOT s.seen AND t.content_id IN (SELECT unnest(strs($sim_ids)))",
                {"sim_ids": sim_ids},
                limit=limit - len(titles),
            )
            have = {t.content_id for t in titles}
            titles.extend(t for t, _m in found if t.content_id not in have)

    if not titles:
        return None
    return {
        "phase": phase,
        "cards": discover.cards(titles[:limit], ctx),
        "query": phase["query"],
    }


def yearly_phases(user, year, limit=6, *, movies=None, episodes=None):
    """Chronological list of distinct viewing phases in `year`, for SiloTrack Wrapped."""
    start = timezone.make_aware(timezone.datetime(year, 1, 1))
    end = timezone.make_aware(timezone.datetime(year + 1, 1, 1))
    found = detect_phases(user, start=start, end=end, movies=movies, episodes=episodes)
    if not found:
        return []
    # Keep the most substantial phases if a heavy viewer had more than `limit`
    if len(found) > limit:
        top = sorted(found, key=lambda p: (p["count"], p["cohesion"]), reverse=True)[
            :limit
        ]
        found = sorted(top, key=lambda p: (p["start_date"], p["end_date"]))
    return found
