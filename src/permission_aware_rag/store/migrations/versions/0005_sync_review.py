"""Phase-4 review fixes: the statement clock, and the connector mapping a reconcile vouched for.

- parag.clock() uses statement_timestamp(), not now() (the transaction start): a long transaction
  must not keep judging expiry and staleness at its own start.
- sync_state.mapping_key: the connector's mapping settings (e.g. Drive include_link_shares) the
  last reconcile ran with. A pass that finds a different key un-vouches the reconcile, which hides
  the source until a reconcile applies the new mapping everywhere.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE = """
CREATE OR REPLACE FUNCTION parag.clock() RETURNS timestamptz
LANGUAGE sql STABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
  SELECT coalesce((SELECT frozen_at FROM parag.sync_clock WHERE id = 1), statement_timestamp())
$$;
ALTER TABLE parag.sync_state ADD COLUMN mapping_key text;
"""

DOWNGRADE = """
ALTER TABLE parag.sync_state DROP COLUMN mapping_key;
CREATE OR REPLACE FUNCTION parag.clock() RETURNS timestamptz
LANGUAGE sql STABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
  SELECT coalesce((SELECT frozen_at FROM parag.sync_clock WHERE id = 1), now())
$$;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
