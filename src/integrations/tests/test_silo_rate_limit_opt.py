"""Targeted tests for Silo API volume reduction and 429 rate-limit protection."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from app.models import Item
from integrations import (
    silo,
    silo_catalog,
    silo_collections,
    silo_health,
    silo_lists,
    silo_notifications,
    silo_now_playing,
    silo_onboard,
    silo_server,
    silo_sync,
    silo_title,
    tasks,
)
from integrations.imports import helpers
from lists.models import CustomList, CustomListItem
from users.models import SiloCollection, SiloTitle, SiloVisible

SILO = "https://silo.example"


def _resp(status=200, payload=None, headers=None):
    fake = MagicMock()
    fake.status_code = status
    fake.ok = 200 <= status < 300
    fake.headers = headers or {}
    fake.content = b"{}" if payload is not None else b""
    fake.text = ""
    fake.json.return_value = payload if payload is not None else {}
    return fake


def _make_user(username="viewer", profile_id="p1", api_key="sa_test"):
    user = get_user_model().objects.create_user(username=username, password="x")
    user.silo_api_key = helpers.encrypt(api_key)
    user.silo_profile_id = profile_id
    user.save()
    return user


@override_settings(SILO_URL=SILO)
class RateLimitCircuitBreakerTests(TestCase):
    """Shared Redis 429 Retry-After circuit breaker across Silo clients and Beat tasks."""

    def setUp(self):
        cache.clear()
        self.user = _make_user()

    def test_retry_after_parsing_and_clamping(self):
        self.assertEqual(silo.parse_retry_after(_resp(429, headers={})), 60)
        self.assertEqual(
            silo.parse_retry_after(_resp(429, headers={"Retry-After": "2"})), 5
        )
        self.assertEqual(
            silo.parse_retry_after(_resp(429, headers={"Retry-After": "999"})), 300
        )
        self.assertEqual(
            silo.parse_retry_after(_resp(429, headers={"Retry-After": "42"})), 42
        )

    def test_429_sets_cooldown_and_blocks_subsequent_requests(self):
        client = silo.client_for(self.user)
        with patch(
            "integrations.silo.requests.request",
            return_value=_resp(429, headers={"Retry-After": "30"}),
        ) as req:
            with self.assertRaises(silo.SiloRateLimited) as raised:
                client.get("/progress")
            self.assertEqual(raised.exception.retry_after, 30)
            self.assertTrue(silo.is_rate_limited())
            # Second call is short-circuited before touching requests.request
            with self.assertRaises(silo.SiloRateLimited):
                client.get("/progress")
        self.assertEqual(req.call_count, 1)

    def test_beat_tasks_abort_early_when_rate_limited(self):
        silo.note_rate_limit(seconds=60)
        with patch("integrations.silo.requests.request") as req:
            self.assertEqual(tasks.silo_sync_recent(), {})
            self.assertEqual(tasks.silo_sync_requested(), 0)
            self.assertEqual(tasks.push_silo_notifications(), 0)
            self.assertEqual(tasks.silo_requests_follow_up(), 0)
            self.assertEqual(tasks.silo_new_seasons(), {})
            self.assertEqual(tasks.silo_catalog_news(), {"skipped": "rate_limited"})
            self.assertEqual(tasks.silo_catalog_full(), {"skipped": "rate_limited"})
            self.assertEqual(
                tasks.silo_collections_for_you(), {"skipped": "rate_limited"}
            )
            self.assertEqual(tasks.silo_check_keys(), {"skipped": "rate_limited"})
        req.assert_not_called()

    def test_requests_mine_422_fallback_is_cached_for_24h(self):
        client = silo.client_for(self.user)
        calls = []

        def fake_request(method, url, **kwargs):
            params = kwargs.get("params") or {}
            calls.append(params.get("limit"))
            if params.get("limit"):
                return _resp(422, {"detail": "limit rejected"})
            return _resp(200, {"items": [{"title": "Flow"}]})

        with patch("integrations.silo.requests.request", side_effect=fake_request):
            self.assertEqual(client.requests_mine(), [{"title": "Flow"}])
            self.assertEqual(client.requests_mine(), [{"title": "Flow"}])
        # First call tried limit=50 then None; second call skipped limit=50 completely
        self.assertEqual(calls, [50, None, None])

    def test_silo_session_skips_jellyfin_info_by_default(self):
        seen_paths = []

        def fake_call(method, url, **kwargs):
            path = url.removeprefix(f"{SILO}/api/v2")
            seen_paths.append(path)
            if path == "/auth/login":
                return _resp(200, {"access_token": "tok", "user": {"id": 1}})
            if path == "/profiles":
                return _resp(
                    200, {"items": [{"id": "p1", "name": "A", "is_primary": True}]}
                )
            if path == "/compat/connect-info":
                return _resp(
                    200,
                    {"jellyfin": {"enabled": True, "public_url": "https://jf.example"}},
                )
            if path == "/auth/logout":
                return _resp(204)
            return _resp(404)

        with patch("integrations.silo_onboard.requests.request", side_effect=fake_call):
            with silo_onboard.SiloSession("user", "pw") as session:
                self.assertIsNone(session.account.jellyfin)
            self.assertNotIn("/compat/connect-info", seen_paths)

            with silo_onboard.SiloSession("user", "pw", with_jellyfin=True) as session:
                self.assertEqual(session.account.jellyfin["url"], "https://jf.example")
            self.assertIn("/compat/connect-info", seen_paths)


@override_settings(SILO_URL=SILO)
class CachingAndNonFallthroughTests(TestCase):
    """Empty-list caching and non-fallthrough guarantees."""

    def setUp(self):
        cache.clear()
        self.user = _make_user()

    def test_notifications_caches_empty_list(self):
        fake = MagicMock()
        fake.get.return_value = {"items": []}
        with patch("integrations.silo.client_for", return_value=fake):
            self.assertEqual(silo_notifications.notifications(self.user), [])
            self.assertEqual(silo_notifications.notifications(self.user), [])
        self.assertEqual(fake.get.call_count, 1)

    def test_my_requests_cached_and_invalidated_on_make_request(self):
        fake = MagicMock()
        fake.requests_mine.return_value = [{"title": "Flow", "state": "pending"}]
        fake.get.return_value = {
            "title": "Dune",
            "availability": "missing",
            "request": {"requestable": True},
        }
        with patch("integrations.silo.client_for", return_value=fake):
            silo_title.my_requests(self.user)
            silo_title.my_requests(self.user)
            self.assertEqual(fake.requests_mine.call_count, 1)

            ok, _msg = silo_title.make_request(self.user, "movie", "438631")
            self.assertTrue(ok)
            silo_title.my_requests(self.user)
            self.assertEqual(fake.requests_mine.call_count, 2)

    def test_from_server_empty_list_returns_idle_dict(self):
        with (
            patch.object(silo_server, "live_sessions", return_value=[]),
            patch("integrations.silo.requests.request") as req,
        ):
            self.assertEqual(silo_now_playing._from_server(self.user), {})
            self.assertEqual(silo_now_playing.now_playing(self.user), {})
        req.assert_not_called()

    def test_import_from_silo_empty_entries_and_include_started_false(self):
        with (
            patch.object(silo_server, "finished_since", return_value=[]),
            patch("integrations.silo.requests.request") as req,
        ):
            counts = silo_sync.import_from_silo(
                self.user,
                since=datetime(2026, 12, 1, tzinfo=UTC),
                include_started=False,
            )
        self.assertEqual(counts, {})
        req.assert_not_called()

    def test_check_key_does_not_forget_scopes_when_healthy(self):
        with (
            patch("integrations.silo.missing_scopes", return_value=[]),
            patch("integrations.silo.SiloClient.get", return_value={}),
            patch("integrations.silo.forget_scopes") as forget,
        ):
            result = silo_health.check_key(self.user)
        self.assertEqual(result["state"], "ok")
        forget.assert_not_called()


@override_settings(SILO_URL=SILO)
class CollectionsOptimizationTests(TestCase):
    """_keep() throttling, _fill() known_current + no-50-PUT fallback, lists_need_sync()."""

    def setUp(self):
        cache.clear()
        silo_catalog.forget_memory()
        self.user = _make_user()

    def test_keep_skips_when_unseen_and_recent_removes_seen_and_freshens_after_12h(
        self,
    ):
        now = timezone.now()
        link = SiloCollection.objects.create(
            user=self.user,
            kind="gems",
            silo_id="c1",
            name="Skjulte perler",
            members=["m1", "m2", "m3"],
            built_at=now - timedelta(hours=2),
            synced_at=now - timedelta(hours=2),
        )
        remote = MagicMock()
        # Unseen & < 12h: zero Silo calls
        with patch("integrations.silo_collections._fill") as fill:
            silo_collections._keep(self.user, remote, link, "gems", set(), window=1)
        fill.assert_not_called()

        # Seen item intersects members: drops watched item without calling remote.items()
        with patch("integrations.silo_collections._fill") as fill:
            silo_collections._keep(self.user, remote, link, "gems", {"m2"}, window=1)
        fill.assert_called_once_with(
            remote, "c1", ["m1", "m3"], known_current=["m1", "m2", "m3"]
        )
        link.refresh_from_db()
        self.assertEqual(link.members, ["m1", "m3"])

        # >= 12h old: freshens order
        old = now - timedelta(hours=13)
        link.synced_at = old
        link.built_at = old
        link.save(update_fields=["synced_at", "built_at"])
        with (
            patch("app.impressions.freshen", return_value=["m3", "m1"]),
            patch("integrations.silo_collections._fill") as fill,
        ):
            silo_collections._keep(self.user, remote, link, "gems", set(), window=2)
        fill.assert_called_once_with(
            remote, "c1", ["m3", "m1"], known_current=["m1", "m3"]
        )

    def test_fill_uses_known_current_and_falls_back_on_error(self):
        class FakeRemote:
            def __init__(self, items, fail_first_remove=False):
                self.held = list(items)
                self.fail_first_remove = fail_first_remove
                self.items_calls = 0

            def items(self, _cid):
                self.items_calls += 1
                return list(self.held)

            def remove(self, _cid, content_id):
                if self.fail_first_remove:
                    self.fail_first_remove = False
                    raise silo_collections.SyncError("404 stale")
                self.held.remove(content_id)

            def put(self, _cid, content_id, position):
                self.held.insert(position, content_id)

            def order(self, _cid, ids):
                self.held = list(ids)

        # Matching known_current skips remote.items() completely
        remote = FakeRemote(["a", "b"])
        silo_collections._fill(remote, "1", ["a", "b", "c"], known_current=["a", "b"])
        self.assertEqual(remote.items_calls, 0)
        self.assertEqual(remote.held, ["a", "b", "c"])

        # Write error with stale known_current falls back to remote.items()
        remote = FakeRemote(["a", "b"], fail_first_remove=True)
        silo_collections._fill(
            remote, "1", ["a", "b"], known_current=["a", "b", "ghost"]
        )
        self.assertEqual(remote.items_calls, 1)
        self.assertEqual(remote.held, ["a", "b"])

    def test_fill_skips_50_put_fallback_and_caches_order_unsupported(self):
        class NoOrderRemote:
            def __init__(self, items):
                self.held = list(items)
                self.puts = 0
                self.order_calls = 0

            def items(self, _cid):
                return list(self.held)

            def remove(self, _cid, content_id):
                self.held.remove(content_id)

            def put(self, _cid, content_id, position):
                self.puts += 1
                self.held.insert(position, content_id)

            def order(self, _cid, _ids):
                self.order_calls += 1
                raise silo_collections.SyncError("order unsupported")

        remote = NoOrderRemote(["c", "a", "b"])
        silo_collections._fill(remote, "1", ["a", "b", "c"])
        self.assertEqual(remote.puts, 0)  # NO per-item PUT storm
        self.assertEqual(remote.order_calls, 1)
        self.assertTrue(cache.get(silo_collections.ORDER_UNSUPPORTED_KEY))

        # Subsequent fill skips remote.order() altogether while cached
        silo_collections._fill(remote, "1", ["b", "c", "a"])
        self.assertEqual(remote.order_calls, 1)
        self.assertEqual(remote.puts, 0)

    def test_lists_need_sync_skips_unchanged_recent_lists(self):
        SiloTitle.objects.create(
            content_id="movie-tmdb-1",
            media_type="movie",
            tmdb_id="1",
            title="One",
            last_seen_at=timezone.now(),
        )
        SiloVisible.objects.create(
            user=self.user, content_ids=["movie-tmdb-1"], full_at=timezone.now()
        )
        custom_list = CustomList.objects.create(name="Favs", owner=self.user)
        item = Item.objects.create(
            source="tmdb", media_type="movie", media_id="1", title="One"
        )
        CustomListItem.objects.create(custom_list=custom_list, item=item)
        link = SiloCollection.objects.create(
            user=self.user,
            kind="list",
            key=str(custom_list.id),
            silo_id="col-1",
            name="Favs",
            members=["movie-tmdb-1"],
            synced_at=timezone.now() - timedelta(hours=2),
        )
        # Unchanged and < 24h: no sync needed
        self.assertFalse(silo_collections.lists_need_sync(self.user))

        # Rename triggers sync
        custom_list.name = "Renamed"
        custom_list.save()
        self.assertTrue(silo_collections.lists_need_sync(self.user))
        custom_list.name = "Favs"
        custom_list.save()

        # >= 24h elapsed triggers periodic pull
        link.synced_at = timezone.now() - timedelta(hours=25)
        link.save(update_fields=["synced_at"])
        self.assertTrue(silo_collections.lists_need_sync(self.user))


@override_settings(SILO_URL=SILO)
class LocalCatalogAndDeduplicationTests(TestCase):
    """content_id_for() local-catalog short-circuit and grouped catalog scans."""

    def setUp(self):
        cache.clear()
        silo_catalog.forget_memory()
        self.user_a = _make_user("alice", "pa", "sa_a")
        self.user_b = _make_user("bob", "pb", "sa_b")
        self.user_c = _make_user("carol", "pc", "sa_c")

    def test_content_id_for_short_circuits_via_local_catalog(self):
        SiloTitle.objects.create(
            content_id="movie-tmdb-603",
            media_type="movie",
            tmdb_id="603",
            title="The Matrix",
            last_seen_at=timezone.now(),
        )
        SiloVisible.objects.create(
            user=self.user_a, content_ids=["movie-tmdb-603"], full_at=timezone.now()
        )
        client = silo.client_for(self.user_a)
        with patch("integrations.silo.requests.request") as req:
            # Both User and SiloClient arguments work with 0 Silo calls
            self.assertEqual(
                silo_lists.content_id_for(self.user_a, "movie", "603"),
                "movie-tmdb-603",
            )
            self.assertEqual(
                silo_lists.content_id_for(client, "movie", "603"),
                "movie-tmdb-603",
            )
            # Indexed miss returns None immediately with 0 Silo calls
            self.assertIsNone(silo_lists.content_id_for(self.user_a, "movie", "999999"))
            self.assertIsNone(silo_lists.content_id_for(client, "movie", "999999"))
        req.assert_not_called()

    def test_catalog_refresh_deduplicates_users_sharing_libraries(self):
        libs_by_profile = {
            "pa": [{"id": "10"}, {"id": "11"}],
            "pb": [{"id": "11"}, {"id": "10"}],  # same set, different order
            "pc": [{"id": "10"}],  # distinct library set
        }
        cards_by_profile = {
            "pa": [
                {
                    "content_id": "movie-tmdb-1",
                    "tmdb_id": "1",
                    "type": "movie",
                    "title": "A",
                },
                {
                    "content_id": "series-tmdb-2",
                    "tmdb_id": "2",
                    "type": "series",
                    "title": "B",
                },
            ],
            "pc": [
                {
                    "content_id": "movie-tmdb-1",
                    "tmdb_id": "1",
                    "type": "movie",
                    "title": "A",
                },
            ],
        }
        catalog_calls = []

        def fake_request(method, url, **kwargs):
            path = url.removeprefix(f"{SILO}/api/v2")
            profile_id = kwargs["headers"]["X-Profile-Id"]
            if path == "/user/libraries":
                return _resp(200, {"items": libs_by_profile[profile_id]})
            if path == "/catalog":
                catalog_calls.append(profile_id)
                return _resp(200, {"items": cards_by_profile[profile_id], "page": {}})
            return _resp(404)

        users = [self.user_a, self.user_b, self.user_c]
        with patch("integrations.silo.requests.request", side_effect=fake_request):
            full_results = silo_catalog.refresh_users_grouped(users, full=True)

        # Only 2 /catalog calls for 3 users (alice+bob shared one scan, carol got her own)
        self.assertEqual(catalog_calls, ["pa", "pc"])
        self.assertEqual(
            full_results, {self.user_a.id: 2, self.user_b.id: 2, self.user_c.id: 1}
        )
        self.assertEqual(
            SiloVisible.objects.get(user=self.user_b).content_ids,
            ["movie-tmdb-1", "series-tmdb-2"],
        )
        self.assertEqual(
            SiloVisible.objects.get(user=self.user_c).content_ids,
            ["movie-tmdb-1"],
        )

        # Hourly news reuses cached library sets AND deduplicates /catalog again
        catalog_calls.clear()
        cards_by_profile["pa"].append(
            {
                "content_id": "movie-tmdb-3",
                "tmdb_id": "3",
                "type": "movie",
                "title": "C",
            }
        )
        with patch("integrations.silo.requests.request", side_effect=fake_request):
            news_results = silo_catalog.refresh_users_grouped(users, full=False)
        self.assertEqual(catalog_calls, ["pa", "pc"])
        self.assertEqual(
            news_results, {self.user_a.id: 3, self.user_b.id: 3, self.user_c.id: 1}
        )
        self.assertIn(
            "movie-tmdb-3", SiloVisible.objects.get(user=self.user_b).content_ids
        )
        self.assertNotIn(
            "movie-tmdb-3", SiloVisible.objects.get(user=self.user_c).content_ids
        )
