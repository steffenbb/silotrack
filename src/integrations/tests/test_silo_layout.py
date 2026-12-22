import datetime
import itertools
import types

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from integrations import silo_layout, silo_preset
from users.models import SiloCollection


def _link(kind, shown=0, started=0):
    return types.SimpleNamespace(
        kind=kind,
        shown_count=shown,
        started_count=started,
        shown_recent=shown,
        started_recent=started,
    )


def _preset_page():
    """The default preset's start screen with SiloTrack's rows put in a block."""
    rows = []
    for entry in silo_preset.DEFAULT_PRESET["home"]["rows"]:
        row = {
            "id": str(len(rows)),
            "title": entry.get("title", ""),
            "section_type": entry.get("admin") or entry.get("recipe"),
            "config": {},
            "hidden": False,
            "removed": False,
        }
        if entry.get("continue_type"):
            row["config"]["continue_type"] = entry["continue_type"]
        rows.append(row)
    links = {}
    for n, (kind, name) in enumerate(
        [
            ("foryou", "Til dig"),
            ("because", "Fordi du så Dune"),
            ("friends", "Dine venner anbefaler"),
            ("season", "Jul i Silo"),
            ("top", "Bedst på SiloTrack"),
            ("after", "Efter Severance"),
            ("list", "Weekend"),
            ("released", "Senest udgivet"),
        ]
    ):
        links[f"c{n}"] = _link(kind)
        rows.insert(
            2,
            {
                "id": f"c{n}",
                "title": name,
                "section_type": "collection",
                "config": {"user_collection_id": f"c{n}"},
                "hidden": False,
                "removed": False,
            },
        )
    for position, row in enumerate(rows):
        row["position"] = position
    return rows, links


def _at(*args):
    return datetime.datetime(*args, tzinfo=timezone.get_current_timezone())


FRIDAY_EVENING = _at(2026, 12, 11, 20)
TUESDAY_MORNING = _at(2026, 12, 8, 7)


class OrderTests(TestCase):
    def _titles(self, now, rows=None, links=None):
        if rows is None:
            rows, links = _preset_page()
        return [
            r["title"] or r["section_type"]
            for r in silo_layout.order(rows, links, now=now, seed="1|home")
        ]

    def test_continue_watchlist_released_season_after_and_til_dig_on_top(self):
        for now in (FRIDAY_EVENING, TUESDAY_MORNING):
            self.assertEqual(
                self._titles(now)[:6],
                [
                    "Fortsæt med at se",
                    "Din huskeliste",
                    "Senest udgivet",
                    "Jul i Silo",
                    "Efter Severance",
                    "Til dig",
                ],
            )

    def test_without_after_til_dig_comes_after_the_pinned_rows(self):
        rows, links = _preset_page()
        rows = [
            r
            for r in rows
            if r["title"] not in ("Efter Severance", "Jul i Silo", "Senest udgivet")
        ]
        self.assertEqual(
            self._titles(FRIDAY_EVENING, rows, links)[:3],
            ["Fortsæt med at se", "Din huskeliste", "Til dig"],
        )

    def test_server_rows_known_only_by_their_section(self):
        # Silo's overrides of a server row carry only its section_id; the
        # type comes from the page's sections
        rows, links = _preset_page()
        for row in rows:
            if row["section_type"] == "continue_watching":
                row.update(section_id=f"s{row['id']}", title="")
                del row["section_type"]
        rows.reverse()
        for position, row in enumerate(rows):
            row["position"] = position
        sections = {
            "s0": {
                "id": "s0",
                "section_type": "continue_watching",
                "config": {"continue_type": "watching"},
            },
        }
        listening = next(r for r in rows if r.get("section_id") and r["id"] != "0")
        sections[listening["section_id"]] = {
            "id": listening["section_id"],
            "section_type": "continue_watching",
            "config": {"continue_type": "listening"},
        }
        ordered = silo_layout.order(
            rows, links, now=FRIDAY_EVENING, seed="1", sections=sections
        )
        self.assertEqual(ordered[0]["id"], "0")
        self.assertEqual(ordered[1]["title"], "Din huskeliste")
        self.assertNotEqual(ordered[2]["id"], listening["id"])

    def test_rows_of_a_kind_do_not_sit_together(self):
        rows, links = _preset_page()
        ordered = silo_layout.order(rows, links, now=FRIDAY_EVENING, seed="1|home")
        kinds = [
            silo_layout.FAMILY.get(k, k)
            for k in (silo_layout.classify(r, links)[0] for r in ordered[:15])
        ]
        repeats = sum(1 for a, b in itertools.pairwise(kinds[6:]) if a == b)
        self.assertEqual(repeats, 0)  # below the pinned rows
        ours = [
            i
            for i, r in enumerate(ordered)
            if r["config"].get("user_collection_id") and i >= 6
        ]
        self.assertGreater(
            max(ours[:3]) - min(ours[:3]), 2
        )  # below the pinned rows: spread out, not a block

    def test_short_films_rise_on_weekday_mornings(self):
        rows, links = _preset_page()
        rows.append(
            {
                "id": "kort",
                "title": "Under 100 minutter",
                "section_type": "collection",
                "config": {},
                "hidden": False,
                "removed": False,
                "position": len(rows),
            }
        )
        friday = self._titles(FRIDAY_EVENING, rows, links)
        tuesday = self._titles(TUESDAY_MORNING, rows, links)
        self.assertLess(
            tuesday.index("Under 100 minutter"), friday.index("Under 100 minutter")
        )

    def test_numbered_rows_start_lower(self):
        from types import SimpleNamespace

        first = SimpleNamespace(
            kind="because",
            key="",
            shown_count=0,
            started_count=0,
            shown_recent=0,
            started_recent=0,
        )
        third = SimpleNamespace(
            kind="because",
            key="3",
            shown_count=0,
            started_count=0,
            shown_recent=0,
            started_recent=0,
        )
        links = {"1": first, "3": third}
        row = lambda c: {"config": {"user_collection_id": c}}  # noqa: E731
        self.assertGreater(
            silo_layout.classify(row("1"), links)[1],
            silo_layout.classify(row("3"), links)[1],
        )

    def test_tail_rows_last_and_hidden_rows_after_them(self):
        rows, links = _preset_page()
        rows[5]["hidden"] = True
        hidden = rows[5]["title"]
        ordered = self._titles(FRIDAY_EVENING, rows, links)
        self.assertEqual(ordered[-1], hidden)
        self.assertIn(ordered[-2], ("Fortsæt med at lytte", "Næste lydbog i serien"))
        self.assertEqual(sorted(r["position"] for r in rows), list(range(len(rows))))

    def test_a_til_dig_row_nobody_uses_drops_behind_one_that_works(self):
        rows, links = _preset_page()
        links["c1"] = _link("because", shown=100, started=0)
        bad = self._titles(TUESDAY_MORNING, [dict(r) for r in rows], links).index(
            "Fordi du så Dune"
        )
        links["c1"] = _link("because", shown=100, started=20)
        good = self._titles(TUESDAY_MORNING, [dict(r) for r in rows], links).index(
            "Fordi du så Dune"
        )
        self.assertLessEqual(good, bad)

    def test_the_same_day_gives_the_same_order_and_english_titles_work(self):
        rows, links = _preset_page()
        for row in rows:
            row["title"] = silo_preset.row_title(row, "en")
        first = self._titles(FRIDAY_EVENING, [dict(r) for r in rows], links)
        self.assertEqual(
            first, self._titles(FRIDAY_EVENING, [dict(r) for r in rows], links)
        )
        self.assertEqual(first[0], "Continue watching")


class ManualOrderTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="lay", password="x")
        self.rows, self.links = _preset_page()

    def test_rows_moved_by_hand_are_left_alone_until_a_reset(self):
        arranged = silo_layout.arrange(self.user, self.rows, "home", self.links)
        silo_layout.remember(self.user, "home", arranged)
        # Next sync, untouched: arranged again
        self.assertIsNotNone(
            silo_layout.arrange(
                self.user, [dict(r) for r in arranged], "home", self.links
            )
        )
        # The user drags a row to the top in Silo
        moved = [dict(r) for r in arranged]
        moved.insert(0, moved.pop(10))
        for position, row in enumerate(moved):
            row["position"] = position
        self.assertIsNone(silo_layout.arrange(self.user, moved, "home", self.links))
        self.assertIsNone(
            silo_layout.arrange(self.user, moved, "home", self.links)
        )  # stays left alone
        silo_layout.forget(self.user)  # the start screen is reset
        self.assertIsNotNone(silo_layout.arrange(self.user, moved, "home", self.links))

    def test_new_rows_and_hidden_rows_are_not_a_change_by_hand(self):
        arranged = silo_layout.arrange(self.user, self.rows, "home", self.links)
        silo_layout.remember(self.user, "home", arranged)
        later = [dict(r) for r in arranged]
        later[4]["hidden"] = True
        later.insert(
            3,
            {
                "id": "new",
                "title": "Ny liste",
                "config": {"user_collection_id": "c99"},
                "hidden": False,
                "removed": False,
            },
        )
        for position, row in enumerate(later):
            row["position"] = position
        self.assertIsNotNone(silo_layout.arrange(self.user, later, "home", self.links))
        self.assertFalse(
            SiloCollection.objects.filter(kind="layout", error="manual").exists()
        )

    def test_part_of_day(self):
        self.assertEqual(silo_layout.part_of_day(FRIDAY_EVENING), ("evening", "fri"))
        self.assertEqual(
            silo_layout.part_of_day(_at(2026, 12, 12, 0, 30)), ("evening", "fri")
        )
        self.assertEqual(silo_layout.part_of_day(TUESDAY_MORNING), ("night", "tue"))
        self.assertEqual(silo_layout.part_of_day(_at(2026, 12, 13, 12)), ("day", "sun"))


