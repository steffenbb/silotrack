from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from app.models import Episode, Item, MediaTypes, Movie, Sources, Status
from integrations import silo_sync
from integrations.imports import helpers

SILO = "https://silo.example"
PROFILE = "p1"

SERIES = {
    "type": "series",
    "content_id": "series-tvdb-75897",
    "title": "South Park",
    "tmdb_id": "2190",
    "tvdb_id": "75897",
}
EPISODE = {
    "type": "episode",
    "content_id": "episode-tvdb-75897-1-1",
    "series_id": "series-tvdb-75897",
    "series_title": "South Park",
    "season_number": 1,
    "episode_number": 1,
    "tmdb_id": "1",
    "tvdb_id": "180001",
    "imdb_id": None,
    "user_state": {"played": True},
}
MOVIE = {
    "type": "movie",
    "content_id": "movie-tmdb-603",
    "title": "The Matrix",
    "tmdb_id": "603",
    "imdb_id": "tt0133093",
    "user_state": {"played": True},
}
SEASON = {
    "type": "season",
    "content_id": "season-tvdb-75897-1",
    "series_id": "series-tvdb-75897",
    "season_number": 1,
}


def response(status=200, payload=None):
    """Build a fake requests response."""
    fake = MagicMock()
    fake.status_code = status
    fake.ok = 200 <= status < 300
    fake.content = b"{}" if payload is not None else b""
    fake.json.return_value = payload
    return fake


class FakeSilo:
    """A tiny in-memory Silo answering the routes the sync uses."""

    def __init__(self, progress=(), catalog=(), items=None, episodes=None):
        """Store the fake data and record writes."""
        self.progress = list(progress)
        self.catalog = list(catalog)
        self.items = {i["content_id"]: i for i in (items or [])}
        self.episodes = episodes or {}
        self.marked = []

    def __call__(self, method, url, **kwargs):
        """Answer one request."""
        path = url.removeprefix(f"{SILO}/api/v2")
        params = kwargs.get("params") or {}
        if method == "POST" and path.startswith("/watched/"):
            self.marked.append(path.removeprefix("/watched/"))
            return response(204)
        if path == "/progress":
            started = params.get("status") == "in_progress"
            items = [e for e in self.progress if bool(e.get("started")) == started]
            return response(200, {"items": items, "page": {}})
        if path == "/catalog":
            if params.get("type") != "video":
                return response(422, {})
            return response(200, {"items": self.catalog, "page": {}})
        if path.startswith("/catalog/items/"):
            item = self.items.get(path.removeprefix("/catalog/items/"))
            return response(200, item) if item else response(404, {})
        if path.endswith("/seasons"):
            seasons = sorted({s for (_, s) in self.episodes})
            return response(200, {"items": [{"season_number": s} for s in seasons]})
        if "/seasons/" in path and path.endswith("/episodes"):
            series_id = path.split("/")[3]
            season = int(path.split("/")[5])
            return response(200, {"items": self.episodes.get((series_id, season), [])})
        return response(404, {})


def tv_metadata(_show_id, seasons):
    """Return what tmdb.tv_with_seasons returns, for one season."""
    season = seasons[0]
    return {
        "title": "South Park",
        "image": "img",
        f"season/{season}": {
            "image": "img",
            "episodes": [
                {"episode_number": n, "id": n, "still_path": None} for n in range(1, 5)
            ],
        },
    }


