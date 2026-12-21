from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0096_silo_title_overview_ai"),
    ]

    operations = [
        migrations.AddField(
            model_name="silotitle",
            name="keywords_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
