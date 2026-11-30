"""Allow monthly schedules to repeat relative to the end of the month."""

import sqlalchemy as sa
from alembic import op

revision = "0019_month_end_offset"
down_revision = "0018_skipped_transfer_status"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("scheduled_transfer_setups") as batch:
        batch.add_column(sa.Column("month_end_offset", sa.SmallInteger(), nullable=True))
        batch.create_check_constraint(
            "ck_scheduled_transfer_setups_month_end_offset",
            "month_end_offset IS NULL OR "
            "(interval = 'monthly' AND month_end_offset BETWEEN 0 AND 3)",
        )


def downgrade():
    with op.batch_alter_table("scheduled_transfer_setups") as batch:
        batch.drop_constraint(
            "ck_scheduled_transfer_setups_month_end_offset", type_="check"
        )
        batch.drop_column("month_end_offset")
