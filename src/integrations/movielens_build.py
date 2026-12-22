"""Turn the MovieLens 32M files into what the catalog uses (run as a process of its own).

    python movielens_build.py <folder with the csv files> <out.duckdb>

From 32 million ratings by 200,000 people (integrations.movielens):

- each film's nearest films by how people rated them: a truncated SVD of the
  ratings (each rating less that user's mean, so taste and not habit counts;
  divided by the film's count^0.25 so the factors are not only popularity),
  then cosine between the films' factors, damped for films few have rated;
- each film's mean rating and how many rated it;
- the tags people put on it (three people or more), less those that judge
  ("boring") or keep house ("dvd", "imdb top 250");
- for the most watched films, their neighbours by EASE (Steck 2019: a
  closed-form item-to-item model fitted on who watched what, which finds
  what people go on to watch better than factor neighbours do) in place of
  the factor ones; the factors stay for "rated like you";
- what people watched next: films liked one after the other by the same
  person, an hour to two weeks apart (ratings typed in a batch say nothing
  about order and are left out), as a lift against how often each film
  turns up at all, so a sequel after its first part ranks high and a
  blockbuster everyone watches after anything does not.

Only films with a TMDB id are kept; those are the ones Silo can have.
No Django here: numpy, scipy and DuckDB only, and the memory is given back
when the process ends (about 2 GB at the top, for half a minute).
"""

import json
import os
import sys
import time

import duckdb
import numpy as np
from scipy import sparse
from scipy.sparse.linalg import svds

FACTORS = 64
MIN_RATINGS = 20  # a film needs this many ratings to get factors and neighbours
NEIGHBOURS = 60  # kept per film; the catalog keeps those Silo has
DAMP = 30  # a neighbour rated by n people counts n / (n + DAMP)
SPREAD = 2.0  # a rating counts at most this far from the user's mean
WATCHED = 0.5  # a little for having watched it at all
POP_POWER = 0.25
BLOCK = 2048
# Seconds between two ratings for the second to be "next": 83 % of MovieLens' ratings follow the
# one before within a minute (typed in a batch); ten minutes keeps 2,900 films' sequels in order
NEXT_GAP = (10 * 60, 14 * 24 * 60 * 60)
NEXT_AHEAD = 3  # the next few ratings count, not only the very next one (a batch may sit between)
NEXT_LIKED = 3.5  # both films rated at least this
NEXT_MIN = 4  # people who went from one film to the other
NEXT_KEPT = 30  # per film
EASE_FILMS = 10_000  # the most rated films get EASE neighbours (a dense films x films matrix: 400 MB)
EASE_BLOCK = 1_000  # columns of the films x films counts made at a time
EASE_LAMBDA = 500.0  # the ridge (the paper's value for MovieLens 20M)
EASE_LIKED = 3.5  # what someone liked, not all they rated: a film rated 1 is not a reason to watch its kin
TAG_MIN_USERS = 3
TAG_MIN_FILMS = 3
TAGS_KEPT = 10
RATING_MIN = 5  # a mean rating needs this many ratings

# Tags that judge the film or keep house; not what it is about
TAG_STOP = {
    "bad",
    "bad acting",
    "bad movie",
    "boring",
    "overrated",
    "underrated",
    "predictable",
    "stupid",
    "plot holes",
    "too long",
    "long",
    "slow",
    "seen more than once",
    "seen",
    "watched",
    "own",
    "owned",
    "dvd",
    "netflix",
    "imdb top 250",
    "criterion",
    "national film registry",
    "good",
    "great",
    "great movie",
    "good movie",
    "excellent",
    "masterpiece",
    "awesome",
    "must see",
    "favorite",
    "favourite",
    "classic",
    "worst movie ever",
    "waste of time",
    "pointless",
    "disappointing",
    "annoying",
    "weak plot",
    "bad plot",
    "bad script",
    "cliche",
    "cliché",
    "clichéd",
    "cheesy",
    "silly",
    "dumb",
    "terrible",
    "awful",
    "ok",
    "meh",
    "not funny",
    "unfunny",
    "great acting",
    "good acting",
    "great soundtrack",
    "soundtrack",
    "cinematography",
    "visually appealing",
    "beautiful",
    "beautifully filmed",
    "entertaining",
    "interesting",
}
TAG_STOP_PARTS = (
    "oscar",
    "imdb",
    "netflix",
    "dvd",
    "vhs",
    "betamax",
    "blu-ray",
    "bd-r",
    "clv",
    "queue",
    "to see",
    "seen ",
    "watched",
    "owned",
    "afi ",
    "golden globe",
    "bafta",
    "cannes",
    "nominee",
    "award",
    "best picture",
    "rating",
    "r:",
    "pg-13",
    "1001 movies",
    "top 250",
    "netflix",
)


