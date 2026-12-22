"""Admin page: set Silo users up and manage their 7-day welcome links."""

import json

from django.contrib import admin, messages
from django.core.cache import cache
from django.db.models import Max
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from app.models import Episode, Movie
from integrations import silo_onboard, silo_org, silo_server
from integrations.imports import helpers as import_helpers
from users import mail, silo_onboarding
from users.models import SiloManagerLogin, SiloOnboarding

LIST_LIMIT = 40
SNAPSHOT_KEY = "silo-layout-snapshot"
SNAPSHOT_SECONDS = 24 * 60 * 60
GROUPS_KEY = "silo-org-groups"
GROUPS_SECONDS = 5 * 60
MANAGER_ACTIONS = ("manager_save", "manager_test", "manager_remove")


def onboarding_view(request):
    """Brugere › Opret bruger: new users from an email, or existing Silo logins."""
    results = []
    if request.method == "POST":
        action = request.POST.get("action", "create")
        if action == "create_new":
            created = silo_onboarding.create_users(
                request.user,
                silo_onboarding.parse_emails(request.POST.get("emails", "")),
                request.POST.get("group_id", ""),
                show_password=request.POST.get("show_password") == "on",
                language=request.POST.get("language", ""),
            )
            results.extend(_new_result(request, result) for result in created)
        else:
            if action == "bulk":
                pairs = silo_onboarding.parse_bulk(request.POST.get("bulk", ""))
            else:
                pairs = [
                    (
                        request.POST.get("username", ""),
                        request.POST.get("password", ""),
                    ),
                ]
            results.extend(
                _set_up_one(request, username, password) for username, password in pairs
            )

    groups, groups_error = cached_groups()
    context = {
        **admin.site.each_context(request),
        "title": "Opret bruger",
        "results": results,
        "manager": SiloManagerLogin.current(),
        "groups": groups,
        "groups_error": groups_error,
    }
    return TemplateResponse(request, "admin/silotrack_onboarding.html", context)


# How far a welcome link's person has come, in the order the list shows them
STAGE_ORDER = ("new", "opened", "loggedin", "watched", "old")


def _stage(link, last_watched):
    if not link.is_active:
        return "old"
    if last_watched:
        return "watched"
    if link.user.last_login:
        return "loggedin"
    if link.first_opened_at:
        return "opened"
    return "new"


def links_view(request):
    """Brugere › Velkomstlinks: list, copy, extend or revoke welcome links."""
    if request.method == "POST":
        action = request.POST.get("action")
        if action in ("revoke", "extend", "mail"):
            _change_link(request, action)
        return redirect("admin:silotrack_links")

    silo_onboarding.forget_old_passwords()
    links = list(
        SiloOnboarding.objects.select_related("user", "created_by")[:LIST_LIMIT],
    )
    last_watched = _last_watched([link.user_id for link in links])
    mails = mail.latest_by_onboarding(links)
    rows = []
    for link in links:
        url = _link(request, link)
        rows.append(
            {
                "link": link,
                "url": url,
                "message": silo_onboarding.share_message(link, url),
                "last_watched": last_watched.get(link.user_id),
                "mail": mails.get(link.id),
                "stage": _stage(link, last_watched.get(link.user_id)),
            },
        )
    # Links that still need a nudge first, finished and expired ones last
    rows.sort(key=lambda row: STAGE_ORDER.index(row["stage"]))
    context = {
        **admin.site.each_context(request),
        "title": "Velkomstlinks",
        "rows": rows,
        "active_count": sum(1 for row in rows if row["link"].is_active),
    }
    return TemplateResponse(request, "admin/silotrack_links.html", context)


