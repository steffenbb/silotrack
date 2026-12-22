"""Cloudflare Workers AI: the daily budget, the fallbacks, tags and mood search."""

import json
import tempfile
import threading
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

import duckdb
import numpy as np
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from app import mood_search
from integrations import (
    catalog_build,
    catalog_store,
    local_llm,
    plot_build,
    tags,
    workers_ai,
)
from integrations.tests.test_plot_build import _Fake


class _Server:
    def start(self, test):
        _Fake.calls = []
        _Fake.gateways = []
        _Fake.limit = None
        self.server = HTTPServer(("127.0.0.1", 0), _Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_port}/{{account}}/{{model}}"
        for patch in (
            mock.patch.object(workers_ai, "API", url),
            mock.patch.object(plot_build, "API", url),
            mock.patch.dict("os.environ", {"WORKER_ID": "acct", "WORKER_API": "tok"}),
        ):
            patch.start()
            test.addCleanup(patch.stop)
        test.addCleanup(self.server.shutdown)
        test.port = self.server.server_port


class BudgetTests(TestCase):
    def setUp(self):
        cache.clear()
        _Server().start(self)

    def test_a_search_is_asked_once_and_counted(self):
        first = workers_ai.embed_query("noget hyggeligt med hunde")
        again = workers_ai.embed_query("Noget  hyggeligt med hunde")
        self.assertEqual(first, again)
        self.assertEqual(len(_Fake.calls), 1)
        self.assertGreater(workers_ai.used(), 0)

    def test_out_of_allowance_stops_everything_until_the_reset(self):
        _Fake.limit = 0
        with self.assertRaises(workers_ai.Unavailable):
            workers_ai.embed_query("rumrejser")
        self.assertTrue(workers_ai.out_until())
        self.assertFalse(workers_ai.can_ask())
        self.assertEqual(workers_ai.background_left(), 0)
        with self.assertRaises(workers_ai.Unavailable):
            workers_ai.embed_query("noget andet")
        self.assertEqual(len(_Fake.calls), 1)  # not asked again
        self.assertTrue(workers_ai.state()["fallback"])

    def test_out_of_allowance_the_model_on_this_server_answers(self):
        from integrations import local_embed

        _Fake.limit = 0
        here = [0.5] * plot_build.FULL
        with mock.patch.object(
            local_embed, "embed", side_effect=lambda texts: [here for _t in texts]
        ) as local:
            self.assertEqual(
                workers_ai.embed_query("rumrejser"), here
            )  # Cloudflare said no: here instead
            self.assertEqual(
                workers_ai.embed_query("noget andet"), here
            )  # straight here until the reset
            self.assertEqual(workers_ai.embed_many(["a", "b"]), [here, here])
        self.assertEqual(len(_Fake.calls), 1)
        self.assertEqual(local.call_count, 3)
        self.assertEqual(workers_ai.state()["local_today"], 4)
        used = workers_ai.used()
        self.assertEqual(
            workers_ai.embed_query("rumrejser"), here
        )  # kept like any search
        self.assertEqual(workers_ai.used(), used)

    def test_the_weights_file_cannot_run_code(self):
        import io
        import pickle

        from integrations import local_embed

        class Evil:
            def __reduce__(self):
                return (print, ("ran",))

        with self.assertRaises(pickle.UnpicklingError):
            local_embed._StateDict(io.BytesIO(pickle.dumps(Evil()))).load()
        self.assertFalse(
            local_embed.ready()
        )  # not in the test folder: searches fall back to words

    def test_a_refusal_is_kept_and_an_answer_an_hour_later_lifts_it(self):
        _Fake.limit = 0
        with self.assertRaises(workers_ai.Unavailable):
            workers_ai.embed_query("rumrejser")
        self.assertTrue(workers_ai.out_until())
        self.assertTrue(workers_ai.state()["out_text"])
        self.assertFalse(workers_ai.probe())  # still refused
        self.assertFalse(workers_ai.probe())  # not asked again within the hour
        _Fake.limit = None
        cache.delete(workers_ai.PROBE_KEY)  # an hour later
        self.assertTrue(workers_ai.probe())
        self.assertFalse(workers_ai.out_until())
        self.assertEqual(workers_ai.state()["out_text"], "")

    def test_calls_go_through_the_gateway_and_searches_are_not_logged(self):
        workers_ai.embed_query("rumrejser")
        self.assertEqual(_Fake.gateways, ["default"])
        self.assertEqual(workers_ai.state()["gateway"], "default")
        with mock.patch.dict("os.environ", {"WORKER_GATEWAY": "off"}):
            workers_ai.embed_query("noget helt andet")
        self.assertEqual(_Fake.gateways, ["default", ""])
        headers = workers_ai.gateway_headers("default", "search", keep_text=False)
        self.assertEqual(headers["cf-aig-collect-log-payload"], "false")
        self.assertEqual(json.loads(headers["cf-aig-metadata"]), {"feature": "search"})

    def test_a_refusing_gateway_is_set_aside_and_the_answer_still_comes(self):
        self.enterContext(mock.patch.object(_Fake, "refuse_gateway", True))
        self.assertEqual(len(workers_ai.embed_query("rumrejser")), plot_build.FULL)
        self.assertEqual(_Fake.gateways, ["default", ""])
        self.assertEqual(workers_ai.gateway(), "")
        self.assertIn("401", workers_ai.state()["gateway_error"])
        workers_ai.embed_query("noget andet")
        self.assertEqual(
            _Fake.gateways, ["default", "", ""]
        )  # straight there for the hour
        self.assertFalse(workers_ai.out_until())

    def test_a_plot_run_goes_direct_when_the_gateway_refuses(self):
        self.enterContext(mock.patch.object(_Fake, "refuse_gateway", True))
        with mock.patch.dict(plot_build.GATEWAY, {"name": "default"}):
            found = plot_build._post(
                f"http://127.0.0.1:{self.port}/a/m", "tok", ["a", "b"]
            )
            self.assertEqual(plot_build.GATEWAY["name"], "")
        self.assertEqual(found.shape, (2, plot_build.FULL))
        self.assertEqual(_Fake.gateways, ["default", ""])

    def test_background_work_leaves_room_for_searches(self):
        with mock.patch.dict(
            "os.environ", {"WORKER_DAILY_NEURONS": "100", "WORKER_MONTHLY_USD": "0"}
        ):
            workers_ai.count(86)
            self.assertEqual(workers_ai.background_left(), 0)
            with self.assertRaises(workers_ai.Unavailable):
                workers_ai.embed_many(["a tag"])
            self.assertTrue(workers_ai.can_ask())  # searches still may
            workers_ai.count(20)
            self.assertFalse(workers_ai.can_ask())

    def test_past_the_included_neurons_the_month_pays_within_its_cap(self):
        # 100 a day included; $0.0011 a month = 100 neurons past them
        with (
            mock.patch.dict(
                "os.environ",
                {"WORKER_DAILY_NEURONS": "100", "WORKER_MONTHLY_USD": "0.0011"},
            ),
            mock.patch.object(workers_ai, "UNCOUNTED_USD", {}),
        ):
            workers_ai.count(80)
            self.assertEqual(workers_ai.extra_used(), 0)
            self.assertAlmostEqual(
                workers_ai.background_left(), 85 - 80 + 90
            )  # the pool less its search reserve
            workers_ai.count(70)  # 50 past the included
            self.assertAlmostEqual(workers_ai.extra_used(), 50)
            self.assertAlmostEqual(workers_ai.background_left(), 40)
            self.assertTrue(workers_ai.can_ask())
            workers_ai.count(45)
            self.assertEqual(
                workers_ai.background_left(), 0
            )  # the reserve is for searches
            self.assertTrue(workers_ai.can_ask())
            workers_ai.count(10)
            self.assertFalse(workers_ai.can_ask())  # the month's money is spent
            self.assertAlmostEqual(workers_ai.daily_neurons(), 205)

    def test_not_set_up_means_no_calls(self):
        with mock.patch.dict("os.environ", {"WORKER_ID": "", "WORKER_API": ""}):
            self.assertFalse(workers_ai.can_ask())
            with self.assertRaises(workers_ai.Unavailable):
                workers_ai.embed_query("hund")
        self.assertEqual(_Fake.calls, [])


