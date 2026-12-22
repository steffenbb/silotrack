import tempfile

import numpy as np
from django.test import TestCase, override_settings

from app import discover, taste_model
from integrations import catalog_store, plots, tasks
from users.models import SiloTitle

# Two crowds of series that TMDB and Trakt link among themselves; MovieLens
# knows none of them (series), so only the co-watch map can place them
CROWD_A = range(1, 8)
CROWD_B = range(11, 18)


class CowatchTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(CATALOG_DIR=self.tmp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        for crowd in (CROWD_A, CROWD_B):
            for show in crowd:
                SiloTitle.objects.create(
                    content_id=f"s{show}",
                    media_type="tv",
                    tmdb_id=str(show),
                    title=f"Serie {show}",
                    image="x.jpg",
                    vote_count=500,
                    rating=7.0,
                    recommends=[f"tv:{other}" for other in crowd if other != show],
                )

    def test_series_are_placed_by_what_they_are_watched_with(self):
        self.assertEqual(plots.make_cowatch(), {"skipped": "no catalog yet"})
        catalog_store.build()
        found = (
            tasks.silo_cowatch_map()
        )  # makes the map, then the catalog again with it
        self.assertEqual(found["titles"], 14)
        store = catalog_store.get()
        self.assertEqual(store.rows("SELECT count(*) FROM c.title_cw")[0][0], 14)
        self.assertEqual(catalog_store.info()["cowatch"], 14)
        vectors = taste_model.plot_vectors(["s1", "s2", "s11"], table="title_cw")
        self.assertGreater(
            float(vectors["s1"] @ vectors["s2"]),
            float(vectors["s1"] @ vectors["s11"]) + 0.5,
        )
        # Liking three of crowd A: crowd A's others come closer than crowd B's
        watched = taste_model.rated_taste(
            [("s1", 1.0), ("s2", 1.0), ("s3", 1.0)], table="title_cw"
        )
        centre = np.asarray(watched["pos"][0])
        self.assertGreater(
            float(vectors["s2"] @ centre), float(vectors["s11"] @ centre)
        )
        self.assertEqual(
            taste_model.rated_taste([("s1", 1.0), ("s2", 1.0), ("s3", 1.0)]), {}
        )  # MovieLens: none

    def test_the_scores_use_it_where_movielens_has_nothing(self):
        catalog_store.build()
        tasks.silo_cowatch_map()
        store = catalog_store.get()
        ctx = discover.Context(user_id=990, stamp="t", table="scores_cw_test")
        ctx.signals = [("s1", 1.0), ("s2", 1.0), ("s3", 1.0)]
        ctx.watched = taste_model.rated_taste(ctx.signals, table="title_cw")
        ctx.taste = {"genre:drama": 1.0}
        store, table = discover.scores(ctx)
        rows = dict(
            store.rows(
                f"SELECT t.content_id, s.cf FROM {table} s JOIN c.titles t USING (idx) WHERE s.has_cf",
            ),
        )
        self.assertEqual(len(rows), 14)
        self.assertGreater(
            min(rows[f"s{n}"] for n in (4, 5, 6, 7)),
            max(rows[f"s{n}"] for n in CROWD_B),
        )

    def test_an_older_catalog_without_the_map_still_scores(self):
        catalog_store.build()
        store = catalog_store.get()
        self.assertTrue(
            catalog_store.has_table_in(store, "title_cw")
        )  # empty before the first map
        self.assertEqual(store.rows("SELECT count(*) FROM c.title_cw")[0][0], 0)
        self.assertNotIn("c.title_cw", discover.NO_ML_SQL)
