"""leave trade prices at lovenest's precision.

Upstream narrows `asset_transactions.price` to Numeric(28, 12). Here it is
Numeric(38, 18) and nullable, and stored prices use more than 12 decimals, so
the change would round them for good. The revision keeps its place in the
chain and does nothing.

Revision ID: 157
Revises: 156
"""

revision = "157"
down_revision = "156"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
