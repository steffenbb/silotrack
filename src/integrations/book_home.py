"""What SiloTrack reads from SiloBooks: the "Lyt eller læs" row, the
reader's year and days, their follows, and the app's health.

All calls go to settings.BOOKS_URL /api/integration/... with the shared bearer
secret, briefly and without retries: whatever does not answer leaves the page
as it was (the last good answer is kept a long while).
"""

import logging
import threading
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

_REAL_REQUEST = requests.request
_HTTP_LOCAL = threading.local()


def _http_session():
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_LOCAL.session = session
    return session


TIMEOUT = 8
ROW_TTL = 60 * 60 * 2  # refreshed every hour by the "Books: home rows" task
ROW_KEEP = 60 * 60 * 24 * 3  # the last good row, when a refresh fails
SMALL_TTL = 60 * 30
YEAR_TTL = 60 * 60 * 6
ACTIVE_DAYS = 21  # users signed in within this long get their row made hourly
TAGS_SENT = 10
LIKED_SENT = 20
ROW_MAX = 12


def _enabled():
    return bool(settings.SILOTRACK_BOOK_SECRET and settings.BOOKS_URL)


def _call(method, path, **kwargs):
    """The JSON answer, or None when the book app does not answer well."""
    if not _enabled():
        return None
    sender = (
        _http_session().request
        if requests.request is _REAL_REQUEST
        else requests.request
    )
    try:
        response = sender(
            method,
            f"{settings.BOOKS_URL}/api/integration/{path}",
            headers={
                "Authorization": f"Bearer {settings.SILOTRACK_BOOK_SECRET}",
                "User-Agent": "SiloTrack/1.0",
            },
            timeout=TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as error:
        logger.info("SiloBooks %s: %s", path, error)
        return None
    if response.status_code != 200:
        logger.info("SiloBooks %s answered %s", path, response.status_code)
        return None
    try:
        return response.json()
    except ValueError:
        return None


def silo_name(user):
    """The name SiloBooks knows the user by."""
    return user.silo_username or user.username


# The row ---------------------------------------------------------------------


def taste(user):
    """{tags: [{key, weight}], liked: [{title, year, tmdb_id, kind}]} for the book app."""
    from app import discover
    from integrations import silo_catalog

    try:
        ctx = discover.context(user)
    except Exception:
        logger.info("No taste for %s", user.id, exc_info=True)
        return {"tags": [], "liked": []}
    tags = sorted(
        (
            (term[2:], weight)
            for term, weight in ctx.taste.items()
            if term.startswith("x:") and weight > 0
        ),
        key=lambda pair: -pair[1],
    )[:TAGS_SENT]
    top = tags[0][1] if tags else 1.0
    seeds = [cid for cid, weight in ctx.seeds if weight > 0][:LIKED_SENT]
    titles = silo_catalog.get_many(seeds) if seeds else {}
    liked = [
        {
            "title": titles[cid].title,
            "year": titles[cid].year,
            "tmdb_id": str(titles[cid].tmdb_id),
            "kind": titles[cid].media_type,
        }
        for cid in seeds
        if cid in titles
    ]
    return {
        "tags": [
            {"key": key, "weight": round(weight / top, 3)} for key, weight in tags
        ],
        "liked": liked,
    }


def _row_key(user_id):
    return f"bookhome:row:{user_id}"


def refresh_row(user):
    """Ask the book app for the user's row; keep the last good one on failure."""
    body = {"silo_username": silo_name(user), **taste(user)}
    lang = "en" if getattr(user, "ui_language", "da") == "en" else None
    answer = _call(
        "POST", "home-row", json=body, params={"lang": lang} if lang else None
    )
    if answer is None or not isinstance(answer.get("items"), list):
        return None
    items = [
        _clean(item) for item in answer["items"][:ROW_MAX] if isinstance(item, dict)
    ]
    items = [item for item in items if item]
    cache.set(
        _row_key(user.id), {"items": items, "at": timezone.now().timestamp()}, ROW_KEEP
    )
    return items


def _clean(item):
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "")
    if not title or not url.startswith(settings.BOOKS_URL):
        return None
    formats = [f for f in item.get("formats") or [] if f in ("audio", "ebook")]
    progress = item.get("progress")
    try:
        progress = min(1.0, max(0.0, float(progress))) if progress is not None else None
    except (TypeError, ValueError):
        progress = None
    cover = str(item.get("cover") or "")
    return {
        "id": str(item.get("id") or ""),
        "title": title[:300],
        "author": str(item.get("author") or "")[:300],
        "cover": cover if cover.startswith(("https://", "http://")) else "",
        "formats": formats,
        "reason": str(item.get("reason") or "")[:200],
        "reason_kind": str(item.get("reason_kind") or ""),
        "url": url,
        "progress": progress,
    }


