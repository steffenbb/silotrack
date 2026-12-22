"""Cloudflare Workers AI: one daily budget for everything that calls it.

When using Cloudflare Workers Paid, 10,000 neurons a day are included (reset at
00:00 UTC) and additional usage is billed per 1,000 neurons. MONTHLY_EXTRA_USD
caps monthly spend past the daily included allowance. Plot
vectors, tags and mood search all draw from it, so each use is counted here
(an estimate from the text's length, priced like Cloudflare does):

- background work (plot vectors, tag checks) stops at BACKGROUND_SHARE,
  leaving the rest for searches, where someone is waiting;
- when Cloudflare says the allowance is used up, everything stops until
  the reset: OUT_KEY says until when, so no page waits for a call that
  would fail.

Every caller has a fallback that needs no Cloudflare at all.

Calls go through Cloudflare AI Gateway (WORKER_GATEWAY, "default" unless
set; "off" turns it off) for its logs, analytics and limits. Cloudflare
makes the "default" gateway on the first call. If the gateway refuses a
call for a reason of its own, calls go straight to Workers AI for an hour,
so the gateway never stands between a search and its answer.
"""

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

from django.core.cache import cache

logger = logging.getLogger(__name__)

API = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}"
EMBED_MODEL = "@cf/baai/bge-m3"
CHAT_MODEL = "@cf/ibm-granite/granite-4.0-h-micro"
LARGE_MODEL = "@cf/google/gemma-4-26b-a4b-it"  # unknown models are priced like it
# The Danish texts (app.ai_text): the model that wrote the best Danish when they were compared
TEXT_MODEL = "@cf/mistralai/mistral-small-3.1-24b-instruct"
INCLUDED_NEURONS = 10_000  # a day, included in Workers Paid, for the whole account
# SiloBooks uses the same account and stops at this many a day (its MOODS_AI_NEURONS_PER_DAY);
# we cannot see its calls, so our share of the included neurons is the rest
BOOK_APP_NEURONS = 2_500
MONTHLY_EXTRA_USD = 5.0  # the most we spend a month past the included neurons
# Optional per-month paid-use offset (YYYYMM -> USD) for spend not counted by this server
UNCOUNTED_USD: dict[str, float] = {}
USD_PER_NEURON = 0.011 / 1000
SEARCH_RESERVE_SHARE = (
    0.1  # of the month's pool kept for searches (background work stops before it)
)
MONTH_KEY = "workers-ai-mextra-{month}"  # thousandths of a neuron, added atomically
OLD_MONTH_KEY = "workers-ai-extra-{month}"
BACKGROUND_SHARE = 0.85  # of the day's neurons background work may use
CHARS_PER_TOKEN = 4
# Neurons per token: Cloudflare's price per million tokens over its price per neuron ($0.011 / 1000)
NEURONS_PER_TOKEN = {
    EMBED_MODEL: 0.012 / 0.011 * 1000 / 1e6,
    (CHAT_MODEL, "in"): 0.017 / 0.011 * 1000 / 1e6,
    (CHAT_MODEL, "out"): 0.112 / 0.011 * 1000 / 1e6,
    (LARGE_MODEL, "in"): 9_091 / 1e6,
    (LARGE_MODEL, "out"): 27_273 / 1e6,
    (TEXT_MODEL, "in"): 31_876 / 1e6,  # $0.351 and $0.555 a million tokens
    (TEXT_MODEL, "out"): 50_455 / 1e6,
}
USED_KEY = "workers-ai-mneurons-{day}"  # thousandths of a neuron, added atomically
OLD_USED_KEY = "workers-ai-neurons-{day}"
OUT_KEY = "workers-ai-out-until"
QUERY_KEY = "workers-ai-query-{model}-{digest}"
QUERY_SECONDS = 30 * 24 * 60 * 60
OUT_TEXT_KEY = "workers-ai-out-text"
PROBE_KEY = "workers-ai-probe"
PROBE_SECONDS = 60 * 60
LOCAL_KEY = "workers-ai-local-{day}"  # texts worked out on this server instead
GATEWAY_OFF_KEY = "workers-ai-gateway-off"
GATEWAY_OFF_SECONDS = 60 * 60
GATEWAY_ERRORS = {
    400,
    401,
    403,
    404,
    424,
}  # the gateway's own refusals, not the model's


class Unavailable(Exception):
    """No answer from Cloudflare now (not set up, over budget, out, slow or failing)."""


