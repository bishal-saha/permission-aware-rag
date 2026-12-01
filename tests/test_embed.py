"""Embedders, the model recorded per index, and the catch-up embedding pass."""

import math

import pytest
from sqlalchemy import Engine, text
from test_full_sync import ALICE, BOB, ENG, Doc, ListConnector, sync

from permission_aware_rag.connectors.base import Acl
from permission_aware_rag.ingest.embed import (
    EmbedderUnavailable,
    HashEmbedder,
    ModelMismatch,
    embed_pending,
    make_embedder,
)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hash_embedder_is_deterministic_normalised_and_384_d() -> None:
    e = HashEmbedder()
    [a, b] = e.embed(["Refunds over 500 need approval", "Refunds over 500 need approval"])
    assert a == b
    assert len(a) == 384
    assert math.isclose(sum(v * v for v in a), 1.0)


def test_hash_embedder_puts_shared_words_closer() -> None:
    [q, near, far] = HashEmbedder().embed(
        ["refund approval", "refunds need a lead's approval refund", "FY27 marketing budget"]
    )
    assert cosine(q, near) > cosine(q, far)


def test_empty_text_still_gets_a_unit_vector() -> None:
    [v] = HashEmbedder().embed([""])
    assert math.isclose(sum(x * x for x in v), 1.0)


def test_missing_local_extra_says_how_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_st(name: str, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name.startswith("sentence_transformers"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_st)
    with pytest.raises(EmbedderUnavailable, match="uv sync --extra local"):
        make_embedder("some/model")
    assert make_embedder("hash").name == "hash-v1"


class OtherModel(HashEmbedder):
    name = "other-v1"


class WrongDim(HashEmbedder):
    name = "wide"
    dim = 768


def pending(ingest_engine: Engine) -> int:
    with ingest_engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM parag.chunks WHERE embedding IS NULL")
            ).scalar_one()
        )


def stats(ingest_engine: Engine) -> tuple[dict[str, int], int]:
    with ingest_engine.connect() as conn:
        per = dict(conn.execute(text("SELECT principal, chunks FROM parag.principal_stats")).all())
        total = conn.execute(text("SELECT chunks FROM parag.chunk_stats")).scalar_one()
    return per, total


@pytest.fixture
def connector() -> ListConnector:
    return ListConnector(
        docs={
            "a": Doc("Budget", "Budget is 1.2M.", Acl(frozenset({ALICE}))),
            "b": Doc("Design", "Queue first.", Acl(frozenset({ENG, ALICE}))),
            "c": Doc("Long", "\n\n".join(["Refunds need approval. " * 40] * 4),
                     Acl(frozenset({BOB}))),
        }
    )  # fmt: skip


@pytest.mark.usefixtures("clean_db")
def test_embed_pending_fills_everything_once(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    assert pending(ingest_engine) > 3
    report = embed_pending(ingest_engine, HashEmbedder(), batch=2)
    assert report.embedded > 3
    assert pending(ingest_engine) == 0
    assert embed_pending(ingest_engine, HashEmbedder()).embedded == 0  # idempotent


@pytest.mark.usefixtures("clean_db")
def test_acl_change_keeps_embeddings_content_change_reembeds(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    embed_pending(ingest_engine, HashEmbedder())
    connector.docs["a"].acl = Acl(frozenset({BOB}))
    sync(ingest_engine, connector)
    assert pending(ingest_engine) == 0  # a permission change never touches embeddings
    connector.docs["a"].content = "Budget is 1.1M."
    sync(ingest_engine, connector)
    assert pending(ingest_engine) == 1
    assert embed_pending(ingest_engine, HashEmbedder()).embedded == 1


@pytest.mark.usefixtures("clean_db")
def test_another_model_is_refused_until_reembed(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    first = embed_pending(ingest_engine, HashEmbedder()).embedded
    with pytest.raises(ModelMismatch, match="built with hash-v1"):
        embed_pending(ingest_engine, OtherModel())
    assert embed_pending(ingest_engine, OtherModel(), reembed=True).embedded == first
    with ingest_engine.connect() as conn:
        assert conn.execute(text("SELECT model FROM parag.embedding_index")).scalar_one() == (
            "other-v1"
        )


@pytest.mark.usefixtures("clean_db")
def test_wrong_dimension_is_refused(ingest_engine: Engine, connector: ListConnector) -> None:
    sync(ingest_engine, connector)
    with pytest.raises(ModelMismatch, match="768-d"):
        embed_pending(ingest_engine, WrongDim(), reembed=True)
    assert pending(ingest_engine) > 0


@pytest.mark.usefixtures("clean_db")
def test_principal_stats_count_embedded_chunks(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    embed_pending(ingest_engine, HashEmbedder())
    with ingest_engine.connect() as conn:
        expected = dict(
            conn.execute(
                text(
                    "SELECT p, count(*) FROM parag.chunks, unnest(acl_principals) p "
                    "WHERE embedding IS NOT NULL GROUP BY p"
                )
            ).all()
        )
        total = conn.execute(text("SELECT count(*) FROM parag.chunks")).scalar_one()
    per, stored_total = stats(ingest_engine)
    assert per == expected
    assert stored_total == total
    assert per[ALICE] == 2 and per[ENG] == 1
