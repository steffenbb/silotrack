"""Silo key and backup health for the admin health page.

A background job checks every connected user's Silo key every few hours and
remembers the answer, so a key that Silo stopped accepting (deleted, expired,
scopes taken away) shows up on the health page before the user notices.
Backups record when they were last downloaded.
"""

import hashlib
import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from integrations import silo

logger = logging.getLogger(__name__)

KEY_STATE_SECONDS = 7 * 24 * 60 * 60
BACKUP_KEY = "silotrack-last-backup"
BACKUP_STALE = timedelta(hours=36)

OPTIONAL_PROBES = {
    "requests": "/requests/status",
    "notifications": "/notifications/unread-count",
    "ebooks": silo.EBOOK_PROBE,  # 404 means allowed past the scope check
}

KEY_STATES = {
    "ok": "Virker",
    "limited": "Virker, men mangler rettigheder",
    "rejected": "Afvist af Silo",
    "missing": "Ingen nøgle",
    "unknown": "Silo svarede ikke",
}


def _key_state_key(user_id):
    return f"silo-key-health-{user_id}"


# A key Silo refused is not tried by the syncs and the bridge until this has
# passed or the user saves a new key: retrying it every minute only fills the
# log. Keyed on the stored (encrypted) key, so a new key is tried at once.
REJECTED_SECONDS = 6 * 60 * 60


def _rejected_key(user_id):
    return f"silo-key-rejected-{user_id}"


def _fingerprint(user):
    return hashlib.sha256(user.silo_api_key.encode()).hexdigest()[:16]


def mark_rejected(user):
    """Remember that Silo refused the user's current key."""
    cache.set(_rejected_key(user.id), _fingerprint(user), REJECTED_SECONDS)


def clear_rejected(user):
    """Forget a refusal, after the key worked again."""
    cache.delete(_rejected_key(user.id))


def usable(users):
    """Return the users whose current key Silo has not recently refused."""
    users = list(users)
    marks = cache.get_many([_rejected_key(user.id) for user in users])
    return [
        user
        for user in users
        if marks.get(_rejected_key(user.id)) != _fingerprint(user)
    ]


def check_key(user):
    """Ask Silo whether the user's key still works; remember and return it."""
    client = silo.client_for(user)
    result = {"state": "missing", "missing": []} if client is None else _probe(client)
    result["checked_at"] = timezone.now()
    result["label"] = KEY_STATES[result["state"]]
    previous = cache.get(_key_state_key(user.id))
    if result["state"] != "unknown":
        cache.set(_key_state_key(user.id), result, KEY_STATE_SECONDS)
        if result["state"] != "ok" or (previous and previous.get("state") != "ok"):
            silo.forget_scopes(user)
    if result["state"] == "rejected":
        mark_rejected(user)
    elif result["state"] in ("ok", "limited"):
        clear_rejected(user)
    return result


def _probe(client):
    """Return {"state", "missing"} for one client."""
    try:
        missing = silo.missing_scopes(client.api_key, client.profile_id)
    except silo.SiloError as error:
        logger.info("Silo key check failed: %s", error)
        return {"state": "unknown", "missing": []}
    if len(missing) == len(silo.REQUIRED_SCOPES):
        return {"state": "rejected", "missing": missing}
    for scope, path in OPTIONAL_PROBES.items():
        try:
            client.get(path)
        except silo.SiloAuthError:
            missing.append(scope)
        except silo.SiloError:
            continue
    return {"state": "limited" if missing else "ok", "missing": missing}


def key_state(user):
    """The last remembered key check for a user, or None."""
    return cache.get(_key_state_key(user.id))


def key_states(users):
    """Remembered key checks by user id."""
    found = cache.get_many([_key_state_key(user.id) for user in users])
    return {user.id: found.get(_key_state_key(user.id)) for user in users}


def record_backup(size, by):
    """Remember that a backup was downloaded now."""
    cache.set(
        BACKUP_KEY,
        {"at": timezone.now(), "bytes": size, "by": by},
        None,
    )


def last_backup():
    """The last backup download, with a stale flag, or None."""
    backup = cache.get(BACKUP_KEY)
    if not backup:
        return None
    return {
        **backup,
        "megabytes": round(backup["bytes"] / 2**20, 1),
        "stale": timezone.now() - backup["at"] > BACKUP_STALE,
    }


BACKUP_ALARM_KEY = "silotrack-backup-alarm"
BACKUP_ALARM_SECONDS = 24 * 60 * 60


def backup_alarm(users):
    """Push the admins a warning, once a day, while the last backup is too old.

    The nightly backup runs outside this app; if it stops (a moved domain, a
    missing key), this is how anyone finds out. Returns how many devices
    took the warning.
    """
    from users import push

    backup = last_backup()
    if not backup or not backup["stale"]:
        return 0
    if not cache.add(BACKUP_ALARM_KEY, "1", BACKUP_ALARM_SECONDS):
        return 0
    hours = int((timezone.now() - backup["at"]).total_seconds() // 3600)
    message = {
        "title": "SiloTrack: backup mangler",
        "body": f"Seneste backup er {hours} timer gammel. Tjek den natlige backup.",
        "url": "/admin/",
    }
    return sum(push.deliver(user, message) for user in users if user.is_superuser)
