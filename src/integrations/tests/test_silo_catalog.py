from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from integrations import silo_catalog
from integrations.tests.test_silo_user_features import make_user
from users.models import SiloTitle, SiloVisible


def card(content_id, tmdb_id, kind="movie", title="Film", **extra):
    return {
        "content_id": content_id,
        "tmdb_id": tmdb_id,
        "type": kind,
        "title": title,
        "year": 2020,
        "genres": ["Drama"],
        "keywords": [],
        "original_language": "da",
        "runtime": 100,
        "rating_tmdb": 7.44,
        "added_at": "2026-12-01T10:00:00.000Z",
        **extra,
    }


class FakeCatalogClient:
    def __init__(self, cards):
        self.cards = cards
        self.calls = []

    def paginate(self, path, **params):
        self.calls.append(("all", params))
        return iter(self.cards)

    def get(self, path, **params):
        if params.get("sort") == "title":
            # A first read, page by page with a cursor
            start = int(params.get("cursor") or 0)
            self.calls.append(("all" if not start else "page", params))
            end = start + int(params["limit"])
            return {
                "items": self.cards[start:end],
                "page": {"next_cursor": str(end) if end < len(self.cards) else None},
            }
        self.calls.append(("newest", params))
        return {"items": self.cards[:1]}


class CatalogTests(TestCase):
    def setUp(self):
        cache.clear()
        silo_catalog.forget_memory()
        self.user = make_user()
        self.fake = FakeCatalogClient(
            [
                card("movie-tmdb-1", "1", title="Festen"),
                card("series-tmdb-2", "2", kind="series", title="Borgen"),
                card("episode-9", "9", kind="episode"),
                card("movie-x", "", title="No TMDB"),
            ]
        )
        patcher = patch("integrations.silo.client_for", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_first_read_is_full_and_keeps_movies_and_series(self):
        self.assertEqual(silo_catalog.refresh_user(self.user), 2)
        self.assertEqual(self.fake.calls[0][0], "all")
        self.assertEqual(
            set(SiloTitle.objects.values_list("content_id", flat=True)),
            {"movie-tmdb-1", "series-tmdb-2"},
        )
        self.assertEqual(SiloTitle.objects.get(pk="movie-tmdb-1").rating, 7.4)

    def test_lookup_only_finds_what_the_user_sees(self):
        silo_catalog.refresh_user(self.user)
        self.assertEqual(silo_catalog.find(self.user, "movie", "1").title, "Festen")
        self.assertEqual(
            silo_catalog.find(self.user, "tv", 2).content_id, "series-tmdb-2"
        )
        other = make_user("other")
        self.assertIsNone(silo_catalog.find(other, "movie", "1"))

    def test_news_adds_new_titles_and_the_lookup_sees_them(self):
        silo_catalog.refresh_user(self.user)
        self.assertEqual(silo_catalog.count(self.user), 2)
        self.fake.cards.insert(0, card("movie-tmdb-3", "3", title="Jagten"))
        silo_catalog.refresh_user(self.user)
        self.assertEqual(self.fake.calls[-1][0], "newest")
        self.assertIsNotNone(silo_catalog.find(self.user, "movie", "3"))
        self.assertEqual(silo_catalog.count(self.user), 3)

    def test_full_read_drops_titles_that_left(self):
        silo_catalog.refresh_user(self.user)
        self.fake.cards = self.fake.cards[1:]
        silo_catalog.refresh_user(self.user, full=True)
        self.assertIsNone(silo_catalog.find(self.user, "movie", "1"))
        self.assertEqual(
            SiloVisible.objects.get(user=self.user).content_ids, ["series-tmdb-2"]
        )

    def test_failed_lookups_are_tried_again_later_and_tracked_titles_go_first(self):
        from users.models import SiloTitle

        silo_catalog.refresh_user(self.user)
        with patch("integrations.silo_catalog._tmdb_get", side_effect=OSError("down")):
            self.assertEqual(silo_catalog.enrich(), 0)
        self.assertFalse(SiloTitle.objects.filter(enriched_at__isnull=False).exists())
        # Not again within a day
        with patch(
            "integrations.silo_catalog._tmdb_get", return_value={"vote_count": 3}
        ) as call:
            silo_catalog.enrich()
        call.assert_not_called()
        cache.delete(silo_catalog.ENRICH_FAILED_KEY)
        # Someone here tracks film 1: it is looked up first
        with (
            patch(
                "integrations.silo_catalog._wanted_first", return_value=["movie-tmdb-1"]
            ),
            patch(
                "integrations.silo_catalog._tmdb_get", return_value={"vote_count": 3}
            ) as call,
        ):
            self.assertEqual(silo_catalog.enrich(limit=1), 1)
        self.assertIn("/movie/1", call.call_args.args[0])
        # Not on TMDB at all: done, nothing to fill in
        with patch("integrations.silo_catalog._tmdb_get", return_value=None):
            silo_catalog.enrich()
        self.assertFalse(SiloTitle.objects.filter(enriched_at__isnull=True).exists())

    def test_tmdb_details_are_filled_in_once(self):
        silo_catalog.refresh_user(self.user)
        answer = {
            "poster_path": "/p.jpg",
            "backdrop_path": "/b.jpg",
            "vote_count": 900,
            "popularity": 12.5,
            "belongs_to_collection": {"id": 10, "name": "Samling"},
            "credits": {
                "crew": [{"id": 5, "name": "Thomas Vinterberg", "job": "Director"}],
                "cast": [{"id": 6, "name": "Mads Mikkelsen"}],
            },
        }
        with patch("integrations.silo_catalog._tmdb_get", return_value=answer) as call:
            self.assertEqual(silo_catalog.enrich(), 2)
            self.assertEqual(silo_catalog.enrich(), 0)
        self.assertEqual(call.call_count, 2)
        title = silo_catalog.find(self.user, "movie", "1")
        self.assertIn("/p.jpg", title.image)
        self.assertEqual(title.collection_id, "10")
        self.assertEqual(title.directors, (("5", "Thomas Vinterberg"),))
        self.assertEqual(len(silo_catalog.by_person(self.user, "6")), 2)
        self.assertEqual(len(silo_catalog.by_collection(self.user, 10)), 2)

    def test_keywords_come_from_tmdb_and_an_empty_card_keeps_them(self):
        silo_catalog.refresh_user(self.user)
        answers = {
            "movie": {
                "keywords": {
                    "keywords": [
                        {"id": 1, "name": "family"},
                        {"id": 2, "name": "secret"},
                    ]
                }
            },
            "tv": {"keywords": {"results": [{"id": 3, "name": "politics"}]}},
        }
        with patch(
            "integrations.silo_catalog._tmdb_get",
            side_effect=lambda url, params: answers[
                "movie" if "/movie/" in url else "tv"
            ],
        ) as call:
            self.assertEqual(silo_catalog.enrich(), 2)
        self.assertIn("keywords", call.call_args.args[1]["append_to_response"])
        self.assertEqual(
            SiloTitle.objects.get(content_id="movie-tmdb-1").keywords,
            ["family", "secret"],
        )
        self.assertEqual(
            SiloTitle.objects.get(content_id="series-tmdb-2").keywords, ["politics"]
        )
        self.assertFalse(SiloTitle.objects.filter(keywords_at__isnull=True).exists())
        # The nightly full read: Silo's cards come without keywords, genres or plot text
        self.fake.cards = [
            card("movie-tmdb-1", "1", title="Festen", genres=[], overview="")
        ]
        SiloTitle.objects.filter(content_id="movie-tmdb-1").update(
            overview="Et familiefest", genres=["Drama"]
        )
        silo_catalog.refresh_user(self.user, full=True)
        festen = SiloTitle.objects.get(content_id="movie-tmdb-1")
        self.assertEqual(festen.keywords, ["family", "secret"])
        self.assertEqual(festen.overview, "Et familiefest")
        self.assertEqual(festen.genres, ["Drama"])
        # A card with keywords of its own still sets them
        self.fake.cards = [
            card("movie-tmdb-1", "1", title="Festen", keywords=["dinner"])
        ]
        silo_catalog.refresh_user(self.user, full=True)
        self.assertEqual(
            SiloTitle.objects.get(content_id="movie-tmdb-1").keywords, ["dinner"]
        )
        # TMDB without keywords leaves what is there
        SiloTitle.objects.update(keywords_at=None)
        with patch(
            "integrations.silo_catalog._tmdb_get", return_value={"vote_count": 3}
        ):
            silo_catalog.enrich()
        self.assertEqual(
            SiloTitle.objects.get(content_id="movie-tmdb-1").keywords, ["dinner"]
        )

    def test_only_one_fill_in_runs_at_a_time(self):
        silo_catalog.refresh_user(self.user)
        cache.add(silo_catalog.ENRICH_LOCK_KEY, "1", 60)
        with patch("integrations.silo_catalog._tmdb_get") as call:
            self.assertEqual(silo_catalog.enrich(), 0)
        call.assert_not_called()
        cache.delete(silo_catalog.ENRICH_LOCK_KEY)
        with patch("integrations.silo_catalog._tmdb_get", return_value={}):
            self.assertEqual(silo_catalog.enrich(), 2)
        self.assertIsNone(
            cache.get(silo_catalog.ENRICH_LOCK_KEY)
        )  # let go after the run

    def test_fill_in_stops_when_its_time_is_up(self):
        silo_catalog.refresh_user(self.user)
        clock = iter([0, 0])  # set the deadline, start the first batch; then time is up

        with (
            patch("integrations.silo_catalog.ENRICH_BATCH", 1),
            patch("integrations.silo_catalog._tmdb_get", return_value={}),
            patch(
                "integrations.silo_catalog._clock", side_effect=lambda: next(clock, 100)
            ),
        ):
            self.assertEqual(silo_catalog.enrich(seconds=10), 1)
        self.assertEqual(silo_catalog.waiting_count(), 1)

    def test_catch_up_runs_only_while_many_titles_wait(self):
        from integrations import tasks

        silo_catalog.refresh_user(self.user)
        with patch("integrations.silo_catalog.enrich") as run:
            self.assertEqual(tasks.silo_catalog_catch_up(), {"waiting": 2})
            run.assert_not_called()
            with patch("integrations.silo_catalog.ENRICH_PER_RUN", 1):
                run.return_value = 0
                self.assertEqual(
                    tasks.silo_catalog_catch_up(), {"waiting": 2, "enriched": 0}
                )
        run.assert_called_once_with(
            limit=silo_catalog.ENRICH_CATCH_UP,
            seconds=silo_catalog.ENRICH_CATCH_UP_SECONDS,
        )

    def test_catch_up_rebuilds_the_catalog_hourly_and_when_done(self):
        from integrations import tasks

        silo_catalog.refresh_user(self.user)
        with (
            patch("integrations.silo_catalog.ENRICH_PER_RUN", 1),
            patch("integrations.silo_catalog.waiting_count", return_value=1000),
            patch("integrations.silo_catalog.enrich", return_value=100),
            patch("app.person_alerts.check"),
            patch("integrations.catalog_store.request_build") as build,
        ):
            with patch("integrations.catalog_store.age", return_value=600):
                tasks.silo_catalog_catch_up()
            build.assert_not_called()  # built ten minutes ago, many still wait
            with patch("integrations.catalog_store.age", return_value=4000):
                tasks.silo_catalog_catch_up()
            build.assert_called_once()  # an hour has gone
            build.reset_mock()
            with (
                patch("integrations.catalog_store.age", return_value=600),
                patch("integrations.silo_catalog.enrich", return_value=1000),
            ):
                tasks.silo_catalog_catch_up()
            build.assert_called_once()  # the last of the backlog


class FirstReadTests(TestCase):
    """A user's first catalog read saves as it goes and carries on after a restart."""

    def setUp(self):
        cache.clear()
        silo_catalog.forget_memory()
        self.user = make_user()
        self.fake = FakeCatalogClient(
            [card(f"movie-tmdb-{n}", str(n)) for n in range(1, 31)]
        )
        for name, value in (("PAGE", 2), ("FIRST_READ_SAVE_PAGES", 3)):
            patcher = patch.object(silo_catalog, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("integrations.silo.client_for", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_cut_off_read_keeps_what_it_had_and_carries_on(self):
        real_get = self.fake.get
        calls = {"n": 0}

        def dies_after_seven(path, **params):
            calls["n"] += 1
            if calls["n"] == 8:
                raise SystemExit("worker restarted")
            return real_get(path, **params)

        with (
            patch.object(self.fake, "get", dies_after_seven),
            self.assertRaises(SystemExit),
        ):
            silo_catalog.refresh_user(self.user)
        visible = SiloVisible.objects.get(user=self.user)
        self.assertEqual(len(visible.content_ids), 12)  # six pages saved
        self.assertIsNone(visible.full_at)
        self.fake.calls.clear()
        self.assertEqual(silo_catalog.refresh_user(self.user), 30)
        self.assertEqual(
            self.fake.calls[0][1]["cursor"], "12"
        )  # carried on, not from the start
        visible.refresh_from_db()
        self.assertIsNotNone(visible.full_at)
        self.assertIsNone(
            cache.get(silo_catalog.CURSOR_KEY.format(user_id=self.user.id))
        )

    def test_an_old_cursor_starts_again_keeping_titles(self):
        from integrations import silo

        SiloVisible.objects.create(user=self.user, content_ids=["movie-tmdb-1"])
        cache.set(silo_catalog.CURSOR_KEY.format(user_id=self.user.id), "expired")
        real_get = self.fake.get

        def rejects_cursor(path, **params):
            if params.get("cursor") == "expired":
                raise silo.SiloError("bad cursor")
            return real_get(path, **params)

        with patch.object(self.fake, "get", rejects_cursor):
            self.assertEqual(silo_catalog.refresh_user(self.user), 30)

    def test_news_queues_first_reads_as_jobs_of_their_own(self):
        from integrations import tasks

        with (
            patch.object(tasks.silo_catalog_user, "delay") as queued,
            patch("integrations.silo_catalog.enrich", return_value=0),
            patch("integrations.catalog_store.request_build"),
        ):
            tasks.silo_catalog_news()
            tasks.silo_catalog_news()  # already queued: not again
        queued.assert_called_once_with(self.user.id)
        self.assertFalse(SiloVisible.objects.filter(user=self.user).exists())


def test_a_danish_title_keeps_its_original_title_as_the_danish_one():
    from integrations import silo_catalog

    danish_film = {
        "original_language": "da",
        "original_title": "Druk",
        "translations": {
            "translations": [
                {"iso_639_1": "da", "data": {"title": "", "overview": "Fire lærere."}}
            ]
        },
    }
    assert silo_catalog._danish(danish_film, "movie") == {
        "title": "Druk",
        "overview": "Fire lærere.",
    }
    english = {
        "original_language": "en",
        "original_name": "Dark",
        "translations": {"translations": []},
    }
    assert silo_catalog._danish(english, "tv") == {}
