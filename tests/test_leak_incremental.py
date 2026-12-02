"""The incremental leak test: the phase-4 done criterion.

Like the phase-2 machine, but nothing resyncs on its own. Each step is one of:
- a random NATIVE change in a fake source;
- one of the three passes over one source (change feed, identity poll, reconcile);
- the Drive clock moving (mirrored into the database's frozen clock);
- a change feed losing its history;
- the link-share setting flipping.

Each native change is caught by one kind of pass (the fakes say which, feed.Catch, following what
the real APIs report). Until that pass has run, the source OWES it, and its documents are not
checked. Every source that owes nothing must match its oracle exactly: no leaks, and no
over-denials except those parag means right now (withheld: a grant that expired and awaits the
sweep, a hidden or blocked source), computed from the database, never from the engine.

What this proves, beyond phase 2:
- every change a feed reports is applied right;
- every change the identity poll catches is applied right (including flattened ACLs and links);
- the reconcile repairs everything else;
- a lost feed history falls back to a reconcile;
- expiry hides at the expiry moment, with no pass at all.

Size: PARAG_LEAK_EXAMPLES sequences (default 100), like the phase-2 machine.
"""

import os
import random
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy import Engine, text

from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.connectors.fake.access import must_return
from permission_aware_rag.connectors.fake.feed import Catch
from permission_aware_rag.connectors.fake.world import World, kestrel_world
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending
from permission_aware_rag.leakcheck import check
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import SyncPolicy, reconcile, sync_changes, sync_identity

EXAMPLES = int(os.environ.get("PARAG_LEAK_EXAMPLES", "100"))
EMBEDDER = HashEmbedder()
QUESTIONS = EMBEDDER.embed(
    ["budget forecast and salaries", "refund approval policy", "architecture of checkout"]
)
STEPS = 20
# The kinds of native change, taken modulo each fake's count (Drive has 13, the most).
CHOICES = st.integers(0, 12)
FAKES = {"gdrive": "drive", "confluence": "confluence", "github": "github"}
SOURCES = sorted(FAKES)
# Long enough that the frozen clock (up to 72 h a step) never makes a source stale: staleness
# hiding has its own tests; here every source should be checkable once it owes nothing.
POLICY = SyncPolicy(max_age=dict.fromkeys(freshness.KINDS, timedelta(days=3650)))

WITHHELD = text(
    "SELECT source, external_id FROM parag.documents "
    "WHERE source = ANY(parag.hidden_sources()) OR acl_valid_until <= parag.clock()"
)


