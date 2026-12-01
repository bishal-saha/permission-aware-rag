"""Start-up checks for the query connection.

Row-level security protects nothing if the query connection runs as a role that skips it: a
superuser, a role with BYPASSRLS, or the owner of the tables. `make_query_engine()` runs these
checks on every new physical connection and refuses to hand out an unsafe one.
"""

from typing import Any

from sqlalchemy import Connection, Engine, create_engine, event, text

# Each row is one problem, as text. No rows means the connection is safe to query with.
# pg_has_role(…, 'MEMBER') also counts roles current_user could SET ROLE to or grant itself.
# CASE (not OR) guards pg_has_role calls on roles that may not exist: SQL does not promise
# short-circuit evaluation.
PROBLEMS_SQL = """
SELECT problem FROM (
-- 1. The role: nothing that skips row-level security or can become something that does.
SELECT 'connected as superuser (or can become one: ' || r.rolname || ')'
  FROM pg_roles r WHERE r.rolsuper AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
SELECT 'can use a BYPASSRLS role: ' || r.rolname
  FROM pg_roles r WHERE r.rolbypassrls AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
SELECT 'has CREATEROLE (via ' || r.rolname || ')'
  FROM pg_roles r WHERE r.rolcreaterole AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
-- These read the data files or run programs on the server: around RLS entirely.
SELECT 'can use ' || r.rolname
  FROM pg_roles r
  WHERE r.rolname IN ('pg_read_server_files', 'pg_write_server_files', 'pg_execute_server_program')
    AND pg_has_role(current_user, r.oid, 'MEMBER')
UNION ALL
SELECT 'not a member of parag_query'
  WHERE CASE WHEN to_regrole('parag_query') IS NULL THEN true
             ELSE NOT pg_has_role(current_user, 'parag_query', 'MEMBER') END
UNION ALL
SELECT 'is a member of parag_ingest'
  WHERE CASE WHEN to_regrole('parag_ingest') IS NULL THEN false
             ELSE pg_has_role(current_user, 'parag_ingest', 'MEMBER') END
UNION ALL
-- 2. Ownership and object creation: an owner can drop policies or redefine functions.
SELECT 'owns (or can become the owner of) parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relkind IN ('r', 'p', 'v', 'm')
    AND pg_has_role(current_user, c.relowner, 'MEMBER')
UNION ALL
SELECT 'owns (or can become the owner of) function parag.' || p.proname
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname = 'parag' AND pg_has_role(current_user, p.proowner, 'MEMBER')
UNION ALL
SELECT 'owns (or can become the owner of) schema ' || n.nspname
  FROM pg_namespace n
  WHERE n.nspname IN ('parag', 'public') AND pg_has_role(current_user, n.nspowner, 'MEMBER')
UNION ALL
SELECT 'can create objects in schema ' || n.nspname
  FROM pg_namespace n
  WHERE n.nspname IN ('parag', 'public') AND has_schema_privilege(current_user, n.oid, 'CREATE')
UNION ALL
-- 3. Table privileges: read-only, and only the tables the query service needs.
SELECT 'can write to parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relkind IN ('r', 'p')
    AND has_table_privilege(current_user, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
UNION ALL
SELECT 'can read parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relkind IN ('r', 'p', 'v', 'm')
    AND c.relname NOT IN ('documents', 'chunks', 'memberships', 'sources', 'identity_state',
                          'embedding_index', 'principal_stats', 'chunk_stats', 'sync_clock')
    AND has_table_privilege(current_user, c.oid, 'SELECT')
UNION ALL
-- 4. Row-level security is really on, forced, and has exactly the expected policies.
SELECT 'parag.' || t || ' is missing'
  FROM unnest(ARRAY['documents', 'chunks']) AS t
  WHERE to_regclass('parag.' || t) IS NULL
UNION ALL
SELECT 'row-level security is off on parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relname IN ('documents', 'chunks') AND NOT c.relrowsecurity
UNION ALL
SELECT 'row-level security is not forced on parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relname IN ('documents', 'chunks')
    AND NOT c.relforcerowsecurity
UNION ALL
SELECT 'no read policy for parag_query on parag.' || c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND c.relname IN ('documents', 'chunks')
    AND NOT EXISTS (
      SELECT 1 FROM pg_policy p
      WHERE p.polrelid = c.oid AND p.polname = 'query_read' AND p.polcmd = 'r'
        AND p.polpermissive AND p.polroles = ARRAY[to_regrole('parag_query')]::oid[]
        AND pg_get_expr(p.polqual, p.polrelid) LIKE '%parag.current_principals()%'
        AND pg_get_expr(p.polqual, p.polrelid) LIKE '%parag.hidden_sources()%'
        AND pg_get_expr(p.polqual, p.polrelid) LIKE '%acl_valid_until > ( SELECT parag.clock()%')
UNION ALL
-- Permissive policies are OR'd: one extra "USING (true)" opens every row.
SELECT 'extra policy on parag.' || c.relname || ': ' || p.polname
  FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'parag' AND p.polname NOT IN ('query_read', 'ingest_all')
UNION ALL
SELECT 'parag.current_principals() is missing'
  WHERE to_regprocedure('parag.current_principals()') IS NULL
UNION ALL
-- The triggers that keep every chunk's ACL equal to its document's ACL.
SELECT 'trigger ' || want.tgname || ' is missing or disabled'
  FROM (VALUES ('chunks', 'chunks_acl_from_document'),
               ('documents', 'documents_acl_to_chunks')) AS want(relname, tgname)
  WHERE NOT EXISTS (
    SELECT 1 FROM pg_trigger tg
    WHERE tg.tgrelid = to_regclass('parag.' || want.relname) AND tg.tgname = want.tgname
      AND tg.tgenabled <> 'D')
) AS problems(problem)
ORDER BY problem
"""

