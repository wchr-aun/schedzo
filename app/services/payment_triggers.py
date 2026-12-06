"""Deposit into pots when Monzo reports a matching incoming payment."""

import asyncio
import hmac
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from hashlib import sha256
from urllib.parse import parse_qs, urlparse

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.config import Settings, webhook_base_url
from app.db.models import (
    MonzoCredential,
    MonzoWebhookRegistration,
    PaymentTriggerExecution,
    PaymentTriggerRule,
    PendingWebhookVerification,
)
from app.db.session import SessionFactory
from app.domain.connection import ConnectionStatus
from app.domain.errors import (
    MonzoConnectionError,
    MonzoTokenResponseError,
    SessionAuthenticationError,
    TokenStorageError,
)
from app.domain.monzo import MonzoTransaction, MonzoTransactionNotice
from app.domain.monzo_errors import (
    MonzoError,
    MonzoInvalidResponseError,
    MonzoRequestError,
    MonzoUnavailableError,
)
from app.domain.payment_triggers import (
    CreatePaymentTriggerCommand,
    InvalidPaymentTriggerError,
    PaymentTriggerExecutionDetails,
    PaymentTriggerExecutionsPage,
    PaymentTriggerInactiveError,
    PaymentTriggerNotFoundError,
    PaymentTriggerQuotaExceededError,
    PaymentTriggerRuleDetails,
    PaymentTriggerRulesPage,
    TriggerAmountType,
    TriggerExecutionStatus,
    TriggerRuleStatus,
    UpdatePaymentTriggerCommand,
    WebhookAccountMismatchError,
    WebhookAuthenticationError,
    WebhookProcessingUnavailableError,
    WebhookProcessResult,
    WebhookRegistrationStatus,
    calculate_deposit_amount,
    is_incoming_payment,
    may_be_incoming_payment,
    rule_applies_to_transaction,
    rule_matches_payment,
    validate_deposit_rule,
)
from app.domain.time import UK_TIMEZONE, as_utc
from app.observability import get_logger, monzo_error_details
from app.services.authorization import decode_user_id
from app.services.monzo import (
    MonzoClient,
    is_monzo_approval_required,
    monzo_client_scope,
)
from app.services.monzo_credentials import (
    refresh_rejected_monzo_access_token,
    resolve_monzo_access_token,
)
from app.services.notifications import notify_payment_trigger_result, pot_name
from app.services.user_locks import (
    account_webhook_lock,
    hold_lock,
    user_execution_lock,
)

MAX_ACTIVE_TRIGGERS_PER_USER = 50
MAX_TRIGGER_CREATIONS_PER_USER_PER_DAY = 100
MAX_PENDING_VERIFICATIONS_PER_REGISTRATION = 200
MAX_CONCURRENT_RECOVERY_USERS = 4
MAX_RECOVERED_VERIFICATIONS_PER_USER_PER_PASS = 10
MAX_RECOVERED_EXECUTIONS_PER_USER_PER_PASS = 10
WEBHOOK_PATH = "/monzo-webhook"
TRANSACTION_CREATED = "transaction.created"
MAX_WEBHOOK_TOKEN_LENGTH = 512
EXECUTION_RECOVERY_MIN_AGE = timedelta(seconds=30)
EXECUTION_RECOVERY_WINDOW = timedelta(hours=24)
RECOVERY_BACKOFF_BASE = timedelta(minutes=2)
RECOVERY_BACKOFF_MAX = timedelta(minutes=30)
# Credential failures that are temporary, so Monzo should retry the delivery.
_TRANSIENT_CREDENTIAL_ERRORS = (
    TokenStorageError,
    MonzoTokenResponseError,
    httpx.HTTPError,
)
logger = get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _next_recovery_retry_at(retry_count: int, now: datetime) -> datetime:
    delay = RECOVERY_BACKOFF_BASE * (2 ** min(max(retry_count - 1, 0), 4))
    return now + min(delay, RECOVERY_BACKOFF_MAX)


