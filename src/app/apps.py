from django.apps import AppConfig


class AppConfig(AppConfig):
    """Default app config."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "app"

    def ready(self):
        """Import signals when the app is ready."""
        import app.signals  # noqa: F401, PLC0415
        import app.upcoming  # noqa: F401, PLC0415  (clears Home's cached calendar)
        from app import admin_tidy, stats_cache  # noqa: PLC0415

        stats_cache.connect()

        admin_tidy.tidy()
