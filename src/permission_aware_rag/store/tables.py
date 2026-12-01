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

# Tables whose rows are protected by row-level security (they carry acl_principals).
PROTECTED_TABLES = ("documents", "chunks")
