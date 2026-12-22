"""What is in Silo, kept locally so pages never wait for Silo.

Each connected user's Silo catalog (movies and series their profile can
see) is read in the background with their own key: the newest titles every
hour, everything once a night. The titles are shared (SiloTitle); which of
them a user can see is kept per user (SiloVisible).

Each title is filled in from TMDB once: a lasting poster (Silo's own links
expire within minutes), directors, top cast and a film's collection.

Pages read it from a file the background jobs build from these tables
(integrations.catalog_store), so no process keeps the whole catalog in
memory however big Silo gets.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime
from django.utils.text import slugify
from requests.adapters import HTTPAdapter

from integrations import silo

logger = logging.getLogger(__name__)

PAGE = 200
# Titles no user has seen in Silo for this long are forgotten
FORGET_AFTER = timedelta(days=3)
ENRICH_PER_RUN = 3000  # hourly; under two minutes at the rate below
ENRICH_NIGHTLY = 30000  # about fifteen minutes, at night
# While many titles wait, a catch-up run every ten minutes fills in a few
# thousand in at most three minutes, so the server is busy for short spells
# only and the site stays quick in between
ENRICH_CATCH_UP = 5000
ENRICH_CATCH_UP_SECONDS = 3 * 60
ENRICH_THREADS = 16
ENRICH_LOCK_KEY = "silo-enrich-running"
# Catalog lookups get their own pace, apart from the 5 a second the rest of
# the app shares (TMDB allows about 40 to 50 a second)
ENRICH_PER_SECOND = 35
ENRICH_FAILED_KEY = "silo-enrich-failed"
ENRICH_RETRY_AFTER = 24 * 60 * 60
CAST_KEPT = 8
ENRICH_BATCH = 500
ENRICHED_FIELDS = (
    "original_language",
    "title_da",
    "overview_da",
    "translated_at",
    "image",
    "backdrop",
    "vote_count",
    "popularity",
    "collection_id",
    "collection_name",
    "countries",
    "directors",
    "cast",
    "recommends",
    "enriched_at",
    "links_at",
    "keywords",
    "keywords_at",
)
# What a Silo card may come without (its catalog list has at times left out the
# keywords): an empty value there never replaces one already known
KEPT_WHEN_EMPTY = ("keywords", "genres", "overview")
RECOMMENDS_KEPT = 20
VERSION_KEY = "silo-catalog-version"
VISIBLE_VERSION_KEY = "silo-visible-version-{user_id}"
BUILDING_KEY = "silo-catalog-building-{user_id}"
SILO_TYPES = {"movie": "movie", "series": "tv"}
TITLE_FIELDS = (
    "media_type",
    "tmdb_id",
    "title",
    "year",
    "genres",
    "keywords",
    "original_language",
    "runtime",
    "rating",
    "content_rating",
    "overview",
    "added_at",
)


def _danish_page():
    return (translation.get_language() or "da").startswith("da")


@dataclass(frozen=True, slots=True)
class Title:
    """A Silo title as pages use it."""

    content_id: str
    media_type: str
    tmdb_id: str
    title_en: str
    year: int | None
    genres: tuple
    keywords: tuple
    language: str
    runtime: int | None
    rating: float | None
    content_rating: str
    added_at: object
    image: str
    backdrop: str
    vote_count: int
    popularity: float
    collection_id: str
    collection_name: str
    countries: tuple
    directors: tuple
    cast: tuple
    overview_en: str
    title_da: str = ""
    overview_da: str = ""
    quality: float | None = (
        None  # the catalog's TMDB and Trakt ratings together (catalog_build)
    )

    def __setstate__(self, state):
        """Read a title saved before newer fields existed (cached rows): those stay empty."""
        names = [f.name for f in fields(self)]
        for name, value in zip(names, state, strict=False):
            object.__setattr__(self, name, value)
        for field in fields(self)[len(state) :]:
            object.__setattr__(self, field.name, field.default)

    @property
    def title(self):
        """The name to show: the Danish one for a Danish title on a Danish page, else Silo's."""
        if self.title_da and self.language == "da" and _danish_page():
            return self.title_da
        return self.title_en

    @property
    def overview(self):
        """The plot text to show: TMDB's Danish one on a Danish page when there is one."""
        if self.overview_da and _danish_page():
            return self.overview_da
        return self.overview_en

    @property
    def url(self):
        """The title's page in SiloTrack."""
        return reverse(
            "media_details",
            args=["tmdb", self.media_type, self.tmdb_id, slugify(self.title_en) or "-"],
        )

    @property
    def silo_url(self):
        """The title's page in Silo."""
        return f"{settings.SILO_URL}/item/{self.content_id}"

    @property
    def play_url(self):
        """Play a film at once; a series opens on its page (next episode)."""
        if self.media_type == "movie":
            return f"{settings.SILO_URL}/watch/{self.content_id}"
        return self.silo_url

    @property
    def is_movie(self):
        """Whether it is a film."""
        return self.media_type == "movie"


