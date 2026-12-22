from django.test import SimpleTestCase

from integrations import silo_preset

HOME = [
    {
        "id": "cw",
        "section_type": "continue_watching",
        "is_custom": False,
        "config": {"continue_type": "watching"},
    },
    {
        "id": "cl",
        "section_type": "continue_watching",
        "is_custom": False,
        "config": {"continue_type": "listening"},
    },
    {"id": "ra", "section_type": "recently_added", "is_custom": False, "config": {}},
    {
        "id": "gen",
        "section_type": "recently_released",
        "is_custom": False,
        "config": {"generated_source": "home_library_recent", "filter_library_id": 43},
    },
    {
        "id": "rec",
        "section_type": "recommended_for_you",
        "is_custom": False,
        "config": {},
    },
    {"id": "odd", "section_type": "some_new_type", "is_custom": False, "config": {}},
    {"id": "mine", "section_type": "watchlist", "is_custom": True, "config": {}},
]


class BuildOverridesTests(SimpleTestCase):
    """Turning the preset into Silo profile overrides."""

    def test_home_order_hiding_and_new_rows(self):
        """Preset rows come first in order; recently added and generated rows hide."""
        preset = {
            **silo_preset.DEFAULT_PRESET,
            "collection_templates": [
                {"collections": [{"library_collection_id": "1"}]},
                {"collections": [{"library_collection_id": "2"}]},
            ],
        }
        overrides = silo_preset.build_overrides(HOME, preset["home"], preset=preset)

        self.assertEqual(
            [o["position"] for o in overrides], list(range(len(overrides)))
        )
        first = overrides[0]
        self.assertEqual(first["section_id"], "cw")
        self.assertEqual(first["title"], "Fortsæt med at se")
        self.assertEqual(overrides[1]["section_type"], "watchlist")
        self.assertTrue(overrides[1]["is_user_added"])
        dansk = overrides[2]
        self.assertEqual(dansk["title"], "Dansk")
        self.assertEqual(
            dansk["config"]["groups"][0]["rules"][0],
            {"field": "original_language", "op": "is", "value": "da"},
        )
        by_section = {o["section_id"]: o for o in overrides if o["section_id"]}
        self.assertTrue(by_section["ra"]["hidden"])
        self.assertTrue(by_section["gen"]["hidden"])
        self.assertFalse(by_section["rec"]["hidden"])
        # An admin row the preset does not know stays visible, after the preset's
        self.assertFalse(by_section["odd"]["hidden"])
        self.assertEqual(by_section["odd"]["position"], len(overrides) - 1)
        # The profile's own earlier rows are not carried over
        self.assertNotIn("mine", by_section)
        # Listening gets its own row, matched by continue_type
        self.assertEqual(by_section["cl"]["title"], "Fortsæt med at lytte")
        # The admin's two collection rows are built in
        self.assertEqual(
            [o.get("section_type") for o in overrides].count("collection_posters"),
            2,
        )

    def test_english_row_names(self):
        """English users get English names; a row's own title_en wins."""
        overrides = silo_preset.build_overrides(
            HOME,
            silo_preset.DEFAULT_PRESET["home"],
            language="en",
        )
        self.assertEqual(overrides[0]["title"], "Continue watching")
        self.assertEqual(overrides[2]["title"], "Danish")
        page = {
            "rows": [
                {"recipe": "watchlist", "title": "Huskeliste", "title_en": "Saved"},
                {"recipe": "watchlist", "title": "Ukendt række"},
            ]
        }
        titles = [
            o["title"] for o in silo_preset.build_overrides([], page, language="en")
        ]
        self.assertEqual(titles, ["Saved", "Ukendt række"])
        titles = [
            o["title"] for o in silo_preset.build_overrides([], page, language="da")
        ]
        self.assertEqual(titles, ["Huskeliste", "Ukendt række"])

    def test_every_built_in_row_has_an_english_name(self):
        """No built-in row is left in Danish for English users."""

        def rows(preset):
            yield from preset["home"]["rows"]
            for page in preset.get("libraries", {}).values():
                yield from page.get("rows", [])

        missing = {
            row["title"]
            for row in rows(silo_preset.DEFAULT_PRESET)
            if row.get("title") and row["title"] not in silo_preset.EN_TITLES
        }
        self.assertEqual(missing, set())

    def test_collections_are_copied_from_templates(self):
        """A preset with one collection template gets one collection row."""
        preset = {
            **silo_preset.DEFAULT_PRESET,
            "collection_templates": [{"collections": [{"library_collection_id": "7"}]}],
        }
        overrides = silo_preset.build_overrides(HOME, preset["home"], preset=preset)
        rows = [o for o in overrides if o.get("section_type") == "collection_posters"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["config"]["collections"][0]["library_collection_id"], "7"
        )

    def test_danish_row_only_in_danish_libraries(self):
        """A Danish row is added to the main libraries, not to e.g. Russian TV.

        (SiloTrack's own "Danske serier" took the preset's place; the rule stays for others.)
        """
        page = dict(silo_preset.DEFAULT_PRESET["libraries"]["series"])
        page["rows"] = [
            *page["rows"],
            {
                "recipe": "custom_filter",
                "title": "Danske serier",
                "config": {},
                "only_libraries": "danish_libraries",
            },
        ]
        sections = [
            {
                "id": "s1",
                "section_type": "recently_added",
                "is_custom": False,
                "config": {},
            },
            {
                "id": "s2",
                "section_type": "custom_filter",
                "is_custom": False,
                "config": {"media_scope": "episode"},
            },
            {
                "id": "s3",
                "section_type": "custom_filter",
                "is_custom": False,
                "config": {"media_scope": "series"},
            },
        ]
        preset = {**silo_preset.DEFAULT_PRESET, "danish_libraries": [20, 21]}
        main = silo_preset.build_overrides(sections, page, preset=preset, library_id=21)
        russian = silo_preset.build_overrides(
            sections, page, preset=preset, library_id=41
        )

        self.assertIn("Danske serier", [o["title"] for o in main])
        self.assertNotIn("Danske serier", [o["title"] for o in russian])
        by_section = {o["section_id"]: o for o in main if o["section_id"]}
        self.assertEqual(by_section["s2"]["title"], "Nyeste afsnit")
        self.assertTrue(by_section["s1"]["hidden"])


