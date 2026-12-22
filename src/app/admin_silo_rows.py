"""Silo › Rækker: what Silo rows of a user hold, next to what Opdag shows.

For checking that the rows in Silo follow Opdag: the rows as stored, the
order last written, and (on asking) what each row would hold now.
"""

import json
import time

from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils import translation


def _opdag_rows(user):
    """The "Fordi du kan lide" and "Fordi du så" rows Opdag shows the user now."""
    from django.core.cache import cache

    from app import opdag_snapshot

    found = []
    for name in ("themes", "rated"):
        kept = cache.get(opdag_snapshot.section_key(user, name)) or {}
        for row in kept.get("rows") or ():
            label = (
                row.get("heading")
                or row.get("label")
                or getattr(row.get("seed"), "title", "")
            )
            found.append((name, str(label), len(row.get("cards") or ())))
    return found


def _plan(user):
    """[(row, name or None, titles, seconds, error)] for each start screen row, worked out now."""
    from integrations import silo_collections

    memo = {}
    plan = []
    with translation.override(user.ui_language):
        for row in silo_collections.HOME_ROWS:
            started = time.monotonic()
            try:
                found = silo_collections.wanted(user, row, memo=memo)
                error = ""
            except Exception as exc:  # noqa: BLE001 - shown on the page
                found, error = None, f"{type(exc).__name__}: {exc}"[:300]
            plan.append(
                (
                    row,
                    str(found[0]) if found else None,
                    len(found[1]) if found else 0,
                    round(time.monotonic() - started, 2),
                    error,
                ),
            )
    return plan


def _watchlist(user):
    """Planlagt next to the Silo watchlist: {"only_here", "only_silo", "seasons", "error"}.

    only_here: planned films and series here that are not on the Silo
    watchlist, with where they came from (the history's first entry).
    """
    from app.models import TV, Movie, Season, Status
    from integrations import silo
    from integrations.silo_lists import SILO_TYPES

    client = silo.client_for(user)
    if client is None:
        return {"error": "Ingen Silo-nøgle"}
    try:
        cards = list(client.paginate("/watchlist"))
    except Exception as exc:  # noqa: BLE001 - shown on the page
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    in_silo = {
        (SILO_TYPES.get(c.get("type")), str(c.get("tmdb_id"))): c.get("title", "")
        for c in cards
    }
    only_here, planned = [], set()
    for model in (Movie, TV):
        for entry in model.objects.filter(
            user=user, status=Status.PLANNING.value
        ).select_related("item"):
            key = (entry.item.media_type, entry.item.media_id)
            planned.add(key)
            if key not in in_silo:
                first = entry.history.order_by("history_date").first()
                only_here.append(
                    (
                        entry.item.media_type,
                        entry.item.title,
                        entry.item.media_id,
                        first.history_date if first else None,
                        getattr(first, "history_change_reason", "") or "",
                    ),
                )
    seasons = [
        (
            s.item.title,
            s.item.season_number,
            s.related_tv.status if s.related_tv_id else "",
        )
        for s in Season.objects.filter(
            user=user, status=Status.PLANNING.value
        ).select_related("item", "related_tv")
    ]
    return {
        "silo_count": len(cards),
        "only_here": sorted(only_here, key=lambda r: (r[0] or "", str(r[3]))),
        "only_silo": sorted(
            (k[0] or "", t or "", k[1]) for k, t in in_silo.items() if k not in planned
        ),
        "seasons": seasons,
        "error": "",
    }


SIMILAR_SHARE = 0.25  # pairs sharing this much of the smaller row are shown
SIMILAR_PROFILE = 0.8  # ... or with genre and keyword mixes this alike


def _profile(titles):
    from collections import Counter

    found = Counter()
    for t in titles:
        for g in t.genres or ():
            found[f"g:{g}"] += 2
        for k in (t.keywords or ())[:8]:
            found[f"k:{k}"] += 1
        found[f"m:{t.media_type}"] += 1
    return found


def _cosine(a, b):
    import math

    dot = sum(v * b.get(k, 0) for k, v in a.items())
    size = math.sqrt(sum(v * v for v in a.values())) * math.sqrt(
        sum(v * v for v in b.values())
    )
    return dot / size if size else 0.0


