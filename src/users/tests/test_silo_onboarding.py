from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from app.tests.danish import DanishTestCase
from integrations import silo
from integrations.imports import helpers
from users import silo_onboarding
from users.models import SiloOnboarding

SILO = "https://silo.example"
PROFILE = "profile-1"


def response(status, payload=None):
    """Build a fake requests response."""
    fake = MagicMock()
    fake.status_code = status
    fake.ok = 200 <= status < 300
    fake.content = b"{}"
    fake.json.return_value = payload or {}
    return fake


class FakeSilo:
    """Silo's login, profiles and API key endpoints, recording calls."""

    def __init__(self, password="secret-pass"):
        """Accept this password for user 'newbie'."""
        self.password = password
        self.calls = []
        self.keys = []
        self.scope_status = 200  # 403: the stored key lacks the newer scopes
        self.offered = []  # what /api-keys/scopes lists
        self.ebook_status = 404  # 403: the key may not read e-books

    def __call__(self, method, url, **kwargs):
        """Answer one request."""
        path = url.removeprefix(f"{SILO}/api/v2")
        self.calls.append((method, path, kwargs.get("json")))
        if path == "/auth/login":
            body = kwargs["json"]
            if body["password"] != self.password:
                return response(401, {"detail": "bad login"})
            return response(
                200,
                {
                    "access_token": "session-token",
                    "refresh_token": "r",
                    "expires_in": 900,
                    "user": {"id": "77", "username": body["username"]},
                },
            )
        if path == "/profiles":
            return response(
                200,
                {
                    "items": [
                        {"id": "kid", "name": "Kid", "is_primary": False},
                        {"id": PROFILE, "name": "Newbie", "is_primary": True},
                    ],
                },
            )
        if path == "/api-keys/scopes":
            return response(200, {"scopes": self.offered})
        if path == "/api-keys" and method == "POST":
            return response(201, {"key": "sa_new_key", "id": "k1"})
        if path == "/api-keys":
            return response(200, {"items": self.keys})
        if path in ("/requests/status", "/notifications/unread-count"):
            return response(self.scope_status, {})
        if path.startswith("/ebooks/") and 403 in (
            self.scope_status,
            self.ebook_status,
        ):
            return response(403, {})
        if path == "/profile/sections/settings":
            return response(200, {"items": []})
        if path == "/user/libraries":
            return response(200, {"items": []})
        if path == "/compat/connect-info":
            return response(
                200,
                {
                    "jellyfin": {
                        "enabled": True,
                        "public_url": "https://jf.silo.example",
                        "server_name": "Example Server",
                        "pending_restart": False,
                    },
                    "account": {
                        "password_login_available": True,
                        "directory_login_available": False,
                    },
                },
            )
        if path == "/auth/logout":
            return response(204)
        if path == "/progress":
            return response(200, {"items": []})
        return response(404)

    def made_keys(self):
        """Return the bodies of the key creations."""
        return [
            body
            for method, path, body in self.calls
            if path == "/api-keys" and method == "POST"
        ]


