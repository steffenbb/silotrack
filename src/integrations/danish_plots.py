"""Danish plot texts for the titles TMDB has none for, written by Cloudflare's text model.

About 1 in 7 titles has a Danish text on TMDB. For the rest a Danish page
shows the English one. Each hour this takes the titles people are shown on
Opdag (then the best known) that still lack a Danish text, and has
workers_ai.TEXT_MODEL put the English plot into Danish, within a daily share
of the neurons (DAILY_NEURONS). TMDB's own Danish text, when it comes,
always wins (SiloTitle.overview_da before overview_ai).
"""

import logging

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

PER_RUN = 60
DAILY_NEURONS = 4000  # the most a day spends on this (about 300 plots)
SPENT_KEY = "danish-plots-neurons-{day}"
MIN_CHARS = 40  # a shorter English text is not worth it
MAX_CHARS = 1200
POPULAR_POOL = 3000  # best-known titles looked at after those shown
SYSTEM = (
    "Du oversætter handlingsbeskrivelser af film og serier fra engelsk til naturligt, flydende dansk. "
    "Bevar navne og titler som de er. Tilføj, udelad og forklar intet. Svar kun med den danske tekst."
)


def _today():
    return timezone.localdate().isoformat()


def spent_today():
    return cache.get(SPENT_KEY.format(day=_today()), 0.0)


def _spend(neurons):
    key = SPENT_KEY.format(day=_today())
    cache.set(key, spent_today() + neurons, 2 * 24 * 60 * 60)


def _shown_ids():
    """Content ids people were shown on Opdag lately, most shown first."""
    from django.contrib.auth import get_user_model

    from app import impressions

    counts = {}
    for user in get_user_model().objects.filter(is_active=True).only("id"):
        for content_id, value in impressions._load(user).items():
            try:
                weight = float(value[0])  # (times shown, slot, when)
            except (TypeError, ValueError, IndexError):
                weight = 1.0
            counts[content_id] = counts.get(content_id, 0) + weight
    return [cid for cid, _n in sorted(counts.items(), key=lambda kv: -kv[1])]


def candidates(limit):
    """Titles to put into Danish next: those shown first, then the best known."""
    from django.db.models.functions import Length

    from users.models import SiloTitle

    lacking = (
        SiloTitle.objects.filter(overview_da="", overview_ai="")
        .exclude(original_language="da")
        .annotate(chars=Length("overview"))
        .filter(chars__gte=MIN_CHARS)
    )
    shown = _shown_ids()
    found = list(
        lacking.filter(content_id__in=shown[:5000]).values_list("content_id", flat=True)
    )
    order = {cid: n for n, cid in enumerate(shown)}
    found.sort(key=lambda cid: order.get(cid, 0))
    if len(found) < limit:
        more = (
            lacking.exclude(content_id__in=found)
            .order_by("-popularity")
            .values_list("content_id", flat=True)
        )
        found += list(more[: min(POPULAR_POOL, limit - len(found))])
    return found[:limit]


def translate(text):
    """The text in Danish, and the neurons it took; raises workers_ai.Unavailable."""
    from integrations import workers_ai

    text = text.strip()[:MAX_CHARS]
    answer, usage = workers_ai.ask(
        workers_ai.TEXT_MODEL,
        SYSTEM,
        text,
        max_tokens=max(120, len(text) // 2),
        feature="text",
    )
    # Its own call's neurons, not used()'s change: other jobs ask at the same time
    return _clean(answer), float(usage.get("neurons") or 0.0)


def _clean(answer):
    answer = (answer or "").strip().strip('"').strip()
    for lead in ("Oversættelse:", "Dansk:", "Her er oversættelsen:"):
        if answer.startswith(lead):
            answer = answer[len(lead) :].strip()
    return answer


def tick(limit=PER_RUN):
    """One run: up to limit titles, within the day's share; a summary."""
    from integrations import workers_ai
    from users.models import SiloTitle

    if not workers_ai.configured():
        return {"skipped": "Workers AI not set up"}
    done = 0
    for content_id in candidates(limit):
        if spent_today() >= DAILY_NEURONS:
            return {"done": done, "stopped": "the day's share is used"}
        if workers_ai.background_left() <= 0:
            return {"done": done, "stopped": "no allowance left for background work"}
        row = (
            SiloTitle.objects.filter(content_id=content_id)
            .values_list("overview", flat=True)
            .first()
        )
        if not row:
            continue
        try:
            danish, neurons = translate(row)
        except workers_ai.Unavailable as error:
            return {"done": done, "stopped": str(error)[:200]}
        _spend(neurons)
        # Too short or still English (the model refused or echoed): not kept, tried again another day
        if len(danish) < MIN_CHARS // 2 or danish[:60] == row.strip()[:60]:
            continue
        SiloTitle.objects.filter(content_id=content_id, overview_da="").update(
            overview_ai=danish
        )
        done += 1
    return {"done": done, "spent_today": round(spent_today())}
