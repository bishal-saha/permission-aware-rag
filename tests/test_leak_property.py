"""The property-based leak test (design §5.6): the phase-2 done criterion.

Each example is a random sequence: build a small synthetic org from a drawn seed, then apply random
NATIVE permission changes (a Drive folder re-shared, a Confluence restriction added, a GitHub team
re-parented, an email unverified, the clock moved past an expiry …), resyncing after each one. After
every step, for every person, what row-level security returns must equal what the fake sources'
oracles allow: no leaks, no over-denials.

The principal cache lives for the whole sequence, as it would in a query service, so a stale
cached expansion after a membership change would show up as a leak.

Size: PARAG_LEAK_EXAMPLES sequences (default 200). CI's `leak` job runs 10,000 in shards, each with
its own `--hypothesis-seed`. A failure prints the shrunk sequence and a reproduction blob.
"""

import os
import random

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

from permission_aware_rag.connectors.fake.world import World, kestrel_world, sync_world
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.leakcheck import check

EXAMPLES = int(os.environ.get("PARAG_LEAK_EXAMPLES", "200"))
STEPS = 8


class LeakMachine(RuleBasedStateMachine):
    owner: Engine
    ingest: Engine
    query: Engine

    def __init__(self) -> None:
        super().__init__()
        self.world: World | None = None
        self.include_link_shares = False
        self.cache = PrincipalCache()
        self.log: list[str] = []

    def _sync(self) -> None:
        assert self.world is not None
        with self.ingest.begin() as conn:
            sync_world(conn, self.world, include_link_shares=self.include_link_shares)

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
        self._sync()

    @rule(source=st.sampled_from(["drive", "confluence", "github"]), rng_seed=st.integers(0, 2**32))
    def native_change(self, source: str, rng_seed: int) -> None:
        assert self.world is not None
        fake = getattr(self.world, source)
        self.log.append(fake.mutate(random.Random(rng_seed)))
        self._sync()

    @rule()
    def toggle_link_shares(self) -> None:
        self.include_link_shares = not self.include_link_shares
        self.log.append(f"config include_link_shares={self.include_link_shares}")
        self._sync()

    @invariant()
    def row_level_security_matches_the_sources(self) -> None:
        if self.world is None:
            return
        report = check(
            self.query,
            self.cache,
            self.world.check_emails(),
            self.world.oracles(),
            include_link_shares=self.include_link_shares,
        )
        problems = [str(v) for v in [*report.leaks, *report.over_denials][:20]]
        assert report.ok, "\n".join(["steps:", *self.log, "violations:", *problems])


@pytest.mark.usefixtures("clean_db")
@pytest.mark.timeout(max(120, EXAMPLES * 3))  # about 0.4 s per sequence; allow slow runners
def test_no_leaks_over_random_sequences(
    owner_engine: Engine, ingest_engine: Engine, query_engine: Engine
) -> None:
    LeakMachine.owner = owner_engine
    LeakMachine.ingest = ingest_engine
    LeakMachine.query = query_engine
    run_state_machine_as_test(
        LeakMachine,
        settings=settings(
            max_examples=EXAMPLES,
            stateful_step_count=STEPS,
            deadline=None,
            database=None,
            print_blob=True,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        ),
    )
