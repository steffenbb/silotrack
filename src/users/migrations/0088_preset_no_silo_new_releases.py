"""Take Silo's "Nye udgivelser" off the saved start screen preset.

SiloTrack's own "Senest udgivet" (films and series by release date) took its
place (silo_preset.RETIRED_HOME_ROWS).
"""

from django.db import migrations


def drop_rows(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.drop_retired_rows(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0087_preset_more_retired_home_rows")]
    operations = [migrations.RunPython(drop_rows, migrations.RunPython.noop)]
