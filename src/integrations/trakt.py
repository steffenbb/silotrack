"""Trakt's public numbers: what its users rate, watch and watch together.

Only public data, so only the app's Client ID is needed (settings.TRAKT_CLIENT_ID,
no user login). Per title, found by TMDB id: Trakt's rating and votes (mixed
into quality in the catalog build), how many watched it, and its related
titles (what people who watch it also watch: with TMDB's recommendations in
the catalog's links), plays (how often it is watched again), on how many
lists it is and how many collect it. Plus Trakt's charts (trending, most
watched this week, most played this month, most anticipated) for the scores'
"hot now", "Top 10 i dag" and "Hot lige nu". Two or three calls a title, a few at a
time, paced together just under Trakt's 1000 calls per 5 minutes: the whole
catalog in about two days, then each title again every AGAIN_DAYS.
"""

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import requests
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

API = "https://api.trakt.tv"
KEPT = 20
PER_RUN = 8000  # titles a run, at most
RUN_SECONDS = (
    52 * 60
)  # of the hour (it waits on Trakt, not the server); runs do not overlap
START_MINUTE = 17  # the hourly start (config/settings.py: trakt_related)
SHORTEST_RUN = (
    10 * 60
)  # a run started off the hour that would be shorter waits for the next start


def _seconds_to_next_start(now=None):
    """Seconds until the next hourly start, so a run started off the hour (after a deploy) ends before it."""
    from django.utils import timezone

    now = timezone.localtime(now)
    start = now.replace(minute=START_MINUTE, second=0, microsecond=0)
    if start <= now:
        start += timezone.timedelta(hours=1)
    return (start - now).total_seconds()


CALL_GAP = 0.32  # seconds between calls, all readers together: 940 in 5 minutes, under Trakt's 1000
READERS = 3  # titles read at a time, so Trakt's answer time does not slow the pace
STATS_MIN_VOTES = (
    5  # fewer votes on Trakt: its watcher numbers are too small to say anything
)
RUNNING_KEY = "trakt-refresh-running"
AGAIN_DAYS = 90  # related titles change slowly
KINDS = {"movie": "movie", "tv": "show"}


class TraktError(Exception):
    """Trakt refused or failed; the run stops and tries again next time."""


class TraktBusy(TraktError):
    """Trakt's servers failed for a moment (a 5xx, a time-out): that title waits, the run goes on."""


BUSY_RETRY_SECONDS = 5
BUSY_IN_A_ROW = (
    10  # this many titles failing one after another: Trakt is down, the run stops
)


def client_id():
    """The app's own Client ID (TRAKT_CLIENT_ID), else Yamtrack's shared one."""
    return getattr(settings, "TRAKT_CLIENT_ID", "") or getattr(
        settings, "TRAKT_API", ""
    )


def configured():
    return bool(client_id())


class _Pace:
    """One call every CALL_GAP seconds, however many readers ask."""

    def __init__(self):
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + CALL_GAP
        if at > now:
            time.sleep(at - now)


_pace = _Pace()


def _get(session, path, params=None):
    busy = 0
    for _attempt in range(3):
        _pace.wait()
        response = session.get(f"{API}{path}", params=params, timeout=20)
        if response.status_code == 429:
            time.sleep(min(60, float(response.headers.get("Retry-After") or 10)))
            continue
        if response.status_code == 404:
            return None
        if response.status_code >= 500:
            busy = response.status_code
            time.sleep(BUSY_RETRY_SECONDS)
            continue
        if response.status_code >= 400:
            msg = f"Trakt {path}: {response.status_code}"
            raise TraktError(msg)
        return response.json()
    if busy:
        msg = f"Trakt {path}: {busy}"
        raise TraktBusy(msg)
    msg = f"Trakt {path}: still rate limited"
    raise TraktError(msg)


def session():
    found = requests.Session()
    found.headers.update(
        {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": client_id(),
            "User-Agent": "SiloTrack",
        }
    )
    return found


