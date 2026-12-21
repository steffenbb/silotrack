from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from app.models import TV, Item, MediaTypes, Movie, Sources, Status
from integrations import silo_lists
from integrations.imports import helpers
from integrations.tests.test_silo_sync import PROFILE, SILO, response

MOVIE_CARD = {
    "type": "movie",
    "content_id": "movie-tmdb-603",
    "tmdb_id": "603",
    "title": "The Matrix",
}
SERIES_CARD = {
    "type": "series",
    "content_id": "series-tvdb-75897",
    "tmdb_id": "2190",
    "title": "South Park",
}


class FakeSilo:
    """Silo's ratings, watchlist and catalog, recording writes."""

    def __init__(self, ratings=(), watchlist=()):
        """Store the fake data."""
        self.ratings = list(ratings)
        self.watchlist = list(watchlist)
        self.items = {c["content_id"]: c for c in (MOVIE_CARD, SERIES_CARD)}
        self.writes = []

    def __call__(self, method, url, **kwargs):
        """Answer one request."""
        path = url.removeprefix(f"{SILO}/api/v2")
        if method in ("PUT", "DELETE"):
            self.writes.append((method, path, kwargs.get("json")))
            return response(204)
        if path == "/ratings":
            return response(200, {"items": self.ratings, "page": {}})
        if path == "/watchlist":
            return response(200, {"items": self.watchlist, "page": {}})
        if path == "/catalog":
            return response(200, {"items": list(self.items.values()), "page": {}})
        if path.startswith("/catalog/items/"):
            item = self.items.get(path.removeprefix("/catalog/items/"))
            return response(200, item) if item else response(404, {})
        return response(404, {})


