"""Writing what a connector says into the store: identity, one document at a time, deletions.

Every pass in `engine.py` is built from these pieces, inside the caller's transaction and under the
per-source advisory lock (`lock_source`), so readers never see half a pass and two passes of one
source never interleave (a slow pass could otherwise commit a grant that a later one already saw
revoked).

What a connector may hand over:
- ACL principals: `user:`, `domain:`, and only its OWN `group:<source>:…` and `public:<source>`;
- memberships: only into its own groups.
Breaking either rule aborts the pass (`ConnectorError`): it is a buggy or hostile connector. A
MALFORMED principal (a bad email from the source) is dropped and counted instead: it grants nothing,
and one bad row must not block every other change, revocations included.

Order inside a pass: identity links, then memberships (source users resolve through the links just
written); for each document the ACL is written first, then the content (new chunks copy the
document's ACL, source and expiry in a trigger).

Digests keep unchanged documents untouched (no rewritten rows, no re-embedding), but the stored ACL
itself is compared too, so a pass also repairs an ACL edited behind its back. Memberships are
diffed, not replaced, so an unchanged source does not bump the membership version and empty every
principal cache.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Text, bindparam, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError

from permission_aware_rag.acl import acl_digest, content_digest
from permission_aware_rag.connectors.base import (
    Acl,
    Connector,
    ConnectorError,
    DocumentMeta,
    IdentityLink,
)
from permission_aware_rag.identity.graph import MEMBER_KINDS
from permission_aware_rag.ingest import chunk as chunker
from permission_aware_rag.ingest import parse as parser
from permission_aware_rag.ingest.chunk import chunk
from permission_aware_rag.ingest.parse import UnsupportedContent, clean, parse
from permission_aware_rag.principals import InvalidPrincipal, Principal, PrincipalKind, user
from permission_aware_rag.store.tables import chunks, documents, identity_links, memberships


class Counts(dict[str, int]):
    def bump(self, key: str, by: int = 1) -> None:
        self[key] = self.get(key, 0) + by


def lock_source(conn: Connection, source: str) -> None:
    """Serialise every pass of one source until the transaction ends."""
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('parag:sync:' || :source, 0))"),
        {"source": source},
    )


def _parse(text_: str, counts: Counts) -> Principal | None:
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


# ---- identity ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IdentityResult:
    emails: dict[str, str]  # source user id -> email, verified links only
    links_changed: bool
    memberships_changed: bool
    memberships: int
    links: int


def _sync_links(
    conn: Connection, source: str, links: Iterable[IdentityLink]
) -> tuple[dict[str, str], bool]:
    """Replace this source's identity links. Returns (verified source user id -> email, changed)."""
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
    changed = bool(gone)
    for external_id, (email, verified) in wanted.items():
        if stored.get(external_id) == (email, verified):
            continue
        changed = True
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
    return {k: email for k, (email, verified) in wanted.items() if verified}, changed


def _sync_memberships(conn: Connection, source: str, wanted: set[tuple[str, str]]) -> bool:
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
    return bool(gone or new)


def apply_identity(conn: Connection, connector: Connector, counts: Counts) -> IdentityResult:
    source = connector.source
    snapshot = connector.list_principals()
    emails, links_changed = _sync_links(conn, source, snapshot.links)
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
    memberships_changed = _sync_memberships(conn, source, wanted)
    return IdentityResult(emails, links_changed, memberships_changed, len(wanted),
                          len(snapshot.links))  # fmt: skip


def verified_emails(conn: Connection, source: str) -> dict[str, str]:
    """The stored verified links (for a pass that does not re-read identity)."""
    return {
        r.external_id: r.email
        for r in conn.execute(
            select(identity_links.c.external_id, identity_links.c.email).where(
                identity_links.c.source == source, identity_links.c.verified
            )
        )
    }


def resolve_acl(source: str, acl: Acl, emails: dict[str, str], counts: Counts) -> tuple[str, ...]:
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


# ---- documents -----------------------------------------------------------------------------


def stored_documents(
    conn: Connection, source: str, external_ids: Sequence[str] | None = None
) -> dict[str, Any]:
    """external_id -> stored row (all of the source's documents, or just these ids)."""
    query = select(
        documents.c.id,
        documents.c.external_id,
        documents.c.title,
        documents.c.url,
        documents.c.acl_principals,
        documents.c.acl_digest,
        documents.c.acl_valid_until,
        documents.c.content_digest,
        documents.c.source_version,
    ).where(documents.c.source == source)
    if external_ids is not None:
        ids = bindparam("ids", list(external_ids), type_=ARRAY(Text))
        query = query.where(documents.c.external_id == func.any(ids))
    return {r.external_id: r for r in conn.execute(query)}


def version_key(meta: DocumentMeta) -> str | None:
    """What must be unchanged for the stored chunks to still be right without reading the content:
    the source's revision marker AND the type, parser and chunker versions. None: always read."""
    if meta.version is None:
        return None
    return f"{meta.version}|{meta.mime_type}|{parser.PARSER_VERSION}|{chunker.CHUNKER_VERSION}"


