from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from app.tests.danish import DanishTestCase


@override_settings(SILO_ONBOARDING=False)
class HomeCacheTests(DanishTestCase):
    """Home rows kept in the browser show at once, then refresh themselves."""

    def setUp(self):
        """A logged-in user with Silo, so every row is on the page."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.user.silo_profile_id = "p1"
        self.user.save()
        self.client.force_login(self.user)

    def key(self):
        return self.client.get(reverse("home")).context["home_cache_key"]

    def test_rows_are_marked_for_the_cache(self):
        """Every row that refreshes itself is stored; live playback is not."""
        page = self.client.get(reverse("home"))
        self.assertContains(page, "data-home-cache-key=")
        self.assertContains(page, "data-home-cache=", count=11)
        self.assertContains(page, "js/home_cache.js")
        html = page.content.decode()
        now_playing = html.split(reverse("silo_now_playing"))[0].rsplit("<div", 1)[1]
        self.assertNotIn("data-home-cache", now_playing)

    def test_home_is_about_now(self):
        """Suggestions live in Opdag; Home keeps what is going on."""
        page = self.client.get(reverse("home")).content.decode()
        for name in (
            "home_discover",
            "home_new_for_you",
            "home_because",
            "home_popular",
        ):
            self.assertNotIn(reverse(name), page, name)
        with patch("integrations.silo_catalog.has_index", return_value=True):
            opdag = self.client.get(reverse("discover")).content.decode()
        for name in ("home_new_for_you", "home_popular"):
            self.assertIn(reverse(name), opdag, name)

    def test_key_is_per_user(self):
        """Another user never gets the same key on a shared device."""
        first = self.key()
        other = get_user_model().objects.create_user(username="bo", password="x")
        self.client.force_login(other)
        self.assertNotEqual(first, self.key())

    def test_key_changes_with_a_new_login(self):
        """A new login starts with no stored rows."""
        first = self.key()
        self.user.refresh_from_db()
        self.user.last_login += timedelta(hours=1)
        self.user.save(update_fields=["last_login"])
        self.assertNotEqual(first, self.key())

    def test_key_changes_with_the_language(self):
        """Rows stored in Danish are not shown after switching to English."""
        first = self.key()
        self.user.language = "en"
        self.user.save()
        self.assertNotEqual(first, self.key())

    def test_no_template_comment_shows_on_the_page(self):
        """Comments in the Home template never show up as text."""
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "{#")
        self.assertNotContains(page, "#}")

    def test_every_row_refreshes_at_once(self):
        """Rows show stored content, so all of them refresh on load, not on scroll."""
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, 'hx-trigger="revealed"')
        self.assertContains(page, "homerefresh", count=12)

    def test_timed_rows_pause_in_a_hidden_tab(self):
        """Live playback and Continue only poll while the page is visible."""
        page = self.client.get(reverse("home"))
        self.assertContains(page, "every 30s [!document.hidden]")
        self.assertContains(page, "every 300s [!document.hidden]")
