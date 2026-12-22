"""Which films and series are based on SiloBooks's books, and which book
authors have a TMDB person page.

Made nightly ("Books: adaptations"):

1. SiloBooks's works, page by page (book_home.works).
2. Wikidata: every film or series with a TMDB id that is "based on" (P144) a
   written work (one with an author, P50), with the work's titles, year,
   OpenLibrary id and author.
3. Each Wikidata work is matched to a SiloBooks work: by OpenLibrary work
   id (0.97), by title and author's surname (0.9), or by title alone when
   only one of their works has that title (0.6, not shown by them).
4. Silo titles tagged "based on novel or book" whose title is one of their
   works' titles, and which came out after it (0.82 when only one work has
   the title and it is a long one, else 0.6).

Rows not found again are removed, so the table follows both catalogues.
"""

import logging
import re
import unicodedata
from collections import defaultdict

import requests
from django.utils import timezone

logger = logging.getLogger(__name__)

WIKIDATA = "https://query.wikidata.org/sparql"
HEADERS = {
    "User-Agent": "SiloTrack/1.0 (book adaptations)",
    "Accept": "application/sparql-results+json",
}
TIMEOUT = 120
BATCH = 300
KIND_PROPERTY = {"movie": "P4947", "tv": "P4983"}
BOOK_KEYWORDS = (
    "based on novel or book",
    "based on young adult novel",
    "based on short story",
    "based on memoir or autobiography",
    "based on children's book",
)
CONF_OPENLIBRARY = 0.97
CONF_TITLE_AUTHOR = 0.9
CONF_KEYWORD = 0.82
CONF_WEAK = 0.6
LONG_TITLE = (
    12  # characters: shorter single titles ("It", "Dune") need more than the title
)
POSTERS_PER_RUN = 400
WORKS_PAGE = 2000  # the book app's most per page
WORKS_PAUSE = 0.2  # seconds between pages, as the book app asked

PAIRS_SQL = "SELECT ?tmdb ?work ?author WHERE { ?film wdt:%s ?tmdb ; wdt:P144 ?work . ?work wdt:P50 ?author . }"
WORKS_SQL = """SELECT ?work ?label ?olw ?pub WHERE {
  VALUES ?work { %s }
  OPTIONAL { ?work rdfs:label ?label . FILTER(LANG(?label) IN ("en", "da", "sv", "nb", "de")) }
  OPTIONAL { ?work wdt:P648 ?olw }
  OPTIONAL { ?work wdt:P577 ?pub }
}"""
AUTHORS_SQL = """SELECT ?author ?label ?tmdb ?ol WHERE {
  VALUES ?author { %s }
  OPTIONAL { ?author rdfs:label ?label . FILTER(LANG(?label) IN ("en", "da")) }
  OPTIONAL { ?author wdt:P4985 ?tmdb }
  OPTIONAL { ?author wdt:P648 ?ol }
}"""
FILMS_SQL = """SELECT ?film ?tmdb ?label ?pub WHERE {
  VALUES ?tmdb { %s }
  ?film wdt:%s ?tmdb .
  OPTIONAL { ?film rdfs:label ?label . FILTER(LANG(?label) IN ("da", "en")) }
  OPTIONAL { ?film wdt:P577 ?pub }
}"""


NORDIC = str.maketrans({"æ": "ae", "ø": "o", "å": "a", "ß": "ss"})


def norm(text, *, full=False):
    """Lower case, no accents, articles or punctuation: for comparing titles.

    Without full, a subtitle or a bracket ("(abridged)") is cut off: only good
    enough when the author agrees too ("Privileged: A Forbidden MM Romance" is
    not the book behind Privileged).
    """
    text = str(text or "").lower().translate(NORDIC)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    if not full:
        text = re.split(r"[:(\[]", text, maxsplit=1)[0]
    text = re.sub(r"[^\w]+", " ", text).strip()
    return re.sub(r"^(the|a|an|den|det|de|en|et) ", "", text)


def surname(name):
    """The last word of a name, compared without accents."""
    parts = norm(name).split()
    return parts[-1] if parts else ""


def _entity(uri):
    return uri.rsplit("/", 1)[-1]


def _year(value):
    match = re.match(r"(\d{4})", str(value or ""))
    return int(match.group(1)) if match else None


SPARQL_TRIES = 4


