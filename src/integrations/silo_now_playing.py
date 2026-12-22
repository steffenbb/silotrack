"""What a user is watching in Silo right now, for the Home page.

Three sources, best first:

0. Every live session on the server, read once for all users with the saved
   Silo manager login (integrations.silo_server). Used when Silo allows it
   and the list has a session for the user's profile.
1. Silo's live playback sessions (GET /profiles/household/sessions): exact
   paused state and device. Only keys with Silo's "now playing" permission
   may read it; older Silo versions do not offer that permission, so a
   refusal is remembered for an hour and the second source is used.
2. The profile's in-progress list (GET /progress), which every connected key
   can read. Silo moves the position about every 10 seconds while playing.
   A player paused in the Silo app keeps refreshing the entry's timestamp
   without moving the position, so SiloTrack remembers the position
   between lookups and shows the entry as paused once it stops moving.

A play that has not moved for an hour is no longer shown, so a paused play
does not stay on the Home page until the next one starts.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import silo, silo_server

logger = logging.getLogger(__name__)

# An in-progress entry whose position moved within this long counts as playing
PLAYING_WITHIN = timedelta(seconds=45)
# A play that has not moved for longer is not shown at all
SHOW_WITHIN = timedelta(hours=1)
# Position changes smaller than this (seconds) are not playback
POSITION_TOLERANCE = 2
# How long the last seen position is remembered between lookups
TRACK_SECONDS = 2 * 60 * 60
# How long one lookup is reused for the same user (the page polls every 30s)
CACHE_SECONDS = 25
SESSIONS_REFUSED_SECONDS = 60 * 60


def _absolute(url):
    if url and url.startswith("/"):
        return f"{settings.SILO_URL}{url}"
    return url or ""


def _session_result(session):
    return {
        "title": session.get("series_title") or session.get("media_title"),
        "episode_title": session.get("media_title")
        if session.get("series_title")
        else "",
        "season_number": session.get("season_number"),
        "episode_number": session.get("episode_number"),
        "position": session.get("position_seconds") or 0,
        "duration": session.get("file_duration") or 0,
        "paused": bool(session.get("is_paused")),
        "device": session.get("client_label") or "",
        "poster_url": _absolute(session.get("poster_url")),
        "key": str(session.get("media_item_id") or session.get("media_title")),
        "exact": True,
    }


def _newest_for(sessions, user):
    mine = [s for s in sessions if s.get("profile_id") == user.silo_profile_id]
    return max(mine, key=lambda s: s.get("updated_at") or "") if mine else None


def _from_server(user):
    """The user's live session from the server-wide list, {} when idle, or None to look further."""
    sessions = silo_server.live_sessions()
    if sessions is None:
        return None
    session = _newest_for(sessions, user)
    return _session_result(session) if session else {}


def _from_sessions(client, user):
    refused_key = f"silo-sessions-refused-{user.id}"
    if cache.get(refused_key):
        return None
    try:
        sessions = client.get("/profiles/household/sessions").get("items", [])
    except silo.SiloAuthError:
        # The key lacks the permission (or this Silo has no such permission)
        cache.set(refused_key, "1", SESSIONS_REFUSED_SECONDS)
        return None
    except silo.SiloError:
        return None

    session = _newest_for(sessions, user)
    if session is None:
        return {}  # Known: nothing playing
    return _session_result(session)


def _from_progress(client):
    entries = client.get("/progress", status="in_progress", limit=1).get("items", [])
    if not entries:
        return {}
    entry = entries[0]
    updated_at = parse_datetime(entry.get("updated_at") or "")
    if updated_at is None:
        return {}
    if timezone.now() - updated_at > SHOW_WITHIN:
        return {}

    item = client.item(entry["media_item_id"])
    is_episode = item.get("type") == "episode"
    return {
        "title": item.get("series_title") if is_episode else item.get("title"),
        "episode_title": item.get("title") if is_episode else "",
        "season_number": item.get("season_number") if is_episode else None,
        "episode_number": item.get("episode_number") if is_episode else None,
        "position": entry.get("position_seconds") or 0,
        "duration": entry.get("duration_seconds") or 0,
        "paused": False,  # Decided by _settle from how the position moves
        "device": "",
        "poster_url": _absolute(item.get("poster_url")),
        "updated_at": updated_at,
        "key": str(entry["media_item_id"]),
        "exact": False,
    }


