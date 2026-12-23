from __future__ import annotations

import calendar
import datetime
import decimal
import zoneinfo
from fractions import Fraction
from typing import TYPE_CHECKING, NamedTuple, Protocol, TypedDict

from django.conf import settings

from wad import figures

MONTHS_IN_A_YEAR = 12

# The years an MCP tool or an address may name. Every schedule looks at the year after as well -
# December's payment, the return, the file and the health settlement all fall in the following
# spring - so a year at the edge of what a date can represent raises rather than answering.
FIRST_YEAR = 1990
LAST_YEAR = 2100

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from wad.models import Contract


class ContractInfo(Protocol):
    start_date: datetime.date
    end_date: datetime.date
    max_working_days: int | None
    working_hours_per_day: int


class HoursContractInfo(Protocol):
    start_date: datetime.date
    end_date: datetime.date
    max_hours_per_month: int | None


class TimeOffEntry(Protocol):
    date: datetime.date
    hours: int


class LoggedHoursEntry(Protocol):
    date: datetime.date
    hours: decimal.Decimal


class HolidayEntry(Protocol):
    date: datetime.date


class YearStats(TypedDict):
    year: int
    period_start: datetime.date
    period_end: datetime.date
    is_full_year: bool
    total_weekdays: int
    # max_working_days, days_over_or_under, budget and budget_remaining are None for a contract
    # with no cap.
    max_working_days: int | None
    time_off_days: float
    effective_working_days: float
    days_over_or_under: float | None
    budget: int | None
    budget_used: float
    budget_remaining: float | None
    home_holidays_on_weekdays: int
    client_holidays_on_weekdays: int
    overlapping_holidays_on_weekdays: int


class MonthlySummary(TypedDict):
    year: int
    month: int
    weekdays: int
    time_off_days: float
    net_working_days: float


class MonthlyHours(TypedDict):
    year: int
    month: int
    hours: decimal.Decimal
    # None for a contract with no cap, which has no limit to be over or under.
    max_hours_per_month: int | None
    hours_over_or_under: decimal.Decimal | None


class WorkedDay(NamedTuple):
    date: datetime.date
    hours: int | decimal.Decimal


class HoursError(ValueError):
    """Raised for what cannot be a day's hours, which leaves the day's hours as they were."""


# What a day's hours are kept in, and the most a day can hold.
HALF_HOUR = decimal.Decimal("0.5")
HOURS_IN_A_DAY = 24


def is_weekend(date: datetime.date) -> bool:
    return date.weekday() >= 5


POLAND_TZ = zoneinfo.ZoneInfo("Europe/Warsaw")


def now_in_poland() -> datetime.datetime:
    """The current time in Poland, which today_in_poland reads its date off.

    Every date and time the application writes or compares is read here. With the fakes on it is
    the business clock's (wad/fakes/clock.py), moved on by the offset kept in the database, so
    moving the clock moves them all together. The offset is added to the instant rather than to
    Polish wall time, so the business clock runs on through a change to or from summer time as
    the real one does, never skipping back.
    """
    if not settings.FAKE_CLOCK:
        return datetime.datetime.now(tz=POLAND_TZ)

    from wad.fakes import clock

    return (datetime.datetime.now(tz=datetime.UTC) + clock.offset()).astimezone(POLAND_TZ)


def today_in_poland() -> datetime.date:
    """The current date in Poland, which is where every date here has its legal meaning.

    Issue dates, revenue dates, payment dates and deadlines are all Polish civil days. The
    server keeps UTC, which runs one or two hours behind Polish time, so the date read off
    the UTC clock spends the first hours of every Polish day claiming to be the day before.
    """
    return now_in_poland().date()


def _hours_per_day(contract: ContractInfo) -> int:
    """A full working day's hours, which every day count here is measured against.

    Never zero. A contract that reached the database with zero hours would otherwise make
    its own calendar, summary and invoice pages raise, and there is no screen left to
    correct it from.
    """
    return contract.working_hours_per_day or 8


def get_weekdays_in_range(start_date: datetime.date, end_date: datetime.date) -> int:
    total_days = (end_date - start_date).days + 1
    if total_days <= 0:
        return 0
    full_weeks, remainder = divmod(total_days, 7)
    weekdays = full_weeks * 5
    start_dow = start_date.weekday()
    for i in range(remainder):
        if (start_dow + i) % 7 < 5:
            weekdays += 1
    return weekdays


