"""Monzo login workflow independent of HTTP callback handling."""

from pydantic import ValidationError

from app.config import Settings
from app.db.session import SessionFactory
from app.domain.sessions import AppTokenPair
from app.services.monzo import MonzoClient
from app.services.monzo_credentials import (
    current_refresh_sequence,
    monzo_refresh_lock,
    record_refresh_activity,
    user_refresh_occurred_since,
)
from app.services.sessions import issue_app_session_locked
from app.services.user_locks import hold_lock, user_execution_lock


class OAuthTokenResponseError(Exception):
    """Monzo returned an unusable authorization-code exchange response."""


class OAuthService:
    def __init__(
        self,
        client: MonzoClient,
        session_factory: SessionFactory,
        settings: Settings,
    ):
        self._client = client
        self._session_factory = session_factory
        self._settings = settings

    async def complete_monzo_login(self, code: str) -> AppTokenPair:
        """Exchange an authorization code and persist an application session."""
        refresh_seq_before = current_refresh_sequence()
        try:
            token_response = await self._client.exchange_authorization_code(
                code, self._settings
            )
        except ValidationError, ValueError:
            raise OAuthTokenResponseError from None

        # Acquire user and refresh locks asynchronously so waiting callbacks
        # neither block the event loop nor starve the thread pool.
        async with (
            hold_lock(user_execution_lock(token_response.user_id)),
            hold_lock(monzo_refresh_lock(token_response.user_id)),
        ):
            overwrite_credentials = True
            if user_refresh_occurred_since(token_response.user_id, refresh_seq_before):
                # Another credential change (refresh, disconnect, or another
                # login) overlapped with the code exchange. Confirm with Monzo
                # that this login token is still active before overwriting.
                try:
                    overwrite_credentials = await self._client.is_access_token_active(
                        token_response.access_token, token_response.user_id
                    )
                except ValidationError, ValueError:
                    raise OAuthTokenResponseError from None
            pair = issue_app_session_locked(
                token_response,
                self._session_factory,
                self._settings,
                overwrite_credentials=overwrite_credentials,
            )
            if overwrite_credentials:
                record_refresh_activity(token_response.user_id)
            return pair
