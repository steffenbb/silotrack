"""The Silo catalog as a file: built in the background, read by every page.

A catalog of a hundred thousand titles or more is too big to keep in each
process' memory (every web and job process had its own copy). Instead a
background job writes it all to one DuckDB file (integrations
.catalog_build: the titles, who sees which, and the taste model's
vectors), and each process opens that file read-only. DuckDB reads only
the parts a query needs and keeps a small, capped cache, so a process
needs some tens of megabytes however big Silo gets, and scoring every
title for a user takes a few tens of milliseconds.

The file is rebuilt when the catalog or what a user can see changed; it is
never changed in place. A new file is written next to the old one, then
the cache points everyone at it; processes switch on their next look and
the old file is removed a build later.
"""

import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

from django.conf import settings
from django.core.cache import cache

from integrations import catalog_build

logger = logging.getLogger(__name__)

POINTER_KEY = "silo-catalog-store"
QUEUED_KEY = "silo-catalog-store-queued"
BUILDING_KEY = "silo-catalog-store-building"
CHUNK = 10_000
CHECK_SECONDS = 5


def server_mb():
    """The server's memory in MB (0 when it cannot be read)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _sized(name, small, large):
    """A setting from the environment, else by the server's size (large from 6 GB)."""
    if os.environ.get(name):
        return int(os.environ[name])
    return large if server_mb() >= 6 * 1024 else small


# Per reading process (the web process and each job worker). On a 2 GB server
# these stayed small; from 6 GB (8 GB dedicated) they grow, so the catalog and
# more users' scores stay in memory and a page's rows run side by side.
# An eighth of the server each (up to 1 GB): a limit, not taken up front, and
# DuckDB failed inside the score query when 640 MB ran short. Not more: the
# server is shared with Silo, and the web process plus four job workers at a
# sixth each ran the whole server out of memory (18 Dec); spill goes to disk
MEMORY_MB = _sized("CATALOG_MEMORY_MB", 160, min(1024, server_mb() // 8))
QUERY_SLOTS = _sized("CATALOG_QUERY_SLOTS", 2, 4)
USER_TABLES = _sized(
    "CATALOG_USER_TABLES", 4, 16
)  # users whose scores a process keeps (~19 MB each)
BUILD_MB = _sized(
    "CATALOG_BUILD_MB", 128, 1536
)  # the build process (integrations.catalog_build)
BUILD_THREADS = _sized("CATALOG_BUILD_THREADS", 1, 2)
# The web process sets these at start (config/gunicorn.py) so a slow or stuck
# query cannot hold every web thread; jobs wait as long as it takes
SLOT_WAIT = None  # seconds a query waits for a slot before giving up
QUERY_LIMIT = None  # seconds a query may run before it is stopped
BUILD_TIMEOUT = 30 * 60

DANISH_COLUMNS = "title_da, overview_da"
TITLE_COLUMNS = (
    "content_id, media_type, tmdb_id, title, year, genres, keywords, language, runtime, rating, "
    "content_rating, epoch_ms(added_at), image, backdrop, vote_count, popularity, collection_id, "
    'collection_name, countries, directors, "cast", overview, '
    + DANISH_COLUMNS
    + ", t.quality"
)


def _folder():
    folder = Path(
        getattr(settings, "CATALOG_DIR", "") or settings.BASE_DIR / "db" / "catalog"
    )
    if _inline():
        folder /= str(os.getpid())  # tests running side by side keep apart
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def current_file():
    """The path of the catalog file in use, or None before the first."""
    pointer = cache.get(POINTER_KEY)
    if not pointer:
        return None
    path = _folder() / pointer["file"]
    return path if path.exists() else None


def _spill_folder():
    """A folder for this process' DuckDB to spill to; those of ended processes go."""
    parent = _folder() / "spill"
    parent.mkdir(exist_ok=True)
    for old in parent.iterdir():
        try:
            pid = int(old.name.split("-")[0])
            if pid != os.getpid():
                os.kill(pid, 0)
        except ProcessLookupError:
            shutil.rmtree(old, ignore_errors=True)
        except (ValueError, PermissionError, OSError):
            continue
    return Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=parent))


def _inline():
    """Tests build at once, in this process."""
    return getattr(settings, "TESTING", False)


# Building ----------------------------------------------------------------------------------


