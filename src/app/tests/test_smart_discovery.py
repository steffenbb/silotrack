"""Tests for smart discovery upgrades:

1. Richer natural-language mood query parsing (seed titles, negative cues,
   year ranges, runtime caps, rating qualifiers, obscurity, hybrid subgenres).
2. Living Saved SmartLists synced to Silo collections and home-screen rows.
3. Explicit Viewing Phases on Opdag and SiloTrack Wrapped.
"""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone, translation

from app import discover, discover_more, mood_search, phases, wrapped
from app.models import MediaTypes, Sources
from app.tests.danish import DanishTestCase
from integrations import silo_catalog, silo_collections
from integrations.tests.test_silo_collections import FakeSilo
from integrations.tests.test_silo_user_features import add_movie, make_user
from users.models import SiloCollection, SiloTitle, SiloVisible


def _build_catalog(user, items):
    """Seed SiloTitle + SiloVisible for a custom list of title dicts."""
    rows = []
    for n, spec in enumerate(items, start=1):
        rows.append(
            SiloTitle(
                content_id=spec["content_id"],
                media_type=spec.get("media_type", "movie"),
                tmdb_id=str(spec.get("tmdb_id", n)),
                title=spec["title"],
                title_da=spec.get("title_da", ""),
                year=spec.get("year", 2018),
                genres=spec.get("genres", ["Drama"]),
                keywords=spec.get("keywords", []),
                original_language=spec.get("language", "en"),
                runtime=spec.get("runtime", 105),
                rating=spec.get("rating", 7.4),
                content_rating="",
                overview=spec.get("overview", "A compelling story."),
                added_at=timezone.now(),
                last_seen_at=timezone.now(),
                image=f"https://image.tmdb.org/t/p/w500/{n}.jpg",
                backdrop=f"https://image.tmdb.org/t/p/w1280/{n}.jpg",
                vote_count=spec.get("vote_count", 1200),
                popularity=spec.get("popularity", 25.0),
                collection_id=spec.get("collection_id", ""),
                collection_name=spec.get("collection_name", ""),
                countries=spec.get("countries", ["US"]),
                directors=spec.get("directors", [["500", "Director A"]]),
                cast=spec.get("cast", [["700", "Actor A"]]),
                enriched_at=timezone.now(),
            ),
        )
    SiloTitle.objects.bulk_create(rows)
    SiloVisible.objects.update_or_create(
        user=user,
        defaults={"content_ids": [r.content_id for r in rows]},
    )
    silo_catalog._bump(silo_catalog.VERSION_KEY)
    silo_catalog._bump(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=user.id))


