"""The taste model: similar titles, taste, ranking, rotation and the check."""

from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from app import discover, impressions, taste_model
from app.models import NotInterested
from app.tests import test_discover
from app.tests.danish import DanishTestCase
from integrations import catalog_build, catalog_store, silo_catalog
from integrations.tests.test_silo_user_features import add_movie, make_user

SILO_SIGNALS = (
    taste_model.silo_signals
)  # the real one: the tests' set-up patches it out


def title(content_id):
    return silo_catalog.get(content_id)


def watch_series(user, tmdb_id, episodes):
    """A finished, unrated series with this many episodes watched (no TMDB calls)."""
    from app.models import (
        TV,
        Episode,
        Item,
        MediaTypes,
        Season,
        Sources,
        Status,
    )

    def item(kind, **extra):
        return Item.objects.get_or_create(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=kind,
            **extra,
            defaults={"title": f"Titel {tmdb_id}", "image": "img"},
        )[0]

    tv = TV.objects.filter(
        user=user, item__media_id=tmdb_id, item__source=Sources.TMDB.value
    ).first()
    if tv is None:
        TV.objects.bulk_create(
            [
                TV(
                    item=item(MediaTypes.TV.value),
                    user=user,
                    status=Status.COMPLETED.value,
                )
            ]
        )
        tv = TV.objects.get(
            user=user, item__media_id=tmdb_id, item__source=Sources.TMDB.value
        )
    Season.objects.bulk_create(
        [
            Season(
                item=item(MediaTypes.SEASON.value, season_number=1),
                user=user,
                related_tv=tv,
                status=Status.COMPLETED.value,
            ),
        ]
    )
    season = Season.objects.get(related_tv=tv)
    Episode.objects.bulk_create(
        [
            Episode(
                item=item(MediaTypes.EPISODE.value, season_number=1, episode_number=n),
                related_season=season,
                end_date=timezone.now(),
            )
            for n in range(1, episodes + 1)
        ]
    )


def fit(user, content_id):
    ctx = discover.context(user)
    return discover.matches(ctx, [content_id])[content_id][2]


