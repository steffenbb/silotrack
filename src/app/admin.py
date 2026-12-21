import contextlib

from django.apps import apps
from django.contrib import admin
from django.contrib.admin.sites import AlreadyRegistered
from django.shortcuts import redirect
from django.urls import path

from app import (
    admin_accounts,
    admin_onboarding,
    admin_silo_groups,
    admin_silo_preset,
    admin_silo_rows,
    admin_stats,
)
from app.models import (
    Episode,
    Item,
    UserMessage,
)


# Custom ModelAdmin classes with search functionality
@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    """Custom admin for Item model with search and filter options."""

    search_fields = ["title", "media_id", "source"]
    list_display = [
        "title",
        "media_id",
        "season_number",
        "episode_number",
        "media_type",
        "source",
    ]
    list_filter = ["media_type", "source"]


@admin.register(Episode)
class EpisodeAdmin(admin.ModelAdmin):
    """Custom admin for Episode model with search and filter options."""

    search_fields = ["item__title", "related_season__item__title"]
    list_display = ["__str__", "end_date"]


@admin.register(UserMessage)
class UserMessageAdmin(admin.ModelAdmin):
    """Custom admin for persistent user messages."""

    search_fields = ["user__username", "message"]
    list_display = ["message", "level", "user", "created_at", "shown_at"]
    list_filter = ["level", "shown_at"]


class MediaAdmin(admin.ModelAdmin):
    """Custom admin for regular media model with search and filter options."""

    search_fields = ["item__title", "user__username", "notes"]
    list_display = ["__str__", "status", "score", "user"]
    list_filter = ["status"]


# Register models with custom admin classes


class UserTitleAdmin(admin.ModelAdmin):
    """The discovery models: a user and a title or person."""

    list_display = ["__str__", "user", "created_at"]
    search_fields = ["user__username"]
    raw_id_fields = ["user"]


for _model_name in (
    "NotInterested",
    "FollowedPerson",
    "PersonTitleAlert",
    "TastePick",
    "TasteTag",
    "HomeDismissal",
):
    admin.site.register(apps.get_model("app", _model_name), UserTitleAdmin)


# Auto-register remaining models
app_models = apps.get_app_config("app").get_models()
SpecialModels = [
    "Item",
    "Episode",
    "BasicMedia",
    "UserMessage",
    "NotInterested",
    "FollowedPerson",
    "PersonTitleAlert",
    "TastePick",
    "TasteTag",
    "HomeDismissal",
    "BookLink",
    "BookReader",
    "Adaptation",
    "BookAuthor",
]
for _model_name in ("BookLink", "BookReader", "Adaptation", "BookAuthor"):
    admin.site.register(apps.get_model("app", _model_name))
for model in app_models:
    if (
        not model.__name__.startswith("Historical")
        and model.__name__ not in SpecialModels
    ):
        with contextlib.suppress(AlreadyRegistered):
            admin.site.register(model, MediaAdmin)


# TrackHyggeren: name the admin and add the read-only statistics page
admin.site.site_header = "TrackHyggeren"
admin.site.site_title = "TrackHyggeren admin"
admin.site.index_template = "admin/trackhyggeren_index.html"
# The tabs replace Django's side menu
admin.site.enable_nav_sidebar = False

_default_index = admin.site.index


def _index(request, extra_context=None):
    """The front page: numbers and what needs attention."""
    return _default_index(
        request,
        {**admin_stats.dashboard_context(request), **(extra_context or {})},
    )


admin.site.index = _index

_default_get_urls = admin.site.get_urls


def _page(route, view, name):
    return path(route, admin.site.admin_view(view), name=name)


def _moved(route, name):
    """An old admin address that now lives elsewhere."""
    return path(
        route,
        admin.site.admin_view(
            lambda request: redirect(f"admin:{name}"),
        ),
    )


def _get_urls():
    # Every page lives under its tab: Brugere, Silo, Drift, Mere
    return [
        # Brugere
        _page("brugere/opret/", admin_onboarding.onboarding_view, "trackhyggeren_onboarding"),
        _page("brugere/velkomstlinks/", admin_onboarding.links_view, "trackhyggeren_links"),
        _page("brugere/konti/", admin_stats.users_view, "trackhyggeren_users"),
        _page(
            "brugere/konti/<int:user_id>/",
            admin_accounts.account_view,
            "trackhyggeren_account",
        ),
        _page("brugere/mails/", admin_accounts.mails_view, "trackhyggeren_mails"),
        # Silo
        _page("silo/grupper/", admin_silo_groups.groups_view, "trackhyggeren_silo_groups"),
        _page(
            "silo/grupper/person/<str:account_id>/",
            admin_silo_groups.person_view,
            "trackhyggeren_silo_person",
        ),
        _page("silo/startskaerm/", admin_silo_preset.preset_view, "trackhyggeren_silo_preset"),
        _page("silo/raekker/<int:user_id>/", admin_silo_rows.rows_view, "trackhyggeren_silo_rows"),
        _page(
            "silo/forbindelse/",
            admin_onboarding.connection_view,
            "trackhyggeren_silo_connection",
        ),
        # Drift
        _page("drift/ser-nu/", admin_stats.now_watching_view, "trackhyggeren_now_watching"),
        _page("drift/statistik/", admin_stats.statistics_view, "trackhyggeren_statistics"),
        _page("drift/systemhelbred/", admin_stats.health_view, "trackhyggeren_health"),
        # Mere
        _page("database/", admin_stats.database_view, "trackhyggeren_database"),
        # Old addresses
        _moved("velkomst/", "trackhyggeren_onboarding"),
        _moved("brugere/", "trackhyggeren_users"),
        _moved("silo-grupper/", "trackhyggeren_silo_groups"),
        _moved("silo-opsaetning/", "trackhyggeren_silo_preset"),
        _moved("ser-nu/", "trackhyggeren_now_watching"),
        _moved("statistik/", "trackhyggeren_statistics"),
        _moved("helbred/", "trackhyggeren_health"),
        *_default_get_urls(),
    ]


admin.site.get_urls = _get_urls
