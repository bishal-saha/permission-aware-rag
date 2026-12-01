"""Embeddings: which model built the index, the HNSW index, and breadth statistics.

- embedding_index: one row, the model name and dimension every stored embedding came from. A search
  with another model is refused; switching models is an explicit re-embed.
- chunks_embedding_hnsw: cosine HNSW index for the wide-reader query path.
- principal_stats / chunk_stats: how many embedded chunks carry each principal, and how many there
  are in all. The query service uses them to estimate a reader's breadth and pick the query path.
  They are visible to the service, never returned by the API (threat model).

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE = """
CREATE TABLE parag.embedding_index (
  id          integer PRIMARY KEY CHECK (id = 1),
  model       text NOT NULL,
  dim         integer NOT NULL CHECK (dim > 0),
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX chunks_embedding_hnsw ON parag.chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE parag.principal_stats (
  principal  text PRIMARY KEY,
  chunks     bigint NOT NULL
);
CREATE TABLE parag.chunk_stats (
  id            integer PRIMARY KEY CHECK (id = 1),
  chunks        bigint NOT NULL,
  refreshed_at  timestamptz NOT NULL DEFAULT now()
);
INSERT INTO parag.chunk_stats (id, chunks) VALUES (1, 0);

GRANT SELECT ON parag.embedding_index, parag.principal_stats, parag.chunk_stats TO parag_query;
GRANT SELECT, INSERT, UPDATE, DELETE
  ON parag.embedding_index, parag.principal_stats, parag.chunk_stats TO parag_ingest;
"""

DOWNGRADE = """
DROP TABLE parag.embedding_index, parag.principal_stats, parag.chunk_stats;
DROP INDEX parag.chunks_embedding_hnsw;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