def _bump(key):
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, None)


def _version(key):
    return cache.get(key) or 0


# Reading Silo ---------------------------------------------------------------


def _card_fields(card):
    """A catalog card as SiloTitle fields, or None for what is not kept."""
    media_type = SILO_TYPES.get(card.get("type"))
    tmdb_id = str(card.get("tmdb_id") or "")
    if not media_type or not tmdb_id or not card.get("content_id"):
        return None
    rating = card.get("rating_tmdb") or card.get("rating_imdb")
    added = parse_datetime(card["added_at"]) if card.get("added_at") else None
    return {
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "title": (card.get("title") or "")[:500],
        "year": card.get("year") or None,
        "genres": list(card.get("genres") or []),
        "keywords": list(card.get("keywords") or [])[:30],
        "original_language": (card.get("original_language") or "")[:12],
        "runtime": card.get("runtime") or None,
        "rating": round(float(rating), 1) if rating else None,
        "content_rating": (card.get("content_rating") or "")[:20],
        "overview": card.get("overview") or "",
        "added_at": added,
    }


def _store(cards):
    """Save the cards' titles; return their content ids."""
    from users.models import SiloTitle

    fields = {}
    for card in cards:
        found = _card_fields(card)
        if found:
            fields[card["content_id"]] = found
    if not fields:
        return []
    now = timezone.now()
    existing = SiloTitle.objects.in_bulk(list(fields))
    new, changed = [], []
    for content_id, values in fields.items():
        row = existing.get(content_id)
        if row is None:
            new.append(SiloTitle(content_id=content_id, last_seen_at=now, **values))
            continue
        for name in KEPT_WHEN_EMPTY:
            if not values.get(name) and getattr(row, name):
                values[name] = getattr(row, name)
        if any(getattr(row, name) != value for name, value in values.items()):
            for name, value in values.items():
                setattr(row, name, value)
            changed.append(row)
    SiloTitle.objects.bulk_create(new, batch_size=500, ignore_conflicts=True)
    SiloTitle.objects.bulk_update(changed, list(TITLE_FIELDS), batch_size=500)
    SiloTitle.objects.filter(content_id__in=list(existing)).update(last_seen_at=now)
    if new or changed:
        _bump(VERSION_KEY)
    return list(fields)


FIRST_READ_SAVE_PAGES = 5  # a first full read saves its progress this often
CURSOR_KEY = "silo-catalog-first-read-{user_id}"
CURSOR_SECONDS = 2 * 24 * 60 * 60
USER_LIBRARIES_KEY = "silo-user-libraries-{user_id}"
USER_LIBRARIES_SECONDS = 6 * 60 * 60


def user_library_ids(user, client=None):
    """Sorted tuple of Silo library IDs the user can see, or None if unavailable.

    Cached so periodic catalog runs can group users who share the exact same
    library set and scan /catalog once per unique library tuple.
    """
    key = USER_LIBRARIES_KEY.format(user_id=user.id)
    cached = cache.get(key)
    if cached is not None:
        return tuple(cached) if cached else None
    client = client or silo.client_for(user)
    if client is None:
        return None
    try:
        body = client.get("/user/libraries") or {}
    except silo.SiloAuthError:
        raise
    except silo.SiloError as error:
        logger.info("Silo libraries for user %s: %s", user.id, error)
        return None
    items = body.get("items")
    if not isinstance(items, list):
        return None
    ids = sorted(
        {
            str(lib["id"])
            for lib in items
            if isinstance(lib, dict) and lib.get("id") is not None
        }
    )
    if not ids:
        return None
    cache.set(key, ids, USER_LIBRARIES_SECONDS)
    return tuple(ids)