def configured():
    """Whether the account and token are set."""
    return bool(os.environ.get("WORKER_ID") and os.environ.get("WORKER_API"))


def included_neurons():
    """Our part of the neurons included each day (WORKER_DAILY_NEURONS, else the account's less SiloBooks's)."""
    try:
        return float(
            os.environ.get("WORKER_DAILY_NEURONS", INCLUDED_NEURONS - BOOK_APP_NEURONS)
        )
    except ValueError:
        return float(INCLUDED_NEURONS - BOOK_APP_NEURONS)


def monthly_extra():
    """The month's pool past the included neurons, in neurons (WORKER_MONTHLY_USD, else MONTHLY_EXTRA_USD)."""
    try:
        usd = float(os.environ.get("WORKER_MONTHLY_USD", MONTHLY_EXTRA_USD))
    except ValueError:
        usd = MONTHLY_EXTRA_USD
    return max(0.0, usd) / USD_PER_NEURON


def _month():
    return datetime.now(UTC).strftime("%Y%m")


def extra_used():
    """Neurons past the included ones counted this month (paid for)."""
    month = _month()
    return (
        _read(MONTH_KEY.format(month=month), OLD_MONTH_KEY.format(month=month))
        + UNCOUNTED_USD.get(month, 0) / USD_PER_NEURON
    )


def extra_left():
    """What is left of the month's pool."""
    return max(0.0, monthly_extra() - extra_used())


def daily_neurons():
    """Today's ceiling: the included neurons (or what today used already) and what is left of the month's pool."""
    return max(included_neurons(), used()) + extra_left()


def _today():
    return datetime.now(UTC).strftime("%Y%m%d")


def next_reset():
    """When Cloudflare gives a new allowance (epoch seconds)."""
    now = datetime.now(UTC)
    return (
        now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    ).timestamp()


def used():
    """Neurons counted today, including a plot run going on now."""
    from integrations import plots

    counted = _read(USED_KEY.format(day=_today()), OLD_USED_KEY.format(day=_today()))
    return counted + plots.running_neurons()


def _read(key, old_key):
    """A counter in neurons (kept in thousandths); one kept the old way is carried over."""
    value = cache.get(key)
    if value is None:
        return float(cache.get(old_key) or 0)
    return int(value) / 1000


def _add(key, old_key, neurons, seconds):
    """Add to a counter in one step, so jobs counting at the same moment all count; the total after."""
    cache.add(key, round(float(cache.get(old_key) or 0) * 1000), seconds)
    try:
        return cache.incr(key, round(neurons * 1000)) / 1000
    except ValueError:  # gone meanwhile
        cache.add(key, round(neurons * 1000), seconds)
        return _read(key, old_key)


def count(neurons):
    """Add to today's count."""
    day = _today()
    after = _add(
        USED_KEY.format(day=day),
        OLD_USED_KEY.format(day=day),
        neurons,
        2 * 24 * 60 * 60,
    )
    before = after - neurons
    # What goes past today's included neurons is paid for out of the month's pool
    included = included_neurons()
    paid = max(0.0, after - included) - max(0.0, before - included)
    if paid:
        month = _month()
        _add(
            MONTH_KEY.format(month=month),
            OLD_MONTH_KEY.format(month=month),
            paid,
            40 * 24 * 60 * 60,
        )


def out_until():
    """Epoch seconds until which Cloudflare said no (0 when it did not)."""
    until = cache.get(OUT_KEY) or 0
    return until if until > time.time() else 0


def mark_out(text=""):
    """Cloudflare said the allowance is used up: stop until the reset (or until probe() gets an answer)."""
    cache.set(OUT_KEY, next_reset(), int(next_reset() - time.time()) + 60)
    if text:
        cache.set(OUT_TEXT_KEY, text[:300], int(next_reset() - time.time()) + 60)
    logger.info(
        "Workers AI: today's allowance is used up; simple fallbacks until the reset. %s",
        text[:300],
    )


def probe():
    """At most once an hour while marked out: one tiny request. An answer lifts the block (True)."""
    if (
        not out_until()
        or not configured()
        or not cache.add(PROBE_KEY, "1", PROBE_SECONDS)
    ):
        return False
    try:
        data = _send(EMBED_MODEL, {"text": ["test"]}, 10, {}).get("data")
    except Unavailable as error:
        logger.info("Workers AI: still out (%s)", error)
        return False
    if not data:
        return False
    cache.delete(OUT_KEY)
    cache.delete(OUT_TEXT_KEY)
    logger.info("Workers AI: answering again before the reset; the block is lifted")
    return True