class PlotBudgetTests(SimpleTestCase):
    def setUp(self):
        _Server().start(self)
        self.dir = Path(tempfile.mkdtemp())

    def test_a_run_stops_at_its_share_and_publishes_the_shortening(self):
        texts = self.dir / "texts.ndjson"
        with texts.open("w") as out:
            for i in range(400):
                out.write(
                    json.dumps(
                        {"c": f"movie:{i}", "h": str(i), "t": f"Title {i}. A plot {i}"}
                    )
                    + "\n"
                )
        with mock.patch.object(plot_build, "BATCH", 10):
            result = plot_build.run(
                "@cf/baai/bge-m3",
                str(texts),
                str(self.dir / "w.duckdb"),
                str(self.dir / "p.duckdb"),
                60,
                2000,
            )
        self.assertEqual(result["stopped"], "budget")
        self.assertLess(result["embedded"], 400)
        self.assertGreaterEqual(result["chars"], 2000)
        con = duckdb.connect(str(self.dir / "p.duckdb"), read_only=True)
        self.assertEqual(con.execute("SELECT count(*) FROM shorten").fetchone()[0], 1)
        con.close()


def _catalog(count=200):
    """A small catalog: titles, plots and an exact shortening (the first 128 of 1024 numbers)."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, keywords VARCHAR[], ml_tags VARCHAR[], "
        "trakt_genres VARCHAR[])",
    )
    con.executemany(
        "INSERT INTO titles VALUES (?, ?, [], [], [])",
        [(i, f"movie:{i}") for i in range(count)],
    )
    con.execute(
        f"CREATE TABLE title_plot (idx INTEGER, v FLOAT[{catalog_build.PLOT_DIMS}])"
    )
    rng = np.random.default_rng(3)
    vectors = rng.normal(size=(count, catalog_build.PLOT_DIMS))
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    con.executemany(
        "INSERT INTO title_plot VALUES (?, ?)",
        [(i, v.tolist()) for i, v in enumerate(vectors)],
    )
    con.execute(
        "CREATE TABLE plot_shorten (fitted INTEGER, mean BLOB, components BLOB)"
    )
    components = np.zeros((1024, catalog_build.PLOT_DIMS), dtype=np.float32)
    components[: catalog_build.PLOT_DIMS] = np.eye(catalog_build.PLOT_DIMS)
    con.execute(
        "INSERT INTO plot_shorten VALUES (?, ?, ?)",
        [count, np.zeros(1024, dtype=np.float32).tobytes(), components.tobytes()],
    )
    return con, vectors


class TagBuildTests(SimpleTestCase):
    def test_the_title_closest_to_a_tag_gets_it_and_a_check_can_say_no(self):
        con, vectors = _catalog()
        folder = Path(tempfile.mkdtemp())
        full = np.zeros(1024)
        full[: catalog_build.PLOT_DIMS] = vectors[7] + vectors[9] * 0.9
        (folder / "tags.json").write_text(
            json.dumps({"tags": {"hyggelig": {"v": full.tolist(), "z": 2.0}}})
        )
        (folder / "checks.json").write_text(
            json.dumps({"movie:9": {"hyggelig": False}})
        )
        catalog_build._tags(con, str(folder / "tags.json"), str(folder / "checks.json"))
        kept = {
            row[0]
            for row in con.execute("SELECT idx FROM title_tags WHERE keep").fetchall()
        }
        self.assertIn(7, kept)
        self.assertNotIn(9, kept)  # the language model said no
        checked = con.execute(
            "SELECT idx, keep, checked FROM title_tags WHERE idx = 9"
        ).fetchone()
        self.assertEqual(checked, (9, False, True))
        self.assertLess(len(kept), 20)  # only titles well above the average

    def test_other_evidence_tags_titles_the_plot_alone_does_not(self):
        con, vectors = _catalog()
        folder = Path(tempfile.mkdtemp())
        full = np.zeros(1024)
        full[: catalog_build.PLOT_DIMS] = vectors[7]
        (folder / "tags.json").write_text(
            json.dumps({"tags": {"jul": {"v": full.tolist(), "z": 2.0}}})
        )
        # 20: a TMDB keyword and Trakt's genre; 21: one MovieLens tag but a plot far from it; 22: one keyword
        # and a plot leaning toward it; 23: nothing
        con.execute(
            "UPDATE titles SET keywords = ['Christmas'], trakt_genres = ['holiday'] WHERE idx = 20"
        )
        con.execute("UPDATE titles SET ml_tags = ['christmas'] WHERE idx = 21")
        con.execute("UPDATE titles SET keywords = ['christmas'] WHERE idx = 22")
        lean = vectors[22] + vectors[7] * 0.5
        con.execute(
            "UPDATE title_plot SET v = ? WHERE idx = 22",
            [(lean / np.linalg.norm(lean)).tolist()],
        )
        far = vectors[21] - vectors[7] * 0.8
        con.execute(
            "UPDATE title_plot SET v = ? WHERE idx = 21",
            [(far / np.linalg.norm(far)).tolist()],
        )
        con.execute(
            "DELETE FROM title_plot WHERE idx = 24"
        )  # no plot: one piece of evidence does
        con.execute("UPDATE titles SET ml_tags = ['santa claus'] WHERE idx = 24")
        evidence = {"jul": ["christmas", "trakt:holiday", "santa claus"]}
        catalog_build._tags(con, str(folder / "tags.json"), None, evidence)
        kept = {
            row[0]
            for row in con.execute("SELECT idx FROM title_tags WHERE keep").fetchall()
        }
        self.assertIn(7, kept)  # the plot alone
        self.assertIn(20, kept)  # two pieces
        self.assertNotIn(21, kept)  # one piece against the plot
        self.assertIn(22, kept)  # one piece with the plot
        self.assertIn(24, kept)
        self.assertNotIn(23, kept)
        # Without any plot vectors, the evidence alone
        con2, _v = _catalog()
        con2.execute("UPDATE titles SET keywords = ['christmas'] WHERE idx = 5")
        catalog_build._tags(con2, None, None, evidence)
        self.assertEqual(
            con2.execute("SELECT idx FROM title_tags WHERE keep").fetchall(), [(5,)]
        )

    def test_no_vectors_no_tags(self):
        con, _vectors = _catalog()
        catalog_build._tags(con, None, None)
        self.assertEqual(
            con.execute("SELECT count(*) FROM title_tags").fetchone()[0], 0
        )


class TagRuleTests(TestCase):
    def test_without_tags_a_chip_uses_its_rule(self):
        with mock.patch.object(tags, "available", return_value=False):
            self.assertEqual(tags.where("uhygge"), tags.TAGS["uhygge"]["fallback"])
        with mock.patch.object(tags, "available", return_value=True):
            self.assertIn("c.title_tags", tags.where("uhygge"))

    def test_the_language_model_answer_is_read(self):
        with mock.patch.object(
            workers_ai, "chat", return_value='Sure: {"hyggelig": true, "moerk": false}'
        ):
            self.assertEqual(
                tags._ask(
                    "Paddington", 2014, "A bear in London.", ["hyggelig", "moerk"]
                ),
                {"hyggelig": True, "moerk": False},
            )
        with mock.patch.object(workers_ai, "chat", return_value="I can't tell"):
            self.assertIsNone(tags._ask("X", None, "", ["hyggelig"]))


class LocalTagCheckTests(TestCase):
    def setUp(self):
        cache.clear()
        folder = tempfile.mkdtemp()
        patch = mock.patch.object(tags, "_folder", return_value=Path(folder))
        patch.start()
        self.addCleanup(patch.stop)
        self.store = mock.Mock()
        self.store.rows.return_value = [
            ("movie:1", "Paddington", 2014, "A bear in London.", ["family"], "dyr"),
            ("movie:1", "Paddington", 2014, "A bear in London.", ["family"], "jul"),
        ]

    def _run(self, chat, *, cloudflare=False):
        import contextlib

        @contextlib.contextmanager
        def loaded():
            yield chat

        with (
            mock.patch.object(catalog_store, "get", return_value=self.store),
            mock.patch.object(catalog_store, "info", return_value={}),
            mock.patch.object(tags, "available", return_value=True),
            mock.patch.object(
                workers_ai,
                "background_left",
                return_value=5000 if cloudflare else False,
            ),
            mock.patch.object(workers_ai, "chat", chat or mock.Mock()),
            mock.patch.object(local_llm, "loaded", loaded),
            mock.patch.object(tags, "_review", return_value=0),
        ):
            return tags.check_close_calls()

    def test_with_cloudflare_out_the_model_on_this_server_checks_fewer_titles(self):
        def chat(_system, user, max_tokens=80):
            return '{"dyr": true}' if "- dyr:" in user else '{"jul": false}'

        chat = mock.Mock(side_effect=chat)
        self.assertEqual(self._run(chat), 2)
        self.assertEqual(tags.checks(), {"movie:1": {"dyr": True, "jul": False}})
        self.assertEqual(tags.local_checks_today(), 2)
        self.assertEqual(
            self.store.rows.call_args[0][1]["limit"], tags.LOCAL_CHECKS_PER_RUN
        )
        # One label a question, after the description, with the shelf's definition and the genres
        for call in chat.call_args_list:
            asked = call[0][1]
            self.assertEqual(asked.count("\n- "), 1)
            self.assertIn("Genres: family", asked)
        self.assertIn(tags.TAGS["dyr"]["check"], chat.call_args_list[0][0][1])

    def test_cloudflare_checks_one_label_at_a_time_and_skips_what_it_asked(self):
        chat = mock.Mock(return_value='{"dyr": true, "jul": true}')
        self.assertEqual(self._run(chat, cloudflare=True), 2)
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(self.store.rows.call_args[0][1]["limit"], tags.CHECKS_PER_RUN)
        self.assertEqual(sorted(self.store.rows.call_args[0][1]["done"]), [])
        self._run(chat, cloudflare=True)
        self.assertEqual(
            sorted(self.store.rows.call_args[0][1]["done"]),
            ["movie:1 dyr", "movie:1 jul"],
        )

    def test_a_label_the_model_never_answers_is_set_aside_after_a_few_tries(self):
        chat = mock.Mock(
            side_effect=lambda _s, user, **_k: (
                "Hard to say." if "jul" in user.split("Labels:")[1] else '{"dyr": true}'
            )
        )
        for _ in range(tags.CHECK_TRIES):
            self.assertEqual(sorted(self._done()), ["movie:1 dyr"] if _ else [])
            self._run(chat, cloudflare=True)
        self.assertEqual(sorted(self._done()), ["movie:1 dyr", "movie:1 jul"])

    def test_an_answer_listing_genres_is_asked_again_with_the_label_spelt_out(self):
        def chat(_system, user, **_kw):
            return (
                '{"dyr": false}'
                if "Reply exactly like" in user
                else '{"adventure": true, "family": true}'
            )

        self.assertEqual(self._run(mock.Mock(side_effect=chat), cloudflare=True), 2)
        self.assertEqual(
            tags.current_checks(), {"movie:1": {"dyr": False, "jul": False}}
        )

    def _done(self):
        return tags._waiting_params(tags.current_checks(), 1)["done"]

    def test_only_one_run_at_a_time(self):
        cache.add(tags.RUNNING_KEY, "1")
        chat = mock.Mock(return_value='{"dyr": true}')
        self.assertEqual(self._run(chat, cloudflare=True), 0)
        chat.assert_not_called()

    def test_first_round_verdicts_count_until_asked_again(self):
        """The old all-at-once verdicts stay for labels not yet asked one at a time."""
        tags.checks_file().write_text(
            json.dumps(
                {"movie:1": {"dyr": True, "hospital": True}, "movie:2": {"krig": True}}
            )
        )
        chat = mock.Mock(return_value='{"dyr": false, "jul": false}')
        self._run(chat, cloudflare=True)
        self.assertEqual(
            tags.checks(),
            {
                "movie:1": {"dyr": False, "hospital": True, "jul": False},
                "movie:2": {"krig": True},
            },
        )
        self.assertEqual(
            tags.current_checks(), {"movie:1": {"dyr": False, "jul": False}}
        )

    def test_once_the_well_known_titles_are_done_the_rest_follow_within_their_share(
        self,
    ):
        rows = list(self.store.rows.return_value)
        self.store.rows.side_effect = lambda sql, params: (
            [] if params.get("votes") == tags.CHECK_VOTES else rows
        )
        spent = {"n": 0.0}

        def chat(_system, _user, **_kw):
            spent["n"] += 1.0
            return '{"dyr": true, "jul": false}'

        with (
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "out_until", return_value=0),
            mock.patch.object(
                workers_ai, "used", side_effect=lambda: 4000 + spent["n"]
            ),
        ):
            self.assertEqual(self._run(mock.Mock(side_effect=chat), cloudflare=True), 2)
            self.assertEqual(self.store.rows.call_args[0][1]["votes"], 0)
            self.assertEqual(
                tags.current_checks(), {"movie:1": {"dyr": True, "jul": False}}
            )
            self.assertEqual(tags.rest_spent_today(), 2.0)
            # The day's share used up: nothing more is asked
            cache.set(
                tags.REST_SPENT_KEY.format(day=workers_ai._today()),
                10_000 * tags.REST_SHARE,
            )
            self.assertEqual(tags.rest_left(), 0.0)
            spent["n"] = 0.0
            self.assertEqual(tags._check_rest(self.store), 0)
            self.assertEqual(spent["n"], 0.0)

    def test_the_sprint_day_asks_in_chunks_until_nothing_waits_then_stops(self):
        rows = list(self.store.rows.return_value)
        calls = {"n": 0}

        def waiting(_sql, params):
            calls["n"] += 1
            return rows if calls["n"] == 1 else []

        self.store.rows.side_effect = waiting
        chat = mock.Mock(return_value='{"dyr": true, "jul": false}')
        with (
            mock.patch.object(catalog_store, "get", return_value=self.store),
            mock.patch.object(catalog_store, "request_build") as build,
            mock.patch.object(tags, "available", return_value=True),
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "background_left", return_value=50_000),
            mock.patch.object(workers_ai, "chat", chat),
            mock.patch.object(tags, "sprinting", return_value=True),
        ):
            self.assertEqual(tags.sprint(), 2)
            build.assert_called_once()
        self.assertEqual(self.store.rows.call_args_list[0][0][1]["votes"], 0)
        self.assertEqual(
            self.store.rows.call_args_list[0][0][1]["limit"], tags.SPRINT_CHUNK
        )
        self.assertIsNone(cache.get(tags.RUNNING_KEY))
        with mock.patch.object(tags, "sprinting", return_value=False):
            self.assertEqual(tags.sprint(), 0)

    def test_the_rest_never_reaches_into_the_paid_pool(self):
        with (
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "out_until", return_value=0),
            mock.patch.object(workers_ai, "used", return_value=9_000),
        ):
            self.assertEqual(tags.rest_left(), 0.0)
        with (
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "out_until", return_value=0),
            mock.patch.object(workers_ai, "used", return_value=7_000),
        ):
            self.assertEqual(
                tags.rest_left(),
                max(0.0, workers_ai.included_neurons() - tags.REST_FLOOR - 7_000),
            )

    def test_without_the_model_nothing_is_checked(self):
        self.assertEqual(self._run(None), 0)
        self.assertEqual(tags.checks(), {})

    def test_the_model_is_not_loaded_without_its_file(self):
        with (
            mock.patch.object(
                local_llm, "folder", return_value=Path(tempfile.mkdtemp())
            ),
            local_llm.loaded() as chat,
        ):
            self.assertIsNone(chat)


class OverviewLanguageTests(TestCase):
    def test_plot_texts_are_counted_by_language(self):
        from app import admin_stats

        cache.clear()
        path = str(Path(tempfile.mkdtemp()) / "c.duckdb")
        db = duckdb.connect(path)
        db.execute("CREATE TABLE titles (overview VARCHAR, vote_count INTEGER)")
        db.execute("CREATE TABLE visible (user_id INTEGER)")
        db.executemany(
            "INSERT INTO titles VALUES (?, ?)",
            [
                (
                    "En bjørn rejser til London og møder familien Brown, som tager ham med hjem.",
                    900,
                ),
                (
                    "A bear travels to London, where he meets the Brown family who take him in.",
                    900,
                ),
                ("The crew of a ship is lost at sea when the storm hits.", 10),
                ("", 10),
            ],
        )
        db.close()
        store = catalog_store.Store(path, {"file": "c.duckdb"})
        with mock.patch.object(catalog_store, "get", return_value=store):
            found = admin_stats.overview_languages()
        self.assertEqual(
            found["all"], {"danish": 1, "english": 2, "total": 3, "english_share": 67}
        )
        self.assertEqual(
            found["popular"],
            {"danish": 1, "english": 1, "total": 2, "english_share": 50},
        )


class AskTests(TestCase):
    def test_a_thinking_model_gets_room_to_answer(self):
        cache.clear()
        thinking = {
            "choices": [{"message": {"content": None, "reasoning_content": "hmm"}}],
            "usage": {},
        }
        answered = {"choices": [{"message": {"content": "Hej"}}], "usage": {}}
        with mock.patch.object(
            workers_ai, "_post", side_effect=[thinking, answered]
        ) as post:
            answer, _usage = workers_ai.ask(
                workers_ai.LARGE_MODEL, "s", "u", max_tokens=50
            )
        self.assertEqual(answer, "Hej")
        self.assertEqual(
            post.call_args_list[1][0][1]["max_tokens"], 50 * workers_ai.THINKING_ROOM
        )

    def test_the_newer_reply_shape_is_read_and_priced(self):
        cache.clear()
        reply = {
            "choices": [{"message": {"content": " Hej "}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        }
        with mock.patch.object(workers_ai, "_post", return_value=reply):
            answer, usage = workers_ai.ask(workers_ai.LARGE_MODEL, "s", "u")
        self.assertEqual(answer, "Hej")
        self.assertAlmostEqual(
            workers_ai.used(), 1000 * 9_091 / 1e6 + 100 * 27_273 / 1e6, places=3
        )


class MoodPlanTests(TestCase):
    def test_words_stand_in_when_cloudflare_cannot_answer(self):
        with mock.patch.object(mood_search, "_vector", return_value=None):
            plan = mood_search.plan("noget hyggeligt med hunde")
        self.assertTrue(plan["simple"])
        self.assertIn("cozy", plan["params"].values())
        self.assertIn("dog", plan["params"].values())
        self.assertNotIn("noget", plan["params"].values())

    def test_the_model_is_used_when_it_can_answer(self):
        with mock.patch.object(mood_search, "_vector", return_value=[0.1] * 128):
            plan = mood_search.plan("rumrejser")
        self.assertFalse(plan["simple"])
        self.assertIn("array_inner_product", plan["order"])
        self.assertEqual(plan["params"]["mood_v"], [0.1] * 128)

    def test_nothing_to_search_for(self):
        with mock.patch.object(mood_search, "_vector", return_value=None):
            self.assertEqual(mood_search.plan("og med")["where"], "false")


class TagWaitingQueryTests(TestCase):
    """The query that picks what to ask runs on a real catalog file."""

    def test_best_known_titles_first_and_asked_labels_skipped(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "catalog.duckdb"
        con = duckdb.connect(str(path))
        con.execute(
            "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, title VARCHAR, year INTEGER, overview VARCHAR, vote_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO titles VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "movie:1", "Big", 2000, "A big film.", 5000),
                (2, "movie:2", "Mid", 2001, "A film.", 500),
                (3, "movie:3", "Small", 2002, "A small film.", 50),
            ],
        )
        con.execute("CREATE TABLE visible (user_id INTEGER, idx INTEGER)")
        con.execute("CREATE TABLE title_genres (idx INTEGER, key VARCHAR)")
        con.executemany(
            "INSERT INTO title_genres VALUES (?, ?)",
            [(1, "drama"), (1, "war"), (2, "comedy")],
        )
        con.execute(
            "CREATE TABLE title_tags (idx INTEGER, tag VARCHAR, z FLOAT, keep BOOLEAN, checked BOOLEAN)"
        )
        con.executemany(
            "INSERT INTO title_tags VALUES (?, ?, ?, ?, ?)",
            [
                (1, "krig", 3.0, True, False),
                (
                    1,
                    "sjov",
                    1.6,
                    False,
                    False,
                ),  # close call on a well-known title: asked
                (2, "sjov", 2.4, True, False),
                (
                    2,
                    "mad",
                    1.6,
                    False,
                    False,
                ),  # close call on a less-known title: not asked
                (3, "krig", 3.0, True, False),  # too little known
            ],
        )
        con.close()
        store = catalog_store.Store(str(path), {"file": "catalog.duckdb"})
        with mock.patch.object(tags, "current_checks", return_value={}):
            rows = tags._waiting(store, 10)
        # Each tag's first title, then its second: the title that has sjov before the close call
        self.assertEqual(
            [(r[0], r[5]) for r in rows],
            [("movie:1", "krig"), ("movie:2", "sjov"), ("movie:1", "sjov")],
        )
        self.assertEqual(sorted(rows[0][4]), ["drama", "war"])
        with mock.patch.object(
            tags, "current_checks", return_value={"movie:1": {"krig": False}}
        ):
            rows = tags._waiting(store, 10)
        self.assertEqual(
            [(r[0], r[5]) for r in rows], [("movie:2", "sjov"), ("movie:1", "sjov")]
        )
        cache.clear()
        with (
            mock.patch.object(
                tags, "current_checks", return_value={"movie:1": {"krig": False}}
            ),
            mock.patch.object(catalog_store, "get", return_value=store),
            mock.patch.object(tags, "available", return_value=True),
        ):
            self.assertEqual(
                tags.queue(),
                {
                    "asked": 1,
                    "no": 1,
                    "waiting": 2,
                    "rest": 1,
                    "rest_today": 0,
                    "picked": 0,
                    "picked_tagged": 0,
                    "pick_neurons": 0,
                    "reviewed": 0,
                    "overruled": 0,
                },
            )

    def test_untagged_titles_get_the_shelves_the_model_picks_and_the_check_confirms(
        self,
    ):
        folder = Path(tempfile.mkdtemp())
        path = folder / "catalog.duckdb"
        con = duckdb.connect(str(path))
        con.execute(
            "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, title VARCHAR, year INTEGER, overview VARCHAR, vote_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO titles VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "movie:1", "Tagged", 2000, "A war film.", 5000),
                (
                    2,
                    "movie:2",
                    "Bare",
                    2001,
                    "A bear eats marmalade at Christmas.",
                    900,
                ),
                (3, "movie:3", "Obscure", 2002, "A film.", 5),  # too little known
                (4, "movie:4", "Mute", 2003, "", 900),  # nothing to go by
            ],
        )
        con.execute("CREATE TABLE title_genres (idx INTEGER, key VARCHAR)")
        con.execute("CREATE TABLE visible (user_id INTEGER, idx INTEGER)")
        con.execute(
            "CREATE TABLE title_tags (idx INTEGER, tag VARCHAR, z FLOAT, keep BOOLEAN, checked BOOLEAN)"
        )
        con.execute(
            "INSERT INTO title_tags VALUES (1, 'krig', 3.0, true, false), (2, 'krig', 1.5, false, true)"
        )
        con.close()
        store = catalog_store.Store(str(path), {"file": "catalog.duckdb"})
        tags_folder = Path(tempfile.mkdtemp())

        def chat(system, user, max_tokens=80):
            if system == tags.PICK_SYSTEM:
                return '{"shelves": ["Dyr", "jul", "krig", "nonsense"]}'
            return '{"dyr": true}' if "- dyr:" in user else '{"x": false}'

        cache.clear()
        with (
            mock.patch.object(tags, "_folder", return_value=tags_folder),
            mock.patch.object(
                tags, "current_checks", return_value={"movie:2": {"krig": False}}
            ),
            mock.patch.object(catalog_store, "get", return_value=store),
            mock.patch.object(catalog_store, "request_build") as build,
            mock.patch.object(tags, "available", return_value=True),
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "background_left", return_value=50_000),
            mock.patch.object(workers_ai, "chat", mock.Mock(side_effect=chat)),
        ):
            self.assertEqual(tags.pick_untagged(), 1)
            build.assert_called_once()
            # krig was turned down before, so it is not asked again; jul is asked and said no
            self.assertEqual(tags.picks(), {"movie:2": {"dyr": True, "jul": False}})
            self.assertEqual(
                tags.checks()["movie:2"], {"krig": False, "dyr": True, "jul": False}
            )
            self.assertIn("movie:2 dyr", tags._waiting_params({}, 1)["done"])
            # Nothing left: the pass rests
            self.assertEqual(tags.pick_untagged(), 0)
            self.assertTrue(cache.get(tags.PICK_DONE_KEY))

    def test_well_known_untagged_titles_get_the_larger_models_picks_on_spare_neurons(
        self,
    ):
        folder = Path(tempfile.mkdtemp())
        path = folder / "catalog.duckdb"
        con = duckdb.connect(str(path))
        con.execute(
            "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, title VARCHAR, year INTEGER, overview VARCHAR, vote_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO titles VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "movie:1", "Tagged", 2000, "A war film.", 5000),
                (
                    2,
                    "movie:2",
                    "Bear",
                    2001,
                    "A bear eats marmalade at Christmas.",
                    900,
                ),
                (3, "movie:3", "Plain", 2002, "Two people talk.", 800),
                (4, "movie:4", "Lesser", 2003, "A film.", 100),  # not well known: left
            ],
        )
        con.execute("CREATE TABLE title_genres (idx INTEGER, key VARCHAR)")
        con.execute("CREATE TABLE visible (user_id INTEGER, idx INTEGER)")
        con.execute(
            "CREATE TABLE title_tags (idx INTEGER, tag VARCHAR, z FLOAT, keep BOOLEAN, checked BOOLEAN)"
        )
        con.execute("INSERT INTO title_tags VALUES (1, 'krig', 3.0, true, false)")
        con.close()
        store = catalog_store.Store(str(path), {"file": "catalog.duckdb"})
        tags_folder = Path(tempfile.mkdtemp())
        seen = []

        def chat(system, user, max_tokens=60):
            self.assertEqual(system, tags.PICK_SYSTEM)
            seen.append(user.split("\n")[0])
            return (
                '{"shelves": ["dyr", "jul"]}' if "Bear" in user else '{"shelves": []}'
            )

        cache.clear()
        with (
            mock.patch.object(tags, "_folder", return_value=tags_folder),
            mock.patch.object(
                tags, "current_checks", return_value={"movie:2": {"dyr": False}}
            ),
            mock.patch.object(catalog_store, "get", return_value=store),
            mock.patch.object(tags, "available", return_value=True),
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "background_left", return_value=7_000),
        ):
            self.assertEqual(tags.pick_known(chat=chat), 2)
            self.assertEqual(
                sorted(seen), ["Title: Bear (2001)", "Title: Plain (2002)"]
            )
            # The larger model's pick stands over the small check's no
            self.assertEqual(tags.picks(), {"movie:2": {"dyr": True, "jul": True}})
            self.assertEqual(tags.checks()["movie:2"], {"dyr": True, "jul": True})
            progress = tags.known_progress()
            self.assertEqual((progress["done"], progress["tagged"]), (2, 1))
            self.assertEqual(
                [
                    (row["title"], [str(tag) for tag in row["tags"]])
                    for row in progress["sample"]
                ],
                [
                    (
                        "Bear",
                        [
                            str(tags.TAGS["dyr"]["label"]),
                            str(tags.TAGS["jul"]["label"]),
                        ],
                    )
                ],
            )
            self.assertEqual(tags.pick_known(chat=chat), 0)  # each title once
        # No spare neurons (the Danish texts' share still to come): nothing asked
        cache.clear()
        with (
            mock.patch.object(tags, "_folder", return_value=Path(tempfile.mkdtemp())),
            mock.patch.object(catalog_store, "get", return_value=store),
            mock.patch.object(tags, "available", return_value=True),
            mock.patch.object(workers_ai, "configured", return_value=True),
            mock.patch.object(workers_ai, "background_left", return_value=4_500),
        ):
            self.assertEqual(tags.pick_known(chat=chat), 0)

    def test_titles_without_a_tag_are_counted_with_why(self):
        folder = Path(tempfile.mkdtemp())
        path = folder / "catalog.duckdb"
        con = duckdb.connect(str(path))
        con.execute(
            "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, media_type VARCHAR, overview VARCHAR, vote_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO titles VALUES (?, ?, ?, ?, ?)",
            [
                (1, "movie:1", "movie", "A film.", 5000),  # tagged
                (2, "movie:2", "movie", "A film.", 500),  # its one proposal said no
                (3, "tv:3", "tv", "", 5),  # no plot, nothing proposed
                (4, "tv:4", "tv", "A show.", 50),
            ],
        )
        con.execute(
            "CREATE TABLE title_tags (idx INTEGER, tag VARCHAR, z FLOAT, keep BOOLEAN, checked BOOLEAN)"
        )
        con.executemany(
            "INSERT INTO title_tags VALUES (?, ?, ?, ?, ?)",
            [(1, "krig", 3.0, True, True), (2, "sjov", 2.0, False, True)],
        )
        con.execute("CREATE TABLE visible (user_id INTEGER, idx INTEGER)")
        con.close()
        store = catalog_store.Store(str(path), {"file": "catalog.duckdb"})
        cache.clear()
        with mock.patch.object(catalog_store, "get", return_value=store):
            self.assertEqual(
                tags.coverage(),
                {
                    "titles": 4,
                    "untagged": 3,
                    "movies": 1,
                    "series": 2,
                    "known": 1,
                    "some_votes": 1,
                    "few_votes": 1,
                    "no_plot": 1,
                    "all_said_no": 1,
                },
            )

    def test_the_larger_model_reviews_the_small_ones_yes_on_top_titles(self):
        """Only labels the small model said yes to, on a tag's top places; its no wins."""
        folder = Path(tempfile.mkdtemp())
        path = folder / "catalog.duckdb"
        con = duckdb.connect(str(path))
        con.execute(
            "CREATE TABLE titles (idx INTEGER, content_id VARCHAR, title VARCHAR, year INTEGER, overview VARCHAR, vote_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO titles VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "movie:1", "Inferno", 2016, "Langdon wakes in a hospital.", 9000),
                (2, "movie:2", "House", 2004, "A doctor at a hospital.", 5000),
                (3, "movie:3", "Small", 2002, "A clinic.", 400),
            ],
        )
        con.execute("CREATE TABLE visible (user_id INTEGER, idx INTEGER)")
        con.execute("CREATE TABLE title_genres (idx INTEGER, key VARCHAR)")
        con.execute(
            "CREATE TABLE title_tags (idx INTEGER, tag VARCHAR, z FLOAT, keep BOOLEAN, checked BOOLEAN)"
        )
        con.executemany(
            "INSERT INTO title_tags VALUES (?, ?, ?, ?, ?)",
            [
                (1, "hospital", 3.0, True, True),
                (2, "hospital", 3.0, True, True),
                (3, "hospital", 3.0, True, True),
            ],
        )
        con.close()
        store = catalog_store.Store(str(path), {"file": "catalog.duckdb"})
        tag_folder = Path(tempfile.mkdtemp())
        current = {
            "movie:1": {"hospital": True},
            "movie:2": {"hospital": True},
            "movie:3": {"hospital": False},
        }

        def ask(model, _system, user, *_args, **_kw):
            self.assertEqual(model, workers_ai.TEXT_MODEL)
            return (
                '{"hospital": false}' if "Inferno" in user else '{"hospital": true}'
            ), {}

        with (
            mock.patch.object(tags, "_folder", return_value=tag_folder),
            mock.patch.object(workers_ai, "ask", side_effect=ask) as asked,
            mock.patch.object(workers_ai, "background_left", return_value=5000),
            mock.patch.object(tags, "REVIEW_PLACES", 2),
        ):
            tags._save_checks(current)
            self.assertEqual(tags._review(store, 10), 2)
            self.assertEqual(
                asked.call_count, 2
            )  # Small said no, and is not in the top 2
            self.assertEqual(
                tags.reviews(),
                {"movie:1": {"hospital": False}, "movie:2": {"hospital": True}},
            )
            self.assertEqual(tags.checks()["movie:1"], {"hospital": False})
            self.assertEqual(tags._review(store, 10), 0)


