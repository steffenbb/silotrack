"""Silo's server-wide admin reads, through the saved Silo manager login.

Two reads cover every user at once instead of one call per user key:

- live playback sessions (GET /api/v2/admin/sessions), for "now playing";
- finished playback (GET /api/v2/admin/playback-history), for the sync.

Silo may not let the manager login read them (they are server admin
endpoints, and the login is an organization admin). So callers treat None as
"unknown" and fall back to the per-user reads. A refusal is remembered for a
while so the per-user reads are not slowed by asking again every time.

SiloTrack signs in once and reuses the session token (kept encrypted in
the cache) until Silo stops accepting it.
"""

import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import silo, silo_onboard, silo_org
from integrations.imports import helpers

logger = logging.getLogger(__name__)

TOKEN_KEY = "silo-server-token:{kind}"  # noqa: S105
KIND_KEY = "silo-server-kind"
# The login's own session first; then its organization admin session
KINDS = ("account", "organization")
# Silo usually says how long a session lasts; this is used when it does not
TOKEN_SECONDS = 30 * 60
REFUSED_KEY = "silo-server-refused"  # Signing in failed: ask nothing
PATH_REFUSED_KEY = "silo-server-refused:{path}"  # Silo refused one read
# Silo refusing is lasting (the login is not a server admin): ask again
# seldom. "Tjek igen" on Silo › Forbindelse asks at once.
REFUSED_SECONDS = 6 * 60 * 60
STATUS_KEY = "silo-server-status"
SESSIONS_KEY = "silo-server-sessions"
SESSIONS_SECONDS = 25
PAGE = 200
MAX_PAGES = 10


class Unavailable(Exception):
    """Silo cannot be asked this way right now; use the per-user reads."""


def _remember(state, detail=""):
    cache.set(
        STATUS_KEY,
        {"state": state, "detail": str(detail)[:300], "at": timezone.now()},
        None,
    )


def status():
    """The last outcome, for the admin: {"state", "detail", "at"} or None."""
    return cache.get(STATUS_KEY)


def _sign_in():
    """Sign in with the manager login; return (token, seconds it is good for)."""
    # Imported here: users.models imports integrations at import time
    from users.models import SiloManagerLogin

    login = SiloManagerLogin.current()
    if login is None:
        raise Unavailable("no manager login")
    username, password = login.credentials()
    response = silo_onboard._call(
        "POST",
        "/auth/login",
        json={"username": username, "password": password},
    )
    if not response.ok:
        raise Unavailable(f"sign-in refused ({response.status_code})")
    body = response.json()
    seconds = body.get("expires_in") or TOKEN_SECONDS
    # Renew a little before Silo would refuse it
    return body["access_token"], max(60, int(seconds) - 60)


def _organization_session(account_token):
    """Open an organization admin session, as the Grupper pages do."""
    # Imported here: users.models imports integrations at import time
    from users.models import SiloManagerLogin

    orgs = silo_org.organizations(account_token)
    if not orgs:
        raise Unavailable("the login administers no organization")
    wanted = SiloManagerLogin.current().organization_id
    org = next((o for o in orgs if str(o.get("id")) == wanted), orgs[0])
    answer = silo_org._bloem(
        "POST",
        "/admin/session",
        account_token,
        {"scope": "organization", "organization_id": str(org["id"])},
    )
    seconds = answer.get("expires_in") or TOKEN_SECONDS
    return answer["access_token"], max(60, int(seconds) - 60)


def _token(kind, *, fresh=False):
    """A session token of the kind: the login's own, or its organization's."""
    key = TOKEN_KEY.format(kind=kind)
    if not fresh:
        saved = cache.get(key)
        if saved:
            try:
                return helpers.decrypt(saved)
            except Exception:  # noqa: BLE001
                cache.delete(key)
    if kind == "account":
        token, seconds = _sign_in()
    else:
        token, seconds = _organization_session(_token("account", fresh=fresh))
    cache.set(key, helpers.encrypt(token), seconds)
    return token


def _sign_out_all():
    """End the saved Silo sessions, so refused ones are not left open."""
    for kind in reversed(KINDS):
        key = TOKEN_KEY.format(kind=kind)
        saved = cache.get(key)
        cache.delete(key)
        if not saved:
            continue
        try:
            token = helpers.decrypt(saved)
        except Exception:  # noqa: BLE001
            logger.debug("Skipping undecryptable Silo %s token during sign-out", kind)
            continue
        if kind == "account":
            silo_onboard.sign_out(token)


_REAL_GET = requests.get