class MoodQueryParsingTests(DanishTestCase):
    """Unit tests for mood_search.understand() — no catalog needed."""

    def test_negative_genres_and_words(self):
        found = mood_search.understand("mørk spænding uden gys og ikke animation")
        self.assertEqual(found["exclude_genres"], ("horror", "animation"))
        self.assertEqual(found["exclude_words"], ())

        en = mood_search.understand("sci-fi thriller without zombies and no romance")
        self.assertIn("romance", en["exclude_genres"])
        self.assertIn("zombies", en["exclude_words"])
        self.assertEqual(en["extra_genres"], ("scifi", "thriller"))

    def test_year_ranges_and_bounds(self):
        r = mood_search.understand("film mellem 1990 og 2005")
        self.assertEqual((r["year_min"], r["year_max"]), (1990, 2005))
        self.assertEqual(r["type"], "movie")

        dash = mood_search.understand("thriller 1995-2002")
        self.assertEqual((dash["year_min"], dash["year_max"]), (1995, 2002))

        after = mood_search.understand("danske film efter 2018")
        self.assertEqual(after["year_min"], 2018)
        self.assertIsNone(after["year_max"])
        self.assertEqual(after["lang"], "da")

        before = mood_search.understand("gys før 1990")
        self.assertEqual(before["year_max"], 1990)

    def test_runtime_caps_rating_and_obscurity(self):
        rt_min = mood_search.understand("komedie under 90 min")
        self.assertEqual(rt_min["max_minutes"], 90)

        rt_hr = mood_search.understand("film under 1.5 timer højt bedømt")
        self.assertEqual(rt_hr["max_minutes"], 90)
        self.assertEqual(rt_hr["min_rating"], 7.5)

        rated = mood_search.understand("skjulte perler mindst 8,2")
        self.assertEqual(rated["min_rating"], 8.2)
        self.assertEqual(rated["obscurity"], "hidden")

        pop = mood_search.understand("populære actionfilm")
        self.assertEqual(pop["obscurity"], "mainstream")

    def test_hybrid_subgenres(self):
        rc = mood_search.understand("hyggelig rom-com")
        self.assertEqual(rc["extra_genres"], ("romance", "comedy"))

        sfh = mood_search.understand("sci-fi horror efter 2010")
        self.assertEqual(sfh["extra_genres"], ("scifi", "horror"))
        self.assertEqual(sfh["year_min"], 2010)

    def test_seed_title_extraction_and_false_positive_guard(self):
        s1 = mood_search.understand("noget ligesom Severance men uden gys")
        self.assertEqual(s1["seed_title"], "Severance")
        self.assertEqual(s1["exclude_genres"], ("horror",))

        s2 = mood_search.understand("film som Prisoners efter 2010")
        self.assertEqual(s2["seed_title"], "Prisoners")
        self.assertEqual(s2["type"], "movie")
        self.assertEqual(s2["year_min"], 2010)

        # Relative clause "som handler om ..." must NOT be treated as a seed title
        rel = mood_search.understand("film som handler om rummet")
        self.assertEqual(rel["seed_title"], "")
        self.assertIn("rummet", rel["rest"])


