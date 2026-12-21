"""Ask TMDB again about titles whose lookup failed but were marked done."""

from django.db import migrations


def retry(apps, schema_editor):
    SiloTitle = apps.get_model("users", "SiloTitle")
    SiloTitle.objects.filter(enriched_at__isnull=False, image="", vote_count=0, popularity=0).update(
        enriched_at=None,
    )


class Migration(migrations.Migration):
    dependencies = [("users", "0080_silo_collection_stats")]

    operations = [migrations.RunPython(retry, migrations.RunPython.noop)]