def overlap(links):
    """[(name a, name b, shared titles, share of the smaller row, mix alike 0..1, top genres a, b)] of rows alike."""
    from integrations import silo_catalog

    rows = [
        (link.name, list(link.members or ()))
        for link in links
        if link.members and link.kind != "layout"
    ]
    by_id = silo_catalog.get_many([cid for _n, ids in rows for cid in ids])
    profiles = [
        (name, set(ids), _profile([by_id[c] for c in ids if c in by_id]))
        for name, ids in rows
    ]

    def top(profile):
        return ", ".join(
            k[2:] for k, _v in profile.most_common() if k.startswith("g:")
        )[:60]

    found = []
    for i, (name_a, ids_a, prof_a) in enumerate(profiles):
        for name_b, ids_b, prof_b in profiles[i + 1 :]:
            shared = len(ids_a & ids_b)
            share = shared / max(1, min(len(ids_a), len(ids_b)))
            alike = _cosine(prof_a, prof_b)
            if share >= SIMILAR_SHARE or alike >= SIMILAR_PROFILE:
                found.append(
                    (
                        name_a,
                        name_b,
                        shared,
                        round(share, 2),
                        round(alike, 2),
                        top(prof_a),
                        top(prof_b),
                    )
                )
    return sorted(found, key=lambda f: -(f[3] + f[4]))


