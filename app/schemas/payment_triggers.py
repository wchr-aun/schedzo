from datetime import datetime as DateTime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.payment_triggers import (
    MAX_MATCH_TEXT_LENGTH,
    MAX_SIGNED_64_BIT,
    CreatePaymentTriggerCommand,
    TriggerAmountType,
    TriggerExecutionStatus,
    TriggerRuleStatus,
    UpdatePaymentTriggerCommand,
)

RESOURCE_ID_PATTERN = r"^[A-Za-z0-9_-]+$"
MATCH_TEXT_DESCRIPTION = (
    "Case-insensitive text that must appear in the sender's name or the payment "
    "reference. Surrounding whitespace is removed; blank text is rejected."
)
MIN_PAYMENT_DESCRIPTION = (
    "Only payments of at least this many minor units (pence) trigger the rule."
)


class CreatePaymentTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    pot_id: str = Field(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    amount_type: TriggerAmountType = Field(
        description=(
            "`fixed` deposits `amount`; `percentage` deposits that percentage of "
            "the incoming payment, rounded down to whole pence."
        )
    )
    amount: int | None = Field(
        default=None, strict=True, gt=0, le=MAX_SIGNED_64_BIT
    )
    percentage: int | None = Field(default=None, strict=True, ge=1, le=100)
    match_text: str | None = Field(
        default=None,
        max_length=MAX_MATCH_TEXT_LENGTH,
        description=MATCH_TEXT_DESCRIPTION,
    )
    min_payment_amount: int | None = Field(
        default=None,
        strict=True,
        gt=0,
        le=MAX_SIGNED_64_BIT,
        description=MIN_PAYMENT_DESCRIPTION,
    )

    def to_command(self) -> CreatePaymentTriggerCommand:
        return CreatePaymentTriggerCommand(
            account_id=self.account_id,
            pot_id=self.pot_id,
            amount_type=self.amount_type,
            amount=self.amount,
            percentage=self.percentage,
            match_text=self.match_text,
            min_payment_amount=self.min_payment_amount,
        )


class UpdatePaymentTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_type: TriggerAmountType | None = Field(
        default=None,
        description=(
            "Switch the deposit type; send `amount` for `fixed` or `percentage` "
            "for `percentage`. Omit to keep the current type."
        ),
    )
    amount: int | None = Field(
        default=None, strict=True, gt=0, le=MAX_SIGNED_64_BIT
    )
    percentage: int | None = Field(default=None, strict=True, ge=1, le=100)
    match_text: str | None = Field(
        default=None,
        max_length=MAX_MATCH_TEXT_LENGTH,
        description=f"{MATCH_TEXT_DESCRIPTION} Omit to keep; `null` clears it.",
    )
    min_payment_amount: int | None = Field(
        default=None,
        strict=True,
        gt=0,
        le=MAX_SIGNED_64_BIT,
        description=f"{MIN_PAYMENT_DESCRIPTION} Omit to keep; `null` clears it.",
    )

    @model_validator(mode="after")
    def require_change(self) -> "UpdatePaymentTriggerRequest":
        if not self.model_fields_set:
            raise ValueError(
                "Provide amount_type, amount, percentage, match_text, or "
                "min_payment_amount to update"
            )
        for name in ("amount_type", "amount", "percentage"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self

    def to_command(self) -> UpdatePaymentTriggerCommand:
        return UpdatePaymentTriggerCommand(
            amount_type=self.amount_type,
            amount=self.amount,
            percentage=self.percentage,
            match_text=self.match_text,
            change_match_text="match_text" in self.model_fields_set,
            min_payment_amount=self.min_payment_amount,
            change_min_payment_amount="min_payment_amount" in self.model_fields_set,
        )


class PaymentTriggerRuleResponse(BaseModel):
    rule_id: str
    account_id: str
    pot_id: str
    amount_type: TriggerAmountType
    amount: int | None
    percentage: int | None
    match_text: str | None
    min_payment_amount: int | None
    status: TriggerRuleStatus
    created_at: DateTime
    updated_at: DateTime


class PaymentTriggerRulesPageResponse(BaseModel):
    items: list[PaymentTriggerRuleResponse]
    total: int
    limit: int
    offset: int


class PaymentTriggerExecutionResponse(BaseModel):
    execution_id: str
    rule_id: str
    account_id: str
    pot_id: str
    monzo_transaction_id: str
    incoming_amount: int
    deposit_amount: int
    status: TriggerExecutionStatus
    created_at: DateTime
    executed_at: DateTime | None


class PaymentTriggerExecutionsPageResponse(BaseModel):
    items: list[PaymentTriggerExecutionResponse]
    total: int
    limit: int
    offset: int


class WebhookProcessResponse(BaseModel):
    status: Literal["processed", "ignored"]
    triggered: int
