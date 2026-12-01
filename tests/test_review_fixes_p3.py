"""Phase-3 review findings, each reproduced by a test that failed before its fix."""

from collections.abc import Iterable, Sequence

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, text
from test_full_sync import ALICE, BOB, Doc, ListConnector, sync

from permission_aware_rag.connectors.base import Acl
from permission_aware_rag.connectors.fake.world import kestrel_world, sync_world
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.ingest import parse as parse_module
from permission_aware_rag.ingest.chunk import chunk
from permission_aware_rag.ingest.embed import HashEmbedder, ModelMismatch, embed_pending
from permission_aware_rag.ingest.parse import parse
from permission_aware_rag.leakcheck import check
from permission_aware_rag.query.search import Path, SearchResult, search

EMBED = HashEmbedder()


class ModelB(HashEmbedder):
    name = "model-b"


# --- 1. re-embed race ---------------------------------------------------------------------


@pytest.mark.usefixtures("clean_db")
def test_a_reembed_during_an_embed_run_stops_the_old_run(ingest_engine: Engine) -> None:
    sync(ingest_engine, ListConnector(docs={str(i): Doc(str(i), f"text {i}",
                                                       Acl(frozenset({ALICE})))
                                            for i in range(6)}))  # fmt: skip

    class ModelA(HashEmbedder):
        name = "model-a"
        started = False

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            if not self.started:  # mid-run, an operator switches the index to model B
                self.started = True
                embed_pending(ingest_engine, ModelB(), reembed=True)
            return super().embed(texts)

    with ingest_engine.begin() as conn:
        conn.execute(text("INSERT INTO parag.embedding_index (id, model, dim) "
                          "VALUES (1, 'model-a', 384)"))  # fmt: skip
    with pytest.raises(ModelMismatch):
        embed_pending(ingest_engine, ModelA(), batch=2)
    with ingest_engine.connect() as conn:
        rows = conn.execute(text("SELECT text, embedding::text FROM parag.chunks")).all()
    for body, stored in rows:  # every vector is model B's (B's vectors equal hash vectors)
        assert stored is not None
        expected = ModelB().embed([body])[0]
        assert [round(float(x), 5) for x in stored.strip("[]").split(",")] == [
            round(x, 5) for x in expected
        ]


