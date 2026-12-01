"""Fail-closed hiding inside row-level security: never-synced, stale and blocked sources, and ACLs
past `acl_valid_until`, are invisible on documents, on chunks and to search on both paths."""

from datetime import timedelta

import pytest
from conftest import Dsns
from factories import add_document, add_source
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from permission_aware_rag.connectors.fake.world import NOW
from permission_aware_rag.db import scoped
from permission_aware_rag.doctor import PROBLEMS_SQL, warnings
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending
from permission_aware_rag.query.search import search
from permission_aware_rag.sync import freshness

pytestmark = pytest.mark.usefixtures("clean_db")

ALICE = "user:alice@kestrel.example"
EMBED = HashEmbedder()


def seen(query_engine: Engine) -> dict[str, set[str]]:
    """What alice sees, per table and per search path (external ids)."""
    with scoped(query_engine, [ALICE]) as conn:
        docs = set(conn.execute(text("SELECT external_id FROM parag.documents")).scalars())
        chunk_docs = set(
            conn.execute(text("SELECT DISTINCT document_id FROM parag.chunks")).scalars()
        )
    vec = EMBED.embed(["budget"])[0]
    out = {"documents": docs, "chunks": {str(d) for d in chunk_docs}}
    for path in ("exact", "hnsw"):
        out[path] = {
            h.external_id for h in search(query_engine, [ALICE], vec, k=10, path=path).hits
        }
    return out


def nothing(query_engine: Engine) -> bool:
    return not any(seen(query_engine).values())


@pytest.fixture
def one_doc(ingest_engine: Engine) -> int:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive")
        doc_id = add_document(conn, "gdrive", "budget", "Budget", [ALICE], ["budget is 1.2M"])
    embed_pending(ingest_engine, EMBED)
    return doc_id


def test_a_fresh_source_is_visible(one_doc: int, query_engine: Engine) -> None:
    s = seen(query_engine)
    assert s["documents"] == s["exact"] == s["hnsw"] == {"budget"}
    assert s["chunks"] == {str(one_doc)}