def hash_webhook_token(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def is_transient_status(status_code: int) -> bool:
    """Whether a Monzo HTTP status may succeed when the same request is retried."""
    return status_code >= 500 or status_code in {408, 429}


class _DepositOutcome(Enum):
    COMPLETED = "completed"
    # Monzo definitively rejected the deposit; it is not retried.
    FAILED = "failed"
    # The deposit may still succeed; the execution stays running for a retry.
    RETRY = "retry"
    # Monzo rejected auth/approval before executing the deposit, so no money moved.
    RETRY_UNATTEMPTED = "retry_unattempted"
    # The 24-hour recovery window elapsed before a resumed request could start.
    EXPIRED = "expired"


@dataclass
class _WebhookCredentials:
    """The access token used for one delivery, replaced if Monzo rejects it."""

    user_id: str
    access_token: str


class PaymentTriggerService:
    """Coordinates rules, webhook registrations, and triggered deposits.

    The client is owned by the caller; the service keeps no user tokens.
    """

    def __init__(
        self, client: MonzoClient, session_factory: SessionFactory, settings: Settings
    ):
        self._client = client
        self._session_factory = session_factory
        self._settings = settings

    # Rules -----------------------------------------------------------------

    async def create_rule(
        self,
        user_id: str,
        access_token: str,
        command: CreatePaymentTriggerCommand,
        *,
        session_token: str | None = None,
    ) -> PaymentTriggerRuleDetails:
        async with hold_lock(user_execution_lock(user_id)):
            self._recheck_session(user_id, session_token)
            self._check_quota(user_id)
            await self._verify_destination_pot(access_token, command)
            # Joint-account holders share webhooks' account, so webhook changes
            # are serialized per account as well as per user.
            async with hold_lock(account_webhook_lock(command.account_id)):
                return await self._create_rule_locked(user_id, access_token, command)

    def _check_quota(self, user_id: str) -> None:
        now = datetime.now(timezone.utc)
        with self._session_factory() as session:
            created_today = session.scalar(
                select(func.count())
                .select_from(PaymentTriggerRule)
                .where(
                    PaymentTriggerRule.user_id == user_id,
                    PaymentTriggerRule.created_at >= now - timedelta(days=1),
                )
            )
            active_count = session.scalar(
                select(func.count())
                .select_from(PaymentTriggerRule)
                .where(
                    PaymentTriggerRule.user_id == user_id,
                    PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                )
            )
        if (
            created_today >= MAX_TRIGGER_CREATIONS_PER_USER_PER_DAY
            or active_count >= MAX_ACTIVE_TRIGGERS_PER_USER
        ):
            raise PaymentTriggerQuotaExceededError

    async def _verify_destination_pot(
        self, access_token: str, command: CreatePaymentTriggerCommand
    ) -> None:
        pots = (await self._client.get_pots(access_token, command.account_id)).pots
        if not any(pot.id == command.pot_id and not pot.deleted for pot in pots):
            logger.warning("payment_trigger_create_rejected reason=pot_unavailable")
            raise InvalidPaymentTriggerError(
                "pot_id must be an open pot of account_id"
            )

    async def _create_rule_locked(
        self, user_id: str, access_token: str, command: CreatePaymentTriggerCommand
    ) -> PaymentTriggerRuleDetails:
        with self._session_factory() as session:
            existing = session.scalar(
                select(MonzoWebhookRegistration).where(
                    MonzoWebhookRegistration.user_id == user_id,
                    MonzoWebhookRegistration.account_id == command.account_id,
                )
            )

        reactivated_id: str | None = None
        replaced_id: str | None = None
        if (
            existing is not None
            and existing.status == WebhookRegistrationStatus.DELETE_PENDING
        ):
            if await self._reconcile_pending_webhook(
                access_token, command.account_id, existing.monzo_webhook_id
            ):
                reactivated_id = existing.webhook_registration_id
            else:
                replaced_id = existing.webhook_registration_id

        registration: MonzoWebhookRegistration | None = None
        if existing is None or replaced_id is not None:
            registration = await self._register_webhook(
                user_id, access_token, command.account_id
            )
        now = datetime.now(timezone.utc)
        rule = PaymentTriggerRule(
            user_id=user_id,
            account_id=command.account_id,
            pot_id=command.pot_id,
            amount_type=command.amount_type.value,
            amount=command.amount,
            percentage=command.percentage,
            match_text=command.match_text,
            min_payment_amount=command.min_payment_amount,
            status=TriggerRuleStatus.ACTIVE.value,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session_factory() as session:
                if replaced_id is not None:
                    stale = session.get(MonzoWebhookRegistration, replaced_id)
                    if stale is not None:
                        session.delete(stale)
                        session.flush()
                if reactivated_id is not None:
                    kept = session.get(MonzoWebhookRegistration, reactivated_id)
                    if kept is not None:
                        kept.status = WebhookRegistrationStatus.ACTIVE.value
                if registration is not None:
                    session.add(registration)
                session.add(rule)
                session.flush()
                result = _rule_details(rule)
                session.commit()
        except Exception:
            if registration is not None:
                await self._discard_webhook(access_token, registration.monzo_webhook_id)
            raise

        logger.info(
            "payment_trigger_created rule_id=%s amount_type=%s "
            "webhook_registered=%s webhook_reactivated=%s",
            result.rule_id,
            result.amount_type.value,
            registration is not None,
            reactivated_id is not None,
        )
        return result

    async def _reconcile_pending_webhook(
        self, access_token: str, account_id: str, webhook_id: str
    ) -> bool:
        """Finish an unconfirmed removal; return True if the webhook must be kept.

        A webhook Monzo no longer lists, or now deletes, is replaced by a fresh
        registration. One Monzo refuses to delete is still registered with its
        original token, so it is reactivated. Transient failures propagate.
        """
        webhooks = (await self._client.list_webhooks(access_token, account_id)).webhooks
        if webhook_id not in {webhook.id for webhook in webhooks}:
            logger.info("payment_trigger_pending_webhook_reconciled reactivated=False")
            return False
        try:
            await self._client.delete_webhook(access_token, webhook_id)
        except MonzoRequestError as exc:
            if exc.status_code == 404:
                logger.info(
                    "payment_trigger_pending_webhook_reconciled reactivated=False"
                )
                return False
            if (
                exc.status_code < 400
                or exc.status_code == 401
                or exc.approval_required
                or is_transient_status(exc.status_code)
            ):
                raise
            logger.warning(
                "payment_trigger_pending_webhook_reconciled reactivated=True "
                "upstream_status=%d",
                exc.status_code,
            )
            return True
        except ValueError:
            logger.warning(
                "payment_trigger_pending_webhook_reconciled reactivated=True "
                "reason=invalid_response"
            )
            return True
        logger.info("payment_trigger_pending_webhook_reconciled reactivated=False")
        return False

    async def _register_webhook(
        self, user_id: str, access_token: str, account_id: str
    ) -> MonzoWebhookRegistration:
        await self._remove_orphaned_webhooks(access_token, account_id)
        token = secrets.token_urlsafe(32)
        url = f"{webhook_base_url(self._settings)}{WEBHOOK_PATH}?token={token}"
        response = await self._client.register_webhook(access_token, account_id, url)
        webhook = response.webhook
        if webhook.account_id != account_id:
            await self._discard_webhook(access_token, webhook.id)
            logger.error(
                "payment_trigger_webhook_registration_failed reason=invalid_response"
            )
            raise MonzoInvalidResponseError("Monzo returned an invalid response")
        logger.info("payment_trigger_webhook_registered")
        return MonzoWebhookRegistration(
            user_id=user_id,
            account_id=account_id,
            monzo_webhook_id=webhook.id,
            token_hash=hash_webhook_token(token),
            status=WebhookRegistrationStatus.ACTIVE.value,
            created_at=datetime.now(timezone.utc),
        )

    async def _remove_orphaned_webhooks(
        self, access_token: str, account_id: str
    ) -> None:
        """Best-effort removal of this app's webhooks that no registration tracks.

        A crash between registering a webhook and saving it leaves one behind.
        Webhooks tracked for any user, such as on a joint account, are kept; the
        caller holds the account's webhook lock so none is mid-registration.
        """
        try:
            webhooks = (
                await self._client.list_webhooks(access_token, account_id)
            ).webhooks
            ours = [webhook for webhook in webhooks if self._is_own_webhook(webhook.url)]
            if not ours:
                return
            with self._session_factory() as session:
                tracked = set(
                    session.scalars(
                        select(MonzoWebhookRegistration.monzo_webhook_id).where(
                            MonzoWebhookRegistration.monzo_webhook_id.in_(
                                [webhook.id for webhook in ours]
                            )
                        )
                    )
                )
            orphaned = [webhook.id for webhook in ours if webhook.id not in tracked]
            for webhook_id in orphaned:
                await self._client.delete_webhook(access_token, webhook_id)
            if orphaned:
                logger.info(
                    "payment_trigger_orphaned_webhooks_removed count=%d", len(orphaned)
                )
        except (MonzoError, SQLAlchemyError, ValueError) as exc:
            logger.warning(
                "payment_trigger_orphaned_webhook_cleanup_failed exception_type=%s",
                type(exc).__name__,
            )

    def _is_own_webhook(self, url: str) -> bool:
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        return (
            f"{parsed.scheme}://{parsed.netloc}" == webhook_base_url(self._settings)
            and parsed.path == WEBHOOK_PATH
            and "token" in parse_qs(parsed.query)
        )

    async def _discard_webhook(self, access_token: str, webhook_id: str) -> None:
        try:
            await self._client.delete_webhook(access_token, webhook_id)
        except (MonzoError, ValueError) as exc:
            logger.warning(
                "payment_trigger_webhook_compensation_failed exception_type=%s",
                type(exc).__name__,
            )

    def list_rules(
        self,
        user_id: str,
        *,
        statuses: tuple[TriggerRuleStatus, ...] = (TriggerRuleStatus.ACTIVE,),
        limit: int,
        offset: int,
        account_id: str | None = None,
        pot_id: str | None = None,
    ) -> PaymentTriggerRulesPage:
        filters = [
            PaymentTriggerRule.user_id == user_id,
            PaymentTriggerRule.status.in_([status.value for status in statuses]),
        ]
        if account_id is not None:
            filters.append(PaymentTriggerRule.account_id == account_id)
        if pot_id is not None:
            filters.append(PaymentTriggerRule.pot_id == pot_id)
        with self._session_factory() as session:
            total = session.scalar(
                select(func.count()).select_from(PaymentTriggerRule).where(*filters)
            )
            rules = session.scalars(
                select(PaymentTriggerRule)
                .where(*filters)
                .order_by(
                    PaymentTriggerRule.created_at.desc(),
                    PaymentTriggerRule.rule_id.desc(),
                )
                .limit(limit)
                .offset(offset)
            ).all()
            return PaymentTriggerRulesPage(
                items=[_rule_details(rule) for rule in rules],
                total=total or 0,
                limit=limit,
                offset=offset,
            )

    def update_rule(
        self,
        user_id: str,
        rule_id: str,
        command: UpdatePaymentTriggerCommand,
        *,
        session_token: str | None = None,
    ) -> PaymentTriggerRuleDetails:
        # Synchronous: callers run it in a worker thread, never on the event loop.
        lock = user_execution_lock(user_id)
        lock.acquire()
        try:
            self._recheck_session(user_id, session_token)
            return self._update_rule_locked(user_id, rule_id, command)
        finally:
            lock.release()

    def _update_rule_locked(
        self, user_id: str, rule_id: str, command: UpdatePaymentTriggerCommand
    ) -> PaymentTriggerRuleDetails:
        with self._session_factory() as session:
            rule = session.get(PaymentTriggerRule, rule_id)
            if rule is None or rule.user_id != user_id:
                raise PaymentTriggerNotFoundError
            if rule.status != TriggerRuleStatus.ACTIVE:
                raise PaymentTriggerInactiveError

            amount_type = command.amount_type or TriggerAmountType(rule.amount_type)
            if command.amount_type is not None:
                amount, percentage = command.amount, command.percentage
            else:
                amount = command.amount if command.amount is not None else rule.amount
                percentage = (
                    command.percentage
                    if command.percentage is not None
                    else rule.percentage
                )
            validate_deposit_rule(amount_type, amount, percentage)
            rule.amount_type = amount_type.value
            rule.amount = amount
            rule.percentage = percentage
            if command.change_match_text:
                rule.match_text = command.match_text
            if command.change_min_payment_amount:
                rule.min_payment_amount = command.min_payment_amount
            rule.updated_at = datetime.now(timezone.utc)
            result = _rule_details(rule)
            session.commit()

        logger.info(
            "payment_trigger_updated rule_id=%s amount_type=%s "
            "amount_changed=%s match_text_changed=%s min_payment_amount_changed=%s",
            result.rule_id,
            result.amount_type.value,
            command.amount_type is not None
            or command.amount is not None
            or command.percentage is not None,
            command.change_match_text,
            command.change_min_payment_amount,
        )
        return result

    async def delete_rule(
        self,
        user_id: str,
        rule_id: str,
        *,
        session_token: str | None = None,
    ) -> None:
        """Deactivate a rule, then remove the account's webhook once no rule needs it.

        Deactivation does not depend on Monzo. Webhook removal is best effort: an
        unconfirmed removal leaves the registration ``delete_pending``, whose events
        are rejected and which is reconciled before reuse or on disconnect.
        """
        async with hold_lock(user_execution_lock(user_id)):
            self._recheck_session(user_id, session_token)
            pending = self._deactivate_rule(user_id, rule_id)
            logger.info(
                "payment_trigger_deactivated rule_id=%s webhook_delete_pending=%s",
                rule_id,
                pending is not None,
            )
            if pending is not None:
                await self._remove_pending_webhook(user_id, *pending)

    def _deactivate_rule(
        self, user_id: str, rule_id: str
    ) -> tuple[str, str, str] | None:
        """Deactivate the rule; return the webhook now pending removal, if any."""
        with self._session_factory() as session:
            rule = session.get(PaymentTriggerRule, rule_id)
            if rule is None or rule.user_id != user_id:
                raise PaymentTriggerNotFoundError
            rule.status = TriggerRuleStatus.DEACTIVATED.value
            rule.updated_at = datetime.now(timezone.utc)
            _mark_unresolved_executions_unknown(session, [rule.rule_id])
            session.flush()
            remaining = session.scalar(
                select(func.count())
                .select_from(PaymentTriggerRule)
                .where(
                    PaymentTriggerRule.user_id == user_id,
                    PaymentTriggerRule.account_id == rule.account_id,
                    PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                )
            )
            registration = session.scalar(
                select(MonzoWebhookRegistration).where(
                    MonzoWebhookRegistration.user_id == user_id,
                    MonzoWebhookRegistration.account_id == rule.account_id,
                )
            )
            pending = None
            if not remaining and registration is not None:
                registration.status = WebhookRegistrationStatus.DELETE_PENDING.value
                session.execute(
                    delete(PendingWebhookVerification).where(
                        PendingWebhookVerification.webhook_registration_id
                        == registration.webhook_registration_id
                    )
                )
                pending = (
                    registration.account_id,
                    registration.webhook_registration_id,
                    registration.monzo_webhook_id,
                )
            session.commit()
        return pending

    async def _remove_pending_webhook(
        self,
        user_id: str,
        account_id: str,
        registration_id: str,
        webhook_id: str,
    ) -> None:
        try:
            access_token = await resolve_monzo_access_token(
                user_id, self._session_factory, self._settings, client=self._client
            )
        except (MonzoConnectionError, *_TRANSIENT_CREDENTIAL_ERRORS) as exc:
            logger.warning(
                "payment_trigger_webhook_removal_failed "
                "reason=credentials_unavailable exception_type=%s",
                type(exc).__name__,
            )
            return
        async with hold_lock(account_webhook_lock(account_id)):
            removed = await self._delete_remote_webhook(access_token, webhook_id)
        if not removed:
            return
        try:
            with self._session_factory() as session:
                tracked = session.get(MonzoWebhookRegistration, registration_id)
                if (
                    tracked is not None
                    and tracked.status == WebhookRegistrationStatus.DELETE_PENDING
                ):
                    session.delete(tracked)
                    session.commit()
        except SQLAlchemyError as exc:
            # Reconciliation later finds the webhook gone and drops the row.
            logger.warning(
                "payment_trigger_webhook_removal_failed exception_type=%s",
                type(exc).__name__,
            )
            return
        logger.info("payment_trigger_webhook_removed")

    async def _delete_remote_webhook(self, access_token: str, webhook_id: str) -> bool:
        """Delete a webhook on Monzo; True once Monzo confirms it is gone."""
        try:
            await self._client.delete_webhook(access_token, webhook_id)
        except MonzoRequestError as exc:
            if exc.status_code == 404:
                return True
            logger.warning(
                "payment_trigger_webhook_removal_failed upstream_status=%d",
                exc.status_code,
            )
            return False
        except (MonzoError, ValueError) as exc:
            logger.warning(
                "payment_trigger_webhook_removal_failed exception_type=%s",
                type(exc).__name__,
            )
            return False
        return True

    def list_executions(
        self,
        user_id: str,
        *,
        statuses: tuple[TriggerExecutionStatus, ...] = tuple(TriggerExecutionStatus),
        limit: int,
        offset: int,
        rule_id: str | None = None,
        account_id: str | None = None,
        pot_id: str | None = None,
    ) -> PaymentTriggerExecutionsPage:
        filters = [
            PaymentTriggerRule.user_id == user_id,
            PaymentTriggerExecution.status.in_([status.value for status in statuses]),
        ]
        if rule_id is not None:
            filters.append(PaymentTriggerExecution.rule_id == rule_id)
        if account_id is not None:
            filters.append(PaymentTriggerRule.account_id == account_id)
        if pot_id is not None:
            filters.append(PaymentTriggerRule.pot_id == pot_id)
        joined = PaymentTriggerExecution.rule_id == PaymentTriggerRule.rule_id
        with self._session_factory() as session:
            total = session.scalar(
                select(func.count())
                .select_from(PaymentTriggerExecution)
                .join(PaymentTriggerRule, joined)
                .where(*filters)
            )
            rows = session.execute(
                select(PaymentTriggerExecution, PaymentTriggerRule)
                .join(PaymentTriggerRule, joined)
                .where(*filters)
                .order_by(
                    PaymentTriggerExecution.created_at.desc(),
                    PaymentTriggerExecution.execution_id.desc(),
                )
                .limit(limit)
                .offset(offset)
            ).all()
            return PaymentTriggerExecutionsPage(
                items=[
                    _execution_details(execution, rule) for execution, rule in rows
                ],
                total=total or 0,
                limit=limit,
                offset=offset,
            )

    # Webhooks --------------------------------------------------------------

    async def process_webhook(
        self,
        token: str | None,
        event_type: object,
        data: Mapping[str, object] | None,
    ) -> WebhookProcessResult:
        """Verify a Monzo event and deposit into pots for each matching rule.

        Raises ``WebhookProcessingUnavailableError`` when Monzo should retry,
        including when a deposit's outcome is not yet known.
        """
        registration = self._authenticate_webhook(token)
        if event_type != TRANSACTION_CREATED:
            return _ignored("unsupported_event")
        try:
            notice = MonzoTransactionNotice.model_validate(data)
        except ValidationError:
            return _ignored("invalid_payload")
        if notice.account_id != registration.account_id:
            logger.warning("payment_trigger_webhook_rejected reason=account_mismatch")
            raise WebhookAccountMismatchError
        if not may_be_incoming_payment(notice):
            return _ignored("not_incoming_payment")
        if not self._has_active_rules(registration):
            return _ignored("no_active_rules")

        try:
            verified = await self._verified_transaction(registration, notice.id)
        except WebhookProcessingUnavailableError:
            async with hold_lock(user_execution_lock(registration.user_id)):
                if not self._record_pending_verification(registration, notice.id):
                    return _ignored("webhook_inactive")
            raise
        if verified is None:
            self._clear_pending_verification(
                registration.webhook_registration_id, notice.id
            )
            return _ignored("unverified_transaction")
        credentials, transaction = verified

        async with hold_lock(user_execution_lock(registration.user_id)):
            if not self._registration_is_current(registration):
                self._clear_pending_verification(
                    registration.webhook_registration_id, notice.id
                )
                return _ignored("webhook_inactive")
            triggered = await self._run_matching_rules(
                registration, credentials, transaction
            )
            self._clear_pending_verification(
                registration.webhook_registration_id, notice.id
            )
        logger.info("payment_trigger_webhook_processed triggered=%d", triggered)
        return WebhookProcessResult(status="processed", triggered=triggered)

    def _record_pending_verification(
        self, registration: MonzoWebhookRegistration, transaction_id: str
    ) -> bool:
        """Persist an unverified transaction ID if the webhook and rules are still active.

        Returns False when the user disconnected, the webhook is no longer active,
        or no active rules remain for the account so the delivery can be ignored.
        """
        try:
            with self._session_factory() as session:
                credential = session.get(MonzoCredential, registration.user_id)
                if (
                    credential is None
                    or credential.connection_status != ConnectionStatus.CONNECTED
                ):
                    return False
                current = session.get(
                    MonzoWebhookRegistration, registration.webhook_registration_id
                )
                if (
                    current is None
                    or current.status != WebhookRegistrationStatus.ACTIVE
                    or current.user_id != registration.user_id
                    or current.account_id != registration.account_id
                    or not hmac.compare_digest(
                        current.token_hash, registration.token_hash
                    )
                ):
                    return False
                has_active_rule = session.scalar(
                    select(PaymentTriggerRule.rule_id)
                    .where(
                        PaymentTriggerRule.user_id == registration.user_id,
                        PaymentTriggerRule.account_id == registration.account_id,
                        PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                    )
                    .limit(1)
                )
                if has_active_rule is None:
                    return False
                existing = session.scalar(
                    select(PendingWebhookVerification.verification_id).where(
                        PendingWebhookVerification.webhook_registration_id
                        == registration.webhook_registration_id,
                        PendingWebhookVerification.monzo_transaction_id
                        == transaction_id,
                    )
                )
                if existing is not None:
                    return True
                pending_count = session.scalar(
                    select(func.count())
                    .select_from(PendingWebhookVerification)
                    .where(
                        PendingWebhookVerification.webhook_registration_id
                        == registration.webhook_registration_id
                    )
                )
                if (pending_count or 0) >= MAX_PENDING_VERIFICATIONS_PER_REGISTRATION:
                    return True
                session.add(
                    PendingWebhookVerification(
                        webhook_registration_id=registration.webhook_registration_id,
                        monzo_transaction_id=transaction_id,
                        created_at=_utc_now(),
                    )
                )
                session.commit()
                return True
        except IntegrityError:
            return True
        except SQLAlchemyError:
            logger.warning(
                "payment_trigger_storage_failed execution_id=%s",
                registration.webhook_registration_id,
            )
            return True

    def _clear_pending_verification(
        self, webhook_registration_id: str, transaction_id: str
    ) -> None:
        try:
            with self._session_factory() as session:
                session.execute(
                    delete(PendingWebhookVerification).where(
                        PendingWebhookVerification.webhook_registration_id
                        == webhook_registration_id,
                        PendingWebhookVerification.monzo_transaction_id
                        == transaction_id,
                    )
                )
                session.commit()
        except SQLAlchemyError:
            logger.warning(
                "payment_trigger_storage_failed execution_id=%s",
                webhook_registration_id,
            )

    def _authenticate_webhook(self, token: str | None) -> MonzoWebhookRegistration:
        if not token or len(token) > MAX_WEBHOOK_TOKEN_LENGTH:
            logger.warning("payment_trigger_webhook_rejected reason=invalid_token")
            raise WebhookAuthenticationError
        supplied_hash = hash_webhook_token(token)
        try:
            with self._session_factory() as session:
                registration = session.scalar(
                    select(MonzoWebhookRegistration).where(
                        MonzoWebhookRegistration.token_hash == supplied_hash
                    )
                )
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_webhook_failed reason=token_storage_unavailable"
            )
            raise WebhookProcessingUnavailableError from None
        if registration is None or not hmac.compare_digest(
            registration.token_hash, supplied_hash
        ):
            logger.warning("payment_trigger_webhook_rejected reason=invalid_token")
            raise WebhookAuthenticationError
        if registration.status != WebhookRegistrationStatus.ACTIVE:
            logger.warning("payment_trigger_webhook_rejected reason=webhook_inactive")
            raise WebhookAuthenticationError
        return registration

    def _registration_is_current(self, registration: MonzoWebhookRegistration) -> bool:
        """Recheck, under the user lock, that the delivery's webhook is still active."""
        try:
            with self._session_factory() as session:
                current = session.get(
                    MonzoWebhookRegistration, registration.webhook_registration_id
                )
                return (
                    current is not None
                    and current.status == WebhookRegistrationStatus.ACTIVE
                    and current.user_id == registration.user_id
                    and current.account_id == registration.account_id
                    and hmac.compare_digest(current.token_hash, registration.token_hash)
                )
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_webhook_failed reason=token_storage_unavailable"
            )
            raise WebhookProcessingUnavailableError from None

    def _has_active_rules(self, registration: MonzoWebhookRegistration) -> bool:
        try:
            with self._session_factory() as session:
                credential = session.get(MonzoCredential, registration.user_id)
                if (
                    credential is None
                    or credential.connection_status != ConnectionStatus.CONNECTED
                ):
                    return False
                return (
                    session.scalar(
                        select(PaymentTriggerRule.rule_id)
                        .where(
                            PaymentTriggerRule.user_id == registration.user_id,
                            PaymentTriggerRule.account_id == registration.account_id,
                            PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                        )
                        .limit(1)
                    )
                    is not None
                )
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_webhook_failed reason=token_storage_unavailable"
            )
            raise WebhookProcessingUnavailableError from None

    async def _verified_transaction(
        self, registration: MonzoWebhookRegistration, transaction_id: str
    ) -> tuple[_WebhookCredentials, MonzoTransaction] | None:
        """Fetch the event's transaction from Monzo; webhooks are not signed."""
        credentials = await self._webhook_credentials(registration.user_id)
        if credentials is None:
            return None
        transaction = await self._fetch_transaction(credentials, transaction_id)
        if (
            transaction is None
            or transaction.id != transaction_id
            or transaction.account_id != registration.account_id
            or not is_incoming_payment(transaction)
        ):
            return None
        return credentials, transaction

    def _is_user_connected(self, user_id: str) -> bool:
        try:
            with self._session_factory() as session:
                credential = session.get(MonzoCredential, user_id)
                return (
                    credential is not None
                    and credential.connection_status == ConnectionStatus.CONNECTED
                )
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_webhook_failed reason=token_storage_unavailable"
            )
            raise WebhookProcessingUnavailableError from None

    async def _webhook_credentials(self, user_id: str) -> _WebhookCredentials | None:
        try:
            access_token = await resolve_monzo_access_token(
                user_id,
                self._session_factory,
                self._settings,
                client=self._client,
            )
        except MonzoConnectionError:
            if self._is_user_connected(user_id):
                # A concurrent OAuth login may have superseded the stored grant
                # while this delivery held the user lock; retry once it saves.
                logger.warning(
                    "payment_trigger_webhook_failed reason=monzo_connection_unavailable"
                )
                raise WebhookProcessingUnavailableError from None
            return None
        except _TRANSIENT_CREDENTIAL_ERRORS:
            logger.warning("payment_trigger_webhook_failed reason=monzo_unreachable")
            raise WebhookProcessingUnavailableError from None
        return _WebhookCredentials(user_id, access_token)

    async def _renew_credentials(self, credentials: _WebhookCredentials) -> bool:
        """Replace an access token Monzo rejected; False if the connection is gone."""
        try:
            credentials.access_token = await refresh_rejected_monzo_access_token(
                credentials.user_id,
                self._session_factory,
                self._settings,
                credentials.access_token,
                client=self._client,
            )
        except MonzoConnectionError:
            logger.warning(
                "payment_trigger_webhook_failed reason=monzo_connection_unavailable"
            )
            return False
        except _TRANSIENT_CREDENTIAL_ERRORS:
            logger.warning("payment_trigger_webhook_failed reason=monzo_unreachable")
            raise WebhookProcessingUnavailableError from None
        return True

    async def _fetch_transaction(
        self, credentials: _WebhookCredentials, transaction_id: str
    ) -> MonzoTransaction | None:
        renewed = False
        while True:
            try:
                return (
                    await self._client.get_transaction(
                        credentials.access_token, transaction_id
                    )
                ).transaction
            except ValueError:
                # The event's transaction ID is not a valid Monzo resource ID.
                return None
            except MonzoRequestError as exc:
                if exc.status_code == 401 and not renewed:
                    # Another request may have rotated the token; retry once.
                    renewed = True
                    if await self._renew_credentials(credentials):
                        continue
                    if self._is_user_connected(credentials.user_id):
                        raise WebhookProcessingUnavailableError from None
                    return None
                if exc.status_code == 401 or exc.approval_required:
                    if not self._is_user_connected(credentials.user_id):
                        return None
                    logger.warning(
                        "payment_trigger_webhook_failed reason=monzo_unreachable"
                    )
                    raise WebhookProcessingUnavailableError from None
                if exc.status_code < 400 or is_transient_status(exc.status_code):
                    logger.warning(
                        "payment_trigger_webhook_failed reason=monzo_unreachable"
                    )
                    raise WebhookProcessingUnavailableError from None
                return None
            except MonzoInvalidResponseError:
                logger.warning(
                    "payment_trigger_webhook_failed reason=monzo_invalid_response"
                )
                raise WebhookProcessingUnavailableError from None
            except MonzoUnavailableError:
                logger.warning(
                    "payment_trigger_webhook_failed reason=monzo_unreachable"
                )
                raise WebhookProcessingUnavailableError from None

    async def _run_matching_rules(
        self,
        registration: MonzoWebhookRegistration,
        credentials: _WebhookCredentials,
        transaction: MonzoTransaction,
    ) -> int:
        now = _utc_now()
        pending_deposits: list[
            tuple[str, str, str, int, datetime | None, bool]
        ] = []
        marked_unknown = 0
        try:
            with self._session_factory() as session:
                credential = session.get(MonzoCredential, registration.user_id)
                if (
                    credential is None
                    or credential.connection_status != ConnectionStatus.CONNECTED
                ):
                    return 0
                rules = session.scalars(
                    select(PaymentTriggerRule)
                    .where(
                        PaymentTriggerRule.user_id == registration.user_id,
                        PaymentTriggerRule.account_id == registration.account_id,
                        PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                    )
                    .order_by(
                        PaymentTriggerRule.created_at.asc(),
                        PaymentTriggerRule.rule_id.asc(),
                    )
                ).all()
                claimed = (
                    {
                        execution.rule_id: execution
                        for execution in session.scalars(
                            select(PaymentTriggerExecution).where(
                                PaymentTriggerExecution.monzo_transaction_id
                                == transaction.id,
                                PaymentTriggerExecution.rule_id.in_(
                                    [rule.rule_id for rule in rules]
                                ),
                            )
                        )
                    }
                    if rules
                    else {}
                )
                for rule in rules:
                    execution = claimed.get(rule.rule_id)
                    if execution is None:
                        # Only rules that existed when the payment arrived may act on it,
                        # so a redelivery never runs rules created since.
                        if not rule_applies_to_transaction(
                            rule.created_at, transaction
                        ) or not rule_matches_payment(rule, transaction):
                            continue
                        deposit_amount = calculate_deposit_amount(
                            rule.amount_type,
                            rule.amount,
                            rule.percentage,
                            transaction.amount,
                        )
                        if deposit_amount < 1:
                            continue
                        execution = PaymentTriggerExecution(
                            rule_id=rule.rule_id,
                            monzo_transaction_id=transaction.id,
                            incoming_amount=transaction.amount,
                            deposit_amount=deposit_amount,
                            status=TriggerExecutionStatus.RUNNING.value,
                            created_at=now,
                            attempted_at=None,
                            executed_at=None,
                        )
                        session.add(execution)
                        session.flush()
                        pending_deposits.append(
                            (
                                rule.account_id,
                                rule.pot_id,
                                execution.execution_id,
                                execution.deposit_amount,
                                None,
                                False,
                            )
                        )
                        continue
                    if execution.status != TriggerExecutionStatus.RUNNING.value:
                        logger.info(
                            "payment_trigger_duplicate_ignored rule_id=%s",
                            rule.rule_id,
                        )
                        continue
                    recovery_deadline = (
                        as_utc(execution.created_at) + EXECUTION_RECOVERY_WINDOW
                    )
                    if now >= recovery_deadline:
                        execution.status = TriggerExecutionStatus.UNKNOWN.value
                        marked_unknown += 1
                        continue
                    pending_deposits.append(
                        (
                            rule.account_id,
                            rule.pot_id,
                            execution.execution_id,
                            # A resumed execution keeps its claimed amount and
                            # deduplication ID even if the rule was edited since.
                            execution.deposit_amount,
                            recovery_deadline,
                            execution.attempted_at is not None,
                        )
                    )
                session.execute(
                    delete(PendingWebhookVerification).where(
                        PendingWebhookVerification.webhook_registration_id
                        == registration.webhook_registration_id,
                        PendingWebhookVerification.monzo_transaction_id
                        == transaction.id,
                    )
                )
                session.commit()
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_webhook_failed reason=token_storage_unavailable"
            )
            raise WebhookProcessingUnavailableError from None
        if marked_unknown:
            logger.warning(
                "payment_trigger_executions_marked_unknown count=%d", marked_unknown
            )

        triggered = 0
        had_retryable_failure = False
        for (
            account_id,
            pot_id,
            execution_id,
            deposit_amount,
            recovery_deadline,
            resumed,
        ) in pending_deposits:
            if recovery_deadline is not None:
                if _utc_now() >= recovery_deadline:
                    self._mark_execution_unknown(execution_id)
                    continue
                if resumed:
                    logger.info(
                        "payment_trigger_execution_resumed execution_id=%s",
                        execution_id,
                    )
            try:
                result_status = await self._execute_deposit(
                    account_id,
                    pot_id,
                    credentials,
                    execution_id,
                    deposit_amount,
                    resumed=resumed,
                    recovery_deadline=recovery_deadline,
                )
            except WebhookProcessingUnavailableError:
                had_retryable_failure = True
                continue
            if result_status in (
                TriggerExecutionStatus.COMPLETED,
                TriggerExecutionStatus.FAILED,
            ):
                triggered += 1
        if had_retryable_failure:
            raise WebhookProcessingUnavailableError
        return triggered

    def _mark_execution_unknown(self, execution_id: str) -> None:
        try:
            with self._session_factory() as session:
                stored = session.get(PaymentTriggerExecution, execution_id)
                if (
                    stored is not None
                    and stored.status == TriggerExecutionStatus.RUNNING.value
                ):
                    stored.status = TriggerExecutionStatus.UNKNOWN.value
                    session.commit()
                    logger.warning("payment_trigger_executions_marked_unknown count=1")
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_storage_failed execution_id=%s", execution_id
            )
            raise WebhookProcessingUnavailableError from None

    def _mark_execution_attempted(self, execution_id: str) -> None:
        """Persist that a Monzo deposit request is starting for this execution."""
        try:
            with self._session_factory() as session:
                stored = session.get(PaymentTriggerExecution, execution_id)
                if stored is not None and stored.attempted_at is None:
                    stored.attempted_at = _utc_now()
                    session.commit()
        except SQLAlchemyError:
            logger.error(
                "payment_trigger_storage_failed execution_id=%s", execution_id
            )
            raise WebhookProcessingUnavailableError from None

    def _clear_execution_attempted(self, execution_id: str) -> None:
        """Reset attempted_at after a confirmed pre-execution auth/approval denial."""
        try:
            with self._session_factory() as session:
                stored = session.get(PaymentTriggerExecution, execution_id)
                if (
                    stored is not None
                    and stored.status == TriggerExecutionStatus.RUNNING.value
                    and stored.attempted_at is not None
                ):
                    stored.attempted_at = None
                    session.commit()
        except SQLAlchemyError:
            logger.warning(
                "payment_trigger_storage_failed execution_id=%s", execution_id
            )

    async def _execute_deposit(
        self,
        account_id: str,
        pot_id: str,
        credentials: _WebhookCredentials,
        execution_id: str,
        deposit_amount: int,
        *,
        resumed: bool = False,
        recovery_deadline: datetime | None = None,
    ) -> TriggerExecutionStatus:
        """Run a claimed deposit and record its outcome.

        An outcome Monzo may still change leaves the execution running and raises
        ``WebhookProcessingUnavailableError`` so redelivery or recovery resumes it.
        When ``resumed`` is True, a non-retryable rejection or elapsed recovery
        deadline records ``unknown`` rather than ``failed`` because an earlier
        ambiguous attempt may have moved money.
        """
        if recovery_deadline is not None and _utc_now() >= recovery_deadline:
            self._mark_execution_unknown(execution_id)
            return TriggerExecutionStatus.UNKNOWN
        self._mark_execution_attempted(execution_id)
        outcome, response = await self._deposit(
            account_id,
            pot_id,
            credentials,
            execution_id,
            deposit_amount,
            recovery_deadline=recovery_deadline,
        )
        if outcome in (_DepositOutcome.RETRY, _DepositOutcome.RETRY_UNATTEMPTED):
            if outcome is _DepositOutcome.RETRY_UNATTEMPTED and not resumed:
                self._clear_execution_attempted(execution_id)
            logger.warning(
                "payment_trigger_deposit_pending execution_id=%s", execution_id
            )
            raise WebhookProcessingUnavailableError

        succeeded = outcome is _DepositOutcome.COMPLETED
        if succeeded:
            status = TriggerExecutionStatus.COMPLETED
            executed_at: datetime | None = _utc_now()
        elif outcome is _DepositOutcome.EXPIRED or resumed:
            status = TriggerExecutionStatus.UNKNOWN
            executed_at = None
        else:
            status = TriggerExecutionStatus.FAILED
            executed_at = _utc_now()
        try:
            with self._session_factory() as session:
                stored = session.get(PaymentTriggerExecution, execution_id)
                if stored is not None:
                    stored.status = status.value
                    stored.executed_at = executed_at
                    session.commit()
        except SQLAlchemyError:
            # The execution stays running; a redelivery resumes it with the same
            # deduplication ID, so Monzo does not deposit twice.
            logger.error(
                "payment_trigger_storage_failed execution_id=%s", execution_id
            )
            raise WebhookProcessingUnavailableError from None

        if status is TriggerExecutionStatus.UNKNOWN:
            logger.warning("payment_trigger_executions_marked_unknown count=1")
            return status
        if succeeded:
            logger.info("payment_trigger_deposit_completed execution_id=%s", execution_id)
        await notify_payment_trigger_result(
            self._client,
            credentials.access_token,
            execution_id=execution_id,
            account_id=account_id,
            pot_id=pot_id,
            amount=deposit_amount,
            succeeded=succeeded,
            pot_name=pot_name(response) if succeeded and response is not None else None,
        )
        return status

    async def _deposit(
        self,
        account_id: str,
        pot_id: str,
        credentials: _WebhookCredentials,
        execution_id: str,
        deposit_amount: int,
        *,
        recovery_deadline: datetime | None = None,
    ) -> tuple[_DepositOutcome, httpx.Response | None]:
        renewed = False
        while True:
            if recovery_deadline is not None and _utc_now() >= recovery_deadline:
                return _DepositOutcome.EXPIRED, None
            try:
                # The execution ID is also Monzo's deduplication ID for the deposit.
                response = await self._client.deposit_into_pot(
                    credentials.access_token,
                    pot_id,
                    account_id,
                    deposit_amount,
                    execution_id,
                )
            except ValueError as exc:
                logger.error(
                    "payment_trigger_deposit_failed execution_id=%s exception_type=%s",
                    execution_id,
                    type(exc).__name__,
                )
                return _DepositOutcome.FAILED, None
            except httpx.RequestError as exc:
                # The deposit may have reached Monzo; retrying with the same
                # deduplication ID cannot deposit twice.
                logger.error(
                    "payment_trigger_deposit_failed execution_id=%s "
                    "reason=monzo_unreachable exception_type=%s",
                    execution_id,
                    type(exc).__name__,
                )
                return _DepositOutcome.RETRY, None
            if response.is_success:
                return _DepositOutcome.COMPLETED, response
            error_code, error_message = monzo_error_details(response)
            logger.warning(
                "payment_trigger_deposit_rejected execution_id=%s "
                "upstream_status=%d monzo_code=%r monzo_message=%r",
                execution_id,
                response.status_code,
                error_code,
                error_message,
            )
            if response.status_code == 401 and not renewed:
                renewed = True
                try:
                    if await self._renew_credentials(credentials):
                        continue
                except WebhookProcessingUnavailableError:
                    return _DepositOutcome.RETRY_UNATTEMPTED, None
                # A concurrent OAuth login may have superseded the stored grant
                # while this request held the user lock; keep the execution
                # running so redelivery or background recovery uses the new token.
                return _DepositOutcome.RETRY_UNATTEMPTED, response
            if response.status_code == 401 or is_monzo_approval_required(response):
                return _DepositOutcome.RETRY_UNATTEMPTED, response
            if response.status_code < 400 or is_transient_status(response.status_code):
                return _DepositOutcome.RETRY, response
            return _DepositOutcome.FAILED, response

    def _recheck_session(self, user_id: str, session_token: str | None) -> None:
        if (
            session_token is not None
            and decode_user_id(session_token, self._settings, self._session_factory)
            != user_id
        ):
            raise SessionAuthenticationError


