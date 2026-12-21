from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from app.models import TV, Status
from integrations import silo_seasons
from integrations.tests.test_silo_user_features import add_episodes, make_user
from users.models import NewSeasonAlert


class FakeClient:
    """Silo with a number of seasons per series."""

    def __init__(self, seasons):
        self.season_count = seasons
        self.asked = 0

    def seasons(self, content_id):  # noqa: ARG002
        self.asked += 1
        return [{"season_number": n} for n in range(self.season_count + 1)]


class NewSeasonTests(TestCase):
    """New seasons in Silo of series the user finished."""

    def setUp(self):
        cache.clear()
        self.user = make_user()
        add_episodes(self.user)  # Season 1 watched
        TV.objects.filter(user=self.user).update(status=Status.COMPLETED.value)
        self.client_silo = FakeClient(1)
        for target, value in (
            ("integrations.silo.client_for", self.client_silo),
            ("integrations.silo_lists.content_id_for", "series-tmdb-1399"),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("users.push.notify")
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, seasons):
        self.client_silo.season_count = seasons
        cache.clear()
        return silo_seasons.check_user(self.user)

    def test_nothing_new_means_no_card(self):
        """Silo has only the watched season: no card, no push."""
        self.check(1)
        self.assertEqual(silo_seasons.alerts(self.user), [])
        self.notify.assert_not_called()

    def test_a_season_added_later_pushes_and_shows(self):
        """A season Silo got since the last check pushes once and shows."""
        self.check(1)
        self.check(2)
        cards = silo_seasons.alerts(self.user)
        self.assertEqual([c["row"].season for c in cards], [2])
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.args[1], "episodes")
        # The next day nothing more is pushed
        self.check(2)
        self.notify.assert_called_once()

    def test_the_first_check_shows_but_does_not_push(self):
        """A season that was already there shows on Home without a push."""
        self.check(3)
        self.assertEqual([c["row"].season for c in silo_seasons.alerts(self.user)], [2])
        self.notify.assert_not_called()

    def test_closing_hides_until_a_later_season(self):
        """A closed card comes back only for a newer season."""
        self.check(1)
        self.check(2)
        row = NewSeasonAlert.objects.get(user=self.user)
        silo_seasons.dismiss(self.user, row.id)
        self.assertEqual(silo_seasons.alerts(self.user), [])
        self.check(2)
        self.assertEqual(silo_seasons.alerts(self.user), [])
        self.check(3)
        self.assertEqual(len(silo_seasons.alerts(self.user)), 1)

    def test_watching_the_new_season_hides_the_card(self):
        """Once the series is in progress again, the card goes."""
        self.check(1)
        self.check(2)
        TV.objects.filter(user=self.user).update(status=Status.IN_PROGRESS.value)
        self.assertEqual(silo_seasons.alerts(self.user), [])

    def test_season_lists_are_cached(self):
        """Silo is asked once per series for a while."""
        self.client_silo.season_count = 1
        silo_seasons.check_user(self.user)
        silo_seasons.check_user(self.user)
        self.assertEqual(self.client_silo.asked, 1)

    def test_home_card_renders_and_closes(self):
        """The Home card lists the season and a POST closes it."""
        self.check(1)
        self.check(2)
        self.client.force_login(self.user)
        response = self.client.get("/home/new-seasons")
        self.assertContains(response, "Game of Thrones")
        row = NewSeasonAlert.objects.get(user=self.user)
        response = self.client.post("/home/new-seasons", {"id": row.id})
        self.assertNotContains(response, "Game of Thrones")