class SmartDiscoveryIntegrationTests(DanishTestCase):
    """End-to-end tests against a real local DuckDB Silo catalog."""

    def setUp(self):
        translation.activate("da")
        cache.clear()
        silo_catalog.forget_memory()
        discover._MOOD_PLANS.clear()
        for target, value in (
            (
                "app.providers.services.get_media_metadata",
                {"max_progress": 1, "title": "Sample", "image": ""},
            ),
            ("app.models.Item.fetch_releases", None),
            ("integrations.silo_catalog.ensure", None),
            ("integrations.silo_finish._read", []),
            ("app.taste_model.silo_signals", {}),
            ("app.mood_search._vector", None),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.user = make_user("alex")
        self.client.force_login(self.user)

        self.catalog_items = [
            {
                "content_id": "seed1",
                "tmdb_id": "101",
                "title": "Severance",
                "media_type": "tv",
                "year": 2022,
                "genres": ["Sci-Fi & Fantasy", "Mystery", "Drama"],
                "runtime": 50,
                "rating": 8.6,
                "vote_count": 4000,
                "overview": "Office workers undergo a memory split procedure.",
            },
            {
                "content_id": "like1",
                "tmdb_id": "102",
                "title": "Dark Matter",
                "media_type": "tv",
                "year": 2024,
                "genres": ["Sci-Fi & Fantasy", "Mystery"],
                "runtime": 48,
                "rating": 8.0,
                "vote_count": 900,
                "overview": "A physicist travels across alternate realities.",
            },
            {
                "content_id": "horror1",
                "tmdb_id": "103",
                "title": "Nightmare Corridor",
                "media_type": "movie",
                "year": 2021,
                "genres": ["Horror", "Sci-Fi & Fantasy"],
                "runtime": 95,
                "rating": 7.8,
                "vote_count": 800,
                "overview": "A terrifying haunting in deep space.",
            },
            {
                "content_id": "short_gem",
                "tmdb_id": "104",
                "title": "Small Quiet Town",
                "media_type": "movie",
                "year": 2019,
                "genres": ["Comedy", "Romance"],
                "runtime": 84,
                "rating": 8.3,
                "vote_count": 120,
                "popularity": 4.0,
                "overview": "A warm romantic comedy in a coastal town.",
            },
            {
                "content_id": "big_hit",
                "tmdb_id": "105",
                "title": "Mega Romcom Blockbuster",
                "media_type": "movie",
                "year": 2020,
                "genres": ["Comedy", "Romance"],
                "runtime": 125,
                "rating": 7.6,
                "vote_count": 18000,
                "popularity": 180.0,
                "overview": "A loud big-budget romantic comedy.",
            },
            {
                "content_id": "old_classic",
                "tmdb_id": "106",
                "title": "Retro Heist",
                "media_type": "movie",
                "year": 1994,
                "genres": ["Crime", "Thriller"],
                "runtime": 88,
                "rating": 8.1,
                "vote_count": 3000,
                "overview": "A clever bank heist in the 1990s.",
            },
        ]
        _build_catalog(self.user, self.catalog_items)

    def test_seed_anchor_and_negative_genre_in_discover_results(self):
        filters = discover.Filters.from_query(
            {"stemning": "ligesom Severance uden gys"}
        )
        self.assertEqual(filters.seed_id, "seed1")
        self.assertEqual(filters.seed_title, "Severance")
        self.assertEqual(filters.exclude_genres, ("horror",))
        self.assertTrue(
            any("Ligner Severance" in str(lbl) for lbl in filters.understood_labels)
        )
        self.assertTrue(
            any("Uden gys" in str(lbl) for lbl in filters.understood_labels)
        )

        cards, total = discover.results(self.user, filters)
        ids = [c.title.content_id for c in cards]
        self.assertGreaterEqual(total, 1)
        self.assertIn("like1", ids)
        self.assertNotIn("seed1", ids)  # seed itself is excluded
        self.assertNotIn("horror1", ids)  # negated genre excluded

    def test_hybrid_subgenre_runtime_year_rating_and_obscurity(self):
        # rom-com + runtime cap + rating
        f1 = discover.Filters.from_query({"stemning": "rom-com under 90 min mindst 8"})
        cards1, _ = discover.results(self.user, f1)
        self.assertEqual([c.title.content_id for c in cards1], ["short_gem"])

        # year range filter
        f2 = discover.Filters.from_query({"stemning": "heist 1990-1999"})
        cards2, _ = discover.results(self.user, f2)
        self.assertEqual([c.title.content_id for c in cards2], ["old_classic"])

        # obscurity: hidden gem ranks above big hit among rom-coms
        f_hidden = discover.Filters.from_query({"stemning": "rom-com skjulte perler"})
        cards_h, _ = discover.results(self.user, f_hidden)
        self.assertEqual(cards_h[0].title.content_id, "short_gem")

    def test_living_smartlist_sync_to_silo_and_auto_drop_watched(self):
        fake = FakeSilo()
        self.user.silo_rows = False
        self.user.save(update_fields=["silo_rows"])

        @contextmanager
        def fake_sign_in(_user):
            yield fake

        # 1. Save a SmartList with in_silo=1 via the view
        with patch("integrations.silo_collections.queue_lists") as queued:
            response = self.client.post(
                reverse("discover_save_filters"),
                {
                    "name": "Korte rom-coms",
                    "query": "stemning=rom-com+efter+2015",
                    "in_silo": "1",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertTrue(queued.called)

        self.user.refresh_from_db()
        saved = discover_more.saved_filters(self.user)
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0]["in_silo"])
        self.assertTrue(
            SiloCollection.objects.filter(user=self.user, kind="smart").exists()
        )

        # 2. Sync to FakeSilo -> creates collection with matching unwatched titles + places home row
        with patch("integrations.silo_collections.signed_in", side_effect=fake_sign_in):
            report = silo_collections.sync_user(self.user, lists_only=True)
        self.assertEqual(report["smart"], 1)
        link = SiloCollection.objects.get(user=self.user, kind="smart")
        self.assertTrue(link.silo_id)
        self.assertIn("short_gem", fake.collections[link.silo_id]["items"])
        self.assertIn("big_hit", fake.collections[link.silo_id]["items"])
        home_col_ids = [
            (r.get("config") or {}).get("user_collection_id") for r in fake.home
        ]
        self.assertIn(link.silo_id, home_col_ids)

        # 3. User watches short_gem -> next sync drops it automatically!
        add_movie(self.user, media_id="104", title="Small Quiet Town", score=9)
        discover.forget_context(self.user)
        with patch("integrations.silo_collections.signed_in", side_effect=fake_sign_in):
            silo_collections.sync_user(self.user, lists_only=True)
        self.assertNotIn("short_gem", fake.collections[link.silo_id]["items"])
        self.assertIn("big_hit", fake.collections[link.silo_id]["items"])

        # 4. Toggle SmartList off -> next sync deletes remote collection and cleans up DB link
        col_id = link.silo_id
        with patch("integrations.silo_collections.queue_lists"):
            self.client.post(
                reverse("discover_save_filters"),
                {"toggle_silo": "Korte rom-coms", "query": saved[0]["query"]},
            )
        self.user.refresh_from_db()
        self.assertFalse(discover_more.saved_filters(self.user)[0]["in_silo"])
        with patch("integrations.silo_collections.signed_in", side_effect=fake_sign_in):
            silo_collections.sync_user(self.user, lists_only=True)
        self.assertNotIn(col_id, fake.collections)
        self.assertFalse(
            SiloCollection.objects.filter(user=self.user, kind="smart").exists()
        )


class ViewingPhasesTests(DanishTestCase):
    """Tests for Viewing Phase detection, Opdag active row, and Year Wrapped timeline."""

    def setUp(self):
        translation.activate("da")
        cache.clear()
        silo_catalog.forget_memory()
        for target, value in (
            (
                "app.providers.services.get_media_metadata",
                {"max_progress": 1, "title": "Sample", "image": ""},
            ),
            ("app.models.Item.fetch_releases", None),
            ("integrations.silo_catalog.ensure", None),
            ("integrations.silo_finish._read", []),
            ("app.taste_model.silo_signals", {}),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.user = make_user("morgan")
        self.client.force_login(self.user)

        self.items = [
            # 90s sci-fi streak (3 watched + 2 unwatched in Silo)
            {
                "content_id": "sf1",
                "tmdb_id": "201",
                "title": "Solaris Nine",
                "year": 1993,
                "genres": ["Science Fiction", "Thriller"],
            },
            {
                "content_id": "sf2",
                "tmdb_id": "202",
                "title": "Orbital Drift",
                "year": 1997,
                "genres": ["Science Fiction", "Drama"],
            },
            {
                "content_id": "sf3",
                "tmdb_id": "203",
                "title": "Neon Horizon",
                "year": 1999,
                "genres": ["Science Fiction", "Action"],
            },
            {
                "content_id": "sf4",
                "tmdb_id": "204",
                "title": "Cyber Echo",
                "year": 1995,
                "genres": ["Science Fiction"],
            },
            {
                "content_id": "sf5",
                "tmdb_id": "205",
                "title": "Deep Signal",
                "year": 1998,
                "genres": ["Science Fiction", "Mystery"],
            },
            # Franchise streak (3 films in collection "777" + 1 unwatched sequel)
            {
                "content_id": "fr1",
                "tmdb_id": "301",
                "title": "Starfall: Dawn",
                "year": 2015,
                "genres": ["Adventure"],
                "collection_id": "777",
            },
            {
                "content_id": "fr2",
                "tmdb_id": "302",
                "title": "Starfall: Eclipse",
                "year": 2017,
                "genres": ["Adventure"],
                "collection_id": "777",
            },
            {
                "content_id": "fr3",
                "tmdb_id": "303",
                "title": "Starfall: Nova",
                "year": 2019,
                "genres": ["Adventure"],
                "collection_id": "777",
            },
            {
                "content_id": "fr4",
                "tmdb_id": "304",
                "title": "Starfall: Reckoning",
                "year": 2022,
                "genres": ["Adventure"],
                "collection_id": "777",
            },
            # Nordic crime streak
            {
                "content_id": "nc1",
                "tmdb_id": "401",
                "title": "Vintermord",
                "year": 2016,
                "genres": ["Crime", "Drama"],
                "language": "da",
                "countries": ["DK"],
            },
            {
                "content_id": "nc2",
                "tmdb_id": "402",
                "title": "Nattevagt",
                "year": 2018,
                "genres": ["Crime", "Thriller"],
                "language": "sv",
                "countries": ["SE"],
            },
            {
                "content_id": "nc3",
                "tmdb_id": "403",
                "title": "Fjordens Skygge",
                "year": 2020,
                "genres": ["Crime", "Mystery"],
                "language": "no",
                "countries": ["NO"],
            },
        ]
        _build_catalog(self.user, self.items)

    def _watch(self, tmdb_id, title, when):
        m = add_movie(self.user, media_id=tmdb_id, title=title, score=8)
        m.end_date = when
        m.save(update_fields=["end_date"])
        return m

    def test_active_phase_detected_and_closes_after_14_days(self):
        now = timezone.now()
        self._watch("201", "Solaris Nine", now - timedelta(days=8))
        self._watch("202", "Orbital Drift", now - timedelta(days=5))
        self._watch("203", "Neon Horizon", now - timedelta(days=2))

        active = phases.active_phase(self.user, now=now)
        self.assertIsNotNone(active)
        self.assertTrue(active["active"])
        self.assertEqual(active["genre"], "scifi")
        self.assertEqual(active["decade"], 1990)
        self.assertIn("90'er", active["label"])

        # After > 14 days of inactivity, the phase closes automatically
        later = now + timedelta(days=18)
        self.assertIsNone(phases.active_phase(self.user, now=later))

        # Opdag "phase" section renders matching unwatched Silo titles
        discover.forget_context(self.user)
        response = self.client.get(reverse("discover_section", args=["phase"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lige nu er du inde i:")
        card_ids = [c.title.content_id for c in response.context["cards"]]
        self.assertIn("sf4", card_ids)
        self.assertIn("sf5", card_ids)
        self.assertNotIn("sf1", card_ids)

    def test_franchise_phase_and_yearly_wrapped_timeline(self):
        year = 2025
        # February: Franchise marathon
        for day, (mid, title) in (
            (3, ("301", "Starfall: Dawn")),
            (5, ("302", "Starfall: Eclipse")),
            (8, ("303", "Starfall: Nova")),
        ):
            self._watch(
                mid, title, timezone.make_aware(timezone.datetime(year, 2, day, 20, 0))
            )
        # October: Nordic crime phase
        for day, (mid, title) in (
            (10, ("401", "Vintermord")),
            (12, ("402", "Nattevagt")),
            (15, ("403", "Fjordens Skygge")),
        ):
            self._watch(
                mid, title, timezone.make_aware(timezone.datetime(year, 10, day, 21, 0))
            )

        timeline = phases.yearly_phases(self.user, year)
        self.assertEqual(len(timeline), 2)
        self.assertEqual(timeline[0]["kind"], "franchise")
        self.assertIn("Starfall", timeline[0]["label"])
        self.assertEqual(timeline[1]["kind"], "genre")
        self.assertEqual(timeline[1]["genre"], "crime")
        self.assertEqual(timeline[1]["lang"], "nordic")
        self.assertIn("Nordisk", timeline[1]["label"])

        # Wrapped build + template render include "Årets faser"
        w = wrapped.build(self.user, year)
        self.assertEqual(len(w["phases"]), 2)
        response = self.client.get(reverse("wrapped_year", args=[year]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Årets faser")
        self.assertContains(response, "Starfall")
        self.assertContains(response, "Nordisk")

    def test_phases_work_from_cached_tmdb_metadata_without_catalog(self):
        # Even when DuckDB lookup returns nothing, cached TMDB metadata still powers Wrapped phases
        year = 2024
        for idx, day in enumerate((4, 7, 10), start=1):
            mid = f"900{idx}"
            cache.set(
                f"{Sources.TMDB.value}_{MediaTypes.MOVIE.value}_{mid}",
                {"genres": ["Horror"], "details": {"release_date": "1984-10-31"}},
                3600,
            )
            self._watch(
                mid,
                f"Haunted {idx}",
                timezone.make_aware(timezone.datetime(year, 10, day, 22, 0)),
            )

        with patch("integrations.silo_catalog.lookup_many", return_value={}):
            found = phases.yearly_phases(self.user, year)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["genre"], "horror")
        self.assertEqual(found[0]["decade"], 1980)
