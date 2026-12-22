"""What Silo knows about one title, for its SiloTrack page.

In the library: the versions Silo has (4K, HDR, audio and subtitle
languages) and, for a series, where the user is and the next episode to
play. Not in the library: whether the user can request it, and how an
earlier request is doing.
"""

import logging

from django.conf import settings
from django.core.cache import cache
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from app.models import TV, Episode, MediaTypes
from integrations import silo, silo_lists

logger = logging.getLogger(__name__)

CACHE_SECONDS = 5 * 60

LANGUAGES = {
    "da": _("Dansk"),
    "dan": _("Dansk"),
    "en": _("Engelsk"),
    "eng": _("Engelsk"),
    "sv": _("Svensk"),
    "swe": _("Svensk"),
    "no": _("Norsk"),
    "nb": _("Norsk"),
    "nor": _("Norsk"),
    "nob": _("Norsk"),
    "fi": _("Finsk"),
    "fin": _("Finsk"),
    "de": _("Tysk"),
    "deu": _("Tysk"),
    "ger": _("Tysk"),
    "fr": _("Fransk"),
    "fra": _("Fransk"),
    "fre": _("Fransk"),
    "es": _("Spansk"),
    "spa": _("Spansk"),
    "it": _("Italiensk"),
    "ita": _("Italiensk"),
    "ja": _("Japansk"),
    "jpn": _("Japansk"),
    "ko": _("Koreansk"),
    "kor": _("Koreansk"),
    "nl": _("Hollandsk"),
    "nld": _("Hollandsk"),
    "dut": _("Hollandsk"),
    "pl": _("Polsk"),
    "pol": _("Polsk"),
    "pt": _("Portugisisk"),
    "por": _("Portugisisk"),
    "ru": _("Russisk"),
    "rus": _("Russisk"),
    "zh": _("Kinesisk"),
    "chi": _("Kinesisk"),
    "zho": _("Kinesisk"),
    "hi": _("Hindi"),
    "hin": _("Hindi"),
    "is": _("Islandsk"),
    "isl": _("Islandsk"),
    "ice": _("Islandsk"),
    "ar": _("Arabisk"),
    "ara": _("Arabisk"),
    "tr": _("Tyrkisk"),
    "tur": _("Tyrkisk"),
}

REQUEST_STATES = {
    "pending": _("Venter på godkendelse"),
    "approved": _("Godkendt"),
    "processing": _("Hentes"),
    "partially_available": _("Delvist tilgængelig"),
    "available": _("Tilgængelig"),
    "completed": _("Tilgængelig"),
    "declined": _("Afvist"),
    "cancelled": _("Annulleret"),
    "failed": _("Mislykkedes"),
}


def language_name(code):
    """Return a Danish name for a language code, or the code."""
    if not code:
        return ""
    code = str(code).lower().split("-")[0]
    return LANGUAGES.get(code, code.upper())


def _languages(tracks):
    names = []
    for track in tracks or []:
        if not isinstance(track, dict):
            continue
        name = language_name(track.get("language") or track.get("lang"))
        if name and name not in names:
            names.append(name)
    return names


def _resolution_label(resolution):
    text = str(resolution or "").lower()
    if "2160" in text or "4k" in text or "uhd" in text:
        return "4K"
    if "1080" in text:
        return "1080p"
    if "720" in text:
        return "720p"
    return str(resolution or "").upper() or ""


def versions_summary(item):
    """Badges for what Silo has of a title: resolution, HDR and languages."""
    versions = item.get("versions") or []
    resolutions = []
    hdr = False
    audio = []
    subtitles = _languages(item.get("subtitles"))
    for version in versions:
        label = _resolution_label(version.get("resolution"))
        if label and label not in resolutions:
            resolutions.append(label)
        hdr = hdr or bool(version.get("hdr"))
        for name in _languages(version.get("audio_tracks")):
            if name not in audio:
                audio.append(name)
        for name in _languages(version.get("subtitle_tracks")):
            if name not in subtitles:
                subtitles.append(name)
    order = {"4K": 0, "1080p": 1, "720p": 2}
    resolutions.sort(key=lambda r: order.get(r, 9))
    return {
        "resolutions": resolutions,
        "hdr": hdr,
        "audio": audio[:6],
        "subtitles": subtitles[:8],
        "danish_audio": "Dansk" in audio,
        "danish_subtitles": "Dansk" in subtitles,
    }