@override_settings(SILO_URL=SILO)
@patch(
    "app.providers.services.get_media_metadata",
    return_value={"title": "South Park", "image": "img", "max_progress": 1},
)
class SiloListsTests(TestCase):
    """Ratings and watchlist sync with Silo."""

    def setUp(self):
        """Create a connected user who tracks The Matrix."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="v", password="x")  # noqa: S106
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.save()
        self.matrix_item = Item.objects.create(
            media_id="603",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="The Matrix",
            image="img",
        )

    def silo(self, fake):
        """Patch Silo's HTTP calls with a fake."""
        patcher = patch("integrations.silo.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def track_matrix(self, **fields):
        """Track The Matrix without sending anything to Silo."""
        movie = Movie(item=self.matrix_item, user=self.user, **fields)
        silo_lists._save_from_silo(movie)
        return movie

    def test_silo_ratings_become_scores_once(self, _metadata):
        """A newer Silo rating sets the score; old ones are not re-applied."""
        movie = self.track_matrix(status=Status.COMPLETED.value, progress=1)
        fake = self.silo(
            FakeSilo(
                ratings=[
                    {
                        "item_id": "movie-tmdb-603",
                        "rating": 8,
                        "rated_at": "2026-11-30T10:00:00Z",
                    },
                    {
                        "item_id": "series-tvdb-75897",
                        "rating": 6,
                        "rated_at": "2026-11-29T10:00:00Z",
                    },
                ],
            ),
        )

        counts = silo_lists.pull(self.user, watchlist=False)

        movie.refresh_from_db()
        self.assertEqual(movie.score, Decimal(8))
        self.assertEqual(counts, {"rated": 1, "not tracked": 1})
        self.assertEqual(fake.writes, [])  # not sent back to Silo

        # Changed here afterwards; the same Silo rating is not applied again
        silo_lists._save_from_silo(movie, score=Decimal(5))
        silo_lists.pull(self.user, watchlist=False)
        movie.refresh_from_db()
        self.assertEqual(movie.score, Decimal(5))

    def test_score_changed_here_is_sent_to_silo(self, _metadata):
        """Changing a score queues a push that sets the Silo rating."""
        movie = self.track_matrix(status=Status.COMPLETED.value, progress=1)
        fake = self.silo(FakeSilo())

        with self.captureOnCommitCallbacks(execute=True):
            movie.score = Decimal("7.5")
            movie.save()

        self.assertIn(("PUT", "/ratings/movie-tmdb-603", {"rating": 8}), fake.writes)

    def test_removed_score_removes_silo_rating(self, _metadata):
        """A score cleared here removes the Silo rating."""
        movie = self.track_matrix(status=Status.COMPLETED.value, progress=1, score=6)
        fake = self.silo(FakeSilo())

        with self.captureOnCommitCallbacks(execute=True):
            movie.score = None
            movie.save()

        self.assertIn(("DELETE", "/ratings/movie-tmdb-603", None), fake.writes)

    def test_planning_here_goes_on_the_silo_watchlist(self, _metadata):
        """Setting a title to Planning puts it on the Silo watchlist."""
        fake = self.silo(FakeSilo())

        with self.captureOnCommitCallbacks(execute=True):
            Movie.objects.create(
                item=self.matrix_item,
                user=self.user,
                status=Status.PLANNING.value,
            )

        self.assertIn(("PUT", "/watchlist/movie-tmdb-603", None), fake.writes)

    def test_silo_watchlist_adds_planning(self, _metadata):
        """Silo watchlist titles not tracked here are added as Planning."""
        fake = self.silo(FakeSilo(watchlist=[SERIES_CARD, MOVIE_CARD]))
        self.track_matrix(status=Status.COMPLETED.value, progress=1)

        counts = silo_lists.pull(self.user)

        tv = TV.objects.get(user=self.user)
        self.assertEqual(tv.status, Status.PLANNING.value)
        self.assertEqual(counts, {"planned": 1})
        self.assertEqual(fake.writes, [])  # not sent back to Silo

    def test_taken_off_the_silo_watchlist_is_taken_off_planning(self, _metadata):
        """A planned title Silo has but no longer on its watchlist leaves Planning; others stay."""
        from datetime import timedelta  # noqa: PLC0415

        from django.utils import timezone  # noqa: PLC0415

        self.silo(FakeSilo(watchlist=[SERIES_CARD]))
        movie = self.track_matrix(status=Status.PLANNING.value)
        Movie.objects.filter(id=movie.id).update(created_at=timezone.now() - timedelta(hours=2))

        counts = silo_lists.pull(self.user)

        self.assertEqual(counts.get("unplanned"), 1)
        self.assertFalse(Movie.objects.filter(user=self.user).exists())
        self.assertTrue(TV.objects.filter(user=self.user, status=Status.PLANNING.value).exists())

    def test_just_planned_or_rated_titles_stay_planned(self, _metadata):
        """Planned in the last hour, or rated: not taken off."""
        self.silo(FakeSilo(watchlist=[]))
        self.track_matrix(status=Status.PLANNING.value)
        silo_lists.pull(self.user)
        self.assertTrue(Movie.objects.filter(user=self.user).exists())

    def test_switches_turn_syncing_off(self, _metadata):
        """With both switches off nothing is pulled or pushed."""
        self.user.silo_sync_ratings = False
        self.user.silo_sync_watchlist = False
        self.user.save()
        movie = self.track_matrix(status=Status.COMPLETED.value, progress=1)
        fake = self.silo(
            FakeSilo(
                ratings=[
                    {
                        "item_id": "movie-tmdb-603",
                        "rating": 8,
                        "rated_at": "2026-11-30T10:00:00Z",
                    }
                ],
                watchlist=[SERIES_CARD],
            ),
        )

        self.assertEqual(silo_lists.pull(self.user), {})
        with self.captureOnCommitCallbacks(execute=True):
            movie.score = Decimal(3)
            movie.save()

        self.assertEqual(fake.writes, [])
        self.assertFalse(TV.objects.filter(user=self.user).exists())
