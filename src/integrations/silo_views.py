"""Pages and page parts that show the user's Silo data in TrackHyggeren."""

from django.contrib import messages
from django.core.cache import cache
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from app.models import MediaTypes
from integrations import silo_title

PANEL_TYPES = {
    MediaTypes.MOVIE.value,
    MediaTypes.TV.value,
    MediaTypes.SEASON.value,
}


def _panel_args(params):
    media_type = params.get("media_type", "")
    media_id = params.get("media_id", "")
    if media_type not in PANEL_TYPES or not media_id.isdigit():
        return None
    return media_type, media_id


@require_GET
def silo_title_panel(request):
    """The title page's Silo box: versions, progress, or a request button."""
    args = _panel_args(request.GET)
    if args is None:
        return HttpResponseBadRequest()
    media_type, media_id = args
    info = silo_title.title_info(request.user, media_type, media_id)
    return render(
        request,
        "app/components/silo_title_panel.html",
        {"info": info, "media_type": media_type, "media_id": media_id},
    )


@require_POST
def silo_request_title(request):
    """Request a title for the Silo library, then show the box again."""
    args = _panel_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    media_type, media_id = args
    ok, message = silo_title.make_request(request.user, media_type, media_id)
    (messages.success if ok else messages.error)(request, message)
    info = silo_title.title_info(request.user, media_type, media_id)
    return render(
        request,
        "app/components/silo_title_panel.html",
        {"info": info, "media_type": media_type, "media_id": media_id},
    )


@require_GET
def silo_my_requests(request):
    """The titles the user has requested in Silo, and how they are doing."""
    return render(
        request,
        "app/silo_requests.html",
        {"requests": silo_title.my_requests(request.user)},
    )


@require_GET
def home_new_episodes(request):
    """Home row: next episodes waiting in Silo for series the user follows."""
    from integrations import silo_home  # noqa: PLC0415

    return render(
        request,
        "app/components/home_new_episodes.html",
        {"cards": silo_home.new_episodes(request.user)},
    )


def home_new_seasons(request):
    """Home card: new seasons in Silo of finished series. POST closes one."""
    from integrations import silo_seasons  # noqa: PLC0415

    if request.method == "POST":
        alert_id = request.POST.get("id", "")
        if alert_id.isdigit():
            silo_seasons.dismiss(request.user, int(alert_id))
    return render(
        request,
        "app/components/home_new_seasons.html",
        {"cards": silo_seasons.alerts(request.user)},
    )


def home_rate(request):
    """Home row: rate what you finished lately. POST saves or skips one."""
    from integrations import silo_home  # noqa: PLC0415

    if request.method == "POST":
        media_type = request.POST.get("media_type")
        media_pk = request.POST.get("pk", "")
        if media_type in ("movie", "tv") and media_pk.isdigit():
            if request.POST.get("skip"):
                silo_home.skip_rating(request.user, media_type, int(media_pk))
            else:
                score = request.POST.get("score", "")
                if score.isdigit() and 1 <= int(score) <= 10:  # noqa: PLR2004
                    silo_home.rate(request.user, media_type, int(media_pk), int(score))
    return render(
        request,
        "app/components/home_rate.html",
        {"prompts": silo_home.rating_prompts(request.user), "scores": range(1, 11)},
    )


BECAUSE_TRIES = 8


@require_GET
def home_because(request):
    """Home row: "Fordi du så X", built in the background on first visit."""
    from integrations import silo_home, tasks  # noqa: PLC0415

    rows = silo_home.because_you_watched(request.user)
    tries = request.GET.get("try", "0")
    tries = int(tries) if tries.isdigit() else 0
    if rows is None:
        if cache.add(silo_home.because_building_key(request.user.id), "1", 10 * 60):
            tasks.silo_build_recommendations.delay(request.user.id)
    else:
        # Marked "Ikke interesseret" since the rows were built
        from app import not_interested  # noqa: PLC0415

        hidden = not_interested.keys(request.user)
        rows = [
            {**row, "cards": [c for c in row["cards"] if (c.title.media_type, c.title.tmdb_id) not in hidden]}
            for row in rows
        ]
    return render(
        request,
        "app/components/home_because.html",
        {
            "rows": rows or [],
            "waiting": rows is None and tries < BECAUSE_TRIES,
            "next_try": tries + 1,
        },
    )


@require_GET
def home_new_for_you(request):
    """Home row: titles Silo added lately that match the user's taste."""
    from integrations import silo_new_for_you  # noqa: PLC0415

    return render(
        request,
        "app/components/home_new_for_you.html",
        {"cards": silo_new_for_you.new_for_you(request.user)},
    )


@require_GET
def home_popular(request):
    """Home row: what Hyggeren watched this week (counts only)."""
    from integrations import silo_home  # noqa: PLC0415

    return render(
        request,
        "app/components/home_popular.html",
        {"rows": silo_home.popular()},
    )


def silo_notifications(request):
    """The user's Silo notifications; POST marks them all read."""
    from integrations import silo_notifications as notes  # noqa: PLC0415

    if request.method == "POST":
        notes.mark_all_read(request.user)
    return render(
        request,
        "app/silo_notifications.html",
        {"rows": notes.notifications(request.user)},
    )


@require_GET
def silo_unread_badge(request):
    """The unread count beside the sidebar's Beskeder link."""
    from django.http import HttpResponse  # noqa: PLC0415

    from integrations import silo_notifications as notes  # noqa: PLC0415

    return HttpResponse(notes.badge_html(notes.unread_count(request.user)))


def _has_silo_login(user):
    from users import silo_onboarding  # noqa: PLC0415

    return bool(user.silo_profile_id) and silo_onboarding.stored_password(user) is not None


@require_POST
def list_silo_toggle(request, list_id):
    """Show a TrackHyggeren list in Silo (both ways), or stop."""
    from integrations import silo_collections  # noqa: PLC0415
    from lists.models import CustomList  # noqa: PLC0415
    from users.models import SiloCollection  # noqa: PLC0415

    custom_list = CustomList.objects.filter(id=list_id, owner=request.user).first()
    if custom_list is None or not _has_silo_login(request.user):
        return HttpResponseBadRequest()
    link = SiloCollection.objects.filter(user=request.user, kind="list", key=str(list_id)).first()
    if link:
        if link.silo_id:
            from integrations import tasks  # noqa: PLC0415

            # Removing the collection in Silo needs the login: in the background
            link.key = f"gone-{link.id}"
            link.save(update_fields=["key"])
            tasks.silo_collections_lists.delay(request.user.id)
        else:
            link.delete()
        shown = False
    else:
        SiloCollection.objects.create(user=request.user, kind="list", key=str(list_id), name=custom_list.name)
        silo_collections.queue_lists(request.user.id)
        shown = True
    return render(
        request,
        "app/components/list_silo_button.html",
        {"custom_list": custom_list, "shown": shown, "can_show": True},
    )


@require_POST
def silo_rows_toggle(request):
    """Turn Hyggeren's rows on the Silo start screen on or off."""
    from integrations import tasks  # noqa: PLC0415

    user = request.user
    user.silo_rows = not user.silo_rows
    user.save(update_fields=["silo_rows"])
    if user.silo_rows:
        tasks.silo_collections_all_one.delay(user.id)
    else:
        tasks.silo_collections_remove.delay(user.id)
    return render(request, "app/components/silo_rows_toggle.html", {"rows_on": user.silo_rows, "can_show": True})
