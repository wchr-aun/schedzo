from datetime import datetime as DateTime

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.domain.transfers import (
    MAX_MONTH_END_OFFSET,
    ScheduleTransferCommand,
    TransferInterval,
    TransferType,
    UpdateScheduleCommand,
    validate_uk_datetime,
)


class ScheduleTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    datetime: DateTime
    interval: TransferInterval
    type: TransferType
    amount: int = Field(strict=True, gt=0, le=2**63 - 1)
    pot_id: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_-]+$")
    account_id: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_-]+$")
    month_end_offset: int | None = Field(
        default=None,
        strict=True,
        ge=0,
        le=MAX_MONTH_END_OFFSET,
        description=(
            "Monthly only. Repeat on the Nth day before the month's last day: "
            "0 is the last day, 1 the second last, up to 3. `datetime` must "
            "fall on that day. Omit to repeat on the same date each month, "
            "using the last day of shorter months."
        ),
    )

    @field_validator("datetime")
    @classmethod
    def validate_uk_datetime(cls, value: DateTime) -> DateTime:
        return validate_uk_datetime(value)

    def to_command(self) -> ScheduleTransferCommand:
        return ScheduleTransferCommand(
            scheduled_for=self.datetime,
            interval=self.interval,
            transfer_type=self.type,
            amount=self.amount,
            pot_id=self.pot_id,
            account_id=self.account_id,
            month_end_offset=self.month_end_offset,
        )


class UpdateScheduledTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    datetime: DateTime | None = Field(
        default=None,
        description=(
            "New future UK local datetime. Replaces the pending occurrence and "
            "sets the time and day used by later occurrences. Monthly "
            "month-end schedules must keep the same `month_end_offset` day."
        ),
    )
    amount: int | None = Field(default=None, strict=True, gt=0, le=2**63 - 1)

    @field_validator("datetime")
    @classmethod
    def validate_uk_datetime(cls, value: DateTime | None) -> DateTime | None:
        return None if value is None else validate_uk_datetime(value)

    @model_validator(mode="after")
    def require_change(self) -> "UpdateScheduledTransferRequest":
        if self.datetime is None and self.amount is None:
            raise ValueError("Provide datetime or amount to update")
        return self

    def to_command(self) -> UpdateScheduleCommand:
        return UpdateScheduleCommand(scheduled_for=self.datetime, amount=self.amount)


class ScheduledTransferResponse(BaseModel):
    setup_id: str
    transfer_id: str
    scheduled_for: DateTime
    created_at: DateTime
    interval: TransferInterval
    type: TransferType
    amount: int
    setup_status: str
    status: str
    executed_at: DateTime | None
    month_end_offset: int | None


class ScheduledTransfersPageResponse(BaseModel):
    items: list[ScheduledTransferResponse]
    total: int
    limit: int
    offset: int