@override_settings(SILO_URL=SILO)
@patch("integrations.tasks.silo_import_history.delay")
class SetUpTests(DanishTestCase):
    """Setting a Silo user up from their login."""

    def setUp(self):
        """Create the admin and a fake Silo."""
        cache.clear()
        self.admin = get_user_model().objects.create_user(
            username="boss",
            password="x",
            is_staff=True,
        )
        self.silo = FakeSilo()
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_language_is_set_before_the_start_screen(self, import_task):
        """The chosen language is on the account when the preset job is queued."""
        seen = []
        with patch(
            "users.silo_onboarding.queue_preset",
            side_effect=lambda *_args: seen.append(
                get_user_model().objects.get(username="newbie").ui_language,
            ),
        ):
            silo_onboarding.set_up(self.admin, "newbie", "secret-pass", language="en")
        self.assertEqual(seen, ["en"])
        self.assertEqual(get_user_model().objects.get(username="newbie").language, "en")

    def test_new_user_gets_account_key_and_link(self, import_task):
        """A new Silo user gets a connected account with the same password."""
        with self.captureOnCommitCallbacks(execute=True):
            result = silo_onboarding.set_up(self.admin, "newbie", "secret-pass")

        user = get_user_model().objects.get(username="newbie")
        self.assertTrue(user.check_password("secret-pass"))
        self.assertEqual(user.silo_profile_id, PROFILE)
        self.assertEqual(helpers.decrypt(user.silo_api_key), "sa_new_key")
        self.assertEqual(
            self.silo.made_keys(),
            [
                {
                    "label": "SiloTrack",
                    "scopes": [
                        "catalog:read",
                        "watch:read",
                        "watch:write",
                        "requests",
                        "notifications",
                    ],
                    "profile_id": PROFILE,
                },
            ],
        )
        import_task.assert_called_once_with(user.id)
        onboarding = result.onboarding
        self.assertTrue(onboarding.account_created)
        self.assertTrue(onboarding.is_active)
        self.assertEqual(helpers.decrypt(onboarding.password), "secret-pass")
        # What Silo's Connect apps page shows for Jellyfin apps
        self.assertEqual(onboarding.jellyfin_url, "https://jf.silo.example")
        self.assertEqual(onboarding.jellyfin_server_name, "Example Server")
        self.assertEqual(onboarding.jellyfin_username, "newbie")
        self.assertTrue(onboarding.jellyfin_uses_silo_password)
        # Every Silo session it opened was closed again
        logins = [c for c in self.silo.calls if c[1] == "/auth/login"]
        logouts = [c for c in self.silo.calls if c[1] == "/auth/logout"]
        self.assertEqual(len(logins), len(logouts))

    def test_new_keys_get_silos_ebook_and_library_scopes(self, _import_task):
        """Scopes for e-books and library files are added by name from Silo's list."""
        self.silo.offered = [
            {"name": "catalog:read", "description": "", "audience": "user"},
            {"name": "ebooks:read", "description": "", "audience": "user"},
            {"name": "library:files", "description": "", "audience": "user"},
            {"name": "library:admin", "description": "", "audience": "admin"},
            {"name": "watch:write", "description": "", "audience": "user"},
        ]
        silo_onboarding.set_up(self.admin, "newbie", "secret-pass")
        self.assertEqual(
            self.silo.made_keys()[0]["scopes"],
            [
                "catalog:read",
                "watch:read",
                "watch:write",
                "requests",
                "notifications",
                "ebooks:read",
                "library:files",
            ],
        )

    def test_wrong_password_makes_nothing(self, import_task):
        """A login Silo refuses creates no account, key or link."""
        with self.assertRaises(silo_onboarding.SetupError):
            silo_onboarding.set_up(self.admin, "newbie", "wrong")

        self.assertFalse(get_user_model().objects.filter(username="newbie").exists())
        self.assertEqual(self.silo.made_keys(), [])
        self.assertFalse(SiloOnboarding.objects.exists())
        import_task.assert_not_called()

    def test_connected_user_only_gets_a_link(self, import_task):
        """Someone already connected with a working key is left as they are."""
        user = get_user_model().objects.create_user(
            username="other-name", password="mine"
        )
        user.silo_api_key = helpers.encrypt("sa_old")
        user.silo_profile_id = PROFILE
        user.save()

        result = silo_onboarding.set_up(self.admin, "newbie", "secret-pass")

        self.assertEqual(result.onboarding.user, user)
        self.assertFalse(result.onboarding.account_created)
        self.assertEqual(self.silo.made_keys(), [])
        user.refresh_from_db()
        self.assertEqual(helpers.decrypt(user.silo_api_key), "sa_old")
        self.assertTrue(user.check_password("mine"))
        import_task.assert_not_called()

    def test_unconnected_account_is_connected_without_new_password(self, import_task):
        """An account with the same username is connected; its password stays."""
        user = get_user_model().objects.create_user(username="Newbie", password="mine")

        with self.captureOnCommitCallbacks(execute=True):
            result = silo_onboarding.set_up(self.admin, "newbie", "secret-pass")

        user.refresh_from_db()
        self.assertEqual(result.onboarding.user, user)
        self.assertEqual(user.silo_profile_id, PROFILE)
        self.assertTrue(user.check_password("mine"))
        self.assertFalse(result.onboarding.account_created)
        import_task.assert_called_once_with(user.id)

    def test_password_is_not_kept_when_not_shown(self, _import_task):
        """With show_password off, no password is stored for the page."""
        result = silo_onboarding.set_up(
            self.admin,
            "newbie",
            "secret-pass",
            show_password=False,
        )
        self.assertEqual(result.onboarding.password, "")


