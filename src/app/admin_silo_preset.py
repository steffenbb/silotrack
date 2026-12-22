"""Admin page: the SiloTrack start screen preset for Silo users."""

import json
from datetime import timedelta

from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.translation import gettext as _

from integrations import silo_onboard, silo_preset
from users import silo_onboarding
from users.models import SiloPreset


def preset_view(request):
    """Edit the preset, copy parts from a login, and apply it to users."""
    reports = []
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save":
            _save(request)
        elif action == "default":
            SiloPreset.save_current(silo_preset.DEFAULT_PRESET)
            messages.success(request, _("The built-in preset is back."))
        elif action == "copy":
            _copy_from_login(request)
        elif action == "apply":
            reports.append(_apply_one(request))
        elif action == "apply_all":
            _apply_all(request)
        if action in ("save", "default", "copy", "apply_all"):
            return redirect("admin:silotrack_silo_preset")

    users = [
        user
        for user in get_user_model()
        .objects.exclude(silo_profile_id="")
        .order_by(
            "username",
        )
        if silo_onboarding.stored_password(user)
    ]
    context = {
        **admin.site.each_context(request),
        "title": _("Silo start screen"),
        "preset_json": json.dumps(SiloPreset.current(), indent=2, ensure_ascii=False),
        "reports": [r for r in reports if r],
        **_runs(silo_onboarding.recent_reports()),
        "resettable_users": users,
    }
    return TemplateResponse(request, "admin/silotrack_silo_preset.html", context)


RUN_GAP = timedelta(minutes=10)


def _failed(report):
    summary = report.get("summary") or ""
    return bool(report.get("error")) or "Fejlede" in summary or "Failed" in summary


def _runs(reports):
    """The newest run (reports close together in time) as a summary, plus all."""
    for report in reports:
        report["failed"] = _failed(report)
    latest = []
    for report in reports:  # newest first
        if (
            latest
            and latest[-1]["when"]
            and report["when"]
            and latest[-1]["when"] - report["when"] > RUN_GAP
        ):
            break
        latest.append(report)
    return {
        "background_reports": reports,
        "latest_run": latest,
        "latest_failed": [r for r in latest if r["failed"]],
        "latest_ok": sum(1 for r in latest if not r["failed"]),
    }


def _save(request):
    try:
        data = json.loads(request.POST.get("preset", ""))
    except json.JSONDecodeError as error:
        messages.error(
            request, _("That is not valid JSON: %(error)s") % {"error": error}
        )
        return
    if not isinstance(data, dict) or "home" not in data:
        messages.error(request, _("The preset needs at least a 'home' page."))
        return
    SiloPreset.save_current(data)
    messages.success(request, _("Saved. New welcome links and resets use it now."))


def _copy_from_login(request):
    """Take the collection rows and poster badges from a Silo profile."""
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "")
    try:
        with silo_onboard.SiloSession(username, password) as session:
            collections = silo_preset.collection_templates(session)
            badges = silo_preset.card_overlays(session)
    except silo_onboard.SiloLoginError as error:
        messages.error(request, str(error))
        return
    data = SiloPreset.current()
    data = json.loads(json.dumps(data))  # A copy of the built-in one, if that
    data["collection_templates"] = collections
    copied = [_("%(count)s collection rows") % {"count": len(collections)}]
    values = (badges or {}).get("values") or (badges or {}).get("items") or {}
    if isinstance(values, list):
        values = {v.get("key"): v.get("value") for v in values if isinstance(v, dict)}
    for key in ("ui.card_overlays", "ui.card_overlays_enabled"):
        if values.get(key) is not None:
            data.setdefault("settings", {})[key] = values[key]
            copied.append(key)
    SiloPreset.save_current(data)
    messages.success(
        request,
        _("Copied from %(user)s: %(what)s.")
        % {"user": username, "what": ", ".join(copied)},
    )


def _apply_one(request):
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "")
    try:
        if username and password:
            report = silo_onboarding.reset_with_login(username, password)
            name = username
        else:
            user_id = request.POST.get("user_id", "")
            user = (
                get_user_model().objects.filter(id=user_id).first()
                if user_id.isdigit()
                else None
            )
            if user is None:
                return {"name": "", "error": _("Choose a user, or type a Silo login.")}
            report = silo_onboarding.reset_user(user)
            name = user.username
            if report is None:
                return {"name": name, "error": _("No stored password for this user.")}
    except silo_onboarding.SetupError as error:
        return {"name": username, "error": str(error)}
    return {"name": name, "steps": report}


def _apply_all(request):
    """Queue the preset for everyone whose Silo password SiloTrack keeps.

    It runs in the background: a profile takes a few seconds, and doing them
    all inside this request would hold up the web server.
    """
    queued = 0
    for user in (
        get_user_model().objects.filter(is_active=True).exclude(silo_profile_id="")
    ):
        login = silo_onboarding.stored_password(user)
        if login is None:
            continue
        password, silo_username = login
        silo_onboarding.queue_preset(
            silo_username,
            password,
            [user.silo_profile_id] if user.silo_profile_id else None,
        )
        queued += 1
    messages.success(
        request,
        _(
            "Started for %(count)s users. Their results show below in a minute "
            "or two; reload the page.",
        )
        % {"count": queued},
    )
