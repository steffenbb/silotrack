"""Silo's organization admin API: create users, groups and group members.

SiloTrack signs in with the saved Silo manager login (an organization
admin), opens an organization admin session the same way Silo's own
organization admin page does, and acts through it:

- new Silo accounts: an invitation link is made and accepted straight away
  with a generated password, so the account exists at once;
- access groups: which libraries each group may use;
- members: every household profile belongs to one access group.

Libraries the organization cannot use (disabled) are never returned.
"""

import hashlib
import json
import logging
import secrets
import string
import time
import uuid

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import silo, silo_onboard
from integrations.imports import helpers

logger = logging.getLogger(__name__)

PEOPLE_PAGE = 50
# A signed-in organization admin session is kept (encrypted) and reused by
# the next request for this long at most, so admin pages skip Silo's sign-in
SESSION_SECONDS = 15 * 60
SESSION_KEY = "silo-org-session:{login}"
PEOPLE_MAX_PAGES = 20
PASSWORD_ALPHABET = "".join(
    c for c in string.ascii_letters + string.digits if c not in "0O1lI"
)
# Group fields Silo expects back whole when a group is changed
GROUP_FIELDS = (
    "name",
    "description",
    "library_ids",
    "is_default",
    "allowed_permissions",
    "audio_transcode_allowed",
    "download_allowed",
    "download_transcode_allowed",
    "max_local_stream_bitrate_kbps",
    "max_playback_quality",
    "max_profiles",
    "max_remote_stream_bitrate_kbps",
    "max_streams",
    "max_transcodes",
    "requests_allowed",
    "transcode_allowed",
)


class OrgError(silo.SiloError):
    """Silo refused or failed; the message is shown to the admin."""


class StaleError(OrgError):
    """Something changed in Silo meanwhile; read again and retry."""


class AuthError(OrgError):
    """Silo no longer accepts the session token (401)."""


class OrgRateLimited(OrgError, silo.SiloRateLimited):
    """Silo rate-limited the organization API (HTTP 429)."""


def generate_password():
    """A password that is easy to type: three groups of four characters."""
    groups = [
        "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3)
    ]
    return "-".join(groups)


def _bloem(method, path, token, body=None, *, idempotent=False):
    if silo.is_rate_limited():
        raise OrgRateLimited(
            retry_after=max(1, int(silo.rate_limit_remaining() + 0.999))
        )
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    if idempotent:
        headers["Idempotency-Key"] = str(uuid.uuid4())
    url = f"{settings.SILO_URL}/api/bloem/v2{path}"
    sender = (
        silo._http_session().request
        if requests.request is silo._REAL_REQUEST
        else requests.request
    )
    try:
        with silo._CONCURRENCY:
            response = sender(
                method,
                url,
                headers=headers,
                json=body,
                timeout=silo.TIMEOUT,
            )
    except requests.RequestException as exc:
        logger.warning("Could not reach Silo's organization API: %s", exc)
        raise OrgError(
            "Kunne ikke få forbindelse til Silo. Prøv igen om lidt."
        ) from exc
    if response.status_code == 429:
        wait = silo.note_rate_limit(response)
        raise OrgRateLimited(retry_after=wait)
    if response.ok:
        if response.status_code in (204, 205) or not response.content:
            return {}
        return response.json()
    raise _error(response)


def _error(response):
    try:
        body = response.json()
    except ValueError:
        body = {}
    code = body.get("error") or body.get("code") or ""
    message = body.get("message") or body.get("detail") or body.get("title") or ""
    fields = body.get("fields") or {}
    if fields:
        message = f"{message} ({', '.join(f'{k}: {v}' for k, v in fields.items())})"
    logger.info("Silo organization API %s: %s %s", response.status_code, code, message)
    if response.status_code == 409 or code == "authorization_state_stale":
        return StaleError(message or "Noget blev ændret i Silo imens.")
    if response.status_code in (401, 403):
        error_class = AuthError if response.status_code == 401 else OrgError
        return error_class(
            "Silo tillod det ikke (%s). Er det gemte login administrator for organisationen?"
            % (message or code or response.status_code),
        )
    return OrgError(
        f"Silo svarede med en fejl ({response.status_code}): {message or code or '-'}",
    )