def _fetch_catalog_ids(client, *, full=False):
    """Fetch /catalog once and store SiloTitle rows; return sorted content IDs."""
    if full:
        cards = client.paginate(
            "/catalog", type="video", sort="title", skip_total="true"
        )
        ids = []
        batch = []
        for card in cards:
            batch.append(card)
            if len(batch) == PAGE:
                ids += _store(batch)
                batch = []
        ids += _store(batch)
        return sorted(set(ids))
    page = client.get(
        "/catalog",
        type="video",
        sort="-added_at",
        limit=PAGE,
        skip_total="true",
    )
    return sorted(set(_store(page.get("items") or [])))


def apply_visible_ids(user, content_ids, *, full=False):
    """Apply already-fetched catalog content IDs to a user's SiloVisible record."""
    from users.models import SiloVisible

    visible, _created = SiloVisible.objects.get_or_create(user=user)
    if full or not visible.full_at:
        visible.content_ids = sorted(set(content_ids))
        visible.full_at = timezone.now()
    else:
        known = set(visible.content_ids)
        incoming = set(content_ids)
        if incoming <= known:
            return len(known)
        visible.content_ids = sorted(known | incoming)
    visible.save()
    _bump(VISIBLE_VERSION_KEY.format(user_id=user.id))
    return len(visible.content_ids)


def refresh_users_grouped(users, *, full=False):
    """Refresh catalog visibility for users, fetching /catalog once per unique library set.

    Returns {user_id: count_or_status}.
    """
    from integrations import silo_health

    results = {}
    groups = {}
    for user in users:
        if silo.is_rate_limited():
            break
        try:
            libs = user_library_ids(user)
        except silo.SiloAuthError:
            silo_health.mark_rejected(user)
            results[user.id] = "key rejected"
            continue
        except silo.SiloRateLimited:
            break
        group_key = libs if libs is not None else ("user", user.id)
        groups.setdefault(group_key, []).append(user)

    for members in groups.values():
        if silo.is_rate_limited():
            break
        for idx, lead in enumerate(members):
            if silo.is_rate_limited():
                break
            client = silo.client_for(lead)
            if client is None:
                results[lead.id] = 0
                continue
            try:
                fetched_ids = _fetch_catalog_ids(client, full=full)
            except silo.SiloAuthError:
                silo_health.mark_rejected(lead)
                results[lead.id] = "key rejected"
                continue
            except silo.SiloRateLimited:
                break
            except silo.SiloError as error:
                logger.warning(
                    "Silo catalog refresh failed for user %s: %s", lead.id, error
                )
                results[lead.id] = "failed"
                continue
            for member in members[idx:]:
                results[member.id] = apply_visible_ids(member, fetched_ids, full=full)
            break
    return results


def refresh_user(user, *, full=False):
    """Read what the user's profile can see in Silo; return how many titles.

    full reads everything (and notices titles that went away); otherwise
    only the newest titles are read and added. A user's first read is
    resumable: it saves what it has every few pages, so suggestions start
    early and a restart carries on from there.
    """
    from users.models import SiloVisible

    client = silo.client_for(user)
    if client is None:
        return 0
    visible, _created = SiloVisible.objects.get_or_create(user=user)
    if not visible.full_at:
        return _first_read(client, user, visible)
    ids = _fetch_catalog_ids(client, full=full)
    return apply_visible_ids(user, ids, full=full)


