"""The sync engine's passes: change feed, identity, reconcile, expiry sweep, mass-delete guard."""

from datetime import timedelta

import pytest
from sqlalchemy import Engine, text
from test_full_sync import ALICE, BOB, Doc, ListConnector, visible

from permission_aware_rag.connectors.base import (
    Acl,
    Change,
    ChangeBatch,
    ChangeKind,
    IdentityLink,
)
from permission_aware_rag.connectors.fake.world import NOW
from permission_aware_rag.ingest import parse as parse_module
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import (
    SyncPolicy,
    SyncReport,
    reconcile,
    sync_changes,
    sync_identity,
)

pytestmark = pytest.mark.usefixtures("clean_db")

EMBED = HashEmbedder()


def run(engine: Engine, pass_, connector: ListConnector, **kw: object) -> SyncReport:  # type: ignore[no-untyped-def]
    with engine.begin() as conn:
        report: SyncReport = pass_(conn, connector, **kw)
        return report


def doc(content: str, *principals: str, version: str | None = None) -> Doc:
    return Doc(content.title(), content, Acl(frozenset(principals)), version=version)


def row(engine: Engine, external_id: str) -> dict[str, object]:
    with engine.connect() as conn:
        r = conn.execute(
            text(
                "SELECT d.acl_principals, d.content_digest, d.acl_valid_until, "
                "count(c.id) AS chunks, count(c.embedding) AS embedded "
                "FROM parag.documents d LEFT JOIN parag.chunks c ON c.document_id = d.id "
                "WHERE d.external_id = :e GROUP BY d.id"
            ),
            {"e": external_id},
        ).one()
    return dict(r._mapping)


def state(engine: Engine, source: str = "list") -> dict[str, tuple[object, ...]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT kind, fresh_as_of, cursor FROM parag.sync_state WHERE source = :s"),
            {"s": source},
        ).all()
    return {r.kind: (r.fresh_as_of, r.cursor) for r in rows}


@pytest.fixture
def synced(ingest_engine: Engine) -> ListConnector:
    c = ListConnector(docs={"d1": doc("budget is 1.2M", ALICE), "d2": doc("handbook", ALICE, BOB)})
    run(ingest_engine, reconcile, c)
    embed_pending(ingest_engine, EMBED)
    c.content_reads.clear()
    return c


# ---- the change feed ---------------------------------------------------------------------------


def test_a_permission_event_rewrites_the_acl_and_nothing_else(
    synced: ListConnector, ingest_engine: Engine, query_engine: Engine
) -> None:
    before = row(ingest_engine, "d1")
    synced.docs["d1"].acl = Acl(frozenset({BOB}))
    synced.events.append(Change(ChangeKind.PERMISSIONS, "d1"))
    report = run(ingest_engine, sync_changes, synced)
    assert (report.acl_updated, report.content_updated, report.changes) == (1, 0, 1)
    assert synced.content_reads == []  # never fetched
    after = row(ingest_engine, "d1")
    assert after["acl_principals"] == [BOB]
    assert after["content_digest"] == before["content_digest"]
    assert after["embedded"] == after["chunks"] == before["chunks"]  # embeddings kept
    assert "d1" not in visible(query_engine, [ALICE])
    assert "d1" in visible(query_engine, [BOB])


def test_a_document_event_rereads_the_content(
    synced: ListConnector, ingest_engine: Engine, query_engine: Engine
) -> None:
    synced.docs["d1"].content = "budget is 1.1M"
    synced.events.append(Change(ChangeKind.DOCUMENT, "d1"))
    report = run(ingest_engine, sync_changes, synced)
    assert report.content_updated == 1
    assert visible(query_engine, [ALICE])["d1"] == "budget is 1.1M"
    assert row(ingest_engine, "d1")["embedded"] == 0  # to be embedded by the catch-up pass


def test_an_event_for_a_document_that_is_gone_deletes_it(
    synced: ListConnector, ingest_engine: Engine, query_engine: Engine
) -> None:
    del synced.docs["d1"]
    synced.events.append(Change(ChangeKind.PERMISSIONS, "d1"))  # whatever the event said
    assert run(ingest_engine, sync_changes, synced).deleted == 1
    assert set(visible(query_engine, [ALICE])) == {"d2"}


def test_a_new_document_is_read_in_full_even_from_a_permissions_event(
    synced: ListConnector, ingest_engine: Engine, query_engine: Engine
) -> None:
    synced.docs["d3"] = doc("new plan", ALICE)
    synced.events.append(Change(ChangeKind.PERMISSIONS, "d3"))
    assert run(ingest_engine, sync_changes, synced).added == 1
    assert visible(query_engine, [ALICE])["d3"] == "new plan"


