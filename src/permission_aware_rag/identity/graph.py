"""Writing the identity graph (ingest connection): sources, memberships, identity links."""

from sqlalchemy import Connection, and_, delete, select
from sqlalchemy.dialects.postgresql import insert

from permission_aware_rag.principals import Principal, PrincipalKind, user
from permission_aware_rag.store.tables import identity_links, memberships, sources

# What may be a member of a group, and what may have members.
MEMBER_KINDS = {
    PrincipalKind.USER,
    PrincipalKind.GROUP,
    PrincipalKind.DOMAIN,
    PrincipalKind.REPO_TEAM,
}
GROUP_KINDS = {PrincipalKind.GROUP, PrincipalKind.REPO_TEAM}


def add_source(conn: Connection, name: str) -> None:
    # Look first: the statement-level trigger on `sources` bumps the membership version even for
    # an INSERT that conflicts and writes nothing, which would empty every principal cache on
    # every sync.
    if conn.execute(select(sources.c.name).where(sources.c.name == name)).first() is None:
        conn.execute(insert(sources).values(name=name).on_conflict_do_nothing())


def add_membership(conn: Connection, member: Principal, group: Principal) -> None:
    if member.kind not in MEMBER_KINDS:
        raise ValueError(f"{member} cannot be a member of a group")
    if group.kind not in GROUP_KINDS:
        raise ValueError(f"{group} cannot have members")
    conn.execute(
        insert(memberships).values(member=str(member), group_id=str(group)).on_conflict_do_nothing()
    )


def remove_membership(conn: Connection, member: Principal, group: Principal) -> None:
    conn.execute(
        delete(memberships).where(
            and_(memberships.c.member == str(member), memberships.c.group_id == str(group))
        )
    )


def link_identity(
    conn: Connection, source: str, external_id: str, email: str, *, verified: bool
) -> None:
    """Record that a source's user id belongs to a person (by email)."""
    email = user(email).value  # validates and lower-cases
    stmt = insert(identity_links).values(
        source=source, external_id=external_id, email=email, verified=verified
    )
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[identity_links.c.source, identity_links.c.external_id],
            set_={"email": stmt.excluded.email, "verified": stmt.excluded.verified},
        )
    )


def resolve_user(conn: Connection, source: str, external_id: str) -> str | None:
    """The email for a source user id, or None. Unverified links resolve to None (deny)."""
    row = conn.execute(
        select(identity_links.c.email, identity_links.c.verified).where(
            and_(identity_links.c.source == source, identity_links.c.external_id == external_id)
        )
    ).first()
    if row is None or not row.verified:
        return None
    return str(row.email)
