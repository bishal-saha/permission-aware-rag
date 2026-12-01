"""The phase-1 proof: row-level security filters even a query that forgot to filter."""

import pytest
from factories import add_document, add_source
from sqlalchemy import Engine, text

from permission_aware_rag.db import principals_setting, scoped
from permission_aware_rag.principals import InvalidPrincipal

ALICE = "user:alice@kestrel.example"
BOB = "user:bob@kestrel.example"
FINANCE = "group:gdrive:finance@kestrel.example"

# The buggy query: no WHERE clause, no join to permissions. Only RLS stands in the way.
ALL_CHUNKS = text("SELECT text FROM parag.chunks ORDER BY text")
ALL_DOCS = text("SELECT title FROM parag.documents ORDER BY title")


@pytest.fixture
def seeded(clean_db: None, ingest_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
        add_document(conn, "gdrive", "d1", "Handbook", ["domain:kestrel.example"], ["handbook"])
        add_document(conn, "gdrive", "d2", "Q3 forecast", [FINANCE], ["forecast"])
        add_document(conn, "gdrive", "d3", "Alice notes", [ALICE], ["alice-1", "alice-2"])


def chunk_texts(engine: Engine, principals: list[str]) -> list[str]:
    with scoped(engine, principals) as conn:
        return list(conn.execute(ALL_CHUNKS).scalars())


@pytest.mark.usefixtures("seeded")
def test_buggy_query_only_returns_chunks_the_user_may_read(query_engine: Engine) -> None:
    assert chunk_texts(query_engine, [ALICE]) == ["alice-1", "alice-2"]
    assert chunk_texts(query_engine, [BOB, FINANCE]) == ["forecast"]
    assert chunk_texts(query_engine, [BOB, "domain:kestrel.example"]) == ["handbook"]


@pytest.mark.usefixtures("seeded")
def test_documents_are_filtered_the_same_way(query_engine: Engine) -> None:
    with scoped(query_engine, [BOB, FINANCE]) as conn:
        assert list(conn.execute(ALL_DOCS).scalars()) == ["Q3 forecast"]


@pytest.mark.usefixtures("seeded")
def test_no_principals_sees_nothing(query_engine: Engine) -> None:
    assert chunk_texts(query_engine, []) == []


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("value", [None, "", "   ", "\n\n"])
def test_unset_empty_or_blank_setting_sees_nothing(query_engine: Engine, value: str | None) -> None:
    with query_engine.connect() as conn, conn.begin():
        if value is not None:
            conn.execute(text("SELECT set_config('parag.principals', :v, true)"), {"v": value})
        assert conn.execute(ALL_CHUNKS).all() == []
        assert conn.execute(ALL_DOCS).all() == []


@pytest.mark.usefixtures("seeded")
def test_principals_do_not_outlive_the_scope(query_engine: Engine) -> None:
    """A pooled connection must not carry Alice's principals into the next transaction."""
    with scoped(query_engine, [ALICE]) as conn:
        assert len(conn.execute(ALL_CHUNKS).all()) == 2
        raw = conn.connection.dbapi_connection
    with query_engine.connect() as conn2:
        assert conn2.connection.dbapi_connection is raw  # same physical connection
        assert conn2.execute(ALL_CHUNKS).all() == []
        assert conn2.execute(text("SELECT parag.current_principals()")).scalar_one() == []


@pytest.mark.usefixtures("seeded")
def test_scope_is_read_only(query_engine: Engine) -> None:
    from sqlalchemy.exc import DBAPIError

    with (
        pytest.raises(DBAPIError, match="read-only transaction"),
        scoped(query_engine, [ALICE]) as conn,
    ):
        conn.execute(text("SELECT set_config('x.y', 'z', true)"))
        conn.execute(text("CREATE TEMP TABLE t (x int)"))


def test_principal_setting_is_validated_before_reaching_postgres() -> None:
    assert principals_setting([BOB, ALICE, ALICE]) == f"{ALICE}\n{BOB}"
    with pytest.raises(InvalidPrincipal):
        principals_setting([f"{ALICE}\n{FINANCE}"])
