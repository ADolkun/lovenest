"""leave the income flag as the owner set it.

Upstream marks every category whose credits outweigh its debits as income.
Lovenest's flag has been the owner's to set since migration 115 (Lovenest ADR
0011), so this would overrule their choices and change past totals. The
revision keeps its place in the chain and does nothing.

Revision ID: 192
Revises: 191
"""

revision = "192"
down_revision = "191"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
