from django.conf import settings
from django.db import migrations


def use_server_language(apps, schema_editor):  # noqa: ARG001
    """Move users still on English to the server's default language.

    Only runs when LANGUAGE_CODE is something other than English, such as
    "da" on TrackHyggeren; elsewhere nothing changes.
    """
    if settings.LANGUAGE_CODE == "en":
        return
    user_model = apps.get_model("users", "User")
    user_model.objects.filter(language="en").update(language=settings.LANGUAGE_CODE)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0061_silo_synced_until"),
    ]

    operations = [
        migrations.RunPython(use_server_language, migrations.RunPython.noop),
    ]
