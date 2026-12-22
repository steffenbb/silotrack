from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from users.models import SiloOnboarding


@override_settings(ROOT_URLCONF="app.tests.admin_urls")
class WelcomeLinksPageTests(TestCase):
    """Brugere › Velkomstlinks lists links by how far each person has come."""

    def setUp(self):
        users = get_user_model().objects
        self.client.force_login(users.create_superuser("boss", password="x"))
        now = timezone.now()
        for name, opened, logged_in, active in (
            ("expired", None, None, False),
            ("signedin", now, now, True),
            ("fresh", None, None, True),
            ("opener", now, None, True),
        ):
            user = users.create_user(name, password="x", last_login=logged_in)
            SiloOnboarding.objects.create(
                token=name,
                user=user,
                silo_username=name,
                first_opened_at=opened,
                expires_at=now + timedelta(days=3 if active else -1),
            )

    def test_links_that_need_a_nudge_come_first(self):
        page = self.client.get("/admin/brugere/velkomstlinks/").content.decode()
        order = [
            page.index(f">{name}</a>")
            for name in ("fresh", "opener", "signedin", "expired")
        ]
        self.assertEqual(order, sorted(order))
        self.assertIn('data-tags="new active"', page)
        self.assertIn('data-tags="old"', page)
        self.assertIn("Kopiér link", page)
