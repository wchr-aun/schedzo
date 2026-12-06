"""Validated Monzo payloads and resource results shared by application callers."""

from datetime import datetime, timezone

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


class MonzoTokenResponse(BaseModel):
    """Token payload returned by Monzo's OAuth authorization-code exchange."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    access_token: str = Field(min_length=1, repr=False)
    client_id: str | None = None
    expires_in: int = Field(strict=True, gt=0)
    refresh_token: str | None = Field(default=None, repr=False)
    token_type: str = Field(default="Bearer", min_length=1)
    user_id: str = Field(min_length=1)


class Account(BaseModel):
    """Account details exposed by this service."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    description: str


class BalanceResponse(BaseModel):
    """Balance details exposed by this service."""

    model_config = ConfigDict(extra="ignore")

    balance: int = Field(strict=True)
    total_balance: int = Field(strict=True)
    currency: str = Field(min_length=3, max_length=3)


class AccountWithBalance(Account):
    """Account details with an explicitly optional balance payload."""

    balance_details: BalanceResponse | None = None


class MonzoAccountsResponse(BaseModel):
    """Account list returned by Monzo before balance enrichment."""

    model_config = ConfigDict(extra="ignore")

    accounts: list[Account]


class AccountsWithBalancesResponse(BaseModel):
    """Response returned by the enriched accounts endpoint."""

    model_config = ConfigDict(extra="ignore")

    accounts: list[AccountWithBalance]


class Pot(BaseModel):
    """Savings pot details exposed by this service."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    name: str
    balance: int = Field(strict=True)
    currency: str = Field(min_length=3, max_length=3)
    deleted: bool = Field(strict=True)
    cover_image_url: str | None = None
    type: str


class PotsResponse(BaseModel):
    """Response returned by the pots endpoint."""

    model_config = ConfigDict(extra="ignore")

    pots: list[Pot]


class MonzoWebhook(BaseModel):
    """Webhook registration returned by Monzo; its URL carries a secret."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    url: str = Field(repr=False)


class MonzoWebhookResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    webhook: MonzoWebhook


class MonzoWebhooksResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    webhooks: list[MonzoWebhook]


class MonzoTransactionCounterparty(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    name: str | None = Field(default=None, repr=False)


class MonzoTransaction(BaseModel):
    """Fields of a Monzo transaction used to recognise incoming payments."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    amount: int = Field(strict=True)
    currency: str = Field(min_length=1)
    # When Monzo created the transaction, normalised to UTC.
    created: AwareDatetime
    description: str = Field(default="", repr=False)
    notes: str = Field(default="", repr=False)
    scheme: str = ""
    is_load: bool = False
    decline_reason: str | None = None
    counterparty: MonzoTransactionCounterparty | None = Field(default=None, repr=False)
    metadata: dict[str, object] = Field(default_factory=dict, repr=False)

    @field_validator("description", "notes", "scheme", mode="before")
    @classmethod
    def _null_text_is_empty(cls, value: object) -> object:
        return "" if value is None else value

    @field_validator("is_load", mode="before")
    @classmethod
    def _null_flag_is_false(cls, value: object) -> object:
        return False if value is None else value

    @field_validator("metadata", mode="before")
    @classmethod
    def _null_metadata_is_empty(cls, value: object) -> object:
        return {} if value is None else value

    @field_validator("created")
    @classmethod
    def _created_in_utc(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class MonzoTransactionNotice(BaseModel):
    """A webhook's transaction summary; unsigned, so only used to pre-filter.

    Only the identifiers are required: the authoritative transaction fetched from
    Monzo decides whether rules run, so a field Monzo omits here never drops a
    payment.
    """

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    amount: int | None = Field(default=None, strict=True)
    currency: str | None = None
    scheme: str | None = None
    is_load: bool | None = None
    decline_reason: str | None = None
    metadata: dict[str, object] = Field(default_factory=dict, repr=False)

    @field_validator("metadata", mode="before")
    @classmethod
    def _null_metadata_is_empty(cls, value: object) -> object:
        return {} if value is None else value


class MonzoTransactionResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    transaction: MonzoTransaction