def _mark_unresolved_executions_unknown(session, rule_ids: list[str]) -> None:
    """Record unresolved executions as unknown when their rule can no longer retry."""
    if not rule_ids:
        return
    session.execute(
        update(PaymentTriggerExecution)
        .where(
            PaymentTriggerExecution.rule_id.in_(rule_ids),
            PaymentTriggerExecution.status == TriggerExecutionStatus.RUNNING.value,
        )
        .values(status=TriggerExecutionStatus.UNKNOWN.value)
    )


def deactivate_user_payment_triggers(session, user_id: str) -> int:
    """Deactivate a user's active rules within the caller's transaction."""
    rules = session.scalars(
        select(PaymentTriggerRule).where(
            PaymentTriggerRule.user_id == user_id,
            PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
        )
    ).all()
    now = datetime.now(timezone.utc)
    for rule in rules:
        rule.status = TriggerRuleStatus.DEACTIVATED.value
        rule.updated_at = now
    _mark_unresolved_executions_unknown(session, [rule.rule_id for rule in rules])
    registration_ids = session.scalars(
        select(MonzoWebhookRegistration.webhook_registration_id).where(
            MonzoWebhookRegistration.user_id == user_id
        )
    ).all()
    if registration_ids:
        session.execute(
            delete(PendingWebhookVerification).where(
                PendingWebhookVerification.webhook_registration_id.in_(registration_ids)
            )
        )
    return len(rules)


