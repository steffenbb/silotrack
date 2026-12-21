"""Client for the parts of Silo's API that TrackHyggeren uses.

Silo is the media server users connect from the Integrations page. The
Silo bridge does the syncing; TrackHyggeren only checks that a pasted API key
works and stores it for the bridge.
"""

import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass

import requests
from cryptography.fernet import InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_REAL_REQUEST = requests.request
_HTTP_LOCAL = threading.local()


def _http_session():
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_LOCAL.session = session
    return session


TIMEOUT = 15

# Catalog item details a SiloClient keeps in memory at once
ITEM_CACHE_SIZE = 64

# The scopes the bridge needs. A key with no scopes has full access.
REQUIRED_SCOPES = ("catalog:read", "watch:read", "watch:write")
# Also given to keys TrackHyggeren makes: requesting titles and reading the
# profile's Silo notifications. Keys without them still sync.
OPTIONAL_SCOPES = ("requests", "notifications")
KEY_SCOPES = REQUIRED_SCOPES + OPTIONAL_SCOPES
# Silo's scopes for reading e-books and library files (BookHyggeren opens
# e-books with the reader's key). Their names come from Silo's scope list when
# a key is made: any scope it offers users whose name has one of these.
READING_SCOPE_HINTS = ("ebook", "librar", "book", "reader", "file")
# A route only the e-book scope admits. Silo checks scopes before it looks the
# item up, so a key with the scope gets 404 here and one without it 403.
EBOOK_PROBE = "/ebooks/trackhyggeren-scope-probe/files/probe/read"


class SiloError(Exception):
    """A key could not be used with Silo. The message is shown to the user."""


@dataclass(frozen=True)
class SiloProfile:
    """A Silo household profile the key can act as."""

    id: str
    name: str
    has_pin: bool


def _request(method, path, api_key, profile_id=None, **kwargs):
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if profile_id:
        headers["X-Profile-Id"] = profile_id
    url = f"{settings.SILO_URL}/api/v2{path}"
    sender = _http_session().request if requests.request is _REAL_REQUEST else requests.request
    try:
        return sender(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        logger.warning("Could not reach Silo at %s: %s", settings.SILO_URL, exc)
        msg = f"Could not reach Silo at {settings.SILO_URL}. Try again later."
        raise SiloError(msg) from exc


def list_profiles(api_key):
    """Return the profiles the key can act as, or raise SiloError."""
    if not api_key.startswith("sa_"):
        msg = "That is not a Silo API key. Silo API keys start with sa_."
        raise SiloError(msg)

    response = _request("GET", "/profiles", api_key)
    if response.status_code == 401:  # noqa: PLR2004
        msg = "Silo did not accept this API key. Check that it is copied in full."
        raise SiloError(msg)
    if response.status_code == 403:  # noqa: PLR2004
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
        elif response.status_code >= 500:  # noqa: PLR2004
            msg = (
                f"Silo answered with an error ({response.status_code}). "
                "Try again later."
            )
            raise SiloError(msg)
    return missing


class SiloClient:
    """Calls Silo as one user's profile, with the key stored on their account."""

    def __init__(self, api_key, profile_id):
        """Create a client acting as the profile."""
        self.api_key = api_key
        self.profile_id = profile_id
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
        if response.status_code == 204:  # noqa: PLR2004
            return None
        return self._json(response, path)

    def put(self, path, payload=None):
        """PUT to a path under /api/v2; return the response JSON or None."""
        response = _request("PUT", path, self.api_key, self.profile_id, json=payload)
        if response.status_code == 204:  # noqa: PLR2004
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
        if response.status_code == 404:  # noqa: PLR2004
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
        for limit in (50, None):
            try:
                found = self.get("/requests/mine", **({"limit": limit} if limit else {}))
            except SiloError as error:
                if getattr(error, "status", None) != 422 or limit is None:  # noqa: PLR2004
                    raise
                logger.info("Silo /requests/mine with limit %s: %s", limit, getattr(error, "detail", ""))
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
    from integrations.imports import helpers  # noqa: PLC0415

    try:
        api_key = helpers.decrypt(user.silo_api_key)
    except (InvalidToken, ValueError):
        # Saved under another SECRET, or damaged: the user must connect again.
        logger.warning("Could not decrypt the Silo API key of user %s", user.id)
        return None
    return SiloClient(api_key, user.silo_profile_id)


def has_optional_scopes(user):
    """Whether the user's key may make requests, read notifications and e-books.

    Asked once a day per user; a key made before these scopes existed
    gets 403 from the requests status endpoint or the e-book probe.
    """
    # Imported here: the cache is only needed by callers in the web app
    from django.core.cache import cache  # noqa: PLC0415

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
    from django.core.cache import cache  # noqa: PLC0415

    cache.set(READING_SCOPES_KEY, offered, 30 * 24 * 60 * 60)


def forget_scopes(user):
    """Ask Silo again whether the user's key has the optional scopes."""
    from django.core.cache import cache  # noqa: PLC0415

    cache.delete_many([f"silo-key-full-v2-{user.id}", f"silo-key-full-v2-{user.id}-e"])
