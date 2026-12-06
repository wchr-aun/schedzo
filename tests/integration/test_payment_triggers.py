import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.db.models import (
    MonzoCredential,
    MonzoWebhookRegistration,
    PaymentTriggerExecution,
    PaymentTriggerRule,
)
from app.domain.connection import ConnectionStatus
from app.domain.errors import SessionAuthenticationError
from app.domain.payment_triggers import CreatePaymentTriggerCommand
from app.domain.time import UK_TIMEZONE
from app.services.monzo import MonzoClient
from app.services.oauth import OAuthService
from app.services.payment_triggers import (
    MAX_ACTIVE_TRIGGERS_PER_USER,
    PaymentTriggerService,
)
from tests.integration.test_scheduled_transfers import _save_credential, _session_token

MONZO = "https://api.monzo.com"
USER_ID = "user_test123"
FIXED_RULE = {
    "account_id": "acc_123",
    "pot_id": "pot_123",
    "amount_type": "fixed",
    "amount": 500,
}


def _pot(pot_id, *, deleted=False):
    return {
        "id": pot_id,
        "name": "Rainy Day",
        "balance": 0,
        "currency": "GBP",
        "deleted": deleted,
        "type": "default",
    }


class FakeMonzo:
    """Respx-backed Monzo API that records webhook registrations."""

    def __init__(self, mock: respx.MockRouter):
        self.tokens: list[str] = []
        self.urls: list[str] = []
        self.transactions: dict[str, dict] = {}
        # Webhooks Monzo currently has registered, by ID.
        self.webhooks: dict[str, dict] = {}
        self.pots: dict[str, list[dict]] = {
            "acc_123": [
                _pot(pot_id)
                for pot_id in ("pot_123", "pot_456", "pot_a", "pot_b", "pot_c", "pot_d")
            ]
            + [_pot("pot_deleted", deleted=True)],
            "acc_456": [_pot("pot_123"), _pot("pot_789")],
        }
        self.register = mock.post(f"{MONZO}/webhooks").mock(side_effect=self._register)
        self.list = mock.get(f"{MONZO}/webhooks").mock(side_effect=self._list)
        self.delete = mock.delete(url__regex=rf"{MONZO}/webhooks/[^/]+").mock(
            side_effect=self._delete
        )
        self.get_pots = mock.get(f"{MONZO}/pots").mock(side_effect=self._pots)
        self.transaction = mock.get(url__regex=rf"{MONZO}/transactions/[^/]+").mock(
            side_effect=self._transaction
        )
        self.deposit = mock.put(url__regex=rf"{MONZO}/pots/[^/]+/deposit").mock(
            return_value=httpx.Response(200, json={"name": "Rainy Day"})
        )
        self.feed = mock.post(f"{MONZO}/feed").mock(
            return_value=httpx.Response(200, json={})
        )

    def _register(self, request):
        form = parse_qs(request.content.decode())
        url = form["url"][0]
        self.urls.append(url)
        self.tokens.append(parse_qs(urlparse(url).query)["token"][0])
        webhook = {
            "id": f"webhook_{len(self.tokens)}",
            "account_id": form["account_id"][0],
            "url": url,
        }
        self.webhooks[webhook["id"]] = webhook
        return httpx.Response(200, json={"webhook": webhook})

    def _list(self, request):
        account_id = request.url.params["account_id"]
        return httpx.Response(
            200,
            json={
                "webhooks": [
                    webhook
                    for webhook in self.webhooks.values()
                    if webhook["account_id"] == account_id
                ]
            },
        )

    def _delete(self, request):
        self.webhooks.pop(request.url.path.rsplit("/", 1)[1], None)
        return httpx.Response(200, json={})

    def _pots(self, request):
        account_id = request.url.params["current_account_id"]
        return httpx.Response(200, json={"pots": self.pots.get(account_id, [])})

    def _transaction(self, request):
        transaction_id = request.url.path.rsplit("/", 1)[1]
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            return httpx.Response(404, json={"code": "not_found"})
        return httpx.Response(200, json={"transaction": transaction})


@pytest.fixture
def monzo():
    with respx.mock(assert_all_called=False) as mock:
        yield FakeMonzo(mock)


@pytest.fixture
def headers(client, settings):
    _save_credential(client)
    return {"Authorization": f"Bearer {_session_token(settings)}"}


# Payments in most tests arrive after their rules were created.
LATER = "2099-01-15T09:30:00.000Z"


def _transaction(transaction_id="tx_1", **changes):
    transaction = {
        "id": transaction_id,
        "account_id": "acc_123",
        "amount": 10000,
        "currency": "GBP",
        "created": LATER,
        "description": "ACME LTD SALARY",
        "notes": "",
        "scheme": "payport_faster_payments",
        "is_load": False,
        "decline_reason": "",
        "counterparty": {"name": "Acme Ltd"},
        "metadata": {},
        "category": "income",
    }
    transaction.update(changes)
    return transaction


def _deliver(client, monzo, transaction, *, token=None, event_type="transaction.created"):
    monzo.transactions.setdefault(transaction["id"], transaction)
    return client.post(
        "/monzo-webhook",
        params={"token": token if token is not None else monzo.tokens[-1]},
        json={"type": event_type, "data": transaction},
        # Monzo calls the webhook directly, without the BFF key.
        headers={"X-BFF-API-Key": ""},
    )


def _create(client, headers, **changes):
    response = client.post(
        "/payment-triggers", headers=headers, json={**FIXED_RULE, **changes}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _executions(client):
    with client.app.state.resources.session_factory() as session:
        return session.scalars(
            select(PaymentTriggerExecution).order_by(PaymentTriggerExecution.created_at)
        ).all()


def test_creating_rule_registers_webhook_with_hashed_secret_and_reuses_it(
    client, headers, monzo
):
    first = _create(client, headers, match_text="  Acme  ")
    second = _create(client, headers, amount_type="percentage", amount=None, percentage=10)

    assert first == {
        "rule_id": first["rule_id"],
        "account_id": "acc_123",
        "pot_id": "pot_123",
        "amount_type": "fixed",
        "amount": 500,
        "percentage": None,
        "match_text": "Acme",
        "min_payment_amount": None,
        "status": "active",
        "created_at": first["created_at"],
        "updated_at": first["updated_at"],
    }
    assert UUID(first["rule_id"]).version == 6
    assert datetime.fromisoformat(first["created_at"]).utcoffset() == datetime.now(
        UK_TIMEZONE
    ).utcoffset()
    assert second["percentage"] == 10 and second["amount"] is None
    assert monzo.register.call_count == 1
    request = monzo.register.calls.last.request
    assert request.headers["Authorization"] == "Bearer test-access-token"
    form = parse_qs(request.content.decode())
    assert form["account_id"] == ["acc_123"]
    assert monzo.urls[0].startswith("http://testserver/monzo-webhook?token=")
    token = monzo.tokens[0]
    assert len(token) >= 43
    with client.app.state.resources.session_factory() as session:
        registration = session.scalars(select(MonzoWebhookRegistration)).one()
        assert registration.user_id == USER_ID
        assert registration.account_id == "acc_123"
        assert registration.monzo_webhook_id == "webhook_1"
        assert registration.token_hash == sha256(token.encode()).hexdigest()
        assert token not in repr(
            [getattr(registration, column.key) for column in registration.__table__.c]
        )


def test_webhook_base_url_setting_overrides_redirect_origin(client, headers, monzo):
    from dataclasses import replace

    resources = client.app.state.resources
    object.__setattr__(
        resources,
        "settings",
        replace(resources.settings, monzo_webhook_base_url="https://hooks.example/"),
    )

    _create(client, headers)

    assert monzo.urls[0].startswith("https://hooks.example/monzo-webhook?token=")


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": None},
        {"amount": 0},
        {"amount": 2**63},
        {"amount": "500"},
        {"percentage": 10},
        {"amount_type": "percentage", "amount": None, "percentage": 0},
        {"amount_type": "percentage", "amount": None, "percentage": 101},
        {"amount_type": "percentage", "amount": None},
        {"amount_type": "percentage"},
        {"amount_type": "other"},
        {"match_text": "   "},
        {"match_text": "x" * 256},
        {"match_text": "bad\ntext"},
        {"min_payment_amount": 0},
        {"pot_id": "../pot"},
        {"account_id": ""},
        {"unexpected": True},
    ],
)
def test_create_rejects_invalid_rules_without_calling_monzo(
    client, headers, monzo, changes
):
    body = {**FIXED_RULE, **changes}
    body = {key: value for key, value in body.items() if value is not None}

    response = client.post("/payment-triggers", headers=headers, json=body)

    assert response.status_code == 422
    assert monzo.register.call_count == 0


def test_create_enforces_active_rule_quota(client, headers, monzo):
    with client.app.state.resources.session_factory() as session:
        session.add_all(
            PaymentTriggerRule(
                user_id=USER_ID,
                account_id="acc_123",
                pot_id="pot_123",
                amount_type="fixed",
                amount=1,
                status="active",
                created_at=datetime.now(timezone.utc) - timedelta(days=2),
                updated_at=datetime.now(timezone.utc),
            )
            for _ in range(MAX_ACTIVE_TRIGGERS_PER_USER)
        )
        session.commit()

    response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)

    assert response.status_code == 429
    assert response.json() == {"detail": "Payment trigger quota reached"}
    assert monzo.register.call_count == 0


@pytest.mark.parametrize(
    ("monzo_response", "status_code", "detail"),
    [
        (
            httpx.Response(403, json={"code": "forbidden.insufficient_permissions"}),
            403,
            {
                "code": "monzo_approval_required",
                "message": "You have not yet allowed access to your data. Please allow access to your data in the Monzo app.",
            },
        ),
        (httpx.Response(400, json={"message": "secret"}), 400, "Monzo request failed"),
        (httpx.Response(200, text="not json"), 502, "Monzo returned an invalid response"),
        (httpx.ConnectError("offline"), 503, "Monzo API is unreachable"),
    ],
)
def test_create_maps_webhook_registration_failures(
    client, headers, monzo, monzo_response, status_code, detail
):
    if isinstance(monzo_response, Exception):
        monzo.register.mock(side_effect=monzo_response)
    else:
        monzo.register.mock(return_value=monzo_response)

    response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)

    assert response.status_code == status_code
    assert response.json() == {"detail": detail}
    with client.app.state.resources.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(PaymentTriggerRule)) == 0
        assert (
            session.scalar(select(func.count()).select_from(MonzoWebhookRegistration))
            == 0
        )


def test_storage_failure_after_registration_deletes_new_webhook(
    client, headers, monzo, monkeypatch
):
    def fail(rule):
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr("app.services.payment_triggers._rule_details", fail)

    response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)

    assert response.status_code == 503
    assert monzo.delete.call_count == 1
    assert monzo.delete.calls.last.request.url.path == "/webhooks/webhook_1"
    with client.app.state.resources.session_factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(MonzoWebhookRegistration))
            == 0
        )


def test_registration_removes_only_untracked_webhooks_of_this_app(
    client, headers, monzo
):
    monzo.list.mock(
        return_value=httpx.Response(
            200,
            json={
                "webhooks": [
                    {
                        "id": "webhook_orphan",
                        "account_id": "acc_123",
                        "url": "http://testserver/monzo-webhook?token=lost",
                    },
                    {
                        "id": "webhook_other_app",
                        "account_id": "acc_123",
                        "url": "https://other.example/monzo-webhook?token=x",
                    },
                ]
            },
        )
    )

    _create(client, headers)

    assert [call.request.url.path for call in monzo.delete.calls] == [
        "/webhooks/webhook_orphan"
    ]
    assert monzo.register.call_count == 1


def test_webhook_deposits_fixed_amount_and_notifies(client, headers, monzo, caplog):
    rule = _create(client, headers, match_text="acme")
    caplog.set_level(logging.INFO, logger="schedzo")

    response = _deliver(client, monzo, _transaction())

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "triggered": 1}
    assert monzo.transaction.calls.last.request.headers["Authorization"] == (
        "Bearer test-access-token"
    )
    [execution] = _executions(client)
    assert execution.rule_id == rule["rule_id"]
    assert execution.monzo_transaction_id == "tx_1"
    assert execution.incoming_amount == 10000
    assert execution.deposit_amount == 500
    assert execution.status == "completed"
    assert execution.executed_at is not None
    form = parse_qs(monzo.deposit.calls.last.request.content.decode())
    assert monzo.deposit.calls.last.request.url.path == "/pots/pot_123/deposit"
    assert form == {
        "source_account_id": ["acc_123"],
        "amount": ["500"],
        "dedupe_id": [execution.execution_id],
    }
    feed = parse_qs(monzo.feed.calls.last.request.content.decode())
    assert feed["params[title]"] == ["🎉 £5.00 deposited"]
    assert feed["params[body]"] == ["Payment received → Rainy Day"]
    assert "url" not in feed
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert monzo.tokens[-1] not in logged
    assert "tx_1" not in logged and "Acme" not in logged
    assert "/transactions/{id}" in logged


def test_webhook_deposits_percentage_rounded_down(client, headers, monzo):
    _create(
        client, headers, amount_type="percentage", amount=None, percentage=10
    )

    response = _deliver(client, monzo, _transaction(amount=12345))

    assert response.json() == {"status": "processed", "triggered": 1}
    assert parse_qs(monzo.deposit.calls.last.request.content.decode())["amount"] == [
        "1234"
    ]


def test_webhook_skips_percentage_deposit_below_one_penny(client, headers, monzo):
    _create(client, headers, amount_type="percentage", amount=None, percentage=1)

    response = _deliver(client, monzo, _transaction(amount=99))

    assert response.json() == {"status": "processed", "triggered": 0}
    assert monzo.deposit.call_count == 0


