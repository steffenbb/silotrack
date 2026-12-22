"""More start screen rows: the evening's row, unfinished series, recurring people, Top 10."""

from unittest.mock import patch

from django.utils import timezone

from app import discover
from app.models import TV, FollowedPerson, Status
from app.tests import test_discover
from app.tests.danish import DanishTestCase
from integrations import silo_layout, silo_rows_more


class MoreRowsTests(DanishTestCase):
    def setUp(self):
        test_discover.DiscoverPageTests.setUp(self)

    def titles(self, ids):
        from integrations import silo_catalog

        found = silo_catalog.get_many(ids)
        return [found[i] for i in ids]

    def test_the_evening_decides_the_row(self):
        friday = timezone.make_aware(timezone.datetime(2026, 12, 11, 16, 0))
        name, ids = silo_rows_more.occasion(self.user, now=friday)
        self.assertEqual(name, "Hyggelige film til fredag")
        self.assertTrue(ids)
        for title in self.titles(ids):
            self.assertEqual(title.media_type, "movie")
            self.assertTrue(85 <= title.runtime <= 135)
        seen = discover.context(self.user).seen
        self.assertFalse({(t.media_type, t.tmdb_id) for t in self.titles(ids)} & seen)
        sunday = timezone.make_aware(timezone.datetime(2026, 12, 13, 16, 0))
        self.assertEqual(
            silo_rows_more.occasion(self.user, now=sunday)[0], "Søndagshygge"
        )
        tuesday = timezone.make_aware(timezone.datetime(2026, 12, 8, 16, 0))
        self.assertEqual(
            silo_rows_more.occasion(self.user, now=tuesday)[0],
            "Kort og godt til en hverdagsaften",
        )

    def test_the_hour_decides_the_row_too(self):
        def at(day, hour):
            return timezone.make_aware(timezone.datetime(2026, 12, day, hour, 0))

        self.assertIs(
            silo_rows_more.occasion_for(at(8, 10)), silo_rows_more.DAYTIME
        )  # Tuesday morning
        self.assertIs(silo_rows_more.occasion_for(at(8, 23)), silo_rows_more.LATE)
        self.assertIs(silo_rows_more.occasion_for(at(9, 2)), silo_rows_more.LATE)
        self.assertIs(
            silo_rows_more.occasion_for(at(12, 9)), silo_rows_more.WEEKEND_MORNING
        )  # Saturday
        self.assertIs(
            silo_rows_more.occasion_for(at(12, 19)), silo_rows_more.OCCASIONS[5]
        )
        self.assertIs(
            silo_rows_more.occasion_for(at(11, 14)), silo_rows_more.DAYTIME
        )  # Friday afternoon
        self.assertIs(
            silo_rows_more.occasion_for(at(11, 15)), silo_rows_more.OCCASIONS[4]
        )
        # Too few titles for the hour's row: the evening's own row
        name, _ids = silo_rows_more.occasion(self.user, now=at(8, 10))
        self.assertIn(name, ("Et afsnit eller to", "Kort og godt til en hverdagsaften"))

    def test_tags_lift_the_rows_titles(self):
        with patch("integrations.tags.available", return_value=True):
            where, order = silo_rows_more._occasion_sql(silo_rows_more.LATE)
            self.assertIn("nervepirrende", where)
            self.assertIn("nervepirrende", order)
            where, order = silo_rows_more._occasion_sql(silo_rows_more.OCCASIONS[4])
            self.assertNotIn(
                "title_tags", where
            )  # Friday's rule stays; its tags only come first
            self.assertIn("hyggelig", order)
            where, _order = silo_rows_more._occasion_sql(silo_rows_more.OCCASIONS[1])
            self.assertIn("NOT IN", where)
        self.assertEqual(
            silo_rows_more._occasion_sql(silo_rows_more.LATE)[1], "s.exact DESC"
        )

    def test_the_evening_row_leaves_out_what_other_rows_show(self):
        friday = timezone.make_aware(timezone.datetime(2026, 12, 11, 16, 0))
        _name, ids = silo_rows_more.occasion(self.user, now=friday)
        _name, rest = silo_rows_more.occasion(
            self.user, now=friday, skip={ids[0]}, media_type="movie"
        )
        self.assertNotIn(ids[0], rest)
        self.assertEqual(rest, ids[1:])

    def test_series_left_a_while_ago(self):
        from app.models import Item, MediaTypes, Sources

        for tmdb_id, days in (("5", 40), ("10", 2)):  # 10 is still being watched
            item = Item.objects.create(
                media_id=tmdb_id,
                source=Sources.TMDB.value,
                media_type=MediaTypes.TV.value,
                title=f"Titel {tmdb_id}",
            )
            tv = TV.objects.create(
                item=item, user=self.user, status=Status.IN_PROGRESS.value
            )
            TV.objects.filter(pk=tv.pk).update(
                status=Status.IN_PROGRESS.value,
                created_at=timezone.now() - timezone.timedelta(days=days),
            )
        name, ids = silo_rows_more.unfinished(self.user)
        self.assertEqual(name, "Du nåede ikke at se dem færdig")
        self.assertEqual(ids, ["m5"])

    @patch.object(silo_rows_more, "PERSON_MIN_TITLES", 2)  # the test catalog is small
    def test_the_actor_who_turns_up_most(self):
        people = silo_rows_more.recurring_people(self.user, "c")
        self.assertEqual(people[0][:2], ("700", "Skuespiller"))
        name, ids = silo_rows_more.person_row(self.user, "c")
        self.assertEqual(name, "Mere med Skuespiller")
        self.assertGreaterEqual(len(ids), silo_rows_more.MIN_TITLES)
        seen = discover.context(self.user).seen
        self.assertFalse({(t.media_type, t.tmdb_id) for t in self.titles(ids)} & seen)
        # Directors: from the director's row too, never the same person twice
        memo = {}
        director = silo_rows_more.person_row(self.user, "d", memo)
        self.assertTrue(director[0].startswith("Mere fra Instruktør"))
        # Someone the user follows has "Nyt fra folk du følger" instead
        FollowedPerson.objects.create(
            user=self.user, person_id="700", name="Skuespiller"
        )
        self.assertIsNone(silo_rows_more.person_row(self.user, "c"))

    def test_a_new_face_each_day_and_no_one_back_within_a_week(self):
        from types import SimpleNamespace

        from django.core.cache import cache

        cache.delete(f"person-row-{self.user.id}-c")
        people = [(str(n), f"Person {n}", 30.0 - n, 10) for n in range(10)]
        found = [(SimpleNamespace(content_id=f"m{n}"), 0.5) for n in range(12)]
        shown = []
        with (
            patch.object(silo_rows_more, "recurring_people", return_value=people),
            patch.object(discover, "scored_titles", return_value=found),
        ):
            for day in range(1, 8):
                with patch.object(
                    timezone,
                    "localdate",
                    return_value=timezone.datetime(2026, 12, day).date(),
                ):
                    first = silo_rows_more.person_row(self.user, "c")[0]
                    self.assertEqual(
                        silo_rows_more.person_row(self.user, "c")[0], first
                    )  # the same all day
                    shown.append(first)
        self.assertEqual(len(set(shown)), 7)

    def test_top_10_in_tmdb_order(self):
        trending = [
            ("tv", "5"),
            ("movie", "999"),
            ("movie", "3"),
            *[("movie", str(n)) for n in range(11, 30)],
        ]
        with patch.object(silo_rows_more, "trending", return_value=trending):
            name, ids = silo_rows_more.top10(self.user)
        self.assertEqual(name, "Top 10 i dag")
        self.assertEqual(ids[:2], ["m5", "m3"])  # Silo lacks 999
        self.assertEqual(len(ids), 10)

    def test_top_10_mixes_trakt_in(self):
        trending = [("movie", str(n)) for n in range(11, 30)]
        with (
            patch.object(silo_rows_more, "trending", return_value=trending),
            patch(
                "integrations.trakt.charts_now",
                return_value=[("movie", "3"), ("movie", "12")],
            ),
        ):
            _name, ids = silo_rows_more.top10(self.user)
        # On both lists beats first on one; Trakt's first comes in near the top
        self.assertEqual(ids[0], "m12")
        self.assertIn("m3", ids[:3])

    def test_fused_order(self):
        self.assertEqual(
            silo_rows_more.fused(["a", "b", "c"], ["c", "d"]), ["c", "a", "b", "d"]
        )

    def test_hot_titles_that_fit(self):
        heat = {
            f"{'tv' if n % 5 == 0 else 'movie'}:{n}": 1 - n / 100 for n in range(1, 41)
        } | {"movie:999": 0.9}
        with (
            patch.object(discover, "hot_keys", return_value=heat),
            patch.object(silo_rows_more, "HOT_MIN_MATCH", 1),
        ):
            name, ids = silo_rows_more.hot(self.user)
        self.assertEqual(name, "Hot lige nu til dig")
        self.assertTrue(set(ids) <= {f"m{n}" for n in range(1, 41)})
        self.assertGreaterEqual(len(ids), 4)
        with patch.object(discover, "hot_keys", return_value={}):
            self.assertIsNone(silo_rows_more.hot(self.user))