def background_left():
    """Neurons background work may still use today (0 when none)."""
    if not configured() or out_until():
        return 0.0
    free = max(0.0, included_neurons() * BACKGROUND_SHARE - used())
    return free + max(0.0, extra_left() - monthly_extra() * SEARCH_RESERVE_SHARE)


def can_ask():
    """Whether a search may call Cloudflare now."""
    return configured() and not out_until() and used() < daily_neurons()


def state():
    """For the health page: today's use and whether fallbacks are on."""
    out = out_until()
    return {
        "configured": configured(),
        "used": round(used()),
        "daily": round(daily_neurons()),
        "included": round(included_neurons()),
        "extra_used_usd": round(extra_used() * USD_PER_NEURON, 2),
        "extra_usd": round(monthly_extra() * USD_PER_NEURON, 2),
        "background_share": BACKGROUND_SHARE,
        "out_until": datetime.fromtimestamp(out, UTC) if out else None,
        "fallback": not can_ask(),
        "gateway": gateway(),
        "gateway_error": cache.get(GATEWAY_OFF_KEY) or "",
        "out_text": cache.get(OUT_TEXT_KEY) or "",
        "local_ready": _local_ready(),
        "local_today": cache.get(LOCAL_KEY.format(day=_today())) or 0,
        **_local_llm(),
    }


def _local_llm():
    from integrations import local_llm, tags

    return {"llm_ready": local_llm.ready(), "llm_today": tags.local_checks_today()}


def _local_ready():
    from integrations import local_embed

    return local_embed.ready()


def gateway():
    """The AI Gateway calls go through, or "" when off or set aside after an error."""
    name = os.environ.get("WORKER_GATEWAY", "default").strip()
    if name.lower() in {"", "off", "none", "false"} or cache.get(GATEWAY_OFF_KEY):
        return ""
    return name


def gateway_headers(name, feature, keep_text=True):
    """Headers that send a call through the gateway and label it in its logs."""
    if not name:
        return {}
    headers = {
        "cf-aig-gateway-id": name,
        "cf-aig-metadata": json.dumps({"feature": feature}),
    }
    if not keep_text:
        headers["cf-aig-collect-log-payload"] = (
            "false"  # what people search for stays here
        )
    return headers


def out_of_allowance(text):
    """Whether Cloudflare's error says the day's allowance is used up."""
    lowered = text.lower()
    return "4006" in text or "allocation" in lowered


