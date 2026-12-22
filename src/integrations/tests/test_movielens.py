import csv
import hashlib
import random
import tempfile
from pathlib import Path
from unittest import mock

import requests
from django.test import TestCase, override_settings

from app import taste_model
from integrations import catalog_store, movielens, movielens_build
from users.models import SiloTitle

# Films 1-3 are liked by one crowd, 4-6 by another; 7 is hardly rated (too few
# for factors), and 99 (newer than the data) is in Silo only
CROWD_A = (1, 2, 3)
CROWD_B = (4, 5, 6)


def write_csvs(folder):
    rng = random.Random(0)
    with open(folder / "ratings.csv", "w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["userId", "movieId", "rating", "timestamp"])
        for user in range(1, 61):
            liked, other = (CROWD_A, CROWD_B) if user % 2 else (CROWD_B, CROWD_A)
            for step, film in enumerate(liked):
                # Crowd A watches its films in order, two hours apart; crowd B types them in at once
                when = 1 + step * 7200 if user % 2 else 1
                out.writerow([user, film, rng.choice([4.5, 5.0]), when])
            for film in other:
                out.writerow([user, film, rng.choice([1.0, 1.5, 2.0]), 10**6])
            if user <= 6:
                out.writerow([user, 7, 4.0, 1])
    with open(folder / "links.csv", "w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["movieId", "imdbId", "tmdbId"])
        for film in (*CROWD_A, *CROWD_B, 7):
            out.writerow([film, f"00{film}", 100 + film])
        out.writerow([8, "008", ""])  # no TMDB id
    with open(folder / "tags.csv", "w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["userId", "movieId", "tag", "timestamp"])
        for user in range(1, 5):
            for film in CROWD_A:
                out.writerow([user, film, "Twist Ending", 1])
                out.writerow([user, film, "boring", 1])  # judges: dropped
                out.writerow([user, film, 'Rip Off of ""Spares""', 1])
            out.writerow([user, 1, "Mads Mikkelsen", 1])  # the actor: a term already


class BuildTests(TestCase):
    def test_neighbours_ratings_and_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_csvs(folder)
            info = movielens_build.build(str(folder), str(folder / "out.duckdb"))
            self.assertEqual(info["with_neighbours"], 6)  # 7 has too few ratings
            import duckdb

            con = duckdb.connect(str(folder / "out.duckdb"), read_only=True)
            near = dict(con.execute("SELECT tmdb, neighbours FROM films").fetchall())
            # Each film's nearest are its own crowd's
            self.assertEqual(set(near["101"][:2]), {"102", "103"})
            self.assertEqual(set(near["105"][:2]), {"104", "106"})
            self.assertEqual(near["107"], [])
            rating, votes = con.execute(
                "SELECT rating, votes FROM films WHERE tmdb = '107'"
            ).fetchone()
            self.assertEqual((round(rating, 1), votes), (8.0, 6))
            tags = dict(con.execute("SELECT tmdb, tags FROM films").fetchall())
            self.assertIn("twist ending", tags["101"])
            self.assertNotIn("boring", tags["101"])
            self.assertEqual(
                con.execute("SELECT count(*) FROM factors").fetchone()[0], 6
            )
            self.assertEqual(info["with_ease"], 6)  # 7 has too few ratings here too
            ease = dict(con.execute("SELECT tmdb, neighbours FROM ease").fetchall())
            self.assertEqual(
                set(ease["101"][:2]), {"102", "103"}
            )  # liked by the same crowd
            nexts = dict(con.execute("SELECT tmdb, nexts FROM next").fetchall())
            self.assertEqual(
                nexts["101"][0], "102"
            )  # what crowd A watched next, in its order
            self.assertEqual(nexts["102"][0], "103")
            self.assertNotIn("103", nexts)  # the last one: nothing after it
            self.assertNotIn("104", nexts)  # typed in at once: no order to learn


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FetchTests(TestCase):
    def test_mirror_when_grouplens_fails_and_checksums_count(self):
        files = {name: sha(name) for name in movielens.FILES}

        def fake_get(url, target):
            if "grouplens" in url:
                raise requests.ConnectionError("certificate")
            Path(target).write_text(Path(target).name)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(movielens, "_get", side_effect=fake_get),
        ):
            with mock.patch.dict(movielens.FILES, files):
                self.assertEqual(movielens.fetch(Path(tmp)), "mirror")
            with (
                mock.patch.dict(movielens.FILES, {**files, "tags.csv": sha("other")}),
                self.assertRaises(RuntimeError),
            ):
                movielens.fetch(Path(tmp))


class CatalogTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(CATALOG_DIR=self.tmp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        for film in (*CROWD_A, *CROWD_B, 7):
            SiloTitle.objects.create(
                content_id=f"m{film}",
                media_type="movie",
                tmdb_id=str(100 + film),
                title=f"Film {film}",
                image="x.jpg",
                vote_count=500,
                rating=6.0,
                cast=[["1", "Mads Mikkelsen"]] if film == 1 else [],
            )
        # Newer than MovieLens: TMDB links it to crowd A's films
        SiloTitle.objects.create(
            content_id="m99",
            media_type="movie",
            tmdb_id="199",
            title="Ny film",
            image="x.jpg",
            vote_count=500,
            rating=6.0,
            recommends=["movie:101", "movie:102", "movie:103"],
        )

    def build_with_movielens(self):
        work = Path(self.tmp.name) / "csv"
        work.mkdir()
        write_csvs(work)
        movielens_build.build(str(work), str(movielens.data_file()))
        catalog_store.build()

    def test_ease_neighbours_only_when_switched_on(self):
        self.build_with_movielens()
        plain = movielens.films()["101"][2]
        with mock.patch.object(movielens, "USE_EASE", True):
            switched = movielens.films()["101"][2]
        self.assertEqual(set(switched[:2]), {"102", "103"})
        self.assertEqual(set(plain[:2]), {"102", "103"})
        self.assertEqual(movielens.films()["107"][2], [])  # too few ratings either way

    def test_what_people_watched_next(self):
        self.build_with_movielens()
        found = taste_model.watched_next("m1")
        self.assertEqual(found[0], ("m2", 1.0))
        self.assertEqual(taste_model.watched_next("m4"), [])

    def test_without_movielens_nothing_changes(self):
        self.assertEqual(catalog_store.movielens_links({}), {})
        catalog_store.build()
        self.assertEqual(taste_model.linked("m1"), [])

    def test_links_quality_tags_and_newer_films(self):
        self.build_with_movielens()
        linked = [cid for cid, _ in taste_model.linked("m1")]
        self.assertEqual(set(linked[:2]), {"m2", "m3"})
        # The newer film is placed among crowd A: neighbours of its own, and among theirs
        self.assertTrue(
            {cid for cid, _ in taste_model.linked("m99")} >= {"m1", "m2", "m3"}
        )
        self.assertIn("m99", [cid for cid, _ in taste_model.linked("m2")])
        self.assertNotIn("m99", [cid for cid, _ in taste_model.linked("m5")])
        store = catalog_store.get()
        rows = dict(store.rows("SELECT content_id, quality FROM c.titles"))
        # Loved by MovieLens' people: above the same TMDB rating alone
        self.assertGreater(rows["m1"], rows["m99"])
        self.assertGreater(rows["m7"], rows["m99"])
        tags = dict(store.rows("SELECT content_id, ml_tags FROM c.titles"))
        self.assertIn("twist ending", tags["m1"])
        self.assertNotIn(
            "mads mikkelsen", tags["m1"]
        )  # the cast's names are terms already

    def test_rated_like_you(self):
        self.build_with_movielens()
        store = catalog_store.get()
        self.assertEqual(
            store.rows("SELECT count(*) FROM c.title_ml")[0][0], 7
        )  # 1-6, and 99 placed among them
        self.assertEqual(
            taste_model.rated_taste([("m1", 1.0), ("m2", 1.0)]), {}
        )  # too few to tell
        found = taste_model.rated_taste(
            [("m1", 1.0), ("m2", 1.0), ("m3", 0.8), ("m5", -1.0), ("m6", -1.0)]
        )
        import numpy as np

        vectors = taste_model.plot_vectors(["m99", "m4"], table="title_ml")
        centre = np.asarray(found["pos"][0])
        # The newer film sits with crowd A, whom this user loves; crowd B's film does not
        self.assertGreater(
            float(vectors["m99"] @ centre), float(vectors["m4"] @ centre)
        )
        self.assertIn("neg", found)

    def test_title_pages_show_the_other_ratings(self):
        from app import views

        SiloTitle.objects.filter(content_id="m1").update(
            trakt_rating=8.04, trakt_votes=1200
        )
        SiloTitle.objects.filter(content_id="m2").update(
            trakt_rating=9.0, trakt_votes=3
        )  # too few votes
        self.build_with_movielens()
        found = views._other_scores("movie", "101")
        self.assertEqual(
            next((f["source"], f["score"], f["count"]) for f in found),
            ("Trakt", 8.0, 1200),
        )
        self.assertEqual(found[1]["source"], "MovieLens")
        self.assertEqual(
            [f["source"] for f in views._other_scores("movie", "102")], ["MovieLens"]
        )
        self.assertEqual(views._other_scores("movie", "199"), [])
