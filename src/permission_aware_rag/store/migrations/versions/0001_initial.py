"""Initial schema: tables, roles, row-level security.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE = r"""
CREATE EXTENSION IF NOT EXISTS vector;

-- Roles are cluster-wide, so create them only if another database has not already.
-- NOLOGIN: deployments create login users that are members of exactly one of them.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'parag_query') THEN
    CREATE ROLE parag_query NOLOGIN NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'parag_ingest') THEN
    CREATE ROLE parag_ingest NOLOGIN NOBYPASSRLS;
  END IF;
END
$$;

CREATE TABLE parag.sources (
  name        text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_-]{0,31}$'),
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE parag.documents (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source          text NOT NULL REFERENCES parag.sources (name),
  external_id     text NOT NULL,
  title           text NOT NULL,
  url             text,
  acl_principals  text[] NOT NULL
    CHECK (array_position(acl_principals, NULL) IS NULL)
    CHECK (array_to_string(acl_principals, '') !~ '[[:cntrl:]]'),
  acl_digest      text,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source, external_id)
);

CREATE TABLE parag.chunks (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id     bigint NOT NULL REFERENCES parag.documents (id) ON DELETE CASCADE,
  ordinal         integer NOT NULL,
  text            text NOT NULL,
  embedding       vector(384),
  acl_principals  text[] NOT NULL CHECK (array_position(acl_principals, NULL) IS NULL),
  UNIQUE (document_id, ordinal)
);
CREATE INDEX chunks_acl_principals_gin ON parag.chunks USING gin (acl_principals);
CREATE INDEX documents_acl_principals_gin ON parag.documents USING gin (acl_principals);

-- The CHECKs mirror principals.py loosely (kind prefix, no control characters), so a row written
-- with raw SQL cannot smuggle a newline or a non-group "group" into everyone's expansion.
CREATE TABLE parag.memberships (
  member    text NOT NULL CHECK (member ~ '^(user|group|domain|repo-team):[^[:cntrl:]]+$'),
  group_id  text NOT NULL CHECK (group_id ~ '^(group|repo-team):[^[:cntrl:]]+$'),
  PRIMARY KEY (member, group_id)
);
CREATE INDEX memberships_group_id ON parag.memberships (group_id);

CREATE TABLE parag.identity_links (
  source       text NOT NULL REFERENCES parag.sources (name),
  external_id  text NOT NULL,
  email        text NOT NULL,
  verified     boolean NOT NULL,
  PRIMARY KEY (source, external_id)
);

-- One row. membership_version goes up on every change that can change a user's principals,
-- so a cached expansion can tell it is stale with one cheap read.
CREATE TABLE parag.identity_state (
  id                  integer PRIMARY KEY CHECK (id = 1),
  membership_version  bigint NOT NULL
);
INSERT INTO parag.identity_state (id, membership_version) VALUES (1, 0);

CREATE FUNCTION parag.bump_membership_version() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  UPDATE parag.identity_state SET membership_version = membership_version + 1 WHERE id = 1;
  RETURN NULL;
END
$$;
CREATE TRIGGER memberships_bump AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
  ON parag.memberships FOR EACH STATEMENT EXECUTE FUNCTION parag.bump_membership_version();
CREATE TRIGGER sources_bump AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
  ON parag.sources FOR EACH STATEMENT EXECUTE FUNCTION parag.bump_membership_version();

-- The caller's principals, set per transaction by the query service with
--   set_config('parag.principals', '<p1>\n<p2>…', true)
-- Unset or empty means NO principals, so no rows. It never raises: an error is something
-- application code might catch and work around; an empty array is just "nothing to see".
-- No trimming: principals never start or end with whitespace, and trimming here would let
-- "group:x:eng " match "group:x:eng".
CREATE FUNCTION parag.current_principals() RETURNS text[]
LANGUAGE sql STABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
  SELECT coalesce(
    array_remove(
      string_to_array(nullif(current_setting('parag.principals', true), ''), E'\n'),
      ''
    ),
    '{}'::text[]
  )
$$;

-- A chunk's ACL is ALWAYS its document's ACL (v1 has no per-paragraph permissions). The copy on
-- chunks exists so the vector search can filter without a join; these triggers keep it exact,
-- in the same transaction: whatever a writer puts in chunks.acl_principals is replaced, and a
-- document ACL change (a revocation) reaches every chunk before the transaction commits.
CREATE FUNCTION parag.chunk_acl_from_document() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  SELECT d.acl_principals INTO STRICT NEW.acl_principals
    FROM parag.documents d WHERE d.id = NEW.document_id;
  RETURN NEW;
END
$$;
CREATE TRIGGER chunks_acl_from_document BEFORE INSERT OR UPDATE ON parag.chunks
  FOR EACH ROW EXECUTE FUNCTION parag.chunk_acl_from_document();

CREATE FUNCTION parag.document_acl_to_chunks() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  UPDATE parag.chunks SET acl_principals = NEW.acl_principals WHERE document_id = NEW.id;
  RETURN NULL;
END
$$;
CREATE TRIGGER documents_acl_to_chunks AFTER UPDATE OF acl_principals ON parag.documents
  FOR EACH ROW WHEN (OLD.acl_principals IS DISTINCT FROM NEW.acl_principals)
  EXECUTE FUNCTION parag.document_acl_to_chunks();

-- Row-level security. FORCE makes it apply to the table owner too; superusers and BYPASSRLS
-- roles still skip it, which `parag db doctor` checks for on the query connection.
ALTER TABLE parag.documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE parag.documents FORCE ROW LEVEL SECURITY;
ALTER TABLE parag.chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE parag.chunks FORCE ROW LEVEL SECURITY;

-- (SELECT …) turns the function call into an InitPlan: evaluated once per statement.
CREATE POLICY query_read ON parag.documents FOR SELECT TO parag_query
  USING (acl_principals && (SELECT parag.current_principals()));
CREATE POLICY query_read ON parag.chunks FOR SELECT TO parag_query
  USING (acl_principals && (SELECT parag.current_principals()));
CREATE POLICY ingest_all ON parag.documents FOR ALL TO parag_ingest USING (true) WITH CHECK (true);
CREATE POLICY ingest_all ON parag.chunks FOR ALL TO parag_ingest USING (true) WITH CHECK (true);

-- Grants. The query role reads content (through RLS) and the identity tables it needs to expand
-- a user's principals; it can write nothing.
GRANT USAGE ON SCHEMA parag TO parag_query, parag_ingest;
GRANT SELECT ON parag.documents, parag.chunks, parag.memberships, parag.sources,
  parag.identity_state TO parag_query;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA parag TO parag_ingest;
REVOKE ALL ON parag.alembic_version FROM parag_ingest;
"""

DOWNGRADE = r"""
DROP TABLE parag.chunks, parag.documents, parag.identity_links, parag.memberships,
  parag.identity_state, parag.sources;
DROP FUNCTION parag.current_principals();
DROP FUNCTION parag.chunk_acl_from_document();
DROP FUNCTION parag.document_acl_to_chunks();
DROP FUNCTION parag.bump_membership_version();
-- Roles are cluster-wide and may serve other databases, so they are left in place.
REVOKE USAGE ON SCHEMA parag FROM parag_query, parag_ingest;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
