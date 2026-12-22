from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from app.models import (
    MediaTypes,
    Sources,
)


class MediaSearchViewTests(TestCase):
    """Test the media search view."""

    def setUp(self):
        """Create a user and log in."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    @patch("app.providers.services.search")
    def test_media_search_view(self, mock_search):
        """Test the media search view."""
        mock_search.return_value = {
            "page": 1,
            "total_results": 1,
            "total_pages": 1,
            "results": [
                {
                    "media_id": "238",
                    "title": "Test Movie",
                    "media_type": MediaTypes.MOVIE.value,
                    "source": Sources.TMDB.value,
                    "image": "http://example.com/image.jpg",
                },
            ],
        }

        response = self.client.get(
            reverse("search") + "?media_type=movie&q=test",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/search.html")

        self.user.refresh_from_db()
        self.assertEqual(self.user.last_search_type, MediaTypes.MOVIE.value)

        mock_search.assert_called_once_with(
            MediaTypes.MOVIE.value,
            "test",
            1,
            Sources.TMDB.value,
            show_adult_titles=True,
        )

    @patch("app.providers.services.search")
    def test_media_search_view_hides_adult_titles(self, mock_search):
        """Test the media search view applies the user preference."""
        self.user.show_adult_titles = False
        self.user.save(update_fields=["show_adult_titles"])
        mock_search.return_value = {
            "page": 1,
            "total_results": 0,
            "total_pages": 1,
            "results": [],
        }

        response = self.client.get(
            reverse("search") + "?media_type=movie&q=test",
        )

        self.assertEqual(response.status_code, 200)
        mock_search.assert_called_once_with(
            MediaTypes.MOVIE.value,
            "test",
            1,
            Sources.TMDB.value,
            show_adult_titles=False,
        )

    def test_media_search_view_anilist(self):
        """Test the media search view with AniList as the anime source."""
        response = self.client.get(
            reverse("search") + "?media_type=anime&q=Cowboy Bebop&source=anilist",
        )

        self.assertEqual(response.status_code, 200)
        results = response.context["data"]["results"]
        self.assertTrue(results)
        self.assertEqual(results[0]["item"]["source"], Sources.ANILIST.value)
        self.assertContains(response, Sources.ANILIST.label)


MULTI = {
    "total_pages": 1,
    "results": [
        {
            "media_type": "movie",
            "id": 155,
            "title": "The Dark Knight",
            "release_date": "2008-07-16",
            "poster_path": "/a.jpg",
            "popularity": 80,
        },
        {
            "media_type": "person",
            "id": 3894,
            "name": "Christian Bale",
            "known_for_department": "Acting",
            "profile_path": "/b.jpg",
            "known_for": [{"media_type": "movie", "title": "The Prestige"}],
            "popularity": 30,
        },
        {
            "media_type": "tv",
            "id": 1396,
            "name": "The Dark Knight Chronicles",
            "first_air_date": "2010-01-01",
            "poster_path": None,
            "popularity": 5,
        },
    ],
}


@patch("integrations.silo_catalog.lookup_many", return_value={})
@patch("app.providers.services.api_request", return_value=MULTI)
class SearchEverythingTests(TestCase):
    """One box for films, series and people."""

    def setUp(self):
        """Log in."""
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="all", password="12345"
        )
        self.client.login(username="all", password="12345")

    def test_search_without_a_type_finds_films_series_and_people(self, request, _silo):
        """No media_type: one list with filter chips for each kind."""
        response = self.client.get(reverse("search") + "?q=the dark knight")
        self.assertTemplateUsed(response, "app/search_all.html")
        kinds = [r["kind"] for r in response.context["results"]]
        self.assertEqual(sorted(kinds), ["movie", "person", "tv"])
        self.assertEqual(kinds[0], "movie")  # named just what was searched
        self.assertEqual(
            {k: n for k, _l, n in response.context["kinds"]},
            {"all": 3, "movie": 1, "tv": 1, "person": 1},
        )
        self.assertContains(response, "Christian Bale")
        self.assertContains(response, 'data-kind="person"')
        self.assertEqual(
            request.call_args.args[2].rsplit("/", 2)[-2:], ["search", "multi"]
        )

    def test_a_type_still_searches_only_that_type(self, request, _silo):
        """Books and games keep their own search."""
        with patch(
            "app.providers.services.search",
            return_value={
                "page": 1,
                "total_pages": 0,
                "total_results": 0,
                "results": [],
            },
        ):
            response = self.client.get(reverse("search") + "?q=x&media_type=movie")
        self.assertTemplateUsed(response, "app/search.html")
        request.assert_not_called()

    def test_suggestions_while_typing(self, _request, silo):
        """Posters, people and the In Silo mark under the box."""
        silo.return_value = {("movie", "155"): object()}
        response = self.client.get(reverse("search_suggest") + "?q=dark")
        self.assertContains(response, "The Dark Knight")
        self.assertContains(response, "Christian Bale")
        self.assertContains(response, "text-emerald-400", count=1)
        self.assertEqual(response.context["results"][0]["media_id"], 155)

    def test_one_letter_suggests_nothing(self, request, _silo):
        """Too short to search."""
        response = self.client.get(reverse("search_suggest") + "?q=d")
        self.assertEqual(response.content.strip(), b"")
        request.assert_not_called()
