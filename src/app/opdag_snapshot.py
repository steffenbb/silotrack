"""Opdag works from a snapshot of the user, made every few hours.

Working out a user's taste, their scores over the whole catalog and every
row of Opdag is heavy. Doing it again after each rating or watch made the
first Opdag visit after one stall the site. So Opdag (every /opdag address,
see OpdagSnapshotMiddleware) uses a snapshot instead:

- made for every recently active user at REFRESH_HOURS (every hour) by
  the "Opdag: refresh snapshots" task, one user at a time, rows included;
- made again for one user about 10 minutes after their last rating or watch
  (note_change), at most once an hour, in the background;
- made on the spot only when a user has none yet (their first visit), and
  asked for in the background from Home so even that is usually ready.

Cheap things stay live: what the user has seen, planned and rated (so a
title they just watched leaves the rows at once) and Not interested.

Users the model knows little about (a new user picking their taste) are
not frozen: their Context is small and they should see their picks work.
"""

import contextlib
import contextvars
import copy
import functools
import logging
import time
from datetime import UTC, datetime, timedelta

from django.core.cache import cache
from django.utils import timezone, translation

logger = logging.getLogger(__name__)

REFRESH_HOURS = tuple(
    range(24)
)  # every hour: the taste and rows follow what was watched
KEEP_SECONDS = 3 * 24 * 60 * 60  # a missed refresh still leaves the last snapshot
FROZEN_FROM = 3.0  # Context weight from which a user is frozen (below: live)
ACTIVE_DAYS = 14  # users refreshed: seen on Home or logged in this recently
CONTEXT_KEY = "opdag-snapshot-context:{user_id}"
SECTION_KEY = "opdag-snapshot-section:{user_id}:{language}:{name}:{key}"

FROZEN = contextvars.ContextVar("opdag_frozen", default=False)
_MEMO = contextvars.ContextVar(
    "opdag_memo", default=None
)  # {user id: Context} for one request


def frozen(func):
    """Run func with Opdag's snapshot in use (views and tasks)."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        token, memo = FROZEN.set(True), _MEMO.set({})
        try:
            return func(*args, **kwargs)
        finally:
            FROZEN.reset(token)
            _MEMO.reset(memo)

    return wrapper


@contextlib.contextmanager
def FROZEN_CONTEXT():  # noqa: N802 - reads like the flag it sets
    """The snapshot in use inside a with block (tests, shells)."""
    token, memo = FROZEN.set(True), _MEMO.set({})
    try:
        yield
    finally:
        FROZEN.reset(token)
        _MEMO.reset(memo)


class OpdagSnapshotMiddleware:
    """Every /opdag address works from the snapshot."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith("/opdag"):
            return self.get_response(request)
        token, memo = FROZEN.set(True), _MEMO.set({})
        try:
            return self.get_response(request)
        finally:
            FROZEN.reset(token)
            _MEMO.reset(memo)


def next_refresh(now=None):
    """When the next snapshot is made (local time)."""
    now = timezone.localtime(now)
    for day in (0, 1):
        for hour in REFRESH_HOURS:
            at = (now + timedelta(days=day)).replace(
                hour=hour, minute=0, second=0, microsecond=0
            )
            if at > now:
                return at
    return None


def made_at(user):
    """When the user's snapshot was made (aware datetime), or None."""
    found = cache.get(CONTEXT_KEY.format(user_id=user.id))
    return (
        timezone.localtime(datetime.fromtimestamp(found["made"], tz=UTC))
        if found
        else None
    )


def _live_marks(user):
    """(tracked, seen, planned, scores) from the database: a few cheap queries."""
    from app.models import TV, Movie, Status

    tracked, seen, planned, scores = set(), set(), set(), {}
    for model, media_type in ((Movie, "movie"), (TV, "tv")):
        for media_id, status, score in model.objects.filter(
            user=user, item__source="tmdb"
        ).values_list("item__media_id", "status", "score"):
            key = (media_type, str(media_id))
            tracked.add(key)
            if status == Status.PLANNING.value:
                planned.add(key)
            elif status != Status.DROPPED.value:
                seen.add(key)
            if score is not None:
                scores[key] = float(score)
    return tracked, seen, planned, scores


def context(user, build):
    """The user's Context for Opdag: the snapshot with live marks, else None (use the live one)."""
    from app import not_interested

    memo = _MEMO.get()
    if memo is not None and user.id in memo:
        return memo[user.id]
    key = CONTEXT_KEY.format(user_id=user.id)
    found = cache.get(key)
    if found is None:
        ctx = build(user)
        if ctx.weight_total < FROZEN_FROM:
            return _remember(memo, user, None)
        found = {"made": time.time(), "ctx": ctx}
        cache.set(key, found, KEEP_SECONDS)
    ctx = found["ctx"]
    if ctx.weight_total < FROZEN_FROM:
        return _remember(memo, user, None)
    # The scores keep the snapshot's stamp (no new scores table); only the marks are live
    ctx = copy.copy(ctx)
    ctx.tracked, ctx.seen, ctx.planned, ctx.scores = _live_marks(user)
    ctx.blocked = set(not_interested.keys(user))
    return _remember(memo, user, ctx)