def _delete_pending_verification_by_id(
    session_factory: SessionFactory, verification_id: str
) -> None:
    try:
        with session_factory() as session:
            session.execute(
                delete(PendingWebhookVerification).where(
                    PendingWebhookVerification.verification_id == verification_id
                )
            )
            session.commit()
    except SQLAlchemyError:
        logger.warning(
            "payment_trigger_storage_failed execution_id=%s", verification_id
        )


def recover_unresolved_payment_triggers(
    session_factory: SessionFactory,
    settings: Settings,
    *,
    client: MonzoClient | None = None,
    min_age: timedelta = EXECUTION_RECOVERY_MIN_AGE,
    recovery_window: timedelta = EXECUTION_RECOVERY_WINDOW,
) -> int:
    """Resume unresolved deposits and pending webhook verifications independently of Monzo retries.

    Runs periodically in the background so transient outages, pending Monzo SCA
    approval, timeouts, crashes, or storage commit failures after Monzo's
    5-attempt webhook limit still converge. Users run with bounded concurrency
    and each user acquires its execution lock per execution (failing fast on a
    transient error) so one user's backlog or timeout cannot block disconnects
    or other users' retries.
    """
    cutoff = _utc_now() - min_age
    try:
        with session_factory() as session:
            execution_users = session.scalars(
                select(PaymentTriggerRule.user_id)
                .join(
                    PaymentTriggerExecution,
                    PaymentTriggerExecution.rule_id == PaymentTriggerRule.rule_id,
                )
                .where(
                    PaymentTriggerExecution.status
                    == TriggerExecutionStatus.RUNNING.value,
                    PaymentTriggerExecution.created_at <= cutoff,
                )
                .distinct()
            ).all()
            verification_users = session.scalars(
                select(MonzoWebhookRegistration.user_id)
                .join(
                    PendingWebhookVerification,
                    PendingWebhookVerification.webhook_registration_id
                    == MonzoWebhookRegistration.webhook_registration_id,
                )
                .where(PendingWebhookVerification.created_at <= cutoff)
                .distinct()
            ).all()
            user_ids = list(dict.fromkeys([*verification_users, *execution_users]))
    except SQLAlchemyError as exc:
        logger.warning(
            "payment_trigger_recovery_failed exception_type=%s", type(exc).__name__
        )
        return 0

    if not user_ids:
        return 0

    async def _run_all() -> int:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_RECOVERY_USERS)
        async with monzo_client_scope(client) as scoped_client:

            async def _run_one(user_id: str) -> int:
                async with semaphore:
                    try:
                        return await _recover_user_payment_triggers(
                            user_id,
                            session_factory,
                            settings,
                            cutoff=cutoff,
                            recovery_window=recovery_window,
                            client=scoped_client,
                        )
                    except Exception as exc:
                        logger.warning(
                            "payment_trigger_recovery_failed exception_type=%s",
                            type(exc).__name__,
                        )
                        return 0

            counts = await asyncio.gather(*(_run_one(uid) for uid in user_ids))
            return sum(counts)

    return asyncio.run(_run_all())


