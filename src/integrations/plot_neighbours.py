"""Each title's nearest titles by plot, worked out once a night.

Usage: plot_neighbours.py PLOTS OUT [KEEP]

- PLOTS: the plot vectors file (integrations.plot_build: plots(content_id, v));
- OUT: the file to write, table neighbours(content_id, other_id, a);
- KEEP: how many neighbours each title keeps (default 100).

Title pages ("Mere af denne slags", discover.ALIKE_SQL) then read a short
ready list instead of comparing the title with every plot on each visit.
Every title is compared with every other in blocks of BLOCK rows, so the
memory stays near BLOCK x titles x 4 bytes. Run with nice: it uses the CPU
for a few minutes. Prints one JSON line.
"""

import json
import os
import sys
import time

import duckdb
import numpy as np

BLOCK = 512
KEEP = 100


def run(plots, out, keep=KEEP):
    started = time.time()
    con = duckdb.connect(
        plots, read_only=True, config={"memory_limit": "512MB", "threads": 1}
    )
    try:
        rows = con.execute(
            "SELECT content_id, v FROM plots ORDER BY content_id"
        ).fetchall()
    finally:
        con.close()
    ids = [r[0] for r in rows]
    if len(ids) < 2:
        return {"titles": len(ids), "seconds": 0}
    vectors = np.asarray([r[1] for r in rows], dtype=np.float32)
    del rows
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-6)
    keep = min(keep, len(ids) - 1)
    near = np.empty((len(ids), keep), dtype=np.int32)
    alike = np.empty((len(ids), keep), dtype=np.float32)
    for start in range(0, len(ids), BLOCK):
        scores = vectors[start : start + BLOCK] @ vectors.T
        for row in range(scores.shape[0]):
            scores[row, start + row] = -2.0  # not itself
        top = np.argpartition(-scores, keep, axis=1)[:, :keep]
        picked = np.take_along_axis(scores, top, axis=1)
        order = np.argsort(-picked, axis=1)
        near[start : start + BLOCK] = np.take_along_axis(top, order, axis=1)
        alike[start : start + BLOCK] = np.take_along_axis(picked, order, axis=1)
    partial = f"{out}.part"
    if os.path.exists(partial):
        os.remove(partial)
    target = duckdb.connect(partial, config={"memory_limit": "512MB", "threads": 1})
    try:
        target.execute(
            "CREATE TABLE neighbours (content_id VARCHAR, other_id VARCHAR, a FLOAT)"
        )
        names = np.asarray(ids, dtype=object)
        for start in range(0, len(ids), 20_000):
            stop = min(start + 20_000, len(ids))
            block = {
                "content_id": np.repeat(names[start:stop], keep),
                "other_id": names[near[start:stop].ravel()],
                "a": alike[start:stop].ravel(),
            }
            target.register("block", block)
            target.execute(
                "INSERT INTO neighbours SELECT content_id, other_id, a FROM block"
            )
            target.unregister("block")
    finally:
        target.close()
    os.replace(partial, out)
    return {
        "titles": len(ids),
        "keep": keep,
        "seconds": round(time.time() - started, 1),
    }


if __name__ == "__main__":
    found = run(
        sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else KEEP
    )
    print(json.dumps(found))  # noqa: T201
