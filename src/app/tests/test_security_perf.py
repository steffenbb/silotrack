"""Regression tests for security hardening and performance optimizations."""

import json
import threading
from collections import OrderedDict
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django_celery_beat.models import IntervalSchedule, PeriodicTask

from app import mood_search
from app.models import Item, MediaTypes, Movie, Sources, Status
from integrations import catalog_store
from integrations.imports import helpers
from users import silo_onboarding
from users.models import SiloOnboarding

User = get_user_model()


class SecurityAndPerfHardeningTests(TestCase):
    """Verify non-behavior-changing security & perf fixes across TrackHyggeren."""

    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw-test-123")
        self.other = User.objects.create_user(username="bob", password="pw-test-456")
        self.client.force_login(self.user)

    def test_taste_picker_rejects_unsafe_next_redirect(self):
        for bad_next in ("javascript:alert(1)", "https://evil.example/phish", "//evil.example/x"):
            resp = self.client.get(reverse("taste_picker"), {"next": bad_next})
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, bad_next)

    def test_friends_send_request_rejects_external_next_redirect(self):
        resp = self.client.post(
            reverse("friend_request", kwargs={"user_id": self.other.id}),
            {"next": "https://evil.example/steal"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("friends"))

    def test_update_media_score_rejects_non_finite_and_out_of_range(self):
        item = Item.objects.create(
            media_id="12345",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Test Movie",
        )
        movie = Movie.objects.create(
            user=self.user,
            item=item,
            status=Status.PLANNING.value,
        )
        url = reverse(
            "update_media_score",
            kwargs={"media_type": MediaTypes.MOVIE.value, "instance_id": movie.id},
        )
        for bad in ("NaN", "inf", "-inf", "-1", "11", "not-a-number"):
            resp = self.client.post(url, {"score": bad})
            self.assertEqual(resp.status_code, 400, f"Expected 400 for score={bad!r}")

    def test_invalid_media_type_rejected(self):
        resp_del = self.client.post(
            reverse("media_delete"),
            {"media_type": "user", "id": 1},
        )
        self.assertEqual(resp_del.status_code, 400)

        resp_save = self.client.post(
            reverse("media_save"),
            {"media_type": "user", "source": "tmdb", "media_id": "1"},
        )
        self.assertEqual(resp_save.status_code, 400)

        resp_hist = self.client.delete(
            reverse("delete_history_record", kwargs={"media_type": "user", "history_id": 1}),
        )
        self.assertEqual(resp_hist.status_code, 400)

    def test_delete_import_schedule_blocks_prefix_idor(self):
        interval, _ = IntervalSchedule.objects.get_or_create(
            every=1,
            period=IntervalSchedule.DAYS,
        )
        other_uid = int(f"{self.user.id}0")
        task = PeriodicTask.objects.create(
            interval=interval,
            name="other-user-import",
            task="integrations.tasks.trakt_import",
            kwargs=json.dumps({"user_id": other_uid}),
        )
        resp = self.client.post(
            reverse("delete_import_schedule"),
            {"task_name": task.name},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(PeriodicTask.objects.filter(id=task.id).exists())

    def test_inactive_user_rejected_on_api_calendar_and_webhooks(self):
        inactive = User.objects.create_user(
            username="deactivated",
            password="pw-test-789",
            is_active=False,
        )
        api_url = reverse("api_lists")
        self.client.logout()
        self.assertEqual(
            self.client.get(api_url, HTTP_AUTHORIZATION=f"Bearer {inactive.token}").status_code,
            401,
        )
        self.assertEqual(
            self.client.get(api_url, HTTP_X_API_KEY=inactive.token).status_code,
            401,
        )
        cal_resp = self.client.get(reverse("download_calendar", kwargs={"token": inactive.token}))
        self.assertEqual(cal_resp.status_code, 401)
        jf_resp = self.client.post(
            reverse("jellyfin_webhook", kwargs={"token": inactive.token}),
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(jf_resp.status_code, 401)
        bad_json = self.client.post(
            reverse("jellyfin_webhook", kwargs={"token": self.user.token}),
            data="{not-json",
            content_type="application/json",
        )
        self.assertEqual(bad_json.status_code, 400)

    def test_disconnect_silo_clears_password_and_no_username_cross_match(self):
        self.user.silo_api_key = helpers.encrypt("sa_placeholder_key")
        self.user.silo_password = helpers.encrypt("secret-alice-pw")
        self.user.silo_profile_id = "prof-1"
        self.user.silo_username = "alice_silo"
        self.user.save()
        self.client.post(reverse("disconnect_silo"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_password, "")
        self.assertEqual(self.user.silo_api_key, "")

        # Another user owns an onboarding record whose silo_username equals self.user.username
        from datetime import timedelta

        from django.utils import timezone

        SiloOnboarding.objects.create(
            token="tok-other-123",
            user=self.other,
            silo_username=self.user.username,
            password=helpers.encrypt("secret-other-password"),
            created_by=self.other,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.user.silo_username = ""
        self.user.save()
        self.assertIsNone(silo_onboarding.stored_password(self.user))

    def test_discover_non_numeric_params_do_not_crash(self):
        resp_quick = self.client.post(
            reverse("discover_quick_answer"),
            {"done": "abc", "answer": "skip"},
        )
        self.assertEqual(resp_quick.status_code, 200)

    def test_mood_plan_parameterizes_seed_scores(self):
        fake_scores = {"movie:10' OR 1=1--": 0.95, "movie:20": 0.8}
        with (
            patch.object(mood_search, "seed_similar_scores", return_value=fake_scores),
            patch.object(mood_search, "_vector", return_value=None),
        ):
            plan = mood_search.plan("", seed_id="movie:1")
        self.assertNotIn("OR 1=1", plan["order"])
        self.assertNotIn("OR 1=1", plan["where"])
        self.assertNotIn("OR 1=1", plan["join"])
        self.assertIn("$seed_rank_ids", plan["join"])
        self.assertIn("$seed_rank_scores", plan["join"])
        self.assertEqual(plan["join_params"]["seed_rank_ids"], list(fake_scores.keys()))
        self.assertEqual(plan["join_params"]["seed_rank_scores"], [0.95, 0.8])

    def test_catalog_store_remember_enforces_lru_cap(self):
        store = catalog_store.Store.__new__(catalog_store.Store)
        store._lock = threading.Lock()
        store._found = OrderedDict()
        for i in range(5010):
            store.remember(1, f"movie:{i}", i)
        self.assertEqual(len(store._found), 5000)
        self.assertNotIn((1, "movie:0"), store._found)
        self.assertIn((1, "movie:5009"), store._found)
