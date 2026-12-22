"""Titles Opdag shows often without being opened sink in the rows."""

import time
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache

from app import impressions
from app.tests.danish import DanishTestCase as TestCase


def found(*pairs):
    return [(SimpleNamespace(content_id=cid), match) for cid, match in pairs]


class ImpressionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="viewer", password="x"
        )

    def test_counts_once_per_rotation(self):
        for _ in range(5):
            impressions.record(self.user, ["a"], "slot-1")
        self.assertEqual(
            impressions.penalties(self.user), {}
        )  # one rotation, however many loads
        for n in range(2, 6):
            impressions.record(self.user, ["a"], f"slot-{n}")
        # Shown in 5 rotations: 2 past the free ones
        self.assertEqual(
            impressions.penalties(self.user), {"a": 2 * impressions.POINTS_PER_SHOWING}
        )

    def test_sinks_and_opening_resets(self):
        for n in range(20):
            impressions.record(self.user, ["a"], f"slot-{n}")
        self.assertEqual(impressions.penalties(self.user)["a"], impressions.MOST_POINTS)
        order = impressions.reorder(self.user, found(("a", 90), ("b", 80)))
        self.assertEqual([t.content_id for t, _m in order], ["b", "a"])
        self.assertEqual(order[1][1], 90)  # the shown match is not changed
        impressions.opened(self.user, "a")
        order = impressions.reorder(self.user, found(("a", 90), ("b", 80)))
        self.assertEqual([t.content_id for t, _m in order], ["a", "b"])

    def test_silo_showings_count_less_when_the_user_does_not_choose_from_the_rows(self):
        impressions.record_silo(self.user, ["a"])
        silo = impressions.cache.get(impressions._silo_key(self.user))
        self.assertAlmostEqual(silo["a"][0], impressions.NOT_CHOOSING_WEIGHT)

    def test_silo_first_screen_counts_once_a_day_with_opdag(self):
        impressions.picked_from_rows(self.user)
        for _ in range(5):
            impressions.record_silo(self.user, ["a", "b"])
        self.assertEqual(
            impressions.penalties(self.user), {}
        )  # one day, however many syncs
        for n in range(3):
            impressions.record(self.user, ["a"], f"slot-{n}")
        # 1 day in Silo + 3 Opdag rotations: one past the free ones
        self.assertEqual(
            impressions.penalties(self.user), {"a": impressions.POINTS_PER_SHOWING}
        )
        with patch("app.impressions.time.strftime", return_value="2099-01-01"):
            impressions.record_silo(self.user, ["a"])
        self.assertEqual(
            impressions.penalties(self.user), {"a": 2 * impressions.POINTS_PER_SHOWING}
        )
        impressions.opened(self.user, "a")
        self.assertEqual(impressions.penalties(self.user), {})

    def test_title_page_counts_as_opened(self):
        from unittest.mock import patch

        for n in range(10):
            impressions.record(self.user, ["m42"], f"slot-{n}")
        self.user.silo_profile_id = "p1"
        self.user.save()
        self.client.force_login(self.user)
        title = SimpleNamespace(content_id="m42", backdrop="", collection_id="")
        metadata = {
            "media_id": "42",
            "source": "tmdb",
            "media_type": "movie",
            "title": "Titel",
            "image": "",
            "backdrop": "https://example.org/b.jpg",
            "synopsis": "",
            "genres": [],
            "score": None,
            "score_count": 0,
            "details": {"status": "Released"},
            "related": {},
            "max_progress": 1,
        }
        with (
            patch("app.providers.services.get_media_metadata", return_value=metadata),
            patch("integrations.silo_catalog.lookup", return_value=title),
        ):
            response = self.client.get("/details/tmdb/movie/42/titel")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "https://example.org/b.jpg")  # the backdrop hero
        self.assertContains(response, "Udgivet")  # TMDB's status in Danish
        self.assertNotIn("m42", impressions.penalties(self.user))


class SeenReportTests(TestCase):
    """The page reports cards on screen and the row a title was opened from."""

    def setUp(self):
        from integrations.tests.test_silo_user_features import (
            make_user,
        )

        self.user = make_user("seen")
        self.client.force_login(self.user)

    def test_report_counts_shown_and_learns_rows(self):
        import json

        from django.urls import reverse

        url = reverse("discover_seen")
        body = {"seen": [["a", "gems"], ["b", "gems"], ["c", "themes"]]}
        response = self.client.post(
            url, json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 204)
        stats = impressions.row_stats(self.user)
        self.assertAlmostEqual(stats["gems"][0], 2, places=2)
        self.client.post(
            url, json.dumps({"opened": ["a", "gems"]}), content_type="application/json"
        )
        self.assertAlmostEqual(impressions.row_stats(self.user)["gems"][1], 1, places=2)
        self.assertEqual(
            self.client.post(url, "nope", content_type="application/json").status_code,
            400,
        )

    def test_rows_that_work_move_up(self):
        for _n in range(30):
            impressions._count_row(self.user, "boble", shown=10, opened=4)
            impressions._count_row(self.user, "themes", shown=10)
        order = impressions.row_order(self.user, "slot")
        self.assertLess(order["boble"], order["themes"])
        self.assertEqual(
            sorted(order.values()), list(range(len(impressions.LEARNED_ROWS)))
        )

    def test_showings_fade(self):
        import time

        with patch("app.impressions.time.time", return_value=time.time() - 30 * 86400):
            for n in range(8):
                impressions.record(self.user, ["old"], f"s{n}")
        for n in range(8):
            impressions.record(self.user, ["new"], f"s{n}")
        tired = impressions.penalties(self.user)
        self.assertNotIn("old", tired)
        self.assertIn("new", tired)


class FreshenTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        cache.clear()
        self.user = get_user_model().objects.create_user(username="fresh", password="x")

    def test_head_stays_and_first_screen_turns(self):
        ids = [f"c{n}" for n in range(40)]
        one = impressions.freshen(self.user, "gems", ids, 1)
        self.assertEqual(one, impressions.freshen(self.user, "gems", ids, 1))
        self.assertEqual(one[:3], ids[:3])
        self.assertEqual(sorted(one), sorted(ids))
        screens = {
            tuple(impressions.freshen(self.user, "gems", ids, slot)[3:10])
            for slot in range(6)
        }
        self.assertGreater(len(screens), 1)
        for slot in range(6):
            self.assertTrue(
                set(impressions.freshen(self.user, "gems", ids, slot)[:10])
                <= set(ids[:27])
            )

    def test_passed_over_title_leaves_the_head(self):
        ids = [f"c{n}" for n in range(30)]
        for day in range(8):
            shown = cache.get(f"silo-shown-{self.user.id}") or {}
            shown["c0"] = (float(day + 1), f"d{day}", time.time())
            cache.set(f"silo-shown-{self.user.id}", shown)
        self.assertNotIn("c0", impressions.freshen(self.user, "gems", ids, 1)[:3])


class ExploreTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="explore", password="x"
        )

    def test_outside_picks_follow_what_the_user_does(self):
        from app import taste_model

        self.assertEqual(taste_model.explore_count(self.user), taste_model.EXPLORE)
        taste_model.count_explore(self.user, 40, 4)
        self.assertEqual(taste_model.explore_count(self.user), taste_model.EXPLORE + 1)
        cache.clear()
        taste_model.count_explore(self.user, 120, 0)
        self.assertEqual(taste_model.explore_count(self.user), taste_model.EXPLORE - 1)
        taste_model.remember_explore(self.user, ["a", "b"])
        self.assertEqual(taste_model.explore_picks(self.user), {"a", "b"})
