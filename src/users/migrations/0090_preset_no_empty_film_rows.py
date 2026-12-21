"""Take the film page rows that held no films off the saved preset.

"Danske klassikere", "Nordic noir" and "Familiefilmaften" found no films
on this server (silo_preset.RETIRED_MOVIE_ROWS); "Nordic noir" stays on the
start screen and the series page.
"""

from django.db import migrations


def drop_rows(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.drop_retired_rows(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0089_preset_fewer_silo_library_rows")]
    operations = [migrations.RunPython(drop_rows, migrations.RunPython.noop)]