def test_duplicate_deliveries_deposit_once(client, headers, monzo):
    _create(client, headers)

    first = _deliver(client, monzo, _transaction())
    settled = _deliver(client, monzo, _transaction(settled="2030-01-01T00:00:00Z"))

    assert first.json() == {"status": "processed", "triggered": 1}
    assert settled.json() == {"status": "processed", "triggered": 0}
    assert monzo.deposit.call_count == 1
    assert len(_executions(client)) == 1


def test_matching_rules_run_in_creation_order_and_respect_criteria(
    client, headers, monzo
):
    first = _create(client, headers, pot_id="pot_a", amount=100)
    second = _create(client, headers, pot_id="pot_b", amount=200, match_text="Acme")
    _create(client, headers, pot_id="pot_c", amount=300, match_text="Payroll")
    _create(client, headers, pot_id="pot_d", amount=400, min_payment_amount=10001)

    response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 2}
    assert [call.request.url.path for call in monzo.deposit.calls] == [
        "/pots/pot_a/deposit",
        "/pots/pot_b/deposit",
    ]
    assert [execution.rule_id for execution in _executions(client)] == [
        first["rule_id"],
        second["rule_id"],
    ]


@pytest.mark.parametrize("field", ["description", "notes"])
def test_match_text_checks_payment_reference(client, headers, monzo, field):
    _create(client, headers, match_text="RENT share")
    transaction = _transaction(
        description="", notes="", counterparty={"name": "Flatmate"}
    )
    transaction[field] = "Jan rent SHARE"

    response = _deliver(client, monzo, transaction)

    assert response.json()["triggered"] == 1


def test_rules_match_authoritative_transaction_not_payload(client, headers, monzo):
    _create(client, headers, match_text="Acme")
    monzo.transactions["tx_1"] = _transaction(
        description="Refund", counterparty={"name": "Someone"}
    )

    response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 0}
    assert monzo.deposit.call_count == 0


@pytest.mark.parametrize(
    "authoritative",
    [
        _transaction(account_id="acc_other"),
        _transaction(amount=-500),
        _transaction(scheme="uk_retail_pot", metadata={"pot_id": "pot_123"}),
        _transaction(transaction_id="tx_other"),
        None,
    ],
)
def test_unverified_transactions_are_ignored(client, headers, monzo, authoritative):
    _create(client, headers)
    if authoritative is not None:
        monzo.transactions["tx_1"] = authoritative
    else:
        monzo.transaction.mock(return_value=httpx.Response(404))

    response = _deliver(client, monzo, _transaction())

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.deposit.call_count == 0


@pytest.mark.parametrize(
    "payload",
    [
        _transaction(amount=-500),
        _transaction(amount=0),
        _transaction(scheme="uk_retail_pot", metadata={"pot_id": "pot_123"}),
        _transaction(scheme="uk_business_pot"),
        _transaction(metadata={"pot_account_id": "acc_pot"}),
        _transaction(scheme="mastercard"),
        _transaction(scheme="topup"),
        _transaction(is_load=True),
        _transaction(decline_reason="INSUFFICIENT_FUNDS"),
    ],
)
def test_non_incoming_payments_are_ignored_without_fetching(
    client, headers, monzo, payload
):
    _create(client, headers)

    response = _deliver(client, monzo, payload)

    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.transaction.call_count == 0
    assert monzo.deposit.call_count == 0


def test_pot_deposit_made_by_a_rule_does_not_trigger_again(client, headers, monzo):
    _create(client, headers)
    _deliver(client, monzo, _transaction())

    pot_deposit = _transaction(
        "tx_pot",
        amount=-500,
        scheme="uk_retail_pot",
        metadata={"pot_id": "pot_123", "trigger": "pot_deposit"},
    )
    response = _deliver(client, monzo, pot_deposit)

    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.deposit.call_count == 1


@pytest.mark.parametrize("token", [None, "", "wrong-token", "x" * 600])
def test_webhook_rejects_missing_or_unknown_token(client, headers, monzo, token):
    _create(client, headers)
    params = {} if token is None else {"token": token}

    response = client.post(
        "/monzo-webhook",
        params=params,
        json={"type": "transaction.created", "data": _transaction()},
        headers={"X-BFF-API-Key": ""},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid webhook token"}
    assert monzo.transaction.call_count == 0


def test_malformed_body_with_invalid_token_is_unauthorized(client, monzo):
    response = client.post(
        "/monzo-webhook?token=nope",
        content=b"{not json",
        headers={"X-BFF-API-Key": "", "Content-Type": "application/json"},
    )

    assert response.status_code == 401


def test_webhook_rejects_event_for_another_account(client, headers, monzo):
    _create(client, headers)

    response = _deliver(client, monzo, _transaction(account_id="acc_other"))

    assert response.status_code == 403
    assert response.json() == {"detail": "Webhook account mismatch"}
    assert monzo.transaction.call_count == 0


@pytest.mark.parametrize(
    "body",
    [
        b"{not json",
        b"[]",
        b'{"type": "transaction.created"}',
        b'{"type": "transaction.created", "data": {"id": "tx_1"}}',
        b'{"type": "transaction.updated", "data": {}}',
        b"[" * 5000 + b"]" * 5000,
    ],
)
def test_malformed_or_unsupported_events_are_ignored(client, headers, monzo, body):
    _create(client, headers)

    response = client.post(
        "/monzo-webhook",
        params={"token": monzo.tokens[-1]},
        content=body,
        headers={"X-BFF-API-Key": "", "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.transaction.call_count == 0


def test_events_without_active_rules_or_connection_are_ignored(client, headers, monzo):
    rule = _create(client, headers)
    with client.app.state.resources.session_factory() as session:
        session.get(MonzoCredential, USER_ID).connection_status = (
            ConnectionStatus.REVOCATION_PENDING
        )
        session.commit()
    assert _deliver(client, monzo, _transaction()).json()["status"] == "ignored"

    with client.app.state.resources.session_factory() as session:
        session.get(MonzoCredential, USER_ID).connection_status = (
            ConnectionStatus.CONNECTED
        )
        session.get(PaymentTriggerRule, rule["rule_id"]).status = "deactivated"
        session.commit()
    assert _deliver(client, monzo, _transaction()).json()["status"] == "ignored"
    assert monzo.transaction.call_count == 0


@pytest.mark.parametrize(
    "failure",
    [httpx.Response(503), httpx.Response(429), httpx.ConnectError("offline")],
)
def test_transient_verification_failure_returns_503_for_monzo_retry(
    client, headers, monzo, failure
):
    _create(client, headers)
    if isinstance(failure, Exception):
        monzo.transaction.mock(side_effect=failure)
    else:
        monzo.transaction.mock(return_value=failure)

    response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    assert response.json() == {"detail": "Payment trigger processing is unavailable"}
    assert monzo.deposit.call_count == 0

    monzo.transaction.mock(side_effect=monzo._transaction)
    retried = _deliver(client, monzo, _transaction())
    assert retried.json() == {"status": "processed", "triggered": 1}


def test_failed_deposit_is_recorded_notified_and_not_retried(client, headers, monzo):
    _create(client, headers)
    monzo.deposit.mock(return_value=httpx.Response(400, json={"message": "no funds"}))

    response = _deliver(client, monzo, _transaction())
    retried = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 1}
    assert retried.json() == {"status": "processed", "triggered": 0}
    [execution] = _executions(client)
    assert execution.status == "failed"
    assert monzo.deposit.call_count == 1
    feed = parse_qs(monzo.feed.calls.last.request.content.decode())
    assert feed["params[title]"] == ["❌ £5.00 deposit failed"]
    assert feed["params[body]"] == ["Payment received → Pot"]
    assert feed["url"] == [
        "https://monzo-scheduler-ui.vercel.app/account/acc_123/pot/pot_123"
    ]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(429),
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(408),
        httpx.ConnectError("offline"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_transient_deposit_failure_stays_running_and_redelivery_resumes_it(
    client, headers, monzo, failure
):
    rule = _create(client, headers)
    if isinstance(failure, Exception):
        monzo.deposit.mock(side_effect=failure)
    else:
        monzo.deposit.mock(return_value=failure)

    response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    assert response.json() == {"detail": "Payment trigger processing is unavailable"}
    [execution] = _executions(client)
    assert execution.status == "running"
    assert monzo.feed.call_count == 0

    # The rule's amount changes before Monzo retries; the claimed deposit keeps
    # its amount and deduplication ID.
    client.patch(
        f"/payment-triggers/{rule['rule_id']}", headers=headers, json={"amount": 900}
    )
    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    retried = _deliver(client, monzo, _transaction())

    assert retried.status_code == 200
    assert retried.json() == {"status": "processed", "triggered": 1}
    forms = [parse_qs(call.request.content.decode()) for call in monzo.deposit.calls]
    assert len(forms) == 2
    assert forms[0] == forms[1] == {
        "source_account_id": ["acc_123"],
        "amount": ["500"],
        "dedupe_id": [execution.execution_id],
    }
    [completed] = _executions(client)
    assert completed.execution_id == execution.execution_id
    assert completed.status == "completed"
    assert monzo.feed.call_count == 1
    assert _deliver(client, monzo, _transaction()).json()["triggered"] == 0
    assert monzo.deposit.call_count == 2


@pytest.mark.parametrize(
    "rejection",
    [
        httpx.Response(400, json={"code": "bad_request.insufficient_funds"}),
        httpx.Response(403, json={"code": "forbidden"}),
        httpx.Response(404, json={"code": "not_found"}),
        httpx.Response(422),
    ],
)
def test_definitive_deposit_rejection_is_failed_and_not_retried(
    client, headers, monzo, rejection
):
    _create(client, headers)
    monzo.deposit.mock(return_value=rejection)

    response = _deliver(client, monzo, _transaction())
    retried = _deliver(client, monzo, _transaction())

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "triggered": 1}
    assert retried.json() == {"status": "processed", "triggered": 0}
    assert [execution.status for execution in _executions(client)] == ["failed"]
    assert monzo.deposit.call_count == 1


def test_interrupted_running_execution_is_resumed_on_redelivery(
    client, headers, monzo
):
    rule = _create(client, headers)
    # A crash after claiming left the execution running with its original amount.
    with client.app.state.resources.session_factory() as session:
        session.add(
            PaymentTriggerExecution(
                execution_id="interrupted-execution",
                rule_id=rule["rule_id"],
                monzo_transaction_id="tx_1",
                incoming_amount=10000,
                deposit_amount=321,
                status="running",
            )
        )
        session.commit()

    response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 1}
    assert parse_qs(monzo.deposit.calls.last.request.content.decode()) == {
        "source_account_id": ["acc_123"],
        "amount": ["321"],
        "dedupe_id": ["interrupted-execution"],
    }
    [execution] = _executions(client)
    assert (execution.execution_id, execution.status) == (
        "interrupted-execution",
        "completed",
    )


def test_partial_delivery_keeps_completed_deposits_and_resumes_the_rest(
    client, headers, monzo
):
    first = _create(client, headers, pot_id="pot_a", amount=100)
    second = _create(client, headers, pot_id="pot_b", amount=200)
    monzo.deposit.mock(
        side_effect=[
            httpx.Response(200, json={"name": "A"}),
            httpx.Response(429),
            httpx.Response(200, json={"name": "B"}),
        ]
    )

    response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    statuses = {e.rule_id: e.status for e in _executions(client)}
    assert statuses == {first["rule_id"]: "completed", second["rule_id"]: "running"}

    retried = _deliver(client, monzo, _transaction())

    assert retried.json() == {"status": "processed", "triggered": 1}
    assert [call.request.url.path for call in monzo.deposit.calls] == [
        "/pots/pot_a/deposit",
        "/pots/pot_b/deposit",
        "/pots/pot_b/deposit",
    ]
    statuses = {e.rule_id: e.status for e in _executions(client)}
    assert statuses == {first["rule_id"]: "completed", second["rule_id"]: "completed"}


def test_replayed_payment_never_runs_rules_created_after_it(client, headers, monzo):
    first = _create(client, headers, pot_id="pot_a")
    created = datetime.now(timezone.utc)
    payment = _transaction(created=created.isoformat().replace("+00:00", "Z"))
    assert _deliver(client, monzo, payment).json()["triggered"] == 1
    later = _create(client, headers, pot_id="pot_b")
    assert datetime.fromisoformat(later["created_at"]) > created

    replayed = _deliver(client, monzo, payment)

    assert replayed.json() == {"status": "processed", "triggered": 0}
    assert [call.request.url.path for call in monzo.deposit.calls] == [
        "/pots/pot_a/deposit"
    ]
    assert [execution.rule_id for execution in _executions(client)] == [
        first["rule_id"]
    ]


def test_payment_created_before_rule_does_not_trigger_it(client, headers, monzo):
    _create(client, headers)
    earlier = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

    response = _deliver(client, monzo, _transaction(created=earlier))

    assert response.json() == {"status": "processed", "triggered": 0}
    assert monzo.deposit.call_count == 0


def test_webhook_removed_while_waiting_for_the_user_lock_does_not_deposit(
    client, headers, monzo
):
    rule = _create(client, headers)
    session_factory = client.app.state.resources.session_factory

    def deactivate_during_fetch(request):
        # Simulates the rule's deletion committing before the webhook locks.
        with session_factory() as session:
            for registration in session.scalars(select(MonzoWebhookRegistration)):
                registration.status = "delete_pending"
            session.commit()
        return httpx.Response(200, json={"transaction": _transaction()})

    monzo.transaction.mock(side_effect=deactivate_during_fetch)

    response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.deposit.call_count == 0
    assert _executions(client) == []
    assert rule["status"] == "active"


def _expire_access_token(client, user_id=USER_ID):
    with client.app.state.resources.session_factory() as session:
        credential = session.get(MonzoCredential, user_id)
        credential.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()


def _token_response(access_token, user_id=USER_ID):
    return httpx.Response(
        200,
        json={
            "access_token": access_token,
            "refresh_token": f"{access_token}-refresh",
            "user_id": user_id,
            "expires_in": 3600,
        },
    )


def _bearer(token):
    return lambda request: request.headers["Authorization"] == f"Bearer {token}"


def test_rejected_access_token_is_refreshed_and_transaction_fetch_retried(
    client, headers, monzo
):
    _create(client, headers)
    authoritative = _transaction()
    monzo.transaction.mock(
        side_effect=lambda request: (
            httpx.Response(401, json={"code": "unauthorized.bad_access_token"})
            if _bearer("test-access-token")(request)
            else httpx.Response(200, json={"transaction": authoritative})
        )
    )
    with respx.mock(assert_all_called=False) as tokens:
        refresh = tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("rotated-access-token")
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, authoritative)

    assert response.json() == {"status": "processed", "triggered": 1}
    assert refresh.call_count == 1
    assert [
        call.request.headers["Authorization"] for call in monzo.transaction.calls
    ] == ["Bearer test-access-token", "Bearer rotated-access-token"]
    assert monzo.deposit.calls.last.request.headers["Authorization"] == (
        "Bearer rotated-access-token"
    )
    assert _executions(client)[0].status == "completed"