class WelcomePageTests(DanishTestCase):
    """The public welcome page behind the link."""

    def setUp(self):
        """Create a user and a working link."""
        super().setUp()
        self.user = get_user_model().objects.create_user(
            username="newbie", password="x"
        )
        self.onboarding = SiloOnboarding.objects.create(
            token="tok123",
            user=self.user,
            silo_username="newbie",
            password=helpers.encrypt("secret-pass"),
            account_created=True,
            jellyfin_url="https://jf.silo.example",
            jellyfin_server_name="Example Server",
            jellyfin_username="newbie",
            expires_at=timezone.now() + timedelta(days=7),
        )

    @override_settings(SILO_JELLYFIN_URL="")
    def test_shows_login_and_guides(self):
        """Anyone with the link sees the login and the guides, uncached."""
        page = self.client.get(reverse("silo_welcome", args=["tok123"]))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "newbie")
        self.assertContains(page, "secret\\u002Dpass")  # escaped for JavaScript
        self.assertContains(page, "settings/connect-apps")
        self.assertContains(page, "https://jf.silo.example")
        self.assertContains(page, "Den samme som ovenfor")
        self.assertContains(page, "us.lgappstv.com")
        self.assertContains(page, "id6784878771")
        self.assertContains(page, "org.siloserver.silo")
        self.assertContains(page, "settings/home-screen")
        self.assertContains(page, "Bonus til dig", count=2)
        self.assertContains(page, "Nyt på Silo til dig")
        self.assertContains(page, "Din historik er gemt")
        self.assertContains(page, "Log ind med de samme oplysninger som ovenfor")
        self.assertEqual(page["Cache-Control"], "no-store")
        self.assertEqual(page["Referrer-Policy"], "no-referrer")
        self.onboarding.refresh_from_db()
        self.assertIsNotNone(self.onboarding.first_opened_at)

    def test_english_browser_gets_english(self):
        """A browser that doesn't ask for Danish gets the page in English."""
        page = self.client.get(
            reverse("silo_welcome", args=["tok123"]), HTTP_ACCEPT_LANGUAGE="en-GB"
        )

        self.assertContains(page, "Welcome to Silo")
        self.assertContains(page, "Your login details")
        self.assertContains(page, "Continue where you left off")
        self.assertContains(page, "What is Silo?")
        self.assertNotContains(page, "Dine loginoplysninger")

    @override_settings(SILO_APP_STORE_URL="", SILO_PLAY_STORE_URL="")
    def test_without_silo_app_links_says_what_to_search(self):
        """With no store links set, the page says what to search for."""
        page = self.client.get(reverse("silo_welcome", args=["tok123"]))
        self.assertContains(page, "Søg efter")

    def test_expired_link_forgets_password(self):
        """After 7 days the page closes and the stored password is deleted."""
        self.onboarding.expires_at = timezone.now() - timedelta(minutes=1)
        self.onboarding.save()

        page = self.client.get(reverse("silo_welcome", args=["tok123"]))

        self.assertEqual(page.status_code, 410)
        self.assertNotContains(page, "secret-pass", status_code=410)
        self.onboarding.refresh_from_db()
        self.assertEqual(self.onboarding.password, "")

    def test_revoked_or_unknown_link_is_not_found(self):
        """A revoked or made-up link shows nothing."""
        self.onboarding.revoked = True
        self.onboarding.save()
        self.assertEqual(
            self.client.get(reverse("silo_welcome", args=["tok123"])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("silo_welcome", args=["nope"])).status_code,
            404,
        )

    def test_old_passwords_are_forgotten(self):
        """The hourly clean-up deletes passwords of expired links."""
        self.onboarding.expires_at = timezone.now() - timedelta(minutes=1)
        self.onboarding.save()

        self.assertEqual(silo_onboarding.forget_old_passwords(), 1)
        self.onboarding.refresh_from_db()
        self.assertEqual(self.onboarding.password, "")


