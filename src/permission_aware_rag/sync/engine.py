"""The sync engine: three kinds of pass over one source, each in the caller's transaction.

- `sync_changes`: read the source's change feed from the stored cursor and read back every document
  it names (DOCUMENT: in full; PERMISSIONS: metadata and ACL only, never content, so chunks and
  embeddings stay). An IDENTITY change runs the identity pass with an ACL pass. Then the expiry
  sweep: documents whose `acl_valid_until` has passed (hidden by row-level security meanwhile) are
  read again. A feed that cannot say (`complete=False`, or no cursor yet) asks for a reconcile.
- `sync_identity`: identity links and memberships. When links changed, or memberships changed and
  the source's ACLs are flattened through them (`acl_depends_on_identity`), every stored document's
  ACL is read again.
- `reconcile`: the full pass, the safety net for whatever the events miss. It takes the feed's
  cursor BEFORE listing anything (so nothing between the two is lost), skips reading content whose
  version is unchanged, and vouches for all three kinds.

Each pass vouches for its kind with the clock at its start (`freshness.vouch`); row-level security
hides a source once any kind is older than its `max_age`. The mass-delete guard holds a pass's
deletes when there are too many, blocks (hides) the source, and lets everything else commit.
Only a reconcile clears a block: one with `allow_mass_delete`, or one that does not trip.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import Connection, text

from permission_aware_rag.connectors.base import (
    ChangeKind,
    Connector,
    ConnectorError,
    DocumentGone,
    DocumentMeta,
)
from permission_aware_rag.identity.graph import add_source
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.apply import (
    Counts,
    apply_document,
    apply_identity,
    delete_documents,
    expired_documents,
    lock_source,
    stored_documents,
    verified_emails,
)
from permission_aware_rag.sync.freshness import Kind


@dataclass(frozen=True, slots=True)
class SyncPolicy:
    mass_delete_min: int = 50
    mass_delete_fraction: float = 0.2
    max_age: dict[Kind, timedelta] = field(default_factory=lambda: dict(freshness.DEFAULT_MAX_AGE))

    def trips(self, deleting: int, stored: int) -> bool:
        return deleting >= self.mass_delete_min and deleting > self.mass_delete_fraction * stored


DEFAULT_POLICY = SyncPolicy()


@dataclass(frozen=True, slots=True)
class SyncReport:
    source: str
    added: int = 0
    content_updated: int = 0
    acl_updated: int = 0
    metadata_updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    memberships: int = 0
    links: int = 0
    unresolved_users: int = 0
    rejected_principals: int = 0
    unparsed: int = 0  # documents stored without chunks: a content type parag cannot parse yet
    failed: int = 0  # documents whose chunks could not be written (kept, ACL applied, retried)
    held_deletes: int = 0  # deletes the mass-delete guard held (the source is blocked)
    expired: int = 0  # documents read again because a grant behind their ACL expired
    changes: int = 0  # change-feed entries applied
    identity_changed: bool = False
    needs_reconcile: bool = False  # the feed could not say what changed: run a reconcile

    @property
    def blocked(self) -> bool:
        return self.held_deletes > 0


def _report(source: str, counts: Counts, **flags: bool) -> SyncReport:
    values: dict[str, Any] = {**counts, **flags}
    return SyncReport(source=source, **values)


def _start(conn: Connection, source: str, policy: SyncPolicy) -> None:
    # The pass reads stored state after taking the lock; under REPEATABLE READ or SERIALIZABLE its
    # snapshot would predate the lock, and a pass could act on what another one already changed.
    level = conn.execute(text("SHOW transaction_isolation")).scalar_one()
    if level != "read committed":
        raise RuntimeError(f"sync passes need READ COMMITTED, not {level}")
    lock_source(conn, source)
    add_source(conn, source)
    freshness.ensure_state(conn, source, policy.max_age)


def mapping_key(connector: Connector) -> str:
    return str(getattr(connector, "mapping_key", ""))


def _mapping_changed(conn: Connection, connector: Connector) -> bool:
    """True when the connector's mapping settings differ from the ones the last reconcile used.
    Then the reconcile is un-vouched (the source is hidden) until a reconcile applies them."""
    row = conn.execute(
        text(
            "SELECT mapping_key, fresh_as_of FROM parag.sync_state "
            "WHERE source = :s AND kind = 'reconcile'"
        ),
        {"s": connector.source},
    ).first()
    if row is None or (row.mapping_key or "") == mapping_key(connector):
        return False
    if row.fresh_as_of is None:
        return True  # already un-vouched (or never reconciled): still waiting for a reconcile
    conn.execute(
        text(
            "UPDATE parag.sync_state SET fresh_as_of = NULL, "
            "last_error = 'connector mapping changed: reconcile needed' "
            "WHERE source = :s AND kind = 'reconcile'"
        ),
        {"s": connector.source},
    )
    return True


def _try_apply(
    conn: Connection,
    connector: Connector,
    meta: DocumentMeta,
    row: Any | None,
    emails: dict[str, str],
    counts: Counts,
    *,
    read_content: bool,
) -> bool:
    """apply_document, or False when the document vanished meanwhile (DocumentGone is raised
    before anything is written for it)."""
    try:
        apply_document(conn, connector, meta, row, emails, counts, read_content=read_content)
    except DocumentGone:
        return False
    return True


def _delete(
    conn: Connection,
    source: str,
    ids: list[int],
    stored: int,
    policy: SyncPolicy,
    counts: Counts,
    *,
    allow_mass_delete: bool = False,
) -> None:
    if not ids:
        return
    if not allow_mass_delete and policy.trips(len(ids), stored):
        freshness.block(
            conn,
            source,
            f"mass-delete guard: {len(ids)} of {stored} documents gone in one pass; confirm with "
            f"`parag sync run {source} --reconcile --allow-mass-delete`",
        )
        counts.bump("held_deletes", len(ids))
        return
    delete_documents(conn, ids)
    counts.bump("deleted", len(ids))


def _acl_pass(
    conn: Connection,
    connector: Connector,
    emails: dict[str, str],
    counts: Counts,
    policy: SyncPolicy,
) -> None:
    """Read every stored document's metadata and ACL again (never its content)."""
    stored = stored_documents(conn, connector.source)
    gone: list[int] = []
    for external_id, row in stored.items():
        meta = connector.fetch_meta(external_id)
        if meta is None or not _try_apply(
            conn, connector, meta, row, emails, counts, read_content=False
        ):
            gone.append(row.id)
    _delete(conn, connector.source, gone, len(stored), policy, counts)