def _last_watched_episode(user, tmdb_id):
    """Return (season, episode) of the latest watched episode, or None."""
    tv = TV.objects.filter(
        user=user,
        item__media_id=str(tmdb_id),
        item__media_type=MediaTypes.TV.value,
    ).first()
    if tv is None:
        return None
    episode = (
        Episode.objects.filter(related_season__related_tv=tv, end_date__isnull=False)
        .select_related("item")
        .order_by("-item__season_number", "-item__episode_number")
        .first()
    )
    if episode is None:
        return None
    return episode.item.season_number, episode.item.episode_number


def next_episode(client, series_id, last):
    """Return the Silo episode after (season, episode), or None."""
    season, number = last
    for season_number, after in ((season, number), (season + 1, 0)):
        try:
            episodes = client.season_episodes(series_id, season_number)
        except silo.SiloError:
            continue
        later = sorted(
            (e for e in episodes if (e.get("episode_number") or 0) > after),
            key=lambda e: e.get("episode_number") or 0,
        )
        if later:
            return {**later[0], "season_number": season_number}
    return None


def last_watched_episode(user, tmdb_id):
    """The user's last watched episode of a series (season, episode), or None."""
    return _last_watched_episode(user, tmdb_id)


def series_progress(user, client, content_id, item, tmdb_id):
    """Where the user is in a series and the next episode to play."""
    state = item.get("user_state") or {}
    last = _last_watched_episode(user, tmdb_id)
    progress = {
        "watched": state.get("watched_count"),
        "unplayed": state.get("unplayed_count"),
        "finished": bool(state.get("played")),
        "last": last,
        "next": None,
    }
    if last:
        upcoming = next_episode(client, content_id, last)
        if upcoming:
            progress["next"] = {
                "season": upcoming["season_number"],
                "episode": upcoming.get("episode_number"),
                "title": upcoming.get("title") or "",
                "watch_url": f"{settings.SILO_URL}/watch/"
                f"{upcoming.get('content_id') or upcoming.get('id')}",
            }
    return progress


def request_state(client, media_type, tmdb_id):
    """Whether the title can be requested, and how a request is doing."""
    kind = "movie" if media_type == MediaTypes.MOVIE.value else "series"
    try:
        detail = client.get(f"/requests/detail/{kind}/{tmdb_id}")
    except silo.SiloAuthError:
        return {"needs_login": True}
    except silo.SiloError as error:
        logger.info("No request detail for %s %s: %s", kind, tmdb_id, error)
        return None
    request = detail.get("request") or {}
    state = request.get("state") or ""
    return {
        "kind": kind,
        "available": detail.get("availability") == "available",
        "requestable": bool(request.get("requestable")),
        "reason": request.get("reason") or "",
        "state": state,
        "state_label": REQUEST_STATES.get(state, state),
        "mine": bool(request.get("requested_by_viewer")),
        "following": bool(request.get("following")),
        "title": detail.get("title") or "",
        "year": detail.get("year"),
        "poster_path": detail.get("poster_path") or "",
        "tvdb_id": detail.get("tvdb_id"),
        "imdb_id": detail.get("imdb_id") or "",
    }


