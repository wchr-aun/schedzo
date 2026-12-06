import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock

import pytest
from pydantic import ValidationError

from app.domain.monzo import MonzoTransaction, MonzoTransactionNotice
from app.domain.payment_triggers import (
    CreatePaymentTriggerCommand,
    InvalidPaymentTriggerError,
    TriggerAmountType,
    UpdatePaymentTriggerCommand,
    calculate_deposit_amount,
    is_incoming_payment,
    may_be_incoming_payment,
    normalize_match_text,
    rule_applies_to_transaction,
    rule_matches_payment,
)
from app.services.payment_triggers import hash_webhook_token, is_transient_status
from app.services.user_locks import hold_lock as _held


def _transaction(**changes):
    values = {
        "id": "tx_1",
        "account_id": "acc_1",
        "amount": 10000,
        "currency": "GBP",
        "description": "ACME SALARY",
        "notes": "",
        "scheme": "payport_faster_payments",
        "created": "2026-01-15T09:30:00.000Z",
        "counterparty": {"name": "Acme Ltd"},
    }
    values.update(changes)
    return MonzoTransaction.model_validate(values)


@dataclass
class Criteria:
    match_text: str | None = None
    min_payment_amount: int | None = None


@pytest.mark.parametrize(
    "scheme",
    [
        "payport_faster_payments",
        "faster_payments",
        "bacs",
        "p2p_payment",
        "chaps",
        "sepa",
        "fps",
        "BACS",
    ],
)
def test_incoming_payment_schemes_are_recognised(scheme):
    assert is_incoming_payment(_transaction(scheme=scheme))
    assert is_incoming_payment(_transaction(scheme=scheme, currency="gbp"))


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 0},
        {"amount": -100},
        {"scheme": "uk_retail_pot"},
        {"scheme": "uk_business_pot"},
        {"metadata": {"pot_id": "pot_1"}},
        {"metadata": {"pot_account_id": "acc_pot"}},
        {"scheme": "mastercard"},
        {"scheme": "topup"},
        {"scheme": ""},
        {"scheme": None},
        {"scheme": "account_interest"},
        {"scheme": "instalment_loan"},
        {"scheme": "unknown_future_scheme"},
        {"currency": "EUR"},
        {"is_load": True},
        {"decline_reason": "INSUFFICIENT_FUNDS"},
    ],
)
def test_non_payments_are_excluded(changes):
    assert not is_incoming_payment(_transaction(**changes))


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        # Omitted fields are left for the authoritative transaction to decide.
        ({"amount": None, "currency": None, "scheme": None}, True),
        ({"scheme": ""}, True),
        ({"amount": 0}, False),
        ({"amount": -100}, False),
        ({"scheme": "uk_retail_pot"}, False),
        ({"metadata": {"pot_id": "pot_1"}}, False),
        ({"scheme": "mastercard"}, False),
        ({"scheme": "account_interest"}, False),
        ({"currency": "USD"}, False),
        ({"is_load": True}, False),
        ({"decline_reason": "INVALID_CVC"}, False),
    ],
)
def test_webhook_summary_prefilter_only_skips_clear_non_payments(changes, expected):
    values = {
        "id": "tx_1",
        "account_id": "acc_1",
        "amount": 10000,
        "currency": "GBP",
        "scheme": "bacs",
    }
    values.update(changes)
    values = {key: value for key, value in values.items() if value is not None}

    assert may_be_incoming_payment(MonzoTransactionNotice.model_validate(values)) is (
        expected
    )


def test_transaction_requires_timezone_aware_created_time():
    assert _transaction(created="2026-01-15T10:30:00+01:00").created == datetime(
        2026, 1, 15, 9, 30, tzinfo=timezone.utc
    )
    for created in (None, "2026-01-15T09:30:00", "yesterday"):
        with pytest.raises(ValidationError):
            _transaction(created=created)


