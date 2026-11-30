from datetime import date, datetime, timezone
from unittest.mock import Mock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db.models import Base, ScheduledTransfer, ScheduledTransferSetup
from app.domain.recurrence import Recurrence
from app.domain.recurrence import next_occurrence as _next_occurrence
from app.domain.transfers import ScheduleTransferCommand, TransferInterval, TransferType
from app.services.scheduler import restore_scheduled_transfers
from app.services.schedules import schedule_transfer

UK_TIMEZONE = ZoneInfo("Europe/London")


def _monthly_setup(day: int) -> ScheduledTransferSetup:
    return ScheduledTransferSetup(
        setup_id="setup",
        user_id="user",
        scheduled_date=date(2030, 1, day),
        hour=9,
        minute=15,
        interval="monthly",
        transfer_type="deposit",
        amount=100,
        pot_id="pot",
        account_id="account",
        status="active",
    )


@pytest.mark.parametrize(
    ("day", "year", "expected_february_day"),
    [
        (29, 2030, 28),
        (30, 2030, 28),
        (31, 2030, 28),
        (29, 2032, 29),
        (30, 2032, 29),
        (31, 2032, 29),
    ],
)
def test_monthly_occurrence_clamps_then_restores_requested_day(
    day, year, expected_february_day
):
    setup = Recurrence(date(year, 1, day), 9, 15, TransferInterval.MONTHLY)
    january = datetime(year, 1, day, 9, 15, tzinfo=UK_TIMEZONE)

    february = _next_occurrence(setup, january)
    march = _next_occurrence(setup, february)

    assert february.astimezone(UK_TIMEZONE) == datetime(
        year, 2, expected_february_day, 9, 15, tzinfo=UK_TIMEZONE
    )
    assert march.astimezone(UK_TIMEZONE) == datetime(
        year, 3, day, 9, 15, tzinfo=UK_TIMEZONE
    )


def test_monthly_occurrence_handles_other_short_months_and_year_boundaries():
    setup = Recurrence(date(2030, 1, 31), 9, 15, TransferInterval.MONTHLY)
    may = datetime(2030, 5, 31, 9, 15, tzinfo=UK_TIMEZONE)
    june = _next_occurrence(setup, may)
    july = _next_occurrence(setup, june)

    assert june.astimezone(UK_TIMEZONE) == datetime(
        2030, 6, 30, 9, 15, tzinfo=UK_TIMEZONE
    )
    assert july.astimezone(UK_TIMEZONE) == datetime(
        2030, 7, 31, 9, 15, tzinfo=UK_TIMEZONE
    )

    december = datetime(2030, 12, 31, 9, 15, tzinfo=UK_TIMEZONE)
    january = _next_occurrence(setup, december)
    assert january.astimezone(UK_TIMEZONE) == datetime(
        2031, 1, 31, 9, 15, tzinfo=UK_TIMEZONE
    )


@pytest.mark.parametrize(
    ("offset", "start_day", "expected_days"),
    [
        (0, 31, [28, 31, 30, 31, 30]),
        (1, 30, [27, 30, 29, 30, 29]),
        (2, 29, [26, 29, 28, 29, 28]),
        (3, 28, [25, 28, 27, 28, 27]),
    ],
)
def test_month_end_offset_counts_back_from_each_months_last_day(
    offset, start_day, expected_days
):
    setup = Recurrence(
        date(2030, 1, start_day), 9, 15, TransferInterval.MONTHLY, offset
    )
    occurrence = datetime(2030, 1, start_day, 9, 15, tzinfo=UK_TIMEZONE)

    days = []
    for _ in expected_days:
        occurrence = _next_occurrence(setup, occurrence).astimezone(UK_TIMEZONE)
        assert occurrence.time() == datetime(2030, 1, 1, 9, 15).time()
        days.append(occurrence.day)

    # February to June 2030: 28, 31, 30, 31 and 30 days.
    assert days == expected_days


def test_month_end_offset_handles_leap_years_and_year_boundaries():
    setup = Recurrence(date(2031, 12, 30), 9, 15, TransferInterval.MONTHLY, 1)
    december = datetime(2031, 12, 30, 9, 15, tzinfo=UK_TIMEZONE)

    january = _next_occurrence(setup, december)
    february = _next_occurrence(setup, january)

    assert january.astimezone(UK_TIMEZONE) == datetime(
        2032, 1, 30, 9, 15, tzinfo=UK_TIMEZONE
    )
    assert february.astimezone(UK_TIMEZONE) == datetime(
        2032, 2, 28, 9, 15, tzinfo=UK_TIMEZONE
    )