def test_token_rotated_by_another_request_is_reused_without_refreshing(
    client, headers, monzo, settings
):
    from app.services.token_crypto import encrypt_token

    _create(client, headers)
    session_factory = client.app.state.resources.session_factory

    def rotate_then_reject(request):
        # Another request rotates the token after this delivery read it.
        with session_factory() as session:
            session.get(MonzoCredential, USER_ID).access_token = encrypt_token(
                "already-rotated", settings
            )
            session.commit()
        return httpx.Response(401)

    monzo.deposit.mock(
        side_effect=lambda request: (
            rotate_then_reject(request)
            if _bearer("test-access-token")(request)
            else httpx.Response(200, json={"name": "Rainy Day"})
        )
    )
    with respx.mock(assert_all_called=False) as tokens:
        refresh = tokens.post(f"{MONZO}/oauth2/token")
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 1}
    assert refresh.call_count == 0
    deposits = [call.request for call in monzo.deposit.calls]
    assert [request.headers["Authorization"] for request in deposits] == [
        "Bearer test-access-token",
        "Bearer already-rotated",
    ]
    assert len({parse_qs(r.content.decode())["dedupe_id"][0] for r in deposits}) == 1
    assert _executions(client)[0].status == "completed"


@pytest.mark.parametrize(
    "refresh_failure", [httpx.Response(503), httpx.ConnectError("offline")]
)
def test_transient_refresh_failure_after_rejected_token_returns_503(
    client, headers, monzo, refresh_failure
):
    _create(client, headers)
    monzo.deposit.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=False) as tokens:
        route = tokens.post(f"{MONZO}/oauth2/token")
        if isinstance(refresh_failure, Exception):
            route.mock(side_effect=refresh_failure)
        else:
            route.mock(return_value=refresh_failure)
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    assert [execution.status for execution in _executions(client)] == ["running"]


def test_deposit_rejected_after_refresh_is_failed(client, headers, monzo):
    _create(client, headers)
    monzo.deposit.mock(
        side_effect=[
            httpx.Response(401),
            httpx.Response(400, json={"code": "bad_request.insufficient_funds"}),
        ]
    )
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("rotated-access-token")
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 1}
    assert monzo.deposit.call_count == 2
    assert [execution.status for execution in _executions(client)] == ["failed"]


def test_second_deposit_401_after_refresh_returns_503_for_retry(
    client, headers, monzo
):
    _create(client, headers)
    monzo.deposit.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("rotated-access-token")
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    assert monzo.deposit.call_count == 2
    assert [execution.status for execution in _executions(client)] == ["running"]


def test_feed_failure_does_not_change_deposit_outcome(client, headers, monzo):
    _create(client, headers)
    monzo.feed.mock(return_value=httpx.Response(500))

    response = _deliver(client, monzo, _transaction())

    assert response.json() == {"status": "processed", "triggered": 1}
    assert _executions(client)[0].status == "completed"


def test_list_rules_filters_paginates_and_hides_deactivated_by_default(
    client, headers, monzo
):
    first = _create(client, headers)
    second = _create(client, headers, pot_id="pot_456")
    third = _create(client, headers, account_id="acc_456")
    assert client.delete(f"/payment-triggers/{first['rule_id']}", headers=headers).status_code == 204

    default = client.get("/payment-triggers", headers=headers).json()
    deactivated = client.get(
        "/payment-triggers", headers=headers, params={"status": "deactivated"}
    ).json()
    both = client.get(
        "/payment-triggers",
        headers=headers,
        params={"status": "active,deactivated", "limit": 1, "offset": 1},
    ).json()
    by_account = client.get(
        "/payment-triggers", headers=headers, params={"account_id": "acc_456"}
    ).json()
    by_pot = client.get(
        "/payment-triggers", headers=headers, params={"pot_id": "pot_456"}
    ).json()

    assert [item["rule_id"] for item in default["items"]] == [
        third["rule_id"],
        second["rule_id"],
    ]
    assert default["total"] == 2 and default["limit"] == 50 and default["offset"] == 0
    assert [item["rule_id"] for item in deactivated["items"]] == [first["rule_id"]]
    assert deactivated["items"][0]["status"] == "deactivated"
    assert both["total"] == 3 and [item["rule_id"] for item in both["items"]] == [
        second["rule_id"]
    ]
    assert [item["rule_id"] for item in by_account["items"]] == [third["rule_id"]]
    assert [item["rule_id"] for item in by_pot["items"]] == [second["rule_id"]]


@pytest.mark.parametrize(
    "params",
    [{"status": "pending"}, {"limit": 0}, {"limit": 101}, {"offset": -1}],
)
def test_list_rules_rejects_invalid_query(client, headers, params):
    assert client.get("/payment-triggers", headers=headers, params=params).status_code == 422


def test_rule_endpoints_require_authentication(client):
    assert client.get("/payment-triggers").status_code == 401
    assert client.post("/payment-triggers", json=FIXED_RULE).status_code == 401
    assert client.patch("/payment-triggers/x", json={"amount": 1}).status_code == 401
    assert client.delete("/payment-triggers/x").status_code == 401
    assert client.get("/payment-triggers/executions").status_code == 401


def test_rule_endpoints_still_require_bff_key(client, headers):
    response = client.get(
        "/payment-triggers", headers={**headers, "X-BFF-API-Key": ""}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing BFF key"}


def test_editing_rule_changes_amount_type_and_criteria(client, headers, monzo):
    rule = _create(client, headers, match_text="Acme", min_payment_amount=1000)

    amount = client.patch(
        f"/payment-triggers/{rule['rule_id']}", headers=headers, json={"amount": 750}
    )
    switched = client.patch(
        f"/payment-triggers/{rule['rule_id']}",
        headers=headers,
        json={"amount_type": "percentage", "percentage": 25, "match_text": None},
    )
    criteria = client.patch(
        f"/payment-triggers/{rule['rule_id']}",
        headers=headers,
        json={"match_text": " Payroll ", "min_payment_amount": None},
    )

    assert amount.status_code == 200
    assert amount.json()["amount"] == 750
    assert amount.json()["match_text"] == "Acme"
    assert switched.json()["amount_type"] == "percentage"
    assert switched.json()["amount"] is None
    assert switched.json()["percentage"] == 25
    assert switched.json()["match_text"] is None
    assert switched.json()["min_payment_amount"] == 1000
    assert criteria.json()["match_text"] == "Payroll"
    assert criteria.json()["min_payment_amount"] is None
    assert criteria.json()["percentage"] == 25
    assert criteria.json()["updated_at"] >= rule["updated_at"]
    assert criteria.json()["created_at"] == rule["created_at"]
    assert monzo.register.call_count == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"amount": None},
        {"amount_type": None},
        {"percentage": 10},
        {"amount": 10, "percentage": 10},
        {"amount_type": "percentage"},
        {"amount_type": "percentage", "amount": 10},
        {"match_text": ""},
        {"min_payment_amount": 0},
        {"pot_id": "pot_456"},
    ],
)
def test_editing_rule_rejects_invalid_changes(client, headers, monzo, body):
    rule = _create(client, headers)

    response = client.patch(
        f"/payment-triggers/{rule['rule_id']}", headers=headers, json=body
    )

    assert response.status_code == 422


def test_editing_unknown_or_deactivated_rule_is_rejected(client, headers, monzo):
    rule = _create(client, headers)
    client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)

    unknown = client.patch(
        "/payment-triggers/unknown", headers=headers, json={"amount": 1}
    )
    deactivated = client.patch(
        f"/payment-triggers/{rule['rule_id']}", headers=headers, json={"amount": 1}
    )

    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "Payment trigger not found"}
    assert deactivated.status_code == 409
    assert deactivated.json() == {"detail": "Payment trigger is deactivated"}


def test_other_users_rules_are_not_visible_or_mutable(client, settings, monzo):
    _save_credential(client)
    _save_credential(client, "user_other")
    owner = {"Authorization": f"Bearer {_session_token(settings)}"}
    other = {"Authorization": f"Bearer {_session_token(settings, 'user_other')}"}
    rule = _create(client, owner)

    assert client.get("/payment-triggers", headers=other).json()["total"] == 0
    assert (
        client.patch(
            f"/payment-triggers/{rule['rule_id']}", headers=other, json={"amount": 1}
        ).status_code
        == 404
    )
    assert client.delete(f"/payment-triggers/{rule['rule_id']}", headers=other).status_code == 404
    with client.app.state.resources.session_factory() as session:
        assert session.get(PaymentTriggerRule, rule["rule_id"]).status == "active"


def test_deleting_last_rule_for_account_removes_webhook(client, headers, monzo):
    first = _create(client, headers)
    second = _create(client, headers, pot_id="pot_456")

    assert client.delete(f"/payment-triggers/{first['rule_id']}", headers=headers).status_code == 204
    assert monzo.delete.call_count == 0
    assert client.delete(f"/payment-triggers/{second['rule_id']}", headers=headers).status_code == 204

    assert monzo.delete.calls.last.request.url.path == "/webhooks/webhook_1"
    with client.app.state.resources.session_factory() as session:
        assert session.get(PaymentTriggerRule, first["rule_id"]).status == "deactivated"
        assert (
            session.scalar(select(func.count()).select_from(MonzoWebhookRegistration))
            == 0
        )
    token = monzo.tokens[-1]
    assert _deliver(client, monzo, _transaction(), token=token).status_code == 401

    _create(client, headers)
    assert monzo.register.call_count == 2


def _registrations(client):
    with client.app.state.resources.session_factory() as session:
        return [
            (registration.monzo_webhook_id, registration.status)
            for registration in session.scalars(select(MonzoWebhookRegistration))
        ]


@pytest.mark.parametrize(
    ("monzo_response", "kept"),
    [
        (httpx.Response(500), True),
        (httpx.Response(403), True),
        (httpx.ConnectError("offline"), True),
        (httpx.Response(404), False),
    ],
)
def test_webhook_removal_failure_keeps_rule_deactivated(
    client, headers, monzo, monzo_response, kept
):
    rule = _create(client, headers)
    if isinstance(monzo_response, Exception):
        monzo.delete.mock(side_effect=monzo_response)
    else:
        monzo.delete.mock(return_value=monzo_response)

    response = client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)

    assert response.status_code == 204
    with client.app.state.resources.session_factory() as session:
        assert session.get(PaymentTriggerRule, rule["rule_id"]).status == "deactivated"
    assert _registrations(client) == ([("webhook_1", "delete_pending")] if kept else [])
    if kept:
        # An unconfirmed removal cannot deliver events, and is reconciled before
        # the account's next rule: still registered, so it is removed and replaced.
        assert _deliver(client, monzo, _transaction()).status_code == 401
        monzo.delete.mock(side_effect=monzo._delete)
        _create(client, headers)
        assert monzo.delete.calls.last.request.url.path == "/webhooks/webhook_1"
        assert monzo.register.call_count == 2
        assert _registrations(client) == [("webhook_2", "active")]
        assert set(monzo.webhooks) == {"webhook_2"}


def test_lost_delete_response_is_reconciled_before_the_next_rule(
    client, headers, monzo
):
    rule = _create(client, headers)

    def delete_then_lose_response(request):
        monzo._delete(request)
        raise httpx.ReadTimeout("response lost")

    monzo.delete.mock(side_effect=delete_then_lose_response)
    assert (
        client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers).status_code
        == 204
    )
    assert _registrations(client) == [("webhook_1", "delete_pending")]
    assert monzo.webhooks == {}

    _create(client, headers)

    # Monzo no longer lists the webhook, so a fresh one is registered.
    assert monzo.delete.call_count == 1
    assert monzo.register.call_count == 2
    assert _registrations(client) == [("webhook_2", "active")]
    assert _deliver(client, monzo, _transaction()).json()["triggered"] == 1


def test_pending_webhook_monzo_refuses_to_delete_is_reactivated(
    client, headers, monzo
):
    rule = _create(client, headers)
    monzo.delete.mock(return_value=httpx.Response(403))
    client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)
    token = monzo.tokens[-1]

    _create(client, headers)

    assert monzo.register.call_count == 1
    assert _registrations(client) == [("webhook_1", "active")]
    assert _deliver(client, monzo, _transaction(), token=token).json()["triggered"] == 1


