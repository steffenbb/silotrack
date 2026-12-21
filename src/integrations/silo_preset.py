"""The Hyggeren start screen, library rows and poster badges for Silo users.

A preset describes, page by page, which rows a profile sees and in what
order. Applying it while signed in to Silo as the user replaces that
profile's own row choices on the start screen and each library page (the
same as "Reset" plus rearranging in Silo's settings) and sets its poster
badges.

Row entries are either an administrator's row of the page, picked by its
type ({"admin": "continue_watching"}), or a row the profile builds itself
from a Silo recipe ({"recipe": "mood_collection", "config": {...}}).
Administrator rows of the types in "hide" are hidden; the rest that the
preset does not name keep their order after the preset's rows.
"""

import copy
import logging
import uuid

logger = logging.getLogger(__name__)

DANISH = {"field": "original_language", "op": "is", "value": "da"}
NORDIC_LANGUAGES = ("sv", "no", "nb", "fi", "is")


def _language_filter(media_scope=None, languages=("da",), sort="rating_imdb"):
    rules = [
        {"field": "original_language", "op": "is", "value": language}
        for language in languages
    ]
    config = {
        "groups": [{"match": "any" if len(rules) > 1 else "all", "rules": rules}],
        "match": "all",
        "sort": {"field": sort, "order": "desc"},
    }
    if media_scope:
        config["media_scope"] = media_scope
    return config


def _scope_filter(media_scope, sort):
    return {
        "groups": [],
        "match": "all",
        "media_scope": media_scope,
        "sort": {"field": sort, "order": "desc"},
    }


# Silo's "most played on this server in the last 24 hours"
POPULAR_TODAY_ROW = {
    "recipe": "trending_on_server",
    "config": {"window": "24h"},
    "title": "Populært på denne server",
}


def add_popular_today(data):
    """Add POPULAR_TODAY_ROW to a preset's start screen if it lacks it.

    It goes right after the first "trending on server" row, else after
    "continue watching", else first. Return True when the preset changed.
    """
    rows = (data.get("home") or {}).get("rows")
    if rows is None or any(
        row.get("title") == POPULAR_TODAY_ROW["title"] for row in rows
    ):
        return False
    after = next(
        (i for i, row in enumerate(rows) if row.get("recipe") == "trending_on_server"),
        None,
    )
    if after is None:
        after = next(
            (i for i, row in enumerate(rows) if row.get("admin") == "continue_watching"),
            -1,
        )
    rows.insert(after + 1, copy.deepcopy(POPULAR_TODAY_ROW))
    return True


# The second "popular" row looks further back than the 24-hour one above it
POPULAR_MONTH_ROW = {
    "recipe": "trending_on_server",
    "config": {"window": "30d"},
    "title": "Populært på Hyggeren denne måned",
}

# Titles with a perfect IMDb score usually have a handful of votes; Silo
# cannot filter on votes, so rows cap the score instead
NOT_TOO_FEW_VOTES = {"field": "rating_imdb", "op": "lte", "value": 9.5}
NORDIC_NOIR_LANGUAGES = ("da", "sv", "no")


def _rules_filter(groups, media_scope=None, sort="release_date"):
    config = {
        "groups": [
            {"match": match, "rules": rules} for match, rules in groups
        ],
        "match": "all",
        "sort": {"field": sort, "order": "desc"},
    }
    if media_scope:
        config["media_scope"] = media_scope
    return config


def _nordic_noir(media_scope=None):
    return _rules_filter(
        [
            ("any", [{"field": "original_language", "op": "is", "value": language}
                     for language in NORDIC_NOIR_LANGUAGES]),
            ("all", [{"field": "genre", "op": "contains", "value": "Crime"},
                     {"field": "genre", "op": "contains", "value": "Drama"},
                     {"field": "rating_imdb", "op": "gte", "value": 6.5},
                     NOT_TOO_FEW_VOTES]),
        ],
        media_scope,
    )


# Smart lists added in December 2026: three on the start screen, the rest on
# the library pages. Each "after" names the row title it follows.
SMART_HOME_ROWS = [
    ({"recipe": "custom_filter", "title": "Nordic noir",
      "config": _nordic_noir()}, "Nordisk"),
]

