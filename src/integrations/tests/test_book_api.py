from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from app.models import (
    Adaptation,
    Book,
    BookAuthor,
    BookLink,
    BookReader,
    FollowedPerson,
    Status,
)
from friends.models import Friendship, Recommendation
from integrations import adaptations
from integrations.tests.test_book_bridge import SECRET, fake_metadata, fake_search

AUTH = {"HTTP_AUTHORIZATION": f"Bearer {SECRET}"}
GOBLET = {
    "id": "eb-1",
    "title": "Harry Potter and the Goblet of Fire",
    "author": "J.K. Rowling",
    "isbn": "9781781102480",
}


@override_settings(SILOTRACK_BOOK_SECRET=SECRET, SITE_URL="https://tracker.example")
@patch("app.providers.services.get_media_metadata", side_effect=fake_metadata)
@patch("app.providers.services.search", side_effect=fake_search)
@patch("users.push.notify")
class BookApiTests(TestCase):
    """The endpoints SiloBooks reads and writes besides progress."""

    def setUp(self):
        """Two friends, both on Silo; only Anna has used the book app."""
        cache.clear()
        users = get_user_model()
        self.me = users.objects.create_user(
            username="alex_u", password="x", silo_username="Alex"
        )
        self.anna = users.objects.create_user(
            username="anna", password="x", silo_username="Anna"
        )
        self.bo = users.objects.create_user(
            username="bo", password="x", silo_username="Bo"
        )
        Friendship.objects.create(
            from_user=self.me, to_user=self.anna, status=Friendship.Status.ACCEPTED
        )
        Friendship.objects.create(
            from_user=self.bo, to_user=self.me, status=Friendship.Status.ACCEPTED
        )
        BookReader.objects.create(user=self.anna, last_seen="2026-12-01T10:00Z")

    def get(self, name, **params):
        return self.client.get(reverse(name), params, **AUTH)

    def post(self, path, body):
        return self.client.post(
            path, data=body, content_type="application/json", **AUTH
        )

    def progress(self, user="alex", **extra):
        return self.post(
            reverse("book_bridge_progress"),
            {"silo_username": user, "book": GOBLET, "progress": 0.5, **extra},
        )

    def test_needs_the_secret(self, *_):
        """Without the bearer token nothing is answered."""
        self.assertEqual(
            self.client.get(reverse("book_api_friends"), {"user": "alex"}).status_code,
            401,
        )

    def test_friends_with_book_app(self, *_):
        """Accepted friends both ways, and who has the book app."""
        found = {
            f["name"]: f
            for f in self.get("book_api_friends", user="alex").json()["friends"]
        }
        self.assertEqual(set(found), {"anna", "bo"})
        self.assertTrue(found["anna"]["has_book_app"])
        self.assertFalse(found["bo"]["has_book_app"])
        # Asking marks the reader as a book app user
        self.assertTrue(BookReader.objects.filter(user=self.me).exists())

    def test_recommend_then_read_and_dismiss(self, *_):
        """A recommendation lands on the same item as progress, once, and can be dismissed."""
        body = {
            "silo_username": "alex",
            "to_user_id": self.anna.id,
            "book": GOBLET,
            "note": "Læs den!",
        }
        self.assertEqual(
            self.post(reverse("book_api_recommend"), body).status_code, 200
        )
        self.assertEqual(
            self.post(reverse("book_api_recommend"), body).status_code, 409
        )
        rec = Recommendation.objects.get()
        self.assertEqual(rec.item.source, "hardcover")
        self.assertEqual(BookLink.objects.get(book_id="eb-1").item, rec.item)

        items = self.get("book_api_recommendations", user="anna").json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["book"]["id"], "eb-1")
        self.assertEqual(items[0]["from"]["name"], "alex_u")
        self.assertEqual(items[0]["note"], "Læs den!")

        path = reverse("book_api_dismiss", args=[rec.id])
        self.assertEqual(
            self.post(path, {"silo_username": "anna"}).json(), {"ok": True}
        )
        self.assertEqual(
            self.get("book_api_recommendations", user="anna").json()["items"], []
        )

    def test_recommend_only_to_friends(self, *_):
        """A stranger cannot be sent a book."""
        stranger = get_user_model().objects.create_user(username="x", password="x")
        body = {"silo_username": "alex", "to_user_id": stranger.id, "book": GOBLET}
        self.assertEqual(
            self.post(reverse("book_api_recommend"), body).status_code, 403
        )

    def test_rating_with_progress_and_friends_scores(self, *_):
        """A rating lands on the book; friends who share see each other's scores."""
        self.assertEqual(self.progress(rating=8.5).status_code, 200)
        self.assertEqual(float(Book.objects.get(user=self.me).score), 8.5)
        self.progress(user="anna", rating=7)
        # null leaves the score as it was
        self.progress(rating=None)
        self.assertEqual(float(Book.objects.get(user=self.me).score), 8.5)

        found = self.get(
            "book_api_ratings", user="alex", book_ids="eb-1,unknown"
        ).json()["ratings"]
        self.assertEqual(found["eb-1"]["mine"], 8.5)
        self.assertEqual(found["eb-1"]["friends"], [{"name": "anna", "score": 7.0}])
        self.assertEqual(found["unknown"], {"mine": None, "friends": []})

    def test_finished_includes_books_from_before(self, *_):
        """Completed books, also those not from the book app, with the app's id when known."""
        self.progress(finished=True)
        old = Book.objects.get(user=self.me)
        Book.objects.create(
            user=self.me,
            item=_manual_item("Gammel bog"),
            status=Status.COMPLETED.value,
            progress=0,
        )
        items = {
            i["title"]: i
            for i in self.get("book_api_finished", user="alex").json()["items"]
        }
        self.assertEqual(items[old.item.title]["book_id"], "eb-1")
        self.assertEqual(items[old.item.title]["author"], "J.K. Rowling")
        self.assertIsNone(items["Gammel bog"]["book_id"])
        self.assertIsInstance(items["Gammel bog"]["finished_at"], int)

    def test_adaptations_pages(self, *_):
        """Rows come out oldest change first, in pages."""
        for n in range(3):
            Adaptation.objects.create(
                work_key=f"w{n}",
                tmdb_id=str(100 + n),
                kind="movie",
                title=f"T{n}",
                confidence=0.9,
                source="wikidata",
            )
        with patch("integrations.adaptations.in_silo", return_value={("101", "movie")}):
            first = self.get("book_api_adaptations", since=0, limit=2).json()
            self.assertEqual([r["work_key"] for r in first["rows"]], ["w0", "w1"])
            self.assertTrue(first["rows"][1]["in_silo"])
            self.assertTrue(
                first["rows"][0]["url"].startswith("https://tracker.example/")
            )
            self.assertIsNotNone(first["next_since"])
            rest = self.get(
                "book_api_adaptations", since=first["next_since"], limit=2
            ).json()
        self.assertEqual([r["work_key"] for r in rest["rows"]], ["w2"])
        self.assertIsNone(rest["next_since"])

    def test_people(self, *_):
        """Follows, whether active, and authors with a TMDB page."""
        FollowedPerson.objects.create(
            user=self.me,
            person_id="525",
            name="Christopher Nolan",
            department="Directing",
        )
        BookAuthor.objects.create(
            tmdb_id="1553880", name="L. J. Smith", wikidata="Q233424"
        )
        self.assertEqual(
            self.get("book_api_people_active", user="alex").json()["follows"], 1
        )
        people = self.get("book_api_people_follows", user="alex").json()["people"]
        self.assertEqual(people[0]["tmdb_id"], "525")
        self.assertTrue(people[0]["url"].endswith("/person/525"))
        authors = self.get("book_api_people_authors").json()["people"]
        self.assertEqual(authors[0]["wikidata"], "Q233424")
        unknown = self.get("book_api_people_active", user="nobody").json()
        self.assertFalse(unknown["active"])