def _people(user):
    """Who recurs in what the user watched and planned, and the numbers behind it (for "Mere med X")."""
    from app import discover
    from integrations import silo_rows_more

    ctx = discover.context(user)
    store, _table = discover.scores(ctx)
    if store is None:
        return {"error": "Intet katalog"}
    seen = discover._mkeys(ctx.seen)
    try:
        numbers = store.rows(
            "SELECT (SELECT count(*) FROM c.title_people), "
            "(SELECT count(*) FROM c.titles t WHERE t.mkey IN (SELECT unnest(strs($seen)))), "
            "(SELECT count(*) FROM c.title_people p JOIN c.titles t USING (idx) "
            "WHERE t.mkey IN (SELECT unnest(strs($seen))))",
            {"seen": seen},
        )[0]
        return {
            "people_rows": numbers[0],
            "seen": len(seen),
            "seen_in_catalog": numbers[1],
            "seen_people": numbers[2],
            "actors": silo_rows_more.recurring_people(user, "c", ctx)[:8],
            "directors": silo_rows_more.recurring_people(user, "d", ctx)[:8],
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - shown on the page
        return {"error": f"{type(exc).__name__}: {exc}"[:400]}


def _new_check(user):
    """ "Nyt på Silo til dig" now, with the taste model's match of each title, next to the
    model's own pick of what Silo added lately (the same window)."""
    from app import discover
    from integrations import silo_new_for_you

    try:
        ctx = discover.context(user)
        cards = silo_new_for_you.build(user, limit=30)
        ids = [c["content_id"] for c in cards]
        found = (
            discover.scored_titles(
                user,
                ctx,
                "t.content_id IN (SELECT unnest(strs($ids)))",
                {"ids": ids},
                limit=len(ids) or 1,
            )
            if ids
            else []
        )
        match = {t.content_id: m for t, m in found}
        since = "epoch(t.added_at) >= epoch(current_timestamp) - 14 * 86400"
        model = discover.scored_titles(user, ctx, f"NOT s.seen AND {since}", limit=30)
        pool = discover.scored_count(user, ctx, f"NOT s.seen AND {since}")
        top = discover.scored_titles(user, ctx, "NOT s.seen", limit=50)
        return {
            "now": [
                (
                    c["title"],
                    c["year"],
                    str(c["reason"]),
                    round(match.get(c["content_id"], -1), 3),
                )
                for c in cards
            ],
            "model": [(t.title, t.year, round(m, 3)) for t, m in model],
            "pool": pool,
            "foryou_median": round(sorted(m for _t, m in top)[len(top) // 2], 3)
            if top
            else None,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - shown on the page
        return {"error": f"{type(exc).__name__}: {exc}"[:400]}


def _probe(user, sort, extra=None):
    """What Silo's catalog gives sorted by sort (to see the fields a card has)."""
    from integrations import silo

    client = silo.client_for(user)
    if client is None:
        return {"error": "Ingen Silo-nøgle"}
    out = {}
    for kind in ("movie", "series"):
        try:
            items = client.get(
                "/catalog",
                type=kind,
                sort=sort,
                limit=12,
                skip_total="true",
                **(extra or {}),
            ).get("items", [])
            out[kind] = {
                "keys": sorted(items[0]) if items else [],
                "items": [
                    {
                        k: v
                        for k, v in item.items()
                        if "date" in k
                        or k in ("title", "year", "original_language", "added_at")
                    }
                    for item in items
                ],
            }
        except Exception as exc:  # noqa: BLE001 - shown on the page
            out[kind] = f"{type(exc).__name__}: {exc}"[:300]
    return out


def _taste_groups(user):
    """The user's taste groups: the titles each name is written from, and the name (admins only)."""
    from app import ai_text, taste_model
    from integrations import silo_catalog

    out = []
    for group in taste_model.interests(user, every=True):
        typical = group.get("typical") or group["members"]
        found = silo_catalog.get_many(
            typical[: ai_text.NAME_TITLES] + group["members"][:8]
        )
        with ai_text.background():
            name = ai_text.taste_name(
                [found.get(i) for i in typical[: ai_text.NAME_TITLES]], write=False
            )
        out.append(
            {
                "name": name,
                "size": len(group["members"]),
                "near": round(float(group["near"]), 3),
                "lift": group.get("lift"),
                "share": group.get("share"),
                "typical": [
                    f"{t.title_en} ({t.year}) {', '.join(t.genres[:3])}"
                    for i in typical[: ai_text.NAME_TITLES]
                    if (t := found.get(i))
                ],
                "top": [
                    f"{t.title_en} ({t.year})"
                    for i in group["members"][:8]
                    if (t := found.get(i))
                ],
            }
        )
    return out


TAG_AUDIT_MODELS = {
    "granite": "@cf/ibm-granite/granite-4.0-h-micro",
    "gemma": "@cf/google/gemma-4-26b-a4b-it",
    "mistral": "@cf/mistralai/mistral-small-3.1-24b-instruct",
}


def _tag_audit(page, count=25):
    """Per tag its best-known titles with z and whether a model checked it (admins only).

    "tags" lists every tag; "tags:<tag>:<model>[:old]" also asks that model about the
    tag's best-known titles (a few dozen calls, counted against the day's allowance).
    """
    from integrations import catalog_store, tags, workers_ai

    store = catalog_store.get()
    if store is None:
        return [{"error": "no catalog"}]
    parts = page.split(":")
    only = parts[1] if len(parts) > 1 else None
    if len(parts) > 2:  # asking a model: few enough to answer within the page's time
        count = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 12
    rows = store.rows(
        """
        SELECT g.tag, t.content_id, t.title, t.year, t.overview, t.vote_count, g.z, g.checked, g.keep,
               (SELECT list(key) FROM c.title_genres x WHERE x.idx = t.idx)
        FROM c.title_tags g JOIN c.titles t USING (idx)
        WHERE g.keep AND ($only = '' OR g.tag = $only)
        QUALIFY row_number() OVER (PARTITION BY g.tag ORDER BY t.vote_count DESC) <= $count
        ORDER BY g.tag, t.vote_count DESC
        """,
        {"only": only or "", "count": count},
    )
    if len(parts) < 3:
        current = tags.current_checks()
        second = tags.reviews()
        out = {}
        for tag, cid, title, year, _o, votes, z, checked, _k, _g in rows:
            mark = " checked" if checked else ""
            if tag in current.get(cid, {}):
                mark = " new:" + ("yes" if current[cid][tag] else "no")
            if tag in second.get(cid, {}):
                mark += " review:" + ("yes" if second[cid][tag] else "no")
            out.setdefault(tag, []).append(
                f"{title} ({year}) z={z:.2f} v={votes}{mark}"
            )
        return out
    model = TAG_AUDIT_MODELS[parts[2]]
    mode = parts[3] if len(parts) > 3 else ""
    strict = "old" not in mode
    together = {}
    if (
        "multi" in mode
    ):  # as the hourly check asks: every close tag of the title at once
        ids = [r[1] for r in rows]
        for cid, tag in store.rows(
            """SELECT t.content_id, g.tag FROM c.title_tags g JOIN c.titles t USING (idx)
               WHERE t.content_id IN (SELECT unnest(strs($ids))) AND g.z >= 1.4 ORDER BY g.tag""",
            {"ids": ids},
        ):
            together.setdefault(cid, []).append(tag)

    def chat(system, user, max_tokens=80):
        return workers_ai.ask(model, system, user, max_tokens, 40, "tag-audit")[0]

    out = []
    for tag, cid, title, year, overview, votes, z, checked, _k, genres in rows:
        keys = [k for k in together.get(cid, [tag]) if k in tags.TAGS] or [tag]
        try:
            verdict = tags._ask(
                title, year, overview, keys, chat, genres=genres, strict=strict
            )
        except Exception as exc:  # noqa: BLE001 - shown on the page
            verdict = f"{type(exc).__name__}: {exc}"[:200]
        out.append(
            {
                "title": f"{title} ({year})",
                "votes": votes,
                "z": round(z, 2),
                "checked": checked,
                "verdict": verdict
                if isinstance(verdict, str)
                else (verdict or {}).get(tag),
                "asked": len(keys),
            }
        )
    return out


def _audit(user, page):
    from app import admin_silo_audit

    try:
        if page.startswith("tags"):
            found = _tag_audit(page)
        elif page == "taste":
            found = _taste_groups(user)
        elif page == "profile":
            found = admin_silo_audit.profile(user)
        else:
            found = admin_silo_audit.audit(user, None if page == "home" else page)
    except Exception as exc:  # noqa: BLE001 - shown on the page
        found = [{"error": f"{type(exc).__name__}: {exc}"[:400]}]
    return json.dumps(found, ensure_ascii=False, default=str)


SILO_READ_PATHS = ("/home/", "/profile/sections", "/user/libraries", "/libraries/")


def _silo_get(user, path, params):
    """A read-only look at one of Silo's start screen / library page answers (admins only)."""
    from integrations import silo

    if not path.startswith(SILO_READ_PATHS) or ".." in path:
        return {"error": "Ikke tilladt sti"}
    client = silo.client_for(user)
    if client is None:
        return {"error": "Ingen Silo-nøgle"}
    try:
        return client.get(path, **params)
    except Exception as exc:  # noqa: BLE001 - shown on the page
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}


def rows_view(request, user_id):
    """One user's SiloTrack rows in Silo."""
    from users.models import SiloCollection

    user = get_object_or_404(get_user_model(), id=user_id)
    if request.method == "POST" and request.POST.get("action") == "renew":
        # Every row made anew now, whatever its age (rows otherwise live out their time)
        from integrations import silo_collections, tasks

        silo_collections.request_renew(user.id)
        tasks.silo_collections_all_one.delay(user.id)
        messages.success(request, "Alle rækker laves forfra om lidt.")
        return redirect(request.path)
    links = list(SiloCollection.objects.filter(user=user).order_by("kind", "key"))
    by_collection = {f"c:{link.silo_id}": link for link in links if link.silo_id}
    layout = next(
        (link for link in links if link.kind == "layout" and link.key == "home"), None
    )
    order = [
        (signature, by_collection[signature].name if signature in by_collection else "")
        for signature in (layout.members if layout else [])
    ]
    context = {
        **admin.site.each_context(request),
        "title": f"Silo-rækker for {user.username}",
        "target": user,
        "links": [link for link in links if link.kind != "layout"],
        "layout": layout,
        "order": order,
        "opdag": _opdag_rows(user),
        "overlap": overlap(links),
        "plan": _plan(user) if request.GET.get("plan") else None,
        "people": _people(user) if request.GET.get("plan") else None,
        "new_check": _new_check(user) if request.GET.get("new") else None,
        "audit": _audit(user, request.GET["audit"])
        if request.GET.get("audit")
        else None,
        "silo_get": json.dumps(
            _silo_get(
                user,
                request.GET["silo_get"],
                {k[2:]: v for k, v in request.GET.items() if k.startswith("p_")},
            ),
            ensure_ascii=False,
        )[:400000]
        if request.GET.get("silo_get")
        else None,
        "probe": _probe(
            user,
            request.GET["probe"],
            {
                k: v
                for k, v in request.GET.items()
                if k in ("original_language", "language", "lang", "languages")
            },
        )
        if request.GET.get("probe")
        else None,
        "watchlist": _watchlist(user) if request.GET.get("watchlist") else None,
    }
    return TemplateResponse(request, "admin/silotrack_silo_rows.html", context)