def test_the_cursor_moves_only_when_the_pass_commits(
    synced: ListConnector, ingest_engine: Engine, query_engine: Engine
) -> None:
    cursor = state(ingest_engine)["changes"][1]
    synced.docs["d1"].content = "budget is 9M"
    synced.events.append(Change(ChangeKind.DOCUMENT, "d1"))
    synced.fail_on = "d1"
    with pytest.raises(RuntimeError, match="source went away"):
        run(ingest_engine, sync_changes, synced)
    assert state(ingest_engine)["changes"][1] == cursor  # nothing vouched, nothing skipped
    synced.fail_on = None
    assert run(ingest_engine, sync_changes, synced).content_updated == 1
    assert state(ingest_engine)["changes"][1] == "1"
    assert visible(query_engine, [ALICE])["d1"] == "budget is 9M"


class GappyConnector(ListConnector):
    def changes(self, since: str | None) -> ChangeBatch:
        batch = super().changes(since)
        return batch if since is None else ChangeBatch((), batch.cursor, complete=False)


def test_a_feed_that_cannot_say_asks_for_a_reconcile(ingest_engine: Engine) -> None:
    fresh = ListConnector(docs={"d1": doc("x", ALICE)})
    assert run(ingest_engine, sync_changes, fresh).needs_reconcile  # never reconciled: no cursor
    gappy = GappyConnector(docs={"d1": doc("x", ALICE)})
    run(ingest_engine, reconcile, gappy)
    before = state(ingest_engine)
    assert run(ingest_engine, sync_changes, gappy).needs_reconcile
    assert state(ingest_engine) == before  # vouched for nothing


def test_an_identity_event_runs_the_identity_pass_with_acls(ingest_engine: Engine) -> None:
    c = ListConnector(
        docs={"d1": Doc("R", "readme", Acl(source_users=frozenset({"u1"})))},
        links={IdentityLink("u1", "alice@kestrel.example", verified=True)},
        acl_depends_on_identity=True,
    )
    run(ingest_engine, reconcile, c)
    assert row(ingest_engine, "d1")["acl_principals"] == [ALICE]
    c.links = {IdentityLink("u1", "alice@kestrel.example", verified=False)}
    c.events.append(Change(ChangeKind.IDENTITY))
    report = run(ingest_engine, sync_changes, c)
    assert report.identity_changed and report.acl_updated == 1
    assert row(ingest_engine, "d1")["acl_principals"] == []


def test_the_identity_poll_rereads_acls_when_a_link_changes(ingest_engine: Engine) -> None:
    c = ListConnector(
        docs={"d1": Doc("R", "readme", Acl(source_users=frozenset({"u1"})))},
        links={IdentityLink("u1", "alice@kestrel.example", verified=True)},
    )
    run(ingest_engine, reconcile, c)
    c.links = {IdentityLink("u1", "bob@kestrel.example", verified=True)}  # the login changed hands
    c.content_reads.clear()
    report = run(ingest_engine, sync_identity, c)
    assert report.identity_changed and report.acl_updated == 1
    assert row(ingest_engine, "d1")["acl_principals"] == [BOB]
    assert c.content_reads == []
    assert run(ingest_engine, sync_identity, c).acl_updated == 0  # nothing changed: no ACL pass


# ---- expiry ------------------------------------------------------------------------------------


def test_the_sweep_rereads_acls_whose_grant_expired(
    ingest_engine: Engine, owner_engine: Engine, query_engine: Engine
) -> None:
    expiring = Acl(frozenset({ALICE}), valid_until=NOW + timedelta(hours=1))
    c = ListConnector(docs={"d1": Doc("B", "budget", expiring)})
    run(ingest_engine, reconcile, c)
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, NOW + timedelta(hours=1))
    with ingest_engine.begin() as conn:  # the reconcile's freshness is still good
        for kind in freshness.KINDS:
            freshness.set_max_age(conn, "list", kind, timedelta(days=1))
    assert "d1" not in visible(query_engine, [ALICE])  # hidden by row-level security at once
    c.docs["d1"].acl = Acl(frozenset({ALICE}), valid_until=NOW + timedelta(hours=5))  # renewed
    report = run(ingest_engine, sync_changes, c)
    assert report.expired == 1 and report.acl_updated == 1
    assert c.content_reads[-1:] == ["d1"]  # (read once, by the initial reconcile)
    assert "d1" in visible(query_engine, [ALICE])


# ---- reconcile ---------------------------------------------------------------------------------