def test_pending_webhook_reconciliation_outage_fails_rule_creation(
    client, headers, monzo
):
    rule = _create(client, headers)
    monzo.delete.mock(return_value=httpx.Response(503))
    client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)

    response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)

    assert response.status_code == 503
    assert monzo.register.call_count == 1
    assert _registrations(client) == [("webhook_1", "delete_pending")]
    with client.app.state.resources.session_factory() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(PaymentTriggerRule)
                .where(PaymentTriggerRule.status == "active")
            )
            == 0
        )


@pytest.mark.parametrize(
    "refresh_failure", [httpx.Response(503), httpx.ConnectError("offline")]
)
def test_rule_is_deactivated_when_monzo_credentials_cannot_be_resolved(
    client, headers, monzo, refresh_failure
):
    rule = _create(client, headers)
    _expire_access_token(client)
    with respx.mock(assert_all_called=False) as tokens:
        route = tokens.post(f"{MONZO}/oauth2/token")
        if isinstance(refresh_failure, Exception):
            route.mock(side_effect=refresh_failure)
        else:
            route.mock(return_value=refresh_failure)
        tokens.route(host="api.monzo.com").pass_through()
        response = client.delete(
            f"/payment-triggers/{rule['rule_id']}", headers=headers
        )
        # Endpoints that need a usable Monzo connection still report the outage.
        assert client.get("/payment-triggers", headers=headers).status_code in {
            502,
            503,
        }

    assert response.status_code == 204
    with client.app.state.resources.session_factory() as session:
        assert session.get(PaymentTriggerRule, rule["rule_id"]).status == "deactivated"
    assert _registrations(client) == [("webhook_1", "delete_pending")]
    assert monzo.delete.call_count == 0


def test_rule_is_deactivated_after_monzo_disconnects_the_grant(client, headers, monzo):
    rule = _create(client, headers)
    with client.app.state.resources.session_factory() as session:
        session.get(MonzoCredential, USER_ID).connection_status = (
            ConnectionStatus.REVOCATION_PENDING
        )
        session.commit()

    response = client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)

    assert response.status_code == 204
    assert _registrations(client) == [("webhook_1", "delete_pending")]


@pytest.mark.parametrize(
    "changes",
    [
        {"pot_id": "pot_missing"},
        {"pot_id": "pot_deleted"},
        # pot_789 belongs to acc_456.
        {"pot_id": "pot_789"},
        {"account_id": "acc_empty"},
    ],
)
def test_create_rejects_unknown_deleted_or_other_account_pots(
    client, headers, monzo, changes
):
    response = client.post(
        "/payment-triggers", headers=headers, json={**FIXED_RULE, **changes}
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "pot_id must be an open pot of account_id"}
    assert monzo.get_pots.calls.last.request.url.params["current_account_id"] == (
        changes.get("account_id", "acc_123")
    )
    assert monzo.register.call_count == 0
    assert monzo.list.call_count == 0
    with client.app.state.resources.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(PaymentTriggerRule)) == 0


def test_create_maps_pot_lookup_failure(client, headers, monzo):
    monzo.get_pots.mock(return_value=httpx.Response(503))

    response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)

    assert response.status_code == 503
    assert monzo.register.call_count == 0


def test_deleting_unknown_rule_returns_404_and_repeat_delete_is_idempotent(
    client, headers, monzo
):
    rule = _create(client, headers)

    assert client.delete("/payment-triggers/unknown", headers=headers).status_code == 404
    assert client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers).status_code == 204
    assert client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers).status_code == 204


def test_list_executions_filters_and_includes_rule_destination(client, headers, monzo):
    first = _create(client, headers)
    second = _create(client, headers, pot_id="pot_456", amount=200)
    _deliver(client, monzo, _transaction("tx_1"))
    monzo.deposit.mock(return_value=httpx.Response(400))
    _deliver(client, monzo, _transaction("tx_2"))

    everything = client.get("/payment-triggers/executions", headers=headers).json()
    failed = client.get(
        "/payment-triggers/executions", headers=headers, params={"status": "failed"}
    ).json()
    by_rule = client.get(
        "/payment-triggers/executions",
        headers=headers,
        params={"rule_id": second["rule_id"], "limit": 1},
    ).json()
    by_pot = client.get(
        "/payment-triggers/executions", headers=headers, params={"pot_id": "pot_456"}
    ).json()
    by_account = client.get(
        "/payment-triggers/executions",
        headers=headers,
        params={"account_id": "acc_other"},
    ).json()

    assert everything["total"] == 4
    assert [item["monzo_transaction_id"] for item in everything["items"]] == [
        "tx_2",
        "tx_2",
        "tx_1",
        "tx_1",
    ]
    item = everything["items"][-1]
    assert item == {
        "execution_id": item["execution_id"],
        "rule_id": first["rule_id"],
        "account_id": "acc_123",
        "pot_id": "pot_123",
        "monzo_transaction_id": "tx_1",
        "incoming_amount": 10000,
        "deposit_amount": 500,
        "status": "completed",
        "created_at": item["created_at"],
        "executed_at": item["executed_at"],
    }
    assert datetime.fromisoformat(item["executed_at"]).utcoffset() == datetime.now(
        UK_TIMEZONE
    ).utcoffset()
    assert failed["total"] == 2
    assert {item["status"] for item in failed["items"]} == {"failed"}
    assert by_rule["total"] == 2 and len(by_rule["items"]) == 1
    assert by_rule["items"][0]["monzo_transaction_id"] == "tx_2"
    assert by_pot["total"] == 2
    assert by_account["total"] == 0
    assert (
        client.get(
            "/payment-triggers/executions", headers=headers, params={"status": "done"}
        ).status_code
        == 422
    )


def test_revoked_session_cannot_create_rule_inside_lock(client, settings, monzo):
    _save_credential(client)
    resources = client.app.state.resources
    service = PaymentTriggerService(
        resources.monzo_client, resources.session_factory, resources.settings
    )
    token = _session_token(settings)
    with resources.session_factory() as session:
        session.get(MonzoCredential, USER_ID).session_version = 1
        session.commit()

    with pytest.raises(SessionAuthenticationError):
        asyncio.run(
            service.create_rule(
                USER_ID,
                "test-access-token",
                CreatePaymentTriggerCommand(
                    account_id="acc_123", pot_id="pot_123", amount_type="fixed", amount=1
                ),
                session_token=token,
            )
        )
    assert monzo.register.call_count == 0


def _monzo_transaction(transaction_id, **fields):
    """A `GET /transactions/{id}` body shaped like Monzo's, with extra fields."""
    transaction = {
        "id": transaction_id,
        "created": LATER,
        "updated": LATER,
        "settled": "",
        "account_id": "acc_123",
        "user_id": "user_00009Ab",
        "amount": 250000,
        "local_amount": 250000,
        "currency": "GBP",
        "local_currency": "GBP",
        "account_balance": 0,
        "description": "ACME LTD PAYROLL",
        "notes": "",
        "category": "income",
        "is_load": False,
        "merchant": None,
        "metadata": {},
        "attachments": None,
        "counterparty": {
            "name": "ACME LTD",
            "account_number": "12345678",
            "sort_code": "040004",
        },
        "dedupe_id": f"dedupe-{transaction_id}",
        "originator": False,
        "include_in_spending": False,
        "scheme": "bacs",
    }
    transaction.update(fields)
    return transaction


def _webhook_envelope(transaction, *omitted):
    """Monzo's `transaction.created` webhook body, optionally omitting fields."""
    data = {key: value for key, value in transaction.items() if key not in omitted}
    return {"type": "transaction.created", "data": data}


INCOMING_PAYMENTS = {
    "bacs": _monzo_transaction("tx_bacs"),
    "payport_faster_payments": _monzo_transaction(
        "tx_fps",
        scheme="payport_faster_payments",
        description="Rent share",
        counterparty={"name": "Jordan Example", "sort_code": "040004"},
    ),
    "faster_payments": _monzo_transaction(
        "tx_fp", scheme="faster_payments", counterparty={"name": "Acme Ltd"}
    ),
    "p2p_payment": _monzo_transaction(
        "tx_p2p",
        scheme="p2p_payment",
        description="Dinner",
        counterparty={"name": "Sam Example", "user_id": "user_00009Xy"},
    ),
}
NOT_INCOMING_PAYMENTS = {
    "card_refund": _monzo_transaction(
        "tx_refund",
        scheme="mastercard",
        amount=1999,
        description="AMAZON REFUND",
        merchant="merch_00009Q",
        counterparty={},
        category="shopping",
    ),
    "account_interest": _monzo_transaction(
        "tx_interest",
        scheme="account_interest",
        amount=123,
        description="Interest",
        counterparty={},
    ),
    "instalment_loan": _monzo_transaction(
        "tx_loan",
        scheme="instalment_loan",
        amount=500000,
        description="Monzo Loan",
        counterparty={},
    ),
    "non_gbp": _monzo_transaction(
        "tx_eur", scheme="sepa", currency="EUR", local_currency="EUR"
    ),
    "pot_withdrawal": _monzo_transaction(
        "tx_pot_out",
        scheme="uk_retail_pot",
        amount=5000,
        description="pot_00009Rainy",
        metadata={"pot_id": "pot_123", "trigger": "user", "pot_account_id": "acc_pot"},
        counterparty={},
    ),
    "pot_deposit": _monzo_transaction(
        "tx_pot_in",
        scheme="uk_retail_pot",
        amount=-500,
        description="pot_00009Rainy",
        metadata={"pot_id": "pot_123", "pot_account_id": "acc_pot"},
        counterparty={},
    ),
}


@pytest.mark.parametrize("omitted", [(), ("scheme", "currency", "metadata")])
@pytest.mark.parametrize("name", list(INCOMING_PAYMENTS))
def test_supported_incoming_payment_schemes_trigger_deposits(
    client, headers, monzo, name, omitted
):
    _create(client, headers)
    transaction = INCOMING_PAYMENTS[name]
    monzo.transactions[transaction["id"]] = transaction

    response = client.post(
        "/monzo-webhook",
        params={"token": monzo.tokens[-1]},
        json=_webhook_envelope(transaction, *omitted),
        headers={"X-BFF-API-Key": ""},
    )

    assert response.json() == {"status": "processed", "triggered": 1}
    assert monzo.transaction.call_count == 1
    assert monzo.deposit.call_count == 1


@pytest.mark.parametrize("name", list(NOT_INCOMING_PAYMENTS))
def test_unsupported_credits_are_ignored(client, headers, monzo, name):
    _create(client, headers)
    transaction = NOT_INCOMING_PAYMENTS[name]
    monzo.transactions[transaction["id"]] = transaction

    full = client.post(
        "/monzo-webhook",
        params={"token": monzo.tokens[-1]},
        json=_webhook_envelope(transaction),
        headers={"X-BFF-API-Key": ""},
    )
    # A summary without the identifying fields is decided by the fetched transaction.
    minimal = client.post(
        "/monzo-webhook",
        params={"token": monzo.tokens[-1]},
        json=_webhook_envelope(
            transaction, "scheme", "currency", "metadata", "amount"
        ),
        headers={"X-BFF-API-Key": ""},
    )

    assert full.json() == {"status": "ignored", "triggered": 0}
    assert minimal.json() == {"status": "ignored", "triggered": 0}
    # Only the minimal summary needed the authoritative transaction.
    assert monzo.transaction.call_count == 1
    assert monzo.deposit.call_count == 0


@pytest.mark.parametrize("bff_key", ["", "test-bff-api-key-that-is-long-enough-for-tests"])
@pytest.mark.parametrize("path", ["/monzo-webhook/", "/monzo-webhook//"])
def test_webhook_path_variants_never_redirect_or_echo_the_token(
    client, headers, monzo, bff_key, path
):
    _create(client, headers)
    token = monzo.tokens[-1]

    response = client.post(
        f"{path}?token={token}",
        json={"type": "transaction.created", "data": _transaction()},
        headers={"X-BFF-API-Key": bff_key},
        follow_redirects=False,
    )

    assert response.status_code == 404
    assert "location" not in response.headers
    assert token not in response.text
    assert token not in str(response.headers)
    assert monzo.transaction.call_count == 0


def _run_in_own_event_loop(scenario, timeout=10):
    """Run a coroutine in a fresh loop; a blocked loop fails instead of hanging."""
    errors = []

    def run():
        try:
            asyncio.run(scenario())
        except BaseException as exc:  # noqa: BLE001 -- reported by the test
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    assert not worker.is_alive(), "the event loop was blocked"
    if errors:
        raise errors[0]


def test_oauth_login_completes_while_a_webhook_holds_the_user_lock(
    client, headers, monzo
):
    _create(client, headers)
    resources = client.app.state.resources
    token = monzo.tokens[-1]
    monzo.transactions["tx_1"] = _transaction()
    outcome = {}

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_deposit(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"name": "Rainy Day"})

        monzo.deposit.mock(side_effect=slow_deposit)
        async with httpx.AsyncClient() as http:
            monzo_client = MonzoClient(http)
            payments = PaymentTriggerService(
                monzo_client, resources.session_factory, resources.settings
            )
            oauth = OAuthService(
                monzo_client, resources.session_factory, resources.settings
            )
            # The webhook holds the user's lock while its deposit is in flight.
            webhook = asyncio.create_task(
                payments.process_webhook(token, "transaction.created", _transaction())
            )
            await asyncio.wait_for(entered.wait(), 5)
            login = asyncio.create_task(oauth.complete_monzo_login("auth-code"))
            await asyncio.sleep(0.1)
            outcome["login_waited"] = not login.done()
            release.set()
            outcome["webhook"] = await asyncio.wait_for(webhook, 5)
            outcome["login"] = await asyncio.wait_for(login, 5)

    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("fresh-access-token")
        )
        tokens.route(host="api.monzo.com").pass_through()
        _run_in_own_event_loop(scenario)

    assert outcome["login_waited"]
    assert outcome["webhook"].status == "processed"
    assert outcome["webhook"].triggered == 1
    assert outcome["login"].access_token
    assert [execution.status for execution in _executions(client)] == ["completed"]