@pytest.mark.usefixtures("clean_db")
def test_search_rechecks_the_model_inside_its_transaction(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    sync(ingest_engine, ListConnector(docs={"a": Doc("A", "budget", Acl(frozenset({ALICE})))}))
    embed_pending(ingest_engine, EMBED)
    vec = EMBED.embed(["budget"])[0]
    assert search(query_engine, [ALICE], vec, model=EMBED.name).hits
    with pytest.raises(ModelMismatch):
        search(query_engine, [ALICE], vec, model="model-b")


# --- 2. poisoned content must not block a sync --------------------------------------------


def test_parse_strips_nul_and_lone_surrogates() -> None:
    assert parse("a\x00b", "text/plain") == "ab"
    assert parse("a\ud800b", "text/plain") == "a�b"


@pytest.mark.usefixtures("clean_db")
def test_poisoned_document_does_not_block_a_revocation(
    ingest_engine: Engine, query_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_full_sync import visible

    conn = ListConnector(docs={
        "a": Doc("Budget", "budget", Acl(frozenset({ALICE, BOB}))),
        "b": Doc("Bad\x00title", "x\x00y\ud800z", Acl(frozenset({ALICE}))),
    })  # fmt: skip
    sync(ingest_engine, conn)
    conn.docs["a"].acl = Acl(frozenset({ALICE}))  # revoke bob
    conn.docs["b"].content = "changed"
    # The chunk write for b fails in the database (simulated: parse lets a NUL through).
    monkeypatch.setattr("permission_aware_rag.sync.apply.parse", lambda c, m: "nul\x00here")
    report = sync(ingest_engine, conn)
    assert report.failed == 1
    assert "a" not in visible(query_engine, [BOB])  # the revocation landed


# --- 3. parser version in the digest ------------------------------------------------------


@pytest.mark.usefixtures("clean_db")
def test_parser_version_bump_reprocesses(
    ingest_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = ListConnector(docs={"a": Doc("A", "x", Acl(frozenset({ALICE})))})
    sync(ingest_engine, conn)
    monkeypatch.setattr(parse_module, "PARSER_VERSION", "p-next")
    assert sync(ingest_engine, conn).content_updated == 1


# --- 4. HTML ------------------------------------------------------------------------------


def test_unclosed_head_does_not_swallow_the_body() -> None:
    html = "<html><head><title>T</title><body><p>Secret body</p></body></html>"
    assert parse(html, "text/html") == "Secret body"


def test_table_cells_stay_apart() -> None:
    out = parse("<table><tr><td>Alice</td><td>Finance</td></tr></table>", "text/html")
    assert "Alice" in out and "Finance" in out and "AliceFinance" not in out


# --- 5. a short HNSW result must not hint at hidden chunks --------------------------------


@pytest.mark.usefixtures("clean_db")
def test_auto_falls_back_to_exact_when_hnsw_comes_back_short(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    docs = {f"bob-{i}": Doc(f"B{i}", f"budget plan {i} " * 5, Acl(frozenset({BOB})))
            for i in range(300)}  # fmt: skip
    docs |= {f"alice-{i}": Doc(f"A{i}", f"travel note {i}", Acl(frozenset({ALICE})))
             for i in range(3)}  # fmt: skip
    sync(ingest_engine, ListConnector(docs=docs))
    embed_pending(ingest_engine, EMBED)
    vec = EMBED.embed(["budget plan"])[0]
    tight = {"ef_search": 5, "max_scan_tuples": 10}
    raw = search(query_engine, [ALICE], vec, k=3, path="hnsw", **tight)
    assert raw.complete is False  # the scan gave up among bob's chunks
    auto = search(query_engine, [ALICE], vec, k=3, path="auto", exact_max=0, **tight)
    assert auto.complete is True and auto.path == "exact"
    assert {h.external_id for h in auto.hits} == {"alice-0", "alice-1", "alice-2"}


# --- 6. probes cannot pass vacuously ------------------------------------------------------


@pytest.mark.usefixtures("clean_db")
def test_a_search_that_returns_nothing_is_an_over_denial(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    world = kestrel_world(7, people=8, documents=30)
    with ingest_engine.begin() as conn:
        sync_world(conn, world)
    embed_pending(ingest_engine, EMBED)

    def nothing(engine: Engine, principals: Iterable[str], vector: Sequence[float], *, k: int,
                path: Path, ef_search: int) -> SearchResult:  # fmt: skip
        return SearchResult([], path, complete=False)

    report = check(query_engine, PrincipalCache(), world.emails(), world.oracles(),
                   probes=EMBED.embed(["budget"]), searcher=nothing)  # fmt: skip
    assert report.over_denials
    assert {v.table for v in report.over_denials} == {"search"}


# --- 7. create_app checks the engine it is given ------------------------------------------


def test_create_app_refuses_an_engine_that_can_read_around_rls(owner_engine: Engine) -> None:
    from permission_aware_rag.api.app import create_app
    from permission_aware_rag.config import Settings
    from permission_aware_rag.doctor import UnsafeQueryRole

    with pytest.raises(UnsafeQueryRole):
        create_app(Settings(api_key=SecretStr("k")), query_engine=owner_engine, embedder=EMBED)


# --- 8. smaller ---------------------------------------------------------------------------


def test_cjk_text_is_cut_after_sentence_marks() -> None:
    text_ = "漢字の文です。" * 400
    chunks = chunk(text_, max_chars=500, overlap=50)
    assert len(chunks) > 3
    assert all(c.text.endswith("。") for c in chunks[:-1])
