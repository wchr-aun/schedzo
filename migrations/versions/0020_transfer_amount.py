"""Record the amount sent by each executed transfer occurrence."""

import sqlalchemy as sa
from alembic import op

revision = "0020_transfer_amount"
down_revision = "0019_month_end_offset"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("scheduled_transfers") as batch:
        batch.add_column(sa.Column("amount", sa.BigInteger(), nullable=True))
    op.execute(
        "UPDATE scheduled_transfers SET amount = ("
        "SELECT amount FROM scheduled_transfer_setups "
        "WHERE scheduled_transfer_setups.setup_id = scheduled_transfers.setup_id"
        ") WHERE status IN ('running', 'completed', 'failed')"
    )


def downgrade():
    with op.batch_alter_table("scheduled_transfers") as batch:
        batch.drop_column("amount")
