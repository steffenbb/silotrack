"""SiloTrack's rows on the Silo start screen, and lists shown in Silo.

Silo's API keys cannot touch personal collections, so this signs in with
the login SiloTrack keeps for the user (users.silo_onboarding.
stored_password) once a day, and:

- keeps personal collections filled: "Til dig" (from the taste model,
  a new mix every hour), "Fordi du så X" (from the user's
  ratings), "Dine venner anbefaler", a seasonal row (Christmas in
  December, horror in October, family films the rest of the year) and
  "Bedst på SiloTrack";
- puts "Film til dig" and "Serier til dig" on the film and series
  library pages, also with a new mix every hour;
- puts a start screen row for each on the profile's home, after the first
  two rows, unless the user removed it there (then it stays removed);
- syncs the SiloTrack lists the user chose to show in Silo, both ways:
  what was added or removed on either side since the last sync is done on
  the other side too.

Users without a kept login, or who turned the rows off, are left alone.
"""

import logging
import re
import uuid
from contextlib import contextmanager

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from integrations import silo_catalog

logger = logging.getLogger(__name__)

# The start screen's rows, as "kind" or "kind:number": "Til dig" (the
# Silo side of Opdag's "Bedste match"), then every row of Opdag except
# "Fra din Planlagt-liste" (the watchlist is in Silo already) and today's
# single pick. Filled in this order; a title shows in one row only.
HOME_ROWS = (
    "foryou",
    "after",
    "because",
    "because:2",
    "because:3",  # "Fordi du så X"
    "taste",
    "taste:2",
    "taste:3",  # the user's taste groups (taste_model.interests): "Mere som X og Y"
    "theme:1",
    "theme:2",
    "theme:3",
    "theme:4",
    "theme:5",  # "Fordi du kan lide X"
    "theme:6",  # (themes, moods and genre rows like "koreanske thrillere")
    "new",  # "Nyt på Silo til dig"
    "top10",  # "Top 10 i dag": TMDB's and Trakt's trending titles that Silo has
    "hot",  # "Hot lige nu til dig": what is hot now (SiloTrack, TMDB, Trakt) that fits the user
    "occasion",  # the evening's row: "Fredagsfilm", "Søndagshygge" ...
    "unfinished",  # started and left a while ago
    "actor",
    "director",  # "Mere med X" / "Mere fra X": who turns up most in what the user sees
    "series",  # the next film of a film series under way
    "two",  # "Til dig og <ven>"
    "people",  # new titles by people the user follows
    "friends",
    "klassikere",
    "boble",  # ("kort" became the weeknight "occasion" row)
    "gems",
    "season",  # December and October only
    "popular",
    "top",
    "released",  # "Senest udgivet": films and series by release date (instead of Silo's "Nye udgivelser")
    "listed",  # "Fordi du tilføjede X til din liste"
    "rewatch",  # "Se dem igen"
    "binge",
    "mini",  # finished series to binge; one-season miniseries
    "truestory",
    "books",
    "awards",  # TMDB keywords
)
MANAGED = tuple(dict.fromkeys(row.partition(":")[0] for row in HOME_ROWS))
OPDAG_PRESETS = (
    "kort",
    "klassikere",
    "boble",
)  # ("kort" only on rows kept from before)
SCOPED_ROWS = 7  # "Fordi du så" / theme rows worked out for a page, before the start screen's are left out
NEW_DAYS = 30  # "Nye film til dig": what Silo added in this many days
# Kinds no longer made on the start screen; their old rows are taken down
RETIRED_KINDS = ("kort",)
# "Til dig" rows on the library pages: kind -> (media type, Silo library types)
LIBRARY_ROWS = {
    "foryou-movie": ("movie", ("movies", "movie")),
    "foryou-tv": ("tv", ("series", "shows", "tv")),
}
# The rows of each library page, after its "Til dig" row: "<type>.<home row kind>"
# is the start screen's row worked out for films or series only
LIBRARY_PAGES = {
    "movie": (
        "foryou-movie",
        "movie.top10",
        "movie.occasion",
        "movie.because:1",
        "movie.because:2",
        "movie.taste:1",
        "movie.taste:2",
        "movie.theme:1",
        "movie.theme:2",
        "movie.theme:3",
        "movie.new",
        "movie.actor",
        "movie.director",
        "movie.gems",
        "movie.danish",
        "movie.listed",
        "movie.rewatch",
        "movie.truestory",
        "movie.books",
        "movie.awards",
        "movie.toprated",
        "movie.nineties",
        "movie.eighties",
        "movie.docs",
    ),
    "tv": (
        "foryou-tv",
        "tv.top10",
        "tv.unfinished",
        "tv.because:1",
        "tv.because:2",
        "tv.taste:1",
        "tv.taste:2",
        "tv.theme:1",
        "tv.theme:2",
        "tv.theme:3",
        "tv.new",
        "tv.actor",
        "tv.gems",
        "tv.danish",
        "tv.listed",
        "tv.rewatch",
        "tv.binge",
        "tv.mini",
        "tv.truestory",
        "tv.books",
        "tv.toprated",
        "tv.docs",
    ),
}
LIBRARY_PAGE_ROWS = tuple(row for rows in LIBRARY_PAGES.values() for row in rows)
LIBRARY_KINDS = tuple(dict.fromkeys(row.partition(":")[0] for row in LIBRARY_PAGE_ROWS))
PAGE_TYPES = {
    "movie": LIBRARY_ROWS["foryou-movie"][1],
    "tv": LIBRARY_ROWS["foryou-tv"][1],
}
# Rows whose titles may show in other rows too (Netflix's Top 10 is on every page)
SHARED_TITLES = ("top10", "released", "danish", "rewatch")
ROTATING = ("foryou", *LIBRARY_ROWS)
LIBRARY_ROW_POSITION = 1  # after the library page's first row
ROW_SIZE = 50  # titles in each row; Silo allows up to 500
MIN_ITEMS = 4
HAS_ITEMS_KEY = "silo-has-items-{profile}-{library}-{section}"
HAS_ITEMS_SECONDS = 20 * 60 * 60
EMPTY_SECONDS = 3 * 60 * 60
ROTATING_REFILL = (
    30  # a "Til dig" row shorter than this is filled again within its window
)
MIN_ROW_CLEAR = 8  # a row keeps titles other rows show when fewer than this are left
# Where the rows go on the start screen: after "continue" and the watchlist
ROW_POSITION = 2


class SyncError(Exception):
    """Silo refused a step; the message says which."""


# Signing in -------------------------------------------------------------------------


@contextmanager
def signed_in(user):
    """A Silo session as the user, or None when no login is kept."""
    from integrations import silo_onboard
    from users import silo_onboarding

    login = silo_onboarding.stored_password(user)
    if login is None or not user.silo_profile_id:
        yield None
        return
    password, username = login
    with silo_onboard.SiloSession(username, password) as session:
        yield session


class Remote:
    """The user's personal Silo collections, through a signed-in session."""

    def __init__(self, session, profile_id):
        """Use the session as the given profile."""
        self.session = session
        self.profile_id = profile_id
        self.deleted = set()  # collections deleted in this sync; their rows go too

    def _call(self, method, path, payload=None, headers=None, **params):
        if headers:
            params["headers"] = headers
        status, body = self.session.call(
            method, path, payload, profile_id=self.profile_id, **params
        )
        if status >= 400:
            detail = (
                body.get("detail") or body.get("title")
                if isinstance(body, dict)
                else body
            )
            msg = f"{method} {path}: {status} {str(detail)[:200]}"
            raise SyncError(msg)
        return body

    def missing(self, collection_ids):
        """Those of collection_ids Silo no longer has (404), each looked up once per sync."""
        known = self.__dict__.setdefault("_missing", {})
        for collection_id in set(collection_ids) - set(known):
            try:
                self._call("GET", f"/collections/{collection_id}/items", limit=1)
                known[collection_id] = False
            except SyncError as error:
                known[collection_id] = ": 404 " in str(error)
        return {c for c in collection_ids if known.get(c)}

    def ids(self):
        """The ids of the profile's own collections."""
        body = self._call("GET", "/collections") or {}
        return {
            str(c["id"])
            for c in body.get("items") or []
            if str(
                c.get("creator_profile_id") or c.get("profile_id") or self.profile_id
            )
            == str(self.profile_id)
        }

    def create(self, name, description=""):
        """Make a manual collection; return its id."""
        body = self._call(
            "POST",
            "/collections",
            {
                "name": name,
                "description": description,
                "collection_type": "manual",
                "is_shared": False,
            },
        )
        return str(body["id"])

    def rename(self, collection_id, name, description=None):
        """Change a collection's name (and description, when given)."""
        body = {"name": name}
        if description:
            body["description"] = description
        try:
            self._call(
                "PATCH",
                f"/collections/{collection_id}",
                body,
                headers={"If-Match": "*"},
            )
        except SyncError:
            if not description:
                raise
            self._call(
                "PATCH",
                f"/collections/{collection_id}",
                {"name": name},
                headers={"If-Match": "*"},
            )

    def items(self, collection_id):
        """The collection's content ids, in order."""
        found, cursor = [], None
        while True:
            params = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            body = (
                self._call("GET", f"/collections/{collection_id}/items", **params) or {}
            )
            found += [str(i["media_item_id"]) for i in body.get("items") or []]
            cursor = (body.get("page") or {}).get("next_cursor")
            if not cursor:
                return found

    def put(self, collection_id, content_id, position):
        """Add a title (or move it) to a position."""
        self._call(
            "PUT",
            f"/collections/{collection_id}/items/{content_id}",
            {"position": position},
        )

    def order(self, collection_id, ids):
        """Put the collection's titles in this order in one call."""
        current = self._call("GET", f"/collections/{collection_id}/items/order") or {}
        if set(current.get("ordered_ids") or ()) != set(ids):
            msg = "the order call names titles by other ids"
            raise SyncError(msg)
        self._call(
            "PUT",
            f"/collections/{collection_id}/items/order",
            {"ordered_ids": list(ids)},
            headers={"If-Match": "*"},
        )

    def remove(self, collection_id, content_id):
        """Take a title out."""
        self._call("DELETE", f"/collections/{collection_id}/items/{content_id}")

    def delete(self, collection_id):
        """Delete a collection."""
        self._call("DELETE", f"/collections/{collection_id}", headers={"If-Match": "*"})
        self.deleted.add(str(collection_id))

    def home_rows(self):
        """The start screen's rows as the profile overrides them."""
        body = self._call("GET", "/profile/sections", scope="home") or {}
        return body.get("items") or []

    def save_home_rows(self, rows):
        """Replace the start screen's rows."""
        self._call(
            "PUT", "/profile/sections", {"overrides": sendable(rows)}, scope="home"
        )

    def sections(self, library_id=None):
        """The page's sections as Silo has them: section_id -> section."""
        params = (
            {"scope": "home"}
            if library_id is None
            else {"scope": "library", "library_id": library_id}
        )
        try:
            body = self._call("GET", "/profile/sections/settings", **params) or {}
        except SyncError as error:
            logger.info("Silo sections: %s", error)
            return {}
        return {str(s.get("id")): s for s in body.get("items") or [] if s.get("id")}

    def has_items(self, section_id, library_id=None):
        """Whether one of Silo's own rows shows anything on the page; None when Silo did not say.

        Kept a while (a row with titles a day, an empty one three hours, so a
        "Fortsæt med at se" that fills up comes back with the next sync).
        """
        key = HAS_ITEMS_KEY.format(
            profile=self.profile_id, library=library_id or "home", section=section_id
        )
        found = cache.get(key)
        if found is not None:
            return found
        try:
            if library_id is None:
                body = (
                    self._call(
                        "GET", f"/home/sections/{section_id}/items", item_limit=1
                    )
                    or {}
                )
            else:
                body = (
                    self._call(
                        "GET",
                        f"/library/{library_id}/sections/{section_id}/items",
                        item_limit=1,
                    )
                    or {}
                )
            found = (
                bool(body.get("items") or body.get("collections"))
                if isinstance(body, dict)
                else False
            )
        except SyncError as error:
            if ": 404 " not in str(error):
                return None
            found = False  # Silo has nothing for the row here ("No operation", "Section not found")
        cache.set(key, found, HAS_ITEMS_SECONDS if found else EMPTY_SECONDS)
        return found

    def libraries(self):
        """The profile's libraries: [{"id", "name", "type"}]."""
        body = self._call("GET", "/user/libraries") or {}
        return body.get("items") or []

    def library_rows(self, library_id):
        """A library page's rows as the profile overrides them."""
        body = (
            self._call(
                "GET", "/profile/sections", scope="library", library_id=library_id
            )
            or {}
        )
        return body.get("items") or []

    def save_library_rows(self, library_id, rows):
        """Replace a library page's rows."""
        self._call(
            "PUT",
            "/profile/sections",
            {"overrides": sendable(rows)},
            scope="library",
            library_id=library_id,
        )