def _first_read(client, user, visible):
    """Read the user's whole catalog the first time, saving as it goes."""
    key = CURSOR_KEY.format(user_id=user.id)
    cursor = cache.get(key)
    known = set(visible.content_ids or ())
    pages = 0

    def save(next_cursor):
        visible.content_ids = sorted(known)
        visible.save()
        _bump(VISIBLE_VERSION_KEY.format(user_id=user.id))
        if next_cursor:
            cache.set(key, next_cursor, CURSOR_SECONDS)

    while True:
        params = {"type": "video", "sort": "title", "limit": PAGE, "skip_total": "true"}
        if cursor:
            params["cursor"] = cursor
        try:
            page = client.get("/catalog", **params)
        except silo.SiloError:
            if not cursor:
                raise
            # An old cursor Silo no longer takes: from the start, keeping what we have
            logger.info("Starting the first catalog read of user %s again", user.id)
            cursor = None
            cache.delete(key)
            continue
        known.update(_store(page.get("items") or []))
        cursor = (page.get("page") or {}).get("next_cursor")
        pages += 1
        if not cursor:
            break
        if pages % FIRST_READ_SAVE_PAGES == 0:
            save(cursor)
            if pages == FIRST_READ_SAVE_PAGES:
                # The first titles already make suggestions possible
                from integrations import catalog_store

                catalog_store.request_build(urgent=True)
    visible.full_at = timezone.now()
    save(None)
    cache.delete(key)
    return len(known)


def forget_gone():
    """Forget titles nobody has seen in Silo for a while."""
    from users.models import SiloTitle

    gone, _ = SiloTitle.objects.filter(
        last_seen_at__lt=timezone.now() - FORGET_AFTER,
    ).delete()
    if gone:
        _bump(VERSION_KEY)
    return gone


def ensure(user):
    """Start reading the user's Silo catalog if it has never been read."""
    from users.models import SiloVisible

    if silo.client_for(user) is None:
        return
    if SiloVisible.objects.filter(user=user, full_at__isnull=False).exists():
        return
    if cache.add(BUILDING_KEY.format(user_id=user.id), "1", 30 * 60):
        from integrations import tasks

        tasks.silo_catalog_user.delay(user.id)


# TMDB details ------------------------------------------------------------------


class _Pace:
    """At most n requests a second from this process, across threads."""

    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.next = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next)
            self.next = start + self.gap
        if start > now:
            time.sleep(start - now)


_pace = _Pace(ENRICH_PER_SECOND)
_tmdb_session = None


def _tmdb_get(url, params):
    """GET from TMDB at the catalog's own pace; None when not on TMDB.

    Raises on other errors, after waiting out one rate limit.
    """
    global _tmdb_session  # noqa: PLW0603
    if _tmdb_session is None:
        _tmdb_session = requests.Session()
        _tmdb_session.mount(
            "https://", HTTPAdapter(max_retries=2, pool_maxsize=ENRICH_THREADS * 2)
        )
    for _attempt in range(2):
        _pace.wait()
        response = _tmdb_session.get(
            url, params=params, timeout=settings.REQUEST_TIMEOUT
        )
        if response.status_code == 429:
            time.sleep(int(response.headers.get("Retry-After", 5)) + 1)
            continue
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
    response.raise_for_status()
    return None


def _tmdb_details(media_type, tmdb_id):
    """Poster, people and collection of one title from TMDB.

    {} when TMDB does not know the title; None when asking failed (it is
    asked again another day).
    """
    from app.providers import tmdb

    kind = "movie" if media_type == "movie" else "tv"
    try:
        response = _tmdb_get(
            f"{tmdb.base_url}/{kind}/{tmdb_id}",
            {
                **tmdb.base_params,
                "append_to_response": "credits,recommendations,translations,keywords",
            },
        )
    except Exception as error:  # noqa: BLE001 - one title must not stop the rest
        logger.info("TMDB details for %s %s: %s", kind, tmdb_id, error)
        return None
    if response is None:
        return {}
    tmdb_credits = response.get("credits") or {}
    if kind == "movie":
        directors = [
            [str(person["id"]), person.get("name") or ""]
            for person in tmdb_credits.get("crew") or []
            if person.get("job") == "Director"
        ]
    else:
        directors = [
            [str(person["id"]), person.get("name") or ""]
            for person in response.get("created_by") or []
        ]
    collection = response.get("belongs_to_collection") or {}
    danish = _danish(response, kind)
    keywords = response.get("keywords") or {}
    keywords = [
        k.get("name")
        for k in keywords.get("keywords") or keywords.get("results") or []
        if k.get("name")
    ]
    found = {
        "tmdb_language": response.get("original_language") or "",
        "title_da": danish.get("title", "")[:500],
        "overview_da": danish.get("overview", ""),
        "image": tmdb.get_image_url(response.get("poster_path"))
        if response.get("poster_path")
        else "",
        "backdrop": (
            f"https://image.tmdb.org/t/p/w1280{response['backdrop_path']}"
            if response.get("backdrop_path")
            else ""
        ),
        "vote_count": int(response.get("vote_count") or 0),
        "popularity": float(response.get("popularity") or 0),
        "collection_id": str(collection.get("id") or ""),
        "collection_name": (collection.get("name") or "")[:300],
        "countries": [
            c.get("iso_3166_1")
            for c in response.get("production_countries") or []
            if c.get("iso_3166_1")
        ][:4]
        or list(response.get("origin_country") or [])[:4],
        "directors": directors[:4],
        "cast": [
            [str(person["id"]), person.get("name") or ""]
            for person in (tmdb_credits.get("cast") or [])[:CAST_KEPT]
        ],
        "recommends": [
            f"{item.get('media_type') or kind}:{item['id']}"
            for item in ((response.get("recommendations") or {}).get("results") or [])[
                :RECOMMENDS_KEPT
            ]
            if item.get("id") and (item.get("media_type") or kind) in ("movie", "tv")
        ],
    }
    if keywords:  # TMDB's when it has some; else what Silo's card said stays
        found["keywords"] = keywords[:30]
    return found


