from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from app import admin_stats
from app.models import TV, Episode, Item, MediaTypes, Movie, Season, Sources, Status


class GrantAdminsTests(TestCase):
    """The startup command gives admin access to ADMIN_USERNAMES."""

    @override_settings(ADMIN_USERNAMES=["boss", "nobody"])
    def test_grants_listed_accounts_only(self):
        """Listed accounts become staff superusers; others are untouched."""
        user_model = get_user_model()
        boss = user_model.objects.create_user(username="boss", password="x")
        viewer = user_model.objects.create_user(username="viewer", password="x")
        out = StringIO()

        call_command("grant_admins", stdout=out)
        call_command("grant_admins", stdout=out)  # repeat runs are harmless

        boss.refresh_from_db()
        viewer.refresh_from_db()
        self.assertTrue(boss.is_staff)
        self.assertTrue(boss.is_superuser)
        self.assertFalse(viewer.is_staff)
        self.assertIn("no account named 'nobody'", out.getvalue())
        self.assertEqual(out.getvalue().count("boss now has admin access"), 1)


class WatchDataMixin:
    """Users and watch records for the statistics and latest-tracked tests."""

    def setUp(self):
        """Create two users with some watches."""
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(username="boss", password="x")
        self.viewer = user_model.objects.create_user(username="viewer", password="x")

    def watch_movie(self, user, media_id, title, when):
        """Record a finished movie."""
        item, _ = Item.objects.get_or_create(
            media_id=media_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            defaults={"title": title, "image": "img"},
        )
        Movie.objects.create(
            item=item,
            user=user,
            status=Status.COMPLETED.value,
            progress=1,
            end_date=when,
        )

    def watch_episode(self, user, when):
        """Record one episode of a show."""
        show = Item.objects.get_or_create(
            media_id="2190",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            defaults={"title": "South Park", "image": "img"},
        )[0]
        season_item = Item.objects.get_or_create(
            media_id="2190",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=1,
            defaults={"title": "South Park", "image": "img"},
        )[0]
        episode_item = Item.objects.get_or_create(
            media_id="2190",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=1,
            defaults={"title": "South Park", "image": "img"},
        )[0]
        # bulk_create skips the save() hooks, which would fetch TMDB metadata
        tv = (
            TV.objects.filter(item=show, user=user).first()
            or TV.objects.bulk_create(
                [TV(item=show, user=user, status=Status.IN_PROGRESS.value)],
            )[0]
        )
        season = Season.objects.filter(item=season_item, user=user).first()
        if season is None:
            season = Season.objects.bulk_create(
                [
                    Season(
                        item=season_item,
                        user=user,
                        related_tv=tv,
                        status=Status.IN_PROGRESS.value,
                    ),
                ],
            )[0]
        Episode.objects.bulk_create(
            [Episode(item=episode_item, related_season=season, end_date=when)],
        )


@patch(
    "app.providers.services.get_media_metadata",
    return_value={"max_progress": 1, "title": "x", "image": "img"},
)
@override_settings(ROOT_URLCONF="app.tests.admin_urls")
class StatisticsViewTests(WatchDataMixin, TestCase):
    """The admin statistics page summarises every user's watching."""

    def render(self):
        """Render the page as the admin."""
        request = RequestFactory().get("/admin/statistik/")
        request.user = self.admin
        response = admin_stats.statistics_view(request)
        response.render()
        return response

    def test_page_shows_totals_and_top_titles(self, _metadata):
        """Totals, per-user rows and the most watched titles appear."""
        now = timezone.now()
        old = datetime(2025, 1, 1, tzinfo=UTC)
        self.watch_movie(self.admin, "603", "The Matrix", now - timedelta(days=1))
        self.watch_movie(self.viewer, "603", "The Matrix", old)
        self.watch_movie(self.viewer, "27205", "Inception", old)
        self.watch_episode(self.viewer, now - timedelta(days=2))
        self.watch_episode(self.admin, old)

        response = self.render()
        content = response.content.decode()
        context = response.context_data

        self.assertEqual(context["totals"]["movies"], 3)
        self.assertEqual(context["totals"]["episodes"], 2)
        self.assertEqual(context["totals"]["active"], 2)
        top = list(context["top_movies"])
        self.assertEqual(top[0]["item__title"], "The Matrix")
        self.assertEqual(top[0]["viewers"], 2)
        shows = list(context["top_shows"])
        self.assertEqual(shows[0]["viewers"], 2)
        rows = {row["user"].username: row for row in context["users"]}
        self.assertEqual(rows["viewer"]["movies"], 2)
        self.assertEqual(rows["viewer"]["recent"], 1)
        self.assertEqual(len(context["activity"]), admin_stats.ACTIVITY_DAYS)
        self.assertIn("South Park", content)
        self.assertIn("Inception", content)

    def test_empty_server(self, _metadata):
        """With nothing watched the page still renders."""
        response = self.render()
        self.assertContains(response, "Nothing watched yet.", count=2)


