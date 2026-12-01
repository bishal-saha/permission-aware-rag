"""Regression tests for the phase-1 independent review (p1-s09). Each one failed before its fix."""

from collections.abc import Iterator

import pytest
from conftest import PASSWORD, Dsns, _as
from factories import add_document, add_source
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from permission_aware_rag.db import scoped
from permission_aware_rag.doctor import check_query_role
from permission_aware_rag.principals import InvalidPrincipal, Principal

ALICE = "user:alice@kestrel.example"
BOB = "user:bob@kestrel.example"
ALL_CHUNKS = text("SELECT text FROM parag.chunks ORDER BY text")


@pytest.fixture
def doc(clean_db: None, ingest_engine: Engine) -> int:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
        return add_document(conn, "gdrive", "d1", "Doc", [ALICE], ["one", "two"])


# --- finding 1: a chunk's ACL is always its document's ACL --------------------------------------


def test_chunk_cannot_be_wider_than_its_document(
    doc: int, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO parag.chunks (document_id, ordinal, text, acl_principals) "
                "VALUES (:d, 9, 'sneaky', ARRAY[:bob])"
            ),
            {"d": doc, "bob": BOB},
        )
    with scoped(query_engine, [BOB]) as conn:
        assert conn.execute(ALL_CHUNKS).all() == []


