"""How long each page takes on the server, kept per day for the health page.

Each request adds to a Redis hash for the day: count, total and longest time
and how many took over SLOW_MS, per route (the URL pattern, not the exact
address). One small script per request; a failure never breaks the page.
"""

import logging
import time
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

PREFIX = "th-timing:"
KEEP_SECONDS = 3 * 24 * 60 * 60
SLOW_MS = 1000

_SCRIPT = """
local key, route, ms = KEYS[1], ARGV[1], tonumber(ARGV[2])
redis.call('HINCRBY', key, route .. '\\tcount', 1)
redis.call('HINCRBY', key, route .. '\\ttotal', ms)
if ms >= tonumber(ARGV[3]) then redis.call('HINCRBY', key, route .. '\\tslow', 1) end
local longest = tonumber(redis.call('HGET', key, route .. '\\tmax') or '0')
if ms > longest then redis.call('HSET', key, route .. '\\tmax', ms) end
redis.call('EXPIRE', key, ARGV[4])
"""
_script = None


def _redis():
    from django_redis import get_redis_connection

    return get_redis_connection("default")


def _day_key(day):
    return f"{PREFIX}{day.isoformat()}"


def route_name(request):
    """The URL pattern of the request, e.g. "GET /details/<source>/..."."""
    match = getattr(request, "resolver_match", None)
    if match is None or match.route is None:
        return None
    route = "/" + match.route.lstrip("^").rstrip("$")
    if request.headers.get("HX-Request"):
        route += " (htmx)"
    return f"{request.method} {route}"


def record(route, ms):
    """Add one request's time; never raises."""
    global _script  # noqa: PLW0603
    try:
        if _script is None:
            _script = _redis().register_script(_SCRIPT)
        _script(
            keys=[_day_key(timezone.localdate())],
            args=[route, int(ms), SLOW_MS, KEEP_SECONDS],
        )
    except Exception:
        logger.debug("Could not record page timing", exc_info=True)


def slowest(days=2, limit=15, min_count=2):
    """The routes slowest on average over the last days, slowest first."""
    totals = {}
    try:
        redis = _redis()
        today = timezone.localdate()
        for offset in range(days):
            for field, value in redis.hgetall(
                _day_key(today - timedelta(days=offset))
            ).items():
                route, _, kind = field.decode().rpartition("\t")
                row = totals.setdefault(
                    route, {"count": 0, "total": 0, "slow": 0, "max": 0}
                )
                value = int(value)
                if kind == "max":
                    row["max"] = max(row["max"], value)
                else:
                    row[kind] += value
    except Exception:
        logger.debug("Could not read page timings", exc_info=True)
        return []
    rows = [
        {"route": route, **row, "average": round(row["total"] / row["count"])}
        for route, row in totals.items()
        if row["count"] >= min_count
    ]
    rows.sort(key=lambda row: row["average"], reverse=True)
    return rows[:limit]


class TimingMiddleware:
    """Time every request and keep the numbers (see module docstring)."""

    def __init__(self, get_response):
        """Initialize the middleware."""
        self.get_response = get_response

    def __call__(self, request):
        """Time the request."""
        started = time.perf_counter()
        response = self.get_response(request)
        route = route_name(request)
        if route is not None:
            record(route, (time.perf_counter() - started) * 1000)
        return response
