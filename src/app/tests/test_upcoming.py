from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from app import upcoming
from app.models import TV, Item, MediaTypes, Sources, Status
from app.tests.danish import DanishTestCase


class UpcomingCacheTests(DanishTestCase):
    """Home's upcoming episodes are kept until the user's series change."""

    def setUp(self):
        """Create a user and clear the cache."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="u", password="x")

    def card(self):
        """One card airing tomorrow."""
        return [
            {"title": "Serie", "when": timezone.now() + timedelta(days=1), "day": ""}
        ]

    def test_cached_until_a_series_changes(self):
        """A second visit reads the cache; following a series clears it."""
        with patch("app.upcoming._upcoming", return_value=self.card()) as build:
            first = upcoming.upcoming(self.user)
            upcoming.upcoming(self.user)
            self.assertEqual(build.call_count, 1)
            self.assertEqual(first[0]["day"], "I morgen")

            item = Item.objects.create(
                media_id="manual_tv_1",
                source=Sources.MANUAL.value,
                media_type=MediaTypes.TV.value,
                title="Ny serie",
                image="http://example.com/tv.jpg",
            )
            TV.objects.create(
                item=item, user=self.user, status=Status.IN_PROGRESS.value
            )
            upcoming.upcoming(self.user)
            self.assertEqual(build.call_count, 2)