SMART_MOVIE_ROWS = [
    {"recipe": "most_watched", "config": {"window": "month"},
     "title": "Mest sete denne måned"},
    {"recipe": "format_showcase", "config": {"format": "4k", "sort": "recent"},
     "title": "Nyt i 4K"},
    {"recipe": "mood_collection", "config": {"mood": "quiet_sunday"},
     "title": "Stille søndag"},
    {"recipe": "custom_filter", "title": "Animation for hele familien",
     "config": _rules_filter([("all", [
         {"field": "genre", "op": "contains", "value": "Animation"},
         {"field": "genre", "op": "contains", "value": "Family"},
         {"field": "rating_rt_critic", "op": "gte", "value": 70}])], "movie")},
    {"recipe": "custom_filter", "title": "Klassikere",
     "config": _rules_filter([("all", [
         {"field": "year", "op": "lt", "value": 1980},
         {"field": "rating_rt_critic", "op": "gte", "value": 85}])],
         "movie", "rating_imdb")},
    {"recipe": "format_showcase", "config": {"format": "dolby_vision"},
     "title": "Dolby Vision"},
]

SMART_SERIES_ROWS = [
    {"recipe": "custom_filter", "title": "Nye afsnit denne uge",
     "config": _rules_filter([("all", [
         {"field": "latest_episode_added", "op": "in_last", "value": "7d"}])],
         "series", "latest_episode_added")},
    {"recipe": "most_watched", "config": {"window": "month"},
     "title": "Mest sete denne måned"},
    {"recipe": "custom_filter", "title": "Nordic noir",
     "config": _nordic_noir("series")},
    {"recipe": "custom_filter", "title": "Britiske serier",
     "config": _rules_filter([("all", [
         {"field": "country", "op": "is", "value": "GB"},
         {"field": "rating_imdb", "op": "gte", "value": 7},
         NOT_TOO_FEW_VOTES])], "series")},
]


def _titles(rows):
    return {row.get("title") for row in rows}


def add_smart_lists(data):
    """Give a saved preset the December 2026 rows; return True if it changed.

    Rows already there (by title) are left alone, so this can run twice.
    Also turns the second 24-hour "popular" row into the 30-day one.
    """
    changed = False
    home = (data.get("home") or {}).get("rows")
    if home is not None:
        for row in home:
            if row.get("recipe") == "trending_on_server" and row.get("title") in (
                "Populært på denne server", POPULAR_TODAY_ROW["title"],
            ):
                row.update(copy.deepcopy(POPULAR_MONTH_ROW))
                changed = True
        for row, after in SMART_HOME_ROWS:
            if row["title"] in _titles(home):
                continue
            index = next(
                (i for i, r in enumerate(home) if r.get("title") == after),
                len(home) - 1,
            )
            home.insert(index + 1, copy.deepcopy(row))
            changed = True
    libraries = data.get("libraries") or {}
    for kind, new_rows in (("movies", SMART_MOVIE_ROWS), ("series", SMART_SERIES_ROWS)):
        rows = (libraries.get(kind) or {}).get("rows")
        if rows is None:
            continue
        # New rows go before "Tilfældige forslag", which stays last
        end = next(
            (i for i, r in enumerate(rows) if r.get("admin") == "random"),
            len(rows),
        )
        for row in new_rows:
            if row["title"] in _titles(rows):
                continue
            rows.insert(end, copy.deepcopy(row))
            end += 1
            changed = True
    return changed