def _ids(library_ids):
    """A group's library ids as Silo's web app sends them: strings, or None for all.

    (An invitation's group id, unlike these, must be a number.)
    """
    if library_ids is None:
        return None
    return sorted({str(i) for i in library_ids}, key=int)


# Lists read from Silo are kept briefly so admin pages open fast; any change
# made through SiloTrack forgets them at once
CACHE_SECONDS = 60
LIBRARIES_CACHE_SECONDS = 5 * 60
CACHED_PATHS = (
    "/organization/libraries",
    "/organization/groups",
    "/organization/people",
    "/organization/entitlement-cohorts",
    "/organization/invitations",
)
CACHE_VERSION_KEY = "silo-org-cache-version"
# How long an older list may still be shown while it is read again
KEEP_SECONDS = 60 * 60


def _fresh_seconds(path):
    return LIBRARIES_CACHE_SECONDS if "libraries" in path else CACHE_SECONDS


def _refresh_later(path):
    """Read a list from Silo again in the background, once at a time."""
    if cache.add(f"silo-org-refreshing:{path}", "1", 2 * 60):
        from integrations import tasks

        tasks.silo_org_refresh.delay(path)


def refresh(path):
    """Read one organization list from Silo and keep it (the background task)."""
    try:
        if path == OVERVIEW_PATH:
            build_people_overview()
            return
        with OrgSession() as org:
            org.get(path, fresh=True)
    finally:
        cache.delete(f"silo-org-refreshing:{path}")


def _cache_key(path):
    if not path.startswith(CACHED_PATHS) or "jobs" in path:
        return None
    version = cache.get_or_set(CACHE_VERSION_KEY, 1, None)
    return f"silo-org:{version}:{path}"


def forget_cache():
    """Forget every cached Silo organization list."""
    try:
        cache.incr(CACHE_VERSION_KEY)
    except ValueError:
        cache.set(CACHE_VERSION_KEY, 2, None)


PERSONAL_PREFIX = "Personlig: "


def personal_marker(account_id):
    """The text in a personal group's description that names its person."""
    return f"[person:{account_id}]"


def is_personal(group):
    """Whether a group is one person's own (made by SiloTrack)."""
    return "[person:" in (group.get("description") or "")


def organizations(user_token):
    """The organizations the signed-in account administers."""
    found = _bloem("GET", "/organizations", user_token).get("organizations") or []
    return [org for org in found if org.get("membership_role") == "admin"]


def _session_key(login):
    """Where this login's open admin session is kept; a changed login misses it."""
    if not login.pk:
        return None
    stamp = login.saved_at.timestamp() if login.saved_at else 0
    digest = hashlib.sha256(
        f"{login.pk}|{stamp}|{login.username}|{login.password}".encode(),
    ).hexdigest()[:24]
    return SESSION_KEY.format(login=digest)


def forget_session(login=None):
    """Forget the kept admin session, so the next request signs in again."""
    # Imported here: users.models imports integrations at import time
    from users.models import SiloManagerLogin

    login = login or SiloManagerLogin.current()
    key = login and _session_key(login)
    if key:
        cache.delete(key)


