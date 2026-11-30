from dataclasses import replace
from datetime import datetime, timezone

import pytest

from app.domain.authentication import AuthenticationContext, MonzoSession
from app.domain.transfers import (
    InvalidScheduleError,
    ScheduleTransferCommand,
    TransferInterval,
    TransferType,
    UpdateScheduleCommand,
)


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": True},
        {"amount": 0},
        {"amount": 2**63},
        {"pot_id": "../accounts"},
        {"account_id": ""},
        {"scheduled_for": datetime(2030, 1, 1, 9)},
        {"scheduled_for": datetime(2030, 7, 1, 9, tzinfo=timezone.utc)},
    ],
)
def test_non_http_schedule_callers_cannot_bypass_validation(changes):
    command = ScheduleTransferCommand(
        datetime(2030, 1, 1, 9, tzinfo=timezone.utc),
        TransferInterval.DAILY,
        TransferType.DEPOSIT,
        100,
        "pot_a",
        "acc_a",
    )
    with pytest.raises(InvalidScheduleError):
        replace(command, **changes)


@pytest.mark.parametrize(
    ("interval", "scheduled_for", "offset"),
    [
        (TransferInterval.WEEKLY, datetime(2030, 1, 30, 9, tzinfo=timezone.utc), 1),
        (TransferInterval.MONTHLY, datetime(2030, 1, 29, 9, tzinfo=timezone.utc), 1),
        (TransferInterval.MONTHLY, datetime(2030, 1, 27, 9, tzinfo=timezone.utc), 4),
        (TransferInterval.MONTHLY, datetime(2030, 1, 31, 9, tzinfo=timezone.utc), -1),
        (TransferInterval.MONTHLY, datetime(2030, 1, 30, 9, tzinfo=timezone.utc), True),
    ],
)
def test_month_end_offset_requires_matching_monthly_date(
    interval, scheduled_for, offset
):
    with pytest.raises(InvalidScheduleError):
        ScheduleTransferCommand(
            scheduled_for,
            interval,
            TransferType.DEPOSIT,
            100,
            "pot_a",
            "acc_a",
            month_end_offset=offset,
        )


@pytest.mark.parametrize(
    ("scheduled_for", "offset"),
    [
        (datetime(2030, 1, 31, 9, tzinfo=timezone.utc), 0),
        (datetime(2030, 2, 27, 9, tzinfo=timezone.utc), 1),
        (datetime(2030, 11, 27, 9, tzinfo=timezone.utc), 3),
    ],
)
def test_month_end_offset_accepts_the_selected_day(scheduled_for, offset):
    command = ScheduleTransferCommand(
        scheduled_for,
        TransferInterval.MONTHLY,
        TransferType.DEPOSIT,
        100,
        "pot_a",
        "acc_a",
        month_end_offset=offset,
    )

    assert command.month_end_offset == offset


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"amount": True},
        {"amount": 0},
        {"scheduled_for": datetime(2030, 1, 1, 9)},
        {"scheduled_for": datetime(2030, 7, 1, 9, tzinfo=timezone.utc)},
        {"month_end_offset": 1},
        {"month_end_offset": 4, "change_month_end_offset": True},
        {"month_end_offset": True, "change_month_end_offset": True},
    ],
)
def test_non_http_update_callers_cannot_bypass_validation(changes):
    with pytest.raises(InvalidScheduleError):
        UpdateScheduleCommand(**changes)


@pytest.mark.parametrize("offset", [None, 0, 3])
def test_update_command_accepts_a_rule_change_alone(offset):
    command = UpdateScheduleCommand(
        month_end_offset=offset, change_month_end_offset=True
    )

    assert command.month_end_offset == offset


def test_authentication_contexts_hide_credentials():
    authentication = AuthenticationContext("user", "private-session-token", "session")
    connection = MonzoSession(
        "user", "private-provider-token", authentication.session_token
    )
    assert "private-session-token" not in repr(authentication)
    assert "private-session-token" not in repr(connection)
    assert "private-provider-token" not in repr(connection)
