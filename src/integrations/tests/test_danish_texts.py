"""TMDB's Danish titles and plot texts: fetched with the details, shown on Danish pages."""

import tempfile
from pathlib import Path

import duckdb
from django.test import SimpleTestCase, TestCase
from django.utils import translation


class _Language:
    """Like translation.override, but leaves no language behind for the next test."""

    def __init__(self, language):
        self.language = language

    def __enter__(self):
        translation.activate(self.language)

    def __exit__(self, *args):
        translation.deactivate()


from app import views
from integrations import catalog_store, silo_catalog
from users.models import SiloTitle

TRANSLATIONS = {
    "translations": [
        {
            "iso_639_1": "de",
            "data": {"title": "Die Jagd", "overview": "Ein Lehrer ..."},
        },
        {
            "iso_639_1": "da",
            "data": {"title": "Jagten", "overview": " En lærer bliver anklaget. "},
        },
    ],
}


def _title(**changes):
    base = {
        "content_id": "c1",
        "media_type": "movie",
        "tmdb_id": "103663",
        "title_en": "The Hunt",
        "year": 2012,
        "genres": (),
        "keywords": (),
        "language": "da",
        "runtime": 115,
        "rating": 8.1,
        "content_rating": "",
        "added_at": None,
        "image": "",
        "backdrop": "",
        "vote_count": 5000,
        "popularity": 1.0,
        "collection_id": "",
        "collection_name": "",
        "countries": (),
        "directors": (),
        "cast": (),
        "overview_en": "A teacher is accused.",
        "title_da": "Jagten",
        "overview_da": "En lærer bliver anklaget.",
    }
    return silo_catalog.Title(**{**base, **changes})


class DanishTextTests(SimpleTestCase):
    def setUp(self):
        self.addCleanup(translation.deactivate)

    def test_the_danish_translation_is_picked_from_tmdb(self):
        self.assertEqual(
            silo_catalog._danish({"translations": TRANSLATIONS}, "movie"),
            {"title": "Jagten", "overview": "En lærer bliver anklaget."},
        )
        self.assertEqual(silo_catalog._danish({}, "tv"), {})

    def test_danish_pages_get_danish_texts_and_the_danish_title_only_for_danish_titles(
        self,
    ):
        film = _title()
        foreign = _title(
            language="en",
            title_en="Paddington",
            title_da="Paddington: Bjørnen",
            overview_da="En bjørn.",
        )
        with _Language("da"):
            self.assertEqual(
                (film.title, film.overview), ("Jagten", "En lærer bliver anklaget.")
            )
            self.assertEqual(
                (foreign.title, foreign.overview), ("Paddington", "En bjørn.")
            )
        with _Language("en"):
            self.assertEqual(
                (film.title, film.overview), ("The Hunt", "A teacher is accused.")
            )
        self.assertIn("the-hunt", film.url)

    def test_without_a_danish_text_the_english_one_is_shown(self):
        with _Language("da"):
            self.assertEqual(_title(overview_da="").overview, "A teacher is accused.")


class OldCatalogFileTests(TestCase):
    def test_a_file_built_before_the_danish_texts_still_reads(self):
        path = str(Path(tempfile.mkdtemp()) / "old.duckdb")
        db = duckdb.connect(path)
        db.execute(
            "CREATE TABLE titles (content_id VARCHAR, media_type VARCHAR, tmdb_id VARCHAR, title VARCHAR, year INTEGER,"
            " genres VARCHAR[], keywords VARCHAR[], language VARCHAR, runtime INTEGER, rating DOUBLE,"
            " content_rating VARCHAR, added_at TIMESTAMPTZ, image VARCHAR, backdrop VARCHAR, vote_count INTEGER,"
            " popularity DOUBLE, collection_id VARCHAR, collection_name VARCHAR, countries VARCHAR[],"
            ' directors VARCHAR[][], "cast" VARCHAR[][], overview VARCHAR)',
        )
        db.execute("CREATE TABLE visible (user_id INTEGER)")
        db.execute(
            "INSERT INTO titles VALUES ('c1', 'movie', '1', 'Old', 2000, [], [], 'en', 90, 7.0, '', NULL, '', '',"
            " 10, 1.0, '', '', [], [], [], 'Plot')",
        )
        db.close()
        store = catalog_store.Store(path, {"file": "old.duckdb"})
        self.assertFalse(store.has_danish)
        (title,) = store.titles("true")
        self.assertEqual(
            (title.title, title.overview, title.overview_da), ("Old", "Plot", "")
        )


class TitlePageTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.deactivate)

    def test_the_title_page_uses_the_danish_texts_on_danish_pages(self):
        SiloTitle.objects.create(
            content_id="c1",
            media_type="movie",
            tmdb_id="103663",
            title="The Hunt",
            original_language="da",
            title_da="Jagten",
            overview_da="En lærer bliver anklaget.",
        )
        metadata = {"title": "The Hunt", "synopsis": "A teacher is accused."}
        with _Language("da"):
            found = views._in_danish(metadata, "tmdb", "movie", 103663)
        self.assertEqual(
            (found["title"], found["synopsis"]), ("Jagten", "En lærer bliver anklaget.")
        )
        self.assertEqual(
            metadata["title"], "The Hunt"
        )  # the cached metadata is left as it was
        with _Language("en"):
            self.assertIs(views._in_danish(metadata, "tmdb", "movie", 103663), metadata)


class CachedTitleTests(SimpleTestCase):
    def test_a_title_cached_before_the_danish_fields_still_loads(self):
        import pickle

        title = _title()
        fields = list(silo_catalog.Title.__dataclass_fields__)
        old_state = [getattr(title, f) for f in fields[: fields.index("title_da")]]
        old = silo_catalog.Title.__new__(silo_catalog.Title)
        old.__setstate__(old_state)
        self.assertEqual(
            (old.title_en, old.title_da, old.overview_da), ("The Hunt", "", "")
        )
        self.assertEqual(pickle.loads(pickle.dumps(title)), title)  # noqa: S301 - our own object
