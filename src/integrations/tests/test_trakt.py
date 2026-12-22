"""Trakt's related titles: read by TMDB id, stored, and merged into the catalog's links."""

from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from integrations import catalog_store, trakt
from users.models import SiloTitle


def reply(status, body=None, headers=None):
    response = MagicMock(status_code=status, headers=headers or {})
    response.json.return_value = body
    return response


@override_settings(TRAKT_CLIENT_ID="test-id")
@patch("integrations.trakt.time.sleep")
class TraktTests(TestCase):
    def setUp(self):
        cache.clear()
        clock = patch.object(trakt, "_seconds_to_next_start", return_value=3600)
        clock.start()
        self.addCleanup(clock.stop)
        SiloTitle.objects.create(
            content_id="s1",
            media_type="tv",
            tmdb_id="100",
            title="Broen",
            vote_count=50,
        )
        SiloTitle.objects.create(
            content_id="m1",
            media_type="movie",
            tmdb_id="7",
            title="Jagten",
            vote_count=900,
        )

    def _get(self, url, params=None, timeout=None):
        if "/search/tmdb/100" in url:
            show = {"ids": {"trakt": 55, "tmdb": 100}, "rating": 8.4, "votes": 1200}
            return reply(200, [{"type": "show", "show": show}])
        if "/shows/55/stats" in url:
            return reply(200, {"watchers": 9000, "plays": 50000})
        if "/shows/55/related" in url:
            return reply(
                200,
                [
                    {"ids": {"tmdb": 200}},
                    {"ids": {"tmdb": None}},
                    {"ids": {"tmdb": 300}},
                ],
            )
        if "/search/tmdb/7" in url:
            return reply(404)
        if url.endswith(("/trending", "/watched/weekly")):
            kind = "movie" if "/movies/" in url else "show"
            first = 1 if "trending" in url else 2
            return reply(
                200, [{kind: {"ids": {"tmdb": first}}}, {kind: {"ids": {"tmdb": 9}}}]
            )
        if url.endswith(("/played/monthly", "/anticipated")):
            return reply(200, [])
        raise AssertionError(url)

    def test_a_run_started_off_the_hour_ends_before_the_next_start(self, _sleep):
        import datetime

        from django.utils import timezone

        at = timezone.make_aware(datetime.datetime(2026, 12, 13, 13, 42))
        patch.stopall()  # the real clock for this test
        assert trakt._seconds_to_next_start(at) == 35 * 60
        assert trakt._seconds_to_next_start(at.replace(minute=17)) == 60 * 60
        with (
            patch.object(trakt, "_seconds_to_next_start", return_value=35 * 60),
            patch.object(trakt, "_refresh") as run,
        ):
            trakt.refresh()
        assert run.call_args.args[1] == 34 * 60
        with (
            patch.object(trakt, "_seconds_to_next_start", return_value=8 * 60),
            patch.object(trakt, "_refresh") as run,
        ):
            assert trakt.refresh() is None  # the hourly run starts in a moment
        run.assert_not_called()

    def test_related_titles_are_stored_by_tmdb_id(self, _sleep):
        with patch("requests.Session.get", side_effect=self._get):
            self.assertEqual(trakt.refresh(), {"done": 2, "found": 1})
        series = SiloTitle.objects.get(content_id="s1")
        self.assertEqual(series.cowatch, ["tv:200", "tv:300"])
        self.assertEqual(
            (series.trakt_rating, series.trakt_votes, series.trakt_watchers),
            (8.4, 1200, 9000),
        )
        film = SiloTitle.objects.get(content_id="m1")
        self.assertEqual(
            film.cowatch, []
        )  # not on Trakt: none, and not asked again soon
        self.assertIsNotNone(film.trakt_at)
        with patch("requests.Session.get", side_effect=self._get) as get:
            self.assertEqual(trakt.refresh(), {"done": 0, "found": 0})
        get.assert_not_called()

    def test_rate_limit_waits_and_errors_stop_the_run(self, sleep):
        cache.set(trakt.CHARTS_KEY, [])
        answers = iter([reply(429, headers={"Retry-After": "2"})])
        with patch(
            "requests.Session.get",
            side_effect=lambda *a, **k: next(answers, reply(500)),
        ):
            self.assertEqual(trakt.refresh(), {"done": 0, "found": 0})
        sleep.assert_any_call(2.0)
        self.assertFalse(
            SiloTitle.objects.exclude(trakt_at=None).exists()
        )  # tried again next run

    def test_a_passing_server_error_skips_one_title_and_the_run_goes_on(self, _sleep):
        cache.set(trakt.CHARTS_KEY, [])

        def get(url, params=None, timeout=None):
            if "/search/tmdb/7" in url:
                return reply(502)  # Trakt's server fails on the film, every time
            return self._get(url, params, timeout)

        with patch("requests.Session.get", side_effect=get):
            self.assertEqual(trakt.refresh(), {"done": 1, "found": 1})
        self.assertIsNotNone(SiloTitle.objects.get(content_id="s1").trakt_at)
        self.assertIsNone(
            SiloTitle.objects.get(content_id="m1").trakt_at
        )  # due again next run

    def test_quiet_titles_skip_the_stats_and_runs_do_not_overlap(self, _sleep):
        cache.set(trakt.CHARTS_KEY, [])
        asked = []

        def get(url, params=None, timeout=None):
            asked.append(url)
            if "/search/tmdb/" in url:
                kind = "show" if "/100" in url else "movie"
                item = {
                    "ids": {"trakt": 5, "tmdb": int(url.rsplit("/", 1)[1])},
                    "rating": 7.0,
                    "votes": 2,
                }
                return reply(200, [{kind: item}])
            return reply(200, [])

        with patch("requests.Session.get", side_effect=get):
            self.assertEqual(trakt.refresh(), {"done": 2, "found": 2})
        self.assertFalse([u for u in asked if u.endswith("/stats")])
        self.assertEqual(SiloTitle.objects.get(content_id="m1").trakt_votes, 2)
        cache.set(trakt.RUNNING_KEY, 1)
        self.assertIsNone(trakt.refresh())

    def test_calls_are_paced_together(self, sleep):
        pace = trakt._Pace()
        with patch("integrations.trakt.time.monotonic", return_value=100.0):
            pace.wait()
            pace.wait()
            pace.wait()
        self.assertEqual(
            [round(c.args[0], 2) for c in sleep.call_args_list],
            [trakt.CALL_GAP, 2 * trakt.CALL_GAP],
        )

    def test_charts_go_to_hot_now(self, _sleep):
        from app import discover

        cache.clear()
        with patch("requests.Session.get", side_effect=self._get):
            found = trakt.charts()
        # trending and this week's most watched, films and series in turn, each once
        self.assertEqual(
            found[:4], [("movie", "1"), ("tv", "1"), ("movie", "2"), ("tv", "2")]
        )
        self.assertEqual(len(found), 6)
        self.assertEqual(trakt.charts_now()[:2], [("movie", "1"), ("tv", "1")])
        with patch("integrations.silo_home.popular", return_value=[]):
            hot = discover.hot_keys()
        self.assertGreater(hot["movie:1"], hot["tv:9"])

    def test_hidden_titles_lose_only_silotrack_heat(self, _sleep):
        from app import discover

        cache.clear()
        cache.set(trakt.CHARTS_KEY, [("tv", "5")], 60)
        popular = [
            {"media_type": "tv", "media_id": "5"},
            {"media_type": "tv", "media_id": "7"},
        ]
        with patch("integrations.silo_home.popular", return_value=popular):
            plain = discover.hot_params()
            check = discover.hot_params([("tv", "5"), ("tv", "7"), ("movie", "3")])
        plain = dict(zip(plain["hk"], plain["hw"], strict=True))
        check = dict(zip(check["hk"], check["hw"], strict=True))
        self.assertEqual(plain["tv:5"], 1.0)  # watched most on SiloTrack
        self.assertEqual(check["tv:5"], 0.8)  # hidden: Trakt's trending alone
        self.assertEqual(check["tv:7"], 0.0)  # hidden and only watched on SiloTrack
        self.assertNotIn("movie:3", check)

    def test_watchers_mix_into_popularity(self, _sleep):
        self.assertEqual(catalog_store.known(50.0, 0), 50.0)  # no Trakt numbers: TMDB's
        self.assertAlmostEqual(
            catalog_store.known(400.0, catalog_store.WATCHERS_TOP), 400.0, places=1
        )
        self.assertGreater(
            catalog_store.known(5.0, 50_000), 5.0
        )  # well watched on Trakt counts
        self.assertLess(
            catalog_store.known(400.0, 10), 400.0
        )  # hyped on TMDB, hardly watched

    def test_merged_with_tmdb_in_turn(self, _sleep):
        self.assertEqual(
            catalog_store.interleave(["tv:1", "tv:2", "tv:3"], ["tv:1", "tv:9"]),
            ["tv:1", "tv:2", "tv:9", "tv:3"],
        )
