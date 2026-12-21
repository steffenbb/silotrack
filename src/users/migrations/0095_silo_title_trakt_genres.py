from django.db import migrations, models


def read_again(apps, schema_editor):
    """Titles read from Trakt before its genres were kept are read again soon."""
    apps.get_model("users", "SiloTitle").objects.filter(trakt_at__isnull=False).update(trakt_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0094_silo_title_trakt_lists"),
    ]

    operations = [
        migrations.AddField(
            model_name="silotitle",
            name="trakt_genres",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.RunPython(read_again, migrations.RunPython.noop),
    ]
