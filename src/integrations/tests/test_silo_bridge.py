import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from integrations import tasks
from integrations.imports import helpers

SECRET = "bridge-secret"  # noqa: S105


@override_settings(SILO_BRIDGE_SECRET=SECRET, SILO_URL="https://silo.example")
class SiloBridgeEndpointTests(TestCase):
    """Tests for the endpoints the Silo bridge calls."""

    def setUp(self):
        """Create one connected and one unconnected user."""
        user_model = get_user_model()
        self.connected = user_model.objects.create_user(username="a", password="x")  # noqa: S106
        self.connected.silo_api_key = helpers.encrypt("sa_key_a")
        self.connected.silo_profile_id = "p1"
        self.connected.silo_profile_name = "Alex"
        self.connected.jellyfin_mark_played_enabled = True
        self.connected.save()
        self.other = user_model.objects.create_user(username="b", password="x")  # noqa: S106

    def auth(self, secret=SECRET):
        """Return the header the bridge sends."""
        return {"HTTP_AUTHORIZATION": f"Bearer {secret}"}

    def test_lists_connected_users(self):
        """Only connected users are listed, with the decrypted key."""
        response = self.client.get(reverse("silo_bridge_users"), **self.auth())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["silo_url"], "https://silo.example")
        self.assertEqual(len(body["users"]), 1)
        user = body["users"][0]
        self.assertEqual(user["user_id"], self.connected.id)
        self.assertEqual(user["silo_api_key"], "sa_key_a")
        self.assertEqual(user["silo_profile_id"], "p1")
        self.assertEqual(user["yamtrack_token"], self.connected.token)
        self.assertTrue(user["sync_mark_played"])
        self.assertFalse(user["sync_mark_unplayed"])

    def test_wrong_secret(self):
        """A wrong or missing secret is refused."""
        response = self.client.get(reverse("silo_bridge_users"), **self.auth("nope"))
        self.assertEqual(response.status_code, 401)
        response = self.client.get(reverse("silo_bridge_users"))
        self.assertEqual(response.status_code, 401)

    @override_settings(SILO_BRIDGE_SECRET="")
    def test_hidden_without_secret(self):
        """With no secret configured the endpoints do not exist."""
        response = self.client.get(reverse("silo_bridge_users"), **self.auth(""))
        self.assertEqual(response.status_code, 404)

    def test_report_status(self):
        """The bridge's sync time and error are stored on the user."""
        url = reverse("silo_bridge_status", args=[self.connected.id])
        response = self.client.post(
            url,
            json.dumps({"last_sync_at": "2026-11-30T12:00:00Z", "error": "Oops"}),
            content_type="application/json",
            **self.auth(),
        )

        self.assertEqual(response.status_code, 204)
        self.connected.refresh_from_db()
        self.assertEqual(
            self.connected.silo_last_sync_at.isoformat(),
            "2026-11-30T12:00:00+00:00",
        )
        self.assertEqual(self.connected.silo_last_error, "Oops")

    def test_report_status_unconnected_user(self):
        """Status for a user without a Silo connection is refused."""
        url = reverse("silo_bridge_status", args=[self.other.id])
        response = self.client.post(
            url,
            "{}",
            content_type="application/json",
            **self.auth(),
        )
        self.assertEqual(response.status_code, 404)

    def test_report_status_bad_date(self):
        """An unparseable date is refused."""
        url = reverse("silo_bridge_status", args=[self.connected.id])
        response = self.client.post(
            url,
            json.dumps({"last_sync_at": "yesterday"}),
            content_type="application/json",
            **self.auth(),
        )
        self.assertEqual(response.status_code, 400)

    @patch("integrations.tasks.silo_process_event.delay")
    def test_relay_events_queues_user_state_events(self, mock_delay):
        """Only user_state events are queued, one task each."""
        url = reverse("silo_bridge_events", args=[self.connected.id])
        event = {"event": "user_state.changed", "data": {"content_id": "x"}}
        response = self.client.post(
            url,
            json.dumps({"events": [event, {"event": "catalog.item.changed"}]}),
            content_type="application/json",
            **self.auth(),
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"queued": 1})
        mock_delay.assert_called_once_with(self.connected.id, event)

    def test_relay_events_needs_secret(self):
        """Relaying without the secret is refused."""
        url = reverse("silo_bridge_events", args=[self.connected.id])
        response = self.client.post(
            url,
            json.dumps({"events": []}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)

    def test_request_sync(self):
        """The bridge's request marks a connected user for the next batch run."""
        cache.delete(tasks.silo_sync_queued_key(self.connected.id))
        url = reverse("silo_bridge_sync", args=[self.connected.id])
        response = self.client.post(url, **self.auth())

        self.assertEqual(response.status_code, 202)
        self.assertIsNotNone(cache.get(tasks.silo_sync_queued_key(self.connected.id)))

        other = reverse("silo_bridge_sync", args=[self.other.id])
        self.assertEqual(self.client.post(other, **self.auth()).status_code, 404)

    @patch("integrations.tasks._sync_recent")
    def test_one_batch_run_syncs_everyone_who_asked(self, mock_sync):
        """Repeated requests mean one sync per user in the next batch run."""
        cache.clear()
        url = reverse("silo_bridge_sync", args=[self.connected.id])
        for _ in range(3):
            self.client.post(url, **self.auth())

        self.assertEqual(tasks.silo_sync_requested(), 1)
        mock_sync.assert_called_once()
        self.assertEqual(mock_sync.call_args.args[0].id, self.connected.id)

        # Nothing asked since: the next run does nothing
        self.assertEqual(tasks.silo_sync_requested(), 0)
        self.assertEqual(mock_sync.call_count, 1)

    @patch("integrations.tasks._sync_recent")
    def test_batch_run_syncs_several_users_side_by_side(self, mock_sync):
        """Several users are synced in threads, each once, without lists."""
        cache.clear()
        user_model = get_user_model()
        ids = [self.connected.id]
        for name in ("c", "d", "e", "f", "g"):
            user = user_model.objects.create_user(username=name, password="x")  # noqa: S106
            user.silo_api_key = helpers.encrypt(f"sa_key_{name}")
            user.silo_profile_id = f"p-{name}"
            user.save()
            ids.append(user.id)
        for user_id in ids:
            self.client.post(reverse("silo_bridge_sync", args=[user_id]), **self.auth())

        self.assertEqual(tasks.silo_sync_requested(), len(ids))
        synced = sorted(call.args[0].id for call in mock_sync.call_args_list)
        self.assertEqual(synced, sorted(ids))
        for call in mock_sync.call_args_list:
            self.assertEqual(call.kwargs, {"lists": False})


@override_settings(SILO_BRIDGE_SECRET=SECRET, SILO_URL="https://silo.example")
class RejectedKeyTests(TestCase):
    """A key Silo refused is left alone until it changes."""

    def setUp(self):
        """One connected user."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="r", password="x")  # noqa: S106
        self.user.silo_api_key = helpers.encrypt("sa_old")
        self.user.silo_profile_id = "p1"
        self.user.save()

    def listed(self):
        response = self.client.get(
            reverse("silo_bridge_users"), HTTP_AUTHORIZATION=f"Bearer {SECRET}",
        )
        return [user["user_id"] for user in response.json()["users"]]

    @patch("integrations.silo_sync.import_from_silo")
    def test_refused_key_is_skipped_until_a_new_one_is_saved(self, mock_import):
        """After Silo refuses the key, syncs and the bridge skip it; a new key is tried."""
        from integrations import silo  # noqa: PLC0415

        mock_import.side_effect = silo.SiloAuthError("refused")
        tasks.silo_sync_recent()
        self.assertEqual(mock_import.call_count, 1)

        # Skipped now, by the 15-minute run, the bridge's requests and its user list
        self.assertEqual(tasks.silo_sync_recent(), {})
        cache.set(tasks.silo_sync_queued_key(self.user.id), "1")
        self.assertEqual(tasks.silo_sync_requested(), 0)
        self.assertEqual(self.listed(), [])
        self.assertEqual(mock_import.call_count, 1)

        # The user connects again with a new key
        self.user.silo_api_key = helpers.encrypt("sa_new")
        self.user.save()
        mock_import.side_effect = None
        mock_import.return_value = {}
        self.assertEqual(self.listed(), [self.user.id])
        tasks.silo_sync_recent()
        self.assertEqual(mock_import.call_count, 2)


class BackupAlarmTests(TestCase):
    """Admins hear about a backup that stopped arriving."""

    @patch("users.push.deliver", return_value=1)
    def test_stale_backup_pushes_admins_once_a_day(self, mock_deliver):
        """A stale backup warns each admin once; a fresh one warns nobody."""
        from datetime import timedelta  # noqa: PLC0415

        from django.utils import timezone  # noqa: PLC0415

        from integrations import silo_health  # noqa: PLC0415

        cache.clear()
        user_model = get_user_model()
        admin = user_model.objects.create_user(username="adm", password="x", is_superuser=True)  # noqa: S106
        other = user_model.objects.create_user(username="usr", password="x")  # noqa: S106

        silo_health.record_backup(10, "test")
        self.assertEqual(silo_health.backup_alarm([admin, other]), 0)

        cache.set(silo_health.BACKUP_KEY, {"at": timezone.now() - timedelta(days=3), "bytes": 10, "by": "t"})
        self.assertEqual(silo_health.backup_alarm([admin, other]), 1)
        self.assertEqual(mock_deliver.call_args.args[0], admin)
        self.assertIn("72 timer", mock_deliver.call_args.args[1]["body"])
        # Not again the same day
        self.assertEqual(silo_health.backup_alarm([admin, other]), 0)
