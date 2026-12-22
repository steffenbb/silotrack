from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from app.models import Movie
from integrations import silo_now_playing, silo_server, silo_sync
from integrations.imports import helpers
from integrations.tests.test_silo_sync import MOVIE, PROFILE, SILO, FakeSilo

LIVE = {
    "profile_id": "p1",
    "media_item_id": "movie-1",
    "media_title": "Arrival",
    "series_title": "",
    "position_seconds": 600,
    "file_duration": 6000,
    "is_paused": False,
    "client_label": "Stue-TV",
    "poster_url": "/poster.jpg",
    "updated_at": "2026-12-03T18:00:00Z",
}


def answer(status, payload=None):
    """Build a fake requests response."""
    fake = MagicMock()
    fake.status_code = status
    fake.ok = 200 <= status < 300
    fake.json.return_value = payload or {}
    return fake


@override_settings(SILO_URL=SILO)
class ServerReadTests(TestCase):
    """Reading Silo's server-wide admin endpoints with the manager login."""

    def setUp(self):
        """Start with nothing cached and a sign-in that always works."""
        cache.clear()
        patcher = patch.object(silo_server, "_sign_in", return_value=("account", 600))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("integrations.silo_onboard.sign_out")
        self.sign_out = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(
            silo_server,
            "_organization_session",
            return_value=("organization", 600),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sessions_are_read_once_for_everyone(self):
        """One call serves every user for a few seconds."""
        body = {"items": [LIVE], "page": {"has_more": False}}
        with patch(
            "integrations.silo_server.requests.get", return_value=answer(200, body)
        ) as get:
            self.assertEqual(silo_server.live_sessions(), [LIVE])
            self.assertEqual(silo_server.live_sessions(), [LIVE])
        self.assertEqual(get.call_count, 1)

    def test_the_organization_session_is_tried_when_the_account_is_refused(self):
        """The login's own session may not be enough; its organization's may be."""

        def get(url, headers, **_):
            token = headers["Authorization"].removeprefix("Bearer ")
            if token == "account":
                return answer(403)
            return answer(200, {"items": [], "page": {}})

        with patch("integrations.silo_server.requests.get", side_effect=get):
            self.assertEqual(silo_server.live_sessions(), [])
        self.assertEqual(cache.get(silo_server.KIND_KEY), "organization")

    def test_a_refusal_is_remembered_and_means_unknown(self):
        """When Silo says no, callers get None and Silo is not asked again soon."""
        with patch(
            "integrations.silo_server.requests.get", return_value=answer(403)
        ) as get:
            self.assertIsNone(silo_server.live_sessions())
            calls = get.call_count
            self.assertIsNone(silo_server.live_sessions())
        self.assertEqual(get.call_count, calls)
        self.assertEqual(silo_server.status()["state"], "refused")
        # The refused Silo session is signed out, not left open
        self.sign_out.assert_called_with("account")

    def test_history_is_filtered_to_the_profile_and_newer_finishes(self):
        """Only this profile's finishes after the bookmark, newest first."""
        since = datetime(2026, 12, 1, tzinfo=UTC)
        body = {
            "items": [
                {
                    "profile_id": "p1",
                    "media_item_id": "a",
                    "ended_at": "2026-12-02T10:00:00Z",
                },
                {
                    "profile_id": "p2",
                    "media_item_id": "b",
                    "ended_at": "2026-12-02T11:00:00Z",
                },
                {
                    "profile_id": "p1",
                    "media_item_id": "c",
                    "ended_at": "2026-12-03T10:00:00Z",
                },
                {
                    "profile_id": "p1",
                    "media_item_id": "d",
                    "ended_at": "2026-12-01T00:00:00Z",
                },
            ],
            "page": {},
        }
        with patch(
            "integrations.silo_server.requests.get", return_value=answer(200, body)
        ) as get:
            found = silo_server.finished_since("p1", since)
        self.assertEqual([item for item, _ in found], ["c", "a"])
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["profile_id"], "p1")
        self.assertEqual(params["completed"], "true")

    def test_no_manager_login_means_unknown(self):
        """Without a saved login nothing is asked."""
        with patch.object(
            silo_server,
            "_sign_in",
            side_effect=silo_server.Unavailable("no manager login"),
        ):
            self.assertIsNone(silo_server.finished_since("p1", None))