class TagAnswerSpellingTests(TestCase):
    def test_a_label_spelt_the_model_s_own_way_still_counts(self):
        from integrations import tags

        for answer in (
            '{"atmosfærisk": true}',
            '{"Atmosfaerisk": true}',
            '{"Atmospheric": true}',
        ):
            found = tags._ask(
                "Drive",
                2011,
                "A driver.",
                ["atmosfaerisk"],
                lambda *_a, ans=answer, **_k: ans,
            )
            self.assertEqual(found, {"atmosfaerisk": True}, answer)
        two = tags._ask(
            "X",
            2000,
            "Y",
            ["visuel", "satirisk"],
            lambda *_a, **_k: '{"visuel": false, "other": true}',
        )
        self.assertEqual(
            two, {"visuel": False}
        )  # with several asked, only the labels it named


class CountTests(SimpleTestCase):
    """Neurons counted by jobs at the same time all add up, and a count kept the old way carries over."""

    def setUp(self):
        day, month = workers_ai._today(), workers_ai._month()
        self.keys = [
            workers_ai.USED_KEY.format(day=day),
            workers_ai.OLD_USED_KEY.format(day=day),
            workers_ai.MONTH_KEY.format(month=month),
            workers_ai.OLD_MONTH_KEY.format(month=month),
        ]
        cache.delete_many(self.keys)
        self.addCleanup(cache.delete_many, self.keys)

    def test_old_count_carries_over(self):
        cache.set(self.keys[1], 120.5)
        self.assertAlmostEqual(workers_ai.used(), 120.5, places=2)
        workers_ai.count(10.25)
        self.assertAlmostEqual(workers_ai.used(), 130.75, places=2)

    def test_threads_all_count(self):
        threads = [
            threading.Thread(target=lambda: [workers_ai.count(1.5) for _ in range(20)])
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertAlmostEqual(workers_ai.used(), 120.0, places=2)

    def test_past_included_goes_to_month(self):
        with mock.patch.object(workers_ai, "included_neurons", return_value=100):
            workers_ai.count(90)
            workers_ai.count(30)
        self.assertAlmostEqual(
            workers_ai.extra_used(),
            20.0
            + workers_ai.UNCOUNTED_USD.get(workers_ai._month(), 0)
            / workers_ai.USD_PER_NEURON,
            places=2,
        )
