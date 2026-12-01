"""Start-up checks for the query connection.

Row-level security protects nothing if the query connection runs as a role that skips it: a
superuser, a role with BYPASSRLS, or the owner of the tables. `make_query_engine()` runs these
checks on every new physical connection and refuses to hand out an unsafe one.
"""

from typing import Any

from sqlalchemy import Connection, Engine, create_engine, event

# Each row is one problem, as text. No rows means the role is safe to query with.
# pg_has_role(…, 'MEMBER') also counts roles current_user could SET ROLE to.
_PROBLEMS_SQL = """
SELECT problem FROM (
SELECT 'connected as superuser (or can become one: ' || r.rolname || ')'
  FROM pg_roles r WHERE r.rolsuper AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
SELECT 'can use a BYPASSRLS role: ' || r.rolname
  FROM pg_roles r WHERE r.rolbypassrls AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
SELECT 'owns (or can become the owner of) parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relkind IN ('r', 'p', 'v', 'm')
    AND pg_has_role(current_user, c.relowner, 'MEMBER')
UNION ALL
SELECT 'not a member of parag_query'
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'parag_query')
     OR NOT pg_has_role(current_user, 'parag_query', 'MEMBER')
UNION ALL
SELECT 'is a member of parag_ingest'
  WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'parag_ingest')
    AND pg_has_role(current_user, 'parag_ingest', 'MEMBER')
UNION ALL
SELECT 'can write to parag.' || t
  FROM unnest(ARRAY['documents', 'chunks']) AS t
  WHERE to_regclass('parag.' || t) IS NOT NULL
    AND has_table_privilege(current_user, 'parag.' || t, 'INSERT,UPDATE,DELETE,TRUNCATE')
) AS problems(problem)
ORDER BY problem
"""


class UnsafeQueryRole(RuntimeError):
    """The query connection could read around row-level security."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("unsafe query role: " + "; ".join(problems))


def _problems_dbapi(dbapi_conn: Any) -> list[str]:
    cur = dbapi_conn.cursor()
    try:
        cur.execute(_PROBLEMS_SQL)
        problems = [str(row[0]) for row in cur.fetchall()]
    finally:
        cur.close()
    # The check ran inside an implicit transaction; leave the connection clean.
    dbapi_conn.rollback()
    return problems


def check_query_role(conn: Connection) -> list[str]:
    """Problems with the role this connection runs as. An empty list means safe."""
    return _problems_dbapi(conn.connection.dbapi_connection)


def make_query_engine(url: str, **kwargs: Any) -> Engine:
    """An engine for queries that refuses any connection whose role could bypass RLS."""
    engine = create_engine(url, **kwargs)

    @event.listens_for(engine, "connect")
    def _check(dbapi_conn: Any, _record: Any) -> None:
        problems = _problems_dbapi(dbapi_conn)
        if problems:
            raise UnsafeQueryRole(problems)

    return engine
