"""Which connectors a worker (or `parag sync run`) serves, by name (`PARAG_CONNECTORS`).

Phase 4 has only the fake Kestrel world, held in memory (it never changes unless the process changes
it): `demo` is the one `parag demo synth` builds (50 people, 2,000 documents), `demo-small` a tiny
one for tests. Real connectors register here from phase 5.
"""

from datetime import datetime

from permission_aware_rag.connectors.base import Connector

DEMO_SEED = 7


def load_connectors(name: str, *, now: datetime | None = None) -> dict[str, Connector]:
    """`now`: the database clock, so the fakes' planted expiries mean the same moment to them as
    to row-level security."""
    if name in ("demo", "demo-small"):
        from permission_aware_rag.connectors.fake.world import kestrel_world

        small = name == "demo-small"
        world = kestrel_world(DEMO_SEED, people=8 if small else 50, documents=30 if small else 2000)
        if now is not None:
            world.drive.now = now
        return {c.source: c for c in world.connectors()}
    raise ValueError(f"unknown connector set {name!r} (phase 4 has 'demo' and 'demo-small')")