class TasteModelTests(DanishTestCase):
    """seed_titles: 40 titles; director A on every fourth, B on the rest;
    genres repeat every five; m1 and m2 are one film series; m5, m10 … are
    series. The user liked m1, m4 and m8 and disliked m12 (director A,
    thriller)."""

    def setUp(self):
        test_discover.DiscoverPageTests.setUp(self)

    def test_similar_titles_share_director_and_genre(self):
        found = taste_model.similar("m4", limit=5)
        self.assertEqual(found[0][0], "m24")  # same director and genre
        self.assertTrue(all(0 < score <= 1 for _cid, score in found))
        self.assertNotIn("m4", [cid for cid, _s in found])

    def _bare_titles(self):
        """Two titles not looked up on TMDB yet: genre and language only, no poster."""
        from users.models import SiloTitle

        for n in (41, 42):
            SiloTitle.objects.create(
                content_id=f"m{n}",
                media_type="movie",
                tmdb_id=str(n),
                title=f"Bar {n}",
                year=1964,
                genres=["Animation", "Family"],
                keywords=[],
                original_language="en",
                runtime=90,
                rating=10.0,
                content_rating="",
                overview="",
                added_at=timezone.now(),
                last_seen_at=timezone.now(),
                image="",
                backdrop="",
                vote_count=0,
                popularity=0,
                collection_id="",
                collection_name="",
                countries=[],
                directors=[],
                cast=[],
            )
        test_discover.SiloVisible.objects.filter(user=self.user).update(
            content_ids=[f"m{n}" for n in range(1, 43)],
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        silo_catalog._bump(
            silo_catalog.VISIBLE_VERSION_KEY.format(user_id=self.user.id)
        )
        discover.forget_context(self.user)

    def test_titles_not_looked_up_are_not_suggested(self):
        self._bare_titles()
        store = catalog_store.get()
        in_model = store.rows("SELECT in_model FROM c.titles WHERE content_id = 'm41'")[
            0
        ][0]
        self.assertFalse(in_model)  # nobody tracks it, nothing known
        ids = [t.content_id for t, _s in taste_model.ranked(self.user)]
        self.assertNotIn("m41", ids)
        for window in range(3):
            later = timezone.now() + timedelta(hours=8 * window)
            self.assertNotIn(
                "m42", taste_model.rotation(self.user, None, 20, now=later)
            )
        response = self.client.get(reverse("discover_section", args=["match"]))
        self.assertNotContains(response, "Bar 41")
        # A 10.0 from nobody is not a good rating
        self.assertLess(discover.quality(title("m41")), discover.quality(title("m24")))

    def test_danish_titles_need_fewer_votes(self):
        from users.models import SiloTitle

        for n, language in ((43, "da"), (44, "en")):
            SiloTitle.objects.create(
                content_id=f"m{n}",
                media_type="movie",
                tmdb_id=str(n),
                title=f"Dansk {n}",
                year=2020,
                genres=["Drama"],
                keywords=[],
                original_language=language,
                runtime=90,
                rating=7.0,
                content_rating="",
                overview="",
                added_at=timezone.now(),
                last_seen_at=timezone.now(),
                image="img",
                backdrop="",
                vote_count=12,
                popularity=1,
                collection_id="",
                collection_name="",
                countries=["DK"],
                directors=[],
                cast=[],
            )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        store = catalog_store.get()
        found = dict(
            store.rows(
                "SELECT content_id, suggestable FROM c.titles WHERE content_id IN ('m43', 'm44')"
            )
        )
        self.assertEqual(found, {"m43": True, "m44": False})
        self.assertTrue(taste_model.suggestable(title("m43")))
        self.assertFalse(taste_model.suggestable(title("m44")))

    def test_factual_series_with_few_votes_can_be_suggested(self):
        from users.models import SiloTitle

        # A documentary series with a handful of votes, a Danish one with one, a film with as few
        for cid, kind, language, votes in (
            ("s45", "tv", "en", 6),
            ("s46", "tv", "da", 1),
            ("m47", "movie", "en", 6),
            ("s48", "tv", "en", 3),
        ):
            SiloTitle.objects.create(
                content_id=cid,
                media_type=kind,
                tmdb_id=cid[1:],
                title=f"Few {cid}",
                year=2020,
                genres=["Documentary"],
                keywords=[],
                original_language=language,
                runtime=45,
                rating=7.0,
                content_rating="",
                overview="",
                added_at=timezone.now(),
                last_seen_at=timezone.now(),
                image="img",
                backdrop="",
                vote_count=votes,
                popularity=1,
                collection_id="",
                collection_name="",
                countries=["GB"],
                directors=[],
                cast=[],
            )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        store = catalog_store.get()
        found = dict(
            store.rows(
                "SELECT content_id, suggestable FROM c.titles WHERE content_id IN ('s45', 's46', 'm47', 's48')"
            )
        )
        self.assertEqual(found, {"s45": True, "s46": True, "m47": False, "s48": False})
        for cid, expected in found.items():
            self.assertEqual(taste_model.suggestable(title(cid)), expected)

    def test_thin_titles_do_not_match_on_genre_alone(self):
        self._bare_titles()
        store = catalog_store.get()
        damp = dict(
            store.rows(
                "SELECT t.content_id, v.damp FROM c.title_vectors v JOIN c.titles t USING (idx) "
                "WHERE t.content_id IN ('m24', 'm41')",
            ),
        )
        self.assertLess(damp["m41"], damp["m24"])
        self.assertLess(damp["m41"], 1)

    def test_more_like_this_works_for_a_title_the_model_lacks(self):
        self._bare_titles()
        found = [cid for cid, _s in taste_model.similar("m41", limit=5)]
        # Left out of the model itself, but its genres still find the animated family films
        self.assertIn(found[0], {f"m{n}" for n in range(4, 41, 5)})

    def test_series_are_fitted_to_the_series_someone_watches(self):
        """Films by director A, series by director B: their series taste leads for series."""
        from unittest import mock

        films = [(f"m{n}", 1.0) for n in (4, 8, 12, 16, 24, 28, 32, 36)]  # director A
        series = [(f"m{n}", 0.5) for n in (5, 10, 15, 25, 35)]  # director B, all drama

        def liked(_user, leave_out=frozenset(), *, with_dates=False):
            found = [e for e in films + series if e[0] not in leave_out]
            return (found, {}) if with_dates else found

        self.assertEqual(
            taste_model.build_taste(self.user).vector_tv, {}
        )  # films only: no series taste
        with mock.patch.object(taste_model, "signals", side_effect=liked):
            found = taste_model.build_taste(self.user)
            self.assertTrue(found.vector_tv)
            self.assertLess(
                found.vector_tv.get("d:500", 0), found.vector.get("d:500", 0)
            )
            discover.forget_context(self.user)
            ctx = discover.context(self.user)
            fitted = discover.matches(ctx, ["m30", "m40", "m24"])
            ctx.taste_tv = {}
            ctx.stamp = "whole-taste"
            whole = discover.matches(ctx, ["m30", "m40", "m24"])
        # The whole taste prefers director A's series, the series taste director B's
        self.assertGreater(whole["m40"][2], whole["m30"][2])
        self.assertGreater(fitted["m30"][2], fitted["m40"][2])
        # Films are fitted to the whole taste as before
        self.assertAlmostEqual(fitted["m24"][2], whole["m24"][2], places=4)

    def test_broad_terms_are_capped_in_a_taste(self):
        terms = {
            "g:comedy": 0.6,
            "g:drama": 0.6,
            "y:201": 0.4,
            "k:true crime": 0.3,
            "c:7": 0.17,
        }
        norm = sum(v * v for v in terms.values()) ** 0.5
        capped = taste_model.capped_broad({t: v / norm for t, v in terms.items()})
        broad = sum(v * v for t, v in capped.items() if t[:2] in ("g:", "y:"))
        self.assertAlmostEqual(broad, taste_model.BROAD_MAX, places=6)
        self.assertAlmostEqual(sum(v * v for v in capped.values()), 1.0, places=6)
        self.assertGreater(capped["k:true crime"], capped["g:comedy"])
        # Under the cap (or nothing else known): left as it is
        few = {"g:comedy": 0.3, "k:x": 0.954}
        self.assertEqual(taste_model.capped_broad(few), few)
        self.assertEqual(taste_model.capped_broad({"g:comedy": 1.0}), {"g:comedy": 1.0})

    def test_a_series_genre_named_as_two_counts_as_both(self):
        from users.models import SiloTitle

        SiloTitle.objects.create(
            content_id="s50",
            media_type="tv",
            tmdb_id="50",
            title="Eventyrserie",
            year=2020,
            genres=["Action & Adventure", "Sci-Fi & Fantasy"],
            keywords=[],
            original_language="en",
            runtime=45,
            rating=7.0,
            content_rating="",
            overview="",
            added_at=timezone.now(),
            last_seen_at=timezone.now(),
            image="img",
            backdrop="",
            vote_count=300,
            popularity=1,
            collection_id="",
            collection_name="",
            countries=["US"],
            directors=[],
            cast=[],
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        store = catalog_store.get()
        keys = {
            r[0]
            for r in store.rows(
                "SELECT g.key FROM c.title_genres g JOIN c.titles t USING (idx) WHERE t.content_id = 's50'"
            )
        }
        self.assertEqual(keys, {"action", "adventure", "scifi", "fantasy"})
        self.assertEqual(
            discover.genre_keys(title("s50")),
            {"action", "adventure", "scifi", "fantasy"},
        )
        parts = {
            r[0]
            for r in store.rows(
                "SELECT DISTINCT p FROM (SELECT unnest(flatten(list_transform(genres, lambda x: "
                + catalog_build._genre_parts_sql()
                + "))) AS p FROM c.titles WHERE content_id = 's50')"
            )
        }
        self.assertEqual(parts, {"action", "adventure", "science fiction", "fantasy"})

    def test_film_series_parts_are_close(self):
        alike = taste_model.similarities(["m1"], ["m2", "m6"])
        self.assertGreater(alike[("m1", "m2")], alike.get(("m1", "m6"), 0))

    def test_rare_parts_weigh_more_than_common_ones(self):
        self.assertGreater(
            taste_model.rarity("g:horror"), taste_model.rarity("d:500")
        )  # 8 titles against 10
        self.assertIsNone(taste_model.rarity("l:en"))  # most titles: says nothing
        self.assertIsNone(taste_model.rarity("k:christmas"))  # one title: links nothing

    def test_catalog_file_is_rebuilt_when_the_catalog_changes(self):
        first = catalog_store.get()
        self.assertIs(catalog_store.get(), first)
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        newer = catalog_store.get()
        self.assertNotEqual(newer.name, first.name)
        self.assertEqual(taste_model.info()["titles"], 40)

    def test_a_broken_catalog_is_opened_again(self):
        first = catalog_store.get()
        first.broken = True
        again = catalog_store.get()
        self.assertIsNot(again, first)
        self.assertFalse(again.broken)
        self.assertEqual(again.rows("SELECT count(*) FROM c.titles")[0][0], 40)

    def test_a_broken_catalog_takes_no_more_queries(self):
        # Threads still holding the old store must not query it: DuckDB crashed the process doing so
        first = catalog_store.get()
        first.broken = True
        with self.assertRaises(catalog_store.Busy):
            first.rows("SELECT count(*) FROM c.titles")

    def test_likes_pull_and_dislikes_push(self):
        # m24: director A, like m4 (liked). m32: director A, thriller like m12 (disliked)
        self.assertGreater(fit(self.user, "m24"), fit(self.user, "m32"))

    def test_not_interested_pushes_hard(self):
        from app import not_interested

        before = fit(self.user, "m29")
        with patch("app.tasks.not_interested_to_silo.delay"):
            not_interested.mark(self.user, "movie", "9", "Titel 9")
        discover.forget_context(self.user)
        self.assertLess(fit(self.user, "m29"), before)

    def test_reason_names_a_liked_title(self):
        seeds = taste_model.taste(self.user).seeds
        self.assertIn("m4", [cid for cid, _w in seeds])
        self.assertNotIn("m12", [cid for cid, _w in seeds])
        like = taste_model.reason(seeds, "m24")
        self.assertIsNotNone(like)
        self.assertIn(like.content_id, {"m4", "m8", "m1"})

    def test_ranked_leaves_out_seen_and_blocked(self):
        NotInterested.objects.create(
            user=self.user, media_type="movie", tmdb_id="16", title="Titel 16"
        )
        ids = [t.content_id for t, _s in taste_model.ranked(self.user)]
        for gone in ("m4", "m8", "m12", "m1", "m16"):
            self.assertNotIn(gone, ids)
        scores = [s for _t, s in taste_model.ranked(self.user)]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_ranked_film_series_starts_from_first_unseen_part(self):
        other = make_user("ny")
        test_discover.SiloVisible.objects.update_or_create(
            user=other,
            defaults={"content_ids": [f"m{n}" for n in range(1, 41)]},
        )
        silo_catalog._bump(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=other.id))
        ids = [t.content_id for t, _s in taste_model.ranked(other)]
        self.assertIn("m1", ids)
        self.assertNotIn("m2", ids)  # part two waits until part one is seen
        # The user has seen part one: part two is next
        ids = [t.content_id for t, _s in taste_model.ranked(self.user)]
        self.assertIn("m2", ids)

    def test_ranked_by_type(self):
        found = taste_model.ranked(self.user, "tv")
        self.assertTrue(found)
        for entry, _s in found:
            self.assertEqual(entry.media_type, "tv")

    def test_diversify_mixes_directors(self):
        entries = taste_model.ranked(self.user, "movie")
        # Equal scores: only alikeness decides, so the second pick is by the other director
        picked = taste_model.diversify([(t, 0.5) for t, _s in entries], 2)
        self.assertEqual(len({t.directors[0][0] for t, _s in picked}), 2)

    def test_diversify_keeps_to_the_users_mix(self):
        entries = [
            (t, 0.9 - n * 0.001)
            for n, (t, _s) in enumerate(taste_model.ranked(self.user, "movie"))
        ]
        first = discover.genre_keys(entries[0][0])
        heavy = min(first)
        heavy_first = [
            (t, 0.9 if heavy in discover.genre_keys(t) else 0.75) for t, _s in entries
        ]
        target = {"genres": {heavy: 0.2, "other": 0.8}}
        plain = taste_model.diversify(heavy_first, 8, spread=0.95)
        mixed = taste_model.diversify(heavy_first, 8, spread=0.95, target=target)

        def share(picked):
            return sum(heavy in discover.genre_keys(t) for t, _s in picked) / len(
                picked
            )

        self.assertLess(share(mixed), share(plain))

    def test_the_mix_leans_on_what_they_liked_lately(self):
        from types import SimpleNamespace

        old_taste = SimpleNamespace(
            genres={"drama": 1.0, "comedy": 0.1}, genres_recent={}, media_share={}
        )
        self.assertGreater(taste_model.mix(old_taste)["genres"]["drama"], 0.9)
        lately_comedy = SimpleNamespace(
            genres={"drama": 1.0, "comedy": 0.1},
            genres_recent={"comedy": 4.0},
            media_share={},
        )
        genres = taste_model.mix(lately_comedy)["genres"]
        self.assertGreater(genres["comedy"], 0.5)
        self.assertAlmostEqual(sum(genres.values()), 1.0)
        a_little = SimpleNamespace(
            genres={"drama": 1.0}, genres_recent={"comedy": 1.0}, media_share={}
        )
        self.assertEqual(
            taste_model.mix(a_little)["genres"], {"drama": 1.0}
        )  # too little lately to count

    def test_rotation_is_stable_in_a_window_and_new_in_the_next(self):
        now = timezone.now()
        first = taste_model.rotation(self.user, None, 20, now=now)
        self.assertEqual(first, taste_model.rotation(self.user, None, 20, now=now))
        self.assertEqual(len(first), len(set(first)))
        later = now + timedelta(hours=taste_model.ROTATION_HOURS)
        second = taste_model.rotation(self.user, None, 20, previous=first, now=later)
        self.assertTrue(second)
        # The very best stay; the rest of the head is new this window
        self.assertEqual(
            second[: taste_model.BEST_KEPT], first[: taste_model.BEST_KEPT]
        )
        # (The test catalog is smaller than a row: every title shows both hours)
        for gone in ("m4", "m8", "m12", "m1"):
            self.assertNotIn(gone, first + second)

    def test_rotation_keeps_its_pool_when_other_rows_take_the_best(self):
        best = [t.content_id for t, _s in taste_model.ranked(self.user, None, limit=3)]
        with patch.object(taste_model, "POOL", 3):
            found = taste_model.rotation(self.user, None, 20, skip=best)
        self.assertTrue(found)
        self.assertFalse(set(found) & set(best))

    def test_rotation_only_of_the_asked_type(self):
        found = taste_model.rotation(self.user, "movie", 20)
        self.assertTrue(found)
        for content_id in found:
            self.assertEqual(title(content_id).media_type, "movie")

    def test_card_says_because_you_liked(self):
        ctx = discover.context(self.user)
        card = discover.card(title("m24"), ctx)
        card.match, card.because_done = 90, False
        self.assertIsNotNone(card.because)
        card.match, card.because_done, card.because_found = 10, False, None
        self.assertIsNone(card.because)

    def test_cards_work_out_reasons_together(self):
        ctx = discover.context(self.user)
        with patch("app.taste_model.reason") as one_by_one:
            found = discover.cards([title("m24"), title("m28")], ctx)
            for card in found:
                _ = card.because
        one_by_one.assert_not_called()

    def _link(self, source, targets):
        from users.models import SiloTitle

        SiloTitle.objects.filter(content_id=source).update(
            recommends=[f"movie:{t}" for t in targets]
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        discover.forget_context(self.user)
        taste_model.forget_taste(self.user)

    def test_tmdb_links_from_liked_titles_lift_a_match(self):
        before = discover.matches(discover.context(self.user), ["m21"])["m21"][0]
        alike_before = dict(taste_model.similar("m4", limit=40)).get("m21", 0)
        self._link("m4", [21, 22])  # people who liked m4 (liked here) also liked m21
        store = catalog_store.get()
        links = store.rows("SELECT count(*) FROM c.links")[0][0]
        self.assertGreaterEqual(links, 2)
        after = discover.matches(discover.context(self.user), ["m21"])["m21"][0]
        self.assertGreater(after, before)
        self.assertIn("m21", [cid for cid, _s in taste_model.linked("m4")])
        self.assertGreater(
            dict(taste_model.similar("m4", limit=40))["m21"], alike_before
        )
        from app import discover_more

        why = discover_more.why(self.user, title("m21"))
        self.assertEqual(why["also"].content_id, "m4")
        response = self.client.get(reverse("discover_why") + "?id=m21")
        self.assertContains(response, "kunne også lide den")

    def test_tmdb_links_from_disliked_titles_lower_a_match(self):
        before = discover.matches(discover.context(self.user), ["m23"])["m23"][0]
        self._link("m12", [23])  # m12 was disliked
        after = discover.matches(discover.context(self.user), ["m23"])["m23"][0]
        self.assertLess(after, before)

    def test_binge_counts_more_and_an_early_drop_is_a_no(self):
        from app.models import Status

        now = timezone.now()
        binge = (10, 2.0, now)
        slow = (10, 90.0, now)
        self.assertGreater(
            taste_model.series_weight(Status.COMPLETED.value, 0.45, binge),
            taste_model.series_weight(Status.COMPLETED.value, 0.45, slow),
        )
        self.assertEqual(
            taste_model.series_weight(Status.DROPPED.value, -0.6, (2, 0.0, now)),
            taste_model.EARLY_DROP_WEIGHT,
        )
        stalled = (1, 0.0, now - timedelta(days=60))
        self.assertLess(
            taste_model.series_weight(Status.IN_PROGRESS.value, 0.3, stalled), 0
        )
        self.assertGreater(
            taste_model.series_weight(Status.IN_PROGRESS.value, 0.3, (1, 0.0, now)), 0
        )

    def test_a_pilot_and_nothing_since_is_a_clearer_no(self):
        from app.models import Status

        now = timezone.now()
        pilot = taste_model.series_weight(
            Status.IN_PROGRESS.value, 0.3, (1, 0.0, now - timedelta(days=35))
        )
        two = taste_model.series_weight(
            Status.IN_PROGRESS.value, 0.3, (2, 1.0, now - timedelta(days=35))
        )
        self.assertEqual(pilot, taste_model.PILOT_WEIGHT)
        self.assertGreater(two, 0)  # two episodes a month ago: not given up yet
        self.assertEqual(
            taste_model.series_weight(
                Status.IN_PROGRESS.value, 0.3, (2, 1.0, now - timedelta(days=60))
            ),
            taste_model.STALLED_WEIGHT,
        )

    def test_a_film_stopped_early_is_a_no(self):
        weight = taste_model.stopped_weight
        self.assertEqual(
            weight(600, 6000, 10), taste_model.EARLY_STOP_WEIGHT
        )  # 10 %, a week and more
        self.assertEqual(weight(600, 6000, 3), 0.0)  # may still go on
        self.assertEqual(
            weight(2400, 6000, 30), taste_model.LEFT_WEIGHT
        )  # 40 %, three weeks
        self.assertEqual(weight(2400, 6000, 10), 0.0)
        self.assertEqual(weight(60, 6000, 90), 0.0)  # a look only
        self.assertEqual(weight(5400, 6000, 90), 0.0)  # near the end: perhaps finished
        self.assertEqual(weight(600, 0, 90), 0.0)

    def test_silo_progress_of_films_only(self):
        from integrations import silo

        old = (timezone.now() - timedelta(days=30)).isoformat()
        film = taste_model.silo_catalog.lookup_many([("movie", "23")])[("movie", "23")]
        client = Mock()
        client.get.side_effect = lambda path, **_p: (
            {"items": []}
            if path == "/favorites"
            else {
                "items": [
                    {
                        "media_item_id": film.content_id,
                        "position_seconds": 300,
                        "duration_seconds": 6000,
                        "updated_at": old,
                    },
                    {
                        "media_item_id": "episode-9",
                        "position_seconds": 300,
                        "duration_seconds": 2400,
                        "updated_at": old,
                    },
                ]
            }
        )
        cache.delete(f"taste-silo-signals-2:{self.user.id}")
        with patch.object(silo, "client_for", return_value=client):
            found = SILO_SIGNALS(self.user)
        self.assertEqual(found, {film.content_id: taste_model.EARLY_STOP_WEIGHT})

    def test_a_film_left_in_progress_long_ago_is_no_like(self):
        from app.models import Movie, Status

        add_movie(self.user, media_id="27", title="Titel 27")
        movie = Movie.objects.get(user=self.user, item__media_id="27")
        film = taste_model.silo_catalog.lookup_many([("movie", "27")])[("movie", "27")]
        Movie.objects.filter(pk=movie.pk).update(
            status=Status.IN_PROGRESS.value,
            score=None,
            start_date=timezone.now() - timedelta(days=5),
        )
        with patch("app.taste_model.silo_signals", return_value={}):
            fresh = dict(taste_model.signals(self.user)).get(film.content_id)
            Movie.objects.filter(pk=movie.pk).update(
                start_date=timezone.now() - timedelta(days=90)
            )
            old = dict(taste_model.signals(self.user)).get(film.content_id)
        self.assertGreater(fresh or 0, 0)
        self.assertIsNone(old)  # a weight of nought is left out

    def test_plot_vectors_reach_the_catalog_and_the_match(self):
        import duckdb
        import numpy as np

        from integrations import plots

        rng = np.random.default_rng(3)
        crime, family = rng.normal(size=128), rng.normal(size=128)
        path = plots.vectors_file()
        path.unlink(missing_ok=True)
        con = duckdb.connect(str(path))
        con.execute("CREATE TABLE plots (content_id VARCHAR, v FLOAT[128])")
        for n in range(1, 41):
            # The liked m4 and m8 and the unseen m21 share a plot; the rest another
            base = crime if n in (4, 8, 21) else family
            v = base + 0.2 * rng.normal(size=128)
            con.execute(
                "INSERT INTO plots VALUES (?, ?)",
                [f"m{n}", (v / np.linalg.norm(v)).tolist()],
            )
        con.close()
        try:
            silo_catalog._bump(silo_catalog.VERSION_KEY)
            discover.forget_context(self.user)
            taste_model.forget_taste(self.user)
            catalog_store.request_build()
            self.assertEqual(catalog_store.info()["plots"], 40)
            ctx = discover.context(self.user)
            self.assertTrue(ctx.plot.get("pos"))
            store, table = discover.scores(ctx)
            plot = dict(
                store.rows(
                    f"SELECT t.content_id, s.plot FROM {table} s JOIN c.titles t USING (idx)"
                )
            )
            self.assertGreater(plot["m21"], plot["m22"])
            self.assertEqual(
                taste_model.plot_similar("m4", 2)[0][0] in {"m8", "m21"}, True
            )
        finally:
            path.unlink(missing_ok=True)

    def test_taste_groups_and_their_rows(self):
        import duckdb
        import numpy as np

        from app import discover_more
        from integrations import plots

        rng = np.random.default_rng(7)
        crime, family = rng.normal(size=128), rng.normal(size=128)
        path = plots.vectors_file()
        path.unlink(missing_ok=True)
        con = duckdb.connect(str(path))
        con.execute("CREATE TABLE plots (content_id VARCHAR, v FLOAT[128])")
        for n in range(1, 41):
            v = (crime if n % 2 == 0 else family) + 0.2 * rng.normal(size=128)
            con.execute(
                "INSERT INTO plots VALUES (?, ?)",
                [f"m{n}", (v / np.linalg.norm(v)).tolist()],
            )
        con.close()
        try:
            silo_catalog._bump(silo_catalog.VERSION_KEY)
            discover.forget_context(self.user)
            taste_model.forget_taste(self.user)
            from users.models import SiloTitle

            # Sport (TMDB's keyword and Trakt's genre) on half the liked crime titles and a few unseen ones
            sporty = ["m2", "m4", "m6", "m16", "m24", "m32"]
            SiloTitle.objects.filter(content_id__in=sporty).update(
                keywords=["boxing"], trakt_genres=["sports"]
            )
            catalog_store.request_build()
            # Liked: six crime plots (even) and six family ones (odd), the crime ones more
            liked = [(f"m{n}", 0.9 if n % 2 == 0 else 0.5) for n in range(1, 13)]
            fake = taste_model.Taste(vector={}, seeds=[], strength=1.0, signals=liked)
            with patch.object(taste_model, "taste", return_value=fake):
                groups = taste_model.interests(self.user)
            self.assertEqual(len(groups), 2)
            self.assertEqual(
                {int(c[1:]) % 2 for c in groups[0]["members"]}, {0}
            )  # the bigger group first
            self.assertEqual({int(c[1:]) % 2 for c in groups[1]["members"]}, {1})
            self.assertEqual(set(groups[0]["typical"]), set(groups[0]["members"]))
            # Til dig's hourly top set would take titles from this small catalog at some hours
            with (
                patch.object(taste_model, "interests", return_value=groups),
                patch.object(discover_more, "_top_ids", return_value=[]),
            ):
                rows = discover_more.taste_rows(self.user, size=10)
            self.assertTrue(rows)
            seen = discover.context(self.user).seen
            for row, parity in zip(rows, (0, 1), strict=False):
                ids = [card.title.content_id for card in row["cards"]]
                self.assertTrue(ids)
                self.assertEqual(
                    {int(c[1:]) % 2 for c in ids}, {parity}
                )  # about what the group is about
                self.assertFalse(
                    {
                        (card.title.media_type, card.title.tmdb_id)
                        for card in row["cards"]
                    }
                    & seen
                )
                self.assertTrue(
                    row["heading"].startswith("Mere som ")
                )  # no AI name written yet
            from app import ai_text

            with (
                patch.object(taste_model, "interests", return_value=groups),
                patch.object(
                    ai_text, "taste_name", return_value="Mørke nordiske fortællinger"
                ),
                patch.object(discover_more, "_top_ids", return_value=[]),
            ):
                named = discover_more.taste_rows(self.user, size=10)
            self.assertEqual(named[0]["heading"], "Mørke nordiske fortællinger")
            # A name claiming a theme the row lacks ("…med julestemning" over plain romances)
            with (
                patch.object(taste_model, "interests", return_value=groups),
                patch.object(
                    ai_text,
                    "taste_name",
                    return_value="Romantiske komedier med julestemning",
                ),
                patch.object(discover_more, "_top_ids", return_value=[]),
            ):
                plain = discover_more.taste_rows(self.user, size=10)
            self.assertTrue(
                plain[0]["heading"].startswith("Mere som ")
            )  # no Christmas titles here: name dropped
            # ...but with enough titles that have it, the row is narrowed to them and keeps the name
            fourth = (
                "regexp_matches(t.content_id, '^m[0-9]+$') AND CAST(substr(t.content_id, 2) AS INT) % 4 = 0",
                {},
            )
            with (
                patch.object(taste_model, "interests", return_value=groups),
                patch.object(ai_text, "taste_name", return_value="Julede fortællinger"),
                patch.object(discover_more, "_name_theme", return_value=fourth),
                patch.object(discover_more, "NAME_THEME_SHARE", 0.9),
                patch.object(discover_more, "_top_ids", return_value=[]),
            ):
                themed = discover_more.taste_rows(self.user, size=10)
            self.assertEqual(themed[0]["heading"], "Julede fortællinger")
            ids = [int(card.title.content_id[1:]) for card in themed[0]["cards"]]
            self.assertGreaterEqual(len(ids), discover_more.THEME_MIN)
            self.assertEqual({n % 4 for n in ids}, {0})
            # The crime group's tag: its row lifts the unseen titles that have it
            self.assertEqual(
                discover_more.group_tags(groups[0]["members"]), {"sport": 0.5}
            )
            self.assertEqual(discover_more.group_tags(groups[1]["members"]), {})
            with (
                patch.object(taste_model, "interests", return_value=groups),
                patch.object(discover_more, "GROUP_TAG_BONUS", 100.0),
                patch.object(discover_more, "_top_ids", return_value=[]),
                patch.object(
                    impressions, "reorder", side_effect=lambda _u, found: found
                ),
            ):
                lifted = discover_more.taste_rows(self.user, size=10)
            self.assertEqual(
                {c.title.content_id for c in lifted[0]["cards"][:3]},
                {"m16", "m24", "m32"},
            )
            self.assertTrue(discover_more._name_theme("Hyggelige julefilm"))
            self.assertIsNone(discover_more._name_theme("Mørke nordiske fortællinger"))
            # Nearly all of them alike: one group that is the whole taste (Til dig has it), so none
            mostly = [(f"m{n}", 0.9) for n in range(2, 24, 2)] + [("m1", 0.5)]
            with patch.object(
                taste_model,
                "taste",
                return_value=taste_model.Taste({}, [], 1.0, mostly),
            ):
                self.assertEqual(taste_model.interests(self.user), [])
                self.assertEqual(len(taste_model.interests(self.user, every=True)), 1)
            # Fewer than ten liked titles with a plot: no groups
            with patch.object(
                taste_model,
                "taste",
                return_value=taste_model.Taste({}, [], 1.0, liked[:8]),
            ):
                self.assertEqual(taste_model.interests(self.user), [])
        finally:
            path.unlink(missing_ok=True)

    def test_mood_search_and_tags_read_the_plots(self):
        import duckdb
        import numpy as np

        from app import mood_search
        from integrations import plots, tags, workers_ai

        rng = np.random.default_rng(5)
        dogs, other = rng.normal(size=128), rng.normal(size=128)
        path = plots.vectors_file()
        path.unlink(missing_ok=True)
        tags.vectors_file().unlink(missing_ok=True)
        con = duckdb.connect(str(path))
        con.execute("CREATE TABLE plots (content_id VARCHAR, v FLOAT[128])")
        for n in range(1, 41):
            v = (dogs if n in (21, 22) else other) + 0.3 * rng.normal(size=128)
            con.execute(
                "INSERT INTO plots VALUES (?, ?)",
                [f"m{n}", (v / np.linalg.norm(v)).tolist()],
            )
        # The shortening: the first 128 of the model's 1024 numbers, as they are
        components = np.zeros((1024, 128), dtype=np.float32)
        components[:128] = np.eye(128)
        con.execute("CREATE TABLE shorten (fitted INTEGER, mean BLOB, components BLOB)")
        con.execute(
            "INSERT INTO shorten VALUES (40, ?, ?)",
            [np.zeros(1024, dtype=np.float32).tobytes(), components.tobytes()],
        )
        con.close()
        full, elsewhere = np.zeros(1024), np.zeros(1024)
        full[:128], elsewhere[:128] = dogs, other
        try:
            with (
                patch.dict("os.environ", {"WORKER_ID": "a", "WORKER_API": "t"}),
                patch.object(
                    workers_ai,
                    "embed_many",
                    side_effect=lambda texts: [
                        full.tolist()
                        if t == tags.TAGS["dyr"]["text"]
                        else elsewhere.tolist()
                        for t in texts
                    ],
                ),
                patch.object(workers_ai, "embed_query", return_value=full.tolist()),
            ):
                silo_catalog._bump(silo_catalog.VERSION_KEY)
                catalog_store.request_build()
                self.assertGreater(catalog_store.info()["tags"], 0)
                plan = mood_search.plan("noget med hunde")
                self.assertFalse(plan["simple"])
                shown, _total = discover.results(
                    self.user, discover.Filters(mood="noget med hunde")
                )
                self.assertEqual(shown[0].title.content_id in {"m21", "m22"}, True)
            found, total = discover.results(
                self.user, discover.Filters(preset="tag-dyr")
            )
            self.assertEqual(
                {c.title.content_id for c in found} <= {"m21", "m22"}, True
            )
            self.assertGreater(total, 0)
        finally:
            path.unlink(missing_ok=True)
            tags.vectors_file().unlink(missing_ok=True)

    def test_title_pages_use_the_nightly_plot_neighbours_and_compare_new_titles_live(
        self,
    ):
        import duckdb
        import numpy as np

        from integrations import plots

        rng = np.random.default_rng(7)
        path = plots.vectors_file()
        con = duckdb.connect(str(path))
        con.execute("CREATE TABLE plots (content_id VARCHAR, v FLOAT[128])")
        for n in range(1, 41):
            v = rng.normal(size=128)
            con.execute(
                "INSERT INTO plots VALUES (?, ?)",
                [f"m{n}", (v / np.linalg.norm(v)).tolist()],
            )
        components = np.zeros((1024, 128), dtype=np.float32)
        components[:128] = np.eye(128)
        con.execute("CREATE TABLE shorten (fitted INTEGER, mean BLOB, components BLOB)")
        con.execute(
            "INSERT INTO shorten VALUES (40, ?, ?)",
            [np.zeros(1024, dtype=np.float32).tobytes(), components.tobytes()],
        )
        con.close()
        try:
            made = plots.make_neighbours()
            self.assertEqual(made["titles"], 40)
            # m2 came after last night's list: it is not in it
            near = duckdb.connect(str(plots.neighbours_file()))
            near.execute("DELETE FROM neighbours WHERE content_id = 'm2'")
            near.execute(
                "UPDATE neighbours SET a = 0.99 WHERE content_id = 'm1' AND other_id = 'm9'"
            )
            near.close()
            silo_catalog._bump(silo_catalog.VERSION_KEY)
            catalog_store.request_build()
            store = catalog_store.get()
            sql = (
                discover.ALIKE_SQL
                + " SELECT t.content_id, p.a FROM plot p JOIN c.titles t USING (idx) ORDER BY p.a DESC"
            )
            listed = store.rows(sql, {"mkey": "movie:1", "user_id": self.user.id})
            self.assertEqual(listed[0][0], "m9")
            self.assertAlmostEqual(listed[0][1], 0.99, places=3)
            live = store.rows(sql, {"mkey": "movie:2", "user_id": self.user.id})
            self.assertGreater(len(live), 0)
            self.assertNotIn("m2", [cid for cid, _a in live])
        finally:
            path.unlink(missing_ok=True)
            plots.neighbours_file().unlink(missing_ok=True)

    def test_after_a_finished_series_comes_its_own_row(self):
        from app import discover_more
        from integrations import silo_collections

        self.assertIsNone(discover_more.after_row(self.user))
        watch_series(self.user, "5", 8)
        discover.forget_context(self.user)
        row = discover_more.after_row(self.user)
        self.assertEqual(row["seed"].content_id, "m5")
        ids = [c.title.content_id for c in row["cards"]]
        self.assertNotIn("m5", ids)
        name, silo_ids = silo_collections.wanted(self.user, "after")
        self.assertIn(title("m5").title, name)
        self.assertEqual(silo_ids, ids)
        # Weeks later the row is gone
        later = timezone.now() + timedelta(days=discover_more.AFTER_DAYS + 1)
        self.assertIsNone(discover_more.just_finished(self.user, now=later))

    def test_the_moment_nudges_rows(self):
        import datetime

        tz = timezone.get_current_timezone()
        friday = datetime.datetime(2026, 6, 5, 20, tzinfo=tz)
        tuesday = datetime.datetime(2026, 6, 9, 21, tzinfo=tz)
        december = datetime.datetime(2026, 12, 8, 12, tzinfo=tz)
        sunday_noon = datetime.datetime(2026, 6, 7, 12, tzinfo=tz)
        self.assertEqual(discover.moment(now=friday)[2], "friday")
        self.assertEqual(discover.moment(now=tuesday)[2], "weeknight")
        self.assertEqual(discover.moment(now=december)[2], "christmas")
        self.assertEqual(discover.moment(now=sunday_noon)[2], "weekend")
        saturday = datetime.datetime(2026, 6, 6, 20, tzinfo=tz)
        self.assertEqual(discover.moment(now=saturday)[2], "weekend")
        late = datetime.datetime(2026, 6, 10, 0, 30, tzinfo=tz)
        self.assertEqual(discover.moment(now=late)[2], "late")
        monday_morning = datetime.datetime(2026, 6, 8, 10, tzinfo=tz)
        self.assertEqual(discover.moment(now=monday_morning), ("0", {}, ""))
        for when in (friday, saturday, late):
            sql, params, _label = discover.moment(now=when)
            catalog_store.get().rows(f"SELECT {sql} FROM c.titles t LIMIT 1", params)
        sql, params, _label = discover.moment(now=tuesday)
        store = catalog_store.get()
        short = store.rows(
            f"SELECT {sql} FROM c.titles t WHERE t.content_id = 'm1'", params
        )[0][0]
        self.assertGreaterEqual(short, 0)

    def test_plot_interests_are_a_few_centres(self):
        import numpy as np

        rng = np.random.default_rng(1)
        a, b = rng.normal(size=128), rng.normal(size=128)
        vectors = {}
        for n in range(12):
            base = a if n < 6 else b
            v = base + 0.1 * rng.normal(size=128)
            vectors[f"x{n}"] = (v / np.linalg.norm(v)).astype(np.float32)
        vectors["bad1"] = vectors["bad2"] = (-a / np.linalg.norm(a)).astype(np.float32)
        found = [(f"x{n}", 1.0) for n in range(12)] + [("bad1", -1.0), ("bad2", -1.0)]
        with patch("app.taste_model.plot_vectors", return_value=vectors):
            plot = taste_model.plot_taste(found)
        self.assertEqual(len(plot["pos"]), 3)
        centres = np.array(plot["pos"])
        # Both groups have a centre of their own, not one average of the two
        self.assertGreater((centres @ (a / np.linalg.norm(a))).max(), 0.9)
        self.assertGreater((centres @ (b / np.linalg.norm(b))).max(), 0.9)
        self.assertEqual(len(plot["neg"]), 1)

    def test_scores_have_popularity_and_a_place_among_the_users_titles(self):
        from app import discover

        ctx = discover.context(self.user)
        store, table = discover.scores(ctx)
        rows = store.rows(f"SELECT pop, pct, seen FROM {table}")
        self.assertTrue(all(0 <= pop <= 1 for pop, _pct, _seen in rows))
        places = [pct for _pop, pct, seen in rows if pct is not None]
        self.assertTrue(places)
        self.assertTrue(all(0 <= p <= 100 for p in places))
        self.assertTrue(all(pct is None for _pop, pct, seen in rows if seen))

    def test_a_new_user_leans_on_popularity(self):
        from app import discover

        self.assertAlmostEqual(discover.pop_share(0, 0.03), discover.POP_LIGHT)
        self.assertAlmostEqual(discover.pop_share(discover.TRUST_AT, 0.03), 0.03)
        self.assertGreater(discover.pop_share(5, 0.03), discover.pop_share(50, 0.03))

    def test_what_was_liked_lately_gets_a_profile_of_its_own(self):
        import datetime

        now = timezone.now()
        found = [("old", 1.0), ("new", 0.8), ("disliked", -1.0), ("new2", 0.5)]
        latest = {
            "old": now - datetime.timedelta(days=400),
            "new": now - datetime.timedelta(days=3),
            "disliked": now,
            "new2": (now - datetime.timedelta(days=30)).date(),
        }
        self.assertEqual(
            [cid for cid, _w in taste_model._recent(found, latest)], ["new", "new2"]
        )
        mixed = taste_model._mixed({"a": 1.0}, {"b": 1.0}, 0.3)
        self.assertGreater(mixed["a"], mixed["b"])
        self.assertAlmostEqual(sum(v * v for v in mixed.values()), 1.0)

    def test_the_newest_liked_titles_lead_the_links(self):
        import datetime

        now = timezone.now()
        found = [("old", 1.0), ("new", 0.5), ("newer", 0.5), ("disliked", -1.0)]
        latest = {
            "old": now - datetime.timedelta(days=400),
            "new": now - datetime.timedelta(days=5),
            "newer": now - datetime.timedelta(days=1),
            "disliked": now,
        }
        lifted, session = taste_model._session(found, latest)
        self.assertEqual(session, ["newer", "new"])
        weights = dict(lifted)
        self.assertAlmostEqual(weights["newer"], 0.5 * (1 + taste_model.SESSION_LIFT))
        self.assertAlmostEqual(
            weights["new"],
            0.5 * (1 + taste_model.SESSION_LIFT * taste_model.SESSION_DECAY),
        )
        self.assertEqual(weights["old"], 1.0)
        self.assertEqual(weights["disliked"], -1.0)  # a dislike is never lifted

    def test_the_blend_is_learned_from_what_was_hidden(self):
        import numpy as np

        rng = np.random.default_rng(1)
        checked = []
        for _user in range(3):
            n = 2000
            q = rng.random(n)
            parts = [
                q,
                rng.uniform(-1, 1, n),
                rng.uniform(-1, 1, n),
                np.ones(n),
                rng.uniform(-1, 1, n),
                rng.random(n),
                rng.uniform(-1, 1, n),
                np.zeros(n),
                np.zeros(n),
                rng.random(n),
                np.zeros(n),
                rng.uniform(-1, 1, n),
                rng.random(n),
                rng.uniform(-1, 1, n),
                np.ones(n),
            ]
            # The hidden titles are the best rated: quality should come out on top
            mask = q > np.quantile(q, 0.99)
            checked.append((parts, mask, True, n, 500))
        learned = taste_model.learn_blend(checked)
        self.assertIsNotNone(learned)
        hard = taste_model.learn_blend(
            checked, current=taste_model.BLEND_DEFAULT
        )  # against the current top
        pairs = taste_model.learn_pairs(checked, None, taste_model.BLEND_DEFAULT)
        self.assertEqual(
            max(("w_quality", "w_aff", "w_friends", "w_link"), key=pairs.get),
            "w_quality",
        )
        self.assertEqual(
            max(("w_quality", "w_aff", "w_friends", "w_link"), key=hard.get),
            "w_quality",
        )
        self.assertEqual(set(learned), set(taste_model.BLEND_DEFAULT))
        self.assertEqual(
            max(("w_quality", "w_aff", "w_friends", "w_link"), key=learned.get),
            "w_quality",
        )
        self.assertAlmostEqual(
            learned["w_quality"]
            + learned["w_aff"]
            + learned["w_friends"]
            + learned["w_link"],
            1,
            places=2,
        )

    def _synthetic(self, n, hidden_share, rng, by):
        import numpy as np

        q, fit = rng.random(n), rng.uniform(-1, 1, n)
        parts = [
            q,
            fit,
            rng.uniform(-1, 1, n),
            np.ones(n),
            rng.uniform(-1, 1, n),
            rng.random(n),
            rng.uniform(-1, 1, n),
            np.zeros(n),
            np.zeros(n),
            rng.random(n),
            np.zeros(n),
            rng.uniform(-1, 1, n),
            rng.random(n),
            rng.uniform(-1, 1, n),
            np.ones(n),
        ]
        signal = q if by == "quality" else fit
        return parts, signal > np.quantile(signal, 1 - hidden_share)

    def test_each_user_counts_alike_and_a_long_history_gets_its_own_blend(self):
        import numpy as np
        from django.core.cache import cache

        rng = np.random.default_rng(3)
        heavy_parts, heavy_mask = self._synthetic(
            3000, 0.03, rng, "quality"
        )  # 90 hidden, all well rated
        light_parts, light_mask = self._synthetic(
            3000, 0.002, rng, "fit"
        )  # 6 hidden, by taste
        everyone = dict(taste_model.BLEND_DEFAULT)
        checked = [
            (heavy_parts, heavy_mask, True, 3000, 500, everyone, 901),
            (light_parts, light_mask, True, 3000, 500, everyone, 902),
        ]
        # The light user's share weighs as much as the heavy one's
        alone = taste_model._value(checked[:1], everyone)
        both = taste_model._value(checked, everyone)
        light = taste_model._value(checked[1:], everyone)
        self.assertAlmostEqual(both, (alone + light) / 2)
        personal = taste_model._tune_personal(checked, everyone)
        self.assertIn(
            901, personal
        )  # quality predicts them far better than the shared blend does
        self.assertNotIn(
            902, personal
        )  # too few hidden titles for a blend of their own
        own = taste_model.blend(901)
        self.assertGreater(own["w_quality"], everyone["w_quality"])
        self.assertEqual(taste_model.blend(902), taste_model.blend())
        cache.delete(taste_model.PERSONAL_BLEND_KEY.format(user_id=901))

    def test_series_get_their_own_share_of_popularity(self):
        import numpy as np
        from django.core.cache import cache

        rng = np.random.default_rng(5)
        checked = []
        for _user in range(3):
            n = 2000
            parts, _mask = self._synthetic(n, 0.01, rng, "quality")
            is_tv = (np.arange(n) % 2).astype(np.float64)
            parts.append(is_tv)
            pop = parts[12]
            # Films: the well rated ones are watched; series: the popular ones
            mask = np.where(
                is_tv > 0.5,
                pop > np.quantile(pop, 0.99),
                parts[0] > np.quantile(parts[0], 0.99),
            )
            checked.append((parts, mask, True, n, 500))
        learned = taste_model.learn_blend(checked)
        self.assertIn("w_pop_tv", learned)
        self.assertGreater(learned["w_pop_tv"], learned["w_pop"])
        # A series' score leans on popularity by its own share; a film's is untouched
        parts = checked[0][0]
        films_only = taste_model._scores(
            parts[:15], {**learned, "w_pop_tv": 0.5}, True, 500
        )
        mixed = taste_model._scores(parts, {**learned, "w_pop_tv": 0.5}, True, 500)
        film = parts[15] < 0.5
        self.assertTrue(np.allclose(films_only[film], mixed[film]))
        self.assertFalse(np.allclose(films_only[~film], mixed[~film]))
        # A blend stored before series had their own share starts them where films are
        cache.set(
            taste_model.BLEND_KEY,
            {"weights": {**taste_model.BLEND_DEFAULT, "w_pop": 0.115}},
        )
        stored = {
            k: v
            for k, v in cache.get(taste_model.BLEND_KEY)["weights"].items()
            if k != "w_pop_tv"
        }
        cache.set(taste_model.BLEND_KEY, {"weights": stored})
        self.assertEqual(taste_model.blend()["w_pop_tv"], 0.115)
        cache.delete(taste_model.BLEND_KEY)

    def test_a_series_watcher_gets_series_ahead_of_films_that_fit_as_well(self):
        import types

        import numpy as np

        rng = np.random.default_rng(11)
        checked = []
        for _user in range(3):
            n = 2000
            parts, _mask = self._synthetic(n, 0.01, rng, "quality")
            is_tv = (np.arange(n) % 2).astype(np.float64)
            parts = taste_model.with_kind([*parts, is_tv], 0.85)
            # They watch well rated titles, and series far more than films
            good = parts[0] > np.quantile(parts[0], 0.97)
            mask = good & ((is_tv > 0.5) | (rng.random(n) < 0.1))
            checked.append((parts, mask, True, n, 500))
        learned = taste_model.learn_blend(checked)
        self.assertGreater(learned["w_kind"], 0)
        self.assertLessEqual(learned["w_kind"], taste_model.LEARN_KIND_MAX)
        self.assertAlmostEqual(
            sum(learned[k] for k in taste_model.BASE_PARTS), 1, delta=0.01
        )
        # Off by default; on, a series beats a film the rest scores the same
        self.assertEqual(taste_model.BLEND_DEFAULT["w_kind"], 0.0)
        parts = checked[0][0]
        off = taste_model._scores(parts, taste_model.BLEND_DEFAULT, True, 500)
        on = taste_model._scores(
            parts, {**taste_model.BLEND_DEFAULT, "w_kind": 0.2}, True, 500
        )
        series = parts[15] > 0.5
        self.assertGreater((on - off)[series].mean(), (on - off)[~series].mean())
        # The share comes from what the user liked; unknown is even
        self.assertAlmostEqual(
            discover.kind_tv(
                types.SimpleNamespace(media_share={"tv": 0.6, "movie": 0.2})
            ),
            0.75,
        )
        self.assertEqual(discover.kind_tv(types.SimpleNamespace(media_share={})), 0.5)
        # The tuning's random steps may switch it on from off
        tried = taste_model.search_blend(
            taste_model.BLEND_DEFAULT,
            lambda w, _m: w.get("w_kind", 0.0),
            None,
        )
        self.assertGreater(tried["w_kind"], 0)

    def test_the_check_names_hidden_titles_held_back_for_votes_or_poster(self):
        import types
        from unittest import mock

        from integrations import silo_catalog

        store = types.SimpleNamespace(rows=lambda _sql, _p: [("s1",), ("m1",)])
        titles = {
            "s1": types.SimpleNamespace(
                media_type="tv",
                title_en="Bonderøven",
                year=2007,
                vote_count=6,
                language="da",
                image="",
            ),
            "m1": types.SimpleNamespace(
                media_type="movie",
                title_en="Jagten",
                year=2012,
                vote_count=30,
                language="da",
                image="x",
            ),
        }
        with mock.patch.object(silo_catalog, "get", side_effect=titles.get):
            found = taste_model._held_back(store, {"s1", "m1", "x"})
        self.assertEqual((found["tv"], found["movie"]), (1, 1))
        self.assertIn(
            "tv · Bonderøven (2007) · 6 votes · da · no poster", found["titles"]
        )
        self.assertEqual(taste_model._held_back(store, set())["titles"], [])

    def test_series_get_their_own_taste_mix(self):
        import numpy as np
        from django.core.cache import cache

        rng = np.random.default_rng(3)
        checked = []
        for _user in range(3):
            n = 3000
            parts, _mask = self._synthetic(n, 0.01, rng, "quality")
            is_tv = (np.arange(n) % 2).astype(np.float64)
            parts = taste_model.with_kind([*parts, is_tv], 0.5)
            parts[3] = np.ones(n)  # every title has a plot
            # Films: the taste fit finds them; series: what the plot is about
            mask = np.where(
                is_tv > 0.5,
                parts[2] > np.quantile(parts[2], 0.98),
                parts[1] > np.quantile(parts[1], 0.98),
            )
            checked.append((parts, mask, True, n, 500))
        learned = taste_model.learn_blend(checked)
        self.assertGreater(learned["a_fit"], learned["a_plot"])
        self.assertGreater(learned["a_plot_tv"], learned["a_fit_tv"])
        self.assertAlmostEqual(
            sum(learned[k] for k in taste_model.AFF_PARTS_TV), 1, delta=0.01
        )
        # A series' score follows series' mix, a film's films'
        parts = checked[0][0]
        series = parts[15] > 0.5
        plot_tv = {
            **taste_model.BLEND_DEFAULT,
            "a_fit_tv": 0.0,
            "a_plot_tv": 1.0,
            "a_simple_tv": 0.0,
        }
        same = taste_model._scores(parts, taste_model.BLEND_DEFAULT, True, 500)
        moved = taste_model._scores(parts, plot_tv, True, 500)
        self.assertTrue(np.allclose(same[~series], moved[~series]))
        self.assertFalse(np.allclose(same[series], moved[series]))
        # A blend stored before series had their own mix gives them films'
        cache.set(
            taste_model.BLEND_KEY,
            {"weights": {"w_link": 0.3, "a_fit": 0.6, "a_plot": 0.3, "a_simple": 0.1}},
        )
        found = taste_model.blend()
        self.assertEqual(
            (found["a_fit_tv"], found["a_plot_tv"], found["a_simple_tv"]),
            (0.6, 0.3, 0.1),
        )
        cache.delete(taste_model.BLEND_KEY)

    def test_the_check_places_each_title_among_its_own_kind(self):
        import numpy as np

        scores = np.array([0.9, 0.8, 0.7, 0.6, 0.5])
        kinds = np.array(
            [0.0, 0.0, 1.0, 0.0, 1.0]
        )  # films, films, series, film, series
        hidden = np.array([False, False, True, False, True])
        self.assertEqual(list(taste_model._ranks(scores, hidden)), [3, 5])
        self.assertEqual(list(taste_model._ranks(scores, hidden, kinds)), [1, 2])

    def test_an_old_blend_keeps_its_weights_and_gets_new_ones(self):
        from django.core.cache import cache

        cache.set(taste_model.BLEND_KEY, {"weights": {"w_link": 0.3}})
        self.assertEqual(taste_model.blend()["w_link"], 0.3)
        self.assertEqual(
            taste_model.blend()["w_pop"], taste_model.BLEND_DEFAULT["w_pop"]
        )
        cache.delete(taste_model.BLEND_KEY)

    def test_wrestling_only_for_fans_and_one_a_row(self):
        import types

        shows = [
            (types.SimpleNamespace(title=name), 60)
            for name in ("WWE NXT", "Dune", "AEW Dynamite", "IMPACT! Wrestling")
        ]
        self.assertEqual(
            [t.title for t, _m in discover.few_wrestling(shows)], ["WWE NXT", "Dune"]
        )
        ctx = discover.context(self.user)
        self.assertFalse(discover.watches_wrestling(ctx))
        self.assertIn("NOT regexp_matches", discover.wrestling_sql(ctx))

    def test_silo_favourites_count(self):
        with patch("app.taste_model.silo_signals", return_value={"m37": 0.9}):
            seeds = taste_model.build_taste(self.user).seeds
        self.assertIn("m37", [cid for cid, _w in seeds])

    def test_evaluate_and_admin_page(self):
        for n in range(13, 40, 2):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=9)
        result = taste_model.evaluate([self.user])
        self.assertEqual(result["users"], 1)
        self.assertGreater(result["hidden"], 0)
        self.assertIsNotNone(result["rate"])
        self.assertEqual(taste_model.last_evaluation()["rate"], result["rate"])
        self.assertIn("found_20", result)
        self.assertIn("found", result["baseline"])
        self.assertEqual(result["split"], "time")
        self.assertIsNotNone(result["shipped_10"])
        self.assertTrue(0 <= result["shipped_10"] <= 100)
        self.assertIsNone(result["rate_users_ci"])  # one user: no interval
        films = result["by_type"][
            "movie"
        ]  # films and series counted apart, with the "like you" probe
        self.assertEqual(films["hidden"], result["hidden"] - result["unknown"])
        self.assertNotIn("tv", result["by_type"])
        self.assertIn("cf_found", films)
        weights = taste_model._with_cf(taste_model.BLEND_DEFAULT)
        self.assertAlmostEqual(
            sum(weights[k] for k in taste_model.AFF_PARTS), 1.0, places=2
        )
        self.assertEqual(weights["a_cf"], taste_model.CF_PROBE)
        self.assertEqual(taste_model._interval([0.0, 1.0, 0.5, 0.5])[0] <= 50, True)
        taste_model.evaluate([self.user], tune=False)
        self.assertEqual(len(taste_model.evaluation_history()), 2)
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        with (
            override_settings(ROOT_URLCONF="app.tests.admin_urls"),
            patch("app.admin_stats._worker_jobs", return_value=None),
            patch("app.admin_stats._bridge_status", return_value=None),
        ):
            response = self.client.get(reverse("admin:silotrack_health"))
        self.assertContains(response, "Smagsmodel: 40 titler")
        self.assertContains(response, "Træfsikkerhed")
        self.assertContains(response, "popularitet")

    def test_silo_plays_are_measured_and_guard_the_tuning(self):
        import time

        from django.core.cache import cache

        for n in range(13, 40, 2):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=9)
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        shown = {
            "m13": (1.0, day, now - 3600),
            "m15": (1.0, day, now - 3600),
        }  # shown, then started
        shown.update(
            {f"m{n}": (3.0, day, now) for n in (2, 6, 10, 14, 16)}
        )  # shown often, left
        cache.set(f"silo-shown-{self.user.id}", shown)
        played, passed = taste_model.silo_plays(self.user)
        self.assertIn("m13", played)
        self.assertTrue(played <= {"m13", "m15"})
        self.assertTrue(passed <= {"m2", "m6", "m10", "m14", "m16"})
        self.assertTrue(passed)
        result = taste_model.evaluate([self.user], tune=False)
        plays = result["plays"]
        self.assertGreater(plays["started"], 0)
        self.assertGreater(plays["passed"], 0)
        self.assertTrue(0 <= plays["share"] <= 100)

    def test_evaluate_survives_a_catalog_rebuild_during_the_check(self):
        for n in range(13, 40, 2):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=9)
        real = discover.scores

        def rebuilt_first(ctx):
            # The co-watch map or the tag checks rebuild the catalog while the check runs
            silo_catalog._bump(silo_catalog.VERSION_KEY)
            catalog_store.request_build()
            return real(ctx)

        looked = []

        def why(store, table, *_args):
            looked.append(store.rows(f"SELECT count(*) FROM {table}")[0][0])
            return {}

        with (
            patch("app.discover.scores", side_effect=rebuilt_first),
            patch("app.taste_model._why_unranked", side_effect=why),
        ):
            result = taste_model.evaluate([self.user], tune=False)
        self.assertEqual(result["users"], 1)
        self.assertGreater(
            looked[0], 0
        )  # the user's scores, found where they were made

    def test_the_check_hides_the_latest_watched(self):
        from app.models import Movie

        for n in range(13, 40, 2):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=9)
        now = timezone.now()
        for movie in Movie.objects.filter(user=self.user):
            # The higher the number, the later it was watched
            Movie.objects.filter(id=movie.id).update(
                end_date=now - timedelta(days=100 - int(movie.item.media_id))
            )
        positive = sorted(
            ((cid, w) for cid, w in taste_model.signals(self.user) if w > 0),
            key=lambda e: -e[1],
        )
        hidden = taste_model._held_out(self.user, positive, 0.2)
        latest = max(int(cid[1:]) for cid, _w in positive if cid[1:].isdigit())
        self.assertIn(f"m{latest}", hidden)

    def test_a_stored_blend_is_used(self):
        from django.core.cache import cache

        weights = {**taste_model.BLEND_DEFAULT, "w_link": 0.3, "w_quality": 0.2}
        cache.set(taste_model.BLEND_KEY, {"weights": weights}, None)
        try:
            self.assertEqual(taste_model.blend_params()["w_link"], 0.3)
        finally:
            cache.delete(taste_model.BLEND_KEY)

    def test_query_out_of_memory_runs_again_alone(self):
        import duckdb

        store = catalog_store.get()
        real = store._cursor
        calls = []

        class Flaky:
            def execute(self, sql, params=None):
                calls.append(sql)
                if len(calls) == 1:
                    raise duckdb.OutOfMemoryException("full")
                return real().execute(sql, params)

        with patch.object(store, "_cursor", Flaky):
            self.assertEqual(store.rows("SELECT 41 + 1"), [(42,)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(store._slots._value, catalog_store.QUERY_SLOTS)

    def test_a_query_gives_up_when_no_slot_frees(self):
        store = catalog_store.get()
        for _slot in range(catalog_store.QUERY_SLOTS):
            store._slots.acquire()
        try:
            with (
                patch.object(catalog_store, "SLOT_WAIT", 0.05),
                self.assertRaises(catalog_store.Busy),
            ):
                store.rows("SELECT 1")
        finally:
            for _slot in range(catalog_store.QUERY_SLOTS):
                store._slots.release()
        self.assertEqual(store.rows("SELECT 1"), [(1,)])

    def test_a_query_that_runs_too_long_is_stopped(self):
        store = catalog_store.get()
        with (
            patch.object(catalog_store, "QUERY_LIMIT", 0.2),
            self.assertRaises(catalog_store.Busy),
        ):
            store.rows("SELECT count(*) FROM range(100000000000) a")
        self.assertEqual(store._slots._value, catalog_store.QUERY_SLOTS)
        self.assertEqual(store.rows("SELECT 2"), [(2,)])

    def test_a_busy_row_asks_again_then_gives_up(self):
        from django.test import RequestFactory

        from app.middleware import BUSY_TRIES, CatalogBusyMiddleware

        middleware = CatalogBusyMiddleware(lambda request: None)
        request = RequestFactory().get(
            "/opdag/del/match", headers={"HX-Request": "true"}
        )
        reply = middleware.process_exception(request, catalog_store.Busy())
        self.assertIn('hx-get="/opdag/del/match?busy=1"', reply.content.decode())
        request = RequestFactory().get(
            f"/opdag/del/match?busy={BUSY_TRIES}", headers={"HX-Request": "true"}
        )
        self.assertNotIn(
            "hx-get",
            middleware.process_exception(
                request, catalog_store.Busy()
            ).content.decode(),
        )
        page = middleware.process_exception(
            RequestFactory().get("/opdag"), catalog_store.Busy()
        )
        self.assertEqual(page.status_code, 503)
        self.assertIsNone(middleware.process_exception(request, ValueError()))

    def test_series_count_more_the_further_people_got(self):
        self.assertEqual(taste_model.depth(None), 1.0)
        self.assertEqual(taste_model.depth(1), 0.6)
        self.assertLess(taste_model.depth(3), taste_model.depth(20))
        self.assertEqual(taste_model.depth(5000), 1.8)

    def test_a_user_who_never_rates_still_has_a_taste(self):
        from app.models import TV, Movie

        Movie.objects.filter(user=self.user).update(score=None)
        TV.objects.filter(user=self.user).update(score=None)
        watch_series(self.user, "5", 30)
        watch_series(self.user, "10", 1)
        weights = dict(taste_model.signals(self.user))
        self.assertGreater(weights["m5"], weights["m10"])
        discover.forget_context(self.user)
        taste = taste_model.build_taste(self.user)
        self.assertTrue(taste.vector)
        self.assertTrue(taste_model.ranked(self.user))
        self.assertTrue(taste_model.rotation(self.user, size=5))

    def test_check_counts_users_who_never_rate(self):
        from app.models import Movie

        for n in range(13, 40, 2):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}")
        Movie.objects.filter(user=self.user).update(score=None)
        before = discover.matches(discover.context(self.user), ["m13", "m15"])
        result = taste_model.evaluate([self.user])
        self.assertEqual(result["users"], 1)
        self.assertGreater(result["hidden"], 0)
        self.assertLess(
            result["unknown"], result["hidden"]
        )  # the hidden titles were ranked
        self.assertIsNotNone(result["median"])
        # The check's left-out profile is its own: the user's suggestions are as before
        self.assertEqual(
            discover.matches(discover.context(self.user), ["m13", "m15"]), before
        )

    def test_check_includes_users_with_little_history(self):
        from users.models import SiloVisible

        other = make_user("newcomer")
        SiloVisible.objects.create(
            user=other, content_ids=[f"m{n}" for n in range(1, 41)]
        )
        silo_catalog._bump(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=other.id))
        for n in (2, 4, 6, 8, 11):
            add_movie(other, media_id=str(n), title=f"Titel {n}")
        result = taste_model.evaluate([other])
        self.assertEqual(result["users"], 1)
        self.assertEqual(result["per_user"][0]["name"], "newcomer")
        self.assertEqual(result["per_user"][0]["hidden"], 1)
        self.assertGreater(result["per_user"][0]["pool"], 0)

    def test_animation_penalty_follows_how_much_the_user_watches_it(self):
        self.assertEqual(discover.animation_penalty(0.0, 0.12, 18), 18)
        self.assertEqual(discover.animation_penalty(0.06, 0.12, 18), 9)
        self.assertEqual(discover.animation_penalty(0.3, 0.12, 18), 0)
        self.assertEqual(discover.animation_penalty(None, 0.12, 18), 9)

    def test_animated_titles_lose_points_for_users_who_rarely_watch_them(self):
        from app.models import Movie

        # Only live action liked: m4 (animated) is no longer among them
        Movie.objects.filter(user=self.user, item__media_id="4").delete()
        for n in (6, 7, 11, 13, 16, 17):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=9)
        discover.forget_context(self.user)
        ctx = discover.context(self.user)
        self.assertEqual(ctx.animation_share, 0.0)
        animated, live = "m9", "m6"  # genres repeat every five: 4, 9, 14 … are animated
        with_penalty = discover.matches(ctx, [animated, live])
        ctx.stamp = "no-penalty"
        with (
            patch.object(discover, "ANIMATION_PENALTY", 0),
            patch.object(discover, "ANIME_PENALTY", 0),
        ):
            without = discover.matches(ctx, [animated, live])
        self.assertEqual(with_penalty[live][0], without[live][0])
        self.assertLess(with_penalty[animated][0], without[animated][0])