class RowFactsTests(TestCase):
    """Relevance, alike neighbours and Thompson draws in the row order."""

    def _rows(self):
        rows = []
        for n in range(4):
            rows.append(
                {
                    "id": f"r{n}",
                    "title": f"Tema {n}",
                    "section_type": "collection",
                    "position": n,
                    "config": {"user_collection_id": f"c{n}"},
                    "hidden": False,
                    "removed": False,
                }
            )
        links = {f"c{n}": _link("theme") for n in range(4)}
        for n, link in enumerate(links.values()):
            link.key = str(n + 1) if n else ""
        return rows, links

    def test_a_row_that_matches_the_user_better_ranks_higher(self):
        rows, links = self._rows()
        plain = [
            r["id"]
            for r in silo_layout.order(
                [dict(r) for r in rows], links, now=FRIDAY_EVENING, seed="x"
            )
        ]
        last = plain[-1]
        facts = {
            f"c{n}": {"points": 0, "ids": {f"t{n}"}, "genres": {}} for n in range(4)
        }
        facts["c" + last[1:]]["points"] = 60
        boosted = [
            r["id"]
            for r in silo_layout.order(
                rows, links, now=FRIDAY_EVENING, seed="x", facts=facts
            )
        ]
        self.assertEqual(boosted[0], last)

    def test_a_row_like_the_one_above_is_pushed_apart(self):
        rows, links = self._rows()
        for link in links.values():
            link.kind = "new"  # no jitter worth speaking of: the base decides
        facts = {
            "c0": {"points": 30, "ids": {"a", "b"}, "genres": {"crime": 5}},
            "c1": {"points": 20, "ids": {"a", "b"}, "genres": {"crime": 5}},
            "c2": {"points": 16, "ids": {"x", "y"}, "genres": {"comedy": 5}},
            "c3": {"points": 0, "ids": {"q"}, "genres": {"drama": 5}},
        }
        order = [
            r["id"]
            for r in silo_layout.order(
                rows, links, now=FRIDAY_EVENING, seed="x", facts=facts
            )
        ]
        self.assertEqual(
            order[:2], ["r0", "r2"]
        )  # the crime row with the same titles waits a row

    def test_alike_measures_overlap_and_genres(self):
        one = {"ids": {"a", "b"}, "genres": {"crime": 2}}
        self.assertEqual(
            silo_layout._alike(one, {"ids": {"a", "b"}, "genres": {"crime": 1}}),
            (1.0, 1.0),
        )
        self.assertEqual(
            silo_layout._alike(one, {"ids": {"c"}, "genres": {"comedy": 1}}), (0.0, 0.0)
        )
        self.assertEqual(silo_layout._alike(one, None), (0.0, 0.0))

    def test_draws_are_wide_for_new_rows_and_narrow_for_proven_ones(self):
        import random
        import statistics

        new = _link("theme", shown=2, started=0)
        proven = _link("theme", shown=2000, started=100)
        rng = random.Random(1)
        new_draws = [
            silo_layout.drawn_rate(new, {"theme": 0.05}, rng) for _ in range(300)
        ]
        proven_draws = [
            silo_layout.drawn_rate(proven, {"theme": 0.05}, rng) for _ in range(300)
        ]
        self.assertGreater(
            statistics.pstdev(new_draws), 3 * statistics.pstdev(proven_draws)
        )
        self.assertAlmostEqual(statistics.mean(proven_draws), 0.05, delta=0.005)
        self.assertIsNone(silo_layout.drawn_rate(new, {}, rng))  # nothing known at all

    def test_the_same_hour_draws_the_same(self):
        rows, links = self._rows()
        for n, link in enumerate(links.values()):
            link.shown_recent, link.started_recent = 100, n * 3
        first = [
            r["id"]
            for r in silo_layout.order(
                [dict(r) for r in rows], links, now=FRIDAY_EVENING, seed="x"
            )
        ]
        again = [
            r["id"]
            for r in silo_layout.order(
                [dict(r) for r in rows], links, now=FRIDAY_EVENING, seed="x"
            )
        ]
        self.assertEqual(first, again)


class SyncLockTests(TestCase):
    def test_a_restart_lets_go_of_the_sync_locks(self):
        from django.core.cache import cache

        from integrations import silo_collections

        user = get_user_model().objects.create_user(username="lock", password="x")
        key = silo_collections.SYNC_LOCK_KEY.format(user_id=user.id)
        cache.set(key, "1", 60)
        silo_collections.release_sync_locks()
        self.assertIsNone(cache.get(key))
