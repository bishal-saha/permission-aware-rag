"""The connector interface (design §5.7).

A connector reads one source. It maps the source's native permissions to principal ids and says
which source users belong to which groups. It never writes to the database: the sync does that,
and checks what the connector hands it.

Source users that are not known by email (a GitHub login, a Confluence account id) appear as
`source_users`. The sync resolves them through `identity_links`, and only a VERIFIED link counts:
an account parag cannot tie to an email gets no access (fail closed).

Incremental changes (`changes(since)`, phase 4) are HINTS: "something about these documents (or
about who is in which group) may have changed". The sync never trusts an event's payload; it reads
the current state back from the source for every id it is told about. That makes events idempotent
and order-free, and a deleted document is simply one whose `fetch_meta` returns None. Whatever a
source does not report reaches parag through the identity poll or the periodic reconcile.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol


class ConnectorError(Exception):
    """A connector handed the sync something it must not write. The sync rolls back."""


class DocumentGone(LookupError):
    """Raised by fetch_acl / fetch_content when the document disappeared after it was listed or
    named by a feed: the pass treats it as deleted instead of failing (a busy source would otherwise
    fail every reconcile)."""


@dataclass(frozen=True, slots=True)
class DocumentMeta:
    external_id: str
    title: str
    url: str | None = None
    mime_type: str = "text/plain"  # how fetch_content's text is to be parsed
    # The source's own revision marker (Drive md5Checksum, a Confluence version, a git blob sha).
    # Set and unchanged: a reconcile skips fetching the content. None: always fetch.
    version: str | None = None


@dataclass(frozen=True, slots=True)
class Acl:
    """Who may read a document: principal ids, plus source user ids still to be resolved."""

    principals: frozenset[str] = field(default_factory=frozenset)
    source_users: frozenset[str] = field(default_factory=frozenset)
    # The earliest moment one of the grants behind this ACL expires (Drive `expirationTime`).
    # Past it the document is hidden (fail closed) until a sync recomputes the ACL.
    valid_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class IdentityLink:
    """A source's user id and the email the source says it belongs to."""

    external_id: str
    email: str
    verified: bool


@dataclass(frozen=True, slots=True)
class PrincipalSnapshot:
    """The source's whole identity picture at one moment.

    memberships: (member principal, group principal), for example a nested group.
    user_memberships: (source user id, group principal), resolved like ACL source users.
    Every group must be one of this source's own: `group:<source>:…`.
    """

    memberships: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    user_memberships: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    links: frozenset[IdentityLink] = field(default_factory=frozenset)


class ChangeKind(StrEnum):
    DOCUMENT = "document"
    """Content, metadata, ACL or existence may have changed: read the document back in full."""
    PERMISSIONS = "permissions"
    """Only who may read it may have changed: read the metadata and the ACL, never the content."""
    IDENTITY = "identity"
    """Memberships or identity links changed: run the identity pass (no document id)."""


@dataclass(frozen=True, slots=True)
class Change:
    kind: ChangeKind
    external_id: str | None = None


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    """What changed since a cursor, and the cursor to ask from next time.

    `complete=False` means the source cannot say (the cursor is too old, the feed was reset): the
    caller must reconcile, and must not store this cursor as covering anything.
    """

    changes: tuple[Change, ...]
    cursor: str
    complete: bool = True


class Connector(Protocol):
    @property
    def source(self) -> str: ...

    def list_principals(self) -> PrincipalSnapshot: ...

    def list_documents(self) -> Iterable[DocumentMeta]: ...

    def fetch_content(self, external_id: str) -> str: ...

    def fetch_acl(self, external_id: str) -> Acl: ...

    def fetch_meta(self, external_id: str) -> DocumentMeta | None:
        """One document's metadata, or None when it no longer exists (or is no longer listed)."""
        ...

    def changes(self, since: str | None) -> ChangeBatch:
        """Changes after `since`. With None: no changes, just the current cursor (to start from)."""
        ...

    # Optional, read with getattr (defaults in sync/engine.py):
    #   mapping_key: str        the connector's mapping settings (e.g. "link_shares=False"). A pass
    #                           that sees a key different from the last reconcile's hides the source
    #                           until a reconcile has applied the new mapping to every document.
    #   feed_lag: timedelta     how far behind real time the change feed may run. A changes pass
    #                           vouches for its start minus this, never for changes the feed may not
    #                           show yet.

    @property
    def acl_depends_on_identity(self) -> bool:
        """True when ACLs are flattened through memberships or links (Confluence restrictions,
        GitHub collaborators), so an identity change must be followed by an ACL pass."""
        ...
