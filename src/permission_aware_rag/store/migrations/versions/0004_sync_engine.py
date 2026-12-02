"""The sync engine: freshness, grant expiry, the clock, fail-closed hiding, the job queue.

- documents.acl_valid_until: the earliest moment a grant behind the ACL expires (Drive
  `expirationTime`). Past it the document is hidden until a sync recomputes the ACL.
- documents.source_version: the source's revision marker plus parag's parser and chunker versions,
  so a reconcile can skip fetching content that cannot have changed.
- chunks.source / chunks.acl_valid_until: copies kept exact by the existing triggers, so the vector
  search can still filter chunks without a join.
- sync_state: per (source, kind of pass) the cursor, the last time the pass vouched for the source
  (`fresh_as_of`, the clock at the START of the pass) and how old that may get (`max_age`).
- sync_block: sources held by the mass-delete guard.
- sync_clock: `parag.clock()` is now() unless the OWNER froze it (tests and benches line the
  database up with a fake source's clock). Nobody else can write it.
- The read policies now also require the source not to be hidden (`parag.hidden_sources()`: never
  synced, any kind stale, or blocked) and the ACL not to have expired.
- Schema parag_jobs: Procrastinate 3.12's own schema, for the job queue (used by parag_ingest).

Revision ID: 0004
Revises: 0003
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

POLICY = """
  USING (acl_principals && (SELECT parag.current_principals())
         AND source <> ALL ((SELECT parag.hidden_sources())::text[])
         AND (acl_valid_until IS NULL OR acl_valid_until > (SELECT parag.clock())))
"""

UPGRADE = f"""
ALTER TABLE parag.documents ADD COLUMN acl_valid_until timestamptz,
                            ADD COLUMN source_version text;
ALTER TABLE parag.chunks ADD COLUMN source text, ADD COLUMN acl_valid_until timestamptz;

CREATE OR REPLACE FUNCTION parag.chunk_acl_from_document() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  SELECT d.acl_principals, d.source, d.acl_valid_until
    INTO STRICT NEW.acl_principals, NEW.source, NEW.acl_valid_until
    FROM parag.documents d WHERE d.id = NEW.document_id;
  RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION parag.document_acl_to_chunks() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  UPDATE parag.chunks
     SET acl_principals = NEW.acl_principals, source = NEW.source,
         acl_valid_until = NEW.acl_valid_until
   WHERE document_id = NEW.id;
  RETURN NULL;
END
$$;
DROP TRIGGER documents_acl_to_chunks ON parag.documents;
CREATE TRIGGER documents_acl_to_chunks
  AFTER UPDATE OF acl_principals, acl_valid_until, source ON parag.documents
  FOR EACH ROW WHEN (OLD.acl_principals IS DISTINCT FROM NEW.acl_principals
                     OR OLD.acl_valid_until IS DISTINCT FROM NEW.acl_valid_until
                     OR OLD.source IS DISTINCT FROM NEW.source)
  EXECUTE FUNCTION parag.document_acl_to_chunks();

-- Backfill the copies. FORCE hides every row from the owner too, so lift it for this
-- transaction only (DDL is transactional: nobody sees the tables unforced). Both tables: the
-- trigger that fills a chunk reads its document.
ALTER TABLE parag.documents NO FORCE ROW LEVEL SECURITY;
ALTER TABLE parag.chunks NO FORCE ROW LEVEL SECURITY;
UPDATE parag.chunks SET ordinal = ordinal;  -- the BEFORE trigger fills source and expiry
ALTER TABLE parag.chunks FORCE ROW LEVEL SECURITY;
ALTER TABLE parag.documents FORCE ROW LEVEL SECURITY;
ALTER TABLE parag.chunks ALTER COLUMN source SET NOT NULL;

CREATE TABLE parag.sync_state (
  source       text NOT NULL REFERENCES parag.sources (name) ON DELETE CASCADE,
  kind         text NOT NULL CHECK (kind IN ('changes', 'identity', 'reconcile')),
  cursor       text,
  fresh_as_of  timestamptz,
  max_age      interval NOT NULL CHECK (max_age > interval '0'),
  last_run_at  timestamptz,
  last_error   text,
  PRIMARY KEY (source, kind)
);

