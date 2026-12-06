"""Best-effort Monzo feed notifications independent of scheduling state."""

from urllib.parse import quote

import httpx

from app.domain.transfers import TransferExecution, TransferType
from app.observability import get_logger, monzo_error_details
from app.services.monzo import MonzoClient

logger = get_logger(__name__)

FEED_IMAGE_URL = (
    "https://raw.githubusercontent.com/wchr-aun/monzo-scheduler-ui/"
    "refs/heads/main/public/logo.png"
)
SCHEDULER_UI_URL = "https://monzo-scheduler-ui.vercel.app"


async def notify_transfer_result(
    client: MonzoClient,
    access_token: str,
    values: TransferExecution,
    transfer_id: str,
    *,
    succeeded: bool,
    pot_name: str | None = None,
) -> None:
    is_deposit = values.transfer_type == TransferType.DEPOSIT.value
    action = "deposit" if is_deposit else "withdrawal"
    past_tense_action = "deposited" if is_deposit else "withdrawn"
    amount = _format_gbp(values.amount)
    pot_name = pot_name or "Pot"
    if succeeded:
        title = f"🎉 {amount} {past_tense_action}"
    else:
        title = f"❌ {amount} {action} failed"
    body = f"Balance → {pot_name}" if is_deposit else f"{pot_name} → Balance"

    await _send_feed_item(
        client,
        access_token,
        values.account_id,
        values.pot_id,
        title=title,
        body=body,
        succeeded=succeeded,
        event_prefix="scheduled_transfer",
        id_field="transfer_id",
        id_value=transfer_id,
    )


async def notify_payment_trigger_result(
    client: MonzoClient,
    access_token: str,
    *,
    execution_id: str,
    account_id: str,
    pot_id: str,
    amount: int,
    succeeded: bool,
    pot_name: str | None = None,
) -> None:
    """Tell the user an incoming payment triggered a pot deposit."""
    formatted = _format_gbp(amount)
    title = (
        f"🎉 {formatted} deposited" if succeeded else f"❌ {formatted} deposit failed"
    )
    await _send_feed_item(
        client,
        access_token,
        account_id,
        pot_id,
        title=title,
        body=f"Payment received → {pot_name or 'Pot'}",
        succeeded=succeeded,
        event_prefix="payment_trigger",
        id_field="execution_id",
        id_value=execution_id,
    )


async def _send_feed_item(
    client: MonzoClient,
    access_token: str,
    account_id: str,
    pot_id: str,
    *,
    title: str,
    body: str,
    succeeded: bool,
    event_prefix: str,
    id_field: str,
    id_value: str,
) -> None:
    quoted_account_id = quote(account_id, safe="")
    quoted_pot_id = quote(pot_id, safe="")
    try:
        response = await client.create_feed_item(
            access_token,
            account_id,
            title=title,
            image_url=FEED_IMAGE_URL,
            body=body,
            url=(
                None
                if succeeded
                else f"{SCHEDULER_UI_URL}/account/{quoted_account_id}/pot/{quoted_pot_id}"
            ),
        )
        if response.is_error:
            error_code, error_message = monzo_error_details(response)
            logger.warning(
                f"{event_prefix}_feed_rejected {id_field}=%s "
                "upstream_status=%d monzo_code=%r monzo_message=%r",
                id_value,
                response.status_code,
                error_code,
                error_message,
            )
        response.raise_for_status()
    except Exception:
        logger.warning(f"{event_prefix}_feed_failed {id_field}=%s", id_value)


def _format_gbp(amount: int) -> str:
    pounds, pence = divmod(amount, 100)
    return f"£{pounds:,}.{pence:02d}"


def pot_name(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    name = payload.get("name")
    return name if isinstance(name, str) and name else None