@override_settings(
    SILO_BRIDGE_STATUS_URL="http://bridge.test/",
    ROOT_URLCONF="app.tests.admin_urls",
)
class NowWatchingViewTests(TestCase):
    """The admin's watching-now page lists connected users and their sync."""

    def setUp(self):
        """Create an admin and two connected users."""
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(username="boss", password="x")
        self.watcher = user_model.objects.create_user(username="watcher", password="x")
        self.watcher.silo_profile_id = "p1"
        self.watcher.silo_profile_name = "Watcher"
        self.watcher.save()
        self.idle = user_model.objects.create_user(username="idle", password="x")
        self.idle.silo_profile_id = "p2"
        self.idle.silo_last_error = "Silo no longer accepts your API key."
        self.idle.save()

    def render(self):
        """Render the page as the admin."""
        request = RequestFactory().get("/admin/ser-nu/")
        request.user = self.admin
        response = admin_stats.now_watching_view(request)
        response.render()
        return response

    @patch("app.admin_stats.requests.get")
    @patch("app.admin_stats.silo_now_playing.now_playing")
    def test_lists_watchers_first_with_bridge_mode(self, mock_playing, mock_get):
        """Watching users come first, with progress, state and bridge mode."""

        def playing(user):
            if user.username == "watcher":
                return {
                    "title": "Your Christmas or Mine 2",
                    "episode_number": None,
                    "season_number": None,
                    "paused": False,
                    "percent": 69,
                    "device": "",
                }
            return {}

        mock_playing.side_effect = playing
        mock_get.return_value.json.return_value = {
            "users": {"watcher": {"mode": "polling"}, "idle": {"mode": "key rejected"}},
        }

        response = self.render()
        rows = response.context_data["rows"]
        content = response.content.decode()

        self.assertEqual(response.context_data["watching"], 1)
        self.assertEqual([row["user"].username for row in rows], ["watcher", "idle"])
        self.assertIn("Your Christmas or Mine 2", content)
        self.assertIn("69%", content)
        self.assertIn("Polling every minute", content)
        self.assertIn("Key rejected", content)
        self.assertIn("Silo no longer accepts your API key.", content)

    @patch(
        "app.admin_stats.requests.get",
        side_effect=requests.ConnectionError,
    )
    @patch("app.admin_stats.silo_now_playing.now_playing", return_value={})
    def test_unreachable_bridge_is_reported(self, _playing, _get):
        """If the bridge does not answer, the page says so instead of failing."""
        response = self.render()
        self.assertContains(response, "did not answer")


@patch(
    "app.providers.services.get_media_metadata",
    return_value={"max_progress": 1, "title": "x", "image": "img"},
)
class LatestTrackedTests(WatchDataMixin, TestCase):
    """The sidebar's Latest tracked page lists the user's newest watches."""

    def test_newest_watched_first_and_only_own(self, _metadata):
        """Movies and episodes are merged, most recently watched first."""
        now = timezone.now()
        # Recorded in this order, but the episode was watched last
        self.watch_episode(self.viewer, now - timedelta(days=1))
        self.watch_movie(self.viewer, "603", "The Matrix", now - timedelta(days=3))
        self.watch_movie(self.viewer, "13", "Forrest Gump", None)  # no watch date
        self.watch_movie(self.admin, "27205", "Inception", now)

        self.client.force_login(self.viewer)
        response = self.client.get("/latest-tracked")

        entries = response.context["entries"]
        self.assertEqual([e["kind"] for e in entries], ["episode", "movie"])
        self.assertContains(response, "South Park")
        self.assertContains(response, "The Matrix")
        self.assertNotContains(response, "Inception")
        self.assertNotContains(response, "Forrest Gump")
        # Episodes are labelled S01E01 and use the series poster
        Item.objects.filter(media_type=MediaTypes.TV.value).update(image="show.jpg")
        response = self.client.get("/latest-tracked")
        self.assertContains(response, "S01E01")
        self.assertEqual(response.context["entries"][0]["poster"], "show.jpg")

    def test_limit(self, _metadata):
        """At most LATEST_TRACKED_LIMIT entries are shown."""
        from app import views

        for n in range(views.LATEST_TRACKED_LIMIT + 5):
            self.watch_movie(self.viewer, str(1000 + n), f"Film {n}", timezone.now())

        self.client.force_login(self.viewer)
        response = self.client.get("/latest-tracked")
        self.assertEqual(len(response.context["entries"]), views.LATEST_TRACKED_LIMIT)


