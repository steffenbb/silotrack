from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from app.tests.danish import DanishTestCase
from integrations import silo, silo_health, silo_home
from integrations.tests.test_silo_user_features import (
    add_episodes,
    add_movie,
    make_user,
)

SILO = "https://silo.example"

RECS = {
    "related": {
        "recommendations": [
            {"media_id": 604, "title": "The Matrix Reloaded", "image": "r1"},
            {"media_id": 605, "title": "Not In Silo", "image": "r2"},
            {"media_id": 550, "title": "Fight Club", "image": "r3"},
        ],
    },
}


@override_settings(SILO_URL=SILO)
class BecauseYouWatchedTests(DanishTestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        patcher = patch("app.taste_model.silo_signals", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_seeds_prefer_well_rated_titles(self):
        add_movie(self.user, "603", "The Matrix", days_ago=20, score=9)
        add_movie(self.user, "13", "Forrest Gump", days_ago=1, score=4)
        add_episodes(self.user, "1399", "Game of Thrones", days_ago=2)
        seeds = silo_home._seeds(self.user)
        # The order turns by the day; which titles count does not
        self.assertEqual(
            sorted(seeds),
            [("movie", "603", "The Matrix"), ("tv", "1399", "Game of Thrones")],
        )

    def _index(self, *tmdb_ids):
        from integrations import silo_catalog
        from users.models import SiloTitle, SiloVisible

        silo_catalog.forget_memory()
        for tmdb_id in tmdb_ids:
            SiloTitle.objects.create(
                content_id=f"movie-tmdb-{tmdb_id}",
                media_type="movie",
                tmdb_id=str(tmdb_id),
                title=f"Title {tmdb_id}",
                genres=["Action"],
                last_seen_at=timezone.now(),
                image=f"https://image.tmdb.org/t/p/w500/{tmdb_id}.jpg",
            )
        SiloVisible.objects.create(
            user=self.user, content_ids=[f"movie-tmdb-{t}" for t in tmdb_ids]
        )

    def test_rows_only_hold_unseen_titles_in_silo(self):
        add_movie(self.user, "603", "The Matrix", score=9)
        add_movie(self.user, "550", "Fight Club", days_ago=200)
        self._index(603, 604, 550, 606, 607)
        recs = {
            "related": {
                "recommendations": [
                    {"media_id": 604},
                    {"media_id": 605},
                    {"media_id": 550},
                    {"media_id": 606},
                    {"media_id": 607},
                ]
            }
        }
        with patch("app.providers.services.get_media_metadata", return_value=recs):
            rows = silo_home.build_because_you_watched(self.user)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seed"], "The Matrix")
        ids = [card.title.tmdb_id for card in rows[0]["cards"]]
        self.assertEqual(ids, ["604", "606", "607"])  # 605 not in Silo, 550 seen
        self.assertEqual(
            rows[0]["cards"][0].title.silo_url, f"{SILO}/item/movie-tmdb-604"
        )
        self.assertEqual(len(silo_home.because_you_watched(self.user)), 1)

    @patch("integrations.tasks.silo_build_recommendations.delay")
    def test_view_queues_the_job_once_and_waits(self, delay):
        self.client.force_login(self.user)
        url = reverse("home_because")
        first = self.client.get(url)
        self.client.get(url)
        delay.assert_called_once_with(self.user.id)
        self.assertContains(first, "try=1")

    @patch("integrations.tasks.silo_build_recommendations.delay")
    def test_view_gives_up_after_a_few_tries(self, _delay):
        self.client.force_login(self.user)
        response = self.client.get(reverse("home_because") + "?try=8")
        self.assertNotContains(response, "hx-get")

    def test_view_shows_cached_rows(self):
        from app import discover

        self._index(604)
        from integrations import silo_catalog

        title = silo_catalog.find(self.user, "movie", "604")
        cache.set(
            silo_home._because_key(self.user),
            [
                {
                    "seed": "The Matrix",
                    "seed_url": "/m",
                    "cards": [discover.card(title, discover.context(self.user))],
                }
            ],
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse("home_because"))
        self.assertContains(response, "Fordi du så")
        self.assertContains(response, "The Matrix")
        self.assertContains(response, "Title 604")
        self.assertContains(response, f"{SILO}/watch/movie-tmdb-604")


@override_settings(
    SILO_URL=SILO, ROOT_URLCONF="app.tests.admin_urls", SILO_BRIDGE_STATUS_URL=""
)
class SiloKeyHealthTests(DanishTestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()

    @patch("integrations.silo.SiloClient.get", return_value={})
    @patch("integrations.silo.missing_scopes", return_value=[])
    def test_working_key(self, _missing, _get):
        self.assertEqual(silo_health.check_key(self.user)["state"], "ok")
        self.assertEqual(silo_health.key_state(self.user)["label"], "Virker")

    @patch("integrations.silo.missing_scopes", return_value=list(silo.REQUIRED_SCOPES))
    def test_rejected_key(self, _missing):
        self.assertEqual(silo_health.check_key(self.user)["state"], "rejected")

    @patch("integrations.silo.SiloClient.get", side_effect=silo.SiloAuthError("403"))
    @patch("integrations.silo.missing_scopes", return_value=[])
    def test_key_without_optional_scopes(self, _missing, _get):
        result = silo_health.check_key(self.user)
        self.assertEqual(result["state"], "limited")
        self.assertEqual(result["missing"], ["requests", "notifications", "ebooks"])

    @patch("integrations.silo.missing_scopes", side_effect=silo.SiloError("down"))
    def test_silo_down_is_not_remembered(self, _missing):
        self.assertEqual(silo_health.check_key(self.user)["state"], "unknown")
        self.assertIsNone(silo_health.key_state(self.user))

    def test_no_key(self):
        self.user.silo_api_key = ""
        self.user.save()
        self.assertEqual(silo_health.check_key(self.user)["state"], "missing")

    def test_backup_goes_stale(self):
        silo_health.record_backup(3 * 2**20, "backup-nøgle")
        self.assertFalse(silo_health.last_backup()["stale"])
        old = cache.get(silo_health.BACKUP_KEY)
        old["at"] = timezone.now() - silo_health.BACKUP_STALE * 2
        cache.set(silo_health.BACKUP_KEY, old, None)
        self.assertTrue(silo_health.last_backup()["stale"])
        self.assertEqual(silo_health.last_backup()["megabytes"], 3.0)

    @patch("app.admin_stats._worker_jobs", return_value=None)
    @patch("app.admin_stats._bridge_status", return_value=None)
    def test_health_page_lists_keys_and_backup(self, _bridge, _jobs):
        cache.set(
            f"silo-key-health-{self.user.id}",
            {
                "state": "rejected",
                "missing": [],
                "label": "Afvist af Silo",
                "checked_at": timezone.now(),
            },
        )
        silo_health.record_backup(2**20, "backup-nøgle")
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        response = self.client.get(reverse("admin:silotrack_health"))
        self.assertContains(response, "Afvist af Silo")
        self.assertContains(response, "backup-nøgle")

    @patch("integrations.tasks.silo_check_keys.delay")
    def test_check_now_button_queues_the_job(self, delay):
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("admin:silotrack_health"), {"action": "check_keys"}
        )
        self.assertEqual(response.status_code, 302)
        delay.assert_called_once()
