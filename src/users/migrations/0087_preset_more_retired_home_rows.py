"""Take the second round of retired rows off the saved Silo start screen preset.

Silo's own "Anbefalet til dig", "Dagens bedste match til dig", "Because you
watched", "Sæsonens udvalg", "Trender i hele verden" and "Populært på
Hyggeren denne måned": Hyggeren's own rows do the same (silo_preset).
"""

from django.db import migrations


def drop_rows(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.drop_retired_rows(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0086_danish_titles_again")]
    operations = [migrations.RunPython(drop_rows, migrations.RunPython.noop)]
