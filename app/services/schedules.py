"""Application workflows for scheduling, editing, skipping, and cancelling transfers."""

from datetime import datetime, timedelta, timezone
from uuid import uuid6

from sqlalchemy import func, select

from app.config import Settings
from app.db.models import MonzoCredential, ScheduledTransfer, ScheduledTransferSetup
from app.db.session import SessionFactory
from app.domain.connection import ConnectionStatus
from app.domain.errors import SessionAuthenticationError
from app.domain.scheduling import TransferJobs
from app.domain.time import UK_TIMEZONE
from app.domain.time import as_utc as _as_utc
from app.domain.transfers import (
    InvalidScheduleError,
    NoPendingTransferError,
    ScheduledTransferDetails,
    ScheduledTransfersPage,
    ScheduleNotFoundError,
    ScheduleQuotaExceededError,
    ScheduleTransferCommand,
    TransferInterval,
    TransferStatus,
    TransferType,
    UpdateScheduleCommand,
    validate_month_end_offset,
)
from app.observability import get_logger
from app.services.authorization import decode_user_id
from app.services.payment_triggers import deactivate_user_payment_triggers
from app.services.transfer_execution import next_future_occurrence
from app.services.user_locks import user_execution_lock

MAX_ACTIVE_SCHEDULES_PER_USER = 50
MAX_SCHEDULE_CREATIONS_PER_USER_PER_DAY = 100
logger = get_logger(__name__)


def list_scheduled_transfers(
    session_factory: SessionFactory,
    user_id: str,
    *,
    statuses: tuple[TransferStatus, ...],
    limit: int,
    offset: int,
    account_id: str | None = None,
    pot_id: str | None = None,
) -> ScheduledTransfersPage:
    """Return a filtered page of the authenticated user's transfers."""
    with session_factory() as session:
        filters = [
            ScheduledTransferSetup.user_id == user_id,
            ScheduledTransfer.status.in_(statuses),
        ]
        if account_id is not None:
            filters.append(ScheduledTransferSetup.account_id == account_id)
        if pot_id is not None:
            filters.append(ScheduledTransferSetup.pot_id == pot_id)
        total = session.scalar(
            select(func.count())
            .select_from(ScheduledTransfer)
            .join(
                ScheduledTransferSetup,
                ScheduledTransfer.setup_id == ScheduledTransferSetup.setup_id,
            )
            .where(*filters)
        )
        rows = session.execute(
            select(ScheduledTransfer, ScheduledTransferSetup)
            .join(
                ScheduledTransferSetup,
                ScheduledTransfer.setup_id == ScheduledTransferSetup.setup_id,
            )
            .where(*filters)
            .order_by(
                ScheduledTransfer.created_at.desc(),
                ScheduledTransfer.transfer_id.desc(),
            )
            .limit(limit)
            .offset(offset)
        ).all()

        return ScheduledTransfersPage(
            items=[_transfer_details(setup, transfer) for transfer, setup in rows],
            total=total or 0,
            limit=limit,
            offset=offset,
        )


def _transfer_details(
    setup: ScheduledTransferSetup, transfer: ScheduledTransfer
) -> ScheduledTransferDetails:
    return ScheduledTransferDetails(
        setup_id=setup.setup_id,
        transfer_id=transfer.transfer_id,
        scheduled_for=_as_utc(transfer.scheduled_for).astimezone(UK_TIMEZONE),
        created_at=_as_utc(transfer.created_at).astimezone(UK_TIMEZONE),
        interval=TransferInterval(setup.interval),
        transfer_type=TransferType(setup.transfer_type),
        amount=transfer.amount if transfer.amount is not None else setup.amount,
        setup_status=setup.status,
        status=transfer.status,
        executed_at=(
            _as_utc(transfer.executed_at).astimezone(UK_TIMEZONE)
            if transfer.executed_at is not None
            else None
        ),
        month_end_offset=setup.month_end_offset,
    )