@override_settings(ROOT_URLCONF="app.tests.admin_urls", SILO_BRIDGE_STATUS_URL="")
class HealthViewTests(TestCase):
    """The admin health page."""

    def setUp(self):
        """Create an admin, a healthy and a failing Silo user."""
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(username="boss", password="x")
        self.ok = user_model.objects.create_user(username="fine", password="x")
        self.ok.silo_profile_id = "p1"
        self.ok.silo_last_sync_at = timezone.now()
        self.ok.save()
        self.bad = user_model.objects.create_user(username="broken", password="x")
        self.bad.silo_profile_id = "p2"
        self.bad.silo_last_error = "Silo no longer accepts your API key."
        self.bad.save()

    def render(self):
        """Render the page as the admin."""
        request = RequestFactory().get("/admin/helbred/")
        request.user = self.admin
        response = admin_stats.health_view(request)
        response.render()
        return response

    def test_task_user_id(self):
        """The user ID is read from a task's first argument, list or text."""
        self.assertEqual(admin_stats._task_user_id([3, {"x": 1}]), 3)
        self.assertEqual(admin_stats._task_user_id("(7,)"), 7)
        self.assertIsNone(admin_stats._task_user_id("()"))
        self.assertIsNone(admin_stats._task_user_id(["file.csv"]))

    @patch("app.admin_stats._worker_jobs")
    def test_shows_jobs_failures_and_users_needing_attention(self, mock_jobs):
        """Running jobs show their user; failures and problem users are listed."""
        from django_celery_results.models import TaskResult

        mock_jobs.return_value = {
            "running": [
                {
                    "name": "Silo: import history",
                    "user_id": self.ok.id,
                    "started": timezone.now(),
                },
            ],
            "reserved": [],
            "queued": 2,
        }
        TaskResult.objects.create(
            task_id="t1",
            task_name="Import from Trakt",
            task_args=f"({self.bad.id},)",
            status="FAILURE",
            result='"ValueError: boom"',
            date_done=timezone.now(),
        )

        content = self.render().content.decode()

        self.assertIn("Silo: import history", content)
        self.assertIn("fine", content)
        self.assertIn("2 venter", content)
        self.assertIn("Import from Trakt", content)
        self.assertIn("ValueError: boom", content)
        self.assertIn("Silo no longer accepts your API key.", content)
        self.assertIn("(1 of 2 connected)", content)

    @patch("app.admin_stats._worker_jobs", return_value=None)
    def test_unreachable_worker(self, _jobs):
        """If the worker does not answer, the page says so."""
        self.assertIn("did not answer", self.render().content.decode())