def _versions():
    from integrations import silo_catalog
    from users.models import SiloVisible

    user_ids = list(SiloVisible.objects.values_list("user_id", flat=True))
    keys = [silo_catalog.VISIBLE_VERSION_KEY.format(user_id=uid) for uid in user_ids]
    found = cache.get_many([silo_catalog.VERSION_KEY, *keys])
    return {
        "catalog": found.get(silo_catalog.VERSION_KEY) or 0,
        "visible": {
            str(uid): found.get(key) or 0
            for uid, key in zip(user_ids, keys, strict=True)
        },
    }


WATCHERS_TOP = (
    100_000  # Trakt watchers that count as fully known, as discover.POP_TOP for TMDB
)


LISTS_TOP = 50_000  # Trakt lists a title is on that count as fully known
COLLECTORS_TOP = 100_000  # Trakt users who have it in their collection, likewise


def known(popularity, watchers, lists=0, collectors=0):
    """TMDB popularity with Trakt's watchers (and the lists it is on, and who collect it) mixed in, on TMDB's scale.

    Averaged on the log scale the scores read popularity on (discover.POP_TOP):
    TMDB's popularity, Trakt's watchers and, when known, on how many of its
    users' lists the title is (people meaning to watch it) and how many keep
    it in their collection (people who own it); TMDB's popularity
    alone when Trakt has no watchers.
    """
    from app import discover

    popularity = max(0.0, float(popularity or 0))
    if not watchers:
        return popularity
    top = math.log1p(discover.POP_TOP)
    shares = [
        math.log1p(popularity) / top,
        min(1.0, math.log1p(watchers) / math.log1p(WATCHERS_TOP)),
    ]
    if lists:
        shares.append(min(1.0, math.log1p(lists) / math.log1p(LISTS_TOP)))
    if collectors:
        shares.append(min(1.0, math.log1p(collectors) / math.log1p(COLLECTORS_TOP)))
    return round(math.expm1(sum(shares) / len(shares) * top), 3)


def interleave(recommends, cowatch, *more):
    """TMDB's recommendations and Trakt's related titles (and MovieLens') taken in turn, each once, best first."""
    merged = []
    for pair in zip_longest(recommends, cowatch, *more):
        for mkey in pair:
            if mkey and str(mkey) not in merged:
                merged.append(str(mkey))
    return merged


def _write_next(path):
    """What people watched next (MovieLens), as "movie:a","movie:b",lift lines; whether any."""
    from integrations import movielens

    found = movielens.watched_next()
    if not found:
        return False
    with open(path, "w", encoding="utf-8") as out:
        for tmdb, nexts in found.items():
            out.writelines(
                f"movie:{tmdb},movie:{other},{lift:.4f}\n" for other, lift in nexts
            )
    return True


ML_LINKS = 15  # MovieLens' neighbours a film keeps (those Silo has)
FOLD_MIN = 3  # a film MovieLens does not know needs links to this many it does, to be placed among them
FOLD_LINKS = 20  # its first links that place it, the first counting most
FOLD_REVERSE = 10  # it may become a neighbour of this many of its nearest known films
FOLD_TRUST = 0.9  # how near it counts there at most, against films MovieLens' people rated themselves
FOLD_BLOCK = 2000