def test_rules_apply_only_to_transactions_created_after_them():
    transaction = _transaction()
    created = transaction.created

    assert rule_applies_to_transaction(created, transaction)
    assert rule_applies_to_transaction(created - timedelta(seconds=1), transaction)
    # SQLite returns naive UTC timestamps.
    assert rule_applies_to_transaction(created.replace(tzinfo=None), transaction)
    assert not rule_applies_to_transaction(created + timedelta(seconds=1), transaction)


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(408, True), (429, True), (500, True), (503, True), (400, False), (401, False), (403, False), (404, False), (422, False)],
)
def test_transient_monzo_statuses(status_code, expected):
    assert is_transient_status(status_code) is expected


@pytest.mark.parametrize(
    ("criteria", "changes", "expected"),
    [
        (Criteria(), {}, True),
        (Criteria(match_text="acme ltd"), {}, True),
        (Criteria(match_text="SALARY"), {"counterparty": None}, True),
        (Criteria(match_text="rent"), {"notes": "January RENT"}, True),
        (Criteria(match_text="rent"), {}, False),
        (Criteria(min_payment_amount=10000), {}, True),
        (Criteria(min_payment_amount=10001), {}, False),
        (Criteria(match_text="acme", min_payment_amount=20000), {}, False),
        (Criteria(match_text="straße"), {"description": "STRASSE"}, True),
    ],
)
def test_rule_matching_uses_sender_reference_and_minimum(criteria, changes, expected):
    assert rule_matches_payment(criteria, _transaction(**changes)) is expected


@pytest.mark.parametrize(
    ("amount_type", "amount", "percentage", "incoming", "expected"),
    [
        ("fixed", 500, None, 10000, 500),
        ("fixed", 50000, None, 100, 50000),
        ("percentage", None, 10, 12345, 1234),
        ("percentage", None, 100, 12345, 12345),
        ("percentage", None, 1, 99, 0),
        (TriggerAmountType.PERCENTAGE, None, 50, 2**63 - 1, (2**63 - 1) // 2),
    ],
)
def test_deposit_amount_is_fixed_or_rounded_down_percentage(
    amount_type, amount, percentage, incoming, expected
):
    assert calculate_deposit_amount(amount_type, amount, percentage, incoming) == expected


def test_create_command_normalises_and_validates():
    command = CreatePaymentTriggerCommand(
        account_id="acc_1",
        pot_id="pot_1",
        amount_type="percentage",
        percentage=5,
        match_text="  Acme  ",
        min_payment_amount=100,
    )

    assert command.amount_type is TriggerAmountType.PERCENTAGE
    assert command.match_text == "Acme"


@pytest.mark.parametrize(
    "changes",
    [
        {"account_id": "acc/1"},
        {"pot_id": ""},
        {"amount_type": "other"},
        {"amount": None},
        {"amount": 0},
        {"amount": 2**63},
        {"amount": True},
        {"amount": 1.5},
        {"percentage": 10},
        {"amount_type": "percentage", "amount": None, "percentage": 0},
        {"amount_type": "percentage", "amount": None, "percentage": 101},
        {"amount_type": "percentage", "amount": None, "percentage": True},
        {"match_text": " \t "},
        {"match_text": "x" * 256},
        {"match_text": "a\x00b"},
        {"min_payment_amount": 0},
        {"min_payment_amount": 2**63},
    ],
)
def test_create_command_rejects_invalid_values(changes):
    values = {
        "account_id": "acc_1",
        "pot_id": "pot_1",
        "amount_type": "fixed",
        "amount": 500,
    }
    values.update(changes)

    with pytest.raises(InvalidPaymentTriggerError):
        CreatePaymentTriggerCommand(**values)


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"amount": 1, "percentage": 1},
        {"amount_type": "fixed"},
        {"amount_type": "fixed", "percentage": 1},
        {"amount_type": "percentage", "amount": 1},
        {"match_text": "x"},
        {"match_text": " ", "change_match_text": True},
        {"min_payment_amount": 1},
        {"min_payment_amount": -1, "change_min_payment_amount": True},
    ],
)
def test_update_command_rejects_invalid_changes(values):
    with pytest.raises(InvalidPaymentTriggerError):
        UpdatePaymentTriggerCommand(**values)


