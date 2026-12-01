"""Recall under row-level security, by reader breadth, on both query paths.

    uv run python bench/recall_by_breadth.py [--chunks 100000] [--queries 50] [--k 10]

A reader's BREADTH is the share of the corpus they may read. RLS makes every result correct
whatever the breadth; breadth decides whether it is COMPLETE. This bench builds a synthetic corpus
in which a group `group:bench:b<level>` can read exactly that share of the documents (levels are
nested: whoever reads 1 % also reads 0.1 %), then for each level runs the same queries on:

- the exact path (filter by ACL, sort every visible chunk by distance): the ground truth;
- the HNSW path (iterative scan, `relaxed_order`), measured against it: recall@k, how often it
  fills k, latency.

It also records which path `auto` picks at each level. Vectors are random points around clusters,
not real text embeddings: the numbers show how filtering behaves, not how good a model is.

Needs an empty database (or --allow-other-data): it writes source `bench` through the ingest role
and removes it afterwards unless --keep.
"""

import argparse
import json
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from sqlalchemy import Engine, create_engine, insert, text

from permission_aware_rag.config import Settings
from permission_aware_rag.demo import vouch_for_demo
from permission_aware_rag.doctor import make_query_engine
from permission_aware_rag.identity.graph import add_source
from permission_aware_rag.ingest.embed import refresh_principal_stats
from permission_aware_rag.query.search import search
from permission_aware_rag.store.tables import EMBEDDING_DIM, documents

SOURCE = "bench"
LEVELS = (0.001, 0.01, 0.05, 0.1, 0.5, 1.0)


@dataclass(frozen=True)
class LevelResult:
    level: float
    visible_chunks: int
    queries: int
    k: int
    recall_mean: float
    recall_min: float
    fill_mean: float  # HNSW hits / k
    short_share: float  # share of HNSW results with fewer than k hits
    exact_p50_ms: float
    exact_p95_ms: float
    hnsw_p50_ms: float
    hnsw_p95_ms: float
    auto_path: str


def group(level: float) -> str:
    return f"group:{SOURCE}:b{level:g}"


def _unit(rows: np.ndarray) -> np.ndarray:
    unit: np.ndarray = rows / np.linalg.norm(rows, axis=1, keepdims=True)
    return unit


