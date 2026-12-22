"""Keep the heavy background jobs from running the server out of memory.

The server is shared: Silo and its helpers live on it too. On 18 Dec the site
and Silo stalled twice (03:41 and 04:14 Danish time) when a catalog build, plot
vectors, plot neighbours and the hourly rows all started at once, and memory
ran out for the whole machine. A heavy job now starts only when the server has
room for it, and the builders (which each take a gigabyte or two) run one at a
time; a job that has to wait is sent again a few minutes later.
"""

import functools
import logging
import time

from celery import current_task
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Free memory (MemAvailable, the whole server) a heavy job needs before it starts.
# Builders take up to ~2 GB; the reading jobs open the catalog (~1 GB at most)
BUILD_FREE_MB = 1800
READ_FREE_MB = 1000
BUILD_LOCK_KEY = "memory-guard-build"
BUILD_LOCK_SECONDS = 45 * 60  # longer than any build; let go early when it ends
QUEUE_KEY = "memory-guard-builders-waiting"  # {task name: when it first had to wait}
QUEUE_STALE = 2 * 60 * 60  # a waiter not seen again for this long gave up
READ_SLOTS = 2  # heavy reading jobs (rows, Opdag, catalog news) side by side
READ_KEY = "memory-guard-read-{}"
RETRY_SECONDS = 4 * 60
MAX_TRIES = 15  # about an hour of waiting before the run is skipped
TRY_ARG = "_memory_try"


def available_mb():
    """Memory the server can still give out, in MB (None when it cannot be read)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _send_again(args, kwargs, tries, reason):
    task = current_task
    name = getattr(task, "name", "?")
    if (
        task is None
        or not getattr(task, "request", None)
        or task.request.called_directly
    ):
        logger.info("Memory guard: %s skipped (%s)", name, reason)
        return {"skipped": reason}
    if tries >= MAX_TRIES:
        logger.warning(
            "Memory guard: %s skipped after %d tries (%s)", name, tries, reason
        )
        return {"skipped": reason, "tries": tries}
    task.apply_async(
        args=args, kwargs={**kwargs, TRY_ARG: tries + 1}, countdown=RETRY_SECONDS
    )
    logger.info("Memory guard: %s waits %d s (%s)", name, RETRY_SECONDS, reason)
    return {"waiting": reason, "try": tries + 1}


def _waiting():
    now = time.time()
    return {
        name: (first, seen)
        for name, (first, seen) in (cache.get(QUEUE_KEY) or {}).items()
        if now - seen < QUEUE_STALE
    }


def _turn(name):
    """Whether this builder may take the slot: none that has waited longer is still waiting.

    The catalog file is asked for again after every change, so without turns it
    took the slot back each time it came free and the other builders (plot
    neighbours, co-watch map, MovieLens, evaluation) waited until they gave up.
    """
    waiting = _waiting()
    mine = waiting.get(name, (time.time(), 0))[0]
    return not any(
        first < mine for other, (first, _seen) in waiting.items() if other != name
    )


def _wait_in_line(name):
    waiting = _waiting()
    first = waiting.get(name, (time.time(), 0))[0]
    waiting[name] = (first, time.time())
    cache.set(QUEUE_KEY, waiting, QUEUE_STALE)


def _leave_line(name):
    waiting = _waiting()
    if waiting.pop(name, None) is not None:
        cache.set(QUEUE_KEY, waiting, QUEUE_STALE)


def release_all():
    """Free every slot (at worker start: the jobs that held them were cut off)."""
    cache.delete_many(
        [
            BUILD_LOCK_KEY,
            QUEUE_KEY,
            *(READ_KEY.format(slot) for slot in range(READ_SLOTS)),
        ]
    )


def heavy(build=False, need=None):
    """Run the task only when the server has memory for it.

    build=True: one builder at a time as well (catalog file, plot neighbours,
    co-watch map, MovieLens, evaluation). need: free MB to ask for instead.
    """

    def wrap(func):
        @functools.wraps(func)
        def guarded(*args, **kwargs):
            tries = int(kwargs.pop(TRY_ARG, 0) or 0)
            want = need or (BUILD_FREE_MB if build else READ_FREE_MB)
            free = available_mb()
            if free is not None and free < want:
                return _send_again(args, kwargs, tries, f"{free} MB free, needs {want}")
            name = getattr(current_task, "name", None) or func.__name__
            if build:
                key = BUILD_LOCK_KEY
                if not _turn(name):
                    _wait_in_line(name)
                    return _send_again(
                        args, kwargs, tries, "another builder has waited longer"
                    )
                if not cache.add(key, name, BUILD_LOCK_SECONDS):
                    _wait_in_line(name)
                    return _send_again(
                        args, kwargs, tries, f"{cache.get(key)} is building"
                    )
                _leave_line(name)
            else:
                key = next(
                    (
                        READ_KEY.format(slot)
                        for slot in range(READ_SLOTS)
                        if cache.add(READ_KEY.format(slot), name, BUILD_LOCK_SECONDS)
                    ),
                    None,
                )
                if key is None:
                    return _send_again(
                        args, kwargs, tries, f"{READ_SLOTS} heavy jobs running"
                    )
            try:
                return func(*args, **kwargs)
            finally:
                cache.delete(key)

        return guarded

    return wrap
