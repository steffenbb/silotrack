from django.apps import AppConfig


class IntegrationsConfig(AppConfig):
    """Integrations app config."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "integrations"

    def ready(self):
        """Connect the signals that send changes to Silo.

        silo_lists: scores and the watchlist; silo_collections: lists shown
        in Silo.
        """
        from integrations import silo_collections, silo_lists  # noqa: F401, PLC0415
