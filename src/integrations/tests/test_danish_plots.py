from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from app import impressions
from integrations import danish_plots, workers_ai
from users.models import SiloTitle

PLOT = "A retired detective returns to the small town where his sister vanished thirty years ago."


def make(cid, popularity, **extra):
    fields = {"overview": PLOT, **extra}
    return SiloTitle.objects.create(
        content_id=cid,
        media_type="movie",
        tmdb_id=cid,
        title=f"Film {cid}",
        image="x.jpg",
        popularity=popularity,
        **fields,
    )


class DanishPlotTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        env = mock.patch.dict("os.environ", {"WORKER_ID": "acct", "WORKER_API": "tok"})
        env.start()
        self.addCleanup(env.stop)

    def fake_ask(self, _model, _system, text, **_kw):
        workers_ai.count(
            15 + 500
        )  # other jobs asking meanwhile don't count against its share
        return f"En dansk tekst om: {text[:30]}", {"neurons": 15}

    def test_shown_titles_first_then_known_and_tmdb_wins(self):
        make("a", 1.0)  # little known, but shown on Opdag
        make("b", 90.0)
        make("c", 50.0, overview_da="TMDB's danske tekst")  # has one already
        make("d", 80.0, original_language="da")  # Danish: TMDB's own text comes
        make("e", 70.0, overview="Too short")
        user = get_user_model().objects.create_user(username="seer", password="x")
        impressions.record(user, ["a"], "slot1")
        self.assertEqual(danish_plots.candidates(10), ["a", "b"])
        with mock.patch.object(workers_ai, "ask", side_effect=self.fake_ask):
            found = danish_plots.tick()
        self.assertEqual(found["done"], 2)
        self.assertTrue(
            SiloTitle.objects.get(content_id="a").overview_ai.startswith(
                "En dansk tekst"
            )
        )
        self.assertEqual(SiloTitle.objects.get(content_id="c").overview_ai, "")
        self.assertEqual(
            danish_plots.candidates(10), []
        )  # done ones are not asked again

    def test_the_day_share_stops_it(self):
        for n in range(5):
            make(f"t{n}", float(n))
        with (
            mock.patch.object(workers_ai, "ask", side_effect=self.fake_ask),
            mock.patch.object(danish_plots, "DAILY_NEURONS", 30),
        ):
            found = danish_plots.tick()
        self.assertEqual(found["done"], 2)
        self.assertIn("share", found["stopped"])

    def test_an_echo_is_not_kept(self):
        make("x", 5.0)
        with mock.patch.object(workers_ai, "ask", return_value=(PLOT, {})):
            self.assertEqual(danish_plots.tick()["done"], 0)
        self.assertEqual(SiloTitle.objects.get(content_id="x").overview_ai, "")

    def test_the_catalog_and_title_pages_use_it(self):
        from integrations import catalog_store

        make("m1", 5.0, overview_ai="En dansk handling, skrevet af os.")
        with self.settings(
            CATALOG_DIR=self.enterContext(__import__("tempfile").TemporaryDirectory())
        ):
            catalog_store.build()
            store = catalog_store.get()
            self.assertEqual(
                store.rows("SELECT overview_da FROM c.titles WHERE content_id = 'm1'")[
                    0
                ][0],
                "En dansk handling, skrevet af os.",
            )
