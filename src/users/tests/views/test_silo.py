from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from integrations.imports import helpers

SILO_URL = "https://silo.example"


def silo_response(status, payload=None):
    """Build a fake requests response."""
    response = MagicMock()
    response.status_code = status
    response.ok = 200 <= status < 300  # noqa: PLR2004
    response.json.return_value = payload or {}
    return response


def fake_silo(profiles, scope_status=None):
    """Return a requests.request replacement for a Silo with these profiles.

    scope_status maps a probed path to the status Silo answers it with.
    """
    scope_status = scope_status or {}

    def request(method, url, **kwargs):  # noqa: ARG001
        path = url.removeprefix(f"{SILO_URL}/api/v2")
        if path == "/profiles":
            return silo_response(200, {"items": profiles})
        return silo_response(scope_status.get(path, 200))

    return request


ONE_PROFILE = [{"id": "p1", "name": "Alex", "has_pin": False}]
TWO_PROFILES = [
    {"id": "p1", "name": "Alex", "has_pin": False},
    {"id": "p2", "name": "Kids", "has_pin": True},
]


@override_settings(SILO_URL=SILO_URL)
class SiloConnectionTests(TestCase):
    """Tests for connecting a Silo account from the Integrations page."""

    def setUp(self):
        """Create and log in a user."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def messages(self, response):
        """Return the flashed messages as strings."""
        return [str(m) for m in get_messages(response.wsgi_request)]

    @patch("integrations.silo.requests.request")
    def test_connect_profile_key(self, mock_request):
        """A key that sees one profile connects straight away, stored encrypted."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)

        response = self.client.post(
            reverse("connect_silo"),
            {"silo_api_key": "sa_secret"},
        )

        self.assertRedirects(response, reverse("integrations"))
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.silo_api_key, "sa_secret")
        self.assertEqual(helpers.decrypt(self.user.silo_api_key), "sa_secret")
        self.assertEqual(self.user.silo_profile_id, "p1")
        self.assertEqual(self.user.silo_profile_name, "Alex")
        self.assertIsNotNone(self.user.silo_connected_at)
        self.assertTrue(
            self.messages(response)[0].startswith("Connected to Silo as Alex.")
        )

        # Scope probes carry the chosen profile and the key.
        headers = mock_request.call_args_list[-1].kwargs["headers"]
        self.assertEqual(headers["X-Profile-Id"], "p1")
        self.assertEqual(headers["Authorization"], "Bearer sa_secret")

    @patch("integrations.silo.requests.request")
    def test_account_key_asks_for_profile(self, mock_request):
        """An account key lists its profiles and connects the chosen one."""
        mock_request.side_effect = fake_silo(TWO_PROFILES)

        self.client.post(reverse("connect_silo"), {"silo_api_key": "sa_account"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_api_key, "")

        page = self.client.get(reverse("integrations"))
        self.assertContains(page, "Choose your Silo profile")
        self.assertContains(page, "Kids")
        self.assertNotContains(page, "sa_account")

        response = self.client.post(
            reverse("choose_silo_profile"),
            {"silo_profile_id": "p2"},
        )
        self.assertRedirects(response, reverse("integrations"))
        self.user.refresh_from_db()
        self.assertEqual(helpers.decrypt(self.user.silo_api_key), "sa_account")
        self.assertEqual(self.user.silo_profile_id, "p2")
        self.assertEqual(self.user.silo_profile_name, "Kids")
        self.assertNotIn("silo_pending_connection", self.client.session)

    @patch("integrations.silo.requests.request")
    def test_choose_unknown_profile(self, mock_request):
        """A profile the key did not list is refused."""
        mock_request.side_effect = fake_silo(TWO_PROFILES)
        self.client.post(reverse("connect_silo"), {"silo_api_key": "sa_account"})

        response = self.client.post(
            reverse("choose_silo_profile"),
            {"silo_profile_id": "other"},
        )

        self.assertIn("Choose one of the listed profiles.", self.messages(response))
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_profile_id, "")

    @patch("integrations.silo.requests.request")
    def test_missing_scope_is_refused(self, mock_request):
        """A key without watch:write is not stored."""
        mock_request.side_effect = fake_silo(
            ONE_PROFILE,
            {"/sync/progress": 403},
        )

        response = self.client.post(
            reverse("connect_silo"),
            {"silo_api_key": "sa_readonly"},
        )

        self.assertIn("watch:write", self.messages(response)[0])
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_api_key, "")

    @patch("integrations.silo.requests.request")
    def test_rejected_key(self, mock_request):
        """A key Silo refuses shows an error."""
        mock_request.return_value = silo_response(401)

        response = self.client.post(
            reverse("connect_silo"),
            {"silo_api_key": "sa_wrong"},
        )

        self.assertIn("did not accept this API key", self.messages(response)[0])
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_api_key, "")

    @patch("integrations.silo.requests.request")
    def test_not_a_silo_key(self, mock_request):
        """Text that is not an sa_ key is refused without calling Silo."""
        response = self.client.post(
            reverse("connect_silo"),
            {"silo_api_key": "hello"},
        )

        self.assertIn("not a Silo API key", self.messages(response)[0])
        mock_request.assert_not_called()

    @patch("integrations.silo.requests.request")
    def test_disconnect(self, mock_request):
        """Disconnecting clears the stored connection."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)
        self.client.post(reverse("connect_silo"), {"silo_api_key": "sa_secret"})

        response = self.client.post(reverse("disconnect_silo"))

        self.assertRedirects(response, reverse("integrations"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_api_key, "")
        self.assertEqual(self.user.silo_profile_id, "")
        self.assertIsNone(self.user.silo_connected_at)

    def test_page_shows_only_silo(self):
        """The Integrations page offers Silo and no other media server."""
        response = self.client.get(reverse("integrations"))

        self.assertContains(response, "Connect to Silo")
        self.assertContains(response, f"{SILO_URL}/settings/api-keys")
        for other in ("Jellyfin", "Plex", "Emby"):
            self.assertNotContains(response, other)

    @patch("integrations.tasks.silo_import_history.delay")
    @patch("integrations.tasks.silo_export_history.delay")
    @patch("integrations.silo.requests.request")
    def test_history_buttons_queue_tasks(self, mock_request, mock_export, mock_import):
        """The two history buttons start their background jobs."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)
        self.client.post(reverse("connect_silo"), {"silo_api_key": "sa_secret"})
        mock_import.assert_called_once_with(self.user.id)  # first import on connect

        self.client.post(reverse("start_silo_import"))
        self.client.post(reverse("start_silo_export"))

        self.assertEqual(mock_import.call_count, 2)
        mock_export.assert_called_once_with(self.user.id)

    @patch("integrations.silo.requests.request")
    def test_profile_connected_to_another_account(self, mock_request):
        """One Silo profile can back only one account here."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)
        other = get_user_model().objects.create_user(username="other", password="x")  # noqa: S106
        other.silo_profile_id = "p1"
        other.silo_api_key = "x"
        other.save()

        response = self.client.post(
            reverse("connect_silo"),
            {"silo_api_key": "sa_secret"},
        )

        self.assertIn(
            "already connected to another account", self.messages(response)[0]
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_api_key, "")


@override_settings(SILO_URL=SILO_URL, SILO_SIGNUP=True)
class SiloSignupTests(TestCase):
    """Tests for creating an account with a Silo API key."""

    def form(self, **overrides):
        """Return a valid sign-up form body."""
        return {
            "username": "newviewer",
            "password1": "a-long-Passw0rd!",
            "password2": "a-long-Passw0rd!",
            "silo_api_key": "sa_new",
        } | overrides

    @patch("integrations.tasks.silo_import_history.delay")
    @patch("integrations.silo.requests.request")
    def test_signup_creates_connected_account(self, mock_request, mock_import):
        """A working key creates the account, logs in and connects Silo."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)

        response = self.client.post(reverse("silo_signup"), self.form())

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        user = get_user_model().objects.get(username="newviewer")
        self.assertEqual(user.silo_profile_id, "p1")
        self.assertEqual(helpers.decrypt(user.silo_api_key), "sa_new")
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.id)
        mock_import.assert_called_once_with(user.id)

    @patch("integrations.silo.requests.request")
    def test_signup_refuses_bad_key(self, mock_request):
        """No account is created when Silo refuses the key."""
        mock_request.return_value = silo_response(401)

        response = self.client.post(reverse("silo_signup"), self.form())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "did not accept this API key")
        self.assertFalse(get_user_model().objects.filter(username="newviewer").exists())

    @patch("integrations.silo.requests.request")
    def test_signup_refuses_profile_with_account(self, mock_request):
        """A Silo profile that already has an account cannot sign up again."""
        mock_request.side_effect = fake_silo(ONE_PROFILE)
        existing = get_user_model().objects.create_user(username="old", password="x")  # noqa: S106
        existing.silo_profile_id = "p1"
        existing.save()

        response = self.client.post(reverse("silo_signup"), self.form())

        self.assertContains(response, "already has an account here")
        self.assertFalse(get_user_model().objects.filter(username="newviewer").exists())

    @patch("integrations.silo.requests.request")
    def test_signup_with_account_key_asks_for_profile(self, mock_request):
        """An account-wide key creates the account, then asks for the profile."""
        mock_request.side_effect = fake_silo(TWO_PROFILES)

        response = self.client.post(reverse("silo_signup"), self.form())

        self.assertRedirects(response, reverse("integrations"))
        self.assertIn("silo_pending_connection", self.client.session)

    def test_password_mismatch(self):
        """Mismatched passwords are caught before Silo is called."""
        response = self.client.post(
            reverse("silo_signup"),
            self.form(password2="different"),
        )
        self.assertContains(response, "The passwords do not match.")

    @override_settings(SILO_SIGNUP=False)
    def test_signup_can_be_turned_off(self):
        """With SILO_SIGNUP off the page does not exist."""
        self.assertEqual(self.client.get(reverse("silo_signup")).status_code, 404)


