"""Embeddings: the embedders, and the catch-up pass that embeds pending chunks.

The sync writes chunks with `embedding = NULL`; `embed_pending` fills them in batches, each batch
its own short transaction, so a long embedding run never holds up a permission change. A chunk
without an embedding is not searchable, which is the safe direction.

Every stored embedding comes from ONE model, recorded in `embedding_index`. Embedding or searching
with another model is refused (`ModelMismatch`); switching is an explicit `reembed=True`, which
clears every embedding and starts again.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import Connection, Engine, bindparam, select, text, update

from permission_aware_rag.store.tables import EMBEDDING_DIM, chunks, embedding_index

HASH_MODEL = "hash"


class EmbedderUnavailable(RuntimeError):
    """The configured model cannot be loaded (usually: the `local` extra is not installed)."""


class ModelMismatch(RuntimeError):
    """The index was built with a different model (or dimension) than the one asked for."""


class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Offline and deterministic: feature hashing of words into 384 dimensions, L2-normalised.

    Not a language model. Texts that share words come out close, which is enough for tests, CI and
    a demo without downloads. Never use it for real retrieval.
    """

    name = "hash-v1"
    dim = EMBEDDING_DIM

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text_: str) -> list[float]:
        vec = [0.0] * self.dim
        for token in re.findall(r"[a-z0-9]+", text_.lower()):
            h = hashlib.blake2b(token.encode(), digest_size=8).digest()
            index = int.from_bytes(h[:4], "big") % self.dim
            vec[index] += 1.0 if h[4] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            vec[0] = 1.0  # a zero vector has no cosine distance; empty text gets a fixed one
            return vec
        return [v / norm for v in vec]


class SentenceTransformerEmbedder:
    """A local model through sentence-transformers (the `local` extra), on CPU, normalised."""

    def __init__(self, model: str) -> None:
        try:
            import torch
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise EmbedderUnavailable(
                f"model {model!r} needs the local extra: run `uv sync --extra local`, "
                "or set PARAG_EMBEDDING_MODEL=hash for the offline test embedder"
            ) from None
        # float32: some models (granite r2) declare bfloat16, which on CPU loses enough precision
        # to break normalisation (|v|² ≈ 1.004) and blur near-ties in ranking.
        self._model: Any = SentenceTransformer(
            model, device="cpu", model_kwargs={"dtype": torch.float32}
        )
        self.name = model
        dim = self._model.get_embedding_dimension()
        self.dim = int(dim) if dim is not None else 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = self._model.encode(list(texts), normalize_embeddings=True, batch_size=32)
        return [list(map(float, v)) for v in vectors]


def make_embedder(model: str) -> Embedder:
    return HashEmbedder() if model == HASH_MODEL else SentenceTransformerEmbedder(model)


def check_model(conn: Connection, embedder: Embedder) -> None:
    """Raise ModelMismatch unless the index is empty or was built with this embedder."""
    if embedder.dim != EMBEDDING_DIM:
        raise ModelMismatch(f"{embedder.name} is {embedder.dim}-d; the index is {EMBEDDING_DIM}-d")
    stored = conn.execute(select(embedding_index.c.model)).scalar_one_or_none()
    if stored is not None and stored != embedder.name:
        raise ModelMismatch(f"the index was built with {stored}, not {embedder.name}")


@dataclass(frozen=True, slots=True)
class EmbedReport:
    model: str
    embedded: int


_PENDING = text(
    "SELECT id, text FROM parag.chunks WHERE embedding IS NULL ORDER BY id LIMIT :batch"
)
_MODEL_FOR_SHARE = text("SELECT model FROM parag.embedding_index WHERE id = 1 FOR SHARE")
_MODEL_FOR_UPDATE = text("SELECT model FROM parag.embedding_index WHERE id = 1 FOR UPDATE")
# Only chunks still waiting: one embedded meanwhile (by another run) is left as it is.
_SET = (
    update(chunks)
    .where(chunks.c.id == bindparam("cid"))
    .where(chunks.c.embedding.is_(None))
    .values(embedding=bindparam("vec"))
)


def embed_pending(
    engine: Engine, embedder: Embedder, *, batch: int = 64, reembed: bool = False
) -> EmbedReport:
    """Embed every chunk that has no embedding yet (ingest engine). Refreshes breadth stats.

    No row is locked while the model runs: a batch is read, embedded outside any transaction, and
    written in a short one that first re-reads the index's model (FOR SHARE). A re-embed to another
    model that started meanwhile (it takes the row FOR UPDATE) makes this run stop with
    ModelMismatch instead of writing old-model vectors into the new index.
    """
    if embedder.dim != EMBEDDING_DIM:
        raise ModelMismatch(f"{embedder.name} is {embedder.dim}-d; the index is {EMBEDDING_DIM}-d")
    with engine.begin() as conn:
        stored = conn.execute(_MODEL_FOR_UPDATE).scalar_one_or_none()
        if stored is None:
            conn.execute(
                embedding_index.insert().values(id=1, model=embedder.name, dim=embedder.dim)
            )
        elif stored != embedder.name:
            if not reembed:
                raise ModelMismatch(f"the index was built with {stored}, not {embedder.name}")
            conn.execute(
                update(embedding_index)
                .where(embedding_index.c.id == 1)
                .values(model=embedder.name, dim=embedder.dim)
            )
            conn.execute(text("UPDATE parag.chunks SET embedding = NULL"))
    done = 0
    while True:
        with engine.connect() as conn:
            rows = conn.execute(_PENDING, {"batch": batch}).all()
        if not rows:
            break
        vectors = embedder.embed([r.text for r in rows])
        with engine.begin() as conn:
            current = conn.execute(_MODEL_FOR_SHARE).scalar_one_or_none()
            if current != embedder.name:
                raise ModelMismatch(f"the index switched to {current} during this run")
            conn.execute(
                _SET, [{"cid": r.id, "vec": v} for r, v in zip(rows, vectors, strict=True)]
            )
        done += len(rows)
    with engine.begin() as conn:
        refresh_principal_stats(conn)
    return EmbedReport(embedder.name, done)


def refresh_principal_stats(conn: Connection) -> None:
    """Recount embedded chunks per principal (ingest connection). Only steers the query path."""
    # Serialised: two refreshes at once would both DELETE, then both INSERT the same keys.
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('parag:stats', 0))"))
    conn.execute(
        text(
            "DELETE FROM parag.principal_stats; "
            "INSERT INTO parag.principal_stats (principal, chunks) "
            "  SELECT p, count(*) FROM parag.chunks, unnest(acl_principals) AS p "
            "  WHERE embedding IS NOT NULL GROUP BY p; "
            "UPDATE parag.chunk_stats SET refreshed_at = now(), "
            "  chunks = (SELECT count(*) FROM parag.chunks WHERE embedding IS NOT NULL)"
        )
    )
