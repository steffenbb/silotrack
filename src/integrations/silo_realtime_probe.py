"""Find out which Silo credential may open realtime events (admin diagnostic).

Silo answers "Realtime authority could not be delegated" to the bridge's
sync keys, so the bridge polls instead. This signs in as one Silo user,
asks for a realtime ticket with the login session and with a few kinds of
temporary API key, and deletes every temporary key again.
"""

import logging

from integrations import silo_onboard

logger = logging.getLogger(__name__)

LABEL = "SiloTrack realtime test"
SYNC_SCOPES = ["catalog:read", "watch:read", "watch:write", "requests", "notifications"]
VARIANTS = (
    ("Profilnøgle med sync-rettigheder (som i dag)", True, SYNC_SCOPES),
    ("Kontonøgle med sync-rettigheder", False, SYNC_SCOPES),
    ("Profilnøgle kun med notifications", True, ["notifications"]),
    ("Kontonøgle kun med watch:read", False, ["watch:read"]),
    ("Profilnøgle uden rettigheder", True, []),
    ("Kontonøgle uden rettighedsfelt", False, None),
)


def _short(response):
    try:
        body = response.json()
        detail = body.get("detail") or body.get("title") or ""
    except ValueError:
        detail = response.text
    return f"{response.status_code} {detail}"[:200].strip()


def _ticket(token, profile_id, *, with_profile=True):
    response = silo_onboard._call(
        "POST",
        "/events/ws-ticket",
        token=token,
        profile_id=profile_id if with_profile else None,
    )
    return response.ok, _short(response)


def _capabilities(token, profile_id):
    """Silo's own word on realtime for this principal: allowed and state."""
    response = silo_onboard._call(
        "GET", "/events/capabilities", token=token, profile_id=profile_id
    )
    if not response.ok:
        return False, _short(response)
    body = response.json()
    detail = f"allowed={body.get('allowed')} state={body.get('state')}"
    channels = body.get("channels") or []
    if channels:
        names = [c.get("name") if isinstance(c, dict) else str(c) for c in channels]
        detail += " channels=" + ",".join(str(n) for n in names[:8])
    return bool(body.get("allowed")), detail[:300]


def run(username, password):
    """Return [{"name", "ok", "detail"}] for the session and each key kind."""
    rows = []
    with silo_onboard.SiloSession(username, password) as session:
        token = session.token
        profile_id = session.account.profile_id
        ok, detail = _ticket(token, profile_id)
        rows.append({"name": "Login-session", "ok": ok, "detail": detail})
        ok, detail = _ticket(token, profile_id, with_profile=False)
        rows.append({"name": "Login-session uden profil", "ok": ok, "detail": detail})
        primary = session.profiles[0] if session.profiles else {}
        locks = {
            k: primary.get(k)
            for k in primary
            if "pin" in k.lower() or "lock" in k.lower() or "restrict" in k.lower()
        }
        rows.append(
            {
                "name": "Profilens lås",
                "ok": True,
                "detail": str(locks or "ingen felter")[:300],
            }
        )
        ok, detail = _capabilities(token, profile_id)
        rows.append(
            {"name": "Silos realtime-status (session)", "ok": ok, "detail": detail}
        )
        for name, bound, scopes in VARIANTS:
            payload = {"label": LABEL}
            if bound:
                payload["profile_id"] = profile_id
            if scopes is not None:
                payload["scopes"] = scopes
            created = silo_onboard._call(
                "POST",
                "/api-keys",
                token=token,
                profile_id=profile_id,
                json=payload,
            )
            if not created.ok:
                rows.append(
                    {
                        "name": name,
                        "ok": False,
                        "detail": "Nøglen kunne ikke laves: " + _short(created),
                    }
                )
                continue
            body = created.json()
            key_id = str(body.get("id", ""))
            try:
                if scopes == SYNC_SCOPES and bound:
                    cap_ok, cap = _capabilities(body["key"], profile_id)
                    rows.append(
                        {
                            "name": "Silos realtime-status (sync-nøgle)",
                            "ok": cap_ok,
                            "detail": cap,
                        }
                    )
                ok, detail = _ticket(body["key"], profile_id)
                if not ok:
                    ok_bare, detail_bare = _ticket(
                        body["key"], profile_id, with_profile=False
                    )
                    if ok_bare:
                        ok, detail = True, "uden X-Profile-Id: " + detail_bare
                rows.append(
                    {
                        "name": name,
                        "ok": ok,
                        "detail": detail,
                        "scopes": ", ".join(body.get("scopes") or []) or "(ingen)",
                    }
                )
            finally:
                silo_onboard._call(
                    "DELETE",
                    f"/api-keys/{key_id}",
                    token=token,
                    profile_id=profile_id,
                )
        # Make sure nothing was left behind
        listed = silo_onboard._call(
            "GET", "/api-keys", token=token, profile_id=profile_id
        )
        left = [
            item
            for item in (listed.json().get("items", []) if listed.ok else [])
            if item.get("label") == LABEL
        ]
        for item in left:
            silo_onboard._call(
                "DELETE",
                f"/api-keys/{item['id']}",
                token=token,
                profile_id=profile_id,
            )
        rows.append(
            {"name": "Testnøgler tilbage", "ok": not left, "detail": str(len(left))}
        )
    return rows