# What the managed rows hold ----------------------------------------------------------


def _silo_ids(rows):
    return [r["silo"].content_id for r in rows if r.get("silo")]


def rotating_name(kind):
    """The row name of a "Til dig" kind, in the active language."""
    return {
        "foryou": _("Til dig"),
        "foryou-movie": _("Film til dig"),
        "foryou-tv": _("Serier til dig"),
    }[kind]


def _split(row):
    """("theme", "2") for "theme:2"; ("foryou", "") for "foryou"."""
    kind, _sep, key = row.partition(":")
    return kind, key


def _number(key):
    return int(key) if key.isdigit() else 1


def _ids(cards):
    return [c.title.content_id for c in cards or () if getattr(c, "title", None)]


def _keep_slots(found, heading, kind, memo, label=None):
    """found in an order where a row keeps the slot ("theme:3") it has in Silo.

    The rows turn every hour; one that is still made stays in its collection,
    so a sync that takes a while never shows one row's name over another's
    titles. memo["names"] is {row: name it has now}; heading gives a row's name,
    label (when given) what it is about, so "Kun film: superhelte" this hour
    keeps the row "Fordi du kan lide superhelte" had.
    """
    slots = {}
    for row, name in (memo.get("names") or {}).items():
        row_kind, key = _split(row)
        if row_kind == kind:
            slots.setdefault(str(name), _number(key))
    if not slots:
        return found
    placed, rest = [None] * len(found), []
    for item in found:
        slot = slots.get(str(heading(item)))
        if slot and slot <= len(found) and placed[slot - 1] is None:
            placed[slot - 1] = item
        else:
            rest.append(item)
    if label is not None:
        # The same theme under another cut: the row whose name ends with what it is about
        later = []
        for item in rest:
            about = str(label(item) or "").casefold()
            slot = next(
                (
                    n
                    for name, n in slots.items()
                    if about
                    and n <= len(found)
                    and placed[n - 1] is None
                    and name.casefold().endswith(about)
                ),
                None,
            )
            if slot is None:
                later.append(item)
            else:
                placed[slot - 1] = item
        rest = later
    others = iter(rest)
    return [item if item is not None else next(others) for item in placed]


def _slot_item(rows, row, heading, memo):
    """The item of rows ("theme:3" -> the third) a row made anew this sync gets.

    Rows kept this sync (memo["kept"]) hold their theme or seed, so the row
    takes one none of them shows; a row made anew because its time was up
    (memo["aging"]) takes another than its own, so its end of life brings
    something new. Without kept rows this is plainly the n-th item.
    """
    kind, key = _split(row)
    kept = memo.get("kept") or {}
    taken = {
        name
        for other, name in kept.items()
        if _split(other)[0] == kind and other != row
    }
    used = memo.setdefault("slot-used", {}).setdefault(kind, set())
    names = memo.get("names") or {}
    # Themes and seeds whose time is up sit this sync out, in every row of the kind
    ended = {
        str(names[other])
        for other in (memo.get("aging") or ())
        if _split(other)[0] == kind and names.get(other)
    }
    avoid = taken | used | ended
    n = _number(key)
    order = rows[n - 1 : n] + rows[: n - 1] + rows[n:] if len(rows) >= n else list(rows)
    for item in order:
        name = str(heading(item))
        if name not in avoid:
            used.add(name)
            return item
    return None


# Themes the start screen's fixed rows already are: "Baseret på en sand historie", "Baseret på en bog".
PAGE_THEMES = frozenset({"sande", "boeger"})


def _page_claims(memo):
    """Theme keys and tags the start screen's rows above the theme rows already say: the
    taste rows (made now, or kept with their name) and PAGE_THEMES. Theme rows leave
    them out, so the page does not say superheroes twice."""
    from app import discover_more

    taste = memo.get("taste") or []
    kept = [
        name
        for row, name in (memo.get("kept") or {}).items()
        if _split(row)[0] == "taste"
    ]
    claims = set(PAGE_THEMES) | discover_more.claimed_tags(
        [r["heading"] for r in taste] + kept
    )
    for r in taste:
        claims |= set(r.get("tags") or ())
    return frozenset(claims)


def wanted(user, row, previous=(), skip=(), memo=None):
    """(name, content ids) for a managed row, or None when there is none now.

    row: a HOME_ROWS entry or a library row kind. previous: what the row
    held, so a "Til dig" row's new mix differs. skip: titles other rows on
    the same screen show already. memo: a dict shared by one sync, so rows
    that come from one list ("Fordi du så" 1-3) work it out once.
    """
    from app import discover, discover_more, taste_model

    memo = {} if memo is None else memo
    kind, key = _split(row)
    if "." in kind:
        scope, base = kind.split(".", 1)
        scoped = memo.setdefault(f"scope-{scope}", {})
        scoped.setdefault(
            "names",
            {
                r.split(".", 1)[1]: name
                for r, name in (memo.get("names") or {}).items()
                if r.startswith(f"{scope}.")
            },
        )
        # Kept and ageing rows of this page, by their rows without the page ("theme:2")
        scoped.setdefault(
            "kept",
            {
                r.split(".", 1)[1]: name
                for r, name in (memo.get("kept") or {}).items()
                if r.startswith(f"{scope}.")
            },
        )
        scoped.setdefault(
            "aging",
            {
                r.split(".", 1)[1]
                for r in (memo.get("aging") or ())
                if r.startswith(f"{scope}.")
            },
        )
        with discover.media_scope(scope):
            return _scoped(user, scope, base, key, skip, scoped)
    if kind in ROTATING:
        media_type = LIBRARY_ROWS[kind][0] if kind in LIBRARY_ROWS else None
        return rotating_name(kind), taste_model.rotation(
            user, media_type, ROW_SIZE, previous, skip=skip
        )
    if kind == "after":
        found = discover_more.after_row(user, size=ROW_SIZE)
        if found is None:
            return None
        return _("Efter %(title)s") % {"title": found["seed"].title}, _ids(
            found["cards"]
        )
    if kind == "because":
        if "rated" not in memo:
            memo["rated"] = _keep_slots(
                discover_more.rated_rows(user, size=ROW_SIZE),
                lambda r: _("Fordi du så %(title)s") % {"title": r["seed"].title},
                "because",
                memo,
            )
        found = _slot_item(
            memo["rated"],
            row,
            lambda r: _("Fordi du så %(title)s") % {"title": r["seed"].title},
            memo,
        )
        if found is None:
            return None
        return _("Fordi du så %(title)s") % {"title": found["seed"].title}, _ids(
            found["cards"]
        )
    if kind == "taste":
        if "taste" not in memo:
            memo["taste"] = _keep_slots(
                discover_more.taste_rows(user, size=ROW_SIZE),
                lambda r: r["heading"],
                "taste",
                memo,
            )
        found = _slot_item(memo["taste"], row, lambda r: r["heading"], memo)
        if found is None:
            return None
        return found["heading"], _ids(found["cards"])
    if kind == "theme":
        if "themes" not in memo:
            memo["themes"] = _keep_slots(
                discover_more.theme_rows(user, size=ROW_SIZE, avoid=_page_claims(memo)),
                lambda r: r["heading"],
                "theme",
                memo,
                label=lambda r: r.get("label") if not r.get("recent") else None,
            )
        found = _slot_item(memo["themes"], row, lambda r: r["heading"], memo)
        if found is None:
            return None
        memo.setdefault("theme-of", {})[row] = found.get("key")
        return found["heading"], _ids(found["cards"])
    if kind in OPDAG_PRESETS:
        preset = discover.PRESETS[kind]
        return str(preset.get("heading") or preset["label"]), _ids(
            discover_more.preset_row(user, kind, limit=ROW_SIZE)
        )
    if kind == "gems":
        return _("Skjulte perler"), _ids(discover.hidden_gems(user, limit=ROW_SIZE))
    if kind == "new":
        from integrations import silo_new_for_you

        cards = silo_new_for_you.new_for_you(user, limit=ROW_SIZE)
        return _("Nyt på Silo til dig"), [
            c["content_id"] for c in cards if c.get("content_id")
        ]
    if kind == "popular":
        from integrations import silo_home

        rows = silo_home.popular(limit=ROW_SIZE)
        found = silo_catalog.find_many(
            user, [(r["media_type"], str(r["media_id"])) for r in rows]
        )
        ids = [
            found[(r["media_type"], str(r["media_id"]))].content_id
            for r in rows
            if (r["media_type"], str(r["media_id"])) in found
        ]
        return _("Populært på SiloTrack denne uge"), _by_match(user, ids)
    if kind == "people":
        from app import views_discover

        return _("Nyt fra folk du følger"), _ids(
            [a["card"] for a in views_discover.person_alert_cards(user)]
        )
    if kind == "two":
        from users.models import User

        friends = discover_more.friends_for_two(user)
        if not friends:
            return None
        friend_id, friend_name = friends[0]
        friend = User.objects.filter(id=friend_id).first()
        if friend is None:
            return None
        return _("Til dig og %(name)s") % {"name": friend_name}, _ids(
            discover_more.for_two(user, friend, limit=ROW_SIZE)
        )
    if kind == "series":
        rows = discover.collections_in_progress(user)
        if rows is None:
            rows = discover.build_collections(user, limit=ROW_SIZE)
        return _("Næste film i dine filmserier"), [
            r["silo"].content_id for r in rows if r.get("silo")
        ]
    if kind == "friends":
        return _("Dine venner anbefaler"), _silo_ids(
            discover.friends_favourites(user, limit=ROW_SIZE)
        )
    if kind == "top":
        return _("Bedst på SiloTrack"), _silo_ids(
            discover.silotrack_top(user, "all", limit=ROW_SIZE)
        )
    if kind == "season":
        return _season(user)
    if kind in EXTRA_KINDS:
        return _extra(user, kind, None, memo)
    if kind in ("occasion", "unfinished", "actor", "director", "top10", "hot"):
        from integrations import silo_rows_more

        if kind == "occasion":
            return silo_rows_more.occasion(user)
        if kind == "unfinished":
            return silo_rows_more.unfinished(user)
        if kind == "top10":
            return silo_rows_more.top10(user)
        if kind == "hot":
            return silo_rows_more.hot(user)
        return silo_rows_more.person_row(user, "c" if kind == "actor" else "d", memo)
    return None


