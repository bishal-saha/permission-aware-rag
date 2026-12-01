from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine

from permission_aware_rag.identity import expand as expand_module
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.identity.graph import add_membership, add_source, remove_membership
from permission_aware_rag.principals import group, user

ALICE = "alice@kestrel.example"
BOB = "bob@kestrel.example"
ENG = group("gdrive", "eng")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def conn(clean_db: None, ingest_engine: Engine) -> Iterator[Connection]:
    with ingest_engine.connect() as c, c.begin():
        add_source(c, "gdrive")
        add_membership(c, user(ALICE), ENG)
        yield c


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = expand_module.expand

    def counting(conn: Connection, email: str) -> frozenset[str]:
        seen.append(email)
        return real(conn, email)

    monkeypatch.setattr("permission_aware_rag.identity.cache.expand", counting)
    return seen


def test_hit_within_ttl(conn: Connection, calls: list[str]) -> None:
    cache = PrincipalCache(ttl_s=60, clock=Clock())
    first = cache.get(conn, ALICE)
    assert cache.get(conn, "ALICE@kestrel.example") == first  # same user, any case
    assert calls == [ALICE]


def test_expires_after_ttl(conn: Connection, calls: list[str]) -> None:
    clock = Clock()
    cache = PrincipalCache(ttl_s=60, clock=clock)
    cache.get(conn, ALICE)
    clock.now = 60.0
    cache.get(conn, ALICE)
    assert calls == [ALICE, ALICE]


def test_membership_change_invalidates_before_ttl(conn: Connection, calls: list[str]) -> None:
    cache = PrincipalCache(ttl_s=3600, clock=Clock())
    assert str(ENG) in cache.get(conn, ALICE)
    remove_membership(conn, user(ALICE), ENG)  # revocation
    assert str(ENG) not in cache.get(conn, ALICE)
    assert len(calls) == 2


def test_no_cross_user_mix_up(conn: Connection) -> None:
    cache = PrincipalCache(clock=Clock())
    assert str(ENG) in cache.get(conn, ALICE)
    assert str(ENG) not in cache.get(conn, BOB)
    assert "user:alice@kestrel.example" not in cache.get(conn, BOB)


def test_bounded_size(conn: Connection, calls: list[str]) -> None:
    cache = PrincipalCache(max_entries=2, clock=Clock())
    for who in ("a@kestrel.example", "b@kestrel.example", "c@kestrel.example"):
        cache.get(conn, who)
    cache.get(conn, "a@kestrel.example")  # evicted, so recomputed
    assert calls.count("a@kestrel.example") == 2
