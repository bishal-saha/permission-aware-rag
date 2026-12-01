from collections import deque
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Connection, Engine, text

from permission_aware_rag.identity.expand import expand, seeds_for
from permission_aware_rag.identity.graph import (
    add_membership,
    add_source,
    link_identity,
    remove_membership,
    resolve_user,
)
from permission_aware_rag.principals import Principal, domain, group, repo_team, user

ALICE = "alice@kestrel.example"
ENG = group("gdrive", "eng")
ALL_STAFF = group("gdrive", "all-staff")
PLATFORM = repo_team("kestrel", "platform")


@pytest.fixture
def conn(clean_db: None, ingest_engine: Engine) -> Iterator[Connection]:
    with ingest_engine.connect() as c, c.begin():
        add_source(c, "gdrive")
        add_source(c, "github")
        yield c


def test_user_holds_self_domain_and_publics(conn: Connection) -> None:
    assert expand(conn, "Alice@Kestrel.Example") == {
        "user:alice@kestrel.example",
        "domain:kestrel.example",
        "public:gdrive",
        "public:github",
    }


def test_nested_groups_are_expanded(conn: Connection) -> None:
    add_membership(conn, user(ALICE), ENG)
    add_membership(conn, ENG, ALL_STAFF)
    add_membership(conn, ALL_STAFF, PLATFORM)
    assert {str(ENG), str(ALL_STAFF), str(PLATFORM)} <= expand(conn, ALICE)


def test_domain_wide_group_membership(conn: Connection) -> None:
    add_membership(conn, domain("kestrel.example"), ALL_STAFF)
    assert str(ALL_STAFF) in expand(conn, ALICE)
    assert str(ALL_STAFF) not in expand(conn, "eve@elsewhere.example")


def test_cycles_and_self_membership_terminate(conn: Connection) -> None:
    a, b, c = group("gdrive", "a"), group("gdrive", "b"), group("gdrive", "c")
    add_membership(conn, user(ALICE), a)
    add_membership(conn, a, b)
    add_membership(conn, b, c)
    add_membership(conn, c, a)  # three-hop cycle
    add_membership(conn, b, b)  # self-membership
    assert {str(a), str(b), str(c)} <= expand(conn, ALICE)


def test_removed_membership_is_gone(conn: Connection) -> None:
    add_membership(conn, user(ALICE), ENG)
    remove_membership(conn, user(ALICE), ENG)
    assert str(ENG) not in expand(conn, ALICE)


def test_membership_kinds_are_checked(conn: Connection) -> None:
    with pytest.raises(ValueError, match="cannot have members"):
        add_membership(conn, user(ALICE), user("bob@kestrel.example"))
    with pytest.raises(ValueError, match="cannot be a member"):
        add_membership(conn, Principal.parse("public:gdrive"), ENG)


def test_identity_links_resolve_only_when_verified(conn: Connection) -> None:
    link_identity(conn, "github", "12345", "Alice@Kestrel.Example", verified=True)
    link_identity(conn, "github", "666", "ceo@kestrel.example", verified=False)
    assert resolve_user(conn, "github", "12345") == ALICE
    assert resolve_user(conn, "github", "666") is None
    assert resolve_user(conn, "github", "missing") is None
    link_identity(conn, "github", "12345", ALICE, verified=False)  # verification withdrawn
    assert resolve_user(conn, "github", "12345") is None


def test_query_role_can_expand(query_engine: Engine, clean_db: None) -> None:
    with query_engine.connect() as c:
        assert expand(c, ALICE) == seeds_for(ALICE)


# --- property test: SQL expansion equals a plain breadth-first search ------------------------

GROUPS = [group("gdrive", f"g{i}") for i in range(8)]
USERS = [user(f"u{i}@kestrel.example") for i in range(3)]
DOMAIN = domain("kestrel.example")
edges = st.lists(
    st.tuples(st.sampled_from([*USERS, DOMAIN, *GROUPS]), st.sampled_from(GROUPS)),
    max_size=30,
)


def oracle(seeds: frozenset[str], graph: list[tuple[Principal, Principal]]) -> set[str]:
    out: dict[str, set[str]] = {}
    for m, g in graph:
        out.setdefault(str(m), set()).add(str(g))
    seen: set[str] = set()
    todo = deque(seeds)
    while todo:
        for nxt in out.get(todo.popleft(), ()):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(graph=edges, who=st.sampled_from(USERS))
def test_sql_expansion_matches_bfs(
    ingest_engine: Engine, graph: list[tuple[Principal, Principal]], who: Principal
) -> None:
    with ingest_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("DELETE FROM parag.memberships"))
            for m, g in graph:
                add_membership(c, m, g)
            seeds = seeds_for(who.value)
            got = expand(c, who.value) - seeds
            got = {p for p in got if not p.startswith("public:")}
            assert got == oracle(seeds, graph)
        finally:
            trans.rollback()
