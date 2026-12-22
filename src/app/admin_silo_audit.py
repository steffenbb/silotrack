"""What each row of a user's Silo start screen or library page actually holds (admins only).

For every visible row: its titles (ours from the link, Silo's own from the
row's items), how many are films, already seen, Danish, their taste match
(the user's scores table), whether they run newest first, and the other row
on the page it shares most titles with. Used to check that a row shows what
its heading promises, and to find rows that show the same.
"""

import logging
import statistics

logger = logging.getLogger(__name__)

ITEMS = 50


def _silo_items(remote, row, library_id):
    """(content ids, error text, via path) of one of Silo's own rows."""
    errors = []
    tries = [{"item_limit": ITEMS}, {"limit": ITEMS}, {}]
    if library_id is not None:
        tries = [{"item_limit": ITEMS, "library_id": library_id}, *tries]
    paths = ["/home/sections/{s}/items"]
    if library_id is not None:
        paths = [
            "/libraries/{l}/sections/{s}/items",
            "/library/{l}/sections/{s}/items",
            "/home/libraries/{l}/sections/{s}/items",
            "/libraries/{l}/home/sections/{s}/items",
            *paths,
        ]
    combos = [(path, params) for path in paths for params in tries]
    for section in dict.fromkeys(filter(None, (row.get("section_id"), row.get("id")))):
        for path, params in combos:
            try:
                body = (
                    remote._call("GET", path.format(s=section, l=library_id), **params)
                    or {}
                )
            except Exception as exc:  # noqa: BLE001 - shown on the page
                errors.append(f"{params}: {exc}"[:120])
                continue
            ids = [
                str(i.get("content_id") or i.get("id") or "")
                for i in body.get("items") or []
            ]
            # A row of collection posters ("Samlinger") holds collections, not titles
            ids += [
                f"collection:{c.get('id')}"
                for c in body.get("collections") or []
                if c.get("id")
            ]
            ids = [i for i in ids if i]
            if ids:
                return ids[:ITEMS], "", f"{path.format(s='S', l='L')} {sorted(params)}"
            errors.append(
                f"{params}: {path.format(s=section, l=library_id)}: empty ({sorted(body)})"
            )
    return [], "; ".join(dict.fromkeys(e.split(": ", 1)[-1] for e in errors)), ""


def _facts(user, ids):
    """content id -> (media type, seen, planned, match, language, year, rating) from the scores table."""
    from app import discover

    ctx = discover.context(user)
    store, table = discover.scores(ctx)
    if store is None or not ids:
        return {}
    rows = store.rows(
        f"SELECT t.content_id, t.media_type, s.seen, s.planned, s.match, t.language, t.year, t.rating, t.title "
        f"FROM c.titles t JOIN {table} s USING (idx) WHERE t.content_id IN (SELECT unnest(strs($ids)))",
        {"ids": sorted(set(ids))},
    )
    return {r[0]: r[1:] for r in rows}


def _labels(ids):
    """content id -> ([genre keys], [tag labels]) for the titles (what a row is about)."""
    from integrations import catalog_store, tags

    store = catalog_store.get()
    if store is None or not ids:
        return {}
    found = {}
    params = {"ids": sorted(set(ids))}
    for cid, key in store.rows(
        "SELECT t.content_id, g.key FROM c.title_genres g JOIN c.titles t USING (idx) "
        "WHERE t.content_id IN (SELECT unnest(strs($ids)))",
        params,
    ):
        found.setdefault(cid, ([], []))[0].append(key)
    if catalog_store.has_table_in(store, "title_tags"):
        for cid, tag in store.rows(
            "SELECT t.content_id, g.tag FROM c.title_tags g JOIN c.titles t USING (idx) "
            "WHERE g.keep AND t.content_id IN (SELECT unnest(strs($ids)))",
            params,
        ):
            label = str((tags.TAGS.get(tag) or {}).get("label") or tag)
            found.setdefault(cid, ([], []))[1].append(label)
    return found


def _shares(lists, top):
    """[(label, share)] of the labels most titles carry."""
    from collections import Counter

    if not lists:
        return []
    counted = Counter(label for labels in lists for label in set(labels))
    return [(label, round(n / len(lists), 2)) for label, n in counted.most_common(top)]


def profile(user):
    """What the user watched and liked: the genres and tags most of it carries (admins only)."""
    from app import discover

    ctx = discover.context(user)
    store, table = discover.scores(ctx)
    if store is None:
        return {"error": "no catalog"}
    seen = [
        r[0]
        for r in store.rows(
            f"SELECT t.content_id FROM c.titles t JOIN {table} s USING (idx) WHERE s.seen"
        )
    ]
    liked_keys = {key for key, score in ctx.scores.items() if score >= 8}
    liked = [
        r[0]
        for r in store.rows(
            "SELECT content_id, media_type, tmdb_id FROM c.titles WHERE content_id IN (SELECT unnest(strs($ids)))",
            {"ids": seen},
        )
        if (r[1], str(r[2])) in liked_keys
    ]
    labels = _labels(seen)
    movies = sum(1 for k in ctx.seen if k[0] == "movie")
    return {
        "seen": len(seen),
        "seen_movies": movies,
        "seen_tv": len(ctx.seen) - movies,
        "rated": len(ctx.scores),
        "liked_8plus": len(liked),
        "seen_genres": _shares([labels.get(i, ([], []))[0] for i in seen], 10),
        "seen_tags": _shares([labels.get(i, ([], []))[1] for i in seen], 12),
        "liked_genres": _shares([labels.get(i, ([], []))[0] for i in liked], 8),
        "liked_tags": _shares([labels.get(i, ([], []))[1] for i in liked], 10),
    }