class ServerSizeTests(SimpleTestCase):
    """Catalog settings follow the server's size, and builds clean up after cut-off ones."""

    def test_settings_grow_on_a_big_server(self):
        from unittest import mock

        from integrations import catalog_store

        with mock.patch.object(catalog_store, "server_mb", return_value=8111):
            self.assertEqual(catalog_store._sized("CATALOG_TEST_SETTING", 2, 4), 4)
        with mock.patch.object(catalog_store, "server_mb", return_value=2000):
            self.assertEqual(catalog_store._sized("CATALOG_TEST_SETTING", 2, 4), 2)
        with mock.patch.dict("os.environ", {"CATALOG_TEST_SETTING": "3"}):
            self.assertEqual(catalog_store._sized("CATALOG_TEST_SETTING", 2, 4), 3)
        self.assertGreater(catalog_store.server_mb(), 0)

    def test_leftovers_of_cut_off_builds_go(self):
        import tempfile
        from pathlib import Path

        from integrations import catalog_store

        folder = Path(tempfile.mkdtemp())
        for name in (
            "catalog-2-1.duckdb.part",
            "catalog-2-1.duckdb.scratch",
            "catalog-2-1.duckdb.scratch.wal",
        ):
            (folder / name).write_bytes(b"x")
        (folder / "tmpabc").mkdir()
        (folder / "tmpabc" / "titles.ndjson").write_text("{}")
        (folder / "catalog-2-2.duckdb").write_bytes(b"x")
        (folder / "spill").mkdir()
        (
            folder / "catalog-2-3.duckdb.part.tmp"
        ).mkdir()  # DuckDB's spill folder next to a build
        (
            folder / "catalog-2-3.duckdb.part.tmp" / "duckdb_temp_storage-0.tmp"
        ).write_bytes(b"x")
        catalog_store._clean_orphans(folder)
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()), ["catalog-2-2.duckdb", "spill"]
        )
        # The cleanup after a build takes old spill folders too
        (folder / "catalog-2-4.duckdb.part.tmp").mkdir()
        with patch.object(catalog_store, "BUILD_TIMEOUT", -1):
            catalog_store._clean(folder, "catalog-2-2.duckdb")
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()), ["catalog-2-2.duckdb", "spill"]
        )

    def test_snapshots_every_hour(self):
        from datetime import datetime

        from django.utils import timezone

        from app import opdag_snapshot

        at = timezone.make_aware(datetime(2026, 12, 8, 14, 30))
        self.assertEqual(timezone.localtime(opdag_snapshot.next_refresh(at)).hour, 15)
        late = timezone.make_aware(datetime(2026, 12, 8, 23, 10))
        self.assertEqual(timezone.localtime(opdag_snapshot.next_refresh(late)).hour, 0)


class TasteHeadingTests(SimpleTestCase):
    def test_a_row_is_named_after_liked_titles_near_its_middle(self):
        from app import discover_more

        # The two favourites are Christmas films at the group's edge; the row is the middle
        group = {
            "members": ["xmas1", "xmas2", "rom1", "rom2", "rom3", "rom4"],
            "typical": ["rom2", "rom1", "rom3", "rom4", "xmas2", "xmas1"],
        }
        self.assertEqual(discover_more.heading_members(group), ["rom1", "rom2", "rom3"])
        # A small group still gets three names
        small = {"members": ["a", "b", "c"], "typical": ["c", "b", "a"]}
        self.assertEqual(discover_more.heading_members(small), ["a", "b", "c"])


class PageMetricTests(SimpleTestCase):
    def test_kinds_are_lifted_to_the_same_best(self):
        import numpy as np

        score = np.array([0.9, 0.8, 0.5, 0.4])
        is_tv = np.array([0, 0, 1, 1])
        aligned = taste_model._aligned(score, is_tv)
        self.assertAlmostEqual(aligned[2], 0.9, places=2)
        self.assertEqual(list(aligned[:2]), [0.9, 0.8])
