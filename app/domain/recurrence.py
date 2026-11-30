"""Pure calendar rules for recurring UK-local schedules."""

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from app.domain.time import UK_TIMEZONE, as_utc
from app.domain.transfers import TransferInterval


@dataclass(frozen=True)
class Recurrence:
    scheduled_date: date
    hour: int
    minute: int
    interval: TransferInterval
    month_end_offset: int | None = None


def next_occurrence(setup: Recurrence, previous_scheduled_for: datetime) -> datetime:
    previous = as_utc(previous_scheduled_for).astimezone(UK_TIMEZONE)
    if setup.interval == TransferInterval.DAILY.value:
        next_date = previous.date() + timedelta(days=1)
    elif setup.interval == TransferInterval.WEEKLY.value:
        next_date = previous.date() + timedelta(weeks=1)
    else:
        next_date = _next_month(
            previous.date(), setup.scheduled_date.day, setup.month_end_offset
        )

    local = datetime.combine(
        next_date,
        time(setup.hour, setup.minute),
        tzinfo=UK_TIMEZONE,
    )
    return local.astimezone(timezone.utc)


def _next_month(
    previous: date, requested_day: int, month_end_offset: int | None
) -> date:
    month_index = previous.year * 12 + previous.month
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    last_day = calendar.monthrange(year, month)[1]
    if month_end_offset is not None:
        return date(year, month, last_day - month_end_offset)
    return date(year, month, min(requested_day, last_day))
