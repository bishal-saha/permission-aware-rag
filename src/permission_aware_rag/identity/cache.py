"""A per-process cache of expanded principal sets.

Each lookup costs one cheap read (`identity_state.membership_version`, bumped by a trigger on
every membership or source change). A cached set is reused only while the version is unchanged
and the TTL has not expired; the version is the mechanism, the TTL a backstop (for example
against a change made with triggers disabled).
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, text

from permission_aware_rag.identity.expand import expand
from permission_aware_rag.principals import user

_VERSION_SQL = text("SELECT membership_version FROM parag.identity_state WHERE id = 1")


@dataclass(frozen=True, slots=True)
class _Entry:
    version: int
    expires_at: float
    principals: frozenset[str]


class PrincipalCache:
    def __init__(
        self,
        ttl_s: float = 60.0,
        *,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def get(self, conn: Connection, email: str) -> frozenset[str]:
        key = user(email).value
        # Read the version BEFORE expanding. If memberships change in between, the new set is
        # stored under the old version and the next lookup recomputes. The other order could
        # store a stale set under the new version and serve it until the TTL runs out.
        version = int(conn.execute(_VERSION_SQL).scalar_one())
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None and entry.version == version and now < entry.expires_at:
            return entry.principals
        principals = expand(conn, key)
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = _Entry(version, now + self._ttl_s, principals)
            while len(self._entries) > self._max_entries:
                del self._entries[next(iter(self._entries))]  # oldest insertion first
        return principals

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