# Start screen rows taken off in December 2026: Hyggeren's own rows from
# Opdag (integrations.silo_collections) took their place.
# On the library pages Hyggeren's rows ("Film til dig", "Fordi du så", its own
# "Danske film" / "Danske serier" newest first ...) do these
RETIRED_LIBRARY_ROWS = (
    "Anbefalet til dig", "Danske film", "Danske serier",
    # December 2026, after a look at what each row held: the same titles as
    # another row ("Nyeste film" = "Nye udgivelser", "HDR" = "Dolby Vision",
    # "Klar til binge" = "Serier du kan binge", "Trender i verden" = "Top 10
    # serier i dag", "Under 90 minutter" = "Kort og godt"), or titles few
    # would pick ("Bedst bedømte", "80'erne", "90'erne", "Studie i fokus",
    # "Tilfældige forslag", "Tåreperser" with Fight Club). Hyggeren's
    # taste-ranked rows took their place: "Højt bedømte film til dig", "Film
    # fra 80'erne til dig", "Dokumentarer til dig" ...
    "Nyeste film", "HDR", "Tåreperser", "Under 90 minutter", "80'erne", "90'erne",
    "Studie i fokus", "Bedst bedømte", "Tilfældige forslag", "Dokumentarer",
    "Trender i verden denne uge", "Klar til binge", "Dokumentarserier",
)
RETIRED_LIBRARY_TYPES = ("recommended_for_you", "because_you_watched")
# The film page only: Silo's filters found no films on this server ("Nordic
# noir" stays on the start screen and the series page, where it finds some)
RETIRED_MOVIE_ROWS = ("Danske klassikere", "Nordic noir", "Familiefilmaften")


def retired_library_row(title, recipe, page):
    """Whether a library page row (page: "movies", "series" ...) is taken off."""
    return (
        title in RETIRED_LIBRARY_ROWS
        or recipe in RETIRED_LIBRARY_TYPES
        or (page == "movies" and title in RETIRED_MOVIE_ROWS)
    )
RETIRED_HOME_ROWS = (
    # December 2026, second round: Hyggeren's rows do the same better
    # ("Til dig", "Fordi du så", "Jul i Silo", "Top 10 i dag", "Populært på
    # Hyggeren denne uge")
    "Anbefalet til dig",
    "Dagens bedste match til dig",
    "Sæsonens udvalg",
    "Trender i hele verden",
    "Populært på Hyggeren denne måned",
    "Nyeste afsnit",
    "Det ser din husstand",
    "Mest sete på Hyggeren denne uge",
    "Danske film",
    "Danske serier",
    "Nye udgivelser",
    # Anything new, unranked: Hyggeren's "Nyt på Hyggeren til dig" does it by taste
    "Nyt på Hyggeren denne måned",
    "Date night",
    "Ugens genre-roulette",
    "Flot i 4K",
    "Skjulte perler",
    "Instruktør i fokus",
    "Kort og godt",
    "Hyggegensyn",
    "Efter midnat",
    "Skuespiller i fokus",
    "Feel-good",
    "Glemte favoritter",
    "Hjernevridere",
    "På kanten af sædet",
)


# Silo's own rows taken off the start screen by their type (their titles change);
# "Senest udgivet" (Hyggeren's, by release date) took "Nye udgivelser"'s place
RETIRED_HOME_TYPES = ("because_you_watched", "recently_released")


def drop_retired_rows(data):
    """Take RETIRED_HOME_ROWS off a preset's start screen and RETIRED_LIBRARY_ROWS
    off its library pages; return True if it changed."""
    changed = False
    home = (data.get("home") or {}).get("rows")
    if home:
        kept = [
            row for row in home
            if row.get("title") not in RETIRED_HOME_ROWS
            and (row.get("admin") or row.get("recipe")) not in RETIRED_HOME_TYPES
        ]
        if len(kept) != len(home):
            data["home"]["rows"] = kept
            changed = True
    for kind, page in (data.get("libraries") or {}).items():
        rows = (page or {}).get("rows") if isinstance(page, dict) else None
        if not rows:
            continue
        kept = [
            row for row in rows
            if not retired_library_row(row.get("title"), row.get("admin") or row.get("recipe"), kind)
        ]
        if len(kept) != len(rows):
            page["rows"] = kept
            changed = True
    return changed


# Generated per-language rows ("Recently Added in Russian TV") are hidden too
HIDE_EVERYWHERE = ["recently_added"]

