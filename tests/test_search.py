"""Search under row-level security, on both paths."""

import pytest
from sqlalchemy import Engine
from test_full_sync import ALICE, BOB, ENG, Doc, ListConnector, sync

from permission_aware_rag.connectors.base import Acl
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending
from permission_aware_rag.query.search import explain, search

pytestmark = pytest.mark.usefixtures("clean_db")
EMBED = HashEmbedder()
PATHS = ("exact", "hnsw")


def vec(q: str) -> list[float]:
    return EMBED.embed([q])[0]


def load(ingest_engine: Engine, docs: dict[str, Doc]) -> None:
    sync(ingest_engine, ListConnector(docs=docs))
    embed_pending(ingest_engine, EMBED)


@pytest.fixture
def corpus(clean_db: None, ingest_engine: Engine) -> None:
    load(
        ingest_engine,
        {
            "budget": Doc("FY27 budget", "FY27 marketing budget is 1.2M.", Acl(frozenset({ALICE}))),
            "salaries": Doc("Salaries", "Salary budget review for FY27.", Acl(frozenset({BOB}))),
            "arch": Doc("Architecture", "Checkout talks to payments.", Acl(frozenset({ENG}))),
            "refunds": Doc("Refunds", "Refunds over 500 need approval.",
                           Acl(frozenset({ALICE, BOB}))),
        },
    )  # fmt: skip


@pytest.mark.usefixtures("corpus")
@pytest.mark.parametrize("path", PATHS)
def test_only_allowed_chunks_nearest_first(query_engine: Engine, path: str) -> None:
    result = search(query_engine, [ALICE], vec("FY27 budget"), k=8, path=path)  # type: ignore[arg-type]
    assert [h.external_id for h in result.hits] == ["budget", "refunds"]
    assert result.path == path
    assert result.hits[0].distance <= result.hits[1].distance
    assert result.hits[0].title == "FY27 budget"


@pytest.mark.usefixtures("corpus")
@pytest.mark.parametrize("path", PATHS)
def test_short_result_is_flagged(query_engine: Engine, path: str) -> None:
    result = search(query_engine, [ALICE], vec("anything"), k=8, path=path)  # type: ignore[arg-type]
    assert len(result.hits) == 2
    assert result.complete is False
    full = search(query_engine, [ALICE], vec("anything"), k=2, path=path)  # type: ignore[arg-type]
    assert full.complete is True


@pytest.mark.usefixtures("corpus")
@pytest.mark.parametrize("path", PATHS)
def test_no_principals_no_hits(query_engine: Engine, path: str) -> None:
    result = search(query_engine, [], vec("budget"), path=path)  # type: ignore[arg-type]
    assert result.hits == []


@pytest.mark.usefixtures("corpus")
def test_plans_are_pinned(query_engine: Engine) -> None:
    exact = explain(query_engine, [ALICE], vec("budget"), "exact")
    hnsw = explain(query_engine, [ALICE], vec("budget"), "hnsw")
    assert "chunks_embedding_hnsw" not in exact
    assert "Index Scan using chunks_embedding_hnsw" in hnsw


@pytest.mark.usefixtures("corpus")
def test_auto_picks_by_estimated_breadth(query_engine: Engine) -> None:
    assert search(query_engine, [ALICE], vec("x")).path == "exact"  # 2 chunks <= 5000
    # k=2 = everything alice can see, so the HNSW result is complete and no fallback happens
    assert search(query_engine, [ALICE], vec("x"), k=2, exact_max=1).path == "hnsw"
    assert search(query_engine, [ALICE], vec("x"), exact_max=2).path == "exact"


@pytest.mark.parametrize("path", PATHS)
def test_chunks_waiting_for_embedding_are_never_returned(
    ingest_engine: Engine, query_engine: Engine, path: str
) -> None:
    load(ingest_engine, {"a": Doc("A", "budget one", Acl(frozenset({ALICE})))})
    sync(ingest_engine, ListConnector(docs={
        "a": Doc("A", "budget one", Acl(frozenset({ALICE}))),
        "b": Doc("B", "budget two", Acl(frozenset({ALICE}))),
    }))  # fmt: skip
    result = search(query_engine, [ALICE], vec("budget"), path=path)  # type: ignore[arg-type]
    assert [h.external_id for h in result.hits] == ["a"]


def test_narrow_reader_still_fills_k_on_the_hnsw_path(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    """Iterative scan keeps walking the index past rows RLS hides (3 visible out of ~300)."""
    docs = {f"bob-{i}": Doc(f"B{i}", f"budget plan {i} " * 5, Acl(frozenset({BOB})))
            for i in range(300)}  # fmt: skip
    docs |= {f"alice-{i}": Doc(f"A{i}", f"travel note {i}", Acl(frozenset({ALICE})))
             for i in range(3)}  # fmt: skip
    load(ingest_engine, docs)
    result = search(query_engine, [ALICE], vec("budget plan"), k=3, path="hnsw")
    assert {h.external_id for h in result.hits} == {"alice-0", "alice-1", "alice-2"}
    assert result.complete


def test_k_is_bounded(query_engine: Engine) -> None:
    with pytest.raises(ValueError):
        search(query_engine, [ALICE], vec("x"), k=0)
    with pytest.raises(ValueError):
        search(query_engine, [ALICE], vec("x"), k=101)