class HourWindowTests(DanishTestCase):
    def test_finer_windows_and_the_day_turns_at_two(self):
        def at(day, hour, minute=0):
            return timezone.make_aware(timezone.datetime(2026, 12, day, hour, minute))

        self.assertEqual(
            silo_layout.hour_of_day(at(11, 23, 30)), (silo_layout.LATE, "fri")
        )
        self.assertEqual(silo_layout.hour_of_day(at(12, 1)), (silo_layout.LATE, "fri"))
        self.assertEqual(
            silo_layout.hour_of_day(at(12, 3)), (silo_layout.SMALL_HOURS, "sat")
        )
        self.assertEqual(
            silo_layout.hour_of_day(at(12, 8)), (silo_layout.MORNING, "sat")
        )
        self.assertEqual(
            silo_layout.hour_of_day(at(11, 20)), (silo_layout.PRIME, "fri")
        )

    def test_date_night_rises_in_prime_time(self):
        row = {"title": "Date night", "position": 5}
        friday_prime = timezone.make_aware(timezone.datetime(2026, 12, 11, 20, 0))
        friday_noon = timezone.make_aware(timezone.datetime(2026, 12, 11, 12, 0))
        other = [{"title": f"Tema {n}", "position": n} for n in range(8)]
        late = silo_layout.order([row, *other], now=friday_prime, seed="s")
        early = silo_layout.order(
            [dict(row), *[dict(o) for o in other]], now=friday_noon, seed="s"
        )

        def rank(rows):
            return next(i for i, r in enumerate(rows) if r["title"] == "Date night")

        self.assertLess(rank(late), rank(early))