def _identity(
    conn: Connection,
    connector: Connector,
    counts: Counts,
    policy: SyncPolicy,
    *,
    force_acl_pass: bool,
    acl_pass: bool = True,
) -> tuple[dict[str, str], bool]:
    """Apply links and memberships; then, if they can have changed any ACL, read the ACLs again
    (`acl_pass=False`: the caller reads every document anyway)."""
    result = apply_identity(conn, connector, counts)
    changed = result.links_changed or result.memberships_changed
    counts.bump("memberships", result.memberships)
    counts.bump("links", result.links)
    if acl_pass and (
        result.links_changed
        or (connector.acl_depends_on_identity and (result.memberships_changed or force_acl_pass))
    ):
        _acl_pass(conn, connector, result.emails, counts, policy)
    return result.emails, changed


def sync_identity(
    conn: Connection,
    connector: Connector,
    *,
    policy: SyncPolicy = DEFAULT_POLICY,
    force_acl_pass: bool = False,
) -> SyncReport:
    source = connector.source
    _start(conn, source, policy)
    if _mapping_changed(conn, connector):
        return SyncReport(source=source, needs_reconcile=True)
    started = freshness.clock(conn)
    counts = Counts()
    _, changed = _identity(conn, connector, counts, policy, force_acl_pass=force_acl_pass)
    freshness.vouch(conn, source, ["identity"], started)
    return _report(source, counts, identity_changed=changed)


