from conftest import Dsns
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.pool import NullPool

from permission_aware_rag.store import migrate
from permission_aware_rag.store.tables import PROTECTED_TABLES, SCHEMA, metadata


def test_tables_match_the_core_definitions(owner_engine: Engine) -> None:
    insp = inspect(owner_engine)
    db_tables = set(insp.get_table_names(schema=SCHEMA)) - {"alembic_version"}
    assert db_tables == {t.name for t in metadata.tables.values()}
    for table in metadata.tables.values():
        db_cols = {c["name"] for c in insp.get_columns(table.name, schema=SCHEMA)}
        assert db_cols == {c.name for c in table.columns}, table.name


def test_roles_exist_and_cannot_bypass_rls(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT rolname, rolbypassrls, rolsuper, rolcanlogin FROM pg_roles "
                "WHERE rolname IN ('parag_query', 'parag_ingest') ORDER BY rolname"
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        ("parag_ingest", False, False, False),
        ("parag_query", False, False, False),
    ]


def test_every_table_with_acl_principals_has_forced_rls(owner_engine: Engine) -> None:
    """Guard for the future: a new table that carries ACLs must be protected too."""
    with owner_engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema AND c.relkind IN ('r', 'p')
                  AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid
                              AND a.attname = 'acl_principals' AND NOT a.attisdropped)
                ORDER BY c.relname
                """
            ),
            {"schema": SCHEMA},
        ).all()
    assert {r.relname for r in rows} == set(PROTECTED_TABLES)
    assert all(r.relrowsecurity and r.relforcerowsecurity for r in rows)


def test_migration_down_and_up_again(dsns: Dsns, owner_engine: Engine) -> None:
    owner_engine.dispose()  # no pooled connection may hold locks on the tables
    migrate.downgrade(dsns.owner)
    eng = create_engine(dsns.owner, poolclass=NullPool)
    try:
        assert set(inspect(eng).get_table_names(schema=SCHEMA)) == {"alembic_version"}
    finally:
        eng.dispose()
    migrate.upgrade(dsns.owner)
    assert "chunks" in inspect(owner_engine).get_table_names(schema=SCHEMA)
