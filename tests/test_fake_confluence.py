"""Fake Confluence: one fixture per native rule; oracle first, then sync + RLS vs the oracle."""

import random

import pytest
from leak_helpers import assert_clean, sync_and_check
from sqlalchemy import Engine

from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.confluence import ConfluenceConnector, FakeConfluence

ALICE = "alice@kestrel.example"
BOB = "bob@kestrel.example"
CAROL = "carol@kestrel.example"
DAVE = "dave@contractor.example"
PEOPLE = (ALICE, BOB, CAROL, DAVE)


class World:
    def __init__(self) -> None:
        self.c = FakeConfluence()
        self.acc = {p: self.c.add_account(p) for p in PEOPLE}
        self.c.add_group("support", [self.acc[CAROL], self.acc[DAVE]])
        self.c.add_group("staff", [self.acc[ALICE], self.acc[BOB], self.acc[CAROL]])
        self.c.add_space("SUP")
        self.c.grant_space("SUP", ("group", "staff"))
        self.c.grant_space("SUP", ("account", self.acc[DAVE]))

    def readers(self, page: str) -> dict[str, Access]:
        return {p: self.c.can_read(p, page) for p in PEOPLE}


def only(*emails: str) -> dict[str, Access]:
    return {p: (Access.READ if p in emails else Access.NONE) for p in PEOPLE}


def test_space_read_via_group_and_account() -> None:
    w = World()
    page = w.c.add_page("SUP", "Refunds", "x")
    assert w.readers(page) == only(*PEOPLE)


def test_no_space_access_means_no_page() -> None:
    w = World()
    w.c.add_space("FIN")
    w.c.grant_space("FIN", ("account", w.acc[ALICE]))
    page = w.c.add_page("FIN", "Budget", "x")
    assert w.readers(page) == only(ALICE)


def test_restricted_parent_hides_an_unrestricted_child() -> None:
    w = World()
    parent = w.c.add_page("SUP", "Escalations", "x")
    child = w.c.add_page("SUP", "Legal holds", "x", parent)
    w.c.set_view_restriction(parent, {("group", "support")})
    assert w.readers(child) == only(CAROL, DAVE)


def test_restrictions_on_parent_and_child_intersect() -> None:
    w = World()
    parent = w.c.add_page("SUP", "Escalations", "x")
    child = w.c.add_page("SUP", "Legal holds", "x", parent)
    w.c.set_view_restriction(parent, {("group", "support")})
    w.c.set_view_restriction(child, {("account", w.acc[CAROL]), ("account", w.acc[ALICE])})
    assert w.readers(child) == only(CAROL)  # alice fails the parent, dave fails the child


def test_restriction_does_not_grant_beyond_space_access() -> None:
    w = World()
    w.c.revoke_space("SUP", ("account", w.acc[DAVE]))
    page = w.c.add_page("SUP", "Refunds", "x")
    w.c.set_view_restriction(page, {("group", "support")})
    assert w.readers(page) == only(CAROL)  # dave is in the restriction but not in the space


def test_edit_restriction_hides_nothing() -> None:
    w = World()
    page = w.c.add_page("SUP", "Refunds", "x")
    w.c.set_edit_restriction(page, {("account", w.acc[CAROL])})
    assert w.readers(page) == only(*PEOPLE)


def test_empty_view_restriction_hides_from_everyone() -> None:
    w = World()
    page = w.c.add_page("SUP", "Draft", "x")
    w.c.set_view_restriction(page, set())
    assert w.readers(page) == only()


def test_hidden_email_is_unverified_identity() -> None:
    w = World()
    w.c.accounts[w.acc[DAVE]].email_visible = False
    page = w.c.add_page("SUP", "Refunds", "x")
    assert w.c.can_read(DAVE, page) is Access.UNVERIFIED_IDENTITY
    assert w.c.can_read(CAROL, page) is Access.READ


def test_moving_a_page_under_itself_or_across_spaces_is_refused() -> None:
    w = World()
    w.c.add_space("ENG")
    a = w.c.add_page("SUP", "A", "x")
    b = w.c.add_page("SUP", "B", "x", a)
    other = w.c.add_page("ENG", "C", "x")
    with pytest.raises(ValueError):
        w.c.move(a, b)
    with pytest.raises(ValueError):
        w.c.move(a, other)


def everything(w: World) -> dict[str, str]:
    pages = {
        "open": w.c.add_page("SUP", "Refunds", "refunds over 500"),
        "parent": w.c.add_page("SUP", "Escalations", "escalate"),
    }
    pages["child"] = w.c.add_page("SUP", "Legal holds", "holds", pages["parent"])
    pages["grandchild"] = w.c.add_page("SUP", "Case 42", "case", pages["child"])
    w.c.set_view_restriction(pages["parent"], {("group", "support")})
    w.c.set_view_restriction(pages["child"], {("account", w.acc[CAROL]), ("group", "staff")})
    pages["edit"] = w.c.add_page("SUP", "Macros", "macros")
    w.c.set_edit_restriction(pages["edit"], {("account", w.acc[CAROL])})
    w.c.add_space("FIN")
    w.c.grant_space("FIN", ("account", w.acc[ALICE]))
    pages["fin"] = w.c.add_page("FIN", "Budget", "1.2M")
    return pages


@pytest.mark.usefixtures("clean_db")
def test_synced_confluence_matches_the_oracle(ingest_engine: Engine, query_engine: Engine) -> None:
    w = World()
    everything(w)
    w.c.accounts[w.acc[BOB]].email_visible = False
    sources = [(ConfluenceConnector(w.c), w.c)]
    report = sync_and_check(ingest_engine, query_engine, sources, PEOPLE)
    assert report.pairs == len(PEOPLE) * 6
    assert_clean(report)


@pytest.mark.usefixtures("clean_db")
def test_group_change_reaches_a_flattened_acl_on_resync(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    w = World()
    pages = everything(w)
    sources = [(ConfluenceConnector(w.c), w.c)]
    assert_clean(sync_and_check(ingest_engine, query_engine, sources, PEOPLE))
    assert w.c.can_read(CAROL, pages["child"]) is Access.READ
    w.c.groups["support"].discard(w.acc[CAROL])
    w.c.revoke_space("SUP", ("account", w.acc[DAVE]))
    assert w.c.can_read(CAROL, pages["child"]) is Access.NONE
    assert_clean(sync_and_check(ingest_engine, query_engine, sources, PEOPLE))


@pytest.mark.usefixtures("clean_db")
def test_random_mutations_stay_consistent(ingest_engine: Engine, query_engine: Engine) -> None:
    w = World()
    everything(w)
    rng = random.Random(5)
    log = []
    for _ in range(30):
        log.append(w.c.mutate(rng))
        report = sync_and_check(
            ingest_engine, query_engine, [(ConfluenceConnector(w.c), w.c)], PEOPLE
        )
        assert report.ok, "\n".join([*log, *map(str, report.leaks + report.over_denials)])
