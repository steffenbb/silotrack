import logging

import apprise
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_celery_beat.models import PeriodicTask

from app.models import Item, MediaTypes
from app.providers import tmdb
from integrations import silo, silo_sync
from integrations import tasks as integration_tasks
from integrations.imports import helpers as import_helpers
from users.forms import (
    NotificationSettingsForm,
    PasswordChangeForm,
    UserUpdateForm,
    validate_apprise_url,
)
from users.models import (
    WATCH_PROVIDER_REGION_UNSET,
    DateFormatChoices,
    QuickWatchDateChoices,
    TimeFormatChoices,
    WeekStartDayChoices,
)

logger = logging.getLogger(__name__)


@require_http_methods(["GET", "POST"])
def account(request):
    """Update the user's account and import/export data."""
    user_form = UserUpdateForm(instance=request.user)
    password_form = PasswordChangeForm(user=request.user)

    if request.method == "POST":
        # Handle username update
        if "username" in request.POST:
            user_form = UserUpdateForm(request.POST, instance=request.user)

            if user_form.is_valid():
                user_form.save()
                messages.success(request, _("Your profile has been updated!"))
                logger.info(
                    "Successful profile change for user: %s",
                    request.user.username,
                )
                return redirect("account")
            logger.warning(
                "Failed profile change for user: %s - %s",
                request.user.username,
                list(user_form.errors.keys()),
            )

        # Handle password update
        elif any(
            key in request.POST
            for key in ["old_password", "new_password1", "new_password2"]
        ):
            password_form = PasswordChangeForm(user=request.user, data=request.POST)

            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(
                    request,
                    user,
                )
                messages.success(request, _("Your password has been updated!"))
                logger.info(
                    "Successful password change for user: %s",
                    request.user.username,
                )
                return redirect("account")
            logger.warning(
                "Failed password change for user: %s - %s",
                request.user.username,
                list(password_form.errors.keys()),
            )

    context = {
        "user_form": user_form,
        "password_form": password_form,
    }

    return render(request, "users/account.html", context)


@require_http_methods(["GET", "POST"])
def notifications(request):
    """Render the notifications settings page."""
    if request.method == "POST":
        form = NotificationSettingsForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, _("Notification settings updated successfully!"))
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, f"{error}")

        return redirect("notifications")

    form = NotificationSettingsForm(instance=request.user)

    return render(
        request,
        "users/notifications.html",
        {
            "form": form,
        },
    )


@require_GET
def search_items(request):
    """Search for items to exclude from notifications."""
    query = request.GET.get("q", "").strip()

    if not query or len(query) <= 1:
        return render(
            request,
            "users/components/search_results.html",
        )

    # Search for items that match the query
    items = (
        Item.objects.filter(
            Q(title__icontains=query),
        )
        .exclude(
            id__in=request.user.notification_excluded_items.values_list(
                "id",
                flat=True,
            ),
        )
        .distinct()[:10]
    )

    return render(
        request,
        "users/components/search_results.html",
        {"items": items, "query": query},
    )


@require_POST
def exclude_item(request):
    """Exclude an item from notifications."""
    item_id = request.POST["item_id"]
    item = get_object_or_404(Item, id=item_id)
    request.user.notification_excluded_items.add(item)

    # Return the updated excluded items list
    excluded_items = request.user.notification_excluded_items.all()

    return render(
        request,
        "users/components/excluded_items.html",
        {"excluded_items": excluded_items},
    )


@require_POST
def include_item(request):
    """Remove an item from the exclusion list."""
    item_id = request.POST["item_id"]
    item = get_object_or_404(Item, id=item_id)
    request.user.notification_excluded_items.remove(item)

    # Return the updated excluded items list
    excluded_items = request.user.notification_excluded_items.all()

    return render(
        request,
        "users/components/excluded_items.html",
        {"excluded_items": excluded_items},
    )


