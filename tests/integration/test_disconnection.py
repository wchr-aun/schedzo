import httpx
import pytest
import respx

from app.db.models import MonzoCredential
from app.domain.connection import ConnectionStatus
from app.services.disconnection import retry_monzo_disconnection
from tests.integration.test_security_races import login


def test_disconnect_revokes_monzo_and_erases_stored_credentials(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    route = mock_monzo_disconnection
    response = client.post(
        "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
    )
    assert response.status_code == 204
    assert route.calls.last.request.headers["Authorization"] == "Bearer synthetic-token"
    with client.app.state.resources.session_factory() as session:
        row = session.get(MonzoCredential, "audit-user")
        assert row.connection_status == ConnectionStatus.DISCONNECTED
        assert row.access_token == "" and row.refresh_token is None


def test_provider_outage_keeps_connection_blocked_and_retries(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    mock_monzo_disconnection.mock(side_effect=httpx.ConnectError("offline"))
    response = client.post(
        "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
    )
    assert response.status_code == 202
    with client.app.state.resources.session_factory() as session:
        row = session.get(MonzoCredential, "audit-user")
        assert row.connection_status == ConnectionStatus.REVOCATION_PENDING
    mock_monzo_disconnection.mock(return_value=httpx.Response(200))
    assert retry_monzo_disconnection(
        "audit-user", client.app.state.resources.session_factory, settings
    )
    with client.app.state.resources.session_factory() as session:
        assert (
            session.get(MonzoCredential, "audit-user").connection_status
            == ConnectionStatus.DISCONNECTED
        )


def test_expired_connection_is_renewed_then_revoked(
    client, settings, mock_monzo_disconnection
):
    from datetime import datetime, timedelta, timezone

    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        credential.refresh_token = encrypt_token("synthetic-refresh", settings)
        session.commit()
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://api.monzo.com/oauth2/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "renewed-access",
                    "refresh_token": "renewed-refresh",
                    "user_id": "audit-user",
                    "expires_in": 3600,
                },
            )
        )
        assert (
            client.post(
                "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
            ).status_code
            == 204
        )
    assert (
        mock_monzo_disconnection.calls.last.request.headers["Authorization"]
        == "Bearer renewed-access"
    )


def test_revoked_grant_can_finish_disconnection_without_permanent_retry(
    client, settings, mock_monzo_disconnection
):
    from datetime import datetime, timedelta, timezone

    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        credential.refresh_token = encrypt_token("synthetic-invalid-refresh", settings)
        session.commit()
    mock_monzo_disconnection.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://api.monzo.com/oauth2/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        assert (
            client.post(
                "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
            ).status_code
            == 204
        )
    with client.app.state.resources.session_factory() as session:
        assert (
            session.get(MonzoCredential, "audit-user").connection_status
            == ConnectionStatus.DISCONNECTED
        )


def test_inflight_monzo_refresh_preserves_new_tokens_for_revocation(
    client, settings, monkeypatch, mock_monzo_disconnection
):
    import asyncio
    from datetime import datetime, timedelta, timezone

    import pytest

    from app.schemas.monzo import MonzoTokenResponse
    from app.services.monzo_credentials import (
        MonzoConnectionError,
        resolve_monzo_access_token,
    )
    from app.services.token_crypto import encrypt_token

    login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        credential.refresh_token = encrypt_token("old-provider-refresh", settings)
        session.commit()

    async def provider_refresh(*args):
        with client.app.state.resources.session_factory() as session:
            credential = session.get(MonzoCredential, "audit-user")
            credential.connection_status = ConnectionStatus.REVOCATION_PENDING
            session.commit()
        return MonzoTokenResponse(
            user_id="audit-user",
            access_token="inflight-new-access",
            refresh_token="inflight-new-refresh",
            expires_in=3600,
        )

    monkeypatch.setattr(
        "app.services.monzo.MonzoClient.refresh_access_token", provider_refresh
    )
    with pytest.raises(MonzoConnectionError):
        asyncio.run(
            resolve_monzo_access_token(
                "audit-user", client.app.state.resources.session_factory, settings
            )
        )
    assert retry_monzo_disconnection(
        "audit-user", client.app.state.resources.session_factory, settings
    )
    assert (
        mock_monzo_disconnection.calls.last.request.headers["Authorization"]
        == "Bearer inflight-new-access"
    )


def _add_payment_trigger(client, user_id="audit-user", webhook_id="webhook_1"):
    from app.db.models import MonzoWebhookRegistration, PaymentTriggerRule

    with client.app.state.resources.session_factory() as session:
        session.add_all(
            [
                MonzoWebhookRegistration(
                    user_id=user_id,
                    account_id="acc_123",
                    monzo_webhook_id=webhook_id,
                    token_hash="0" * 64,
                ),
                PaymentTriggerRule(
                    rule_id="rule_1",
                    user_id=user_id,
                    account_id="acc_123",
                    pot_id="pot_123",
                    amount_type="fixed",
                    amount=500,
                    status="active",
                ),
            ]
        )
        session.commit()