def test_joint_account_holders_creating_first_rules_concurrently_keep_both_webhooks(
    client, settings, monzo
):
    _save_credential(client)
    _save_credential(client, "user_other")
    resources = client.app.state.resources
    register = monzo._register

    async def slow_register(request):
        # Monzo has the webhook before its registration is saved locally.
        response = register(request)
        await asyncio.sleep(0.05)
        return response

    monzo.register.mock(side_effect=slow_register)
    results = []

    async def scenario():
        command = CreatePaymentTriggerCommand(
            account_id="acc_123", pot_id="pot_123", amount_type="fixed", amount=500
        )
        async with httpx.AsyncClient() as http:
            service = PaymentTriggerService(
                MonzoClient(http), resources.session_factory, resources.settings
            )
            results.extend(
                await asyncio.gather(
                    service.create_rule(USER_ID, "token-a", command),
                    service.create_rule("user_other", "token-b", command),
                )
            )

    _run_in_own_event_loop(scenario)

    assert len(results) == 2
    assert monzo.delete.call_count == 0
    assert set(monzo.webhooks) == {"webhook_1", "webhook_2"}
    with resources.session_factory() as session:
        registrations = {
            (registration.user_id, registration.monzo_webhook_id, registration.status)
            for registration in session.scalars(select(MonzoWebhookRegistration))
        }
    assert {webhook_id for _, webhook_id, _ in registrations} == {
        "webhook_1",
        "webhook_2",
    }
    assert {user for user, _, _ in registrations} == {USER_ID, "user_other"}
    assert {status for _, _, status in registrations} == {"active"}
    for token in monzo.tokens:
        assert _deliver(client, monzo, _transaction(), token=token).json() == {
            "status": "processed",
            "triggered": 1,
        }


def test_retryable_failure_on_first_rule_does_not_strand_second_rule_and_deactivation_finalizes_running(
    client, headers, monzo
):
    first = _create(client, headers, pot_id="pot_123", amount=500)
    second = _create(client, headers, pot_id="pot_456", amount=700)

    def deposit_side_effect(request):
        if "/pots/pot_123/deposit" in str(request.url):
            return httpx.Response(503, json={"code": "internal_error"})
        return httpx.Response(200, json={"name": "Second Pot"})

    monzo.deposit.mock(side_effect=deposit_side_effect)

    response = _deliver(client, monzo, _transaction())
    assert response.status_code == 503

    executions = {e.rule_id: e for e in _executions(client)}
    assert executions[first["rule_id"]].status == "running"
    assert executions[first["rule_id"]].executed_at is None
    assert executions[second["rule_id"]].status == "completed"
    assert executions[second["rule_id"]].executed_at is not None

    deleted = client.delete(
        f"/payment-triggers/{first['rule_id']}", headers=headers
    )
    assert deleted.status_code == 204
    executions_after_delete = {e.rule_id: e for e in _executions(client)}
    assert executions_after_delete[first["rule_id"]].status == "unknown"
    assert executions_after_delete[first["rule_id"]].executed_at is None

    # The unknown status is queryable via the executions API.
    listed = client.get(
        "/payment-triggers/executions",
        headers=headers,
        params={"status": "unknown"},
    )
    assert listed.status_code == 200
    assert [item["rule_id"] for item in listed.json()["items"]] == [first["rule_id"]]


def test_second_transaction_fetch_401_after_refresh_returns_503_for_retry(
    client, headers, monzo
):
    _create(client, headers)
    monzo.transaction.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("rotated-access-token")
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction())

    assert response.status_code == 503
    assert monzo.transaction.call_count == 2
    assert _executions(client) == []


@pytest.mark.parametrize("monzo_active_winner", ["login", "refresh"])
def test_in_flight_refresh_and_concurrent_oauth_login_store_token_monzo_accepts(
    client, settings, monzo, monzo_active_winner
):
    from app.services.monzo import MonzoClient
    from app.services.monzo_credentials import refresh_rejected_monzo_access_token
    from app.services.oauth import OAuthService
    from app.services.token_crypto import decrypt_token

    _save_credential(client)
    resources = client.app.state.resources
    with resources.session_factory() as session:
        stored_access = decrypt_token(
            session.get(MonzoCredential, USER_ID).access_token, settings
        )

    expected_token = (
        "fresh-login-token"
        if monzo_active_winner == "login"
        else "refreshed-token"
    )
    login_pair_holder = {}

    async def scenario():
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()

        async def oauth_token_side_effect(request):
            body = request.content.decode()
            if "grant_type=refresh_token" in body:
                refresh_started.set()
                await release_refresh.wait()
                return _token_response("refreshed-token")
            return _token_response("fresh-login-token")

        def whoami_side_effect(request):
            if request.headers.get("Authorization") == f"Bearer {expected_token}":
                return httpx.Response(
                    200, json={"authenticated": True, "user_id": USER_ID}
                )
            return httpx.Response(401, json={"code": "unauthorized.bad_access_token"})

        with respx.mock(assert_all_called=False) as tokens:
            tokens.post(f"{MONZO}/oauth2/token").mock(
                side_effect=oauth_token_side_effect
            )
            tokens.get(f"{MONZO}/ping/whoami").mock(side_effect=whoami_side_effect)
            async with httpx.AsyncClient() as http:
                monzo_client = MonzoClient(http)
                oauth = OAuthService(
                    monzo_client, resources.session_factory, resources.settings
                )
                refresh_task = asyncio.create_task(
                    refresh_rejected_monzo_access_token(
                        USER_ID,
                        resources.session_factory,
                        resources.settings,
                        stored_access,
                        client=monzo_client,
                    )
                )
                await asyncio.wait_for(refresh_started.wait(), 5)
                login_task = asyncio.create_task(oauth.complete_monzo_login("auth-code"))
                await asyncio.sleep(0.05)
                assert not login_task.done()
                release_refresh.set()
                _, login_pair = await asyncio.wait_for(
                    asyncio.gather(refresh_task, login_task), 5
                )
                login_pair_holder["pair"] = login_pair

    _run_in_own_event_loop(scenario)

    assert login_pair_holder["pair"].access_token
    with resources.session_factory() as session:
        credential = session.get(MonzoCredential, USER_ID)
        assert decrypt_token(credential.access_token, settings) == expected_token
        assert (
            decrypt_token(credential.refresh_token, settings)
            == f"{expected_token}-refresh"
        )


def test_background_recovery_resumes_running_executions_without_webhook_redelivery(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )

    response = _deliver(client, monzo, _transaction())
    assert response.status_code == 503
    [pending] = _executions(client)
    assert pending.status == "running"
    assert pending.executed_at is None
    assert monzo.deposit.call_count == 1

    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    resources = client.app.state.resources
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory, resources.settings, min_age=timedelta(0)
    )

    assert recovered == 1
    assert monzo.deposit.call_count == 2
    retried_form = parse_qs(monzo.deposit.calls.last.request.content.decode())
    assert retried_form["dedupe_id"] == [pending.execution_id]
    assert retried_form["amount"] == ["500"]
    [completed] = _executions(client)
    assert completed.status == "completed"
    assert completed.executed_at is not None


def test_background_recovery_marks_expired_or_disconnected_running_executions_unknown(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    rule = _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_expired")).status_code == 503
    monzo.deposit.reset()

    resources = client.app.state.resources
    with resources.session_factory() as session:
        execution = session.scalar(
            select(PaymentTriggerExecution).where(
                PaymentTriggerExecution.monzo_transaction_id == "tx_expired"
            )
        )
        execution.created_at = datetime.now(timezone.utc) - timedelta(hours=25)
        session.commit()

    recovered = recover_unresolved_payment_triggers(
        resources.session_factory, resources.settings, min_age=timedelta(0)
    )
    assert recovered == 0
    assert monzo.deposit.call_count == 0
    [expired] = _executions(client)
    assert expired.status == "unknown"
    assert expired.executed_at is None

    # Also confirm disconnect marks unresolved executions unknown rather than failed.
    assert _deliver(client, monzo, _transaction("tx_disconnect")).status_code == 503
    monzo.deposit.reset()
    with respx.mock(assert_all_called=False) as logout:
        logout.post(f"{MONZO}/oauth2/logout").mock(return_value=httpx.Response(200, json={}))
        logout.route(host="api.monzo.com").pass_through()
        disconnected = client.post("/disconnect", headers=headers)
    assert disconnected.status_code == 204
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_disconnect"].status == "unknown"
    assert by_tx["tx_disconnect"].executed_at is None
    assert by_tx["tx_disconnect"].rule_id == rule["rule_id"]


def test_upstream_redirect_on_deposit_and_webhook_delete_are_not_treated_as_success(
    client, headers, monzo
):
    rule = _create(client, headers)
    monzo.deposit.mock(
        return_value=httpx.Response(307, headers={"Location": "https://example.test"})
    )
    response = _deliver(client, monzo, _transaction())
    assert response.status_code == 503
    assert [e.status for e in _executions(client)] == ["running"]

    monzo.delete.mock(
        return_value=httpx.Response(307, headers={"Location": "https://example.test"})
    )
    deleted = client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers)
    assert deleted.status_code == 204
    assert [e.status for e in _executions(client)] == ["unknown"]
    with client.app.state.resources.session_factory() as session:
        registration = session.scalar(select(MonzoWebhookRegistration))
        assert registration is not None
        assert registration.status == "delete_pending"


@pytest.mark.parametrize("upstream_status", [304, 307])
def test_upstream_3xx_on_provider_lookup_maps_to_502(
    client, headers, monzo, upstream_status
):
    monzo.get_pots.mock(
        return_value=httpx.Response(
            upstream_status, headers={"Location": "https://example.test"}
        )
    )
    create_response = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)
    assert create_response.status_code == 502
    assert create_response.json() == {"detail": "Monzo returned an invalid response"}

    pots_response = client.get(
        "/pots", headers=headers, params={"current_account_id": "acc_123"}
    )
    assert pots_response.status_code == 502
    assert pots_response.json() == {"detail": "Monzo returned an invalid response"}


def test_background_recovery_resumes_multiple_payments_for_same_rule(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_multi_1")).status_code == 503
    assert _deliver(client, monzo, _transaction("tx_multi_2")).status_code == 503

    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    resources = client.app.state.resources
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory, resources.settings, min_age=timedelta(0)
    )

    assert recovered == 2
    assert [e.status for e in _executions(client)] == ["completed", "completed"]


def test_webhook_redelivery_enforces_24h_recovery_window(client, headers, monzo):
    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_old_retry")).status_code == 503
    monzo.deposit.reset()

    with client.app.state.resources.session_factory() as session:
        execution = session.scalar(
            select(PaymentTriggerExecution).where(
                PaymentTriggerExecution.monzo_transaction_id == "tx_old_retry"
            )
        )
        execution.created_at = datetime.now(timezone.utc) - timedelta(hours=25)
        session.commit()

    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    response = _deliver(client, monzo, _transaction("tx_old_retry"))

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "triggered": 0}
    assert monzo.deposit.call_count == 0
    [execution] = _executions(client)
    assert execution.status == "unknown"
    assert execution.executed_at is None


def test_rejected_retry_after_transient_error_marks_unknown_without_failure_feed(
    client, headers, monzo
):
    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_ambiguous")).status_code == 503
    assert monzo.feed.call_count == 0

    monzo.deposit.mock(return_value=httpx.Response(403, json={"code": "forbidden"}))
    retried = _deliver(client, monzo, _transaction("tx_ambiguous"))

    assert retried.status_code == 200
    assert retried.json() == {"status": "processed", "triggered": 0}
    [execution] = _executions(client)
    assert execution.status == "unknown"
    assert execution.executed_at is None
    assert monzo.feed.call_count == 0


def test_oauth_login_overlapping_disconnect_cleanup_refuses_to_save_inactive_token(
    client, settings, monzo
):
    from app.domain.errors import OAuthLoginConflictError
    from app.services.disconnection import _revoke_with_client
    from app.services.monzo import MonzoClient
    from app.services.monzo_credentials import monzo_refresh_lock
    from app.services.oauth import OAuthService
    from app.services.user_locks import hold_lock, user_execution_lock

    _save_credential(client)
    resources = client.app.state.resources
    with resources.session_factory() as session:
        credential = session.get(MonzoCredential, USER_ID)
        credential.connection_status = ConnectionStatus.REVOCATION_PENDING
        credential.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()

    async def scenario():
        disconnect_refresh_started = asyncio.Event()
        release_disconnect = asyncio.Event()

        async def oauth_token_side_effect(request):
            body = request.content.decode()
            if "grant_type=refresh_token" in body:
                disconnect_refresh_started.set()
                await release_disconnect.wait()
                return _token_response("disconnect-refreshed-token")
            return _token_response("superseded-login-token")

        with respx.mock(assert_all_called=False) as tokens:
            tokens.post(f"{MONZO}/oauth2/token").mock(
                side_effect=oauth_token_side_effect
            )
            tokens.post(f"{MONZO}/oauth2/logout").mock(
                return_value=httpx.Response(200, json={})
            )
            tokens.get(f"{MONZO}/ping/whoami").mock(
                return_value=httpx.Response(
                    401, json={"code": "unauthorized.bad_access_token"}
                )
            )
            async with httpx.AsyncClient() as http:
                monzo_client = MonzoClient(http)
                oauth = OAuthService(
                    monzo_client, resources.session_factory, resources.settings
                )

                async def run_disconnect():
                    async with (
                        hold_lock(user_execution_lock(USER_ID)),
                        hold_lock(monzo_refresh_lock(USER_ID)),
                    ):
                        await _revoke_with_client(
                            USER_ID,
                            resources.session_factory,
                            resources.settings,
                            monzo_client,
                        )

                disconnect_task = asyncio.create_task(run_disconnect())
                await asyncio.wait_for(disconnect_refresh_started.wait(), 5)
                login_task = asyncio.create_task(oauth.complete_monzo_login("auth-code"))
                await asyncio.sleep(0.05)
                release_disconnect.set()
                await asyncio.wait_for(disconnect_task, 5)
                with pytest.raises(OAuthLoginConflictError):
                    await asyncio.wait_for(login_task, 5)

    _run_in_own_event_loop(scenario)

    with resources.session_factory() as session:
        credential = session.get(MonzoCredential, USER_ID)
        assert credential.connection_status == ConnectionStatus.DISCONNECTED
        assert credential.access_token == ""