class FakeSession:
    """A signed-in Silo session that records writes."""

    class Account:
        profile_id = "p1"

    account = Account()

    def __init__(self, refuse=()):
        """Refuse PUTs to these paths with 422."""
        self.refuse = refuse
        self.puts = []
        self.own = []

    def get(self, path, profile_id=None, **params):
        """Answer reads."""
        if path == "/profile/sections/settings":
            if params["scope"] == "home":
                return 200, {"items": HOME}
            return 200, {
                "items": [
                    {
                        "id": "l1",
                        "section_type": "recently_added",
                        "is_custom": False,
                        "config": {},
                    }
                ]
            }
        if path == "/profile/sections" and params["scope"] == "home":
            return 200, {"items": self.own}
        if path == "/user/libraries":
            return 200, {
                "items": [
                    {"id": 20, "name": "Movies", "type": "movies"},
                    {"id": 31, "name": "Ebooks", "type": "ebooks"},
                ]
            }
        return 404, {}

    def put(self, path, payload, profile_id=None, **params):
        """Record a write."""
        self.puts.append((path, params, payload, profile_id))
        if path in self.refuse:
            return 422, {"detail": "bad value"}
        return 204, None


class ApplyTests(SimpleTestCase):
    """Applying the preset to one profile."""

    def test_writes_every_page_and_setting(self):
        """Home, each library and the badge settings are written."""
        session = FakeSession()
        report = silo_preset.apply(session, "p1")

        pages = [
            (p, params.get("scope"), params.get("library_id"))
            for p, params, *_ in session.puts
        ]
        self.assertIn(("/profile/sections", "home", None), pages)
        self.assertIn(("/profile/sections", "library", 20), pages)
        self.assertIn(("/profile/sections", "library", 31), pages)
        self.assertIn(("/settings/values/ui.card_overlays", "profile", None), pages)
        self.assertTrue(all(ok for _step, ok, _detail in report))
        self.assertTrue(all(profile == "p1" for *_rest, profile in session.puts))

    def test_failures_are_reported_and_the_rest_continues(self):
        """A refused setting is reported; the pages are still written."""
        session = FakeSession(refuse=("/settings/values/ui.card_overlays",))
        report = silo_preset.apply(session, "p1")

        failed = [step for step, ok, _detail in report if not ok]
        self.assertEqual(failed, ["ui.card_overlays"])
        self.assertIn("bad value", {s: d for s, _ok, d in report}["ui.card_overlays"])


