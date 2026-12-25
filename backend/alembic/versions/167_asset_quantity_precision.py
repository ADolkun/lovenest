"""mark trades recorded at the old quantity precision.

Upstream also narrows units and quantities to 8 decimals. Here they are
Numeric(38, 18), so only upstream's flag is added, and it is false for the rows
already there: none of them is held to the old precision.

Revision ID: 167
Revises: 166
"""

import sqlalchemy as sa

from alembic import op

revision = "167"
down_revision = "166"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "asset_transactions",
        sa.Column("legacy_quantity_precision", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("asset_transactions", "legacy_quantity_precision")