def _payment_trigger_state(client):
    from app.db.models import MonzoWebhookRegistration, PaymentTriggerRule

    with client.app.state.resources.session_factory() as session:
        return (
            session.get(PaymentTriggerRule, "rule_1").status,
            session.query(MonzoWebhookRegistration).count(),
        )


def test_disconnect_deletes_payment_trigger_webhooks_before_revoking(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    calls = []
    mock_monzo_disconnection.mock(
        side_effect=lambda request: calls.append("logout") or httpx.Response(200)
    )
    with respx.mock(assert_all_called=True) as mock:
        delete = mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            side_effect=lambda request: calls.append("delete") or httpx.Response(200)
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert calls == ["delete", "logout"]
    assert delete.calls.last.request.headers["Authorization"] == "Bearer synthetic-token"
    assert _payment_trigger_state(client) == ("deactivated", 0)


@pytest.mark.parametrize(
    "failure", [httpx.Response(503), httpx.ConnectError("offline")]
)
def test_webhook_deletion_outage_keeps_disconnection_pending(
    client, settings, mock_monzo_disconnection, failure
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    with respx.mock(assert_all_called=True) as mock:
        delete = mock.delete("https://api.monzo.com/webhooks/webhook_1")
        if isinstance(failure, Exception):
            delete.mock(side_effect=failure)
        else:
            delete.mock(return_value=failure)
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )
        assert response.status_code == 202
        assert not mock_monzo_disconnection.called
        assert _payment_trigger_state(client) == ("deactivated", 1)

        delete.mock(return_value=httpx.Response(404))
        assert retry_monzo_disconnection(
            "audit-user", client.app.state.resources.session_factory, settings
        )
    assert _payment_trigger_state(client) == ("deactivated", 0)
    with client.app.state.resources.session_factory() as session:
        assert (
            session.get(MonzoCredential, "audit-user").connection_status
            == ConnectionStatus.DISCONNECTED
        )


def test_webhook_deletion_renews_rejected_access_token_once(
    client, settings, mock_monzo_disconnection
):
    from urllib.parse import parse_qs

    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    _add_payment_trigger(client)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.refresh_token = encrypt_token("synthetic-refresh", settings)
        session.commit()
    logout_tokens = []

    def logout(request):
        logout_tokens.append(request.headers["Authorization"])
        status = 401 if len(logout_tokens) == 1 else 200
        return httpx.Response(status)

    mock_monzo_disconnection.mock(side_effect=logout)
    with respx.mock(assert_all_called=True) as mock:
        delete = mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            side_effect=[httpx.Response(401), httpx.Response(200)]
        )
        token = mock.post("https://api.monzo.com/oauth2/token").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "access_token": f"renewed-access-{number}",
                        "refresh_token": f"renewed-refresh-{number}",
                        "user_id": "audit-user",
                        "expires_in": 3600,
                    },
                )
                for number in (1, 2)
            ]
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert [call.request.headers["Authorization"] for call in delete.calls] == [
        "Bearer synthetic-token",
        "Bearer renewed-access-1",
    ]
    assert logout_tokens == ["Bearer renewed-access-1", "Bearer renewed-access-2"]
    # Monzo rotates refresh tokens, so the second renewal uses the rotated one.
    assert [
        parse_qs(call.request.content.decode())["refresh_token"] for call in token.calls
    ] == [["synthetic-refresh"], ["renewed-refresh-1"]]
    assert _payment_trigger_state(client) == ("deactivated", 0)


def test_webhook_deletion_with_revoked_grant_finishes_disconnection(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    mock_monzo_disconnection.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=True) as mock:
        mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(401)
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert _payment_trigger_state(client) == ("deactivated", 1)
    assert _webhook_registrations(client) == [
        ("webhook_1", "acc_123", "delete_pending")
    ]


def test_reconnection_keeps_payment_triggers_deactivated(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    with respx.mock(assert_all_called=True) as mock:
        mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(200)
        )
        client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )
    fresh = login(client, settings)

    listed = client.get(
        "/payment-triggers",
        headers={"Authorization": f"Bearer {fresh.access_token}"},
        params={"status": "active,deactivated"},
    ).json()

    assert [(item["rule_id"], item["status"]) for item in listed["items"]] == [
        ("rule_1", "deactivated")
    ]


def test_second_renewal_during_revocation_uses_rotated_refresh_token(
    client, settings, mock_monzo_disconnection
):
    from datetime import datetime, timedelta, timezone
    from urllib.parse import parse_qs

    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        credential.refresh_token = encrypt_token("synthetic-refresh", settings)
        session.commit()
    mock_monzo_disconnection.mock(
        side_effect=[httpx.Response(401), httpx.Response(200)]
    )
    with respx.mock(assert_all_called=True) as mock:
        token = mock.post("https://api.monzo.com/oauth2/token").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "access_token": f"renewed-access-{number}",
                        "refresh_token": f"renewed-refresh-{number}",
                        "user_id": "audit-user",
                        "expires_in": 3600,
                    },
                )
                for number in (1, 2)
            ]
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert [
        parse_qs(call.request.content.decode())["refresh_token"] for call in token.calls
    ] == [["synthetic-refresh"], ["renewed-refresh-1"]]
    assert (
        mock_monzo_disconnection.calls.last.request.headers["Authorization"]
        == "Bearer renewed-access-2"
    )