@require_POST
def test_notification(request):
    """Send a test notification to the user."""
    try:
        # Create Apprise instance
        apobj = apprise.Apprise()

        # Add all notification URLs
        notification_urls = [
            url.strip()
            for url in request.user.notification_urls.splitlines()
            if url.strip()
        ]
        if not notification_urls:
            messages.error(request, _("No notification URLs configured."))
            return redirect("notifications")

        for url in notification_urls:
            validate_apprise_url(url)
            apobj.add(url)

        # Send test notification
        result = apobj.notify(
            title=_("YamTrack Test Notification"),
            body=_(
                "This is a test notification from YamTrack. "
                "If you're seeing this, your notifications are working correctly!"
            ),
        )

        if result:
            messages.success(request, _("Test notification sent successfully!"))
        else:
            messages.error(request, _("Failed to send test notification."))
    except ValidationError as error:
        messages.error(request, error.messages[0])
    except Exception:
        logger.exception("Error sending notification")

    return redirect("notifications")


@require_http_methods(["GET", "POST"])
def preferences(request):
    """Render the preferences settings page."""
    media_types = [
        media_type
        for media_type in MediaTypes.values
        if media_type != MediaTypes.EPISODE.value
        and media_type not in settings.HIDDEN_MEDIA_TYPES
    ]
    watch_provider_regions = tmdb.watch_provider_regions()

    if request.method == "GET":
        return render(
            request,
            "users/preferences.html",
            {
                "media_types": media_types,
                "quick_watch_date_choices": QuickWatchDateChoices.choices,
                "date_format_choices": DateFormatChoices.choices,
                "time_format_choices": TimeFormatChoices.choices,
                "week_start_day_choices": WeekStartDayChoices.choices,
                "watch_provider_choices": watch_provider_regions,
                "silo_rows_offer": request.session.get(SILO_ROWS_OFFER_KEY),
            },
        )

    # Prevent demo users from updating preferences
    if request.user.is_demo:
        messages.error(request, _("This section is view-only for demo accounts."))
        return redirect("preferences")

    # Process form submission
    language_before = request.user.ui_language
    request.user.clickable_media_cards = "clickable_media_cards" in request.POST
    request.user.obfuscate_unseen_episodes = "obfuscate_unseen_episodes" in request.POST
    request.user.quick_watch_date = request.POST.get(
        "quick_watch_date",
        QuickWatchDateChoices.CURRENT_DATE,
    )
    request.user.progress_bar = "progress_bar" in request.POST
    request.user.hide_completed_recommendations = (
        "hide_completed_recommendations" in request.POST
    )
    request.user.hide_zero_rating = "hide_zero_rating" in request.POST
    request.user.date_format = request.POST.get(
        "date_format",
        DateFormatChoices.ISO,
    )
    request.user.time_format = request.POST.get(
        "time_format",
        TimeFormatChoices.HOUR_24,
    )
    week_start_day = request.POST.get("week_start_day")
    if week_start_day in WeekStartDayChoices.values:
        request.user.week_start_day = week_start_day
    language = request.POST.get("language")
    if language == "auto" or language in dict(settings.LANGUAGES):
        request.user.language = language

    request.user.show_adult_titles = "show_adult_titles" in request.POST

    media_types_checked = request.POST.getlist("media_types_checkboxes")

    provider_region = request.POST.get("watch_provider_region", "")
    if provider_region in [region[0] for region in watch_provider_regions]:
        request.user.watch_provider_region = provider_region
    else:
        request.user.watch_provider_region = WATCH_PROVIDER_REGION_UNSET

    # Update user preferences for each media type
    for media_type in media_types:
        setattr(
            request.user,
            f"{media_type}_enabled",
            media_type in media_types_checked,
        )

    # Save changes and redirect
    request.user.save()
    if request.user.language != "auto":
        translation.activate(request.user.language)
    if request.user.silo_profile_id and request.user.ui_language != language_before:
        # The Silo rows keep their old names until the start screen is applied
        request.session[SILO_ROWS_OFFER_KEY] = request.user.ui_language
        if request.user.silo_rows:
            # SiloTrack's own rows in Silo get their new names right away
            from integrations import tasks as integration_tasks  # noqa: PLC0415

            integration_tasks.silo_collections_all_one.apply_async((request.user.id,), countdown=5)
    messages.success(request, _("Settings updated."))

    return redirect("preferences")