def movielens_links(films, vectors_out=None):
    """Each Silo film's nearest films by MovieLens' ratings, {TMDB id: [TMDB ids]}, best first.

    vectors_out: a file to write each Silo film's factors to (those MovieLens
    knows, and those placed among them), for the "rated like you" part of a
    match (discover.SCORES_SQL); one "movie:<tmdb id>","[...]" line each.

    MovieLens stops in late 2023, and has too few ratings for many films.
    Such a film is placed among those it knows by its own TMDB and Trakt
    links (the mean of their factors, the first links counting most), so it
    gets neighbours of the same kind; and it is let in among the neighbours
    of the known films it is nearest, so newer films are found from older
    ones too, and the links do not lean towards what MovieLens knows.
    """
    import numpy as np

    from integrations import movielens
    from users.models import SiloTitle

    movies = SiloTitle.objects.filter(media_type="movie")
    in_silo = set(movies.values_list("tmdb_id", flat=True).iterator(chunk_size=5000))
    found = {
        tmdb: [
            (near, other)
            for other, near in zip(film[2], film[3], strict=False)
            if other in in_silo and near > 0
        ]
        for tmdb, film in films.items()
        if tmdb in in_silo and film[2]
    }
    data = movielens.factors()
    if data:
        ids, unit, damp = data
        pos = {tmdb: i for i, tmdb in enumerate(ids)}
        allowed = np.array([tmdb in in_silo for tmdb in ids])
        newcomers, rows, trust = [], [], []
        for tmdb, recommends, cowatch in movies.values_list(
            "tmdb_id", "recommends", "cowatch"
        ).iterator(
            chunk_size=2000,
        ):
            if tmdb in found:
                continue
            linked = [
                pos[mkey[6:]]
                for mkey in interleave(recommends or (), cowatch or ())
                if mkey.startswith("movie:") and mkey[6:] in pos and mkey[6:] != tmdb
            ][:FOLD_LINKS]
            if len(linked) < FOLD_MIN:
                continue
            weights = 1.0 / (1.0 + 0.15 * np.arange(len(linked), dtype=np.float32))
            vector = weights @ unit[linked]
            newcomers.append(tmdb)
            # Placed by few links, it is less sure: as a film rated by few is (movielens_build.DAMP)
            trust.append(FOLD_TRUST * len(linked) / (len(linked) + FOLD_MIN))
            rows.append(vector / max(float(np.linalg.norm(vector)), 1e-9))
        keep, reverse = min(ML_LINKS, len(ids) - 1), min(FOLD_REVERSE, len(ids) - 1)
        for low in range(0, len(rows), FOLD_BLOCK):
            block = np.stack(rows[low : low + FOLD_BLOCK]) @ unit.T
            near = np.where(allowed, block * damp, -np.inf)
            for k, tmdb in enumerate(newcomers[low : low + FOLD_BLOCK]):
                best = np.argpartition(-near[k], keep)[: keep + 1]
                best = best[np.argsort(-near[k][best])]
                found[tmdb] = [
                    (float(near[k][j]), ids[j]) for j in best if near[k][j] > 0
                ][:ML_LINKS]
                for j in np.argpartition(-block[k], reverse)[:reverse]:
                    if ids[j] in found and allowed[j] and block[k][j] > 0:
                        found[ids[j]].append(
                            (float(block[k][j]) * trust[low + k], tmdb)
                        )
        if vectors_out:
            with open(vectors_out, "w", encoding="utf-8") as out:
                for tmdb, vector in [
                    *((ids[i], unit[i]) for i in np.flatnonzero(allowed)),
                    *zip(newcomers, rows, strict=True),
                ]:
                    # Zeros up to the catalog's width when fewer factors were made (a small set)
                    numbers = [f"{x:.4f}" for x in vector] + ["0"] * (
                        catalog_build.ML_DIMS - len(vector)
                    )
                    out.write(f'"movie:{tmdb}","[{",".join(numbers)}]"\n')
    return {
        tmdb: [other for _, other in sorted(pairs, key=lambda p: -p[0])[:ML_LINKS]]
        for tmdb, pairs in found.items()
    }


def _person(entry):
    return [str(entry[0]), str(entry[1] if len(entry) > 1 else "")]


