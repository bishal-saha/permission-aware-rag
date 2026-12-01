"""Fake Drive: one fixture per native rule. Each is checked twice: the oracle against a hand-written
expectation, then the connector + sync + row-level security against the oracle."""

import random
from datetime import UTC, datetime, timedelta

import pytest
from leak_helpers import assert_clean, sync_and_check
from sqlalchemy import Engine

from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.drive import DriveConnector, FakeDrive

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ALICE = "alice@kestrel.example"  # in group finance@
BOB = "bob@kestrel.example"  # in group platform@, which is inside engineering@
CAROL = "carol@kestrel.example"
DAVE = "dave@contractor.example"
PEOPLE = (ALICE, BOB, CAROL, DAVE)


def drive() -> FakeDrive:
    d = FakeDrive("kestrel.example", NOW)
    for p in PEOPLE:
        d.add_user(p)
    d.add_group("finance@kestrel.example", [ALICE])
    d.add_group("platform@kestrel.example", [BOB])
    d.add_group("engineering@kestrel.example", ["platform@kestrel.example"])
    return d


def readers(d: FakeDrive, file_id: str) -> dict[str, Access]:
    return {p: d.can_read(p, file_id) for p in PEOPLE}


def only(*emails: str, rest: Access = Access.NONE) -> dict[str, Access]:
    return {p: (Access.READ if p in emails else rest) for p in PEOPLE}


def test_direct_user_share() -> None:
    d = drive()
    f = d.add_file("Budget", "1.2M")
    d.share(f, "user", ALICE)
    assert readers(d, f) == only(ALICE)


def test_folder_inheritance_three_levels_deep() -> None:
    d = drive()
    top = d.add_folder("Finance")
    mid = d.add_folder("FY27", top)
    low = d.add_folder("Q1", mid)
    f = d.add_file("Forecast", "x", low)
    d.share(top, "group", "finance@kestrel.example")
    d.share(mid, "user", CAROL)
    assert readers(d, f) == only(ALICE, CAROL)


def test_limited_access_folder_cuts_inheritance() -> None:
    d = drive()
    top = d.add_folder("Finance")
    board = d.add_folder("Board", top)
    f = d.add_file("Minutes", "x", board)
    d.share(top, "group", "finance@kestrel.example")
    d.share(board, "user", CAROL)
    d.set_inherit(board, disabled=True)
    assert readers(d, f) == only(CAROL)  # alice's access through Finance stops at Board


def test_file_with_inheritance_disabled_keeps_only_its_own() -> None:
    d = drive()
    top = d.add_folder("Shared")
    f = d.add_file("Private note", "x", top)
    d.share(top, "domain", "kestrel.example")
    d.set_inherit(f, disabled=True)
    d.share(f, "user", BOB)
    assert readers(d, f) == only(BOB)


def test_view_metadata_grants_no_content() -> None:
    d = drive()
    f = d.add_file("Salaries", "x")
    d.share(f, "user", ALICE, view="metadata")
    assert readers(d, f) == only()


def test_expiry_before_and_after_now() -> None:
    d = drive()
    f = d.add_file("Audit pack", "x")
    d.share(f, "user", DAVE, expires_at=NOW + timedelta(hours=2))
    d.share(f, "user", CAROL, expires_at=NOW - timedelta(minutes=1))
    assert readers(d, f) == only(DAVE)
    d.advance(timedelta(hours=2))
    assert readers(d, f) == only()  # expires_at <= now: expired


def test_nested_group() -> None:
    d = drive()
    f = d.add_file("Architecture", "x")
    d.share(f, "group", "engineering@kestrel.example")
    assert readers(d, f) == only(BOB)


def test_group_cycle_ends() -> None:
    d = drive()
    d.add_member("finance@kestrel.example", "engineering@kestrel.example")
    d.add_member("engineering@kestrel.example", "finance@kestrel.example")
    f = d.add_file("Loop", "x")
    d.share(f, "group", "finance@kestrel.example")
    assert readers(d, f) == only(ALICE, BOB)


def test_domain_discoverable_vs_link_only() -> None:
    d = drive()
    listed = d.add_file("Handbook", "x")
    d.share(listed, "domain", "kestrel.example")
    unlisted = d.add_file("Offsite photos", "x")
    d.share(unlisted, "domain", "kestrel.example", allow_discovery=False)
    assert readers(d, listed) == only(ALICE, BOB, CAROL)
    assert readers(d, unlisted) == {
        ALICE: Access.LINK_ONLY,
        BOB: Access.LINK_ONLY,
        CAROL: Access.LINK_ONLY,
        DAVE: Access.NONE,
    }


