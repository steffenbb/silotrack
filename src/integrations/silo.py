"""Client for the parts of Silo's API that SiloTrack uses.

Silo is the media server users connect from the Integrations page. The
Silo bridge does the syncing; SiloTrack only checks that a pasted API key
works and stores it for the bridge.
"""

import logging
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import requests
from cryptography.fernet import InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_REAL_REQUEST = requests.request
_HTTP_LOCAL = threading.local()
# Cap concurrent outbound Silo HTTP calls per worker process so thread pools
# cannot burst-flood Silo simultaneously.
_CONCURRENCY = threading.BoundedSemaphore(6)


def _http_session():
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_LOCAL.session = session
    return session


TIMEOUT = 15

# Shared Redis-backed cooldown set whenever Silo answers HTTP 429
RATE_LIMIT_KEY = "silo-rate-limit-until"
RATE_LIMIT_DEFAULT_SECONDS = 60
RATE_LIMIT_MIN_SECONDS = 5
RATE_LIMIT_MAX_SECONDS = 300

# Remember for 24h when Silo's /requests/mine rejects a limit query parameter
REQUESTS_MINE_NO_LIMIT_KEY = "silo-requests-mine-no-limit"
REQUESTS_MINE_NO_LIMIT_SECONDS = 24 * 60 * 60

# Catalog item details a SiloClient keeps in memory at once
ITEM_CACHE_SIZE = 64

# The scopes the bridge needs. A key with no scopes has full access.
REQUIRED_SCOPES = ("catalog:read", "watch:read", "watch:write")
# Also given to keys SiloTrack makes: requesting titles and reading the
# profile's Silo notifications. Keys without them still sync.
OPTIONAL_SCOPES = ("requests", "notifications")
KEY_SCOPES = REQUIRED_SCOPES + OPTIONAL_SCOPES
# Silo's scopes for reading e-books and library files (SiloBooks opens
# e-books with the reader's key). Their names come from Silo's scope list when
# a key is made: any scope it offers users whose name has one of these.
READING_SCOPE_HINTS = ("ebook", "librar", "book", "reader", "file")
# A route only the e-book scope admits. Silo checks scopes before it looks the
# item up, so a key with the scope gets 404 here and one without it 403.
EBOOK_PROBE = "/ebooks/silotrack-scope-probe/files/probe/read"


class SiloError(Exception):
    """A key could not be used with Silo. The message is shown to the user."""


class SiloRateLimited(SiloError):
    """Silo returned HTTP 429; callers should pause until the cooldown expires."""

    status = 429

    def __init__(self, message=None, *, retry_after=None):
        """Record the cooldown length in seconds and build a clear message."""
        self.retry_after = retry_after
        if message is None:
            message = (
                f"Silo rate-limited requests; try again in {retry_after}s."
                if retry_after
                else "Silo rate-limited requests. Try again later."
            )
        super().__init__(message)


@dataclass(frozen=True)
class SiloProfile:
    """A Silo household profile the key can act as."""

    id: str
    name: str
    has_pin: bool


def parse_retry_after(response, default=RATE_LIMIT_DEFAULT_SECONDS):
    """Parse an HTTP Retry-After header (seconds or HTTP-date), clamped to 5..300s."""
    headers = getattr(response, "headers", None)
    raw = headers.get("Retry-After") if headers and hasattr(headers, "get") else None
    seconds = None
    if isinstance(raw, (int, float)):
        seconds = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if text:
            try:
                seconds = float(text)
            except ValueError:
                try:
                    when = parsedate_to_datetime(text)
                    seconds = when.timestamp() - time.time()
                except (TypeError, ValueError, OverflowError):
                    seconds = None
    if seconds is None or not math.isfinite(seconds):
        seconds = default
    return max(RATE_LIMIT_MIN_SECONDS, min(RATE_LIMIT_MAX_SECONDS, math.ceil(seconds)))


def note_rate_limit(response=None, *, seconds=None):
    """Store a shared Silo cooldown in Redis and return its duration in seconds."""
    from django.core.cache import cache

    if seconds is None:
        wait = parse_retry_after(response)
    else:
        wait = max(
            RATE_LIMIT_MIN_SECONDS,
            min(RATE_LIMIT_MAX_SECONDS, math.ceil(seconds)),
        )
    until = time.time() + wait
    existing = cache.get(RATE_LIMIT_KEY)
    if isinstance(existing, (int, float)) and existing > until:
        return max(RATE_LIMIT_MIN_SECONDS, math.ceil(existing - time.time()))
    cache.set(RATE_LIMIT_KEY, until, wait)
    logger.warning("Silo rate-limited (HTTP 429); pausing Silo traffic for %ss", wait)
    return wait