def get_month_calendar(year: int, month: int) -> list[list[datetime.date | None]]:
    """Return weeks as lists of 7 entries (date or None), Monday-start."""
    cal = calendar.Calendar(firstweekday=0)
    weeks = []
    for week in cal.monthdatescalendar(year, month):
        row = []
        for day in week:
            if day.month == month:
                row.append(day)
            else:
                row.append(None)
        weeks.append(row)
    return weeks


def months_covered(period_start: datetime.date, period_end: datetime.date) -> Fraction:
    """How much of a year the period spans, counted in calendar months.

    A month the period runs through end to end counts as one. A month it runs through part of
    counts as that part of the month's own length, so a term starting mid-month is not rounded
    up to the whole of it.
    """
    covered = Fraction(0)

    month_start = period_start.replace(day=1)
    while month_start <= period_end:
        month_length = calendar.monthrange(month_start.year, month_start.month)[1]
        month_end = month_start.replace(day=month_length)

        first = max(month_start, period_start)
        last = min(month_end, period_end)
        covered += Fraction((last - first).days + 1, month_length)

        # Stopped at the last month rather than at the day after it, which past December 9999
        # is no date.
        if month_end >= period_end:
            break
        month_start = month_end + datetime.timedelta(days=1)

    return covered


def prorated_max_working_days(period_start: datetime.date, period_end: datetime.date, annual_max: int) -> int:
    """The day cap for one calendar year, reduced to the part of it the contract covers.

    The cap is an annual one, so a year the contract runs through for only part of its length
    carries only that part of the cap. The share is counted in months, the measure that reconstructs
    the annual figure: a year split into whole months across two contracts, or across the two years
    of one contract, gives shares that add back up to the cap, which counting days cannot promise.
    By day, flooring alone loses some of it: for February 2026 to January 2027 a cap of 216 comes to 197 + 18,
    against 198 + 18 by month. And a term crossing a leap year covers 306/366 + 59/365 of two years, which
    is not one year.

    Floored, because the cap is a ceiling on billable days and part of a day cannot be billed. A
    term broken on month boundaries divides exactly and loses nothing to it.
    """
    return int(annual_max * months_covered(period_start, period_end) / MONTHS_IN_A_YEAR)


def compute_stats(
    contract: ContractInfo,
    time_off_entries: Iterable[TimeOffEntry],
    home_holidays: Iterable[HolidayEntry],
    client_holidays: Iterable[HolidayEntry],
) -> list[YearStats]:
    """Working day statistics for a contract, one entry per calendar year it runs through.

    The day cap is per calendar year, so each year is counted on its own:
    days left unbilled in one year are not available to another, and a year the contract
    only covers part of carries a proportionate share of the cap.

    Args:
        contract: Contract object with start_date, end_date, max_working_days,
                  working_hours_per_day
        time_off_entries: iterable of TimeOff objects (each has .date and .hours)
        home_holidays: iterable of Holiday objects (each has .date)
        client_holidays: iterable of Holiday objects (each has .date)

    Each entry carries the year, the term clamped to it, and its day counts:
    total_weekdays, max_working_days, time_off_days,
    effective_working_days, days_over_or_under, budget, budget_used, budget_remaining and
    the three holiday counts. A contract with no cap has nothing to measure against, so its
    max_working_days, days_over_or_under, budget and budget_remaining are None and the rest
    are counted as for any other.
    """
    time_off = list(time_off_entries)
    home = list(home_holidays)
    client = list(client_holidays)

    years = range(contract.start_date.year, contract.end_date.year + 1)

    return [year_stats(contract, year, time_off, home, client) for year in years]


