"""Turn every title's plot into a vector, in a process of its own.

``python plot_build.py MODEL TEXTS WORK OUT SECONDS [MAX_CHARS [LOCAL]]``

- MODEL: the Cloudflare Workers AI embedding model (``@cf/baai/bge-m3``);
  the account and token come from WORKER_ID and WORKER_API;
- TEXTS: ndjson of {"c": content id, "h": hash of the text, "t": text};
- WORK: this script's own DuckDB file: the full vectors made so far, kept
  between runs, so a run cut short goes on where it stopped and a title is
  only sent again when its text changes;
- OUT: the file the catalog build reads: one short vector per title;
- SECONDS: stop asking after this long (what is done is kept);
- LOCAL: a folder with the same model's files (integrations/local_embed):
  the texts are then worked out here instead of at Cloudflare. Used for a
  small backlog while Cloudflare's allowance is used up; it is slow (a few
  seconds a plot), but it costs no allowance.

The model runs at Cloudflare, so this process only waits on the network. A
run also stops when Cloudflare says the day's allowance is used up; the next
run goes on from there. Vectors are shortened from 1024 to 128 numbers
(PCA, fitted on the titles themselves), which keeps nearly all of what tells
plots apart and makes scoring every title eight times cheaper. Prints one
JSON line.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np

API = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}"
BATCH = 50  # texts per request
PARALLEL = 4  # requests at a time
TRIES = 4
SAVE_EVERY = 400
DIMS = 128
FULL = 1024
STORED = (
    np.float16
)  # the full vectors on disk: half the room, no loss that matters here
REFIT_GROWTH = 1.25  # refit the shortening when the titles grew by a quarter
CHUNK = 5_000
# Enough for a full-catalog rebuild where every title's text changed at once;
# a smaller limit can run out of memory on large catalogs
MEMORY = {"memory_limit": "1GB", "threads": 1, "preserve_insertion_order": False}


STOP_TEXT = {"text": ""}  # Cloudflare's own words when it said no, for the health page


class OutOfAllowance(Exception):
    """Cloudflare will take no more today."""


def _connect(path):
    import duckdb

    return duckdb.connect(path, config=MEMORY)


def _todo(con, texts):
    con.execute(
        "CREATE TEMP TABLE incoming AS SELECT * FROM read_json(?, format = 'newline_delimited', "
        "columns = {'c': 'VARCHAR', 'h': 'VARCHAR', 't': 'VARCHAR'})",
        [texts],
    )
    gone = con.execute(
        "DELETE FROM raw WHERE content_id NOT IN (SELECT c FROM incoming)"
    ).fetchone()[0]
    rows = con.execute(
        """
        SELECT i.c, i.h, i.t FROM incoming i LEFT JOIN raw r ON r.content_id = i.c
        WHERE r.content_id IS NULL OR r.hash <> i.h
        """,
    ).fetchall()
    con.execute("DROP TABLE incoming")
    # Like lengths together: a batch is as slow as its longest text
    rows.sort(key=lambda row: len(row[2]))
    return rows, gone


def _progress(out, **values):
    """A small note the site reads while a run goes on."""
    path = os.path.join(os.path.dirname(os.path.abspath(out)), "progress.json")
    with open(f"{path}.part", "w", encoding="utf-8") as handle:
        json.dump({**values, "updated": time.time()}, handle)
    os.replace(f"{path}.part", path)


GATEWAY = {"name": os.environ.get("WORKER_GATEWAY", "default").strip()}
if GATEWAY["name"].lower() in {"", "off", "none", "false"}:
    GATEWAY["name"] = ""


def _post(url, token, texts):
    body = json.dumps({"text": texts, "truncate_inputs": True}).encode()
    for attempt in range(TRIES):
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if GATEWAY["name"]:
            # Through AI Gateway (integrations.workers_ai); straight to Workers AI if it refuses
            headers["cf-aig-gateway-id"] = GATEWAY["name"]
            headers["cf-aig-metadata"] = json.dumps({"feature": "plots"})
            headers["cf-aig-collect-log-payload"] = (
                "false"  # thousands of plots, no need to keep them
            )
        request = urllib.request.Request(url, data=body, headers=headers)  # noqa: S310 - a fixed https address
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                found = json.load(response)
            data = (found.get("result") or {}).get("data")
            if not found.get("success", True) or not data or len(data) != len(texts):
                msg = f"unexpected answer: {str(found)[:300]}"
                raise ValueError(msg)
            return np.asarray(data, dtype=np.float32)
        except urllib.error.HTTPError as error:
            text = error.read().decode(errors="replace")[:500]
            if "4006" in text or "allocation" in text.lower():
                print(  # noqa: T201
                    f"Cloudflare refused ({error.code}): {text[:300]}",
                    flush=True,
                    file=sys.stderr,
                )
                raise OutOfAllowance(text) from error
            if GATEWAY["name"] and error.code in {400, 401, 403, 404, 424}:
                print(  # noqa: T201
                    f"gateway {GATEWAY['name']} refused ({error.code}: {text[:200]}); going direct",
                    flush=True,
                )
                GATEWAY["name"] = ""
                continue
            if (error.code < 500 and error.code != 429) or attempt == TRIES - 1:
                msg = f"Cloudflare {error.code}: {text}"
                raise RuntimeError(msg) from error
        except (urllib.error.URLError, TimeoutError):
            if attempt == TRIES - 1:
                raise
        time.sleep(2 ** (attempt + 1))
    return None


def _embed_here(con, folder, rows, deadline, out=None):
    """Work the rows' vectors out on this server; (vectors saved, why it stopped, characters)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import local_embed

    encoder = local_embed.Encoder(folder)
    done = chars = 0
    pending = []
    for content_id, text_hash, text in rows:
        if time.monotonic() > deadline:
            break
        vector = encoder.encode_one(text)
        pending.append((content_id, text_hash, vector.astype(STORED).tobytes()))
        chars += len(text)
        if len(pending) >= SAVE_EVERY // 8:
            con.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", pending)
            done += len(pending)
            pending = []
            if out:
                _progress(out, embedded=done, todo=len(rows), here=True)
    if pending:
        con.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", pending)
        done += len(pending)
    return done, None, chars


