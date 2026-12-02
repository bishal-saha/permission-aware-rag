"""Phase-4 review findings, each pinned by a test (devlogs/2026-12-02_phase-4-sync-engine.md)."""

from datetime import timedelta

import pytest
from sqlalchemy import Engine, text
from test_full_sync import ALICE, BOB, Doc, ListConnector, visible

from permission_aware_rag.connectors.base import Acl, Change, ChangeKind, DocumentGone
from permission_aware_rag.connectors.fake.world import NOW
from permission_aware_rag.jobs import Job, Runtime, run_job
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import SyncPolicy, reconcile, sync_changes, sync_identity

pytestmark = pytest.mark.usefixtures("clean_db")


def doc(content: str, *principals: str) -> Doc:
    return Doc(content.title(), content, Acl(frozenset(principals)))


def hidden(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return freshness.hidden_sources(conn)


# --- 2. a narrowing mapping change hides the source until a reconcile applies it -------------


class Mapped(ListConnector):
    mapping_key: str = "wide"


def test_a_changed_mapping_hides_the_source_until_reconciled(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    c = Mapped(docs={"d1": doc("x", ALICE)})
    with ingest_engine.begin() as conn:
        reconcile(conn, c)
    c.mapping_key = "narrow"  # e.g. include_link_shares switched off
    for run in (sync_changes, sync_identity):
        with ingest_engine.begin() as conn:
            assert run(conn, c).needs_reconcile
        assert hidden(ingest_engine) == ["list"]
        assert visible(query_engine, [ALICE]) == {}
    with ingest_engine.begin() as conn:
        reconcile(conn, c)
    assert hidden(ingest_engine) == []
    with ingest_engine.begin() as conn:  # and the new key is the one remembered
        assert not sync_changes(conn, c).needs_reconcile


def test_the_drive_connector_has_a_mapping_key() -> None:
    from permission_aware_rag.connectors.fake.drive import DriveConnector, FakeDrive

    d = FakeDrive("kestrel.example", NOW)
    assert DriveConnector(d).mapping_key != DriveConnector(d, include_link_shares=True).mapping_key


# --- 3. a lagging feed vouches for less ----------------------------------------------------


class Lagging(ListConnector):
    feed_lag = timedelta(minutes=5)


def test_a_changes_pass_vouches_for_its_start_minus_the_feed_lag(
    ingest_engine: Engine, owner_engine: Engine
) -> None:
    c = Lagging(docs={"d1": doc("x", ALICE)})
    with ingest_engine.begin() as conn:
        reconcile(conn, c)
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, NOW + timedelta(hours=1))
    with ingest_engine.begin() as conn:
        sync_changes(conn, c)
        fresh = conn.execute(
            text(
                "SELECT fresh_as_of FROM parag.sync_state WHERE source = 'list' "
                "AND kind = 'changes'"
            )
        ).scalar_one()
    assert fresh == NOW + timedelta(minutes=55)


# --- 5. a failure is recorded with the configured limits and never masked ---------------------


def test_a_first_pass_that_fails_is_reported_as_itself(ingest_engine: Engine) -> None:
    c = ListConnector(source="fresh", docs={"d1": doc("x", ALICE)}, fail_on="d1")
    strict = SyncPolicy(max_age=dict.fromkeys(freshness.KINDS, timedelta(minutes=2)))
    with pytest.raises(RuntimeError, match="source went away"):  # not an IntegrityError
        run_job(Job("reconcile", "fresh"), Runtime(ingest_engine, {"fresh": c}, policy=strict))
    with ingest_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT kind, max_age, last_error FROM parag.sync_state WHERE source = 'fresh'")
        ).all()
    assert {r.max_age for r in rows} == {timedelta(minutes=2)}
    assert {r.kind: r.last_error for r in rows}["reconcile"] == "RuntimeError: source went away"


# --- 6. the clock moves within a transaction --------------------------------------------------


def test_the_clock_is_per_statement(owner_engine: Engine, ingest_engine: Engine) -> None:
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, None)
    with ingest_engine.begin() as conn:
        first = freshness.clock(conn)
        conn.execute(text("SELECT pg_sleep(0.02)"))
        assert freshness.clock(conn) > first


# --- 7. a document gone between listing and reading is a deletion, not a failed pass ----------


class VanishesWhenRead(ListConnector):
    def fetch_acl(self, external_id: str) -> Acl:
        if external_id == "d2" and self.docs.get("d2") is not None and self.events:
            del self.docs["d2"]
            raise DocumentGone(external_id)
        return super().fetch_acl(external_id)


def test_a_document_gone_mid_pass_is_deleted(ingest_engine: Engine, query_engine: Engine) -> None:
    c = VanishesWhenRead(docs={"d1": doc("one", ALICE), "d2": doc("two", ALICE)})
    with ingest_engine.begin() as conn:
        reconcile(conn, c)
    c.events.append(Change(ChangeKind.PERMISSIONS, "d2"))  # arms the vanishing
    c.docs["d1"].acl = Acl(frozenset({BOB}))
    with ingest_engine.begin() as conn:
        report = reconcile(conn, c)
    assert (report.deleted, report.acl_updated) == (1, 1)
    assert visible(query_engine, [ALICE]) == {}


# --- concurrency: passes refuse snapshot isolation ------------------------------------------


def test_passes_need_read_committed(ingest_engine: Engine) -> None:
    c = ListConnector(docs={"d1": doc("x", ALICE)})
    with ingest_engine.connect() as conn:
        conn = conn.execution_options(isolation_level="REPEATABLE READ")
        with conn.begin(), pytest.raises(RuntimeError, match="READ COMMITTED"):
            reconcile(conn, c)
