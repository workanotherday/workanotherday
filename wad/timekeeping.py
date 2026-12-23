"""Changes to the time a contract records: days off on one in days, hours on one in hours.

The calendar's views and the MCP tools both make them here, so each rule a change is held to is
written once. A change the contract does not take raises `RefusedError` with the sentence saying why
and the day it is about, and leaves the day as it was.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from wad.calendar_utils import HoursError, is_weekend, parse_hours
from wad.models import LoggedHours, TimeOff, TimeUnit

if TYPE_CHECKING:
    import datetime
    import decimal
    from collections.abc import Callable

    from django.db.models import QuerySet

    from wad.models import Contract


class RefusedError(Exception):
    """A change the contract does not take: the sentence saying why, and the day it is about where it is one day's."""

    def __init__(self, reason: str, day: datetime.date | None = None) -> None:
        super().__init__(reason)
        self.day = day

    def described(self, written: Callable[[datetime.date], str] = str) -> str:
        """The refusal as the reader is told it, naming the day first where it is about one.

        `written` writes the day: ISO for a model, the site's own date format on a page.
        """
        return f"{written(self.day)}: {self}" if self.day else str(self)


def ensure_tracked_in(contract: Contract, unit: TimeUnit) -> None:
    """Refuse what the contract does not record: days off on one in hours, hours on one in days, and
    either on one whose time is not tracked."""
    if contract.unit != unit:
        tracked = f"tracked in {contract.get_unit_display().lower()}" if contract.tracks_time else "not tracked"
        message = f"{contract.name} is {tracked}."
        raise RefusedError(message)


def day_off_hours(contract: Contract, *, half: bool) -> int:
    """The hours a whole or a half day off takes off the contract's working day."""
    return contract.working_hours_per_day // 2 if half else contract.working_hours_per_day


def set_day_off(contract: Contract, day: datetime.date, hours: int | None) -> None:
    """Book a day off for these hours, or make it a working day again where they are None.

    Only a weekday of the term, as the calendar draws only those as days to press.
    """
    ensure_tracked_in(contract, TimeUnit.DAY)
    if is_weekend(day):
        raise RefusedError("Falls on a weekend.", day)
    _ensure_in_term(contract, day)

    if hours is None:
        TimeOff.objects.filter(contract=contract, date=day).delete()
    else:
        TimeOff.objects.update_or_create(contract=contract, date=day, defaults={"hours": hours})


def log_hours(contract: Contract, day: datetime.date, typed: str) -> decimal.Decimal | None:
    """Set the hours worked on one day as typed, read by `parse_hours`, and return what is logged.

    Empty or zero clears the day. What cannot be a day's hours is refused, so a typo never takes
    away hours already logged.
    """
    ensure_tracked_in(contract, TimeUnit.HOUR)
    _ensure_in_term(contract, day)

    try:
        hours = parse_hours(typed)
    except HoursError as error:
        raise RefusedError(str(error), day) from error

    if hours is None:
        LoggedHours.objects.filter(contract=contract, date=day).delete()
    else:
        LoggedHours.objects.update_or_create(contract=contract, date=day, defaults={"hours": hours})

    return hours


def outside_term(contract: Contract) -> QuerySet[TimeOff] | QuerySet[LoggedHours]:
    """What a term edited inward left outside it: the days off of a contract in days, the hours logged on one in hours.

    A contract holds no records of the other kind, as what is recorded fixes its unit, and one whose
    time is not tracked holds none.
    """
    records = contract.logged_hours if contract.tracked_in_hours else contract.time_off

    return records.exclude(date__range=(contract.start_date, contract.end_date))


def deletes_outside_term(contract: Contract, unit: str, day_length: int) -> bool:
    """Whether changing the contract to this unit and length of day deletes what is outside its term.

    The term extended again would bring it back in the wrong unit or length. Hours logged are the
    hours themselves, whatever the length of day.
    """
    changed = unit != contract.unit or (not contract.tracked_in_hours and day_length != contract.working_hours_per_day)

    return changed and outside_term(contract).exists()


def _ensure_in_term(contract: Contract, day: datetime.date) -> None:
    if not contract.start_date <= day <= contract.end_date:
        raise RefusedError("Outside the contract's term.", day)
