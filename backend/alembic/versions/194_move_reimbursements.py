"""move reimbursement links into upstream's table.

Upstream's `reimbursement_allocations` (ADR 0033) holds what our
`transaction_reimbursements` (Lovenest ADR 0012) did: the expense is the
anchor and the reimbursement its counterpart. Rows keep their ids and dates.

Both tables have the same constraints, so a row that cannot move means the new
table already holds its id or pair: the insert fails and nothing changes.

The downgrade rebuilds the old table and moves the rows back. It refuses while
a link exists that the old table would misstate: one anchored on a credit, one
across two currencies, or an expense repaid by more than its amount.

Revision ID: 194
Revises: 193
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "194"
down_revision = "193"
branch_labels = None
depends_on = None

_NOT_REPRESENTABLE = sa.text("""
    SELECT allocation.id
    FROM reimbursement_allocations AS allocation
    JOIN transactions AS anchor ON anchor.id = allocation.anchor_id
    JOIN transactions AS counterpart ON counterpart.id = allocation.counterpart_id
    WHERE anchor.type <> 'debit'
        OR counterpart.type <> 'credit'
        OR upper(anchor.currency) <> upper(counterpart.currency)
        OR abs(anchor.amount) < (
            SELECT sum(other.amount)
            FROM reimbursement_allocations AS other
            WHERE other.anchor_id = allocation.anchor_id
        )
    ORDER BY allocation.id
""")


def upgrade() -> None:
    op.execute("""
        INSERT INTO reimbursement_allocations
            (id, workspace_id, anchor_id, counterpart_id, amount, created_at)
        SELECT id, workspace_id, expense_id, reimbursement_id, amount, created_at
        FROM transaction_reimbursements
    """)
    op.drop_table("transaction_reimbursements")


def downgrade() -> None:
    stuck = op.get_bind().execute(_NOT_REPRESENTABLE).scalars().all()
    if stuck:
        raise RuntimeError(
            "transaction_reimbursements cannot hold these reimbursement_allocations rows, "
            f"unlink them first: {', '.join(str(row_id) for row_id in stuck)}"
        )
    op.create_table(
        "transaction_reimbursements",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reimbursement_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expense_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reimbursement_id"], ["transactions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["expense_id"], ["transactions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reimbursement_id", "expense_id", name="uq_transaction_reimbursements_pair"),
        sa.CheckConstraint("amount > 0", name="ck_transaction_reimbursements_amount_positive"),
        sa.CheckConstraint("reimbursement_id <> expense_id", name="ck_transaction_reimbursements_distinct"),
    )
    for column in ("workspace_id", "reimbursement_id", "expense_id"):
        op.create_index(f"ix_transaction_reimbursements_{column}", "transaction_reimbursements", [column])
    op.execute("""
        INSERT INTO transaction_reimbursements
            (id, workspace_id, reimbursement_id, expense_id, amount, created_at)
        SELECT id, workspace_id, counterpart_id, anchor_id, amount, created_at
        FROM reimbursement_allocations
    """)
    op.execute("DELETE FROM reimbursement_allocations")
