from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from app.models import TV, Episode, Item, MediaTypes, Movie, Season, Sources, Status
from app.tests.danish import DanishTestCase
from integrations import silo, silo_home, silo_notifications, silo_title
from integrations.imports import helpers

SILO = "https://silo.example"


def make_user(name="viewer"):
    user = get_user_model().objects.create_user(username=name, password="pw12345!")
    user.silo_api_key = helpers.encrypt("sa_key")
    user.silo_profile_id = "p1"
    user.save()
    return user


def add_movie(user, media_id="603", title="The Matrix", days_ago=1, score=None):
    item, _ = Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.MOVIE.value,
        defaults={"title": title, "image": "img"},
    )
    return Movie.objects.create(
        item=item,
        user=user,
        status=Status.COMPLETED.value,
        score=score,
        end_date=timezone.now() - timedelta(days=days_ago),
    )


def add_episodes(user, tv_id="1399", title="Game of Thrones", count=3, days_ago=1):
    tv_item, _ = Item.objects.get_or_create(
        media_id=tv_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.TV.value,
        defaults={"title": title, "image": "img"},
    )
    season_item, _ = Item.objects.get_or_create(
        media_id=tv_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.SEASON.value,
        season_number=1,
        defaults={"title": title, "image": "img"},
    )
    tv = TV.objects.filter(item=tv_item, user=user).first() or TV.objects.create(
        item=tv_item,
        user=user,
        status=Status.IN_PROGRESS.value,
    )
    season = Season.objects.filter(
        item=season_item, user=user
    ).first() or Season.objects.create(
        item=season_item,
        user=user,
        related_tv=tv,
        status=Status.COMPLETED.value,
    )
    for number in range(1, count + 1):
        episode_item, _ = Item.objects.get_or_create(
            media_id=tv_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=number,
            defaults={"title": title, "image": "img"},
        )
        Episode.objects.create(
            item=episode_item,
            related_season=season,
            end_date=timezone.now() - timedelta(days=days_ago, minutes=60 - number),
        )
    # Saving episodes recalculates the season; the test season is finished
    Season.objects.filter(pk=season.pk).update(status=Status.COMPLETED.value)
    return tv


class VersionsTests(DanishTestCase):
    """What Silo has of a title, as badges."""

    def test_versions_summary(self):
        """Resolutions, HDR and Danish audio/subtitles are picked out."""
        summary = silo_title.versions_summary(
            {
                "versions": [
                    {
                        "resolution": "2160p",
                        "hdr": True,
                        "audio_tracks": [{"language": "dan"}, {"language": "eng"}],
                        "subtitle_tracks": [{"language": "da"}],
                    },
                    {
                        "resolution": "1080p",
                        "hdr": False,
                        "audio_tracks": [{"language": "eng"}],
                    },
                ],
                "subtitles": [{"language": "sv"}],
            },
        )
        self.assertEqual(summary["resolutions"], ["4K", "1080p"])
        self.assertTrue(summary["hdr"])
        self.assertEqual(summary["audio"], ["Dansk", "Engelsk"])
        self.assertTrue(summary["danish_audio"])
        self.assertTrue(summary["danish_subtitles"])
        self.assertIn("Svensk", summary["subtitles"])


