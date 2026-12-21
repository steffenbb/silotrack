"""Remove planned seasons that only came from episodes with no known air date.

The calendar took episodes stamped 9999-12-31 (no air date) for upcoming ones
and reopened finished shows with old seasons planned ("The Bold and the
Beautiful S3, S23, S40"). Planned seasons with no watched episodes and no
episode airing within two years are taken out again, and a show whose
remaining seasons are all finished is finished again.
"""

from datetime import timedelta

from django.db import migrations
from django.utils import timezone

PLANNING = "Planning"
IN_PROGRESS = "In progress"
COMPLETED = "Completed"
UPCOMING = timedelta(days=730)


def drop(apps, schema_editor):  # noqa: ARG001
    Season = apps.get_model("app", "Season")
    Episode = apps.get_model("app", "Episode")
    Event = apps.get_model("events", "Event")
    TV = apps.get_model("app", "TV")
    now = timezone.now()
    upcoming = set(
        Event.objects.filter(datetime__gte=now, datetime__lt=now + UPCOMING).values_list("item_id", flat=True),
    )
    watched = set(Episode.objects.values_list("related_season_id", flat=True).distinct())
    gone, shows = [], set()
    for season in Season.objects.filter(status=PLANNING, related_tv__status=IN_PROGRESS).only(
        "id", "item_id", "related_tv_id",
    ):
        if season.id in watched or season.item_id in upcoming:
            continue
        gone.append(season.id)
        shows.add(season.related_tv_id)
    Season.objects.filter(id__in=gone).delete()
    for tv in TV.objects.filter(id__in=shows, status=IN_PROGRESS):
        statuses = set(Season.objects.filter(related_tv=tv).values_list("status", flat=True))
        if statuses == {COMPLETED}:
            tv.status = COMPLETED
            tv.save(update_fields=["status"])


class Migration(migrations.Migration):
    dependencies = [
        ("app", "0068_discovery"),
        ("events", "0016_fix_sentinel_datetimes"),
    ]

    operations = [migrations.RunPython(drop, migrations.RunPython.noop)]
