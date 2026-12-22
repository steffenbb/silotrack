"""Opdag, person pages, taste picker and not-interested."""

from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone, translation

from app import discover
from app.models import FollowedPerson, NotInterested, PersonTitleAlert, TastePick
from app.tests.danish import DanishTestCase
from integrations import (
    catalog_store,
    silo_catalog,
    silo_finish,
)
from integrations.tests.test_silo_user_features import add_movie, make_user
from users.models import SiloTitle, SiloVisible

READ_PROGRESS = silo_finish._read
GENRE_SETS = [
    ["Drama"],
    ["Comedy"],
    ["Thriller", "Crime"],
    ["Horror"],
    ["Animation", "Family"],
]


def seed_titles(user, count=40):
    rows = []
    for n in range(1, count + 1):
        rows.append(
            SiloTitle(
                content_id=f"m{n}",
                media_type="movie" if n % 5 else "tv",
                tmdb_id=str(n),
                title=f"Titel {n}",
                year=1960 + n,
                genres=GENRE_SETS[n % len(GENRE_SETS)],
                keywords=["christmas"] if n == 3 else [],
                original_language="da" if n % 3 == 0 else "en",
                runtime=95 + n,
                rating=6.0 + (n % 30) / 10,
                content_rating="",
                overview="Noget om en film.",
                added_at=timezone.now(),
                last_seen_at=timezone.now(),
                image=f"https://image.tmdb.org/t/p/w500/{n}.jpg",
                backdrop=f"https://image.tmdb.org/t/p/w1280/{n}.jpg",
                vote_count=200 + n * 40,
                popularity=n * 1.5,
                collection_id="99" if n in (1, 2) else "",
                collection_name="Samlingen" if n in (1, 2) else "",
                countries=["DK"] if n % 3 == 0 else ["US"],
                directors=[["500", "Instruktør A"]]
                if n % 4 == 0
                else [["501", "Instruktør B"]],
                cast=[["700", "Skuespiller"]],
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


PERSON = {
    "id": "500",
    "name": "Instruktør A",
    "image": "",
    "biography": "En dansk instruktør.",
    "department": "Directing",
    "birthday": "1970-01-01",
    "deathday": "",
    "place_of_birth": "Aarhus",
    "made": [
        {
            "media_type": "movie",
            "tmdb_id": "4",
            "title": "Titel 4",
            "year": 1964,
            "image": "",
            "role": "Director",
            "vote_count": 300,
            "popularity": 3.0,
            "url": "/details/tmdb/movie/4/titel-4",
        },
        {
            "media_type": "movie",
            "tmdb_id": "9999",
            "title": "Ikke i Silo",
            "year": 2001,
            "image": "",
            "role": "Director",
            "vote_count": 300,
            "popularity": 3.0,
            "url": "/details/tmdb/movie/9999/x",
        },
    ],
    "acted": [],
}


class DiscoverPageTests(DanishTestCase):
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
        for n, score in ((4, 9), (8, 8), (12, 3), (1, 8)):
            add_movie(self.user, media_id=str(n), title=f"Titel {n}", score=score)
        self.client.force_login(self.user)

    def test_page_and_every_section_render(self):
        response = self.client.get(reverse("discover"))
        self.assertContains(response, 'data-home-cache="d-match"')
        collection = {
            "id": "99",
            "name": "Samlingen",
            "parts": [
                {
                    "tmdb_id": "1",
                    "title": "Titel 1",
                    "year": 1961,
                    "image": "",
                    "url": "/x",
                },
                {
                    "tmdb_id": "2",
                    "title": "Titel 2",
                    "year": 1962,
                    "image": "",
                    "url": "/y",
                },
            ],
        }
        with patch("app.people.collection", return_value=collection):
            for name in ("match", "taste", "people", "friends", "top", "gems"):
                response = self.client.get(reverse("discover_section", args=[name]))
                self.assertEqual(response.status_code, 200, name)
            response = self.client.get(
                reverse("discover_section", args=["collections"]) + "?try=3"
            )
        self.assertContains(response, "Titel 2")
        response = self.client.get(reverse("discover_section", args=["match"]))
        self.assertContains(response, "/watch/m2")
        self.assertNotContains(response, '/watch/m4"')  # seen

    def test_filters_narrow_results(self):
        response = self.client.get(reverse("discover") + "?genre=horror&type=movie")
        cards = response.context["cards"]
        self.assertTrue(cards)
        for c in cards:
            self.assertIn("Horror", c.title.genres)
            self.assertEqual(c.title.media_type, "movie")
        response = self.client.get(reverse("discover") + "?lang=da&sort=rating")
        ratings = [c.title.rating for c in response.context["cards"]]
        self.assertEqual(ratings, sorted(ratings, reverse=True))

    def test_more_results_and_surprise(self):
        response = self.client.get(reverse("discover_results") + "?all=1&page=2")
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse("discover_surprise"))
        self.assertContains(response, response.context["pick"].title.play_url)
        skip = response.context["skip"]
        response = self.client.get(reverse("discover_surprise"), {"skip": skip})
        self.assertNotEqual(response.context["pick"].title.content_id, skip[0])

    def test_vis_flere_continues_where_the_page_stopped(self):
        for sort in ("match", "rating", "year"):
            first = self.client.get(
                reverse("discover_results") + f"?all=1&sort={sort}"
            ).context["cards"]
            second = self.client.get(
                reverse("discover_results") + f"?all=1&sort={sort}&page=2"
            ).context["cards"]
            first_ids = [c.title.content_id for c in first]
            second_ids = [c.title.content_id for c in second]
            self.assertEqual(len(first_ids), discover.PAGE_SIZE)
            self.assertTrue(second_ids)
            self.assertFalse(set(first_ids) & set(second_ids))
            # The two pages together are the same as the whole list in one go
            with patch("app.discover.PAGE_SIZE", 100):
                whole = self.client.get(
                    reverse("discover_results") + f"?all=1&sort={sort}"
                ).context["cards"]
            self.assertEqual(
                first_ids + second_ids, [c.title.content_id for c in whole]
            )

    def test_not_interested_hides_and_undo_brings_back(self):
        with patch("app.tasks.not_interested_to_silo.delay"):
            self.client.post(
                reverse("discover_hide"),
                {"media_type": "movie", "tmdb_id": "2", "title": "Titel 2"},
            )
            self.assertTrue(
                NotInterested.objects.filter(user=self.user, tmdb_id="2").exists()
            )
            response = self.client.get(reverse("discover") + "?all=1")
            ids = [c.title.tmdb_id for c in response.context["cards"]]
            self.assertNotIn("2", ids)
            response = self.client.post(
                reverse("discover_hide"),
                {"media_type": "movie", "tmdb_id": "2", "undo": "1"},
            )
        self.assertContains(response, "/watch/m2")
        self.assertFalse(
            NotInterested.objects.filter(user=self.user, tmdb_id="2").exists()
        )

    def test_plan_title_puts_it_on_planlagt(self):
        add_movie(
            self.user, media_id="7", title="Titel 7"
        ).delete()  # Item exists already
        response = self.client.post(
            reverse("discover_plan"), {"media_type": "movie", "tmdb_id": "7"}
        )
        self.assertContains(response, "Planlagt")
        self.assertTrue(
            self.user.movie_set.filter(item__media_id="7", status="Planning").exists()
        )

    def test_title_page_button_puts_it_on_the_huskeliste(self):
        with (
            patch("integrations.tasks.silo_push_title.delay") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse("discover_plan"),
                {"media_type": "movie", "tmdb_id": "7", "page": "1"},
            )
        self.assertContains(response, "På din huskeliste")
        self.assertContains(response, "huskelisten i Silo")
        self.assertTrue(
            self.user.movie_set.filter(item__media_id="7", status="Planning").exists()
        )
        push.assert_called_once_with(self.user.id, "movie", "7")

    def test_taste_picker_and_pick(self):
        response = self.client.get(reverse("taste_picker"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["choices"])
        response = self.client.post(
            reverse("taste_pick"),
            {"media_type": "movie", "tmdb_id": "6", "title": "Titel 6"},
        )
        self.assertEqual(response["HX-Trigger"], '{"tastecount": 1}')
        self.assertTrue(TastePick.objects.filter(user=self.user, tmdb_id="6").exists())
        self.client.post(reverse("taste_pick"), {"media_type": "movie", "tmdb_id": "6"})
        self.assertFalse(TastePick.objects.exists())

    def test_taste_tags_are_picked_and_count_in_the_taste(self):
        from app.models import TasteTag

        response = self.client.get(reverse("taste_picker"))
        keys = [tg["key"] for tg in response.context["tag_choices"]]
        self.assertIn("uhygge", keys)
        self.assertContains(response, "Hvad er du til?")
        response = self.client.post(reverse("taste_tag"), {"tag": "uhygge"})
        self.assertContains(response, 'aria-pressed="true"')
        self.assertEqual(discover.picked_tags(self.user), ["uhygge"])
        self.assertGreater(discover.context(self.user).taste.get("x:uhygge", 0.0), 0.0)
        self.client.post(reverse("taste_tag"), {"tag": "uhygge"})
        self.assertFalse(TasteTag.objects.exists())
        self.assertEqual(
            self.client.post(reverse("taste_tag"), {"tag": "nonsense"}).status_code, 400
        )

    def test_picked_tags_weigh_less_as_the_history_grows(self):
        vector = {"g:drama": 2.0}
        new = discover.with_picked_tags(vector, ["moerk"], history=0)["x:moerk"]
        later = discover.with_picked_tags(vector, ["moerk"], history=60)["x:moerk"]
        self.assertAlmostEqual(new, 2.0 * discover.TAG_PICK_SHARE)
        self.assertLess(later, new / 4)
        self.assertEqual(
            discover.with_picked_tags({}, ["moerk"])["x:moerk"], discover.TAG_PICK_SHARE
        )
        self.assertIs(discover.with_picked_tags(vector, []), vector)

    def test_taste_profile_follows_ratings(self):
        taste = discover.taste_profile(self.user)
        self.assertTrue(taste["ready"])
        top = taste["genres"][0]["key"]
        self.assertIn(
            top, {discover.GENRE_OF_NAME["Animation"], discover.GENRE_OF_NAME["Family"]}
        )
        disliked = discover.GENRE_OF_NAME["Crime"]
        self.assertNotIn(disliked, [g["key"] for g in taste["genres"]])

    def test_person_page_follow_and_alert_card(self):
        with patch("app.people.person", return_value=PERSON):
            response = self.client.get(reverse("person_short", args=[500]))
            self.assertContains(response, "Instruktør A")
            self.assertContains(response, "/watch/m4")
            self.assertContains(response, "Ønsk")
            self.client.post(reverse("follow_person", args=[500]))
        self.assertTrue(
            FollowedPerson.objects.filter(user=self.user, person_id="500").exists()
        )
        alert = PersonTitleAlert.objects.create(
            user=self.user,
            content_id="m16",
            person_id="500",
            person_name="Instruktør A",
        )
        response = self.client.get(reverse("discover_section", args=["people"]))
        self.assertContains(response, "Titel 16")
        self.client.post(
            reverse("discover_dismiss"), {"kind": "person-alert", "key": str(alert.id)}
        )
        response = self.client.get(reverse("discover_section", args=["people"]))
        self.assertNotContains(response, "Titel 16")

    def test_people_search(self):
        found = [
            {
                "id": "500",
                "name": "Instruktør A",
                "image": "",
                "department": "Directing",
                "url": "/person/500/a",
            }
        ]
        with patch("app.people.search_people", return_value=found):
            response = self.client.get(reverse("people_search"), {"q": "Inst"})
        self.assertContains(response, "/person/500/a")

    def test_the_search_box_also_looks_in_the_plots(self):
        SiloTitle.objects.filter(content_id="m7").update(
            overview="En astronaut er strandet alene på Mars."
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        catalog_store.request_build()
        response = self.client.get(
            reverse("describe_search"),
            {"q": "filmen hvor en mand er strandet på Mars", "media_type": "movie"},
        )
        self.assertContains(response, 'id="search-by-description"')
        self.assertEqual(response.context["cards"][0].title.content_id, "m7")
        # Not for books, and nothing at all for words that fit no plot
        self.assertEqual(
            self.client.get(
                reverse("describe_search"), {"q": "Mars", "media_type": "book"}
            ).content,
            b"",
        )
        response = self.client.get(
            reverse("describe_search"), {"q": "zzqx", "media_type": "movie"}
        )
        self.assertNotContains(response, "search-by-description")

    def test_a_mood_search_reads_the_filters_in_it(self):
        from app import mood_search

        found = mood_search.understand("korte danske film fra 90'erne om krimi")
        self.assertEqual(
            (
                found["type"],
                found["decade"],
                found["length"],
                found["lang"],
                found["rest"],
            ),
            ("movie", 1990, "short", "da", "krimi"),
        )
        self.assertEqual(
            mood_search.understand("koreanske serier om hævn")["country"], "KR"
        )
        self.assertEqual(
            mood_search.understand("en lang rejse hjem")["length"], ""
        )  # a plot, not a length
        self.assertEqual(
            mood_search.understand("noget med hunde")["rest"], "noget med hunde"
        )  # untouched
        filters = discover.Filters.from_query(
            {"stemning": "mørk nordisk krimi", "decade": "2010"}
        )
        self.assertEqual(
            (filters.lang, filters.decade, filters.mood), ("nordic", 2010, "mørk krimi")
        )
        self.assertEqual(filters.understood, ("lang",))
        self.assertNotIn(
            "lang=", filters.query()
        )  # read from the words again next time
        response = self.client.get(reverse("discover"), {"stemning": "danske serier"})
        self.assertContains(response, 'id="mood-understood"')
        self.assertContains(response, 'value="danske serier"')
        self.assertTrue(
            all(c.title.media_type == "tv" for c in response.context["cards"])
        )

    def test_misspelt_words_and_genres_in_a_mood_search(self):
        from app import mood_search

        found = mood_search.understand("True crime dokumetar dansk")
        self.assertEqual(
            (found["genre"], found["lang"], found["rest"]),
            ("documentary", "da", "True crime"),
        )
        self.assertEqual(
            mood_search.understand("danske dokumentarserier")["genre"], "documentary"
        )
        self.assertEqual(mood_search.fix_typos("hyggelg julefilm"), "hyggelig julefilm")
        self.assertEqual(
            mood_search.fix_typos("Strandet på Mars"), "Strandet på Mars"
        )  # plot words stay
        self.assertIn("true crime", mood_search._words("true crime"))
        filters = discover.Filters.from_query({"stemning": "true crime dokumentar"})
        self.assertEqual(
            (filters.genre, filters.mood, filters.understood),
            ("documentary", "true crime", ("genre",)),
        )

    def test_word_search_finds_titles_by_their_keywords_and_danish_plot(self):
        SiloTitle.objects.filter(content_id="m7").update(
            overview_da="En dokumentar om en true crime sag i Danmark.",
            keywords=["true crime"],
        )
        silo_catalog._bump(silo_catalog.VERSION_KEY)
        catalog_store.request_build()
        response = self.client.get(
            reverse("describe_search"), {"q": "true crime sag", "media_type": "tv"}
        )
        self.assertIn(
            "m7", [c.title.content_id for c in response.context["cards"]]
        )  # a film, searched as series

    def test_without_silo_the_page_explains(self):
        other = make_user("other")
        other.silo_profile_id = ""
        other.save()
        self.client.force_login(other)
        response = self.client.get(reverse("discover"))
        self.assertContains(response, "Forbind Silo")


class TitleDiscoveryTests(DanishTestCase):
    setUp = DiscoverPageTests.setUp

    def test_title_part_shows_series_more_like_it_and_makers(self):
        metadata = {
            "related": {
                "recommendations": [
                    {"media_id": 2},
                    {"media_id": 4},
                    {"media_id": 9999},
                ]
            }
        }
        makers = {
            "makers": [
                {"id": "501", "name": "Instruktør B", "job": "Director", "image": ""}
            ],
            "cast": [],
        }
        collection = {
            "id": "99",
            "name": "Samlingen",
            "parts": [
                {
                    "tmdb_id": "1",
                    "title": "Titel 1",
                    "year": 1961,
                    "image": "",
                    "url": "/x",
                },
                {
                    "tmdb_id": "2",
                    "title": "Titel 2",
                    "year": 1962,
                    "image": "",
                    "url": "/y",
                },
            ],
        }
        with (
            patch("app.providers.services.get_media_metadata", return_value=metadata),
            patch("app.people.title_people", return_value=makers),
            patch("app.people.collection", return_value=collection),
        ):
            response = self.client.get(
                reverse("title_discovery"),
                {"media_type": "movie", "tmdb_id": "1", "collection": "99"},
            )
        self.assertContains(response, "Samlingen")
        self.assertContains(response, "Du har set 1 af 2 film")
        more = [c.title.tmdb_id for c in response.context["more"]]
        self.assertEqual(more[0], "2")  # TMDB's pick first
        self.assertNotIn("4", more)  # seen
        self.assertContains(response, "Mere af Instruktør B")
        self.assertContains(response, "/person/501")

    def test_title_part_works_for_a_series(self):
        makers = {
            "makers": [
                {"id": "501", "name": "Instruktør B", "job": "Creator", "image": ""}
            ],
            "cast": [],
        }
        with (
            patch(
                "app.providers.services.get_media_metadata",
                return_value={"related": {}},
            ),
            patch("app.people.title_people", return_value=makers),
        ):
            response = self.client.get(
                reverse("title_discovery"), {"media_type": "tv", "tmdb_id": "5"}
            )
            self.assertEqual(response.status_code, 200)
            # A catalog file made before the nightly plot list: compared live instead
            with patch(
                "integrations.catalog_store.has_table_in",
                side_effect=lambda _s, name: name != "title_alike",
            ):
                response = self.client.get(
                    reverse("title_discovery"), {"media_type": "tv", "tmdb_id": "5"}
                )
            self.assertEqual(response.status_code, 200)

    def test_hide_button_on_title_page_toggles(self):
        with patch("app.tasks.not_interested_to_silo.delay"):
            response = self.client.post(
                reverse("discover_hide"),
                {"media_type": "tv", "tmdb_id": "5", "page": "1"},
            )
            self.assertContains(response, "fortryde")
            response = self.client.post(
                reverse("discover_hide"),
                {"media_type": "tv", "tmdb_id": "5", "page": "1", "undo": "1"},
            )
        self.assertNotContains(response, "fortryde")
        self.assertFalse(NotInterested.objects.exists())


class PersonAlertAndFinishTests(DanishTestCase):
    setUp = DiscoverPageTests.setUp

    def test_new_title_by_followed_person_makes_one_alert_and_push(self):
        follow = FollowedPerson.objects.create(
            user=self.user, person_id="500", name="Instruktør A"
        )
        FollowedPerson.objects.filter(pk=follow.pk).update(
            created_at=timezone.now() - timezone.timedelta(days=2)
        )
        since = timezone.now() - timezone.timedelta(minutes=5)
        from app import person_alerts

        with patch("users.push.notify") as notify:
            made = person_alerts.check(since)
            again = person_alerts.check(since)
        self.assertEqual(made, 10)  # every 4th of 40 titles
        self.assertEqual(again, 0)
        self.assertEqual(notify.call_count, 10)
        response = self.client.get(reverse("home_discover"))
        self.assertContains(response, "Nyt fra folk du følger")

    def test_followed_after_it_came_means_no_alert(self):
        FollowedPerson.objects.create(
            user=self.user, person_id="500", name="Instruktør A"
        )
        SiloTitle.objects.update(added_at=timezone.now() - timezone.timedelta(days=1))
        from app import person_alerts

        self.assertEqual(
            person_alerts.check(timezone.now() - timezone.timedelta(minutes=5)), 0
        )

    def test_did_you_finish_asks_then_records(self):
        from integrations import silo_finish

        stopped = (timezone.now() - timezone.timedelta(hours=10)).isoformat()
        entries = {
            "items": [
                {
                    "media_item_id": "m6",
                    "position_seconds": 5500,
                    "duration_seconds": 6000,
                    "completed": False,
                    "updated_at": stopped,
                },
                {
                    "media_item_id": "m7",
                    "position_seconds": 1000,
                    "duration_seconds": 6000,
                    "completed": False,
                    "updated_at": stopped,
                },
            ]
        }

        class Client:
            posted = []

            def get(self, path, **params):
                return entries

            def post(self, path, payload=None):
                self.posted.append(path)

        client = Client()
        with (
            patch("integrations.silo.client_for", return_value=client),
            patch("integrations.silo_finish._read", READ_PROGRESS),
        ):
            found = silo_finish.candidates(self.user)
            self.assertEqual([f["title"].content_id for f in found], ["m6"])
            response = self.client.get(reverse("home_discover"))
            self.assertContains(response, "Så du den færdig?")
            with patch("integrations.silo_sync._record") as record:
                response = self.client.post(
                    reverse("finish_title"), {"content_id": "m6", "answer": "yes"}
                )
            self.assertContains(response, "Markeret som set")
            self.assertEqual(client.posted, ["/watched/m6"])
            record.assert_called_once()
            self.assertEqual(silo_finish.candidates(self.user), [])

    def test_taste_nudge_for_new_users(self):
        other = make_user("ny")
        seed_visible = SiloVisible.objects.get(user=self.user).content_ids
        SiloVisible.objects.create(user=other, content_ids=seed_visible)
        silo_catalog._bump(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=other.id))
        self.client.force_login(other)
        response = self.client.get(reverse("home_discover"))
        self.assertContains(response, "Få bedre forslag")
        self.client.post(reverse("discover_dismiss"), {"kind": "taste", "key": "1"})
        response = self.client.get(reverse("home_discover"))
        self.assertNotContains(response, "Få bedre forslag")


class RequestFollowUpTests(DanishTestCase):
    setUp = DiscoverPageTests.setUp

    def test_requests_ask_again_with_a_page_size_silo_allows(self):
        from unittest.mock import MagicMock

        from integrations import silo

        calls = []

        def answer(method, path, api_key, profile_id=None, **kwargs):
            calls.append(kwargs.get("params"))
            limit = (kwargs.get("params") or {}).get("limit")
            if limit and limit > 50:
                return MagicMock(
                    status_code=422, ok=False, text='{"detail": "limit <= 50"}'
                )
            return MagicMock(
                status_code=200,
                ok=True,
                content=b"x",
                json=lambda: {"items": [{"id": 1}]},
            )

        with patch("integrations.silo._request", side_effect=answer):
            self.assertEqual(silo.SiloClient("key", "p1").requests_mine(), [{"id": 1}])
        self.assertEqual(
            [c.get("limit") for c in calls], [50]
        )  # Silo's page size from the start

    def test_filled_request_goes_on_planlagt_once(self):
        from integrations import silo_requests

        now = timezone.now().isoformat()
        items = {
            "items": [
                {
                    "media_type": "movie",
                    "tmdb_id": 30,
                    "state": "available",
                    "created_at": now,
                },
                {
                    "media_type": "movie",
                    "tmdb_id": 31,
                    "state": "pending",
                    "created_at": now,
                },
                {
                    "media_type": "movie",
                    "tmdb_id": 4,
                    "state": "available",
                    "created_at": now,
                },  # already seen
            ]
        }

        class Client:
            def requests_mine(self):
                return items["items"]

        with patch("integrations.silo.client_for", return_value=Client()):
            self.assertEqual(silo_requests.follow_up(self.user), 1)
            self.user.movie_set.filter(item__media_id="30").delete()
            self.assertEqual(
                silo_requests.follow_up(self.user), 0
            )  # removed by the user: stays removed
        self.assertFalse(self.user.movie_set.filter(item__media_id="31").exists())
        self.assertEqual(
            self.user.movie_set.get(item__media_id="4").status, "Completed"
        )


class PosterTagTests(DanishTestCase):
    setUp = DiscoverPageTests.setUp

    def test_posters_offer_play_or_request(self):
        from django.template import Context, Template
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.user = self.user
        template = Template(
            "{% load silo_tags %}{% silo_poster item as s %}"
            "{% if s.title %}play:{{ s.title.play_url }}{% elif s.request %}request{% endif %}",
        )

        def render(media_id):
            item = {"source": "tmdb", "media_type": "movie", "media_id": media_id}
            return template.render(Context({"request": request, "item": item}))

        self.assertIn("/watch/m2", render("2"))
        self.assertEqual(render("9999"), "request")


def test_cards_cached_by_an_older_version_still_load():
    """Cached cards lacking newer fields get their defaults when loaded."""
    import pickle

    card = discover.Card(title="t", match=50)
    for name in ("seeds", "because_found", "because_done", "friends"):
        del card.__dict__[name]
    loaded = pickle.loads(pickle.dumps(card))  # noqa: S301
    assert loaded.seeds == []
    assert loaded.friends == []
    assert loaded.because is None


class SlotMixTests(DanishTestCase):
    """Films or series by the time of day, pulled towards the user's overall mix."""

    def test_time_slots(self):
        tz = timezone.get_current_timezone()
        self.assertEqual(
            discover.time_slot(timezone.datetime(2026, 12, 15, 20, 0, tzinfo=tz)),
            ("weekday", "evening"),
        )
        self.assertEqual(
            discover.time_slot(timezone.datetime(2026, 12, 18, 21, 0, tzinfo=tz)),
            ("weekend", "evening"),
        )
        self.assertEqual(
            discover.time_slot(timezone.datetime(2026, 12, 18, 10, 0, tzinfo=tz)),
            ("weekday", "day"),
        )
        self.assertEqual(
            discover.time_slot(timezone.datetime(2026, 12, 19, 1, 0, tzinfo=tz)),
            ("weekend", "night"),
        )

    def test_the_slot_leans_the_mix_without_running_away(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        ctx = SimpleNamespace(user_id=1, media_share={"movie": 0.5, "tv": 0.5})
        moment = timezone.datetime(
            2026, 12, 15, 20, 0, tzinfo=timezone.get_current_timezone()
        )
        with patch(
            "app.discover.slot_watches", return_value={"weekday|evening": [0, 8]}
        ):
            self.assertEqual(discover.slot_kind_tv(ctx, moment), 0.75)
        with patch("app.discover.slot_watches", return_value={}):
            self.assertEqual(discover.slot_kind_tv(ctx, moment), 0.5)