def test_update_command_can_clear_criteria():
    command = UpdatePaymentTriggerCommand(
        change_match_text=True, change_min_payment_amount=True
    )

    assert command.match_text is None and command.min_payment_amount is None


def test_match_text_normalisation():
    assert normalize_match_text(None) is None
    assert normalize_match_text(" a b ") == "a b"


def test_webhook_tokens_are_stored_as_sha256_hashes():
    assert hash_webhook_token("secret") == (
        "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"
    )


def test_async_lock_is_released_when_waiter_is_cancelled():
    lock = Lock()

    async def run():
        lock.acquire()
        waiter = asyncio.create_task(_enter(lock))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        lock.release()
        # The abandoned acquisition completes in its thread, then is released.
        for _ in range(100):
            await asyncio.sleep(0.01)
            if lock.acquire(blocking=False):
                lock.release()
                return True
        return False

    async def _enter(lock):
        async with _held(lock):
            raise AssertionError("cancelled waiter must not enter")

    assert asyncio.run(run())


def test_hybrid_lock_cancellation_during_handoff_passes_lock_to_next_waiter():
    from app.services.user_locks import HybridLock

    async def run():
        lock = HybridLock()
        lock.acquire()
        entered = []

        async def waiter(name):
            async with _held(lock):
                entered.append(name)

        # Queued cancellation before handoff.
        queued = asyncio.create_task(waiter("queued"))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued

        # Handoff cancellation: holder releases lock (granting w1 via
        # call_soon_threadsafe), and w1 is cancelled in the same turn before
        # resuming; w2 must receive the lock and the lock must end unlocked.
        w1 = asyncio.create_task(waiter("w1"))
        w2 = asyncio.create_task(waiter("w2"))
        await asyncio.sleep(0)
        lock.release()
        w1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1
        await asyncio.wait_for(w2, timeout=2.0)
        assert not lock.locked()
        return entered

    assert asyncio.run(run()) == ["w2"]


def test_hybrid_lock_nested_acquisition_does_not_deadlock_saturated_executor():
    from concurrent.futures import ThreadPoolExecutor

    from app.services.user_locks import account_webhook_lock, user_execution_lock

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        outer = user_execution_lock("user_saturated")
        inner = account_webhook_lock("acc_saturated")
        entered_outer = asyncio.Event()
        entered_inner_blocker = asyncio.Event()
        proceed_inner = asyncio.Event()
        release_inner_blocker = asyncio.Event()
        order = []

        async def inner_blocker():
            async with _held(inner):
                entered_inner_blocker.set()
                await release_inner_blocker.wait()

        async def holder():
            async with _held(outer):
                order.append("holder_outer")
                entered_outer.set()
                # Wait until w1 and w2 have already queued on outer (occupying
                # the sole executor thread under a thread-backed lock), then
                # contend for inner while inner_blocker still holds it.
                await proceed_inner.wait()
                async with _held(inner):
                    order.append("holder_inner")

        async def waiter(name):
            async with _held(outer):
                order.append(name)

        blocker = asyncio.create_task(inner_blocker())
        await entered_inner_blocker.wait()
        h = asyncio.create_task(holder())
        await entered_outer.wait()
        w1 = asyncio.create_task(waiter("w1"))
        w2 = asyncio.create_task(waiter("w2"))
        await asyncio.sleep(0.05)
        proceed_inner.set()
        await asyncio.sleep(0.05)
        release_inner_blocker.set()
        await asyncio.wait_for(asyncio.gather(blocker, h, w1, w2), timeout=2.0)
        return order

    assert asyncio.run(run()) == ["holder_outer", "holder_inner", "w1", "w2"]