class OwnCollectionRowsTests(SimpleTestCase):
    """A preset reset keeps the rows that show the user's own collections."""

    def test_own_rows_survive_and_removed_ones_stay_removed(self):
        session = FakeSession()
        session.own = [
            {
                "id": "a",
                "position": 0,
                "section_id": "",
                "title": "Mine julefilm",
                "removed": False,
                "hidden": False,
                "is_user_added": True,
                "section_type": "collection",
                "config": {"user_collection_id": "c1"},
            },
            {
                "id": "b",
                "position": 5,
                "section_id": "",
                "title": "Fordi du så Druk",
                "removed": True,
                "hidden": False,
                "is_user_added": True,
                "section_type": "collection",
                "config": {"user_collection_id": "c2"},
            },
            {
                "id": "c",
                "position": 1,
                "section_id": "x1",
                "title": "",
                "removed": False,
                "hidden": False,
            },
        ]
        silo_preset.apply(session, "p1")
        home = next(
            payload
            for path, params, payload, _p in session.puts
            if path == "/profile/sections" and params.get("scope") == "home"
        )["overrides"]
        own = [o for o in home if (o.get("config") or {}).get("user_collection_id")]
        self.assertEqual(
            [o["title"] for o in own], ["Mine julefilm", "Fordi du så Druk"]
        )
        self.assertTrue(own[1]["removed"])
        self.assertEqual([o["position"] for o in home], list(range(len(home))))
        self.assertEqual(home.index(own[0]), silo_preset.OWN_ROWS_AFTER)


class SmartListTests(SimpleTestCase):
    """The December 2026 rows added to a saved preset."""

    def saved(self):
        """A preset as saved before: two 24-hour popular rows."""
        return {
            "home": {
                "rows": [
                    {"admin": "continue_watching", "title": "Fortsæt med at se"},
                    {
                        "recipe": "trending_on_server",
                        "config": {"window": "24h"},
                        "title": "Det ser andre på Silo lige nu",
                    },
                    {
                        "recipe": "trending_on_server",
                        "config": {"window": "24h"},
                        "title": "Populært på denne server",
                    },
                    {"recipe": "custom_filter", "title": "Nordisk", "config": {}},
                    {"recipe": "favorites", "title": "Dine favoritter"},
                ]
            },
            "libraries": {
                "movies": {
                    "rows": [{"admin": "random", "title": "Tilfældige forslag"}]
                },
                "series": {
                    "rows": [{"admin": "random", "title": "Tilfældige forslag"}]
                },
            },
        }

    def test_two_home_rows_and_the_rest_on_library_pages(self):
        """Home gets exactly one (Nordic noir); random suggestions stay last on libraries."""
        data = self.saved()
        self.assertTrue(silo_preset.add_smart_lists(data))
        titles = [row.get("title") for row in data["home"]["rows"]]
        self.assertEqual(len(titles), 5 + 1)
        self.assertNotIn("Nyt på Silo denne måned", titles)  # retired in December 2026
        self.assertNotIn("Det ser din husstand", titles)  # retired in December 2026
        self.assertEqual(titles[titles.index("Nordisk") + 1], "Nordic noir")
        for kind in ("movies", "series"):
            rows = data["libraries"][kind]["rows"]
            self.assertGreater(len(rows), 3)
            self.assertEqual(rows[-1]["admin"], "random")

    def test_the_two_popular_rows_differ(self):
        """The second popular row looks back 30 days, not 24 hours."""
        data = self.saved()
        silo_preset.add_smart_lists(data)
        popular = [
            r for r in data["home"]["rows"] if r.get("recipe") == "trending_on_server"
        ]
        self.assertEqual([r["config"]["window"] for r in popular], ["24h", "30d"])
        self.assertEqual(popular[1]["title"], "Populært på Silo denne måned")

    def test_running_twice_changes_nothing(self):
        """Rows already there are left alone."""
        data = self.saved()
        silo_preset.add_smart_lists(data)
        self.assertFalse(silo_preset.add_smart_lists(data))

    def test_the_built_in_preset_has_them(self):
        """A new server starts with the same rows."""
        titles = [
            row.get("title") for row in silo_preset.DEFAULT_PRESET["home"]["rows"]
        ]
        self.assertIn("Nordic noir", titles)
        self.assertEqual(titles.count("Populært på denne server"), 0)