def read(client, media_type, tmdb_id):
    """Trakt's numbers on one title, or None if Trakt does not know it.

    {"cowatch": ["movie:123", ...] best first, "rating", "votes", "watchers", "plays",
    "lists" (on how many users' lists), "collectors", "genres" (Trakt's slugs)}.
    Three calls: the lookup (with the rating), the stats, the related titles.
    """
    kind = KINDS[media_type]
    found = _get(client, f"/search/tmdb/{tmdb_id}", {"type": kind, "extended": "full"})
    item = next(
        (
            hit.get(kind)
            for hit in found or ()
            if str(((hit.get(kind) or {}).get("ids") or {}).get("tmdb")) == str(tmdb_id)
        ),
        None,
    )
    trakt_id = ((item or {}).get("ids") or {}).get("trakt")
    if not trakt_id:
        return None
    stats = {}
    if int(item.get("votes") or 0) >= STATS_MIN_VOTES:
        stats = _get(client, f"/{kind}s/{trakt_id}/stats") or {}
    items = _get(client, f"/{kind}s/{trakt_id}/related", {"limit": KEPT}) or []
    return {
        "cowatch": [
            f"{media_type}:{entry['ids']['tmdb']}"
            for entry in items
            if (entry.get("ids") or {}).get("tmdb")
        ][:KEPT],
        "rating": float(item["rating"])
        if item.get("votes") and item.get("rating")
        else None,
        "votes": int(item.get("votes") or 0),
        "watchers": int(stats.get("watchers") or 0),
        "plays": int(stats.get("plays") or 0),
        "lists": int(stats.get("lists") or 0),
        "collectors": int(stats.get("collectors") or 0),
        "genres": [str(g) for g in item.get("genres") or ()][:8],
    }


# Trakt's charts: what its users watch now, this week and this month, and wait for --------
# chart: how much a place on it counts for "hot now" (the first place; the last counts half)
CHARTS = {
    "trending": 1.0,  # watching right now
    "watched/weekly": 0.9,  # most watchers this week
    "played/monthly": 0.6,  # most plays this month (series watched a lot)
    "anticipated": 0.45,  # on the most lists, not out yet (counts once Silo has it)
}
NOW_CHARTS = (
    "trending",
    "watched/weekly",
)  # "Top 10 i dag" mixes these with TMDB's trending
CHART_SIZE = 60
CHARTS_KEY = "trakt-charts"
NOW_KEY = "trakt-charts-now"
CHARTS_SECONDS = 3 * 60 * 60


def _fused(lists):
    """[(key, value)] best first: each key's best weighted place over the lists."""
    found = {}
    for weight, keys in lists:
        for n, key in enumerate(keys):
            value = weight * (1 - 0.5 * n / max(1, len(keys)))
            found[key] = max(found.get(key, 0.0), value)
    return sorted(found.items(), key=lambda e: (-e[1], e[0]))


def charts(client=None):
    """[(media type, tmdb id)] Trakt's charts (CHARTS) together, films and series alike,
    best first (kept a few hours; [] if Trakt is not set up).

    Also keeps NOW_KEY: trending and most watched this week alone, for "Top 10 i dag".
    """
    from django.core.cache import cache

    found = cache.get(CHARTS_KEY)
    if found is not None:
        return found
    if not configured():
        return []
    client = client or session()
    lists = []
    try:
        for chart, weight in CHARTS.items():
            for media_type, kind in KINDS.items():
                entries = _get(client, f"/{kind}s/{chart}", {"limit": CHART_SIZE}) or []
                keys = list(
                    dict.fromkeys(
                        (media_type, str(ids["tmdb"]))
                        for entry in entries
                        if (ids := ((entry.get(kind) or entry).get("ids") or {})).get(
                            "tmdb"
                        )
                    )
                )
                lists.append((chart, weight, keys))
    except (TraktError, requests.RequestException) as error:
        logger.info("Trakt charts: %s", error)
        return []
    found = [key for key, _v in _fused([(w, keys) for _c, w, keys in lists])]
    now = [
        key
        for key, _v in _fused([(w, keys) for c, w, keys in lists if c in NOW_CHARTS])
    ]
    cache.set(CHARTS_KEY, found, CHARTS_SECONDS)
    cache.set(NOW_KEY, now, CHARTS_SECONDS)
    return found