def _embed(con, model, rows, deadline, out=None, max_chars=float("inf")):
    """Send the rows' texts; (vectors saved, why it stopped early or None, characters sent)."""
    url = API.format(account=os.environ["WORKER_ID"], model=model)
    token = os.environ["WORKER_API"]
    started = time.time()
    done = 0
    chars = 0
    stop = None
    pending = []
    batches = [rows[i : i + BATCH] for i in range(0, len(rows), BATCH)]
    with ThreadPoolExecutor(PARALLEL) as pool:
        for start in range(0, len(batches), PARALLEL):
            if time.monotonic() > deadline:
                break
            if chars >= max_chars:
                stop = "budget"  # the share of today's allowance this run may use
                break
            group = batches[start : start + PARALLEL]
            chars += sum(len(text) for batch in group for _c, _h, text in batch)
            futures = [
                pool.submit(_post, url, token, [text for _c, _h, text in batch])
                for batch in group
            ]
            for batch, future in zip(group, futures, strict=True):
                try:
                    vectors = future.result()
                except OutOfAllowance as refused:
                    stop = "allowance"
                    STOP_TEXT["text"] = str(refused)[:300]
                    continue
                vectors /= np.maximum(
                    np.linalg.norm(vectors, axis=1, keepdims=True), 1e-6
                )
                pending += [
                    (c, h, v.astype(STORED).tobytes())
                    for (c, h, _t), v in zip(batch, vectors, strict=True)
                ]
            if pending and (len(pending) >= SAVE_EVERY or stop):
                con.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", pending)
                done += len(pending)
                pending = []
                if out:
                    _progress(
                        out, embedded=done, todo=len(rows), started=started, chars=chars
                    )
            if stop:
                break
    if pending:
        con.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", pending)
        done += len(pending)
    return done, stop, chars


def _chunks(con):
    """All stored vectors, a chunk at a time, read in one pass (no sort, no OFFSET rescans)."""
    cursor = con.execute("SELECT content_id, v FROM raw")
    while True:
        found = cursor.fetchmany(CHUNK)
        if not found:
            return
        ids = [row[0] for row in found]
        matrix = (
            np.frombuffer(b"".join(row[1] for row in found), dtype=STORED)
            .reshape(len(ids), FULL)
            .astype(np.float32)
        )
        yield ids, matrix


def _fit(con):
    """Mean and the 128 strongest directions of all vectors."""
    count = 0
    total = np.zeros(FULL, dtype=np.float64)
    square = np.zeros((FULL, FULL), dtype=np.float64)
    for _ids, matrix in _chunks(con):
        m = matrix.astype(np.float64)
        count += len(m)
        total += m.sum(0)
        square += m.T @ m
    mean = total / count
    covariance = square / count - np.outer(mean, mean)
    _values, vectors = np.linalg.eigh(covariance)
    components = vectors[:, ::-1][:, :DIMS].astype(np.float32)
    con.execute("DELETE FROM pca")
    con.execute(
        "INSERT INTO pca VALUES (?, ?, ?)",
        [count, mean.astype(np.float32).tobytes(), components.tobytes()],
    )
    return count