def _schedule_transfer_unlocked(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    settings: Settings,
    user_id: str,
    command: ScheduleTransferCommand,
    *,
    now: datetime | None = None,
) -> ScheduledTransferDetails:
    scheduled_at = command.scheduled_for.astimezone(UK_TIMEZONE)
    current_time = (now or datetime.now(timezone.utc)).astimezone(UK_TIMEZONE)
    if scheduled_at <= current_time:
        raise InvalidScheduleError("datetime must be in the future")

    with session_factory() as session:
        created_today = session.scalar(
            select(func.count())
            .select_from(ScheduledTransferSetup)
            .where(
                ScheduledTransferSetup.user_id == user_id,
                ScheduledTransferSetup.created_at
                >= current_time.astimezone(timezone.utc) - timedelta(days=1),
            )
        )
        if created_today >= MAX_SCHEDULE_CREATIONS_PER_USER_PER_DAY:
            raise ScheduleQuotaExceededError
        active_count = session.scalar(
            select(func.count())
            .select_from(ScheduledTransferSetup)
            .where(
                ScheduledTransferSetup.user_id == user_id,
                ScheduledTransferSetup.status == "active",
            )
        )
    if active_count >= MAX_ACTIVE_SCHEDULES_PER_USER:
        raise ScheduleQuotaExceededError

    setup_id = str(uuid6())
    setup = ScheduledTransferSetup(
        setup_id=setup_id,
        user_id=user_id,
        scheduled_date=scheduled_at.date(),
        hour=scheduled_at.hour,
        minute=scheduled_at.minute,
        interval=command.interval.value,
        month_end_offset=command.month_end_offset,
        transfer_type=command.transfer_type.value,
        amount=command.amount,
        pot_id=command.pot_id,
        account_id=command.account_id,
        status="active",
    )
    transfer = ScheduledTransfer(
        setup_id=setup_id,
        scheduled_for=scheduled_at.astimezone(timezone.utc),
        status="pending",
    )
    job_registered = False

    try:
        with session_factory() as session:
            session.add(setup)
            session.flush()
            session.add(transfer)
            session.flush()
            scheduler.schedule(
                transfer.transfer_id,
                transfer.scheduled_for,
                replace_existing=False,
            )
            job_registered = True
            result = _transfer_details(setup, transfer)
            session.commit()
    except Exception:
        if job_registered:
            scheduler.remove(transfer.transfer_id)
        raise

    logger.info(
        "scheduled_transfer_created setup_id=%s transfer_id=%s transfer_type=%s "
        "interval=%s month_end_offset=%s",
        result.setup_id,
        result.transfer_id,
        result.transfer_type.value,
        result.interval.value,
        result.month_end_offset,
    )
    return result


def schedule_transfer(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    settings: Settings,
    user_id: str,
    command: ScheduleTransferCommand,
    *,
    now: datetime | None = None,
    session_token: str | None = None,
) -> ScheduledTransferDetails:
    lock = user_execution_lock(user_id)
    lock.acquire()
    try:
        if (
            session_token is not None
            and decode_user_id(session_token, settings, session_factory) != user_id
        ):
            raise SessionAuthenticationError
        return _schedule_transfer_unlocked(
            scheduler, session_factory, settings, user_id, command, now=now
        )
    finally:
        lock.release()


def update_scheduled_transfer(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    settings: Settings,
    user_id: str,
    setup_id: str,
    command: UpdateScheduleCommand,
    *,
    session_token: str | None = None,
) -> ScheduledTransferDetails:
    """Change a setup's amount, datetime, or monthly rule."""
    lock = user_execution_lock(user_id)
    lock.acquire()
    try:
        if (
            session_token is not None
            and decode_user_id(session_token, settings, session_factory) != user_id
        ):
            raise SessionAuthenticationError
        return _update_scheduled_transfer_locked(
            scheduler, session_factory, user_id, setup_id, command
        )
    finally:
        lock.release()


