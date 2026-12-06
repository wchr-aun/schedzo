import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from app.services.monzo import MonzoClient, monzo_client_scope
from app.services.resources import ResourceService


def test_resource_workflow_reuses_injected_transport_and_preserves_partial_results():
    authorizations = []

    def respond(request):
        authorizations.append(request.headers["Authorization"])
        if request.url.path == "/accounts":
            return httpx.Response(
                200,
                json={
                    "accounts": [
                        {"id": "acc_a", "description": "A", "private": "ignored"},
                        {"id": "acc_b", "description": "B"},
                    ]
                },
            )
        if request.url.params["account_id"] == "acc_b":
            return httpx.Response(503, json={"message": "private upstream data"})
        return httpx.Response(
            200, json={"balance": 100, "total_balance": 100, "currency": "GBP"}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = MonzoClient(http)
            async with monzo_client_scope(client) as scoped:
                assert scoped is client
                result = await ResourceService(scoped).accounts_with_balances("first-token")
                assert result.accounts[0].balance_details.balance == 100
                assert result.accounts[1].balance_details is None
                assert "private" not in result.model_dump()["accounts"][0]
            assert not http.is_closed
            await client.get_balance("second-token", "acc_a")
        assert http.is_closed

    asyncio.run(run())
    assert authorizations == ["Bearer first-token"] * 3 + ["Bearer second-token"]


def test_owned_transport_closes_on_failure():
    async def run():
        with pytest.raises(RuntimeError, match="failed"):
            async with monzo_client_scope() as client:
                assert not client.http.is_closed
                raise RuntimeError("failed")
        assert client.http.is_closed

    asyncio.run(run())


def _run_with(respond, operation):
    requests = []

    def record(request):
        requests.append(request)
        return respond(request)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
            return await operation(MonzoClient(http))

    return asyncio.run(run()), requests


def test_webhook_methods_use_monzo_api_contract_and_mask_ids(caplog):
    from urllib.parse import parse_qs

    secret_url = "https://hooks.example.test/monzo-webhook?token=webhook-secret"

    def respond(request):
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "webhook": {
                        "id": "webhook_1",
                        "account_id": "acc_1",
                        "url": secret_url,
                    }
                },
            )
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "webhooks": [
                        {"id": "webhook_1", "account_id": "acc_1", "url": secret_url}
                    ]
                },
            )
        return httpx.Response(200, json={})

    async def operation(client):
        registered = await client.register_webhook("token", "acc_1", secret_url)
        listed = await client.list_webhooks("token", "acc_1")
        await client.delete_webhook("token", "webhook_1")
        return registered, listed

    caplog.set_level("INFO", logger="schedzo")
    (registered, listed), requests = _run_with(respond, operation)

    assert registered.webhook.id == "webhook_1"
    assert [webhook.id for webhook in listed.webhooks] == ["webhook_1"]
    assert "webhook-secret" not in repr(registered)
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/webhooks"),
        ("GET", "/webhooks"),
        ("DELETE", "/webhooks/webhook_1"),
    ]
    assert parse_qs(requests[0].content.decode()) == {
        "account_id": ["acc_1"],
        "url": [secret_url],
    }
    assert requests[1].url.params["account_id"] == "acc_1"
    assert all(
        request.headers["Authorization"] == "Bearer token" for request in requests
    )
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "webhook-secret" not in logged
    assert "webhook_1" not in logged
    assert "endpoint=/webhooks/{id}" in logged


def test_get_transaction_validates_payload_and_masks_id(caplog):
    def respond(request):
        return httpx.Response(
            200,
            json={
                "transaction": {
                    "id": "tx_1",
                    "account_id": "acc_1",
                    "amount": 1000,
                    "currency": "GBP",
                    "created": "2026-01-15T09:30:00.123Z",
                    "description": None,
                    "notes": None,
                    "scheme": "faster_payments",
                    "is_load": False,
                    "decline_reason": None,
                    "counterparty": {"name": "Sender", "account_number": "secret"},
                    "metadata": None,
                    "merchant": None,
                }
            },
        )

    caplog.set_level("INFO", logger="schedzo")
    response, requests = _run_with(
        respond, lambda client: client.get_transaction("token", "tx_1")
    )

    transaction = response.transaction
    assert requests[0].url.path == "/transactions/tx_1"
    assert (transaction.description, transaction.notes, transaction.metadata) == (
        "",
        "",
        {},
    )
    assert transaction.counterparty.name == "Sender"
    assert transaction.created == datetime(
        2026, 1, 15, 9, 30, 0, 123000, tzinfo=timezone.utc
    )
    assert "Sender" not in repr(transaction)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "tx_1" not in logged
    assert "endpoint=/transactions/{id}" in logged


@pytest.mark.parametrize(
    "operation",
    [
        lambda client: client.get_transaction("token", "../accounts"),
        lambda client: client.delete_webhook("token", "webhook/1"),
        lambda client: client.register_webhook("token", "acc?x", "https://x"),
        lambda client: client.list_webhooks("token", ""),
    ],
)
def test_webhook_and_transaction_ids_are_validated_before_requests(operation):
    with pytest.raises(ValueError, match="Invalid Monzo resource identifier"):
        _run_with(lambda request: httpx.Response(200), operation)


@pytest.mark.parametrize(
    ("respond", "error", "status_code"),
    [
        (lambda request: httpx.Response(404), "MonzoRequestError", 404),
        (lambda request: httpx.Response(401), "MonzoRequestError", 401),
        (
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("offline")),
            "MonzoUnavailableError",
            None,
        ),
    ],
)
def test_delete_webhook_raises_sanitized_errors(respond, error, status_code):
    from app.domain import monzo_errors

    with pytest.raises(getattr(monzo_errors, error)) as raised:
        _run_with(respond, lambda client: client.delete_webhook("token", "webhook_1"))
    if status_code is not None:
        assert raised.value.status_code == status_code
