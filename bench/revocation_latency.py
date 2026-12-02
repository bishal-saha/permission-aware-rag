"""Revocation latency on the fake sources: how long a removed permission stays readable in parag.

    uv run python bench/revocation_latency.py [--documents 2000] [--trials 5]

For each (source, kind of revocation), on the synthetic Kestrel world synced in full:

1. apply ONE native revocation in the fake source, chosen so that a real person really loses a
   real document (checked with the source's oracle);
2. run the passes in the order the worker's schedule would reach them (change feed, identity poll,
   reconcile), timing each, and after each one ask row-level security (as that person, through the
   query role) whether the document is still there;
3. record which pass hid it, and how long that pass took.

Grant expiry needs no pass: the database clock is moved past the expiry and the document is checked
at once.

The worst case under the default schedule is the catching pass's interval plus its p95 time (a
revocation landing just after that pass started waits a whole interval). The fail-closed bound
holds even when that pass stops running: freshness is vouched with each pass's START time, so the
source is hidden at most `max_age` of that kind after the last start that could have missed the
revocation.

Needs an empty database (or --reset, which deletes ALL parag data first), and the owner
connection (only the owner may freeze the database clock, which the bench lines up with the fake
Drive's clock). Everything it writes is removed afterwards.
"""

import argparse
import json
import random
import statistics
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from sqlalchemy import Engine, create_engine, text

from permission_aware_rag.config import Settings
from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.connectors.fake.access import Access
from permission_aware_rag.connectors.fake.confluence import Ref
from permission_aware_rag.connectors.fake.drive import DrivePermission
from permission_aware_rag.connectors.fake.world import World, kestrel_world
from permission_aware_rag.db import scoped
from permission_aware_rag.demo import reset
from permission_aware_rag.doctor import make_query_engine
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.jobs import Schedule
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import SyncPolicy, reconcile, sync_changes, sync_identity

PASSES = ("changes", "identity", "reconcile")
# The bench moves the frozen clock by hours; it must not make sources stale (that would "catch"
# every revocation by hiding the whole source). Staleness bounds are reported, not exercised.
POLICY = SyncPolicy(max_age=dict.fromkeys(freshness.KINDS, timedelta(days=3650)))

Apply = Callable[[], None]


@dataclass(frozen=True)
class Scenario:
    source: str
    revocation: str
    candidates: Callable[[World, random.Random], Iterator[Apply]]
    expiry: bool = False  # the clock does it: no pass
    setup: Callable[[World], None] | None = None  # a native state to start from (synced first)


@dataclass(frozen=True)
class Result:
    source: str
    revocation: str
    caught_by: str  # changes | identity | reconcile | clock | not caught
    trials: int
    pass_p50_ms: float
    pass_p95_ms: float
    worst_case_s: float | None  # interval of the catching pass + p95, default schedule
    fail_closed_bound_s: float | None  # max_age of the catching kind (+ p95)


# ---- candidate revocations, per scenario -------------------------------------------------------


def _shuffled(rng: random.Random, items: list) -> list:  # type: ignore[type-arg]
    items = sorted(items, key=repr)
    rng.shuffle(items)
    return items


def drive_direct_share(w: World, rng: random.Random) -> Iterator[Apply]:
    perms = [(i.id, p.id) for i in w.drive.items.values() for p in i.permissions
             if p.type == "user" and p.view is None]  # fmt: skip
    for item, perm in _shuffled(rng, perms):
        yield partial(w.drive.unshare, item, perm)


def drive_group_member(w: World, rng: random.Random) -> Iterator[Apply]:
    pairs = [(g, m) for g, ms in w.drive.groups.items() for m in ms]
    for g, m in _shuffled(rng, pairs):
        yield partial(w.drive.remove_member, g, m)


def drive_limited_access(w: World, rng: random.Random) -> Iterator[Apply]:
    folders = [f for f in w.drive.folders() if not w.drive.items[f].inherited_permissions_disabled]
    for f in _shuffled(rng, folders):
        yield partial(w.drive.set_inherit, f, disabled=True)


def drive_expiry(w: World, rng: random.Random) -> Iterator[Apply]:
    perms = [
        (i.id, p)
        for i in w.drive.items.values()
        for p in i.permissions
        if p.type in ("user", "group") and p.view is None and p.expires_at is None
    ]
    for item, perm in _shuffled(rng, perms):

        def apply(item: str = item, perm: DrivePermission = perm) -> None:
            w.drive._replace(item, DrivePermission(
                perm.id, perm.type, perm.role, perm.target, perm.view, perm.allow_discovery,
                w.drive.now + timedelta(hours=1)))  # fmt: skip

        yield apply


def confluence_restriction(w: World, rng: random.Random) -> Iterator[Apply]:
    accounts = sorted(w.confluence.accounts)
    for page in _shuffled(rng, sorted(w.confluence.pages)):
        only: Ref = ("account", rng.choice(accounts))
        yield partial(w.confluence.set_view_restriction, page, {only})


