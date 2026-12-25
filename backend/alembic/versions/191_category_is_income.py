"""upstream's categories.is_income, which lovenest has since migration 115.

Upstream adds the column here and marks income categories. Migration 115
already did both (Lovenest ADR 0011): adding it again would fail, marking again
would overrule what the owner chose since, and dropping it on the way down
would lose those choices. The revision keeps its place in the chain and does
nothing.

Revision ID: 191
Revises: 190
"""

revision = "191"
down_revision = "190"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