EXTRA_KINDS = (
    "released",
    "danish",
    "rewatch",
    "listed",
    "binge",
    "mini",
    "truestory",
    "books",
    "awards",
)
# Library pages only (scope needed): in place of Silo's own (silo_preset.RETIRED_LIBRARY_ROWS)
LIBRARY_ONLY_KINDS = ("toprated", "docs", "eighties", "nineties")
DECADES = {"eighties": 1980, "nineties": 1990}


def _extra(user, kind, scope, _memo, home=frozenset(), skip=()):
    """The silo_rows_extra rows; scope keeps them to films or series (a library page)."""
    from integrations import silo_rows_extra

    if kind == "released":
        return silo_rows_extra.released(user, scope)
    if kind == "danish":
        return silo_rows_extra.danish(user, scope) if scope else None
    if kind in LIBRARY_ONLY_KINDS:
        if not scope:
            return None
        if kind in DECADES:
            return silo_rows_extra.decade(user, scope, DECADES[kind], skip=skip)
        return getattr(silo_rows_extra, kind)(user, scope, skip=skip)
    if kind == "rewatch":
        return silo_rows_extra.rewatch(user, scope)
    if kind == "listed":
        rows = [
            row
            for row in silo_rows_extra.listed_rows(user, scope)
            if str(row[0]) not in home
        ]
        return rows[0] if rows else None
    if kind in ("binge", "mini"):
        return getattr(silo_rows_extra, kind)(user) if scope in (None, "tv") else None
    return silo_rows_extra.keyword_row(user, kind, scope, skip=skip)


def _of_type(ids, media_type):
    found = silo_catalog.get_many(ids)
    return [cid for cid in ids if cid in found and found[cid].media_type == media_type]


def _scoped(user, scope, base, key, skip, memo):
    """A start screen row worked out for a library page: films ("movie") or series ("tv") only."""
    from app import discover, discover_more
    from integrations import silo_new_for_you, silo_rows_more

    films = scope == "movie"
    if base == "top10":
        found = silo_catalog.find_many(
            user, [k for k in silo_rows_more.trending() if k[0] == scope]
        )
        ids = [found[k].content_id for k in silo_rows_more.trending() if k in found]
        name = _("Top 10 film i dag") if films else _("Top 10 serier i dag")
        return name, list(dict.fromkeys(ids))[: silo_rows_more.TOP]
    if base == "new":
        titles = silo_new_for_you.from_model(
            user, days=NEW_DAYS, limit=ROW_SIZE, media_type=scope
        )
        if not titles:
            return None
        return (_("Nye film til dig") if films else _("Nye serier til dig")), [
            t.content_id for t, _m in titles
        ]
    if base == "unfinished":
        found = silo_rows_more.unfinished(user)
        return found and (found[0], _of_type(found[1], scope))
    if base in ("actor", "director"):
        return silo_rows_more.person_row(
            user, "c" if base == "actor" else "d", memo, salt=scope
        )
    if base == "occasion":
        return silo_rows_more.occasion(user, skip=skip, media_type=scope)
    if base in (*EXTRA_KINDS, *LIBRARY_ONLY_KINDS):
        if base == "listed":
            from users.models import SiloCollection

            home = set(
                SiloCollection.objects.filter(user=user, kind="listed").values_list(
                    "name", flat=True
                )
            )
        else:
            home = set()
        found = _extra(user, base, scope, memo, home, skip)
        return found and (found[0], _of_type(found[1], scope))
    if base in ("because", "theme"):
        # Other seeds and themes than the start screen's ("Fordi du så X" once)
        if base not in memo:
            from users.models import SiloCollection

            home = set(
                SiloCollection.objects.filter(user=user, kind__in=MANAGED).values_list(
                    "name", flat=True
                )
            )
            if base == "because":
                rows = [
                    (
                        _("Fordi du så %(title)s") % {"title": row["seed"].title},
                        _ids(row["cards"]),
                    )
                    for row in discover_more.rated_rows(user, rows=SCOPED_ROWS)
                ]
            else:
                rows = [
                    (row["heading"], _ids(row["cards"]), row["key"])
                    for row in discover_more.theme_rows(user, rows=SCOPED_ROWS)
                ]
            memo[base] = _keep_slots(
                [row for row in rows if str(row[0]) not in home],
                lambda r: r[0],
                base,
                memo,
            )
        found = _slot_item(memo[base], f"{base}:{key or 1}", lambda r: r[0], memo)
        if found is None:
            return None
        if len(found) > 2:
            memo.setdefault("theme-of", {})[f"{base}:{key or 1}"] = found[2]
        return found[:2]
    if base == "gems":
        name = _("Skjulte filmperler") if films else _("Skjulte serieperler")
        return name, _ids(discover.hidden_gems(user, limit=ROW_SIZE))
    found = wanted(user, f"{base}:{key}" if key else base, skip=skip, memo=memo)
    if found and base == "taste":
        # A taste group's name is made for its films and series alike; on one
        # kind's page it names that kind ("Hævnende krigeres film" on Serier)
        found = (_kind_words(str(found[0]), films), found[1])
    return found and (found[0], _of_type(found[1], scope))


_FILM_WORDS = re.compile(r"\b(film|filmene|movies|films)\b", re.IGNORECASE)
_SERIES_WORDS = re.compile(r"\b(serier|serierne|series|shows)\b", re.IGNORECASE)


def _kind_words(name, films):
    """name with its word for films or series turned into the page's kind."""
    if films:
        return _SERIES_WORDS.sub(
            lambda m: {"serierne": "filmene", "serier": "film"}.get(
                m[1].lower(), "films"
            ),
            name,
        )
    return _FILM_WORDS.sub(
        lambda m: {"filmene": "serierne", "film": "serier"}.get(m[1].lower(), "series"),
        name,
    )


# Christmas is when people watch their favourites again: after the first screen of new
# ones, every SEASON_REWATCH_EVERY-th place is one the user has seen and liked
SEASON_REWATCH_FROM = 10
SEASON_REWATCH_EVERY = 3
SEASON_REWATCH_MOST = 8


def _christmas_favourites(_user, ctx, where, params):
    """The user's liked Christmas titles (taste signals), best liked first, as content ids."""
    from integrations import catalog_store

    store = catalog_store.get()
    liked = [cid for cid, w in sorted(ctx.signals, key=lambda s: -s[1]) if w > 0]
    if store is None or not liked:
        return []
    found = {
        row[0]
        for row in store.rows(
            f"SELECT t.content_id FROM c.titles t WHERE t.content_id IN (SELECT unnest(strs($liked))) AND {where}",
            {**params, "liked": liked},
        )
    }
    return [cid for cid in liked if cid in found][:SEASON_REWATCH_MOST]


def _with_rewatches(ids, again):
    """ids with the titles of again put in from SEASON_REWATCH_FROM on, every few places."""
    ids = [c for c in ids if c not in set(again)]
    out = ids[:SEASON_REWATCH_FROM]
    rest = ids[SEASON_REWATCH_FROM:]
    again = list(again)
    while rest or again:
        if again and (len(out) - SEASON_REWATCH_FROM) % SEASON_REWATCH_EVERY == 0:
            out.append(again.pop(0))
        elif rest:
            out.append(rest.pop(0))
        else:
            out.append(again.pop(0))
    return out


def _season(user):
    from app import discover

    month = timezone.localdate().month
    ctx = discover.context(user)

    def best(where, params=None):
        found = discover.scored_titles(
            user,
            ctx,
            where,
            params,
            order="t.quality + (s.aff + 1) / 4 DESC",
            limit=200,
        )
        return [t.content_id for t, _m in found]

    if month == 12:
        where, params = (
            discover.christmas_where()
        )  # keywords, titles and the checked "jul" tag
        return _("Jul i Silo"), _with_rewatches(
            best(where, params), _christmas_favourites(user, ctx, where, params)
        )
    if month == 10:
        return _("Uhyggelig oktober"), best(
            "list_contains(t.genres, 'Horror') AND coalesce(t.rating, 0) >= 6"
        )
    # The rest of the year the evening's row ("occasion") has the family films
    return None


# Syncing ------------------------------------------------------------------------------