def _tag_ok(tag):
    return (
        2 <= len(tag) <= 40
        and tag not in TAG_STOP
        and not any(part in tag for part in TAG_STOP_PARTS)
        and not tag.isdigit()
    )


def _quote(path):
    return "'" + str(path).replace("'", "''") + "'"


def _load(con, folder):
    con.execute(
        f"""
        CREATE TABLE r AS SELECT userId::INTEGER u, movieId::INTEGER m, rating::FLOAT v, timestamp::BIGINT ts
        FROM read_csv({_quote(os.path.join(folder, "ratings.csv"))}, header = true, auto_detect = false, quote = '"', escape = '"',
                      columns = {{'userId': 'INTEGER', 'movieId': 'INTEGER', 'rating': 'FLOAT', 'timestamp': 'BIGINT'}})
        """,
    )
    con.execute(
        f"""
        CREATE TABLE l AS SELECT movieId::INTEGER m, tmdbId::VARCHAR tmdb
        FROM read_csv({_quote(os.path.join(folder, "links.csv"))}, header = true, auto_detect = false, quote = '"', escape = '"',
                      columns = {{'movieId': 'INTEGER', 'imdbId': 'VARCHAR', 'tmdbId': 'BIGINT'}})
        WHERE tmdbId IS NOT NULL AND tmdbId > 0
        """,
    )
    # A few MovieLens films share a TMDB id; the most rated one stands for it
    con.execute(
        """
        CREATE TABLE counts AS SELECT m, count(*) n, avg(v) mean FROM r GROUP BY m;
        CREATE TABLE films AS
        SELECT l.m, l.tmdb, c.n, c.mean FROM l JOIN counts c USING (m)
        QUALIFY row_number() OVER (PARTITION BY l.tmdb ORDER BY c.n DESC, l.m) = 1;
        """,
    )
    con.execute(
        f"""
        CREATE TABLE g AS
        SELECT movieId::INTEGER m, lower(trim(tag::VARCHAR)) t, count(DISTINCT userId) n
        FROM read_csv({_quote(os.path.join(folder, "tags.csv"))}, header = true, auto_detect = false, quote = '"', escape = '"',
                      columns = {{'userId': 'INTEGER', 'movieId': 'INTEGER', 'tag': 'VARCHAR', 'timestamp': 'BIGINT'}})
        WHERE tag IS NOT NULL
        GROUP BY 1, 2 HAVING count(DISTINCT userId) >= {TAG_MIN_USERS}
        """,
    )


def _next(con):
    """out_next: each film's films watched next, (tmdb, [tmdb], [lift]), best first."""
    low, high = NEXT_GAP
    leads = ", ".join(
        f"lead(m, {k}) OVER w AS m{k}, lead(v, {k}) OVER w AS v{k}, lead(ts, {k}) OVER w AS t{k}"
        for k in range(1, NEXT_AHEAD + 1)
    )
    steps = " UNION ALL ".join(
        f"SELECT m AS a, m{k} AS b FROM s WHERE m{k} IS NOT NULL AND m{k} <> m "
        f"AND t{k} - ts BETWEEN {low} AND {high} AND v >= {NEXT_LIKED} AND v{k} >= {NEXT_LIKED}"
        for k in range(1, NEXT_AHEAD + 1)
    )
    con.execute(
        f"""
        CREATE TABLE steps AS
        WITH s AS (SELECT m, v, ts, {leads} FROM r WINDOW w AS (PARTITION BY u ORDER BY ts, m))
        {steps}
        """,
    )
    con.execute("ALTER TABLE r DROP COLUMN ts")
    con.execute(
        f"""
        CREATE TABLE out_next AS
        WITH pairs AS (SELECT a, b, count(*) n FROM steps GROUP BY a, b),
             outs AS (SELECT a, sum(n) n FROM pairs GROUP BY a),
             ins AS (SELECT b, sum(n) n FROM pairs GROUP BY b),
             total AS (SELECT sum(n) n FROM pairs),
             scored AS (
                SELECT fa.tmdb AS tmdb, fb.tmdb AS nxt,
                       -- lift, shrunk for pairs few people made
                       (p.n * total.n / (o.n * i.n)) * p.n / (p.n + {NEXT_MIN}) AS s
                FROM pairs p JOIN outs o USING (a) JOIN ins i USING (b), total
                JOIN films fa ON fa.m = p.a JOIN films fb ON fb.m = p.b
                WHERE p.n >= {NEXT_MIN} AND fa.tmdb <> fb.tmdb
             )
        SELECT tmdb, list(nxt ORDER BY s DESC) AS nexts, list(s::FLOAT ORDER BY s DESC) AS lifts
        FROM (SELECT * FROM scored QUALIFY row_number() OVER (PARTITION BY tmdb ORDER BY s DESC, nxt) <= {NEXT_KEPT})
        GROUP BY tmdb
        """,
    )
    con.execute("DROP TABLE steps")