def _settle(user, result):
    """Work out when the play last moved; return False if it is too old to show.

    Sets result["paused"] for the progress list, where Silo has no paused
    flag: paused once the position has not moved for PLAYING_WITHIN.
    """
    now = timezone.now()
    track_key = f"silo-now-playing-track-{user.id}"
    seen = cache.get(track_key)
    position = result["position"]
    if (
        seen
        and seen["key"] == result["key"]
        and abs(seen["position"] - position) < POSITION_TOLERANCE
        and seen["paused"] == result["paused"]
    ):
        moved_at = seen["moved_at"]
    else:
        # First look at this play, or it moved: it moved by the time Silo
        # last wrote it (or now, for a live session).
        moved_at = result.get("updated_at") or now
        if seen and seen["key"] == result["key"]:
            moved_at = now
        cache.set(
            track_key,
            {
                "key": result["key"],
                "position": position,
                "paused": result["paused"],
                "moved_at": moved_at,
            },
            TRACK_SECONDS,
        )

    if not result["exact"]:
        # The entry stops being written when playback stops; while paused in
        # the app it keeps being written but the position stays put.
        moved_at = min(moved_at, result["updated_at"])
        result["paused"] = now - moved_at > PLAYING_WITHIN
    return not (result["paused"] and now - moved_at > SHOW_WITHIN)


def now_playing(user):
    """Return what the user is watching in Silo, {} for nothing, None if unknown."""
    client = silo.client_for(user)
    if client is None:
        return None

    cache_key = f"silo-now-playing-{user.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        result = _from_server(user)
        if result is None:
            result = _from_sessions(client, user)
        if result is None:
            result = _from_progress(client)
    except silo.SiloError as error:
        logger.info("Could not read Silo playback for %s: %s", user.username, error)
        return None

    if result and not _settle(user, result):
        result = {}
    if result:
        duration = result["duration"]
        result["percent"] = (
            min(100, round(100 * result["position"] / duration)) if duration else 0
        )
    cache.set(cache_key, result, CACHE_SECONDS)
    return result


CONTINUE_CACHE_SECONDS = 240
CONTINUE_LIMIT = 6


SECTION_ID_SECONDS = 6 * 60 * 60


def _continue_section_id(client, user):
    """The id of the user's Continue Watching section on Silo's start screen.

    It rarely changes, so it is remembered instead of reading the whole
    layout on every refresh.
    """
    key = f"silo-continue-section-{user.id}"
    found = cache.get(key)
    if found is not None:
        return found or None
    layout = client.get("/home/layout").get("sections", [])
    section = next(
        (
            s
            for s in layout
            if s.get("section_type") == "continue_watching"
            and s.get("title_key") != "home.section.continueListening"
        ),
        None,
    )
    section_id = section["id"] if section else ""
    cache.set(key, section_id, SECTION_ID_SECONDS)
    return section_id or None


def _continue_items(client, user):
    """The section's items; None when the user has no such section."""
    for _attempt in range(2):
        section_id = _continue_section_id(client, user)
        if section_id is None:
            return None
        try:
            return client.get(
                f"/home/sections/{section_id}/items",
                item_limit=CONTINUE_LIMIT,
                poster_width=200,
                backdrop_width=1280,
            ).get("items", [])
        except silo.SiloNotFoundError:
            # The start screen was rearranged (a new preset): look it up again
            cache.delete(f"silo-continue-section-{user.id}")
    return None


def continue_watching(user):
    """Return Silo's Continue Watching cards (in progress and next up)."""
    client = silo.client_for(user)
    if client is None:
        return []
    cache_key = f"silo-continue-{user.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        items = _continue_items(client, user)
        if items is None:
            return []
    except silo.SiloError as error:
        logger.info("Could not read Continue Watching for %s: %s", user.username, error)
        return []

    cards = []
    for item in items[:CONTINUE_LIMIT]:
        is_episode = item.get("type") == "episode"
        position = item.get("position_seconds") or 0
        duration = item.get("duration_seconds") or 0
        cards.append(
            {
                "title": item.get("series_title") if is_episode else item.get("title"),
                "season_number": item.get("season_number") if is_episode else None,
                "episode_number": item.get("episode_number") if is_episode else None,
                "next_up": item.get("item_source") == "next_up",
                "percent": min(100, round(100 * position / duration))
                if duration
                else 0,
                "poster_url": _absolute(
                    item.get("series_poster_url") or item.get("poster_url"),
                ),
                "backdrop_url": _absolute(
                    item.get("backdrop_url")
                    or item.get("series_backdrop_url")
                    or item.get("still_url"),
                ),
                "episode_title": item.get("title") if is_episode else "",
                "watch_url": f"{settings.SILO_URL}/watch/"
                f"{item.get('play_content_id') or item.get('content_id')}",
            },
        )
    cache.set(cache_key, cards, CONTINUE_CACHE_SECONDS)
    return cards
