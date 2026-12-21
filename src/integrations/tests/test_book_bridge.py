from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from app.models import Book, Item, Sources, Status

SECRET = "book-secret"  # noqa: S105

HIT = {
    "media_id": 4242,
    "source": "hardcover",
    "media_type": "book",
    "title": "Harry Potter and the Goblet of Fire",
    "image": "https://img.example/hp4.jpg",
}


def fake_search(_media_type, query, _page, _source=None, **_):
    """Find Goblet of Fire by its ISBN or title."""
    if query == "9781781102480" or "goblet of fire" in query.lower():
        return {"results": [HIT]}
    return {"results": []}


def fake_metadata(_media_type, media_id, _source, *_args, **_kw):
    """Give Goblet of Fire 600 pages."""
    return {"max_progress": 600 if str(media_id) == "4242" else None}


@override_settings(TRACKHYGGEREN_BOOK_SECRET=SECRET)
@patch("app.providers.services.get_media_metadata", side_effect=fake_metadata)
@patch("app.providers.services.search", side_effect=fake_search)
class BookBridgeTests(TestCase):
    """Tests for POST /bridge/books/progress."""

    def setUp(self):
        """Create a user connected to Silo as 'Alex'."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alex_u", password="x")  # noqa: S106
        self.user.silo_username = "Alex"
        self.user.save()

    def post(self, body, secret=SECRET):
        """Send a progress update the way BookHyggeren does."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {secret}"} if secret else {}
        return self.client.post(
            reverse("book_bridge_progress"),
            data=body,
            content_type="application/json",
            **headers,
        )

    def body(self, progress=0.5, *, finished=False, **book):
        """Return a request body for Goblet of Fire."""
        return {
            "silo_username": "alex",
            "book": {
                "id": "li_1",
                "title": "Harry Potter and the Goblet of Fire",
                "author": "J.K. Rowling",
                "isbn": book.get("isbn", "9781781102480"),
                **{k: v for k, v in book.items() if k != "isbn"},
            },
            "progress": progress,
            "finished": finished,
            "current_time": 1234,
        }

    def media(self):
        """Return the user's only book."""
        return Book.objects.get(user=self.user)

    @override_settings(TRACKHYGGEREN_BOOK_SECRET="")
    def test_hidden_without_secret(self, *_):
        """With no secret configured the endpoint does not exist."""
        self.assertEqual(self.post(self.body(), secret="").status_code, 404)

    def test_wrong_secret(self, *_):
        """A wrong or missing secret is refused."""
        self.assertEqual(self.post(self.body(), secret="nope").status_code, 401)  # noqa: S106
        self.assertEqual(self.post(self.body(), secret="").status_code, 401)

    def test_progress_by_isbn(self, search, _meta):
        """Progress becomes pages of the Hardcover book, In progress."""
        response = self.post(self.body(0.5))
        self.assertEqual(response.status_code, 200)
        media = self.media()
        self.assertEqual(media.item.source, Sources.HARDCOVER.value)
        self.assertEqual(media.item.media_id, "4242")
        self.assertEqual(media.status, Status.IN_PROGRESS.value)
        self.assertEqual(media.progress, 300)
        self.assertIsNotNone(media.start_date)
        search.assert_called_once()

    def test_title_and_author_when_isbn_unknown(self, *_):
        """Without a usable ISBN the title and author find the book."""
        self.post(self.body(0.25, isbn=None))
        self.assertEqual(self.media().item.media_id, "4242")
        self.assertEqual(self.media().progress, 150)

    def test_idempotent_and_never_backwards(self, search, _meta):
        """Repeats change nothing and stale updates never lower progress."""
        self.post(self.body(0.5))
        again = self.post(self.body(0.5)).json()
        self.assertFalse(again["changed"])
        self.post(self.body(0.2))
        self.assertEqual(self.media().progress, 300)
        self.post(self.body(0.75))
        self.assertEqual(self.media().progress, 450)
        self.assertEqual(Book.objects.filter(user=self.user).count(), 1)
        # The match is looked up once and cached
        self.assertEqual(search.call_count, 1)

    def test_almost_done_is_not_completed(self, *_):
        """Only a finish completes the book."""
        self.post(self.body(0.9999))
        media = self.media()
        self.assertEqual(media.status, Status.IN_PROGRESS.value)
        self.assertEqual(media.progress, 599)

    def test_finished(self, *_):
        """A finish completes the book at full pages, and stays completed."""
        self.post(self.body(0.4))
        self.post(self.body(1, finished=True))
        media = self.media()
        self.assertEqual(media.status, Status.COMPLETED.value)
        self.assertEqual(media.progress, 600)
        self.assertIsNotNone(media.end_date)
        self.post(self.body(0.1))
        self.assertEqual(self.media().status, Status.COMPLETED.value)

    def test_unknown_book_is_manual(self, *_):
        """A book the catalogue lacks is tracked as a manual entry, once."""
        body = self.body(0.3, isbn=None, title="En helt ukendt dansk lydbog")
        body["book"]["id"] = "li_2"
        self.post(body)
        self.post(body)
        media = self.media()
        self.assertEqual(media.item.source, Sources.MANUAL.value)
        self.assertEqual(media.item.title, "En helt ukendt dansk lydbog")
        self.assertEqual(Item.objects.filter(source=Sources.MANUAL.value).count(), 1)

    def test_unknown_user(self, *_):
        """A reader without an account is acknowledged, not retried."""
        body = self.body()
        body["silo_username"] = "nobody"
        response = self.post(body)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["tracked"])
        self.assertFalse(Book.objects.exists())

    def test_username_fallback(self, *_):
        """An account without a Silo name matches by its own username."""
        other = get_user_model().objects.create_user(username="Mette", password="x")  # noqa: S106
        body = self.body()
        body["silo_username"] = "mette"
        self.post(body)
        self.assertTrue(Book.objects.filter(user=other).exists())

    def test_bad_body(self, *_):
        """Missing title or bad progress is a 400."""
        self.assertEqual(self.post({"silo_username": "alex"}).status_code, 400)
        body = self.body()
        body["progress"] = "lots"
        self.assertEqual(self.post(body).status_code, 400)

    def test_loose_name_match(self, *_):
        """'Alex Example' finds the account named alex-example."""
        other = get_user_model().objects.create_user(
            username="alex-example",
            password="x",  # noqa: S106
        )
        body = self.body()
        body["silo_username"] = "Alex Example"
        self.assertTrue(self.post(body).json()["tracked"])
        self.assertTrue(Book.objects.filter(user=other).exists())

    def test_ambiguous_loose_name(self, *_):
        """A loose name that fits two accounts is not guessed."""
        user_model = get_user_model()
        user_model.objects.create_user(username="ann-b", password="x")  # noqa: S106
        user_model.objects.create_user(username="annb", password="x")  # noqa: S106
        body = self.body()
        body["silo_username"] = "Ann B"
        self.assertFalse(self.post(body).json()["tracked"])


