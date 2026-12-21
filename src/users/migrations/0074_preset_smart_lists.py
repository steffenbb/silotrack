"""Add the December 2026 smart lists to the saved Silo start screen preset.

Three rows on the start screen, the rest on the film and series library
pages; the second 24-hour "popular" row becomes a 30-day one.
"""

from django.db import migrations


def add_rows(apps, schema_editor):  # noqa: ARG001
    from integrations import silo_preset  # noqa: PLC0415

    for preset in apps.get_model("users", "SiloPreset").objects.all():
        if silo_preset.add_smart_lists(preset.data):
            preset.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("users", "0073_email_prompt_dismissed")]
    operations = [migrations.RunPython(add_rows, migrations.RunPython.noop)]