def _update_scheduled_transfer_locked(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    setup_id: str,
    command: UpdateScheduleCommand,
) -> ScheduledTransferDetails:
    next_transfer: ScheduledTransfer | None = None
    job_registered = False
    replaced_ids: list[str] = []
    try:
        with session_factory() as session:
            setup = session.get(ScheduledTransferSetup, setup_id)
            if setup is None or setup.user_id != user_id:
                raise ScheduleNotFoundError
            pending = session.scalars(
                select(ScheduledTransfer)
                .where(
                    ScheduledTransfer.setup_id == setup_id,
                    ScheduledTransfer.status == "pending",
                )
                .order_by(ScheduledTransfer.scheduled_for)
            ).all()
            if setup.status != "active" or not pending:
                raise NoPendingTransferError

            if (
                command.change_month_end_offset
                and setup.interval != TransferInterval.MONTHLY
            ):
                raise InvalidScheduleError(
                    "month_end_offset requires a monthly interval"
                )
            if command.amount is not None:
                setup.amount = command.amount
            current = pending[0]
            month_end_offset = (
                command.month_end_offset
                if command.change_month_end_offset
                else setup.month_end_offset
            )
            rule_changed = month_end_offset != setup.month_end_offset
            if command.scheduled_for is not None or rule_changed:
                # Without a new datetime, a rule change keeps the pending
                # occurrence's time, which must then fit the new rule.
                scheduled_at = (
                    command.scheduled_for or _as_utc(current.scheduled_for)
                ).astimezone(UK_TIMEZONE)
                if scheduled_at <= datetime.now(timezone.utc):
                    raise InvalidScheduleError("datetime must be in the future")
                if month_end_offset is not None:
                    validate_month_end_offset(
                        month_end_offset,
                        TransferInterval(setup.interval),
                        scheduled_at,
                    )
                setup.month_end_offset = month_end_offset
                setup.scheduled_date = scheduled_at.date()
                if command.scheduled_for is not None:
                    # A pending time shifted by the spring clock change must not
                    # replace the schedule's requested local time.
                    setup.hour = scheduled_at.hour
                    setup.minute = scheduled_at.minute
                # Replace the occurrence so an already-fired job for the old
                # occurrence finds it cancelled instead of running early.
                for transfer in pending:
                    transfer.status = "cancelled"
                replaced_ids = [transfer.transfer_id for transfer in pending]
                next_transfer = ScheduledTransfer(
                    setup_id=setup_id,
                    scheduled_for=scheduled_at.astimezone(timezone.utc),
                    status="pending",
                )
                session.add(next_transfer)
                session.flush()
                scheduler.schedule(
                    next_transfer.transfer_id,
                    next_transfer.scheduled_for,
                    replace_existing=False,
                )
                job_registered = True
                current = next_transfer
            result = _transfer_details(setup, current)
            session.commit()
    except Exception:
        if job_registered and next_transfer is not None:
            scheduler.remove(next_transfer.transfer_id)
        raise

    for transfer_id in replaced_ids:
        scheduler.remove(transfer_id)
    logger.info(
        "scheduled_transfer_updated setup_id=%s transfer_id=%s amount_changed=%s "
        "datetime_changed=%s rule_changed=%s month_end_offset=%s",
        result.setup_id,
        result.transfer_id,
        command.amount is not None,
        command.scheduled_for is not None,
        rule_changed,
        result.month_end_offset,
    )
    return result


def cancel_scheduled_transfer(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    setup_id: str,
) -> None:
    lock = user_execution_lock(user_id)
    lock.acquire()
    try:
        return _cancel_scheduled_transfer_locked(
            scheduler, session_factory, user_id, setup_id
        )
    finally:
        lock.release()


def _cancel_scheduled_transfer_locked(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    setup_id: str,
) -> None:
    with session_factory() as session:
        setup = session.get(ScheduledTransferSetup, setup_id)
        if setup is None or setup.user_id != user_id:
            raise ScheduleNotFoundError

        pending = session.scalars(
            select(ScheduledTransfer).where(
                ScheduledTransfer.setup_id == setup_id,
                ScheduledTransfer.status == "pending",
            )
        ).all()
        setup.status = "deactivated"
        for transfer in pending:
            transfer.status = "cancelled"
        transfer_ids = [transfer.transfer_id for transfer in pending]
        session.commit()

    for transfer_id in transfer_ids:
        scheduler.remove(transfer_id)
    logger.info(
        "scheduled_transfer_cancelled setup_id=%s cancelled_count=%d",
        setup_id,
        len(transfer_ids),
    )
    return None


def skip_pending_transfer(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    setup_id: str,
    *,
    now: datetime | None = None,
) -> ScheduledTransferDetails:
    """Skip a setup's pending occurrence and schedule the one after it."""
    # Read the target before waiting for the lock: if it executes meanwhile,
    # its successor must not be skipped in its place.
    expected_transfer_id = _pending_transfer_id(session_factory, setup_id)
    lock = user_execution_lock(user_id)
    lock.acquire()
    try:
        return _skip_pending_transfer_locked(
            scheduler,
            session_factory,
            user_id,
            setup_id,
            expected_transfer_id,
            now=now,
        )
    finally:
        lock.release()