@override_settings(SILO_URL=SILO)
@patch("integrations.tasks.silo_import_history.delay")
class ProfilesAndBulkTests(DanishTestCase):
    """Household profiles, bulk setup, extending links and the share message."""

    def setUp(self):
        """Create the admin and a fake Silo."""
        cache.clear()
        self.admin = get_user_model().objects.create_user(username="boss", password="x")
        self.silo = FakeSilo()
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_other_profiles_get_their_own_accounts(self, _import_task):
        """With profiles on, the kid profile gets an account bound to it."""
        result = silo_onboarding.set_up(
            self.admin,
            "newbie",
            "secret-pass",
            profiles=True,
        )

        kid = get_user_model().objects.get(silo_profile_id="kid")
        self.assertEqual(kid.username, "newbie-kid")
        self.assertTrue(kid.check_password("secret-pass"))
        self.assertEqual(kid.silo_username, "newbie")
        self.assertEqual(
            [body["profile_id"] for body in self.silo.made_keys()],
            [PROFILE, "kid"],
        )
        self.assertEqual(
            result.onboarding.extra_accounts,
            [{"username": "newbie-kid", "profile": "Kid"}],
        )

    def test_without_profiles_only_the_main_profile(self, _import_task):
        """By default only the main profile is set up."""
        silo_onboarding.set_up(self.admin, "newbie", "secret-pass")
        self.assertFalse(
            get_user_model().objects.filter(silo_profile_id="kid").exists()
        )

    def test_parse_bulk(self, _import_task):
        """Lines of 'username password'; blank or one-word lines are skipped."""
        self.assertEqual(
            silo_onboarding.parse_bulk("anna pass one\n\nbob  p2 \nlonely\n"),
            [("anna", "pass one"), ("bob", "p2")],
        )

    def test_extend_revives_an_expired_link(self, _import_task):
        """Extending gives the link 7 more days from now."""
        result = silo_onboarding.set_up(self.admin, "newbie", "secret-pass")
        link = result.onboarding
        link.expires_at = timezone.now() - timedelta(days=1)
        link.save()

        silo_onboarding.extend(link)

        link.refresh_from_db()
        self.assertTrue(link.is_active)
        self.assertGreater(link.expires_at, timezone.now() + timedelta(days=6))

    def test_share_message_has_link(self, _import_task):
        """The ready-to-send message contains the link."""
        result = silo_onboarding.set_up(self.admin, "newbie", "secret-pass")
        message = silo_onboarding.share_message(
            result.onboarding, "https://x/velkommen/t"
        )
        self.assertIn("https://x/velkommen/t", message)
        self.assertIn("Silo", message)


