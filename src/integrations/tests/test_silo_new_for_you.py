from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings

from app.models import Item, MediaTypes, Movie, Status
from app.tests.danish import DanishTestCase
from integrations import silo_new_for_you
from integrations.imports import helpers
from integrations.tests.test_silo_sync import SILO, response


def card(content_id, kind, genres, tmdb_id="", **extra):
    """A Silo catalog card."""
    return {
        "content_id": content_id,
        "type": kind,
        "title": content_id.title(),
        "genres": genres,
        "tmdb_id": tmdb_id,
        "poster_url": f"/img/{content_id}.jpg",
        **extra,
    }


HISTORY = [
    card("heat", "movie", ["Crime", "Thriller"], "949"),
    card("ep1", "episode", ["Crime", "Drama"], series_id="wire"),
    card("ep2", "episode", ["Crime", "Drama"], series_id="wire"),
    card("notebook", "movie", ["Romance"], "11036"),
    card("zodiac", "movie", ["Crime", "Mystery"], "1949"),
]


class FakeSilo:
    """Answers the history and recently added reads."""

    def __init__(self, history, added, catalog=None):
        """Store the fake lists; without a catalog, recently added is allowed."""
        self.history = history
        self.added = added
        self.catalog = catalog
        self.asked = []

    def __call__(self, method, url, **kwargs):
        """Answer one request."""
        path = url.removeprefix(f"{SILO}/api/v2")
        self.asked.append((path, kwargs.get("params") or {}))
        if path == "/history":
            return response(200, {"items": self.history, "page": {}})
        if path == "/recommendations/recently-added":
            if self.catalog is not None:
                return response(403, {})
            return response(200, {"items": self.added, "page": {}})
        if path == "/catalog" and self.catalog is not None:
            return response(200, {"items": self.catalog, "page": {}})
        return response(404, {})


@override_settings(SILO_URL=SILO)
class NewForYouTests(DanishTestCase):
    """Scoring Silo's new titles against the user's taste."""

    def setUp(self):
        """A connected user who hated The Notebook."""
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer", password="x"
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = "p1"
        self.user.save()
        item = Item.objects.create(
            media_id="11036",
            source="tmdb",
            media_type=MediaTypes.MOVIE.value,
            title="The Notebook",
            image="x",
        )
        Movie.objects.create(
            user=self.user, item=item, score=2, status=Status.COMPLETED.value
        )

    def run_with(self, added, history=HISTORY):
        """Build the cards with a fake Silo."""
        fake = FakeSilo(history, added)
        with patch("integrations.silo.requests.request", side_effect=fake):
            return silo_new_for_you.new_for_you(self.user), fake

    def test_titles_in_the_liked_genres_come_first(self):
        """Crime fits; romance was scored low and documentaries never watched."""
        added = [
            card("doc", "movie", ["Documentary"], "1", rating_tmdb=9),
            card("love", "movie", ["Romance"], "2", rating_tmdb=8),
            card("mindhunter", "series", ["Crime", "Drama"], "3", rating_tmdb=8),
            card(
                "mystic",
                "movie",
                ["Mystery"],
                "4",
                rating_tmdb=7,
                title="I&#x27;m Mystic",
            ),
            card("newep", "episode", ["Crime"], "5"),
        ]
        cards, fake = self.run_with(added)
        self.assertEqual([c["title"] for c in cards], ["Mindhunter", "I'm Mystic"])
        first = cards[0]
        self.assertEqual(first["kind"], "serie")
        self.assertEqual(first["reason"], "krimi, drama")
        self.assertEqual(first["image"], f"{SILO}/img/mindhunter.jpg")
        self.assertEqual(first["silo_url"], f"{SILO}/item/mindhunter")
        self.assertIn("/tmdb/tv/3/", first["url"])
        params = dict(fake.asked)["/recommendations/recently-added"]
        self.assertEqual(params["days"], 14)

    def test_the_catalog_is_read_when_the_key_may_not_read_recently_added(self):
        """Newest first, within the window, without watched or unwanted titles."""
        from datetime import timedelta

        from django.utils import timezone

        new = (timezone.now() - timedelta(days=2)).isoformat()
        old = (timezone.now() - timedelta(days=40)).isoformat()
        catalog = [
            card("mindhunter", "series", ["Crime"], "3", added_at=new),
            card(
                "seen",
                "movie",
                ["Crime"],
                "6",
                added_at=new,
                user_state={"played": True},
            ),
            card(
                "nope",
                "movie",
                ["Crime"],
                "7",
                added_at=new,
                user_state={"not_interested": True},
            ),
            card("old", "movie", ["Crime"], "8", added_at=old),
        ]
        fake = FakeSilo(HISTORY, [], catalog)
        with patch("integrations.silo.requests.request", side_effect=fake):
            cards = silo_new_for_you.new_for_you(self.user)
            cache.delete(f"silo-new-for-you-{self.user.id}-14-10")
            silo_new_for_you.new_for_you(self.user)
        self.assertEqual([c["title"] for c in cards], ["Mindhunter"])
        params = next(params for path, params in fake.asked if path == "/catalog")
        self.assertEqual(params["sort"], "-added_at")
        # The refusal is remembered: Silo is not asked again
        refused = [
            path for path, _ in fake.asked if path == "/recommendations/recently-added"
        ]
        self.assertEqual(len(refused), 1)

    def test_tracked_titles_are_left_out(self):
        """What SiloTrack already has is not new to the user."""
        cards, _fake = self.run_with([card("notebook2", "movie", ["Crime"], "11036")])
        self.assertEqual(cards, [])

    def test_too_little_history_shows_nothing(self):
        """With hardly any history the taste is a guess: no row."""
        cards, _fake = self.run_with(
            [card("mindhunter", "series", ["Crime"], "3")],
            history=HISTORY[:1],
        )
        self.assertEqual(cards, [])

    def test_silo_errors_mean_no_row(self):
        """A Silo failure hides the row instead of breaking Home."""
        with patch(
            "integrations.silo.requests.request", return_value=response(500, {})
        ):
            self.assertEqual(silo_new_for_you.new_for_you(self.user), [])

    def test_home_row(self):
        """The Home part renders the cards."""
        self.client.force_login(self.user)
        fake = FakeSilo(HISTORY, [card("mindhunter", "series", ["Crime"], "3")])
        with patch("integrations.silo.requests.request", side_effect=fake):
            page = self.client.get("/home/new-for-you")
        self.assertContains(page, "Nyt på Silo til dig")
        self.assertContains(page, "Mindhunter")