def rate_limit_remaining():
    """Seconds left in the shared Silo cooldown, or 0.0 when clear."""
    from django.core.cache import cache

    until = cache.get(RATE_LIMIT_KEY)
    if not isinstance(until, (int, float)):
        return 0.0
    return max(0.0, until - time.time())


def is_rate_limited():
    """Whether Silo recently returned HTTP 429 and background/API work should pause."""
    return rate_limit_remaining() > 0


def ensure_not_rate_limited():
    """Raise SiloRateLimited immediately when a shared Silo cooldown is active."""
    remaining = rate_limit_remaining()
    if remaining > 0:
        raise SiloRateLimited(retry_after=max(1, math.ceil(remaining)))


def _request(method, path, api_key, profile_id=None, **kwargs):
    ensure_not_rate_limited()
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if profile_id:
        headers["X-Profile-Id"] = profile_id
    url = f"{settings.SILO_URL}/api/v2{path}"
    sender = (
        _http_session().request
        if requests.request is _REAL_REQUEST
        else requests.request
    )
    try:
        with _CONCURRENCY:
            response = sender(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        logger.warning("Could not reach Silo at %s: %s", settings.SILO_URL, exc)
        msg = f"Could not reach Silo at {settings.SILO_URL}. Try again later."
        raise SiloError(msg) from exc
    if response.status_code == 429:
        wait = note_rate_limit(response)
        raise SiloRateLimited(retry_after=wait)
    return response


def list_profiles(api_key):
    """Return the profiles the key can act as, or raise SiloError."""
    if not api_key.startswith("sa_"):
        msg = "That is not a Silo API key. Silo API keys start with sa_."
        raise SiloError(msg)

    response = _request("GET", "/profiles", api_key)
    if response.status_code == 401:
        msg = "Silo did not accept this API key. Check that it is copied in full."
        raise SiloError(msg)
    if response.status_code == 403:
        msg = "This API key is not allowed to read your Silo profiles."
        raise SiloError(msg)
    if not response.ok:
        msg = f"Silo answered with an error ({response.status_code}). Try again later."
        raise SiloError(msg)

    return [
        SiloProfile(
            id=str(item["id"]),
            name=item.get("name") or str(item["id"]),
            has_pin=bool(item.get("has_pin")),
        )
        for item in response.json().get("items", [])
    ]


def missing_scopes(api_key, profile_id):
    """Return the required scopes the key lacks for this profile.

    Each probe reads nothing or writes nothing: a key without the scope gets
    403 from Silo's scope check before the request is looked at.
    """
    probes = {
        "catalog:read": ("GET", "/catalog", {"params": {"limit": 1}}),
        "watch:read": ("GET", "/progress", {"params": {"limit": 1}}),
        "watch:write": ("POST", "/sync/progress", {"json": {"items": []}}),
    }
    missing = []
    for scope, (method, path, kwargs) in probes.items():
        response = _request(method, path, api_key, profile_id, **kwargs)
        if response.status_code in (401, 403):
            missing.append(scope)
        elif response.status_code >= 500:
            msg = (
                f"Silo answered with an error ({response.status_code}). "
                "Try again later."
            )
            raise SiloError(msg)
    return missing


class SiloClient:
    """Calls Silo as one user's profile, with the key stored on their account."""

    def __init__(self, api_key, profile_id, user=None):
        """Create a client acting as the profile."""
        self.api_key = api_key
        self.profile_id = profile_id
        self.user = user
        # Recent item details, so the episodes of one series share its lookup.
        # Bounded: a whole-history import touches thousands of items, and
        # keeping them all filled the server's memory.
        self._items = OrderedDict()

    def get(self, path, **params):
        """GET a path under /api/v2 and return its JSON, or raise SiloError."""
        response = _request("GET", path, self.api_key, self.profile_id, params=params)
        return self._json(response, path)

    def post(self, path, payload=None):
        """POST to a path under /api/v2; return the response JSON or None."""
        response = _request("POST", path, self.api_key, self.profile_id, json=payload)
        if response.status_code == 204:
            return None
        return self._json(response, path)

    def put(self, path, payload=None):
        """PUT to a path under /api/v2; return the response JSON or None."""
        response = _request("PUT", path, self.api_key, self.profile_id, json=payload)
        if response.status_code == 204:
            return None
        return self._json(response, path)

    def delete(self, path):
        """DELETE a path under /api/v2."""
        response = _request("DELETE", path, self.api_key, self.profile_id)
        if response.status_code in (204, 404):
            return None
        return self._json(response, path)

    def _json(self, response, path):
        if response.status_code in (401, 403):
            msg = (
                "Silo no longer accepts your API key. Connect Silo again with a "
                "new key."
            )
            raise SiloAuthError(msg)
        if response.status_code == 404:
            raise SiloNotFoundError(path)
        if not response.ok:
            msg = f"Silo answered {response.status_code} for {path}."
            error = SiloError(msg)
            error.status = response.status_code
            error.detail = (response.text or "")[:300]  # for the log, not the user
            raise error
        return response.json() if response.content else None

    def requests_mine(self):
        """The profile's requests to Silo (at most 50, Silo's page size), whatever page size Silo allows."""
        from django.core.cache import cache

        limits = (None,) if cache.get(REQUESTS_MINE_NO_LIMIT_KEY) else (50, None)
        for limit in limits:
            try:
                found = self.get(
                    "/requests/mine", **({"limit": limit} if limit else {})
                )
            except SiloError as error:
                if getattr(error, "status", None) != 422 or limit is None:
                    raise
                cache.set(
                    REQUESTS_MINE_NO_LIMIT_KEY,
                    True,
                    REQUESTS_MINE_NO_LIMIT_SECONDS,
                )
                logger.info(
                    "Silo /requests/mine with limit %s: %s",
                    limit,
                    getattr(error, "detail", ""),
                )
                continue
            return (found or {}).get("items", [])
        return []

    def paginate(self, path, **params):
        """Yield every item of a cursor-paged Silo collection."""
        params.setdefault("limit", 200)
        while True:
            page = self.get(path, **params)
            yield from page.get("items", [])
            cursor = (page.get("page") or {}).get("next_cursor")
            if not cursor:
                return
            params["cursor"] = cursor

    def item(self, content_id):
        """Return a catalog item's detail, remembering the most recent few."""
        if content_id in self._items:
            self._items.move_to_end(content_id)
            return self._items[content_id]
        detail = self.get(f"/catalog/items/{content_id}")
        self._items[content_id] = detail
        if len(self._items) > ITEM_CACHE_SIZE:
            self._items.popitem(last=False)
        return detail

    def season_episodes(self, series_id, season_number):
        """Return a season's episodes, each with its own external IDs."""
        path = f"/catalog/series/{series_id}/seasons/{season_number}/episodes"
        return self.get(path).get("items", [])

    def seasons(self, series_id):
        """Return a series' seasons."""
        return self.get(f"/catalog/series/{series_id}/seasons").get("items", [])


class SiloAuthError(SiloError):
    """The stored key no longer works; the user must reconnect."""


class SiloNotFoundError(SiloError):
    """The item is not in Silo's catalog (or not visible to the profile)."""


def client_for(user):
    """Return a SiloClient for a connected user, or None."""
    if not (user.silo_api_key and user.silo_profile_id):
        return None
    # Imported here: integrations.imports pulls in app models at import time.
    from integrations.imports import helpers

    try:
        api_key = helpers.decrypt(user.silo_api_key)
    except (InvalidToken, ValueError):
        # Saved under another SECRET, or damaged: the user must connect again.
        logger.warning("Could not decrypt the Silo API key of user %s", user.id)
        return None
    return SiloClient(api_key, user.silo_profile_id, user=user)


def has_optional_scopes(user):
    """Whether the user's key may make requests, read notifications and e-books.

    Asked once a day per user; a key made before these scopes existed
    gets 403 from the requests status endpoint or the e-book probe.
    """
    # Imported here: the cache is only needed by callers in the web app
    from django.core.cache import cache

    ebooks = cache.get(READING_SCOPES_KEY) is not False
    # Remembered apart, so a check made while e-books counted is not reused
    key = f"silo-key-full-v2-{user.id}{'-e' if ebooks else ''}"
    known = cache.get(key)
    if known is not None:
        return known
    client = client_for(user)
    if client is None:
        return False
    try:
        client.get("/requests/status")
        client.get("/notifications/unread-count")
        if ebooks:
            try:
                client.get(EBOOK_PROBE)
            except SiloAuthError:
                raise
            except SiloError:
                pass  # past the scope check (a 404 for the made-up book)
    except SiloAuthError:
        result = False
    except SiloError:
        return False  # Unknown; ask again next time
    else:
        result = True
    cache.set(key, result, 24 * 60 * 60)
    return result


READING_SCOPES_KEY = "silo-reading-scopes"


def remember_reading_scopes(*, offered):
    """Note whether Silo offers a scope for reading e-books, for a month.

    While it offers none, a new key could not read e-books either, so the
    e-book probe no longer counts and keys are not renewed over and over.
    """
    from django.core.cache import cache

    cache.set(READING_SCOPES_KEY, offered, 30 * 24 * 60 * 60)


def forget_scopes(user):
    """Ask Silo again whether the user's key has the optional scopes."""
    from django.core.cache import cache

    cache.delete_many([f"silo-key-full-v2-{user.id}", f"silo-key-full-v2-{user.id}-e"])