def _factors(con):
    """The films' factors (films x FACTORS), the films' MovieLens ids and their counts."""
    rows = con.execute(
        f"""
        WITH kept AS (SELECT m FROM films WHERE n >= {MIN_RATINGS}),
             um AS (SELECT u, avg(v) mu FROM r GROUP BY u)
        SELECT r.u, r.m, (greatest(-{SPREAD}, least({SPREAD}, r.v - um.mu)) + {WATCHED})::FLOAT AS x
        FROM r JOIN kept USING (m) JOIN um USING (u)
        """,
    ).fetchnumpy()
    _, u_idx = np.unique(rows["u"], return_inverse=True)
    films, i_idx = np.unique(rows["m"], return_inverse=True)
    x = rows["x"].astype(np.float32)
    del rows
    counts = np.bincount(i_idx, minlength=len(films)).astype(np.float32)
    x /= counts[i_idx] ** POP_POWER
    matrix = sparse.csr_matrix(
        (x, (u_idx, i_idx)), shape=(int(u_idx.max()) + 1, len(films)), dtype=np.float32
    )
    del x, u_idx, i_idx
    k = min(FACTORS, min(matrix.shape) - 1)
    _, values, vt = svds(matrix, k=k, solver="arpack", random_state=0)
    return (vt.T * np.sqrt(values)).astype(np.float32), films, counts


def _ease(con):
    """{MovieLens id: ([MovieLens ids], [0..1])} the most rated films' EASE neighbours, best first."""
    rows = con.execute(
        f"""
        WITH top AS (SELECT m FROM films WHERE n >= {MIN_RATINGS} ORDER BY n DESC, m LIMIT {EASE_FILMS})
        SELECT r.u, r.m FROM r JOIN top USING (m) WHERE r.v >= {EASE_LIKED}
        """,
    ).fetchnumpy()
    if not len(rows["m"]):
        return {}
    _, u_idx = np.unique(rows["u"], return_inverse=True)
    films, i_idx = np.unique(rows["m"], return_inverse=True)
    del rows
    watched = sparse.csc_matrix(
        (np.ones(len(i_idx), dtype=np.float32), (u_idx, i_idx)),
        shape=(int(u_idx.max()) + 1, len(films)),
    )
    del u_idx, i_idx
    # films x films: how many liked both. Made a slice of columns at a time (the
    # sparse product all at once would hold every pair as indices too)
    gram = np.empty((len(films), len(films)), dtype=np.float32)
    left = watched.T.tocsr()
    for low in range(0, len(films), EASE_BLOCK):
        gram[:, low : low + EASE_BLOCK] = (
            left @ watched[:, low : low + EASE_BLOCK]
        ).toarray()
    del watched, left
    gram[np.diag_indices_from(gram)] += EASE_LAMBDA
    weights = np.linalg.inv(gram)
    del gram
    weights /= -np.diag(weights).copy()
    np.fill_diagonal(weights, 0.0)
    keep = min(NEIGHBOURS, len(films) - 1)
    found = {}
    for row in range(len(films)):
        column = weights[:, row]  # B[i, j]: how much having watched i says about j
        top = np.argpartition(-column, keep)[:keep]
        top = top[np.argsort(-column[top])]
        best = float(column[top[0]]) if keep else 0.0
        if best <= 0:
            continue
        kept = [(int(films[j]), float(column[j]) / best) for j in top if column[j] > 0]
        found[int(films[row])] = ([m for m, _w in kept], [w for _m, w in kept])
    return found