def _request(path, params, kind):
    silo.ensure_not_rate_limited()
    getter = silo._http_session().get if requests.get is _REAL_GET else requests.get
    for attempt in range(2):
        token = _token(kind, fresh=attempt > 0)
        with silo._CONCURRENCY:
            response = getter(
                f"{settings.SILO_URL}/api/v2{path}",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                params={k: v for k, v in params.items() if v is not None},
                timeout=silo.TIMEOUT,
            )
        if response.status_code == 429:
            wait = silo.note_rate_limit(response)
            raise silo.SiloRateLimited(retry_after=wait)
        if response.status_code != 401:
            return response
        # The session ended (or is not accepted): sign in again once
        _sign_out_all()
    return response


def _get(path, **params):
    """GET a Silo admin path; raise Unavailable if it cannot be read."""
    path_refused = PATH_REFUSED_KEY.format(path=path)
    if cache.get(REFUSED_KEY) or cache.get(path_refused):
        raise Unavailable("refused a moment ago")
    # The kind of session that worked last time first
    worked = cache.get(KIND_KEY)
    kinds = sorted(KINDS, key=lambda kind: kind != worked)
    try:
        for kind in kinds:
            response = _request(path, params, kind)
            if response.status_code not in (401, 403):
                break
    except (requests.RequestException, silo.SiloError) as error:
        _remember("error", error)
        raise Unavailable(str(error)) from error
    except Unavailable as error:
        _remember("refused", error)
        cache.set(REFUSED_KEY, "1", REFUSED_SECONDS)
        raise

    if response.status_code in (401, 403, 404):
        # The login may not read server admin data (or this Silo has no such
        # endpoint): stop asking for a while
        _remember("refused", f"{path}: {response.status_code}")
        cache.set(path_refused, "1", REFUSED_SECONDS)
        _sign_out_all()
        raise Unavailable(f"{path}: {response.status_code}")
    if response.ok:
        cache.set(KIND_KEY, kind, None)
    if not response.ok:
        _remember("error", f"{path}: {response.status_code}")
        raise Unavailable(f"{path}: {response.status_code}")
    try:
        body = response.json()
    except ValueError as error:
        _remember("error", f"{path}: not JSON")
        raise Unavailable("not JSON") from error
    _remember("ok", path)
    return body


def _paginate(path, **params):
    cursor = None
    for _page in range(MAX_PAGES):
        body = _get(path, limit=PAGE, cursor=cursor, **params)
        yield from body.get("items") or []
        page = body.get("page") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            return


def live_sessions():
    """Every live playback session on the server, or None if unknown.

    The list is shared by all users for a few seconds: the Home page and the
    admin's Ser nu page ask often.
    """
    cached = cache.get(SESSIONS_KEY)
    if cached is not None:
        return cached
    try:
        sessions = list(_paginate("/admin/sessions"))
    except Unavailable as error:
        logger.debug("Silo admin sessions unavailable: %s", error)
        return None
    cache.set(SESSIONS_KEY, sessions, SESSIONS_SECONDS)
    return sessions


def finished_since(profile_id, since):
    """(media item id, finished at) for a profile's completed plays, newest first.

    Returns None when Silo cannot be asked, so the caller uses its own read.
    """
    try:
        entries = list(
            _paginate(
                "/admin/playback-history",
                profile_id=profile_id,
                completed="true",
                ended_after=since.isoformat() if since else None,
            ),
        )
    except Unavailable as error:
        logger.debug("Silo admin playback history unavailable: %s", error)
        return None
    found = []
    for entry in entries:
        ended_at = parse_datetime(entry.get("ended_at") or "")
        if ended_at is None or not entry.get("media_item_id"):
            continue
        if entry.get("profile_id") and entry["profile_id"] != profile_id:
            continue
        if since and ended_at <= since:
            continue
        found.append((entry["media_item_id"], ended_at))
    found.sort(key=lambda pair: pair[1], reverse=True)
    return found


def check():
    """Try both reads now, for the admin's test button; return a short report."""
    forget()
    report = {}
    for name, path, params in (
        ("sessions", "/admin/sessions", {"limit": 1}),
        (
            "history",
            "/admin/playback-history",
            {
                "limit": 1,
                "ended_after": (timezone.now() - timedelta(days=1)).isoformat(),
            },
        ),
    ):
        try:
            _get(path, **params)
            report[name] = "ok"
        except Unavailable as error:
            report[name] = str(error)
    return report


def forget():
    """Forget the session token and any refusal (after the login changes)."""
    cache.delete_many(
        [
            *(TOKEN_KEY.format(kind=kind) for kind in KINDS),
            KIND_KEY,
            REFUSED_KEY,
            SESSIONS_KEY,
            PATH_REFUSED_KEY.format(path="/admin/sessions"),
            PATH_REFUSED_KEY.format(path="/admin/playback-history"),
        ],
    )