def _danish(response, kind):
    """TMDB's Danish title and plot text of a title: {"title", "overview"} (each may be "").

    A Danish film's Danish translation has no title of its own (it is the
    original title), so a Danish-language title takes its original title.
    """
    found = {}
    for item in (response.get("translations") or {}).get("translations") or []:
        if item.get("iso_639_1") == "da":
            data = item.get("data") or {}
            found = {
                "title": (data.get("title") if kind == "movie" else data.get("name"))
                or "",
                "overview": (data.get("overview") or "").strip(),
            }
            break
    if response.get("original_language") == "da" and not found.get("title"):
        original = (
            response.get("original_title")
            if kind == "movie"
            else response.get("original_name")
        )
        found = {"title": original or "", "overview": found.get("overview", "")}
    return found


def _enrich_one(row):
    try:
        return row, _tmdb_details(row.media_type, row.tmdb_id)
    finally:
        connection.close()


def _wanted_first():
    """Content ids of titles someone on SiloTrack tracks or picked: filled in first."""
    from app.models import TV, Movie, TastePick
    from users.models import SiloTitle

    by_type = {"movie": set(), "tv": set()}
    for model_class, media_type in ((Movie, "movie"), (TV, "tv")):
        by_type[media_type].update(
            str(m)
            for m in model_class.objects.filter(item__source="tmdb").values_list(
                "item__media_id", flat=True
            )
        )
    for media_type, tmdb_id in TastePick.objects.values_list("media_type", "tmdb_id"):
        if media_type in by_type:
            by_type[media_type].add(str(tmdb_id))
    found = []
    for media_type, ids in by_type.items():
        ids = sorted(ids)
        for start in range(0, len(ids), 500):
            found += SiloTitle.objects.filter(
                media_type=media_type,
                tmdb_id__in=ids[start : start + 500],
            ).values_list("content_id", flat=True)
    return found


def enrich(limit=ENRICH_PER_RUN, seconds=None):
    """Fill in TMDB details of titles that lack them; return how many.

    Titles people here track come first, then the rest, newest first. A
    title TMDB could not be asked about is tried again a day later. One
    run at a time (others return 0 at once); seconds stops it between
    batches once that long has passed.
    """
    if not cache.add(ENRICH_LOCK_KEY, "1", 30 * 60):
        return 0
    try:
        return _enrich(limit, seconds)
    finally:
        cache.delete(ENRICH_LOCK_KEY)


def _clock():
    return time.monotonic()


def waiting_count():
    """How many titles still wait to be filled in from TMDB."""
    from users.models import SiloTitle

    return _waiting(SiloTitle.objects).count()


def _waiting(titles):
    """Titles never filled in, or filled in before TMDB's links (or keywords) were read too."""
    return titles.filter(
        Q(enriched_at__isnull=True)
        | Q(links_at__isnull=True)
        | Q(translated_at__isnull=True)
        | Q(keywords_at__isnull=True),
    )


