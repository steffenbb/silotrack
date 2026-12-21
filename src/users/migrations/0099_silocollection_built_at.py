from django.db import migrations, models
from django.db.models import F


def from_synced(apps, schema_editor):
    """Rows made before: built when last filled, so they do not all expire at once."""
    SiloCollection = apps.get_model("users", "SiloCollection")
    SiloCollection.objects.filter(built_at__isnull=True).update(built_at=F("synced_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0098_books_prompt"),
    ]

    operations = [
        migrations.AddField(
            model_name="silocollection",
            name="built_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(from_synced, migrations.RunPython.noop),
    ]