def _remember(memo, user, ctx):
    if memo is not None:
        memo[user.id] = ctx
    return ctx


def section_key(user, name, key=""):
    """Cache key of a row of the user's snapshot."""
    return SECTION_KEY.format(
        user_id=user.id, language=translation.get_language(), name=name, key=key
    )


def drop_done(row, ctx):
    """A kept row without titles the user has since seen or hidden (copies; the kept one stays)."""
    if ctx is None:
        return row
    gone = ctx.seen | set(getattr(ctx, "blocked", ()) or ())

    def keep(cards):
        return [
            c
            for c in cards
            if (getattr(c.title, "media_type", None), getattr(c.title, "tmdb_id", None))
            not in gone
        ]

    row = dict(row)
    if row.get("cards"):
        row["cards"] = keep(row["cards"])
    if row.get("rows"):
        row["rows"] = [
            {**r, "cards": keep(r["cards"])}
            if isinstance(r, dict) and r.get("cards")
            else r
            for r in row["rows"]
        ]
    if isinstance(row.get("row"), dict) and row["row"].get("cards"):
        row["row"] = {**row["row"], "cards": keep(row["row"]["cards"])}
    return row


def active_user_ids():
    """Users worth a snapshot: seen on Home or logged in during the last ACTIVE_DAYS."""
    from django.contrib.auth import get_user_model

    from app import tasks

    since = time.time() - ACTIVE_DAYS * 24 * 60 * 60
    seen = {
        uid
        for uid, at in (cache.get(tasks.WARM_ACTIVE_KEY) or {}).items()
        if at >= since
    }
    logged_in = (
        get_user_model()
        .objects.filter(
            is_active=True, last_login__gte=timezone.now() - timedelta(days=ACTIVE_DAYS)
        )
        .values_list("id", flat=True)
    )
    return sorted(seen | set(logged_in))


@frozen
def refresh(user, sections):
    """Make the user's snapshot again, then every row in it; how many rows were made."""
    from app import ai_text, discover, views_discover

    ctx = discover.build_context(user)
    cache.set(
        CONTEXT_KEY.format(user_id=user.id),
        {"made": time.time(), "ctx": ctx},
        KEEP_SECONDS,
    )
    (_MEMO.get() or {}).pop(user.id, None)
    done = 0
    for name, key in sections:
        try:
            with ai_text.background():  # the taste groups' names may be written here
                cache.set(
                    section_key(user, name, key),
                    views_discover.work_out(user, name, key),
                    KEEP_SECONDS,
                )
            done += 1
        except Exception:
            logger.warning(
                "Could not make Opdag row %s for user %s", name, user.id, exc_info=True
            )
    return done


CHANGE_DELAY = (
    10 * 60
)  # a user's snapshot is made again this long after their last change
CHANGE_GAP = 60 * 60  # ... and at most this often
CHANGED_KEY = "opdag-changed-{user_id}"
QUEUED_KEY = "opdag-change-queued-{user_id}"
_noted = {}  # {user id: monotonic time} in this process, so a sync saving many episodes asks once


def note_change(user_id):
    """A user rated, watched or planned something: make their snapshot again a little later.

    Not at once: the next change (an episode after an episode) moves it on, so
    a binge or a rating spree costs one snapshot, CHANGE_DELAY after the last.
    """
    from django.conf import settings

    if user_id is None or getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return
    now = time.monotonic()
    if now - _noted.get(user_id, -60.0) < 30:
        return
    _noted[user_id] = now
    if cache.get(CONTEXT_KEY.format(user_id=user_id)) is None:
        return  # no snapshot yet: the next visit or the next run makes one
    cache.set(CHANGED_KEY.format(user_id=user_id), time.time(), 2 * CHANGE_GAP)
    if cache.add(QUEUED_KEY.format(user_id=user_id), "1", CHANGE_GAP + CHANGE_DELAY):
        from app import tasks

        tasks.refresh_opdag_user.apply_async([user_id], countdown=CHANGE_DELAY)


def wait_before_refresh(user_id):
    """Seconds to wait yet before the user's snapshot is made again after a change (0: now)."""
    now = time.time()
    changed = cache.get(CHANGED_KEY.format(user_id=user_id)) or 0
    made = (cache.get(CONTEXT_KEY.format(user_id=user_id)) or {}).get("made") or 0
    return max(0.0, changed + CHANGE_DELAY - now, made + CHANGE_GAP - now)


def has_snapshot(user):
    """Whether the user has a snapshot (or needs none)."""
    return cache.get(CONTEXT_KEY.format(user_id=user.id)) is not None