def _defer_pending_verification(
    session_factory: SessionFactory, verification_id: str
) -> None:
    """Back off a failing verification so later recovery passes can advance other work."""
    try:
        with session_factory() as session:
            verification = session.get(PendingWebhookVerification, verification_id)
            if verification is None:
                return
            verification.retry_count += 1
            verification.next_retry_at = _next_recovery_retry_at(
                verification.retry_count, _utc_now()
            )
            session.commit()
    except SQLAlchemyError:
        logger.warning(
            "payment_trigger_storage_failed execution_id=%s", verification_id
        )


def _defer_execution_retry(session_factory: SessionFactory, execution_id: str) -> None:
    """Back off a failing execution so later recovery passes can advance other work."""
    try:
        with session_factory() as session:
            execution = session.get(PaymentTriggerExecution, execution_id)
            if (
                execution is None
                or execution.status != TriggerExecutionStatus.RUNNING.value
            ):
                return
            execution.retry_count += 1
            execution.next_retry_at = _next_recovery_retry_at(
                execution.retry_count, _utc_now()
            )
            session.commit()
    except SQLAlchemyError:
        logger.warning("payment_trigger_storage_failed execution_id=%s", execution_id)


def _claim_verified_payment_for_recovery(
    session_factory: SessionFactory,
    registration: MonzoWebhookRegistration,
    transaction: MonzoTransaction,
    *,
    verification_id: str,
    verification_deadline: datetime,
    recovery_window: timedelta,
) -> list[tuple[str, datetime]]:
    """Atomically claim matching executions and clear the pending verification row.

    Must be called while holding ``user_execution_lock(registration.user_id)``.
    Returns ``(execution_id, recovery_deadline)`` tuples for all running
    executions to be attempted in Phase B under per-execution locking and pass caps.
    """
    now = _utc_now()
    claimed_items: list[tuple[str, datetime]] = []
    marked_unknown = 0
    with session_factory() as session:
        verification = session.get(PendingWebhookVerification, verification_id)
        if verification is None:
            return []
        credential = session.get(MonzoCredential, registration.user_id)
        current = session.get(
            MonzoWebhookRegistration, registration.webhook_registration_id
        )
        registration_active = (
            credential is not None
            and credential.connection_status == ConnectionStatus.CONNECTED
            and current is not None
            and current.status == WebhookRegistrationStatus.ACTIVE
            and current.user_id == registration.user_id
            and current.account_id == registration.account_id
            and hmac.compare_digest(current.token_hash, registration.token_hash)
        )
        if now >= verification_deadline or not registration_active:
            session.delete(verification)
            session.commit()
            return []

        rules = session.scalars(
            select(PaymentTriggerRule)
            .where(
                PaymentTriggerRule.user_id == registration.user_id,
                PaymentTriggerRule.account_id == registration.account_id,
                PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
            )
            .order_by(
                PaymentTriggerRule.created_at.asc(),
                PaymentTriggerRule.rule_id.asc(),
            )
        ).all()
        if not rules:
            session.delete(verification)
            session.commit()
            return []

        existing_by_rule = {
            execution.rule_id: execution
            for execution in session.scalars(
                select(PaymentTriggerExecution).where(
                    PaymentTriggerExecution.monzo_transaction_id == transaction.id,
                    PaymentTriggerExecution.rule_id.in_(
                        [rule.rule_id for rule in rules]
                    ),
                )
            )
        }
        for rule in rules:
            existing = existing_by_rule.get(rule.rule_id)
            if existing is not None:
                if existing.status != TriggerExecutionStatus.RUNNING.value:
                    logger.info(
                        "payment_trigger_duplicate_ignored rule_id=%s", rule.rule_id
                    )
                    continue
                exec_deadline = as_utc(existing.created_at) + recovery_window
                if now >= exec_deadline:
                    existing.status = TriggerExecutionStatus.UNKNOWN.value
                    marked_unknown += 1
                    continue
                if existing.next_retry_at is None or as_utc(existing.next_retry_at) <= now:
                    claimed_items.append((existing.execution_id, exec_deadline))
                continue

            if not rule_applies_to_transaction(
                rule.created_at, transaction
            ) or not rule_matches_payment(rule, transaction):
                continue
            deposit_amount = calculate_deposit_amount(
                rule.amount_type, rule.amount, rule.percentage, transaction.amount
            )
            if deposit_amount < 1:
                continue
            execution = PaymentTriggerExecution(
                rule_id=rule.rule_id,
                monzo_transaction_id=transaction.id,
                incoming_amount=transaction.amount,
                deposit_amount=deposit_amount,
                status=TriggerExecutionStatus.RUNNING.value,
                created_at=now,
                attempted_at=None,
                executed_at=None,
            )
            session.add(execution)
            session.flush()
            claimed_items.append((execution.execution_id, now + recovery_window))

        session.delete(verification)
        session.commit()
    if marked_unknown:
        logger.warning(
            "payment_trigger_executions_marked_unknown count=%d", marked_unknown
        )
    return claimed_items


