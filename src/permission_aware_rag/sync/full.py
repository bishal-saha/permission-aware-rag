"""Full sync of one connector: the whole source, compared with what is stored, in one transaction.

The caller owns the transaction (`with ingest_engine.begin() as conn: full_sync(conn, c)`), so a
failure anywhere (the source goes away halfway, a connector breaks the confinement rules) leaves
the previous state untouched: readers never see half a sync, and a half-applied revocation cannot
become a half-applied grant.

Two syncs of the same source never interleave: each takes a per-source advisory lock for the rest
of its transaction (otherwise a slow sync could commit a grant that a later one already saw
revoked). Different sources take different locks; they still queue briefly on the one
membership-version row when both register a source or change memberships (safe, only slower).

What a connector may hand over:
- ACL principals: `user:`, `domain:`, and only its OWN `group:<source>:…` and `public:<source>`;
- memberships: only into its own groups.
Breaking either rule aborts the sync (`ConnectorError`): it is a buggy or hostile connector. A
MALFORMED principal (a bad email from the source) is dropped and counted instead: it grants
nothing, and one bad row must not block every other change, revocations included.

Order matters:
1. identity links, then memberships (source users are resolved through the links just written);
2. documents: ACL first, then content (new chunks copy the document's ACL in a trigger);
3. documents the source no longer lists are deleted (their chunks go with them).

Digests keep unchanged documents untouched (no rewritten rows, no re-embedding in phase 3), but the
stored ACL itself is compared too, so a full pass also repairs an ACL edited behind its back.
Memberships are diffed, not replaced, so an unchanged source does not bump the membership version
and empty every principal cache.

Incremental sync (change feeds, permission-only events) is phase 4; this full pass stays as the
reconcile that catches whatever events miss.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import Connection, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from permission_aware_rag.acl import acl_digest, content_digest
from permission_aware_rag.connectors.base import Acl, Connector, ConnectorError, IdentityLink
from permission_aware_rag.identity.graph import MEMBER_KINDS, add_source
from permission_aware_rag.ingest.chunk import chunk
from permission_aware_rag.ingest.parse import UnsupportedContent, clean, parse
from permission_aware_rag.principals import InvalidPrincipal, Principal, PrincipalKind, user
from permission_aware_rag.store.tables import chunks, documents, identity_links, memberships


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


class _Counts(dict[str, int]):
    def bump(self, key: str, by: int = 1) -> None:
        self[key] = self.get(key, 0) + by


def _parse(text_: str, counts: _Counts) -> Principal | None:
    """A principal, or None (counted) when the source handed over something malformed."""
    try:
        return Principal.parse(text_)
    except InvalidPrincipal:
        counts.bump("rejected_principals")
        return None


def _own_group(source: str, group: Principal) -> str:
    """A group this source may write members into: `group:<source>:…`, nothing else."""
    if group.kind is not PrincipalKind.GROUP or not group.value.startswith(f"{source}:"):
        raise ConnectorError(f"{source} may only write members of group:{source}:…, not {group}")
    return str(group)


def _check_acl_principal(source: str, p: Principal) -> None:
    """ACLs may name people and domains, and only this source's own groups and public."""
    if p.kind in (PrincipalKind.USER, PrincipalKind.DOMAIN):
        return
    if p.kind is PrincipalKind.GROUP and p.value.startswith(f"{source}:"):
        return
    if p.kind is PrincipalKind.PUBLIC and p.value == source:
        return
    raise ConnectorError(f"{source} may not put {p} on an ACL")


