from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.template import Context, Template
from django.test import TestCase, override_settings
from django.urls import reverse

from app.models import Adaptation, Item
from app.tests.danish import DanishTestCase
from integrations import book_home


class FakeResponse:
    """A requests response with a JSON body."""

    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


ROW = {
    "items": [
        {
            "id": "a1",
            "title": "Pigen",
            "author": "Stieg Larsson",
            "cover": "https://c/1.jpg",
            "formats": ["audio"],
            "reason": "Fordi du så Millennium",
            "reason_kind": "adaptation",
            "url": "https://book.example/book/a1",
            "progress": 0.4,
        },
        {"id": "bad", "title": "Elsewhere", "url": "https://evil.example/x"},
    ],
}


@override_settings(SILOTRACK_BOOK_SECRET="s", BOOKS_URL="https://book.example")
class BookHomeTests(TestCase):
    """The "Lyt eller læs" row from the book app."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="alex_u", password="x", silo_username="Alex"
        )

    @patch(
        "integrations.book_home.taste",
        return_value={"tags": [{"key": "krimi", "weight": 1.0}], "liked": []},
    )
    @patch("integrations.book_home.requests.request", return_value=FakeResponse(ROW))
    def test_refresh_keeps_only_book_app_links(self, request, _taste):
        """Items pointing elsewhere are dropped; the call is signed and names the reader."""
        items = book_home.refresh_row(self.user)
        self.assertEqual([i["id"] for i in items], ["a1"])
        args, kwargs = request.call_args
        self.assertEqual(
            args, ("POST", "https://book.example/api/integration/home-row")
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer s")
        self.assertEqual(kwargs["json"]["silo_username"], "Alex")
        self.assertEqual(book_home.row(self.user)[0]["title"], "Pigen")
        self.assertFalse(book_home.row_is_stale(self.user))

    @patch("integrations.book_home.taste", return_value={"tags": [], "liked": []})
    @patch(
        "integrations.book_home.requests.request",
        return_value=FakeResponse({}, status=500),
    )
    def test_failed_refresh_keeps_the_last_row(self, _request, _taste):
        """A book app that does not answer leaves the row as it was."""
        cache.set(
            book_home._row_key(self.user.id),
            {"items": [{"title": "Gammel"}], "at": 0},
            60,
        )
        self.assertIsNone(book_home.refresh_row(self.user))
        self.assertEqual(book_home.row(self.user), [{"title": "Gammel"}])

    @patch("integrations.tasks.books_home_row_one.delay")
    def test_home_partial_queues_once(self, delay):
        """Home asks for a missing row in the background, once, and shows nothing meanwhile."""
        self.client.force_login(self.user)
        first = self.client.get(reverse("home_books"))
        self.client.get(reverse("home_books"))
        self.assertEqual(first.status_code, 200)
        self.assertNotContains(first, "Lyt eller læs")
        delay.assert_called_once_with(self.user.id)

    def test_home_partial_shows_row(self):
        """A cached row is shown with its reason and a link to the book app."""
        cache.set(
            book_home._row_key(self.user.id),
            {"items": [book_home._clean(ROW["items"][0])], "at": 9e12},
            60,
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse("home_books"))
        self.assertContains(response, "Fordi du så Millennium")
        self.assertContains(response, "https://book.example/book/a1")


class BookBehindTests(DanishTestCase):
    """ "Bogen bag" on title pages and the badge on Planlagt."""

    def setUp(self):
        super().setUp()
        cache.clear()
        Adaptation.objects.create(
            work_key="w1",
            tmdb_id="603",
            kind="movie",
            title="Film",
            confidence=0.95,
            source="wikidata",
            book_title="Bogen",
            book_author="Forfatter",
            book_url="https://book.example/book/w1",
            book_formats="audio,ebook",
        )
        Adaptation.objects.create(
            work_key="w2",
            tmdb_id="604",
            kind="movie",
            title="Usikker",
            confidence=0.6,
            source="tmdb",
            book_title="Måske",
            book_url="https://book.example/book/w2",
        )

    def render(self, text, **context):
        return Template("{% load book_tags %}" + text).render(Context(context))

    def test_box_only_for_sure_matches(self):
        """The box shows the sure book, and nothing for a weak match."""
        sure = Item(media_id="603", source="tmdb", media_type="movie", title="x")
        weak = Item(media_id="604", source="tmdb", media_type="movie", title="y")
        html = self.render("{% books_behind media %}", media=sure)
        self.assertIn("Bogen", html)
        self.assertIn("Lydbog og e-bog", html)
        self.assertNotIn("Måske", self.render("{% books_behind media %}", media=weak))
        # Title pages pass the metadata dict
        page = {"media_id": "603", "source": "tmdb", "media_type": "movie"}
        self.assertIn("Bogen", self.render("{% books_behind media %}", media=page))

    def test_badge(self):
        """book_first says listen first when there is an audiobook."""
        item = Item(media_id="603", source="tmdb", media_type="movie", title="x")
        html = self.render(
            "{% book_first item as bf %}{{ bf.audio }} {{ bf.url }}", item=item
        )
        self.assertIn("True https://book.example/book/w1", html)
        other = Item(media_id="604", source="tmdb", media_type="movie", title="y")
        self.assertEqual(
            self.render("{% book_first item as bf %}{{ bf }}", item=other).strip(),
            "None",
        )


class MoodLinkTests(TestCase):
    """A mood search naming tags links to the same mood in the book app."""

    @override_settings(BOOKS_URL="https://book.example")
    def test_tags_from_words(self):
        from app.views_discover import books_mood_url

        self.assertEqual(
            books_mood_url("hyggelig jul"),
            "https://book.example/discover?tags=hyggelig,jul",
        )
        self.assertIsNone(books_mood_url("noget helt andet"))