ORDER_UNSUPPORTED_KEY = "silo-order-unsupported"
ORDER_UNSUPPORTED_SECONDS = 24 * 60 * 60


def _apply_fill(remote, collection_id, current, ids):
    wanted_ids = set(ids)
    for content_id in current:
        if content_id not in wanted_ids:
            remote.remove(collection_id, content_id)
    kept = [c for c in current if c in wanted_ids]
    if kept == ids:
        return
    have = set(kept)
    if kept == [c for c in ids if c in have]:
        # Going through the wanted order, everything before a title is in place already
        for position, content_id in enumerate(ids):
            if content_id not in have:
                remote.put(collection_id, content_id, position)
        return
    for content_id in ids:
        if content_id not in have:
            remote.put(collection_id, content_id, len(kept))
            kept.append(content_id)
            have.add(content_id)
    if cache.get(ORDER_UNSUPPORTED_KEY):
        return
    try:
        remote.order(collection_id, ids)
    except SyncError as error:
        cache.set(ORDER_UNSUPPORTED_KEY, True, ORDER_UNSUPPORTED_SECONDS)
        logger.info(
            "Silo row order in one call refused (%s); skipping reorder for 24h",
            error,
        )


def _fill(remote, collection_id, ids, *, known_current=None):
    """Make the collection hold exactly these ids, in this order.

    When known_current is provided and non-empty, diff against it directly to
    skip GET /collections/{id}/items, falling back to a fresh read on write
    error. When kept items are already in order, new ones go straight to their
    position; otherwise new ones append and remote.order() reorders in one call
    (skipping reorder for 24h if Silo refuses the order endpoint).
    """
    if known_current:
        try:
            _apply_fill(remote, collection_id, list(known_current), ids)
            return
        except SyncError:
            pass
    current = remote.items(collection_id)
    _apply_fill(remote, collection_id, current, ids)


def _by_match(user, ids):
    """The same titles, the user's best matches first (a row keeps what it is about)."""
    from app import discover

    if len(ids) < 2:
        return ids
    try:
        ranked = [
            t.content_id
            for t, _m in discover.scored_titles(
                user,
                discover.context(user),
                "t.content_id IN (SELECT unnest(strs($ids)))",
                {"ids": list(ids)},
            )
        ]
    except Exception:
        logger.info("Row order by match for %s", user.id, exc_info=True)
        return ids
    return ranked + [cid for cid in ids if cid not in set(ranked)]


def _description(kind):
    if kind in ROTATING:
        return _(
            "Udvalgt til dig af SiloTrack ud fra det du ser og giver stjerner. "
            "Får et nyt udvalg hver time.",
        )
    if kind == "smart":
        return _(
            "Levende SmartListe fra SiloTrack. Opdaterer sig selv når nye titler lander "
            "eller når du ser noget.",
        )
    return _("Lavet af SiloTrack ud fra Opdag. Skifter med Opdag hver time.")


def _row_text(kind, name):
    """The row's description: a line written for its heading (Mistral, shared), else the plain one."""
    if kind not in ROTATING and kind != "smart":
        from app import ai_text

        try:
            written = ai_text.row_description(name)
        except Exception:
            logger.info("Row description for %r not written", name, exc_info=True)
            written = None
        if written:
            return written
    return _description(kind)


def _ensure_collection(remote, link, name, existing):
    if link.silo_id not in existing:
        link.silo_id = remote.create(name, _row_text(link.kind, name))
        link.members = []
    elif link.name != name:
        remote.rename(link.silo_id, name, _row_text(link.kind, name))
    link.name = name


# Rows whose titles may be ones the user has already started: starting one says nothing of the row
# Rows that show titles the user has seen already (a Christmas row has old favourites)
NOT_COUNTED = (
    "unfinished",
    "top10",
    "popular",
    "released",
    "danish",
    "rewatch",
    "season",
)
# Rows whose order is the point (a ranking, dates, what comes next): their first screen does not turn
KEEP_ORDER = ("unfinished", "top10", "released", "danish", "series", "season", "people")


SEEN_FIRST = 10  # titles of a row a TV shows before the user scrolls
ACTIVE_HOURS = (
    24  # a row counts as seen only while the user has watched something this lately
)
ACTIVE_DAYS = 7  # who watched or signed in this lately is "active"
QUIET_HOURS = 6  # (kept for older callers) the quiet ones' pace

# How often a user's rows are looked at again (hours), by how they watch:
# every few hours around the hours they usually watch and while they watch now,
# less often the rest of the day, and daily for who has been away a while
WATCHING_NOW_HOURS = 3  # watched this lately: prime pace
PRIME_DAYS = 60  # the watching hours are learnt from this many days
PRIME_SHARE = 0.07  # an hour holding this share of their watching is one of theirs
PRIME_MIN = 10  # watches needed before their hours are known
PRIME_BEFORE = 1  # rows freshen this many hours before a usual hour too
PACE_PRIME = 3  # active (ACTIVE_DAYS) during their hours, or watching now
PACE_ACTIVE = 6  # active (ACTIVE_DAYS), outside their hours
PACE_QUIET = 12  # watched or signed in within PACE_QUIET_DAYS
PACE_QUIET_DAYS = 30
PACE_AWAY = 24  # away longer
PRIME_SECONDS = 6 * 60 * 60


def prime_hours(user):
    """The local hours (0-23) the user usually watches in, and the hour before each; empty when not known."""
    from app.models import Episode, Movie

    key = f"silo-prime-hours-{user.id}"
    found = cache.get(key)
    if found is not None:
        return set(found)
    since = timezone.now() - timezone.timedelta(days=PRIME_DAYS)
    times = list(
        Episode.objects.filter(
            related_season__related_tv__user=user, end_date__gte=since
        ).values_list("end_date", flat=True),
    ) + list(
        Movie.objects.filter(user=user, end_date__gte=since).values_list(
            "end_date", flat=True
        )
    )
    counts = {}
    for when in times:
        if when is None:
            continue
        hour = timezone.localtime(when).hour if timezone.is_aware(when) else when.hour
        counts[hour] = counts.get(hour, 0) + 1
    total = sum(counts.values())
    hours = set()
    if total >= PRIME_MIN:
        for hour, n in counts.items():
            if n / total >= PRIME_SHARE:
                hours |= {(hour - back) % 24 for back in range(PRIME_BEFORE + 1)}
    cache.set(key, sorted(hours), PRIME_SECONDS)
    return hours


def sync_every(user, active, recent=None, now=None):
    """Hours between looks at this user's rows now.

    active: the ids of active_users(); recent: of active_users(days=PACE_QUIET_DAYS).
    """
    now = now or timezone.now()
    if _watched_within(user, WATCHING_NOW_HOURS):
        return PACE_PRIME
    if user.id in active:
        return (
            PACE_PRIME
            if timezone.localtime(now).hour in prime_hours(user)
            else PACE_ACTIVE
        )
    if recent is not None and user.id in recent:
        return PACE_QUIET
    return PACE_AWAY


def sync_due(user, active, recent=None, now=None):
    """Whether this hour is one the user's rows are looked at again (spread over the hours by user)."""
    now = now or timezone.now()
    every = sync_every(user, active, recent, now)
    return every <= 1 or (timezone.localtime(now).hour - user.id) % every == 0


def _watched_within(user, hours):
    from app.models import Episode, Movie

    since = timezone.now() - timezone.timedelta(hours=hours)
    return (
        Episode.objects.filter(
            related_season__related_tv__user=user, end_date__gte=since
        ).exists()
        or Movie.objects.filter(user=user, end_date__gte=since).exists()
    )


def active_users(user_ids, days=ACTIVE_DAYS):
    """The ids among user_ids that watched something or signed in in the last days."""
    from app.models import Episode, Movie

    since = timezone.now() - timezone.timedelta(days=days)
    user_ids = list(user_ids)
    found = set(
        get_user_model()
        .objects.filter(id__in=user_ids, last_login__gte=since)
        .values_list("id", flat=True),
    )
    found |= set(
        Episode.objects.filter(
            related_season__related_tv__user_id__in=user_ids, end_date__gte=since
        )
        .values_list("related_season__related_tv__user_id", flat=True)
        .distinct(),
    )
    found |= set(
        Movie.objects.filter(user_id__in=user_ids, end_date__gte=since)
        .values_list("user_id", flat=True)
        .distinct(),
    )
    return found


COUNT_HALF_DAYS = 14  # what a row did counts half after this long


def watching_lately(user):
    """Whether the user watched anything in the last ACTIVE_HOURS (kept ten minutes)."""
    from app.models import Episode, Movie

    key = f"silo-watching-lately-{user.id}"
    found = cache.get(key)
    if found is None:
        since = timezone.now() - timezone.timedelta(hours=ACTIVE_HOURS)
        found = (
            Episode.objects.filter(
                related_season__related_tv__user=user, end_date__gte=since
            ).exists()
            or Movie.objects.filter(user=user, end_date__gte=since).exists()
        )
        cache.set(key, found, 600)
    return found


def _count_started(user, link, ids, theme=None):
    """How the row does: titles it showed that the user has since started, and the titles shown.

    Called when the row gets new titles (ids); a title counts as shown once,
    however many syncs it stays. The recent counts, which silo_layout moves
    rows by, fade and count a title as shown only on the row's first screen
    while the user is watching in Silo: rows that turn every hour are not
    counted as seen through the night.
    """
    from app import discover

    if link.kind.rpartition(".")[2] in NOT_COUNTED:
        return
    now = timezone.now()
    if link.counted_at:
        fade = 0.5 ** (
            max(0.0, (now - link.counted_at).total_seconds())
            / (COUNT_HALF_DAYS * 86400)
        )
        link.shown_recent *= fade
        link.started_recent *= fade
    link.counted_at = now
    before = list(link.members or ())
    if before:
        by_id = silo_catalog.get_many(before)
        seen = discover.context(user).seen
        # A started title counts once, as it leaves the row
        left = set(before) - set(ids)
        started = [
            content_id
            for content_id in before
            if content_id in left
            and content_id in by_id
            and (by_id[content_id].media_type, by_id[content_id].tmdb_id) in seen
        ]
        link.started_count += len(started)
        if started:
            from app import impressions

            impressions.picked_from_rows(user)
        first_started = len(set(started) & set(before[:SEEN_FIRST]))
        link.started_recent += first_started
    else:
        first_started = 0
        started = []
    link.shown_count += len(set(ids) - set(before))
    first_shown = 0
    if watching_lately(user):
        first_shown = len(set(ids[:SEEN_FIRST]) - set(before[:SEEN_FIRST]))
        # A row far down the page is looked at less: it counts as shown that much
        # less, so its start rate is not held against it for where it was placed
        from integrations import silo_layout

        link.shown_recent += first_shown * silo_layout.looked_at(
            row_position(user, link)
        )
        from app import impressions

        impressions.record_silo(user, ids[:SEEN_FIRST])
    if link.kind.rpartition(".")[2].startswith("foryou"):
        from app import taste_model

        # The outside picks of "Til dig" on their own: whether the user takes to them
        picks = taste_model.explore_picks(user)
        shown_picks = (
            len((set(ids[:SEEN_FIRST]) - set(before[:SEEN_FIRST])) & picks)
            if watching_lately(user)
            else 0
        )
        started_picks = (
            len(set(started) & set(before[:SEEN_FIRST]) & picks) if before else 0
        )
        taste_model.count_explore(user, shown_picks, started_picks)
    if theme:
        from app import discover_more

        # By theme too, not only by row: a theme moves between rows
        discover_more.count_theme(
            user.id, _link_row(link), theme, first_shown, first_started
        )