def year_stats(
    contract: ContractInfo,
    year: int,
    time_off: Sequence[TimeOffEntry],
    home: Sequence[HolidayEntry],
    client: Sequence[HolidayEntry],
) -> YearStats:
    """The working day statistics of one calendar year of a contract's term, as `compute_stats`
    gives them for each, for a page that needs only that year."""
    hours_per_day = _hours_per_day(contract)
    period_start = max(contract.start_date, datetime.date(year, 1, 1))
    period_end = min(contract.end_date, datetime.date(year, 12, 31))

    total_weekdays = get_weekdays_in_range(period_start, period_end)

    hours_off = sum(e.hours for e in time_off if period_start <= e.date <= period_end)
    time_off_days = hours_off / hours_per_day
    effective_working_days = total_weekdays - time_off_days

    home_dates = {h.date for h in home if period_start <= h.date <= period_end and not is_weekend(h.date)}
    client_dates = {h.date for h in client if period_start <= h.date <= period_end and not is_weekend(h.date)}

    # Budget: how many days the user can take off and still stay within the limit, which only a
    # contract with a cap has.
    max_working_days: int | None = None
    budget: int | None = None
    days_over_or_under: float | None = None
    budget_remaining: float | None = None
    if contract.max_working_days is not None:
        max_working_days = prorated_max_working_days(period_start, period_end, contract.max_working_days)
        budget = total_weekdays - max_working_days
        days_over_or_under = max_working_days - effective_working_days
        budget_remaining = budget - time_off_days

    return {
        "year": year,
        "period_start": period_start,
        "period_end": period_end,
        "is_full_year": period_start == datetime.date(year, 1, 1) and period_end == datetime.date(year, 12, 31),
        "total_weekdays": total_weekdays,
        "max_working_days": max_working_days,
        "time_off_days": time_off_days,
        "effective_working_days": effective_working_days,
        "days_over_or_under": days_over_or_under,
        "budget": budget,
        "budget_used": time_off_days,
        "budget_remaining": budget_remaining,
        "home_holidays_on_weekdays": len(home_dates),
        "client_holidays_on_weekdays": len(client_dates),
        "overlapping_holidays_on_weekdays": len(home_dates & client_dates),
    }


def compute_monthly_summary(contract: ContractInfo, time_off_entries: Iterable[TimeOffEntry]) -> list[MonthlySummary]:
    """Per-month breakdown of working days within the contract period.

    Returns a list of dicts, one per month in the contract period, each with:
        year, month, weekdays, time_off_days, net_working_days
    """
    hours_per_day = _hours_per_day(contract)

    # Pre-group time-off hours by (year, month). Only what falls inside the term counts, the
    # same days the yearly stats measure: a contract edited inward leaves its old rows behind,
    # and a day the year does not count is not one a month may claim.
    monthly_hours: dict[tuple[int, int], int] = {}
    for entry in time_off_entries:
        if not contract.start_date <= entry.date <= contract.end_date:
            continue

        key = (entry.date.year, entry.date.month)
        monthly_hours[key] = monthly_hours.get(key, 0) + entry.hours

    months: list[MonthlySummary] = []
    current = contract.start_date.replace(day=1)
    end_month = contract.end_date.replace(day=1)

    while current <= end_month:
        year, month = current.year, current.month

        # Clamp to contract period
        month_start = max(
            datetime.date(year, month, 1),
            contract.start_date,
        )
        last_day = calendar.monthrange(year, month)[1]
        month_end = min(
            datetime.date(year, month, last_day),
            contract.end_date,
        )

        weekdays = get_weekdays_in_range(month_start, month_end)
        time_off_hours = monthly_hours.get((year, month), 0)
        time_off_days = time_off_hours / hours_per_day
        net_working_days = weekdays - time_off_days

        months.append(
            {
                "year": year,
                "month": month,
                "weekdays": weekdays,
                "time_off_days": time_off_days,
                "net_working_days": net_working_days,
            }
        )

        # Advance to next month
        current = datetime.date(year + 1, 1, 1) if month == 12 else datetime.date(year, month + 1, 1)

    return months


def worked_in(contract: Contract, year: int, month: int) -> float:
    """What a month of the contract comes to in its unit: its net working days, or the hours logged in
    it. 0 where its time is not tracked."""
    if not contract.tracks_time:
        return 0.0
    if contract.tracked_in_hours:
        entries = contract.logged_hours.filter(date__year=year, date__month=month)
        return float(month_hours(contract, entries, year, month)["hours"])

    summary = compute_monthly_summary(contract, list(contract.time_off.all()))
    return next((float(m["net_working_days"]) for m in summary if (m["year"], m["month"]) == (year, month)), 0.0)


def worked_days(
    contract: ContractInfo, time_off_entries: Iterable[TimeOffEntry], year: int, month: int
) -> list[WorkedDay]:
    """The days of a month worked on a contract, each with the hours worked on it.

    Worked means what every other count here means by it: a weekday inside the term, less
    whatever time off is booked on it, so the days listed add up to the month's
    net_working_days. A day booked off in full is left out, and a holiday is a working day
    until it is booked off.
    """
    hours_per_day = _hours_per_day(contract)
    booked = {entry.date: entry.hours for entry in time_off_entries}

    day = max(datetime.date(year, month, 1), contract.start_date)
    last = min(datetime.date(year, month, calendar.monthrange(year, month)[1]), contract.end_date)

    days: list[WorkedDay] = []
    while day <= last:
        hours = hours_per_day - booked.get(day, 0)
        if not is_weekend(day) and hours > 0:
            days.append(WorkedDay(date=day, hours=hours))

        day += datetime.timedelta(days=1)

    return days


