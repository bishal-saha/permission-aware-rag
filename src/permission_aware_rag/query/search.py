"""Vector search under row-level security, on one of two paths chosen by the reader's breadth.

Both paths run inside `scoped()`: Postgres returns only chunks whose ACL overlaps the reader's
principals, whatever the SQL says. The path only decides how COMPLETE the top-k is:

- **exact**: take every chunk the reader may see (the GIN index on `acl_principals` finds them;
  the explicit `&&` is there for the planner, in addition to RLS, never instead of it), compute
  every distance, sort. Full recall; cost grows with what the reader can see. Index scans are
  turned off so the HNSW index cannot be used.
- **hnsw**: walk the HNSW index with `hnsw.iterative_scan = relaxed_order`, letting RLS drop what
  the reader may not see, until k rows pass or `hnsw.max_scan_tuples` is reached; re-sort in a
  materialised CTE (relaxed order can return rows slightly out of order). Fast for wide readers;
  for a narrow reader the scan may give up before k, which is why narrow readers go exact.

`auto` estimates breadth from `principal_stats` (an upper bound: overlapping principals are
counted twice) and picks exact at or below `exact_max` chunks. A result with fewer than k hits is
flagged `complete=False`; the API never says how many more exist.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Connection, Engine, text

from permission_aware_rag.db import principals_setting, scoped
from permission_aware_rag.principals import Principal

Path = Literal["exact", "hnsw"]


@dataclass(frozen=True, slots=True)
class Hit:
    source: str
    external_id: str
    title: str
    url: str | None
    ordinal: int
    text: str
    distance: float


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: list[Hit]
    path: Path
    complete: bool  # False when fewer than k chunks came back


_ESTIMATE = text(
    "SELECT LEAST((SELECT chunks FROM parag.chunk_stats WHERE id = 1), "
    "COALESCE(SUM(chunks), 0)) FROM parag.principal_stats WHERE principal = ANY(:p)"
)

_SQL: dict[Path, str] = {
    "exact": """
        WITH candidates AS MATERIALIZED (
          SELECT c.id, c.document_id, c.ordinal, c.text,
                 c.embedding <=> CAST(:q AS vector) AS distance
          FROM parag.chunks c
          WHERE c.embedding IS NOT NULL AND c.acl_principals && CAST(:p AS text[])
        )
        SELECT v.ordinal, v.text, v.distance, d.source, d.external_id, d.title, d.url
        FROM candidates v JOIN parag.documents d ON d.id = v.document_id
        ORDER BY v.distance, v.id LIMIT :k
    """,
    "hnsw": """
        WITH nearest AS MATERIALIZED (
          SELECT c.id, c.document_id, c.ordinal, c.text,
                 c.embedding <=> CAST(:q AS vector) AS distance
          FROM parag.chunks c
          WHERE c.embedding IS NOT NULL
          ORDER BY c.embedding <=> CAST(:q AS vector) LIMIT :k
        )
        SELECT v.ordinal, v.text, v.distance, d.source, d.external_id, d.title, d.url
        FROM nearest v JOIN parag.documents d ON d.id = v.document_id
        ORDER BY v.distance, v.id
    """,
}


def estimate_visible(conn: Connection, principals: Iterable[str]) -> int:
    return int(conn.execute(_ESTIMATE, {"p": sorted(principals)}).scalar_one() or 0)


def _vector_literal(vector: Iterable[float]) -> str:
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


_PIN: dict[Path, str] = {
    # One statement each (one round trip). Transaction-local, like the principals.
    "exact": "SELECT set_config('enable_indexscan', 'off', true)",
    "hnsw": (
        "SELECT set_config('enable_seqscan', 'off', true), "
        "set_config('enable_bitmapscan', 'off', true), "
        "set_config('hnsw.iterative_scan', 'relaxed_order', true), "
        "set_config('hnsw.ef_search', :ef, true), "
        "set_config('hnsw.max_scan_tuples', :mst, true)"
    ),
}


def _pin(conn: Connection, path: Path, ef_search: int, max_scan_tuples: int) -> None:
    conn.execute(text(_PIN[path]), {"ef": str(ef_search), "mst": str(max_scan_tuples)})


def _params(principals: list[str], vector: Iterable[float], k: int) -> dict[str, object]:
    return {"p": principals, "q": _vector_literal(vector), "k": k}


def search(
    engine: Engine,
    principals: Iterable[Principal | str],
    vector: Iterable[float],
    *,
    k: int = 8,
    path: Path | Literal["auto"] = "auto",
    exact_max: int = 5000,
    ef_search: int = 100,
    max_scan_tuples: int = 20_000,
) -> SearchResult:
    """The k chunks nearest to `vector` that the holder of `principals` may read (query engine)."""
    if not 1 <= k <= 100:
        raise ValueError("k must be between 1 and 100")
    held = [p for p in principals_setting(principals).split("\n") if p]
    with scoped(engine, held) as conn:
        chosen: Path = path if path != "auto" else (
            "exact" if estimate_visible(conn, held) <= exact_max else "hnsw"
        )  # fmt: skip
        _pin(conn, chosen, ef_search, max_scan_tuples)
        rows = conn.execute(text(_SQL[chosen]), _params(held, vector, k)).all()
    hits = [
        Hit(r.source, r.external_id, r.title, r.url, r.ordinal, r.text, float(r.distance))
        for r in rows
    ]
    return SearchResult(hits, chosen, complete=len(hits) == k)


def explain(
    engine: Engine, principals: Iterable[str], vector: Iterable[float], path: Path, *, k: int = 8
) -> str:
    """The plan Postgres uses for a path (for tests and the bench)."""
    held = sorted(principals)
    with scoped(engine, held) as conn:
        _pin(conn, path, 100, 20_000)
        rows = conn.execute(text("EXPLAIN (COSTS OFF) " + _SQL[path]), _params(held, vector, k))
        return "\n".join(r[0] for r in rows)
