"""Extra statistics: when you watch, this month against last, finished series."""

from collections import Counter
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import pgettext_lazy

from app.models import TV, Episode, Movie, Status

EPISODE_MINUTES = 45
MOVIE_MINUTES = 110
DAY_PARTS = [
    (pgettext_lazy("you watch most at", "natten"), range(6)),
    (pgettext_lazy("you watch most at", "morgenen"), range(6, 12)),
    (pgettext_lazy("you watch most at", "eftermiddagen"), range(12, 18)),
    (pgettext_lazy("you watch most at", "aftenen"), range(18, 24)),
]


def _watch_times(user, start, end):
    movies = Movie.objects.filter(user=user, end_date__gte=start, end_date__lt=end)
    episodes = Episode.objects.filter(
        related_season__user=user,
        end_date__gte=start,
        end_date__lt=end,
    )
    return (
        [timezone.localtime(m) for m in movies.values_list("end_date", flat=True)],
        [timezone.localtime(e) for e in episodes.values_list("end_date", flat=True)],
    )


def build(user, start_date=None, end_date=None):
    """Return the extra statistics for the statistics page."""
    now = timezone.localtime()
    end = end_date or now
    start = start_date or (now - timedelta(days=365))
    movie_times, episode_times = _watch_times(user, start, end)
    times = movie_times + episode_times

    hours = Counter(t.hour for t in times)
    per_hour = [hours.get(h, 0) for h in range(24)]
    parts = [(label, sum(hours.get(h, 0) for h in hrs)) for label, hrs in DAY_PARTS]
    favourite_part = max(parts, key=lambda p: p[1])[0] if times else ""

    this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_start = (this_month_start - timedelta(days=1)).replace(day=1)
    this_movies, this_episodes = _watch_times(user, this_month_start, now)
    last_movies, last_episodes = _watch_times(user, last_month_start, this_month_start)

    def estimate(movies, episodes):
        return round(
            (len(movies) * MOVIE_MINUTES + len(episodes) * EPISODE_MINUTES) / 60
        )

    this_hours = estimate(this_movies, this_episodes)
    last_hours = estimate(last_movies, last_episodes)

    days = {t.date() for t in times}
    streak = 0
    day = now.date()
    if day not in days:
        day -= timedelta(days=1)  # Today is not over yet
    while day in days:
        streak += 1
        day -= timedelta(days=1)

    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    # Completed series whose last watched episode is from this year
    finished_series = (
        TV.objects.filter(
            user=user,
            status=Status.COMPLETED.value,
            seasons__episodes__end_date__gte=year_start,
        )
        .distinct()
        .count()
    )

    return {
        "per_hour": per_hour,
        "hour_max": max(per_hour) or 1,
        "favourite_part": favourite_part,
        "this_month": {
            "movies": len(this_movies),
            "episodes": len(this_episodes),
            "hours": this_hours,
        },
        "last_month": {
            "movies": len(last_movies),
            "episodes": len(last_episodes),
            "hours": last_hours,
        },
        "change": this_hours - last_hours,
        "current_streak": streak,
        "finished_series": finished_series,
        "year": now.year,
    }