def _publish(con, out):
    import duckdb

    fitted, mean, components = con.execute(
        "SELECT fitted, mean, components FROM pca"
    ).fetchone()
    mean = np.frombuffer(mean, dtype=np.float32)
    components = np.frombuffer(components, dtype=np.float32).reshape(FULL, DIMS)
    partial = f"{out}.part"
    for leftover in (partial, f"{partial}.wal"):
        if os.path.exists(leftover):
            os.remove(leftover)
    target = duckdb.connect(partial, config=MEMORY)
    try:
        columns = ", ".join(f"c{i}" for i in range(DIMS))
        target.execute(f"CREATE TABLE plots (content_id VARCHAR, v FLOAT[{DIMS}])")
        count = 0
        for ids, matrix in _chunks(con):
            short = (matrix - mean) @ components
            short /= np.maximum(np.linalg.norm(short, axis=1, keepdims=True), 1e-6)
            data = {  # noqa: F841 - read by DuckDB SQL below
                "content_id": np.array(ids, dtype=object),
                **{f"c{i}": short[:, i] for i in range(DIMS)},
            }
            target.execute(
                f"INSERT INTO plots SELECT content_id, [{columns}]::FLOAT[{DIMS}] FROM data"
            )
            count += len(ids)
        # The shortening itself, so a search can be shortened the same way
        target.execute(
            "CREATE TABLE shorten (fitted INTEGER, mean BLOB, components BLOB)"
        )
        target.execute(
            "INSERT INTO shorten VALUES (?, ?, ?)",
            [fitted, mean.tobytes(), components.tobytes()],
        )
        target.execute("CHECKPOINT")
    finally:
        target.close()
    os.replace(partial, out)
    return count, fitted


def _published_count(out):
    """Titles in the published file; None when it is missing or not a whole publish."""
    import duckdb

    if not _has_shorten(out):
        return None
    con = duckdb.connect(out, read_only=True)
    try:
        return con.execute("SELECT count(*) FROM plots").fetchone()[0]
    finally:
        con.close()


def _has_shorten(out):
    import duckdb

    if not os.path.exists(out):
        return False
    try:
        con = duckdb.connect(out, read_only=True)
    except duckdb.Error:
        return False
    try:
        return bool(
            con.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'shorten'"
            ).fetchone()[0]
        )
    finally:
        con.close()


def _same_model(con, model):
    """Start over when the model changed: old vectors don't mix with new ones."""
    con.execute("CREATE TABLE IF NOT EXISTS meta (model VARCHAR)")
    found = con.execute("SELECT model FROM meta").fetchone()
    if found and found[0] == model:
        return
    con.execute("DROP TABLE IF EXISTS raw")
    con.execute("DROP TABLE IF EXISTS pca")
    con.execute("DELETE FROM meta")
    con.execute("INSERT INTO meta VALUES (?)", [model])


def run(model, texts, work, out, seconds, max_chars=float("inf"), local=None):
    """Embed what is new or changed, then write OUT; return what was done."""
    started = time.monotonic()
    deadline = started + seconds
    con = _connect(work)
    try:
        _same_model(con, model)
        con.execute(
            "CREATE TABLE IF NOT EXISTS raw (content_id VARCHAR PRIMARY KEY, hash VARCHAR, v BLOB)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS pca (fitted INTEGER, mean BLOB, components BLOB)"
        )
        # Set while vectors have changed that the published file does not have yet,
        # so a run that breaks off before publishing leaves the next one to do it
        con.execute("CREATE TABLE IF NOT EXISTS owed (since DOUBLE)")
        rows, gone = _todo(con, texts)
        if out:
            _progress(
                out,
                embedded=0,
                todo=len(rows),
                started=time.time(),
                stored=con.execute("SELECT count(*) FROM raw").fetchone()[0],
            )
        if not rows:
            done, stop, chars = 0, None, 0
        elif local:
            done, stop, chars = _embed_here(con, local, rows, deadline, out)
        else:
            done, stop, chars = _embed(con, model, rows, deadline, out, max_chars)
        con.execute("CHECKPOINT")
        stored = con.execute("SELECT count(*) FROM raw").fetchone()[0]
        fitted = (con.execute("SELECT max(fitted) FROM pca").fetchone() or [None])[0]
        refit = stored and (not fitted or stored > fitted * REFIT_GROWTH)
        if refit:
            _fit(con)
        if done or gone or refit:
            con.execute("DELETE FROM owed")
            con.execute("INSERT INTO owed VALUES (?)", [time.time()])
            con.execute("CHECKPOINT")
        owed = con.execute("SELECT count(*) FROM owed").fetchone()[0]
        published = 0
        if stored and (owed or _published_count(out) != stored):
            published, _fitted = _publish(con, out)
            con.execute("DELETE FROM owed")
        return {
            "embedded": done,
            "waiting": len(rows) - done,
            "gone": gone,
            "stored": stored,
            "published": published,
            "refit": bool(refit),
            "stopped": stop,
            "stop_text": STOP_TEXT["text"],
            "chars": chars,
            "here": bool(local),
            "seconds": round(time.monotonic() - started, 1),
        }
    finally:
        con.close()


if __name__ == "__main__":
    limit = float(sys.argv[6]) if len(sys.argv) > 6 else float("inf")
    here = sys.argv[7] if len(sys.argv) > 7 else None
    result = run(
        sys.argv[1],
        sys.argv[2],
        sys.argv[3],
        sys.argv[4],
        float(sys.argv[5]),
        limit,
        here,
    )
    sys.stdout.write(json.dumps(result) + "\n")