def build_corpus(
    ingest: Engine, *, chunks: int, levels: tuple[float, ...], clusters: int, seed: int
) -> np.ndarray:
    """Write the corpus; return the cluster centres (queries are drawn around them)."""
    rng = np.random.default_rng(seed)
    centres = _unit(rng.normal(size=(clusters, EMBEDDING_DIM)))
    per_doc = 10
    n_docs = max(1, chunks // per_doc)
    # Exact breadth: document i gets share rank/n_docs, so level L covers floor(L * n_docs) docs.
    shares = rng.permutation(n_docs) / n_docs
    with ingest.begin() as conn:
        add_source(conn, SOURCE)
        # No sync will ever vouch for the bench's source: vouch once, for as long as it runs.
        vouch_for_demo(conn, SOURCE)
        rows = [
            {
                "source": SOURCE,
                "external_id": f"d{i}",
                "title": f"Bench document {i}",
                "acl_principals": [group(lv) for lv in levels if shares[i] < lv],
            }
            for i in range(n_docs)
        ]
        ids = (
            conn.execute(
                insert(documents).returning(documents.c.id, sort_by_parameter_order=True), rows
            )
            .scalars()
            .all()
        )
    for start in range(0, n_docs, 500):  # one transaction per 500 documents
        batch = ids[start : start + 500]
        picks = rng.integers(0, clusters, size=len(batch) * per_doc)
        vectors = _unit(centres[picks] + rng.normal(scale=0.08, size=(len(picks), EMBEDDING_DIM)))
        # COPY is refused on tables with row-level security, so: one INSERT … SELECT FROM unnest.
        with ingest.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO parag.chunks (document_id, ordinal, text, acl_principals, "
                    "embedding) SELECT d, o, 'chunk ' || o, '{}', CAST(e AS vector) "
                    "FROM unnest(CAST(:d AS bigint[]), CAST(:o AS integer[]), "
                    "CAST(:e AS text[])) AS t(d, o, e)"
                ),
                {
                    "d": [batch[j // per_doc] for j in range(len(vectors))],
                    "o": [j % per_doc for j in range(len(vectors))],
                    "e": ["[" + ",".join(f"{v:.6f}" for v in vec) + "]" for vec in vectors],
                },
            )
    with ingest.begin() as conn:
        refresh_principal_stats(conn)
    return centres


def cleanup(ingest: Engine) -> None:
    with ingest.begin() as conn:
        conn.execute(text("DELETE FROM parag.documents WHERE source = :s"), {"s": SOURCE})
        conn.execute(text("DELETE FROM parag.sources WHERE name = :s"), {"s": SOURCE})
        refresh_principal_stats(conn)


def _pct(values: list[float], q: float) -> float:
    return round(float(np.percentile(values, q)), 2)


def measure(
    ingest: Engine,
    query: Engine,
    centres: np.ndarray,
    *,
    levels: tuple[float, ...],
    queries: int,
    k: int,
    seed: int,
    exact_max: int = 5000,
) -> list[LevelResult]:
    rng = np.random.default_rng(seed + 1)
    picks = rng.integers(0, len(centres), size=queries)
    qs = _unit(centres[picks] + rng.normal(scale=0.08, size=(queries, EMBEDDING_DIM)))
    results = []
    for level in levels:
        held = [group(level)]
        with ingest.connect() as conn:  # the true breadth, for the table only
            visible = int(
                conn.execute(
                    text("SELECT count(*) FROM parag.chunks WHERE :p = ANY(acl_principals)"),
                    {"p": group(level)},
                ).scalar_one()
            )
        search(query, held, qs[0].tolist(), k=k, path="exact")  # warm both paths
        search(query, held, qs[0].tolist(), k=k, path="hnsw")
        recalls, fills, shorts, t_exact, t_hnsw = [], [], 0, [], []
        for q in qs:
            vec = q.tolist()
            started = time.perf_counter()
            exact = search(query, held, vec, k=k, path="exact")
            t_exact.append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            hnsw = search(query, held, vec, k=k, path="hnsw")
            t_hnsw.append((time.perf_counter() - started) * 1000)
            truth = {(h.external_id, h.ordinal) for h in exact.hits}
            got = {(h.external_id, h.ordinal) for h in hnsw.hits}
            recalls.append(len(truth & got) / len(truth) if truth else 1.0)
            fills.append(len(hnsw.hits) / k)
            shorts += not hnsw.complete and len(exact.hits) == k
        auto = search(query, held, qs[0].tolist(), k=k, exact_max=exact_max).path
        results.append(
            LevelResult(
                level=level,
                visible_chunks=visible,
                queries=queries,
                k=k,
                recall_mean=round(statistics.fmean(recalls), 3),
                recall_min=round(min(recalls), 3),
                fill_mean=round(statistics.fmean(fills), 3),
                short_share=round(shorts / queries, 3),
                exact_p50_ms=_pct(t_exact, 50),
                exact_p95_ms=_pct(t_exact, 95),
                hnsw_p50_ms=_pct(t_hnsw, 50),
                hnsw_p95_ms=_pct(t_hnsw, 95),
                auto_path=auto,
            )
        )
    return results


def markdown(results: list[LevelResult], *, chunks: int, note: str) -> str:
    lines = [
        f"Corpus: {chunks:,} chunks, synthetic clustered vectors ({EMBEDDING_DIM}-d). {note}",
        "",
        "| Breadth | Visible chunks | Recall@k HNSW (mean / min) | HNSW fills k | Short HNSW "
        "results | Exact p50 / p95 ms | HNSW p50 / p95 ms | auto picks |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r.level:.1%} | {r.visible_chunks:,} | {r.recall_mean:.3f} / {r.recall_min:.3f} "
            f"| {r.fill_mean:.0%} | {r.short_share:.0%} | {r.exact_p50_ms} / {r.exact_p95_ms} "
            f"| {r.hnsw_p50_ms} / {r.hnsw_p95_ms} | {r.auto_path} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--chunks", type=int, default=100_000)
    ap.add_argument("--queries", type=int, default=50)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--clusters", type=int, default=200)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--levels", default=",".join(f"{lv:g}" for lv in LEVELS))
    ap.add_argument("--out", default="bench/results")
    ap.add_argument("--keep", action="store_true", help="leave the corpus in the database")
    ap.add_argument("--allow-other-data", action="store_true")
    args = ap.parse_args(argv)
    levels = tuple(float(x) for x in args.levels.split(","))

    settings = Settings()
    if not settings.ingest_database_url or not settings.query_database_url:
        print("Set PARAG_INGEST_DATABASE_URL and PARAG_QUERY_DATABASE_URL.", file=sys.stderr)
        return 2
    ingest = create_engine(settings.ingest_database_url)
    query = make_query_engine(settings.query_database_url)
    try:
        with ingest.connect() as conn:
            others = conn.execute(
                text("SELECT count(*) FROM parag.documents WHERE source <> :s"), {"s": SOURCE}
            ).scalar_one()
            mine = conn.execute(
                text("SELECT count(*) FROM parag.documents WHERE source = :s"), {"s": SOURCE}
            ).scalar_one()
        if others and not args.allow_other_data:
            print(
                "The database has other documents; use an empty one or --allow-other-data.",
                file=sys.stderr,
            )
            return 2
        if mine:
            cleanup(ingest)
        started = time.monotonic()
        try:
            centres = build_corpus(
                ingest, chunks=args.chunks, levels=levels, clusters=args.clusters, seed=args.seed
            )
            load_s = time.monotonic() - started
            results = measure(
                ingest,
                query,
                centres,
                levels=levels,
                queries=args.queries,
                k=args.k,
                seed=args.seed,
                exact_max=settings.exact_path_max_chunks,
            )
        finally:  # a failed run leaves no corpus behind either
            if not args.keep:
                cleanup(ingest)
    finally:
        ingest.dispose()
        query.dispose()

    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%MZ")
    note = (
        f"{args.queries} queries, k={args.k}, seed {args.seed}, load {load_s:.0f}s, "
        f"exact_max {settings.exact_path_max_chunks}."
    )
    table = markdown(results, chunks=args.chunks, note=note)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"recall-by-breadth-{stamp}.md").write_text(table)
    (out / f"recall-by-breadth-{stamp}.json").write_text(
        json.dumps(
            {"chunks": args.chunks, "note": note, "levels": [asdict(r) for r in results]}, indent=2
        )
        + "\n"
    )
    print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