def test_a_never_synced_source_is_hidden(ingest_engine: Engine, query_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive", fresh=False)
        add_document(conn, "gdrive", "budget", "Budget", [ALICE], ["budget is 1.2M"])
    embed_pending(ingest_engine, EMBED)
    assert nothing(query_engine)
    with ingest_engine.begin() as conn:
        freshness.ensure_state(conn, "gdrive")  # rows, but nothing has vouched yet
        assert freshness.hidden_sources(conn) == ["gdrive"]
    assert nothing(query_engine)


@pytest.mark.parametrize("kind", freshness.KINDS)
def test_one_stale_kind_hides_the_whole_source(
    kind: str, one_doc: int, ingest_engine: Engine, owner_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        freshness.set_max_age(conn, "gdrive", kind, timedelta(minutes=10))  # type: ignore[arg-type]
    assert not nothing(query_engine)
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, NOW + timedelta(minutes=10))  # exactly max_age: stale
    assert nothing(query_engine)
    with ingest_engine.begin() as conn:
        assert freshness.hidden_sources(conn) == ["gdrive"]
        freshness.vouch(conn, "gdrive", [kind], NOW + timedelta(minutes=10))  # type: ignore[list-item]
    assert not nothing(query_engine)


def test_a_blocked_source_is_hidden(
    one_doc: int, ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        freshness.block(conn, "gdrive", "mass-delete guard")
    assert nothing(query_engine)
    with ingest_engine.begin() as conn:
        assert freshness.unblock(conn, "gdrive")
    assert not nothing(query_engine)


def test_an_expired_acl_is_hidden_until_resynced(
    one_doc: int, ingest_engine: Engine, owner_engine: Engine, query_engine: Engine
) -> None:
    def set_until(when: object) -> None:
        with ingest_engine.begin() as conn:
            conn.execute(
                text("UPDATE parag.documents SET acl_valid_until = :w WHERE id = :id"),
                {"w": when, "id": one_doc},
            )

    set_until(NOW + timedelta(hours=1))
    assert not nothing(query_engine)
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, NOW + timedelta(hours=1))  # the expiry moment itself
    assert nothing(query_engine)
    set_until(NOW + timedelta(hours=3))  # a sync found a later expiry
    assert not nothing(query_engine)
    set_until(None)
    assert not nothing(query_engine)


def test_chunk_copies_follow_the_document(one_doc: int, ingest_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        conn.execute(
            text("UPDATE parag.documents SET acl_valid_until = :w WHERE id = :id"),
            {"w": NOW + timedelta(hours=5), "id": one_doc},
        )
        rows = conn.execute(
            text("SELECT source, acl_valid_until FROM parag.chunks WHERE document_id = :id"),
            {"id": one_doc},
        ).all()
        # whatever a writer claims, a new chunk takes its document's values
        conn.execute(
            text(
                "INSERT INTO parag.chunks (document_id, ordinal, text, acl_principals, source, "
                "acl_valid_until) VALUES (:id, 9, 'x', '{public:gdrive}', 'github', NULL)"
            ),
            {"id": one_doc},
        )
        smuggled = conn.execute(
            text(
                "SELECT source, acl_valid_until, acl_principals FROM parag.chunks "
                "WHERE document_id = :id AND ordinal = 9"
            ),
            {"id": one_doc},
        ).one()
    assert [tuple(r) for r in rows] == [("gdrive", NOW + timedelta(hours=5))]
    assert tuple(smuggled) == ("gdrive", NOW + timedelta(hours=5), [ALICE])


def test_only_the_owner_can_move_the_clock(ingest_engine: Engine, query_engine: Engine) -> None:
    for engine in (ingest_engine, query_engine):
        with pytest.raises(ProgrammingError, match="permission denied"), engine.begin() as conn:
            freshness.freeze_clock(conn, NOW - timedelta(days=365))


def test_the_query_role_reads_no_sync_tables(query_engine: Engine) -> None:
    for sql in (
        "SELECT * FROM parag.sync_state",
        "SELECT * FROM parag.sync_block",
        "UPDATE parag.sync_state SET fresh_as_of = now()",
        "INSERT INTO parag.sync_block (source, reason) VALUES ('gdrive', 'x')",
        "DELETE FROM parag.sync_block",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"), query_engine.begin() as c:
            c.execute(text(sql))
    with query_engine.connect() as conn:  # but it may ask which sources are hidden
        assert conn.execute(text("SELECT parag.hidden_sources()")).scalar_one() == []


def test_doctor_notes_a_frozen_clock_and_hidden_sources(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    with ingest_engine.begin() as conn:
        add_source(conn, "gdrive", fresh=False)
    with query_engine.connect() as conn:
        notes = warnings(conn)
    assert any("frozen" in n for n in notes)
    assert any("gdrive is hidden" in n for n in notes)


@pytest.mark.parametrize(
    "using",
    [
        "acl_principals && (SELECT parag.current_principals())",  # the phase-1 policy
        "acl_principals && (SELECT parag.current_principals()) "
        "AND source <> ALL ((SELECT parag.hidden_sources())::text[])",  # expiry forgotten
    ],
)
def test_doctor_refuses_a_policy_without_the_fail_closed_conditions(dsns: Dsns, using: str) -> None:
    eng = create_engine(dsns.superuser, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            trans = conn.begin()
            conn.execute(text("DROP POLICY query_read ON parag.chunks"))
            conn.execute(
                text(
                    f"CREATE POLICY query_read ON parag.chunks FOR SELECT TO parag_query "
                    f"USING ({using})"
                )
            )
            conn.execute(text("SET LOCAL ROLE t_query"))
            problems = [str(r[0]) for r in conn.execute(text(PROBLEMS_SQL))]
            trans.rollback()
    finally:
        eng.dispose()
    assert "no read policy for parag_query on parag.chunks" in problems