# Re-run the checks at least this often on long-lived pooled connections (seconds): a role
# that gains BYPASSRLS later must not keep a connection that passed when it was weaker.
DEFAULT_POOL_RECYCLE_S = 300


class UnsafeQueryRole(RuntimeError):
    """The query connection could read around row-level security."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("unsafe query role: " + "; ".join(problems))


def _problems_dbapi(dbapi_conn: Any) -> list[str]:
    cur = dbapi_conn.cursor()
    try:
        cur.execute(PROBLEMS_SQL)
        problems = [str(row[0]) for row in cur.fetchall()]
    finally:
        cur.close()
    # The check ran inside an implicit transaction; leave the connection clean.
    dbapi_conn.rollback()
    return problems


# Not unsafe, but worth knowing: things that make parag hide (or keep) more than the clock says.
WARNINGS_SQL = """
SELECT 'the database clock is frozen at ' || frozen_at::text
       || ' (parag.sync_clock): expiry and staleness are judged at that time'
  FROM parag.sync_clock WHERE frozen_at IS NOT NULL
UNION ALL
SELECT 'source ' || s || ' is hidden: never synced, stale or blocked (see parag sync status)'
  FROM unnest(parag.hidden_sources()) AS s
"""


def warnings(conn: Connection) -> list[str]:
    return [str(w) for w in conn.execute(text(WARNINGS_SQL)).scalars()]


def check_query_role(conn: Connection) -> list[str]:
    """Problems with the role this connection runs as. An empty list means safe."""
    return _problems_dbapi(conn.connection.dbapi_connection)


def make_query_engine(url: str, **kwargs: Any) -> Engine:
    """An engine for queries that refuses any connection whose role could bypass RLS."""
    kwargs.setdefault("pool_recycle", DEFAULT_POOL_RECYCLE_S)
    engine = create_engine(url, **kwargs)

    @event.listens_for(engine, "connect")
    def _check(dbapi_conn: Any, _record: Any) -> None:
        problems = _problems_dbapi(dbapi_conn)
        if problems:
            raise UnsafeQueryRole(problems)

    return engine