@pytest.mark.parametrize(
    ("previous_local", "expected_local", "expected_utc"),
    [
        (
            datetime(2030, 3, 30, 9, 15, tzinfo=UK_TIMEZONE),
            datetime(2030, 3, 31, 9, 15, tzinfo=UK_TIMEZONE),
            datetime(2030, 3, 31, 8, 15, tzinfo=timezone.utc),
        ),
        (
            datetime(2030, 10, 26, 9, 15, tzinfo=UK_TIMEZONE),
            datetime(2030, 10, 27, 9, 15, tzinfo=UK_TIMEZONE),
            datetime(2030, 10, 27, 9, 15, tzinfo=timezone.utc),
        ),
    ],
)
def test_daily_occurrence_preserves_uk_local_time_across_dst_changes(
    previous_local, expected_local, expected_utc
):
    setup = Recurrence(date(2030, 1, 30), 9, 15, TransferInterval.DAILY)

    occurrence = _next_occurrence(setup, previous_local)

    assert occurrence == expected_utc
    assert occurrence.astimezone(UK_TIMEZONE) == expected_local


@pytest.mark.parametrize("expire_on_commit", [False, True])
def test_schedule_transfer_persists_setup_and_pending_occurrence(
    tmp_path, expire_on_commit
):
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=expire_on_commit)
    scheduler = Mock()
    settings = Settings("client", "secret", "http://localhost/callback")
    command = ScheduleTransferCommand(
        datetime(2030, 1, 31, 9, 15, tzinfo=UK_TIMEZONE),
        TransferInterval.MONTHLY,
        TransferType.DEPOSIT,
        1250,
        "pot_123",
        "acc_123",
    )

    transfer = schedule_transfer(
        scheduler,
        factory,
        settings,
        "user_123",
        command,
        now=datetime(2029, 1, 1, tzinfo=UK_TIMEZONE),
    )

    assert UUID(transfer.setup_id).version == 6
    assert UUID(transfer.transfer_id).version == 6
    scheduler.schedule.assert_called_once_with(
        transfer.transfer_id,
        command.scheduled_for,
        replace_existing=False,
    )

    with factory() as session:
        stored_setup = session.get(ScheduledTransferSetup, transfer.setup_id)
        stored_transfer = session.get(ScheduledTransfer, transfer.transfer_id)
        assert stored_setup is not None
        assert stored_setup.user_id == "user_123"
        assert stored_setup.status == "active"
        assert stored_setup.scheduled_date.isoformat() == "2030-01-31"
        assert stored_setup.interval == "monthly"
        assert stored_transfer is not None
        assert stored_transfer.setup_id == transfer.setup_id
        assert stored_transfer.status == "pending"
        assert stored_transfer.executed_at is None

    restarted_scheduler = Mock()
    restored = restore_scheduled_transfers(
        restarted_scheduler,
        factory,
    )
    assert restored == 1
    assert restarted_scheduler.schedule.call_args.args[0] == (transfer.transfer_id)
    assert restarted_scheduler.schedule.call_args.kwargs["replace_existing"] is True

    with factory() as session:
        stored_setup = session.get(ScheduledTransferSetup, transfer.setup_id)
        assert stored_setup is not None
        stored_setup.status = "deactivated"
        session.commit()

    inactive_scheduler = Mock()
    assert restore_scheduled_transfers(inactive_scheduler, factory) == 0
    inactive_scheduler.schedule.assert_not_called()
    with factory() as session:
        stored_transfer = session.get(ScheduledTransfer, transfer.transfer_id)
        assert stored_transfer is not None
        assert stored_transfer.status == "cancelled"

    engine.dispose()


def test_recovery_schedules_overdue_transfer_for_immediate_execution(
    tmp_path, monkeypatch
):
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    scheduled_for = datetime(2030, 1, 30, 9, 15, tzinfo=timezone.utc)
    recovered_at = datetime(2030, 1, 30, 10, 15, tzinfo=timezone.utc)
    setup = _monthly_setup(30)
    transfer = ScheduledTransfer(
        transfer_id="overdue-transfer",
        setup_id=setup.setup_id,
        scheduled_for=scheduled_for,
        status="pending",
    )

    with factory() as session:
        session.add_all([setup, transfer])
        session.commit()

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return recovered_at if tz is None else recovered_at.astimezone(tz)

    monkeypatch.setattr("app.services.scheduler.datetime", FrozenDateTime)
    restarted_scheduler = Mock()

    restored = restore_scheduled_transfers(
        restarted_scheduler,
        factory,
    )

    assert restored == 1
    restarted_scheduler.schedule.assert_called_once_with(
        transfer.transfer_id,
        scheduled_for,
        run_at=recovered_at,
        replace_existing=True,
    )

    engine.dispose()


