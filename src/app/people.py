"""People and film collections from TMDB, cached.

- person(): a director's or actor's page: photo, short biography and every
  film and series they made or were in.
- title_people(): who directed or created a title and its main cast.
- collection(): the films of a TMDB collection (a film series), in order.

Every answer is cached, so pages ask TMDB at most once a day per person,
title or collection.
"""

import logging

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils.text import slugify

from app.providers import services, tmdb

logger = logging.getLogger(__name__)

PERSON_SECONDS = 24 * 60 * 60
CREDITS_SECONDS = 7 * 24 * 60 * 60
COLLECTION_SECONDS = 24 * 60 * 60
PROFILE_SIZE = "w342"
# Crew jobs that say who made a title
MAKER_JOBS = {"Director", "Screenplay", "Writer", "Creator", "Novel"}


def _image(path, size="w500"):
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else ""


def _get(path, **params):
    return services.api_request(
        "tmdb",
        "GET",
        f"{tmdb.base_url}{path}",
        params={**tmdb.base_params, **params},
    )


def title_url(media_type, tmdb_id, title):
    """A TMDB title's page in SiloTrack."""
    return reverse(
        "media_details",
        args=["tmdb", media_type, tmdb_id, slugify(title) or "-"],
    )


def person_url(person_id, name):
    """A person's page in SiloTrack."""
    return reverse("person", args=[person_id, slugify(name) or "-"])


def _credit(entry, role):
    media_type = "movie" if entry.get("media_type") == "movie" else "tv"
    title = entry.get("title") or entry.get("name") or ""
    date = entry.get("release_date") or entry.get("first_air_date") or ""
    return {
        "media_type": media_type,
        "tmdb_id": str(entry["id"]),
        "title": title,
        "year": int(date[:4]) if date[:4].isdigit() else None,
        "image": _image(entry.get("poster_path")),
        "role": role,
        "vote_count": int(entry.get("vote_count") or 0),
        "popularity": float(entry.get("popularity") or 0),
        "url": title_url(media_type, entry["id"], title),
    }


def person(person_id):
    """A person's details and credits, or None when TMDB has no such person."""
    key = f"tmdb-person-{person_id}-{settings.TMDB_LANG}"
    found = cache.get(key)
    if found is not None:
        return found or None
    try:
        answer = _get(f"/person/{person_id}", append_to_response="combined_credits")
    except Exception as error:  # noqa: BLE001 - shown as "not found"
        logger.info("TMDB person %s: %s", person_id, error)
        cache.set(key, {}, 60 * 60)
        return None
    combined_credits = answer.get("combined_credits") or {}
    made, acted = {}, {}
    for entry in combined_credits.get("crew") or []:
        if entry.get("media_type") not in ("movie", "tv"):
            continue
        if entry.get("job") in MAKER_JOBS or entry.get("department") == "Directing":
            found_credit = made.get((entry["media_type"], entry["id"]))
            if found_credit is None:
                made[(entry["media_type"], entry["id"])] = _credit(
                    entry, entry.get("job") or ""
                )
    for entry in combined_credits.get("cast") or []:
        if entry.get("media_type") not in ("movie", "tv"):
            continue
        # Talk shows and award shows list everyone as a guest
        if (
            entry.get("media_type") == "tv"
            and (entry.get("episode_count") or 0) < 2
            and not entry.get("character")
        ):
            continue
        acted.setdefault(
            (entry["media_type"], entry["id"]),
            _credit(entry, entry.get("character") or ""),
        )
    result = {
        "id": str(answer.get("id") or person_id),
        "name": answer.get("name") or "",
        "image": _image(answer.get("profile_path"), PROFILE_SIZE),
        "biography": answer.get("biography") or "",
        "department": answer.get("known_for_department") or "",
        "birthday": answer.get("birthday") or "",
        "deathday": answer.get("deathday") or "",
        "place_of_birth": answer.get("place_of_birth") or "",
        "made": sorted(made.values(), key=lambda c: c["year"] or 0, reverse=True),
        "acted": sorted(acted.values(), key=lambda c: c["year"] or 0, reverse=True),
    }
    cache.set(key, result, PERSON_SECONDS)
    return result