def _sync_links(conn: Connection, source: str, links: Iterable[IdentityLink]) -> dict[str, str]:
    """Replace this source's identity links. Returns source user id -> email, verified only."""
    wanted: dict[str, tuple[str, bool]] = {}
    for link in links:
        if link.external_id in wanted:
            raise ConnectorError(f"two identity links for {source} user {link.external_id!r}")
        try:
            email = user(link.email).value
        except InvalidPrincipal:
            continue  # an address parag cannot use: no link, so no access
        wanted[link.external_id] = (email, link.verified)
    stored = {
        r.external_id: (r.email, r.verified)
        for r in conn.execute(
            select(identity_links.c.external_id, identity_links.c.email, identity_links.c.verified)
            .where(identity_links.c.source == source)
        )
    }  # fmt: skip
    gone = [k for k in stored if k not in wanted]
    if gone:  # one array parameter, however many rows
        conn.execute(
            text(
                "DELETE FROM parag.identity_links WHERE source = :source "
                "AND external_id = ANY(CAST(:ids AS text[]))"
            ),
            {"source": source, "ids": gone},
        )
    for external_id, (email, verified) in wanted.items():
        if stored.get(external_id) == (email, verified):
            continue
        if external_id in stored:
            conn.execute(
                update(identity_links)
                .where(identity_links.c.source == source)
                .where(identity_links.c.external_id == external_id)
                .values(email=email, verified=verified)
            )
        else:
            conn.execute(
                insert(identity_links).values(
                    source=source, external_id=external_id, email=email, verified=verified
                )
            )
    return {k: email for k, (email, verified) in wanted.items() if verified}


def _sync_memberships(conn: Connection, source: str, wanted: set[tuple[str, str]]) -> None:
    """Make this source's memberships (those INTO its own groups) exactly `wanted`."""
    stored = {
        (r.member, r.group_id)
        for r in conn.execute(
            select(memberships.c.member, memberships.c.group_id).where(
                func.starts_with(memberships.c.group_id, f"group:{source}:")
            )
        )
    }
    gone = sorted(stored - wanted)
    new = wanted - stored
    if gone:
        conn.execute(
            text(
                "DELETE FROM parag.memberships m "
                "USING unnest(CAST(:members AS text[]), CAST(:groups AS text[])) AS g(member, gid) "
                "WHERE m.member = g.member AND m.group_id = g.gid"
            ),
            {"members": [m for m, _ in gone], "groups": [g for _, g in gone]},
        )
    if new:
        conn.execute(insert(memberships), [{"member": m, "group_id": g} for m, g in sorted(new)])


def _resolve_acl(source: str, acl: Acl, emails: dict[str, str], counts: _Counts) -> tuple[str, ...]:
    resolved: set[str] = set()
    for text_ in acl.principals:
        p = _parse(text_, counts)
        if p is not None:
            _check_acl_principal(source, p)
            resolved.add(str(p))
    for external_id in acl.source_users:
        email = emails.get(external_id)
        if email is None:
            counts.bump("unresolved_users")
        else:
            resolved.add(str(user(email)))
    return tuple(sorted(resolved))


