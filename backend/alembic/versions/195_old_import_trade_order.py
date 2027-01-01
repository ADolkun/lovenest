"""write down the order in which old order imports replay.

Order imports gave every row of a file the same `created_at` until they began to
count it up by a microsecond a row. The trades of one day then replayed in the
order the rows are stored, which is the file's. Now that a tie puts buys first, a
sale the file lists before a buy of its day would move behind it, and its gain
would change. So these rows are counted up as well, across the whole file: the
order of trades in different holdings decides how the portfolio's return on a day
is split.

Two kinds of holding keep their times, because something may have recorded them:
one with transfers (a reviewed transfer's fingerprint) and, for the rows of one
file, one where evidence was linked to any of them. They stay as a whole: a linked
sale left behind alone would replay before its own buy. `_places_in_order_files`
in backup_service.py does the same for an archive from before this migration.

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
                row_number() OVER (PARTITION BY trade.import_id, trade.created_at ORDER BY trade.ctid) - 1 AS place
            FROM asset_transactions AS trade
            JOIN import_logs AS file ON file.id = trade.import_id
            WHERE file.entity = 'asset_orders'
        )
        UPDATE asset_transactions AS trade
        SET created_at = trade.created_at + stored.place * interval '1 microsecond'
        FROM stored
        WHERE trade.id = stored.id
            AND stored.place > 0
            AND NOT EXISTS (
                SELECT 1 FROM asset_transactions AS kin
                LEFT JOIN investment_legs AS leg ON leg.asset_transaction_id = kin.id
                WHERE kin.asset_id = trade.asset_id
                    AND (
                        kin.kind IN ('move_in', 'move_out', 'fee')
                        OR (kin.import_id = trade.import_id AND leg.id IS NOT NULL)
                    )
            )
    """)


def downgrade() -> None:
    pass