def _webhook_registrations(client):
    from app.db.models import MonzoWebhookRegistration

    with client.app.state.resources.session_factory() as session:
        return [
            (row.monzo_webhook_id, row.account_id, row.status)
            for row in session.query(MonzoWebhookRegistration)
        ]


@pytest.mark.parametrize("refusal", [403, 400])
def test_webhook_monzo_refuses_to_delete_stays_pending_until_reconnection(
    client, settings, mock_monzo_disconnection, caplog, refusal
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    caplog.set_level("INFO", logger="schedzo")
    with respx.mock(assert_all_called=True) as mock:
        mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(refusal)
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    # Revocation is not blocked, but the unconfirmed webhook stays tracked.
    assert response.status_code == 204
    assert mock_monzo_disconnection.called
    assert _webhook_registrations(client) == [
        ("webhook_1", "acc_123", "delete_pending")
    ]
    assert "monzo_disconnection_webhook_cleanup_incomplete count=1" in caplog.text
    with client.app.state.resources.session_factory() as session:
        assert (
            session.get(MonzoCredential, "audit-user").connection_status
            == ConnectionStatus.DISCONNECTED
        )

    fresh = login(client, settings)
    remote = {
        "webhook_1": {
            "id": "webhook_1",
            "account_id": "acc_123",
            "url": "http://testserver/monzo-webhook?token=old",
        }
    }

    def delete(request):
        remote.pop(request.url.path.rsplit("/", 1)[1], None)
        return httpx.Response(200, json={})

    def register(request):
        from urllib.parse import parse_qs

        url = parse_qs(request.content.decode())["url"][0]
        remote["webhook_2"] = {"id": "webhook_2", "account_id": "acc_123", "url": url}
        return httpx.Response(200, json={"webhook": remote["webhook_2"]})

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://api.monzo.com/pots").mock(
            return_value=httpx.Response(
                200,
                json={
                    "pots": [
                        {
                            "id": "pot_123",
                            "name": "Rainy Day",
                            "balance": 0,
                            "currency": "GBP",
                            "deleted": False,
                            "type": "default",
                        }
                    ]
                },
            )
        )
        mock.get("https://api.monzo.com/webhooks").mock(
            side_effect=lambda request: httpx.Response(
                200, json={"webhooks": list(remote.values())}
            )
        )
        deleted = mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            side_effect=delete
        )
        mock.post("https://api.monzo.com/webhooks").mock(side_effect=register)
        created = client.post(
            "/payment-triggers",
            headers={"Authorization": f"Bearer {fresh.access_token}"},
            json={
                "account_id": "acc_123",
                "pot_id": "pot_123",
                "amount_type": "fixed",
                "amount": 500,
            },
        )

    assert created.status_code == 201, created.text
    assert deleted.calls.last.request.headers["Authorization"] == (
        "Bearer synthetic-token"
    )
    assert set(remote) == {"webhook_2"}
    assert _webhook_registrations(client) == [("webhook_2", "acc_123", "active")]


def test_disconnect_retries_webhook_left_pending_by_rule_deletion(
    client, settings, mock_monzo_disconnection
):
    pair = login(client, settings)
    _add_payment_trigger(client)
    from app.db.models import MonzoWebhookRegistration

    with client.app.state.resources.session_factory() as session:
        session.query(MonzoWebhookRegistration).one().status = "delete_pending"
        session.commit()
    with respx.mock(assert_all_called=True) as mock:
        mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(200)
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert _webhook_registrations(client) == []


def test_disconnect_completes_logout_when_webhook_delete_returns_401_twice(
    client, settings, mock_monzo_disconnection
):
    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.refresh_token = encrypt_token("refresh-1", settings)
        session.commit()
    _add_payment_trigger(client)
    mock_monzo_disconnection.mock(return_value=httpx.Response(200))
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://api.monzo.com/oauth2/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "renewed-token",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "user_id": "audit-user",
                },
            )
        )
        delete_route = mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(401)
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert delete_route.call_count == 2
    assert mock_monzo_disconnection.call_count == 1
    assert _webhook_registrations(client) == [
        ("webhook_1", "acc_123", "delete_pending")
    ]


def test_disconnect_retains_delete_pending_when_refresh_returns_invalid_grant(
    client, settings, mock_monzo_disconnection
):
    from app.services.token_crypto import encrypt_token

    pair = login(client, settings)
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, "audit-user")
        credential.refresh_token = encrypt_token("refresh-1", settings)
        session.commit()
    _add_payment_trigger(client)
    mock_monzo_disconnection.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=True) as mock:
        mock.delete("https://api.monzo.com/webhooks/webhook_1").mock(
            return_value=httpx.Response(401)
        )
        mock.post("https://api.monzo.com/oauth2/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        response = client.post(
            "/disconnect", headers={"Authorization": f"Bearer {pair.access_token}"}
        )

    assert response.status_code == 204
    assert _webhook_registrations(client) == [
        ("webhook_1", "acc_123", "delete_pending")
    ]
