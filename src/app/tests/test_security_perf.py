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
    """Verify non-behavior-changing security & perf fixes across SiloTrack."""

    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw-test-123")
        self.other = User.objects.create_user(username="bob", password="pw-test-456")
        self.client.force_login(self.user)

    def test_taste_picker_rejects_unsafe_next_redirect(self):
        for bad_next in (
            "javascript:alert(1)",
            "https://evil.example/phish",
            "//evil.example/x",
        ):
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
            reverse(
                "delete_history_record", kwargs={"media_type": "user", "history_id": 1}
            ),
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
            self.client.get(
                api_url, HTTP_AUTHORIZATION=f"Bearer {inactive.token}"
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(api_url, HTTP_X_API_KEY=inactive.token).status_code,
            401,
        )
        cal_resp = self.client.get(
            reverse("download_calendar", kwargs={"token": inactive.token})
        )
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

    def test_web_push_rejects_ssrf_endpoints_and_disables_redirects(self):
        import base64
        import socket
        from unittest.mock import MagicMock

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        from users import push
        from users.models import PushSubscription

        for bad in (
            "http://push.example.com/send/1",
            "https://127.0.0.1/send/1",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.1/push",
            "https://192.168.1.5/push",
            "https://[::1]/push",
            "https://localhost/push",
            "https://service.local/push",
            "https://metadata.google.internal/push",
            "https://redis/push",
        ):
            resp = self.client.post(
                reverse("push_subscribe"),
                json.dumps({"endpoint": bad, "keys": {"p256dh": "p", "auth": "a"}}),
                content_type="application/json",
            )
            self.assertEqual(
                resp.status_code, 400, f"Expected 400 for endpoint={bad!r}"
            )

        # DNS resolving to a private IP is also rejected
        fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 443))]
        with patch("users.push.socket.getaddrinfo", return_value=fake_dns):
            resp = self.client.post(
                reverse("push_subscribe"),
                json.dumps(
                    {
                        "endpoint": "https://rebind.example.com/send/1",
                        "keys": {"p256dh": "p", "auth": "a"},
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 400)

        # Send-time check refuses unsafe endpoints without issuing an HTTP request
        key = ec.generate_private_key(ec.SECP256R1())
        pub = (
            base64.urlsafe_b64encode(
                key.public_key().public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint,
                )
            )
            .rstrip(b"=")
            .decode()
        )
        auth = base64.urlsafe_b64encode(b"0123456789abcdef").rstrip(b"=").decode()

        unsafe_sub = PushSubscription.objects.create(
            user=self.user,
            endpoint="https://127.0.0.1/evil",
            p256dh=pub,
            auth=auth,
        )
        with patch("users.push.requests.post") as mock_post:
            self.assertFalse(push.send_one(unsafe_sub, {"title": "Hi"}))
            mock_post.assert_not_called()

        safe_sub = PushSubscription.objects.create(
            user=self.user,
            endpoint="https://push.example.com/send/ok",
            p256dh=pub,
            auth=auth,
        )
        ok_resp = MagicMock(status_code=201, ok=True)
        with patch("users.push.requests.post", return_value=ok_resp) as mock_post:
            self.assertTrue(push.send_one(safe_sub, {"title": "Hi"}))
            mock_post.assert_called_once()
            self.assertIs(mock_post.call_args.kwargs.get("allow_redirects"), False)

    def test_apprise_form_rejects_dangerous_schemes_and_private_targets(self):
        import socket

        from django.test import override_settings

        from users.forms import NotificationSettingsForm

        for bad_url in (
            "file:///etc/passwd",
            "dbus://",
            "gnome://",
            "syslog://",
            "json://169.254.169.254/latest/meta-data/",
            "ntfy://127.0.0.1/topic",
            "gotify://10.0.0.5/token",
            "http://172.16.0.1/hook",
            "http://192.168.1.10/hook",
            "http://[::1]:8000/hook",
            "http://[fc00::1]/hook",
            "http://[fe80::1]/hook",
            "http://localhost:8000/hook",
        ):
            form = NotificationSettingsForm(
                data={"notification_urls": bad_url},
                instance=self.user,
            )
            self.assertFalse(form.is_valid(), f"Expected invalid form for {bad_url!r}")

        fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
        with patch("users.forms.socket.getaddrinfo", return_value=fake_dns):
            form = NotificationSettingsForm(
                data={"notification_urls": "json://internal.example.com/hook"},
                instance=self.user,
            )
            self.assertFalse(form.is_valid())

        with override_settings(APPRISE_ALLOW_PRIVATE=True):
            # Disallowed local schemes stay blocked even when private IPs are allowed
            form_file = NotificationSettingsForm(
                data={"notification_urls": "file:///etc/passwd"},
                instance=self.user,
            )
            self.assertFalse(form_file.is_valid())

    def test_test_notification_requires_post(self):
        resp_get = self.client.get(reverse("test_notification"))
        self.assertEqual(resp_get.status_code, 405)

        self.user.notification_urls = "https://example.com/hook"
        self.user.save()
        with patch("apprise.Apprise") as mock_apprise:
            mock_apprise.return_value.notify.return_value = True
            resp_post = self.client.post(reverse("test_notification"))
            self.assertRedirects(resp_post, reverse("notifications"))
            mock_apprise.return_value.notify.assert_called_once()

    def test_clear_search_cache_restricted_to_staff(self):
        adv_resp = self.client.get(reverse("advanced"))
        self.assertNotContains(adv_resp, reverse("clear_search_cache"))

        resp_non_staff = self.client.post(reverse("clear_search_cache"))
        self.assertEqual(resp_non_staff.status_code, 403)

        self.user.is_staff = True
        self.user.save()
        adv_staff = self.client.get(reverse("advanced"))
        self.assertContains(adv_staff, reverse("clear_search_cache"))

        with patch(
            "users.views.cache.delete_pattern", return_value=3, create=True
        ) as mock_del:
            resp_staff = self.client.post(reverse("clear_search_cache"))
            self.assertRedirects(resp_staff, reverse("advanced"))
            mock_del.assert_called_once_with("search_*")

    def test_celery_json_serialization_and_reload_calendar_with_ids(self):
        import base64

        from django.conf import settings

        from events import tasks as event_tasks
        from integrations.tasks import _decode_uploaded_file

        self.assertEqual(settings.CELERY_TASK_SERIALIZER, "json")
        self.assertEqual(settings.CELERY_ACCEPT_CONTENT, ["json"])
        self.assertEqual(settings.CELERY_RESULT_SERIALIZER, "json")
        self.assertEqual(settings.CELERY_WORKER_MAX_TASKS_PER_CHILD, 100)
        self.assertEqual(settings.CELERY_TASK_SOFT_TIME_LIMIT, 60 * 60 * 5)

        item = Item.objects.create(
            media_id="55555",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="JSON Task Movie",
        )
        with patch("events.tasks.fetch_releases", return_value="ok") as mock_fetch:
            self.assertEqual(event_tasks.reload_calendar(user_id=self.user.id), "ok")
            self.assertEqual(mock_fetch.call_args.kwargs["user"], self.user)

        with patch("events.tasks.fetch_releases", return_value="ok") as mock_fetch:
            self.assertEqual(event_tasks.reload_calendar(item_ids=[item.id]), "ok")
            self.assertEqual(mock_fetch.call_args.kwargs["items_to_process"], [item])

        encoded = base64.b64encode(b"csv,data\n1,2\n").decode("ascii")
        decoded = _decode_uploaded_file(encoded)
        self.assertEqual(decoded.read(), b"csv,data\n1,2\n")

    def test_backup_view_handles_none_request_safely(self):
        from api.views.backup import BackupView, _has_backup_token

        self.assertFalse(_has_backup_token(None))
        view = BackupView()
        view.request = None
        authenticators = view.get_authenticators()
        self.assertIsInstance(authenticators, list)