SILO_ROWS_OFFER_KEY = "silo_rows_language_offer"


@require_POST
def silo_rows_language(request):
    """Rename the user's Silo rows into their language: apply the start screen again."""
    from users import silo_onboarding  # noqa: PLC0415

    request.session.pop(SILO_ROWS_OFFER_KEY, None)
    user = request.user
    login = silo_onboarding.stored_password(user) if user.silo_profile_id else None
    if login is None:
        messages.info(
            request,
            _(
                "Skriv din Silo-adgangskode herunder for at nulstille din "
                "Silo-startskærm med rækker på dit sprog.",
            ),
        )
        return redirect(reverse("getting_started") + "#silo-reset")
    password, silo_username = login
    silo_onboarding.queue_preset(silo_username, password, [user.silo_profile_id])
    messages.success(
        request,
        _(
            "Din Silo-startskærm bliver sat op igen med rækker på dit sprog. "
            "Det tager et minut eller to.",
        ),
    )
    return redirect("preferences")


SILO_PENDING_SESSION_KEY = "silo_pending_connection"


@require_GET
def integrations(request):
    """Render the integrations settings page."""
    pending = request.session.get(SILO_PENDING_SESSION_KEY)
    unmatched = request.user.silo_unmatched.all()
    return render(
        request,
        "users/integrations.html",
        {
            "silo_pending_profiles": pending["profiles"] if pending else None,
            "silo_unmatched": unmatched[:200],
            "silo_unmatched_count": unmatched.count(),
        },
    )


def save_silo_connection(request, api_key, profile):
    """Check the key's scopes for the profile and store the connection."""
    try:
        missing = silo.missing_scopes(api_key, profile["id"])
    except silo.SiloError as error:
        messages.error(request, str(error))
        return False
    if missing:
        messages.error(
            request,
            _(
                "This API key is missing the %(scopes)s scope(s). Create a key "
                "in Silo with catalog:read, watch:read and watch:write.",
            )
            % {"scopes": ", ".join(missing)},
        )
        return False

    taken = (
        get_user_model()
        .objects.filter(silo_profile_id=profile["id"])
        .exclude(id=request.user.id)
        .exists()
    )
    if taken:
        messages.error(
            request,
            _(
                "This Silo profile is already connected to another account here. "
                "Log in to that account instead.",
            ),
        )
        return False

    user = request.user
    user.silo_api_key = import_helpers.encrypt(api_key)
    user.silo_profile_id = profile["id"]
    user.silo_profile_name = profile["name"]
    user.silo_connected_at = timezone.now()
    user.silo_last_sync_at = None
    user.silo_last_error = ""
    # The periodic sync picks up from here; the import below copies the rest.
    user.silo_synced_until = user.silo_connected_at
    user.save(
        update_fields=[
            "silo_api_key",
            "silo_profile_id",
            "silo_profile_name",
            "silo_connected_at",
            "silo_last_sync_at",
            "silo_last_error",
            "silo_synced_until",
        ],
    )
    request.session.pop(SILO_PENDING_SESSION_KEY, None)
    integration_tasks.silo_import_history.delay(user.id)
    messages.success(
        request,
        _(
            "Connected to Silo as %(profile)s. Your Silo history is being copied "
            "here now; you will get a message when it is done.",
        )
        % {"profile": profile["name"]},
    )
    return True


