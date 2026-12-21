"""Take Silo's duplicate library page rows off the saved preset.

"Nyeste film", "HDR", "Klar til binge", "Trender i verden denne uge" ...
showed the same titles as other rows, or titles few would pick; SiloTrack's
taste-ranked rows took their place (silo_preset.RETIRED_LIBRARY_ROWS).
"""

from django.db import migrations


def drop_rows(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.drop_retired_rows(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0088_preset_no_silo_new_releases")]
    operations = [migrations.RunPython(drop_rows, migrations.RunPython.noop)]
