"""Plot vectors for the catalog: started from a job, made in the background.

The job writes every title's text out and starts integrations.plot_build
as a process of its own and returns at once (the worker runs one job at a
time). The model runs at Cloudflare Workers AI (bge-m3, multilingual), so
the server only sends text and stores what comes back. The first runs read
the whole catalog, as far as the day's allowance goes; after that only
titles that are new or whose text changed are sent, which takes seconds. When a run has written new vectors the catalog file is rebuilt so
pages see them.
"""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.core.cache import cache

from integrations import plot_build

logger = logging.getLogger(__name__)

RUN_SECONDS = 50 * 60
MIN_NEURONS = 50  # no run for less than this much of the day's allowance
# While the allowance is used up, a backlog this small is worked out on this
# server instead (a few seconds a plot, so about this many an hour or two)
HERE_MAX_WAITING = 2000
HERE_SECONDS = 3 * 60 * 60
MODEL = "@cf/baai/bge-m3"
TEXT_CHARS = 2000  # plenty for a plot; keeps every title's cost alike
KEYWORDS_KEPT = 10
SEEN_KEY = "silo-plots-catalog-version"


def folder():
    """Where the model, the vectors and the run's notes live."""
    path = (
        Path(
            getattr(settings, "CATALOG_DIR", "") or settings.BASE_DIR / "db" / "catalog"
        )
        / "plots"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def vectors_file():
    """The file the catalog build reads (it may not exist yet)."""
    return folder() / "plots.duckdb"


def neighbours_file():
    """Each title's nearest titles by plot (integrations.plot_neighbours), made each night."""
    return folder() / "neighbours.duckdb"


def cowatch_file():
    """Every title placed by what it is watched alongside (integrations.cowatch_map), made every 6 hours."""
    return folder() / "cowatch.duckdb"


def make_cowatch():
    """Work out the co-watch map again from the current catalog's links (a minute or two, at low priority)."""
    from integrations import catalog_store, cowatch_map

    catalog = catalog_store.current_file()
    if catalog is None:
        return {"skipped": "no catalog yet"}
    command = [sys.executable, cowatch_map.__file__, str(catalog), str(cowatch_file())]
    if Path("/usr/bin/nice").exists() or Path("/bin/nice").exists():
        command = ["nice", "-n", "15", *command]
    done = subprocess.run(  # noqa: S603 - our own script
        command,
        capture_output=True,
        text=True,
        timeout=60 * 60,
        check=False,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "2", "OMP_NUM_THREADS": "2"},
    )
    if done.returncode:
        logger.error("Co-watch map failed: %s", done.stderr[-2000:])
        return {"failed": done.stderr[-300:]}
    return json.loads(done.stdout.strip().splitlines()[-1])


def make_neighbours():
    """Work out the neighbours file again now (a few minutes, at low priority); its summary."""
    from integrations import plot_neighbours

    if not vectors_file().exists():
        return {"skipped": "no plot vectors yet"}
    # The job workers' own priority (they run under nice 10), not below it: at
    # nice 19 it got next to no CPU while the workers were busy and ran past the
    # hour every night from 16 Dec (it takes 8-15 minutes with a fair share)
    command = [
        sys.executable,
        plot_neighbours.__file__,
        str(vectors_file()),
        str(neighbours_file()),
    ]
    done = subprocess.run(  # noqa: S603 - our own script
        command,
        capture_output=True,
        text=True,
        timeout=2 * 60 * 60,
        check=False,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "2", "OMP_NUM_THREADS": "2"},
    )
    if done.returncode:
        logger.error("Plot neighbours failed: %s", done.stderr[-2000:])
        return {"failed": done.stderr[-300:]}
    return json.loads(done.stdout.strip().splitlines()[-1])


def text_of(title, year, genres, keywords, overview):
    """What the model reads for one title; '' when there is too little to go on."""
    overview = (overview or "").strip()
    keywords = [str(k) for k in (keywords or ())][:KEYWORDS_KEPT]
    if not overview and len(keywords) < 3:
        return ""
    parts = [f"{title} ({year})" if year else str(title)]
    if genres:
        parts.append(", ".join(str(g) for g in genres))
    if keywords:
        parts.append(", ".join(keywords))
    if overview:
        parts.append(overview)
    return ". ".join(parts)[:TEXT_CHARS]


def _write_texts(path):
    from users.models import SiloTitle

    count = 0
    rows = SiloTitle.objects.values_list(
        "content_id", "title", "year", "genres", "keywords", "overview"
    )
    with path.open("w", encoding="utf-8") as out:
        for content_id, *fields in rows.iterator(chunk_size=2000):
            text = text_of(*fields)
            if not text:
                continue
            digest = hashlib.blake2b(text.encode(), digest_size=8).hexdigest()
            out.write(
                json.dumps(
                    {"c": content_id, "h": digest, "t": text}, ensure_ascii=False
                )
                + "\n"
            )
            count += 1
    return count


