"""Transfer commands and results independent of API schemas and ORM models."""

import calendar
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.time import UK_TIMEZONE

RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
MAX_MONTH_END_OFFSET = 3


class TransferInterval(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class TransferType(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAW = "withdraw"


class TransferStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class InvalidScheduleError(ValueError):
    """The requested schedule cannot be registered."""


class ScheduleNotFoundError(LookupError):
    """The requested setup does not exist for the authenticated user."""


class NoPendingTransferError(LookupError):
    """The setup is inactive or has no pending occurrence to skip or edit."""


class ScheduleQuotaExceededError(ValueError):
    """The user has reached the active schedule limit."""


@dataclass(frozen=True)
class ScheduleTransferCommand:
    scheduled_for: datetime
    interval: TransferInterval
    transfer_type: TransferType
    amount: int
    pot_id: str
    account_id: str
    month_end_offset: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "scheduled_for", validate_uk_datetime(self.scheduled_for)
        )
        object.__setattr__(self, "interval", TransferInterval(self.interval))
        object.__setattr__(self, "transfer_type", TransferType(self.transfer_type))
        _validate_amount(self.amount)
        for resource_id in (self.pot_id, self.account_id):
            if (
                not isinstance(resource_id, str)
                or RESOURCE_ID_PATTERN.fullmatch(resource_id) is None
            ):
                raise InvalidScheduleError("Invalid Monzo resource identifier")
        if self.month_end_offset is not None:
            validate_month_end_offset(
                self.month_end_offset, self.interval, self.scheduled_for
            )


@dataclass(frozen=True)
class UpdateScheduleCommand:
    scheduled_for: datetime | None = None
    amount: int | None = None
    # month_end_offset is applied only when change_month_end_offset is true;
    # None then switches the schedule to the same date each month.
    month_end_offset: int | None = None
    change_month_end_offset: bool = False

    def __post_init__(self) -> None:
        if (
            self.scheduled_for is None
            and self.amount is None
            and not self.change_month_end_offset
        ):
            raise InvalidScheduleError(
                "Provide datetime, amount, or month_end_offset to update"
            )
        if self.scheduled_for is not None:
            object.__setattr__(
                self, "scheduled_for", validate_uk_datetime(self.scheduled_for)
            )
        if self.amount is not None:
            _validate_amount(self.amount)
        if self.month_end_offset is not None:
            if not self.change_month_end_offset:
                raise InvalidScheduleError(
                    "month_end_offset requires change_month_end_offset"
                )
            _validate_month_end_offset_range(self.month_end_offset)


def _validate_amount(amount: int) -> None:
    if type(amount) is not int or not 0 < amount <= 2**63 - 1:
        raise InvalidScheduleError("amount must be a positive signed 64-bit integer")


def validate_month_end_offset(
    offset: int, interval: TransferInterval, scheduled_for: datetime
) -> None:
    _validate_month_end_offset_range(offset)
    if interval != TransferInterval.MONTHLY:
        raise InvalidScheduleError("month_end_offset requires a monthly interval")
    scheduled_date = scheduled_for.date()
    days_in_month = calendar.monthrange(scheduled_date.year, scheduled_date.month)[1]
    if days_in_month - scheduled_date.day != offset:
        raise InvalidScheduleError(
            "datetime must fall on the day selected by month_end_offset"
        )


def _validate_month_end_offset_range(offset: int) -> None:
    if type(offset) is not int or not 0 <= offset <= MAX_MONTH_END_OFFSET:
        raise InvalidScheduleError(
            f"month_end_offset must be between 0 and {MAX_MONTH_END_OFFSET}"
        )


def validate_uk_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidScheduleError("datetime must include the UK UTC offset")
    uk_value = value.astimezone(UK_TIMEZONE)
    if value.replace(tzinfo=None) != uk_value.replace(tzinfo=None):
        raise InvalidScheduleError("datetime must represent local UK time")
    if value.second != 0 or value.microsecond != 0:
        raise InvalidScheduleError("datetime must be aligned to a whole minute")
    return uk_value


@dataclass(frozen=True)
class TransferExecution:
    setup_id: str
    user_id: str
    transfer_type: str
    amount: int
    pot_id: str
    account_id: str


@dataclass(frozen=True)
class ScheduledTransferDetails:
    setup_id: str
    transfer_id: str
    scheduled_for: datetime
    created_at: datetime
    interval: TransferInterval
    transfer_type: TransferType
    amount: int
    setup_status: str
    status: str
    executed_at: datetime | None
    month_end_offset: int | None = None


@dataclass(frozen=True)
class ScheduledTransfersPage:
    items: list[ScheduledTransferDetails]
    total: int
    limit: int
    offset: int
