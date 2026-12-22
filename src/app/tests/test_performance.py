"""Speed work: caches, fewer requests, and the bugs found while measuring."""

import json
import re
import time
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from app import stats_cache, timing
from app.models import Item, MediaTypes, Movie, Sources, Status
from app.tests.danish import DanishTestCase
from integrations import silo, silo_home, silo_notifications, silo_now_playing, silo_org
from integrations.tests.test_silo_user_features import (
    add_episodes,
    add_movie,
    make_user,
)


@override_settings(SILO_ONBOARDING=False)
class TitlePageNumberTests(DanishTestCase):
    """Danish number formatting must not reach JavaScript or CSS."""

    def setUp(self):
        """A rated movie, so the rating widget gets a number."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)
        item = Item.objects.create(
            media_id="238",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Test Movie",
            image="i.jpg",
        )
        Movie.objects.bulk_create(
            [
                Movie(
                    item=item, user=self.user, status=Status.COMPLETED.value, score=8.5
                ),
            ]
        )

    @patch("app.providers.services.get_media_metadata")
    def test_rating_is_a_javascript_number(self, metadata):
        """8.5 stays 8.5 inside x-data, not 8,5 (a syntax error in Danish)."""
        metadata.return_value = {
            "media_id": "238",
            "title": "Test Movie",
            "media_type": MediaTypes.MOVIE.value,
            "source": Sources.TMDB.value,
            "image": "i.jpg",
            "overview": "",
        }
        page = self.client.get(
            reverse("media_details", args=["tmdb", "movie", "238", "test-movie"])
        )
        html = page.content.decode()
        self.assertIn("rating: 8.5,", html)
        self.assertNotRegex(html, r"rating: \d+,\d")
        self.assertNotRegex(html, r'"score": \d+,\d')


@override_settings(SILO_ONBOARDING=False, ROOT_URLCONF="app.tests.admin_urls")
class AdminSearchBoxTests(DanishTestCase):
    """Edit pages pick titles with a search box, not a dropdown of every title."""

    def setUp(self):
        """An admin and a movie to edit."""
        self.admin = get_user_model().objects.create_superuser(
            username="boss", password="x"
        )
        self.client.force_login(self.admin)
        self.movie = add_movie(self.admin)
        for number in range(30):
            Item.objects.create(
                media_id=f"x{number}",
                source=Sources.MANUAL.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Filler {number}",
                image="i",
            )

    def test_movie_edit_page_has_no_title_dropdown(self):
        """The item field is an autocomplete box with only the current title."""
        page = self.client.get(reverse("admin:app_movie_change", args=[self.movie.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "admin-autocomplete")
        self.assertNotContains(page, "Filler 1<")

    def test_user_edit_page_has_no_title_dropdown(self):
        """Excluded notification titles are searched for too."""
        page = self.client.get(reverse("admin:users_user_change", args=[self.admin.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Filler 1<")


@override_settings(SILO_ONBOARDING=False)
class PageWeightTests(DanishTestCase):
    """Fewer and cheaper requests on every page."""

    def setUp(self):
        """A logged-in user with Silo."""
        cache.clear()
        self.user = make_user()
        self.client.force_login(self.user)

    def test_danish_select2_file_exists(self):
        """Lister asked for js/i18n/da.js and got a 404."""
        self.assertIsNotNone(finders.find("js/i18n/da.js"))

    def test_translations_are_cached_by_the_browser(self):
        """The catalog has a version in its address and a long cache time."""
        page = self.client.get(reverse("home")).content.decode()
        self.assertRegex(page, r"jsi18n/\?language=da&amp;v=\d+")
        answer = self.client.get(reverse("javascript-catalog") + "?language=da&v=1")
        self.assertIn("max-age=31536000", answer["Cache-Control"])

    def test_badges_are_in_the_page(self):
        """A known unread count is in the page; nothing is fetched on load."""
        cache.set(f"silo-unread-{self.user.id}", 3)
        page = self.client.get(reverse("home")).content.decode()
        badge = re.search(
            r'<span hx-get="/silo/beskeder/antal"[^>]*>(.*?)</span></span>',
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(badge)
        self.assertIn(">3<", badge.group(0))
        self.assertNotIn("load,", badge.group(0))

    def test_unknown_unread_count_is_fetched_after_load(self):
        """Without a cached count the badge still asks after the page shows."""
        page = self.client.get(reverse("home")).content.decode()
        self.assertIn(
            'hx-get="/silo/beskeder/antal" hx-trigger="load, every 300s', page
        )

    def test_link_prefetch_rules_are_valid(self):
        """The speculation rules are valid JSON and never prefetch logout or admin."""
        page = self.client.get(reverse("home")).content.decode()
        raw = re.search(
            r'<script type="speculationrules">(.*?)</script>', page, re.DOTALL
        ).group(1)
        rules = json.loads(raw)
        excluded = rules["prefetch"][0]["where"]["and"][1]["not"]["href_matches"]
        for path in ("/logout*", "/admin/*", "/test_notification*", "/export/*"):
            self.assertIn(path, excluded)


class NewEpisodesTests(DanishTestCase):
    """The "Nye afsnit" row: built in parallel, refreshed in the background."""

    def setUp(self):
        """A user who watched two series lately."""
        cache.clear()
        self.user = make_user()
        add_episodes(self.user, tv_id="1399", title="Game of Thrones")
        add_episodes(self.user, tv_id="1396", title="Breaking Bad")

    def fake(self):
        client = MagicMock()
        client.item.return_value = {
            "user_state": {"unplayed_count": 2},
            "poster_url": "/p.jpg",
        }
        return client

    def test_builds_a_card_per_series(self):
        """Every series with a next episode gets a card."""
        with (
            patch("integrations.silo.client_for", return_value=self.fake()),
            patch(
                "integrations.silo_lists.content_id_for",
                side_effect=lambda c, t, i: f"series-{i}",
            ),
            patch(
                "integrations.silo_title.next_episode",
                return_value={
                    "season_number": 1,
                    "episode_number": 4,
                    "title": "Next",
                    "id": "e",
                },
            ),
        ):
            cards = silo_home.new_episodes(self.user)
        self.assertEqual(
            {card["title"] for card in cards}, {"Game of Thrones", "Breaking Bad"}
        )

    def test_an_old_row_is_shown_while_it_is_rebuilt(self):
        """Past its time the saved row is returned at once and a task rebuilds it."""
        cache.set(
            f"silo-new-episodes-{self.user.id}",
            {
                "at": time.time() - silo_home.NEW_EPISODES_CACHE - 1,
                "cards": [{"title": "Old"}],
            },
        )
        with (
            patch("integrations.silo.client_for", return_value=self.fake()),
            patch("integrations.tasks.silo_refresh_new_episodes.delay") as rebuild,
        ):
            cards = silo_home.new_episodes(self.user)
            silo_home.new_episodes(self.user)
        self.assertEqual(cards, [{"title": "Old"}])
        rebuild.assert_called_once_with(self.user.id)

    def test_threads_get_their_own_client(self):
        """A real client is copied per thread; its item memory is not shared."""
        client = silo.SiloClient("sa_key", "p1")
        copy = silo_home._thread_client(client)
        self.assertIsNot(copy, client)
        self.assertEqual((copy.api_key, copy.profile_id), ("sa_key", "p1"))


class SiloCacheTests(DanishTestCase):
    """Silo answers kept a little while."""

    def setUp(self):
        """A Silo user and an empty cache."""
        cache.clear()
        self.user = make_user()

    def test_notifications_are_kept_until_marked_read(self):
        """The list is read once a minute; marking all read forgets it."""
        fake = MagicMock()
        fake.get.return_value = {
            "items": [{"type": "new_episode", "series_title": "X", "read_at": None}],
            "read_cutoff": "c",
        }
        with patch("integrations.silo.client_for", return_value=fake):
            silo_notifications.notifications(self.user)
            silo_notifications.notifications(self.user)
            self.assertEqual(fake.get.call_count, 1)
            silo_notifications.mark_all_read(self.user)
            silo_notifications.notifications(self.user)
        self.assertEqual(
            [c.args[0] for c in fake.get.call_args_list].count("/notifications"),
            3,
        )

    def test_continue_section_is_remembered_and_looked_up_again_when_moved(self):
        """The layout is read once; a 404 (new start screen) reads it again."""
        fake = MagicMock()
        layout = {"sections": [{"id": "s1", "section_type": "continue_watching"}]}
        calls = {"items": 0}

        def get(path, **_params):
            if path == "/home/layout":
                return layout
            calls["items"] += 1
            if calls["items"] == 2:
                raise silo.SiloNotFoundError(path)
            return {"items": []}

        fake.get.side_effect = get
        with patch("integrations.silo.client_for", return_value=fake):
            silo_now_playing.continue_watching(self.user)
            cache.delete(f"silo-continue-{self.user.id}")
            silo_now_playing.continue_watching(self.user)
        paths = [c.args[0] for c in fake.get.call_args_list]
        self.assertEqual(paths.count("/home/layout"), 2)
        self.assertEqual(calls["items"], 3)

    def test_old_organization_list_is_shown_while_it_is_read_again(self):
        """An admin page gets the saved list at once; a task reads Silo."""
        path = "/organization/groups"
        cache.set(silo_org._cache_key(path), {"at": 0, "answer": {"groups": ["old"]}})
        session = silo_org.OrgSession.__new__(silo_org.OrgSession)
        with patch("integrations.tasks.silo_org_refresh.delay") as refresh:
            answer = session.get(path)
        self.assertEqual(answer, {"groups": ["old"]})
        refresh.assert_called_once_with(path)


@override_settings(SILO_ONBOARDING=False)
class StatisticsCacheTests(DanishTestCase):
    """Statistik keeps its numbers until the user's media changes."""

    def setUp(self):
        """A user with one movie."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.client.force_login(self.user)
        add_movie(self.user)

    def test_numbers_are_kept_and_forgotten_on_change(self):
        """A second visit is served from the cache; a new title clears it."""
        url = reverse("statistics") + "?start-date=all&end-date=all"
        with patch(
            "app.views._statistics_context",
            wraps=__import__("app.views").views._statistics_context,
        ) as build:
            self.client.get(url)
            self.client.get(url)
            self.assertEqual(build.call_count, 1)
            add_movie(self.user, media_id="550", title="Fight Club")
            self.client.get(url)
            self.assertEqual(build.call_count, 2)

    def test_key_differs_per_user_and_language(self):
        """Two users never share numbers."""
        other = get_user_model().objects.create_user(username="bo", password="x")
        self.assertNotEqual(stats_cache.key(self.user, ""), stats_cache.key(other, ""))


@override_settings(SILO_ONBOARDING=False, ROOT_URLCONF="app.tests.admin_urls")
class TimingTests(DanishTestCase):
    """Page times are kept and shown on the health page."""

    def setUp(self):
        """An admin; today's timings cleared."""
        self.admin = get_user_model().objects.create_superuser(
            username="boss", password="x"
        )
        self.client.force_login(self.admin)
        from django.utils import timezone

        timing._redis().delete(timing._day_key(timezone.localdate()))

    def test_requests_are_timed_per_route(self):
        """A page visit is counted under its URL pattern."""
        self.client.get(reverse("faq"))
        self.client.get(reverse("faq"))
        rows = {row["route"]: row for row in timing.slowest(min_count=1)}
        self.assertEqual(rows["GET /faq"]["count"], 2)

    def test_health_page_lists_the_slowest_pages(self):
        """The admin health page shows the timings."""
        timing.record("GET /slow-page", 2500)
        timing.record("GET /slow-page", 1500)
        page = self.client.get(reverse("admin:silotrack_health"))
        self.assertContains(page, "Langsomste sider")
        self.assertContains(page, "GET /slow-page")
        self.assertContains(page, "2000 ms")


class QuickHealthTests(DanishTestCase):
    """The health check the load balancer polls answers fast without celery."""

    def test_quick_health_ok(self):
        """It answers ok without a login."""
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_quick_health_reports_a_broken_database(self):
        """A failing database makes it answer 503."""
        with patch("app.health.connection") as conn:
            conn.cursor.side_effect = Exception("down")
            response = self.client.get("/health/")
        self.assertEqual(response.status_code, 503)
