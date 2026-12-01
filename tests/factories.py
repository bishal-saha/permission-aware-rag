"""Small helpers that write test data through the ingest role."""

from datetime import timedelta

from sqlalchemy import Connection, insert

from permission_aware_rag.store.tables import chunks, documents, sources
from permission_aware_rag.sync import freshness

# Long enough that a test never sees its own source go stale.
FOREVER = timedelta(days=36500)


def add_source(conn: Connection, name: str, *, fresh: bool = True) -> None:
    """A source, fresh for every kind of pass unless `fresh=False` (then it is hidden)."""
    conn.execute(insert(sources).values(name=name))
    if fresh:
        mark_fresh(conn, name)


def mark_fresh(conn: Connection, name: str) -> None:
    freshness.ensure_state(conn, name, dict.fromkeys(freshness.KINDS, FOREVER))
    freshness.vouch(conn, name, freshness.KINDS, freshness.clock(conn))


def add_document(
    conn: Connection, source: str, external_id: str, title: str, acl: list[str], texts: list[str]
) -> int:
    doc_id: int = conn.execute(
        insert(documents)
        .values(source=source, external_id=external_id, title=title, acl_principals=acl)
        .returning(documents.c.id)
    ).scalar_one()
    for i, body in enumerate(texts):
        conn.execute(
            insert(chunks).values(document_id=doc_id, ordinal=i, text=body, acl_principals=acl)
        )
    return doc_id
