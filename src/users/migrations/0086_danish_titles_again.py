"""Ask TMDB again for the Danish texts of Danish titles.

Danish films and series got no Danish title: their Danish translation on TMDB
has none (it is the original title), and only the translation was read. The
fill-in now takes the original title; titles in Danish or made in Denmark are
asked again by the hourly catalog run, which picks up where it was after a
restart.
"""

from django.db import migrations


def again(apps, schema_editor):  # noqa: ARG001
    SiloTitle = apps.get_model("users", "SiloTitle")
    ids = [
        cid
        for cid, language, countries in SiloTitle.objects.values_list("content_id", "original_language", "countries")
        if language == "da" or "DK" in (countries or [])
    ]
    for start in range(0, len(ids), 500):
        SiloTitle.objects.filter(content_id__in=ids[start : start + 500]).update(translated_at=None)


class Migration(migrations.Migration):
    dependencies = [("users", "0085_preset_retired_home_rows")]

    operations = [migrations.RunPython(again, migrations.RunPython.noop)]
