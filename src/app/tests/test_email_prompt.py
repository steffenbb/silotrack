from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from app.tests.danish import DanishTestCase


@override_settings(SILO_ONBOARDING=False)
class EmailPromptTests(DanishTestCase):
    """The Home card asking users without an email address to add one."""

    def setUp(self):
        """A user without an email address."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)

    def test_shown_without_email(self):
        """The card links to the email field in the account settings."""
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Tilføj din e-mailadresse")
        self.assertContains(page, reverse("account") + "#id_email")

    def test_not_shown_with_email(self):
        """Users with an address never see it."""
        self.user.email = "anna@example.com"
        self.user.save()
        self.assertNotContains(
            self.client.get(reverse("home")), "Tilføj din e-mailadresse"
        )

    def test_closing_it_is_remembered(self):
        """Once closed it stays closed, on every device."""
        response = self.client.post(reverse("dismiss_email_prompt"))
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.email_prompt_dismissed)
        self.assertNotContains(
            self.client.get(reverse("home")), "Tilføj din e-mailadresse"
        )

    def test_closing_needs_post(self):
        """A plain link cannot close it."""
        self.assertEqual(
            self.client.get(reverse("dismiss_email_prompt")).status_code, 405
        )
