"""Smoke test: the recall bench runs end to end on a tiny corpus and cleans up after itself."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import Engine, text

ROOT = Path(__file__).resolve().parent.parent


def load_bench() -> ModuleType:
    path = ROOT / "bench" / "recall_by_breadth.py"
    spec = importlib.util.spec_from_file_location("recall_by_breadth", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.usefixtures("clean_db")
def test_bench_runs_and_cleans_up(ingest_engine: Engine, query_engine: Engine) -> None:
    bench = load_bench()
    levels = (0.01, 0.5, 1.0)
    centres = bench.build_corpus(ingest_engine, chunks=2000, levels=levels, clusters=20, seed=3)
    results = bench.measure(
        ingest_engine, query_engine, centres, levels=levels, queries=3, k=5, seed=3, exact_max=100
    )
    by_level = {r.level: r for r in results}
    assert by_level[1.0].visible_chunks == 2000
    assert 0 < by_level[0.01].visible_chunks < by_level[0.5].visible_chunks < 2000
    assert by_level[1.0].recall_mean > 0.6  # HNSW on everything is close to exact
    assert by_level[0.01].auto_path == "exact"
    assert by_level[1.0].auto_path == "hnsw"
    assert "| 100.0% | 2,000 |" in bench.markdown(results, chunks=2000, note="")
    bench.cleanup(ingest_engine)
    with ingest_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM parag.chunks")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM parag.principal_stats")).scalar_one() == 0


def load(name: str) -> ModuleType:
    path = ROOT / "bench" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.usefixtures("clean_db")
def test_revocation_bench_runs_and_cleans_up(
    owner_engine: Engine, ingest_engine: Engine, query_engine: Engine
) -> None:
    bench = load("revocation_latency")
    b = bench.prepare(owner_engine, ingest_engine, query_engine, people=8, documents=40, seed=3)
    results = {(r.source, r.revocation): r for r in
               (bench.measure(b, sc, trials=1, seed=3) for sc in bench.SCENARIOS)}  # fmt: skip
    caught = {k: r.caught_by for k, r in results.items() if r.caught_by != "no candidate"}
    # What each revocation must be caught by, following what the real APIs report.
    expected = {
        ("gdrive", "direct share removed"): "changes",
        ("gdrive", "folder set to limited access"): "changes",
        ("gdrive", "removed from a Google group"): "identity",
        ("gdrive", "share expires"): "clock",
        ("confluence", "view restriction added"): "reconcile",
        ("confluence", "space permission revoked"): "reconcile",
        ("confluence", "removed from a group"): "identity",
        ("github", "collaborator removed"): "changes",
        ("github", "removed from a team"): "changes",
        ("github", "org base permission read -> none"): "reconcile",
        ("github", "account email unverified"): "identity",
    }
    for key, want in expected.items():
        if key in caught:
            assert caught[key] == want, key
    assert len(caught) >= 8  # most scenarios find a candidate even in a tiny world
    table = bench.markdown(list(results.values()), documents=40, note="")
    assert "| gdrive | direct share removed | changes |" in table
    bench.cleanup(owner_engine, ingest_engine)
    with ingest_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one() == 0
        assert conn.execute(text("SELECT frozen_at FROM parag.sync_clock")).scalar() is None
