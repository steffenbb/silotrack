"""A quick health check for the load balancer and Docker.

The load balancer and Docker ask for /health/ every few seconds. The full check
(/health/full/) also pings celery, which waits on a worker reply and took
about a second. This one only asks the database and the cache, which
answer in a few milliseconds, and is enough to know the app is up.

/health/jobs/ says which long jobs are running, so a deploy (which restarts
the worker and cuts them off) can wait until they are done.
"""

from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.utils import timezone


def quick_health(_request):
    """Answer 200 when the database and cache answer, 503 otherwise."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        cache.get("health-quick")
    except Exception:  # noqa: BLE001 - any failure means unhealthy
        return HttpResponse("unhealthy", status=503, content_type="text/plain")
    return HttpResponse("ok", content_type="text/plain")


# Jobs a deploy should not cut off: long, and costly to start over
LONG_JOBS = (
    "Silo: Til dig rows",
    "Silo: SiloTrack rows and lists",
    "Silo: catalog file",
    "Silo: catalog full",
    "Silo: catalog news",
    "Silo: plot neighbours",
    "Silo: co-watch map",
    "Silo: plot vectors",
    "Silo: tag check",
    "Silo: import history",
    "Silo: export history",
    "Silo: retry unmatched titles for everyone",
    "Opdag: refresh snapshots",
    "Taste model: evaluation",
    "MovieLens: fetch and build",
)
JOBS_STALE = timedelta(
    minutes=45
)  # a "started" job older than this was cut off long ago


def running_jobs():
    """[{"name", "seconds"}] of the long jobs running now, longest first (TaskResult STARTED)."""
    from django_celery_results.models import TaskResult

    now = timezone.now()
    rows = TaskResult.objects.filter(
        status="STARTED",
        task_name__in=LONG_JOBS,
        date_created__gte=now - JOBS_STALE,
    ).values_list("task_name", "date_created")
    found = [
        {"name": name, "seconds": int((now - created).total_seconds())}
        for name, created in rows
    ]
    return sorted(found, key=lambda job: -job["seconds"])


def jobs(request):
    """For a deploy to wait on: which long jobs run now (staff only)."""
    if not request.user.is_staff:
        return JsonResponse({"error": "staff only"}, status=403)
    found = running_jobs()
    return JsonResponse({"busy": bool(found), "running": found})
