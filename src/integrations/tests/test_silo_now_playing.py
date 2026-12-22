from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from integrations import silo_now_playing
from integrations.imports import helpers

SILO = "https://silo.example"
NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
MOVIE = {
    "type": "movie",
    "title": "Your Christmas or Mine 2",
    "poster_url": "/api/v2/images/poster.jpg",
}


def response(status, payload=None):
    """Build a fake requests response."""
    fake = MagicMock()
    fake.status_code = status
    fake.ok = 200 <= status < 300
    fake.content = b"{}"
    fake.json.return_value = payload or {}
    return fake


@override_settings(SILO_URL=SILO)
@patch("integrations.silo_now_playing.timezone.now", return_value=NOW)
class NowPlayingTests(TestCase):
    """The Home page's live Silo playback panel."""

    def setUp(self):
        """Create a connected, logged-in user and clear cached lookups."""
        cache.clear()
        self.credentials = {"username": "viewer", "password": "pw12345!"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = "p1"
        self.user.save()
        self.client.login(**self.credentials)

    def silo(self, sessions_status=403, sessions=(), progress=()):
        """Patch Silo's answers to the two sources."""

        def request(method, url, **kwargs):
            path = url.removeprefix(f"{SILO}/api/v2")
            if path == "/profiles/household/sessions":
                return response(sessions_status, {"items": list(sessions)})
            if path == "/progress":
                return response(200, {"items": list(progress)})
            if path.startswith("/catalog/items/"):
                return response(200, MOVIE)
            return response(404)

        patcher = patch("integrations.silo.requests.request", side_effect=request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def progress(self, seconds_ago):
        """Return an in-progress entry last moved this many seconds before NOW."""
        updated = (NOW - timedelta(seconds=seconds_ago)).isoformat()
        return {
            "media_item_id": "movie-tmdb-1176139",
            "position_seconds": 4140,
            "duration_seconds": 6061,
            "updated_at": updated,
        }

    def test_recent_progress_is_playing(self, _now):
        """A position that moved seconds ago means it is playing."""
        self.silo(progress=[self.progress(10)])

        playing = silo_now_playing.now_playing(self.user)

        self.assertEqual(playing["title"], "Your Christmas or Mine 2")
        self.assertFalse(playing["paused"])
        self.assertEqual(playing["percent"], 68)
        self.assertEqual(playing["poster_url"], f"{SILO}/api/v2/images/poster.jpg")

    def test_still_progress_is_paused(self, _now):
        """A position that stopped moving a few minutes ago means paused."""
        self.silo(progress=[self.progress(5 * 60)])

        self.assertTrue(silo_now_playing.now_playing(self.user)["paused"])

    def test_old_progress_is_not_shown(self, _now):
        """Something left half-watched hours ago is not 'now playing'."""
        self.silo(progress=[self.progress(2 * 3600)])

        self.assertEqual(silo_now_playing.now_playing(self.user), {})

    def test_paused_in_app_is_paused(self, now):
        """Silo keeps writing a paused entry; a position that stays put is paused."""
        self.silo(progress=[self.progress(5)])
        self.assertFalse(silo_now_playing.now_playing(self.user)["paused"])

        # A minute later the entry was written again, at the same position
        later = NOW + timedelta(minutes=1)
        now.return_value = later
        cache.delete(f"silo-now-playing-{self.user.id}")
        entry = self.progress(5)
        entry["updated_at"] = (later - timedelta(seconds=5)).isoformat()
        self.silo(progress=[entry])

        self.assertTrue(silo_now_playing.now_playing(self.user)["paused"])

    def test_moving_position_stays_playing(self, now):
        """Between lookups the position moved, so it is still playing."""
        self.silo(progress=[self.progress(5)])
        silo_now_playing.now_playing(self.user)

        later = NOW + timedelta(seconds=20)
        now.return_value = later
        cache.delete(f"silo-now-playing-{self.user.id}")
        entry = self.progress(5)
        entry["position_seconds"] += 20
        entry["updated_at"] = (later - timedelta(seconds=3)).isoformat()
        self.silo(progress=[entry])

        self.assertFalse(silo_now_playing.now_playing(self.user)["paused"])

    def test_paused_for_an_hour_is_hidden(self, now):
        """A play paused in the app for over an hour is no longer shown."""
        self.silo(progress=[self.progress(5)])
        silo_now_playing.now_playing(self.user)

        for minutes in (1, 61):
            later = NOW + timedelta(minutes=minutes)
            now.return_value = later
            cache.delete(f"silo-now-playing-{self.user.id}")
            entry = self.progress(5)
            entry["updated_at"] = (later - timedelta(seconds=5)).isoformat()
            self.silo(progress=[entry])
            playing = silo_now_playing.now_playing(self.user)

        self.assertEqual(playing, {})

    def test_live_sessions_are_used_when_the_key_allows(self, _now):
        """With Silo's now-playing permission the exact session is shown."""
        self.silo(
            sessions_status=200,
            sessions=[
                {
                    "profile_id": "someone-else",
                    "media_title": "Other",
                    "updated_at": "2026-11-30T17:59:59Z",
                },
                {
                    "profile_id": "p1",
                    "media_title": "The One Where",
                    "series_title": "Friends",
                    "season_number": 1,
                    "episode_number": 2,
                    "position_seconds": 600,
                    "file_duration": 1200,
                    "is_paused": True,
                    "client_label": "Silo for Apple TV",
                    "updated_at": "2026-11-30T17:59:58Z",
                },
            ],
        )

        playing = silo_now_playing.now_playing(self.user)

        self.assertEqual(playing["title"], "Friends")
        self.assertEqual(playing["episode_number"], 2)
        self.assertTrue(playing["paused"])
        self.assertEqual(playing["device"], "Silo for Apple TV")
        self.assertEqual(playing["percent"], 50)

    def test_panel_renders_on_home_partial(self, _now):
        """The polled partial shows the title and state, and is empty otherwise."""
        self.silo(progress=[self.progress(10)])
        response_ = self.client.get(reverse("silo_now_playing"))
        self.assertContains(response_, "Your Christmas or Mine 2")
        self.assertContains(response_, "1:09:00 / 1:41:01")

        cache.clear()
        self.silo(progress=[])
        empty = self.client.get(reverse("silo_now_playing"))
        self.assertEqual(empty.content, b"")

    def test_unreadable_key_is_not_connected(self, _now):
        """A key that cannot be decrypted means unknown, not a crash."""
        self.user.silo_api_key = "not-encrypted"
        self.user.save()

        self.assertIsNone(silo_now_playing.now_playing(self.user))
        self.assertEqual(self.client.get(reverse("silo_now_playing")).content, b"")


@override_settings(SILO_URL=SILO)
class ContinueInSiloTests(TestCase):
    """The Continue in Silo row and the Open in Silo link."""

    def setUp(self):
        """Create a connected, logged-in user."""
        cache.clear()
        self.credentials = {"username": "viewer", "password": "pw12345!"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = "p1"
        self.user.save()
        self.client.login(**self.credentials)

    def silo(self):
        """Patch Silo with a home layout, its Continue Watching items, a catalog."""

        def request(method, url, **kwargs):
            path = url.removeprefix(f"{SILO}/api/v2")
            if path == "/home/layout":
                return response(
                    200,
                    {
                        "sections": [
                            {
                                "id": "listen",
                                "section_type": "continue_watching",
                                "title_key": "home.section.continueListening",
                            },
                            {"id": "cw", "section_type": "continue_watching"},
                        ],
                    },
                )
            if path == "/home/sections/cw/items":
                return response(
                    200,
                    {
                        "items": [
                            {
                                "type": "episode",
                                "series_title": "Rick and Morty",
                                "season_number": 9,
                                "episode_number": 5,
                                "item_source": "next_up",
                                "play_content_id": "episode-tvdb-275274-9-5",
                                "poster_url": "/art.jpg",
                            },
                            {
                                "type": "movie",
                                "title": "Inception",
                                "item_source": "in_progress",
                                "position_seconds": 600,
                                "duration_seconds": 1200,
                                "content_id": "movie-tmdb-27205",
                            },
                        ],
                    },
                )
            if path == "/catalog/items/movie-tmdb-27205":
                return response(200, {"type": "movie", "title": "Inception"})
            return response(404)

        patcher = patch("integrations.silo.requests.request", side_effect=request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_continue_row_links_to_silo(self):
        """Next-up episodes and resumable movies link to play in Silo."""
        self.silo()

        page = self.client.get(reverse("silo_continue"))

        self.assertContains(page, "Rick and Morty")
        self.assertContains(page, "S09E05")
        self.assertContains(page, "Next episode")
        self.assertContains(page, f"{SILO}/watch/episode-tvdb-275274-9-5")
        self.assertContains(page, f"{SILO}/watch/movie-tmdb-27205")
        self.assertContains(page, "width: 50%")
        self.assertContains(page, f"{SILO}/art.jpg")

    def test_open_in_silo_link(self):
        """A tracked title in the local Silo catalog gets an Open in Silo link with 0 Silo calls."""
        from django.template import Context, Template
        from django.test import RequestFactory
        from django.utils import timezone

        from app.models import Item
        from integrations import silo_catalog
        from users.models import SiloTitle, SiloVisible

        silo_catalog.forget_memory()
        SiloTitle.objects.create(
            content_id="movie-tmdb-27205",
            media_type="movie",
            tmdb_id="27205",
            title="Inception",
            last_seen_at=timezone.now(),
        )
        SiloVisible.objects.create(
            user=self.user,
            content_ids=["movie-tmdb-27205"],
            full_at=timezone.now(),
        )

        request = RequestFactory().get("/")
        request.user = self.user
        template = Template("{% load silo_tags %}{% silo_item_url media %}")

        def render(media_id):
            media = Item(media_id=media_id, source="tmdb", media_type="movie")
            return template.render(Context({"request": request, "media": media}))

        with patch("integrations.silo.requests.request") as live_call:
            self.assertEqual(render("27205"), f"{SILO}/item/movie-tmdb-27205")
            self.assertEqual(render("999"), "")

            # Title pages pass the metadata dict instead of a model
            details = {"media_id": "27205", "source": "tmdb", "media_type": "movie"}
            self.assertEqual(
                template.render(Context({"request": request, "media": details})),
                f"{SILO}/item/movie-tmdb-27205",
            )
        live_call.assert_not_called()