def connection_view(request):
    """Silo › Forbindelse: the Silo manager login and the read-only snapshot."""
    if request.method == "POST":
        action = request.POST.get("action")
        if action in MANAGER_ACTIONS:
            _manager_action(request, action)
        elif action == "server_check":
            _server_check(request)
            return redirect(reverse("admin:silotrack_silo_connection") + "#server")
        elif action == "realtime_probe":
            _realtime_probe(request)
            return redirect(reverse("admin:silotrack_silo_connection") + "#realtime")
        elif action == "snapshot":
            _take_snapshot(request)
            return redirect(reverse("admin:silotrack_silo_connection") + "#snapshot")
        return redirect("admin:silotrack_silo_connection")

    snapshot = cache.get(SNAPSHOT_KEY)
    context = {
        **admin.site.each_context(request),
        "title": "Silo-forbindelse",
        "manager": SiloManagerLogin.current(),
        "server_status": silo_server.status(),
        "realtime_probe": cache.get(REALTIME_PROBE_KEY),
        "snapshot": json.dumps(snapshot, indent=1, ensure_ascii=False)
        if snapshot
        else "",
        "snapshot_users": [
            link
            for link in SiloOnboarding.objects.exclude(password="")[:LIST_LIMIT]
            if link.is_active
        ],
    }
    return TemplateResponse(request, "admin/silotrack_silo_connection.html", context)


def _set_up_one(request, username, password):
    try:
        result = silo_onboarding.set_up(
            request.user,
            username,
            password,
            show_password=request.POST.get("show_password") == "on",
            profiles=request.POST.get("profiles") == "on",
            language=request.POST.get("language", ""),
        )
    except silo_onboarding.SetupError as error:
        return {"username": username, "error": str(error)}
    url = _link(request, result.onboarding)
    notes = list(result.notes)
    sent = None
    if result.onboarding.user.email and request.POST.get("send_mail") == "on":
        sent = silo_onboarding.mail_link(result.onboarding)
        notes.append(silo_onboarding.mail_note(sent))
    return {
        "username": result.onboarding.silo_username,
        "mail": sent,
        "url": url,
        "message": silo_onboarding.share_message(result.onboarding, url),
        "notes": notes,
        "onboarding": result.onboarding,
    }


def _change_link(request, action):
    link = SiloOnboarding.objects.filter(id=request.POST.get("onboarding_id")).first()
    if link is None:
        messages.error(request, _("Unknown link."))
    elif action == "mail":
        sent = silo_onboarding.mail_link(link)
        if sent is None:
            messages.error(
                request,
                f"{link.user.username} har ingen e-mailadresse. Tilføj den under Brugere › Konti.",
            )
        elif sent.status == "failed":
            messages.error(request, f"Mailen blev ikke sendt: {sent.detail}")
        else:
            messages.success(request, f"Linket er sendt til {sent.to}.")
    elif action == "revoke":
        link.revoked = True
        link.password = ""
        link.save(update_fields=["revoked", "password"])
        messages.success(request, _("The link no longer works."))
    else:
        silo_onboarding.extend(link)
        messages.success(
            request,
            _("The link for %(user)s works for 7 more days.")
            % {"user": link.silo_username},
        )


def _take_snapshot(request):
    """Read one user's Silo layout and display settings, to design a preset."""
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "")
    if not (username and password):
        link = SiloOnboarding.objects.filter(
            id=request.POST.get("onboarding_id"),
        ).first()
        if link is None or not link.password or not link.is_active:
            messages.error(request, _("Pick a link that still shows its password."))
            return
        username = link.silo_username
        password = import_helpers.decrypt(link.password)
    try:
        with silo_onboard.SiloSession(username, password) as session:
            data = silo_onboard.snapshot(session)
    except silo_onboard.SiloLoginError as error:
        messages.error(request, str(error))
        return
    cache.set(SNAPSHOT_KEY, {"user": username, **data}, SNAPSHOT_SECONDS)
    messages.success(
        request, _("Read the Silo setup of %(user)s.") % {"user": username}
    )


def _last_watched(user_ids):
    """Return each user's latest watched movie or episode time."""
    latest = {}
    movies = (
        Movie.objects.filter(user_id__in=user_ids, end_date__isnull=False)
        .values("user_id")
        .annotate(last=Max("end_date"))
    )
    episodes = (
        Episode.objects.filter(
            related_season__user_id__in=user_ids,
            end_date__isnull=False,
        )
        .values("related_season__user_id")
        .annotate(last=Max("end_date"))
    )
    for row in movies:
        latest[row["user_id"]] = row["last"]
    for row in episodes:
        user_id = row["related_season__user_id"]
        if user_id not in latest or row["last"] > latest[user_id]:
            latest[user_id] = row["last"]
    return latest


def _link(request, onboarding):
    return request.build_absolute_uri(
        reverse("silo_welcome", args=[onboarding.token]),
    )