def _manual_item(title):
    from app.models import Item

    return Item.objects.create(
        media_id=title, source="manual", media_type="book", title=title, image=""
    )


class AdaptationMatchTests(TestCase):
    """Matching Wikidata's works to the book app's."""

    WORKS = [
        {
            "work_key": "OL82563W",
            "title": "Harry Potter and the Philosopher's Stone",
            "author": "J. K. Rowling",
        },
        {
            "work_key": "w-girl",
            "title": "Pigen med dragetatoveringen",
            "author": "Stieg Larsson",
        },
        {"work_key": "w-it", "title": "It", "author": "Stephen King"},
        {"work_key": "w-it2", "title": "It", "author": "Someone Else"},
    ]

    def test_openlibrary_title_author_and_title_only(self):
        """The OpenLibrary id is surest; then title and surname; a shared title alone is not enough."""
        index = adaptations.WorkIndex(self.WORKS)
        work, conf = index.match(
            {"Harry Potter and the Sorcerer's Stone"}, {"OL82563W"}, ["J. K. Rowling"]
        )
        self.assertEqual(
            (work["work_key"], conf), ("OL82563W", adaptations.CONF_OPENLIBRARY)
        )
        work, conf = index.match(
            {"The Girl with the Dragon Tattoo", "Pigen med dragetatoveringen"},
            set(),
            ["Stieg Larsson"],
        )
        self.assertEqual(
            (work["work_key"], conf), ("w-girl", adaptations.CONF_TITLE_AUTHOR)
        )
        work, conf = index.match({"It"}, set(), ["Stephen King"])
        self.assertEqual(work["work_key"], "w-it")
        work, conf = index.match({"It"}, set(), ["Nobody"])
        self.assertIsNone(work)

    @patch("integrations.adaptations._catalog_rows")
    def test_keyword_match_needs_the_whole_title(self, rows):
        """A book with a subtitle is not taken for a film of the short title."""
        rows.return_value = [
            ("5919", "tv", "Privileged", None, 2008),
            ("77", "movie", "Pigen med dragetatoveringen", None, 2009),
        ]
        works = [
            *self.WORKS,
            {
                "work_key": "w-priv",
                "title": "Privileged: A Forbidden MM Romance",
                "author": "X",
            },
        ]
        found = adaptations.keyword_candidates(adaptations.WorkIndex(works))
        self.assertNotIn(("5919", "tv"), found)
        self.assertEqual(found[("77", "movie")][0]["work_key"], "w-girl")
        self.assertEqual(found[("77", "movie")][1], adaptations.CONF_KEYWORD)

    def test_norm(self):
        """Articles, accents and subtitles do not count."""
        self.assertEqual(
            adaptations.norm("The Hobbit: or There and Back Again"), "hobbit"
        )
        self.assertEqual(
            adaptations.norm("Den Grimme Ælling"), adaptations.norm("grimme aelling")
        )

    @patch(
        "integrations.adaptations.film_info",
        return_value={("movie", "1"): ("Harry Potter og De Vises Sten", 2001)},
    )
    @patch("integrations.adaptations._silo_titles", return_value={})
    @patch("integrations.adaptations.keyword_candidates", return_value={})
    @patch(
        "integrations.adaptations._poster",
        return_value=("https://img/p.jpg", None, None),
    )
    @patch("integrations.adaptations.book_works", return_value=WORKS)
    def test_rebuild_keeps_and_removes(self, *_):
        """Rows found are made; rows no longer found go; authors with a TMDB id are kept."""
        Adaptation.objects.create(
            work_key="gone",
            tmdb_id="9",
            kind="tv",
            title="Old",
            confidence=0.9,
            source="wikidata",
        )
        pairs = [("movie", "1", "Q1", "A1")]
        works = {
            "Q1": {
                "titles": {"Harry Potter and the Philosopher's Stone"},
                "olw": set(),
                "year": 1997,
            }
        }
        authors = {
            "A1": {"names": ["J. K. Rowling"], "tmdb": "10966", "ol": "OL23919A"}
        }
        with patch(
            "integrations.adaptations.wikidata", return_value=(pairs, works, authors)
        ):
            summary = adaptations.rebuild()
        self.assertEqual(summary["new"], 1)
        self.assertEqual(summary["removed"], 1)
        row = Adaptation.objects.get()
        self.assertEqual(
            (row.work_key, row.title, row.poster),
            ("OL82563W", "Harry Potter og De Vises Sten", "https://img/p.jpg"),
        )
        self.assertEqual(BookAuthor.objects.get().tmdb_id, "10966")
