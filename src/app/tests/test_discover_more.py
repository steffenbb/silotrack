"""Opdag's new layout, personal rows and tools (app.discover_more)."""

import itertools
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone, translation

from app import discover, discover_more
from app.models import NotInterested, TastePick
from app.tests.danish import DanishTestCase
from app.tests.test_discover import seed_titles
from friends.models import Friendship
from integrations import silo_catalog
from integrations.tests.test_silo_user_features import add_movie, make_user
from users.models import SiloTitle, SiloVisible

CHRISTMAS = range(14, 30)


class DiscoverMoreTests(DanishTestCase):
    def setUp(self):
        translation.activate("da")
        cache.clear()
        silo_catalog.forget_memory()
        for target, value in (
            (
                "app.providers.services.get_media_metadata",
                {"max_progress": 1, "title": "Titel 7", "image": ""},
            ),
            ("app.models.Item.fetch_releases", None),
            ("integrations.silo_catalog.ensure", None),
            ("integrations.silo_finish._read", []),
            ("app.taste_model.silo_signals", {}),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = make_user()
        seed_titles(self.user)
        # A Christmas theme the user likes: two rated favourites, many to suggest
        SiloTitle.objects.filter(
            content_id__in=[f"m{n}" for n in (4, 8, *CHRISTMAS)]
        ).update(
            keywords=["christmas", "holiday", "santa claus", "family relationships"],
        )
        for n, score in ((4, 9), (8, 8), (12, 3), (1, 8)):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=score)
        self.client.force_login(self.user)

    def section(self, name, query=""):
        return self.client.get(reverse("discover_section", args=[name]) + query)

    def test_first_visit_opens_din_smag_once(self):
        response = self.client.get(reverse("discover"))
        self.assertTrue(response.context["welcome"])
        self.assertContains(response, "taste: true")
        response = self.client.get(reverse("discover"))
        self.assertFalse(response.context.get("welcome"))
        self.assertContains(response, "taste: false")
        # From Settings it opens on purpose
        response = self.client.get(reverse("discover") + "?smag=1")
        self.assertContains(response, "taste: true")

    def test_sheet_has_profile_never_genres_and_hidden_titles(self):
        NotInterested.objects.create(
            user=self.user, media_type="movie", tmdb_id="9", title="Titel 9"
        )
        response = self.client.get(reverse("discover_taste_sheet") + "?welcome=1")
        self.assertContains(response, "Velkommen til Opdag")
        self.assertContains(response, "Aldrig vis mig")
        self.assertContains(response, "Titel 9")
        self.assertContains(response, "jul")  # the Christmas theme

    def test_never_shown_genres_leave_every_list(self):
        response = self.client.post(reverse("discover_never"), {"genre": "horror"})
        self.assertContains(response, "line-through")
        self.user.refresh_from_db()
        self.assertEqual(discover.never_genres(self.user), ["horror"])
        response = self.client.get(reverse("discover") + "?all=1")
        self.assertTrue(response.context["cards"])
        for c in response.context["cards"]:
            self.assertNotIn("Horror", c.title.genres)
        self.client.post(reverse("discover_never"), {"genre": "horror"})
        self.user.refresh_from_db()
        self.assertEqual(discover.never_genres(self.user), [])

    def test_moods_and_presets_filter(self):
        response = self.client.get(reverse("discover") + "?vis=dokumentar")
        self.assertEqual(response.context["cards"], [])
        response = self.client.get(reverse("discover") + "?vis=let")
        cards = response.context["cards"]
        self.assertTrue(cards)
        for c in cards:
            self.assertTrue({"Comedy", "Animation", "Family"} & set(c.title.genres))
            self.assertFalse({"Horror", "Thriller", "Crime"} & set(c.title.genres))
        self.assertContains(response, "Noget let")
        response = self.client.get(reverse("discover") + "?vis=klassikere")
        for c in response.context["cards"]:
            self.assertLess(c.title.year, 1996)
        for key in ("kort", "klassikere", "boble", "planlagt"):
            self.assertEqual(
                self.section("preset", f"?key={key}").status_code, 200, key
            )
        self.assertEqual(self.section("preset", "?key=nope").status_code, 404)

    def test_themes_follow_recent_viewing(self):
        lately = [silo_catalog.get_many([f"m{n}"])[f"m{n}"] for n in CHRISTMAS][:3]
        with patch("app.discover_more.recent_titles", return_value=lately):
            themes = discover_more.user_themes(self.user)
        self.assertEqual(themes[0][0] in ("jul", "familieliv"), True)
        self.assertTrue(all(0 <= score <= 1 for _k, _l, score, _r in themes))
        with patch("app.discover_more.recent_titles", return_value=[]):
            quiet = discover_more.user_themes(self.user)
        self.assertFalse(
            any(recent for *_rest, recent in quiet)
        )  # only taste, no "lately" heading
        self.assertEqual(discover_more.recent_titles(make_user("someone")), [])

    def test_theme_order_is_a_draw_kept_for_the_window(self):
        from django.core.cache import cache

        cache.clear()
        themes = [(str(n), str(n), 1 - n / 40, False) for n in range(34)]
        with patch("app.discover_more.rotation_slot", return_value="a"):
            order = discover_more._theme_order(self.user, themes)
            again = discover_more._theme_order(self.user, list(reversed(themes)))
        self.assertEqual(order, again)  # Opdag and Silo get the same rows all window
        pool = discover_more.THEME_POOL
        self.assertEqual(len(order), 34)
        self.assertEqual(
            {t[0] for t in order[:pool]}, {str(n) for n in range(pool)}
        )  # drawn from the best
        self.assertEqual(
            [t[0] for t in order[pool:]], [str(n) for n in range(pool, 34)]
        )

    def test_a_theme_that_gets_watched_is_drawn_more(self):
        import random

        from django.core.cache import cache

        cache.clear()
        uid = self.user.id
        # Row 1 showed "krimi" for a while and titles from it were started; row 2 showed "jul", none started
        for _n in range(4):
            discover_more.count_theme(uid, "theme:1", "krimi", 10, 0)
            discover_more.count_theme(uid, "theme:2", "jul", 10, 0)
            discover_more.count_theme(uid, "theme:1", "krimi", 0, 3)
        # Starts go to the theme the row had: krimi moved to row 2, its starts still count for krimi
        discover_more.count_theme(uid, "theme:2", "krimi", 0, 0)
        discover_more.count_theme(uid, "theme:2", "western", 10, 2)
        stats = discover_more.theme_stats(uid)["themes"]
        self.assertAlmostEqual(
            stats["krimi"][1], 14, places=2
        )  # 12 from row 1, 2 from row 2
        self.assertAlmostEqual(stats["jul"][1], 0, places=2)
        self.assertAlmostEqual(stats["krimi"][0], 40, places=2)
        self.assertEqual(stats["western"], [10, 0, stats["western"][2]])
        rng = random.Random(1)
        draws = [
            discover_more._theme_draws(uid, ["krimi", "jul", "new"], rng)
            for _n in range(50)
        ]
        self.assertGreater(
            sum(d["krimi"] for d in draws), sum(d["jul"] for d in draws) * 2
        )
        self.assertNotIn("new", draws[0])  # never shown: no draw, its fit alone decides

    @patch("app.discover_more.TOP_SHOWN", 3)  # the test catalog is small
    def test_theme_rows_and_theme_page(self):
        top = set(discover_more._top_ids(self.user, discover.context(self.user)))
        themes = [
            key for key, _label, _w, _recent in discover_more.user_themes(self.user)
        ]
        self.assertIn("jul", themes)
        response = self.section("themes")
        rows = response.context["rows"]
        self.assertTrue(rows)
        self.assertTrue(
            {row["key"] for row in rows} <= set(themes)
        )  # drawn from the themes that fit
        self.assertEqual(
            rows[0]["slant"], "match"
        )  # the first row is the plain best match
        heading = (
            "Du har set {} på det seneste"
            if rows[0]["recent"]
            else "Fordi du kan lide {}"
        )
        self.assertEqual(rows[0]["heading"], heading.format(rows[0]["label"]))
        self.assertContains(response, rows[0]["heading"])
        self.assertContains(response, f"tema={rows[0]['key']}")
        seen = set(top)
        for row in rows:
            ids = {c.title.content_id for c in row["cards"]}
            self.assertFalse(ids & seen)  # nothing twice on the page
            seen |= ids
        response = self.client.get(reverse("discover") + "?tema=jul")
        cards = response.context["cards"]
        self.assertTrue(cards)
        for c in cards:
            self.assertIn("christmas", c.title.keywords)

    @patch("app.discover_more.TOP_SHOWN", 3)
    @patch("app.discover_more.THEME_MIN", 1)
    @patch("app.discover_more.SLANT_FIRST", 0)
    def test_a_theme_row_cut_another_way_says_so(self):
        weights = dict.fromkeys(discover_more.SLANTS, 0.0)
        weights["movie"] = 1.0
        slants = {
            k: {**v, "weight": weights[k]} for k, v in discover_more.SLANTS.items()
        }
        with patch.dict(discover_more.SLANTS, slants):
            rows = discover_more.theme_rows(self.user)
        cut = [row for row in rows if row["slant"] == "movie"]
        self.assertEqual(len(cut), 1)  # each cut once a window
        row = cut[0]
        self.assertEqual(row["heading"], f"Kun film: {row['label']}")
        self.assertTrue(all(c.title.media_type == "movie" for c in row["cards"]))
        self.assertIn("type=movie", row["query"])
        self.assertTrue(
            all(r["slant"] == "match" for r in rows if r is not row and not r["recent"])
        )

    @patch("app.discover_more.THEME_MIN", 1)
    def test_few_genre_rows_and_no_decade_twice(self):
        combos = [
            (f"combo-{g}-2010", f"10'er-{g}", 0.99 - n / 100, False)
            for n, g in enumerate(("drama", "comedy", "thriller", "crime"))
        ]
        combos += [
            ("combo-drama-DK", "danske dramaer", 0.9, False),
            ("combo-horror-KR", "koreanske gys", 0.89, False),
        ]
        with patch("app.discover_more.themes_and_moods", return_value=combos):
            rows = discover_more.theme_rows(self.user)
        places = [r["key"].rsplit("-", 1)[1] for r in rows]
        genres = [r["key"].split("-")[1] for r in rows]
        self.assertLessEqual(len(rows), discover_more.COMBO_MAX)
        self.assertEqual(len(places), len(set(places)))
        self.assertEqual(len(genres), len(set(genres)))

    def test_popular_row_puts_the_best_matches_first(self):
        from integrations import silo_collections

        ctx = discover.context(self.user)
        best = [
            t.content_id for t, _m in discover.scored_titles(self.user, ctx, limit=40)
        ]
        mixed = [*reversed(best[:6]), "not-in-catalog"]
        ordered = silo_collections._by_match(self.user, mixed)
        self.assertEqual(ordered, [*best[:6], "not-in-catalog"])

    def test_rows_cut_by_rating_are_sorted_by_rating(self):
        ctx = discover.context(self.user)
        found = discover_more._slant_titles(self.user, ctx, "true", {}, "rating", 18)
        ratings = [t.rating for t, _m in found]
        self.assertEqual(ratings, sorted(ratings, reverse=True))
        self.assertTrue(all(t.rating >= 7.2 and t.vote_count >= 300 for t, _m in found))
        self.assertEqual(
            discover_more.theme_heading("humor", False, "rating"), "Højt bedømt: humor"
        )
        self.assertEqual(
            discover_more.theme_heading("humor", True, "match"),
            "Du har set humor på det seneste",
        )

    @patch("app.discover_more.TOP_SHOWN", 3)
    @patch(
        "app.discover_more.BECAUSE_MIN", 1
    )  # the test catalog is small: no evidence check here
    @patch("app.discover_more.ALIKE_STRONG", 0.0)
    def test_rated_rows_and_daily_pick(self):
        response = self.section("rated")
        self.assertContains(response, "Fordi du gav Titel")
        response = self.section("pick")
        self.assertContains(response, "Dagens forslag til dig")
        pick = response.context["pick"]
        self.assertNotIn(
            (pick["card"].title.media_type, pick["card"].title.tmdb_id),
            {("movie", "4"), ("movie", "8")},
        )

    @patch("app.discover_more.TOP_SHOWN", 3)
    def test_because_rows_follow_recent_watches(self):
        from app.models import Movie

        # An unrated film watched yesterday leads; an old favourite does not
        add_movie(self.user, media_id="16", title="Titel 16")
        Movie.objects.filter(user=self.user, item__media_id="16").update(
            score=None,
            end_date=timezone.now() - timezone.timedelta(days=1),
        )
        Movie.objects.filter(user=self.user).exclude(item__media_id="16").update(
            end_date=timezone.now() - timezone.timedelta(days=400),
        )
        ctx = discover.context(self.user)
        seeds = discover_more._because_seeds(self.user, ctx)
        self.assertEqual(seeds[0], (("movie", "16"), None))
        self.assertIn((("movie", "4"), 9), seeds)  # favourites fill in after
        rows = discover_more.rated_rows(self.user)
        if rows and rows[0]["seed"].tmdb_id == "16":
            self.assertContains(self.section("rated"), "Fordi du så Titel 16")

    def test_rows_turn_every_few_hours(self):
        from django.core.cache import cache

        cache.clear()
        themes = [(str(n), str(n), 1 - n / 40, False) for n in range(16)]
        windows = []
        for slot, previous in (("a", "z"), ("b", "a"), ("c", "b"), ("d", "c")):
            with (
                patch("app.discover_more.rotation_slot", return_value=slot),
                patch(
                    "app.discover_more._previous_slot",
                    return_value=previous,
                ),
            ):
                windows.append(
                    [t[0] for t in discover_more._theme_order(self.user, themes)][:5]
                )
                if slot == "a":
                    best = [
                        t.content_id for t, _m in discover_more.best_match(self.user)
                    ]
                if slot == "b":
                    best_later = [
                        t.content_id for t, _m in discover_more.best_match(self.user)
                    ]
        # A new set of themes each window, mostly ones not shown just before
        for before, after in itertools.pairwise(windows):
            self.assertNotEqual(before, after)
        self.assertGreater(len({key for window in windows for key in window}), 8)
        n = discover_more.TOP_FIXED
        self.assertEqual(best[:n], best_later[:n])  # the very best always lead

    def test_moods_join_the_themes(self):
        moods = [("mood-hyggelig", discover_more.MOOD_PHRASES["hyggelig"], 0.9, False)]
        with patch("app.discover_more.user_moods", return_value=moods):
            found = discover_more.themes_and_moods(self.user)
        self.assertIn("mood-hyggelig", [t[0] for t in found])
        self.assertEqual(
            discover_more._filters_for("mood-hyggelig").preset, "tag-hyggelig"
        )
        self.assertEqual(discover_more._filters_for("jul").theme, "jul")
        self.assertEqual(
            discover_more.user_moods(self.user), []
        )  # no tags in the test catalog

    def test_genre_rows_by_country_and_decade(self):
        from types import SimpleNamespace

        ctx = SimpleNamespace(
            genres={"thriller": 0.9, "drama": 0.5, "western": 0.05},
            countries={"KR": 0.8, "US": 1.0},
            decades={1990: 0.6, 1950: 0.9},
        )
        found = discover_more.user_combos(self.user, ctx)
        keys = [k for k, _l, _s, _r in found]
        self.assertEqual(keys[0], "combo-thriller-KR")
        self.assertIn("combo-drama-1990", keys)
        self.assertFalse(
            [k for k in keys if "US" in k or "western" in k or "1950" in k]
        )
        labels = {k: str(label) for k, label, _s, _r in found}
        self.assertEqual(labels["combo-thriller-KR"], "koreanske thrillere")
        self.assertEqual(labels["combo-drama-1990"], "90'er-dramaer")
        filters = discover_more._filters_for("combo-thriller-KR")
        self.assertEqual((filters.genre, filters.country), ("thriller", "KR"))
        self.assertEqual(discover_more._filters_for("combo-drama-1990").decade, 1990)
        self.assertEqual(
            discover.Filters.from_query(
                dict(x.split("=") for x in filters.query().split("&"))
            ).country,
            "KR",
        )

    def test_each_window_has_genre_rows(self):
        themes = [(str(n), str(n), 1 - n / 40, False) for n in range(12)] + [
            ("combo-drama-DK", "danske dramaer", 0.1, False),
            ("combo-crime-SE", "svenske krimier", 0.05, False),
        ]
        order = discover_more._with_combos(themes, 8)
        self.assertEqual(
            [t[0] for t in order[:8] if t[0].startswith("combo-")],
            ["combo-drama-DK", "combo-crime-SE"],
        )
        self.assertEqual(len(order), len(themes))

    def test_why_explains_a_title(self):
        response = self.client.get(reverse("discover_why") + "?id=m20")
        self.assertContains(response, "Hvorfor dette forslag?")
        self.assertContains(response, "% match")
        why = response.context["why"]
        self.assertTrue(why["points"] or why["like"])
        self.assertEqual(
            self.client.get(reverse("discover_why") + "?id=nope").status_code, 404
        )

    def test_more_like_this_toggles_a_pick(self):
        response = self.client.post(
            reverse("discover_more_like"),
            {"media_type": "movie", "tmdb_id": "20", "title": "Titel 20"},
        )
        self.assertContains(response, "✓")
        self.assertTrue(TastePick.objects.filter(user=self.user, tmdb_id="20").exists())
        self.client.post(
            reverse("discover_more_like"), {"media_type": "movie", "tmdb_id": "20"}
        )
        self.assertFalse(
            TastePick.objects.filter(user=self.user, tmdb_id="20").exists()
        )

    def test_quick_taste_test(self):
        SiloTitle.objects.update(vote_count=5000)
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        silo_catalog.forget_memory()
        response = self.client.get(reverse("discover_quick"))
        first = response.context["t"]
        self.assertIsNotNone(first)
        self.assertNotIn(
            first.tmdb_id, {"1", "4", "8", "12"}
        )  # tracked titles are not asked
        response = self.client.post(
            reverse("discover_quick_answer"),
            {"id": first.content_id, "answer": "like", "done": "0"},
        )
        self.assertEqual(response.context["done"], 1)
        self.assertTrue(
            TastePick.objects.filter(user=self.user, tmdb_id=first.tmdb_id).exists()
        )
        second = response.context["t"]
        self.assertNotEqual(second.content_id, first.content_id)
        response = self.client.post(
            reverse("discover_quick_answer"),
            {
                "id": second.content_id,
                "answer": "dislike",
                "done": "1",
                "skip": [first.content_id],
            },
        )
        self.assertTrue(
            NotInterested.objects.filter(
                user=self.user, tmdb_id=second.tmdb_id
            ).exists()
        )
        response = self.client.post(
            reverse("discover_quick_answer"),
            {"id": "m30", "answer": "like", "done": "9"},
        )
        self.assertIsNone(response.context["t"])
        self.assertContains(response, "Tak! Dine forslag er opdateret.")

    def test_saved_filter_sets(self):
        response = self.client.post(
            reverse("discover_save_filters"),
            {"name": "Fredagsfilm", "query": "vis=kort&type=movie"},
        )
        self.assertRedirects(
            response,
            reverse("discover") + "?vis=kort&type=movie",
            fetch_redirect_response=False,
        )
        response = self.client.get(reverse("discover"))
        self.assertContains(response, "Fredagsfilm")
        self.client.post(reverse("discover_save_filters"), {"delete": "Fredagsfilm"})
        self.user.refresh_from_db()
        self.assertEqual(discover_more.saved_filters(self.user), [])

    def test_for_two_needs_a_friend_and_suits_both(self):
        self.assertNotContains(self.section("two"), "Til jer to")
        friend = make_user("anna")
        SiloVisible.objects.update_or_create(
            user=friend, defaults={"content_ids": [f"m{n}" for n in range(1, 41)]}
        )
        silo_catalog._bump(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=friend.id))
        add_movie(friend, media_id="21", title="Titel 21", score=9)
        Friendship.objects.create(
            from_user=self.user, to_user=friend, status=Friendship.Status.ACCEPTED
        )
        response = self.section("two")
        self.assertContains(response, "Til jer to")
        for c in response.context.get("cards") or []:
            self.assertNotEqual(c.title.content_id, "m21")  # the friend has seen it
            self.assertIn("anna", c.extra)
        friend.share_with_friends = False
        friend.save()
        self.assertNotContains(self.section("two"), "Til jer to")

    def test_a_rating_does_not_make_the_rows_again_until_the_next_snapshot(self):
        from app import tasks

        real = discover_more.best_match_cards
        first = self.section(
            "match"
        )  # the snapshot and the row are made on the first visit
        shown = [c.title for c in first.context["cards"]]
        self.assertTrue(shown)
        with (
            patch.object(discover_more, "best_match_cards", side_effect=real) as made,
            patch.object(
                discover, "build_context", side_effect=discover.build_context
            ) as built,
        ):
            # Watching one of the suggestions: it leaves the row at once, nothing is worked out
            watched = shown[0]
            add_movie(self.user, media_id=str(watched.tmdb_id), title="Set", score=7)
            discover.forget_context(self.user)
            again = self.section("match")
            self.assertNotIn(
                watched.content_id, [c.title.content_id for c in again.context["cards"]]
            )
            self.client.get(reverse("discover") + "?vis=kort")
            made.assert_not_called()
            built.assert_not_called()
            # The 01:00 / 13:00 run makes it all again
            tasks.refresh_opdag()
            self.assertEqual(made.call_count, 1)
            self.assertEqual(built.call_count, 1)

    def test_a_change_makes_the_snapshot_again_ten_minutes_after_the_last_one(self):
        import time

        from django.test import override_settings

        from app import opdag_snapshot, tasks

        self.section("match")  # the snapshot
        opdag_snapshot._noted.clear()
        key = opdag_snapshot.CONTEXT_KEY.format(user_id=self.user.id)
        old = cache.get(key)
        cache.set(key, {**old, "made": time.time() - 2 * opdag_snapshot.CHANGE_GAP})
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch.object(tasks.refresh_opdag_user, "apply_async") as queued,
        ):
            opdag_snapshot.note_change(self.user.id)
            opdag_snapshot._noted.clear()
            opdag_snapshot.note_change(
                self.user.id
            )  # a second change: still one run queued
        queued.assert_called_once_with(
            [self.user.id], countdown=opdag_snapshot.CHANGE_DELAY
        )
        self.assertGreater(opdag_snapshot.wait_before_refresh(self.user.id), 500)
        with (
            patch.object(tasks.refresh_opdag_user, "apply_async") as later,
            patch.object(tasks, "warm_discover") as warmed,
        ):
            # Too early (changed again meanwhile): it moves itself on
            self.assertTrue(
                tasks.refresh_opdag_user(self.user.id).startswith("again in")
            )
            later.assert_called_once()
            warmed.assert_not_called()
            # Ten minutes after the last change: made again
            cache.set(
                opdag_snapshot.CHANGED_KEY.format(user_id=self.user.id),
                time.time() - opdag_snapshot.CHANGE_DELAY,
            )
            tasks.refresh_opdag_user(self.user.id)
            warmed.assert_called_once_with([self.user.id])
        self.assertIsNone(
            cache.get(opdag_snapshot.QUEUED_KEY.format(user_id=self.user.id))
        )

    def test_opdag_says_when_the_suggestions_are_from(self):
        self.section("match")
        response = self.client.get(reverse("discover"))
        self.assertContains(response, 'id="opdag-snapshot"')

    def test_a_user_we_know_little_about_is_not_frozen(self):
        from app import opdag_snapshot

        new = make_user("new-one")
        with opdag_snapshot.FROZEN_CONTEXT():
            self.assertIsNone(opdag_snapshot.context(new, discover.build_context))
        self.assertFalse(opdag_snapshot.has_snapshot(new))

    def test_warmed_rows_show_without_work(self):
        from app import tasks, views_discover

        self.section("match")  # the catalog file is made on first use
        discover.forget_context(self.user)
        self.assertEqual(
            tasks.warm_discover([self.user.id]), len(views_discover.WARM_ORDER)
        )
        with (
            patch.object(discover_more, "best_match_cards") as made,
            patch.object(discover_more, "theme_rows") as themes,
        ):
            self.assertEqual(self.section("match").status_code, 200)
            self.assertEqual(self.section("themes").status_code, 200)
            self.assertEqual(self.section("preset", "?key=kort").status_code, 200)
        made.assert_not_called()
        themes.assert_not_called()

    def test_mood_search_falls_back_to_words(self):
        from users.models import SiloTitle

        SiloTitle.objects.filter(content_id="m6").update(
            overview="A boy and his dog go on a trip."
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        response = self.client.get(reverse("discover") + "?stemning=noget+med+hunde")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Simpel søgning")
        self.assertContains(response, "noget med hunde")
        shown = [c.title.content_id for c in response.context["cards"]]
        self.assertEqual(shown, ["m6"])
        more = self.client.get(
            reverse("discover_results") + "?stemning=noget+med+hunde"
        )
        self.assertEqual(more.status_code, 200)

    def test_tag_chips_use_their_rules_without_tags(self):
        response = self.client.get(reverse("discover"))
        self.assertContains(response, "vis=tag-uhygge")
        found = self.client.get(reverse("discover") + "?vis=tag-moerk")
        self.assertEqual(found.status_code, 200)
        self.assertGreater(found.context["total"], 0)
        self.assertContains(response, "vis=tag-kup")  # the themes line

    def test_every_tag_rule_runs(self):
        from integrations import tags

        for key in tags.CHIPS:
            with self.subTest(key):
                response = self.client.get(
                    reverse("discover_results") + f"?vis=tag-{key}",
                    HTTP_HX_REQUEST="true",
                )
                self.assertEqual(response.status_code, 200)

    def test_page_layout(self):
        response = self.client.get(reverse("discover"))
        for part in (
            "d-pick",
            "d-themes",
            "d-rated",
            "d-two",
            "key=kort",
            "key=boble",
            "Kort i aften",
            "Filtre",
        ):
            self.assertContains(response, part)
        self.assertNotContains(response, "d-taste")


class PageClaimsTests(DanishTestCase):
    """Each title shows in one row of Opdag."""

    def test_a_title_shown_in_one_row_is_left_out_of_the_next(self):
        from types import SimpleNamespace

        from integrations.tests.test_silo_user_features import (
            make_user,
        )

        user = make_user("claims")

        def cards(ids):
            return [SimpleNamespace(title=SimpleNamespace(content_id=i)) for i in ids]

        first = discover_more.claim(user, "match", cards([f"a{n}" for n in range(10)]))
        self.assertEqual(len(first), 10)
        second = discover_more.claim(
            user, "themes:0", cards(["a1", "a2", *[f"b{n}" for n in range(10)]])
        )
        self.assertNotIn("a1", [c.title.content_id for c in second])
        # A row loaded again keeps its own titles
        again = discover_more.claim(user, "match", cards([f"a{n}" for n in range(10)]))
        self.assertEqual(len(again), 10)
        # Too few left: some repeats stay at the end rather than an almost empty row
        short = discover_more.claim(user, "gems", cards([f"a{n}" for n in range(9)]))
        self.assertEqual(len(short), discover_more.CLAIM_MIN)


class MoodOrderTests(DanishTestCase):
    def test_known_titles_lift_and_short_films_give_way_unless_asked_for(self):
        from app import mood_search

        with patch.object(mood_search, "_vector", return_value=[0.1] * 4):
            usual = mood_search.plan("hyggelig julefilm")["order"]
            short = mood_search.plan("kort hyggelig julefilm")["order"]
        self.assertIn("t.vote_count", usual)
        self.assertIn(f"THEN {mood_search.SHORT_DROP}", usual)
        self.assertIn("t.vote_count", short)
        self.assertNotIn(f"THEN {mood_search.SHORT_DROP}", short)


class NameGenreTests(DanishTestCase):
    def test_a_name_claiming_a_genre_needs_the_rows_titles_to_have_it(self):
        from types import SimpleNamespace

        from app import discover_more

        def title(*genres):
            return SimpleNamespace(genres=list(genres), media_type="movie")

        crime = [title("Crime", "Drama")] * 6 + [title("Drama")] * 4
        dramas = [title("Drama")] * 8 + [title("Crime")] * 2
        self.assertTrue(discover_more.name_genres_hold("Mørke nordiske krimier", crime))
        self.assertFalse(
            discover_more.name_genres_hold("Mørke nordiske krimier", dramas)
        )
        self.assertTrue(
            discover_more.name_genres_hold("Stille familiedramaer", dramas)
        )  # claims no genre


def _title(cid, genres, votes):
    from types import SimpleNamespace

    return SimpleNamespace(content_id=cid, genres=genres, vote_count=votes)


class AlikeGateTests(SimpleTestCase):
    """ "Fordi du så": better-known titles lead less, and every title needs support."""

    def test_a_hit_counts_less_alike_to_a_small_seed(self):
        seed = _title("s", ["Comedy"], 3000)
        hit = _title("hit", ["Comedy"], 16000)
        small = _title("small", ["Comedy"], 2000)
        damped = discover_more._less_popular_lead(
            seed, [hit, small], {"hit": 1.0, "small": 1.0}
        )
        self.assertLess(damped["hit"], 0.8)
        self.assertEqual(damped["small"], 1.0)

    def test_a_title_needs_a_shared_genre_or_to_be_very_close(self):
        seed = _title("s", ["Comedy", "Drama"], 3000)
        same = _title("same", ["Drama"], 3000)
        other_far = _title("far", ["Animation", "Family"], 3000)
        other_close = _title("close", ["Animation"], 3000)
        weak = _title("weak", ["Drama"], 3000)
        closeness = {"same": 0.6, "far": 0.5, "close": 0.9, "weak": 0.2}
        kept = discover_more._with_evidence(
            seed, [same, other_far, other_close, weak], {**closeness, "top": 1.0}
        )
        self.assertEqual([t.content_id for t in kept], ["same", "close"])


class PageClaimTests(SimpleTestCase):
    """Theme rows leave out what a taste row above them already says."""

    def test_names_claim_their_tags(self):
        self.assertEqual(
            discover_more.claimed_tags(["Superheltefilm med humor"]), {"superhelte"}
        )
        self.assertIn("haevn", discover_more.claimed_tags(["Hævnende krigeres film"]))
        self.assertEqual(
            discover_more.claimed_tags(["Mere som Fargo og Rejseholdet"]), set()
        )

    def test_a_theme_is_avoided_only_when_all_its_tags_are_taken(self):
        avoid = frozenset({"superhelte", "krimi"})
        self.assertTrue(discover_more._avoided("superhelte", avoid))
        self.assertFalse(discover_more._avoided("true_crime", avoid))
        self.assertTrue(
            discover_more._avoided(f"{discover_more.MOOD_PREFIX}krimi", avoid)
        )
        self.assertFalse(discover_more._avoided("rummet", avoid))
        self.assertFalse(discover_more._avoided("superhelte", frozenset()))
