"""transactions.card_credit_kind: what the bank says a credit on a card is

Revision ID: 188
Revises: 187

"refund" or "payment" (ADR 0083). Null for every existing row: a synced one
takes it when the bank lists the entry again, and until then the bill reads
its transfer pair and category, as before.
"""
import sqlalchemy as sa

from alembic import op

revision = "188"
down_revision = "187"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transactions", sa.Column("card_credit_kind", sa.String(length=10), nullable=True))


def downgrade() -> None:
    op.drop_column("transactions", "card_credit_kind")