class IncrementalLeakMachine(RuleBasedStateMachine):
    owner: Engine
    ingest: Engine
    query: Engine

    def __init__(self) -> None:
        super().__init__()
        self.world: World | None = None
        self.include_link_shares = False
        self.cache = PrincipalCache()
        self.log: list[str] = []
        self.owes: dict[str, set[Catch]] = {s: set() for s in SOURCES}
        # For a source that owes a pass: every (email, source, id) its oracle allowed at any moment
        # since it last owed nothing. parag may still show those (it lags); anything else is a leak.
        self.recently_allowed: set[tuple[str, str, str]] = set()

    # ---- helpers -------------------------------------------------------------------------

    def _connector(self, source: str) -> Connector:
        assert self.world is not None
        connectors = self.world.connectors(include_link_shares=self.include_link_shares)
        return {c.source: c for c in connectors}[source]

    def _mirror_clock(self) -> None:
        assert self.world is not None
        with self.owner.begin() as conn:
            freshness.freeze_clock(conn, self.world.drive.now)

    def _pass(self, name: str, source: str) -> None:
        run = {"changes": sync_changes, "identity": sync_identity, "reconcile": reconcile}[name]
        with self.ingest.begin() as conn:
            report = run(conn, self._connector(source), policy=POLICY)
        embed_pending(self.ingest, EMBEDDER)
        if name == "reconcile":
            self.owes[source].clear()
        elif not report.needs_reconcile:
            self.owes[source].discard(name)  # type: ignore[arg-type]
        self._forget_settled()
        flag = " (needs reconcile)" if report.needs_reconcile else ""
        self.log.append(f"{name} {source}{flag}")

    # ---- rules ---------------------------------------------------------------------------

    @initialize(
        seed=st.integers(0, 2**32 - 1),
        people=st.integers(6, 10),
        documents=st.integers(24, 40),
    )
    def build(self, seed: int, people: int, documents: int) -> None:
        with self.owner.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE parag.chunks, parag.documents, parag.identity_links, "
                    "parag.memberships, parag.sources, parag.embedding_index, "
                    "parag.principal_stats RESTART IDENTITY CASCADE"
                )
            )
        self.world = kestrel_world(seed, people=people, documents=documents)
        self.log.append(f"world seed={seed} people={people} documents={documents}")
        self._mirror_clock()
        for source in SOURCES:
            self._pass("reconcile", source)

    # Hypothesis picks rules about evenly, so the common things get several rules (native changes,
    # settling) and the disruptive ones fire only on one draw in four.

    def _allowed_now(self, source: str) -> set[tuple[str, str, str]]:
        assert self.world is not None
        oracle = self.world.oracles()[source]
        return {
            (e, source, d)
            for e in self.world.check_emails()
            for d in oracle.document_ids()
            if must_return(oracle.can_read(e, d), include_link_shares=self.include_link_shares)
        }

    def _remember(self, source: str) -> None:
        """Before a change: what the source allows now may stay visible until it is caught."""
        self.recently_allowed |= self._allowed_now(source)

    def _forget_settled(self) -> None:
        self.recently_allowed = {t for t in self.recently_allowed if self.owes[t[1]]}

    def _native_change(self, source: str, choice: int, rng_seed: int) -> None:
        assert self.world is not None
        fake = getattr(self.world, FAKES[source])
        self._remember(source)
        # Hypothesis draws the KIND of change itself: it explores a small integer range evenly,
        # whereas the seeds it favours (0, 1, 2**32 …) would replay the same few changes.
        description, catch = fake.mutate_caught(random.Random(rng_seed), choice)
        self.log.append(f"{description} [caught by {catch}]")
        if catch in ("changes", "identity", "reconcile"):
            self.owes[source].add(catch)
        elif catch == "clock":
            self._mirror_clock()

    @rule(source=st.sampled_from(SOURCES), choice=CHOICES, rng_seed=st.integers(0, 2**32))
    def native_change(self, source: str, choice: int, rng_seed: int) -> None:
        self._native_change(source, choice, rng_seed)

    @rule(source=st.sampled_from(SOURCES), choice=CHOICES, rng_seed=st.integers(0, 2**32))
    def another_native_change(self, source: str, choice: int, rng_seed: int) -> None:
        self._native_change(source, choice, rng_seed)

    @rule(source=st.sampled_from(SOURCES), choice=CHOICES, rng_seed=st.integers(0, 2**32))
    def yet_another_native_change(self, source: str, choice: int, rng_seed: int) -> None:
        self._native_change(source, choice, rng_seed)

    def _settle(self, source: str, identity_first: bool) -> None:
        """Run exactly the passes the source owes (a reconcile only if one is owed), so it is
        checked right after the pass that is supposed to be enough."""
        owed = self.owes[source]
        if "reconcile" in owed:
            self._pass("reconcile", source)
            return
        order = ["identity", "changes"] if identity_first else ["changes", "identity"]
        for name in order:
            if name in owed:
                self._pass(name, source)

    @rule(source=st.sampled_from(SOURCES), identity_first=st.booleans())
    def settle(self, source: str, identity_first: bool) -> None:
        self._settle(source, identity_first)

    @rule(source=st.sampled_from(SOURCES), identity_first=st.booleans())
    def settle_again(self, source: str, identity_first: bool) -> None:
        self._settle(source, identity_first)

    @rule(
        source=st.sampled_from(SOURCES),
        name=st.sampled_from(["changes", "changes", "identity", "reconcile"]),
    )
    def run_a_pass(self, source: str, name: str) -> None:
        self._pass(name, source)

    @rule(hours=st.integers(1, 72), go=st.integers(0, 3))
    def advance_clock(self, hours: int, go: int) -> None:
        if go != 3:  # (not 0: Hypothesis tries the smallest values first)
            return
        assert self.world is not None
        self._remember("gdrive")  # (expiry needs no pass, but a pending Drive change may)
        self.world.drive.advance(timedelta(hours=hours))
        self._mirror_clock()
        self.log.append(f"clock +{hours}h")

    @rule(source=st.sampled_from(SOURCES), go=st.integers(0, 3))
    def lose_feed_history(self, source: str, go: int) -> None:
        if go != 3:  # (not 0: Hypothesis tries the smallest values first)
            return
        assert self.world is not None
        getattr(self.world, FAKES[source]).log.truncate()
        self.log.append(f"{source}: feed history lost")

    @rule(go=st.integers(0, 3))
    def toggle_link_shares(self, go: int) -> None:
        if go != 3:  # (not 0: Hypothesis tries the smallest values first)
            return
        self._remember("gdrive")
        self.include_link_shares = not self.include_link_shares
        self.owes["gdrive"].add("reconcile")  # a mapping change: no source event reports it
        self.log.append(f"config include_link_shares={self.include_link_shares}")

    # ---- the invariant -------------------------------------------------------------------

    @invariant()
    def every_source_that_owes_nothing_matches_its_oracle(self) -> None:
        if self.world is None:
            return
        with self.ingest.connect() as conn:
            withheld = {(r.source, r.external_id) for r in conn.execute(WITHHELD)}
        pending = {s for s, owed in self.owes.items() if owed}
        if os.environ.get("PARAG_LEAK_TRACE"):
            print("check after:", self.log[-1][:70], "| pending:", sorted(pending))
        report = check(
            self.query,
            self.cache,
            self.world.check_emails(),
            self.world.oracles(),
            include_link_shares=self.include_link_shares,
            probes=[QUESTIONS[len(self.log) % len(QUESTIONS)]],
            withheld=withheld,
            pending_sources=pending,
            recently_allowed=self.recently_allowed,
        )
        problems = [str(v) for v in [*report.leaks, *report.over_denials][:20]]
        owed = {s: sorted(o) for s, o in self.owes.items() if o}
        assert report.ok, "\n".join(
            ["steps:", *self.log, f"owed: {owed}", "violations:", *problems]
        )


@pytest.mark.usefixtures("clean_db")
@pytest.mark.timeout(int(os.environ.get("PARAG_LEAK_TIMEOUT", max(120, EXAMPLES * 6))))
def test_no_leaks_over_random_incremental_sequences(
    owner_engine: Engine, ingest_engine: Engine, query_engine: Engine
) -> None:
    IncrementalLeakMachine.owner = owner_engine
    IncrementalLeakMachine.ingest = ingest_engine
    IncrementalLeakMachine.query = query_engine
    run_state_machine_as_test(
        IncrementalLeakMachine,
        settings=settings(
            max_examples=EXAMPLES,
            stateful_step_count=STEPS,
            deadline=None,
            database=None,
            print_blob=True,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        ),
    )
