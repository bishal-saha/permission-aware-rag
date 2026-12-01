"""Database fixtures.

One Postgres (pgvector) container per test session, or an existing server via PARAG_TEST_DSN (a
superuser DSN; a fresh database is created on it). The schema is migrated by a NON-superuser owner,
because superusers skip row-level security and would make every RLS test meaningless.

Login users created for the tests:
    t_owner   owns the database and the tables; runs migrations
    t_query   member of parag_query only
    t_ingest  member of parag_ingest only
"""

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.pool import NullPool

from permission_aware_rag.connectors.fake.world import NOW
from permission_aware_rag.store import migrate

DEFAULT_IMAGE = "pgvector/pgvector:0.8.7-pg18"
PASSWORD = "test-only-password"  # noqa: S105 - throwaway container credentials


@dataclass(frozen=True)
class Dsns:
    superuser: str
    owner: str
    query: str
    ingest: str


def _as(url: str, user: str, database: str) -> str:
    return (
        make_url(url)
        .set(username=user, password=PASSWORD, database=database)
        .render_as_string(hide_password=False)
    )


@pytest.fixture(scope="session")
def server_dsn() -> Iterator[str]:
    dsn = os.environ.get("PARAG_TEST_DSN")
    if dsn:
        yield dsn
        return
    from testcontainers.community.postgres import PostgresContainer

    image = os.environ.get("PARAG_TEST_IMAGE", DEFAULT_IMAGE)
    # A throwaway database: durability buys nothing here, and the leak test commits thousands of
    # small syncs, so fsync would dominate its run time.
    container = PostgresContainer(image, driver="psycopg").with_command(
        "-c fsync=off -c synchronous_commit=off -c full_page_writes=off"
    )
    with container as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def dsns(server_dsn: str) -> Iterator[Dsns]:
    database = f"parag_test_{uuid.uuid4().hex[:8]}"
    su = create_engine(server_dsn, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with su.connect() as conn:
        for name in ("t_query", "t_ingest", "t_bypass", "t_extra", "t_owner"):
            conn.execute(text(f"DROP ROLE IF EXISTS {name}"))
        conn.execute(text(f"CREATE ROLE t_owner LOGIN CREATEROLE PASSWORD '{PASSWORD}'"))
        conn.execute(text(f"CREATE DATABASE {database} OWNER t_owner"))
    su.dispose()
    su_db = make_url(server_dsn).set(database=database).render_as_string(hide_password=False)
    # Creating the extension needs a superuser; everything else is done by the owner.
    ext = create_engine(su_db, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with ext.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    ext.dispose()

    owner = _as(server_dsn, "t_owner", database)
    migrate.upgrade(owner)
    # The superuser (not the owner) creates the logins: on a reused server parag_query may
    # predate this t_owner, which then has no right to grant it.
    su = create_engine(server_dsn, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with su.connect() as conn:
        conn.execute(text(f"CREATE ROLE t_query LOGIN PASSWORD '{PASSWORD}' IN ROLE parag_query"))
        conn.execute(text(f"CREATE ROLE t_ingest LOGIN PASSWORD '{PASSWORD}' IN ROLE parag_ingest"))
    yield Dsns(
        superuser=su_db,
        owner=owner,
        query=_as(server_dsn, "t_query", database),
        ingest=_as(server_dsn, "t_ingest", database),
    )
    # Leave a shared server (PARAG_TEST_DSN) as we found it, so the next run can start clean.
    with su.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"))
        for name in ("t_query", "t_ingest", "t_bypass", "t_extra", "t_owner"):
            conn.execute(text(f"DROP ROLE IF EXISTS {name}"))
    su.dispose()


def _engine(url: str) -> Iterator[Engine]:
    engine = create_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def owner_engine(dsns: Dsns) -> Iterator[Engine]:
    yield from _engine(dsns.owner)


@pytest.fixture(scope="session")
def ingest_engine(dsns: Dsns) -> Iterator[Engine]:
    yield from _engine(dsns.ingest)


@pytest.fixture(scope="session")
def query_engine(dsns: Dsns) -> Iterator[Engine]:
    yield from _engine(dsns.query)


@pytest.fixture
def clean_db(owner_engine: Engine) -> Iterator[None]:
    """Empty every table before the test (TRUNCATE is not subject to RLS), and freeze the database
    clock at the fake world's NOW: the fakes' planted expiries are relative to it, and a test must
    not depend on the wall clock."""
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE parag.chunks, parag.documents, parag.identity_links, "
                "parag.memberships, parag.sources, parag.embedding_index, "
                "parag.principal_stats RESTART IDENTITY CASCADE; "
                "UPDATE parag.chunk_stats SET chunks = 0"
            )
        )
        conn.execute(text("UPDATE parag.sync_clock SET frozen_at = :now"), {"now": NOW})
    yield


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Any test that uses a database fixture is a db test (so `-m "not db"` skips it).
    db_fixtures = {"dsns", "owner_engine", "ingest_engine", "query_engine", "clean_db"}
    for item in items:
        if db_fixtures & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.db)