class LearnedOrderTests(DanishTestCase):
    """Rows the user starts titles from go up; rows that never get started go down."""

    def test_pooled_prior_and_position(self):
        from types import SimpleNamespace

        new_row = SimpleNamespace(
            kind="gems", shown_recent=0.0, started_recent=0.0, started_count=0
        )
        self.assertIsNone(silo_layout.started_rate(new_row, pooled={}))
        self.assertAlmostEqual(
            silo_layout.started_rate(new_row, pooled={"gems": 0.1, "": 0.05}), 0.1
        )
        self.assertAlmostEqual(
            silo_layout.started_rate(new_row, pooled={"": 0.05}), 0.05
        )
        busy = SimpleNamespace(
            kind="movie.gems", shown_recent=80.0, started_recent=16.0, started_count=16
        )
        self.assertGreater(silo_layout.started_rate(busy, pooled={"gems": 0.05}), 0.15)
        self.assertEqual(silo_layout.looked_at(0), 1.0)
        self.assertAlmostEqual(silo_layout.looked_at(6), 0.5)
        self.assertEqual(silo_layout.looked_at(None), 1.0)

    def test_against_the_users_own_average(self):
        from types import SimpleNamespace

        def link(shown, started):
            return SimpleNamespace(
                shown_count=shown,
                started_count=started,
                shown_recent=shown,
                started_recent=started,
                kind="theme",
            )

        self.assertEqual(
            silo_layout.learned(link(10, 5), 0.05), 0
        )  # not shown enough yet
        self.assertEqual(
            silo_layout.learned(link(100, 10), 0.05), silo_layout.LEARNED_POINTS
        )
        self.assertEqual(
            silo_layout.learned(link(100, 0), 0.05), -silo_layout.LEARNED_POINTS
        )
        self.assertEqual(silo_layout.learned(link(100, 6), 0.05), 2)
        self.assertEqual(silo_layout.learned(link(100, 5), 0.05), 0)
        self.assertEqual(
            silo_layout.learned(link(100, 10), None), 6
        )  # no average yet: the plain threshold