def cached_groups(*, fresh=False):
    """The Silo access groups for the new-user form, or ([], error)."""
    if SiloManagerLogin.current() is None:
        return [], ""
    groups = None if fresh else cache.get(GROUPS_KEY)
    if groups is not None:
        return groups, ""
    try:
        with silo_org.OrgSession() as org:
            groups = [
                {
                    "id": g["id"],
                    "name": g.get("name", ""),
                    "is_default": g.get("is_default"),
                }
                for g in org.groups()
                if not silo_org.is_personal(g)
            ]
    except silo_org.OrgError as error:
        return [], str(error)
    cache.set(GROUPS_KEY, groups, GROUPS_SECONDS)
    return groups, ""


def _new_result(request, result):
    """A create_users result in the shape the result box shows."""
    shown = {
        "username": result.get("username") or result["email"],
        "email": result["email"],
    }
    if result.get("error"):
        return {**shown, "error": result["error"]}
    url = _link(request, result["onboarding"])
    return {
        **shown,
        "password": result["password"],
        "url": url,
        "message": silo_onboarding.share_message(result["onboarding"], url),
        "notes": result["notes"],
        "onboarding": result["onboarding"],
    }


SERVER_READS = {"sessions": "Hvem ser hvad lige nu", "history": "Afspilningshistorik"}


REALTIME_PROBE_KEY = "silo-realtime-probe"


def _realtime_probe(request):
    """Test realtime tickets with the admin's own Silo login; keep the result."""
    from integrations import silo_realtime_probe
    from users import silo_onboarding

    stored = silo_onboarding.stored_password(request.user)
    if stored is None:
        messages.error(request, "Der er ikke gemt et Silo-login for din konto.")
        return
    password, username = stored
    try:
        rows = silo_realtime_probe.run(username, password)
    except Exception as error:  # noqa: BLE001 - shown to the admin
        messages.error(request, f"Testen fejlede: {error}")
        return
    cache.set(
        REALTIME_PROBE_KEY,
        {"rows": rows, "username": username, "at": timezone.now()},
        7 * 24 * 60 * 60,
    )
    messages.success(request, "Testen er kørt; alle testnøgler er slettet igen.")


def _server_check(request):
    """Try Silo's server-wide reads now and say which ones work."""
    if SiloManagerLogin.current() is None:
        messages.error(request, "Gem et Silo-administratorlogin først.")
        return
    report = silo_server.check()
    for name, label in SERVER_READS.items():
        outcome = report.get(name)
        if outcome == "ok":
            messages.success(request, f"{label}: virker. Bruges for alle brugere.")
        else:
            messages.warning(
                request,
                f"{label}: Silo tillod det ikke ({outcome}). "
                "SiloTrack bruger hver brugers egen nøgle i stedet.",
            )


def _manager_action(request, action):
    """Save, test or remove the Silo manager login."""
    login = SiloManagerLogin.current()
    if action == "manager_remove":
        SiloManagerLogin.objects.all().delete()
        cache.delete(GROUPS_KEY)
        silo_server.forget()
        messages.success(request, "Silo-administratorlogin er fjernet.")
        return
    if action == "manager_test":
        if login is None:
            messages.error(request, "Der er ikke gemt noget login.")
            return
        candidate = login
    else:
        username = request.POST.get("manager_username", "").strip()
        password = request.POST.get("manager_password", "")
        if not username or not password:
            messages.error(request, "Skriv både brugernavn og adgangskode.")
            return
        candidate = SiloManagerLogin(
            username=username,
            password=import_helpers.encrypt(password),
        )
    try:
        with silo_org.OrgSession(candidate) as org:
            org.connect()
            silo_org.forget_cache()
            group_count = len(org.groups())
            library_count = len(org.libraries())
    except silo_org.OrgError as error:
        messages.error(request, f"Login virker ikke: {error}")
        return
    if action == "manager_save":
        SiloManagerLogin.objects.exclude(pk=candidate.pk).delete()
        candidate.saved_by = request.user
        candidate.last_ok_at = timezone.now()
        candidate.last_error = ""
        candidate.save()
        cache.delete(GROUPS_KEY)
        silo_server.forget()
    messages.success(
        request,
        f"Login virker: {candidate.organization_name or 'organisationen'} har "
        f"{group_count} grupper og {library_count} aktive biblioteker.",
    )