def _enrich(limit, seconds):
    from users.models import SiloTitle

    deadline = _clock() + seconds if seconds else None

    failed = cache.get(ENRICH_FAILED_KEY) or {}
    cutoff = time.time() - ENRICH_RETRY_AFTER
    failed = {cid: when for cid, when in failed.items() if when > cutoff}
    # Titles never filled in come first, newest first; then those filled in before
    # a newer field (TMDB's links, the Danish texts), most voted first
    waiting = sorted(
        (
            (
                enriched is None,
                added or timezone.now() - timedelta(days=36500),
                votes,
                cid,
            )
            for cid, added, enriched, votes in _waiting(SiloTitle.objects).values_list(
                "content_id",
                "added_at",
                "enriched_at",
                "vote_count",
            )
            if cid not in failed
        ),
        key=lambda w: (w[0], w[1] if w[0] else w[2]),
        reverse=True,
    )
    wanted = set(_wanted_first())
    ids = [w[3] for w in waiting if w[3] in wanted][:limit]
    ids += [w[3] for w in waiting if w[3] not in wanted][: limit - len(ids)]
    if len(ids) < limit:
        ids += _danish_again(
            min(limit - len(ids), DANISH_AGAIN_PER_RUN), wanted, failed
        )
    if not ids:
        return 0
    done = _fill_in(ids, deadline, failed)
    cache.set(ENRICH_FAILED_KEY, failed, ENRICH_RETRY_AFTER * 2)
    if not done:
        return 0
    _bump(VERSION_KEY)
    return done


# TMDB gets new Danish texts all the time: titles without one are asked again
# a month after, those tracked here first, then the most voted
DANISH_AGAIN_AFTER = timedelta(days=30)
DANISH_AGAIN_PER_RUN = 1500


def _danish_again(limit, wanted, failed):
    from users.models import SiloTitle

    if limit <= 0:
        return []
    stale = SiloTitle.objects.filter(
        overview_da="",
        translated_at__lt=timezone.now() - DANISH_AGAIN_AFTER,
    ).exclude(content_id__in=list(failed))
    first = list(
        stale.filter(content_id__in=wanted).values_list("content_id", flat=True)[:limit]
    )
    rest = (
        stale.exclude(content_id__in=first)
        .order_by("-vote_count")
        .values_list("content_id", flat=True)
    )
    return first + list(rest[: limit - len(first)])


def _fill_in(ids, deadline, failed):
    """Ask TMDB about these titles and save what it says; return how many were filled in."""
    from users.models import SiloTitle

    if not connection.in_atomic_block:
        connection.close()
    done = 0
    # A few hundred at a time, so a nightly run of thousands holds little
    for start in range(0, len(ids), ENRICH_BATCH):
        if deadline and _clock() > deadline:
            break
        rows = list(
            SiloTitle.objects.filter(content_id__in=ids[start : start + ENRICH_BATCH])
        )
        with ThreadPoolExecutor(max_workers=ENRICH_THREADS) as pool:
            results = list(pool.map(_enrich_one, rows))
        now = timezone.now()
        filled = []
        for row, details in results:
            if details is None:
                failed[row.content_id] = time.time()
                continue
            language = details.pop("tmdb_language", "")
            for name, value in details.items():
                setattr(row, name, value)
            if language and not row.original_language:
                row.original_language = language[:12]
            row.enriched_at = row.links_at = row.translated_at = row.keywords_at = now
            filled.append(row)
        SiloTitle.objects.bulk_update(filled, ENRICHED_FIELDS, batch_size=200)
        done += len(filled)
        del rows, results, filled
    return done


# Reading it back -------------------------------------------------------------
# From the catalog file (integrations.catalog_store), never all at once


def _reader(user=None):
    from integrations import catalog_store

    return catalog_store.get(user)


def _connected(user):
    return getattr(user, "is_authenticated", False) and bool(user.silo_profile_id)


VISIBLE_SQL = "t.idx IN (SELECT idx FROM c.visible WHERE user_id = $user_id)"


def has_index(user):
    """Whether the user's Silo catalog has been read."""
    if not _connected(user):
        return False
    store = _reader(user)
    return store is not None and user.id in store.users