CREATE TABLE parag.sync_block (
  source      text PRIMARY KEY REFERENCES parag.sources (name) ON DELETE CASCADE,
  reason      text NOT NULL,
  blocked_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE parag.sync_clock (
  id         integer PRIMARY KEY CHECK (id = 1),
  frozen_at  timestamptz
);
INSERT INTO parag.sync_clock (id, frozen_at) VALUES (1, NULL);

CREATE FUNCTION parag.clock() RETURNS timestamptz
LANGUAGE sql STABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
  SELECT coalesce((SELECT frozen_at FROM parag.sync_clock WHERE id = 1), now())
$$;

-- Every source that must not be read: blocked, or with any kind of pass missing or too old.
-- SECURITY DEFINER: the query role needs the answer, not the sync tables (cursors, errors).
CREATE FUNCTION parag.hidden_sources() RETURNS text[]
LANGUAGE sql STABLE PARALLEL SAFE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT coalesce(array_agg(s.name ORDER BY s.name), '{{}}'::text[])
    FROM parag.sources s
   WHERE EXISTS (SELECT 1 FROM parag.sync_block b WHERE b.source = s.name)
      OR EXISTS (
        SELECT 1 FROM unnest(ARRAY['changes', 'identity', 'reconcile']) AS k(kind)
         WHERE NOT EXISTS (
           SELECT 1 FROM parag.sync_state st
            WHERE st.source = s.name AND st.kind = k.kind
              AND st.fresh_as_of + st.max_age > parag.clock()))
$$;
REVOKE ALL ON FUNCTION parag.hidden_sources() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION parag.hidden_sources() TO parag_query, parag_ingest;

DROP POLICY query_read ON parag.documents;
DROP POLICY query_read ON parag.chunks;
CREATE POLICY query_read ON parag.documents FOR SELECT TO parag_query {POLICY};
CREATE POLICY query_read ON parag.chunks FOR SELECT TO parag_query {POLICY};

GRANT SELECT ON parag.sync_clock TO parag_query, parag_ingest;
GRANT SELECT, INSERT, UPDATE, DELETE ON parag.sync_state, parag.sync_block TO parag_ingest;

CREATE SCHEMA parag_jobs;
GRANT USAGE ON SCHEMA parag_jobs TO parag_ingest;
"""  # noqa: S608 - constant SQL (POLICY is a constant)

DOWNGRADE = """
DROP SCHEMA parag_jobs CASCADE;
DROP POLICY query_read ON parag.documents;
DROP POLICY query_read ON parag.chunks;
CREATE POLICY query_read ON parag.documents FOR SELECT TO parag_query
  USING (acl_principals && (SELECT parag.current_principals()));
CREATE POLICY query_read ON parag.chunks FOR SELECT TO parag_query
  USING (acl_principals && (SELECT parag.current_principals()));
DROP FUNCTION parag.hidden_sources();
DROP FUNCTION parag.clock();
DROP TABLE parag.sync_state, parag.sync_block, parag.sync_clock;

DROP TRIGGER documents_acl_to_chunks ON parag.documents;
CREATE OR REPLACE FUNCTION parag.document_acl_to_chunks() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  UPDATE parag.chunks SET acl_principals = NEW.acl_principals WHERE document_id = NEW.id;
  RETURN NULL;
END
$$;
CREATE TRIGGER documents_acl_to_chunks AFTER UPDATE OF acl_principals ON parag.documents
  FOR EACH ROW WHEN (OLD.acl_principals IS DISTINCT FROM NEW.acl_principals)
  EXECUTE FUNCTION parag.document_acl_to_chunks();
CREATE OR REPLACE FUNCTION parag.chunk_acl_from_document() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  SELECT d.acl_principals INTO STRICT NEW.acl_principals
    FROM parag.documents d WHERE d.id = NEW.document_id;
  RETURN NEW;
END
$$;
ALTER TABLE parag.chunks DROP COLUMN source, DROP COLUMN acl_valid_until;
ALTER TABLE parag.documents DROP COLUMN acl_valid_until, DROP COLUMN source_version;
"""


def _procrastinate_schema() -> str:
    """Procrastinate's schema SQL, installed into parag_jobs. Its names are unqualified, so they
    land wherever search_path points; the worker connects with search_path=parag_jobs.

    Pinned to the procrastinate version this migration was written for: a later version's own
    migrations are applied by a later parag migration, never by editing this one."""
    from procrastinate.schema import SchemaManager

    return SchemaManager.get_schema()


def upgrade() -> None:
    op.execute(UPGRADE)
    op.execute("SET LOCAL search_path = parag_jobs")
    op.execute(_procrastinate_schema())
    op.execute("SET LOCAL search_path TO DEFAULT")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA parag_jobs TO parag_ingest; "
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA parag_jobs TO parag_ingest; "
        "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA parag_jobs TO parag_ingest"
    )


def downgrade() -> None:
    op.execute(DOWNGRADE)
