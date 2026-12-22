"""SiloTrack's rows in Silo and lists shown in Silo, against a fake Silo."""

import itertools
import re
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from app.models import Item
from app.tests import test_discover
from app.tests.danish import DanishTestCase
from integrations import silo_catalog, silo_collections, silo_rows_more
from lists.models import CustomList, CustomListItem
from users.models import SiloCollection


class FakeSilo:
    """Personal collections and the home rows of one profile, in memory."""

    def __init__(self, home_rows=None):
        self.collections = {}
        self.home = (
            home_rows
            if home_rows is not None
            else [
                {
                    "id": "r0",
                    "section_id": "s0",
                    "position": 0,
                    "hidden": False,
                    "removed": False,
                    "title": "",
                    "section_type": "continue_watching",
                },
                {
                    "id": "r1",
                    "section_id": "s1",
                    "position": 1,
                    "hidden": False,
                    "removed": False,
                    "title": "",
                },
                {
                    "id": "r2",
                    "section_id": "s2",
                    "position": 2,
                    "hidden": False,
                    "removed": False,
                    "title": "",
                },
            ]
        )
        self.ids = itertools.count(1)
        self.settings = []  # /profile/sections/settings of the start screen
        self.empty = set()  # Silo's own rows (section or row ids) that show nothing
        self.calls = []
        self.libraries = [
            {"id": "10", "name": "Film", "type": "movies"},
            {"id": "11", "name": "Serier", "type": "series"},
            {"id": "12", "name": "Musik", "type": "music"},
        ]
        self.pages = {
            library["id"]: [
                {
                    "id": f"l{library['id']}-{n}",
                    "section_id": f"x{n}",
                    "position": n,
                    "hidden": False,
                    "removed": False,
                    "title": "",
                    "section_type": "continue_watching" if n == 0 else "",
                }
                for n in range(3)
            ]
            for library in self.libraries
        }

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def call(self, method, path, payload=None, profile_id=None, **params):
        self.calls.append((method, path))
        if path == "/collections" and method == "GET":
            return 200, {
                "items": [
                    {"id": i, "creator_profile_id": "p1", **c}
                    for i, c in self.collections.items()
                ]
            }
        if path == "/collections" and method == "POST":
            new_id = str(next(self.ids))
            self.collections[new_id] = {"name": payload["name"], "items": []}
            return 201, {"id": new_id}
        if path == "/profile/sections/settings":
            return 200, {
                "items": self.settings if params.get("scope") == "home" else []
            }
        if path == "/user/libraries":
            return 200, {"items": self.libraries}
        shown = re.fullmatch(r"/(?:home|library/\w+)/sections/([\w-]+)/items", path)
        if shown:
            if shown.group(1) in self.empty:
                return (
                    (404, {"detail": "No operation"})
                    if path.startswith("/library/")
                    else (200, {"items": []})
                )
            return 200, {"items": [{"content_id": "m1"}]}
        if path == "/profile/sections" and params.get("scope") == "library":
            if method == "GET":
                return 200, {"items": self.pages[params["library_id"]]}
            self.pages[params["library_id"]] = payload["overrides"]
            return 204, None
        if path == "/profile/sections":
            if method == "GET":
                return 200, {"items": self.home}
            self.home = payload["overrides"]
            return 204, None
        match = re.fullmatch(r"/collections/(\w+)(?:/items(?:/([\w-]+))?)?", path)
        collection = self.collections.get(match.group(1)) if match else None
        if collection is None:
            return 404, {"detail": "not found"}
        content_id = match.group(2)
        if content_id == "order":
            if method == "GET":
                return 200, {"ordered_ids": list(collection["items"])}
            if method == "PUT":
                collection["items"] = list(payload["ordered_ids"])
                return 204, None
        if method == "PATCH":
            collection.update(payload)
            return 200, {}
        if method == "DELETE" and content_id is None:
            del self.collections[match.group(1)]
            return 204, None
        if method == "GET":
            return 200, {
                "items": [{"media_item_id": c} for c in collection["items"]],
                "page": {},
            }
        if method == "PUT":
            if content_id in collection["items"]:
                collection["items"].remove(content_id)
            collection["items"].insert(payload["position"], content_id)
            return 204, None
        if method == "DELETE":
            collection["items"].remove(content_id)
            return 204, None
        return 400, {"detail": "unexpected"}