def count(user):
    """How many titles the user can see in Silo."""
    if not has_index(user):
        return 0
    return _reader(user).rows(
        "SELECT count(*) FROM c.visible WHERE user_id = $user_id", {"user_id": user.id}
    )[0][0]


def find(user, media_type, tmdb_id):
    """The user's Silo title for a TMDB movie or series, or None."""
    if media_type not in ("movie", "tv") or not _connected(user):
        return None
    store = _reader(user)
    if store is None or user.id not in store.users:
        return None
    mkey = f"{media_type}:{tmdb_id}"

    def lookup():
        found = store.titles(
            f"t.mkey = $mkey AND {VISIBLE_SQL}", {"mkey": mkey, "user_id": user.id}
        )
        return found[0] if found else None

    return store.found(user.id, mkey, lookup)


def find_many(user, keys):
    """{(type, tmdb id): Title} of the user's Silo titles among the keys, in one look."""
    keys = {(m, str(t)) for m, t in keys if m in ("movie", "tv")}
    if not keys or not _connected(user):
        return {}
    store = _reader(user)
    if store is None or user.id not in store.users:
        return {}
    mkeys = [f"{m}:{t}" for m, t in keys]
    found = {
        (t.media_type, t.tmdb_id): t
        for t in store.titles(
            f"t.mkey IN (SELECT unnest(strs($mkeys))) AND {VISIBLE_SQL}",
            {"mkeys": mkeys, "user_id": user.id},
        )
    }
    for media_type, tmdb_id in keys:
        store.remember(
            user.id, f"{media_type}:{tmdb_id}", found.get((media_type, tmdb_id))
        )
    return found


def lookup_many(keys):
    """{(type, tmdb id): Title} of Silo titles among the keys, whoever can see them."""
    mkeys = sorted({f"{m}:{t}" for m, t in keys})
    store = _reader()
    if not mkeys or store is None:
        return {}
    return {
        (t.media_type, t.tmdb_id): t
        for t in store.titles(
            "t.mkey IN (SELECT unnest(strs($mkeys)))", {"mkeys": mkeys}
        )
    }


def lookup(media_type, tmdb_id):
    """The Silo title for a TMDB movie or series, whoever can see it, or None."""
    return lookup_many([(media_type, tmdb_id)]).get((media_type, str(tmdb_id)))


def get_many(content_ids):
    """{content id: Title} of the given Silo titles."""
    ids = sorted({str(c) for c in content_ids if c})
    store = _reader()
    if not ids or store is None:
        return {}
    return {
        t.content_id: t
        for t in store.titles(
            "t.content_id IN (SELECT unnest(strs($ids)))", {"ids": ids}
        )
    }


def get(content_id):
    """One Silo title, or None."""
    return get_many([content_id]).get(str(content_id))


def visible_among(user, content_ids):
    """The content ids among these the user can see in Silo."""
    ids = sorted({str(c) for c in content_ids if c})
    if not ids or not _connected(user):
        return set()
    store = _reader(user)
    if store is None:
        return set()
    return {
        row[0]
        for row in store.rows(
            f"SELECT t.content_id FROM c.titles t WHERE t.content_id IN (SELECT unnest(strs($ids))) "
            f"AND {VISIBLE_SQL}",
            {"ids": ids, "user_id": user.id},
        )
    }


def by_collection(user, collection_id):
    """The user's Silo films of one TMDB collection, oldest first."""
    if not collection_id or not has_index(user):
        return []
    return _reader(user).titles(
        f"t.collection_id = $collection AND {VISIBLE_SQL}",
        {"collection": str(collection_id), "user_id": user.id},
        "ORDER BY t.year NULLS LAST, t.content_id",
    )


def by_person(user, person_id, *, directed=False):
    """The user's Silo titles a person directed or created (or, unless directed, starred in)."""
    if not has_index(user):
        return []
    roles = "('d')" if directed else "('d', 'c')"
    return _reader(user).titles(
        f"t.idx IN (SELECT idx FROM c.title_people WHERE person = $person AND role IN {roles}) AND {VISIBLE_SQL}",
        {"person": str(person_id), "user_id": user.id},
        "ORDER BY t.year DESC NULLS LAST, t.content_id",
    )


def forget_memory():
    """Forget the catalog file and what this process holds (tests)."""
    from integrations import catalog_store

    catalog_store.forget()