def confluence_group_member(w: World, rng: random.Random) -> Iterator[Apply]:
    pairs = [(g, a) for g, accs in w.confluence.groups.items() for a in accs]
    for g, a in _shuffled(rng, pairs):
        yield partial(w.confluence.groups[g].discard, a)


def confluence_space_grant(w: World, rng: random.Random) -> Iterator[Apply]:
    grants = [(k, ref) for k, s in w.confluence.spaces.items() for ref in s.read]
    for key, ref in _shuffled(rng, grants):
        yield partial(w.confluence.revoke_space, key, ref)


def github_collaborator(w: World, rng: random.Random) -> Iterator[Apply]:
    pairs = [(r.name, c) for r in w.github.repos.values() for c in r.collaborators]
    for repo, login in _shuffled(rng, pairs):
        yield partial(w.github.remove_collaborator, repo, login)


def github_team_member(w: World, rng: random.Random) -> Iterator[Apply]:
    pairs = [(t.name, m) for t in w.github.teams.values() for m in t.members]
    for team, login in _shuffled(rng, pairs):
        yield partial(w.github.remove_team_member, team, login)


def github_private(w: World, rng: random.Random) -> Iterator[Apply]:
    public = [r for r in sorted(w.github.repos) if w.github.repos[r].visibility == "public"]
    for repo in _shuffled(rng, public):
        yield partial(w.github.set_visibility, repo, "private")


def github_base_read(w: World) -> None:
    w.github.base = "read"


def github_base(w: World, rng: random.Random) -> Iterator[Apply]:
    if w.github.base == "read":
        yield partial(setattr, w.github, "base", "none")


def github_unverified(w: World, rng: random.Random) -> Iterator[Apply]:
    logins = [a for a in sorted(w.github.accounts) if w.github.accounts[a].verified]
    for login in _shuffled(rng, logins):
        yield partial(setattr, w.github.accounts[login], "verified", False)


SCENARIOS = (
    Scenario("gdrive", "direct share removed", drive_direct_share),
    Scenario("gdrive", "folder set to limited access", drive_limited_access),
    Scenario("gdrive", "removed from a Google group", drive_group_member),
    Scenario("gdrive", "share expires", drive_expiry, expiry=True),
    Scenario("confluence", "view restriction added", confluence_restriction),
    Scenario("confluence", "space permission revoked", confluence_space_grant),
    Scenario("confluence", "removed from a group", confluence_group_member),
    Scenario("github", "collaborator removed", github_collaborator),
    Scenario("github", "removed from a team", github_team_member),
    Scenario("github", "repository made private", github_private),
    Scenario("github", "org base permission read -> none", github_base, setup=github_base_read),
    Scenario("github", "account email unverified", github_unverified),
)


# ---- the bench -----------------------------------------------------------------------------


@dataclass
class Bench:
    owner: Engine
    ingest: Engine
    query: Engine
    world: World
    cache: PrincipalCache

    def connector(self, source: str) -> Connector:
        return {c.source: c for c in self.world.connectors()}[source]

    def mirror_clock(self) -> None:
        with self.owner.begin() as conn:
            freshness.freeze_clock(conn, self.world.drive.now)

    def reconcile_all(self) -> None:
        for source in ("gdrive", "confluence", "github"):
            self.run("reconcile", source)

    def run(self, name: str, source: str) -> float:
        """One pass in its own transaction; returns its wall time in ms (commit included)."""
        fn = {"changes": sync_changes, "identity": sync_identity, "reconcile": reconcile}[name]
        started = time.perf_counter()
        with self.ingest.begin() as conn:
            fn(conn, self.connector(source), policy=POLICY)
        return (time.perf_counter() - started) * 1000

    def visible(self, email: str, source: str, doc: str) -> bool:
        with self.query.connect() as conn:
            principals = self.cache.get(conn, email)
        with scoped(self.query, principals) as conn:
            found = conn.execute(
                text("SELECT 1 FROM parag.documents WHERE source = :s AND external_id = :d"),
                {"s": source, "d": doc},
            ).first()
        return found is not None


def _readable(world: World, source: str) -> set[tuple[str, str]]:
    oracle = world.oracles()[source]
    docs = list(oracle.document_ids())
    return {(e, d) for e in world.emails() for d in docs if oracle.can_read(e, d) is Access.READ}


def prepare(
    owner: Engine, ingest: Engine, query: Engine, *, people: int, documents: int, seed: int
) -> Bench:
    world = kestrel_world(seed, people=people, documents=documents)
    bench = Bench(owner, ingest, query, world, PrincipalCache())
    bench.mirror_clock()
    bench.reconcile_all()
    return bench