def title_people(media_type, tmdb_id):
    """Who made a title and its main cast: {"makers": [...], "cast": [...]}."""
    kind = "movie" if media_type == "movie" else "tv"
    key = f"tmdb-title-people-{kind}-{tmdb_id}"
    found = cache.get(key)
    if found is not None:
        return found
    try:
        if kind == "movie":
            answer = _get(f"/movie/{tmdb_id}/credits")
            creators = []
        else:
            details = _get(f"/tv/{tmdb_id}", append_to_response="aggregate_credits")
            answer = details.get("aggregate_credits") or {}
            creators = details.get("created_by") or []
    except Exception as error:  # noqa: BLE001 - the page shows no people then
        logger.info("TMDB credits for %s %s: %s", kind, tmdb_id, error)
        return {"makers": [], "cast": []}
    makers = {}
    for person_entry in creators:
        makers[str(person_entry["id"])] = {
            "id": str(person_entry["id"]),
            "name": person_entry.get("name") or "",
            "job": "Creator",
            "image": _image(person_entry.get("profile_path"), PROFILE_SIZE),
        }
    for entry in answer.get("crew") or []:
        jobs = (
            [entry.get("job")]
            if entry.get("job")
            else [j.get("job") for j in entry.get("jobs") or []]
        )
        job = next((j for j in jobs if j in MAKER_JOBS), None)
        if job is None or str(entry["id"]) in makers:
            continue
        makers[str(entry["id"])] = {
            "id": str(entry["id"]),
            "name": entry.get("name") or "",
            "job": job,
            "image": _image(entry.get("profile_path"), PROFILE_SIZE),
        }
    order = {"Director": 0, "Creator": 0, "Screenplay": 1, "Writer": 1, "Novel": 2}
    result = {
        "makers": sorted(makers.values(), key=lambda m: order.get(m["job"], 3))[:6],
        "cast": [
            {
                "id": str(entry["id"]),
                "name": entry.get("name") or "",
                "image": _image(entry.get("profile_path"), PROFILE_SIZE),
            }
            for entry in (answer.get("cast") or [])[:12]
        ],
    }
    cache.set(key, result, CREDITS_SECONDS)
    return result


def collection(collection_id):
    """A film collection: {"id", "name", "image", "parts": [...]} or None."""
    key = f"tmdb-collection-{collection_id}-{settings.TMDB_LANG}"
    found = cache.get(key)
    if found is not None:
        return found or None
    try:
        answer = _get(f"/collection/{collection_id}")
    except Exception as error:  # noqa: BLE001
        logger.info("TMDB collection %s: %s", collection_id, error)
        cache.set(key, {}, 60 * 60)
        return None
    parts = [
        _credit({**part, "media_type": "movie"}, "")
        for part in answer.get("parts") or []
        if part.get("release_date")
    ]
    parts.sort(key=lambda p: (p["year"] or 9999, p["title"]))
    result = {
        "id": str(answer.get("id") or collection_id),
        "name": answer.get("name") or "",
        "image": _image(answer.get("poster_path")),
        "backdrop": _image(answer.get("backdrop_path"), "w1280"),
        "parts": parts,
    }
    cache.set(key, result, COLLECTION_SECONDS)
    return result


def search_people(query):
    """People matching a name, most known first."""
    query = (query or "").strip()
    if len(query) < 2:
        return []
    key = f"tmdb-people-search-{slugify(query)}"
    found = cache.get(key)
    if found is not None:
        return found
    try:
        answer = _get("/search/person", query=query)
    except Exception as error:  # noqa: BLE001
        logger.info("TMDB person search %s: %s", query, error)
        return []
    result = [
        {
            "id": str(entry["id"]),
            "name": entry.get("name") or "",
            "image": _image(entry.get("profile_path"), PROFILE_SIZE),
            "department": entry.get("known_for_department") or "",
            "url": person_url(entry["id"], entry.get("name") or ""),
        }
        for entry in (answer.get("results") or [])[:12]
    ]
    cache.set(key, result, PERSON_SECONDS)
    return result