DEFAULT_PRESET = {
    "home": {
        # Hidden Gems stays hidden: Hyggeren's own "Skjulte perler" (from
        # Opdag, silo_collections) takes its place
        "hide": [*HIDE_EVERYWHERE, "generated", "hidden_gems"],
        "rows": [
            {"admin": "continue_watching", "continue_type": "watching",
             "title": "Fortsæt med at se"},
            {"recipe": "watchlist", "title": "Din huskeliste"},
            {"recipe": "custom_filter", "title": "Dansk", "item_limit": 30,
             "config": {"groups": [{"match": "all", "rules": [DANISH]}],
                        "library_ids": [], "match": "all",
                        "sort": {"field": "release_date", "order": "desc"}}},
            {"recipe": "trending_on_server", "config": {"window": "24h"},
             "title": "Det ser andre på Hyggeren lige nu"},
            {"admin": "returning_shows", "title": "Nye sæsoner af dine serier"},
            {"recipe": "similar_users_liked", "title": "Folk med din smag elsker"},
            {"recipe": "collection_posters", "title": "Samlinger",
             "config": {"collections": []}, "copy_from_template": 0},
            {"recipe": "collection_posters", "title": "Flere samlinger",
             "config": {"collections": []}, "copy_from_template": 1},
            {"recipe": "custom_filter", "title": "Nordisk",
             "config": _language_filter(languages=NORDIC_LANGUAGES)},
            {"admin": "critically_acclaimed", "title": "Bedst bedømte"},
            {"recipe": "anniversaries", "config": {"milestone_years": 5},
             "title": "Fylder rundt i år"},
            {"recipe": "favorites", "title": "Dine favoritter"},
            {"admin": "continue_watching", "continue_type": "listening",
             "title": "Fortsæt med at lytte"},
            {"recipe": "next_in_series", "title": "Næste lydbog i serien"},
        ],
    },
    # Library pages, by library type; "danish" adds a Danish row to the
    # libraries named in "danish_libraries" (the main Danish-friendly ones)
    "libraries": {
        "movies": {
            "hide": HIDE_EVERYWHERE,
            "rows": [
                {"admin": "continue_watching", "title": "Fortsæt med at se"},
                {"admin": "recently_released", "title": "Nye udgivelser"},
            ],
        },
        "series": {
            "hide": HIDE_EVERYWHERE,
            "rows": [
                {"admin": "continue_watching", "title": "Fortsæt med at se"},
                {"admin": "returning_shows", "title": "Nye sæsoner"},
                {"admin": "custom_filter", "media_scope": "episode",
                 "title": "Nyeste afsnit"},
            ],
        },
        "default": {"hide": HIDE_EVERYWHERE, "rows": []},
    },
    "danish_libraries": [20, 21, 24, 25, 26, 27],
    "settings": {
        "ui.card_overlays_enabled": True,
        "ui.card_overlays": {
            "version": 2,
            # Silo's badge looks: minimal, classic, vibrant, pill, square,
            # plate or band; plate puts each badge on a background
            "preset": "plate",
            "order": [],
            "items": {
                "resolution_hdr": {"enabled": True, "position": "top-left"},
                "original_language": {"enabled": True, "position": "bottom-left"},
                "rating_imdb": {"enabled": True, "position": "bottom-right"},
                "request_status": {"enabled": True, "position": "top-left"},
            },
            # fontWeight: regular, semibold or extrabold; background #RRGGBBAA
            "style": {"shape": "pill", "borderWidth": 0, "fontWeight": "semibold",
                      "background": "#000000B3"},
        },
    },
    # The collection rows' configs, copied from the admin's own start screen
    # (the admin page's "Copy" replaces them); none means no collection rows
    "collection_templates": [{"collections": [{"library_collection_id": "153660047040227138"}, {"library_collection_id": "153660052207609666"}, {"library_collection_id": "153660080745654082"}, {"library_collection_id": "153916212848384188"}, {"library_collection_id": "153660017478772546"}, {"library_collection_id": "153660011573192514"}, {"library_collection_id": "153660009207605058"}, {"library_collection_id": "153659948138538818"}, {"library_collection_id": "153659938005100354"}, {"library_collection_id": "153659923207595842"}, {"library_collection_id": "153659906413602626"}, {"library_collection_id": "153659888680085314"}, {"library_collection_id": "153659884787771202"}, {"library_collection_id": "153629272743871580"}, {"library_collection_id": "153629272290886748"}, {"library_collection_id": "153629271804347484"}, {"library_collection_id": "153629271368139868"}, {"library_collection_id": "153629270898377820"}, {"library_collection_id": "153916212630280380"}, {"library_collection_id": "153660136513120066"}, {"library_collection_id": "153660130808866626"}, {"library_collection_id": "153660120742537026"}, {"library_collection_id": "153660115692595010"}, {"library_collection_id": "153660099636799298"}, {"library_collection_id": "153660093982877506"}, {"library_collection_id": "153660065595828034"}, {"library_collection_id": "153660057274328898"}, {"library_collection_id": "153660040580998978"}, {"library_collection_id": "153660033115137858"}, {"library_collection_id": "153660022545491778"}]}, {"collections": [{"library_collection_id": "153629329618633820"}, {"library_collection_id": "153629330138727516"}, {"library_collection_id": "153629330558157916"}, {"library_collection_id": "153629331027919964"}, {"library_collection_id": "153629331548013660"}, {"library_collection_id": "153629332504314972"}, {"library_collection_id": "153629333024408668"}, {"library_collection_id": "153629333494170716"}, {"library_collection_id": "153631455107370201"}, {"library_collection_id": "153659809525180226"}, {"library_collection_id": "153659836838487874"}, {"library_collection_id": "153659867373020994"}, {"library_collection_id": "153659873077274434"}, {"library_collection_id": "153659876499826498"}, {"library_collection_id": "153659878378874690"}, {"library_collection_id": "153659891683206978"}, {"library_collection_id": "153659903595030338"}, {"library_collection_id": "153659908510754626"}, {"library_collection_id": "153659915506853698"}, {"library_collection_id": "153659945101862722"}, {"library_collection_id": "153659925204084546"}]}],
}