@override_settings(ROOT_URLCONF="app.tests.admin_urls")
class UsersViewTests(TestCase):
    """The admin's user management page."""

    def setUp(self):
        """Create an admin and a connected user, and log the admin in."""
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(username="boss", password="x")
        self.viewer = user_model.objects.create_user(username="viewer", password="x")
        self.viewer.silo_api_key = "encrypted"
        self.viewer.silo_profile_id = "p1"
        self.viewer.silo_profile_name = "Viewer"
        self.viewer.save()
        self.client.force_login(self.admin)

    def act(self, user, action):
        """Post one action for a user."""
        return self.client.post(
            "/admin/brugere/konti/",
            {"user_id": user.id, "action": action},
            follow=True,
        )

    def test_lists_users(self):
        """Every user is listed with their Silo profile."""
        page = self.client.get("/admin/brugere/konti/")
        self.assertContains(page, "viewer")
        self.assertContains(page, "Viewer")

    def test_deactivate_and_reactivate(self):
        """An account can be switched off and back on."""
        self.act(self.viewer, "deactivate")
        self.viewer.refresh_from_db()
        self.assertFalse(self.viewer.is_active)

        self.act(self.viewer, "activate")
        self.viewer.refresh_from_db()
        self.assertTrue(self.viewer.is_active)

    def test_cannot_deactivate_yourself(self):
        """The admin cannot lock themselves out."""
        page = self.act(self.admin, "deactivate")
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertContains(page, "cannot deactivate your own account")

    def test_disconnect_silo(self):
        """Disconnecting removes the Silo connection but keeps the user."""
        self.act(self.viewer, "disconnect_silo")
        self.viewer.refresh_from_db()
        self.assertEqual(self.viewer.silo_api_key, "")
        self.assertEqual(self.viewer.silo_profile_id, "")
        self.assertTrue(self.viewer.is_active)

    @patch("integrations.tasks.silo_import_history.delay")
    def test_start_import(self, mock_import):
        """An import from Silo can be started for a user."""
        self.act(self.viewer, "import_silo")
        mock_import.assert_called_once_with(self.viewer.id)

    def test_rows_are_tagged_for_the_filters(self):
        """Users without an address can be picked out."""
        page = self.client.get("/admin/brugere/konti/").content.decode()
        self.assertIn('data-filter="nomail"', page)
        self.assertIn("nomail ", page)

    def test_an_action_from_the_account_page_returns_there(self):
        """Actions posted from a user's own page go back to it, never off-site."""
        back = f"/admin/brugere/konti/{self.viewer.id}/"
        response = self.client.post(
            "/admin/brugere/konti/",
            {"user_id": self.viewer.id, "action": "deactivate", "next": back},
        )
        self.assertEqual(response["Location"], back)
        response = self.client.post(
            "/admin/brugere/konti/",
            {
                "user_id": self.viewer.id,
                "action": "activate",
                "next": "https://evil.example/",
            },
        )
        self.assertEqual(response["Location"], "/admin/brugere/konti/")

    def test_silo_people_are_shown_with_their_group(self):
        """Silo's group, activity and status show; Silo-only people are listed."""
        from datetime import UTC, datetime
        from unittest.mock import patch

        viewer = {
            "account_id": "7",
            "name": "Viewer",
            "email": "",
            "status": "suspended",
            "last_activity": datetime(2026, 12, 1, tzinfo=UTC),
            "profiles": [],
            "profile_id": "p1",
            "profile": "Viewer",
            "group": "Familie",
            "group_id": "3",
        }
        stranger = {
            "account_id": "9",
            "name": "Stranger",
            "email": "s@x.dk",
            "status": "active",
            "last_activity": None,
            "profiles": [
                {"profile_id": "p9", "profile": "S", "group": "Venner", "group_id": "4"}
            ],
        }
        overview = {
            "by_profile": {"p1": viewer},
            "people": [
                {
                    **viewer,
                    "profiles": [
                        {
                            "profile_id": "p1",
                            "profile": "Viewer",
                            "group": "Familie",
                            "group_id": "3",
                        }
                    ],
                },
                stranger,
            ],
            "invitations": [
                {
                    "email": "new@x.dk",
                    "created_at": None,
                    "expires_at": None,
                    "invited_by": "boss",
                }
            ],
        }
        with patch("integrations.silo_org.people_overview", return_value=overview):
            page = self.client.get("/admin/brugere/konti/").content.decode()
        self.assertIn("Gruppe: Familie", page)
        self.assertIn("Silo: suspended", page)
        self.assertIn("siloinactive", page)
        self.assertIn("Kun i Silo", page)
        self.assertIn("Stranger", page)
        self.assertIn("new@x.dk", page)

    def test_page_works_without_silo(self):
        """No saved Silo login: the page shows SiloTrack's own data only."""
        from unittest.mock import patch

        with patch("integrations.silo_org.people_overview", return_value=None):
            page = self.client.get("/admin/brugere/konti/")
        self.assertContains(page, "viewer")
        self.assertNotContains(page, "Kun i Silo")

    def test_regular_users_cannot_use_it(self):
        """Only staff reach the page."""
        self.client.force_login(self.viewer)
        response = self.client.get("/admin/brugere/konti/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])


class WorkerJobsTests(TestCase):
    """Asking the background worker for its jobs."""

    @patch("config.celery.app.control.inspect")
    def test_no_reply_means_unknown_not_idle(self, mock_inspect):
        """A worker that does not answer is not reported as idle."""
        mock_inspect.return_value.active.return_value = None
        self.assertIsNone(admin_stats._worker_jobs())