def _dump(folder):
    """Write the catalog out for the build: titles in chunks, visible, meta."""
    from app import discover
    from integrations import silo_catalog
    from users.models import SiloTitle, SiloVisible

    wanted = set(silo_catalog._wanted_first())
    handle = None
    count = 0
    fields = [
        k for k in catalog_build.TITLE_COLUMNS if k not in catalog_build.ADDED_COLUMNS
    ]
    from integrations import movielens

    films = movielens.films()
    ml_vectors = folder / "ml_vectors.csv"
    ml_links = movielens_links(films, ml_vectors) if films else {}
    rows = SiloTitle.objects.order_by("content_id").values_list(
        *fields,
        "overview_ai",
        "cowatch",
        "trakt_lists",
        "trakt_collectors",
    )
    try:
        for row in rows.iterator(chunk_size=2000):
            if count % CHUNK == 0:
                if handle:
                    handle.close()
                handle = open(  # noqa: SIM115
                    folder / f"titles-{count // CHUNK:05d}.ndjson",
                    "w",
                    encoding="utf-8",
                )
            values = dict(zip(fields, row[:-4], strict=True))
            # TMDB's Danish text, else ours
            values["overview_da"] = values["overview_da"] or row[-4] or ""
            values["idx"] = count
            values["wanted"] = values["content_id"] in wanted
            values["added_at"] = (
                values["added_at"].isoformat() if values["added_at"] else None
            )
            values["directors"] = [_person(p) for p in values["directors"] or ()]
            values["cast"] = [_person(p) for p in values["cast"] or ()]
            for name in (
                "genres",
                "keywords",
                "countries",
                "recommends",
                "trakt_genres",
            ):
                values[name] = [str(v) for v in values[name] or ()]
            film = (
                films.get(values["tmdb_id"])
                if values["media_type"] == "movie"
                else None
            )
            near = ()
            if values["media_type"] == "movie":
                near = [f"movie:{n}" for n in ml_links.get(values["tmdb_id"], ())]
            if film:
                rating, votes, _, _, tags = film
                names = {p[1].lower() for p in values["directors"] + values["cast"]}
                values |= {
                    "ml_rating": rating,
                    "ml_votes": votes,
                    "ml_tags": [t for t in tags if t not in names],
                }
            values["recommends"] = interleave(values["recommends"], row[-3] or (), near)
            values["popularity"] = known(
                values["popularity"], values["trakt_watchers"], row[-2], row[-1]
            )
            handle.write(json.dumps(values, ensure_ascii=False) + "\n")
            count += 1
    finally:
        if handle:
            handle.close()
    with open(folder / "visible.ndjson", "w", encoding="utf-8") as out:
        for user_id, content_ids in SiloVisible.objects.values_list(
            "user_id", "content_ids"
        ).iterator(chunk_size=1):
            out.writelines(
                json.dumps({"u": user_id, "c": cid}) + "\n" for cid in content_ids or ()
            )
    from integrations import plots

    vectors = plots.vectors_file()
    meta = {
        "genres": discover.GENRE_OF_NAME,
        "genre_pairs": [
            [name, key]
            for name, keys in discover.GENRE_KEYS_OF_NAME.items()
            for key in keys
        ],
    }
    if ml_vectors.exists():
        meta["ml_vectors"] = str(ml_vectors)
    if _write_next(folder / "next.csv"):
        meta["next"] = str(folder / "next.csv")
    if vectors.exists():
        meta |= {"plots": str(vectors), "plots_at": vectors.stat().st_mtime}
        if plots.neighbours_file().exists():
            meta["neighbours"] = str(plots.neighbours_file())
        from integrations import tags

        found = tags.ensure_vectors()
        if found:
            meta |= {"tags": str(found), "tag_checks": str(tags.checks_file())}
    if plots.cowatch_file().exists():
        meta["cowatch"] = str(plots.cowatch_file())
    from integrations import tags

    meta["tag_evidence"] = tags.evidence()
    with open(folder / "meta.json", "w", encoding="utf-8") as out:
        json.dump(meta, out, ensure_ascii=False)
    return count


