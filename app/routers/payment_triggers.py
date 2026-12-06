"""HTTP adapters for payment-triggered pot deposits and Monzo webhook delivery."""

import json
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.dependencies import (
    authenticated_session,
    get_payment_trigger_service,
    monzo_session,
)
from app.domain.authentication import AuthenticationContext, MonzoSession
from app.domain.errors import SessionAuthenticationError
from app.domain.monzo_errors import MonzoError
from app.domain.payment_triggers import (
    InvalidPaymentTriggerError,
    PaymentTriggerExecutionDetails,
    PaymentTriggerInactiveError,
    PaymentTriggerNotFoundError,
    PaymentTriggerQuotaExceededError,
    PaymentTriggerRuleDetails,
    TriggerExecutionStatus,
    TriggerRuleStatus,
    WebhookAccountMismatchError,
    WebhookAuthenticationError,
    WebhookProcessingUnavailableError,
)
from app.routers.provider_errors import monzo_error_response
from app.schemas.payment_triggers import (
    CreatePaymentTriggerRequest,
    PaymentTriggerExecutionResponse,
    PaymentTriggerExecutionsPageResponse,
    PaymentTriggerRuleResponse,
    PaymentTriggerRulesPageResponse,
    UpdatePaymentTriggerRequest,
    WebhookProcessResponse,
)
from app.services.payment_triggers import PaymentTriggerService

router = APIRouter(tags=["payment-triggers"])

STORAGE_UNAVAILABLE = "Payment trigger storage is unavailable"
RESOURCE_ID_PATTERN = r"^[A-Za-z0-9_-]+$"