def test_reconcile_skips_content_whose_version_is_unchanged(
    ingest_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = ListConnector(docs={"d1": doc("one", ALICE, version="v1"), "d2": doc("two", ALICE)})
    run(ingest_engine, reconcile, c)
    c.content_reads.clear()
    run(ingest_engine, reconcile, c)
    assert c.content_reads == ["d2"]  # no version: always read
    c.docs["d1"].version = "v2"
    c.content_reads.clear()
    run(ingest_engine, reconcile, c)
    assert sorted(c.content_reads) == ["d1", "d2"]
    monkeypatch.setattr(parse_module, "PARSER_VERSION", "p-next")  # parag's side changed
    c.content_reads.clear()
    run(ingest_engine, reconcile, c)
    assert sorted(c.content_reads) == ["d1", "d2"]


def test_reconcile_vouches_with_its_start_time_and_the_cursor_before_listing(
    ingest_engine: Engine, owner_engine: Engine
) -> None:
    c = ListConnector(docs={"d1": doc("x", ALICE)}, events=[Change(ChangeKind.DOCUMENT, "d1")])
    run(ingest_engine, reconcile, c)
    s = state(ingest_engine)
    assert set(s) == set(freshness.KINDS)
    assert all(fresh == NOW for fresh, _ in s.values())
    assert s["changes"][1] == "1"
    with ingest_engine.begin() as conn:
        assert freshness.hidden_sources(conn) == []


class RevokedRightAfterRead(ListConnector):
    """The source revokes d1 just after the reconcile has read its ACL (once)."""

    flipped = False

    def fetch_acl(self, external_id: str) -> Acl:
        acl = super().fetch_acl(external_id)
        if not self.flipped:
            self.flipped = True
            self.docs["d1"].acl = Acl(frozenset({BOB}))
            self.events.append(Change(ChangeKind.PERMISSIONS, "d1"))
        return acl


def test_a_change_during_reconcile_is_not_lost(ingest_engine: Engine, query_engine: Engine) -> None:
    c = RevokedRightAfterRead(docs={"d1": doc("x", ALICE)})
    run(ingest_engine, reconcile, c)
    assert set(visible(query_engine, [ALICE])) == {"d1"}  # the reconcile saw the old ACL
    assert state(ingest_engine)["changes"][1] == "0"  # its cursor predates the revocation
    run(ingest_engine, sync_changes, c)
    assert visible(query_engine, [ALICE]) == {}
    assert set(visible(query_engine, [BOB])) == {"d1"}


# ---- the mass-delete guard -------------------------------------------------------------------


def test_the_guard_holds_deletes_hides_the_source_and_keeps_the_rest(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    docs = {f"d{i}": doc(f"doc {i}", ALICE) for i in range(100)}
    c = ListConnector(docs=dict(docs))
    run(ingest_engine, reconcile, c)
    for i in range(60):
        del c.docs[f"d{i}"]
    c.docs["d99"].acl = Acl(frozenset({BOB}))  # a revocation in the same pass
    report = run(ingest_engine, reconcile, c)
    assert (report.held_deletes, report.deleted, report.acl_updated) == (60, 0, 1)
    assert report.blocked
    assert visible(query_engine, [ALICE]) == {} and visible(query_engine, [BOB]) == {}
    with ingest_engine.begin() as conn:
        assert freshness.hidden_sources(conn) == ["list"]
        assert conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one() == 100
        assert conn.execute(
            text("SELECT acl_principals FROM parag.documents WHERE external_id = 'd99'")
        ).scalar_one() == [BOB]
    assert run(ingest_engine, reconcile, c).blocked  # an ordinary pass does not clear it
    report = run(ingest_engine, reconcile, c, allow_mass_delete=True)
    assert (report.deleted, report.blocked) == (60, False)
    assert len(visible(query_engine, [ALICE])) == 39


def test_the_guard_clears_when_the_documents_come_back(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    docs = {f"d{i}": doc(f"doc {i}", ALICE) for i in range(60)}
    c = ListConnector(docs=dict(docs))
    run(ingest_engine, reconcile, c)
    c.docs = {}  # the source's listing came back empty: an outage, not a mass delete
    assert run(ingest_engine, reconcile, c).blocked
    c.docs = dict(docs)
    assert not run(ingest_engine, reconcile, c).blocked
    assert len(visible(query_engine, [ALICE])) == 60


def test_the_guard_applies_to_the_change_feed_too(ingest_engine: Engine) -> None:
    c = ListConnector(docs={f"d{i}": doc(f"doc {i}", ALICE) for i in range(10)})
    run(ingest_engine, reconcile, c)
    for i in range(5):
        del c.docs[f"d{i}"]
        c.events.append(Change(ChangeKind.DOCUMENT, f"d{i}"))
    strict = SyncPolicy(mass_delete_min=3, mass_delete_fraction=0.2)
    report = run(ingest_engine, sync_changes, c, policy=strict)
    assert (report.held_deletes, report.blocked) == (5, True)
    with ingest_engine.begin() as conn:
        assert freshness.hidden_sources(conn) == ["list"]


def test_small_sources_can_lose_most_of_their_documents(ingest_engine: Engine) -> None:
    c = ListConnector(docs={f"d{i}": doc(f"doc {i}", ALICE) for i in range(10)})
    run(ingest_engine, reconcile, c)
    c.docs = {}
    assert run(ingest_engine, reconcile, c).deleted == 10  # under the 50-document floor