async def _recover_user_payment_triggers(
    user_id: str,
    session_factory: SessionFactory,
    settings: Settings,
    *,
    cutoff: datetime,
    recovery_window: timedelta,
    client: MonzoClient | None = None,
) -> int:
    pending_verifications: list[tuple[str, str, str, datetime]] = []
    resumable_executions: list[tuple[str, datetime]] = []
    seen_execution_ids: set[str] = set()

    async with hold_lock(user_execution_lock(user_id)):
        with session_factory() as session:
            credential = session.get(MonzoCredential, user_id)
            connected = (
                credential is not None
                and credential.connection_status == ConnectionStatus.CONNECTED
            )
            active_accounts = set(
                session.scalars(
                    select(PaymentTriggerRule.account_id).where(
                        PaymentTriggerRule.user_id == user_id,
                        PaymentTriggerRule.status == TriggerRuleStatus.ACTIVE,
                    )
                ).all()
            )
            now = _utc_now()

            verification_rows = session.execute(
                select(PendingWebhookVerification, MonzoWebhookRegistration)
                .join(
                    MonzoWebhookRegistration,
                    PendingWebhookVerification.webhook_registration_id
                    == MonzoWebhookRegistration.webhook_registration_id,
                )
                .where(
                    MonzoWebhookRegistration.user_id == user_id,
                    PendingWebhookVerification.created_at <= cutoff,
                )
                .order_by(
                    func.coalesce(
                        PendingWebhookVerification.next_retry_at,
                        PendingWebhookVerification.created_at,
                    ).asc(),
                    PendingWebhookVerification.created_at.asc(),
                    PendingWebhookVerification.verification_id.asc(),
                )
            ).all()
            deleted_verifications = 0
            for verification, registration in verification_rows:
                recovery_deadline = as_utc(verification.created_at) + recovery_window
                if (
                    not connected
                    or registration.status != WebhookRegistrationStatus.ACTIVE
                    or registration.account_id not in active_accounts
                    or now >= recovery_deadline
                ):
                    session.delete(verification)
                    deleted_verifications += 1
                elif (
                    (
                        verification.next_retry_at is None
                        or as_utc(verification.next_retry_at) <= now
                    )
                    and len(pending_verifications)
                    < MAX_RECOVERED_VERIFICATIONS_PER_USER_PER_PASS
                ):
                    pending_verifications.append(
                        (
                            verification.verification_id,
                            verification.webhook_registration_id,
                            verification.monzo_transaction_id,
                            recovery_deadline,
                        )
                    )

            execution_rows = session.execute(
                select(PaymentTriggerExecution, PaymentTriggerRule)
                .join(
                    PaymentTriggerRule,
                    PaymentTriggerExecution.rule_id == PaymentTriggerRule.rule_id,
                )
                .where(
                    PaymentTriggerRule.user_id == user_id,
                    PaymentTriggerExecution.status
                    == TriggerExecutionStatus.RUNNING.value,
                    PaymentTriggerExecution.created_at <= cutoff,
                )
                .order_by(
                    func.coalesce(
                        PaymentTriggerExecution.next_retry_at,
                        PaymentTriggerExecution.created_at,
                    ).asc(),
                    PaymentTriggerExecution.created_at.asc(),
                    PaymentTriggerExecution.execution_id.asc(),
                )
            ).all()
            marked_unknown = 0
            for execution, rule in execution_rows:
                recovery_deadline = as_utc(execution.created_at) + recovery_window
                if (
                    not connected
                    or rule.status != TriggerRuleStatus.ACTIVE
                    or now >= recovery_deadline
                ):
                    execution.status = TriggerExecutionStatus.UNKNOWN.value
                    marked_unknown += 1
                elif (
                    (
                        execution.next_retry_at is None
                        or as_utc(execution.next_retry_at) <= now
                    )
                    and len(resumable_executions)
                    < MAX_RECOVERED_EXECUTIONS_PER_USER_PER_PASS
                ):
                    resumable_executions.append(
                        (execution.execution_id, recovery_deadline)
                    )
                    seen_execution_ids.add(execution.execution_id)

            if marked_unknown or deleted_verifications:
                session.commit()
            if marked_unknown:
                logger.warning(
                    "payment_trigger_executions_marked_unknown count=%d", marked_unknown
                )

    if not pending_verifications and not resumable_executions:
        return 0

    recovered = 0
    async with monzo_client_scope(client) as scoped_client:
        service = PaymentTriggerService(scoped_client, session_factory, settings)

        for (
            verification_id,
            registration_id,
            transaction_id,
            recovery_deadline,
        ) in pending_verifications:
            if _utc_now() >= recovery_deadline:
                _delete_pending_verification_by_id(session_factory, verification_id)
                continue
            with session_factory() as session:
                registration = session.get(MonzoWebhookRegistration, registration_id)
            if (
                registration is None
                or registration.status != WebhookRegistrationStatus.ACTIVE
                or not service._has_active_rules(registration)
            ):
                _delete_pending_verification_by_id(session_factory, verification_id)
                continue
            try:
                verified = await service._verified_transaction(
                    registration, transaction_id
                )
            except WebhookProcessingUnavailableError:
                # Back off this verification and stop further lookups in this pass,
                # while continuing to Phase B so running deposits are not starved.
                _defer_pending_verification(session_factory, verification_id)
                break
            if verified is None:
                _delete_pending_verification_by_id(session_factory, verification_id)
                continue
            _, transaction = verified
            try:
                async with hold_lock(user_execution_lock(user_id)):
                    claimed_items = _claim_verified_payment_for_recovery(
                        session_factory,
                        registration,
                        transaction,
                        verification_id=verification_id,
                        verification_deadline=recovery_deadline,
                        recovery_window=recovery_window,
                    )
            except SQLAlchemyError:
                logger.warning(
                    "payment_trigger_storage_failed execution_id=%s",
                    verification_id,
                )
                _defer_pending_verification(session_factory, verification_id)
                break
            for execution_id, exec_deadline in claimed_items:
                if (
                    execution_id not in seen_execution_ids
                    and len(resumable_executions)
                    < MAX_RECOVERED_EXECUTIONS_PER_USER_PER_PASS
                ):
                    seen_execution_ids.add(execution_id)
                    resumable_executions.append((execution_id, exec_deadline))

        if not resumable_executions:
            return recovered

        try:
            access_token = await resolve_monzo_access_token(
                user_id, session_factory, settings, client=scoped_client
            )
        except (MonzoConnectionError, *_TRANSIENT_CREDENTIAL_ERRORS) as exc:
            logger.warning(
                "payment_trigger_recovery_deferred reason=credentials_unavailable "
                "exception_type=%s",
                type(exc).__name__,
            )
            return recovered

        credentials = _WebhookCredentials(user_id=user_id, access_token=access_token)
        for execution_id, recovery_deadline in resumable_executions:
            async with hold_lock(user_execution_lock(user_id)):
                with session_factory() as session:
                    credential = session.get(MonzoCredential, user_id)
                    connected = (
                        credential is not None
                        and credential.connection_status == ConnectionStatus.CONNECTED
                    )
                    execution = session.get(PaymentTriggerExecution, execution_id)
                    if (
                        execution is None
                        or execution.status != TriggerExecutionStatus.RUNNING.value
                    ):
                        continue
                    rule = session.get(PaymentTriggerRule, execution.rule_id)
                    if (
                        not connected
                        or rule is None
                        or rule.status != TriggerRuleStatus.ACTIVE
                        or _utc_now() >= recovery_deadline
                    ):
                        execution.status = TriggerExecutionStatus.UNKNOWN.value
                        session.commit()
                        logger.warning(
                            "payment_trigger_executions_marked_unknown count=1"
                        )
                        continue
                    account_id = rule.account_id
                    pot_id = rule.pot_id
                    deposit_amount = execution.deposit_amount
                    resumed = execution.attempted_at is not None
                logger.info(
                    "payment_trigger_execution_recovery_started execution_id=%s",
                    execution_id,
                )
                try:
                    result_status = await service._execute_deposit(
                        account_id,
                        pot_id,
                        credentials,
                        execution_id,
                        deposit_amount,
                        resumed=resumed,
                        recovery_deadline=recovery_deadline,
                    )
                except WebhookProcessingUnavailableError:
                    _defer_execution_retry(session_factory, execution_id)
                    return recovered
                if result_status is TriggerExecutionStatus.COMPLETED:
                    recovered += 1
    return recovered


