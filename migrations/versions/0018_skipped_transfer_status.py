"""Record occurrences the user skipped."""

from alembic import op

revision = "0018_skipped_transfer_status"
down_revision = "0017_connection_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("scheduled_transfers") as batch:
        batch.drop_constraint("ck_scheduled_transfers_status", type_="check")
        batch.create_check_constraint(
            "ck_scheduled_transfers_status",
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled', "
            "'skipped')",
        )


def downgrade() -> None:
    op.execute(
        "UPDATE scheduled_transfers SET status = 'cancelled' WHERE status = 'skipped'"
    )
    with op.batch_alter_table("scheduled_transfers") as batch:
        batch.drop_constraint("ck_scheduled_transfers_status", type_="check")
        batch.create_check_constraint(
            "ck_scheduled_transfers_status",
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
        )
