"""MovieLens 32M: how 200,000 people rated films, for the catalog (GroupLens, University of Minnesota).

Fetched once (about 240 MB zipped, 950 MB unpacked), checked against the
files' known SHA-256 sums, turned into a small file (integrations.movielens_build)
and thrown away again. What the catalog build takes from it
(integrations.catalog_store):

- each film's nearest films by how the same people rated them, taken in
  turn with TMDB's recommendations and Trakt's related titles;
- the mean rating and how many rated it, mixed into a title's quality;
- the tags people gave it ("twist ending", "dogme95"), as terms like TMDB's
  keywords.

Licence: for research and non-commercial use; it is cited here and on the
FAQ (app.faq; F. Maxwell Harper and Joseph A. Konstan. 2015. The MovieLens Datasets:
History and Context. ACM TiiS 5, 4, Article 19).
"""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

VERSION = "ml-32m"
OFFICIAL = "https://files.grouplens.org/datasets/movielens/ml-32m.zip"
# The same files, should GroupLens' server not answer
MIRROR = "https://huggingface.co/datasets/hazemessam/ml-32m/resolve/main/{name}"
FILES = {
    "links.csv": "ef17da7710be76f7d510d5768d1b61826e3af4bf57812b9ca377e4c912123b22",
    "movies.csv": "b37ca1abc7798de741138ed252b62f69f7e37c84b8a8fab1b82d409b4c6c5cc2",
    "ratings.csv": "91159850e41ee59c86231165a688709647e2726cab2e7ba9faf04001bd5261ee",
    "tags.csv": "c52e458a89b9deee410f50813e7a64491fbe92a6f07b5c4b58e64c0b3cc95b89",
}
BUILD_SECONDS = 30 * 60
CHUNK = 1 << 20