def _neighbours(vectors, counts):
    """Each film's nearest films (positions) and how near (damped cosine), best first."""
    unit = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)
    damp = (counts / (counts + DAMP)).astype(np.float32)
    keep = min(NEIGHBOURS, len(unit) - 1)
    found = np.empty((len(unit), keep), dtype=np.int32)
    nearness = np.empty((len(unit), keep), dtype=np.float32)
    for low in range(0, len(unit), BLOCK):
        sims = unit[low : low + BLOCK] @ unit.T
        sims *= damp
        rows = np.arange(sims.shape[0])
        sims[rows, rows + low] = -np.inf  # not itself
        top = np.argpartition(-sims, keep, axis=1)[:, :keep]
        order = np.argsort(-np.take_along_axis(sims, top, axis=1), axis=1)
        best = np.take_along_axis(top, order, axis=1)
        found[low : low + BLOCK] = best
        nearness[low : low + BLOCK] = np.take_along_axis(sims, best, axis=1)
    return found, nearness, unit


def _write(folder, name, array, fmt):
    np.savetxt(os.path.join(folder, name), array, fmt=fmt, delimiter=",")


def build(folder, out):
    started = time.time()
    if os.path.exists(out):
        os.remove(out)
    # A limit of its own: unset, DuckDB takes up to 80% of the server's memory,
    # which Silo and the site share; what does not fit goes to disk
    spill = os.path.join(os.path.dirname(os.path.abspath(out)), "movielens-spill")
    os.makedirs(spill, exist_ok=True)
    con = duckdb.connect(
        config={"memory_limit": "1536MB", "threads": 2, "temp_directory": spill}
    )
    con.execute("SET preserve_insertion_order = false")
    _load(con, folder)
    _next(con)
    vectors, films, counts = _factors(con)
    nearest, nearness, unit = _neighbours(vectors, counts)
    tmdb_of = dict(con.execute("SELECT m, tmdb FROM films").fetchall())
    ease = {}
    for m, (others, weights) in _ease(con).items():
        pairs = [
            (tmdb_of[o], w)
            for o, w in zip(others, weights, strict=True)
            if o in tmdb_of
        ]
        if m in tmdb_of and pairs:
            ease[tmdb_of[m]] = ([o for o, _w in pairs], [w for _o, w in pairs])
    ids = [tmdb_of[int(m)] for m in films]
    tags = {}
    tag_rows = con.execute(
        f"""
        WITH common AS (SELECT t FROM g GROUP BY t HAVING count(*) >= {TAG_MIN_FILMS})
        SELECT f.tmdb, g.t FROM g JOIN common USING (t) JOIN films f USING (m)
        ORDER BY f.tmdb, g.n DESC, g.t
        """,
    ).fetchall()
    for tmdb, tag in tag_rows:
        kept = tags.setdefault(tmdb, [])
        if len(kept) < TAGS_KEPT and _tag_ok(tag):
            kept.append(tag)
    con.execute(
        f"CREATE TABLE out_films AS SELECT tmdb, mean * 2 AS rating, n::INTEGER AS votes FROM films WHERE n >= {RATING_MIN}",
    )
    # The factors (unit length) and counts go along: newer films are placed among them
    # by their TMDB and Trakt links (integrations.catalog_store). Written out flat and
    # read back: far quicker than handing DuckDB Python lists of this size
    rows, keep = nearest.shape
    dims = unit.shape[1]
    _write(
        folder,
        "ids.csv",
        np.column_stack([np.arange(len(ids)), np.array(ids, dtype=np.int64), counts]),
        "%d",
    )
    _write(
        folder,
        "near.csv",
        np.column_stack(
            [
                np.repeat(np.arange(rows), keep),
                np.tile(np.arange(keep), rows),
                nearest.ravel(),
                nearness.ravel(),
            ],
        ),
        ["%d", "%d", "%d", "%.4f"],
    )
    _write(
        folder,
        "unit.csv",
        np.column_stack(
            [
                np.repeat(np.arange(rows), dims),
                np.tile(np.arange(dims), rows),
                unit.ravel(),
            ]
        ),
        ["%d", "%d", "%.5f"],
    )
    with open(os.path.join(folder, "tags_out.csv"), "w", encoding="utf-8") as handle:
        for tmdb, kept in tags.items():
            handle.writelines(
                f'{tmdb},{pos},"{tag.replace(chr(34), chr(34) * 2)}"\n'
                for pos, tag in enumerate(kept)
            )
    con.execute(
        f"""
        CREATE TABLE ids AS SELECT * FROM read_csv({_quote(os.path.join(folder, "ids.csv"))}, header = false,
            columns = {{'i': 'INTEGER', 'tmdb': 'VARCHAR', 'n': 'INTEGER'}});
        CREATE TABLE out_near AS
        SELECT a.tmdb, list(b.tmdb ORDER BY x.pos) AS neighbours, list(x.s ORDER BY x.pos) AS nearness
        FROM read_csv({_quote(os.path.join(folder, "near.csv"))}, header = false,
            columns = {{'i': 'INTEGER', 'pos': 'INTEGER', 'j': 'INTEGER', 's': 'FLOAT'}}) x
        JOIN ids a ON a.i = x.i JOIN ids b ON b.i = x.j
        GROUP BY a.tmdb;
        CREATE TABLE out_factors AS
        SELECT a.tmdb, list(x.v ORDER BY x.d) AS factors, any_value(a.n) AS n
        FROM read_csv({_quote(os.path.join(folder, "unit.csv"))}, header = false,
            columns = {{'i': 'INTEGER', 'd': 'INTEGER', 'v': 'FLOAT'}}) x
        JOIN ids a ON a.i = x.i
        GROUP BY a.tmdb;
        CREATE TABLE out_tags AS
        SELECT tmdb, list(tag ORDER BY pos) AS tags
        FROM read_csv({_quote(os.path.join(folder, "tags_out.csv"))}, header = false, auto_detect = false,
            quote = '"', escape = '"', columns = {{'tmdb': 'VARCHAR', 'pos': 'INTEGER', 'tag': 'VARCHAR'}})
        GROUP BY tmdb;
        """,
    )
    con.execute(f"ATTACH {_quote(out)} AS o")
    con.execute(
        """
        CREATE TABLE o.films AS
        SELECT f.tmdb, f.rating, f.votes, coalesce(n.neighbours, []) AS neighbours,
               coalesce(n.nearness, []) AS nearness, coalesce(t.tags, []) AS tags
        FROM out_films f LEFT JOIN out_near n USING (tmdb) LEFT JOIN out_tags t USING (tmdb)
        ORDER BY f.tmdb
        """,
    )
    # The most watched films' EASE neighbours, kept beside the factor ones (movielens.USE_EASE picks)
    con.execute(
        "CREATE TABLE o.ease (tmdb VARCHAR, neighbours VARCHAR[], nearness FLOAT[])"
    )
    if ease:
        con.executemany(
            "INSERT INTO o.ease VALUES (?, ?, ?)",
            [
                (tmdb, others, [round(w, 4) for w in weights])
                for tmdb, (others, weights) in ease.items()
            ],
        )
    con.execute(
        "CREATE TABLE o.factors AS SELECT tmdb, factors, n FROM out_factors ORDER BY tmdb"
    )
    con.execute(
        "CREATE TABLE o.next AS SELECT tmdb, nexts, lifts FROM out_next ORDER BY tmdb"
    )
    info = {
        "films": con.execute("SELECT count(*) FROM o.films").fetchone()[0],
        "with_neighbours": len(ids),
        "with_tags": sum(1 for v in tags.values() if v),
        "ratings": con.execute("SELECT count(*) FROM r").fetchone()[0],
        "with_ease": len(ease),
        "with_next": con.execute("SELECT count(*) FROM o.next").fetchone()[0],
        "seconds": round(time.time() - started, 1),
    }
    con.execute("DETACH o")
    con.close()
    return info


if __name__ == "__main__":
    sys.stdout.write(json.dumps(build(sys.argv[1], sys.argv[2])) + "\n")