def test_overlapping_oauth_logins_keep_token_monzo_still_accepts(
    client, settings, monzo
):
    from app.services.monzo import MonzoClient
    from app.services.oauth import OAuthService
    from app.services.token_crypto import decrypt_token

    resources = client.app.state.resources
    pairs = {}

    async def scenario():
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def oauth_token_side_effect(request):
            body = request.content.decode()
            if "code=code-old" in body:
                first_started.set()
                await release_first.wait()
                return _token_response("older-login-token")
            return _token_response("newer-login-token")

        def whoami_side_effect(request):
            if request.headers.get("Authorization") == "Bearer newer-login-token":
                return httpx.Response(
                    200, json={"authenticated": True, "user_id": USER_ID}
                )
            return httpx.Response(401, json={"code": "unauthorized.bad_access_token"})

        with respx.mock(assert_all_called=False) as tokens:
            tokens.post(f"{MONZO}/oauth2/token").mock(
                side_effect=oauth_token_side_effect
            )
            tokens.get(f"{MONZO}/ping/whoami").mock(side_effect=whoami_side_effect)
            async with httpx.AsyncClient() as http:
                oauth = OAuthService(
                    MonzoClient(http), resources.session_factory, resources.settings
                )
                old_login = asyncio.create_task(oauth.complete_monzo_login("code-old"))
                await asyncio.wait_for(first_started.wait(), 5)
                # Newer login completes and persists while older login is still in flight.
                pairs["new"] = await asyncio.wait_for(
                    oauth.complete_monzo_login("code-new"), 5
                )
                release_first.set()
                pairs["old"] = await asyncio.wait_for(old_login, 5)

    _run_in_own_event_loop(scenario)

    assert pairs["new"].access_token
    assert pairs["old"].access_token
    with resources.session_factory() as session:
        credential = session.get(MonzoCredential, USER_ID)
        assert decrypt_token(credential.access_token, settings) == "newer-login-token"
        assert (
            decrypt_token(credential.refresh_token, settings)
            == "newer-login-token-refresh"
        )


def test_recovery_batch_and_renewal_stop_when_execution_crosses_recovery_window(
    client, headers, monzo, monkeypatch
):
    from app.services import payment_triggers as payment_triggers_module
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_batch_1")).status_code == 503
    assert _deliver(client, monzo, _transaction("tx_batch_2")).status_code == 503
    monzo.deposit.reset()

    resources = client.app.state.resources
    window = timedelta(hours=24)
    current_time = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(payment_triggers_module, "_utc_now", lambda: current_time)
    with resources.session_factory() as session:
        ex1 = session.scalar(
            select(PaymentTriggerExecution).where(
                PaymentTriggerExecution.monzo_transaction_id == "tx_batch_1"
            )
        )
        ex2 = session.scalar(
            select(PaymentTriggerExecution).where(
                PaymentTriggerExecution.monzo_transaction_id == "tx_batch_2"
            )
        )
        ex1.created_at = current_time - timedelta(hours=23, minutes=59)
        # Newer than ex1 (runs second), inside 24h at start, expires during ex1.
        ex2.created_at = current_time - timedelta(hours=23, minutes=58)
        session.commit()

    def advance_clock_during_deposit(request):
        nonlocal current_time
        current_time += timedelta(minutes=5)
        return httpx.Response(200, json={"name": "Rainy Day"})

    monzo.deposit.mock(side_effect=advance_clock_during_deposit)
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
        recovery_window=window,
    )

    assert recovered == 1
    assert monzo.deposit.call_count == 1
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_batch_1"].status == "completed"
    assert by_tx["tx_batch_2"].status == "unknown"
    assert by_tx["tx_batch_2"].executed_at is None

    # Also verify expiry during 401 credential renewal prevents the second attempt.
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_renew_exp")).status_code == 503
    monzo.deposit.reset()
    with resources.session_factory() as session:
        ex3 = session.scalar(
            select(PaymentTriggerExecution).where(
                PaymentTriggerExecution.monzo_transaction_id == "tx_renew_exp"
            )
        )
        ex3.created_at = current_time - timedelta(hours=23, minutes=59)
        session.commit()

    def advance_clock_during_refresh(request):
        nonlocal current_time
        current_time += timedelta(minutes=5)
        return _token_response("renewed-too-late")

    monzo.deposit.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            side_effect=advance_clock_during_refresh
        )
        tokens.route(host="api.monzo.com").pass_through()
        recovered_after_renewal = recover_unresolved_payment_triggers(
            resources.session_factory,
            resources.settings,
            min_age=timedelta(0),
            recovery_window=window,
        )

    assert recovered_after_renewal == 0
    assert monzo.deposit.call_count == 1
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_renew_exp"].status == "unknown"
    assert by_tx["tx_renew_exp"].executed_at is None


def test_oauth_whoami_3xx_maps_to_invalid_token_response_error(client, settings, monzo):
    from app.services.monzo import MonzoClient
    from app.services.monzo_credentials import record_refresh_activity
    from app.services.oauth import OAuthService, OAuthTokenResponseError

    resources = client.app.state.resources

    async def scenario():
        def token_side_effect(request):
            record_refresh_activity(USER_ID)
            return _token_response("fresh-login-token")

        with respx.mock(assert_all_called=False) as tokens:
            tokens.post(f"{MONZO}/oauth2/token").mock(side_effect=token_side_effect)
            tokens.get(f"{MONZO}/ping/whoami").mock(
                return_value=httpx.Response(
                    307, headers={"Location": "https://example.test"}
                )
            )
            async with httpx.AsyncClient() as http:
                oauth = OAuthService(
                    MonzoClient(http), resources.session_factory, resources.settings
                )
                with pytest.raises(OAuthTokenResponseError):
                    await oauth.complete_monzo_login("auth-code")

    _run_in_own_event_loop(scenario)


def test_concurrent_oauth_login_during_webhook_deposit_retries_with_new_token(
    client, headers, monzo
):
    from app.domain.payment_triggers import WebhookProcessingUnavailableError
    from app.services.monzo import MonzoClient
    from app.services.oauth import OAuthService
    from app.services.payment_triggers import PaymentTriggerService

    _create(client, headers, pot_id="pot_123", amount=500)
    webhook_token = monzo.tokens[0]
    resources = client.app.state.resources
    transaction = _transaction("tx_oauth_race")

    async def scenario():
        deposit_started = asyncio.Event()
        login_exchanged = asyncio.Event()
        active_token = "test-access-token"
        deposit_dedupe_ids: list[str] = []

        def oauth_side_effect(request):
            nonlocal active_token
            body = request.content.decode()
            if "grant_type=authorization_code" in body:
                active_token = "post-login-access-token"
                login_exchanged.set()
                return _token_response(active_token)
            # Old refresh token was invalidated by the concurrent OAuth code exchange.
            return httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "Token revoked"},
            )

        def transaction_side_effect(request):
            if request.headers["Authorization"] != f"Bearer {active_token}":
                return httpx.Response(
                    401, json={"code": "unauthorized.bad_access_token"}
                )
            return httpx.Response(200, json={"transaction": transaction})

        async def deposit_side_effect(request):
            dedupe_id = parse_qs(request.content.decode())["dedupe_id"][0]
            deposit_dedupe_ids.append(dedupe_id)
            if not deposit_started.is_set():
                deposit_started.set()
                await asyncio.wait_for(login_exchanged.wait(), 5)
            if request.headers["Authorization"] != f"Bearer {active_token}":
                return httpx.Response(
                    401, json={"code": "unauthorized.bad_access_token"}
                )
            return httpx.Response(200, json={"name": "Rainy Day"})

        def whoami_side_effect(request):
            if request.headers["Authorization"] == f"Bearer {active_token}":
                return httpx.Response(
                    200, json={"authenticated": True, "user_id": USER_ID}
                )
            return httpx.Response(401, json={"code": "unauthorized.bad_access_token"})

        monzo.transaction.mock(side_effect=transaction_side_effect)
        monzo.deposit.mock(side_effect=deposit_side_effect)
        with respx.mock(assert_all_called=False) as router:
            router.post(f"{MONZO}/oauth2/token").mock(side_effect=oauth_side_effect)
            router.get(f"{MONZO}/ping/whoami").mock(side_effect=whoami_side_effect)
            router.route(host="api.monzo.com").pass_through()

            async with httpx.AsyncClient() as http:
                monzo_client = MonzoClient(http)
                triggers = PaymentTriggerService(
                    monzo_client, resources.session_factory, resources.settings
                )
                oauth = OAuthService(
                    monzo_client, resources.session_factory, resources.settings
                )

                webhook_task = asyncio.create_task(
                    triggers.process_webhook(
                        webhook_token, "transaction.created", transaction
                    )
                )
                await asyncio.wait_for(deposit_started.wait(), 5)
                login_task = asyncio.create_task(
                    oauth.complete_monzo_login("concurrent-login-code")
                )

                # First delivery sees 401 + invalid_grant and returns retryable 503.
                with pytest.raises(WebhookProcessingUnavailableError):
                    await asyncio.wait_for(webhook_task, 5)
                # OAuth finishes saving the new working token once the lock is released.
                pair = await asyncio.wait_for(login_task, 5)
                assert pair.access_token

                # Redelivery resumes the running execution with the new token.
                retry_result = await triggers.process_webhook(
                    webhook_token, "transaction.created", transaction
                )
                assert retry_result.status == "processed"
                assert retry_result.triggered == 1
                assert len(deposit_dedupe_ids) == 2
                assert len(set(deposit_dedupe_ids)) == 1

    _run_in_own_event_loop(scenario)

    executions = _executions(client)
    assert len(executions) == 1
    assert executions[0].status == "completed"
    assert executions[0].executed_at is not None


def test_transaction_fetch_invalid_grant_while_connected_returns_503(
    client, headers, monzo
):
    _create(client, headers)
    monzo.transaction.mock(return_value=httpx.Response(401))
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, _transaction("tx_fetch_invalid_grant"))

    assert response.status_code == 503
    assert _executions(client) == []


def test_upstream_redirect_during_verification_or_deposit_returns_503(
    client, headers, monzo
):
    _create(client, headers)
    redirect = httpx.Response(307, headers={"Location": "https://example.test"})

    monzo.transaction.mock(return_value=redirect)
    verify_response = _deliver(client, monzo, _transaction("tx_verify_redirect"))
    assert verify_response.status_code == 503
    assert _executions(client) == []

    # Restore transaction verification and return a redirect on the deposit call.
    tx_deposit = _transaction("tx_deposit_redirect")
    monzo.transaction.mock(
        return_value=httpx.Response(200, json={"transaction": tx_deposit})
    )
    monzo.deposit.mock(return_value=redirect)
    deposit_response = _deliver(client, monzo, tx_deposit)
    assert deposit_response.status_code == 503
    executions = _executions(client)
    assert len(executions) == 1
    assert executions[0].status == "running"


def test_monzo_approval_required_during_verification_or_resumed_deposit_retries(
    client, headers, monzo
):
    _create(client, headers)
    approval_required = httpx.Response(
        403, json={"code": "forbidden.insufficient_permissions"}
    )

    # Pending approval during transaction verification returns 503 for retry.
    monzo.transaction.mock(return_value=approval_required)
    tx = _transaction("tx_approval_retry")
    assert _deliver(client, monzo, tx).status_code == 503
    assert _executions(client) == []

    # First deposit hits transient 503, resumed deposit hits approval-required 403:
    # execution must stay running (not unknown) so redelivery completes it.
    monzo.transaction.mock(return_value=httpx.Response(200, json={"transaction": tx}))
    monzo.deposit.mock(
        side_effect=[
            httpx.Response(503, json={"code": "internal_error"}),
            approval_required,
            httpx.Response(200, json={"name": "Rainy Day"}),
        ]
    )
    assert _deliver(client, monzo, tx).status_code == 503
    assert [e.status for e in _executions(client)] == ["running"]

    assert _deliver(client, monzo, tx).status_code == 503
    assert [e.status for e in _executions(client)] == ["running"]

    completed = _deliver(client, monzo, tx)
    assert completed.status_code == 200
    assert completed.json() == {"status": "processed", "triggered": 1}
    executions = _executions(client)
    assert len(executions) == 1
    assert executions[0].status == "completed"
    dedupe_ids = [
        parse_qs(call.request.content.decode())["dedupe_id"][0]
        for call in monzo.deposit.calls
    ]
    assert len(dedupe_ids) == 3
    assert len(set(dedupe_ids)) == 1