def row_position(user, link):
    """Where the row was on its page when the rows were last ordered (0 = top), or None."""
    from users.models import SiloCollection

    if not link.silo_id:
        return None
    signature = f"c:{link.silo_id}"
    for members in SiloCollection.objects.filter(user=user, kind="layout").values_list(
        "members", flat=True
    ):
        if signature in (members or ()):
            return list(members).index(signature)
    return None


def _link_row(link):
    return f"{link.kind}:{link.key}" if link.key else link.kind


# How long a row lives before it is worked out anew (hours), by kind (a library
# page's "movie.theme" goes by "theme"). Rows that follow the taste closely or
# the news turn sooner; lists that hardly change (klassikere, "Mere med X")
# stay a couple of days. "Til dig" turns by its own window (ROTATING), and a
# row that has gone stale is made again whatever its age (_stale).
ROW_LIFETIME = {
    "after": 24,
    "because": 24,
    "listed": 48,
    "taste": 24,
    "theme": 8,
    "new": 12,
    "top10": 6,
    "hot": 4,
    "occasion": 0,
    "unfinished": 6,
    "actor": 48,
    "director": 48,
    "series": 24,
    "two": 24,
    "people": 12,
    "friends": 24,
    "klassikere": 48,
    "boble": 48,
    "gems": 48,
    "season": 24,
    "popular": 12,
    "top": 48,
    "released": 12,
    "danish": 24,
    "rewatch": 72,
    "binge": 48,
    "mini": 48,
    "truestory": 48,
    "books": 48,
    "awards": 48,
    "toprated": 48,
    "docs": 48,
    "eighties": 72,
    "nineties": 72,
}
ROW_LIFETIME_DEFAULT = 24
LIFETIME_SPREAD = 0.2  # each row lives up to this share longer or shorter, so they do not all go at once
AGED_PER_SYNC = (
    4  # rows past their time made anew in one sync, oldest first (stale ones always)
)
EMPTY_ROW_KEY = "silo-row-empty:{user_id}:{row}"
ROWS_LANGUAGE_KEY = "silo-rows-language:{user_id}"
EMPTY_ROW_SECONDS = 6 * 60 * 60
STALE_SEEN = 3  # this many of a row's first screen watched since: the row is made anew


def lifetime(link):
    """Hours the row lives before it is worked out anew (0: every sync)."""
    import hashlib

    base = ROW_LIFETIME.get(link.kind.rpartition(".")[2], ROW_LIFETIME_DEFAULT)
    if not base:
        return 0.0
    # The same row always gets the same spread, so its end of life does not move each sync
    spin = (
        int(
            hashlib.md5(
                f"{link.user_id}:{_link_row(link)}".encode(), usedforsecurity=False
            ).hexdigest()[:4],
            16,
        )
        / 0xFFFF
    )
    return base * (1 - LIFETIME_SPREAD + 2 * LIFETIME_SPREAD * spin)


def row_age(link, now=None):
    """Hours since the row's titles were chosen, or None for a row never built."""
    when = link.built_at or link.synced_at
    if when is None:
        return None
    return ((now or timezone.now()) - when).total_seconds() / 3600


def _stale(_user, link, seen_ids):
    """Whether the row no longer does its job: titles of its first screen watched since, or too few left."""
    if link.kind.rpartition(".")[2] in NOT_COUNTED:
        return False  # rows meant to hold seen titles
    members = list(link.members or ())
    if len(members) < MIN_ITEMS:
        return True
    return len(set(members[:SEEN_FIRST]) & seen_ids) >= STALE_SEEN


def _seen_ids(user, links):
    """The Silo ids among the rows' titles that the user has watched or marked "Ikke interesseret"."""
    from app import discover

    ctx = discover.context(user)
    ids = {cid for link in links for cid in (link.members or ())}
    by_id = silo_catalog.get_many(list(ids)) if ids else {}
    gone = set(ctx.seen) | set(getattr(ctx, "blocked", ()) or ())
    return {
        cid
        for cid, title in by_id.items()
        if (title.media_type, title.tmdb_id) in gone
        or (title.media_type, str(title.tmdb_id)) in gone
    }


RENEW_KEY = "silo-rows-renew:{user_id}"  # set by the admin: every row made anew at the next sync
RENEW_SECONDS = 2 * 60 * 60


def request_renew(user_id):
    """Every one of the user's rows is made anew at their next sync, whatever its age."""
    cache.set(RENEW_KEY.format(user_id=user_id), True, RENEW_SECONDS)


def due_rows(user, current, rows, existing, now=None):
    """{row: why} for the rows this sync works out anew; the others keep their titles.

    A row is made anew when it is new, broken or no longer in Silo, when it has
    gone stale (_stale), or when its life (lifetime) is over: the AGED_PER_SYNC
    oldest of those, so the screen changes a few rows at a time.
    """
    now = now or timezone.now()
    due, aged = {}, []
    seen_ids = _seen_ids(user, current.values())
    # Names are in the user's language: a new language makes every row anew
    lang_key = ROWS_LANGUAGE_KEY.format(user_id=user.id)
    language = getattr(user, "ui_language", "") or ""
    relabel = cache.get(lang_key) not in (
        None,
        language,
    )  # (noted after the sync, _sync_user)
    renew = bool(
        cache.get(RENEW_KEY.format(user_id=user.id))
    )  # (cleared after the sync, _sync_user)
    empty_keys = {
        row: EMPTY_ROW_KEY.format(user_id=user.id, row=row)
        for row in rows
        if current.get(row) is None and _split(row)[0] not in ROTATING
    }
    empty_cached = cache.get_many(list(empty_keys.values())) if empty_keys else {}
    for row in rows:
        kind, _key = _split(row)
        link = current.get(row)
        if kind in ROTATING:
            continue  # "Til dig" turns by its window
        if link is None and empty_keys.get(row) in empty_cached:
            continue  # had nothing a little while ago
        if (
            link is None
            or not link.silo_id
            or link.silo_id not in existing
            or link.error
        ):
            due[row] = "new"
            continue
        life = lifetime(link)
        age = row_age(link, now)
        if renew:
            due[row] = "renew"
        elif relabel:
            due[row] = "language"
        elif not life or age is None:
            due[row] = "always"
        elif _stale(user, link, seen_ids):
            due[row] = "stale"
        elif age >= life:
            aged.append((age / life, row))
    for _over, row in sorted(aged, reverse=True)[:AGED_PER_SYNC]:
        due[row] = "aged"
    for row in _overlapping(user, current, due):
        due[row] = "overlap"
    return due, seen_ids


def _overlapping(user, current, due):
    """Start screen theme rows kept from before that say what a taste row now says
    ("Fordi du kan lide superhelte" under "Superhelte og rumeventyr"): made anew."""
    from app import discover_more

    names = [
        str(link.name)
        for row, link in current.items()
        if _split(row)[0] == "taste" and link.name
    ]
    claims = frozenset(set(PAGE_THEMES) | discover_more.claimed_tags(names))
    slots = discover_more.theme_stats(user.id).get("slots") or {}
    return [
        row
        for row in current
        if row not in due
        and "." not in row
        and _split(row)[0] == "theme"
        and discover_more._avoided(slots.get(row) or "", claims)
    ]


