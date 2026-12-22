from unittest import mock

from django.test import SimpleTestCase

from integrations import catalog_build


class ColdCowatchTests(SimpleTestCase):
    """Titles nobody links to are placed on the co-watch map by their plots."""

    def _con(self, related):
        import duckdb
        import numpy as np

        rng = np.random.default_rng(3)
        con = duckdb.connect()
        con.execute(
            f"CREATE TABLE title_plot (idx INTEGER, v FLOAT[{catalog_build.PLOT_DIMS}])"
        )
        con.execute(
            f"CREATE TABLE title_cw (idx INTEGER, v FLOAT[{catalog_build.CW_DIMS}])"
        )
        mapping = rng.normal(size=(catalog_build.PLOT_DIMS, catalog_build.CW_DIMS))
        for idx in range(400):
            x = rng.normal(size=catalog_build.PLOT_DIMS)
            con.execute("INSERT INTO title_plot VALUES (?, ?)", [idx, x.tolist()])
            if idx < 300:  # the last hundred have no links
                y = x @ mapping if related else rng.normal(size=catalog_build.CW_DIMS)
                con.execute(
                    "INSERT INTO title_cw VALUES (?, ?)",
                    [idx, (y / np.linalg.norm(y)).tolist()],
                )
        return con

    def test_placed_by_plot_when_plots_say_where(self):
        con = self._con(related=True)
        with mock.patch.object(catalog_build, "COLD_MIN", 100):
            catalog_build._cold_cowatch(con)
        self.assertEqual(catalog_build.NOTES["cold"]["placed"], 100)
        self.assertGreater(catalog_build.NOTES["cold"]["held_out_fit"], 0.5)
        norm = con.execute(
            "SELECT max(sqrt(list_sum(list_transform(v, x -> x * x)))) FROM title_cw WHERE idx >= 300"
        ).fetchone()[0]
        self.assertAlmostEqual(norm, catalog_build.COLD_TRUST, places=3)

    def test_left_out_when_plots_say_nothing(self):
        con = self._con(related=False)
        with mock.patch.object(catalog_build, "COLD_MIN", 100):
            catalog_build._cold_cowatch(con)
        self.assertEqual(catalog_build.NOTES["cold"]["placed"], 0)
        self.assertEqual(
            con.execute("SELECT count(*) FROM title_cw").fetchone()[0], 300
        )