def build():
    """Build a new catalog file now and point everyone at it; return its info.

    None when another build is running (it is tried again in a minute).
    """
    if not _inline() and not cache.add(BUILDING_KEY, "1", BUILD_TIMEOUT):
        return None
    try:
        # Read before writing out: a change made meanwhile gets a build of its own
        versions = _versions()
        folder = _folder()
        _clean_orphans(folder)
        name = f"catalog-{catalog_build.SCHEMA}-{int(time.time() * 1000)}.duckdb"
        with tempfile.TemporaryDirectory(dir=folder) as source:
            _dump(Path(source))
            out = folder / name
            if _inline():
                info = catalog_build.build(source, str(out), BUILD_MB, BUILD_THREADS)
            else:
                # A process of its own, so its memory is given back at once
                done = subprocess.run(  # noqa: S603 - our own script
                    [
                        sys.executable,
                        catalog_build.__file__,
                        source,
                        str(out),
                        str(BUILD_MB),
                        str(BUILD_THREADS),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=BUILD_TIMEOUT,
                    check=False,
                )
                if done.returncode:
                    logger.error("Catalog build failed: %s", done.stderr[-4000:])
                    msg = "catalog build failed"
                    raise RuntimeError(msg)
                info = json.loads(done.stdout.strip().splitlines()[-1])
        info["at"] = datetime.now(UTC).isoformat()
        _read_through(out)
        cache.set(POINTER_KEY, {"file": name, **versions, "info": info}, None)
        _clean(folder, keep=name)
        logger.info("Silo catalog file %s: %s", name, info)
        return info
    finally:
        cache.delete(QUEUED_KEY)
        if not _inline():
            cache.delete(BUILDING_KEY)


def _remove(path):
    """Delete a leftover file, or the .tmp folder DuckDB spills to next to one; its size."""
    try:
        if path.is_dir():
            size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            shutil.rmtree(path, ignore_errors=True)
            return size
        size = path.stat().st_size
        path.unlink(missing_ok=True)
    except OSError:
        return 0
    return size


def _clean(folder, keep):
    """Remove all but the newest two files (a process may still read the one before)."""
    files = sorted(
        folder.glob("catalog-*.duckdb"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    for path in files:
        if (
            path.name == keep
            or path == files[0]
            or (len(files) > 1 and path == files[1])
        ):
            continue
        path.unlink(missing_ok=True)
    for path in [*folder.glob("catalog-*.part*"), *folder.glob("catalog-*.scratch*")]:
        try:
            old = time.time() - path.stat().st_mtime > BUILD_TIMEOUT
        except OSError:
            continue
        if old:
            _remove(path)


def _read_through(path):
    """Read a new file once, so it is in the server's memory before anyone asks (8 GB server)."""
    if server_mb() < 6 * 1024:
        return
    try:
        with open(path, "rb") as handle:
            while handle.read(8 << 20):
                pass
    except OSError:
        pass


WARM_SQL = "SELECT count(*), sum(t.rating) FROM c.titles t"
WARM_EVERY = 15  # seconds between looks for a newer file (web process)


def keep_warm():
    """In the web process: open a newer catalog file as soon as it is there, not on the next visit.

    A daemon thread (config/gunicorn.py) looks every WARM_EVERY seconds;
    opening the file and a first small query cost a second or two, which the
    first visitor after a build no longer waits for.
    """

    def loop():
        warmed = None
        while True:
            time.sleep(WARM_EVERY)
            try:
                store = get()
                if store is not None and store.name != warmed:
                    store.rows(WARM_SQL)
                    if has_table_in(store, "title_plot"):
                        store.rows("SELECT count(*) FROM c.title_plot")
                    warmed = store.name
            except Exception:
                logger.debug("Catalog warm-up failed", exc_info=True)

    threading.Thread(target=loop, name="catalog-warm", daemon=True).start()


def has_table_in(store, name):
    try:
        return store.has_table(name)
    except Exception:  # noqa: BLE001
        return False


def _clean_orphans(folder):
    """Leftovers of builds cut off (a deploy, a restart): only one build runs, and this is it.

    Half-written files (.part, .scratch) and the folders the source was written
    to (tmp...) are gone at once instead of waiting for a later build to finish.
    """
    freed = 0
    for path in [*folder.glob("catalog-*.part*"), *folder.glob("catalog-*.scratch*")]:
        freed += _remove(path)
    for path in folder.glob("tmp*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    if freed:
        logger.info(
            "Removed %d MB left by catalog builds that were cut off", freed // 2**20
        )


# A routine rebuild (a few new titles, new tags or links) waits until the file is this
# old: one costs minutes of CPU on a shared server, and changes made during a build
# would otherwise start the next one at once. A missing file or a newly connected
# user is built at once (urgent).
BUILD_GAP = 55 * 60


def wait_for_gap():
    """Seconds a routine rebuild should wait (0 when it can start now)."""
    if not (info() or {}).get("at"):
        return 0
    return max(0, int(BUILD_GAP - age()))


def request_build(urgent=False):
    """Have the catalog file rebuilt soon (at once in tests); urgent: without waiting for BUILD_GAP."""
    if _inline():
        build()
        return
    wait = 0 if urgent else wait_for_gap()
    if cache.add(QUEUED_KEY, "1", wait + BUILD_TIMEOUT):
        from integrations import tasks

        tasks.silo_catalog_store.apply_async(kwargs={"urgent": urgent}, countdown=wait)
    elif urgent:
        # A routine build is waiting its turn: this one goes now
        from integrations import tasks

        tasks.silo_catalog_store.apply_async(kwargs={"urgent": True})


def age():
    """Seconds since the current file was built (a large number before the first)."""
    found = info() or {}
    try:
        built = datetime.fromisoformat(found["at"])
    except (KeyError, TypeError, ValueError):
        return float("inf")
    return (datetime.now(UTC) - built).total_seconds()


def info():
    """What the current file holds: {"titles", "model", "terms", "users", "seconds", "at"}, or None."""
    pointer = cache.get(POINTER_KEY)
    return pointer.get("info") if pointer else None


# Reading -----------------------------------------------------------------------------------


def _as_title(row):
    from integrations.silo_catalog import Title

    (
        content_id,
        media_type,
        tmdb_id,
        title,
        year,
        genres,
        keywords,
        language,
        runtime,
        rating,
        content_rating,
        added_ms,
        image,
        backdrop,
        vote_count,
        popularity,
        collection_id,
        collection_name,
        countries,
        directors,
        cast,
        overview,
        title_da,
        overview_da,
        *rest,
    ) = row
    return Title(
        content_id=content_id,
        media_type=media_type,
        tmdb_id=tmdb_id,
        title_en=title or "",
        title_da=title_da or "",
        year=year,
        genres=tuple(genres or ()),
        keywords=tuple(keywords or ()),
        language=language or "",
        runtime=runtime,
        rating=rating,
        content_rating=content_rating or "",
        added_at=datetime.fromtimestamp(added_ms / 1000, tz=UTC)
        if added_ms is not None
        else None,
        image=image or "",
        backdrop=backdrop or "",
        vote_count=vote_count or 0,
        popularity=popularity or 0.0,
        collection_id=collection_id or "",
        collection_name=collection_name or "",
        countries=tuple(countries or ()),
        directors=tuple(tuple(p) for p in directors or ()),
        cast=tuple(tuple(p) for p in cast or ()),
        overview_en=overview or "",
        overview_da=overview_da or "",
        quality=rest[0] if rest else None,
    )


def _params(params):
    if not isinstance(params, dict):
        return params
    return {
        key: json.dumps(list(value), ensure_ascii=False)
        if isinstance(value, (list, tuple, set, frozenset))
        else value
        for key, value in params.items()
    }


SLOW_QUERY = 1.0  # seconds; slower catalog queries are logged


class Busy(Exception):
    """The catalog could not answer in time (too much going on); try again shortly."""


def _log_slow(sql, waited, ran):
    if waited + ran >= SLOW_QUERY:
        logger.info(
            "Slow catalog query: waited %.1fs for a slot, ran %.1fs: %s",
            waited,
            ran,
            " ".join(sql.split())[:160],
        )


class Store:
    """One catalog file, open read-only in this process."""

    def __init__(self, path, pointer):
        """Open the file."""
        import duckdb

        self.name = pointer["file"]
        self.pointer = pointer
        self.pid = os.getpid()
        # Users' score tables live in memory; with a folder of its own DuckDB can
        # move them to disk when memory runs short instead of failing the query
        self.spill = _spill_folder()
        self._db = duckdb.connect(
            ":memory:",
            config={
                "memory_limit": f"{MEMORY_MB}MB",
                "threads": 2,
                "temp_directory": str(self.spill),
            },
        )
        self._db.execute(f"ATTACH {catalog_build._quote(path)} AS c (READ_ONLY)")
        # Lists go in as JSON text: DuckDB takes a Python list item by item,
        # a hundred times slower for the thousands a taste is made of
        for name, kind in (
            ("strs", "VARCHAR"),
            ("nums", "DOUBLE"),
            ("ints", "INTEGER"),
        ):
            self._db.execute(
                f"""CREATE MACRO {name}(x) AS from_json(x, '["{kind}"]')"""
            )
        title_cols = {
            row[0]
            for row in self._db.execute(
                "SELECT column_name FROM duckdb_columns() WHERE database_name = 'c' AND table_name = 'titles'",
            ).fetchall()
        }
        self.has_danish = "title_da" in title_cols
        self.has_quality = "quality" in title_cols
        self.broken = False  # set when DuckDB says the database must be restarted
        self._local = threading.local()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(QUERY_SLOTS)
        self._alone = threading.Lock()
        self._tables = OrderedDict()  # name -> stamp
        self._fixed = set()  # tables made once for this file, for everyone
        self._building = {}  # table name -> lock held while it is made
        self._found = OrderedDict()  # (user id, mkey) -> Title or None
        self._memo = {}  # small things worked out once for this file
        self.users = {
            row[0] for row in self.rows("SELECT DISTINCT user_id FROM c.visible")
        }

    def __del__(self):
        """Let go of the spill folder too when a newer file replaced this one."""
        self.close()

    def close(self):
        """Close the file."""
        try:
            if getattr(self, "_db", None) is not None:
                self._db.close()
        except Exception:
            logger.debug("Closing the catalog", exc_info=True)
        if getattr(self, "spill", None):
            shutil.rmtree(self.spill, ignore_errors=True)

    def _cursor(self):
        cursor = getattr(self._local, "cursor", None)
        if cursor is None:
            cursor = self._local.cursor = self._db.cursor()
        return cursor

    def _run(self, sql, params, fetch):
        """Run a query in one of the slots; out of memory, once more with the store to itself."""
        import duckdb

        if self.broken:  # another query broke it: get() opens the file afresh
            raise Busy
        params = _params(params)
        asked = time.monotonic()
        if not self._slots.acquire(timeout=SLOT_WAIT):
            _log_slow(sql, time.monotonic() - asked, 0.0)
            raise Busy
        try:
            started = time.monotonic()
            found = self._execute(sql, params, fetch)
            _log_slow(sql, started - asked, time.monotonic() - started)
            return found
        except duckdb.OutOfMemoryException:
            logger.info("Catalog query ran out of memory; trying again alone")
        finally:
            self._slots.release()
        if not self._alone.acquire(timeout=-1 if SLOT_WAIT is None else SLOT_WAIT):
            raise Busy
        held = 0
        try:
            for _slot in range(QUERY_SLOTS):
                if not self._slots.acquire(timeout=SLOT_WAIT):
                    raise Busy
                held += 1
            return self._execute(sql, params, fetch)
        finally:
            for _slot in range(held):
                self._slots.release()
            self._alone.release()

    def _execute(self, sql, params, fetch):
        """Run it, stopped after QUERY_LIMIT seconds when that is set."""
        import duckdb

        cursor = self._cursor()
        timer = None
        if QUERY_LIMIT:
            timer = threading.Timer(QUERY_LIMIT, cursor.interrupt)
            timer.daemon = True
            timer.start()
        if not self.has_danish:  # a file built before the Danish texts
            sql = sql.replace(DANISH_COLUMNS, "'' AS title_da, '' AS overview_da")
        if not self.has_quality:  # a file built before quality was stored
            sql = sql.replace(", t.quality", ", NULL AS quality")
        try:
            result = cursor.execute(sql, params)
            return result.fetchall() if fetch else None
        except duckdb.InterruptException:
            logger.warning(
                "Catalog query stopped after %ss: %s",
                QUERY_LIMIT,
                " ".join(sql.split())[:300],
            )
            raise Busy from None
        except (duckdb.FatalException, duckdb.InternalException) as error:
            # DuckDB can no longer use this database: get() opens the file afresh
            self.broken = True
            logger.exception(
                "Catalog query broke the catalog: %s",
                " ".join(sql.split())[:600],
            )
            raise Busy from error
        finally:
            if timer is not None:
                timer.cancel()

    def rows(self, sql, params=None):
        """All rows of a query, as tuples. A list param is read with strs(), nums() or ints()."""
        return self._run(sql, params, fetch=True)

    def titles(self, where, params=None, suffix=""):
        """Titles (c.titles AS t) matching a condition."""
        sql = f"SELECT {TITLE_COLUMNS} FROM c.titles t WHERE {where} {suffix}"
        return [_as_title(row) for row in self.rows(sql, params)]

    def found(self, user_id, mkey, lookup):
        """A remembered find() answer (looked up when not remembered)."""
        key = (user_id, mkey)
        with self._lock:
            if key in self._found:
                self._found.move_to_end(key)
                return self._found[key]
        value = lookup()
        with self._lock:
            self._found[key] = value
            while len(self._found) > 5000:
                self._found.popitem(last=False)
        return value

    def remember(self, user_id, mkey, value):
        """Keep a find() answer found another way (a batch lookup)."""
        key = (user_id, mkey)
        with self._lock:
            self._found[key] = value
            self._found.move_to_end(key)
            while len(self._found) > 5000:
                self._found.popitem(last=False)

    def table(self, name, stamp, sql, params=None):
        """A table in this process' memory, made by sql unless it is there for stamp.

        For a user's scores: kept for a few users, the least recently used
        dropped.
        """
        with self._lock:
            if self._tables.get(name) == stamp:
                self._tables.move_to_end(name)
                return name
            building = self._building.setdefault(name, threading.Lock())
        # Only requests for this same table wait while it is made
        with building:
            with self._lock:
                if self._tables.get(name) == stamp:
                    self._tables.move_to_end(name)
                    return name
            self._run(f"CREATE OR REPLACE TABLE {name} AS {sql}", params, fetch=False)
            with self._lock:
                self._tables[name] = stamp
                self._tables.move_to_end(name)
                dropped = []
                while len(self._tables) > USER_TABLES:
                    old, _stamp = self._tables.popitem(last=False)
                    dropped.append(old)
            for old in dropped:
                self._run(f"DROP TABLE IF EXISTS {old}", None, fetch=False)
        return name

    def memo(self, name, make):
        """make() worked out once for this file (like the plot shortening)."""
        with self._lock:
            if name in self._memo:
                return self._memo[name]
        value = make()
        with self._lock:
            self._memo[name] = value
        return value

    def has_table(self, name):
        """Whether the catalog file has this table (files made before it was added do not)."""
        tables = self.memo(
            "tables",
            lambda: {
                r[0]
                for r in self.rows(
                    "SELECT table_name FROM information_schema.tables WHERE table_catalog = 'c'"
                )
            },
        )
        return name in tables

    def fixed(self, name, sql, params=None):
        """A table made once for this catalog file and kept while it is open.

        For what is the same for every user and costly to work out per query
        (like which titles are about Christmas).
        """
        with self._lock:
            if name in self._fixed:
                return name
            building = self._building.setdefault(name, threading.Lock())
        with building:
            if name not in self._fixed:
                self._run(
                    f"CREATE OR REPLACE TABLE {name} AS {sql}", params, fetch=False
                )
                self._fixed.add(name)
        return name


_state = {"store": None, "checked": 0.0, "users": {}}
_open_lock = threading.Lock()


def _open(pointer):
    path = _folder() / pointer["file"]
    if (
        not path.exists()
        or (pointer.get("info") or {}).get("schema") != catalog_build.SCHEMA
    ):
        return None
    try:
        return Store(str(path), pointer)
    except Exception:
        logger.exception("Could not open the catalog file %s", path)
        return None


def _check(user):
    """Point this process at the newest file; queue a build when it is behind."""
    from integrations import silo_catalog

    pointer = cache.get(POINTER_KEY)
    current = _state["store"]
    if pointer is None:
        _state["store"] = None
        request_build(urgent=True)
        pointer = cache.get(POINTER_KEY)
        if pointer is None:
            return
    if current is None or current.name != pointer["file"] or current.pid != os.getpid():
        opened = _open(pointer)
        if opened is None:
            request_build(urgent=True)
            pointer = cache.get(POINTER_KEY)
            opened = _open(pointer) if pointer else None
        # Not closed here: a thread may be reading it; it is freed once
        # nothing uses it any more
        _state["store"] = current = opened
        if current is None:
            return
    keys = [silo_catalog.VERSION_KEY]
    if user is not None:
        keys.append(silo_catalog.VISIBLE_VERSION_KEY.format(user_id=user.id))
    found = cache.get_many(keys)
    stale = (found.get(silo_catalog.VERSION_KEY) or 0) != pointer["catalog"]
    if user is not None:
        visible = found.get(keys[1]) or 0
        stale = stale or (
            visible and visible != pointer["visible"].get(str(user.id), 0)
        )
    if stale:
        request_build()
        if _inline():
            _check(None)


def get(user=None):
    """This process' Store of the newest catalog file, or None before the first build."""
    now = time.monotonic()
    user_id = getattr(user, "id", None)
    last = _state["checked"] if user_id is None else _state["users"].get(user_id, 0.0)
    if _inline() or now - last > CHECK_SECONDS or _state["store"] is None:
        with _open_lock:
            _check(user if user_id else None)
            _state["checked"] = now
            if user_id:
                _state["users"][user_id] = now
    store = _state["store"]
    if store is not None and store.broken:
        with _open_lock:
            if _state["store"] is store:
                logger.warning("Opening the catalog again after a fatal DuckDB error")
                _state["store"] = None
                _check(None)
            store = _state["store"]
    if store is not None and store.pid != os.getpid():
        # Forked from a process that had it open: open our own
        with _open_lock:
            _state["store"] = None
            _check(None)
            store = _state["store"]
    return store


def release():
    """Close the file in this process (a job is done; its memory is given back)."""
    with _open_lock:
        store = _state["store"]
        _state["store"] = None
        _state["checked"] = 0.0
        _state["users"].clear()
    if store is not None and store.pid == os.getpid():
        store.close()


def forget():
    """Forget the file and the pointer (tests)."""
    release()
    cache.delete_many([POINTER_KEY, QUEUED_KEY, BUILDING_KEY])