@override_settings(SILO_URL=SILO)
@patch("app.providers.tmdb.tv_with_seasons", side_effect=tv_metadata)
@patch(
    "app.providers.tmdb.movie",
    return_value={"title": "The Matrix", "image": "img", "max_progress": 1},
)
@patch(
    "app.providers.tmdb.find",
    return_value={
        "tv_episode_results": [
            {"show_id": 2190, "season_number": 1, "episode_number": 1},
        ],
    },
)
class SiloSyncTests(TestCase):
    """Tests for the Silo sync engine."""

    def setUp(self):
        """Create a connected user without anime matching."""
        self.user = get_user_model().objects.create_user(
            username="viewer",
            password="x",
            anime_enabled=False,
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.save()

    def silo(self, fake):
        """Patch Silo's HTTP calls with a fake."""
        patcher = patch("integrations.silo.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def event(self, **data):
        """Build a user_state.changed event."""
        return {
            "event": "user_state.changed",
            "timestamp": "2026-11-01T20:00:00Z",
            "data": {"profile_id": PROFILE} | data,
        }

    def episodes(self):
        """Return the user's recorded episode end dates."""
        return list(
            Episode.objects.filter(related_season__user=self.user).values_list(
                "end_date",
                flat=True,
            ),
        )

    def test_playback_stop_records_episode_with_event_time(self, mock_find, *_):
        """A finished episode is recorded once, at the event's time."""
        self.silo(FakeSilo(items=[EPISODE, SERIES]))
        event = self.event(
            content_id=EPISODE["content_id"],
            change="progress",
            playback_stopped=True,
        )

        self.assertEqual(silo_sync.process_event(self.user, event), "recorded")
        # The bridge may deliver the same event twice.
        self.assertEqual(silo_sync.process_event(self.user, event), "skipped")

        self.assertEqual(
            self.episodes(),
            [datetime(2026, 11, 1, 20, 0, tzinfo=UTC)],
        )
        mock_find.assert_called_with("180001", "tvdb_id")
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.silo_last_sync_at)

    def test_unfinished_playback_is_ignored(self, *_):
        """Stopping before the end records nothing."""
        unfinished = EPISODE | {"user_state": {"played": False}}
        self.silo(FakeSilo(items=[unfinished, SERIES]))
        event = self.event(
            content_id=EPISODE["content_id"],
            change="progress",
            playback_stopped=True,
        )

        self.assertEqual(silo_sync.process_event(self.user, event), "not finished")
        self.assertEqual(self.episodes(), [])

    def test_other_profiles_events_are_ignored(self, *_):
        """Events for another profile on the same account are dropped."""
        self.silo(FakeSilo(items=[EPISODE, SERIES]))
        event = self.event(content_id=EPISODE["content_id"], change="progress")
        event["data"]["profile_id"] = "someone-else"

        self.assertEqual(silo_sync.process_event(self.user, event), "ignored")

    def test_manual_mark_follows_the_users_setting(self, *_):
        """A season marked watched is synced only when the user allows it."""
        episode_list = [{"content_id": EPISODE["content_id"]}]
        self.silo(
            FakeSilo(
                items=[SEASON, EPISODE, SERIES],
                episodes={("series-tvdb-75897", 1): episode_list},
            ),
        )
        event = self.event(
            content_id=SEASON["content_id"],
            change="watched",
            played=True,
        )

        self.assertEqual(
            silo_sync.process_event(self.user, event),
            "manual marks not synced",
        )

        self.user.jellyfin_mark_played_enabled = True
        self.user.save()
        self.assertEqual(silo_sync.process_event(self.user, event), "recorded")
        self.assertEqual(len(self.episodes()), 1)

    def test_manual_unwatch_removes_the_watch(self, *_):
        """Marking unwatched in Silo deletes the latest watch when allowed."""
        self.silo(FakeSilo(items=[EPISODE, SERIES]))
        silo_sync.process_event(
            self.user,
            self.event(
                content_id=EPISODE["content_id"],
                change="progress",
                playback_stopped=True,
            ),
        )
        self.user.jellyfin_mark_unplayed_enabled = True
        self.user.save()

        silo_sync.process_event(
            self.user,
            self.event(
                content_id=EPISODE["content_id"], change="watched", played=False
            ),
        )

        self.assertEqual(self.episodes(), [])

    def test_import_from_silo(self, *_):
        """The import copies finished titles with Silo's dates and is repeatable."""
        self.silo(
            FakeSilo(
                progress=[
                    {
                        "media_item_id": MOVIE["content_id"],
                        "updated_at": "2026-10-02T18:00:00Z",
                    },
                    {
                        "media_item_id": EPISODE["content_id"],
                        "updated_at": "2026-10-01T18:00:00Z",
                    },
                    {
                        "media_item_id": "episode-gone",
                        "updated_at": "2026-09-01T18:00:00Z",
                    },
                ],
                items=[MOVIE, EPISODE, SERIES],
            ),
        )

        counts = silo_sync.import_from_silo(self.user)

        self.assertEqual(counts, {"recorded": 2, "not in catalog": 1})
        movie = Movie.objects.get(user=self.user)
        self.assertEqual(movie.status, Status.COMPLETED.value)
        self.assertEqual(movie.end_date, datetime(2026, 10, 2, 18, 0, tzinfo=UTC))
        self.user.refresh_from_db()
        self.assertEqual(
            self.user.silo_synced_until,
            datetime(2026, 10, 2, 18, 0, tzinfo=UTC),
        )

        # Running it again adds nothing.
        counts = silo_sync.import_from_silo(self.user)
        self.assertEqual(counts["skipped"], 2)
        self.assertEqual(Movie.objects.filter(user=self.user).count(), 1)

    def test_periodic_sync_stops_at_the_bookmark(self, *_):
        """With a bookmark, only newer Silo entries are read."""
        self.silo(
            FakeSilo(
                progress=[
                    {
                        "media_item_id": MOVIE["content_id"],
                        "updated_at": "2026-10-02T18:00:00Z",
                    },
                    {
                        "media_item_id": EPISODE["content_id"],
                        "updated_at": "2026-10-01T18:00:00Z",
                    },
                ],
                items=[MOVIE, EPISODE, SERIES],
            ),
        )

        counts = silo_sync.import_from_silo(
            self.user,
            since=datetime(2026, 10, 1, 18, 0, tzinfo=UTC),
        )

        self.assertEqual(counts, {"recorded": 1})
        self.assertEqual(self.episodes(), [])

    def test_export_to_silo(self, *_):
        """Watched titles in Silo's library are marked; the rest are counted."""
        movie_item = Item.objects.create(
            media_id="603",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="The Matrix",
            image="img",
        )
        Movie.objects.create(
            item=movie_item,
            user=self.user,
            status=Status.COMPLETED.value,
            progress=1,
        )
        missing_item = Item.objects.create(
            media_id="999",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Not in Silo",
            image="img",
        )
        Movie.objects.create(
            item=missing_item,
            user=self.user,
            status=Status.COMPLETED.value,
            progress=1,
        )
        # An episode watched here, numbered 1x2 on TMDB (episode id 2).
        silo = self.silo(
            FakeSilo(
                items=[EPISODE, SERIES],
                catalog=[
                    {"type": "movie", "content_id": "movie-tmdb-603", "tmdb_id": "603"},
                    SERIES,
                ],
                episodes={
                    ("series-tvdb-75897", 1): [
                        {
                            "content_id": "episode-tvdb-75897-1-2",
                            "season_number": 1,
                            "episode_number": 2,
                            "tmdb_id": "2",
                        },
                    ],
                },
            ),
        )
        silo_sync.process_event(
            self.user,
            self.event(
                content_id=EPISODE["content_id"],
                change="progress",
                playback_stopped=True,
            ),
        )
        Episode.objects.filter(related_season__user=self.user).update(
            item=Item.objects.create(
                media_id="2190",
                source=Sources.TMDB.value,
                media_type=MediaTypes.EPISODE.value,
                season_number=1,
                episode_number=2,
                title="South Park",
                image="img",
            ),
        )

        with patch("integrations.silo_sync.EXPORT_WRITE_PAUSE_SECONDS", 0):
            counts = silo_sync.export_to_silo(self.user)

        self.assertEqual(counts, {"marked": 2, "not in Silo": 1})
        self.assertEqual(
            sorted(silo.marked),
            ["episode-tvdb-75897-1-2", "movie-tmdb-603"],
        )

    def test_echo_of_an_export_is_not_recorded_twice(self, *_):
        """Silo's 'watched' event for an export does not duplicate the watch."""
        self.user.jellyfin_mark_played_enabled = True
        self.user.save()
        self.silo(FakeSilo(items=[EPISODE, SERIES]))
        silo_sync.process_event(
            self.user,
            self.event(
                content_id=EPISODE["content_id"],
                change="progress",
                playback_stopped=True,
            ),
        )

        echo = self.event(
            content_id=EPISODE["content_id"], change="watched", played=True
        )
        echo["timestamp"] = "2026-12-24T10:00:00Z"

        self.assertEqual(silo_sync.process_event(self.user, echo), "skipped")
        self.assertEqual(len(self.episodes()), 1)


class SiloClientMemoryTests(TestCase):
    """The client must not keep every item it has seen."""

    @override_settings(SILO_URL=SILO)
    def test_item_cache_is_bounded(self):
        """Thousands of lookups keep at most ITEM_CACHE_SIZE details."""
        from integrations import silo

        items = [{"type": "movie", "content_id": f"movie-{n}"} for n in range(500)]
        fake = FakeSilo(items=items)
        with patch("integrations.silo.requests.request", side_effect=fake):
            client = silo.SiloClient("sa_key", PROFILE)
            for item in items:
                client.item(item["content_id"])
            # A repeat of a recent item is served from memory.
            self.assertEqual(client.item("movie-499")["content_id"], "movie-499")

        self.assertLessEqual(len(client._items), silo.ITEM_CACHE_SIZE)


@override_settings(SILO_URL=SILO)
@patch("app.providers.tmdb.tv_with_seasons", side_effect=tv_metadata)
@patch(
    "app.providers.tmdb.movie",
    return_value={"title": "The Matrix", "image": "img", "max_progress": 1},
)
@patch(
    "app.providers.tmdb.find",
    return_value={
        "tv_episode_results": [
            {"show_id": 2190, "season_number": 1, "episode_number": 1},
        ],
    },
)
class SiloRewatchAndUnmatchedTests(TestCase):
    """Rewatches, export echoes, the unmatched list, lock and progress."""

    def setUp(self):
        """Create a connected user and clear cached state."""
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer",
            password="x",
            anime_enabled=False,
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.save()

    def silo(self, fake):
        """Patch Silo's HTTP calls with a fake."""
        patcher = patch("integrations.silo.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def movie_watches(self):
        """Return the user's movie end dates, oldest first."""
        return sorted(
            Movie.objects.filter(user=self.user).values_list("end_date", flat=True),
        )

    def test_ongoing_sync_records_a_rewatch(self, *_):
        """A newer finish of a title already here is a new watch."""
        first = "2026-10-01T18:00:00Z"
        rewatch = "2026-11-30T20:00:00Z"
        fake = self.silo(
            FakeSilo(
                progress=[{"media_item_id": MOVIE["content_id"], "updated_at": first}],
                items=[MOVIE],
            ),
        )
        silo_sync.import_from_silo(self.user)  # the full import

        fake.progress = [{"media_item_id": MOVIE["content_id"], "updated_at": rewatch}]
        self.user.refresh_from_db()
        counts = silo_sync.import_from_silo(
            self.user, since=self.user.silo_synced_until
        )

        self.assertEqual(counts, {"recorded": 1})
        self.assertEqual(
            self.movie_watches(),
            [
                datetime(2026, 10, 1, 18, 0, tzinfo=UTC),
                datetime(2026, 11, 30, 20, 0, tzinfo=UTC),
            ],
        )

    def test_finishes_reported_during_one_play_are_one_watch(self, *_):
        """Silo repeating a play's finish every 15 minutes records it once."""
        fake = self.silo(FakeSilo(progress=[], items=[MOVIE]))
        silo_sync.import_from_silo(self.user)
        since = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
        for minutes in (58, 73, 88, 103, 118, 133, 162):
            finished = since + timedelta(minutes=minutes)
            fake.progress = [
                {
                    "media_item_id": MOVIE["content_id"],
                    "updated_at": finished.isoformat(),
                },
            ]
            silo_sync.import_from_silo(self.user, since=since)
        self.assertEqual(
            self.movie_watches(), [datetime(2026, 12, 18, 20, 58, tzinfo=UTC)]
        )

        # Watching it again the next evening is a rewatch
        fake.progress = [
            {
                "media_item_id": MOVIE["content_id"],
                "updated_at": "2026-12-19T20:30:00Z",
            },
        ]
        self.assertEqual(
            silo_sync.import_from_silo(self.user, since=since), {"recorded": 1}
        )
        self.assertEqual(len(self.movie_watches()), 2)

    def test_repeat_window_depends_on_the_kind(self, *_):
        """A film finished 3 hours apart is one viewing; an episode is two."""
        processor = silo_sync.SiloWatchProcessor()
        first = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
        later = {"watched_at": first + timedelta(hours=3)}
        movie = silo_sync.SiloWatchTarget("m", "movie", "Film")
        episode = silo_sync.SiloWatchTarget("e", "episode", "Show S01E01")
        self.assertTrue(processor._is_duplicate([first], later | {"target": movie}))
        self.assertFalse(processor._is_duplicate([first], later | {"target": episode}))
        soon = {"watched_at": first + timedelta(minutes=45), "target": episode}
        self.assertTrue(processor._is_duplicate([first], soon))

    def test_full_import_still_skips_titles_already_here(self, *_):
        """Repeating "Import from Silo" never adds a second watch."""
        self.silo(
            FakeSilo(
                progress=[
                    {
                        "media_item_id": MOVIE["content_id"],
                        "updated_at": "2026-10-01T18:00:00Z",
                    },
                ],
                items=[MOVIE],
            ),
        )
        silo_sync.import_from_silo(self.user)
        self.assertEqual(silo_sync.import_from_silo(self.user), {"skipped": 1})

    def test_export_echo_is_not_a_rewatch(self, *_):
        """Silo's 'finished now' for a title an export marked is skipped."""
        from django.core.cache import cache

        fake = self.silo(
            FakeSilo(
                progress=[
                    {
                        "media_item_id": MOVIE["content_id"],
                        "updated_at": "2026-10-01T18:00:00Z",
                    },
                ],
                items=[MOVIE],
            ),
        )
        silo_sync.import_from_silo(self.user)
        cache.set(
            silo_sync.exported_key(self.user.id),
            {MOVIE["content_id"]: "2026-11-30T19:59:00+00:00"},
        )

        fake.progress = [
            {
                "media_item_id": MOVIE["content_id"],
                "updated_at": "2026-11-30T20:00:00Z",
            },
        ]
        self.user.refresh_from_db()
        counts = silo_sync.import_from_silo(
            self.user, since=self.user.silo_synced_until
        )

        self.assertEqual(counts, {"skipped": 1})
        self.assertEqual(len(self.movie_watches()), 1)

    @patch("app.providers.tmdb.search", return_value={"results": []})
    def test_unmatched_titles_are_listed_then_cleared(self, *_):
        """A title TMDB cannot match is listed until it matches."""
        from users.models import SiloUnmatched

        unmatched_episode = EPISODE | {"tvdb_id": None, "imdb_id": None}
        series_without_tmdb = SERIES | {"tmdb_id": None}
        fake = self.silo(
            FakeSilo(
                progress=[
                    {
                        "media_item_id": EPISODE["content_id"],
                        "updated_at": "2026-10-01T18:00:00Z",
                    },
                    {"media_item_id": "gone", "updated_at": "2026-09-01T18:00:00Z"},
                ],
                items=[unmatched_episode, series_without_tmdb],
            ),
        )

        silo_sync.import_from_silo(self.user)

        listed = {u.content_id: u for u in SiloUnmatched.objects.filter(user=self.user)}
        self.assertEqual(listed[EPISODE["content_id"]].reason, "unmatched")
        self.assertEqual(listed[EPISODE["content_id"]].title, "South Park S01E01")
        self.assertEqual(listed["gone"].reason, "not in catalog")

        # Silo gains the IDs, and the next import matches the episode
        fake.items[EPISODE["content_id"]] = EPISODE
        fake.items[SERIES["content_id"]] = SERIES
        silo_sync.import_from_silo(self.user)
        self.assertFalse(
            SiloUnmatched.objects.filter(
                user=self.user,
                content_id=EPISODE["content_id"],
            ).exists(),
        )

    def test_run_holds_and_renews_its_lock_and_publishes_progress(self, *_):
        """A second run waits; progress is published and marked finished."""
        run = silo_sync.SyncRun.start(self.user, "import", "import", publish=True)
        self.assertIsNotNone(run)
        self.assertIsNone(silo_sync.SyncRun.start(self.user, "import"))

        with run:
            run.progress(5, 10, "importing", force=True)
            progress = silo_sync.current_progress(self.user, "import")
            self.assertEqual(progress["done"], 5)
            self.assertEqual(progress["total"], 10)

        self.assertTrue(silo_sync.current_progress(self.user, "import")["finished"])
        self.assertIsNotNone(silo_sync.SyncRun.start(self.user, "import"))


@override_settings(SILO_URL=SILO)
@patch("app.providers.tmdb.tv_with_seasons", side_effect=tv_metadata)
@patch(
    "app.providers.tmdb.movie",
    return_value={"title": "The Matrix", "image": "img", "max_progress": 1},
)
@patch(
    "app.providers.tmdb.find",
    return_value={
        "tv_episode_results": [
            {"show_id": 2190, "season_number": 1, "episode_number": 1},
        ],
    },
)
class SiloStartedTitlesTests(TestCase):
    """Titles started but not finished in Silo become In progress here."""

    def setUp(self):
        """Create a connected user without anime matching."""
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer",
            password="x",
            anime_enabled=False,
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.save()

    def silo(self, fake):
        """Patch Silo's HTTP calls with a fake."""
        patcher = patch("integrations.silo.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def started(self, content_id, when="2026-11-30T20:00:00Z"):
        """A Silo progress entry for something started, not finished."""
        return {"media_item_id": content_id, "updated_at": when, "started": True}

    def test_started_movie_is_in_progress_then_completed(self, *_):
        """A started movie is In progress; finishing it completes the same entry."""
        fake = self.silo(
            FakeSilo(progress=[self.started("movie-tmdb-603")], items=[MOVIE]),
        )
        counts = silo_sync.import_from_silo(self.user)

        self.assertEqual(counts, {"started": 1})
        movie = Movie.objects.get(user=self.user)
        self.assertEqual(movie.status, Status.IN_PROGRESS.value)

        fake.progress = [
            {"media_item_id": "movie-tmdb-603", "updated_at": "2026-11-30T22:00:00Z"},
        ]
        silo_sync.import_from_silo(self.user)

        self.assertEqual(Movie.objects.filter(user=self.user).count(), 1)
        movie.refresh_from_db()
        self.assertEqual(movie.status, Status.COMPLETED.value)

    def test_started_episode_marks_series_without_a_watch(self, *_):
        """A started episode puts the series in progress, but is not watched."""
        from app.models import TV

        self.silo(
            FakeSilo(
                progress=[self.started("episode-tvdb-75897-1-1")],
                items=[SERIES, EPISODE],
            ),
        )
        counts = silo_sync.import_from_silo(self.user)

        self.assertEqual(counts, {"started": 1})
        self.assertEqual(
            TV.objects.get(user=self.user).status,
            Status.IN_PROGRESS.value,
        )
        self.assertFalse(
            Episode.objects.filter(related_season__user=self.user).exists()
        )

    def test_started_rewatch_of_a_watched_movie_is_left_alone(self, *_):
        """Starting a movie again that was already watched adds nothing."""
        item = Item.objects.create(
            media_id="603",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="The Matrix",
            image="img",
        )
        Movie.objects.create(
            item=item,
            user=self.user,
            status=Status.COMPLETED.value,
            end_date=datetime(2025, 1, 1, tzinfo=UTC),
        )
        self.silo(FakeSilo(progress=[self.started("movie-tmdb-603")], items=[MOVIE]))

        self.assertEqual(silo_sync.import_from_silo(self.user), {})
        self.assertEqual(Movie.objects.filter(user=self.user).count(), 1)


class YearSeasonTests(TestCase):
    """Seasons Silo numbers by year map to TMDB's season of that year."""

    SEASONS = {
        "related": {
            "seasons": [
                {"season_number": 0, "first_air_date": "2023-01-01"},
                {"season_number": 1, "first_air_date": "2022-03-01"},
                {"season_number": 2, "first_air_date": "2023-02-14"},
            ]
        }
    }

    @patch("app.providers.tmdb.tv")
    def test_year_numbered_season(self, mock_tv):
        """S2023 is the season that first aired in 2023; normal numbers stay."""
        from integrations.silo_sync import year_season

        mock_tv.return_value = self.SEASONS
        self.assertEqual(year_season("82655", 2023), 2)
        self.assertEqual(year_season("82655", 2022), 1)
        self.assertEqual(year_season("82655", 2030), 2030)
        self.assertEqual(year_season("82655", 3), 3)
        self.assertEqual(mock_tv.call_count, 3)


@override_settings(SILO_URL=SILO)
class UnmatchedRetryTests(TestCase):
    """Unmatched titles: looked up by name, extras dropped, tried again on their own."""

    def setUp(self):
        """Create a connected user."""
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer", password="x", anime_enabled=False
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.save()

    def silo(self, fake):
        """Patch Silo's HTTP calls with a fake."""
        patcher = patch("integrations.silo.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    @patch("app.providers.tmdb.search")
    def test_search_match_takes_only_an_unambiguous_hit(self, search):
        """One title of that name (and year) is a match; several are not."""
        search.return_value = {
            "results": [
                {"media_id": 1, "title": "Broen", "release_year": "2011"},
                {"media_id": 2, "title": "Broen", "release_year": "1959"},
                {"media_id": 3, "title": "Broen II", "release_year": "2013"},
            ]
        }
        self.assertEqual(silo_sync.search_match("tv", "Broen", 2012), "1")
        self.assertIsNone(
            silo_sync.search_match("tv", "Broen")
        )  # two of that name, no year
        self.assertIsNone(silo_sync.search_match("tv", "Broen", 1990))
        self.assertEqual(silo_sync.search_match("tv", "broen ii"), "3")
        self.assertIsNone(silo_sync.search_match("tv", ""))

    @patch(
        "app.providers.tmdb.movie",
        return_value={"title": "Klovn", "image": "img", "max_progress": 1},
    )
    @patch(
        "app.providers.tmdb.search",
        return_value={
            "results": [{"media_id": 1, "title": "Klovn", "release_year": "2010"}]
        },
    )
    def test_a_film_without_ids_is_found_by_name(self, *_):
        """Silo sent no TMDB or IMDb id: its title and year find it."""
        film = {
            "type": "movie",
            "content_id": "movie-x",
            "title": "Klovn",
            "year": 2010,
            "tmdb_id": None,
            "imdb_id": None,
        }
        self.silo(FakeSilo(items=[film]))
        client = silo_sync.silo.client_for(self.user)
        outcome = silo_sync._record(
            self.user,
            client,
            "movie-x",
            {"played": True, "watched_at": datetime(2026, 11, 1, tzinfo=UTC)},
        )
        self.assertEqual(outcome, "recorded")
        self.assertTrue(
            Movie.objects.filter(user=self.user, item__media_id="1").exists()
        )

    @patch("app.providers.tmdb.find", return_value={})
    @patch("app.providers.tmdb.tv_with_seasons")
    def test_extras_tmdb_does_not_list_leave_the_list(self, tv_with_seasons, _find):
        """Silo's "season 0" extras with no TMDB episode are dropped, not listed."""
        from users.models import SiloUnmatched

        tv_with_seasons.return_value = {
            "season/0": {"episodes": [{"episode_number": 1}]}
        }
        extra = EPISODE | {
            "content_id": "episode-x-0-57",
            "season_number": 0,
            "episode_number": 57,
            "tvdb_id": None,
        }
        self.silo(FakeSilo(items=[extra, SERIES]))
        SiloUnmatched.objects.create(
            user=self.user, content_id="episode-x-0-57", reason="failed"
        )
        client = silo_sync.silo.client_for(self.user)
        outcome = silo_sync._record(
            self.user,
            client,
            "episode-x-0-57",
            {"played": True, "watched_at": datetime(2026, 11, 1, tzinfo=UTC)},
        )
        self.assertEqual(outcome, "special")
        self.assertFalse(SiloUnmatched.objects.filter(user=self.user).exists())
        self.assertTrue(silo_sync.special_on_tmdb("2190", 1))
        self.assertEqual(tv_with_seasons.call_count, 1)  # asked once for all its extras

    @patch("app.providers.tmdb.find", return_value={})
    @patch("app.providers.tmdb.tv", return_value={"related": {"seasons": []}})
    @patch("app.providers.tmdb.tv_with_seasons")
    def test_a_season_tmdb_lacks_is_not_on_tmdb_yet(self, tv_with_seasons, *_):
        """TMDB answers 404 for the season: listed as not on TMDB yet, tried again later."""
        from app.providers import services
        from users.models import SiloUnmatched

        error = MagicMock()
        error.response.status_code = 404
        tv_with_seasons.side_effect = services.ProviderAPIError("tmdb", error)
        later = EPISODE | {
            "content_id": "episode-x-5-1",
            "season_number": 5,
            "tvdb_id": None,
        }
        self.silo(FakeSilo(items=[later, SERIES]))
        client = silo_sync.silo.client_for(self.user)
        outcome = silo_sync._record(
            self.user,
            client,
            "episode-x-5-1",
            {"played": True, "watched_at": datetime(2026, 11, 1, tzinfo=UTC)},
        )
        self.assertEqual(outcome, "not on tmdb")
        self.assertEqual(
            SiloUnmatched.objects.get(user=self.user).reason, "not on tmdb"
        )

    @patch("integrations.silo_sync._record", return_value="recorded")
    def test_the_automatic_retry_tries_only_titles_due(self, record):
        """Titles tried in the last hours wait; older ones are tried, oldest first."""
        from datetime import timedelta

        from django.utils import timezone

        from integrations import tasks
        from users.models import SiloUnmatched

        self.silo(FakeSilo())
        old = SiloUnmatched.objects.create(
            user=self.user, content_id="old", reason="failed"
        )
        SiloUnmatched.objects.create(user=self.user, content_id="new", reason="failed")
        SiloUnmatched.objects.filter(pk=old.pk).update(
            last_tried_at=timezone.now() - timedelta(hours=7)
        )
        results = tasks.silo_retry_unmatched_all()
        self.assertEqual(results, {self.user.id: {"recorded": 1}})
        self.assertEqual([c.args[2] for c in record.call_args_list], ["old"])
        record.reset_mock()
        self.assertEqual(tasks.silo_retry_unmatched_all(), {})  # nothing due now
        record.assert_not_called()