@override_settings(SILO_URL=SILO)
class RequestTests(DanishTestCase):
    """Requesting titles that are not in Silo."""

    def setUp(self):
        """A connected user and a fake client."""
        cache.clear()
        self.user = make_user()
        self.client_fake = MagicMock()
        patcher = patch("integrations.silo.client_for", return_value=self.client_fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_old_key_asks_to_sign_in_again(self):
        """A key without the requests scope gets a clear hint, not an error."""
        self.client_fake.get.side_effect = silo.SiloAuthError("no")
        self.assertEqual(
            silo_title.request_state(self.client_fake, "movie", "1"),
            {"needs_login": True},
        )

    def test_make_request_posts_the_title(self):
        """A requestable title is posted with its TMDB details."""
        self.client_fake.get.return_value = {
            "title": "Flow",
            "year": 2024,
            "poster_path": "/p.jpg",
            "availability": "missing",
            "request": {"requestable": True},
        }
        ok, message = silo_title.make_request(self.user, "movie", "823219")

        self.assertTrue(ok)
        self.assertIn("Flow", message)
        path, payload = self.client_fake.post.call_args.args
        self.assertEqual(path, "/requests")
        self.assertEqual(payload["media_type"], "movie")
        self.assertEqual(payload["tmdb_id"], 823219)
        self.assertEqual(payload["poster_path"], "/p.jpg")

    def test_my_requests_rows(self):
        """Requests are listed with Danish states and Silo links."""
        self.client_fake.requests_mine.return_value = [
            {
                "title": "Flow",
                "state": "available",
                "library_content_id": "movie-tmdb-1",
                "media_type": "movie",
                "poster_path": "/p.jpg",
            },
        ]
        rows = silo_title.my_requests(self.user)
        self.assertEqual(rows[0]["state_label"], "Tilgængelig")
        self.assertEqual(rows[0]["silo_url"], f"{SILO}/item/movie-tmdb-1")


class HomeRowTests(DanishTestCase):
    """Rate-it and popular rows."""

    def setUp(self):
        """Two users with some history."""
        cache.clear()
        self.user = make_user()
        self.other = make_user("bobsen")

    def test_rating_prompts_and_rate(self):
        """Unrated recent titles are asked about; rating removes the prompt."""
        movie = add_movie(self.user)
        tv = add_episodes(self.user)
        prompts = silo_home.rating_prompts(self.user)
        kinds = {(p["media_type"], p["pk"]) for p in prompts}
        self.assertEqual(kinds, {("movie", movie.pk), ("tv", tv.pk)})

        with patch("integrations.tasks.silo_push_title.delay"):
            silo_home.rate(self.user, "movie", movie.pk, 8)
        silo_home.skip_rating(self.user, "tv", tv.pk)

        self.assertEqual(silo_home.rating_prompts(self.user), [])
        movie.refresh_from_db()
        self.assertEqual(movie.score, 8)

    def test_a_rewatched_movie_is_asked_about_once(self):
        """Two plays of one movie give one card, for the latest play."""
        add_movie(self.user, days_ago=5)
        latest = add_movie(self.user, days_ago=1)
        prompts = silo_home.rating_prompts(self.user)
        self.assertEqual(
            [(p["media_type"], p["pk"]) for p in prompts], [("movie", latest.pk)]
        )

    def test_rating_one_play_settles_the_title(self):
        """Rating the latest play does not bring the older play up."""
        add_movie(self.user, days_ago=5)
        latest = add_movie(self.user, days_ago=1)
        with patch("integrations.tasks.silo_push_title.delay"):
            silo_home.rate(self.user, "movie", latest.pk, 9)
        self.assertEqual(silo_home.rating_prompts(self.user), [])

    def test_skipping_one_play_settles_the_title(self):
        """Skipping the latest play does not bring the older play up."""
        add_movie(self.user, days_ago=5)
        latest = add_movie(self.user, days_ago=1)
        silo_home.skip_rating(self.user, "movie", latest.pk)
        self.assertEqual(silo_home.rating_prompts(self.user), [])

    def test_an_earlier_score_counts(self):
        """A title rated on an earlier watch is not asked about again."""
        add_movie(self.user, days_ago=40, score=7)
        add_movie(self.user, days_ago=1)
        self.assertEqual(silo_home.rating_prompts(self.user), [])

    def test_popular_counts_viewers_not_names(self):
        """Popular ranks by how many users watched, and shows no names."""
        add_movie(self.user)
        add_movie(self.other)
        add_movie(self.user, media_id="550", title="Fight Club")
        rows = silo_home.popular()
        self.assertEqual(rows[0]["title"], "The Matrix")
        self.assertEqual(rows[0]["viewers"], 2)
        self.assertNotIn("bobsen", str(rows))
        self.assertNotIn("viewer'", str(rows))


class NotificationTests(DanishTestCase):
    """Silo notifications."""

    def setUp(self):
        """Notifications are cached per user; start each test without."""
        cache.clear()

    def test_rows_and_unread(self):
        """Notifications get Danish labels; unread ones are marked."""
        user = make_user()
        fake = MagicMock()
        fake.get.return_value = {
            "items": [
                {
                    "type": "new_episode",
                    "series_title": "Severance",
                    "season_number": 2,
                    "episode_number": 3,
                    "episode_id": "episode-tvdb-1-2-3",
                    "read_at": None,
                },
            ]
        }
        with patch("integrations.silo.client_for", return_value=fake):
            rows = silo_notifications.notifications(user)
        self.assertEqual(rows[0]["label"], "Nyt afsnit")
        self.assertTrue(rows[0]["unread"])

    def test_mark_all_read_sends_the_cutoff(self):
        """Silo needs the inbox's read cutoff as "through", or it refuses."""
        user = make_user()
        fake = MagicMock()
        fake.get.return_value = {"items": [], "read_cutoff": "cutoff-123"}
        with patch("integrations.silo.client_for", return_value=fake):
            silo_notifications.mark_all_read(user)
        fake.post.assert_called_once_with(
            "/notifications/read-all", {"through": "cutoff-123"}
        )


class PageTests(DanishTestCase):
    """The new pages render."""

    def setUp(self):
        """A logged-in user with a little history; Silo unavailable."""
        cache.clear()
        self.user = make_user()
        add_movie(self.user, score=9)
        add_episodes(self.user, count=4)
        self.client.force_login(self.user)
        patcher = patch("integrations.silo.client_for", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_wrapped(self):
        """Wrapped shows the year's numbers and the top series."""
        page = self.client.get(reverse("wrapped_year", args=[timezone.now().year]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "SiloTrack Wrapped")
        self.assertContains(page, "Game of Thrones")
        self.assertContains(page, "The Matrix")
        self.assertEqual(page.context["w"]["episodes"], 4)

    def test_statistics_insights(self):
        """The statistics page has the new insights."""
        page = self.client.get(reverse("statistics"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Hvornår du ser")
        self.assertGreaterEqual(page.context["insights"]["current_streak"], 1)

    def test_home_rows_and_pages(self):
        """Home rows and the Silo pages answer without Silo."""
        for name in (
            "home_new_episodes",
            "home_rate",
            "home_popular",
            "silo_my_requests",
            "silo_notifications",
            "silo_unread_badge",
        ):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        home = self.client.get(reverse("home"))
        self.assertContains(home, "home/new-episodes")
        self.assertNotContains(home, 'data-status="1"')

    def test_title_panel_needs_known_type(self):
        """The panel refuses unknown media types."""
        bad = self.client.get(
            reverse("silo_title_panel"), {"media_type": "game", "media_id": "1"}
        )
        self.assertEqual(bad.status_code, 400)


class RequestNotificationTests(DanishTestCase):
    """Silo's request notifications carry the title in their event data."""

    def setUp(self):
        """Notifications are cached per user; start each test without."""
        cache.clear()

    def test_request_fulfilled_gets_title_from_the_request(self):
        """A dotted type gets a Danish label; the title comes from the request."""
        user = make_user()
        fake = MagicMock()

        def get(path, **_params):
            if path == "/notifications":
                return {
                    "items": [
                        {
                            "type": "request.fulfilled",
                            "read_at": None,
                            "reason_flags": {"request_id": "r1"},
                        }
                    ]
                }
            return {"title": "Flow", "library_content_id": "movie-tmdb-823219"}

        fake.get.side_effect = get
        with patch("integrations.silo.client_for", return_value=fake):
            rows = silo_notifications.notifications(user)
        self.assertEqual(rows[0]["label"], "Dit ønske er klar")
        self.assertEqual(rows[0]["title"], "Flow")
        self.assertTrue(rows[0]["url"].endswith("/item/movie-tmdb-823219"))

    def test_title_in_event_data(self):
        """A title in the event data is used directly."""
        user = make_user()
        fake = MagicMock()
        fake.get.return_value = {
            "items": [
                {"type": "request.approved", "reason_flags": {"media_title": "Dune"}},
            ]
        }
        with patch("integrations.silo.client_for", return_value=fake):
            rows = silo_notifications.notifications(user)
        self.assertEqual(rows[0]["title"], "Dune")
        self.assertEqual(rows[0]["label"], "Dit ønske er godkendt")


class HistoryProbeTests(DanishTestCase):
    """The admin's Silo check counts what an import could find."""

    def test_counts_and_sources(self):
        """Finished, in progress and history entries are counted by source."""
        from integrations import silo_sync

        user = make_user()
        fake = MagicMock()

        def paginate(path, **params):
            if path == "/progress" and params.get("status") == "completed":
                return iter([{}] * 3)
            if path == "/progress":
                return iter([{}])
            return iter(
                [
                    {
                        "watch": {
                            "source": "import",
                            "watched_at": "2026-11-30T10:00:00Z",
                        }
                    },
                    {"watch": {"source": "playback"}},
                ]
            )

        fake.paginate.side_effect = paginate
        with patch("integrations.silo.client_for", return_value=fake):
            probe = silo_sync.history_probe(user)
        self.assertEqual(probe["completed"], 3)
        self.assertEqual(probe["in_progress"], 1)
        self.assertEqual(probe["history"], 2)
        self.assertEqual(probe["sources"], {"import": 1, "playback": 1})
        self.assertEqual(probe["latest"], "2026-11-30T10:00:00Z")