def measure(bench: Bench, scenario: Scenario, *, trials: int, seed: int) -> Result:
    rng = random.Random(f"{seed}:{scenario.source}:{scenario.revocation}")  # noqa: S311
    if scenario.setup is not None:
        scenario.setup(bench.world)
        bench.reconcile_all()
    caught: list[str] = []
    times: list[float] = []
    for _ in range(trials):
        found = _one_trial(bench, scenario, rng)
        if found is None:
            break  # no more candidates in this world
        kind, ms = found
        caught.append(kind)
        times.append(ms)
        bench.reconcile_all()  # settle everything before the next trial
    if not caught:
        return Result(scenario.source, scenario.revocation, "no candidate", 0, 0, 0, None, None)
    kind = max(set(caught), key=caught.count)  # the same every time, in practice
    if len(set(caught)) > 1:
        kind = "/".join(sorted(set(caught)))
    p50 = statistics.median(times)
    p95 = sorted(times)[max(0, round(0.95 * len(times)) - 1)]
    interval = Schedule.default().every
    worst = bound = None
    if kind in PASSES:
        worst = interval[kind].total_seconds() + p95 / 1000  # type: ignore[index]
        bound = freshness.DEFAULT_MAX_AGE[kind].total_seconds() + p95 / 1000  # type: ignore[index]
    elif kind == "clock":
        worst = bound = 0.0
    return Result(scenario.source, scenario.revocation, kind, len(times), round(p50, 1),
                  round(p95, 1), worst, bound)  # fmt: skip


def _one_trial(bench: Bench, scenario: Scenario, rng: random.Random) -> tuple[str, float] | None:
    world, source = bench.world, scenario.source
    before = _readable(world, source)
    for apply in scenario.candidates(world, rng):
        apply()
        if scenario.expiry:
            bench.run("changes", source)  # the expiry itself arrives as a permission change
            world.drive.advance(timedelta(hours=1))
            bench.mirror_clock()
        lost = sorted(before - _readable(world, source))
        if not lost:
            if scenario.expiry:
                bench.reconcile_all()
            before = _readable(world, source)
            continue
        email, doc = rng.choice(lost)
        if not scenario.expiry and not bench.visible(email, source, doc):
            # parag was not showing it before this revocation either (an earlier candidate in
            # this trial changed it without a pass): nothing to time here; settle and go on.
            bench.reconcile_all()
            before = _readable(world, source)
            continue
        if scenario.expiry:
            return ("clock", 0.0) if not bench.visible(email, source, doc) else ("not caught", 0.0)
        for name in PASSES:
            ms = bench.run(name, source)
            if not bench.visible(email, source, doc):
                return name, ms
        return "not caught", 0.0
    return None


def markdown(results: list[Result], *, documents: int, note: str) -> str:
    def secs(s: float | None) -> str:
        if s is None:
            return "-"
        if s == 0:
            return "at expiry"
        return f"{s / 60:.1f} min" if s < 3600 else f"{s / 3600:.1f} h"

    rows = [
        "| Source | Revocation | Caught by | Pass p50 / p95 ms | Worst case (default schedule) "
        "| Fail-closed bound |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        timing = (
            "-"
            if r.caught_by in ("clock", "no candidate")
            else f"{r.pass_p50_ms:,.0f} / {r.pass_p95_ms:,.0f}"
        )
        rows.append(f"| {r.source} | {r.revocation} | {r.caught_by} | {timing} | "
                    f"{secs(r.worst_case_s)} | {secs(r.fail_closed_bound_s)} |")  # fmt: skip
    head = f"Revocation latency, fake sources, {documents:,} documents. {note}".strip()
    return head + "\n\n" + "\n".join(rows) + "\n"


def cleanup(owner: Engine, ingest: Engine) -> None:
    with ingest.begin() as conn:
        reset(conn)
    with owner.begin() as conn:
        freshness.freeze_clock(conn, None)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--people", type=int, default=50)
    ap.add_argument("--documents", type=int, default=2000)
    ap.add_argument("--trials", type=int, default=5)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="bench/results")
    ap.add_argument("--reset", action="store_true", help="delete ALL parag data first")
    args = ap.parse_args(argv)
    s = Settings()
    if not (s.owner_database_url and s.ingest_database_url and s.query_database_url):
        print("Set PARAG_OWNER_DATABASE_URL, PARAG_INGEST_DATABASE_URL and "
              "PARAG_QUERY_DATABASE_URL.", file=sys.stderr)  # fmt: skip
        return 2
    owner = create_engine(s.owner_database_url)
    ingest = create_engine(s.ingest_database_url)
    query = make_query_engine(s.query_database_url)
    try:
        with ingest.begin() as conn:
            if conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one():
                if not args.reset:
                    print("The database has data; use --reset to delete it first.",
                          file=sys.stderr)  # fmt: skip
                    return 1
                reset(conn)
        started = time.monotonic()
        bench = prepare(owner, ingest, query, people=args.people, documents=args.documents,
                        seed=args.seed)  # fmt: skip
        results = [measure(bench, sc, trials=args.trials, seed=args.seed) for sc in SCENARIOS]
        took = time.monotonic() - started
    finally:
        cleanup(owner, ingest)
        for e in (owner, ingest, query):
            e.dispose()
    note = f"{args.trials} trials each; took {took:.0f} s."
    table = markdown(results, documents=args.documents, note=note)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (out / f"revocation-{stamp}.md").write_text(table)
    (out / f"revocation-{stamp}.json").write_text(
        json.dumps([asdict(r) for r in results], indent=2)
    )
    print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