def apply_document(
    conn: Connection,
    connector: Connector,
    meta: DocumentMeta,
    row: Any | None,
    emails: dict[str, str],
    counts: Counts,
    *,
    read_content: bool,
) -> None:
    """Bring one document up to the source's state.

    `read_content=False` is the permissions-only path: metadata and ACL, never the content, so
    chunks and embeddings are untouched. A document parag has never stored is always read in full.
    With `read_content=True`, the content is still skipped when the version key is unchanged.
    """
    source = connector.source
    acl_obj = connector.fetch_acl(meta.external_id)
    acl = resolve_acl(source, acl_obj, emails, counts)
    a_digest = acl_digest(acl)
    v_key = version_key(meta)
    title, url = clean(meta.title), clean(meta.url) if meta.url is not None else None

    if row is None:
        body = connector.fetch_content(meta.external_id)
        doc_id = conn.execute(
            insert(documents)
            .values(
                source=source,
                external_id=meta.external_id,
                title=title,
                url=url,
                acl_principals=list(acl),
                acl_digest=a_digest,
                acl_valid_until=acl_obj.valid_until,
                content_digest=content_digest(body, meta.mime_type),
                source_version=v_key,
            )
            .returning(documents.c.id)
        ).scalar_one()
        _write_chunks_safely(conn, doc_id, body, meta.mime_type, acl, counts)
        counts.bump("added")
        return

    changed: dict[str, object] = {}
    if (row.title, row.url) != (title, url):
        changed.update(title=title, url=url)
        counts.bump("metadata_updated")
    if (
        row.acl_digest != a_digest
        or tuple(row.acl_principals) != acl
        or row.acl_valid_until != acl_obj.valid_until
    ):
        # The trigger copies the new ACL and expiry to every chunk in this same statement.
        changed.update(
            acl_principals=list(acl), acl_digest=a_digest, acl_valid_until=acl_obj.valid_until
        )
        counts.bump("acl_updated")

    content: str | None = None
    if read_content and not (
        v_key is not None and v_key == row.source_version and row.content_digest is not None
    ):
        content = connector.fetch_content(meta.external_id)
        c_digest = content_digest(content, meta.mime_type)
        if row.content_digest != c_digest:
            changed["content_digest"] = c_digest
            counts.bump("content_updated")
        else:
            content = None  # same content: keep the chunks (and their embeddings)
        if row.source_version != v_key:
            changed["source_version"] = v_key
    if changed:
        conn.execute(
            update(documents)
            .where(documents.c.id == row.id)
            .values(**changed, updated_at=func.now())
        )
    else:
        counts.bump("unchanged")
    if content is not None:
        conn.execute(text("DELETE FROM parag.chunks WHERE document_id = :id"), {"id": row.id})
        _write_chunks_safely(conn, row.id, content, meta.mime_type, acl, counts)


def delete_documents(conn: Connection, ids: Sequence[int]) -> None:
    """One array parameter: emptying a large source must not hit the bind limit."""
    if ids:
        conn.execute(
            text("DELETE FROM parag.documents WHERE id = ANY(CAST(:ids AS bigint[]))"),
            {"ids": list(ids)},
        )


def expired_documents(conn: Connection, source: str, now: datetime) -> list[str]:
    """Documents hidden because a grant behind their ACL has expired: to be read again."""
    return list(
        conn.execute(
            select(documents.c.external_id).where(
                documents.c.source == source, documents.c.acl_valid_until <= now
            )
        ).scalars()
    )


def _write_chunks_safely(
    conn: Connection,
    doc_id: int,
    content: str,
    mime_type: str,
    acl: tuple[str, ...],
    counts: Counts,
) -> None:
    """Write one document's chunks in a savepoint. If the database refuses them, the document keeps
    no chunks and its content digest and version are cleared (so the next pass retries it), and the
    rest of the pass, revocations included, still commits."""
    try:
        with conn.begin_nested():
            _write_chunks(conn, doc_id, content, mime_type, acl, counts)
    except DBAPIError:
        counts.bump("failed")
        conn.execute(text("DELETE FROM parag.chunks WHERE document_id = :id"), {"id": doc_id})
        conn.execute(
            text(
                "UPDATE parag.documents SET content_digest = NULL, source_version = NULL "
                "WHERE id = :id"
            ),
            {"id": doc_id},
        )


def _write_chunks(
    conn: Connection,
    doc_id: int,
    content: str,
    mime_type: str,
    acl: tuple[str, ...],
    counts: Counts,
) -> None:
    """Parse and chunk; embeddings are left NULL for the catch-up pass (`embed_pending`).

    A chunk without an embedding is never returned by a search, so a document is searchable only
    once embedded, but its permissions are right from the moment the pass commits.
    """
    try:
        text_ = parse(content, mime_type)
    except UnsupportedContent:
        counts.bump("unparsed")
        return
    pieces = chunk(text_)
    if pieces:
        # acl_principals (and source, expiry) are overwritten by the trigger from the document.
        conn.execute(
            insert(chunks),
            [
                {"document_id": doc_id, "ordinal": c.ordinal, "text": c.text,
                 "acl_principals": list(acl), "source": ""}
                for c in pieces
            ],
        )  # fmt: skip