def test_disconnect_during_verification_before_second_401_ignores_delivery(
    client, headers, monzo
):
    _create(client, headers)
    tx = _transaction("tx_disconnect_verify_401")
    attempts = 0

    def transaction_side_effect(request):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            with client.app.state.resources.session_factory() as session:
                credential = session.get(MonzoCredential, USER_ID)
                credential.connection_status = ConnectionStatus.DISCONNECTED
                session.commit()
        return httpx.Response(401, json={"code": "unauthorized.bad_access_token"})

    monzo.transaction.mock(side_effect=transaction_side_effect)
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(f"{MONZO}/oauth2/token").mock(
            return_value=_token_response("rotated-before-disconnect")
        )
        tokens.route(host="api.monzo.com").pass_through()
        response = _deliver(client, monzo, tx)

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.deposit.call_count == 0
    assert _executions(client) == []


def test_disconnect_during_verification_before_approval_required_403_ignores_delivery(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification

    _create(client, headers)
    tx = _transaction("tx_disconnect_verify_403")

    def transaction_side_effect(request):
        with client.app.state.resources.session_factory() as session:
            credential = session.get(MonzoCredential, USER_ID)
            credential.connection_status = ConnectionStatus.DISCONNECTED
            session.commit()
        return httpx.Response(
            403, json={"code": "forbidden.insufficient_permissions"}
        )

    monzo.transaction.mock(side_effect=transaction_side_effect)
    response = _deliver(client, monzo, tx)

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": 0}
    assert monzo.deposit.call_count == 0
    assert _executions(client) == []
    with client.app.state.resources.session_factory() as session:
        assert session.scalars(select(PendingWebhookVerification)).all() == []


def test_pending_webhook_reconciliation_propagates_approval_required_403(
    client, headers, monzo
):
    rule = _create(client, headers)
    monzo.delete.mock(return_value=httpx.Response(503))
    assert (
        client.delete(f"/payment-triggers/{rule['rule_id']}", headers=headers).status_code
        == 204
    )
    assert _registrations(client) == [("webhook_1", "delete_pending")]

    monzo.delete.mock(
        return_value=httpx.Response(
            403, json={"code": "forbidden.insufficient_permissions"}
        )
    )
    created = client.post("/payment-triggers", headers=headers, json=FIXED_RULE)
    assert created.status_code == 403
    assert created.json()["detail"]["code"] == "monzo_approval_required"
    assert _registrations(client) == [("webhook_1", "delete_pending")]


def test_pending_verification_recovers_after_monzo_approval_arrives(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    existing_rule = _create(client, headers, pot_id="pot_123", amount=500)
    tx = _transaction("tx_approval_after_5_retries")
    monzo.transaction.mock(
        return_value=httpx.Response(
            403, json={"code": "forbidden.insufficient_permissions"}
        )
    )

    # Simulate Monzo exhausting all five delivery attempts while approval is pending.
    for _ in range(5):
        assert _deliver(client, monzo, tx).status_code == 503

    resources = client.app.state.resources
    with resources.session_factory() as session:
        pending = session.scalars(select(PendingWebhookVerification)).all()
        assert len(pending) == 1
        assert pending[0].monzo_transaction_id == tx["id"]

    # Create a newer rule AFTER the transaction arrived; it must not act on tx.
    later_rule = _create(client, headers, pot_id="pot_123", amount=250)
    with resources.session_factory() as session:
        later_row = session.get(PaymentTriggerRule, later_rule["rule_id"])
        later_row.created_at = datetime.fromisoformat(
            tx["created"].replace("Z", "+00:00")
        ) + timedelta(seconds=10)
        session.commit()

    # User approves access in Monzo; background recovery verifies and deposits.
    monzo.transaction.mock(return_value=httpx.Response(200, json={"transaction": tx}))
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )

    assert recovered == 1
    executions = _executions(client)
    assert len(executions) == 1
    assert executions[0].rule_id == existing_rule["rule_id"]
    assert executions[0].status == "completed"
    with resources.session_factory() as session:
        assert session.scalars(select(PendingWebhookVerification)).all() == []

    # A second recovery run must not repeat the deposit.
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory,
            resources.settings,
            min_age=timedelta(0),
        )
        == 0
    )
    assert monzo.deposit.call_count == 1


def test_recovery_releases_user_lock_between_executions_fails_fast_and_runs_users_concurrently(
    client, headers, monzo
):
    from app.services.monzo import MonzoClient
    from app.services.payment_triggers import (
        _recover_user_payment_triggers,
        recover_unresolved_payment_triggers,
    )
    from app.services.user_locks import hold_lock, user_execution_lock

    _create(client, headers, pot_id="pot_123", amount=500)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_ff_1")).status_code == 503
    assert _deliver(client, monzo, _transaction("tx_ff_2")).status_code == 503
    assert _deliver(client, monzo, _transaction("tx_ff_3")).status_code == 503
    monzo.deposit.reset()

    resources = client.app.state.resources
    # Fail-fast: a transient 503 stops this user's pass after the first deposit.
    recovered_outage = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered_outage == 0
    assert monzo.deposit.call_count == 1

    # Per-execution lock release: a waiting disconnect acquires the user lock
    # right after execution 1 finishes, preventing executions 2 and 3 from running.
    monzo.deposit.reset()

    async def lock_yield_scenario():
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        disconnect_acquired = asyncio.Event()

        async def deposit_side_effect(request):
            if not first_started.is_set():
                first_started.set()
                await asyncio.wait_for(release_first.wait(), 5)
            return httpx.Response(200, json={"name": "Rainy Day"})

        monzo.deposit.mock(side_effect=deposit_side_effect)
        async with httpx.AsyncClient() as http:
            recovery_task = asyncio.create_task(
                _recover_user_payment_triggers(
                    USER_ID,
                    resources.session_factory,
                    resources.settings,
                    cutoff=datetime.now(timezone.utc) + timedelta(minutes=1),
                    recovery_window=timedelta(hours=24),
                    client=MonzoClient(http),
                )
            )
            await asyncio.wait_for(first_started.wait(), 5)

            async def simulated_disconnect():
                async with hold_lock(user_execution_lock(USER_ID)):
                    disconnect_acquired.set()
                    with resources.session_factory() as session:
                        credential = session.get(MonzoCredential, USER_ID)
                        credential.connection_status = ConnectionStatus.DISCONNECTED
                        session.commit()

            disconnect_task = asyncio.create_task(simulated_disconnect())
            # Yield briefly so disconnect queues behind execution 1's lock.
            await asyncio.sleep(0.02)
            assert not disconnect_acquired.is_set()
            release_first.set()
            await asyncio.wait_for(disconnect_task, 5)
            recovered = await asyncio.wait_for(recovery_task, 5)
            assert recovered == 1

    _run_in_own_event_loop(lock_yield_scenario)

    assert monzo.deposit.call_count == 1
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    # tx_ff_1 was backed off after the outage pass, so tx_ff_2 ran first;
    # disconnect then marked tx_ff_3 unknown (and tx_ff_1 stays running until swept
    # or disconnect cleanup marks all running rows unknown).
    assert by_tx["tx_ff_2"].status == "completed"
    assert by_tx["tx_ff_3"].status == "unknown"

    # Cross-user concurrency: User A blocked on deposit does not block User B.
    _save_credential(client, user_id="user_slow")
    _save_credential(client, user_id="user_fast")
    now = datetime.now(timezone.utc)
    with resources.session_factory() as session:
        slow_rule = PaymentTriggerRule(
            user_id="user_slow",
            account_id="acc_slow",
            pot_id="pot_slow",
            amount_type="fixed",
            amount=500,
            status="active",
            created_at=now - timedelta(minutes=5),
            updated_at=now - timedelta(minutes=5),
        )
        fast_rule = PaymentTriggerRule(
            user_id="user_fast",
            account_id="acc_fast",
            pot_id="pot_fast",
            amount_type="fixed",
            amount=500,
            status="active",
            created_at=now - timedelta(minutes=5),
            updated_at=now - timedelta(minutes=5),
        )
        session.add_all([slow_rule, fast_rule])
        session.flush()
        session.add_all(
            [
                PaymentTriggerExecution(
                    rule_id=slow_rule.rule_id,
                    monzo_transaction_id="tx_slow_user",
                    incoming_amount=1000,
                    deposit_amount=500,
                    status="running",
                    created_at=now - timedelta(minutes=2),
                ),
                PaymentTriggerExecution(
                    rule_id=fast_rule.rule_id,
                    monzo_transaction_id="tx_fast_user",
                    incoming_amount=1000,
                    deposit_amount=500,
                    status="running",
                    created_at=now - timedelta(minutes=2),
                ),
            ]
        )
        session.commit()

    fast_completed_before_slow = False
    fast_done: asyncio.Event | None = None

    async def concurrent_deposit(request):
        nonlocal fast_completed_before_slow, fast_done
        if fast_done is None:
            fast_done = asyncio.Event()
        if "/pots/pot_slow/" in str(request.url):
            await asyncio.wait_for(fast_done.wait(), 5)
            fast_completed_before_slow = True
            return httpx.Response(200, json={"name": "Slow Pot"})
        fast_done.set()
        return httpx.Response(200, json={"name": "Fast Pot"})

    monzo.deposit.mock(side_effect=concurrent_deposit)
    recovered_both = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered_both == 2
    assert fast_completed_before_slow is True


def test_failed_pending_verification_does_not_starve_existing_running_execution(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    # Create one running execution whose deposit initially returned 503.
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_existing_run")).status_code == 503

    # Create a pending verification whose transaction lookup keeps returning 503.
    monzo.transaction.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_stuck_verify")).status_code == 503

    # Now deposits succeed while transaction lookup still returns 503.
    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    monzo.deposit.reset()

    resources = client.app.state.resources
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered == 1
    assert monzo.deposit.call_count == 1

    executions = _executions(client)
    assert len(executions) == 1
    assert executions[0].monzo_transaction_id == "tx_existing_run"
    assert executions[0].status == "completed"
    with resources.session_factory() as session:
        remaining_pending = session.scalars(select(PendingWebhookVerification)).all()
        assert [p.monzo_transaction_id for p in remaining_pending] == [
            "tx_stuck_verify"
        ]


def test_pending_verification_recovery_respects_execution_cap_fails_fast_and_releases_lock(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification
    from app.services.monzo import MonzoClient
    from app.services.payment_triggers import (
        MAX_RECOVERED_EXECUTIONS_PER_USER_PER_PASS,
        _recover_user_payment_triggers,
        recover_unresolved_payment_triggers,
    )
    from app.services.user_locks import hold_lock, user_execution_lock

    assert MAX_RECOVERED_EXECUTIONS_PER_USER_PER_PASS == 10
    for _ in range(11):
        _create(client, headers, pot_id="pot_123", amount=100)

    tx = _transaction("tx_11_rules", amount=50000)
    monzo.transactions["tx_11_rules"] = tx
    # Initial delivery fails during verification so a pending verification is stored.
    monzo.transaction.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, tx).status_code == 503

    # Restore verification; first pass with all deposits succeeding must stop at 10.
    monzo.transaction.mock(side_effect=monzo._transaction)
    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    monzo.deposit.reset()

    resources = client.app.state.resources
    recovered_first = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered_first == 10
    assert monzo.deposit.call_count == 10
    with resources.session_factory() as session:
        assert session.scalars(select(PendingWebhookVerification)).all() == []
    statuses_after_first = [e.status for e in _executions(client)]
    assert statuses_after_first.count("completed") == 10
    assert statuses_after_first.count("running") == 1

    # Second pass completes the 11th execution.
    recovered_second = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered_second == 1
    assert [e.status for e in _executions(client)].count("completed") == 11

    # Now queue another 11-rule payment and verify fail-fast + lock yield to disconnect.
    tx2 = _transaction("tx_11_rules_failfast", amount=50000)
    monzo.transactions["tx_11_rules_failfast"] = tx2
    monzo.transaction.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, tx2).status_code == 503
    monzo.transaction.mock(side_effect=monzo._transaction)
    monzo.deposit.reset()

    async def fail_fast_and_yield():
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        disconnect_acquired = asyncio.Event()

        async def deposit_503(request):
            if not first_started.is_set():
                first_started.set()
                await asyncio.wait_for(release_first.wait(), 5)
            return httpx.Response(503, json={"code": "internal_error"})

        monzo.deposit.mock(side_effect=deposit_503)
        async with httpx.AsyncClient() as http:
            recovery_task = asyncio.create_task(
                _recover_user_payment_triggers(
                    USER_ID,
                    resources.session_factory,
                    resources.settings,
                    cutoff=datetime.now(timezone.utc) + timedelta(minutes=1),
                    recovery_window=timedelta(hours=24),
                    client=MonzoClient(http),
                )
            )
            await asyncio.wait_for(first_started.wait(), 5)

            async def simulated_disconnect():
                async with hold_lock(user_execution_lock(USER_ID)):
                    disconnect_acquired.set()

            disconnect_task = asyncio.create_task(simulated_disconnect())
            await asyncio.sleep(0.02)
            assert not disconnect_acquired.is_set()
            release_first.set()
            await asyncio.wait_for(disconnect_task, 5)
            recovered_count = await asyncio.wait_for(recovery_task, 5)
            assert recovered_count == 0
            assert disconnect_acquired.is_set()

    _run_in_own_event_loop(fail_fast_and_yield)
    # Fail-fast stopped after the single failing deposit instead of attempting all 11.
    assert monzo.deposit.call_count == 1
    tx2_execs = [
        e for e in _executions(client) if e.monzo_transaction_id == "tx_11_rules_failfast"
    ]
    assert len(tx2_execs) == 11
    assert all(e.status == "running" for e in tx2_execs)