def _pending_transfer_id(session_factory: SessionFactory, setup_id: str) -> str | None:
    with session_factory() as session:
        return session.scalar(
            select(ScheduledTransfer.transfer_id)
            .where(
                ScheduledTransfer.setup_id == setup_id,
                ScheduledTransfer.status == "pending",
            )
            .order_by(ScheduledTransfer.scheduled_for)
        )


def _skip_pending_transfer_locked(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    setup_id: str,
    expected_transfer_id: str | None,
    *,
    now: datetime | None,
) -> ScheduledTransferDetails:
    current_time = now or datetime.now(timezone.utc)
    next_transfer: ScheduledTransfer | None = None
    job_registered = False
    try:
        with session_factory() as session:
            setup = session.get(ScheduledTransferSetup, setup_id)
            if setup is None or setup.user_id != user_id:
                raise ScheduleNotFoundError
            skipped = session.scalars(
                select(ScheduledTransfer)
                .where(
                    ScheduledTransfer.setup_id == setup_id,
                    ScheduledTransfer.status == "pending",
                )
                .order_by(ScheduledTransfer.scheduled_for)
            ).first()
            if (
                setup.status != "active"
                or skipped is None
                or skipped.transfer_id != expected_transfer_id
            ):
                raise NoPendingTransferError

            skipped.status = "skipped"
            skipped_transfer_id = skipped.transfer_id
            next_transfer = ScheduledTransfer(
                setup_id=setup_id,
                scheduled_for=next_future_occurrence(
                    setup, skipped.scheduled_for, current_time
                ),
                status="pending",
            )
            session.add(next_transfer)
            session.flush()
            scheduler.schedule(
                next_transfer.transfer_id,
                next_transfer.scheduled_for,
                replace_existing=False,
            )
            job_registered = True
            result = _transfer_details(setup, next_transfer)
            session.commit()
    except Exception:
        if job_registered and next_transfer is not None:
            scheduler.remove(next_transfer.transfer_id)
        raise

    scheduler.remove(skipped_transfer_id)
    logger.info(
        "scheduled_transfer_skipped setup_id=%s skipped_transfer_id=%s "
        "transfer_id=%s",
        setup_id,
        skipped_transfer_id,
        result.transfer_id,
    )
    return result


def disconnect_user_schedules(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
    *,
    session_token: str,
    settings: Settings,
) -> int:
    """Revoke sessions and deactivate schedules and payment triggers before disconnecting."""
    lock = user_execution_lock(user_id)
    lock.acquire()
    try:
        if decode_user_id(session_token, settings, session_factory) != user_id:
            raise SessionAuthenticationError
        return _disconnect_user_schedules_locked(scheduler, session_factory, user_id)
    finally:
        lock.release()


def _disconnect_user_schedules_locked(
    scheduler: TransferJobs,
    session_factory: SessionFactory,
    user_id: str,
) -> int:
    with session_factory() as session:
        setups = session.scalars(
            select(ScheduledTransferSetup).where(
                ScheduledTransferSetup.user_id == user_id,
                ScheduledTransferSetup.status == "active",
            )
        ).all()
        setup_ids = [setup.setup_id for setup in setups]
        transfer_ids: list[str] = []
        if setup_ids:
            for setup in setups:
                setup.status = "deactivated"
            pending = session.scalars(
                select(ScheduledTransfer).where(
                    ScheduledTransfer.setup_id.in_(setup_ids),
                    ScheduledTransfer.status == "pending",
                )
            ).all()
            for transfer in pending:
                transfer.status = "cancelled"
                transfer_ids.append(transfer.transfer_id)
        deactivate_user_payment_triggers(session, user_id)
        credential = session.get(MonzoCredential, user_id)
        if credential is not None:
            credential.session_version = (credential.session_version or 0) + 1
            credential.connection_status = ConnectionStatus.REVOCATION_PENDING
        session.commit()

    for transfer_id in transfer_ids:
        scheduler.remove(transfer_id)
    return len(transfer_ids)