def title_info(user, media_type, tmdb_id):
    """Everything the title page's Silo panel shows, or None."""
    client = silo.client_for(user)
    if client is None:
        return None
    key = f"silo-title-{user.id}-{media_type}-{tmdb_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    lookup_type = (
        MediaTypes.MOVIE.value
        if media_type == MediaTypes.MOVIE.value
        else MediaTypes.TV.value
    )
    info = {"in_silo": False}
    try:
        content_id = silo_lists.content_id_for(client, lookup_type, tmdb_id)
        if content_id:
            item = client.item(content_id)
            info.update(
                in_silo=True,
                content_id=content_id,
                item_url=f"{settings.SILO_URL}/item/{content_id}",
                versions=versions_summary(item),
            )
            if lookup_type == MediaTypes.TV.value:
                info["series"] = series_progress(
                    user, client, content_id, item, tmdb_id
                )
            else:
                info["watch_url"] = f"{settings.SILO_URL}/watch/{content_id}"
                info["resume"] = resume_point(item)
        else:
            info["request"] = request_state(client, lookup_type, tmdb_id)
    except silo.SiloError as error:
        logger.info("Silo title panel for %s %s: %s", media_type, tmdb_id, error)
        return None
    cache.set(key, info, CACHE_SECONDS)
    return info


def resume_point(item):
    """Where the user stopped in a film, or None: {"minutes", "left", "percent"}."""
    position = float(item.get("position_seconds") or 0)
    duration = (
        float(item.get("duration_seconds") or 0) or float(item.get("runtime") or 0) * 60
    )
    if position < 60 or not duration or position >= duration * 0.97:
        return None
    return {
        "minutes": round(position / 60),
        "left": max(1, round((duration - position) / 60)),
        "percent": round(position * 100 / duration),
    }


MY_REQUESTS_CACHE_SECONDS = 120


def _my_requests_key(user_id):
    return f"silo-my-requests-{user_id}"


def forget(user, media_type, tmdb_id):
    """Drop the cached panel, e.g. after a request."""
    cache.delete(f"silo-title-{user.id}-{media_type}-{tmdb_id}")


def make_request(user, media_type, tmdb_id):
    """Request a title for the library; return (ok, message)."""
    client = silo.client_for(user)
    if client is None:
        return False, gettext("Forbind Silo først.")
    state = request_state(client, media_type, tmdb_id)
    if not state or state.get("needs_login"):
        return False, gettext(
            "Din Silo-nøgle må ikke lave ønsker endnu. Log ud og ind igen på "
            "SiloTrack med din Silo-adgangskode, så opdateres den.",
        )
    if not state["requestable"]:
        return False, state["reason"] or gettext("Titlen kan ikke ønskes lige nu.")
    payload = {
        "media_type": state["kind"],
        "tmdb_id": int(tmdb_id),
        "title": state["title"],
    }
    for field in ("year", "poster_path", "tvdb_id", "imdb_id"):
        if state.get(field):
            payload[field] = state[field]
    try:
        client.post("/requests", payload)
    except silo.SiloError as error:
        return False, gettext("Silo tog ikke imod ønsket: %(error)s") % {"error": error}
    forget(user, media_type, tmdb_id)
    cache.delete(_my_requests_key(user.id))
    return True, gettext("Du har ønsket %(title)s. Du får besked, når den er klar.") % {
        "title": state["title"]
    }


def my_requests(user):
    """Return the account's Silo requests, newest first, or None if unknown."""
    key = _my_requests_key(user.id)
    cached = cache.get(key)
    if cached is not None:
        return cached
    client = silo.client_for(user)
    if client is None:
        return None
    try:
        items = client.requests_mine()
    except silo.SiloAuthError:
        return None
    except silo.SiloError:
        return []
    rows = []
    for item in items:
        state = item.get("state") or item.get("outcome") or item.get("status") or ""
        rows.append(
            {
                "title": item.get("title") or "",
                "year": item.get("year"),
                "media_type": item.get("media_type"),
                "tmdb_id": item.get("tmdb_id"),
                "state": state,
                "state_label": REQUEST_STATES.get(state, state),
                "created_at": item.get("created_at"),
                "poster": f"https://image.tmdb.org/t/p/w185{item['poster_path']}"
                if item.get("poster_path")
                else "",
                "silo_url": f"{settings.SILO_URL}/item/{item['library_content_id']}"
                if item.get("library_content_id")
                else "",
            },
        )
    cache.set(key, rows, MY_REQUESTS_CACHE_SECONDS)
    return rows
