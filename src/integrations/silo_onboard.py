"""Set up a Silo user's SiloTrack connection from their username and password.

An admin of SiloTrack types in a Silo user's login. SiloTrack signs in
to Silo as that user (the same as signing in to the Silo web page), creates
an API key for them with only the scopes the sync needs, and signs out again.
The password is never sent anywhere but Silo's own login.
"""

import logging
import threading
from dataclasses import dataclass

import requests
from django.conf import settings
from django.utils.translation import gettext as _

from integrations import silo

logger = logging.getLogger(__name__)

_REAL_REQUEST = requests.request
_HTTP_LOCAL = threading.local()


def _http_session():
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_LOCAL.session = session
    return session


KEY_LABEL = "SiloTrack"


class SiloLoginError(silo.SiloError):
    """Signing in or creating the key failed. The message is shown to the admin."""


@dataclass(frozen=True)
class SiloAccount:
    """What signing in told us about a Silo user."""

    user_id: str
    username: str
    profile_id: str
    profile_name: str
    # What Silo's "Connect apps" page shows for Jellyfin apps, or None
    jellyfin: dict | None = None


def _call(method, path, token=None, profile_id=None, extra_headers=None, **kwargs):
    silo.ensure_not_rate_limited()
    headers = {"Accept": "application/json", **(extra_headers or {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if profile_id:
        headers["X-Profile-Id"] = profile_id
    url = f"{settings.SILO_URL}/api/v2{path}"
    sender = (
        _http_session().request
        if requests.request is _REAL_REQUEST
        else requests.request
    )
    try:
        with silo._CONCURRENCY:
            response = sender(
                method,
                url,
                headers=headers,
                timeout=silo.TIMEOUT,
                **kwargs,
            )
    except requests.RequestException as exc:
        logger.warning("Could not reach Silo at %s: %s", settings.SILO_URL, exc)
        msg = _("Could not reach Silo. Try again later.")
        raise SiloLoginError(msg) from exc
    if response.status_code == 429:
        wait = silo.note_rate_limit(response)
        raise silo.SiloRateLimited(retry_after=wait)
    return response


def _problem(response):
    """Return Silo's explanation of an error answer, if it gave one."""
    try:
        body = response.json()
    except ValueError:
        return ""
    return body.get("detail") or body.get("title") or ""


def sign_in(username, password):
    """Sign in to Silo; return the session token and the account's details."""
    response = _call(
        "POST",
        "/auth/login",
        json={"username": username, "password": password},
    )
    if response.status_code in (400, 401, 403, 422):
        msg = _("Silo did not accept that username and password.")
        raise SiloLoginError(msg)
    if response.status_code == 429:
        msg = _("Silo has had too many sign-in attempts. Wait a little and retry.")
        raise SiloLoginError(msg)
    if not response.ok:
        msg = _("Silo answered with an error (%(status)s). Try again later.") % {
            "status": response.status_code,
        }
        raise SiloLoginError(msg)
    body = response.json()
    return body["access_token"], body.get("user") or {}


def sign_out(token):
    """End the Silo session; a failure here does not matter."""
    try:
        _call("POST", "/auth/logout", token=token)
    except silo.SiloError:
        logger.info("Could not sign out of the Silo session")


def list_profiles(token):
    """Return the account's household profiles, the primary one first."""
    response = _call("GET", "/profiles", token=token)
    if not response.ok:
        msg = _("Could not read the Silo profiles (%(status)s).") % {
            "status": response.status_code,
        }
        raise SiloLoginError(msg)
    profiles = response.json().get("items", [])
    if not profiles:
        msg = _("This Silo account has no profile yet. Sign in to Silo once first.")
        raise SiloLoginError(msg)
    return sorted(profiles, key=lambda p: not p.get("is_primary"))


def primary_profile(token):
    """Return the account's primary profile (or its only one)."""
    return list_profiles(token)[0]


def key_scopes(token, profile_id):
    """Return the scopes a new key gets: the sync's, and Silo's for reading.

    Silo names its scopes in /api-keys/scopes (for a signed-in account only);
    those for reading e-books and library files are picked from it by name.
    Without the list, the key gets the sync's scopes alone.
    """
    wanted = list(silo.KEY_SCOPES)
    try:
        response = _call("GET", "/api-keys/scopes", token=token, profile_id=profile_id)
    except SiloLoginError:
        return wanted
    if not response.ok:
        logger.info("Silo did not list its key scopes (%s)", response.status_code)
        silo.remember_reading_scopes(offered=False)
        return wanted
    offered = [
        scope.get("name", "")
        for scope in response.json().get("scopes", [])
        if scope.get("audience", "user") == "user"
    ]
    extra = [
        name
        for name in offered
        if name
        and name not in wanted
        and any(hint in name.lower() for hint in silo.READING_SCOPE_HINTS)
    ]
    silo.remember_reading_scopes(offered=bool(extra))
    logger.info(
        "Silo key scopes offered: %s; adding %s",
        ", ".join(offered),
        ", ".join(extra) or "none",
    )
    return wanted + extra


def create_key(token, profile_id):
    """Create an API key bound to the profile, with the scopes SiloTrack uses."""
    response = _call(
        "POST",
        "/api-keys",
        token=token,
        profile_id=profile_id,
        json={
            "label": KEY_LABEL,
            "scopes": key_scopes(token, profile_id),
            "profile_id": profile_id,
        },
    )
    if response.status_code == 403:
        detail = _problem(response)
        if "verification" in detail.lower() or "pin" in detail.lower():
            msg = _(
                "The main Silo profile has a PIN. Remove the PIN in Silo, set "
                "this user up, and add the PIN again.",
            )
        else:
            msg = _("Silo does not let this account create API keys.")
        raise SiloLoginError(msg)
    if response.status_code == 409:
        msg = _(
            "This Silo account has as many API keys as it may have. Delete an "
            "old one in Silo's settings and try again.",
        )
        raise SiloLoginError(msg)
    if not response.ok:
        detail = _problem(response)
        msg = _("Silo could not create an API key (%(status)s). %(detail)s") % {
            "status": response.status_code,
            "detail": detail,
        }
        raise SiloLoginError(msg.strip())
    body = response.json()
    return body["key"], str(body.get("id", ""))


def delete_other_keys(token, keep_id, profile_id):
    """Delete the profile's other SiloTrack keys; keep keep_id.

    Keys of the account's other profiles (household members' SiloTrack
    accounts) are left alone.
    """
    response = _call("GET", "/api-keys", token=token, profile_id=profile_id)
    if not response.ok:
        return
    for item in response.json().get("items", []):
        key_id = str(item.get("id", ""))
        if (
            item.get("label") == KEY_LABEL
            and key_id
            and key_id != keep_id
            and str(item.get("profile_id", "")) == str(profile_id)
        ):
            _call("DELETE", f"/api-keys/{key_id}", token=token, profile_id=profile_id)


def jellyfin_info(token):
    """Return how Jellyfin apps connect for this account, or None if unknown.

    The same as Silo's "Connect apps" page: the server address Jellyfin apps
    use, the server's name, and which username and password sign in.
    """
    try:
        response = _call("GET", "/compat/connect-info", token=token)
    except silo.SiloError:
        return None
    if not response.ok:
        logger.info("No Jellyfin connect info from Silo (%s)", response.status_code)
        return None
    body = response.json()
    jellyfin = body.get("jellyfin") or {}
    account = body.get("account") or {}
    if not jellyfin.get("enabled") or not jellyfin.get("public_url"):
        return None
    directory = bool(account.get("directory_login_available"))
    return {
        "url": jellyfin["public_url"],
        "server_name": jellyfin.get("server_name") or "",
        "username": account.get("directory_username", "") if directory else "",
        "silo_password": bool(account.get("password_login_available", True))
        and not directory,
    }


class SiloSession:
    """A Silo login as one user, closed again when the block ends.

    with SiloSession(username, password) as session:
        key = session.create_key(session.account.profile_id)
    """

    def __init__(self, username, password, *, with_jellyfin=False):
        """Remember the login; signing in happens on entering the block."""
        self.username = username
        self.password = password
        self.with_jellyfin = with_jellyfin
        self.token = None
        self.user = {}
        self.profiles = []
        self.account = None
        self.created_key_ids = []

    def __enter__(self):
        """Sign in and read the account's profiles (and Jellyfin details if requested)."""
        self.token, self.user = sign_in(self.username, self.password)
        try:
            self.profiles = list_profiles(self.token)
            primary = self.profiles[0]
            username = self.user.get("username") or self.username
            self.account = SiloAccount(
                user_id=str(self.user.get("id", "")),
                username=username,
                profile_id=str(primary["id"]),
                profile_name=primary.get("name") or username,
                jellyfin=jellyfin_info(self.token) if self.with_jellyfin else None,
            )
        except BaseException:
            sign_out(self.token)
            raise
        return self

    def __exit__(self, *exc):
        """Sign out of Silo."""
        sign_out(self.token)

    def create_key(self, profile_id):
        """Create a sync key bound to one of the account's profiles."""
        key, key_id = create_key(self.token, profile_id)
        self.created_key_ids.append(key_id)
        return key

    def delete_old_keys(self, profile_id):
        """Delete the profile's SiloTrack keys older than the newest one."""
        for key_id in self.created_key_ids[-1:]:
            delete_other_keys(self.token, key_id, profile_id)

    def get(self, path, profile_id=None, **params):
        """GET a path as this user; return (status, JSON or text)."""
        response = _call(
            "GET",
            path,
            token=self.token,
            profile_id=profile_id or self.account.profile_id,
            params=params,
        )
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, response.text[:500]

    def put(self, path, payload, profile_id=None, **params):
        """PUT JSON to a path as this user; return (status, JSON or text)."""
        response = _call(
            "PUT",
            path,
            token=self.token,
            profile_id=profile_id or self.account.profile_id,
            params=params,
            json=payload,
        )
        if response.status_code == 204:
            return 204, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, response.text[:500]

    def call(self, method, path, payload=None, profile_id=None, headers=None, **params):
        """Any request as this user; return (status, JSON, text or None)."""
        response = _call(
            method,
            path,
            token=self.token,
            profile_id=profile_id or self.account.profile_id,
            extra_headers=headers,
            params=params,
            json=payload,
        )
        if response.status_code == 204:
            return 204, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, response.text[:500]


def look_up(username, password, *, with_key=True):
    """Sign in as the Silo user; return their account and, if asked, a new key."""
    with SiloSession(username, password) as session:
        api_key = session.create_key(session.account.profile_id) if with_key else None
        return session.account, api_key


# What the snapshot reads, to design a start screen and poster preset from
SNAPSHOT_SETTING_HINTS = ("card", "overlay", "poster", "badge", "home", "library")


def snapshot(session):
    """Read a user's Silo layout and display settings; read-only.

    Used once to see what a fresh account's start screen, library pages,
    row recipes and poster settings look like on this server.
    """
    out = {}
    for name, path, params in [
        ("home_sections", "/profile/sections/settings", {"scope": "home"}),
        ("home_overrides", "/profile/sections", {"scope": "home"}),
        ("home_layout", "/home/layout", {}),
        ("section_flags", "/profile/sections/flags", {}),
        ("recipes", "/sections/recipes", {}),
        ("libraries", "/user/libraries", {}),
        ("overlay_config", "/settings/overlay-config", {}),
        ("settings_contract", "/settings/contract", {}),
        ("key_scopes", "/api-keys/scopes", {}),
    ]:
        out[name] = session.get(path, **params)

    status, libraries = out["libraries"]
    for library in (libraries or {}).get("items", []) if status == 200 else []:
        library_id = library.get("id")
        out[f"library_{library_id}_sections"] = session.get(
            "/profile/sections/settings",
            scope="library",
            library_id=library_id,
        )
        out[f"library_{library_id}_overrides"] = session.get(
            "/profile/sections",
            scope="library",
            library_id=library_id,
        )

    status, contract = out["settings_contract"]
    keys = []
    if status == 200 and isinstance(contract, dict):
        for setting in contract.get("settings", contract.get("items", [])):
            key = setting.get("key", "") if isinstance(setting, dict) else ""
            if any(hint in key.lower() for hint in SNAPSHOT_SETTING_HINTS):
                keys.append(key)
    if keys:
        out["settings_effective"] = session.get(
            "/settings/values/effective",
            keys=keys,
        )
        out["settings_profile"] = session.get(
            "/settings/values",
            keys=keys,
            scope="profile",
        )
        out["settings_account"] = session.get(
            "/settings/values",
            keys=keys,
            scope="account",
        )
    return out
