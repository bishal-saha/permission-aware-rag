"""documents.content_digest: lets a sync skip documents whose content did not change.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE parag.documents ADD COLUMN content_digest text")


def downgrade() -> None:
    op.execute("ALTER TABLE parag.documents DROP COLUMN content_digest")
