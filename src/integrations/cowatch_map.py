"""Every title placed by who watches it alongside what, worked out every few hours.

Usage: cowatch_map.py CATALOG OUT [DIMS]

- CATALOG: the current catalog file (its links: TMDB's recommendations,
  Trakt's related titles and MovieLens' neighbours, best first);
- OUT: the file to write, table cowatch(mkey, v FLOAT[DIMS]);
- DIMS: the length of each title's vector (default 64).

The links make one graph of films and series: a title linked to many of the
titles another is linked to is watched by the same people. The graph's
strongest directions (a truncated SVD of its normalised adjacency, as in a
spectral embedding) give each title a short vector, so "watched like you"
works for every title with a few links: series, films MovieLens never had
(it stops in 2023) and the little-known ones. discover.SCORES_SQL uses it
where a title has no MovieLens factors.

Run with nice: a minute or two of CPU and a few hundred MB, given back when
the process ends. Prints one JSON line.
"""

import json
import os
import sys
import time

import duckdb
import numpy as np

DIMS = 64
MIN_LINKS = 3  # a title needs this many links (either way) to be placed
POS_DECAY = (
    0.12  # a link further down a list counts less: 1 / (1 + POS_DECAY * (pos - 1))
)
BACK = 0.5  # a link counts back half (B in A's list says less about A than about B)


def run(catalog, out, dims=DIMS):
    import scipy.sparse as sp
    from scipy.sparse.linalg import svds

    started = time.time()
    con = duckdb.connect(
        catalog, read_only=True, config={"memory_limit": "1GB", "threads": 2}
    )
    try:
        keys = dict(con.execute("SELECT idx, mkey FROM titles").fetchall())
        links = con.execute("SELECT src, dst, pos FROM links").fetchnumpy()
    finally:
        con.close()
    if not keys or not len(links["src"]):
        return {"titles": 0, "seconds": 0}
    size = max(keys) + 1
    src = links["src"].astype(np.int64)
    dst = links["dst"].astype(np.int64)
    weight = (1.0 / (1.0 + POS_DECAY * (links["pos"].astype(np.float32) - 1))).astype(
        np.float32
    )
    del links
    forward = sp.coo_matrix(
        (weight, (src, dst)), shape=(size, size), dtype=np.float32
    ).tocsr()
    adjacency = (forward + BACK * forward.T).tocsr()
    del forward, src, dst, weight
    degree = np.diff(adjacency.indptr)
    placed = np.flatnonzero(degree >= MIN_LINKS)
    if len(placed) < 4:
        return {"titles": 0, "seconds": round(time.time() - started, 1)}
    k = min(
        dims, len(placed) - 3
    )  # a small catalog has fewer directions; the rest are left at 0
    adjacency = adjacency[placed][:, placed]
    strength = np.asarray(adjacency.sum(axis=1)).ravel()
    scale = sp.diags((1.0 / np.sqrt(np.maximum(strength, 1e-9))).astype(np.float32))
    normalised = (scale @ adjacency @ scale).astype(np.float32)
    del adjacency
    # The strongest directions: each a "crowd" of titles watched together
    u, s, _vt = svds(normalised, k=k, random_state=0)
    order = np.argsort(-s)
    vectors = np.zeros((len(placed), dims), dtype=np.float32)
    vectors[:, :k] = u[:, order] * np.maximum(
        s[order], 0
    )  # weak directions (noise) count little
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)
    partial = f"{out}.part"
    if os.path.exists(partial):
        os.remove(partial)
    target = duckdb.connect(partial, config={"memory_limit": "512MB", "threads": 1})
    try:
        target.execute(f"CREATE TABLE cowatch (mkey VARCHAR, v FLOAT[{dims}])")
        names = np.asarray([keys.get(int(i), "") for i in placed], dtype=object)
        for start in range(0, len(placed), 20_000):
            part = vectors[start : start + 20_000]
            block = {
                "mkey": names[start : start + 20_000],
                **{f"v{d}": part[:, d].copy() for d in range(dims)},
            }
            target.register("block", block)
            columns = ", ".join(f"v{d}" for d in range(dims))
            target.execute(
                f"INSERT INTO cowatch SELECT mkey, [{columns}]::FLOAT[{dims}] FROM block WHERE mkey <> ''"
            )
            target.unregister("block")
    finally:
        target.close()
    os.replace(partial, out)
    return {
        "titles": len(placed),
        "dims": dims,
        "seconds": round(time.time() - started, 1),
    }


if __name__ == "__main__":
    found = run(
        sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else DIMS
    )
    print(json.dumps(found))  # noqa: T201