def sync_managed(user, remote, existing, rows=HOME_ROWS):
    """Fill the managed collections; return the links that have a collection.

    rows: HOME_ROWS (the start screen) or the library rows. A "Til dig" row
    is only given a new mix once per window (an hour); the rest follow
    Opdag and are filled again on each run, their first screen turned
    (impressions.freshen). A row with nothing for it now
    (no friend for "Til jer to", fewer themes) is deleted in Silo.
    """
    from app import taste_model
    from users.models import SiloCollection

    links = []
    window = taste_model.slot()
    memo = {}
    home = rows is HOME_ROWS or set(rows) <= set(HOME_ROWS)
    # A title shows in one row of a screen only: the start screen's rows keep
    # clear of each other (the library pages' rows are on pages of their own)
    kinds = (*MANAGED, *RETIRED_KINDS) if home else (*LIBRARY_ROWS, *LIBRARY_KINDS)
    current = {
        _link_row(link): link
        for link in SiloCollection.objects.filter(user=user, kind__in=kinds)
    }
    # Rows no longer made (an old kind, or "Fordi du så" from Home)
    for row, link in list(current.items()):
        if row not in rows:
            _expire(remote, link, existing)
            del current[row]
    shown = {row: list(link.members or ()) for row, link in current.items()}
    memo["names"] = {row: link.name for row, link in current.items() if link.name}
    if not home:
        # The library pages ("Film til dig") show other titles than the start screen
        shown["home"] = [
            cid
            for members in SiloCollection.objects.filter(
                user=user, kind__in=MANAGED
            ).values_list("members", flat=True)
            for cid in members or ()
        ]
    due, seen_ids = due_rows(user, current, rows, existing)
    # Rows kept this time hold their names: a row made anew takes another theme or seed
    memo["kept"] = {
        row: str(link.name)
        for row, link in current.items()
        if row not in due and link.name
    }
    memo["aging"] = {row for row, why in due.items() if why == "aged"}
    for row in rows:
        kind, key = _split(row)
        link = current.get(row)
        created = link is None
        if created:
            link = SiloCollection(user=user, kind=kind, key=key)
        rotating = kind in ROTATING
        if not rotating and row not in due:
            # Still in its time: the same titles, less those watched since, the first screen turned
            _keep(user, remote, link, row, seen_ids, window)
            shown[row] = list(link.members or ())
            links.append(link)
            continue
        if (
            rotating
            and link.window == window
            and link.silo_id in existing
            and not link.error
            and link.name == rotating_name(kind)
            and len(link.members or ())
            >= ROTATING_REFILL  # a short one is filled again
        ):
            links.append(link)
            continue
        taken = {
            cid for other, members in shown.items() if other != row for cid in members
        }
        if kind.rpartition(".")[2] in SHARED_TITLES:
            taken = set()
        try:
            found = wanted(
                user, row, link.members if rotating else (), skip=taken, memo=memo
            )
            if (
                (found is None or len(found[1]) < MIN_ITEMS)
                and taken
                and (rotating or not home)
            ):
                # "Til dig" and the library rows rather repeat titles of other rows than go
                found = wanted(
                    user, row, link.members if rotating else (), skip=(), memo=memo
                )
        except Exception:
            logger.warning(
                "Silo row %s for %s could not be worked out",
                row,
                user.id,
                exc_info=True,
            )
            if link.silo_id and not link.error:
                links.append(link)  # keep what it shows
            continue
        if found is None or len(found[1]) < MIN_ITEMS:
            if not created:
                _expire(remote, link, existing)
            shown.pop(row, None)
            # Not tried again for a while: nothing to show seldom changes within hours
            cache.set(
                EMPTY_ROW_KEY.format(user_id=user.id, row=row), 1, EMPTY_ROW_SECONDS
            )
            continue
        name, ids = found
        ids = list(dict.fromkeys(ids))
        clear = [cid for cid in ids if cid not in taken]
        # Rather a repeat than a row too short to keep
        ids = (
            clear
            if len(clear) >= MIN_ROW_CLEAR
            else clear + [c for c in ids if c in taken]
        )[:ROW_SIZE]
        if not rotating and kind.rpartition(".")[2] not in KEEP_ORDER:
            from app import impressions

            # The first screen turns every hour, titles passed over move down;
            # the row's own order is kept, so a kept row turns from it each time
            cache.set(
                BASE_ORDER_KEY.format(user_id=user.id, row=row), ids, BASE_ORDER_SECONDS
            )
            ids = impressions.freshen(user, row, ids, window)
        shown[row] = ids
        try:
            known = (
                list(link.members or ())
                if link.silo_id in existing and due.get(row) != "renew"
                else None
            )
            _ensure_collection(remote, link, name, existing)
            _fill(remote, link.silo_id, ids, known_current=known)
            theme = None
            if kind == "theme":
                theme = (memo.get("theme-of") or {}).get(row)
            elif kind.endswith(".theme"):
                # A library page's theme row counts for its theme too
                scoped = memo.get(f"scope-{kind.split('.', 1)[0]}") or {}
                theme = (scoped.get("theme-of") or {}).get(f"theme:{key or 1}")
            _count_started(user, link, ids, theme=theme)
            if rotating:
                link.window = window
            link.members = ids
            link.error = ""
            link.built_at = timezone.now()
        except SyncError as error:
            link.error = str(error)[:300]
            logger.info("Silo row %s for %s: %s", row, user.id, error)
        link.synced_at = timezone.now()
        link.save()
        if link.silo_id and not link.error:
            links.append(link)
    return links


BASE_ORDER_KEY = "silo-row-order:{user_id}:{row}"
BASE_ORDER_SECONDS = 4 * 24 * 60 * 60
KEEP_FRESHEN_HOURS = 12


def _keep(user, remote, link, row, seen_ids, window):
    """A row in its time: drop watched titles immediately, freshen order at most every 12h."""
    base = link.kind.rpartition(".")[2]
    members = list(link.members or ())
    has_seen = base not in NOT_COUNTED and bool(set(members) & seen_ids)
    now = timezone.now()
    last_freshened = link.synced_at or link.built_at
    due_freshen = (
        base not in KEEP_ORDER
        and last_freshened is not None
        and (now - last_freshened).total_seconds() >= KEEP_FRESHEN_HOURS * 3600
    )
    if not has_seen and not due_freshen:
        return
    if due_freshen:
        ordered = cache.get(BASE_ORDER_KEY.format(user_id=user.id, row=row))
        # The row's own order, of the titles it still holds (Silo may have lost some)
        held = set(members)
        ids = [cid for cid in (ordered or members) if cid in held] or members
        ids = [cid for cid in ids if cid not in seen_ids or base in NOT_COUNTED]
        from app import impressions

        ids = impressions.freshen(user, row, ids, window)
    else:
        ids = [cid for cid in members if cid not in seen_ids]
    if ids == members:
        if due_freshen:
            link.synced_at = now
            link.save(update_fields=["synced_at"])
        return
    try:
        _fill(remote, link.silo_id, ids, known_current=members)
    except SyncError as error:
        logger.info("Silo row %s for %s: %s", row, user.id, error)
        return
    link.members = ids
    link.synced_at = now
    link.save(update_fields=["members", "synced_at"])


def _expire(remote, link, existing):
    """Take away a row whose time is over ("Efter X" weeks after the series)."""
    if link.silo_id and link.silo_id in existing:
        try:
            remote.delete(link.silo_id)
        except SyncError as error:
            logger.info("Silo row %s expiring: %s", link.kind, error)
            return
    link.delete()


def place_rows(remote, links, library_id=None, user=None, page=None):
    """Put a row for each collection that has none; rename rows.

    On the start screen, or on a library page when library_id is given. A
    row the user removed or hid in Silo is left as it is. With user, the
    page's rows are then put in a new order for this sync (silo_layout),
    unless the user arranged them by hand. Returns how many rows were added.
    """
    rows = remote.home_rows() if library_id is None else remote.library_rows(library_id)
    first = ROW_POSITION if library_id is None else LIBRARY_ROW_POSITION
    if not rows:
        # A profile without its own rows shows the server's; adding ours
        # alone would hide those, so wait until the preset is applied.
        return 0
    by_collection = {}
    for row in rows:
        config = row.get("config") or row.get("user_config") or {}
        if config.get("user_collection_id"):
            by_collection[str(config["user_collection_id"])] = row
    keys = (
        "id",
        "section_id",
        "position",
        "hidden",
        "removed",
        "is_user_added",
        "section_type",
        "title",
        "featured",
        "item_limit",
        "config",
    )
    overrides = [
        _override(row, keys) for row in sorted(rows, key=lambda r: r.get("position", 0))
    ]
    # Silo refuses the whole page when one collection row names no collection
    # (a list removed under it): leave those out.
    before = len(overrides)
    overrides = [o for o in overrides if o is not None]
    changed = len(overrides) != before
    added = 0
    sections = None
    if library_id is None:
        overrides, changed, sections = _drop_retired(remote, rows, overrides)
    else:
        changed = _hide_library_retired(rows, overrides, page)
    keep, shown = _always_shown(remote, overrides, library_id, sections)
    changed = _hide_empty(remote, user, overrides, library_id, keep) or shown or changed
    gone = set(getattr(remote, "deleted", set()))
    # Rows of collections deleted some other time (a list removed in Silo, an old row kind)
    ours = {link.silo_id for link in links}
    others = {c for c in by_collection if c not in ours and c not in gone}
    if others and hasattr(remote, "missing"):
        gone |= remote.missing(others)
    if gone:
        before = len(overrides)
        overrides = [
            o
            for o in overrides
            if str((o.get("config") or {}).get("user_collection_id") or "") not in gone
        ]
        changed = changed or len(overrides) != before
    for link in links:
        row = by_collection.get(link.silo_id)
        if row is None:
            overrides.insert(
                min(first + added, len(overrides)),
                {
                    "id": str(uuid.uuid4()),
                    "section_id": "",
                    "hidden": False,
                    "removed": False,
                    "is_user_added": True,
                    "section_type": "collection",
                    "title": link.name,
                    "featured": False,
                    "item_limit": ROW_SIZE,
                    "config": {"user_collection_id": link.silo_id},
                },
            )
            added += 1
            changed = True
        else:
            override = next(
                (o for o in overrides if o.get("id") == row.get("id")), None
            )
            if override is None:
                continue
            if override.get("title") != link.name:
                override["title"] = link.name
                changed = True
            if override.get("is_user_added") and override.get("item_limit") != ROW_SIZE:
                override["item_limit"] = ROW_SIZE
                changed = True
    scope = "home" if library_id is None else f"library-{library_id}"
    arranged = None
    if user is not None:
        from integrations import silo_layout
        from users.models import SiloCollection

        known = {
            link.silo_id: link
            for link in SiloCollection.objects.filter(user=user).exclude(silo_id="")
        }
        before = [o.get("id") for o in overrides]
        if sections is None:
            sections = remote.sections(library_id)
        arranged = silo_layout.arrange(user, overrides, scope, known, sections)
        if arranged is not None:
            overrides = arranged
            changed = changed or [o.get("id") for o in overrides] != before
    if changed:
        for position, override in enumerate(overrides):
            override["position"] = position
        if library_id is None:
            remote.save_home_rows(overrides)
        else:
            remote.save_library_rows(library_id, overrides)
    if arranged is not None:
        silo_layout.remember(user, scope, overrides)
    return added


def sendable(rows):
    """The rows as Silo takes them back: no collection row without its collection (Silo refuses the page)."""
    keep = []
    for row in rows:
        config = row.get("config") or row.get("user_config") or {}
        if row.get("section_type") == "collection" and not (
            config.get("user_collection_id") or config.get("library_collection_id")
        ):
            logger.warning(
                "Silo rows: left out a collection row without a collection: %s", row
            )
            continue
        if config and not row.get("config"):
            row = {**row, "config": config}
        keep.append(row)
    return keep


def _override(row, keys):
    """One row as it goes back to Silo: its config from wherever Silo put it; None for a collection row without one."""
    override = {k: row[k] for k in keys if k in row}
    config = row.get("config") or row.get("user_config") or {}
    if config:
        override["config"] = config
    if row.get("section_type") == "collection" and not (
        config.get("user_collection_id") or config.get("library_collection_id")
    ):
        logger.info(
            "Silo rows: dropping collection row without a collection: %s",
            row.get("title"),
        )
        return None
    return override


