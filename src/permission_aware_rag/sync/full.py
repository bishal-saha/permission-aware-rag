"""Full sync of one connector: the whole source, compared with what is stored, in one transaction.

The caller owns the transaction (`with ingest_engine.begin() as conn: full_sync(conn, c)`), so a
failure anywhere (the source goes away halfway, a connector hands over a bad principal) leaves the
previous state untouched: readers never see half a sync, and a half-applied revocation cannot
become a half-applied grant.

Order matters:
1. identity links, then memberships (source users are resolved through the links just written);
2. documents: ACL first, then content (new chunks copy the document's ACL in a trigger);
3. documents the source no longer lists are deleted (their chunks go with them).

The digests keep unchanged documents untouched: no rewritten rows, no re-embedding in phase 3.
Memberships are diffed, not replaced, so an unchanged source does not bump the membership version
and empty every principal cache.

Incremental sync (change feeds, permission-only events) is phase 4; this full pass stays as the
reconcile that catches whatever events miss.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import Connection, and_, delete, func, insert, select, tuple_, update

from permission_aware_rag.acl import acl_digest, content_digest, normalise_acl
from permission_aware_rag.connectors.base import Acl, Connector, ConnectorError, IdentityLink
from permission_aware_rag.identity.graph import MEMBER_KINDS, add_source
from permission_aware_rag.principals import InvalidPrincipal, Principal, PrincipalKind, user
from permission_aware_rag.store.tables import chunks, documents, identity_links, memberships


@dataclass(frozen=True, slots=True)
class SyncReport:
    source: str
    added: int = 0
    content_updated: int = 0
    acl_updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    memberships: int = 0
    links: int = 0
    unresolved_users: int = 0


def _principal(text_: str, what: str) -> Principal:
    try:
        return Principal.parse(text_)
    except InvalidPrincipal as exc:
        raise ConnectorError(f"invalid principal in {what}: {exc}") from None


def _own_group(source: str, text_: str) -> str:
    """A group this source may write members into: `group:<source>:…`, nothing else."""
    group = _principal(text_, "membership")
    if group.kind is not PrincipalKind.GROUP or not group.value.startswith(f"{source}:"):
        raise ConnectorError(f"{source} may only write members of group:{source}:…, not {group}")
    return str(group)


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
    if gone:
        conn.execute(
            delete(identity_links).where(
                and_(identity_links.c.source == source, identity_links.c.external_id.in_(gone))
            )
        )
    for external_id, (email, verified) in wanted.items():
        if stored.get(external_id) == (email, verified):
            continue
        if external_id in stored:
            conn.execute(
                update(identity_links)
                .where(
                    and_(
                        identity_links.c.source == source,
                        identity_links.c.external_id == external_id,
                    )
                )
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
    gone = stored - wanted
    new = wanted - stored
    if gone:
        conn.execute(
            delete(memberships).where(
                tuple_(memberships.c.member, memberships.c.group_id).in_(sorted(gone))
            )
        )
    if new:
        conn.execute(insert(memberships), [{"member": m, "group_id": g} for m, g in sorted(new)])


def _resolve_acl(acl: Acl, emails: dict[str, str]) -> tuple[tuple[str, ...], int]:
    resolved = set(acl.principals)
    unresolved = 0
    for external_id in acl.source_users:
        email = emails.get(external_id)
        if email is None:
            unresolved += 1
        else:
            resolved.add(str(user(email)))
    try:
        return normalise_acl(resolved), unresolved
    except InvalidPrincipal as exc:
        raise ConnectorError(f"invalid principal in an ACL: {exc}") from None


def full_sync(conn: Connection, connector: Connector) -> SyncReport:
    source = connector.source
    add_source(conn, source)
    counts = dict.fromkeys(
        ("added", "content_updated", "acl_updated", "unchanged", "deleted", "unresolved_users"), 0
    )

    snapshot = connector.list_principals()
    emails = _sync_links(conn, source, snapshot.links)
    wanted: set[tuple[str, str]] = set()
    for member_text, group_text in snapshot.memberships:
        member = _principal(member_text, "membership")
        if member.kind not in MEMBER_KINDS:
            raise ConnectorError(f"{member} cannot be a member of a group")
        wanted.add((str(member), _own_group(source, group_text)))
    for external_user, group_text in snapshot.user_memberships:
        group = _own_group(source, group_text)
        email = emails.get(external_user)
        if email is None:
            counts["unresolved_users"] += 1
            continue
        wanted.add((str(user(email)), group))
    _sync_memberships(conn, source, wanted)

    stored = {
        r.external_id: r
        for r in conn.execute(
            select(
                documents.c.id,
                documents.c.external_id,
                documents.c.title,
                documents.c.url,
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
        acl, unresolved = _resolve_acl(connector.fetch_acl(meta.external_id), emails)
        counts["unresolved_users"] += unresolved
        a_digest = acl_digest(acl)
        content = connector.fetch_content(meta.external_id)
        c_digest = content_digest(content)
        row = stored.get(meta.external_id)

        if row is None:
            doc_id = conn.execute(
                insert(documents)
                .values(
                    source=source,
                    external_id=meta.external_id,
                    title=meta.title,
                    url=meta.url,
                    acl_principals=list(acl),
                    acl_digest=a_digest,
                    content_digest=c_digest,
                )
                .returning(documents.c.id)
            ).scalar_one()
            _write_chunks(conn, doc_id, content, acl)
            counts["added"] += 1
            continue

        changed: dict[str, object] = {}
        if (row.title, row.url) != (meta.title, meta.url):
            changed.update(title=meta.title, url=meta.url)
        if row.acl_digest != a_digest:
            # The trigger copies the new ACL to every chunk in this same statement.
            changed.update(acl_principals=list(acl), acl_digest=a_digest)
            counts["acl_updated"] += 1
        if row.content_digest != c_digest:
            changed["content_digest"] = c_digest
            counts["content_updated"] += 1
        if changed:
            conn.execute(
                update(documents)
                .where(documents.c.id == row.id)
                .values(**changed, updated_at=func.now())
            )
        if row.content_digest != c_digest:
            conn.execute(delete(chunks).where(chunks.c.document_id == row.id))
            _write_chunks(conn, row.id, content, acl)
        if row.acl_digest == a_digest and row.content_digest == c_digest:
            counts["unchanged"] += 1

    gone = [r.id for k, r in stored.items() if k not in seen]
    if gone:
        conn.execute(delete(documents).where(documents.c.id.in_(gone)))
        counts["deleted"] = len(gone)

    return SyncReport(
        source=source,
        memberships=len(wanted),
        links=len(snapshot.links),
        **counts,
    )


def _write_chunks(conn: Connection, doc_id: int, content: str, acl: tuple[str, ...]) -> None:
    """Phase 2: one chunk per document. Phase 3 replaces this with parse → chunk → embed."""
    # acl_principals is overwritten by the trigger from the document; passed for clarity.
    conn.execute(
        insert(chunks).values(document_id=doc_id, ordinal=0, text=content, acl_principals=list(acl))
    )
