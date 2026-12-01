"""The full-size synthetic org (50 people, 2,000 documents) through sync and row-level security.

Also proves the check can fail: a connector with a planted mapping bug must produce leaks.
"""

import random
import time
from collections.abc import Iterable, Sequence
from datetime import datetime

import pytest
from sqlalchemy import Engine

from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.drive import DriveConnector
from permission_aware_rag.connectors.fake.github import GitHubConnector
from permission_aware_rag.connectors.fake.world import World, kestrel_world, sync_world
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending
from permission_aware_rag.leakcheck import CheckReport, check
from permission_aware_rag.query.search import Path, SearchResult, search
from permission_aware_rag.sync.full import full_sync

pytestmark = pytest.mark.usefixtures("clean_db")


EMBEDDER = HashEmbedder()
PROBES = EMBEDDER.embed(["budget forecast", "refund approval", "architecture decision"])


def run_check(world: World, query_engine: Engine, cache: PrincipalCache) -> CheckReport:
    return check(query_engine, cache, world.check_emails(), world.oracles(), probes=PROBES)


def describe(report: CheckReport, log: list[str]) -> str:
    return "\n".join([*log, *map(str, report.leaks[:20] + report.over_denials[:20])])


def test_full_size_org_syncs_and_checks_clean(ingest_engine: Engine, query_engine: Engine) -> None:
    world = kestrel_world(7)
    started = time.monotonic()
    with ingest_engine.begin() as conn:
        reports = sync_world(conn, world)
    embed_pending(ingest_engine, EMBEDDER)
    assert sum(r.added for r in reports) == 2000
    cache = PrincipalCache()
    report = run_check(world, query_engine, cache)
    assert (report.people, report.documents, report.pairs) == (
        54,
        2000,
        108_000,
    )  # 50 people + 4 outsiders
    assert report.ok, describe(report, [])

    rng = random.Random(7)
    log: list[str] = []
    for _ in range(25):
        log.append(world.mutate(rng))
        with ingest_engine.begin() as conn:
            sync_world(conn, world)
        embed_pending(ingest_engine, EMBEDDER)
        report = run_check(world, query_engine, cache)
        assert report.ok, describe(report, log)
    print(f"\nfull-size org: sync + 26 checks in {time.monotonic() - started:.1f}s")


class IgnoresLimitedAccess(DriveConnector):
    """Planted bug: forgets `inherited_permissions_disabled` (limited-access folders)."""

    def _effective(self, item_id: str) -> tuple[frozenset[str], datetime | None]:
        saved = {i.id: i.inherited_permissions_disabled for i in self.drive.items.values()}
        for item in self.drive.items.values():
            item.inherited_permissions_disabled = False
        try:
            return super()._effective(item_id)
        finally:
            for item in self.drive.items.values():
                item.inherited_permissions_disabled = saved[item.id]


class TrustsUnverifiedEmails(GitHubConnector):
    """Planted bug: links every account as verified."""

    def list_principals(self):  # type: ignore[no-untyped-def]
        snap = super().list_principals()
        links = frozenset(type(link)(link.external_id, link.email, True) for link in snap.links)
        return type(snap)(snap.memberships, snap.user_memberships, links)


@pytest.mark.parametrize(
    ("buggy", "expected_access"),
    [
        (lambda w: IgnoresLimitedAccess(w.drive), Access.NONE),
        (lambda w: TrustsUnverifiedEmails(w.github), Access.UNVERIFIED_IDENTITY),
    ],
)
def test_a_planted_mapping_bug_is_caught(
    ingest_engine: Engine, query_engine: Engine, buggy, expected_access: Access
) -> None:  # type: ignore[no-untyped-def]
    world = kestrel_world(7, people=12, documents=200)
    connector: Connector = buggy(world)
    with ingest_engine.begin() as conn:
        sync_world(conn, world)
        full_sync(conn, connector)  # the buggy connector overwrites its source
    report = run_check(world, query_engine, PrincipalCache())
    assert report.leaks, "the planted bug went unnoticed"
    assert {v.access for v in report.leaks} == {expected_access}
    assert all(v.source == connector.source for v in report.leaks)


def test_a_search_that_skips_row_level_security_is_caught(
    ingest_engine: Engine, query_engine: Engine
) -> None:
    """Planted bug: the search reads through the INGEST engine, whose policy shows everything."""
    world = kestrel_world(7, people=12, documents=200)
    with ingest_engine.begin() as conn:
        sync_world(conn, world)
    embed_pending(ingest_engine, EMBEDDER)

    def wrong_engine(
        engine: Engine,
        principals: Iterable[str],
        vector: Sequence[float],
        *,
        k: int,
        path: Path,
        ef_search: int,
    ) -> SearchResult:
        return search(ingest_engine, principals, vector, k=k, path=path, ef_search=ef_search)

    report = check(query_engine, PrincipalCache(), world.check_emails(), world.oracles(),
                   probes=PROBES, searcher=wrong_engine)  # fmt: skip
    assert report.leaks
    assert {v.table for v in report.leaks} == {"search"}
