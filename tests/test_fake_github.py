"""Fake GitHub: one fixture per native rule; oracle first, then sync + RLS vs the oracle."""

import random

import pytest
from leak_helpers import assert_clean, sync_and_check
from sqlalchemy import Engine

from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.github import FakeGitHub, GitHubConnector

ALICE = "alice@kestrel.example"
BOB = "bob@kestrel.example"
CAROL = "carol@kestrel.example"
DAVE = "dave@contractor.example"
PEOPLE = (ALICE, BOB, CAROL, DAVE)
LOGIN = {ALICE: "alice-k", BOB: "bobdev", CAROL: "carol-s", DAVE: "dave-c"}


def org() -> FakeGitHub:
    gh = FakeGitHub("kestrel")
    for email, login in LOGIN.items():
        gh.add_account(login, email)
    gh.add_member("alice-k", owner=True)
    gh.add_member("bobdev")
    gh.add_member("carol-s")
    gh.add_team("engineering")
    gh.add_team("platform", parent="engineering")
    gh.add_team_member("platform", "bobdev")
    gh.add_repo("checkout")
    gh.add_file("checkout", "README.md", "make dev")
    return gh


def readers(gh: FakeGitHub, doc: str = "checkout/README.md") -> dict[str, Access]:
    return {p: gh.can_read(p, doc) for p in PEOPLE}


def only(*emails: str) -> dict[str, Access]:
    return {p: (Access.READ if p in emails else Access.NONE) for p in PEOPLE}


def test_private_repo_owner_only_by_default() -> None:
    assert readers(org()) == only(ALICE)


def test_public_repo_is_readable_by_anyone() -> None:
    gh = org()
    gh.repos["checkout"].visibility = "public"
    assert readers(gh) == only(*PEOPLE)


def test_base_read_covers_members_not_outsiders() -> None:
    gh = org()
    gh.base = "read"
    assert readers(gh) == only(ALICE, BOB, CAROL)


def test_outside_collaborator() -> None:
    gh = org()
    gh.repos["checkout"].collaborators.add("dave-c")
    assert readers(gh) == only(ALICE, DAVE)


def test_team_grant() -> None:
    gh = org()
    gh.repos["checkout"].team_grants.add("platform")
    assert readers(gh) == only(ALICE, BOB)


def test_child_team_inherits_parent_grant_not_the_reverse() -> None:
    gh = org()
    gh.add_team_member("engineering", "carol-s")
    gh.repos["checkout"].team_grants.add("engineering")
    assert readers(gh) == only(ALICE, BOB, CAROL)  # bob via platform ⊂ engineering
    gh.repos["checkout"].team_grants = {"platform"}
    assert readers(gh) == only(ALICE, BOB)  # carol (engineering only) does not get platform's


def test_leaving_the_org_leaves_teams() -> None:
    gh = org()
    gh.repos["checkout"].team_grants.add("platform")
    gh.remove_member("bobdev")
    assert readers(gh) == only(ALICE)


def test_unverified_email_is_unverified_identity() -> None:
    gh = org()
    gh.accounts["alice-k"].verified = False
    assert gh.can_read(ALICE, "checkout/README.md") is Access.UNVERIFIED_IDENTITY


def test_reassigned_email_moves_access() -> None:
    gh = org()
    gh.accounts["alice-k"].email = CAROL
    assert readers(gh) == only(CAROL)


def test_team_nesting_cycle_is_refused() -> None:
    gh = org()
    with pytest.raises(ValueError):
        gh.set_parent("engineering", "platform")
    with pytest.raises(ValueError):
        gh.set_parent("platform", "platform")


def test_team_members_must_be_org_members() -> None:
    gh = org()
    with pytest.raises(ValueError):
        gh.add_team_member("platform", "dave-c")


def test_missing_file_is_none() -> None:
    assert org().can_read(ALICE, "checkout/nope.md") is Access.NONE
    assert org().can_read(ALICE, "nope/README.md") is Access.NONE


def everything(gh: FakeGitHub) -> None:
    gh.add_team_member("engineering", "carol-s")
    gh.repos["checkout"].team_grants.add("engineering")
    gh.add_repo("payments")
    gh.add_file("payments", "README.md", "ledger")
    gh.repos["payments"].team_grants.add("platform")
    gh.repos["payments"].collaborators.add("dave-c")
    gh.add_repo("handbook", "public")
    gh.add_file("handbook", "index.md", "welcome")
    gh.add_repo("secrets")
    gh.add_file("secrets", "README.md", "owners only")


@pytest.mark.usefixtures("clean_db")
def test_synced_github_matches_the_oracle(ingest_engine: Engine, query_engine: Engine) -> None:
    gh = org()
    everything(gh)
    gh.accounts["carol-s"].verified = False
    report = sync_and_check(ingest_engine, query_engine, [(GitHubConnector(gh), gh)], PEOPLE)
    assert report.pairs == len(PEOPLE) * 4
    assert_clean(report)


@pytest.mark.usefixtures("clean_db")
def test_random_mutations_stay_consistent(ingest_engine: Engine, query_engine: Engine) -> None:
    gh = org()
    everything(gh)
    rng = random.Random(11)
    log = []
    for _ in range(30):
        log.append(gh.mutate(rng))
        report = sync_and_check(ingest_engine, query_engine, [(GitHubConnector(gh), gh)], PEOPLE)
        assert report.ok, "\n".join([*log, *map(str, report.leaks + report.over_denials)])