@override_settings(SILO_ONBOARDING=True)
class SiloOnboardingTests(TestCase):
    """Tests for sending new users to the Silo guide."""

    def setUp(self):
        """Create and log in a user."""
        self.credentials = {"username": "u", "password": "pw12345!"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def test_home_redirects_until_connected(self):
        """Home sends users without Silo to the guide, which explains the steps."""
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, reverse("integrations"))

        page = self.client.get(reverse("integrations"))
        self.assertContains(page, "Welcome! Connect your Silo account")
        self.assertContains(page, "/settings/api-keys")


@override_settings(SILO_URL=SILO_URL)
class SiloProgressAndUnmatchedViewTests(TestCase):
    """Import progress and the unmatched list on the Integrations page."""

    def setUp(self):
        """Create a connected, logged-in user."""
        from django.core.cache import cache  # noqa: PLC0415

        cache.clear()
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.user.silo_api_key = helpers.encrypt("sa_key")
        self.user.silo_profile_id = "p1"
        self.user.save()
        self.client.login(**self.credentials)

    def test_progress_shows_running_import(self):
        """A running import shows 'n of total' with a bar."""
        from integrations import silo_sync  # noqa: PLC0415

        run = silo_sync.SyncRun.start(self.user, "import", "import", publish=True)
        run.progress(340, 1200, "importing", force=True)

        response = self.client.get(reverse("silo_progress"))

        self.assertContains(response, "340 of 1200")
        self.assertContains(response, "width: 28%")

    def test_progress_is_empty_when_idle(self):
        """Nothing running renders nothing."""
        response = self.client.get(reverse("silo_progress"))
        self.assertEqual(response.content.strip(), b"")

    @patch("integrations.tasks.silo_retry_unmatched.delay")
    def test_unmatched_titles_listed_with_retry(self, mock_retry):
        """Unmatched titles are listed with their reason and can be retried."""
        from users.models import SiloUnmatched  # noqa: PLC0415

        SiloUnmatched.objects.create(
            user=self.user,
            content_id="episode-x",
            title="Some Anime S01E03",
            reason="unmatched",
        )
        SiloUnmatched.objects.create(
            user=self.user,
            content_id="gone",
            reason="not in catalog",
        )

        page = self.client.get(reverse("integrations"))
        self.assertContains(page, "2 titles from Silo could not be matched")
        self.assertContains(page, "Some Anime S01E03")
        self.assertContains(page, "No longer in Silo")

        self.client.post(reverse("retry_silo_unmatched"))
        mock_retry.assert_called_once_with(self.user.id)
