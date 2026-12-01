"""The fakes' change feeds report what their real APIs report, and nothing that matters slips past
the way the fake says it is caught (feed.Catch). No database: connectors only."""

import random
from datetime import timedelta

import pytest

from permission_aware_rag.connectors.base import Acl, ChangeKind, Connector, DocumentMeta
from permission_aware_rag.connectors.fake.drive import DriveConnector, FakeDrive
from permission_aware_rag.connectors.fake.feed import ChangeLog
from permission_aware_rag.connectors.fake.world import NOW, World, kestrel_world

State = dict[str, tuple[DocumentMeta, Acl, str]]


def _state(c: Connector) -> State:
    return {
        m.external_id: (m, c.fetch_acl(m.external_id), c.fetch_content(m.external_id))
        for m in c.list_documents()
    }


def _changed(before: State, after: State) -> dict[str, set[str]]:
    """doc id -> which parts changed ("exists", "meta", "acl", "content")."""
    out: dict[str, set[str]] = {}
    for doc in before.keys() | after.keys():
        if (doc in before) != (doc in after):
            out[doc] = {"exists"}
            continue
        (m1, a1, c1), (m2, a2, c2) = before[doc], after[doc]
        parts = {
            name
            for name, x, y in (("meta", m1, m2), ("acl", a1, a2), ("content", c1, c2))
            if x != y
        }
        if parts:
            out[doc] = parts
    return out


def _fakes(world: World) -> list[tuple[object, Connector]]:
    drive, confluence, github = world.connectors()
    return [(world.drive, drive), (world.confluence, confluence), (world.github, github)]


@pytest.mark.parametrize("seed", range(12))
def test_every_change_is_caught_the_way_the_fake_says(seed: int) -> None:
    world = kestrel_world(seed, people=8, documents=30)
    rng = random.Random(seed)
    for fake, connector in _fakes(world):
        cursor = connector.changes(None).cursor
        for _ in range(60):
            before, principals_before = _state(connector), connector.list_principals()
            description, catch = fake.mutate_caught(rng)  # type: ignore[attr-defined]
            after = _state(connector)
            batch = connector.changes(cursor)
            assert batch.complete
            cursor = batch.cursor
            changed = _changed(before, after)
            reported = {c.external_id for c in batch.changes if c.external_id is not None}
            identity_event = any(c.kind is ChangeKind.IDENTITY for c in batch.changes)
            context = f"{description} ({catch}) changed {changed}"
            if catch == "none":
                assert not changed, context
            elif catch == "changes":
                for doc, parts in changed.items():
                    acl_only = parts == {"acl"}
                    by_identity = identity_event and connector.acl_depends_on_identity
                    assert doc in reported or (acl_only and by_identity), context
                    if doc in reported and parts - {"acl"}:
                        # anything beyond the ACL needs a full read, not a permissions-only one
                        kinds = {c.kind for c in batch.changes if c.external_id == doc}
                        assert ChangeKind.DOCUMENT in kinds, context
            elif catch == "identity":
                assert all(parts == {"acl"} for parts in changed.values()), context
                if changed:
                    assert connector.list_principals() != principals_before, context
            elif catch == "clock":
                assert isinstance(fake, FakeDrive)
                for doc in changed:
                    until = before[doc][1].valid_until
                    assert until is not None and until <= fake.now, context


def test_a_folder_change_reaches_every_file_below() -> None:
    drive = FakeDrive("kestrel.example", NOW)
    top = drive.add_folder("Top")
    sub = drive.add_folder("Sub", top)
    a = drive.add_file("a", "a", top)
    b = drive.add_file("b", "b", sub)
    drive.add_file("c", "c")
    connector = DriveConnector(drive)
    cursor = connector.changes(None).cursor
    drive.share(top, "user", "x@kestrel.example")
    batch = connector.changes(cursor)
    assert [(c.kind, c.external_id) for c in batch.changes] == [
        (ChangeKind.PERMISSIONS, a),
        (ChangeKind.PERMISSIONS, b),
    ]


def test_a_deleted_document_has_no_metadata() -> None:
    drive = FakeDrive("kestrel.example", NOW)
    folder = drive.add_folder("F")
    f = drive.add_file("f", "f", folder)
    connector = DriveConnector(drive)
    cursor = connector.changes(None).cursor
    drive.delete(folder)
    batch = connector.changes(cursor)
    assert (ChangeKind.DOCUMENT, f) in [(c.kind, c.external_id) for c in batch.changes]
    assert connector.fetch_meta(f) is None
    assert connector.fetch_meta(folder) is None  # folders are never documents


def test_feed_cursors() -> None:
    log = ChangeLog()
    assert log.since(None) == ([], "0", True)
    log.record(ChangeKind.DOCUMENT, "a")
    log.record(ChangeKind.DOCUMENT, "b")
    assert log.since("1") == ([(ChangeKind.DOCUMENT, "b")], "2", True)
    assert log.since("2") == ([], "2", True)
    log.truncate()
    log.record(ChangeKind.DOCUMENT, "c")
    assert log.since("1")[2] is False  # "b" aged out: the caller must reconcile
    assert log.since("2") == ([(ChangeKind.DOCUMENT, "c")], "3", True)
    assert log.since("99")[2] is False
    assert log.since("not-a-cursor")[2] is False


def test_drive_valid_until_is_the_earliest_live_expiry() -> None:
    drive = FakeDrive("kestrel.example", NOW)
    folder = drive.add_folder("F")
    f = drive.add_file("f", "f", folder)
    connector = DriveConnector(drive)
    assert connector.fetch_acl(f).valid_until is None
    drive.share(folder, "user", "a@kestrel.example", expires_at=NOW + timedelta(hours=5))
    drive.share(f, "user", "b@kestrel.example", expires_at=NOW + timedelta(hours=2))
    drive.share(f, "user", "c@kestrel.example", expires_at=NOW - timedelta(hours=1))  # gone
    drive.share(f, "user", "d@kestrel.example", view="metadata",
                expires_at=NOW + timedelta(minutes=1))  # grants nothing  # fmt: skip
    acl = connector.fetch_acl(f)
    assert acl.valid_until == NOW + timedelta(hours=2)
    assert acl.principals == {"user:a@kestrel.example", "user:b@kestrel.example"}
    drive.advance(timedelta(hours=3))
    acl = connector.fetch_acl(f)
    assert acl.principals == {"user:a@kestrel.example"}
    assert acl.valid_until == NOW + timedelta(hours=5)


def test_version_follows_content_only() -> None:
    drive = FakeDrive("kestrel.example", NOW)
    f = drive.add_file("f", "body")
    connector = DriveConnector(drive)
    v1 = connector.fetch_meta(f)
    drive.rename(f, "g")
    v2 = connector.fetch_meta(f)
    drive.edit(f, "new body")
    v3 = connector.fetch_meta(f)
    assert v1 is not None and v2 is not None and v3 is not None
    assert v1.version == v2.version != v3.version
