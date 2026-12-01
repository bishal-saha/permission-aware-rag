"""Phase-2 review findings, each reproduced by a test that failed before its fix."""

import threading
import time

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from test_full_sync import ALICE, BOB, Doc, ListConnector, visible

from permission_aware_rag.connectors.base import Acl, ConnectorError
from permission_aware_rag.connectors.fake.world import OUTSIDERS, kestrel_world, sync_world
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.leakcheck import check
from permission_aware_rag.sync.full import full_sync

pytestmark = pytest.mark.usefixtures("clean_db")


def test_check_sees_a_chunk_whose_acl_drifted_from_its_document(
    owner_engine: Engine, ingest_engine: Engine, query_engine: Engine
) -> None:
    """Finding 1: the chunk half of the check joined documents, so RLS on documents hid a chunk
    readable on its own."""
    world = kestrel_world(7, people=8, documents=30)
    with ingest_engine.begin() as conn:
        sync_world(conn, world)
    victim = world.drive.document_ids()[0]
    stranger = "user:" + OUTSIDERS[0]
    with owner_engine.begin() as conn:
        conn.execute(text("ALTER TABLE parag.chunks DISABLE TRIGGER chunks_acl_from_document"))
    try:
        with ingest_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE parag.chunks SET acl_principals = ARRAY[:p] WHERE document_id = "
                    "(SELECT id FROM parag.documents WHERE source = 'gdrive' "
                    "AND external_id = :e)"
                ),
                {"p": stranger, "e": victim},
            )
    finally:
        with owner_engine.begin() as conn:
            conn.execute(text("ALTER TABLE parag.chunks ENABLE TRIGGER chunks_acl_from_document"))
    report = check(query_engine, PrincipalCache(), world.check_emails(), world.oracles())
    assert [(v.email, v.table) for v in report.leaks] == [(OUTSIDERS[0], "chunks")]


def test_full_sync_repairs_an_acl_changed_behind_its_back(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    """Finding 4: a stored ACL edited out of band (digest unchanged) must be repaired."""
    conn_ = ListConnector(docs={"a": Doc("Budget", "1.2M", Acl(frozenset({ALICE})))})
    with ingest_engine.begin() as conn:
        full_sync(conn, conn_)
        conn.execute(text("UPDATE parag.documents SET acl_principals = ARRAY[:a, :b]"),
                     {"a": ALICE, "b": BOB})  # fmt: skip
    assert "a" in visible(query_engine, [BOB])
    with ingest_engine.begin() as conn:
        report = full_sync(conn, conn_)
    assert report.acl_updated == 1
    assert visible(query_engine, [BOB]) == {}


def test_two_syncs_of_one_source_do_not_interleave(ingest_engine: Engine) -> None:
    """Finding 3: a second sync of the same source waits for the first (advisory lock)."""
    first = ListConnector(docs={"a": Doc("A", "x", Acl(frozenset({ALICE})))})
    with ingest_engine.connect() as holder:
        trans = holder.begin()
        full_sync(holder, first)
        with ingest_engine.connect() as other:
            with pytest.raises(OperationalError, match="lock timeout"), other.begin():
                other.execute(text("SET LOCAL lock_timeout = '200ms'"))
                full_sync(other, ListConnector())
        trans.rollback()


def test_other_sources_sync_concurrently(ingest_engine: Engine) -> None:
    """Different sources take different locks. (They do queue on the membership-version row when
    both register a source or change memberships; here both are registered first.)"""
    with ingest_engine.begin() as conn:
        full_sync(conn, ListConnector(source="one"))
        full_sync(conn, ListConnector(source="two"))
    done = threading.Event()
    with ingest_engine.connect() as holder:
        trans = holder.begin()
        full_sync(holder, ListConnector(source="one"))

        def other() -> None:
            with ingest_engine.begin() as conn:
                full_sync(conn, ListConnector(source="two"))
            done.set()

        t = threading.Thread(target=other)
        t.start()
        started = time.monotonic()
        assert done.wait(5), "a different source was blocked"
        assert time.monotonic() - started < 5
        trans.rollback()
        t.join()


@pytest.mark.parametrize(
    "principal",
    [
        "group:gdrive:all-staff",  # another source's group
        "public:gdrive",  # another source's public
        "group:git:eng",  # prefix of the source name, still another source
        "repo-team:kestrel/platform",  # not on ACLs in v1
    ],
)
def test_acl_principals_are_confined_to_the_source(ingest_engine: Engine, principal: str) -> None:
    """Finding 7: ACLs, like memberships, may only name this source's groups and public."""
    conn_ = ListConnector(source="github",
                          docs={"a": Doc("A", "x", Acl(frozenset({principal})))})  # fmt: skip
    with pytest.raises(ConnectorError), ingest_engine.begin() as conn:
        full_sync(conn, conn_)


def test_source_names_that_prefix_each_other_stay_apart(ingest_engine: Engine) -> None:
    git = ListConnector(source="git", memberships={(ALICE, "group:git:eng")})
    github = ListConnector(source="github", memberships={(BOB, "group:github:eng")})
    with ingest_engine.begin() as conn:
        full_sync(conn, git)
        full_sync(conn, github)
        github.memberships = set()
        full_sync(conn, github)
        rows = conn.execute(text("SELECT member, group_id FROM parag.memberships")).all()
    assert {tuple(r) for r in rows} == {(ALICE, "group:git:eng")}


def test_a_malformed_principal_is_dropped_not_fatal(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    """Finding 8: one bad row must not block every other change (a revocation) in the sync."""
    conn_ = ListConnector(
        docs={
            "a": Doc("A", "x", Acl(frozenset({ALICE, "user:Not An Email"}))),
            "b": Doc("B", "y", Acl(frozenset({BOB}))),
        },
        memberships={("user:Bad Member", "group:list:eng"), (ALICE, "group:list:eng")},
    )
    with ingest_engine.begin() as conn:
        report = full_sync(conn, conn_)
    assert report.rejected_principals == 2
    assert set(visible(query_engine, [ALICE])) == {"a"}
    conn_.docs["b"].acl = Acl()  # the revocation still goes through next time, bad row or not
    with ingest_engine.begin() as conn:
        full_sync(conn, conn_)
    assert visible(query_engine, [BOB]) == {}


def test_deleting_many_documents_uses_one_parameter(ingest_engine: Engine) -> None:
    """Finding 8: emptying a big source must not exceed the driver's bind-parameter limit."""
    with ingest_engine.begin() as conn:
        full_sync(conn, ListConnector())  # registers the source
        conn.execute(
            text(
                "INSERT INTO parag.documents (source, external_id, title, acl_principals) "
                "SELECT 'list', g::text, 'doc', '{}' FROM generate_series(1, 70000) g"
            )
        )
    with ingest_engine.begin() as conn:  # (confirmed past the mass-delete guard)
        assert full_sync(conn, ListConnector(), allow_mass_delete=True).deleted == 70_000