@pytest.mark.parametrize("failure_point", ["registration", "commit"])
def test_creation_failure_leaves_no_schedule_or_orphan_job(tmp_path, failure_point):
    from sqlalchemy.orm import Session

    class FailingSession(Session):
        def commit(self):
            raise RuntimeError("commit failed")

    engine = create_engine(f"sqlite:///{tmp_path / 'failure.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(
        bind=engine,
        expire_on_commit=False,
        class_=FailingSession if failure_point == "commit" else Session,
    )
    scheduler = Mock()
    if failure_point == "registration":
        scheduler.schedule.side_effect = RuntimeError("registration failed")
    command = ScheduleTransferCommand(
        datetime(2030, 1, 1, 9, tzinfo=timezone.utc),
        TransferInterval.DAILY,
        TransferType.DEPOSIT,
        100,
        "pot",
        "account",
    )
    with pytest.raises(RuntimeError, match="failed"):
        schedule_transfer(
            scheduler,
            factory,
            Settings("client", "secret", "http://localhost"),
            "user",
            command,
            now=datetime(2029, 1, 1, tzinfo=timezone.utc),
        )
    with factory() as session:
        assert session.query(ScheduledTransferSetup).count() == 0
        assert session.query(ScheduledTransfer).count() == 0
    if failure_point == "commit":
        scheduler.remove.assert_called_once_with(scheduler.schedule.call_args.args[0])
    else:
        scheduler.remove.assert_not_called()
    engine.dispose()


def test_claim_and_restart_keep_the_same_occurrence_identity(tmp_path):
    from app.services.transfer_execution import _load_pending_execution

    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=True)
    setup = _monthly_setup(31)
    with factory() as session:
        session.add(setup)
        session.flush()
        session.add(
            ScheduledTransfer(
                transfer_id="stable-dedupe-id",
                setup_id=setup.setup_id,
                scheduled_for=datetime(2030, 1, 31, 9, 15, tzinfo=timezone.utc),
                status="pending",
            )
        )
        session.commit()
    assert _load_pending_execution("stable-dedupe-id", factory) is not None
    assert _load_pending_execution("stable-dedupe-id", factory) is None
    scheduler = Mock()
    assert (
        restore_scheduled_transfers(
            scheduler,
            factory,
        )
        == 1
    )
    assert scheduler.schedule.call_args.args[0] == "stable-dedupe-id"
    with factory() as session:
        assert session.get(ScheduledTransfer, "stable-dedupe-id").status == "pending"
        assert session.query(ScheduledTransfer).count() == 1
    engine.dispose()


@pytest.mark.parametrize("failure_point", ["registration", "commit"])
def test_finalization_failure_rolls_back_next_occurrence_and_job(
    tmp_path, failure_point
):
    from sqlalchemy.orm import Session

    from app.services.transfer_execution import _finalize_occurrence

    class FailingSession(Session):
        def commit(self):
            raise RuntimeError("commit failed")

    engine = create_engine(f"sqlite:///{tmp_path / 'finalization.db'}")
    Base.metadata.create_all(engine)
    normal_factory = sessionmaker(bind=engine)
    with normal_factory() as session:
        setup = _monthly_setup(31)
        session.add(setup)
        session.flush()
        session.add(
            ScheduledTransfer(
                transfer_id="running-transfer",
                setup_id=setup.setup_id,
                scheduled_for=datetime(2030, 1, 31, 9, 15, tzinfo=timezone.utc),
                status="running",
            )
        )
        session.commit()
    factory = (
        sessionmaker(bind=engine, class_=FailingSession)
        if failure_point == "commit"
        else normal_factory
    )
    scheduler = Mock()
    if failure_point == "registration":
        scheduler.schedule.side_effect = RuntimeError("registration failed")
    with pytest.raises(RuntimeError, match="failed"):
        _finalize_occurrence(
            "running-transfer",
            "completed",
            scheduler,
            factory,
            Settings("client", "secret", "http://localhost"),
        )
    with normal_factory() as session:
        assert session.get(ScheduledTransfer, "running-transfer").status == "running"
        assert session.query(ScheduledTransfer).count() == 1
    if failure_point == "commit":
        scheduler.remove.assert_called_once_with(scheduler.schedule.call_args.args[0])
    else:
        scheduler.remove.assert_not_called()
    engine.dispose()


