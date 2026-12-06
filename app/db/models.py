from datetime import date, datetime, timezone
from uuid import uuid4, uuid6

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.domain.connection import ConnectionStatus


class Base(DeclarativeBase):
    pass


class MonzoCredential(Base):
    __tablename__ = "monzo_credentials"
    __table_args__ = (
        CheckConstraint(
            "connection_status IN ('connected', 'revocation_pending', 'disconnected')",
            name="ck_monzo_credentials_connection_status",
        ),
    )

    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    access_token: Mapped[str] = mapped_column(
        "access_token_ciphertext", String, nullable=False
    )
    refresh_token: Mapped[str | None] = mapped_column(
        "refresh_token_ciphertext", String, nullable=True
    )
    token_type: Mapped[str] = mapped_column(String(32), nullable=False)
    session_version: Mapped[int] = mapped_column(default=0, nullable=False)
    connection_status: Mapped[str] = mapped_column(
        String(32),
        default=ConnectionStatus.CONNECTED,
        server_default=ConnectionStatus.CONNECTED,
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class AppSession(Base):
    __tablename__ = "app_sessions"

    session_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("monzo_credentials.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_version: Mapped[int] = mapped_column(nullable=False)
    refresh_token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class UsedAppRefreshToken(Base):
    __tablename__ = "used_app_refresh_tokens"
    __table_args__ = (Index("ix_used_refresh_session_time", "session_id", "used_at"),)

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("app_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ConsumedOAuthState(Base):
    __tablename__ = "consumed_oauth_states"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class ScheduledTransferSetup(Base):
    __tablename__ = "scheduled_transfer_setups"
    __table_args__ = (
        CheckConstraint(
            "interval IN ('daily', 'weekly', 'monthly')",
            name="ck_scheduled_transfer_setups_interval",
        ),
        CheckConstraint(
            "type IN ('withdraw', 'deposit')",
            name="ck_scheduled_transfer_setups_type",
        ),
        CheckConstraint(
            "status IN ('active', 'deactivated')",
            name="ck_scheduled_transfer_setups_status",
        ),
        CheckConstraint(
            "hour BETWEEN 0 AND 23", name="ck_scheduled_transfer_setups_hour"
        ),
        CheckConstraint(
            "minute BETWEEN 0 AND 59", name="ck_scheduled_transfer_setups_minute"
        ),
        CheckConstraint("amount > 0", name="ck_scheduled_transfer_setups_amount"),
        CheckConstraint(
            "month_end_offset IS NULL OR "
            "(interval = 'monthly' AND month_end_offset BETWEEN 0 AND 3)",
            name="ck_scheduled_transfer_setups_month_end_offset",
        ),
    )

    setup_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("monzo_credentials.user_id"), nullable=False, index=True
    )
    scheduled_date: Mapped[date] = mapped_column("date", Date, nullable=False)
    hour: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    minute: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    interval: Mapped[str] = mapped_column(String(16), nullable=False)
    month_end_offset: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    transfer_type: Mapped[str] = mapped_column("type", String(16), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pot_id: Mapped[str] = mapped_column(String(255), nullable=False)
    account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ScheduledTransfer(Base):
    __tablename__ = "scheduled_transfers"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled', "
            "'skipped')",
            name="ck_scheduled_transfers_status",
        ),
    )

    transfer_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    setup_id: Mapped[str] = mapped_column(
        ForeignKey("scheduled_transfer_setups.setup_id"), nullable=False, index=True
    )
    scheduled_for: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    executed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Amount sent, recorded when the occurrence is claimed for execution.
    amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)


class MonzoWebhookRegistration(Base):
    """A Monzo webhook registered for one user's account; only its token hash is kept."""

    __tablename__ = "monzo_webhooks"
    __table_args__ = (
        UniqueConstraint("user_id", "account_id", name="uq_monzo_webhooks_user_account"),
        CheckConstraint(
            "status IN ('active', 'delete_pending')", name="ck_monzo_webhooks_status"
        ),
    )

    webhook_registration_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("monzo_credentials.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    monzo_webhook_id: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # delete_pending: removal was requested but Monzo has not confirmed it. Such a
    # webhook's events are rejected, and it is reconciled before reuse.
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class PaymentTriggerRule(Base):
    __tablename__ = "payment_trigger_rules"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'deactivated')",
            name="ck_payment_trigger_rules_status",
        ),
        CheckConstraint(
            "amount_type IN ('fixed', 'percentage')",
            name="ck_payment_trigger_rules_amount_type",
        ),
        CheckConstraint(
            "(amount_type = 'fixed' AND amount IS NOT NULL AND amount > 0 "
            "AND percentage IS NULL) OR "
            "(amount_type = 'percentage' AND percentage IS NOT NULL "
            "AND percentage BETWEEN 1 AND 100 AND amount IS NULL)",
            name="ck_payment_trigger_rules_amount",
        ),
        CheckConstraint(
            "min_payment_amount IS NULL OR min_payment_amount > 0",
            name="ck_payment_trigger_rules_min_payment_amount",
        ),
    )

    rule_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("monzo_credentials.user_id"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    pot_id: Mapped[str] = mapped_column(String(255), nullable=False)
    amount_type: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    percentage: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    match_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    min_payment_amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class PaymentTriggerExecution(Base):
    __tablename__ = "payment_trigger_executions"
    __table_args__ = (
        UniqueConstraint(
            "rule_id",
            "monzo_transaction_id",
            name="uq_payment_trigger_executions_rule_tx",
        ),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'unknown')",
            name="ck_payment_trigger_executions_status",
        ),
        CheckConstraint(
            "incoming_amount > 0", name="ck_payment_trigger_executions_incoming_amount"
        ),
        CheckConstraint(
            "deposit_amount > 0", name="ck_payment_trigger_executions_deposit_amount"
        ),
        CheckConstraint(
            "retry_count >= 0", name="ck_payment_trigger_executions_retry_count"
        ),
        Index(
            "ix_payment_trigger_executions_status_created_at",
            "status",
            "created_at",
        ),
    )

    execution_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    rule_id: Mapped[str] = mapped_column(
        ForeignKey("payment_trigger_rules.rule_id"), nullable=False, index=True
    )
    monzo_transaction_id: Mapped[str] = mapped_column(String(255), nullable=False)
    incoming_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deposit_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    executed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PendingWebhookVerification(Base):
    """Transaction ID awaiting Monzo verification after a retryable failure."""

    __tablename__ = "pending_webhook_verifications"
    __table_args__ = (
        UniqueConstraint(
            "webhook_registration_id",
            "monzo_transaction_id",
            name="uq_pending_webhook_verifications_reg_tx",
        ),
        CheckConstraint(
            "retry_count >= 0", name="ck_pending_webhook_verifications_retry_count"
        ),
    )

    verification_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid6())
    )
    webhook_registration_id: Mapped[str] = mapped_column(
        ForeignKey("monzo_webhooks.webhook_registration_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    monzo_transaction_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