class RetiredSiloRowsTests(DanishTestCase):
    """Silo's own rows that SiloTrack's rows do better leave the start screen."""

    def test_silo_rows_doing_what_ours_do(self):
        self.assertTrue(
            silo_layout.retired(
                {"section_type": "because_you_watched", "title": "Fordi du så Dune"}
            )
        )
        for title in (
            "Anbefalet til dig",
            "Dagens bedste match til dig",
            "Sæsonens udvalg",
            "Trender i hele verden",
        ):
            self.assertTrue(
                silo_layout.retired({"section_type": "x", "title": title}), title
            )
        self.assertFalse(
            silo_layout.retired(
                {"section_type": "continue_watching", "title": "Fortsæt med at se"}
            )
        )


class NewForYouByModelTests(DanishTestCase):
    def setUp(self):
        test_discover.DiscoverPageTests.setUp(self)

    def test_new_titles_are_ranked_by_the_taste_model(self):
        from integrations import silo_new_for_you

        with (
            patch.object(silo_new_for_you, "MODEL_MIN_VOTES", {"movie": 0, "tv": 0}),
            patch.object(silo_new_for_you, "MODEL_MIN_PCT", 0),
            patch.object(silo_new_for_you, "MODEL_MIN_HISTORY", 1),
        ):
            found = silo_new_for_you.from_model(self.user, days=100000, limit=50)
            films = silo_new_for_you.from_model(
                self.user, days=100000, limit=50, media_type="movie"
            )
            cards = silo_new_for_you.build(self.user, days=100000, limit=5)
        self.assertTrue(found)
        seen = discover.context(self.user).seen
        self.assertFalse({(t.media_type, t.tmdb_id) for t, _m in found} & seen)
        self.assertTrue(films)
        self.assertTrue(all(t.media_type == "movie" for t, _m in films))
        self.assertEqual(
            [c["content_id"] for c in cards], [t.content_id for t, _m in found[:5]]
        )
        # Nothing new in the last day
        with patch.object(silo_new_for_you, "MODEL_MIN_HISTORY", 1):
            self.assertEqual(
                silo_new_for_you.from_model(self.user, days=0, limit=5), []
            )

    def test_too_little_history_falls_back(self):
        from integrations import silo_new_for_you

        with patch.object(silo_new_for_you, "MODEL_MIN_HISTORY", 10**6):
            self.assertIsNone(silo_new_for_you.from_model(self.user))