add_smart_lists(DEFAULT_PRESET)


# English names for the built-in rows, for profiles whose TrackHyggeren user
# uses English. A row in a saved preset can also carry its own "title_en".
EN_TITLES = {
    "80'erne": "The 80s",
    "90'erne": "The 90s",
    "Anbefalet til dig": "Recommended for you",
    "Animation for hele familien": "Animation for the whole family",
    "Bedst bedømte": "Top rated",
    "Britiske serier": "British series",
    "Dagens bedste match til dig": "Today's best match for you",
    "Dansk": "Danish",
    "Danske film": "Danish films",
    "Danske klassikere": "Danish classics",
    "Danske serier": "Danish series",
    "Date night": "Date night",
    "Det ser andre på Hyggeren lige nu": "What others on Hyggeren are watching now",
    "Det ser din husstand": "What your household is watching",
    "Din huskeliste": "Your watchlist",
    "Dine favoritter": "Your favourites",
    "Dokumentarer": "Documentaries",
    "Dokumentarserier": "Documentary series",
    "Dolby Vision": "Dolby Vision",
    "Efter midnat": "After midnight",
    "Familiefilmaften": "Family film night",
    "Feel-good": "Feel-good",
    "Flere samlinger": "More collections",
    "Flot i 4K": "Beautiful in 4K",
    "Folk med din smag elsker": "People with your taste love",
    "Fortsæt med at lytte": "Continue listening",
    "Fortsæt med at se": "Continue watching",
    "Fylder rundt i år": "Anniversaries this year",
    "Glemte favoritter": "Forgotten favourites",
    "HDR": "HDR",
    "Hjernevridere": "Mind-benders",
    "Hyggegensyn": "Cosy rewatches",
    "Instruktør i fokus": "Director in focus",
    "Klar til binge": "Ready to binge",
    "Klassikere": "Classics",
    "Kort og godt": "Short and sweet",
    "Mest sete denne måned": "Most watched this month",
    "Mest sete på Hyggeren denne uge": "Most watched on Hyggeren this week",
    "Nordic noir": "Nordic noir",
    "Nordisk": "Nordic",
    "Nye afsnit denne uge": "New episodes this week",
    "Nye sæsoner af dine serier": "New seasons of your series",
    "Nye sæsoner": "New seasons",
    "Nye udgivelser": "New releases",
    "Nyeste afsnit": "Latest episodes",
    "Nyeste film": "Latest films",
    "Nyt i 4K": "New in 4K",
    "Nyt på Hyggeren denne måned": "New on Hyggeren this month",
    "Næste lydbog i serien": "Next audiobook in the series",
    "Populært på Hyggeren denne måned": "Popular on Hyggeren this month",
    "Populært på denne server": "Popular on this server",
    "På kanten af sædet": "On the edge of your seat",
    "Samlinger": "Collections",
    "Skjulte perler": "Hidden gems",
    "Skuespiller i fokus": "Actor in focus",
    "Stille søndag": "Quiet Sunday",
    "Studie i fokus": "Studio in focus",
    "Sæsonens udvalg": "Seasonal picks",
    "Tilfældige forslag": "Random picks",
    "Trender i hele verden": "Trending worldwide",
    "Trender i verden denne uge": "Trending worldwide this week",
    "Tåreperser": "Tearjerkers",
    "Ugens genre-roulette": "Genre roulette of the week",
    "Under 90 minutter": "Under 90 minutes",
}


