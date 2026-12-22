"""A read-only statistics page in the admin: watching across all users."""

import ast
import logging
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Max, Q
from django.db.models.functions import TruncDate
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from app.models import Anime, Episode, Movie, Status
from integrations import interrupted, silo_now_playing, silo_org

logger = logging.getLogger(__name__)

ACTIVITY_DAYS = 30
TOP_TITLES = 15
CAP_FACTOR = 3


def _per_user(since):
    """Return one row per user with their watching totals."""
    users = get_user_model().objects.order_by("username")
    movies = Movie.objects.filter(status=Status.COMPLETED.value)
    movie_counts = dict(
        movies.values_list("user").annotate(n=Count("id")).values_list("user", "n"),
    )
    recent_movies = dict(
        movies.filter(end_date__gte=since)
        .values_list("user")
        .annotate(n=Count("id"))
        .values_list("user", "n"),
    )
    last_movie = dict(
        movies.values_list("user")
        .annotate(last=Max("end_date"))
        .values_list("user", "last"),
    )
    episodes = Episode.objects.values("related_season__user")
    episode_counts = dict(
        episodes.annotate(n=Count("id")).values_list("related_season__user", "n"),
    )
    recent_episodes = dict(
        episodes.filter(end_date__gte=since)
        .annotate(n=Count("id"))
        .values_list("related_season__user", "n"),
    )
    last_episode = dict(
        episodes.annotate(last=Max("end_date")).values_list(
            "related_season__user",
            "last",
        ),
    )
    anime_counts = dict(
        Anime.objects.values_list("user")
        .annotate(n=Count("id"))
        .values_list(
            "user",
            "n",
        ),
    )

    rows = []
    for user in users:
        lasts = [d for d in (last_movie.get(user.id), last_episode.get(user.id)) if d]
        rows.append(
            {
                "user": user,
                "silo": user.silo_profile_name if user.silo_profile_id else "",
                "movies": movie_counts.get(user.id, 0),
                "episodes": episode_counts.get(user.id, 0),
                "anime": anime_counts.get(user.id, 0),
                "recent": recent_movies.get(user.id, 0)
                + recent_episodes.get(user.id, 0),
                "last_watch": max(lasts) if lasts else None,
            },
        )
    return rows


def _top_movies():
    return (
        Movie.objects.filter(status=Status.COMPLETED.value)
        .values("item__title", "item__media_id")
        .annotate(viewers=Count("user", distinct=True), watches=Count("id"))
        .order_by("-viewers", "-watches", "item__title")[:TOP_TITLES]
    )


def _top_shows():
    return (
        Episode.objects.values(
            "related_season__related_tv__item__title",
            "related_season__related_tv__item__media_id",
        )
        .annotate(
            viewers=Count("related_season__user", distinct=True),
            episodes=Count("id"),
        )
        .order_by("-viewers", "-episodes")[:TOP_TITLES]
    )


