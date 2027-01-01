"""write down the order in which old order imports replay.

Order imports gave every row of a file the same `created_at` until they began to
count it up by a microsecond a row. The trades of one day then replayed in the
order the rows are stored, which is the file's. Now that a tie puts buys first, a
sale the file lists before a buy of its day would move behind it, and its gain
would change.

Rows of imported evidence (they have a leg) keep the trade's own time. A holding
with transfers replays by `movement_replay.ordered`, and a reviewed transfer
records its rows' `created_at`, so both stay as they are.

The downgrade leaves the times: the older code replays them in the same order.

Revision ID: 195
Revises: 194
"""

from alembic import op

revision = "195"
down_revision = "194"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        WITH stored AS (
            SELECT trade.id,
                row_number() OVER (
                    PARTITION BY trade.asset_id, trade.date, trade.created_at ORDER BY trade.ctid
                ) - 1 AS place
            FROM asset_transactions AS trade
            WHERE trade.source = 'import'
                AND trade.kind IN ('buy', 'sell')
                AND NOT EXISTS (SELECT 1 FROM investment_legs AS leg WHERE leg.asset_transaction_id = trade.id)
                AND NOT EXISTS (
                    SELECT 1 FROM asset_transactions AS movement
                    WHERE movement.asset_id = trade.asset_id AND movement.kind IN ('move_in', 'move_out', 'fee')
                )
        )
        UPDATE asset_transactions AS trade
        SET created_at = trade.created_at + stored.place * interval '1 microsecond'
        FROM stored
        WHERE trade.id = stored.id AND stored.place > 0
    """)


def downgrade() -> None:
    pass