def row_title(entry, language="da"):
    """A row's name in the language: Danish as written, or English."""
    title = entry.get("title", "")
    if not (language or "da").startswith("en"):
        return title
    return entry.get("title_en") or EN_TITLES.get(title, title)


def _is_generated(section):
    config = section.get("config") or {}
    return bool(config.get("generated_source") or config.get("generated_kind"))


def _admin_matches(section, entry):
    if section.get("is_custom") or section.get("section_type") != entry["admin"]:
        return False
    config = section.get("config") or {}
    for key in ("continue_type", "media_scope"):
        if key in entry and config.get(key) != entry[key]:
            return False
    return not _is_generated(section)


def build_overrides(sections, page, *, library_id=None, preset=None, language="da"):
    """Return the profile overrides that give a page the preset's rows.

    sections: the page's rows as /profile/sections/settings lists them.
    """
    preset = preset or DEFAULT_PRESET
    hide = set(page.get("hide", []))
    admin_sections = [s for s in sections if not s.get("is_custom")]
    used = set()
    overrides = []

    for entry in page.get("rows", []):
        only = entry.get("only_libraries")
        # Silo answers library IDs as text; presets may list them as numbers
        if only and str(library_id) not in {str(i) for i in preset.get(only, [])}:
            continue
        if "admin" in entry:
            section = next(
                (
                    s
                    for s in admin_sections
                    if s["id"] not in used and _admin_matches(s, entry)
                ),
                None,
            )
            if section is None:
                continue
            used.add(section["id"])
            overrides.append(
                {
                    "id": str(uuid.uuid4()),
                    "section_id": section["id"],
                    "position": len(overrides),
                    "hidden": False,
                    "removed": False,
                    "title": row_title(entry, language),
                },
            )
        else:
            config = copy.deepcopy(entry.get("config", {}))
            template = entry.get("copy_from_template")
            if template is not None:
                templates = preset.get("collection_templates", [])
                if template >= len(templates):
                    continue  # No collections to show
                config = copy.deepcopy(templates[template])
            overrides.append(
                {
                    "id": str(uuid.uuid4()),
                    "section_id": "",
                    "position": len(overrides),
                    "hidden": False,
                    "removed": False,
                    "is_user_added": True,
                    "section_type": entry["recipe"],
                    "title": row_title(entry, language),
                    "featured": False,
                    "item_limit": entry.get("item_limit", 20),
                    "config": config,
                },
            )

    for section in admin_sections:
        if section["id"] in used:
            continue
        hidden = section.get("section_type") in hide or (
            "generated" in hide and _is_generated(section)
        )
        overrides.append(
            {
                "id": str(uuid.uuid4()),
                "section_id": section["id"],
                "position": len(overrides),
                "hidden": hidden,
                "removed": False,
                "title": "",
            },
        )
    return overrides


OWN_ROWS_AFTER = 2  # The user's own collection rows go after the first preset rows


def _own_collection_rows(session, profile_id, params):
    """The page's rows that show one of the user's own collections.

    These are rows the user made in Silo, and Hyggeren's rows from
    TrackHyggeren. Removed and hidden ones are kept as they are, so a row
    the user took away stays away.
    """
    try:
        status, body = session.get("/profile/sections", profile_id=profile_id, **params)
    except Exception:  # noqa: BLE001 - keeping them is a courtesy, not a must
        logger.info("Could not read the current rows for %s", profile_id)
        return []
    if status != 200 or not isinstance(body, dict):  # noqa: PLR2004
        return []
    return [
        row
        for row in body.get("items") or []
        if ((row.get("config") or {}).get("user_collection_id"))
    ]