def _sparql(query):
    """The rows of a query; Wikidata cuts long answers off now and then, so a few tries."""
    import time

    for attempt in range(SPARQL_TRIES):
        try:
            response = requests.post(
                WIKIDATA,
                data={"query": query, "format": "json"},
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            return response.json()["results"]["bindings"]
        except (requests.RequestException, ValueError, KeyError) as error:
            if attempt == SPARQL_TRIES - 1:
                raise
            logger.info("Wikidata try %s failed (%s); again", attempt + 1, error)
            time.sleep(20 * (attempt + 1))
    return []


def _value(row, key):
    return row.get(key, {}).get("value")


def wikidata():
    """[(kind, tmdb id, work qid, author qid)], works {qid: info}, authors {qid: info}, films {(kind, tmdb): info}."""
    pairs = []
    for kind, prop in KIND_PROPERTY.items():
        for row in _sparql(PAIRS_SQL % prop):
            pairs.append(
                (
                    kind,
                    _value(row, "tmdb"),
                    _entity(_value(row, "work")),
                    _entity(_value(row, "author")),
                )
            )

    works = defaultdict(lambda: {"titles": set(), "olw": set(), "year": None})
    work_ids = sorted({p[2] for p in pairs})
    for start in range(0, len(work_ids), BATCH):
        chunk = " ".join(f"wd:{q}" for q in work_ids[start : start + BATCH])
        for row in _sparql(WORKS_SQL % chunk):
            info = works[_entity(_value(row, "work"))]
            if _value(row, "label"):
                info["titles"].add(_value(row, "label"))
            if _value(row, "olw"):
                info["olw"].add(_value(row, "olw"))
            year = _year(_value(row, "pub"))
            if year and (info["year"] is None or year < info["year"]):
                info["year"] = year

    authors = defaultdict(lambda: {"names": [], "tmdb": None, "ol": None})
    author_ids = sorted({p[3] for p in pairs})
    for start in range(0, len(author_ids), BATCH):
        chunk = " ".join(f"wd:{q}" for q in author_ids[start : start + BATCH])
        for row in _sparql(AUTHORS_SQL % chunk):
            info = authors[_entity(_value(row, "author"))]
            label = _value(row, "label")
            if label and label not in info["names"]:
                info["names"].append(label)
            info["tmdb"] = info["tmdb"] or _value(row, "tmdb")
            info["ol"] = info["ol"] or _value(row, "ol")
    return pairs, dict(works), dict(authors)


def film_info(keys):
    """{(kind, tmdb id): (title, year)} from Wikidata, Danish name first."""
    found = {}
    by_kind = defaultdict(list)
    for kind, tmdb_id in keys:
        by_kind[kind].append(tmdb_id)
    for kind, ids in by_kind.items():
        for start in range(0, len(ids), BATCH):
            chunk = " ".join(
                f'"{i}"' for i in ids[start : start + BATCH] if i.isdigit()
            )
            if not chunk:
                continue
            labels = defaultdict(dict)
            years = {}
            for row in _sparql(FILMS_SQL % (chunk, KIND_PROPERTY[kind])):
                tmdb_id = _value(row, "tmdb")
                label = row.get("label", {})
                if label:
                    labels[tmdb_id][label.get("xml:lang")] = label["value"]
                year = _year(_value(row, "pub"))
                if year and (tmdb_id not in years or year < years[tmdb_id]):
                    years[tmdb_id] = year
            for tmdb_id, names in labels.items():
                found[(kind, tmdb_id)] = (
                    names.get("da") or names.get("en"),
                    years.get(tmdb_id),
                )
    return found


def book_works():
    """Every SiloBooks work, or None when the book app does not answer."""
    import time

    from integrations import book_home

    found = []
    cursor = None
    for _ in range(1000):
        for attempt in range(3):
            page, next_cursor = book_home.works(cursor, limit=WORKS_PAGE)
            if page is not None:
                break
            time.sleep(
                30 * (attempt + 1)
            )  # a restart over there cuts a request now and then
        if page is None:
            return None
        found.extend(page)
        cursor = next_cursor
        if not cursor:
            break
        time.sleep(WORKS_PAUSE)  # the book app serves readers on the same thread
    return found


class WorkIndex:
    """SiloBooks's works by OpenLibrary id, by title and author, and by title."""

    def __init__(self, works):
        self.by_ol = {}
        self.by_title_author = {}
        self.by_title = defaultdict(list)
        self.by_full_title = defaultdict(list)
        for work in works:
            key = work.get("work_key")
            if not key:
                continue
            for ol in re.findall(r"OL\d+W", str(key)):
                self.by_ol[ol] = work
            title = norm(work.get("title"))
            if not title:
                continue
            self.by_title[title].append(work)
            self.by_full_title[norm(work.get("title"), full=True)].append(work)
            for author in re.split(r"[,&;]| og | and ", str(work.get("author") or "")):
                if surname(author):
                    self.by_title_author[(title, surname(author))] = work

    def match(self, titles, olws, author_names):
        """(work, confidence) for a Wikidata work, or (None, 0)."""
        for ol in olws:
            if ol in self.by_ol:
                return self.by_ol[ol], CONF_OPENLIBRARY
        names = {surname(name) for name in author_names if surname(name)}
        normed = {norm(t) for t in titles if norm(t)}
        for title in normed:
            for name in names:
                work = self.by_title_author.get((title, name))
                if work is not None:
                    return work, CONF_TITLE_AUTHOR
        for title in {norm(t, full=True) for t in titles if norm(t, full=True)}:
            if len(self.by_full_title.get(title, ())) == 1:
                return self.by_full_title[title][0], CONF_WEAK
        return None, 0


def _catalog_rows(sql, params=None):
    from integrations import catalog_store

    store = catalog_store.get()
    if store is None:
        return []
    return store.rows(sql, params)


def in_silo(keys):
    """The (tmdb id, kind) keys that are in Silo."""
    ids = sorted({str(tmdb_id) for tmdb_id, _ in keys})
    if not ids:
        return set()
    rows = _catalog_rows(
        "SELECT tmdb_id, media_type FROM c.titles WHERE tmdb_id IN (SELECT unnest(strs($ids)))",
        {"ids": ids},
    )
    return {
        (str(tmdb_id), kind) for tmdb_id, kind in rows if (str(tmdb_id), kind) in keys
    }


def _silo_titles(keys):
    """{(tmdb id, kind): (title, year, image)} for titles in Silo."""
    ids = sorted({str(tmdb_id) for tmdb_id, _ in keys})
    if not ids:
        return {}
    rows = _catalog_rows(
        "SELECT tmdb_id, media_type, coalesce(title_da, title), year, image FROM c.titles "
        "WHERE tmdb_id IN (SELECT unnest(strs($ids)))",
        {"ids": ids},
    )
    return {
        (str(t), k): (title, year, image)
        for t, k, title, year, image in rows
        if (str(t), k) in keys
    }


def keyword_candidates(index):
    """{(tmdb id, kind): (work, confidence)} from Silo titles tagged as based on a book."""
    quoted = ", ".join("'" + k.replace("'", "''") + "'" for k in BOOK_KEYWORDS)
    rows = _catalog_rows(
        f"SELECT tmdb_id, media_type, title, title_da, year FROM c.titles "
        f"WHERE list_has_any(keywords, [{quoted}])",
    )
    found = {}
    for tmdb_id, kind, title, title_da, year in rows:
        for name in (title, title_da):
            key = norm(
                name, full=True
            )  # the whole title: no author to back a shortened one
            works = index.by_full_title.get(key, [])
            if not works:
                continue
            work = works[0]
            book_year = work.get("year")
            if book_year and year and int(book_year) > int(year):
                continue
            strong = len(works) == 1 and len(key) >= LONG_TITLE
            found[(str(tmdb_id), kind)] = (work, CONF_KEYWORD if strong else CONF_WEAK)
            break
    return found


def _poster(kind, tmdb_id):
    from app.providers import tmdb

    try:
        data = tmdb.movie(tmdb_id) if kind == "movie" else tmdb.tv(tmdb_id)
    except Exception:  # noqa: BLE001 - a row without a poster is still a row
        return "", None, None
    image = data.get("image") or ""
    return (
        ("" if "none" in image.lower() else image),
        data.get("title"),
        _year(
            data.get("details", {}).get("release_date")
            or data.get("details", {}).get("first_air_date")
        ),
    )


def rebuild():
    """Make the adaptation and author tables anew; a summary."""
    from app.models import Adaptation, BookAuthor

    works = book_works()
    if works is None:
        return {"stopped": "the book app's works did not answer"}
    index = WorkIndex(works)
    pairs, wd_works, wd_authors = wikidata()

    authors_of = defaultdict(set)
    for _kind, _tmdb, work_qid, author_qid in pairs:
        authors_of[work_qid].add(author_qid)

    rows = {}  # (work_key, tmdb_id, kind) -> (confidence, source, work)
    used_authors = set()
    for kind, tmdb_id, work_qid, _author in pairs:
        info = wd_works.get(work_qid)
        if not info or not tmdb_id or not tmdb_id.isdigit():
            continue
        names = [
            n
            for a in authors_of[work_qid]
            for n in wd_authors.get(a, {}).get("names", [])
        ]
        work, confidence = index.match(info["titles"], info["olw"], names)
        if work is None:
            continue
        key = (work["work_key"], tmdb_id, kind)
        if confidence > rows.get(key, (0,))[0]:
            rows[key] = (confidence, "wikidata", work)
        if confidence >= CONF_TITLE_AUTHOR:
            used_authors |= authors_of[work_qid]

    for (tmdb_id, kind), (work, confidence) in keyword_candidates(index).items():
        key = (work["work_key"], tmdb_id, kind)
        if key not in rows:
            rows[key] = (confidence, "tmdb", work)

    screen = {(tmdb_id, kind) for _w, tmdb_id, kind in rows}
    silo = _silo_titles(screen)
    missing = [
        (kind, tmdb_id) for tmdb_id, kind in screen if (tmdb_id, kind) not in silo
    ]
    wd_films = film_info(missing)
    existing = {(a.work_key, a.tmdb_id, a.kind): a for a in Adaptation.objects.all()}

    posters_left = POSTERS_PER_RUN
    made = changed = 0
    for (work_key, tmdb_id, kind), (confidence, source, work) in rows.items():
        old = existing.pop((work_key, tmdb_id, kind), None)
        if (tmdb_id, kind) in silo:
            title, year, poster = silo[(tmdb_id, kind)]
        else:
            title, year = wd_films.get((kind, tmdb_id), (None, None))
            poster = old.poster if old else ""
            if not poster and posters_left > 0:
                posters_left -= 1
                poster, tmdb_title, tmdb_year = _poster(kind, tmdb_id)
                title = title or tmdb_title
                year = year or tmdb_year
        title = (title or (old.title if old else "") or work.get("title") or "")[:500]
        values = {
            "title": title,
            "year": year,
            "poster": (poster or "")[:500],
            "book_title": str(work.get("title") or "")[:500],
            "book_author": str(work.get("author") or "")[:500],
            "book_url": str(work.get("url") or "")[:500],
            "book_formats": ",".join(
                f for f in work.get("formats") or [] if f in ("audio", "ebook")
            ),
            "confidence": confidence,
            "source": source,
        }
        if old is None:
            Adaptation.objects.create(
                work_key=work_key, tmdb_id=tmdb_id, kind=kind, **values
            )
            made += 1
        elif any(getattr(old, field) != value for field, value in values.items()):
            for field, value in values.items():
                setattr(old, field, value)
            old.save()
            changed += 1
    gone = len(existing)
    if existing:
        Adaptation.objects.filter(id__in=[a.id for a in existing.values()]).delete()

    authors_made = 0
    for qid in used_authors:
        info = wd_authors.get(qid) or {}
        if not info.get("tmdb") or not info["names"]:
            continue
        values = {
            "name": info["names"][0][:300],
            "wikidata": qid,
            "openlibrary": (info.get("ol") or "")[:40],
        }
        author = BookAuthor.objects.filter(tmdb_id=info["tmdb"]).first()
        if author is None:
            BookAuthor.objects.create(tmdb_id=info["tmdb"], **values)
            authors_made += 1
        elif any(getattr(author, k) != v for k, v in values.items()):
            # Saved only when something changed, so "since" pages stay short
            for k, v in values.items():
                setattr(author, k, v)
            author.save()
    return {
        "works": len(works),
        "wikidata_pairs": len(pairs),
        "rows": len(rows),
        "shown": sum(1 for r in rows.values() if r[0] >= 0.8),
        "new": made,
        "changed": changed,
        "removed": gone,
        "authors_new": authors_made,
        "at": timezone.now().isoformat(),
    }


def for_title(kind, tmdb_id, minimum=0.8):
    """The books a title is based on, surest first."""
    from app.models import Adaptation

    return list(
        Adaptation.objects.filter(
            kind=kind, tmdb_id=str(tmdb_id), confidence__gte=minimum
        ).order_by("-confidence")[:3],
    )
