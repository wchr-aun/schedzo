"""Revoke Monzo grants, retaining retry state when the provider is unavailable."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.models import MonzoCredential, MonzoWebhookRegistration
from app.db.session import SessionFactory
from app.domain.authentication import AuthenticationContext
from app.domain.connection import ConnectionStatus
from app.domain.monzo_errors import MonzoRequestError
from app.domain.payment_triggers import WebhookRegistrationStatus
from app.domain.scheduling import TransferJobs
from app.domain.time import as_utc
from app.observability import get_logger
from app.services.monzo import MonzoClient, monzo_client_scope
from app.services.monzo_credentials import monzo_refresh_lock, record_refresh_activity
from app.services.schedules import disconnect_user_schedules
from app.services.token_crypto import decrypt_token, encrypt_token
from app.services.user_locks import (
    account_webhook_lock,
    hold_lock,
    user_execution_lock,
)

logger = get_logger(__name__)


def retry_monzo_disconnection(
    user_id: str, session_factory: SessionFactory, settings: Settings
) -> bool:
    with user_execution_lock(user_id), monzo_refresh_lock(user_id):
        try:
            asyncio.run(_revoke(user_id, session_factory, settings))
        except Exception as exc:
            logger.warning(
                "monzo_disconnection_pending exception_type=%s", type(exc).__name__
            )
            return False
        return True


async def _revoke(
    user_id: str, session_factory: SessionFactory, settings: Settings
) -> None:
    async with monzo_client_scope() as client:
        await _revoke_with_client(user_id, session_factory, settings, client)


async def _revoke_with_client(
    user_id: str,
    session_factory: SessionFactory,
    settings: Settings,
    client: MonzoClient,
) -> None:
    with session_factory() as session:
        credential = session.get(MonzoCredential, user_id)
        if (
            credential is None
            or credential.connection_status != ConnectionStatus.REVOCATION_PENDING
        ):
            return
        access = decrypt_token(credential.access_token, settings)
        refresh = decrypt_token(credential.refresh_token, settings)
        expired = as_utc(credential.expires_at) <= datetime.now(timezone.utc)

    async def renew():
        nonlocal refresh
        if not settings.monzo_client_id or not settings.monzo_client_secret:
            raise RuntimeError("Monzo OAuth is not configured")
        try:
            result = await client.refresh_access_token(refresh, settings)
        except httpx.HTTPStatusError as exc:
            try:
                invalid_grant = (
                    exc.response.status_code == 400
                    and exc.response.json().get("error") == "invalid_grant"
                )
            except ValueError, AttributeError:
                invalid_grant = False
            if invalid_grant:
                return None
            raise
        finally:
            record_refresh_activity(user_id)
        if result.user_id != user_id:
            raise ValueError("Invalid refresh identity")
        # Monzo rotates refresh tokens, so a later renewal must use the new one.
        refresh = result.refresh_token or refresh
        with session_factory() as session:
            credential = session.get(MonzoCredential, user_id)
            credential.access_token = encrypt_token(result.access_token, settings)
            credential.refresh_token = encrypt_token(refresh, settings)
            credential.expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=result.expires_in
            )
            session.commit()
        return result.access_token

    if expired and refresh:
        access = await renew() or access
    access = await _delete_webhooks(
        user_id, session_factory, client, access, renew if refresh else None
    )
    try:
        try:
            await client.revoke_access(access)
        finally:
            record_refresh_activity(user_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 401:
            raise
        if refresh:
            renewed = await renew()
            if renewed is not None:
                try:
                    await client.revoke_access(renewed)
                finally:
                    record_refresh_activity(user_id)
        # Without a refresh credential, a rejected access token has no further
        # stored capability. With refresh, require confirmed provider revocation.
    with session_factory() as session:
        credential = session.get(MonzoCredential, user_id)
        credential.access_token = ""
        credential.refresh_token = None
        credential.expires_at = datetime.now(timezone.utc)
        credential.connection_status = ConnectionStatus.DISCONNECTED
        session.commit()


async def _delete_webhooks(
    user_id: str,
    session_factory: SessionFactory,
    client: MonzoClient,
    access: str,
    renew,
) -> str:
    """Delete the user's payment-trigger webhooks before revoking provider access.

    Returns the access token to use for revocation, which may have been renewed.
    Transient failures raise so that disconnection is retried. A webhook Monzo
    refuses to delete stays tracked as ``delete_pending``: its events are rejected
    and it is reconciled when the user next registers a webhook on that account.
    """
    with session_factory() as session:
        registrations = session.scalars(
            select(MonzoWebhookRegistration).where(
                MonzoWebhookRegistration.user_id == user_id
            )
        ).all()
        pending = [
            (
                registration.webhook_registration_id,
                registration.account_id,
                registration.monzo_webhook_id,
            )
            for registration in registrations
        ]
    grant_revoked = False
    incomplete = 0
    for registration_id, account_id, webhook_id in pending:
        removed = False
        if not grant_revoked:
            async with hold_lock(account_webhook_lock(account_id)):
                try:
                    removed = await _delete_webhook(client, access, webhook_id)
                except MonzoRequestError as exc:
                    if exc.status_code != 401:
                        raise
                    renewed = await renew() if renew is not None else None
                    if renewed is None:
                        # The grant no longer works, so deletion cannot be
                        # confirmed; keep rows as delete_pending for reconnect.
                        grant_revoked = True
                    else:
                        access = renewed
                        try:
                            removed = await _delete_webhook(client, access, webhook_id)
                        except MonzoRequestError as retry_exc:
                            if retry_exc.status_code != 401:
                                raise
                            logger.warning(
                                "payment_trigger_webhook_removal_failed upstream_status=%d",
                                retry_exc.status_code,
                            )
                            removed = False
        with session_factory() as session:
            registration = session.get(MonzoWebhookRegistration, registration_id)
            if registration is not None:
                if removed:
                    session.delete(registration)
                else:
                    incomplete += 1
                    registration.status = (
                        WebhookRegistrationStatus.DELETE_PENDING.value
                    )
                session.commit()
    if incomplete:
        logger.warning(
            "monzo_disconnection_webhook_cleanup_incomplete count=%d", incomplete
        )
    if pending:
        logger.info(
            "payment_trigger_webhooks_deleted count=%d grant_revoked=%s",
            len(pending) - incomplete,
            grant_revoked,
        )
    return access


async def _delete_webhook(client: MonzoClient, access: str, webhook_id: str) -> bool:
    """Delete a webhook; False when Monzo definitively refuses to remove it."""
    try:
        await client.delete_webhook(access, webhook_id)
    except MonzoRequestError as exc:
        if exc.status_code == 404:
            return True
        if 400 <= exc.status_code < 500 and exc.status_code not in {401, 408, 429}:
            # Retrying cannot succeed; do not block disconnection forever.
            logger.warning(
                "payment_trigger_webhook_removal_failed upstream_status=%d",
                exc.status_code,
            )
            return False
        raise
    except ValueError:
        # A stored ID that is not a valid Monzo resource ID cannot name a webhook.
        logger.warning("payment_trigger_webhook_removal_failed reason=invalid_response")
    return True


def retry_pending_disconnections(
    session_factory: SessionFactory, settings: Settings
) -> None:
    with session_factory() as session:
        users = session.scalars(
            select(MonzoCredential.user_id).where(
                MonzoCredential.connection_status
                == ConnectionStatus.REVOCATION_PENDING
            )
        ).all()
    for user_id in users:
        retry_monzo_disconnection(user_id, session_factory, settings)


def disconnect_user(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    settings: Settings,
    authentication: AuthenticationContext,
) -> bool:
    """Persist scheduling/session revocation before attempting provider disconnection."""
    disconnect_user_schedules(
        scheduler,
        session_factory,
        authentication.user_id,
        session_token=authentication.session_token,
        settings=settings,
    )
    return retry_monzo_disconnection(authentication.user_id, session_factory, settings)
