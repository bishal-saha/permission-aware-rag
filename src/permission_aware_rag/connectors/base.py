"""The connector interface (design §5.7).

A connector reads one source. It maps the source's native permissions to principal ids and says
which source users belong to which groups. It never writes to the database: the sync does that,
and checks what the connector hands it.

Source users that are not known by email (a GitHub login, a Confluence account id) appear as
`source_users`. The sync resolves them through `identity_links`, and only a VERIFIED link counts:
an account parag cannot tie to an email gets no access (fail closed).

Incremental changes (`changes(since)`) arrive in phase 4.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Protocol


class ConnectorError(Exception):
    """A connector handed the sync something it must not write. The sync rolls back."""


@dataclass(frozen=True, slots=True)
class DocumentMeta:
    external_id: str
    title: str
    url: str | None = None
    mime_type: str = "text/plain"  # how fetch_content's text is to be parsed


@dataclass(frozen=True, slots=True)
class Acl:
    """Who may read a document: principal ids, plus source user ids still to be resolved."""

    principals: frozenset[str] = field(default_factory=frozenset)
    source_users: frozenset[str] = field(default_factory=frozenset)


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


class Connector(Protocol):
    @property
    def source(self) -> str: ...

    def list_principals(self) -> PrincipalSnapshot: ...

    def list_documents(self) -> Iterable[DocumentMeta]: ...

    def fetch_content(self, external_id: str) -> str: ...

    def fetch_acl(self, external_id: str) -> Acl: ...
