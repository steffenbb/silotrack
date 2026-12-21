from django.test import TestCase


class RootFilesTests(TestCase):
    """Files browsers and crawlers ask for at the site's root."""

    def test_robots_txt_keeps_crawlers_out(self):
        """robots.txt answers without signing in and disallows everything."""
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Disallow: /", response.content.decode())

    def test_favicon_redirects_to_the_static_icon(self):
        """/favicon.ico points at the static icon."""
        response = self.client.get("/favicon.ico")
        self.assertEqual(response.status_code, 301)
        self.assertIn("favicon/favicon.ico", response["Location"])
