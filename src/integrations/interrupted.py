"""Background jobs cut off by a restart, as opposed to jobs that failed.

A deploy restarts the server and stops the job running at that moment; it
ends as a failure with "WorkerLostError ... signal 15". Nothing was wrong
with it, so the admin pages show these apart from real failures, and jobs
that are safe to repeat are started again once the worker is back.
"""

import ast
import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

MARK = "WorkerLostError"
# Jobs that may simply run again: they pick up where the data says
RETRY_SAFE = (
    "Silo: sync recent history",
    "Silo: sync recent history for user",
    "Silo: sync requested users",
    "Silo: import history",
    "Silo: export history",
    "Silo: retry unmatched titles",
    "Silo: catalog for one user",  # a first read carries on from its saved cursor
    "Silo: check keys",
    "Reload calendar",
    # The long background work: each carries on from what is already stored,
    # so a deploy only pauses it (DEPLOY: started again within a minute)
    "Silo: Trakt related titles",
    "Silo: tag check",
    "Silo: Til dig rows",
    "Silo: SiloTrack rows and lists",
    "Silo: SiloTrack rows for one user",
    "Silo: lists of one user",
    "Silo: retry unmatched titles for everyone",
    "Silo: catalog file",
    "Silo: catalog news",
    "Silo: catalog catch-up",
    "Silo: plot vectors",
    "Silo: plot neighbours",
    "Silo: co-watch map",
    "Silo: refresh new episodes",
    "AI: Danish plot texts",
    "Opdag: refresh snapshots",
    "Opdag: warm rows",
    "Opdag: collections",
    "Taste model: build",
    "Taste model: evaluation",
    "MovieLens: fetch and build",
)
# "Only one at a time" marks the jobs keep in the cache: a job cut off by a
# restart never takes its mark away, which kept the job from starting again
# for up to an hour
RUN_LOCKS = (
    "trakt-refresh-running",  # integrations.trakt.RUNNING_KEY
    "tags-check-running",  # integrations.tags.RUNNING_KEY
    "silo-rows-running",  # integrations.tasks.ROWS_RUNNING_KEY
    "silo-catalog-store-building",  # integrations.catalog_store.BUILDING_KEY
    "silo-enrich-running",  # integrations.silo_catalog.ENRICH_LOCK_KEY
    "silo-sync-requested-running",  # integrations.tasks.REQUESTED_RUNNING_KEY
)
CUT_OFF = '{"exc_type": "WorkerLostError", "exc_message": ["Cut off by a restart (the server was replaced)"]}'


def after_restart(booted):
    """When the worker starts: what the old one was doing is over.

    Jobs still "running" from before booted were cut off without a result
    (a deploy replaces the whole server): they are stored as interrupted, and
    the old worker's run marks are taken away. Returns how many jobs.
    """
    from django_celery_results.models import TaskResult

    cache.delete_many(list(RUN_LOCKS))
    return TaskResult.objects.filter(
        status="STARTED",
        date_created__lt=booted,
        date_created__gte=booted - RETRY_WITHIN,
    ).update(status="FAILURE", result=CUT_OFF, date_done=timezone.now())


RETRY_WITHIN = timedelta(hours=2)
RETRIED_SECONDS = 3 * 24 * 60 * 60


def is_interrupted(result):
    """Whether a failed job's stored result says a restart cut it off."""
    return MARK in (getattr(result, "result", None) or "")


def retried_key(task_id):
    """Cache key marking that an interrupted job was started again."""
    return f"th-job-retried-{task_id}"


def was_retried(task_id):
    """Whether the interrupted job was started again."""
    return cache.get(retried_key(task_id)) is not None


def _parse(value, default):
    """Stored args are the repr of the args, sometimes as a quoted string."""
    for _attempt in range(2):
        if not isinstance(value, str):
            break
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return default
    return value if isinstance(value, type(default)) or value is None else default


def restart_interrupted(app):
    """Start again the safe jobs a restart cut off lately; return how many."""
    from django_celery_results.models import TaskResult

    since = timezone.now() - RETRY_WITHIN
    started = 0
    for result in TaskResult.objects.filter(
        status="FAILURE",
        task_name__in=RETRY_SAFE,
        date_done__gte=since,
    ):
        if not is_interrupted(result) or was_retried(result.task_id):
            continue
        if (
            TaskResult.objects.filter(
                task_name=result.task_name,
                task_args=result.task_args,
                date_created__gt=result.date_created,
            )
            .exclude(task_id=result.task_id)
            .exists()
        ):
            continue  # it ran again since (its schedule came round)
        args = _parse(result.task_args, ()) or ()
        kwargs = _parse(result.task_kwargs, {}) or {}
        app.send_task(result.task_name, args=list(args), kwargs=kwargs)
        cache.set(retried_key(result.task_id), "1", RETRIED_SECONDS)
        started += 1
        logger.info("Started %s again after a restart", result.task_name)
    return started
