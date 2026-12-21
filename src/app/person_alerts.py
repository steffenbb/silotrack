"""Alerts when Silo gets a title by someone the user follows.

Runs after the hourly catalog read: titles that were just filled in from
TMDB (so their directors and cast are known) and were added to Silo
recently are matched against the people each user follows. A match makes
a PersonTitleAlert (shown on Opdag and Home) and a push message.
"""

import logging
from collections import defaultdict
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import override

from app.models import FollowedPerson, PersonTitleAlert
from integrations import silo_catalog

logger = logging.getLogger(__name__)

# Older additions are back catalog, not news
RECENT = timedelta(days=21)


def check(since):
    """Make alerts for titles filled in since then; return how many."""
    from users.models import SiloTitle  # noqa: PLC0415

    follows = defaultdict(list)
    for follow in FollowedPerson.objects.select_related("user"):
        follows[follow.person_id].append(follow)
    if not follows:
        return 0
    titles = SiloTitle.objects.filter(
        enriched_at__gte=since,
        added_at__gte=timezone.now() - RECENT,
    ).values("content_id", "title", "media_type", "tmdb_id", "added_at", "directors", "cast")
    made = 0
    for title in titles:
        people = [(str(pid), name) for pid, name in (title["directors"] or [])]
        people += [(str(pid), name) for pid, name in (title["cast"] or [])[:5]]
        alerted = set()
        for person_id, name in people:
            for follow in follows.get(person_id, []):
                user = follow.user
                if user.id in alerted or follow.created_at > title["added_at"]:
                    continue
                if not silo_catalog.visible_among(user, [title["content_id"]]):
                    continue
                _alert, created = PersonTitleAlert.objects.get_or_create(
                    user=user,
                    content_id=title["content_id"],
                    defaults={"person_id": person_id, "person_name": name[:300]},
                )
                alerted.add(user.id)
                if created:
                    made += 1
                    _push(user, title, name)
    return made


def _push(user, title, name):
    from users import push  # noqa: PLC0415

    found = silo_catalog.get(title["content_id"])
    with override(user.ui_language):
        push.notify(
            user,
            "silo",
            _("Nyt med %(name)s i Silo") % {"name": name},
            title["title"],
            found.url if found else "/opdag",
        )
