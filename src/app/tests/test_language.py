"""The interface language: the user's choice, or else the browser's."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from app.middleware import browser_language


class BrowserLanguageTests(TestCase):
    """Danish when the browser asks for Danish or says nothing, else English."""

    def language_for(self, header):
        request = RequestFactory().get("/", HTTP_ACCEPT_LANGUAGE=header)
        return browser_language(request)

    def test_rules(self):
        self.assertEqual(self.language_for("da-DK,da;q=0.9,en;q=0.8"), "da")
        self.assertEqual(self.language_for("da"), "da")
        with override_settings(LANGUAGE_CODE="da"):
            self.assertEqual(self.language_for(""), "da")
        with override_settings(LANGUAGE_CODE="en"):
            self.assertEqual(self.language_for(""), "en")
        self.assertEqual(self.language_for("en-US,en;q=0.9,da;q=0.8"), "en")
        self.assertEqual(self.language_for("sv-SE"), "en")
        self.assertEqual(self.language_for("de"), "en")


class UserLanguageTests(TestCase):
    """Logged-in users: an explicit choice wins over the browser."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)

    def test_new_users_follow_the_browser(self):
        self.assertEqual(self.user.language, "auto")
        response = self.client.get(reverse("friends"), HTTP_ACCEPT_LANGUAGE="en-GB")
        self.assertContains(response, "Find a friend")
        self.user.refresh_from_db()
        self.assertEqual(self.user.browser_language, "en")
        self.assertEqual(self.user.ui_language, "en")

        response = self.client.get(reverse("friends"), HTTP_ACCEPT_LANGUAGE="da")
        self.assertContains(response, "Find en ven")
        self.user.refresh_from_db()
        self.assertEqual(self.user.ui_language, "da")

    def test_chosen_language_wins(self):
        self.user.language = "da"
        self.user.save(update_fields=["language"])
        response = self.client.get(reverse("friends"), HTTP_ACCEPT_LANGUAGE="en-US")
        self.assertContains(response, "Find en ven")

        self.user.language = "en"
        self.user.save(update_fields=["language"])
        response = self.client.get(reverse("friends"), HTTP_ACCEPT_LANGUAGE="da")
        self.assertContains(response, "Find a friend")

    def test_visitors_follow_the_browser(self):
        self.client.logout()
        response = self.client.get(
            reverse("account_login"), HTTP_ACCEPT_LANGUAGE="en-US"
        )
        self.assertEqual(response.headers.get("Content-Language"), "en")
        response = self.client.get(
            reverse("account_login"), HTTP_ACCEPT_LANGUAGE="da-DK"
        )
        self.assertEqual(response.headers.get("Content-Language"), "da")

    def test_mails_and_pushes_use_the_users_language(self):
        self.user.browser_language = "en"
        self.user.save(update_fields=["browser_language"])
        with translation.override(self.user.ui_language):
            self.assertEqual(
                translation.gettext("Ny venneanmodning"), "New friend request"
            )


@mock.patch(
    "users.views.tmdb.watch_provider_regions", return_value=[("UNSET", "Unset")]
)
class SiloRowsOfferTests(TestCase):
    """After a language change, Silo users are offered new row names."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="anna",
            password="x",
            silo_profile_id="p1",
            language="da",
        )
        self.client.force_login(self.user)

    def test_offer_after_switching_language(self, _regions):
        page = self.client.get(reverse("preferences"))
        self.assertNotContains(page, "Opdater mine Silo-rækker")
        self.client.post(reverse("preferences"), {"language": "en"})
        page = self.client.get(reverse("preferences"))
        self.assertContains(page, "Should the rows in Silo be in English too?")

        with (
            mock.patch(
                "users.silo_onboarding.stored_password", return_value=("pw", "anna")
            ),
            mock.patch("users.silo_onboarding.queue_preset") as queued,
        ):
            self.client.post(reverse("silo_rows_language"))
        queued.assert_called_once_with("anna", "pw", ["p1"])
        page = self.client.get(reverse("preferences"))
        self.assertNotContains(page, "Should the rows in Silo be in English too?")

    def test_without_a_stored_password_go_to_the_reset(self, _regions):
        with mock.patch("users.silo_onboarding.stored_password", return_value=None):
            response = self.client.post(reverse("silo_rows_language"))
        self.assertEqual(response.url, reverse("getting_started") + "#silo-reset")

    def test_no_offer_without_silo_or_without_a_change(self, _regions):
        self.client.post(reverse("preferences"), {"language": "da"})
        self.assertNotIn("silo_rows_language_offer", self.client.session)
        self.user.silo_profile_id = ""
        self.user.save()
        self.client.post(reverse("preferences"), {"language": "en"})
        self.assertNotIn("silo_rows_language_offer", self.client.session)