def sync_changes(
    conn: Connection, connector: Connector, *, policy: SyncPolicy = DEFAULT_POLICY
) -> SyncReport:
    source = connector.source
    _start(conn, source, policy)
    if _mapping_changed(conn, connector):
        return SyncReport(source=source, needs_reconcile=True)
    # Vouch only for what the feed can already show: its start, minus how far the feed may lag.
    started = freshness.clock(conn) - getattr(connector, "feed_lag", timedelta(0))
    since = freshness.cursor(conn, source)
    if since is None:  # never reconciled: there is nothing to resume from
        return SyncReport(source=source, needs_reconcile=True)
    batch = connector.changes(since)
    if not batch.complete:
        return SyncReport(source=source, needs_reconcile=True)

    counts = Counts()
    identity_changed = False
    if any(c.kind is ChangeKind.IDENTITY for c in batch.changes):
        emails, identity_changed = _identity(conn, connector, counts, policy, force_acl_pass=True)
        freshness.vouch(conn, source, ["identity"], started)
    else:
        emails = verified_emails(conn, source)

    wanted: dict[str, ChangeKind] = {}
    for change in batch.changes:
        if change.kind is ChangeKind.IDENTITY or change.external_id is None:
            continue
        if wanted.get(change.external_id) is not ChangeKind.DOCUMENT:
            wanted[change.external_id] = change.kind
    expired = [e for e in expired_documents(conn, source, started) if e not in wanted]
    for external_id in expired:
        wanted[external_id] = ChangeKind.PERMISSIONS
    counts.bump("expired", len(expired))
    counts.bump("changes", len(batch.changes))

    stored = stored_documents(conn, source, list(wanted))
    gone: list[int] = []
    for external_id, kind in wanted.items():
        if kind not in (ChangeKind.DOCUMENT, ChangeKind.PERMISSIONS):
            raise ConnectorError(f"{source} sent an unknown change kind {kind!r}")
        meta = connector.fetch_meta(external_id)
        row = stored.get(external_id)
        read = kind is ChangeKind.DOCUMENT
        if meta is None or not _try_apply(
            conn, connector, meta, row, emails, counts, read_content=read
        ):
            if row is not None:
                gone.append(row.id)
    if gone:
        total = len(stored_documents(conn, source))
        _delete(conn, source, gone, total, policy, counts)
    freshness.vouch(conn, source, ["changes"], started, cursor=batch.cursor)
    return _report(source, counts, identity_changed=identity_changed)


def reconcile(
    conn: Connection,
    connector: Connector,
    *,
    policy: SyncPolicy = DEFAULT_POLICY,
    allow_mass_delete: bool = False,
) -> SyncReport:
    source = connector.source
    _start(conn, source, policy)
    started = freshness.clock(conn)
    start_cursor = connector.changes(None).cursor  # BEFORE listing: nothing in between is lost
    counts = Counts()
    emails, identity_changed = _identity(
        conn, connector, counts, policy, force_acl_pass=False, acl_pass=False
    )

    stored = stored_documents(conn, source)
    listed: set[str] = set()
    seen: set[str] = set()  # listed, and still there when read
    for meta in connector.list_documents():
        if meta.external_id in listed:
            raise ConnectorError(f"{source} listed document {meta.external_id!r} twice")
        listed.add(meta.external_id)
        row = stored.get(meta.external_id)
        if _try_apply(conn, connector, meta, row, emails, counts, read_content=True):
            seen.add(meta.external_id)
    gone = [row.id for external_id, row in stored.items() if external_id not in seen]
    _delete(conn, source, gone, len(stored), policy, counts, allow_mass_delete=allow_mass_delete)
    if not counts.get("held_deletes"):
        freshness.unblock(conn, source)
    freshness.vouch(conn, source, freshness.KINDS, started, cursor=start_cursor)
    conn.execute(
        text(
            "UPDATE parag.sync_state SET mapping_key = :k WHERE source = :s AND kind = 'reconcile'"
        ),
        {"k": mapping_key(connector), "s": source},
    )
    return _report(source, counts, identity_changed=identity_changed)
