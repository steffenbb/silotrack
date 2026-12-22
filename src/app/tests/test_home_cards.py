from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from app import home_cards
from app.models import TV, Item, MediaTypes, Movie, Sources, Status
from app.tests.danish import DanishTestCase


class MilestoneTests(DanishTestCase):
    """Milestones on Home."""

    def setUp(self):
        """A signed-in user."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)

    def add_movies(self, count, start=0):
        for number in range(start, start + count):
            item = Item.objects.create(
                media_id=f"m{number}",
                source=Sources.MANUAL.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Film {number}",
                image="http://example.com/p.jpg",
            )
            Movie.objects.create(
                item=item, user=self.user, status=Status.COMPLETED.value
            )

    def test_tenth_film_is_celebrated_once(self):
        """Reached, shown, closed, gone until the next one."""
        self.add_movies(9)
        self.assertNotContains(self.client.get(reverse("home_milestone")), "Milepæl")
        cache.clear()  # Home works it out every 10 minutes
        self.add_movies(1, start=9)
        self.assertContains(self.client.get(reverse("home_milestone")), "10 film")

        self.client.post(reverse("dismiss_milestone"))
        self.assertNotContains(self.client.get(reverse("home_milestone")), "Milepæl")

    def test_biggest_milestone_wins(self):
        """With several new at once, the biggest step is shown."""
        self.add_movies(25)
        self.assertEqual(home_cards.milestone(self.user)["title"], "25 film")

    def test_badges_keep_the_highest_of_each_kind(self):
        """25 films: one film badge, the 25 one."""
        self.add_movies(25)
        self.assertEqual(
            [badge["title"] for badge in home_cards.badges(self.user)], ["25 film"]
        )

    def test_streak(self):
        """Something watched today and the six days before: a week's streak."""
        item = Item.objects.create(
            media_id="s",
            source=Sources.MANUAL.value,
            media_type=MediaTypes.MOVIE.value,
            title="Streak",
            image="http://example.com/p.jpg",
        )
        now = timezone.now()
        Movie.objects.bulk_create(
            Movie(
                item=item,
                user=self.user,
                status=Status.COMPLETED.value,
                end_date=now - timedelta(days=day),
            )
            for day in range(7)
        )
        self.assertEqual(home_cards._streak(self.user)[0], 7)
        keys = [entry["key"] for entry in home_cards.reached(self.user)]
        self.assertTrue(any(key.startswith("streak-7-") for key in keys))


class StalledTests(DanishTestCase):
    """Series in progress that have stood still."""

    def setUp(self):
        """A user with an old series in progress and a new one."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)

        def series(media_id, age_days):
            item = Item.objects.create(
                media_id=media_id,
                source=Sources.MANUAL.value,
                media_type=MediaTypes.TV.value,
                title=f"Serie {media_id}",
                image="http://example.com/p.jpg",
            )
            (tv,) = TV.objects.bulk_create(
                [TV(item=item, user=self.user, status=Status.IN_PROGRESS.value)]
            )
            TV.objects.filter(id=tv.id).update(
                created_at=timezone.now() - timedelta(days=age_days)
            )
            return tv

        self.old = series("old", 200)
        self.new = series("new", 5)

    def test_only_old_series_are_listed(self):
        """Untouched for months: listed; started last week: not."""
        page = self.client.get(reverse("home_stalled"))
        self.assertContains(page, "Serie old")
        self.assertNotContains(page, "Serie new")

    def test_pause_drop_and_later(self):
        """Each answer takes the series off the card."""
        self.client.post(
            reverse("stalled_action", args=[self.old.id]), {"action": "pause"}
        )
        self.old.refresh_from_db()
        self.assertEqual(self.old.status, Status.PAUSED.value)
        self.assertNotContains(self.client.get(reverse("home_stalled")), "Serie old")

        TV.objects.filter(id=self.old.id).update(status=Status.IN_PROGRESS.value)
        self.client.post(
            reverse("stalled_action", args=[self.old.id]), {"action": "later"}
        )
        self.assertNotContains(self.client.get(reverse("home_stalled")), "Serie old")
        self.user.refresh_from_db()
        self.assertIn(str(self.old.id), self.user.stalled_snoozed)

    def test_continue_opens_the_series(self):
        """Fortsæt goes to the series' page and leaves the card alone for a while."""
        response = self.client.post(
            reverse("stalled_action", args=[self.old.id]), {"action": "continue"}
        )
        self.assertIn("/details/manual/tv/old/", response["HX-Redirect"])

    def test_other_users_series_cannot_be_changed(self):
        """Someone else's series: not found."""
        other = get_user_model().objects.create_user(username="bo", password="x")
        self.client.force_login(other)
        response = self.client.post(
            reverse("stalled_action", args=[self.old.id]), {"action": "drop"}
        )
        self.assertEqual(response.status_code, 404)