def days_in(contract: ContractInfo, days: Iterable[WorkedDay]) -> float:
    """How many full working days the hours worked on `days` come to.

    Counted from the days themselves, so a record's total and the rows above it can only
    agree: time off booked on a weekend, or more of it than a day now holds, takes nothing
    off a row and so takes nothing off the total either.
    """
    return float(sum(day.hours for day in days)) / _hours_per_day(contract)


def parse_hours(typed: str) -> decimal.Decimal | None:
    """A day's hours as typed, made into what is logged: None for no hours.

    Rounded to the nearest half hour and raised to half an hour at least, so a day logged at all
    is never logged as nothing. Empty or zero is no hours. A comma is read as the decimal point
    it is in most of Europe. What cannot be a day's hours - not a number, below zero, above 24 -
    raises HoursError: it is a typo rather than a figure to be corrected into some other one.
    """
    text = typed.strip().replace(",", ".")
    if not text:
        return None

    hours = figures.read(text)
    if hours is None or not 0 <= hours <= HOURS_IN_A_DAY:
        message = f"Enter hours from 0.5 to {HOURS_IN_A_DAY}."
        raise HoursError(message)

    if hours == 0:
        return None

    halves = (hours / HALF_HOUR).quantize(decimal.Decimal(1), rounding=decimal.ROUND_HALF_UP)
    return max(HALF_HOUR, halves * HALF_HOUR)


def compute_monthly_hours(
    contract: HoursContractInfo, logged_entries: Iterable[LoggedHoursEntry]
) -> list[MonthlyHours]:
    """The hours logged in each month of a contract tracked in hours, against its monthly cap.

    Only what falls inside the term counts, as for days off: a contract edited inward leaves its
    old rows behind, and a day outside the term is not one a month may claim. The cap is the
    whole month's, in a month the term covers only part of as well, since it bounds the hours of
    a month rather than an average of them.
    """
    monthly: dict[tuple[int, int], decimal.Decimal] = {}
    for entry in logged_entries:
        if contract.start_date <= entry.date <= contract.end_date:
            key = (entry.date.year, entry.date.month)
            monthly[key] = monthly.get(key, decimal.Decimal(0)) + entry.hours

    months: list[MonthlyHours] = []
    current = contract.start_date.replace(day=1)
    while current <= contract.end_date:
        hours = monthly.get((current.year, current.month), decimal.Decimal(0))
        months.append(_against_cap(contract, current.year, current.month, hours))

        current = (current + datetime.timedelta(days=32)).replace(day=1)

    return months


def month_hours(
    contract: HoursContractInfo, logged_entries: Iterable[LoggedHoursEntry], year: int, month: int
) -> MonthlyHours:
    """One month of `compute_monthly_hours`, counted from what is logged in it inside the term."""
    hours = sum(
        (
            entry.hours
            for entry in logged_entries
            if (entry.date.year, entry.date.month) == (year, month)
            and contract.start_date <= entry.date <= contract.end_date
        ),
        start=decimal.Decimal(0),
    )

    return _against_cap(contract, year, month, hours)


def _against_cap(contract: HoursContractInfo, year: int, month: int, hours: decimal.Decimal) -> MonthlyHours:
    cap = contract.max_hours_per_month

    return {
        "year": year,
        "month": month,
        "hours": hours,
        "max_hours_per_month": cap,
        "hours_over_or_under": None if cap is None else cap - hours,
    }


def logged_days(
    contract: HoursContractInfo, logged_entries: Iterable[LoggedHoursEntry], year: int, month: int
) -> list[WorkedDay]:
    """The days of a month worked on a contract tracked in hours, each with the hours logged on it.

    What `worked_days` is for a contract in days. Here a day is worked when hours are logged on
    it, a weekend or a holiday included, and only inside the term.
    """
    return [
        WorkedDay(date=entry.date, hours=entry.hours)
        for entry in sorted(logged_entries, key=lambda entry: entry.date)
        if (entry.date.year, entry.date.month) == (year, month)
        and contract.start_date <= entry.date <= contract.end_date
    ]