def keep_own_collections(overrides, own):
    """Put the user's own collection rows back among the preset's rows."""
    if not own:
        return overrides
    keys = (
        "id", "section_id", "hidden", "removed", "is_user_added",
        "section_type", "title", "featured", "item_limit", "config",
    )
    present = {
        str((o.get("config") or {}).get("user_collection_id"))
        for o in overrides
        if (o.get("config") or {}).get("user_collection_id")
    }
    kept = []
    for row in sorted(own, key=lambda r: r.get("position", 0)):
        collection = str(row["config"]["user_collection_id"])
        if collection in present:
            continue
        present.add(collection)
        kept.append({k: row[k] for k in keys if k in row})
    at = min(OWN_ROWS_AFTER, len(overrides))
    result = overrides[:at] + kept + overrides[at:]
    for position, override in enumerate(result):
        override["position"] = position
    return result


def _library_page(preset, library):
    kind = library.get("type") or ""
    pages = preset.get("libraries", {})
    return pages.get(kind) or pages.get("default") or {"rows": [], "hide": []}


def _problem(body):
    if isinstance(body, dict):
        return body.get("detail") or body.get("title") or str(body)[:300]
    return str(body)[:300]


def apply(session, profile_id=None, preset=None, language="da"):
    """Give one profile the preset's pages and badges; return a step report.

    Row names are Danish, or English when language is English.
    Each report line is (step, ok, detail). Nothing is undone when a step
    fails; the other steps still run.
    """
    preset = preset or DEFAULT_PRESET
    profile_id = profile_id or session.account.profile_id
    report = []

    def put_page(name, scope, page, library_id=None):
        params = {"scope": scope}
        if library_id is not None:
            params["library_id"] = library_id
        status, body = session.get(
            "/profile/sections/settings",
            profile_id=profile_id,
            **params,
        )
        if status != 200:  # noqa: PLR2004
            report.append((name, False, f"read {status}: {_problem(body)}"))
            return
        overrides = build_overrides(
            body.get("items", []),
            page,
            library_id=library_id,
            preset=preset,
            language=language,
        )
        overrides = keep_own_collections(overrides, _own_collection_rows(session, profile_id, params))
        status, body = session.put(
            "/profile/sections",
            {"overrides": overrides},
            profile_id=profile_id,
            **params,
        )
        ok = status in (200, 204)
        report.append(
            (name, ok, f"{len(overrides)} rows" if ok else f"{status}: {_problem(body)}"),
        )

    home = preset["home"]
    home = {**home, "rows": [r for r in home.get("rows", []) if r.get("title") not in RETIRED_HOME_ROWS]}
    put_page("home", "home", home)

    status, libraries = session.get("/user/libraries", profile_id=profile_id)
    for library in (libraries or {}).get("items", []) if status == 200 else []:  # noqa: PLR2004
        put_page(
            f"library {library.get('name')}",
            "library",
            _library_page(preset, library),
            library_id=library.get("id"),
        )

    for key, value in preset.get("settings", {}).items():
        status, body = session.put(
            f"/settings/values/{key}",
            {"value": value},
            profile_id=profile_id,
            scope="profile",
        )
        ok = status in (200, 204)
        report.append((key, ok, "" if ok else f"{status}: {_problem(body)}"))
    return report


def collection_templates(session, profile_id=None):
    """Return the collection rows' configs on a profile's start screen."""
    status, body = session.get(
        "/profile/sections",
        profile_id=profile_id,
        scope="home",
    )
    if status != 200:  # noqa: PLR2004
        return []
    return [
        item.get("config") or item.get("user_config") or {}
        for item in body.get("items", [])
        if (item.get("section_type") or item.get("user_section_type"))
        == "collection_posters"
    ]


def card_overlays(session, profile_id=None):
    """Return a profile's own poster badge settings, or None."""
    status, body = session.get(
        "/settings/values",
        profile_id=profile_id,
        keys=["ui.card_overlays", "ui.card_overlays_enabled"],
        scope="profile",
    )
    if status != 200 or not isinstance(body, dict):  # noqa: PLR2004
        return None
    return body
