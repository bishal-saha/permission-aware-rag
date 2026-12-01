"""The change log every fake keeps, and what catches each kind of native change.

A fake records an entry only for the changes its REAL API reports (the Drive changes feed, a
Confluence CQL poll, GitHub App webhooks). Everything else reaches parag another way, which is
what `Catch` names, so the tests know when a change may legitimately still be invisible:

- "changes": the change feed reports it;
- "identity": the identity poll (`list_principals`) sees it;
- "reconcile": only the periodic full pass finds it;
- "clock": time alone (a grant expiring): row-level security hides it at the expiry moment;
- "none": nothing changed (a refused or empty mutation).
"""

import hashlib
from dataclasses import dataclass, field
from typing import Literal

from permission_aware_rag.connectors.base import Change, ChangeBatch, ChangeKind

Catch = Literal["changes", "identity", "reconcile", "clock", "none"]


def version_of(content: str) -> str:
    """A content revision marker, like a git blob sha or Drive's md5Checksum."""
    return hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()[:16]


@dataclass(slots=True)
class ChangeLog:
    """Entries (seq, kind, item). An item is whatever the fake reports (a file, a folder, a repo);
    the connector turns it into document ids when the feed is read."""

    entries: list[tuple[int, ChangeKind, str | None]] = field(default_factory=list)
    seq: int = 0
    first: int = 1  # the oldest seq still retained

    def record(self, kind: ChangeKind, item: str | None = None) -> None:
        self.seq += 1
        self.entries.append((self.seq, kind, item))

    def truncate(self) -> None:
        """Forget everything so far (a feed whose retention ran out)."""
        self.entries.clear()
        self.first = self.seq + 1

    def since(self, cursor: str | None) -> tuple[list[tuple[ChangeKind, str | None]], str, bool]:
        """(entries after cursor, new cursor, complete)."""
        if cursor is None:
            return [], str(self.seq), True
        try:
            after = int(cursor)
        except ValueError:
            return [], str(self.seq), False
        if after > self.seq or after + 1 < self.first:
            return [], str(self.seq), False  # a cursor from another log, or one that aged out
        return [(k, i) for s, k, i in self.entries if s > after], str(self.seq), True


def batch(changes: list[Change], cursor: str, complete: bool) -> ChangeBatch:
    """One change per document (DOCUMENT wins over PERMISSIONS), in first-seen order, with a single
    IDENTITY change first, so links are refreshed before any ACL is resolved."""
    per_doc: dict[str, ChangeKind] = {}
    identity = False
    for c in changes:
        if c.kind is ChangeKind.IDENTITY or c.external_id is None:
            identity = identity or c.kind is ChangeKind.IDENTITY
            continue
        if c.external_id not in per_doc or c.kind is ChangeKind.DOCUMENT:
            per_doc[c.external_id] = c.kind  # reassigning keeps the first position
    out = [Change(kind, doc) for doc, kind in per_doc.items()]
    if identity:
        out.insert(0, Change(ChangeKind.IDENTITY))
    return ChangeBatch(tuple(out), cursor, complete)