@require_POST
def connect_silo(request):
    """Validate a Silo API key and connect it, asking for a profile if needed."""
    api_key = request.POST.get("silo_api_key", "").strip()
    if not api_key:
        messages.error(request, _("Paste your Silo API key first."))
        return redirect("integrations")

    try:
        profiles = silo.list_profiles(api_key)
    except silo.SiloError as error:
        messages.error(request, str(error))
        return redirect("integrations")

    if not profiles:
        messages.error(request, _("This API key cannot act as any Silo profile."))
        return redirect("integrations")

    choices = [{"id": p.id, "name": p.name} for p in profiles]
    if len(choices) == 1:
        save_silo_connection(request, api_key, choices[0])
        return redirect("integrations")

    # An account key can act as every profile; let the user pick theirs.
    request.session[SILO_PENDING_SESSION_KEY] = {
        "api_key": import_helpers.encrypt(api_key),
        "profiles": choices,
    }
    messages.info(request, _("Choose which Silo profile to sync."))
    return redirect("integrations")


@require_POST
def choose_silo_profile(request):
    """Finish connecting an account key by choosing its profile."""
    pending = request.session.get(SILO_PENDING_SESSION_KEY)
    if not pending:
        messages.error(request, _("Paste your Silo API key again."))
        return redirect("integrations")

    if "cancel" in request.POST:
        request.session.pop(SILO_PENDING_SESSION_KEY, None)
        return redirect("integrations")

    profile_id = request.POST.get("silo_profile_id", "")
    profile = next((p for p in pending["profiles"] if p["id"] == profile_id), None)
    if profile is None:
        messages.error(request, _("Choose one of the listed profiles."))
        return redirect("integrations")

    save_silo_connection(
        request,
        import_helpers.decrypt(pending["api_key"]),
        profile,
    )
    return redirect("integrations")


def _require_silo(request):
    if request.user.silo_api_key and request.user.silo_profile_id:
        return True
    messages.error(request, _("Connect Silo first."))
    return False


@require_POST
def start_silo_import(request):
    """Copy the user's Silo watch history into SiloTrack in the background."""
    if _require_silo(request):
        integration_tasks.silo_import_history.delay(request.user.id)
        messages.info(
            request,
            _(
                "Importing your history from Silo. You will get a message when "
                "it is done.",
            ),
        )
    return redirect("integrations")


@require_POST
def retry_silo_unmatched(request):
    """Try the titles that could not be matched again, in the background."""
    if _require_silo(request):
        integration_tasks.silo_retry_unmatched.delay(request.user.id)
        messages.info(
            request,
            _("Trying the unmatched titles again. You will get a message when done."),
        )
    return redirect("integrations")


@require_GET
def silo_progress(request):
    """Render the running import/export progress for the Integrations page."""
    runs = []
    for kind, label in (
        ("import", _("Import from Silo")),
        ("export", _("Import to Silo")),
    ):
        progress = silo_sync.current_progress(request.user, kind)
        if progress:
            total = progress.get("total")
            done = progress.get("done") or 0
            runs.append(
                {
                    "label": label,
                    "finished": progress.get("finished"),
                    "failed": progress.get("failed"),
                    "phase": progress.get("phase"),
                    "done": done,
                    "total": total,
                    "percent": round(100 * done / total) if total else 0,
                },
            )
    return render(request, "users/partials/silo_progress.html", {"runs": runs})


@require_POST
def start_silo_export(request):
    """Mark the user's SiloTrack history watched in Silo in the background."""
    if _require_silo(request):
        integration_tasks.silo_export_history.delay(request.user.id)
        messages.info(
            request,
            _(
                "Importing your history to Silo. You will get a message when it "
                "is done.",
            ),
        )
    return redirect("integrations")


