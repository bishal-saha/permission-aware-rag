"""The tables, as SQLAlchemy Core. The migration in `migrations/` creates them (plus roles,
policies and functions, which SQLAlchemy does not model); a test keeps the two in step."""

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    Interval,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY

SCHEMA = "parag"
EMBEDDING_DIM = 384

metadata = MetaData(schema=SCHEMA)

sources = Table(
    "sources",
    metadata,
    Column("name", Text, primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

documents = Table(
    "documents",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("source", Text, ForeignKey("parag.sources.name"), nullable=False),
    Column("external_id", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("url", Text),
    Column("acl_principals", ARRAY(Text), nullable=False),
    Column("acl_digest", Text),
    Column("content_digest", Text),
    Column("acl_valid_until", DateTime(timezone=True)),
    Column("source_version", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("source", "external_id"),
)

chunks = Table(
    "chunks",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column(
        "document_id",
        BigInteger,
        ForeignKey("parag.documents.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("ordinal", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("embedding", Vector(EMBEDDING_DIM)),
    Column("acl_principals", ARRAY(Text), nullable=False),
    # Copies of the document's, kept exact by triggers (so search filters chunks without a join).
    Column("source", Text, nullable=False),
    Column("acl_valid_until", DateTime(timezone=True)),
    UniqueConstraint("document_id", "ordinal"),
)

memberships = Table(
    "memberships",
    metadata,
    # member is a user:… or group:… principal; group_id is the group:… / repo-team:… it belongs to.
    Column("member", Text, primary_key=True),
    Column("group_id", Text, primary_key=True),
)

identity_links = Table(
    "identity_links",
    metadata,
    Column("source", Text, ForeignKey("parag.sources.name"), primary_key=True),
    Column("external_id", Text, primary_key=True),
    Column("email", Text, nullable=False),
    Column("verified", Boolean, nullable=False),
)

identity_state = Table(
    "identity_state",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("membership_version", BigInteger, nullable=False),
)

embedding_index = Table(
    "embedding_index",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("model", Text, nullable=False),
    Column("dim", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

principal_stats = Table(
    "principal_stats",
    metadata,
    Column("principal", Text, primary_key=True),
    Column("chunks", BigInteger, nullable=False),
)

chunk_stats = Table(
    "chunk_stats",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("chunks", BigInteger, nullable=False),
    Column("refreshed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

sync_state = Table(
    "sync_state",
    metadata,
    Column("source", Text, ForeignKey("parag.sources.name", ondelete="CASCADE"), primary_key=True),
    Column("kind", Text, primary_key=True),  # changes | identity | reconcile
    Column("cursor", Text),
    Column("fresh_as_of", DateTime(timezone=True)),
    Column("max_age", Interval, nullable=False),
    Column("last_run_at", DateTime(timezone=True)),
    Column("last_error", Text),
    Column("mapping_key", Text),  # the connector mapping the last reconcile used (kind reconcile)
)

sync_block = Table(
    "sync_block",
    metadata,
    Column("source", Text, ForeignKey("parag.sources.name", ondelete="CASCADE"), primary_key=True),
    Column("reason", Text, nullable=False),
    Column("blocked_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

sync_clock = Table(
    "sync_clock",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("frozen_at", DateTime(timezone=True)),
)

# Tables whose rows are protected by row-level security (they carry acl_principals).
PROTECTED_TABLES = ("documents", "chunks")