def test_inflight_verification_failure_after_rule_deletion_does_not_record_pending_verification(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification

    rule = _create(client, headers, pot_id="pot_123", amount=500)
    token = monzo.tokens[-1]
    tx = _transaction("tx_inflight_delete")
    resources = client.app.state.resources

    # Remote webhook deletion fails with 503 so the registration stays delete_pending.
    monzo.delete.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )

    async def scenario():
        lookup_entered = asyncio.Event()
        release_lookup = asyncio.Event()

        async def paused_lookup(request):
            lookup_entered.set()
            await asyncio.wait_for(release_lookup.wait(), 5)
            return httpx.Response(503, json={"code": "internal_error"})

        monzo.transaction.mock(side_effect=paused_lookup)
        async with httpx.AsyncClient() as http:
            service = PaymentTriggerService(
                MonzoClient(http), resources.session_factory, resources.settings
            )
            delivery_task = asyncio.create_task(
                service.process_webhook(token, "transaction.created", tx)
            )
            await asyncio.wait_for(lookup_entered.wait(), 5)
            await service.delete_rule(USER_ID, rule["rule_id"])
            release_lookup.set()
            result = await asyncio.wait_for(delivery_task, 5)
            assert result.status == "ignored"
            assert result.triggered == 0

    _run_in_own_event_loop(scenario)

    with resources.session_factory() as session:
        reg = session.scalar(select(MonzoWebhookRegistration))
        assert reg is not None
        assert reg.status == "delete_pending"
        assert session.scalars(select(PendingWebhookVerification)).all() == []


def test_interrupted_live_webhook_queues_later_matching_rules_for_recovery(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    first = _create(client, headers, pot_id="pot_a", amount=100)
    second = _create(client, headers, pot_id="pot_b", amount=200)
    token = monzo.tokens[-1]
    tx = _transaction("tx_interrupt_two_rules")
    monzo.transactions["tx_interrupt_two_rules"] = tx
    resources = client.app.state.resources

    async def interrupt_first_deposit(request):
        raise asyncio.CancelledError

    monzo.deposit.mock(side_effect=interrupt_first_deposit)

    async def interrupted_delivery():
        async with httpx.AsyncClient() as http:
            service = PaymentTriggerService(
                MonzoClient(http), resources.session_factory, resources.settings
            )
            with pytest.raises(asyncio.CancelledError):
                await service.process_webhook(token, "transaction.created", tx)

    _run_in_own_event_loop(interrupted_delivery)

    by_rule = {e.rule_id: e for e in _executions(client)}
    assert set(by_rule) == {first["rule_id"], second["rule_id"]}
    assert by_rule[first["rule_id"]].status == "running"
    assert by_rule[first["rule_id"]].attempted_at is not None
    assert by_rule[second["rule_id"]].status == "running"
    assert by_rule[second["rule_id"]].attempted_at is None

    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Pot"}))
    recovered = recover_unresolved_payment_triggers(
        resources.session_factory,
        resources.settings,
        min_age=timedelta(0),
    )
    assert recovered == 2
    by_rule_after = {e.rule_id: e for e in _executions(client)}
    assert by_rule_after[first["rule_id"]].status == "completed"
    assert by_rule_after[second["rule_id"]].status == "completed"


def test_recovery_backoff_prevents_one_failing_item_from_blocking_healthy_items(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    resources = client.app.state.resources

    # Part 1: Pending verifications — bad tx returns 503, good tx returns 200.
    tx_bad_v = _transaction("tx_bad_verify")
    tx_good_v = _transaction("tx_good_verify")
    monzo.transactions["tx_good_verify"] = tx_good_v
    monzo.transaction.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, tx_bad_v).status_code == 503
    assert _deliver(client, monzo, tx_good_v).status_code == 503

    def selective_tx_lookup(request):
        tx_id = request.url.path.rsplit("/", 1)[1]
        if tx_id == "tx_bad_verify":
            return httpx.Response(503, json={"code": "internal_error"})
        return httpx.Response(200, json={"transaction": tx_good_v})

    monzo.transaction.mock(side_effect=selective_tx_lookup)
    monzo.transaction.reset()
    monzo.deposit.reset()

    # Pass 1 hits tx_bad_verify -> 503, backs it off, and fails fast.
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 0
    )
    assert monzo.transaction.call_count == 1
    with resources.session_factory() as session:
        bad_row = session.scalar(
            select(PendingWebhookVerification).where(
                PendingWebhookVerification.monzo_transaction_id == "tx_bad_verify"
            )
        )
        assert bad_row is not None
        assert bad_row.retry_count == 1
        assert bad_row.next_retry_at is not None

    # Pass 2 skips backed-off tx_bad_verify and completes tx_good_verify.
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 1
    )
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_good_verify"].status == "completed"

    # Part 2: Running executions — bad deposit returns 503, good deposit returns 200.
    monzo.transaction.mock(side_effect=monzo._transaction)
    monzo.deposit.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, _transaction("tx_bad_dep")).status_code == 503
    assert _deliver(client, monzo, _transaction("tx_good_dep")).status_code == 503

    bad_exec_id = next(
        e.execution_id
        for e in _executions(client)
        if e.monzo_transaction_id == "tx_bad_dep"
    )

    def selective_deposit(request):
        dedupe_id = parse_qs(request.content.decode())["dedupe_id"][0]
        if dedupe_id == bad_exec_id:
            return httpx.Response(503, json={"code": "internal_error"})
        return httpx.Response(200, json={"name": "Rainy Day"})

    monzo.deposit.mock(side_effect=selective_deposit)
    monzo.deposit.reset()

    # Pass 1 hits tx_bad_dep -> 503, backs it off, and fails fast.
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 0
    )
    assert monzo.deposit.call_count == 1

    # Pass 2 skips backed-off tx_bad_dep and completes tx_good_dep.
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 1
    )
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_bad_dep"].status == "running"
    assert by_tx["tx_bad_dep"].retry_count == 1
    assert by_tx["tx_bad_dep"].next_retry_at is not None
    assert by_tx["tx_good_dep"].status == "completed"


def test_deferred_overflow_execution_records_failed_and_notifies_on_first_attempt_rejection(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    for _ in range(11):
        _create(client, headers, pot_id="pot_123", amount=100)

    tx = _transaction("tx_11_rules_first_reject", amount=50000)
    monzo.transactions["tx_11_rules_first_reject"] = tx
    monzo.transaction.mock(
        return_value=httpx.Response(503, json={"code": "internal_error"})
    )
    assert _deliver(client, monzo, tx).status_code == 503

    monzo.transaction.mock(side_effect=monzo._transaction)
    monzo.deposit.mock(return_value=httpx.Response(200, json={"name": "Rainy Day"}))
    monzo.feed.reset()

    resources = client.app.state.resources
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 10
    )
    overflow = [e for e in _executions(client) if e.status == "running"]
    assert len(overflow) == 1
    assert overflow[0].attempted_at is None

    # Monzo definitively rejects the 11th execution on its very first HTTP attempt.
    monzo.deposit.mock(
        return_value=httpx.Response(
            400, json={"code": "bad_request.insufficient_funds"}
        )
    )
    monzo.feed.reset()
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 0
    )

    with resources.session_factory() as session:
        stored = session.get(PaymentTriggerExecution, overflow[0].execution_id)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.attempted_at is not None
        assert stored.executed_at is not None
    assert monzo.feed.call_count == 1


def test_malformed_monzo_transaction_response_is_retried_and_recovers(
    client, headers, monzo
):
    from app.db.models import PendingWebhookVerification
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    tx = _transaction("tx_malformed_then_ok")
    monzo.transactions["tx_malformed_then_ok"] = tx

    # First lookup returns malformed 200 JSON; delivery must return 503 and queue it.
    monzo.transaction.mock(
        return_value=httpx.Response(200, json={"unexpected": "payload"})
    )
    assert _deliver(client, monzo, tx).status_code == 503
    resources = client.app.state.resources
    with resources.session_factory() as session:
        pending = session.scalars(select(PendingWebhookVerification)).all()
        assert [p.monzo_transaction_id for p in pending] == ["tx_malformed_then_ok"]

    # Upstream recovers; background recovery verifies and completes the deposit.
    monzo.transaction.mock(side_effect=monzo._transaction)
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 1
    )
    [execution] = _executions(client)
    assert execution.monzo_transaction_id == "tx_malformed_then_ok"
    assert execution.status == "completed"
    with resources.session_factory() as session:
        assert session.scalars(select(PendingWebhookVerification)).all() == []


def test_approval_required_deposit_denial_followed_by_insufficient_funds_records_failed_and_notifies(
    client, headers, monzo
):
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    _create(client, headers, pot_id="pot_123", amount=500)
    approval_required = httpx.Response(
        403, json={"code": "forbidden.insufficient_permissions"}
    )
    insufficient_funds = httpx.Response(
        400, json={"code": "bad_request.insufficient_funds"}
    )

    # First deposit gets approval-required 403 (confirmed pre-execution denial).
    monzo.deposit.mock(return_value=approval_required)
    assert _deliver(client, monzo, _transaction("tx_403_then_400")).status_code == 503
    [exec_403] = _executions(client)
    assert exec_403.status == "running"
    assert exec_403.attempted_at is None

    # After user approves, Monzo definitively rejects with insufficient funds.
    monzo.deposit.mock(return_value=insufficient_funds)
    monzo.feed.reset()
    resources = client.app.state.resources
    assert (
        recover_unresolved_payment_triggers(
            resources.session_factory, resources.settings, min_age=timedelta(0)
        )
        == 0
    )
    with resources.session_factory() as session:
        stored = session.get(PaymentTriggerExecution, exec_403.execution_id)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.attempted_at is not None
        assert stored.executed_at is not None
    assert monzo.feed.call_count == 1

    # Contrast: if an earlier attempt was ambiguous (503) before a 403, a later
    # 400 must still record unknown without sending a failure feed notification.
    monzo.deposit.mock(
        side_effect=[
            httpx.Response(503, json={"code": "internal_error"}),
            approval_required,
            insufficient_funds,
        ]
    )
    monzo.feed.reset()
    assert (
        _deliver(client, monzo, _transaction("tx_503_403_400")).status_code == 503
    )
    assert (
        _deliver(client, monzo, _transaction("tx_503_403_400")).status_code == 503
    )
    assert (
        _deliver(client, monzo, _transaction("tx_503_403_400")).status_code == 200
    )
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_503_403_400"].status == "unknown"
    assert by_tx["tx_503_403_400"].executed_at is None
    assert monzo.feed.call_count == 0


def test_overdue_retry_is_not_starved_by_steady_backlog(client, headers, monzo):
    from app.db.models import PendingWebhookVerification
    from app.services.payment_triggers import recover_unresolved_payment_triggers

    rule = _create(client, headers, pot_id="pot_123", amount=100)
    resources = client.app.state.resources
    now = datetime.now(timezone.utc)

    # Part 1: One overdue execution retry (retry_count=1) plus 12 newer executions.
    with resources.session_factory() as session:
        session.add(
            PaymentTriggerExecution(
                rule_id=rule["rule_id"],
                monzo_transaction_id="tx_overdue_exec",
                incoming_amount=1000,
                deposit_amount=100,
                status="running",
                created_at=now - timedelta(minutes=10),
                attempted_at=now - timedelta(minutes=9),
                retry_count=1,
                next_retry_at=now - timedelta(minutes=5),
            )
        )
        for i in range(12):
            session.add(
                PaymentTriggerExecution(
                    rule_id=rule["rule_id"],
                    monzo_transaction_id=f"tx_newer_exec_{i}",
                    incoming_amount=1000,
                    deposit_amount=100,
                    status="running",
                    created_at=now - timedelta(minutes=1, seconds=12 - i),
                )
            )
        session.commit()

    recovered = recover_unresolved_payment_triggers(
        resources.session_factory, resources.settings, min_age=timedelta(0)
    )
    assert recovered == 10
    by_tx = {e.monzo_transaction_id: e for e in _executions(client)}
    assert by_tx["tx_overdue_exec"].status == "completed"

    # Part 2: One overdue pending verification (retry_count=1) plus 12 newer ones.
    with resources.session_factory() as session:
        reg = session.scalar(select(MonzoWebhookRegistration))
        assert reg is not None
        session.add(
            PendingWebhookVerification(
                webhook_registration_id=reg.webhook_registration_id,
                monzo_transaction_id="tx_overdue_verify",
                created_at=now - timedelta(minutes=10),
                retry_count=1,
                next_retry_at=now - timedelta(minutes=5),
            )
        )
        monzo.transactions["tx_overdue_verify"] = _transaction("tx_overdue_verify")
        for i in range(12):
            tx_id = f"tx_newer_verify_{i}"
            monzo.transactions[tx_id] = _transaction(tx_id)
            session.add(
                PendingWebhookVerification(
                    webhook_registration_id=reg.webhook_registration_id,
                    monzo_transaction_id=tx_id,
                    created_at=now - timedelta(minutes=1, seconds=12 - i),
                )
            )
        session.commit()

    monzo.transaction.reset()
    recover_unresolved_payment_triggers(
        resources.session_factory, resources.settings, min_age=timedelta(0)
    )
    looked_up = [
        call.request.url.path.rsplit("/", 1)[1] for call in monzo.transaction.calls
    ]
    assert "tx_overdue_verify" in looked_up


def test_recovery_execution_lookup_uses_status_created_at_index(client):
    from sqlalchemy import text

    resources = client.app.state.resources
    with resources.session_factory() as session:
        plan_rows = session.execute(
            text(
                "EXPLAIN QUERY PLAN "
                "SELECT DISTINCT payment_trigger_rules.user_id "
                "FROM payment_trigger_rules "
                "JOIN payment_trigger_executions "
                "ON payment_trigger_executions.rule_id = payment_trigger_rules.rule_id "
                "WHERE payment_trigger_executions.status = 'running' "
                "AND payment_trigger_executions.created_at <= '2099-01-01 00:00:00'"
            )
        ).all()
    plan_text = "\n".join(str(row) for row in plan_rows)
    assert "ix_payment_trigger_executions_status_created_at" in plan_text
