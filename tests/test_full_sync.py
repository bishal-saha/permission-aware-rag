"""Full sync: documents, ACLs, memberships and identity links of one source, atomically."""

from collections.abc import Iterable
from dataclasses import dataclass, field

import pytest
from sqlalchemy import Engine, text

from permission_aware_rag.acl import acl_digest
from permission_aware_rag.connectors.base import (
    Acl,
    Change,
    ChangeBatch,
    ConnectorError,
    DocumentMeta,
    IdentityLink,
    PrincipalSnapshot,
)
from permission_aware_rag.db import scoped
from permission_aware_rag.sync.full import full_sync

pytestmark = pytest.mark.usefixtures("clean_db")

ALICE = "user:alice@kestrel.example"
BOB = "user:bob@kestrel.example"
ENG = "group:list:eng"


@dataclass
class Doc:
    title: str
    content: str
    acl: Acl
    url: str | None = None
    version: str | None = None


@dataclass
class ListConnector:
    """A connector over plain dictionaries, for testing the sync on its own."""

    source: str = "list"
    docs: dict[str, Doc] = field(default_factory=dict)
    memberships: set[tuple[str, str]] = field(default_factory=set)
    user_memberships: set[tuple[str, str]] = field(default_factory=set)
    links: set[IdentityLink] = field(default_factory=set)
    fail_on: str | None = None
    events: list[Change] = field(default_factory=list)  # the change feed; the cursor is an index
    acl_depends_on_identity: bool = False
    content_reads: list[str] = field(default_factory=list)  # every fetch_content call

    def changes(self, since: str | None) -> ChangeBatch:
        if since is None:
            return ChangeBatch((), str(len(self.events)))
        return ChangeBatch(tuple(self.events[int(since) :]), str(len(self.events)))

    def fetch_meta(self, external_id: str) -> DocumentMeta | None:
        d = self.docs.get(external_id)
        return None if d is None else DocumentMeta(external_id, d.title, d.url, version=d.version)

    def list_principals(self) -> PrincipalSnapshot:
        return PrincipalSnapshot(
            memberships=frozenset(self.memberships),
            user_memberships=frozenset(self.user_memberships),
            links=frozenset(self.links),
        )

    def list_documents(self) -> Iterable[DocumentMeta]:
        return [m for k in self.docs if (m := self.fetch_meta(k)) is not None]

    def fetch_content(self, external_id: str) -> str:
        self.content_reads.append(external_id)
        if external_id == self.fail_on:
            raise RuntimeError("source went away")
        return self.docs[external_id].content

    def fetch_acl(self, external_id: str) -> Acl:
        return self.docs[external_id].acl


def sync(engine: Engine, connector: ListConnector):  # type: ignore[no-untyped-def]
    with engine.begin() as conn:
        return full_sync(conn, connector)


def visible(query_engine: Engine, principals: Iterable[str]) -> dict[str, str]:
    """external_id -> chunk text, as RLS shows it to someone holding `principals`."""
    with scoped(query_engine, principals) as conn:
        rows = conn.execute(
            text(
                "SELECT d.external_id, c.text FROM parag.chunks c "
                "JOIN parag.documents d ON d.id = c.document_id"
            )
        ).all()
    return {r.external_id: r.text for r in rows}


def chunk_ids(ingest_engine: Engine) -> dict[str, int]:
    """Every chunk id (the ingest role's policy lets it see all rows)."""
    with ingest_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT d.external_id, c.id FROM parag.chunks c "
                "JOIN parag.documents d ON d.id = c.document_id"
            )
        ).all()
    return {r.external_id: r.id for r in rows}


def counts(ingest_engine: Engine) -> tuple[int, int]:
    with ingest_engine.connect() as conn:
        docs = conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one()
        chunks = conn.execute(text("SELECT count(*) FROM parag.chunks")).scalar_one()
    return docs, chunks


@pytest.fixture
def connector() -> ListConnector:
    return ListConnector(
        docs={
            "a": Doc("Budget", "Budget is 1.2M.", Acl(frozenset({ALICE}))),
            "b": Doc("Design", "Queue first.", Acl(frozenset({ENG}))),
        },
        memberships={(BOB, ENG)},
    )


