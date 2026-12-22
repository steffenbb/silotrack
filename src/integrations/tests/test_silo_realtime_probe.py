from unittest.mock import patch

from django.test import TestCase, override_settings

from integrations import silo_realtime_probe
from integrations.tests.test_silo_sync import SILO, response


class FakeSilo:
    """Login, profiles, keys and realtime tickets; only account keys get tickets."""

    def __init__(self):
        """No keys yet."""
        self.keys = {}
        self.next_id = 1

    def __call__(self, method, url, **kwargs):
        """Answer one request."""
        path = url.removeprefix(f"{SILO}/api/v2")
        token = kwargs["headers"].get("Authorization", "").removeprefix("Bearer ")
        if path == "/auth/login":
            return response(200, {"access_token": "session", "user": {"id": 1}})
        if path == "/auth/logout":
            return response(204)
        if path == "/profiles":
            return response(
                200, {"items": [{"id": "p1", "is_primary": True, "name": "S"}]}
            )
        if path == "/compat/connect-info":
            return response(404, {})
        if path == "/api-keys" and method == "POST":
            body = kwargs["json"]
            key_id = str(self.next_id)
            self.next_id += 1
            self.keys[key_id] = body
            return response(
                201, {"id": key_id, "key": f"sa_{key_id}", "scopes": body.get("scopes")}
            )
        if path == "/api-keys" and method == "GET":
            return response(
                200, {"items": [{"id": k, **v} for k, v in self.keys.items()]}
            )
        if path.startswith("/api-keys/") and method == "DELETE":
            self.keys.pop(path.rsplit("/", 1)[1], None)
            return response(204)
        if path == "/events/ws-ticket":
            key = self.keys.get(token.removeprefix("sa_"))
            if key is not None and "profile_id" not in key:
                return response(200, {"ticket": "t"})
            return response(
                403, {"detail": "Realtime authority could not be delegated."}
            )
        return response(404, {})


@override_settings(SILO_URL=SILO)
class RealtimeProbeTests(TestCase):
    """The probe reports each credential and deletes every key it made."""

    def test_reports_and_cleans_up(self):
        """Account keys work here; no test key is left in Silo."""
        fake = FakeSilo()
        with patch("integrations.silo_onboard.requests.request", side_effect=fake):
            rows = silo_realtime_probe.run("alex", "pw")
        by_name = {row["name"]: row for row in rows}
        self.assertFalse(by_name["Login-session"]["ok"])
        self.assertFalse(by_name["Profilnøgle med sync-rettigheder (som i dag)"]["ok"])
        self.assertTrue(by_name["Kontonøgle med sync-rettigheder"]["ok"])
        self.assertTrue(by_name["Testnøgler tilbage"]["ok"])
        self.assertEqual(fake.keys, {})

    def test_keys_are_deleted_when_a_ticket_call_fails(self):
        """A failure in the middle still deletes the key it made."""
        fake = FakeSilo()

        def broken(method, url, **kwargs):
            if url.endswith("/events/ws-ticket") and "sa_" in kwargs["headers"].get(
                "Authorization", ""
            ):
                raise RuntimeError("boom")
            return fake(method, url, **kwargs)

        with (
            patch("integrations.silo_onboard.requests.request", side_effect=broken),
            self.assertRaises(RuntimeError),
        ):
            silo_realtime_probe.run("alex", "pw")
        self.assertEqual(fake.keys, {})
