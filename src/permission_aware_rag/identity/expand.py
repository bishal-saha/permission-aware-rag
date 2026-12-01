"""Principal expansion: every principal a user holds.

A user holds:
- `user:<email>`
- `domain:<their email domain>`
- `public:<source>` for every registered source
- every group reachable from any of the above through `memberships`, however deeply nested.

The recursion is one SQL query. `UNION` (not `UNION ALL`) drops rows that were already produced,
so a membership cycle (A in B, B in A) ends instead of looping, with no depth counter.
"""

from sqlalchemy import Connection, text

from permission_aware_rag.principals import domain, email_domain, public, user

_GROUPS_SQL = text(
    """
    WITH RECURSIVE reach(principal) AS (
        SELECT m.group_id FROM parag.memberships m WHERE m.member = ANY(:seeds)
      UNION
        SELECT m.group_id FROM parag.memberships m JOIN reach r ON m.member = r.principal
    )
    SELECT principal FROM reach
    """
)
_SOURCES_SQL = text("SELECT name FROM parag.sources")


def seeds_for(email: str) -> frozenset[str]:
    """The principals a user holds before group membership: themselves and their domain."""
    return frozenset({str(user(email)), str(domain(email_domain(email)))})


def expand(conn: Connection, email: str) -> frozenset[str]:
    """All principals `email` holds. Raises InvalidPrincipal for a malformed email."""
    seeds = seeds_for(email)
    groups = conn.execute(_GROUPS_SQL, {"seeds": sorted(seeds)}).scalars()
    publics = (str(public(name)) for name in conn.execute(_SOURCES_SQL).scalars())
    return seeds | frozenset(groups) | frozenset(publics)
