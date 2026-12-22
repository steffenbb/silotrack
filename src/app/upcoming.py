"""Home's "Kommende afsnit": the next episodes of series the user follows."""

from datetime import timedelta

from django.core.cache import cache
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext, pgettext, pgettext_lazy

from app.models import TV, Anime, MediaTypes, Season
from events.models import Event

DAYS_AHEAD = 21
SHOWN = 12
WEEKDAYS = [
    pgettext_lazy("weekday", "mandag"),
    pgettext_lazy("weekday", "tirsdag"),
    pgettext_lazy("weekday", "onsdag"),
    pgettext_lazy("weekday", "torsdag"),
    pgettext_lazy("weekday", "fredag"),
    pgettext_lazy("weekday", "lørdag"),
    pgettext_lazy("weekday", "søndag"),
]
MONTHS = [
    pgettext_lazy("month", "jan"),
    pgettext_lazy("month", "feb"),
    pgettext_lazy("month", "mar"),
    pgettext_lazy("month", "apr"),
    pgettext_lazy("month", "maj"),
    pgettext_lazy("month", "jun"),
    pgettext_lazy("month", "jul"),
    pgettext_lazy("month", "aug"),
    pgettext_lazy("month", "sep"),
    pgettext_lazy("month", "okt"),
    pgettext_lazy("month", "nov"),
    pgettext_lazy("month", "dec"),
]


def day_label(when):
    """'I dag', 'I morgen', 'Fredag' (this week) or '12. dec'."""
    local = timezone.localtime(when).date()
    today = timezone.localdate()
    days = (local - today).days
    if days <= 0:
        return gettext("I dag")
    if days == 1:
        return gettext("I morgen")
    if days < 7:
        return str(WEEKDAYS[local.weekday()]).capitalize()
    return pgettext("day and month", "%(day)s. %(month)s") % {
        "day": local.day,
        "month": MONTHS[local.month - 1],
    }


# Reading the calendar took seconds; the cards are kept this long, and thrown
# away as soon as the user changes what they follow
CACHE_SECONDS = 30 * 60


def _cache_key(user_id):
    return f"home-upcoming-{user_id}"


@receiver([post_save, post_delete], sender=TV)
@receiver([post_save, post_delete], sender=Season)
@receiver([post_save, post_delete], sender=Anime)
def _followed_changed(sender, instance, **kwargs):  # noqa: ARG001
    cache.delete(_cache_key(instance.user_id))


def upcoming(user):
    """Up to SHOWN episodes airing soon, one card per series and day (cached)."""
    key = _cache_key(user.id)
    cards = cache.get(key)
    if cards is None:
        cards = _upcoming(user)
        cache.set(key, cards, CACHE_SECONDS)
    # "I dag", "I morgen" follow the clock, not the cache
    for card in cards:
        card["day"] = day_label(card["when"])
    return cards


def _upcoming(user):
    """Up to SHOWN episodes airing soon, one card per series and day."""
    today = timezone.localdate()
    events = Event.objects.get_user_events(
        user, today, today + timedelta(days=DAYS_AHEAD)
    )
    cards = []
    seen = {}
    for event in events:
        item = event.item
        if item.media_type not in (MediaTypes.SEASON.value, MediaTypes.ANIME.value):
            continue
        if not event.datetime or event.datetime < timezone.now() - timedelta(hours=12):
            continue
        key = (item.media_id, timezone.localtime(event.datetime).date())
        if key in seen:
            seen[key]["more"] += 1
            continue
        kind = (
            MediaTypes.TV.value
            if item.media_type == MediaTypes.SEASON.value
            else item.media_type
        )
        card = {
            "title": item.title,
            "image": item.image,
            "season": item.season_number,
            "episode": event.content_number,
            "when": event.datetime,
            "day": day_label(event.datetime),
            "url": reverse(
                "media_details",
                args=[item.source, kind, item.media_id, slugify(item.title) or "-"],
            ),
            "more": 0,
        }
        seen[key] = card
        cards.append(card)
        if len(cards) >= SHOWN:
            break
    return cards