def _ignored(reason: str) -> WebhookProcessResult:
    # Reasons are fixed constants, so they stay in the template for telemetry.
    logger.info(f"payment_trigger_webhook_ignored reason={reason}")
    return WebhookProcessResult(status="ignored")


def _rule_details(rule: PaymentTriggerRule) -> PaymentTriggerRuleDetails:
    return PaymentTriggerRuleDetails(
        rule_id=rule.rule_id,
        account_id=rule.account_id,
        pot_id=rule.pot_id,
        amount_type=TriggerAmountType(rule.amount_type),
        amount=rule.amount,
        percentage=rule.percentage,
        match_text=rule.match_text,
        min_payment_amount=rule.min_payment_amount,
        status=TriggerRuleStatus(rule.status),
        created_at=as_utc(rule.created_at).astimezone(UK_TIMEZONE),
        updated_at=as_utc(rule.updated_at).astimezone(UK_TIMEZONE),
    )


def _execution_details(
    execution: PaymentTriggerExecution, rule: PaymentTriggerRule
) -> PaymentTriggerExecutionDetails:
    return PaymentTriggerExecutionDetails(
        execution_id=execution.execution_id,
        rule_id=execution.rule_id,
        account_id=rule.account_id,
        pot_id=rule.pot_id,
        monzo_transaction_id=execution.monzo_transaction_id,
        incoming_amount=execution.incoming_amount,
        deposit_amount=execution.deposit_amount,
        status=TriggerExecutionStatus(execution.status),
        created_at=as_utc(execution.created_at).astimezone(UK_TIMEZONE),
        executed_at=(
            as_utc(execution.executed_at).astimezone(UK_TIMEZONE)
            if execution.executed_at is not None
            else None
        ),
    )
