"""Payment-trigger commands, results, and matching rules independent of HTTP and storage."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from app.domain.monzo import MonzoTransaction, MonzoTransactionNotice
from app.domain.time import as_utc
from app.domain.transfers import RESOURCE_ID_PATTERN

MAX_SIGNED_64_BIT = 2**63 - 1
MAX_MATCH_TEXT_LENGTH = 255
# Schemes Monzo uses for money sent by someone else. Anything else, including
# card refunds, interest, loans, top-ups, pot transfers, and unknown or missing
# schemes, is not treated as an incoming payment.
SUPPORTED_INCOMING_PAYMENT_SCHEMES = frozenset(
    {
        "payport_faster_payments",
        "faster_payments",
        "bacs",
        "p2p_payment",
        "chaps",
        "sepa",
        "fps",
    }
)
# Pot deposits are made in the account's minor units, which must be pence.
SUPPORTED_PAYMENT_CURRENCY = "GBP"


class TriggerAmountType(StrEnum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class TriggerRuleStatus(StrEnum):
    ACTIVE = "active"
    DEACTIVATED = "deactivated"


class WebhookRegistrationStatus(StrEnum):
    ACTIVE = "active"
    # Removal requested but not yet confirmed by Monzo; events are rejected.
    DELETE_PENDING = "delete_pending"


class TriggerExecutionStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class InvalidPaymentTriggerError(ValueError):
    """The requested payment trigger is invalid."""


class PaymentTriggerNotFoundError(LookupError):
    """The rule does not exist for the authenticated user."""


class PaymentTriggerInactiveError(LookupError):
    """The rule is deactivated and can no longer be edited."""


class PaymentTriggerQuotaExceededError(ValueError):
    """The user has reached a payment-trigger limit."""


class WebhookAuthenticationError(Exception):
    """The webhook token is missing or does not match a registration."""


class WebhookAccountMismatchError(Exception):
    """The event belongs to a different account than the webhook registration."""


class WebhookProcessingUnavailableError(Exception):
    """A transient storage or provider failure prevented processing; retry later."""


class TriggerRuleCriteria(Protocol):
    @property
    def match_text(self) -> str | None: ...

    @property
    def min_payment_amount(self) -> int | None: ...


@dataclass(frozen=True)
class CreatePaymentTriggerCommand:
    account_id: str
    pot_id: str
    amount_type: TriggerAmountType
    amount: int | None = None
    percentage: int | None = None
    match_text: str | None = None
    min_payment_amount: int | None = None

    def __post_init__(self) -> None:
        for resource_id in (self.account_id, self.pot_id):
            _validate_resource_id(resource_id)
        object.__setattr__(self, "amount_type", _amount_type(self.amount_type))
        validate_deposit_rule(self.amount_type, self.amount, self.percentage)
        object.__setattr__(self, "match_text", normalize_match_text(self.match_text))
        if self.min_payment_amount is not None:
            _validate_positive_amount(self.min_payment_amount, "min_payment_amount")


@dataclass(frozen=True)
class UpdatePaymentTriggerCommand:
    """Changes to an active rule.

    Without ``amount_type``, ``amount`` or ``percentage`` must match the rule's
    current type. ``match_text`` and ``min_payment_amount`` apply only when
    their ``change_*`` flag is set; ``None`` then clears the criterion.
    """

    amount_type: TriggerAmountType | None = None
    amount: int | None = None
    percentage: int | None = None
    match_text: str | None = None
    change_match_text: bool = False
    min_payment_amount: int | None = None
    change_min_payment_amount: bool = False

    def __post_init__(self) -> None:
        if (
            self.amount_type is None
            and self.amount is None
            and self.percentage is None
            and not self.change_match_text
            and not self.change_min_payment_amount
        ):
            raise InvalidPaymentTriggerError(
                "Provide amount_type, amount, percentage, match_text, or "
                "min_payment_amount to update"
            )
        if self.amount_type is not None:
            object.__setattr__(self, "amount_type", _amount_type(self.amount_type))
            validate_deposit_rule(self.amount_type, self.amount, self.percentage)
        else:
            if self.amount is not None and self.percentage is not None:
                raise InvalidPaymentTriggerError(
                    "Provide either amount or percentage, not both"
                )
            if self.amount is not None:
                _validate_positive_amount(self.amount, "amount")
            if self.percentage is not None:
                _validate_percentage(self.percentage)
        if self.match_text is not None and not self.change_match_text:
            raise InvalidPaymentTriggerError("match_text requires change_match_text")
        if self.min_payment_amount is not None and not self.change_min_payment_amount:
            raise InvalidPaymentTriggerError(
                "min_payment_amount requires change_min_payment_amount"
            )
        object.__setattr__(self, "match_text", normalize_match_text(self.match_text))
        if self.min_payment_amount is not None:
            _validate_positive_amount(self.min_payment_amount, "min_payment_amount")


@dataclass(frozen=True)
class PaymentTriggerRuleDetails:
    rule_id: str
    account_id: str
    pot_id: str
    amount_type: TriggerAmountType
    amount: int | None
    percentage: int | None
    match_text: str | None
    min_payment_amount: int | None
    status: TriggerRuleStatus
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PaymentTriggerRulesPage:
    items: list[PaymentTriggerRuleDetails]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class PaymentTriggerExecutionDetails:
    execution_id: str
    rule_id: str
    account_id: str
    pot_id: str
    monzo_transaction_id: str
    incoming_amount: int
    deposit_amount: int
    status: TriggerExecutionStatus
    created_at: datetime
    executed_at: datetime | None


@dataclass(frozen=True)
class PaymentTriggerExecutionsPage:
    items: list[PaymentTriggerExecutionDetails]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class WebhookProcessResult:
    status: Literal["processed", "ignored"]
    # Deposits resolved by this delivery, whether they completed or failed.
    triggered: int = 0


def validate_deposit_rule(
    amount_type: TriggerAmountType, amount: int | None, percentage: int | None
) -> None:
    if amount_type == TriggerAmountType.FIXED:
        if percentage is not None:
            raise InvalidPaymentTriggerError("fixed rules do not accept percentage")
        if amount is None:
            raise InvalidPaymentTriggerError("fixed rules require amount")
        _validate_positive_amount(amount, "amount")
    else:
        if amount is not None:
            raise InvalidPaymentTriggerError("percentage rules do not accept amount")
        if percentage is None:
            raise InvalidPaymentTriggerError("percentage rules require percentage")
        _validate_percentage(percentage)


def normalize_match_text(value: str | None) -> str | None:
    """Trim match text; blank text is rejected rather than matching everything."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidPaymentTriggerError("match_text must be text")
    value = value.strip()
    if not value:
        raise InvalidPaymentTriggerError("match_text must not be blank")
    if len(value) > MAX_MATCH_TEXT_LENGTH:
        raise InvalidPaymentTriggerError(
            f"match_text must be at most {MAX_MATCH_TEXT_LENGTH} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InvalidPaymentTriggerError("match_text must not contain control characters")
    return value


def _is_pot_transfer(scheme: str, metadata: Mapping[str, object]) -> bool:
    return scheme.endswith("_pot") or any(
        key in metadata for key in ("pot_id", "pot_account_id")
    )


def is_incoming_payment(transaction: MonzoTransaction) -> bool:
    """Return whether a transaction is a supported payment received from someone else."""
    scheme = transaction.scheme.casefold()
    return (
        transaction.amount > 0
        and not transaction.is_load
        and not transaction.decline_reason
        and transaction.currency.upper() == SUPPORTED_PAYMENT_CURRENCY
        and scheme in SUPPORTED_INCOMING_PAYMENT_SCHEMES
        and not _is_pot_transfer(scheme, transaction.metadata)
    )


def may_be_incoming_payment(notice: MonzoTransactionNotice) -> bool:
    """Return False only when a webhook summary clearly cannot be an incoming payment.

    Omitted fields are left for the authoritative transaction to decide.
    """
    scheme = (notice.scheme or "").casefold()
    return not (
        (notice.amount is not None and notice.amount <= 0)
        or notice.is_load
        or notice.decline_reason
        or (
            notice.currency is not None
            and notice.currency.upper() != SUPPORTED_PAYMENT_CURRENCY
        )
        or (scheme and scheme not in SUPPORTED_INCOMING_PAYMENT_SCHEMES)
        or _is_pot_transfer(scheme, notice.metadata)
    )


def rule_applies_to_transaction(
    rule_created_at: datetime, transaction: MonzoTransaction
) -> bool:
    """A rule never acts on a transaction Monzo created before the rule existed."""
    return transaction.created >= as_utc(rule_created_at)


def rule_matches_payment(
    rule: TriggerRuleCriteria, transaction: MonzoTransaction
) -> bool:
    if (
        rule.min_payment_amount is not None
        and transaction.amount < rule.min_payment_amount
    ):
        return False
    if rule.match_text is None:
        return True
    needle = rule.match_text.casefold()
    counterparty = (
        transaction.counterparty.name if transaction.counterparty is not None else None
    )
    return any(
        needle in text.casefold()
        for text in (counterparty, transaction.description, transaction.notes)
        if text
    )


def calculate_deposit_amount(
    amount_type: TriggerAmountType | str,
    amount: int | None,
    percentage: int | None,
    incoming_amount: int,
) -> int:
    """Return the deposit in minor units; percentages round down to whole pence."""
    if _amount_type(amount_type) == TriggerAmountType.FIXED:
        if amount is None:
            raise InvalidPaymentTriggerError("fixed rules require amount")
        return amount
    if percentage is None:
        raise InvalidPaymentTriggerError("percentage rules require percentage")
    return incoming_amount * percentage // 100


def _amount_type(value: TriggerAmountType | str) -> TriggerAmountType:
    try:
        return TriggerAmountType(value)
    except ValueError:
        raise InvalidPaymentTriggerError(
            "amount_type must be fixed or percentage"
        ) from None


def _validate_resource_id(value: str) -> None:
    if not isinstance(value, str) or RESOURCE_ID_PATTERN.fullmatch(value) is None:
        raise InvalidPaymentTriggerError("Invalid Monzo resource identifier")


def _validate_positive_amount(value: int, name: str) -> None:
    if type(value) is not int or not 0 < value <= MAX_SIGNED_64_BIT:
        raise InvalidPaymentTriggerError(
            f"{name} must be a positive signed 64-bit integer"
        )


def _validate_percentage(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 100:
        raise InvalidPaymentTriggerError("percentage must be an integer from 1 to 100")
