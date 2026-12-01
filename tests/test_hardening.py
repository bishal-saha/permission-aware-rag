"""RLS hardening: each test closes one known way around row-level security."""

import pytest
from conftest import PASSWORD, Dsns, _as
from factories import add_document, add_source
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from permission_aware_rag.doctor import UnsafeQueryRole, check_query_role, make_query_engine

ALICE = "user:alice@kestrel.example"


@pytest.fixture
def seeded(clean_db: None, ingest_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
        add_document(conn, "gdrive", "d1", "Secret", [ALICE], ["secret"])


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO parag.chunks (document_id, ordinal, text, acl_principals) "
        "SELECT id, 9, 'x', '{public:gdrive}' FROM parag.documents",
        "UPDATE parag.chunks SET acl_principals = '{public:gdrive}'",
        "DELETE FROM parag.chunks",
        "TRUNCATE parag.chunks",
        "UPDATE parag.identity_state SET membership_version = 0",
        "INSERT INTO parag.memberships VALUES ('user:bob@kestrel.example', 'group:gdrive:x')",
        "SELECT * FROM parag.identity_links",
        "SET ROLE parag_ingest",
    ],
)
def test_query_role_cannot_write_or_escalate(query_engine: Engine, statement: str) -> None:
    with query_engine.connect() as conn, pytest.raises(DBAPIError, match="permission denied"):
        conn.execute(text(statement))


@pytest.mark.usefixtures("seeded")
def test_forced_rls_hides_rows_from_the_table_owner(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM parag.chunks")).scalar_one() == 0


@pytest.mark.usefixtures("seeded")
def test_ingest_role_sees_and_writes_everything(ingest_engine: Engine) -> None:
    with ingest_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM parag.chunks")).scalar_one() == 1


def test_every_view_uses_security_invoker(owner_engine: Engine) -> None:
    """Guard for the future: a definer-rights view would read past RLS as its owner."""
    with owner_engine.connect() as conn:
        unsafe = conn.execute(
            text(
                """
                SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'parag' AND c.relkind IN ('v', 'm')
                  AND NOT coalesce('security_invoker=true' = ANY (c.reloptions), false)
                """
            )
        ).all()
    assert unsafe == []


def test_doctor_accepts_the_query_role(query_engine: Engine) -> None:
    with query_engine.connect() as conn:
        assert check_query_role(conn) == []


def test_doctor_flags_the_owner(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        problems = check_query_role(conn)
    assert "owns (or can become the owner of) parag.chunks" in problems
    assert "owns (or can become the owner of) parag.documents" in problems


def test_doctor_flags_ingest_membership(ingest_engine: Engine) -> None:
    with ingest_engine.connect() as conn:
        problems = check_query_role(conn)
    assert "is a member of parag_ingest" in problems
    assert "can write to parag.chunks" in problems


def test_doctor_flags_superuser(dsns: Dsns) -> None:
    eng = create_engine(dsns.superuser, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            problems = check_query_role(conn)
    finally:
        eng.dispose()
    assert any(p.startswith("connected as superuser") for p in problems)


def test_doctor_flags_a_bypassrls_member_of_parag_query(dsns: Dsns) -> None:
    su = create_engine(dsns.superuser, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with su.connect() as conn:
        conn.execute(text("DROP ROLE IF EXISTS t_bypass"))
        conn.execute(
            text(f"CREATE ROLE t_bypass LOGIN BYPASSRLS PASSWORD '{PASSWORD}' IN ROLE parag_query")
        )
    su.dispose()
    db = dsns.query.rsplit("/", 1)[1]
    eng = make_query_engine(_as(dsns.query, "t_bypass", db), poolclass=NullPool)
    with pytest.raises(UnsafeQueryRole, match="BYPASSRLS role: t_bypass"):
        eng.connect()
    eng.dispose()


def test_make_query_engine_refuses_the_owner_dsn(dsns: Dsns) -> None:
    eng = make_query_engine(dsns.owner, poolclass=NullPool)
    with pytest.raises(UnsafeQueryRole, match="owns"):
        eng.connect()
    eng.dispose()


def test_make_query_engine_accepts_the_query_dsn(dsns: Dsns) -> None:
    eng = make_query_engine(dsns.query, poolclass=NullPool)
    with eng.connect() as conn:
        assert conn.execute(text("SELECT current_user")).scalar_one() == "t_query"
    eng.dispose()