def test_revoking_a_document_revokes_its_chunks(
    doc: int, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        conn.execute(text("UPDATE parag.documents SET acl_principals = ARRAY[:bob]"), {"bob": BOB})
    with scoped(query_engine, [ALICE]) as conn:
        assert conn.execute(ALL_CHUNKS).all() == []
    with scoped(query_engine, [BOB]) as conn:
        assert list(conn.execute(ALL_CHUNKS).scalars()) == ["one", "two"]


def test_updating_a_chunk_acl_directly_is_overridden(
    doc: int, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        conn.execute(text("UPDATE parag.chunks SET acl_principals = ARRAY[:bob]"), {"bob": BOB})
    with scoped(query_engine, [BOB]) as conn:
        assert conn.execute(ALL_CHUNKS).all() == []


# --- finding 2: doctor checks that RLS is actually on ------------------------------------------


@pytest.fixture
def owner_conn(dsns: Dsns) -> Iterator[Connection]:
    """A superuser transaction that changes the schema, then acts as t_query; always rolled back."""
    eng = create_engine(dsns.superuser, poolclass=NullPool)
    with eng.connect() as conn:
        trans = conn.begin()
        yield conn
        trans.rollback()
    eng.dispose()


@pytest.mark.parametrize(
    ("ddl", "problem"),
    [
        (
            "ALTER TABLE parag.chunks DISABLE ROW LEVEL SECURITY",
            "row-level security is off on parag.chunks",
        ),
        (
            "ALTER TABLE parag.documents NO FORCE ROW LEVEL SECURITY",
            "row-level security is not forced on parag.documents",
        ),
        (
            "DROP POLICY query_read ON parag.chunks",
            "no read policy for parag_query on parag.chunks",
        ),
        (
            "CREATE POLICY wide ON parag.chunks FOR SELECT TO parag_query USING (true)",
            "extra policy on parag.chunks: wide",
        ),
        (
            "ALTER TABLE parag.chunks DISABLE TRIGGER chunks_acl_from_document",
            "trigger chunks_acl_from_document is missing or disabled",
        ),
        (
            "DROP TRIGGER documents_acl_to_chunks ON parag.documents",
            "trigger documents_acl_to_chunks is missing or disabled",
        ),
    ],
)
def test_doctor_sees_rls_switched_off(owner_conn: Connection, ddl: str, problem: str) -> None:
    owner_conn.execute(text(ddl))
    owner_conn.execute(text("SET LOCAL ROLE t_query"))
    assert problem in check_query_role_on(owner_conn)


def check_query_role_on(conn: Connection) -> list[str]:
    """Run the doctor SQL inside an open transaction (DDL above is not committed)."""
    from permission_aware_rag.doctor import PROBLEMS_SQL

    return [str(r[0]) for r in conn.execute(text(PROBLEMS_SQL))]


# --- finding 3: more ways around RLS ------------------------------------------------------------


@pytest.mark.parametrize(
    ("grant", "problem"),
    [
        ("GRANT pg_read_server_files TO {u}", "can use pg_read_server_files"),
        ("GRANT pg_execute_server_program TO {u}", "can use pg_execute_server_program"),
        ("GRANT INSERT ON parag.memberships TO {u}", "can write to parag.memberships"),
        ("GRANT UPDATE ON parag.identity_state TO {u}", "can write to parag.identity_state"),
        ("GRANT SELECT ON parag.identity_links TO {u}", "can read parag.identity_links"),
        ("ALTER ROLE {u} CREATEROLE", "has CREATEROLE"),
        ("GRANT CREATE ON SCHEMA parag TO {u}", "can create objects in schema parag"),
    ],
)
def test_doctor_flags_more_escalations(dsns: Dsns, grant: str, problem: str) -> None:
    su = create_engine(dsns.superuser, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with su.connect() as conn:
        conn.execute(text("DROP ROLE IF EXISTS t_extra"))
        conn.execute(text(f"CREATE ROLE t_extra LOGIN PASSWORD '{PASSWORD}' IN ROLE parag_query"))
        conn.execute(text(grant.format(u="t_extra")))
    eng = create_engine(
        _as(dsns.query, "t_extra", dsns.query.rsplit("/", 1)[1]), poolclass=NullPool
    )
    try:
        with eng.connect() as conn:
            assert any(p.startswith(problem) for p in check_query_role(conn))
    finally:
        eng.dispose()
        with su.connect() as conn:
            conn.execute(text("DROP OWNED BY t_extra"))
            conn.execute(text("DROP ROLE t_extra"))
        su.dispose()


# --- finding 4: whitespace cannot merge two principals ------------------------------------------


@pytest.mark.parametrize(
    "text_", ["group:gdrive:eng ", "group:gdrive: eng", "repo-team:org/team ", "group:gdrive: "]
)
def test_edge_whitespace_is_rejected(text_: str) -> None:
    with pytest.raises(InvalidPrincipal):
        Principal.parse(text_)


def test_setting_is_not_trimmed_in_sql(doc: int, query_engine: Engine) -> None:
    with query_engine.connect() as conn, conn.begin():
        conn.execute(text("SELECT set_config('parag.principals', :v, true)"), {"v": ALICE + " "})
        assert conn.execute(ALL_CHUNKS).all() == []


# --- finding 5: the unset case really is unset --------------------------------------------------


@pytest.mark.usefixtures("doc")
def test_truly_unset_setting_sees_nothing(dsns: Dsns) -> None:
    eng = create_engine(dsns.query, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(text("SELECT current_setting('parag.principals', true)")).scalar_one()
                is None
            )
            assert conn.execute(ALL_CHUNKS).all() == []
    finally:
        eng.dispose()


# --- finding 7: more RLS edge cases -------------------------------------------------------------


def test_many_executions_with_different_principals(doc: int, query_engine: Engine) -> None:
    """Past psycopg's prepare threshold (5), a cached plan must not keep one user's principals."""
    for i in range(12):
        who = ALICE if i % 2 == 0 else BOB
        with scoped(query_engine, [who]) as conn:
            got = conn.execute(ALL_CHUNKS).all()
        assert len(got) == (2 if who == ALICE else 0), i


def test_empty_acl_is_visible_to_nobody(
    clean_db: None, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
        add_document(conn, "gdrive", "d", "Nobody", [], ["hidden"])
    with scoped(query_engine, [ALICE, "public:gdrive", "domain:kestrel.example"]) as conn:
        assert conn.execute(ALL_CHUNKS).all() == []


def test_public_acl_is_visible_to_holders_of_public(
    clean_db: None, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "github")
        add_document(conn, "github", "r", "Public repo", ["public:github"], ["open"])
    with scoped(query_engine, ["public:github"]) as conn:
        assert len(conn.execute(ALL_CHUNKS).all()) == 1
    with scoped(query_engine, ["public:gdrive"]) as conn:
        assert conn.execute(ALL_CHUNKS).all() == []


def test_null_acl_element_is_rejected(clean_db: None, ingest_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
    with pytest.raises(DBAPIError, match="check constraint"), ingest_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO parag.documents (source, external_id, title, acl_principals) "
                "VALUES ('gdrive', 'x', 'x', ARRAY[NULL::text])"
            )
        )


def test_commit_inside_scope_drops_the_principals(doc: int, query_engine: Engine) -> None:
    with scoped(query_engine, [ALICE]) as conn:
        conn.commit()
        assert conn.execute(ALL_CHUNKS).all() == []


# --- finding 9: malformed memberships cannot be stored ------------------------------------------


@pytest.mark.parametrize(
    ("member", "group_id"),
    [
        ("alice", "group:gdrive:eng"),
        (ALICE, "user:bob@kestrel.example"),
        (ALICE, "group:gdrive:a\nb"),
    ],
)
def test_memberships_reject_malformed_principals(
    clean_db: None, ingest_engine: Engine, member: str, group_id: str
) -> None:
    with pytest.raises(DBAPIError, match="check constraint"), ingest_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO parag.memberships VALUES (:m, :g)"), {"m": member, "g": group_id}
        )


# --- finding 6: a membership change committed during expansion is never cached as current --------


def test_change_committed_right_after_expand_is_not_served_stale(
    clean_db: None, ingest_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permission_aware_rag.identity import cache as cache_module
    from permission_aware_rag.identity.cache import PrincipalCache
    from permission_aware_rag.identity.graph import add_membership, remove_membership
    from permission_aware_rag.principals import group, user

    eng_group = group("gdrive", "eng")
    with ingest_engine.begin() as c:
        add_source(c, "gdrive")
        add_membership(c, user("alice@kestrel.example"), eng_group)

    real_expand = cache_module.expand
    revoked = False

    def expand_then_revoke(conn: Connection, email: str) -> frozenset[str]:
        nonlocal revoked
        result = real_expand(conn, email)
        if not revoked:  # another process revokes just after we expanded
            revoked = True
            with ingest_engine.begin() as other:
                remove_membership(other, user("alice@kestrel.example"), eng_group)
        return result

    monkeypatch.setattr(cache_module, "expand", expand_then_revoke)
    cache = PrincipalCache(ttl_s=3600)
    with ingest_engine.connect() as conn:
        assert str(eng_group) in cache.get(conn, "alice@kestrel.example")  # the old truth
        conn.rollback()
        assert str(eng_group) not in cache.get(conn, "alice@kestrel.example")
