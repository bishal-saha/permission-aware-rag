"""Connections. Two engines, never mixed:

- the owner/ingest engine writes (migrations, sync, ingest);
- the query engine reads, as a login user that is a member of `parag_query` only, inside
  `scoped()`, which tells Postgres whose principals apply. Row-level security does the rest.
"""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, text

from permission_aware_rag.principals import Principal


def principals_setting(principals: Iterable[Principal | str]) -> str:
    """The value for `parag.principals`: validated, de-duplicated, sorted, newline-separated.

    Strings are parsed first, so a malformed or newline-smuggling principal raises
    InvalidPrincipal here instead of reaching the database.
    """
    parsed = {p if isinstance(p, Principal) else Principal.parse(p) for p in principals}
    return "\n".join(sorted(str(p) for p in parsed))


@contextmanager
def scoped(engine: Engine, principals: Iterable[Principal | str]) -> Iterator[Connection]:
    """A read-only transaction in which the caller holds exactly `principals`.

    The setting is transaction-local (`set_config(…, true)`), so it ends with the transaction and
    cannot follow a pooled connection into someone else's request. The transaction is always
    rolled back: a query scope never writes. An empty set of principals is allowed and sees
    nothing.
    """
    value = principals_setting(principals)
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(
                text("SELECT set_config('parag.principals', :value, true)"), {"value": value}
            )
            yield conn
        finally:
            # A caller that committed has already ended it (and with it the principals).
            if trans.is_active:
                trans.rollback()