def test_first_sync_adds_documents_with_one_chunk_each(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    report = sync(ingest_engine, connector)
    assert (report.added, report.unchanged, report.deleted) == (2, 0, 0)
    assert report.memberships == 1
    assert visible(query_engine, [ALICE]) == {"a": "Budget is 1.2M."}
    assert visible(query_engine, [BOB, ENG]) == {"b": "Queue first."}


def test_acl_digest_is_stored(ingest_engine: Engine, connector: ListConnector) -> None:
    sync(ingest_engine, connector)
    with ingest_engine.connect() as conn:
        digest = conn.execute(
            text("SELECT acl_digest FROM parag.documents WHERE external_id = 'a'")
        ).scalar_one()
    assert digest == acl_digest([ALICE])


def test_resync_without_changes_rewrites_nothing(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    before = chunk_ids(ingest_engine)
    report = sync(ingest_engine, connector)
    assert (report.added, report.content_updated, report.acl_updated) == (0, 0, 0)
    assert report.unchanged == 2
    assert chunk_ids(ingest_engine) == before


def test_acl_change_updates_permissions_without_rewriting_chunks(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    before = chunk_ids(ingest_engine)
    connector.docs["a"].acl = Acl(frozenset({BOB}))
    report = sync(ingest_engine, connector)
    assert (report.acl_updated, report.content_updated) == (1, 0)
    assert chunk_ids(ingest_engine) == before
    assert visible(query_engine, [ALICE]) == {}
    assert "a" in visible(query_engine, [BOB])


def test_reordered_acl_is_unchanged(ingest_engine: Engine, connector: ListConnector) -> None:
    connector.docs["a"].acl = Acl(frozenset({ALICE, BOB}))
    sync(ingest_engine, connector)
    connector.docs["a"].acl = Acl(frozenset({BOB, ALICE}))
    assert sync(ingest_engine, connector).acl_updated == 0


def test_content_change_replaces_chunks(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    before = chunk_ids(ingest_engine)
    connector.docs["a"].content = "Budget is 1.1M."
    report = sync(ingest_engine, connector)
    assert (report.content_updated, report.acl_updated) == (1, 0)
    assert chunk_ids(ingest_engine)["a"] != before["a"]
    assert visible(query_engine, [ALICE]) == {"a": "Budget is 1.1M."}


def test_title_change_is_written(ingest_engine: Engine, connector: ListConnector) -> None:
    sync(ingest_engine, connector)
    connector.docs["a"].title = "FY27 budget"
    sync(ingest_engine, connector)
    with ingest_engine.connect() as conn:
        title = conn.execute(
            text("SELECT title FROM parag.documents WHERE external_id = 'a'")
        ).scalar_one()
    assert title == "FY27 budget"


def test_document_gone_from_source_is_deleted_with_its_chunks(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    del connector.docs["b"]
    report = sync(ingest_engine, connector)
    assert report.deleted == 1
    assert counts(ingest_engine) == (1, 1)


def test_empty_acl_is_stored_and_shows_to_nobody(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    connector.docs["a"].acl = Acl()
    report = sync(ingest_engine, connector)
    assert report.acl_updated == 1
    assert counts(ingest_engine) == (2, 2)
    assert visible(query_engine, [ALICE, BOB, ENG]) == {"b": "Queue first."}


def test_memberships_and_links_are_replaced_for_this_source_only(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    other = ListConnector(
        source="other",
        memberships={(ALICE, "group:other:ops")},
        links={IdentityLink("u1", "alice@kestrel.example", verified=True)},
    )
    connector.links = {IdentityLink("u9", "bob@kestrel.example", verified=True)}
    sync(ingest_engine, other)
    sync(ingest_engine, connector)
    connector.memberships = {(ALICE, ENG)}
    connector.links = set()
    sync(ingest_engine, connector)
    with ingest_engine.connect() as conn:
        rows = conn.execute(text("SELECT member, group_id FROM parag.memberships")).all()
        links = conn.execute(text("SELECT source, external_id FROM parag.identity_links")).all()
    assert {tuple(r) for r in rows} == {(ALICE, ENG), (ALICE, "group:other:ops")}
    assert {tuple(r) for r in links} == {("other", "u1")}


def test_unchanged_memberships_do_not_bump_the_membership_version(
    ingest_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    with ingest_engine.connect() as conn:
        v1 = conn.execute(text("SELECT membership_version FROM parag.identity_state")).scalar_one()
    sync(ingest_engine, connector)
    with ingest_engine.connect() as conn:
        v2 = conn.execute(text("SELECT membership_version FROM parag.identity_state")).scalar_one()
    assert v2 == v1


@pytest.mark.parametrize(
    "membership",
    [
        (ALICE, "group:gdrive:eng"),  # another source's group
        (ALICE, "repo-team:kestrel/platform"),  # not this source's kind of group
        ("public:list", ENG),  # public cannot be a member
    ],
)
def test_membership_outside_the_connectors_own_groups_is_refused(
    ingest_engine: Engine,
    connector: ListConnector,
    membership: tuple[str, str],
) -> None:
    connector.memberships.add(membership)
    with pytest.raises(ConnectorError):
        sync(ingest_engine, connector)
    assert counts(ingest_engine) == (0, 0)  # rolled back: nothing written


def test_duplicate_document_id_is_refused(ingest_engine: Engine) -> None:
    class Dup(ListConnector):
        def list_documents(self) -> Iterable[DocumentMeta]:
            return [DocumentMeta("a", "x", None), DocumentMeta("a", "y", None)]

    conn = Dup(docs={"a": Doc("x", "body", Acl(frozenset({ALICE})))})
    with pytest.raises(ConnectorError):
        sync(ingest_engine, conn)


def test_source_users_resolve_only_through_verified_links(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    conn = ListConnector(
        docs={"a": Doc("Repo", "readme", Acl(source_users=frozenset({"u-alice", "u-bob", "u-x"})))},
        links={
            IdentityLink("u-alice", "alice@kestrel.example", verified=True),
            IdentityLink("u-bob", "bob@kestrel.example", verified=False),
        },
        user_memberships={("u-alice", ENG), ("u-bob", ENG)},
    )
    report = sync(ingest_engine, conn)
    assert report.unresolved_users == 3  # u-bob and u-x on the ACL, u-bob in the membership
    assert visible(query_engine, [ALICE]) == {"a": "readme"}
    assert visible(query_engine, [BOB]) == {}
    with ingest_engine.connect() as c:
        rows = c.execute(text("SELECT member, group_id FROM parag.memberships")).all()
    assert {tuple(r) for r in rows} == {(ALICE, ENG)}


def test_link_flipped_to_unverified_removes_access(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    conn = ListConnector(
        docs={"a": Doc("Repo", "readme", Acl(source_users=frozenset({"u-alice"})))},
        links={IdentityLink("u-alice", "alice@kestrel.example", verified=True)},
    )
    sync(ingest_engine, conn)
    assert visible(query_engine, [ALICE]) == {"a": "readme"}
    conn.links = {IdentityLink("u-alice", "alice@kestrel.example", verified=False)}
    sync(ingest_engine, conn)
    assert visible(query_engine, [ALICE]) == {}


def test_reassigned_login_moves_access(ingest_engine: Engine, query_engine: Engine) -> None:
    conn = ListConnector(
        docs={"a": Doc("Repo", "readme", Acl(source_users=frozenset({"u1"})))},
        links={IdentityLink("u1", "alice@kestrel.example", verified=True)},
    )
    sync(ingest_engine, conn)
    conn.links = {IdentityLink("u1", "bob@kestrel.example", verified=True)}
    sync(ingest_engine, conn)
    assert visible(query_engine, [ALICE]) == {}
    assert visible(query_engine, [BOB]) == {"a": "readme"}


def test_failure_halfway_leaves_the_previous_state(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    sync(ingest_engine, connector)
    connector.docs["a"].acl = Acl(frozenset({BOB}))  # would revoke alice …
    connector.docs["c"] = Doc("New", "new", Acl(frozenset({BOB})))
    connector.fail_on = "c"  # … but the sync dies on a later document
    with pytest.raises(RuntimeError):
        sync(ingest_engine, connector)
    assert visible(query_engine, [ALICE]) == {"a": "Budget is 1.2M."}
    assert "c" not in visible(query_engine, [BOB])


def test_invalid_principal_from_a_connector_grants_nothing(
    ingest_engine: Engine, query_engine: Engine, connector: ListConnector
) -> None:
    connector.docs["a"].acl = Acl(frozenset({"user:Alice@Kestrel.example"}))
    assert sync(ingest_engine, connector).rejected_principals == 1
    assert visible(query_engine, [ALICE]) == {}


def chunk_rows(ingest_engine: Engine, external_id: str) -> list[tuple[int, str, bool]]:
    with ingest_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.ordinal, c.text, c.embedding IS NULL AS pending FROM parag.chunks c "
                "JOIN parag.documents d ON d.id = c.document_id WHERE d.external_id = :e "
                "ORDER BY c.ordinal"
            ),
            {"e": external_id},
        ).all()
    return [tuple(r) for r in rows]  # type: ignore[misc]


def test_long_document_is_chunked_and_waits_for_embedding(ingest_engine: Engine) -> None:
    body = "\n\n".join(f"Section {i}. " + "Refunds need approval. " * 30 for i in range(8))
    conn = ListConnector(docs={"long": Doc("Refunds", body, Acl(frozenset({ALICE})))})
    sync(ingest_engine, conn)
    rows = chunk_rows(ingest_engine, "long")
    assert len(rows) > 3
    assert [r[0] for r in rows] == list(range(len(rows)))
    assert all(pending for _, _, pending in rows)


def test_html_is_parsed_before_chunking(ingest_engine: Engine) -> None:
    class Html(ListConnector):
        def list_documents(self) -> Iterable[DocumentMeta]:
            return [DocumentMeta("h", "Page", None, "text/html")]

    conn = Html(docs={"h": Doc("Page", "<h1>Refunds</h1><script>x()</script><p>Ask a lead.</p>",
                               Acl(frozenset({ALICE})))})  # fmt: skip
    sync(ingest_engine, conn)
    assert [r[1] for r in chunk_rows(ingest_engine, "h")] == ["Refunds\n\nAsk a lead."]


def test_unparseable_document_is_stored_without_chunks(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    class Pdf(ListConnector):
        def list_documents(self) -> Iterable[DocumentMeta]:
            return [DocumentMeta("p", "Scan", None, "application/pdf")]

    conn = Pdf(docs={"p": Doc("Scan", "%PDF-1.7", Acl(frozenset({ALICE})))})
    assert sync(ingest_engine, conn).unparsed == 1
    assert chunk_rows(ingest_engine, "p") == []


def test_chunker_version_bump_rechunks_on_next_sync(
    ingest_engine: Engine, connector: ListConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permission_aware_rag.ingest import chunk

    sync(ingest_engine, connector)
    monkeypatch.setattr(chunk, "CHUNKER_VERSION", "c-next")
    report = sync(ingest_engine, connector)
    assert report.content_updated == 2