def test_anyone_discoverable_vs_link_only() -> None:
    d = drive()
    public = d.add_file("Press kit", "x")
    d.share(public, "anyone")
    link = d.add_file("Draft post", "x")
    d.share(link, "anyone", allow_discovery=False)
    assert readers(d, public) == only(*PEOPLE)
    assert readers(d, link) == only(rest=Access.LINK_ONLY)


def test_link_only_does_not_hide_a_real_grant() -> None:
    d = drive()
    f = d.add_file("Plan", "x")
    d.share(f, "anyone", allow_discovery=False)
    d.share(f, "user", CAROL)
    assert d.can_read(CAROL, f) is Access.READ
    assert d.can_read(ALICE, f) is Access.LINK_ONLY


def test_outside_domain_user_is_not_in_the_domain() -> None:
    d = drive()
    f = d.add_file("Handbook", "x")
    d.share(f, "domain", "kestrel.example")
    assert d.can_read(DAVE, f) is Access.NONE


def test_folders_are_not_documents() -> None:
    d = drive()
    folder = d.add_folder("Finance")
    d.share(folder, "anyone")
    assert d.can_read(ALICE, folder) is Access.NONE
    assert d.document_ids() == []


def test_moving_a_folder_into_its_own_subtree_is_refused() -> None:
    d = drive()
    top = d.add_folder("A")
    child = d.add_folder("B", top)
    with pytest.raises(ValueError):
        d.move(top, child)


def everything(d: FakeDrive) -> None:
    """Every rule above in one drive, for the end-to-end checks."""
    test = d.add_folder("Finance")
    board = d.add_folder("Board", test)
    d.share(test, "group", "finance@kestrel.example")
    d.share(board, "user", CAROL)
    d.set_inherit(board, disabled=True)
    d.add_file("Minutes", "board minutes", board)
    d.add_file("Budget", "1.2M", test)
    eng = d.add_file("Architecture", "queues", None)
    d.share(eng, "group", "engineering@kestrel.example")
    meta = d.add_file("Salaries", "secret")
    d.share(meta, "user", ALICE, view="metadata")
    exp = d.add_file("Audit pack", "audit")
    d.share(exp, "user", DAVE, expires_at=NOW + timedelta(hours=2))
    d.share(exp, "user", BOB, expires_at=NOW - timedelta(hours=1))
    hb = d.add_file("Handbook", "holidays")
    d.share(hb, "domain", "kestrel.example")
    photos = d.add_file("Offsite photos", "photos")
    d.share(photos, "domain", "kestrel.example", allow_discovery=False)
    press = d.add_file("Press kit", "press")
    d.share(press, "anyone")
    draft = d.add_file("Draft post", "draft")
    d.share(draft, "anyone", allow_discovery=False)
    d.add_file("Nobody's", "orphan")


@pytest.mark.usefixtures("clean_db")
@pytest.mark.parametrize("include_link_shares", [False, True])
def test_synced_drive_matches_the_oracle(
    ingest_engine: Engine, query_engine: Engine, include_link_shares: bool
) -> None:
    d = drive()
    everything(d)
    connector = DriveConnector(d, include_link_shares=include_link_shares)
    report = sync_and_check(
        ingest_engine,
        query_engine,
        [(connector, d)],
        PEOPLE,
        include_link_shares=include_link_shares,
    )
    assert report.pairs == len(PEOPLE) * 10
    assert_clean(report)


@pytest.mark.usefixtures("clean_db")
def test_expiry_takes_effect_on_the_next_sync(ingest_engine: Engine, query_engine: Engine) -> None:
    d = drive()
    everything(d)
    assert_clean(sync_and_check(ingest_engine, query_engine, [(DriveConnector(d), d)], PEOPLE))
    d.advance(timedelta(hours=3))  # dave's audit-pack share expires
    assert_clean(sync_and_check(ingest_engine, query_engine, [(DriveConnector(d), d)], PEOPLE))


@pytest.mark.usefixtures("clean_db")
def test_random_mutations_stay_consistent(ingest_engine: Engine, query_engine: Engine) -> None:
    d = drive()
    everything(d)
    rng = random.Random(3)
    log = []
    for _ in range(30):
        log.append(d.mutate(rng))
        report = sync_and_check(ingest_engine, query_engine, [(DriveConnector(d), d)], PEOPLE)
        assert report.ok, "\n".join([*log, *map(str, report.leaks + report.over_denials)])