@override_settings(SILO_URL=SILO)
class SiloPasswordLoginTests(DanishTestCase):
    """Signing in to SiloTrack with the (changed) Silo password."""

    def setUp(self):
        """A user set up from Silo whose Silo password has since changed."""
        cache.clear()
        self.silo = FakeSilo(password="new-silo-pass")
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user(
            username="newbie",
            password="old-pass",
        )
        self.user.silo_username = "newbie"
        self.user.silo_profile_id = PROFILE
        self.user.silo_api_key = helpers.encrypt("sa_old")
        self.user.save()

    def test_new_silo_password_signs_in_and_is_kept(self):
        """Silo accepts the new password, so SiloTrack takes it too."""
        self.assertTrue(self.client.login(username="newbie", password="new-silo-pass"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("new-silo-pass"))
        # The key still worked, so no new one was made
        self.assertEqual(self.silo.made_keys(), [])

    def test_wrong_password_is_refused(self):
        """A password neither SiloTrack nor Silo knows is refused."""
        self.assertFalse(self.client.login(username="newbie", password="nope"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-pass"))

    def test_broken_key_is_replaced_at_sign_in(self):
        """A key Silo stopped accepting is replaced while signed in to Silo."""
        self.user.silo_last_error = "Silo no longer accepts your API key."
        self.user.save()

        self.assertTrue(self.client.login(username="newbie", password="new-silo-pass"))

        self.user.refresh_from_db()
        self.assertEqual(helpers.decrypt(self.user.silo_api_key), "sa_new_key")
        self.assertEqual(self.user.silo_last_error, "")

    def test_key_without_new_scopes_is_renewed_and_old_one_deleted(self):
        """A key made before requests/notifications existed is replaced."""
        self.silo.scope_status = 403
        self.silo.keys = [
            {"id": "old", "label": "SiloTrack", "profile_id": PROFILE},
            {"id": "kid-key", "label": "SiloTrack", "profile_id": "kid"},
            {"id": "own", "label": "My script", "profile_id": PROFILE},
        ]

        self.assertTrue(self.client.login(username="newbie", password="new-silo-pass"))

        self.user.refresh_from_db()
        self.assertEqual(helpers.decrypt(self.user.silo_api_key), "sa_new_key")
        deleted = [path for method, path, _b in self.silo.calls if method == "DELETE"]
        # Only this profile's old SiloTrack key goes
        self.assertEqual(deleted, ["/api-keys/old"])

    def test_all_keys_lacking_scopes_are_renewed(self):
        """Keys without the e-book scope are renewed with the kept password."""
        self.silo.password = "kept-pass"
        self.silo.scope_status = 403
        silo_onboarding.remember_password(self.user, "kept-pass")
        waiting = get_user_model().objects.create_user(username="nopass")
        waiting.silo_username = "nopass"
        waiting.silo_profile_id = "kid"
        waiting.silo_api_key = helpers.encrypt("sa_kid")
        waiting.save()

        counts = silo_onboarding.renew_keys_lacking_scopes()

        self.assertEqual(
            counts, {"renewed": 1, "current": 0, "waiting": 1, "failed": 0}
        )
        self.user.refresh_from_db()
        self.assertEqual(helpers.decrypt(self.user.silo_api_key), "sa_new_key")

    def test_keys_with_every_scope_are_left(self):
        """Working keys with every scope make no Silo sign-in."""
        silo_onboarding.remember_password(self.user, "new-silo-pass")
        counts = silo_onboarding.renew_keys_lacking_scopes()
        self.assertEqual(
            counts, {"renewed": 0, "current": 0, "waiting": 0, "failed": 0}
        )
        self.assertFalse([c for c in self.silo.calls if c[1] == "/auth/login"])

    def test_no_endless_renewal_without_an_ebook_scope(self):
        """When Silo offers no e-book scope, a key is renewed once, not every time."""
        silo_onboarding.remember_password(self.user, "new-silo-pass")
        self.silo.ebook_status = 403  # only the e-book route is refused
        # Silo offers a library scope, but even with it e-books stay refused
        self.silo.offered = [
            {"name": "libraries:read", "description": "", "audience": "user"},
        ]

        other = get_user_model().objects.create_user(username="kid-user")
        other.silo_username = "newbie"
        other.silo_profile_id = "kid"
        other.silo_api_key = helpers.encrypt("sa_kid")
        other.save()
        silo_onboarding.remember_password(other, "new-silo-pass")

        first = silo_onboarding.renew_keys_lacking_scopes()
        silo.forget_scopes(self.user)
        second = silo_onboarding.renew_keys_lacking_scopes()

        # Once one new key shows Silo has no e-book scope, the rest are left
        self.assertEqual(first, {"renewed": 1, "current": 1, "waiting": 0, "failed": 0})
        self.assertEqual(len(self.silo.made_keys()), 1)
        self.assertEqual(second["renewed"], 0)

    def test_accounts_without_silo_are_left_alone(self):
        """An account not connected to Silo never asks Silo."""
        self.user.silo_username = ""
        self.user.silo_profile_id = ""
        self.user.save()
        self.assertFalse(self.client.login(username="newbie", password="new-silo-pass"))
        self.assertEqual(self.silo.calls, [])

    def test_api_key_account_learns_its_silo_username(self):
        """An account connected with a key tries its own username in Silo."""
        self.user.silo_username = ""
        self.user.save()

        self.assertTrue(self.client.login(username="newbie", password="new-silo-pass"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_username, "newbie")

    def test_other_silo_login_is_not_trusted(self):
        """A Silo login that does not own the account's profile is refused."""
        self.user.silo_username = ""
        self.user.silo_profile_id = "someone-elses-profile"
        self.user.save()

        self.assertFalse(self.client.login(username="newbie", password="new-silo-pass"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.silo_username, "")


class GettingStartedPageTests(DanishTestCase):
    """The permanent Kom i gang page."""

    @override_settings(SILO_JELLYFIN_URL="https://jf.new.example")
    def test_the_configured_jellyfin_address_wins(self, *_args):
        """A link made before a domain move shows the current Jellyfin address."""
        link = SiloOnboarding(jellyfin_url="https://jf.old.example")
        self.assertEqual(link.jellyfin_details["url"], "https://jf.new.example")

    @override_settings(SILO_JELLYFIN_URL="")
    def test_shows_own_jellyfin_details(self):
        """A user set up from Silo sees their Jellyfin server address."""
        user = get_user_model().objects.create_user(username="newbie", password="x")
        SiloOnboarding.objects.create(
            token="t1",
            user=user,
            silo_username="newbie",
            jellyfin_url="https://jf.silo.example",
            expires_at=timezone.now() - timedelta(days=30),
        )
        self.client.force_login(user)

        page = self.client.get(reverse("getting_started"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "https://jf.silo.example")
        self.assertContains(page, "Silo Media Player")

    def test_without_setup_shows_general_steps(self):
        """Without stored details it explains where to find them."""
        user = get_user_model().objects.create_user(username="other", password="x")
        self.client.force_login(user)

        page = self.client.get(reverse("getting_started"))

        self.assertContains(page, "Jellyfin kompatibel app")
        self.assertNotContains(page, "Serveradresse")


@override_settings(SILO_URL=SILO)
@patch("integrations.tasks.silo_import_history.delay")
class AdminPageTests(DanishTestCase):
    """The admin page's bulk setup, list and read-only snapshot."""

    def setUp(self):
        """A staff user, a fake Silo and a request factory."""
        from django.contrib.messages.storage.fallback import (
            FallbackStorage,
        )
        from django.test import RequestFactory

        cache.clear()
        self.admin = get_user_model().objects.create_user(
            username="boss",
            password="x",
            is_staff=True,
            is_superuser=True,
        )
        self.silo = FakeSilo()
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.factory = RequestFactory()
        self.storage = FallbackStorage

        def post(data):
            request = self.factory.post("/admin/velkomst/", data)
            request.user = self.admin
            request.session = self.client.session
            request._messages = self.storage(request)
            return request

        self.post = post

    def test_bulk_setup_lists_links_and_errors(self, _import_task):
        """Each line is set up; a wrong login shows its error, not a link."""
        from app.admin_onboarding import onboarding_view

        # The admin site's URLs are only routed when ADMIN_ENABLED is set
        with patch("app.admin_onboarding.admin.site.each_context", return_value={}):
            response = onboarding_view(
                self.post(
                    {
                        "action": "bulk",
                        "bulk": "newbie secret-pass\nwrongun nope",
                        "show_password": "on",
                    },
                ),
            )
        good, bad = response.context_data["results"]

        self.assertIn("/velkommen/", good["url"])
        self.assertIn(good["url"], good["message"])
        self.assertEqual(bad["username"], "wrongun")
        self.assertIn("Silo", bad["error"])
        self.assertEqual(SiloOnboarding.objects.count(), 1)

    def test_snapshot_reads_without_writing(self, _import_task):
        """The snapshot only reads from Silo."""
        from app import admin_onboarding

        link = silo_onboarding.set_up(self.admin, "newbie", "secret-pass").onboarding
        self.silo.calls.clear()

        admin_onboarding._take_snapshot(
            self.post({"action": "snapshot", "onboarding_id": link.id}),
        )

        snapshot = cache.get(admin_onboarding.SNAPSHOT_KEY)
        self.assertEqual(snapshot["user"], "newbie")
        self.assertIn("home_sections", snapshot)
        methods = {method for method, path, _body in self.silo.calls}
        self.assertEqual(methods - {"GET"}, {"POST"})  # only login and logout
        posted = {path for method, path, _body in self.silo.calls if method == "POST"}
        self.assertEqual(posted, {"/auth/login", "/auth/logout"})


@override_settings(SILO_URL=SILO)
@patch("integrations.tasks.silo_import_history.delay")
class BackgroundPresetTests(DanishTestCase):
    """The start screen preset is applied by a background job."""

    def setUp(self):
        """A fake Silo that also answers the preset's pages."""
        cache.clear()
        self.admin = get_user_model().objects.create_user(username="boss", password="x")
        self.silo = FakeSilo()
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch("integrations.tasks.silo_apply_preset.delay")
    def test_setup_queues_the_preset_with_an_encrypted_password(self, queued, _import):
        """Setup hands the job an encrypted password, never the plain one."""
        with self.captureOnCommitCallbacks(execute=True):
            silo_onboarding.set_up(self.admin, "newbie", "secret-pass")

        queued.assert_called_once()
        username, encrypted, profile_ids = queued.call_args.args
        self.assertEqual(username, "newbie")
        self.assertNotIn("secret-pass", encrypted)
        self.assertEqual(helpers.decrypt(encrypted), "secret-pass")
        self.assertEqual(profile_ids, [PROFILE])

    def test_job_applies_and_reports(self, _import):
        """The job signs in, writes the pages and keeps a result for the admin."""
        from integrations import tasks

        result = tasks.silo_apply_preset(
            "newbie",
            helpers.encrypt("secret-pass"),
            [PROFILE],
        )

        self.assertEqual(result, "done")
        writes = [path for method, path, _body in self.silo.calls if method == "PUT"]
        self.assertIn("/profile/sections", writes)
        reports = silo_onboarding.recent_reports()
        self.assertEqual(reports[0]["name"], "newbie")

    def test_rows_are_named_in_the_users_language(self, _import):
        """A profile whose SiloTrack user uses English gets English rows."""
        from integrations import tasks

        get_user_model().objects.create_user(
            username="newbie",
            password="x",
            silo_profile_id=PROFILE,
            language="en",
        )
        tasks.silo_apply_preset("newbie", helpers.encrypt("secret-pass"), [PROFILE])

        titles = [
            row["title"]
            for method, path, body in self.silo.calls
            if method == "PUT" and path == "/profile/sections"
            for row in (body or {}).get("overrides", [])
        ]
        self.assertIn("Your watchlist", titles)
        self.assertNotIn("Din huskeliste", titles)

    def test_job_reports_a_refused_login(self, _import):
        """A login Silo refuses is reported, not raised."""
        from integrations import tasks

        tasks.silo_apply_preset("newbie", helpers.encrypt("wrong"), None)

        self.assertIn("Silo", silo_onboarding.recent_reports()[0]["error"])


@override_settings(SILO_URL=SILO)
@patch("integrations.tasks.silo_import_history.delay")
@patch("integrations.tasks.silo_apply_preset.delay")
class HouseholdTests(DanishTestCase):
    """Users add their household's other profiles themselves."""

    def setUp(self):
        """A connected user whose Silo login has a second profile."""
        cache.clear()
        self.silo = FakeSilo()
        for target in ("integrations.silo_onboard", "integrations.silo"):
            patcher = patch(f"{target}.requests.request", side_effect=self.silo)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user(
            username="newbie", password="secret-pass"
        )
        self.user.silo_username = "newbie"
        self.user.silo_profile_id = PROFILE
        self.user.silo_api_key = helpers.encrypt("sa_old")
        self.user.save()
        self.client.force_login(self.user)

    def test_kid_profile_gets_an_account(self, preset_task, _import):
        """The other profile gets an account with the same password, once."""
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("getting_started"),
                {"action": "household", "password": "secret-pass"},
            )
        self.assertEqual(response.status_code, 302)
        kid = get_user_model().objects.get(silo_profile_id="kid")
        self.assertEqual(kid.username, "newbie-kid")
        self.assertTrue(kid.check_password("secret-pass"))
        preset_task.assert_called_once()

        # A second time recognises the account instead of making another
        accounts, _notes = silo_onboarding.add_household(self.user, "secret-pass")
        self.assertEqual(
            accounts, [{"username": "newbie-kid", "profile": "Kid", "created": False}]
        )

    def test_wrong_password(self, _preset, _import):
        """A wrong Silo password makes nothing."""
        with self.assertRaises(silo_onboarding.SetupError):
            silo_onboarding.add_household(self.user, "wrong")
        self.assertFalse(
            get_user_model().objects.filter(silo_profile_id="kid").exists()
        )