class ExtraRowsTests(DanishTestCase):
    """silo_rows_extra: release dates, rewatch, list seeds, binge, keywords."""

    def setUp(self):
        test_discover.DiscoverPageTests.setUp(self)

    def titles(self, ids):
        from integrations import silo_catalog

        found = silo_catalog.get_many(ids)
        return [found[i] for i in ids]

    @staticmethod
    def dated(keys):
        # tmdb id n: released n days before 1 June 2026; 33 lies ahead
        return {
            key: {
                "date": "2026-07-01"
                if key[1] == "33"
                else (
                    timezone.datetime(2026, 6, 1) - timezone.timedelta(days=int(key[1]))
                )
                .date()
                .isoformat(),
                "seasons": 1 if int(key[1]) % 10 == 0 else 3,
                "episodes": 8 if int(key[1]) % 10 == 0 else 30,
                "status": "Ended",
            }
            for key in keys
        }

    def test_danish_rows_newest_first_up_to_today(self):
        from integrations import silo_rows_extra

        today = timezone.datetime(2026, 6, 1).date()
        with (
            patch.object(silo_rows_extra, "facts", side_effect=self.dated),
            patch.object(silo_rows_extra, "RELEASED_YEARS", 100),
            patch("django.utils.timezone.localdate", return_value=today),
        ):
            name, ids = silo_rows_extra.danish(self.user, "movie")
            released_name, released = silo_rows_extra.released(self.user)
        self.assertEqual(name, "Danske film")
        titles = self.titles(ids)
        self.assertTrue(titles)
        self.assertTrue(
            all(t.language == "da" and t.media_type == "movie" for t in titles)
        )
        self.assertNotIn("m33", ids)  # not out yet
        self.assertEqual(
            [int(t.tmdb_id) for t in titles], sorted(int(t.tmdb_id) for t in titles)
        )  # newest first
        self.assertEqual(released_name, "Senest udgivet")
        kinds = {t.media_type for t in self.titles(released)}
        self.assertEqual(kinds, {"movie", "tv"})  # films and series together

    def test_library_rows_in_place_of_silos_own(self):
        from integrations import silo_rows_extra

        seen = discover.context(self.user).seen
        with (
            patch.dict(silo_rows_extra.TOPRATED_VOTES, {"movie": 0, "tv": 0}),
            patch.object(silo_rows_extra, "TOPRATED_RATING", 0),
            patch.dict(silo_rows_extra.DECADE_VOTES, {"movie": 0, "tv": 0}),
        ):
            for media_type in ("movie", "tv"):
                name, ids = silo_rows_extra.toprated(self.user, media_type)
                self.assertIn("Højt bedømte", name)
                titles = self.titles(ids)
                self.assertTrue(all(t.media_type == media_type for t in titles))
                self.assertFalse({(t.media_type, t.tmdb_id) for t in titles} & seen)
            name, ids = silo_rows_extra.decade(self.user, "movie", 1980)
            self.assertEqual(name, "Film fra 80'erne til dig")
            self.assertTrue(
                all(1980 <= (t.year or 0) <= 1989 for t in self.titles(ids))
            )
        name, ids = silo_rows_extra.docs(self.user, "movie")
        self.assertEqual(name, "Dokumentarer til dig")
        self.assertTrue(all("Documentary" in t.genres for t in self.titles(ids)))

    def test_loved_titles_come_back_after_a_while(self):
        from app.models import Movie
        from integrations import silo_rows_extra

        Movie.objects.filter(user=self.user).update(
            end_date=timezone.now() - timezone.timedelta(days=800)
        )
        name, ids = silo_rows_extra.rewatch(self.user)
        self.assertEqual(name, "Se dem igen")
        self.assertEqual(
            ids, ["m4", "m1", "m8"][: len(ids)]
        )  # 9 first; 3 stars is left out
        self.assertNotIn("m12", ids)

    def test_like_what_went_on_the_list(self):
        from app.models import Item, MediaTypes, Movie, Sources, Status
        from integrations import silo_rows_extra

        item = Item.objects.create(
            media_id="7",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Titel 7",
        )
        Movie.objects.create(item=item, user=self.user, status=Status.PLANNING.value)
        with patch(
            "app.taste_model.similar",
            return_value=[(f"m{n}", 1.0) for n in range(2, 30)],
        ):
            rows = silo_rows_extra.listed_rows(self.user)
        self.assertEqual(rows[0][0], "Fordi du tilføjede Titel 7 til din liste")
        self.assertNotIn("m7", rows[0][1])
        self.assertNotIn("m4", rows[0][1])  # seen

    def test_binge_and_miniseries(self):
        from integrations import silo_rows_extra

        with (
            patch.object(silo_rows_extra, "facts", side_effect=self.dated),
            patch.object(
                silo_rows_extra,
                "_candidates",
                side_effect=lambda *a, **k: [
                    (t, 1.0) for t in self.titles([f"m{n}" for n in range(5, 41, 5)])
                ],
            ),
        ):
            binge = silo_rows_extra.binge(self.user)[1]
            mini = silo_rows_extra.mini(self.user)[1]
        self.assertEqual(mini, ["m10", "m20", "m30", "m40"])
        self.assertEqual(binge, ["m5", "m15", "m25", "m35"])

    def test_keyword_rows(self):
        from integrations import silo_rows_extra

        with patch.dict(silo_rows_extra.KEYWORD_ROWS, {"truestory": ("christmas",)}):
            name, ids = silo_rows_extra.keyword_row(self.user, "truestory")
        self.assertEqual((name, ids), ("Baseret på en sand historie", ["m3"]))