def charts_now():
    """[(media type, tmdb id)] trending on Trakt and most watched this week, best first (as last read)."""
    from django.core.cache import cache

    return cache.get(NOW_KEY) or []


def _due(limit):
    """Content ids to read next: titles someone on SiloTrack tracks first, then the best known."""
    from integrations import silo_catalog
    from users.models import SiloTitle

    stale = Q(trakt_at__isnull=True) | Q(
        trakt_at__lt=timezone.now() - timezone.timedelta(days=AGAIN_DAYS)
    )
    waiting = SiloTitle.objects.filter(stale).exclude(tmdb_id="")
    wanted = list(
        waiting.filter(content_id__in=silo_catalog._wanted_first()).values_list(
            "content_id",
            "media_type",
            "tmdb_id",
        )[:limit]
    )
    if len(wanted) < limit:
        taken = {w[0] for w in wanted}
        wanted += [
            row
            for row in waiting.order_by("trakt_at", "-vote_count").values_list(
                "content_id",
                "media_type",
                "tmdb_id",
            )[: limit - len(wanted) + len(taken)]
            if row[0] not in taken
        ][: limit - len(wanted)]
    return wanted


def _store(content_id, numbers):
    from users.models import SiloTitle

    now = timezone.now()
    values = {"trakt_at": now, "cowatch_at": now}
    if numbers:
        values |= {
            "cowatch": numbers["cowatch"],
            "trakt_rating": numbers["rating"],
            "trakt_votes": numbers["votes"],
            "trakt_watchers": numbers["watchers"],
            "trakt_plays": numbers["plays"],
            "trakt_lists": numbers["lists"],
            "trakt_collectors": numbers["collectors"],
            "trakt_genres": numbers.get("genres") or [],
        }
    SiloTitle.objects.filter(content_id=content_id).update(**values)


def refresh(limit=PER_RUN, seconds=None):
    """Read Trakt's numbers on the titles due; return {"done", "found"}, or None if not set up
    (or a run is still going).

    READERS titles at a time over the network; what they find is saved here,
    one title at a time, as it comes in (a deploy that cuts a run short loses
    nothing read). A refusal from Trakt stops the run; the next one goes on.
    """
    from django.core.cache import cache

    if seconds is None:
        # Stop a minute before the next hourly start: a run started after a deploy
        # used to hold the lock past it, and that hour's run was skipped
        seconds = min(RUN_SECONDS, _seconds_to_next_start() - 60)
        if seconds < SHORTEST_RUN:
            return None
    if not configured() or not cache.add(RUNNING_KEY, 1, seconds + 5 * 60):
        return None
    try:
        return _refresh(limit, seconds)
    finally:
        cache.delete(RUNNING_KEY)


def _refresh(limit, seconds):
    deadline = time.monotonic() + seconds
    charts(session())  # Trakt's charts for the scores' "hot now", a few times a day
    local = threading.local()

    def one(media_type, tmdb_id):
        if not hasattr(local, "client"):
            local.client = session()
        return read(local.client, media_type, tmdb_id)

    due = iter([row for row in _due(limit) if row[1] in KINDS])
    done = found = 0
    busy = 0  # titles failing in a row on Trakt's side
    stopped = False
    with ThreadPoolExecutor(READERS) as pool:
        running = {}
        while True:
            while (
                not stopped and len(running) < READERS and time.monotonic() < deadline
            ):
                row = next(due, None)
                if row is None:
                    break
                running[pool.submit(one, row[1], row[2])] = row[0]
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                content_id = running.pop(future)
                try:
                    numbers = future.result()
                except (TraktBusy, requests.Timeout, requests.ConnectionError) as error:
                    # One title Trakt could not answer just now: it stays due for a later run
                    busy += 1
                    if busy >= BUSY_IN_A_ROW and not stopped:
                        logger.info(
                            "Trakt stopped after %s failures in a row: %s", busy, error
                        )
                        stopped = True
                    continue
                except (TraktError, requests.RequestException) as error:
                    if not stopped:
                        logger.info("Trakt stopped: %s", error)
                    stopped = True
                    continue
                busy = 0
                _store(content_id, numbers)
                done += 1
                found += bool(numbers)
    return {"done": done, "found": found}