class OrgSession:
    """An organization admin session from the saved manager login.

    Use it as a context manager. The signed-in session is kept encrypted for
    a few minutes and reused by the next request; when Silo stops accepting
    it, it signs in again. A session that cannot be kept is signed out.
    """

    def __init__(self, login=None):
        """Use the given login, or the saved one."""
        # Imported here: users.models imports integrations at import time
        from users.models import SiloManagerLogin

        self.login = login or SiloManagerLogin.current()
        if self.login is None:
            raise OrgError(
                "Der er ikke gemt noget Silo-administratorlogin. Gem det under Silo › Forbindelse i admin.",
            )
        self.user_token = None
        self.token = None
        self.policy_revision = 0
        self.organization = {}
        # True when the tokens came from the kept session
        self.reused = False
        # True when the tokens are kept for the next request: no sign-out
        self.kept = False
        self.seconds = SESSION_SECONDS

    def __enter__(self):
        """Get ready; Silo is only signed in to when something is not cached."""
        return self

    def connect(self):
        """Sign in now (to test the login), even when lists are cached."""
        self._ensure()

    def _restore(self):
        """Take the kept session, if there is one."""
        key = _session_key(self.login)
        saved = key and cache.get(key)
        if not saved:
            return False
        try:
            data = json.loads(helpers.decrypt(saved))
            self.user_token = data["user_token"]
            self.token = data["token"]
            self.policy_revision = data.get("policy_revision") or 0
            self.organization = data.get("organization") or {}
        except Exception:  # noqa: BLE001 - broken or from another secret key
            cache.delete(key)
            self.user_token = self.token = None
            return False
        self.reused = True
        self.kept = True
        return True

    def _keep(self):
        """Keep the session for the next request, encrypted."""
        key = _session_key(self.login)
        if not key or not self.token or not self.user_token:
            return
        data = {
            "user_token": self.user_token,
            "token": self.token,
            "policy_revision": self.policy_revision,
            "organization": self.organization,
        }
        try:
            cache.set(key, helpers.encrypt(json.dumps(data)), self.seconds)
        except Exception:
            logger.warning("Could not keep the Silo admin session", exc_info=True)
            self.kept = False
            return
        self.kept = True

    def _drop(self):
        """Silo refused the kept session: forget it and sign in again."""
        forget_session(self.login)
        self.user_token = self.token = None
        self.reused = self.kept = False
        self._ensure()

    def _admin(self, method, path, body=None, *, idempotent=False):
        """Call an admin path; a refused kept session is renewed once."""
        try:
            return _bloem(
                method, f"/admin{path}", self.token, body, idempotent=idempotent
            )
        except AuthError:
            if not self.reused:
                raise
            self._drop()
            return _bloem(
                method, f"/admin{path}", self.token, body, idempotent=idempotent
            )

    def _ensure(self):
        """Sign in and open the organization admin session, once."""
        if self.token:
            return
        if self._restore():
            return
        username, password = self.login.credentials()
        try:
            self.user_token, _account = silo_onboard.sign_in(username, password)
        except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
            self._remember_error(str(error))
            raise OrgError(str(error)) from error
        try:
            orgs = organizations(self.user_token)
            if not orgs:
                raise OrgError(
                    "Det gemte Silo-login er ikke administrator for en organisation.",
                )
            wanted = self.login.organization_id
            self.organization = next(
                (org for org in orgs if str(org.get("id")) == wanted),
                orgs[0],
            )
            self._open_session()
        except OrgError as error:
            self._remember_error(str(error))
            self._sign_out()
            raise

    def _open_session(self):
        answer = _bloem(
            "POST",
            "/admin/session",
            self.user_token,
            {"scope": "organization", "organization_id": str(self.organization["id"])},
        )
        self.token = answer["access_token"]
        context = answer.get("context") or {}
        self.policy_revision = context.get("policy_revision") or 0
        try:
            expires = int(answer.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires = 0
        # Renew a little before Silo would refuse it
        self.seconds = (
            min(SESSION_SECONDS, expires - 60) if expires else SESSION_SECONDS
        )
        if self.seconds > 60:
            self._keep()
        else:
            self.kept = False

    def _sign_out(self):
        if self.user_token:
            silo_onboard.sign_out(self.user_token)
            self.user_token = None

    def __exit__(self, *exc):
        """Sign out of Silo, unless the session is kept for the next request."""
        if not self.kept:
            self._sign_out()
        if exc[0] is None and self.token and not self.reused:
            self._remember_ok()

    def _remember_ok(self):
        login = self.login
        login.last_ok_at = timezone.now()
        login.last_error = ""
        login.organization_id = str(self.organization.get("id", ""))
        login.organization_name = self.organization.get("name", "")
        if login.pk:
            login.save(
                update_fields=[
                    "last_ok_at",
                    "last_error",
                    "organization_id",
                    "organization_name",
                ],
            )

    def _remember_error(self, message):
        if self.login.pk:
            self.login.last_error = message[:500]
            self.login.save(update_fields=["last_error"])

    def get(self, path, *, fresh=False):
        """GET an organization admin path; lists are cached for a short while.

        A list older than its cache time is still returned at once, and a
        background task reads it from Silo again, so admin pages do not wait
        for a Silo sign-in. Changes made here forget the cache right away.
        """
        key = _cache_key(path)
        if key and not fresh:
            found = cache.get(key)
            if isinstance(found, dict) and "answer" in found and "at" in found:
                if time.time() - found["at"] >= _fresh_seconds(path):
                    _refresh_later(path)
                return found["answer"]
        self._ensure()
        answer = self._admin("GET", path)
        if key:
            cache.set(key, {"at": time.time(), "answer": answer}, KEEP_SECONDS)
        return answer

    def change(self, method, path, body=None, *, revision=True, idempotent=False):
        """Change something; on a stale revision, read it again and retry once."""
        self._ensure()
        forget_cache()
        for attempt in range(2):
            payload = dict(body or {})
            if revision:
                payload["expected_revision"] = self.policy_revision
            try:
                return self._admin(method, path, payload, idempotent=idempotent)
            except StaleError:
                if attempt or not revision:
                    raise
                try:
                    self._open_session()
                except AuthError:
                    if not self.reused:
                        raise
                    self._drop()
        return {}  # pragma: no cover

    # Libraries -------------------------------------------------------------

    def libraries(self):
        """The organization's enabled libraries: {id, name, type}, by name."""
        found = self.get("/organization/libraries").get("libraries") or []
        enabled = [
            {
                "id": str(lib.get("folder_id") or lib.get("id")),
                "name": lib.get("name") or "",
                "type": lib.get("type") or "",
            }
            for lib in found
            if lib.get("access_kind") == "owned"
            or (lib.get("entitlement") or {}).get("status") == "active"
        ]
        return sorted(enabled, key=lambda lib: lib["name"].lower())

    # Groups ----------------------------------------------------------------

    def groups(self):
        """The organization's access groups, by name."""
        found = self.get("/organization/groups").get("groups") or []
        for group in found:
            group["id"] = str(group["id"])
            if group.get("library_ids") is not None:
                group["library_ids"] = [str(i) for i in group["library_ids"]]
        return sorted(
            found, key=lambda g: (not g.get("is_default"), g.get("name", "").lower())
        )

    def group(self, group_id):
        """One access group, or None."""
        return next((g for g in self.groups() if g["id"] == str(group_id)), None)

    def create_group(self, name, description, library_ids):
        """Create a group; library_ids None means every library."""
        body = {
            "name": name,
            "description": description,
            "library_ids": _ids(library_ids),
            "is_default": False,
        }
        return self.change("POST", "/organization/groups", body).get("group") or {}

    def update_group(self, group, name, description, library_ids):
        """Change a group's name, description and libraries; keep the rest."""
        body = {field: group.get(field) for field in GROUP_FIELDS if field in group}
        body.update(name=name, description=description, library_ids=_ids(library_ids))
        return (
            self.change("PUT", f"/organization/groups/{group['id']}", body).get("group")
            or {}
        )

    def delete_group(self, group_id):
        """Delete a group."""
        self.change("DELETE", f"/organization/groups/{group_id}")

    # People ----------------------------------------------------------------

    def people(self):
        """Every person in the organization with their profiles."""
        everyone = []
        cursor = ""
        for _page in range(PEOPLE_MAX_PAGES):
            query = f"limit={PEOPLE_PAGE}" + (f"&cursor={cursor}" if cursor else "")
            answer = self.get(f"/organization/people?{query}")
            everyone.extend(answer.get("items") or [])
            cursor = answer.get("next_cursor") or ""
            if not cursor:
                break
        for person in everyone:
            person["account_id"] = str(person.get("account_id"))
            for profile in person.get("profiles") or []:
                profile["id"] = str(profile.get("id"))
                if profile.get("group_id") is not None:
                    profile["group_id"] = str(profile["group_id"])
        return everyone

    def person(self, account_id):
        """One person, fresh from Silo."""
        return self.get(f"/organization/people/{account_id}").get("person") or {}

    def set_profile_group(self, account_id, profile_id, group_id):
        """Move one household profile into an access group."""
        person = self.person(account_id)
        body = {
            "expected_revision": person.get("security_revision") or 0,
            "group_id": int(group_id),
        }
        return self.change(
            "PATCH",
            f"/organization/people/{account_id}/profiles/{profile_id}",
            body,
            revision=False,
            idempotent=True,
        )

    # Per-person libraries (Silo policies) ------------------------------------

    # One person's own libraries -------------------------------------------
    #
    # Silo can only make a personal policy from an existing one, and an
    # organization may have none. So a person gets their own access group
    # instead, named PERSONAL_PREFIX + their name and marked with their
    # account id; their profiles move into it, and back when it is removed.

    def personal_group(self, account_id):
        """The person's own group, or None."""
        marker = personal_marker(account_id)
        return next(
            (g for g in self.groups() if marker in (g.get("description") or "")),
            None,
        )

    def set_person_libraries(self, person, library_ids):
        """Give one person their own libraries; None means every library.

        Return {profile id: group id} of the groups the profiles were in
        before, for moving them back later ({} when the group already existed).
        """
        account_id = str(person["account_id"])
        who = person.get("display_name") or person.get("email") or account_id
        name = f"{PERSONAL_PREFIX}{who}"[:100]
        description = f"Egne biblioteker for {who}, lavet i SiloTrack. {personal_marker(account_id)}"
        group = self.personal_group(account_id)
        if group is not None:
            self.update_group(group, name, description, library_ids)
            return {}
        created = self.create_group(name, description, library_ids)
        group_id = str(created.get("id") or "")
        if not group_id:
            group = self.personal_group(account_id)
            if group is None:
                raise OrgError("Silo lavede ikke personens gruppe.")
            group_id = group["id"]
        previous = {}
        for profile in person.get("profiles") or []:
            previous[str(profile["id"])] = str(profile.get("group_id") or "")
            self.set_profile_group(account_id, profile["id"], group_id)
        return previous

    def reset_person_libraries(self, person, previous=None):
        """Move the person's profiles back to their groups; delete their own."""
        account_id = str(person["account_id"])
        group = self.personal_group(account_id)
        if group is None:
            return
        default = next((g["id"] for g in self.groups() if g.get("is_default")), None)
        known = {g["id"] for g in self.groups()}
        for profile in self.person(account_id).get("profiles") or []:
            if str(profile.get("group_id")) != group["id"]:
                continue
            back = (previous or {}).get(str(profile["id"]))
            target = back if back in known and back != group["id"] else default
            if target:
                self.set_profile_group(account_id, profile["id"], target)
        self.delete_group(group["id"])

    # New accounts ----------------------------------------------------------

    def create_account(self, email, password, group_id):
        """Create a Silo account in the group; return its username."""
        body = {
            "delivery": "link",
            "create_profile": True,
            "show_tour": False,
            "note": "SiloTrack",
            # Silo's web client sends the group as a number and no library
            # list (the group decides); a string id is refused with 400.
            "access_group_id": int(group_id) if group_id else None,
            "library_ids": None,
        }
        answer = self.change("POST", "/organization/invitations", body)
        token = answer.get("claim_token")
        if not token:
            raise OrgError(
                "Silo lavede invitationen, men gav ikke noget link til at tage imod den."
            )
        return accept_invitation(token, email, password)


OVERVIEW_SECONDS = 5 * 60


def people_overview():
    """Silo's view of everyone, for the Konti page; None if Silo can't be asked.

    {"by_profile": {profile id: {...}}, "people": [...], "invitations": [...]}
    Kept for a few minutes (and forgotten when SiloTrack changes
    something in Silo), so the page does not sign in to Silo on every load.
    """
    found = cache.get(_overview_key())
    if isinstance(found, dict) and "at" in found:
        if time.time() - found["at"] >= OVERVIEW_SECONDS:
            _refresh_later(OVERVIEW_PATH)
        return found["overview"] or None  # {} remembers that Silo could not be asked
    return build_people_overview()


OVERVIEW_PATH = "people-overview"


def _overview_key():
    version = cache.get_or_set(CACHE_VERSION_KEY, 1, None)
    return f"silo-org:{version}:{OVERVIEW_PATH}"


def build_people_overview():
    """Ask Silo for everyone and keep it; None if Silo can't be asked."""
    key = _overview_key()
    try:
        with OrgSession() as org:
            groups = {g["id"]: g for g in org.groups()}
            people = org.people()
            invitations = org.get("/organization/invitations").get("invitations") or []
    except OrgError as error:
        logger.info("Silo people overview unavailable: %s", error)
        cache.set(key, {"at": time.time(), "overview": {}}, OVERVIEW_SECONDS)
        return None

    by_profile = {}
    everyone = []
    for person in people:
        info = {
            "account_id": person["account_id"],
            "name": person.get("display_name") or person.get("email") or "",
            "email": person.get("email") or "",
            "status": person.get("membership_status") or person.get("status") or "",
            "last_activity": parse_datetime(person.get("last_activity") or ""),
            "profiles": [],
        }
        for profile in person.get("profiles") or []:
            group = groups.get(profile.get("group_id")) or {}
            entry = {
                "profile_id": profile["id"],
                "profile": profile.get("name") or "",
                "group": "Egne biblioteker"
                if is_personal(group)
                else group.get("name", ""),
                "group_id": profile.get("group_id"),
            }
            info["profiles"].append(entry)
            by_profile[profile["id"]] = {**info, **entry}
        everyone.append(info)
    pending = [
        {
            "email": invite.get("email") or "",
            "created_at": parse_datetime(invite.get("created_at") or ""),
            "expires_at": parse_datetime(invite.get("expires_at") or ""),
            "invited_by": invite.get("invited_by_name") or "",
        }
        for invite in invitations
        if invite.get("status") == "pending"
    ]
    overview = {"by_profile": by_profile, "people": everyone, "invitations": pending}
    cache.set(key, {"at": time.time(), "overview": overview}, KEEP_SECONDS)
    return overview


def accept_invitation(token, email, password):
    """Accept an invitation link as the new user; return their username."""
    if silo.is_rate_limited():
        raise OrgRateLimited(
            retry_after=max(1, int(silo.rate_limit_remaining() + 0.999))
        )
    url = f"{settings.SILO_URL}/api/v2/invitations/accept"
    try:
        with silo._CONCURRENCY:
            response = requests.post(
                url,
                json={"token": token, "email": email, "password": password},
                headers={"Accept": "application/json"},
                timeout=silo.TIMEOUT,
            )
    except requests.RequestException as exc:
        raise OrgError(
            "Kunne ikke få forbindelse til Silo. Prøv igen om lidt."
        ) from exc
    if response.status_code == 429:
        wait = silo.note_rate_limit(response)
        raise OrgRateLimited(retry_after=wait)
    if response.status_code == 409:
        raise OrgError("Silo har allerede en konto med denne e-mailadresse.")
    if not response.ok:
        try:
            detail = response.json().get("detail") or response.json().get("title")
        except ValueError:
            detail = ""
        raise OrgError(
            f"Silo oprettede ikke kontoen ({response.status_code}): {detail or '-'}",
        )
    body = response.json()
    tokens = body.get("tokens") or {}
    if tokens.get("access_token"):
        silo_onboard.sign_out(tokens["access_token"])
    username = body.get("username")
    if not username:
        raise OrgError("Silo oprettede kontoen, men oplyste ikke brugernavnet.")
    return username
