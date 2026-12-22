"""Home cards: milestones to celebrate, and series that have stalled."""

from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone, translation
from django.utils.translation import gettext, gettext_noop
from django.utils.translation import gettext_lazy as _

from app.models import TV, Episode, Movie, Status

# (kind, thresholds, text) - text gets the number
MILESTONES = [
    (
        "films",
        (10, 25, 50, 100, 250, 500, 1000),
        "🎬",
        gettext_noop("{n} film"),
        gettext_noop("Du har nu set {n} film. Godt gået!"),
    ),
    (
        "episodes",
        (100, 250, 500, 1000, 2500, 5000, 10000),
        "📺",
        gettext_noop("{n} afsnit"),
        gettext_noop("Du har set {n} afsnit i alt."),
    ),
    (
        "series",
        (5, 10, 25, 50, 100),
        "🏁",
        gettext_noop("{n} serier færdige"),
        gettext_noop("Du har set {n} serier helt til ende."),
    ),
    (
        "streak",
        (7, 14, 30, 60, 100),
        "🔥",
        gettext_noop("{n} dage i træk"),
        gettext_noop("Du har set noget {n} dage i træk."),
    ),
]
STREAK_LOOKBACK_DAYS = 120
STALLED_AFTER = timedelta(days=90)
STALLED_SHOWN = 3
SNOOZE = timedelta(days=60)
STALLED_ACTIONS = [
    ("continue", _("Fortsæt")),
    ("pause", _("Sæt på pause")),
    ("drop", _("Drop")),
    ("later", _("Ikke nu")),
]


def _streak(user):
    """(days in a row with something watched, ending today or yesterday; first day)."""
    since = timezone.now() - timedelta(days=STREAK_LOOKBACK_DAYS)
    days = {
        timezone.localtime(when).date()
        for when in Movie.objects.filter(user=user, end_date__gte=since).values_list(
            "end_date", flat=True
        )
    }
    days |= {
        timezone.localtime(when).date()
        for when in Episode.objects.filter(
            related_season__user=user,
            end_date__gte=since,
        ).values_list("end_date", flat=True)
    }
    day = timezone.localdate()
    if day not in days:
        day -= timedelta(days=1)
    count = 0
    while day in days:
        count += 1
        day -= timedelta(days=1)
    return count, day + timedelta(days=1)


def _counts(user):
    return {
        "films": Movie.objects.filter(user=user, status=Status.COMPLETED.value).count(),
        "episodes": Episode.objects.filter(related_season__user=user).count(),
        "series": TV.objects.filter(user=user, status=Status.COMPLETED.value).count(),
    }


def reached(user, counts=None):
    """Every milestone the user has reached: [{key, icon, title, text, kind}].

    counts ({films, episodes, series}) can be passed when already known.
    """
    counts = dict(counts or _counts(user))
    streak, streak_start = _streak(user)
    counts["streak"] = streak
    found = []
    for kind, thresholds, icon, title, text in MILESTONES:
        for number in thresholds:
            if counts[kind] < number:
                break
            # A new streak can be celebrated again: its start date is in the key
            key = f"{kind}-{number}" + (
                f"-{streak_start.isoformat()}" if kind == "streak" else ""
            )
            found.append(
                {
                    "key": key,
                    "icon": icon,
                    "title": gettext(title).format(n=number),
                    "text": gettext(text).format(n=number),
                    "rank": thresholds.index(number),
                    "kind": kind,
                },
            )
    return found


def badges(user, counts=None):
    """The highest milestone of each kind: badges for a profile, biggest first."""
    best = {}
    for entry in reached(user, counts):
        best[entry["kind"]] = entry  # thresholds rise, so the last one wins
    return sorted(best.values(), key=lambda entry: entry["rank"], reverse=True)


MILESTONE_CACHE = 10 * 60


def _milestone_key(user, language=None):
    return f"home-milestone-{user.id}-{language or translation.get_language()}"


def milestone(user):
    """The milestone to celebrate on Home now, or None (worked out every 10 minutes)."""
    cached = cache.get(_milestone_key(user))
    if cached is not None:
        return cached or None
    seen = set(user.milestones_seen or [])
    new = [entry for entry in reached(user) if entry["key"] not in seen]
    if not new:
        cache.set(_milestone_key(user), {}, MILESTONE_CACHE)
        return None
    # The biggest step first; streaks win a tie, being the most recent
    new.sort(key=lambda entry: (entry["rank"], entry["key"].startswith("streak")))
    cache.set(_milestone_key(user), new[-1], MILESTONE_CACHE)
    return new[-1]


def dismiss_milestones(user):
    """Mark everything reached so far as celebrated."""
    keys = set(user.milestones_seen or []) | {entry["key"] for entry in reached(user)}
    user.milestones_seen = sorted(keys)
    user.save(update_fields=["milestones_seen"])
    cache.delete_many(
        [_milestone_key(user, code) for code, _name in settings.LANGUAGES]
    )


def stalled(user):
    """Series in progress with nothing watched for a long time, longest first."""
    now = timezone.now()
    snoozed = user.stalled_snoozed or {}
    series = list(
        TV.objects.filter(user=user, status=Status.IN_PROGRESS.value).select_related(
            "item"
        ),
    )
    if not series:
        return []
    last_watched = dict(
        Episode.objects.filter(related_season__related_tv__in=series)
        .values("related_season__related_tv")
        .annotate(last=Max("end_date"))
        .values_list("related_season__related_tv", "last"),
    )
    result = []
    for tv in series:
        until = snoozed.get(str(tv.id))
        if until and until > now.date().isoformat():
            continue
        last = last_watched.get(tv.id) or tv.created_at
        if now - last < STALLED_AFTER:
            continue
        result.append({"tv": tv, "last": last})
    result.sort(key=lambda entry: entry["last"])
    return result[:STALLED_SHOWN]


def snooze(user, tv_id):
    """Leave a series off the stalled card for a while."""
    snoozed = dict(user.stalled_snoozed or {})
    today = timezone.localdate()
    # Forget snoozes that have run out
    snoozed = {
        key: until for key, until in snoozed.items() if until > today.isoformat()
    }
    snoozed[str(tv_id)] = (today + SNOOZE).isoformat()
    user.stalled_snoozed = snoozed
    user.save(update_fields=["stalled_snoozed"])
