"""Small helpers that write test data through the ingest role."""

from sqlalchemy import Connection, insert

from permission_aware_rag.store.tables import chunks, documents, sources


def add_source(conn: Connection, name: str) -> None:
    conn.execute(insert(sources).values(name=name))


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
