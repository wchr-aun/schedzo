"""Store payment-trigger rules, their executions, and registered Monzo webhooks."""

import sqlalchemy as sa
from alembic import op

revision = "0021_payment_triggers"
down_revision = "0020_transfer_amount"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "monzo_webhooks",
        sa.Column("webhook_registration_id", sa.String(36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(255),
            sa.ForeignKey("monzo_credentials.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("account_id", sa.String(255), nullable=False),
        sa.Column("monzo_webhook_id", sa.String(255), nullable=False, unique=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="active"
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "user_id", "account_id", name="uq_monzo_webhooks_user_account"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'delete_pending')", name="ck_monzo_webhooks_status"
        ),
    )
    op.create_index("ix_monzo_webhooks_user_id", "monzo_webhooks", ["user_id"])

    op.create_table(
        "payment_trigger_rules",
        sa.Column("rule_id", sa.String(36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(255),
            sa.ForeignKey("monzo_credentials.user_id"),
            nullable=False,
        ),
        sa.Column("account_id", sa.String(255), nullable=False),
        sa.Column("pot_id", sa.String(255), nullable=False),
        sa.Column("amount_type", sa.String(16), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=True),
        sa.Column("percentage", sa.SmallInteger(), nullable=True),
        sa.Column("match_text", sa.String(255), nullable=True),
        sa.Column("min_payment_amount", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('active', 'deactivated')",
            name="ck_payment_trigger_rules_status",
        ),
        sa.CheckConstraint(
            "amount_type IN ('fixed', 'percentage')",
            name="ck_payment_trigger_rules_amount_type",
        ),
        sa.CheckConstraint(
            "(amount_type = 'fixed' AND amount IS NOT NULL AND amount > 0 "
            "AND percentage IS NULL) OR "
            "(amount_type = 'percentage' AND percentage IS NOT NULL "
            "AND percentage BETWEEN 1 AND 100 AND amount IS NULL)",
            name="ck_payment_trigger_rules_amount",
        ),
        sa.CheckConstraint(
            "min_payment_amount IS NULL OR min_payment_amount > 0",
            name="ck_payment_trigger_rules_min_payment_amount",
        ),
    )
    op.create_index(
        "ix_payment_trigger_rules_user_id", "payment_trigger_rules", ["user_id"]
    )
    op.create_index(
        "ix_payment_trigger_rules_account_id", "payment_trigger_rules", ["account_id"]
    )

    op.create_table(
        "payment_trigger_executions",
        sa.Column("execution_id", sa.String(36), primary_key=True),
        sa.Column(
            "rule_id",
            sa.String(36),
            sa.ForeignKey("payment_trigger_rules.rule_id"),
            nullable=False,
        ),
        sa.Column("monzo_transaction_id", sa.String(255), nullable=False),
        sa.Column("incoming_amount", sa.BigInteger(), nullable=False),
        sa.Column("deposit_amount", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "rule_id",
            "monzo_transaction_id",
            name="uq_payment_trigger_executions_rule_tx",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'unknown')",
            name="ck_payment_trigger_executions_status",
        ),
        sa.CheckConstraint(
            "incoming_amount > 0",
            name="ck_payment_trigger_executions_incoming_amount",
        ),
        sa.CheckConstraint(
            "deposit_amount > 0", name="ck_payment_trigger_executions_deposit_amount"
        ),
        sa.CheckConstraint(
            "retry_count >= 0", name="ck_payment_trigger_executions_retry_count"
        ),
    )
    op.create_index(
        "ix_payment_trigger_executions_rule_id",
        "payment_trigger_executions",
        ["rule_id"],
    )
    op.create_index(
        "ix_payment_trigger_executions_status_created_at",
        "payment_trigger_executions",
        ["status", "created_at"],
    )

    op.create_table(
        "pending_webhook_verifications",
        sa.Column("verification_id", sa.String(36), primary_key=True),
        sa.Column(
            "webhook_registration_id",
            sa.String(36),
            sa.ForeignKey(
                "monzo_webhooks.webhook_registration_id", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("monzo_transaction_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "webhook_registration_id",
            "monzo_transaction_id",
            name="uq_pending_webhook_verifications_reg_tx",
        ),
        sa.CheckConstraint(
            "retry_count >= 0", name="ck_pending_webhook_verifications_retry_count"
        ),
    )
    op.create_index(
        "ix_pending_webhook_verifications_webhook_registration_id",
        "pending_webhook_verifications",
        ["webhook_registration_id"],
    )


def downgrade():
    op.drop_table("pending_webhook_verifications")
    op.drop_table("payment_trigger_executions")
    op.drop_table("payment_trigger_rules")
    op.drop_table("monzo_webhooks")