@router.post(
    "/monzo-webhook",
    response_model=WebhookProcessResponse,
    responses={
        401: {"description": "Missing or unknown webhook token"},
        403: {"description": "Event account does not match the registration"},
        503: {"description": "Temporary failure; Monzo retries the delivery"},
    },
)
async def monzo_webhook(
    request: Request,
    token: Annotated[
        str | None,
        Query(description="Secret issued when the webhook was registered"),
    ] = None,
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> WebhookProcessResponse | Response:
    try:
        payload = json.loads(await request.body())
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    try:
        result = await service.process_webhook(
            token, payload.get("type"), payload.get("data")
        )
    except WebhookAuthenticationError:
        return JSONResponse({"detail": "Invalid webhook token"}, status_code=401)
    except WebhookAccountMismatchError:
        return JSONResponse({"detail": "Webhook account mismatch"}, status_code=403)
    except (WebhookProcessingUnavailableError, SQLAlchemyError):
        return JSONResponse(
            {"detail": "Payment trigger processing is unavailable"}, status_code=503
        )
    return WebhookProcessResponse(status=result.status, triggered=result.triggered)


@router.get("/payment-triggers", response_model=PaymentTriggerRulesPageResponse)
def list_payment_triggers(
    status: Annotated[
        str | None,
        Query(description="Comma-separated rule statuses; defaults to active"),
    ] = None,
    account_id: Annotated[
        str | None, Query(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    ] = None,
    pot_id: Annotated[
        str | None, Query(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    authentication: MonzoSession = Depends(monzo_session),
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> PaymentTriggerRulesPageResponse:
    statuses = _parse_statuses(status, TriggerRuleStatus, (TriggerRuleStatus.ACTIVE,))
    try:
        page = service.list_rules(
            authentication.user_id,
            statuses=statuses,
            account_id=account_id,
            pot_id=pot_id,
            limit=limit,
            offset=offset,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from exc
    return PaymentTriggerRulesPageResponse(
        items=[_rule_response(rule) for rule in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/payment-triggers",
    status_code=status.HTTP_201_CREATED,
    response_model=PaymentTriggerRuleResponse,
)
async def create_payment_trigger(
    trigger_request: CreatePaymentTriggerRequest,
    authentication: MonzoSession = Depends(monzo_session),
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> PaymentTriggerRuleResponse | Response:
    try:
        rule = await service.create_rule(
            authentication.user_id,
            authentication.access_token,
            trigger_request.to_command(),
            session_token=authentication.session_token,
        )
    except SessionAuthenticationError:
        raise HTTPException(status_code=401, detail="Session revoked") from None
    except InvalidPaymentTriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PaymentTriggerQuotaExceededError as exc:
        raise HTTPException(
            status_code=429, detail="Payment trigger quota reached"
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from exc
    except MonzoError as exc:
        return monzo_error_response(exc)
    return _rule_response(rule)


@router.get(
    "/payment-triggers/executions",
    response_model=PaymentTriggerExecutionsPageResponse,
)
def list_payment_trigger_executions(
    status: Annotated[
        str | None,
        Query(description="Comma-separated execution statuses; defaults to all"),
    ] = None,
    rule_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
    account_id: Annotated[
        str | None, Query(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    ] = None,
    pot_id: Annotated[
        str | None, Query(min_length=1, max_length=255, pattern=RESOURCE_ID_PATTERN)
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    authentication: MonzoSession = Depends(monzo_session),
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> PaymentTriggerExecutionsPageResponse:
    statuses = _parse_statuses(
        status, TriggerExecutionStatus, tuple(TriggerExecutionStatus)
    )
    try:
        page = service.list_executions(
            authentication.user_id,
            statuses=statuses,
            rule_id=rule_id,
            account_id=account_id,
            pot_id=pot_id,
            limit=limit,
            offset=offset,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from exc
    return PaymentTriggerExecutionsPageResponse(
        items=[_execution_response(execution) for execution in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.patch(
    "/payment-triggers/{rule_id}",
    response_model=PaymentTriggerRuleResponse,
)
def edit_payment_trigger(
    rule_id: str,
    update_request: UpdatePaymentTriggerRequest,
    authentication: MonzoSession = Depends(monzo_session),
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> PaymentTriggerRuleResponse:
    try:
        rule = service.update_rule(
            authentication.user_id,
            rule_id,
            update_request.to_command(),
            session_token=authentication.session_token,
        )
    except SessionAuthenticationError:
        raise HTTPException(status_code=401, detail="Session revoked") from None
    except PaymentTriggerNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="Payment trigger not found"
        ) from exc
    except PaymentTriggerInactiveError as exc:
        raise HTTPException(
            status_code=409, detail="Payment trigger is deactivated"
        ) from exc
    except InvalidPaymentTriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from exc
    return _rule_response(rule)


@router.delete(
    "/payment-triggers/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_payment_trigger(
    rule_id: str,
    # Deactivation must not depend on a working Monzo connection; webhook removal
    # resolves credentials itself, best effort.
    authentication: AuthenticationContext = Depends(authenticated_session),
    service: PaymentTriggerService = Depends(get_payment_trigger_service),
) -> Response:
    try:
        await service.delete_rule(
            authentication.user_id,
            rule_id,
            session_token=authentication.session_token,
        )
    except SessionAuthenticationError:
        raise HTTPException(status_code=401, detail="Session revoked") from None
    except PaymentTriggerNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="Payment trigger not found"
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _parse_statuses[T: StrEnum](
    value: str | None, enum: type[T], default: tuple[T, ...]
) -> tuple[T, ...]:
    if value is None:
        return default
    try:
        statuses = tuple(enum(item.strip()) for item in value.split(","))
    except ValueError as exc:
        allowed = ", ".join(item.value for item in enum)
        raise HTTPException(
            status_code=422, detail=f"Invalid status. Allowed values: {allowed}"
        ) from exc
    return tuple(dict.fromkeys(statuses))


def _rule_response(rule: PaymentTriggerRuleDetails) -> PaymentTriggerRuleResponse:
    return PaymentTriggerRuleResponse(
        rule_id=rule.rule_id,
        account_id=rule.account_id,
        pot_id=rule.pot_id,
        amount_type=rule.amount_type,
        amount=rule.amount,
        percentage=rule.percentage,
        match_text=rule.match_text,
        min_payment_amount=rule.min_payment_amount,
        status=rule.status,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def _execution_response(
    execution: PaymentTriggerExecutionDetails,
) -> PaymentTriggerExecutionResponse:
    return PaymentTriggerExecutionResponse(
        execution_id=execution.execution_id,
        rule_id=execution.rule_id,
        account_id=execution.account_id,
        pot_id=execution.pot_id,
        monzo_transaction_id=execution.monzo_transaction_id,
        incoming_amount=execution.incoming_amount,
        deposit_amount=execution.deposit_amount,
        status=execution.status,
        created_at=execution.created_at,
        executed_at=execution.executed_at,
    )
