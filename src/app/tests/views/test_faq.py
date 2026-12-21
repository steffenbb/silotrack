from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from app.tests.danish import DanishTestCase


class FaqViewTests(DanishTestCase):
    """The FAQ page explains TrackHyggeren; the admin part is staff only."""

    def setUp(self):
        """Create and log in a regular user."""
        self.credentials = {"username": "reader", "password": "pw12345!"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def test_regular_user_sees_faq_without_admin_section(self):
        """Users get the Silo answers but not the admin section."""
        page = self.client.get(reverse("faq"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Synkronisering med Silo")
        self.assertContains(page, "Importér historik fra Silo")
        self.assertNotContains(page, 'id="admin"')

    def test_staff_sees_admin_section(self):
        """Admins also get the section about the admin pages."""
        self.user.is_staff = True
        self.user.save()

        def fake_reverse(name, *args, **kwargs):
            # The admin's URLs only exist when ADMIN_ENABLED is set at start
            return "/admin/" if name == "admin:index" else reverse(name, *args, **kwargs)

        with patch("app.faq.reverse", side_effect=fake_reverse):
            page = self.client.get(reverse("faq"))

        self.assertContains(page, 'id="admin"')
        self.assertContains(page, "Systemhelbred")