def row(user):
    """The cached row's items ([] until the first refresh)."""
    found = cache.get(_row_key(user.id))
    return found["items"] if found else []


def row_is_stale(user):
    """Whether the row is missing or older than ROW_TTL."""
    found = cache.get(_row_key(user.id))
    return not found or timezone.now().timestamp() - found["at"] > ROW_TTL


def active_users():
    """Users whose row is made every hour."""
    from users.models import User

    since = timezone.now() - timedelta(days=ACTIVE_DAYS)
    return User.objects.filter(is_active=True, last_login__gte=since).exclude(
        silo_username=""
    )


def refresh_all():
    """Every active user's row; how many came back."""
    if not _enabled():
        return {"done": 0, "skipped": "no secret"}
    done = failed = 0
    for user in active_users():
        if refresh_row(user) is None:
            failed += 1
            if failed >= 3 and done == 0:
                return {"done": 0, "stopped": "the book app does not answer"}
        else:
            done += 1
    return {"done": done, "failed": failed}


# The reader's year, days and follows ----------------------------------------


def year(user, year_number):
    """The reader's year in books, or None."""
    key = f"bookhome:year:{user.id}:{year_number}"
    found = cache.get(key)
    if found is None:
        found = (
            _call("GET", "year", params={"user": silo_name(user), "year": year_number})
            or {}
        )
        cache.set(key, found, YEAR_TTL)
    return found or None


def days(user, start, end):
    """{date string: {listen, read}} minutes per day, or {}."""
    key = f"bookhome:days:{user.id}:{start}:{end}"
    found = cache.get(key)
    if found is None:
        answer = _call(
            "GET",
            "days",
            params={"user": silo_name(user), "from": str(start), "to": str(end)},
        )
        found = (answer or {}).get("days") or {}
        cache.set(key, found, SMALL_TTL)
    return found


def active(user):
    """{active, follows, last_seen} from the book app, or None."""
    key = f"bookhome:active:{user.id}"
    found = cache.get(key)
    if found is None:
        found = _call("GET", "active", params={"user": silo_name(user)}) or {}
        cache.set(key, found, SMALL_TTL)
    return found or None


def follows(user):
    """[{kind, name, url}] the reader follows in the book app."""
    key = f"bookhome:follows:{user.id}"
    found = cache.get(key)
    if found is None:
        answer = _call("GET", "follows", params={"user": silo_name(user)})
        found = [
            f
            for f in (answer or {}).get("follows") or []
            if isinstance(f, dict)
            and str(f.get("url") or "").startswith(settings.BOOKS_URL)
        ]
        cache.set(key, found, SMALL_TTL)
    return found


def uses_book_app(user):
    """Whether the user has used the book app (we have heard of them, or it says so)."""
    from app.models import BookReader

    if BookReader.objects.filter(user=user).exists():
        return True
    return bool((active(user) or {}).get("active"))


def health():
    """The book app's own health answer, or None."""
    found = cache.get("bookhome:health")
    if found is None:
        found = _call("GET", "health") or {"ok": False, "unreachable": True}
        cache.set("bookhome:health", found, 60 * 5)
    return found


def works(after=None, limit=2000):
    """One page of the book app's works: (works, next cursor)."""
    params = {"limit": limit}
    if after:
        params["after"] = after
    answer = _call("GET", "works", params=params)
    if answer is None:
        return None, None
    return answer.get("works") or [], answer.get("next")