class RetiredRowTests(SimpleTestCase):
    def test_retired_rows_leave_the_home_preset_not_the_library_pages(self):
        home = [row.get("title") for row in silo_preset.DEFAULT_PRESET["home"]["rows"]]
        for title in silo_preset.RETIRED_HOME_ROWS:
            self.assertNotIn(title, home)
        movies = [
            row.get("title")
            for row in silo_preset.DEFAULT_PRESET["libraries"]["movies"]["rows"]
        ]
        series = [
            row.get("title")
            for row in silo_preset.DEFAULT_PRESET["libraries"]["series"]["rows"]
        ]
        # SiloTrack's own "Danske film" / "Danske serier" (newest first) took Silo's place
        self.assertNotIn("Danske film", movies)
        self.assertNotIn("Danske serier", series)
        self.assertIn("Nye udgivelser", movies)
        self.assertIn("Fortsæt med at se", home)
        self.assertIn("Dansk", home)
        # Rows that found no films leave the film page only
        for title in silo_preset.RETIRED_MOVIE_ROWS:
            self.assertNotIn(title, movies)
        self.assertIn("Nordic noir", series)

    def test_saved_presets_lose_the_empty_film_rows(self):
        data = {
            "libraries": {
                "movies": {
                    "rows": [
                        {"title": "Nordic noir"},
                        {"title": "Klassikere"},
                        {"title": "Familiefilmaften"},
                    ]
                },
                "series": {"rows": [{"title": "Nordic noir"}]},
            }
        }
        self.assertTrue(silo_preset.drop_retired_rows(data))
        self.assertEqual(data["libraries"]["movies"]["rows"], [{"title": "Klassikere"}])
        self.assertEqual(
            data["libraries"]["series"]["rows"], [{"title": "Nordic noir"}]
        )

    def test_saved_presets_lose_the_retired_rows(self):
        data = {
            "home": {
                "rows": [
                    {"title": "Dansk"},
                    {"title": "Feel-good"},
                    {"title": "Kort og godt"},
                ]
            }
        }
        self.assertTrue(silo_preset.drop_retired_rows(data))
        self.assertEqual(data["home"]["rows"], [{"title": "Dansk"}])
        self.assertFalse(silo_preset.drop_retired_rows(data))


class RetiredLibraryRowsTests(SimpleTestCase):
    def test_duplicate_silo_rows_leave_the_library_pages_only(self):
        data = {
            "home": {
                "rows": [{"admin": "critically_acclaimed", "title": "Bedst bedømte"}]
            },
            "libraries": {
                "movies": {
                    "rows": [
                        {"admin": "continue_watching", "title": "Fortsæt med at se"},
                        {"recipe": "format_showcase", "title": "HDR"},
                        {"admin": "custom_filter", "title": "Bedst bedømte"},
                    ]
                },
                "series": {
                    "rows": [{"recipe": "custom_filter", "title": "Klar til binge"}]
                },
                "default": {"rows": []},
            },
        }
        self.assertTrue(silo_preset.drop_retired_rows(data))
        self.assertEqual(
            [r["title"] for r in data["libraries"]["movies"]["rows"]],
            ["Fortsæt med at se"],
        )
        self.assertEqual(data["libraries"]["series"]["rows"], [])
        self.assertEqual(
            data["home"]["rows"][0]["title"], "Bedst bedømte"
        )  # the start screen keeps it
        self.assertFalse(silo_preset.drop_retired_rows(data))
        titles = {
            r["title"]
            for r in silo_preset.SMART_MOVIE_ROWS + silo_preset.SMART_SERIES_ROWS
        }
        self.assertFalse(titles & set(silo_preset.RETIRED_LIBRARY_ROWS))
