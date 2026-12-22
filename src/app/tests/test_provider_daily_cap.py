from unittest import mock

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings

from app.providers import services


@override_settings(HARDCOVER_DAILY_CAP=3)
class ProviderDailyCapTests(TestCase):
    def setUp(self):
        cache.delete(services.BLOCKED_KEY.format(provider="hardcover"))
        self._clear()
        self.addCleanup(self._clear)

    def _clear(self):
        day = services.datetime.datetime.now(services.datetime.UTC).strftime("%Y-%m-%d")
        for provider in ("hardcover", "tmdb"):
            cache.delete(services.DAILY_COUNT_KEY.format(provider=provider, day=day))

    def _ok(self):
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {}}
        return response

    def test_stops_after_the_cap_without_calling_the_api(self):
        with mock.patch.object(
            services.session, "post", return_value=self._ok()
        ) as post:
            for _ in range(3):
                services.api_request(
                    "hardcover", "POST", "https://example.test", params={}
                )
            with self.assertRaises(requests.exceptions.HTTPError) as ctx:
                services.api_request(
                    "hardcover", "POST", "https://example.test", params={}
                )
        self.assertEqual(post.call_count, 3)
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(services.provider_requests_today("hardcover"), 4)

    def test_other_providers_are_not_capped(self):
        with mock.patch.object(services.session, "get", return_value=self._ok()) as get:
            for _ in range(5):
                services.api_request("tmdb", "GET", "https://example.test")
        self.assertEqual(get.call_count, 5)
        self.assertEqual(services.provider_requests_today("tmdb"), 0)

    @override_settings(HARDCOVER_DAILY_CAP=0)
    def test_zero_turns_the_cap_off(self):
        with mock.patch.object(
            services.session, "post", return_value=self._ok()
        ) as post:
            for _ in range(5):
                services.api_request(
                    "hardcover", "POST", "https://example.test", params={}
                )
        self.assertEqual(post.call_count, 5)
