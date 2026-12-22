"""One search for everything: films, series and people together, as TMDB ranks them.

The search box has no type to pick: TMDB's multi search ranks films, series and
people against each other, the page filters them afterwards. The box also
suggests titles while the user types (suggest()).
"""

import hashlib
import logging
import re

from django.core.cache import cache

from app.providers import services, tmdb

logger = logging.getLogger(__name__)

SEARCH_SECONDS = 24 * 60 * 60
SUGGESTED = 7  # suggestions under the box
KINDS = ("movie", "tv", "person")


def _key(query, page, adult):
    digest = hashlib.sha1(query.lower().encode()).hexdigest()[:16]  # noqa: S324 - a cache key
    return f"search-all-{digest}-{page}-{int(adult)}"


def search(query, page=1, *, adult=False):
    """{"results": [{"kind", ...}], "page", "total_pages"} for a query; kinds movie, tv and person."""
    query = " ".join((query or "").split())
    if not query:
        return {"results": [], "page": 1, "total_pages": 0}
    key = _key(query, page, adult)
    found = cache.get(key)
    if found is not None:
        return found
    params = {**tmdb.base_params, "query": query, "page": page}
    if adult:
        params["include_adult"] = "true"
    try:
        answer = services.api_request(
            "tmdb", "GET", f"{tmdb.base_url}/search/multi", params=params
        )
    except Exception as error:  # noqa: BLE001 - the page says nothing was found
        logger.info("TMDB multi search %r: %s", query, error)
        return {"results": [], "page": page, "total_pages": 0}
    results = []
    for entry in answer.get("results") or []:
        kind = entry.get("media_type")
        if kind in ("movie", "tv"):
            results.append(
                {
                    "kind": kind,
                    "media_id": entry["id"],
                    "source": "tmdb",
                    "media_type": kind,
                    "title": tmdb.get_title(entry),
                    "image": tmdb.get_image_url(entry.get("poster_path")),
                    "release_year": tmdb.get_release_year(entry),
                    "popularity": entry.get("popularity") or 0,
                }
            )
        elif kind == "person":
            from app import people

            results.append(
                {
                    "kind": "person",
                    "id": str(entry["id"]),
                    "name": entry.get("name") or "",
                    "image": f"https://image.tmdb.org/t/p/w185{entry['profile_path']}"
                    if entry.get("profile_path")
                    else "",
                    "department": entry.get("known_for_department") or "",
                    "known_for": [
                        tmdb.get_title(k) for k in (entry.get("known_for") or [])[:2]
                    ],
                    "url": people.person_url(entry["id"], entry.get("name") or ""),
                    "popularity": entry.get("popularity") or 0,
                }
            )
    found = {
        "results": _ranked(query, results),
        "page": page,
        "total_pages": answer.get("total_pages") or 0,
    }
    cache.set(key, found, SEARCH_SECONDS)
    return found


def _name(result):
    return (result.get("title") or result.get("name") or "").lower()


def _ranked(query, results):
    """TMDB's order, with the titles and people named just what was searched first.

    "Borgen" finds the series Borgen before a film that only has the word in
    its plot; among equally good names TMDB's order (relevance, popularity) holds.
    """
    wanted = query.lower()
    words = set(re.findall(r"\w+", wanted))

    def fit(pair):
        position, result = pair
        name = _name(result)
        if name == wanted:
            grade = 0
        elif name.startswith(wanted):
            grade = 1
        elif words and words <= set(re.findall(r"\w+", name)):
            grade = 2
        else:
            grade = 3
        return grade, position

    return [r for _p, r in sorted(enumerate(results), key=fit)]


def counts(results):
    """{"all", "movie", "tv", "person"}: how many of each, for the filter chips."""
    found = dict.fromkeys(KINDS, 0)
    for result in results:
        found[result["kind"]] += 1
    return {"all": len(results), **found}


def with_silo(results):
    """The results, film and series ones marked in_silo when Silo has them."""
    from integrations import silo_catalog

    keys = [
        (r["media_type"], str(r["media_id"])) for r in results if r["kind"] != "person"
    ]
    try:
        found = silo_catalog.lookup_many(keys)
    except Exception:
        logger.debug("Silo lookup for search", exc_info=True)
        found = {}
    for result in results:
        if result["kind"] != "person":
            result["in_silo"] = (result["media_type"], str(result["media_id"])) in found
    return results


def suggest(query, *, adult=False):
    """The first few results for the box while typing (titles in Silo a little earlier)."""
    query = " ".join((query or "").split())
    if len(query) < 2:
        return []
    results = with_silo(list(search(query, adult=adult)["results"][: SUGGESTED * 2]))
    # Equally good names: the one that can be watched now first
    ordered = sorted(
        enumerate(results), key=lambda p: p[0] - (3 if p[1].get("in_silo") else 0)
    )
    return [r for _p, r in ordered][:SUGGESTED]