def _hide_empty(remote, user, overrides, library_id=None, keep=()):
    """Hide Silo's own rows that show nothing on this page; show them again once they do.

    Only rows hidden here are shown again ("emptied" link of the page): a row
    the user or the preset hid stays hidden. Our own rows are left alone.
    Returns whether anything changed.
    """
    if user is None or not hasattr(remote, "has_items"):
        return False
    from users.models import SiloCollection

    scope = "home" if library_id is None else f"library-{library_id}"
    record = SiloCollection.objects.filter(user=user, kind="emptied", key=scope).first()
    emptied = set(record.members if record else ())
    before = set(emptied)
    changed = False
    for override in overrides:
        row_id = override.get("id")
        if override.get("removed") or (override.get("config") or {}).get(
            "user_collection_id"
        ):
            continue
        if row_id in keep:  # continue watching and the watchlist: always shown
            emptied.discard(row_id)
            continue
        if override.get("hidden") and row_id not in emptied:
            continue
        section = override.get("section_id") or row_id
        if not section:
            continue
        shows = remote.has_items(section, library_id)
        if shows is None:
            continue
        if not shows and not override.get("hidden"):
            override["hidden"] = True
            emptied.add(row_id)
            changed = True
        elif shows and override.get("hidden"):
            override["hidden"] = False
            emptied.discard(row_id)
            changed = True
    emptied &= {o.get("id") for o in overrides}
    if emptied != before:
        SiloCollection.objects.update_or_create(
            user=user,
            kind="emptied",
            key=scope,
            defaults={"members": sorted(emptied), "synced_at": timezone.now()},
        )
    return changed


ALWAYS_SHOWN = ("continue", "watchlist")


def _always_shown(remote, overrides, library_id=None, sections=None):
    """Ids of "Fortsæt med at se" and the watchlist rows, shown again if hidden.

    They are always on the page, even when empty or hidden before. Returns
    (ids, whether anything changed).
    """
    from integrations import silo_layout

    if sections is None and hasattr(remote, "sections"):
        sections = (
            remote.sections(library_id) if library_id is not None else remote.sections()
        )
    ids = set()
    changed = False
    for override in overrides:
        if (override.get("config") or {}).get("user_collection_id"):
            continue
        if silo_layout.pin(override, {}, sections) not in ALWAYS_SHOWN:
            continue
        ids.add(override.get("id"))
        if override.get("hidden") or override.get("removed"):
            override["hidden"] = False
            override["removed"] = False
            changed = True
    return ids, changed


def _hide_library_retired(rows, overrides, page=None):
    """Hide silo_preset.RETIRED_LIBRARY_ROWS (Silo's "Anbefalet til dig": "Film til dig" does it)."""
    from integrations import silo_layout, silo_preset

    by_id = {r.get("id"): r for r in rows}
    changed = False
    for override in overrides:
        row = by_id.get(override.get("id"), override)
        if override.get("hidden") or (row.get("config") or {}).get(
            "user_collection_id"
        ):
            continue
        title = silo_layout._danish_title(row.get("title") or "")
        if silo_preset.retired_library_row(title, row.get("section_type"), page):
            override["hidden"] = True
            changed = True
    return changed


def _drop_retired(remote, rows, overrides):
    """Take silo_preset.RETIRED_HOME_ROWS off the start screen.

    A row the preset added is deleted; one of Silo's own rows is hidden.
    Returns (overrides, changed, the page's sections).
    """
    from integrations import silo_layout

    sections = remote.sections()
    by_id = {r.get("id"): r for r in rows}
    kept = []
    changed = False
    for override in overrides:
        if not silo_layout.retired(by_id.get(override.get("id"), override), sections):
            kept.append(override)
            continue
        changed = True
        if override.get("is_user_added") or not override.get("section_id"):
            continue
        override["hidden"] = True
        kept.append(override)
    return kept, changed, sections


# Libraries that are the main ones in a better picture ("4K Movies", "4K DV TV"): same titles, so the same rows
QUALITY_LIBRARY = re.compile(r"\b(4k|uhd|dv|hdr|dolby vision)\b", re.IGNORECASE)


def row_libraries(libraries):
    """{library id: media type} of the library pages our rows belong on.

    The first film and the first series library (Movies, TV Shows) and their
    4K / Dolby Vision versions. Not Anime, Sports, Bollywood ...: our rows are
    fixed lists, so on those they would show the main library's titles.
    """
    chosen = {}
    first = {}
    ordered = sorted(
        enumerate(libraries),
        key=lambda n_lib: (
            n_lib[0] if n_lib[1].get("sort_order") is None else n_lib[1]["sort_order"]
        ),
    )
    for _n, library in ordered:
        kind_type = str(
            library.get("type") or library.get("library_type") or ""
        ).lower()
        media_type = next(
            (m for m, types in PAGE_TYPES.items() if kind_type in types), None
        )
        if media_type is None:
            continue
        if media_type not in first or QUALITY_LIBRARY.search(
            str(library.get("name") or "")
        ):
            first.setdefault(media_type, library.get("id"))
            chosen[str(library.get("id"))] = media_type
    return chosen


def place_library_rows(remote, links, user=None):
    """Put the film rows ("Film til dig" first) and series rows on the matching library pages.

    Only on row_libraries(); on the other film and series libraries our rows
    are taken away again. With user, the pages' rows are also put in a new order.
    """
    order = {row: n for n, row in enumerate(LIBRARY_PAGE_ROWS)}
    on_page = {media_type: [] for media_type in LIBRARY_PAGES}
    for link in sorted(links, key=lambda link: order.get(_link_row(link), len(order))):
        kind = link.kind
        media_type = (
            LIBRARY_ROWS[kind][0] if kind in LIBRARY_ROWS else kind.partition(".")[0]
        )
        if media_type in on_page:
            on_page[media_type].append(link)
    ours = {link.silo_id for link in links if link.silo_id}
    if user is not None:
        from users.models import SiloCollection

        ours |= set(
            SiloCollection.objects.filter(user=user)
            .exclude(silo_id="")
            .exclude(kind__in=("list", "smart"))
            .values_list("silo_id", flat=True)
        )
    added = 0
    libraries = remote.libraries()
    chosen = row_libraries(libraries)
    for library in libraries:
        library_id = str(library.get("id"))
        kind_type = str(
            library.get("type") or library.get("library_type") or ""
        ).lower()
        if not any(kind_type in types for types in PAGE_TYPES.values()):
            continue
        media_type = chosen.get(library_id)
        if media_type is None:
            _clear_library(remote, library_id, ours, user)
        elif on_page[media_type]:
            added += place_rows(
                remote,
                on_page[media_type],
                library_id=library.get("id"),
                user=user,
                page="movies" if media_type == "movie" else "series",
            )
    return added


def _clear_library(remote, library_id, ours, user=None):
    """Take our rows off a library page they do not belong on, and hide Silo's empty ones there."""
    try:
        rows = remote.library_rows(library_id)
    except SyncError as error:
        logger.info("Silo library %s: %s", library_id, error)
        return
    keys = (
        "id",
        "section_id",
        "position",
        "hidden",
        "removed",
        "is_user_added",
        "section_type",
        "title",
        "featured",
        "item_limit",
        "config",
    )
    kept = [
        {k: row[k] for k in keys if k in row}
        for row in sorted(rows, key=lambda r: r.get("position", 0))
        if str((row.get("config") or {}).get("user_collection_id") or "") not in ours
    ]
    keep, shown = _always_shown(remote, kept, library_id)
    emptied = _hide_empty(remote, user, kept, library_id, keep) or shown
    if rows and (len(kept) != len(rows) or emptied):
        for position, override in enumerate(kept):
            override["position"] = position
        remote.save_library_rows(library_id, kept)


SMART_ROW_SIZE = 30


def set_smart_list_in_silo(user, name, *, enabled):
    """Enable or disable Silo collection syncing for a saved Opdag SmartList."""
    from app import discover_more
    from users.models import SiloCollection

    key = discover_more.smart_list_key(name)
    if enabled:
        SiloCollection.objects.update_or_create(
            user=user,
            kind="smart",
            key=key,
            defaults={"name": name.strip()[:40]},
        )
        if getattr(user, "silo_profile_id", ""):
            try:
                queue_lists(user.id)
            except Exception:
                logger.info(
                    "Could not queue smart list sync for %s", user.id, exc_info=True
                )
        return
    link = SiloCollection.objects.filter(user=user, kind="smart", key=key).first()
    if link is None:
        return
    if not link.silo_id:
        link.delete()
        return
    # Mark for remote deletion on the next sync (matches custom list "gone-…" convention)
    link.key = f"gone-{key}"[:100]
    link.save(update_fields=["key"])
    if getattr(user, "silo_profile_id", ""):
        try:
            queue_lists(user.id)
        except Exception:
            logger.info(
                "Could not queue smart list removal for %s", user.id, exc_info=True
            )


def sync_smart_list(user, remote, link, existing):
    """One-way live sync of a saved Opdag SmartList to a Silo collection.

    Re-evaluates the SmartList query against the user's current Silo catalog:
    watched titles drop out automatically and newly arriving matching titles appear.
    Returns True if the collection is active, False if it was removed.
    """
    from app import discover_more

    entry = next(
        (
            s
            for s in discover_more.saved_filters(user)
            if s["key"] == link.key and s.get("in_silo")
        ),
        None,
    )
    if entry is None:
        if link.silo_id and link.silo_id in existing:
            remote.delete(link.silo_id)
        link.delete()
        return False
    ids = discover_more.smart_list_items(user, entry["query"], limit=SMART_ROW_SIZE)
    known = list(link.members or ()) if link.silo_id in existing else None
    _ensure_collection(remote, link, entry["name"], existing)
    _fill(remote, link.silo_id, ids, known_current=known)
    link.members = ids
    link.error = ""
    link.synced_at = timezone.now()
    link.save()
    return True


LIST_PULL_HOURS = 24