@override_settings(TRACKHYGGEREN_BOOK_SECRET=SECRET)
@patch("app.providers.services.get_media_metadata", side_effect=fake_metadata)
@patch("app.providers.services.search", side_effect=fake_search)
class BookPlanTests(TestCase):
    """Tests for POST /bridge/books/plan."""

    def setUp(self):
        """Create a user connected to Silo as 'Alex'."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alex_u", password="x")  # noqa: S106
        self.user.silo_username = "Alex"
        self.user.save()

    def post(self, *, planned=True, secret=SECRET):
        """Mark Goblet of Fire as wanted (or not) the way BookHyggeren does."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {secret}"} if secret else {}
        return self.client.post(
            reverse("book_bridge_plan"),
            data={
                "silo_username": "alex",
                "book": {
                    "title": "Harry Potter and the Goblet of Fire",
                    "author": "J.K. Rowling",
                },
                "planned": planned,
            },
            content_type="application/json",
            **headers,
        )

    def test_wrong_secret(self, *_):
        """Without the shared secret nothing happens."""
        self.assertEqual(self.post(secret="nope").status_code, 401)  # noqa: S106
        self.assertFalse(Book.objects.exists())

    def test_plan_and_unplan(self, *_):
        """A wanted book is Planned; taking it off removes the untouched plan."""
        r = self.post()
        self.assertEqual(r.json()["status"], Status.PLANNING.value)
        self.assertEqual(Book.objects.get(user=self.user).status, Status.PLANNING.value)
        self.post()  # idempotent
        self.assertEqual(Book.objects.filter(user=self.user).count(), 1)
        self.post(planned=False)
        self.assertFalse(Book.objects.filter(user=self.user).exists())

    def test_never_downgrades_a_started_book(self, *_):
        """A book already in progress stays in progress, planned or unplanned."""
        item = Item.objects.create(
            media_id="4242",
            source=Sources.HARDCOVER.value,
            media_type="book",
            title="Harry Potter and the Goblet of Fire",
        )
        Book.objects.create(
            user=self.user,
            item=item,
            status=Status.IN_PROGRESS.value,
            progress=120,
        )
        self.assertEqual(self.post().json()["status"], Status.IN_PROGRESS.value)
        self.post(planned=False)
        media = Book.objects.get(user=self.user)
        self.assertEqual(media.status, Status.IN_PROGRESS.value)


@override_settings(TRACKHYGGEREN_BOOK_SECRET=SECRET, SILO_URL="https://silo.example")
class SiloKeyTests(TestCase):
    """Tests for POST /bridge/books/silo-key."""

    def setUp(self):
        """Create a reader connected to Silo with a key and a profile."""
        from integrations.imports import helpers  # noqa: PLC0415

        cache.clear()
        self.user = get_user_model().objects.create_user(username="alex_u", password="x")  # noqa: S106
        self.user.silo_username = "Alex"
        self.user.silo_api_key = helpers.encrypt("sa_test_key")
        self.user.silo_profile_id = "p1"
        self.user.save()

    def post(self, name, secret=SECRET):
        """Ask for a reader's key the way BookHyggeren does."""
        return self.client.post(
            reverse("book_bridge_silo_key"),
            data={"silo_username": name},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )

    def test_own_key_for_the_matched_reader(self):
        """The reader's key and profile come back for their Silo name."""
        data = self.post("alex").json()
        self.assertEqual(
            data,
            {
                "connected": True,
                "silo_url": "https://silo.example",
                "api_key": "sa_test_key",
                "profile_id": "p1",
            },
        )

    def test_wrong_secret(self):
        """Without the shared secret nothing is given out."""
        self.assertEqual(self.post("alex", "nope").status_code, 401)

    @override_settings(TRACKHYGGEREN_BOOK_SECRET="")
    def test_hidden_without_secret(self):
        """The route does not exist while the secret is unset."""
        self.assertEqual(self.post("alex").status_code, 404)

    def test_unknown_or_unconnected_reader(self):
        """Readers without an account or a key get no key."""
        self.assertEqual(self.post("nobody").json(), {"connected": False})
        self.user.silo_api_key = ""
        self.user.save()
        self.assertEqual(self.post("alex").json(), {"connected": False})

    def test_refused_key_is_not_given_out(self):
        """A key Silo refused stays out until it changes."""
        with patch("integrations.silo_health.usable", return_value=[]):
            self.assertFalse(self.post("alex").json()["connected"])