def _skip_fixture(tmp_path, name, session_class=None):
    from sqlalchemy.orm import Session

    engine = create_engine(f"sqlite:///{tmp_path / name}")
    Base.metadata.create_all(engine)
    normal_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with normal_factory() as session:
        setup = _monthly_setup(31)
        session.add(setup)
        session.flush()
        session.add(
            ScheduledTransfer(
                transfer_id="pending-transfer",
                setup_id=setup.setup_id,
                scheduled_for=datetime(2030, 1, 31, 9, 15, tzinfo=timezone.utc),
                status="pending",
            )
        )
        session.commit()
    factory = sessionmaker(
        bind=engine, expire_on_commit=False, class_=session_class or Session
    )
    return engine, normal_factory, factory


def test_skip_marks_pending_skipped_and_schedules_following_occurrence(tmp_path):
    from app.services.schedules import skip_pending_transfer

    engine, factory, _ = _skip_fixture(tmp_path, "skip.db")
    scheduler = Mock()

    result = skip_pending_transfer(
        scheduler,
        factory,
        "user",
        "setup",
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )

    assert result.status == "pending"
    assert result.scheduled_for == datetime(2030, 2, 28, 9, 15, tzinfo=UK_TIMEZONE)
    scheduler.schedule.assert_called_once_with(
        result.transfer_id,
        datetime(2030, 2, 28, 9, 15, tzinfo=timezone.utc),
        replace_existing=False,
    )
    scheduler.remove.assert_called_once_with("pending-transfer")
    with factory() as session:
        assert session.get(ScheduledTransfer, "pending-transfer").status == "skipped"
        assert session.get(ScheduledTransfer, result.transfer_id).status == "pending"
    engine.dispose()


def test_skip_of_overdue_occurrence_schedules_the_next_future_one(tmp_path):
    from app.services.schedules import skip_pending_transfer

    engine, factory, _ = _skip_fixture(tmp_path, "skip-overdue.db")

    result = skip_pending_transfer(
        Mock(),
        factory,
        "user",
        "setup",
        now=datetime(2030, 3, 5, tzinfo=timezone.utc),
    )

    assert result.scheduled_for == datetime(2030, 3, 31, 9, 15, tzinfo=UK_TIMEZONE)
    engine.dispose()


@pytest.mark.parametrize("failure_point", ["registration", "commit"])
def test_skip_failure_keeps_pending_occurrence_and_job(tmp_path, failure_point):
    from sqlalchemy.orm import Session

    from app.services.schedules import skip_pending_transfer

    class FailingSession(Session):
        def commit(self):
            raise RuntimeError("commit failed")

    engine, normal_factory, factory = _skip_fixture(
        tmp_path,
        "skip-failure.db",
        FailingSession if failure_point == "commit" else None,
    )
    scheduler = Mock()
    if failure_point == "registration":
        scheduler.schedule.side_effect = RuntimeError("registration failed")

    with pytest.raises(RuntimeError, match="failed"):
        skip_pending_transfer(
            scheduler,
            factory,
            "user",
            "setup",
            now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )

    with normal_factory() as session:
        assert session.get(ScheduledTransfer, "pending-transfer").status == "pending"
        assert session.query(ScheduledTransfer).count() == 1
    if failure_point == "commit":
        scheduler.remove.assert_called_once_with(scheduler.schedule.call_args.args[0])
    else:
        scheduler.remove.assert_not_called()
    engine.dispose()


def test_skip_waiting_on_execution_does_not_skip_the_successor(
    tmp_path, monkeypatch
):
    from threading import Lock

    from app.domain.transfers import NoPendingTransferError
    from app.services import schedules

    engine, factory, _ = _skip_fixture(tmp_path, "skip-race.db")

    class ExecutionHoldsLock:
        """Finish the pending occurrence while skip waits for the user lock."""

        def __init__(self):
            self.lock = Lock()

        def acquire(self):
            with factory() as session:
                session.get(ScheduledTransfer, "pending-transfer").status = "completed"
                session.add(
                    ScheduledTransfer(
                        transfer_id="successor",
                        setup_id="setup",
                        scheduled_for=datetime(2030, 2, 28, 9, 15, tzinfo=timezone.utc),
                        status="pending",
                    )
                )
                session.commit()
            self.lock.acquire()

        def release(self):
            self.lock.release()

    monkeypatch.setattr(
        schedules, "user_execution_lock", lambda user_id: ExecutionHoldsLock()
    )
    scheduler = Mock()

    with pytest.raises(NoPendingTransferError):
        schedules.skip_pending_transfer(
            scheduler,
            factory,
            "user",
            "setup",
            now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )

    with factory() as session:
        assert session.get(ScheduledTransfer, "successor").status == "pending"
    scheduler.schedule.assert_not_called()
    scheduler.remove.assert_not_called()
    engine.dispose()