@require_POST
def disconnect_silo(request):
    """Remove the stored Silo connection; syncing stops on the bridge's next poll."""
    user = request.user
    user.silo_api_key = ""
    user.silo_password = ""
    user.silo_profile_id = ""
    user.silo_profile_name = ""
    user.silo_connected_at = None
    user.silo_last_sync_at = None
    user.silo_last_error = ""
    user.silo_synced_until = None
    user.save(
        update_fields=[
            "silo_api_key",
            "silo_password",
            "silo_profile_id",
            "silo_profile_name",
            "silo_connected_at",
            "silo_last_sync_at",
            "silo_last_error",
            "silo_synced_until",
        ],
    )
    request.session.pop(SILO_PENDING_SESSION_KEY, None)
    messages.success(request, _("Disconnected from Silo."))
    return redirect("integrations")


@require_GET
def import_data(request):
    """Render the import data settings page."""
    import_tasks = request.user.get_import_tasks()
    return render(request, "users/import_data.html", {"import_tasks": import_tasks})


@require_GET
def export_data(request):
    """Render the export data settings page."""
    return render(request, "users/export_data.html")


@require_GET
def advanced(request):
    """Render the advanced settings page."""
    return render(request, "users/advanced.html")


@require_GET
def about(request):
    """Render the about page."""
    return render(request, "users/about.html", {"version": settings.VERSION})


@require_POST
def delete_import_schedule(request):
    """Delete an import schedule owned by the current user."""
    import json  # noqa: PLC0415

    task_name = request.POST.get("task_name")
    deleted = False
    if task_name:
        for task in PeriodicTask.objects.filter(name=task_name):
            try:
                parsed = json.loads(task.kwargs or "{}")
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("user_id") == request.user.id:
                task.delete()
                deleted = True
                break
    if deleted:
        messages.success(request, _("Import schedule deleted."))
    else:
        messages.error(request, _("Import schedule not found."))
    return redirect("import_data")


@require_POST
def regenerate_token(request):
    """Regenerate the token for the user."""
    while True:
        try:
            request.user.regenerate_token()
            messages.success(request, _("Token regenerated successfully."))
            break
        except IntegrityError:
            continue
    return redirect("integrations")


@require_POST
def update_plex_usernames(request):
    """Update the Plex usernames for the user."""
    usernames = request.POST.get("plex_usernames", "")

    username_list = [u.strip() for u in usernames.split(",") if u.strip()]

    seen = set()
    deduplicated_usernames = [
        u for u in username_list if not (u in seen or seen.add(u))
    ]

    # Reconstruct with comma-space separation
    cleaned_usernames = ", ".join(deduplicated_usernames)

    if cleaned_usernames != request.user.plex_usernames:
        request.user.plex_usernames = cleaned_usernames
        request.user.save(update_fields=["plex_usernames"])
        messages.success(request, _("Plex usernames updated successfully"))

    return redirect("integrations")


@require_POST
def update_jellyfin_webhook_events(request):
    """Update optional Jellyfin webhook event handling for the user."""
    request.user.jellyfin_mark_played_enabled = (
        "jellyfin_mark_played_enabled" in request.POST
    )
    request.user.jellyfin_mark_unplayed_enabled = (
        "jellyfin_mark_unplayed_enabled" in request.POST
    )
    request.user.silo_sync_ratings = "silo_sync_ratings" in request.POST
    request.user.silo_sync_watchlist = "silo_sync_watchlist" in request.POST
    request.user.save(
        update_fields=[
            "jellyfin_mark_played_enabled",
            "jellyfin_mark_unplayed_enabled",
            "silo_sync_ratings",
            "silo_sync_watchlist",
        ],
    )
    messages.success(request, _("Silo sync settings saved."))

    return redirect("integrations")


@require_POST
def clear_search_cache(request):
    """Clear all cached search entries (staff only)."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    deleted = cache.delete_pattern("search_*")

    messages.success(
        request,
        ngettext(
            "Successfully cleared %(count)d search entry",
            "Successfully cleared %(count)d search entries",
            deleted,
        )
        % {"count": deleted},
    )
    logger.info(
        "Successfully cleared %s search entries",
        deleted,
    )

    return redirect("advanced")
