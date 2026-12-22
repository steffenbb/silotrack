from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from users.models import SiloOnboarding


@override_settings(ROOT_URLCONF="app.tests.admin_urls", SILO_BRIDGE_STATUS_URL="")
class AdminLayoutTests(TestCase):
    """Every page sits under its tab; the front page shows what needs doing."""

    def setUp(self):
        cache.clear()
        self.admin = get_user_model().objects.create_user(
            username="boss",
            password="pw12345!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.admin)

    def test_each_page_marks_its_tab_and_sub_tab(self):
        pages = {
            "silotrack_onboarding": ("Brugere", "Opret bruger"),
            "silotrack_links": ("Brugere", "Velkomstlinks"),
            "silotrack_users": ("Brugere", "Konti"),
            "silotrack_silo_groups": ("Silo", "Grupper"),
            "silotrack_silo_connection": ("Silo", "Forbindelse"),
            "silotrack_statistics": ("Drift", "Statistik"),
            "silotrack_database": ("Mere", "Database"),
        }
        for name, (tab, sub) in pages.items():
            response = self.client.get(reverse(f"admin:{name}"))
            self.assertEqual(response.status_code, 200, name)
            html = response.content.decode()
            self.assertRegex(
                html,
                rf'th-tab th-on"[^>]*>\s*<span[^>]*>[^<]*</span>\s*<span>{tab}</span>',
                name,
            )
            self.assertRegex(html, rf'th-subtab th-on"[^>]*>{sub}<', name)

    def test_front_page_lists_what_needs_attention(self):
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "Kræver opmærksomhed")
        self.assertContains(response, "Intet Silo-administratorlogin gemt")
        self.assertContains(response, "Aktive brugere")

    def test_old_addresses_redirect(self):
        response = self.client.get("/admin/velkomst/")
        self.assertRedirects(response, reverse("admin:silotrack_onboarding"))
        response = self.client.get("/admin/helbred/")
        self.assertRedirects(
            response,
            reverse("admin:silotrack_health"),
            fetch_redirect_response=False,
        )

    def test_links_page_extends_a_link(self):
        from datetime import timedelta

        from django.utils import timezone

        link = SiloOnboarding.objects.create(
            token="t1",
            user=self.admin,
            silo_username="boss",
            expires_at=timezone.now() + timedelta(days=1),
        )
        response = self.client.post(
            reverse("admin:silotrack_links"),
            {"action": "extend", "onboarding_id": link.id},
        )
        self.assertRedirects(response, reverse("admin:silotrack_links"))
        link.refresh_from_db()
        self.assertGreater(link.expires_at, timezone.now() + timedelta(days=6))