def tokens(text):
    """About how many tokens a text is."""
    return max(1, len(text) // CHARS_PER_TOKEN)


def _post(model, body, timeout, feature="other", keep_text=True):
    name = gateway()
    try:
        return _send(model, body, timeout, gateway_headers(name, feature, keep_text))
    except _GatewayRefused as error:
        cache.set(GATEWAY_OFF_KEY, str(error)[:300], GATEWAY_OFF_SECONDS)
        logger.warning(
            "Workers AI: gateway %s refused (%s); going direct for an hour", name, error
        )
        return _send(model, body, timeout, {})


class _GatewayRefused(Exception):
    pass


def _send(model, body, timeout, extra):
    account, token = os.environ.get("WORKER_ID", ""), os.environ.get("WORKER_API", "")
    request = urllib.request.Request(  # noqa: S310 - a fixed https address
        API.format(account=account, model=model),
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **extra,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            found = json.load(response)
    except urllib.error.HTTPError as error:
        text = error.read().decode(errors="replace")[:500]
        if out_of_allowance(text):
            mark_out(text)
        elif extra and error.code in GATEWAY_ERRORS:
            msg = f"{error.code}: {text[:200]}"
            raise _GatewayRefused(msg) from error
        msg = f"Cloudflare {error.code}: {text[:200]}"
        raise Unavailable(msg) from error
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        raise Unavailable(str(error)) from error
    if not found.get("success", True):
        msg = f"Cloudflare said no: {str(found)[:200]}"
        raise Unavailable(msg)
    return found.get("result") or {}


def embed_query(text, timeout=2.0):
    """The full bge-m3 vector of a short text (a search), kept 30 days; raises Unavailable."""
    text = " ".join(text.split())[:300]
    digest = hashlib.sha1(text.lower().encode()).hexdigest()  # noqa: S324 - a cache key
    key = QUERY_KEY.format(model=EMBED_MODEL, digest=digest)
    found = cache.get(key)
    if found is not None:
        return found
    try:
        if not can_ask():
            msg = "no allowance"
            raise Unavailable(msg)
        data = (
            _post(
                EMBED_MODEL,
                {"text": [text], "truncate_inputs": True},
                timeout,
                "search",
                keep_text=False,
            ).get("data")
            or []
        )
        if not data:
            msg = "no vector"
            raise Unavailable(msg)
        count(tokens(text) * NEURONS_PER_TOKEN[EMBED_MODEL])
        vector = [float(x) for x in data[0]]
    except Unavailable:
        vector = _here([text])[
            0
        ]  # the same model on this server, until Cloudflare can again
    cache.set(key, vector, QUERY_SECONDS)
    return vector


def embed_many(texts, timeout=30.0):
    """Full vectors of a few texts (background); raises Unavailable."""
    try:
        if not background_left():
            msg = "no allowance left for background work"
            raise Unavailable(msg)
        data = (
            _post(
                EMBED_MODEL,
                {"text": list(texts), "truncate_inputs": True},
                timeout,
                "tags",
            ).get("data")
            or []
        )
        if len(data) != len(texts):
            msg = "wrong number of vectors"
            raise Unavailable(msg)
    except Unavailable:
        return _here(texts)
    count(sum(tokens(t) for t in texts) * NEURONS_PER_TOKEN[EMBED_MODEL])
    return [[float(x) for x in row] for row in data]


def _here(texts):
    """The vectors worked out on this server (integrations.local_embed); raises Unavailable without the model."""
    from integrations import local_embed

    try:
        vectors = local_embed.embed(texts)
    except Exception as error:
        logger.exception("Local bge-m3 failed")
        raise Unavailable(str(error)) from error
    if not vectors:
        msg = "no allowance, and the local model is not downloaded yet"
        raise Unavailable(msg)
    day = LOCAL_KEY.format(day=_today())
    cache.add(day, 0, 2 * 24 * 60 * 60)
    cache.incr(day, len(texts))
    return vectors


def chat(system, user, max_tokens=80, timeout=20.0):
    """A short answer from the small chat model (background); raises Unavailable."""
    if not background_left():
        msg = "no allowance left for background work"
        raise Unavailable(msg)
    return ask(CHAT_MODEL, system, user, max_tokens, timeout, "tag-check")[0]


THINKING_ROOM = 6  # a thinking model gets this many times the tokens when its answer came back empty


def _answer(result):
    answer = result.get("response")
    if answer is None and result.get(
        "choices"
    ):  # the OpenAI-style reply of newer models
        answer = (result["choices"][0].get("message") or {}).get("content")
    return answer


def ask(
    model, system, user, max_tokens=80, timeout=30.0, feature="other", *, retried=False
):
    """(answer, usage) from a chat model; counts the neurons; raises Unavailable."""
    result = _post(
        model,
        {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": 0,
        },
        timeout,
        feature,
    )
    answer = _answer(result)
    message = (result.get("choices") or [{}])[0].get("message") or {}
    if (
        not answer
        and (message.get("reasoning_content") or message.get("reasoning"))
        and not retried
    ):
        # A thinking model (Gemma 4) spent the tokens thinking: once more with room to answer
        return ask(
            model,
            system,
            user,
            max_tokens * THINKING_ROOM,
            timeout,
            feature,
            retried=True,
        )
    if isinstance(answer, dict | list):
        answer = json.dumps(answer)
    answer = (answer or "").strip()
    usage = result.get("usage") or {}
    spent_in = usage.get("prompt_tokens") or tokens(system) + tokens(user)
    spent_out = usage.get("completion_tokens") or tokens(answer)
    price_in = NEURONS_PER_TOKEN.get(
        (model, "in"), NEURONS_PER_TOKEN[(LARGE_MODEL, "in")]
    )
    price_out = NEURONS_PER_TOKEN.get(
        (model, "out"), NEURONS_PER_TOKEN[(LARGE_MODEL, "out")]
    )
    spent = spent_in * price_in + spent_out * price_out
    count(spent)
    # This call's own neurons: used() also moves with the calls other jobs make meanwhile
    return answer, {**usage, "neurons": spent}
