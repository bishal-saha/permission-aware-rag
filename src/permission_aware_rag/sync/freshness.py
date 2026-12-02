"""Freshness bookkeeping: which pass last vouched for a source, and the database clock.

A source is readable only while every kind of pass (`changes`, `identity`, `reconcile`) has
vouched for it within that kind's `max_age`, and it is not blocked. Row-level security enforces
this (`parag.hidden_sources()`); this module only writes the rows and reads them back.

`fresh_as_of` is the clock reading at the START of a successful pass: a pass that began before a
revocation never vouches for it, however late it finishes.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import Connection, text

Kind = Literal["changes", "identity", "reconcile"]
KINDS: tuple[Kind, ...] = ("changes", "identity", "reconcile")

DEFAULT_MAX_AGE: Mapping[Kind, timedelta] = {
    "changes": timedelta(minutes=15),
    "identity": timedelta(minutes=30),
    "reconcile": timedelta(hours=3),
}


def clock(conn: Connection) -> datetime:
    """`parag.clock()`: now(), unless the owner froze it."""
    when: datetime = conn.execute(text("SELECT parag.clock()")).scalar_one()
    return when


def ensure_state(
    conn: Connection, source: str, max_age: Mapping[Kind, timedelta] = DEFAULT_MAX_AGE
) -> None:
    """Create the source's rows (never fresh) if missing; existing limits are kept."""
    conn.execute(
        text(
            "INSERT INTO parag.sync_state (source, kind, max_age) "
            "SELECT :source, k, a FROM unnest(CAST(:kinds AS text[]), CAST(:ages AS interval[])) "
            "AS t(k, a) ON CONFLICT (source, kind) DO NOTHING"
        ),
        {"source": source, "kinds": list(KINDS), "ages": [max_age[k] for k in KINDS]},
    )


def vouch(
    conn: Connection,
    source: str,
    kinds: Iterable[Kind],
    as_of: datetime,
    *,
    cursor: str | None = None,
) -> None:
    """Record a successful pass that started at `as_of`. Never moves `fresh_as_of` backwards (a
    slow pass finishing after a faster, later one must not make the source look older)."""
    ensure_state(conn, source)
    conn.execute(
        text(
            "UPDATE parag.sync_state SET "
            "fresh_as_of = GREATEST(fresh_as_of, :as_of), last_run_at = parag.clock(), "
            "last_error = NULL, cursor = COALESCE(:cursor, cursor) "
            "WHERE source = :source AND kind = ANY(CAST(:kinds AS text[]))"
        ),
        {"source": source, "kinds": list(kinds), "as_of": as_of, "cursor": cursor},
    )


def record_error(
    conn: Connection,
    source: str,
    kind: Kind,
    error: str,
    max_age: Mapping[Kind, timedelta] = DEFAULT_MAX_AGE,
) -> None:
    """A failed pass: it vouches for nothing; the error is kept for `parag sync status`. The failed
    pass's own transaction rolled back, possibly with the source's first rows, so they are made
    here (with the caller's limits, not the defaults)."""
    from permission_aware_rag.identity.graph import add_source

    add_source(conn, source)
    ensure_state(conn, source, max_age)
    conn.execute(
        text(
            "UPDATE parag.sync_state SET last_run_at = parag.clock(), last_error = :error "
            "WHERE source = :source AND kind = :kind"
        ),
        {"source": source, "kind": kind, "error": error[:2000]},
    )


def cursor(conn: Connection, source: str) -> str | None:
    value: str | None = conn.execute(
        text("SELECT cursor FROM parag.sync_state WHERE source = :s AND kind = 'changes'"),
        {"s": source},
    ).scalar()
    return value


def set_max_age(conn: Connection, source: str, kind: Kind, max_age: timedelta) -> None:
    ensure_state(conn, source)
    conn.execute(
        text("UPDATE parag.sync_state SET max_age = :a WHERE source = :s AND kind = :k"),
        {"a": max_age, "s": source, "k": kind},
    )


def hidden_sources(conn: Connection) -> list[str]:
    return list(conn.execute(text("SELECT parag.hidden_sources()")).scalar_one())


def block(conn: Connection, source: str, reason: str) -> None:
    conn.execute(
        text(
            "INSERT INTO parag.sync_block (source, reason, blocked_at) "
            "VALUES (:s, :r, parag.clock()) ON CONFLICT (source) DO UPDATE SET reason = :r"
        ),
        {"s": source, "r": reason},
    )


def unblock(conn: Connection, source: str) -> bool:
    return bool(
        conn.execute(text("DELETE FROM parag.sync_block WHERE source = :s"), {"s": source}).rowcount
    )


@dataclass(frozen=True, slots=True)
class KindStatus:
    kind: Kind
    fresh_as_of: datetime | None
    max_age: timedelta
    last_run_at: datetime | None
    last_error: str | None
    fresh: bool


@dataclass(frozen=True, slots=True)
class SourceStatus:
    source: str
    hidden: bool
    blocked: str | None
    kinds: list[KindStatus]


def status(conn: Connection) -> list[SourceStatus]:
    """Every source's freshness, for `parag sync status` (ingest or owner connection)."""
    now = clock(conn)
    hidden = set(hidden_sources(conn))
    blocks: dict[str, str] = {
        r.source: r.reason
        for r in conn.execute(text("SELECT source, reason FROM parag.sync_block"))
    }
    rows = conn.execute(
        text(
            "SELECT s.name AS source, k.kind, st.fresh_as_of, st.max_age, st.last_run_at, "
            "st.last_error FROM parag.sources s "
            "CROSS JOIN unnest(CAST(:kinds AS text[])) AS k(kind) "
            "LEFT JOIN parag.sync_state st ON st.source = s.name AND st.kind = k.kind "
            "ORDER BY s.name, array_position(CAST(:kinds AS text[]), k.kind)"
        ),
        {"kinds": list(KINDS)},
    ).all()
    out: dict[str, list[KindStatus]] = {}
    for r in rows:
        max_age = r.max_age or DEFAULT_MAX_AGE[r.kind]
        fresh = r.fresh_as_of is not None and r.fresh_as_of + max_age > now
        out.setdefault(r.source, []).append(
            KindStatus(r.kind, r.fresh_as_of, max_age, r.last_run_at, r.last_error, fresh)
        )
    return [SourceStatus(s, s in hidden, blocks.get(s), kinds) for s, kinds in out.items()]


def freeze_clock(owner_conn: Connection, when: datetime | None) -> None:
    """OWNER connection only (nobody else may write sync_clock). None unfreezes."""
    owner_conn.execute(text("UPDATE parag.sync_clock SET frozen_at = :w WHERE id = 1"), {"w": when})