def _alive(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    # A finished child of an ended worker can linger as a zombie
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().split(") ")[-1][:1] != "Z"
    except OSError:
        return True


def running():
    """Whether a run is going on now."""
    pid_file = folder() / "run.pid"
    try:
        return _alive(int(pid_file.read_text()))
    except (OSError, ValueError):
        return False


def status():
    """What the last finished run reported, with when; {} before the first."""
    path = folder() / "last.json"
    try:
        found = json.loads(path.read_text().strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return {}
    found["finished"] = path.stat().st_mtime
    found["running"] = running()
    # A run that broke off (out of memory, say) never replaces last.json: its
    # .part stays behind, and the next look must try again, not see "nothing new"
    found["failed"] = not found["running"] and (folder() / "last.json.part").exists()
    return found


def progress():
    """{"embedded", "todo", "stored", "per_second", "updated"} of the run going on now, or {}."""
    if not running():
        return {}
    try:
        found = json.loads((folder() / "progress.json").read_text())
    except (OSError, ValueError):
        return {}
    seconds = max(1.0, found.get("updated", 0) - found.get("started", 0))
    found["per_second"] = round(found.get("embedded", 0) / seconds, 1)
    left = found.get("todo", 0) - found.get("embedded", 0)
    found["minutes_left"] = (
        round(left / found["per_second"] / 60) if found["per_second"] else None
    )
    return found


def configured():
    """Whether the Cloudflare account and token are set."""
    return bool(os.environ.get("WORKER_ID") and os.environ.get("WORKER_API"))


def _neurons(chars):
    from integrations import workers_ai

    return (
        chars
        / workers_ai.CHARS_PER_TOKEN
        * workers_ai.NEURONS_PER_TOKEN[workers_ai.EMBED_MODEL]
    )


def running_neurons():
    """What the run going on now has used so far (counted for real once it ends)."""
    if not running():
        return 0.0
    try:
        found = json.loads((folder() / "progress.json").read_text())
    except (OSError, ValueError):
        return 0.0
    return _neurons(found.get("chars") or 0)


def _count_finished(last):
    """Add a finished run's use to the day's count, once."""
    from integrations import workers_ai

    if not last.get("finished"):
        return
    if cache.add(f"silo-plots-counted-{int(last['finished'])}", "1", 3 * 24 * 60 * 60):
        workers_ai.count(_neurons(last.get("chars") or 0))
        if last.get("stopped") == "allowance":
            workers_ai.mark_out(last.get("stop_text") or "")


def _publish_behind(last):
    """Whether the published file lacks vectors the last run had stored (a publish that broke off)."""
    if not last.get("stored"):
        return False
    try:
        return plot_build._published_count(str(vectors_file())) != last["stored"]
    except Exception:  # noqa: BLE001 - a file being replaced right now: look again next hour
        return False


def tick():
    """The hourly look: rebuild the catalog after a run, start the next one."""
    from integrations import catalog_store, silo_catalog, workers_ai

    if running():
        return "running"
    if not configured():
        return "not configured"
    last = status()
    _count_finished(last)
    built = (catalog_store.info() or {}).get("plots_at") or 0
    if last.get("published") and last["finished"] > built:
        catalog_store.request_build()
    version = cache.get(silo_catalog.VERSION_KEY) or 0
    behind = _publish_behind(last)
    if (
        last
        and not last.get("waiting")
        and not last.get("failed")
        and not behind
        and cache.get(SEEN_KEY) == version
    ):
        return "nothing new"
    workers_ai.probe()  # a refusal right after the reset should not stop the whole day
    if workers_ai.background_left() < MIN_NEURONS:
        if not start_here(last):
            return "waiting for tomorrow's allowance"
        cache.set(SEEN_KEY, version, None)
        return "started here"
    start()
    cache.set(SEEN_KEY, version, None)
    return "started"


def _max_chars():
    """Characters a run may send: its share of what is left of today's allowance."""
    from integrations import workers_ai

    per_char = (
        workers_ai.NEURONS_PER_TOKEN[workers_ai.EMBED_MODEL]
        / workers_ai.CHARS_PER_TOKEN
    )
    return int(workers_ai.background_left() / per_char)


def start_here(last=None):
    """Work a small backlog out on this server while Cloudflare is out; True if started."""
    from integrations import local_embed

    waiting = (last if last is not None else status()).get("waiting")
    if not waiting or waiting > HERE_MAX_WAITING or not local_embed.ready():
        return False
    return start(HERE_SECONDS, here=local_embed.folder())


def start(seconds=RUN_SECONDS, here=None):
    """Start a run in the background; False when one is going on already.

    here: the local model's folder, to work the vectors out on this server.
    """
    if running() or not configured():
        return False
    work = folder()
    shutil.rmtree(
        work / "model", ignore_errors=True
    )  # the old local model, no longer used
    texts = work / "texts.ndjson"
    _write_texts(texts)
    # A run at Cloudflare only waits on the network; one here uses both cores
    # (at low priority, so the site stays quick)
    threads = "2" if here else "1"
    env = {**os.environ, "OPENBLAS_NUM_THREADS": threads, "OMP_NUM_THREADS": threads}
    command = [
        sys.executable,
        plot_build.__file__,
        MODEL,
        str(texts),
        str(work / "work.duckdb"),
        str(vectors_file()),
        str(seconds),
        str(_max_chars()),
        *([str(here)] if here else []),
    ]
    if Path("/usr/bin/nice").exists() or Path("/bin/nice").exists():
        command = ["nice", "-n", "15", *command]
    with (
        (work / "last.json.part").open("w") as out,
        (work / "run.log").open("a") as log,
    ):
        process = subprocess.Popen(  # noqa: S603 - our own script
            [
                "/bin/sh",
                "-c",
                '"$@" && mv "$0.part" "$0"',
                str(work / "last.json"),
                *command,
            ],
            stdout=out,
            stderr=log,
            start_new_session=True,  # lives on after the job's worker ends
            env=env,
        )
    (work / "run.pid").write_text(str(process.pid))
    logger.info(
        "Plot vectors: run started%s (pid %s)",
        " on this server" if here else "",
        process.pid,
    )
    return True
