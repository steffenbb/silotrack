"""Add "Populært på denne server" to the saved Silo start screen preset."""

from django.db import migrations


def add_row(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.add_popular_today(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0070_mail")]
    operations = [migrations.RunPython(add_row, migrations.RunPython.noop)]