def full_sync(conn: Connection, connector: Connector) -> SyncReport:
    source = connector.source
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('parag:sync:' || :source, 0))"),
        {"source": source},
    )
    add_source(conn, source)
    counts = _Counts()

    snapshot = connector.list_principals()
    emails = _sync_links(conn, source, snapshot.links)
    wanted: set[tuple[str, str]] = set()
    for member_text, group_text in snapshot.memberships:
        member, group = _parse(member_text, counts), _parse(group_text, counts)
        if member is None or group is None:
            continue
        if member.kind not in MEMBER_KINDS:
            raise ConnectorError(f"{member} cannot be a member of a group")
        wanted.add((str(member), _own_group(source, group)))
    for external_user, group_text in snapshot.user_memberships:
        group = _parse(group_text, counts)
        if group is None:
            continue
        group_id = _own_group(source, group)
        email = emails.get(external_user)
        if email is None:
            counts.bump("unresolved_users")
            continue
        wanted.add((str(user(email)), group_id))
    _sync_memberships(conn, source, wanted)

    stored = {
        r.external_id: r
        for r in conn.execute(
            select(
                documents.c.id,
                documents.c.external_id,
                documents.c.title,
                documents.c.url,
                documents.c.acl_principals,
                documents.c.acl_digest,
                documents.c.content_digest,
            ).where(documents.c.source == source)
        )
    }
    seen: set[str] = set()
    for meta in connector.list_documents():
        if meta.external_id in seen:
            raise ConnectorError(f"{source} listed document {meta.external_id!r} twice")
        seen.add(meta.external_id)
        acl = _resolve_acl(source, connector.fetch_acl(meta.external_id), emails, counts)
        a_digest = acl_digest(acl)
        content = connector.fetch_content(meta.external_id)
        c_digest = content_digest(content, meta.mime_type)
        row = stored.get(meta.external_id)
        title, url = clean(meta.title), clean(meta.url) if meta.url is not None else None

        if row is None:
            doc_id = conn.execute(
                insert(documents)
                .values(
                    source=source,
                    external_id=meta.external_id,
                    title=title,
                    url=url,
                    acl_principals=list(acl),
                    acl_digest=a_digest,
                    content_digest=c_digest,
                )
                .returning(documents.c.id)
            ).scalar_one()
            _write_chunks_safely(conn, doc_id, content, meta.mime_type, acl, counts)
            counts.bump("added")
            continue

        acl_changed = row.acl_digest != a_digest or tuple(row.acl_principals) != acl
        content_changed = row.content_digest != c_digest
        changed: dict[str, object] = {}
        if (row.title, row.url) != (title, url):
            changed.update(title=title, url=url)
            counts.bump("metadata_updated")
        if acl_changed:
            # The trigger copies the new ACL to every chunk in this same statement.
            changed.update(acl_principals=list(acl), acl_digest=a_digest)
            counts.bump("acl_updated")
        if content_changed:
            changed["content_digest"] = c_digest
            counts.bump("content_updated")
        if changed:
            conn.execute(
                update(documents)
                .where(documents.c.id == row.id)
                .values(**changed, updated_at=func.now())
            )
        if content_changed:
            conn.execute(text("DELETE FROM parag.chunks WHERE document_id = :id"), {"id": row.id})
            _write_chunks_safely(conn, row.id, content, meta.mime_type, acl, counts)
        if not changed:
            counts.bump("unchanged")

    gone = [r.id for k, r in stored.items() if k not in seen]
    if gone:  # one array parameter: emptying a large source must not hit the bind limit
        conn.execute(
            text("DELETE FROM parag.documents WHERE id = ANY(CAST(:ids AS bigint[]))"),
            {"ids": gone},
        )
        counts.bump("deleted", len(gone))

    return SyncReport(source=source, memberships=len(wanted), links=len(snapshot.links), **counts)


def _write_chunks_safely(
    conn: Connection,
    doc_id: int,
    content: str,
    mime_type: str,
    acl: tuple[str, ...],
    counts: _Counts,
) -> None:
    """Write one document's chunks in a savepoint. If the database refuses them, the document keeps
    no chunks and its content digest is cleared (so the next sync retries it), and the rest of the
    sync, revocations included, still commits."""
    try:
        with conn.begin_nested():
            _write_chunks(conn, doc_id, content, mime_type, acl, counts)
    except DBAPIError:
        counts.bump("failed")
        conn.execute(text("DELETE FROM parag.chunks WHERE document_id = :id"), {"id": doc_id})
        conn.execute(
            text("UPDATE parag.documents SET content_digest = NULL WHERE id = :id"), {"id": doc_id}
        )


def _write_chunks(
    conn: Connection,
    doc_id: int,
    content: str,
    mime_type: str,
    acl: tuple[str, ...],
    counts: _Counts,
) -> None:
    """Parse and chunk; embeddings are left NULL for the catch-up pass (`embed_pending`).

    A chunk without an embedding is never returned by a search, so a document is searchable only
    once embedded, but its permissions are right from the moment the sync commits.
    """
    try:
        text_ = parse(content, mime_type)
    except UnsupportedContent:
        counts.bump("unparsed")
        return
    pieces = chunk(text_)
    if pieces:
        # acl_principals is overwritten by the trigger from the document; passed for clarity.
        conn.execute(
            insert(chunks),
            [
                {"document_id": doc_id, "ordinal": c.ordinal, "text": c.text,
                 "acl_principals": list(acl)}
                for c in pieces
            ],
        )  # fmt: skip
