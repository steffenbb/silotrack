from django.apps import AppConfig


class FriendsConfig(AppConfig):
    """Friends on TrackHyggeren: requests, friend pages and recommendations."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "friends"
    verbose_name = "Venner"