def audit(user, library_id=None):
    """[{row}] of the page, in page order, with what it holds."""
    from integrations import silo_collections
    from users.models import SiloCollection

    links = {
        link.silo_id: link
        for link in SiloCollection.objects.filter(user=user)
        if link.silo_id
    }
    result = []
    with silo_collections.signed_in(user) as session:
        if session is None:
            return [{"error": "Intet gemt Silo-login"}]
        remote = silo_collections.Remote(session, user.silo_profile_id)
        rows = (
            remote.home_rows()
            if library_id is None
            else remote.library_rows(library_id)
        )
        sections = remote.sections(library_id)
        for row in sorted(rows, key=lambda r: r.get("position", 0)):
            if row.get("hidden") or row.get("removed"):
                continue
            config = row.get("config") or row.get("user_config") or {}
            section = sections.get(str(row.get("section_id") or "")) or {}
            collection = str(config.get("user_collection_id") or "")
            link = links.get(collection)
            title = (
                row.get("title")
                or section.get("title")
                or row.get("section_type")
                or ""
            )
            via = ""
            if link is not None:
                ids, error, origin = (
                    list(link.members or ()),
                    "",
                    f"ours:{link.kind}{':' + link.key if link.key else ''}",
                )
            elif collection:
                origin = "list"
                try:
                    ids, error = remote.items(collection), ""
                except Exception as exc:  # noqa: BLE001 - shown on the page
                    ids, error = [], f"{exc}"[:160]
            else:
                ids, error, via = _silo_items(remote, row, library_id)
                origin = "silo:" + str(
                    row.get("section_type") or section.get("section_type") or ""
                )
            entry = {
                "title": title,
                "origin": origin,
                "ids": ids[:ITEMS],
                "error": error,
            }
            if link is not None and link.kind not in silo_collections.ROTATING:
                # How old the row is and when its time is up (silo_collections.ROW_LIFETIME)
                age = silo_collections.row_age(link)
                entry["age_h"] = round(age, 1) if age is not None else None
                entry["life_h"] = round(silo_collections.lifetime(link), 1)
            if via and not origin.startswith("ours:"):
                entry["via"] = via
                entry["section_id"] = row.get("section_id") or row.get("id")
            if error:  # what Silo has for the row, to see why it shows nothing
                entry["raw"] = {"row": row, "section": section}
            result.append(entry)
    facts = _facts(user, [i for r in result for i in r["ids"]])
    labels = _labels([i for r in result for i in r["ids"]])
    for row in result:
        known = [facts[i] for i in row["ids"] if i in facts]
        row["n"] = len(row["ids"])
        row["known"] = len(known)
        if known:
            row["movies"] = round(
                sum(1 for f in known if f[0] == "movie") / len(known), 2
            )
            row["seen"] = round(sum(1 for f in known if f[1]) / len(known), 2)
            row["planned"] = round(sum(1 for f in known if f[2]) / len(known), 2)
            matches = [f[3] for f in known if f[3] is not None]
            row["match"] = round(statistics.median(matches)) if matches else None
            row["danish"] = round(sum(1 for f in known if f[4] == "da") / len(known), 2)
            years = [f[5] for f in known if f[5]]
            row["years"] = f"{min(years)}-{max(years)}" if years else ""
            row["newest_first"] = years == sorted(years, reverse=True)
            row["sample"] = [
                f"{f[7]} ({f[5]}) {round(f[3]) if f[3] is not None else '-'}"
                for f in known[:8]
            ]
            # What the row is about: the genres and tags most of its titles carry, and its first titles with theirs
            row["genres"] = _shares(
                [labels.get(i, ([], []))[0] for i in row["ids"] if i in facts], 5
            )
            row["tags"] = _shares(
                [labels.get(i, ([], []))[1] for i in row["ids"] if i in facts], 6
            )
            row["first"] = [
                f"{facts[i][7]} ({facts[i][5]}, {facts[i][0]}) m{round(facts[i][3]) if facts[i][3] is not None else '-'}"
                f"{' SEEN' if facts[i][1] else ''} [{'/'.join(labels.get(i, ([], []))[0][:3])}; {'/'.join(labels.get(i, ([], []))[1][:4])}]"
                for i in row["ids"][:12]
                if i in facts
            ]
        mine = set(row["ids"])
        best = (0.0, "")
        for other in result:
            if other is row or not mine:
                continue
            share = len(mine & set(other["ids"])) / len(mine)
            if share > best[0]:
                best = (round(share, 2), other["title"])
        row["overlap"] = best
    for row in result:
        row["ids"] = row["ids"][:ITEMS]
    return result