def folder():
    path = (
        Path(
            getattr(settings, "CATALOG_DIR", "") or settings.BASE_DIR / "db" / "catalog"
        )
        / "movielens"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


BUILD = 4  # bumped when movielens_build makes more (2: watched next, EASE; 3: more of the first; 4: EASE beside)
# The most rated films' neighbours from EASE in place of the factor ones. Off: the check fell
# (13.3 -> 10.9 % found) the evening they came in, while the co-watch map changed too; tried
# again on its own to tell which did it
USE_EASE = False


def _built():
    return folder() / f"{VERSION}-{BUILD}.duckdb"


def data_file():
    """What the catalog build reads (it may not exist yet): this build's, else the one before until it is made."""
    built = _built()
    if built.exists():
        return built
    older = _older()
    return older[-1] if older else built


def _older():
    """Earlier builds of this version, oldest first."""
    return sorted(
        (
            p
            for p in folder().glob(f"{VERSION}*.duckdb")
            if p != _built() and ".part" not in p.name
        ),
        key=lambda p: p.stat().st_mtime,
    )


def info_file():
    return folder() / f"{VERSION}.json"


def status():
    """For the health page: what was made and when, or None."""
    try:
        return json.loads(info_file().read_text())
    except (OSError, ValueError):
        return None


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _get(url, target):
    """Stream url to target (normal certificate checks)."""
    with requests.get(url, stream=True, timeout=(20, 120)) as response:
        response.raise_for_status()
        with open(target, "wb") as out:
            out.writelines(response.iter_content(CHUNK))


def _from_official(work):
    archive = work / "ml-32m.zip"
    _get(OFFICIAL, archive)
    with zipfile.ZipFile(archive) as zipped:
        for name in FILES:
            with (
                zipped.open(f"ml-32m/{name}") as source,
                open(work / name, "wb") as out,
            ):
                shutil.copyfileobj(source, out, CHUNK)
    archive.unlink()


def _from_mirror(work):
    for name in FILES:
        _get(MIRROR.format(name=name), work / name)


def fetch(work):
    """Put the four files in work, checked; where from."""
    tries = (("grouplens", _from_official), ("mirror", _from_mirror))
    for source, how in tries:
        try:
            how(work)
        except (
            requests.RequestException,
            OSError,
            zipfile.BadZipFile,
            KeyError,
        ) as error:
            logger.warning("MovieLens from %s failed: %s", source, error)
            continue
        wrong = [
            name for name, digest in FILES.items() if _sha256(work / name) != digest
        ]
        if not wrong:
            return source
        logger.error(
            "MovieLens from %s: wrong checksum for %s", source, ", ".join(wrong)
        )
    msg = "MovieLens could not be fetched"
    raise RuntimeError(msg)


def ensure(force=False):
    """Fetch and build when there is no file for this version yet; a summary."""
    from integrations import movielens_build

    if _built().exists() and not force:
        return {"skipped": "already built", **(status() or {})}
    work = folder() / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        source = fetch(work)
        part = folder() / f"{VERSION}.part.duckdb"
        command = [sys.executable, movielens_build.__file__, str(work), str(part)]
        if Path("/usr/bin/nice").exists() or Path("/bin/nice").exists():
            command = ["nice", "-n", "15", *command]
        done = subprocess.run(  # noqa: S603 - our own script
            command,
            capture_output=True,
            text=True,
            timeout=BUILD_SECONDS,
            check=False,
            env={**os.environ, "OPENBLAS_NUM_THREADS": "2", "OMP_NUM_THREADS": "2"},
        )
        if done.returncode:
            logger.error("MovieLens build failed: %s", done.stderr[-2000:])
            return {"failed": done.stderr[-300:]}
        info = json.loads(done.stdout.strip().splitlines()[-1])
        part.replace(_built())
        for older in _older():
            older.unlink(missing_ok=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    from datetime import UTC, datetime

    info |= {"source": source, "version": VERSION, "at": datetime.now(UTC).isoformat()}
    info_file().write_text(json.dumps(info))
    from integrations import catalog_store

    catalog_store.request_build()
    return info


def films():
    """{TMDB id: (rating out of 10, ratings, [neighbour TMDB ids], [nearness], [tags])}; empty before the first build."""
    path = data_file()
    if not path.exists():
        return {}
    import duckdb

    with duckdb.connect(str(path), read_only=True) as con:
        rows = con.execute(
            "SELECT tmdb, rating, votes, neighbours, nearness, tags FROM films"
        ).fetchall()
        found = {row[0]: row[1:] for row in rows}
        has_ease = con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'ease'"
        ).fetchone()[0]
        if USE_EASE and has_ease:
            for tmdb, neighbours, nearness in con.execute(
                "SELECT tmdb, neighbours, nearness FROM ease"
            ).fetchall():
                if tmdb in found and neighbours:
                    rating, votes, _n, _s, tags = found[tmdb]
                    found[tmdb] = (rating, votes, neighbours, nearness, tags)
    return found


def watched_next():
    """{TMDB id: [(TMDB id, lift)]} the films people watched next, best first; empty before build 2."""
    path = data_file()
    if not path.exists():
        return {}
    import duckdb

    with duckdb.connect(str(path), read_only=True) as con:
        if not con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'next'"
        ).fetchone()[0]:
            return {}
        rows = con.execute("SELECT tmdb, nexts, lifts FROM next").fetchall()
    return {tmdb: list(zip(nexts, lifts, strict=False)) for tmdb, nexts, lifts in rows}


def factors():
    """(TMDB ids, their unit-length factors, how damped each is as a neighbour); None before the first build."""
    path = data_file()
    if not path.exists():
        return None
    import duckdb
    import numpy as np

    from integrations import movielens_build

    with duckdb.connect(str(path), read_only=True) as con:
        found = con.execute(
            "SELECT tmdb, factors, n FROM factors ORDER BY tmdb"
        ).fetchnumpy()
    if not len(found["tmdb"]):
        return None
    unit = np.stack(found["factors"]).astype(np.float32)
    counts = found["n"].astype(np.float32)
    return list(found["tmdb"]), unit, counts / (counts + movielens_build.DAMP)