def _activity(since):
    """Return movies and episodes watched per day, oldest first, for bars."""
    per_day = {}
    for model, field in ((Movie, "movies"), (Episode, "episodes")):
        rows = (
            model.objects.filter(end_date__gte=since)
            .annotate(day=TruncDate("end_date"))
            .values("day")
            .annotate(n=Count("id"))
        )
        for row in rows:
            per_day.setdefault(row["day"], {"movies": 0, "episodes": 0})[field] = row[
                "n"
            ]

    today = timezone.localdate()
    days = []
    for offset in range(ACTIVITY_DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        counts = per_day.get(day, {"movies": 0, "episodes": 0})
        days.append(
            {"day": day, **counts, "total": counts["movies"] + counts["episodes"]}
        )
    # One huge day (a first import) would flatten every other bar: when the
    # biggest day is far above the rest, the scale stops at the runner-up
    totals = sorted((d["total"] for d in days), reverse=True)
    peak = totals[0] if totals else 0
    if len(totals) > 1 and totals[1] and peak > CAP_FACTOR * totals[1]:
        peak = round(totals[1] * 1.25)
    peak = peak or 1
    for d in days:
        d["capped"] = d["total"] > peak
        d["percent"] = min(100, round(100 * d["total"] / peak))
    return days


def statistics_view(request):
    """Show watching statistics for every user (staff only, read-only)."""
    since = timezone.now() - timedelta(days=ACTIVITY_DAYS)
    users = _per_user(since)
    context = {
        **admin.site.each_context(request),
        "title": _("Watching statistics"),
        "users": users,
        "totals": {
            "users": len(users),
            "silo": sum(1 for row in users if row["silo"]),
            "active": sum(1 for row in users if row["recent"]),
            "movies": sum(row["movies"] for row in users),
            "episodes": sum(row["episodes"] for row in users),
        },
        "watchers": sorted(
            (row for row in users if row["movies"] or row["episodes"] or row["anime"]),
            key=lambda row: (-row["recent"], -(row["movies"] + row["episodes"])),
        ),
        "idle": [
            row
            for row in users
            if not (row["movies"] or row["episodes"] or row["anime"])
        ],
        "top_movies": _top_movies(),
        "top_shows": _top_shows(),
        "activity": _activity(since),
        "activity_days": ACTIVITY_DAYS,
    }
    return TemplateResponse(request, "admin/silotrack_statistics.html", context)


BRIDGE_MODE_LABELS = {
    "realtime": gettext_lazy("Live"),
    "polling": gettext_lazy("Polling every minute"),
    "reconnecting": gettext_lazy("Reconnecting"),
    "key rejected": gettext_lazy("Key rejected"),
    "starting": gettext_lazy("Starting"),
}


def _bridge_status():
    """Return the bridge's per-user modes by username, or None if unreachable."""
    if not settings.SILO_BRIDGE_STATUS_URL:
        return None
    try:
        response = requests.get(settings.SILO_BRIDGE_STATUS_URL, timeout=2)
        response.raise_for_status()
        return response.json().get("users", {})
    except (requests.RequestException, ValueError) as error:
        logger.info("Could not read the bridge status: %s", error)
        return None


def _now_playing_quietly(user):
    try:
        return silo_now_playing.now_playing(user)
    except Exception:
        logger.exception("Now playing failed for %s", user.username)
        return None
    finally:
        connection.close()


def now_watching_view(request):
    """Show what every connected user is watching now, with their sync health."""
    users = list(
        get_user_model().objects.exclude(silo_profile_id="").order_by("username")
    )
    # Each user is a Silo call; ask for everyone (and the bridge) at once
    with ThreadPoolExecutor(max_workers=NOW_PLAYING_THREADS) as pool:
        bridge_future = pool.submit(_bridge_status)
        playing_by_user = dict(
            zip(users, pool.map(_now_playing_quietly, users), strict=True),
        )
        bridge = bridge_future.result()
    rows = []
    for user in users:
        playing = playing_by_user[user]
        mode = (bridge or {}).get(user.username, {}).get("mode")
        rows.append(
            {
                "user": user,
                "playing": playing,
                "playing_unknown": playing is None,
                "bridge_mode": BRIDGE_MODE_LABELS.get(mode, mode or ""),
            },
        )
    rows.sort(key=lambda row: (not row["playing"], row["user"].username))
    context = {
        **admin.site.each_context(request),
        "title": _("Watching now"),
        "rows": rows,
        "watching": sum(1 for row in rows if row["playing"]),
        "idle_count": sum(1 for row in rows if not row["playing"]),
        "problem_count": sum(
            1
            for row in rows
            if not row["playing"]
            and (row["playing_unknown"] or row["user"].silo_last_error)
        ),
        "bridge_known": bridge is not None,
        "bridge_configured": bool(settings.SILO_BRIDGE_STATUS_URL),
    }
    return TemplateResponse(request, "admin/silotrack_now_watching.html", context)


FAILED_TASK_HOURS = 24
STALE_SYNC = timedelta(minutes=30)


def _task_user_id(args):
    """Return the user ID a Silo or import task was given, if it is first."""
    if isinstance(args, str):
        try:
            args = ast.literal_eval(args)
        except (ValueError, SyntaxError):
            return None
    if isinstance(args, (list, tuple)) and args and isinstance(args[0], int):
        return args[0]
    return None


WORKER_COUNT_KEY = "th-admin-worker-count"
WORKER_COUNT_SECONDS = 10 * 60
WORKER_RETRY_SECONDS = 30
NOW_PLAYING_THREADS = 8


def _worker_jobs():
    """Ask the worker what runs and waits now; None if it does not answer."""
    from config.celery import app as celery_app

    try:
        # Replies stop the wait once every known worker answered, so the
        # page does not always sit out the whole timeout
        workers = cache.get(WORKER_COUNT_KEY)
        if workers is None:
            workers = len(celery_app.control.ping(timeout=1.0) or [])
            # A missing worker is asked again sooner than a known one
            cache.set(
                WORKER_COUNT_KEY,
                workers,
                WORKER_COUNT_SECONDS if workers else WORKER_RETRY_SECONDS,
            )
        if not workers:
            return None
        inspect = celery_app.control.inspect(timeout=1.5, limit=workers)
        active = inspect.active()
        if active is None:
            # No worker replied at all: it is down or busy past the timeout
            return None
        reserved = inspect.reserved() or {}
        with celery_app.connection_for_read() as connection:
            queued = connection.default_channel.client.llen("celery")
    except Exception as error:  # noqa: BLE001
        logger.info("Could not ask the worker for its jobs: %s", error)
        return None

    def jobs(by_worker):
        return [
            {
                "name": job.get("name"),
                "user_id": _task_user_id(job.get("args")),
                "started": datetime.fromtimestamp(job["time_start"], tz=UTC)
                if job.get("time_start")
                else None,
            }
            for worker_jobs in by_worker.values()
            for job in worker_jobs
        ]

    return {
        "running": jobs(active),
        "reserved": jobs(reserved),
        "queued": queued + sum(len(v) for v in reserved.values()),
    }


def _memory():
    """Return server and container memory in MB, from inside the container."""
    result = {}
    try:
        meminfo = dict(
            line.split(":", 1)
            for line in Path("/proc/meminfo").read_text().splitlines()
        )
        total = int(meminfo["MemTotal"].split()[0]) // 1024
        available = int(meminfo["MemAvailable"].split()[0]) // 1024
        result["server_total"] = total
        result["server_used"] = total - available
        result["server_percent"] = round(100 * (total - available) / total)
    except (OSError, KeyError, ValueError):
        pass
    try:
        used = int(Path("/sys/fs/cgroup/memory.current").read_text()) // 2**20
        limit_text = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        result["container_used"] = used
        if limit_text != "max":
            result["container_limit"] = int(limit_text) // 2**20
    except (OSError, ValueError):
        pass
    return result


def _last_imports(usernames):
    """The latest Silo import per user id: when and whether it worked."""
    from django_celery_results.models import TaskResult

    latest = {}
    for result in TaskResult.objects.filter(
        task_name="Silo: import history",
    ).order_by("-date_done")[:500]:
        user_id = _task_user_id(result.task_args)
        if user_id in usernames and user_id not in latest:
            latest[user_id] = {
                "when": result.date_done or result.date_created,
                "status": result.status,
                "failed": result.status == "FAILURE",
            }
    return latest


def _silo_keys(connected, usernames):
    """One row per connected user: key check, last sync and last import."""
    from integrations import silo_health

    users = list(connected)
    states = silo_health.key_states(users)
    imports = _last_imports(usernames)
    rows = []
    for user in users:
        state = states.get(user.id)
        rows.append(
            {
                "user": user,
                "key": state,
                "key_bad": bool(state) and state["state"] in ("rejected", "missing"),
                "key_limited": bool(state) and state["state"] == "limited",
                "last_import": imports.get(user.id),
            },
        )
    order = {True: 0, False: 1}
    rows.sort(
        key=lambda r: (order[r["key_bad"]], order[r["key_limited"]], r["user"].username)
    )
    return rows


def _key_fine(row):
    """A key that works, with a last import that did not fail."""
    return (
        bool(row["key"])
        and not row["key_bad"]
        and not row["key_limited"]
        and not (row["last_import"] and row["last_import"]["failed"])
    )


def _processes(sample=0.5):
    """This container's processes, busiest first: [{"pid", "name", "cpu", "mb"}].

    CPU is percent of one core over a short sample, read from /proc (Linux
    only; [] elsewhere).
    """
    import time
    from pathlib import Path

    def ticks():
        found = {}
        for folder in Path("/proc").glob("[0-9]*"):
            try:
                stat = (folder / "stat").read_text().rsplit(") ", 1)[1].split()
                cmd = (
                    (folder / "cmdline")
                    .read_bytes()
                    .replace(b"\0", b" ")
                    .decode(errors="replace")
                    .strip()
                )
                found[int(folder.name)] = (
                    int(stat[11]) + int(stat[12]),
                    int(stat[21]) * 4096,
                    cmd,
                )
            except (OSError, IndexError, ValueError):
                continue
        return found

    before = ticks()
    if not before:
        return []
    time.sleep(sample)
    after = ticks()
    hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    rows = []
    for pid, (used, rss, cmd) in after.items():
        start = before.get(pid, (used, 0, ""))[0]
        rows.append(
            {
                "pid": pid,
                "name": (cmd or "?")[:140],
                "cpu": round((used - start) / hz / sample * 100),
                "mb": round(rss / 1e6),
            }
        )
    rows.sort(key=lambda row: (row["cpu"], row["mb"]), reverse=True)
    return rows[:15]


def _pressure():
    """[(name, value)] what the container is short of: CPU, memory or disk (Linux PSI and cgroup)."""
    found = []

    def read(path):
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return None

    for kind in ("cpu", "memory", "io"):
        text = read(f"/proc/pressure/{kind}") or read(f"/sys/fs/cgroup/{kind}.pressure")
        if text:
            found.append((f"pressure {kind}", " | ".join(text.splitlines())))
    found.append(("load", read("/proc/loadavg")))
    # The whole machine's CPU time (jiffies): user nice system idle iowait irq softirq steal
    found.append(("host cpu", (read("/proc/stat") or "").split("\n", 1)[0]))
    found.append(("cpus", str(os.cpu_count())))
    for name in (
        "cpu.max",
        "memory.max",
        "memory.current",
        "memory.swap.current",
        "memory.high",
    ):
        found.append((name, read(f"/sys/fs/cgroup/{name}")))
    stat = read("/sys/fs/cgroup/cpu.stat") or ""
    found.append(("cpu.stat", " ".join(stat.split()[:12])))
    mem = dict(
        line.split()
        for line in (read("/sys/fs/cgroup/memory.stat") or "").splitlines()
        if " " in line
    )
    found.append(
        (
            "memory.stat MB",
            " ".join(
                f"{k}={int(mem[k]) // 1_000_000}"
                for k in ("anon", "file", "file_mapped", "shmem")
                if k in mem
            )
            + " "
            + " ".join(
                f"{k}={mem[k]}"
                for k in ("pgmajfault", "workingset_refault_file")
                if k in mem
            ),
        )
    )
    try:
        from integrations import catalog_store

        folder = catalog_store._folder()
        sizes = [
            (p.name, p.stat().st_size // 1_000_000)
            for p in folder.iterdir()
            if p.is_file()
        ]
        found.append(
            ("catalog files MB", " ".join(f"{n}={mb}" for n, mb in sorted(sizes)))
        )
        spill = sum(p.stat().st_size for p in folder.rglob("*.tmp")) // 1_000_000
        found.append(("spill MB", str(spill)))
        found.append(
            (
                "catalog sizing",
                f"server {catalog_store.server_mb()} MB · memory {catalog_store.MEMORY_MB} MB · "
                f"{catalog_store.QUERY_SLOTS} slots · {catalog_store.USER_TABLES} users · "
                f"build {catalog_store.BUILD_MB} MB / {catalog_store.BUILD_THREADS} threads",
            )
        )
    except Exception as error:  # noqa: BLE001
        found.append(("catalog files", repr(error)))
    return [(name, value) for name, value in found if value]


def _threads():
    """Where this web process' other threads are now: [(name, short stack)].

    Shows what slow pages are waiting on (a lock, a query, another service).
    """
    import sys
    import threading
    import traceback

    names = {thread.ident: thread.name for thread in threading.enumerate()}
    me = threading.get_ident()
    found = []
    for ident, frame in sys._current_frames().items():
        if ident == me:
            continue
        stack = [
            f"{f.filename.rsplit('/yamtrack/', 1)[-1]}:{f.lineno} {f.name}"
            for f in traceback.extract_stack(frame)
            if "/yamtrack/" in f.filename and "site-packages" not in f.filename
        ]
        if stack:
            found.append((names.get(ident, str(ident)), stack[-6:]))
    return found


def _books_state():
    """SiloBooks: its own health answer, and what the bridge holds here."""
    from app.models import Adaptation, BookAuthor, BookLink, BookReader
    from integrations import book_home

    week = timezone.now() - timedelta(days=7)
    return {
        "configured": bool(settings.SILOTRACK_BOOK_SECRET),
        "health": book_home.health() if settings.SILOTRACK_BOOK_SECRET else None,
        "readers": BookReader.objects.count(),
        "readers_week": BookReader.objects.filter(last_seen__gte=week).count(),
        "links": BookLink.objects.count(),
        "adaptations": Adaptation.objects.count(),
        "adaptations_shown": Adaptation.objects.filter(confidence__gte=0.8).count(),
        "authors": BookAuthor.objects.count(),
    }


def health_view(request):
    """Show background jobs, bridge, memory and users needing attention."""
    from django_celery_results.models import TaskResult

    from integrations import silo_health, tasks

    if request.method == "POST" and request.POST.get("action") == "check_keys":
        tasks.silo_check_keys.delay()
        messages.success(
            request,
            _("Checking every Silo key now. Reload the page in a minute."),
        )
        return redirect("admin:silotrack_health")
    if request.method == "POST" and request.POST.get("action") == "evaluate_taste":
        tasks.taste_model_evaluate.delay()
        messages.success(
            request, _("Checking the suggestions now. Reload the page in a minute.")
        )
        return redirect("admin:silotrack_health")

    user_model = get_user_model()
    usernames = dict(user_model.objects.values_list("id", "username"))
    processes = _processes()
    threads = _threads()
    worker = _worker_jobs()
    if worker:
        for job in worker["running"] + worker["reserved"]:
            job["username"] = usernames.get(job["user_id"], "")

    since = timezone.now() - timedelta(hours=FAILED_TASK_HOURS)
    failed, cut_off = [], []
    for result in TaskResult.objects.filter(
        status="FAILURE",
        date_done__gte=since,
    ).order_by("-date_done")[:40]:
        job = {
            "name": result.task_name,
            "username": usernames.get(_task_user_id(result.task_args), ""),
            "when": result.date_done,
            "error": (result.result or "")[:300],
        }
        if interrupted.is_interrupted(result):
            job["retried"] = interrupted.was_retried(result.task_id)
            cut_off.append(job)
        else:
            failed.append(job)
    failed = failed[:20]

    stale_before = timezone.now() - STALE_SYNC
    connected = (
        user_model.objects.exclude(silo_profile_id="")
        .annotate(unmatched=Count("silo_unmatched"))
        .order_by("username")
    )
    attention = [
        {
            "user": user,
            "error": user.silo_last_error,
            "stale": not user.silo_last_sync_at
            or user.silo_last_sync_at < stale_before,
            "unmatched": user.unmatched,
        }
        for user in connected
        if user.silo_last_error
        or not user.silo_last_sync_at
        or user.silo_last_sync_at < stale_before
        or user.unmatched
    ]

    bridge = _bridge_status()
    bridge_modes = [
        {
            "username": name,
            "mode": BRIDGE_MODE_LABELS.get(info.get("mode"), info.get("mode")),
        }
        for name, info in sorted((bridge or {}).items())
    ]
    silo_keys = _silo_keys(connected, usernames)
    context = {
        **admin.site.each_context(request),
        "title": _("System health"),
        "processes": processes,
        "threads": threads,
        "pressure": _pressure(),
        "ai": _ai_state(),
        "worker": worker,
        "failed": failed,
        "cut_off": cut_off,
        "failed_hours": FAILED_TASK_HOURS,
        "bridge_configured": bool(settings.SILO_BRIDGE_STATUS_URL),
        "bridge": bridge,
        "bridge_modes": bridge_modes,
        "memory": _memory(),
        "attention": attention,
        "connected_count": connected.count(),
        "silo_keys": silo_keys,
        "keys_ok": [row for row in silo_keys if _key_fine(row)],
        "keys_problem": [row for row in silo_keys if not _key_fine(row)],
        "bridge_counts": Counter(
            str(row["mode"]) for row in bridge_modes
        ).most_common(),
        "backup": silo_health.last_backup(),
        "stale_minutes": int(STALE_SYNC.total_seconds() // 60),
    }
    from app import timing

    context["books"] = _books_state()
    context["taste"] = _taste_stats()
    context["slow_pages"] = timing.slowest()
    context["slow_ms"] = timing.SLOW_MS
    return TemplateResponse(request, "admin/silotrack_health.html", context)


def _taste_stats():
    """The taste model's size, its last check and how "Til dig" rows do."""
    from django.db.models import Sum

    from app import taste_model
    from users.models import (
        SiloCollection,
        SiloTitle,
    )

    built = taste_model.info() or {}
    titles = cache.get("admin-catalog-counts")
    if titles is None:
        titles = SiloTitle.objects.aggregate(
            total=Count("content_id"),
            waiting=Count("content_id", filter=Q(enriched_at__isnull=True)),
            posters=Count("content_id", filter=~Q(image="")),
            links_missing=Count("content_id", filter=Q(links_at__isnull=True)),
            trakt_read=Count("content_id", filter=Q(trakt_at__isnull=False)),
            trakt_found=Count(
                "content_id", filter=Q(trakt_votes__gt=0) | ~Q(cowatch=[])
            ),
        )
        cache.set("admin-catalog-counts", titles, 60)
    rows = SiloCollection.objects.filter(
        kind__in=("foryou", "foryou-movie", "foryou-tv")
    ).exclude(silo_id="")
    # First-screen showings while the user watches, fading (SiloCollection.shown_recent)
    totals = rows.aggregate(shown=Sum("shown_recent"), started=Sum("started_recent"))
    shown = round(totals["shown"] or 0)
    started = round(totals["started"] or 0)
    from integrations import movielens

    return {
        "titles": built.get("titles", 0),
        "terms": built.get("terms", 0),
        "built_at": built.get("at"),
        "cowatch": built.get("cowatch"),
        "rated": built.get("rated"),
        "catalog": titles,
        "trakt_charts": len(cache.get("trakt-charts") or ()),
        "movielens": movielens.status(),
        "evaluation": taste_model.last_evaluation(),
        "history": taste_model.evaluation_history(),
        "blend": taste_model.blend(),
        "plots": _plots_status(),
        "rows": rows.count(),
        "shown": shown,
        "started": started,
        "share": round(100 * started / shown, 1) if shown else 0,
        "by_kind": _row_kinds(),
    }


def _row_kinds():
    """[{"kind", "started", "shown", "share"}] how each kind of Silo row does, best first.

    Fading first-screen counts (SiloCollection.shown_recent) summed over
    users; a library page's row counts with its start screen kind.
    """
    from integrations import silo_collections
    from users.models import SiloCollection

    totals = defaultdict(lambda: [0.0, 0.0])
    for kind, shown, started in (
        SiloCollection.objects.exclude(silo_id="")
        .filter(shown_recent__gt=0)
        .values_list(
            "kind",
            "shown_recent",
            "started_recent",
        )
    ):
        base = kind.rpartition(".")[2]
        base = "foryou" if base.startswith("foryou") else base
        if base.partition(":")[0] in silo_collections.NOT_COUNTED:
            continue
        totals[base][0] += shown
        totals[base][1] += started
    found = [
        {
            "kind": kind,
            "shown": round(shown),
            "started": round(started, 1),
            "share": round(100 * started / shown, 1),
        }
        for kind, (shown, started) in totals.items()
        if shown >= 1
    ]
    return sorted(found, key=lambda r: (-r["share"], -r["shown"]))


def _ai_state():
    """Cloudflare Workers AI today, and the tags made with it."""
    from integrations import tags, workers_ai

    try:
        return {
            **workers_ai.state(),
            "tags": tags.summary(),
            "tag_queue": tags.queue(),
            "tag_coverage": tags.coverage(),
            "tag_known": tags.known_progress(),
            "languages": overview_languages(),
        }
    except Exception:
        logger.debug("Workers AI state", exc_info=True)
        return {}


DANISH_WORDS = [
    "og",
    "det",
    "den",
    "til",
    "på",
    "med",
    "af",
    "som",
    "har",
    "hun",
    "hans",
    "efter",
    "sin",
    "sit",
    "ikke",
    "der",
    "er",
]
ENGLISH_WORDS = [
    "the",
    "and",
    "of",
    "is",
    "his",
    "with",
    "who",
    "when",
    "their",
    "from",
    "that",
    "this",
    "she",
    "he",
]


def overview_languages():
    """How many plot texts read as Danish or English (by their small words); cached for an hour."""
    from integrations import catalog_store

    found = cache.get("overview-languages")
    if found is not None:
        return found
    store = catalog_store.get()
    if store is None:
        return {}
    rows = store.rows(
        """
        WITH w AS (
            SELECT vote_count >= 300 AS popular,
                   regexp_extract_all(lower(left(overview, 400)), '[a-zæøå]+') AS words
            FROM c.titles WHERE coalesce(overview, '') <> ''
        ), n AS (
            SELECT popular,
                   len(list_filter(words, x -> list_contains(strs($da), x))) AS da,
                   len(list_filter(words, x -> list_contains(strs($en), x))) AS en
            FROM w
        )
        SELECT popular, count(*) FILTER (WHERE da > en), count(*) FILTER (WHERE en > da), count(*)
        FROM n GROUP BY popular
        """,
        {"da": DANISH_WORDS, "en": ENGLISH_WORDS},
    )
    found = {"all": [0, 0, 0], "popular": [0, 0, 0]}
    for popular, da, en, total in rows:
        for key in ("all", "popular") if popular else ("all",):
            found[key] = [
                a + b for a, b in zip(found[key], (da, en, total), strict=True)
            ]
    found = {
        key: {
            "danish": da,
            "english": en,
            "total": total,
            "english_share": round(100 * en / total) if total else 0,
        }
        for key, (da, en, total) in found.items()
    }
    from users.models import SiloTitle

    found["danish"] = {
        "asked": SiloTitle.objects.filter(translated_at__isnull=False).count(),
        "plots": SiloTitle.objects.exclude(overview_da="").count(),
        "ai_plots": SiloTitle.objects.filter(overview_da="")
        .exclude(overview_ai="")
        .count(),
        "titles": SiloTitle.objects.filter(original_language="da")
        .exclude(title_da="")
        .count(),
    }
    cache.set("overview-languages", found, 60 * 60)
    return found


def _plots_status():
    """What the plot vectors' background run last reported ({} before the first)."""
    from integrations import plots

    try:
        found = {**plots.status(), "progress": plots.progress()}
    except OSError:
        return {}
    try:
        log = plots.folder() / "run.log"
        # Only what the last run wrote: a run that went well leaves an older error behind
        if found.get("failed") or log.stat().st_mtime > (found.get("finished") or 0):
            found["log"] = log.read_text(errors="replace").strip().splitlines()[-4:]
    except OSError:
        pass
    return found


USER_ACTIONS = (
    "deactivate",
    "activate",
    "disconnect_silo",
    "import_silo",
    "reset_silo",
    "check_silo",
)


def _welcomed_ids():
    """Ids of users with a welcome mail that did not fail."""
    from users.models import MailMessage

    rows = (
        MailMessage.objects.filter(kind=MailMessage.Kind.WELCOME)
        .exclude(status="failed")
        .values_list("user_id", "onboarding__user_id")
    )
    return {uid for pair in rows for uid in pair if uid}


def users_view(request):
    """List users with simple account and Silo actions."""
    user_model = get_user_model()
    if request.method == "POST":
        action = request.POST.get("action")
        target = user_model.objects.filter(id=request.POST.get("user_id")).first()
        if target is None or action not in USER_ACTIONS:
            messages.error(request, _("Unknown user or action."))
        elif target == request.user and action == "deactivate":
            messages.error(request, _("You cannot deactivate your own account."))
        else:
            messages.success(request, _apply_user_action(target, action))
        back = request.POST.get("next", "")
        if back and url_has_allowed_host_and_scheme(back, {request.get_host()}):
            return redirect(back)
        return redirect("admin:silotrack_users")

    from integrations import silo_health

    users = list(
        user_model.objects.annotate(unmatched=Count("silo_unmatched")).order_by(
            "username",
        ),
    )
    states = silo_health.key_states(users)
    welcomed = _welcomed_ids()
    last_movie = dict(
        Movie.objects.filter(end_date__isnull=False)
        .values_list("user")
        .annotate(last=Max("end_date"))
        .values_list("user", "last"),
    )
    last_episode = dict(
        Episode.objects.filter(end_date__isnull=False)
        .values("related_season__user")
        .annotate(last=Max("end_date"))
        .values_list("related_season__user", "last"),
    )
    for row in users:
        lasts = [d for d in (last_movie.get(row.id), last_episode.get(row.id)) if d]
        row.last_watch = max(lasts) if lasts else None
        row.welcomed = row.id in welcomed
        row.key = states.get(row.id) if row.silo_profile_id else None
        row.key_problem = bool(row.silo_last_error) or bool(
            row.key and row.key["state"] != "ok",
        )
    overview = silo_org.people_overview()
    only_in_silo = []
    if overview:
        mine = {row.silo_profile_id for row in users if row.silo_profile_id}
        for row in users:
            row.silo = overview["by_profile"].get(row.silo_profile_id)
            row.silo_inactive = bool(
                row.silo and row.silo["status"] and row.silo["status"] != "active",
            )
        only_in_silo = [
            person
            for person in overview["people"]
            if not any(p["profile_id"] in mine for p in person["profiles"])
        ]
    context = {
        **admin.site.each_context(request),
        "title": _("Users"),
        "users": users,
        "silo_overview": overview,
        "only_in_silo": only_in_silo,
        "invitations": overview["invitations"] if overview else [],
    }
    return TemplateResponse(request, "admin/silotrack_users.html", context)


def _apply_user_action(user, action):
    """Carry out one action on a user and return the message to show."""
    from integrations import tasks

    if action == "deactivate":
        user.is_active = False
        user.save(update_fields=["is_active"])
        return _("%(user)s can no longer sign in.") % {"user": user.username}
    if action == "activate":
        user.is_active = True
        user.save(update_fields=["is_active"])
        return _("%(user)s can sign in again.") % {"user": user.username}
    if action == "disconnect_silo":
        user.silo_api_key = ""
        user.silo_profile_id = ""
        user.silo_profile_name = ""
        user.silo_connected_at = None
        user.silo_last_error = ""
        user.silo_synced_until = None
        user.save(
            update_fields=[
                "silo_api_key",
                "silo_profile_id",
                "silo_profile_name",
                "silo_connected_at",
                "silo_last_error",
                "silo_synced_until",
            ],
        )
        return _("%(user)s is no longer connected to Silo.") % {"user": user.username}
    if action == "check_silo":
        from integrations import silo, silo_sync

        try:
            probe = silo_sync.history_probe(user)
        except silo.SiloError as error:
            return _("Silo check for %(user)s failed: %(error)s") % {
                "user": user.username,
                "error": error,
            }

        def shown(n):
            return f"{n}+" if n >= probe["limit"] else str(n)

        sources = ", ".join(f"{k}: {v}" for k, v in probe["sources"].items()) or "—"
        return _(
            "Silo for %(user)s: %(completed)s finished titles, %(in_progress)s in "
            "progress, %(history)s history entries (%(sources)s). Last watched: "
            "%(latest)s.",
        ) % {
            "user": user.username,
            "completed": shown(probe["completed"]),
            "in_progress": shown(probe["in_progress"]),
            "history": shown(probe["history"]),
            "sources": sources,
            "latest": probe["latest"] or "—",
        }
    if action == "reset_silo":
        # Imported here: users.silo_onboarding imports integration tasks
        from users import silo_onboarding

        try:
            report = silo_onboarding.reset_user(user)
        except silo_onboarding.SetupError as error:
            return str(error)
        if report is None:
            return _(
                "No stored Silo password for %(user)s. Reset them on the Silo "
                "start screen page with their password, or let them do it on "
                "their Kom i gang page.",
            ) % {"user": user.username}
        return silo_onboarding.summarize(user.username, report)
    # The remaining action starts an import from Silo
    if not (user.silo_api_key and user.silo_profile_id):
        return _("%(user)s is not connected to Silo.") % {"user": user.username}
    tasks.silo_import_history.delay(user.id)
    return _("Import from Silo started for %(user)s.") % {"user": user.username}


def database_view(request):
    """Mere › Database: Django's own table pages, for advanced changes."""
    from app import admin_tidy

    context = {
        **admin.site.each_context(request),
        "title": "Database",
        "sections": admin_tidy.sections(),
    }
    return TemplateResponse(request, "admin/silotrack_database.html", context)


LINK_EXPIRY_WARNING = timedelta(days=2)


def dashboard_context(request):  # noqa: ARG001
    """What the front page shows: a few numbers and what needs attention."""
    from django.urls import reverse
    from django_celery_results.models import TaskResult

    from integrations import silo_health
    from users.models import SiloManagerLogin, SiloOnboarding

    now = timezone.now()
    users = get_user_model().objects.filter(is_active=True)
    connected = list(users.exclude(silo_profile_id=""))
    today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    watched_today = (
        Movie.objects.filter(end_date__gte=today).count()
        + Episode.objects.filter(end_date__gte=today).count()
    )
    links = SiloOnboarding.objects.filter(revoked=False, expires_at__gt=now)

    attention = []

    def flag(text, url_name, level="warn"):
        attention.append(
            {"text": text, "url": reverse(f"admin:{url_name}"), "level": level}
        )

    manager = SiloManagerLogin.current()
    if manager is None:
        flag(
            "Intet Silo-administratorlogin gemt: der kan ikke oprettes brugere.",
            "silotrack_silo_connection",
        )
    elif manager.last_error:
        flag(
            f"Silo-administratorlogin fejlede sidst: {manager.last_error}",
            "silotrack_silo_connection",
            "bad",
        )
    states = silo_health.key_states(connected)
    bad_keys = sum(
        1 for s in states.values() if s and s["state"] in ("rejected", "missing")
    )
    if bad_keys:
        flag(f"{bad_keys} Silo-nøgle(r) virker ikke.", "silotrack_health", "bad")
    sync_errors = sum(1 for user in connected if user.silo_last_error)
    if sync_errors:
        flag(f"{sync_errors} bruger(e) har synkroniseringsfejl.", "silotrack_health")
    backup = silo_health.last_backup()
    if backup is None:
        flag("Ingen backup registreret endnu.", "silotrack_health")
    elif backup["stale"]:
        flag("Ingen backup i over 36 timer.", "silotrack_health", "bad")
    failed = (
        TaskResult.objects.filter(
            status="FAILURE",
            date_done__gte=now - timedelta(hours=FAILED_TASK_HOURS),
        )
        .exclude(result__contains=interrupted.MARK)
        .count()
    )
    if failed:
        flag(f"{failed} baggrundsjob fejlede det seneste døgn.", "silotrack_health")
    expiring = links.filter(
        first_opened_at__isnull=True,
        expires_at__lt=now + LINK_EXPIRY_WARNING,
    ).count()
    if expiring:
        flag(
            f"{expiring} velkomstlink(s) udløber snart uden at være åbnet.",
            "silotrack_links",
        )

    return {
        "numbers": [
            {
                "label": "Aktive brugere",
                "value": users.count(),
                "url": reverse("admin:silotrack_users"),
            },
            {
                "label": "Forbundet til Silo",
                "value": len(connected),
                "url": reverse("admin:silotrack_users"),
            },
            {
                "label": "Set i dag",
                "value": watched_today,
                "url": reverse("admin:silotrack_statistics"),
            },
            {
                "label": "Aktive velkomstlinks",
                "value": links.count(),
                "url": reverse("admin:silotrack_links"),
            },
        ],
        "attention": attention,
    }
