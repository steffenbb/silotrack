"""The user's Silo notifications (new episodes, requests ready), shown here."""

import logging

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext_lazy as _

from integrations import silo

logger = logging.getLogger(__name__)

COUNT_SECONDS = 280

TYPES = {
    "request_fulfilled": _("Dit ønske er klar"),
    "request_available": _("Dit ønske er klar"),
    "request_partially_available": _("Dit ønske er delvist klar"),
    "episode_new": _("Nyt afsnit"),
    "episode_added": _("Nyt afsnit"),
    "new_episode": _("Nyt afsnit"),
    "new_episodes": _("Nye afsnit"),
    "episode_available": _("Nyt afsnit"),
    "new_season": _("Ny sæson"),
    "request_approved": _("Dit ønske er godkendt"),
    "request_declined": _("Dit ønske blev afvist"),
    "request_failed": _("Dit ønske kunne ikke hentes"),
    "media_available": _("Klar til at se"),
}


def _absolute(url):
    if url and url.startswith("/"):
        return f"{settings.SILO_URL}{url}"
    return url or ""


def cached_unread_count(user):
    """The unread count if it is already known, without asking Silo."""
    return cache.get(f"silo-unread-{user.id}")


def badge_html(count):
    """The unread count beside the sidebar's Beskeder link, or "" for none."""
    from django.utils.html import format_html

    if not count:
        return ""
    return format_html(
        '<span class="ml-auto text-xs font-bold px-2 rounded-full text-white" '
        'style="background: #6366f1;">{}</span>',
        min(count, 99),
    )


def unread_count(user):
    """How many unread Silo notifications the user has, or None if unknown."""
    key = f"silo-unread-{user.id}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    client = silo.client_for(user)
    if client is None:
        return None
    try:
        count = client.get("/notifications/unread-count").get("count") or 0
    except silo.SiloError:
        return None
    cache.set(key, count, COUNT_SECONDS)
    return count


NOTES_SECONDS = 60
_FETCH_FAILED = object()


def _notes_key(user_id):
    return f"silo-notes-{user_id}"


def notifications(user):
    """The latest Silo notifications, newest first; None if not allowed.

    Kept for a minute: reading them asks Silo about each request too.
    """
    rows = cache.get(_notes_key(user.id))
    if rows is None:
        rows = _fetch_notifications(user)
        if rows is _FETCH_FAILED:
            return []
        if rows is not None:
            cache.set(_notes_key(user.id), rows, NOTES_SECONDS)
    return rows


def _fetch_notifications(user):
    client = silo.client_for(user)
    if client is None:
        return None
    try:
        items = client.get("/notifications", limit=50).get("items", [])
    except silo.SiloAuthError:
        return None
    except silo.SiloError:
        return _FETCH_FAILED
    rows = []
    requests = {}
    for item in items:
        kind = (item.get("type") or "").replace(".", "_").replace("-", "_").lower()
        flags = item.get("reason_flags") or {}
        title = item.get("series_title") or _flag_title(flags)
        target = (
            item.get("episode_id")
            or item.get("series_id")
            or flags.get("library_content_id")
            or flags.get("content_id")
            or ""
        )
        request_id = flags.get("request_id") or flags.get("id")
        if request_id and (not title or not target):
            request = _request(client, request_id, requests)
            title = title or request.get("title") or ""
            target = target or request.get("library_content_id") or ""
        rows.append(
            {
                "label": TYPES.get(kind, kind.replace("_", " ").capitalize()),
                "title": title,
                "season": item.get("season_number"),
                "episode": item.get("episode_number"),
                "episode_title": item.get("episode_title") or "",
                "poster": _absolute(item.get("poster_url"))
                or (
                    f"https://image.tmdb.org/t/p/w185{flags['poster_path']}"
                    if flags.get("poster_path")
                    else ""
                ),
                "when": item.get("created_at"),
                "unread": not item.get("read_at"),
                "url": f"{settings.SILO_URL}/item/{target}" if target else "",
            },
        )
    return rows


def _flag_title(flags):
    """The title in a notification's event data, whatever its key is called."""
    for key in ("title", "media_title", "item_title", "request_title", "name"):
        if isinstance(flags.get(key), str) and flags[key]:
            return flags[key]
    for key, value in flags.items():
        if "title" in key and isinstance(value, str) and value:
            return value
    return ""


def _request(client, request_id, seen):
    """A request's details, looked up once per page."""
    if request_id not in seen:
        try:
            seen[request_id] = client.get(f"/requests/{request_id}") or {}
        except silo.SiloError:
            seen[request_id] = {}
    return seen[request_id]


def mark_all_read(user):
    """Mark every Silo notification read."""
    client = silo.client_for(user)
    if client is None:
        return
    try:
        # Silo marks read up to a cutoff it hands out with the inbox, so a
        # notification arriving meanwhile stays unread
        cutoff = client.get("/notifications", limit=1).get("read_cutoff")
        if cutoff:
            client.post("/notifications/read-all", {"through": cutoff})
    except silo.SiloError as error:
        logger.warning("Could not mark Silo notifications read: %s", error)
    cache.delete_many([f"silo-unread-{user.id}", _notes_key(user.id)])


PUSH_MARK_SECONDS = 30 * 24 * 60 * 60
PUSH_MAX = 3


def push_new(user):
    """Push the user's Silo notifications that arrived since the last check.

    The first check only remembers where it got to, so turning push on does
    not send a pile of old notifications. Returns how many were pushed.
    """
    from users import push

    client = silo.client_for(user)
    if client is None:
        return 0
    try:
        items = client.get("/notifications", limit=20).get("items", [])
    except silo.SiloError:
        return 0
    key = f"silo-push-mark-{user.id}"
    mark = cache.get(key)
    newest = max((item.get("created_at") or "" for item in items), default="")
    if newest:
        cache.set(key, max(newest, mark or ""), PUSH_MARK_SECONDS)
    if mark is None:
        return 0
    fresh = [
        item
        for item in items
        if (item.get("created_at") or "") > mark and not item.get("read_at")
    ]
    fresh.sort(key=lambda item: item.get("created_at") or "")
    for item in fresh[-PUSH_MAX:]:
        kind = (item.get("type") or "").replace(".", "_").replace("-", "_").lower()
        flags = item.get("reason_flags") or {}
        title = item.get("series_title") or _flag_title(flags) or "Silo"
        with translation.override(user.ui_language):
            label = str(TYPES.get(kind, _("Ny besked fra Silo")))
        if item.get("season_number") and item.get("episode_number"):
            title = f"{title} S{item['season_number']} E{item['episode_number']}"
        push.notify(user, "silo", label, title, reverse("silo_notifications"))
    return len(fresh[-PUSH_MAX:])
