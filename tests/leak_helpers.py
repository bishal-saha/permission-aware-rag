"""Sync a set of fake sources and run the leak check, for the fixture tests."""

from collections.abc import Iterable, Mapping

from sqlalchemy import Engine

from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.leakcheck import CheckReport, Oracle, check
from permission_aware_rag.sync.full import full_sync


def sync_and_check(
    ingest_engine: Engine,
    query_engine: Engine,
    sources: Iterable[tuple[Connector, Oracle]],
    people: Iterable[str],
    *,
    include_link_shares: bool = False,
    cache: PrincipalCache | None = None,
) -> CheckReport:
    sources = list(sources)
    with ingest_engine.begin() as conn:
        for connector, _ in sources:
            full_sync(conn, connector)
    oracles: Mapping[str, Oracle] = {c.source: o for c, o in sources}
    return check(
        query_engine,
        cache or PrincipalCache(),
        people,
        oracles,
        include_link_shares=include_link_shares,
    )


def assert_clean(report: CheckReport) -> None:
    problems = [str(v) for v in [*report.leaks, *report.over_denials]]
    assert not problems, "\n".join(problems)