@override_settings(SILO_URL=SILO)
class NowPlayingFromServerTests(TestCase):
    """The Home page's panel uses the server-wide list first."""

    def setUp(self):
        """Create a connected user."""
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer", password="x"
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = "p1"
        self.user.save()

    def test_the_server_list_is_used_when_it_has_the_profile(self):
        """The user's own key is not asked at all."""
        with (
            patch.object(silo_server, "live_sessions", return_value=[LIVE]),
            patch("integrations.silo.requests.request") as own_key,
        ):
            playing = silo_now_playing.now_playing(self.user)
        own_key.assert_not_called()
        self.assertEqual(playing["title"], "Arrival")
        self.assertEqual(playing["device"], "Stue-TV")
        self.assertEqual(playing["percent"], 10)

    def test_does_not_fall_back_when_the_server_list_has_nothing_for_the_profile(self):
        """An authoritative server list without this profile means idle ({}), no per-user fallback."""
        other = {**LIVE, "profile_id": "p2"}
        for sessions in ([], [other]):
            cache.clear()
            with (
                patch.object(silo_server, "live_sessions", return_value=sessions),
                patch("integrations.silo.requests.request") as own_key,
            ):
                playing = silo_now_playing.now_playing(self.user)
            own_key.assert_not_called()
            self.assertEqual(playing, {})

    def test_falls_back_when_the_server_cannot_be_asked(self):
        """None from the server means the user's own key is used as before."""
        with (
            patch.object(silo_server, "live_sessions", return_value=None),
            patch(
                "integrations.silo.requests.request",
                return_value=answer(200, {"items": []}),
            ) as own_key,
        ):
            self.assertEqual(silo_now_playing.now_playing(self.user), {})
        own_key.assert_called()


@override_settings(SILO_URL=SILO)
@patch(
    "app.providers.tmdb.movie",
    return_value={"title": "The Matrix", "image": "img", "max_progress": 1},
)
class SyncFromServerHistoryTests(TestCase):
    """The ongoing sync reads the server-wide history first."""

    def setUp(self):
        """Create a connected user with a bookmark."""
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer",
            password="x",
            anime_enabled=False,
        )
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = PROFILE
        self.user.silo_synced_until = datetime(2026, 12, 1, tzinfo=UTC)
        self.user.save()
        self.fake = FakeSilo(items=[MOVIE])
        patcher = patch("integrations.silo.requests.request", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def watches(self):
        """The user's movie end dates."""
        return list(
            Movie.objects.filter(user=self.user).values_list("end_date", flat=True)
        )

    def test_finishes_from_the_server_history_are_recorded(self, _movie):
        """Every finish there is a watch, and the bookmark moves to the newest."""
        finished = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
        with patch.object(
            silo_server,
            "finished_since",
            return_value=[(MOVIE["content_id"], finished)],
        ) as history:
            counts = silo_sync.import_from_silo(
                self.user, since=self.user.silo_synced_until
            )

        history.assert_called_once_with(PROFILE, datetime(2026, 12, 1, tzinfo=UTC))
        self.assertEqual(counts, {"recorded": 1})
        self.assertEqual(self.watches(), [finished])
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_synced_until, finished)

    def test_empty_server_history_does_not_fall_back_to_progress_list(self, _movie):
        """An authoritative empty [] from finished_since() does not fall back to /progress?status=completed."""
        self.fake.progress = [
            {
                "media_item_id": MOVIE["content_id"],
                "updated_at": "2026-12-02T21:00:00Z",
            },
        ]
        with patch.object(silo_server, "finished_since", return_value=[]):
            counts = silo_sync.import_from_silo(
                self.user,
                since=datetime(2026, 12, 1, tzinfo=UTC),
                include_started=False,
            )
        self.assertEqual(counts, {})
        self.assertEqual(self.watches(), [])

    def test_unavailable_history_falls_back_to_the_progress_list(self, _movie):
        """None from finished_since() falls back to the profile's own completed list."""
        self.fake.progress = [
            {
                "media_item_id": MOVIE["content_id"],
                "updated_at": "2026-12-02T21:00:00Z",
            },
        ]
        with patch.object(silo_server, "finished_since", return_value=None):
            counts = silo_sync.import_from_silo(
                self.user,
                since=datetime(2026, 12, 1, tzinfo=UTC),
            )
        self.assertEqual(counts, {"recorded": 1})

    def test_the_full_import_does_not_use_the_server_history(self, _movie):
        """A first import reads the whole progress list as before."""
        with patch.object(silo_server, "finished_since") as history:
            silo_sync.import_from_silo(self.user)
        history.assert_not_called()
