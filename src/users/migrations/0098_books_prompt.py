from django.db import migrations, models


def existing_users_get_the_card(apps, schema_editor):
    """Users from before BookHyggeren see the Home card once; new ones have it in their welcome mail."""
    apps.get_model("users", "User").objects.update(books_prompt_done=False)


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0097_silo_title_keywords_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="books_prompt_done",
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(existing_users_get_the_card, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="mailmessage",
            name="kind",
            field=models.CharField(
                choices=[
                    ("welcome", "Velkomst"),
                    ("password", "Ny adgangskode"),
                    ("permissions", "Manglende rettigheder"),
                    ("digest", "Ugens overblik"),
                    ("friend", "Venneanmodning"),
                    ("books", "Lydbøger og e-bøger"),
                    ("test", "Test"),
                ],
                max_length=20,
            ),
        ),
    ]