class RowLifetimeTests:
    """(Run as part of SiloCollectionsTests.) Rows live until their time is up or they go stale; the rest keep their titles."""

    def test_a_row_in_its_time_keeps_its_titles(self):
        silo_collections.sync_user(self.user)
        before = SiloCollection.objects.get(kind="gems")
        real = silo_collections.due_rows
        found = {}

        def due(*args, **kwargs):
            result = real(*args, **kwargs)
            found.update(result[0])
            return result

        with patch("integrations.silo_collections.due_rows", side_effect=due):
            silo_collections.sync_user(self.user)
        self.assertNotIn("gems", found)  # not worked out again
        after = SiloCollection.objects.get(kind="gems")
        self.assertEqual(after.built_at, before.built_at)
        self.assertEqual(set(after.members), set(before.members))

    def test_only_a_few_aged_rows_go_at_once(self):
        silo_collections.sync_user(self.user)
        old = timezone.now() - timezone.timedelta(days=10)
        SiloCollection.objects.exclude(kind__startswith="foryou").update(built_at=old)
        links = {
            silo_collections._link_row(link): link
            for link in SiloCollection.objects.filter(user=self.user)
        }
        due, _seen = silo_collections.due_rows(
            self.user,
            links,
            list(links),
            {link.silo_id for link in links.values()},
        )
        aged = [row for row, why in due.items() if why == "aged"]
        self.assertEqual(len(aged), silo_collections.AGED_PER_SYNC)

    def test_a_row_whose_first_titles_were_watched_is_stale(self):
        from types import SimpleNamespace

        link = SimpleNamespace(kind="gems", members=["a", "b", "c", "d", "e", "f"])
        self.assertFalse(silo_collections._stale(self.user, link, {"a", "b"}))
        self.assertTrue(silo_collections._stale(self.user, link, {"a", "b", "c"}))
        # A rewatch row is meant to hold seen titles
        link.kind = "rewatch"
        self.assertFalse(silo_collections._stale(self.user, link, {"a", "b", "c"}))

    def test_a_row_made_anew_takes_a_theme_no_kept_row_shows(self):
        rows = [{"heading": h} for h in ("Krimi", "Jura", "Spioner", "Hygge")]
        memo = {
            "kept": {"theme:1": "Jura"},
            "aging": {"theme:2"},
            "names": {"theme:2": "Spioner"},
        }
        found = silo_collections._slot_item(
            rows, "theme:2", lambda r: r["heading"], memo
        )
        # Not Jura (kept on theme:1), not Spioner (its own, its time is up)
        self.assertEqual(found["heading"], "Krimi")
        found = silo_collections._slot_item(
            rows, "theme:3", lambda r: r["heading"], memo
        )
        self.assertEqual(found["heading"], "Hygge")

    def test_lifetimes_are_spread_but_steady(self):
        from types import SimpleNamespace

        one = SimpleNamespace(kind="theme", key="1", user_id=1)
        two = SimpleNamespace(kind="theme", key="2", user_id=1)
        self.assertEqual(silo_collections.lifetime(one), silo_collections.lifetime(one))
        self.assertNotEqual(
            silo_collections.lifetime(one), silo_collections.lifetime(two)
        )
        base = silo_collections.ROW_LIFETIME["theme"]
        for link in (one, two):
            self.assertTrue(
                base * 0.79 <= silo_collections.lifetime(link) <= base * 1.21
            )


class RowPaceTests:
    """(Run as part of SiloCollectionsTests.) Faster around the user's watching hours, slower otherwise."""

    def test_pace_follows_the_users_hours(self):
        from app.models import Episode, Movie

        Movie.objects.filter(user=self.user).delete()
        Episode.objects.filter(related_season__related_tv__user=self.user).delete()
        cache.clear()
        with patch(
            "integrations.silo_collections.prime_hours", return_value={19, 20, 21}
        ):
            evening = timezone.localtime().replace(hour=20, minute=5)
            morning = timezone.localtime().replace(hour=9, minute=5)
            with patch(
                "integrations.silo_collections.timezone.localtime", return_value=evening
            ):
                self.assertEqual(
                    silo_collections.sync_every(self.user, {self.user.id}),
                    silo_collections.PACE_PRIME,
                )
            with patch(
                "integrations.silo_collections.timezone.localtime", return_value=morning
            ):
                self.assertEqual(
                    silo_collections.sync_every(self.user, {self.user.id}),
                    silo_collections.PACE_ACTIVE,
                )
                self.assertEqual(
                    silo_collections.sync_every(self.user, set(), {self.user.id}),
                    silo_collections.PACE_QUIET,
                )
                self.assertEqual(
                    silo_collections.sync_every(self.user, set(), set()),
                    silo_collections.PACE_AWAY,
                )

    def test_prime_hours_come_from_when_they_watch(self):
        from app.models import Movie

        cache.clear()
        movies = list(Movie.objects.filter(user=self.user))
        if len(movies) < silo_collections.PRIME_MIN:
            self.skipTest("fixture has too few films")
        evening = timezone.localtime().replace(hour=21, minute=30)
        Movie.objects.filter(user=self.user).update(
            end_date=evening - timezone.timedelta(days=1)
        )
        hours = silo_collections.prime_hours(self.user)
        self.assertIn(21, hours)
        self.assertIn(
            20, hours
        )  # an hour ahead, so the rows are fresh when they sit down