def lists_need_sync(user, now=None):
    """Whether any shown list or SmartList changed locally or has not synced for 24h.

    Used by periodic batch runs so they skip opening a SiloSession for users
    whose lists have not changed recently.
    """
    from app import discover_more
    from lists.models import CustomList
    from users.models import SiloCollection

    if not silo_catalog.has_index(user):
        return False
    now = now or timezone.now()
    cutoff = now - timezone.timedelta(hours=LIST_PULL_HOURS)
    list_links = list(SiloCollection.objects.filter(user=user, kind="list"))
    smart_links = list(SiloCollection.objects.filter(user=user, kind="smart"))
    if not (list_links or smart_links):
        return False
    for link in (*list_links, *smart_links):
        if (
            not link.silo_id
            or link.error
            or link.synced_at is None
            or link.synced_at <= cutoff
        ):
            return True
    for link in list_links:
        if not link.key.isdigit():
            return True
        custom_list = CustomList.objects.filter(id=int(link.key), owner=user).first()
        if custom_list is None or custom_list.name != link.name:
            return True
        items = list(
            custom_list.items.filter(source="tmdb", media_type__in=("movie", "tv"))
        )
        in_silo = silo_catalog.find_many(
            user, [(item.media_type, item.media_id) for item in items]
        )
        local_ids = {
            title.content_id
            for item in items
            if (title := in_silo.get((item.media_type, str(item.media_id)))) is not None
        }
        if local_ids != set(link.members or ()):
            return True
    if smart_links:
        saved = {
            s["key"]: s for s in discover_more.saved_filters(user) if s.get("in_silo")
        }
        for link in smart_links:
            entry = saved.get(link.key)
            if entry is None or entry["name"] != link.name:
                return True
            ids = discover_more.smart_list_items(
                user, entry["query"], limit=SMART_ROW_SIZE
            )
            if ids != list(link.members or ()):
                return True
    return False


def sync_list(user, remote, link, existing):
    """Two-way sync of a SiloTrack list with its Silo collection."""
    from app.models import Item
    from lists.models import CustomList, CustomListItem

    # A list that was deleted, or no longer shown ("gone-…"), leaves Silo too
    custom_list = (
        CustomList.objects.filter(id=int(link.key), owner=user).first()
        if link.key.isdigit()
        else None
    )
    if custom_list is None:
        if link.silo_id in existing:
            remote.delete(link.silo_id)
        link.delete()
        return
    _ensure_collection(remote, link, custom_list.name, existing)

    local = {}
    items = list(
        custom_list.items.filter(source="tmdb", media_type__in=("movie", "tv"))
    )
    in_silo = silo_catalog.find_many(
        user, [(item.media_type, item.media_id) for item in items]
    )
    for item in items:
        title = in_silo.get((item.media_type, str(item.media_id)))
        if title is not None:
            local[title.content_id] = item
    remote_ids = remote.items(link.silo_id)
    before = set(link.members)
    here, there = set(local), set(remote_ids)

    for content_id in here - there - before:  # added here
        remote.put(link.silo_id, content_id, len(remote_ids))
        remote_ids.append(content_id)
    for content_id in (before - here) & there:  # removed here
        remote.remove(link.silo_id, content_id)
    added = silo_catalog.get_many(there - here - before)
    for content_id in there - here - before:  # added in Silo
        title = added.get(content_id)
        if title is None:
            continue
        item, _created = Item.objects.get_or_create(
            source="tmdb",
            media_type=title.media_type,
            media_id=title.tmdb_id,
            season_number=None,
            defaults={"title": title.title, "image": title.image},
        )
        CustomListItem.objects.get_or_create(custom_list=custom_list, item=item)
    for content_id in (before - there) & here:  # removed in Silo
        CustomListItem.objects.filter(
            custom_list=custom_list, item=local[content_id]
        ).delete()

    link.members = sorted(
        (here | (there - before)) - ((before - there) | (before - here))
    )
    link.error = ""
    link.synced_at = timezone.now()
    link.save()


def sync_user(user, *, lists_only=False, rotating_only=False):
    """Everything above for one user; return a short report or None.

    rotating_only: the rows only (every hour, with Opdag); the
    lists wait for the daily run. "Til dig" gets a new mix every few hours.
    Living SmartLists refresh alongside both rows and lists.
    """
    from integrations import silo, silo_onboard
    from users.models import SiloCollection

    if silo.is_rate_limited():
        return {"error": "Silo rate-limited"}
    want_rows = user.silo_rows and not lists_only
    list_links = (
        []
        if rotating_only
        else list(SiloCollection.objects.filter(user=user, kind="list"))
    )
    smart_links = list(SiloCollection.objects.filter(user=user, kind="smart"))
    if not (want_rows or list_links or smart_links) or not silo_catalog.has_index(user):
        return None

    refused = LOGIN_REFUSED_KEY.format(user_id=user.id)
    fingerprint = _login_fingerprint(user)
    if fingerprint and cache.get(refused) == fingerprint:
        return {
            "error": "Silo refused the stored login"
        }  # until it changes, or six hours pass
    lock = SYNC_LOCK_KEY.format(user_id=user.id)
    if not cache.add(lock, "1", SYNC_LOCK_SECONDS):
        return {"error": "a sync of this user is running"}
    try:
        return _sync_user(
            user,
            list_links,
            want_rows=want_rows,
            rotating_only=rotating_only,
            smart_links=smart_links,
        )
    except silo.SiloRateLimited as error:
        logger.info("Silo rows for %s paused (rate-limited): %s", user.id, error)
        return {"error": str(error)}
    except silo_onboard.SiloLoginError as error:
        # A changed password: rows wait for a new login instead of failing every hour
        cache.set(refused, fingerprint, LOGIN_REFUSED_SECONDS)
        logger.info("Silo rows for %s: %s", user.id, error)
        return {"error": str(error)}
    finally:
        cache.delete(lock)


LOGIN_REFUSED_KEY = "silo-rows-login-refused-{user_id}"
LOGIN_REFUSED_SECONDS = 6 * 60 * 60


def _login_fingerprint(user):
    """A short hash of the stored Silo login, so a new one is tried at once."""
    import hashlib

    from users import silo_onboarding

    login = silo_onboarding.stored_password(user)
    if login is None:
        return ""
    return hashlib.sha256("\x00".join(login[::-1]).encode()).hexdigest()[:16]


SYNC_LOCK_KEY = "silo-rows-sync-{user_id}"
SYNC_LOCK_SECONDS = 30 * 60


def release_sync_locks():
    """Let go of every user's sync lock: on a worker's start no sync can be running.

    A sync cut off by a restart (a deploy) would otherwise hold its user's
    rows back for up to SYNC_LOCK_SECONDS. Returns how many users there are.
    """
    from django.contrib.auth import get_user_model

    ids = list(get_user_model().objects.values_list("id", flat=True))
    cache.delete_many([SYNC_LOCK_KEY.format(user_id=i) for i in ids])
    return len(ids)


def _sync_user(user, list_links, *, want_rows, rotating_only, smart_links=()):
    del rotating_only  # the rows are the same; the lists are not in list_links
    report = {"rows": 0, "added": 0, "lists": 0, "smart": 0}
    from app import ai_text

    with (
        signed_in(user) as session,
        translation.override(user.ui_language),
        ai_text.background(),
    ):
        if session is None:
            return None
        remote = Remote(session, user.silo_profile_id)
        try:
            existing = remote.ids()
        except SyncError as error:
            logger.info("Silo collections for %s: %s", user.id, error)
            return {"error": str(error)}
        synced_smart = []
        for link in smart_links:
            try:
                if sync_smart_list(user, remote, link, existing):
                    report["smart"] += 1
                    if link.silo_id:
                        synced_smart.append(link)
            except SyncError as error:
                link.error = str(error)[:300]
                link.save(update_fields=["error"])
        if want_rows:
            links = sync_managed(user, remote, existing, HOME_ROWS)
            library_links = sync_managed(user, remote, existing, LIBRARY_PAGE_ROWS)
            cache.set(
                ROWS_LANGUAGE_KEY.format(user_id=user.id), user.ui_language or "", None
            )
            cache.delete(RENEW_KEY.format(user_id=user.id))
            report["rows"] = len(links) + len(library_links)
            try:
                report["added"] = place_rows(remote, links + synced_smart, user=user)
            except SyncError as error:
                logger.info("Silo start screen for %s: %s", user.id, error)
                report["error"] = str(error)
            try:
                report["added"] += place_library_rows(remote, library_links, user=user)
            except SyncError as error:
                logger.info("Silo library pages for %s: %s", user.id, error)
                report["error"] = str(error)
        elif synced_smart or (smart_links and remote.deleted):
            try:
                report["added"] += place_rows(remote, synced_smart, user=None)
            except SyncError as error:
                logger.info("Silo smart rows for %s: %s", user.id, error)
                report["error"] = str(error)
        for link in list_links:
            try:
                sync_list(user, remote, link, existing)
                report["lists"] += 1
            except SyncError as error:
                link.error = str(error)[:300]
                link.save(update_fields=["error"])
    return report


def remove_rows(user):
    """The user turned the rows off: delete the managed collections."""
    from integrations import silo_layout
    from users.models import SiloCollection

    silo_layout.forget(user)
    links = list(
        SiloCollection.objects.filter(
            user=user, kind__in=(*MANAGED, *LIBRARY_ROWS, *LIBRARY_KINDS)
        )
    )
    if not links:
        return
    with signed_in(user) as session:
        if session is not None:
            remote = Remote(session, user.silo_profile_id)
            for link in links:
                if link.silo_id:
                    try:
                        remote.delete(link.silo_id)
                    except SyncError as error:
                        logger.info("Silo row delete for %s: %s", user.id, error)
    SiloCollection.objects.filter(id__in=[link.id for link in links]).delete()


# Lists changed here go to Silo soon --------------------------------------------------

LIST_QUEUED_KEY = "silo-lists-queued-{user_id}"
LIST_DELAY = 60


def queue_lists(user_id):
    """Sync the user's shown lists in a minute (once, however many changes)."""
    from integrations import tasks

    if cache.add(LIST_QUEUED_KEY.format(user_id=user_id), "1", LIST_DELAY * 5):
        tasks.silo_collections_lists.apply_async(args=[user_id], countdown=LIST_DELAY)


def _shown_list_owner(custom_list_id):
    from users.models import SiloCollection

    return (
        SiloCollection.objects.filter(kind="list", key=str(custom_list_id))
        .values_list("user_id", flat=True)
        .first()
    )


@receiver([post_save, post_delete], sender="lists.CustomListItem")
def list_item_changed(sender, instance, **kwargs):  # noqa: ARG001
    """A title was added to or removed from a list that is shown in Silo."""
    owner = _shown_list_owner(instance.custom_list_id)
    if owner:
        transaction.on_commit(lambda: queue_lists(owner))


@receiver(post_save, sender="lists.CustomList")
def list_renamed(sender, instance, created, **kwargs):  # noqa: ARG001
    """The list's name shows in Silo too."""
    if not created:
        owner = _shown_list_owner(instance.id)
        if owner:
            transaction.on_commit(lambda: queue_lists(owner))