class SiloCollectionsTests(RowLifetimeTests, RowPaceTests, DanishTestCase):
    def setUp(self):
        test_discover.DiscoverPageTests.setUp(self)
        self.silo = FakeSilo()
        for target, value in (
            ("users.silo_onboarding.stored_password", ("pw", "viewer")),
            ("integrations.silo_onboard.SiloSession", lambda *_a: self.silo),
            (
                "integrations.silo_rows_more.trending",
                [("movie", "3"), ("tv", "5"), ("movie", "7"), ("movie", "9")],
            ),
            # TMDB: tmdb id n released n days before today, series of one to three seasons
            (
                "integrations.silo_rows_extra.facts",
                lambda keys: {
                    key: {
                        "date": (
                            timezone.localdate() - timezone.timedelta(days=int(key[1]))
                        ).isoformat(),
                        "seasons": int(key[1]) % 3 + 1,
                        "episodes": 8,
                        "status": "Ended",
                    }
                    for key in keys
                },
            ),
        ):
            patcher = (
                patch(target, return_value=value)
                if not callable(value)
                else patch(target, value)
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        # The fixture's titles are few and of one genre each: "Fordi du så" rows without the evidence gate
        # Every hour is the user's hour here (the pace itself: RowPaceTests and the quiet user test)
        self.real_sync_due = silo_collections.sync_due
        patcher = patch("integrations.silo_collections.sync_due", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (
            ("BECAUSE_MIN", 1),
            ("ALIKE_STRONG", 0.0),
            ("ALIKE_FLOOR", 0.0),
        ):
            patcher = patch(f"app.discover_more.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_rows_of_collections_silo_no_longer_has_are_dropped(self):
        self.silo.collections["77"] = {"name": "En vens liste", "items": []}
        for n, collection in enumerate(("77", "dead1")):
            self.silo.home.append(
                {
                    "id": f"u{n}",
                    "section_id": "",
                    "position": 3 + n,
                    "hidden": False,
                    "removed": False,
                    "is_user_added": True,
                    "section_type": "collection",
                    "title": f"Liste {n}",
                    "config": {"user_collection_id": collection},
                }
            )
        silo_collections.sync_user(self.user)
        collections = {
            str((r.get("config") or {}).get("user_collection_id"))
            for r in self.silo.home
        }
        self.assertIn("77", collections)
        self.assertNotIn("dead1", collections)

    def test_rows_are_made_filled_and_put_on_the_start_screen_once(self):
        june = timezone.datetime(2026, 6, 5).date()  # a Friday, not a holiday month
        with (
            patch("django.utils.timezone.localdate", return_value=june),
            patch(
                "integrations.silo_rows_more.occasion_for",
                side_effect=lambda _now=None: silo_rows_more.OCCASIONS[4],
            ),
        ):
            report = silo_collections.sync_user(self.user)
        names = {c["name"] for c in self.silo.collections.values()}
        self.assertIn("Til dig", names)
        self.assertIn("Film til dig", names)
        self.assertIn("Serier til dig", names)
        self.assertTrue(any(n.startswith("Fordi du så Titel ") for n in names))
        self.assertIn(
            "Hyggelige film til fredag", names
        )  # the evening's row on a Friday
        rows = [
            r
            for r in self.silo.home
            if (r.get("config") or {}).get("user_collection_id")
        ]
        library = SiloCollection.objects.filter(
            kind__in=(*silo_collections.LIBRARY_ROWS, *silo_collections.LIBRARY_KINDS),
        ).count()
        self.assertGreaterEqual(library, 4)
        self.assertEqual(
            len(rows), report["rows"] - library
        )  # the library rows are not on the start screen
        self.assertEqual(rows[0]["title"], "Til dig")
        self.assertEqual(
            self.silo.home[1]["title"], "Til dig"
        )  # straight after "continue"
        self.assertEqual(
            [r["position"] for r in self.silo.home], list(range(len(self.silo.home)))
        )
        # Again: nothing new is made or added
        before = dict(self.silo.collections)
        with patch("django.utils.timezone.localdate", return_value=june):
            silo_collections.sync_user(self.user)
        self.assertEqual(set(self.silo.collections), set(before))
        self.assertEqual(
            len(
                [
                    r
                    for r in self.silo.home
                    if (r.get("config") or {}).get("user_collection_id")
                ]
            ),
            len(rows),
        )

    def _page_rows(self, library_id):
        return [
            r
            for r in self.silo.pages[library_id]
            if (r.get("config") or {}).get("user_collection_id")
        ]

    def test_til_dig_rows_go_on_the_film_and_series_pages(self):
        silo_collections.sync_user(self.user)
        films, series, music = (
            self._page_rows("10"),
            self._page_rows("11"),
            self._page_rows("12"),
        )
        self.assertEqual(films[0]["title"], "Film til dig")
        self.assertEqual(series[0]["title"], "Serier til dig")
        self.assertGreater(len(films), 2)  # Netflix-like: more rows than "Til dig"
        danish = next(r for r in films if r["title"] == "Danske film")
        items = self.silo.collections[danish["config"]["user_collection_id"]]["items"]
        self.assertEqual(
            items, sorted(items, key=lambda cid: int(cid[1:]))
        )  # newest first (lower n is newer)
        self.assertGreater(len(series), 1)
        self.assertEqual(music, [])
        self.assertEqual(
            self.silo.pages["10"][1]["title"], "Film til dig"
        )  # after the first row
        # Each page's rows hold only its own kind of titles ("m5", "m10" ... are series)
        for page, want_tv in (("10", False), ("11", True)):
            for row in self._page_rows(page):
                items = self.silo.collections[row["config"]["user_collection_id"]][
                    "items"
                ]
                self.assertTrue(items)
                self.assertTrue(
                    all((int(cid[1:]) % 5 == 0) == want_tv for cid in items),
                    row["title"],
                )
        movie_link = SiloCollection.objects.get(kind="foryou-movie")
        self.assertTrue(
            all(
                cid in {f"m{n}" for n in range(1, 41) if n % 5}
                for cid in movie_link.members
            )
        )
        tv_link = SiloCollection.objects.get(kind="foryou-tv")
        self.assertTrue(all(int(cid[1:]) % 5 == 0 for cid in tv_link.members))
        # No "Fordi du så X" or theme heading twice: the pages take others than the start screen
        home = {r["title"] for r in self.silo.home}
        for row in films + series:
            if row["title"].startswith(("Fordi du", "Kun ", "Højt", "Nyt i")):
                self.assertNotIn(row["title"], home)
        # Again: not added twice
        silo_collections.sync_user(self.user)
        self.assertEqual(len(self._page_rows("10")), len(films))

    def test_rows_only_on_the_main_libraries_and_their_4k_versions(self):
        extra = [
            {"id": "13", "name": "Anime Movies", "type": "movies", "sort_order": 5},
            {"id": "14", "name": "4K Movies", "type": "movies", "sort_order": 6},
            {"id": "15", "name": "Sports", "type": "movies", "sort_order": 7},
        ]
        for library in extra:
            self.silo.libraries.append(library)
            self.silo.pages[library["id"]] = [
                {
                    "id": f"l{library['id']}-0",
                    "section_id": "x0",
                    "position": 0,
                    "hidden": False,
                    "removed": False,
                    "title": "",
                    "section_type": "continue_watching",
                },
            ]
        # Earlier syncs put our rows on Sports too; a row the user added there themself stays
        silo_collections.sync_user(self.user)
        self.silo.pages["15"] = [
            *self.silo.pages["10"],
            {
                "id": "mine",
                "section_id": "",
                "position": 99,
                "hidden": False,
                "removed": False,
                "title": "Min liste",
                "is_user_added": True,
                "config": {"user_collection_id": "4242"},
            },
        ]
        self.assertTrue(self._page_rows("15"))
        silo_collections.sync_user(self.user)
        self.assertTrue(self._page_rows("10"))
        self.assertEqual(  # the same rows (each page in its own order)
            sorted(r["title"] for r in self._page_rows("14")),
            sorted(r["title"] for r in self._page_rows("10")),
        )
        self.assertEqual(self._page_rows("13"), [])
        self.assertEqual([r["id"] for r in self._page_rows("15")], ["mine"])

    def test_silos_empty_rows_are_hidden_and_come_back(self):
        from django.core.cache import cache

        self.silo.pages["11"][2]["hidden"] = True  # the user hid it: left alone
        self.silo.empty |= {"x1", "x2"}
        silo_collections.sync_user(self.user)
        page = {r["id"]: r for r in self.silo.pages["11"]}
        self.assertTrue(page["l11-1"]["hidden"])
        self.assertFalse(page["l11-0"]["hidden"])
        self.assertTrue(all(not r["hidden"] for r in self._page_rows("11")))
        # It shows titles again: shown again; the one the user hid stays hidden
        self.silo.empty.clear()
        cache.clear()
        silo_collections.sync_user(self.user)
        page = {r["id"]: r for r in self.silo.pages["11"]}
        self.assertFalse(page["l11-1"]["hidden"])
        self.assertTrue(page["l11-2"]["hidden"])

    def test_continue_watching_and_the_watchlist_are_always_shown(self):
        self.silo.home[0]["hidden"] = (
            True  # continue watching, hidden by hand and empty
        )
        self.silo.home.append(
            {
                "id": "wl",
                "section_id": "s9",
                "position": 3,
                "hidden": False,
                "removed": False,
                "title": "Din huskeliste",
                "section_type": "watchlist",
            },
        )
        self.silo.empty |= {"s0", "s9", "x0"}
        self.silo.pages["11"][0]["hidden"] = True
        silo_collections.sync_user(self.user)
        home = {r["id"]: r for r in self.silo.home}
        self.assertFalse(home["r0"]["hidden"])
        self.assertFalse(home["wl"]["hidden"])
        self.assertFalse(
            next(r for r in self.silo.pages["11"] if r["id"] == "l11-0")["hidden"]
        )

    def test_silos_own_recommended_row_is_hidden_on_the_library_pages(self):
        self.silo.pages["10"].append(
            {
                "id": "rec",
                "section_id": "x9",
                "position": 3,
                "hidden": False,
                "removed": False,
                "title": "",
                "section_type": "recommended_for_you",
            },
        )
        silo_collections.sync_user(self.user)
        row = next(r for r in self.silo.pages["10"] if r["id"] == "rec")
        self.assertTrue(row["hidden"])

    def test_til_dig_changes_once_a_window_and_counts_what_was_started(self):
        from app import taste_model
        from integrations.tests.test_silo_user_features import (
            add_movie,
        )

        with patch.object(taste_model, "slot", return_value=1000):
            silo_collections.sync_user(self.user, rotating_only=True)
        link = SiloCollection.objects.get(kind="foryou")
        first = list(link.members)
        self.assertGreaterEqual(len(first), silo_collections.MIN_ITEMS)
        self.assertEqual(self.silo.collections[link.silo_id]["items"], first)
        # Same window: nothing is sent again
        self.silo.calls.clear()
        with patch.object(taste_model, "slot", return_value=1000):
            silo_collections.sync_user(self.user, rotating_only=True)
        self.assertFalse(
            [c for c in self.silo.calls if c[0] == "PUT" and "/items/" in c[1]]
        )
        # The user starts one of them; the next window counts it and mixes anew
        started = next(c for c in first if int(c[1:]) % 5)  # a film
        add_movie(
            self.user, media_id=started[1:], title=f"Titel {started[1:]}", score=7
        )
        from app import discover

        discover.forget_context(self.user)
        with patch.object(taste_model, "slot", return_value=1001):
            silo_collections.sync_user(self.user, rotating_only=True)
        link.refresh_from_db()
        self.assertEqual(link.window, 1001)
        self.assertEqual(link.shown_count, len(first))
        self.assertEqual(link.started_count, 1)
        # What the layout learns from: the start counts, and only the first screen, while they watch
        self.assertAlmostEqual(link.started_recent, 1, places=3)
        self.assertLessEqual(link.shown_recent, silo_collections.SEEN_FIRST)
        self.assertNotIn(started, link.members)
        self.assertEqual(self.silo.collections[link.silo_id]["items"], link.members)

    def test_rotating_run_fills_daily_rows_not_filled_yet(self):
        silo_collections.sync_user(self.user, rotating_only=True)
        kinds = set(SiloCollection.objects.values_list("kind", flat=True))
        self.assertTrue({"foryou", "foryou-movie", "foryou-tv", "because"} <= kinds)
        names = {
            r["title"]
            for r in self.silo.home
            if (r.get("config") or {}).get("user_collection_id")
        }
        self.assertTrue(any(n.startswith("Fordi du så ") for n in names))

    def test_rotating_run_fills_the_rows_but_not_the_lists(self):
        silo_collections.sync_user(self.user)
        lists = SiloCollection.objects.create(
            user=self.user, kind="list", key="999", silo_id="", members=[]
        )
        with patch("integrations.silo_collections.sync_list") as sync_list:
            silo_collections.sync_user(self.user, rotating_only=True)
        sync_list.assert_not_called()
        self.assertTrue(SiloCollection.objects.filter(id=lists.id).exists())

    def test_rows_from_opdag_hold_up_to_fifty_titles_and_none_twice(self):
        with (
            patch("app.discover_more.rotation_slot", return_value=1),
            patch("app.taste_model.slot", return_value=1),
        ):
            silo_collections.sync_user(self.user)
        links = SiloCollection.objects.filter(
            user=self.user, kind__in=silo_collections.MANAGED
        )
        kinds = {link.kind for link in links}
        self.assertTrue({"foryou", "because", "gems", "klassikere"} <= kinds)
        seen = []
        for link in links:
            self.assertLessEqual(len(link.members), silo_collections.ROW_SIZE)
            self.assertEqual(self.silo.collections[link.silo_id]["items"], link.members)
            seen += link.members
        self.assertEqual(silo_collections.ROW_SIZE, 50)
        rows = [
            r
            for r in self.silo.home
            if (r.get("config") or {}).get("user_collection_id")
        ]
        self.assertTrue(all(r["item_limit"] == 50 for r in rows))

    def test_a_row_with_nothing_now_is_deleted_in_silo(self):
        silo_collections.sync_user(self.user)
        link = SiloCollection.objects.get(kind="gems")
        silo_id = link.silo_id
        # Once its time is up (ROW_LIFETIME) it is worked out again, and goes
        link.built_at = timezone.now() - timezone.timedelta(days=5)
        link.save(update_fields=["built_at"])
        with patch("app.discover.hidden_gems", return_value=[]):
            silo_collections.sync_user(self.user)
        self.assertNotIn(silo_id, self.silo.collections)
        self.assertFalse(SiloCollection.objects.filter(kind="gems").exists())
        self.assertFalse(
            [
                r
                for r in self.silo.home
                if (r.get("config") or {}).get("user_collection_id") == silo_id
            ]
        )

    def test_a_theme_keeps_its_row_when_the_themes_turn(self):
        from types import SimpleNamespace

        def row(heading, ids):
            return {
                "heading": heading,
                "cards": [
                    SimpleNamespace(title=SimpleNamespace(content_id=i)) for i in ids
                ],
            }

        # This hour's themes in a new order: spies first, crime second, then a new one
        themes = [row("Spioner", ["s1"]), row("Krimi", ["k1"]), row("Jura", ["j1"])]
        memo = {"names": {"theme:1": "Krimi", "theme:2": "Hygge", "theme:3": "Spioner"}}
        with patch("app.discover_more.theme_rows", return_value=themes):
            found = [
                silo_collections.wanted(self.user, f"theme:{n}", memo=memo)
                for n in (1, 2, 3)
            ]
        # Krimi and Spioner stay where they were; the new one takes the row Hygge leaves
        self.assertEqual(
            found, [("Krimi", ["k1"]), ("Jura", ["j1"]), ("Spioner", ["s1"])]
        )
        # Fewer rows than before: a theme from a slot no longer there moves up
        memo = {"names": {"theme:3": "Krimi"}}
        with patch("app.discover_more.theme_rows", return_value=themes[:2]):
            found = [
                silo_collections.wanted(self.user, f"theme:{n}", memo=memo)
                for n in (1, 2)
            ]
        self.assertEqual(found, [("Spioner", ["s1"]), ("Krimi", ["k1"])])
        # The same theme cut another way this hour keeps its row too
        cut = [
            {**row("Fordi du kan lide jura", ["j1"]), "label": "jura"},
            {**row("Kun film: superhelte", ["h1"]), "label": "superhelte"},
        ]
        memo = {
            "names": {
                "theme:1": "Fordi du kan lide superhelte",
                "theme:2": "Højt bedømt: jura",
            }
        }
        with patch("app.discover_more.theme_rows", return_value=cut):
            found = [
                silo_collections.wanted(self.user, f"theme:{n}", memo=memo)
                for n in (1, 2)
            ]
        self.assertEqual(
            found,
            [("Kun film: superhelte", ["h1"]), ("Fordi du kan lide jura", ["j1"])],
        )

    def test_a_row_counts_as_seen_only_on_its_first_screen_while_the_user_watches(self):
        link = SiloCollection(user=self.user, kind="foryou", members=[])
        ids = [f"m{n}" for n in range(30)]
        with patch.object(silo_collections, "watching_lately", return_value=False):
            silo_collections._count_started(self.user, link, ids)
        self.assertEqual((link.shown_count, link.shown_recent), (30, 0))
        link.members = ids
        with patch.object(silo_collections, "watching_lately", return_value=True):
            silo_collections._count_started(
                self.user, link, [f"n{n}" for n in range(30)]
            )
        self.assertEqual(link.shown_count, 60)
        self.assertAlmostEqual(link.shown_recent, silo_collections.SEEN_FIRST, places=3)
        # Two weeks on, it counts half
        link.counted_at = timezone.now() - timezone.timedelta(
            days=silo_collections.COUNT_HALF_DAYS
        )
        link.members = [f"n{n}" for n in range(30)]
        with patch.object(silo_collections, "watching_lately", return_value=False):
            silo_collections._count_started(self.user, link, link.members)
        self.assertAlmostEqual(
            link.shown_recent, silo_collections.SEEN_FIRST / 2, places=2
        )

    def test_a_row_is_filled_with_few_calls(self):
        class Remote:
            def __init__(self, items):
                self.held, self.calls = list(items), []

            def items(self, _cid):
                return list(self.held)

            def remove(self, _cid, content_id):
                self.calls.append("remove")
                self.held.remove(content_id)

            def put(self, _cid, content_id, position):
                self.calls.append("put")
                if content_id in self.held:
                    self.held.remove(content_id)
                self.held.insert(position, content_id)

            def order(self, _cid, ids):
                self.calls.append("order")
                self.held = list(ids)

        # New titles between kept ones in the same order: one call per new title, no reordering
        remote = Remote(["a", "x", "b", "c"])
        silo_collections._fill(remote, "1", ["n1", "a", "n2", "b", "c", "n3"])
        self.assertEqual(remote.held, ["n1", "a", "n2", "b", "c", "n3"])
        self.assertEqual(remote.calls, ["remove", "put", "put", "put"])
        # Kept ones in another order: the order is set in one call
        remote = Remote(["c", "a", "b"])
        silo_collections._fill(remote, "1", ["a", "n1", "b", "c"])
        self.assertEqual(remote.held, ["a", "n1", "b", "c"])
        self.assertEqual(remote.calls, ["put", "order"])
        # Nothing changed: no calls
        remote = Remote(["a", "b"])
        silo_collections._fill(remote, "1", ["a", "b"])
        self.assertEqual(remote.calls, [])

    def test_rows_no_longer_made_are_deleted(self):
        silo_collections.sync_user(self.user)
        old = SiloCollection.objects.create(
            user=self.user, kind="theme", key="9", silo_id="77", members=[]
        )
        self.silo.collections["77"] = {"name": "Gammel", "items": []}
        silo_collections.sync_user(self.user)
        self.assertNotIn("77", self.silo.collections)
        self.assertFalse(SiloCollection.objects.filter(id=old.id).exists())

    def test_rows_of_a_retired_kind_are_taken_down_with_if_match(self):
        old = SiloCollection.objects.create(
            user=self.user, kind="kort", silo_id="78", members=["1"]
        )
        self.silo.collections["78"] = {"name": "Under 100 minutter", "items": ["1"]}
        calls = []
        original = self.silo.call

        def call(method, path, payload=None, profile_id=None, **params):
            calls.append((method, path, params.get("headers")))
            return original(method, path, payload, profile_id, **params)

        self.silo.call = call
        silo_collections.sync_user(self.user)
        self.assertNotIn("78", self.silo.collections)
        self.assertFalse(SiloCollection.objects.filter(id=old.id).exists())
        self.assertIn(("DELETE", "/collections/78", {"If-Match": "*"}), calls)

    def test_retired_rows_leave_the_start_screen(self):
        self.silo.home += [
            {
                "id": "p1",
                "section_id": "",
                "position": 3,
                "hidden": False,
                "removed": False,
                "is_user_added": True,
                "section_type": "mood_collection",
                "title": "Date night",
                "config": {"mood": "date_night"},
            },
            {
                "id": "p2",
                "section_id": "",
                "position": 4,
                "hidden": False,
                "removed": False,
                "is_user_added": True,
                "section_type": "mood_collection",
                "title": "Min aften",
                "config": {"mood": "after_midnight"},
            },
            {
                "id": "p3",
                "section_id": "",
                "position": 5,
                "hidden": False,
                "removed": False,
                "is_user_added": True,
                "section_type": "custom_filter",
                "title": "Danish films",
                "config": {},
            },
            {
                "id": "p4",
                "section_id": "",
                "position": 6,
                "hidden": False,
                "removed": False,
                "is_user_added": True,
                "section_type": "custom_filter",
                "title": "Nordisk",
                "config": {},
            },
            {
                "id": "p5",
                "section_id": "s9",
                "position": 7,
                "hidden": False,
                "removed": False,
                "title": "",
            },
        ]
        self.silo.settings = [
            {
                "id": "s9",
                "section_type": "most_watched",
                "title": "Mest sete på Silo denne uge",
                "is_custom": False,
                "config": {"window": "week"},
            },
        ]
        silo_collections.sync_user(self.user)
        ids = {r["id"] for r in self.silo.home}
        self.assertFalse(
            {"p1", "p2", "p3"} & ids
        )  # by title, by type, and by English title
        self.assertIn("p4", ids)  # "Nordisk" stays
        server = next(r for r in self.silo.home if r["id"] == "p5")
        self.assertTrue(server["hidden"])  # Silo's own row is hidden, not deleted
        # SiloTrack's own "Skjulte perler" (from Opdag) is not a retired row
        self.assertIn("Skjulte perler", [r.get("title") for r in self.silo.home])

    def test_rotating_task_runs_once_a_window(self):
        from integrations import tasks

        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])

        with patch(
            "integrations.silo_collections.sync_user", return_value={"rows": 1}
        ) as sync:
            tasks.silo_collections_for_you()
            tasks.silo_collections_for_you()
        self.assertEqual(sync.call_count, 1)
        self.assertTrue(sync.call_args.kwargs["rotating_only"])

    def test_rotating_task_tries_again_for_a_failed_user(self):
        from integrations import tasks

        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])

        with patch(
            "integrations.silo_collections.sync_user", return_value={"error": "502"}
        ) as sync:
            tasks.silo_collections_for_you()
        with patch(
            "integrations.silo_collections.sync_user", return_value={"rows": 1}
        ) as sync:
            tasks.silo_collections_for_you()
            tasks.silo_collections_for_you()
        self.assertEqual(sync.call_count, 1)

    def test_a_quiet_user_gets_new_rows_every_few_hours(self):
        from app.models import Episode, Movie
        from integrations import tasks

        Movie.objects.filter(user=self.user).delete()
        Episode.objects.filter(related_season__related_tv__user=self.user).delete()
        self.user.last_login = timezone.now() - timezone.timedelta(days=30)
        self.user.save(update_fields=["last_login"])
        self.assertEqual(silo_collections.active_users([self.user.id]), set())
        real = patch("integrations.silo_collections.sync_due", self.real_sync_due)
        real.start()
        self.addCleanup(real.stop)
        runs = 0
        for hour in range(24):
            moment = timezone.localtime().replace(hour=hour, minute=3)
            with (
                patch("integrations.tasks.timezone.localtime", return_value=moment),
                patch("app.discover_more.rotation_slot", return_value=f"h{hour}"),
                patch(
                    "integrations.silo_collections.sync_user", return_value={"rows": 1}
                ) as sync,
            ):
                tasks.silo_collections_for_you()
            runs += sync.call_count
        # Away for a month: twice a day (PACE_AWAY)
        self.assertEqual(runs, 24 // silo_collections.PACE_AWAY)
        # Signing in makes it hourly again
        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])
        self.assertEqual(silo_collections.active_users([self.user.id]), {self.user.id})

    def test_one_rows_run_at_a_time_and_a_stopped_one_is_carried_on(self):
        from integrations import tasks

        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])
        cache.set(tasks.ROWS_RUNNING_KEY, 1)
        with patch(
            "integrations.silo_collections.sync_user", return_value={"rows": 1}
        ) as sync:
            self.assertEqual(
                tasks.silo_collections_for_you(), {"skipped": "already running"}
            )
        sync.assert_not_called()
        cache.delete(tasks.ROWS_RUNNING_KEY)
        with patch(
            "integrations.silo_collections.sync_user", return_value={"rows": 1}
        ) as sync:
            tasks.silo_collections_for_you()
        self.assertEqual(sync.call_count, 1)
        self.assertIsNone(cache.get(tasks.ROWS_RUNNING_KEY))  # let go when done

    def test_a_row_removed_in_silo_stays_removed(self):
        silo_collections.sync_user(self.user)
        for row in self.silo.home:
            if (row.get("config") or {}).get("user_collection_id"):
                row["removed"] = True
        silo_collections.sync_user(self.user)
        self.assertTrue(
            all(
                r["removed"]
                for r in self.silo.home
                if (r.get("config") or {}).get("user_collection_id")
            )
        )

    def test_no_rows_without_own_start_screen(self):
        self.silo.home = []
        self.silo.pages = {key: [] for key in self.silo.pages}
        report = silo_collections.sync_user(self.user)
        self.assertEqual(report["added"], 0)
        self.assertEqual(self.silo.home, [])

    def _keyword_christmas(self):
        """The fixture has no plots, so one keyword gives a "jul" tag here (a plot leaning
        that way is needed with plots): these tests check the keyword and title rule."""
        from app import discover

        return patch(
            "app.discover.christmas_where",
            lambda: (discover.CHRISTMAS_SQL, discover.CHRISTMAS_PARAMS),
        )

    def test_seasonal_row_follows_the_month(self):
        with (
            self._keyword_christmas(),
            patch(
                "django.utils.timezone.localdate",
                return_value=timezone.datetime(2026, 12, 6).date(),
            ),
        ):
            name, ids = silo_collections.wanted(self.user, "season")
        self.assertEqual(name, "Jul i Silo")
        self.assertEqual(ids, [])  # one "christmas" keyword is not a Christmas film

    def test_christmas_needs_more_than_one_scene(self):
        from users.models import SiloTitle

        changes = {
            "m3": {"keywords": ["christmas", "sisters"]},  # a Christmas scene
            "m4": {"keywords": ["christmas", "holiday", "burglar"]},  # Home Alone
            "m6": {"title": "Julestjerner"},
            "m7": {"title": "Jules og Jim"},
            "m8": {"keywords": ["santa claus", "reindeer"]},
            "m9": {
                "keywords": ["christmas"],
                "overview": "A family Christmas goes wrong.",
            },
            "m11": {"title": "The Christmas Chronicles"},
            "m12": {"keywords": ["christmas party", "orgy"]},  # Eyes Wide Shut
            "m13": {"title": "The Disappearance of Natalee Holloway"},
            "m14": {"title": "Santa Clarita Diet"},
        }
        for content_id, fields in changes.items():
            SiloTitle.objects.filter(content_id=content_id).update(**fields)
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        with (
            self._keyword_christmas(),
            patch(
                "django.utils.timezone.localdate",
                return_value=timezone.datetime(2026, 12, 6).date(),
            ),
        ):
            _name, ids = silo_collections.wanted(self.user, "season")
        self.assertEqual(set(ids), {"m4", "m6", "m8", "m9", "m11"})
        from app import discover

        keyword_only = {
            "jul": lambda: (discover.CHRISTMAS_SQL, discover.CHRISTMAS_PARAMS)
        }
        with patch.dict("app.discover.THEME_WHERE", keyword_only):
            _cards, total = discover.results(self.user, discover.Filters(theme="jul"))
        self.assertEqual(
            total, 3
        )  # Opdag leaves out m4 and m8, which the user has seen

    def test_rows_off_deletes_them(self):
        silo_collections.sync_user(self.user)
        self.assertTrue(self.silo.collections)
        silo_collections.remove_rows(self.user)
        self.assertEqual(self.silo.collections, {})
        self.assertFalse(SiloCollection.objects.exists())

    def _list(self, *tmdb_ids):
        custom_list = CustomList.objects.create(name="Weekend", owner=self.user)
        for tmdb_id in tmdb_ids:
            item, _ = Item.objects.get_or_create(
                source="tmdb",
                media_type="movie",
                media_id=tmdb_id,
                defaults={"title": f"Titel {tmdb_id}"},
            )
            CustomListItem.objects.create(custom_list=custom_list, item=item)
        return custom_list

    def test_lists_sync_both_ways(self):
        self.user.silo_rows = False
        self.user.save()
        custom_list = self._list("2", "6")
        with patch("integrations.silo_collections.queue_lists"):
            SiloCollection.objects.create(
                user=self.user, kind="list", key=str(custom_list.id)
            )
            silo_collections.sync_user(self.user)
            (collection,) = self.silo.collections.values()
            self.assertEqual(collection["name"], "Weekend")
            self.assertEqual(sorted(collection["items"]), ["m2", "m6"])
            # Silo: one added, one removed. Here: one added.
            collection["items"].remove("m2")
            collection["items"].append("m7")
            item = Item.objects.create(
                source="tmdb", media_type="movie", media_id="11", title="Titel 11"
            )
            CustomListItem.objects.create(custom_list=custom_list, item=item)
            silo_collections.sync_user(self.user)
        here = set(custom_list.items.values_list("media_id", flat=True))
        self.assertEqual(here, {"6", "7", "11"})
        self.assertEqual(sorted(collection["items"]), ["m11", "m6", "m7"])
        self.assertEqual(
            sorted(SiloCollection.objects.get(kind="list").members), ["m11", "m6", "m7"]
        )

    def test_stopping_a_list_removes_the_collection(self):
        custom_list = self._list("2")
        self.client.force_login(self.user)
        with patch("integrations.silo_collections.queue_lists"):
            self.client.post(f"/silo/liste/{custom_list.id}")
        silo_collections.sync_user(self.user, lists_only=True)
        self.assertEqual(len(self.silo.collections), 1)
        with patch("integrations.tasks.silo_collections_lists.delay"):
            response = self.client.post(f"/silo/liste/{custom_list.id}")
        self.assertContains(response, "Vis i Silo")
        silo_collections.sync_user(self.user, lists_only=True)
        self.assertEqual(self.silo.collections, {})
        self.assertFalse(SiloCollection.objects.filter(kind="list").exists())

    def test_changing_a_shown_list_queues_a_sync(self):
        custom_list = self._list()
        SiloCollection.objects.create(
            user=self.user, kind="list", key=str(custom_list.id)
        )
        item = Item.objects.create(
            source="tmdb", media_type="movie", media_id="21", title="Titel 21"
        )
        with (
            patch("integrations.tasks.silo_collections_lists.apply_async") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            CustomListItem.objects.create(custom_list=custom_list, item=item)
        queued.assert_called_once()


class RefusedLoginTests(DanishTestCase):
    def setUp(self):
        SiloCollectionsTests.setUp(self)

    def test_a_refused_login_waits_for_a_new_one(self):
        from integrations import silo_onboard

        refused = silo_onboard.SiloLoginError(
            "Silo godkendte ikke det brugernavn og den adgangskode."
        )
        with patch(
            "integrations.silo_collections._sync_user", side_effect=refused
        ) as sync:
            self.assertIn("error", silo_collections.sync_user(self.user))
            self.assertIn("error", silo_collections.sync_user(self.user))
            self.assertEqual(sync.call_count, 1)  # the second run did not try again
            with patch(
                "integrations.silo_collections._login_fingerprint",
                return_value="new-login",
            ):
                silo_collections.sync_user(self.user)
            self.assertEqual(sync.call_count, 2)  # a new login is tried at once


class SeasonRewatchTests(SimpleTestCase):
    def test_favourites_come_after_the_first_screen_every_few_places(self):
        ids = [f"n{i}" for i in range(15)]
        out = silo_collections._with_rewatches(ids, ["f1", "f2", "n3"])
        self.assertEqual(out[:9], [c for c in ids[:10] if c != "n3"][:9])
        self.assertEqual(sorted(out), sorted(set(ids) | {"f1", "f2"}))
        self.assertEqual(out.index("f1"), silo_collections.SEASON_REWATCH_FROM)
        self.assertEqual(
            out.index("f2"),
            silo_collections.SEASON_REWATCH_FROM
            + silo_collections.SEASON_REWATCH_EVERY,
        )


class OverlapTests(SimpleTestCase):
    def test_a_kept_theme_row_saying_what_a_taste_row_says_is_made_anew(self):
        from types import SimpleNamespace

        current = {
            "taste": SimpleNamespace(name="Superhelte og rumeventyr"),
            "theme:1": SimpleNamespace(name="Fordi du kan lide superhelte"),
            "theme:2": SimpleNamespace(name="Fordi du kan lide rummet"),
            "theme:3": SimpleNamespace(name="Fordi du kan lide sande historier"),
        }
        slots = {"theme:1": "superhelte", "theme:2": "rummet", "theme:3": "sande"}
        user = SimpleNamespace(id=1)
        with patch("app.discover_more.theme_stats", return_value={"slots": slots}):
            found = silo_collections._overlapping(user, current, {})
            self.assertEqual(
                sorted(found), ["theme:1", "theme:3"]
            )  # "rumeventyr" does not claim "rummet"
            self.assertEqual(
                silo_collections._overlapping(user, current, {"theme:1": "aged"}),
                ["theme:3"],
            )


class RenewTests(SimpleTestCase):
    def test_renew_makes_every_row_due(self):
        from types import SimpleNamespace

        user = SimpleNamespace(id=987654, ui_language="da")
        link = SimpleNamespace(
            silo_id="c1",
            error="",
            name="X",
            kind="klassikere",
            key="",
            members=[],
            user_id=987654,
            built_at=None,
            synced_at=None,
        )
        silo_collections.request_renew(user.id)
        try:
            with (
                patch("integrations.silo_collections._seen_ids", return_value=set()),
                patch("integrations.silo_collections._overlapping", return_value=[]),
            ):
                due, _seen = silo_collections.due_rows(
                    user, {"klassikere": link}, ["klassikere"], {"c1"}
                )
        finally:
            cache.delete(silo_collections.RENEW_KEY.format(user_id=user.id))
        self.assertEqual(due, {"klassikere": "renew"})


class OverrideTests(SimpleTestCase):
    """Rows sent back to Silo keep their collection and never lack one."""

    keys = ("id", "section_type", "title", "config")

    def test_config_from_user_config(self):
        row = {
            "id": "r",
            "section_type": "collection",
            "user_config": {"user_collection_id": "c1"},
        }
        self.assertEqual(
            silo_collections._override(row, self.keys)["config"],
            {"user_collection_id": "c1"},
        )

    def test_library_collection_kept(self):
        row = {
            "id": "r",
            "section_type": "collection",
            "config": {"library_collection_id": "l1"},
        }
        self.assertIsNotNone(silo_collections._override(row, self.keys))

    def test_collection_row_without_collection_dropped(self):
        row = {"id": "r", "section_type": "collection", "config": {}}
        self.assertIsNone(silo_collections._override(row, self.keys))
        self.assertIsNotNone(
            silo_collections._override(
                {"id": "s", "section_type": "favorites"}, self.keys
            )
        )

    def test_sendable(self):
        rows = [
            {"id": "a", "section_type": "collection", "config": {}},
            {
                "id": "b",
                "section_type": "collection",
                "user_config": {"user_collection_id": "c"},
            },
            {"id": "c", "section_type": "favorites"},
        ]
        sent = silo_collections.sendable(rows)
        self.assertEqual([r["id"] for r in sent], ["b", "c"])
        self.assertEqual(sent[0]["config"], {"user_collection_id": "c"})
