"""What a contract's page shows: its calendar in days or in hours, and its invoices by year.

The calendar is one year at a time. In days it draws the year's twelve months, every weekday of
the term worked unless booked off, under a card saying what is left of the year's cap; in hours
it draws one month, each day a box its hours are typed into, with each week's and the month's
total, a strip of the year's months above it, and the card saying what is left of the month's
cap. The Invoices tab lists the contract's invoices by the year of the month each bills, with
every month that can be invoiced and is not yet as a row of its own to create one from.
"""

from __future__ import annotations

import calendar
import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING, Any, NamedTuple

from django.urls import reverse

from wad.calendar_utils import (
    MONTHS_IN_A_YEAR,
    compute_monthly_hours,
    compute_monthly_summary,
    get_month_calendar,
    get_weekdays_in_range,
    is_weekend,
    year_stats,
)
from wad.countries import country_name
from wad.drafting import invoiced_elsewhere, work_is_done
from wad.models import POLAND, Invoice, InvoiceLine
from wad.templatetags.money import GAP
from wad.templatetags.wad_filters import short_date
from wad.timekeeping import outside_term

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from wad.models import Contract, Holiday

PERCENT = 100


def figure(value: float | decimal.Decimal) -> str:
    """A count of days or hours as the page writes it: grouped in threes, a decimal only where there is one."""
    number = decimal.Decimal(str(value)).quantize(decimal.Decimal("0.01")).normalize()

    return f"{number:,f}".replace(",", GAP)


def _share(part: float | decimal.Decimal, whole: float | decimal.Decimal) -> int:
    return round(float(part) / float(whole) * PERCENT) if whole > 0 else 0


def _plural(value: float | decimal.Decimal, one: str, many: str) -> str:
    return one if value == 1 else many


@dataclasses.dataclass(frozen=True)
class Summary:
    """The card above the calendar: the figure the contract's limit is about, what it is of, and the sums beside it.

    Past the limit, `figure` is by how much and `over` draws it in red with the bar empty on a red
    ground, so the card keeps its height. `bar` is the share of the bar filled, nothing where there
    is no limit to fill.
    """

    figure: str
    of: str
    sums: tuple[tuple[str, str], ...]
    over: bool = False
    bar: int | None = None


@dataclasses.dataclass(frozen=True)
class YearChoice:
    year: int
    url: str
    current: bool


def years(contract: Contract) -> list[int]:
    return list(range(contract.start_date.year, contract.end_date.year + 1))


def shown_year(contract: Contract, requested: str, today: datetime.date) -> int:
    """The year asked for where the term reaches it; otherwise today's, or the nearest end of the term."""
    try:
        year = int(requested)
    except ValueError:
        year = today.year

    return min(max(year, contract.start_date.year), contract.end_date.year)


def year_choices(contract: Contract, year: int) -> list[YearChoice]:
    """The years of the term to switch between, the one shown among them."""
    url = reverse("calendar", kwargs={"pk": contract.pk})

    return [YearChoice(each, f"{url}?year={each}", each == year) for each in years(contract)]


def _term_in(contract: Contract, year: int) -> tuple[datetime.date, datetime.date]:
    return max(contract.start_date, datetime.date(year, 1, 1)), min(contract.end_date, datetime.date(year, 12, 31))


def _short(day: datetime.date) -> str:
    return f"{day.day} {day:%b}"


# Days.


def days_terms(contract: Contract, year: int) -> str:
    """What the cap is in the year shown, beside the year: pro-rated where the term covers only part of it."""
    cap = contract.max_working_days
    if cap is None:
        return ""

    stats = year_stats(contract, year, [], [], [])
    if stats["is_full_year"]:
        return f"At most {cap} working days a year"

    first, last = _term_in(contract, year)
    return f"At most {stats['max_working_days']} working days, {_short(first)} to {_short(last)}"


def days_summary(contract: Contract, year: int, time_off: list) -> Summary:
    """What the year comes to in days: the days off its cap leaves, or with no cap the working days.

    A cap above the year's weekdays leaves no days off, rather than fewer than none.
    """
    stats = year_stats(contract, year, time_off, [], [])
    booked = figure(stats["budget_used"])
    working = stats["effective_working_days"]
    weekdays = figure(stats["total_weekdays"])
    budget = None if stats["budget"] is None else max(stats["budget"], 0)

    if budget is None:
        return Summary(
            figure(working),
            f"{_plural(working, 'working day', 'working days')} in {year}",
            (("Weekdays", weekdays), ("Booked off", booked)),
        )

    sums = (("Weekdays", weekdays), ("Booked off", booked), ("Working days", figure(working)))
    left = budget - stats["budget_used"]
    if left < 0:
        return Summary(
            figure(-left), f"{_plural(-left, 'day off', 'days off')} more than needed in {year}", sums, over=True, bar=0
        )

    return Summary(figure(left), f"of {figure(budget)} days off left in {year}", sums, bar=_share(left, budget))


def day_cell(
    contract: Contract,
    day: datetime.date,
    hours_off: int | None,
    names: tuple[str, str],
    today: datetime.date,
) -> dict[str, object]:
    """One day of the year in days: what it is, which decides how it is drawn and what pointing at it says.

    `names` are its holidays' in the home and the client country, empty where it is none. A
    weekend, and a day the contract does not run through, cannot be booked. A holiday is marked
    rather than filled, and a day booked off is filled whether or not it is a holiday as well.
    """
    home, client = names
    bookable = contract.start_date <= day <= contract.end_date and not is_weekend(day)
    half = hours_off is not None and hours_off < contract.working_hours_per_day

    look = ""
    if hours_off is not None:
        look = "day-half" if half else "day-off"
    elif home and client:
        look = "day-both"
    elif home:
        look = "day-home"
    elif client:
        look = "day-client"

    return {
        "date": day,
        "bookable": bookable,
        "look": look,
        "marked": hours_off is not None and not half and bool(home or client),
        "past": day < today,
        "today": day == today,
        "home": home if bookable else "",
        "client": client if bookable else "",
        "booked": "" if hours_off is None else ("Half day off" if half else "Booked off"),
        "toggle_url": reverse("toggle_day", kwargs={"pk": contract.pk, "date": day.isoformat()}),
    }


def booked_off(contract: Contract, time_off: list, first: datetime.date, last: datetime.date) -> float:
    """The days booked off between two dates, counted as the year's sums count them: inside the term only.

    A term edited inward leaves its days off outside it behind, which nothing counts.
    """
    first, last = max(first, contract.start_date), min(last, contract.end_date)
    hours = sum(entry.hours for entry in time_off if first <= entry.date <= last)

    return hours / (contract.working_hours_per_day or 8)


def deleted_outside_term(contract: Contract) -> str:
    """What changing the unit or the length of day deletes (`timekeeping.deletes_outside_term`), as
    the form says it before saving. Empty where nothing is outside the term."""
    records = list(outside_term(contract).order_by("date"))
    if not records:
        return ""

    hours = sum(record.hours for record in records)
    if contract.tracked_in_hours:
        what = f"{figure(hours)} {_plural(hours, 'hour', 'hours')} logged"
    else:
        days = hours / (contract.working_hours_per_day or 8)
        what = f"{figure(days)} {_plural(days, 'day', 'days')} off"

    first, last = records[0].date, records[-1].date
    when = f"on {short_date(first)}" if first == last else f"between {short_date(first)} and {short_date(last)}"

    return f"This change deletes {what} outside the contract's dates, {when}."


def days_months(
    contract: Contract, year: int, time_off: list, holidays: tuple[list[Holiday], list[Holiday]], today: datetime.date
) -> list[dict[str, object]]:
    """The year's twelve months in days, each a card of its weeks, those the term misses greyed."""
    return [
        days_month(contract, datetime.date(year, month, 1), time_off, holidays, today)
        for month in range(1, MONTHS_IN_A_YEAR + 1)
    ]


def days_month(
    contract: Contract,
    first: datetime.date,
    time_off: list,
    holidays: tuple[list[Holiday], list[Holiday]],
    today: datetime.date,
) -> dict[str, object]:
    """One month in days from its first day: its weeks of days, and the days booked off in it, or
    greyed where the term misses it."""
    booked = {entry.date: entry.hours for entry in time_off}
    home = {holiday.date: holiday.labelled_name for holiday in holidays[0]}
    client = {holiday.date: holiday.labelled_name for holiday in holidays[1]}

    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    outside = last < contract.start_date or first > contract.end_date
    weeks = [
        [
            None
            if day is None
            else day_cell(contract, day, booked.get(day), (home.get(day, ""), client.get(day, "")), today)
            for day in week
        ]
        for week in get_month_calendar(first.year, first.month)
    ]

    return {
        "date": first,
        "outside": outside,
        "off": None if outside else figure(booked_off(contract, time_off, first, last)),
        "weeks": weeks,
    }


def holiday_choices(
    contract: Contract, year: int, holidays: tuple[list[Holiday], list[Holiday]]
) -> list[tuple[str, str, str]]:
    """What Book off and Clear days off can take, each with the weekdays it covers: those of the year's term
    no invoice bills once sent or issued. Only public holidays of a whole country are taken."""
    bookable = bookable_in(contract, year)
    some_invoiced = len(bookable) < get_weekdays_in_range(*_term_in(contract, year))
    which = " outside invoiced months" if some_invoiced else ""

    def weekdays(dates: set[datetime.date]) -> str:
        count = len(dates & bookable)
        return f"{count} weekday{'' if count == 1 else 's'} in {year}{which}"

    home = {holiday.date for holiday in holidays[0] if holiday.is_nationwide}
    client = {holiday.date for holiday in holidays[1] if holiday.is_nationwide}

    return [
        ("home", f"Nationwide holidays in {country_name(contract.home_country)}", weekdays(home)),
        ("client", f"Nationwide holidays in {country_name(contract.client_country)}", weekdays(client)),
        ("overlap", "Nationwide holidays in both", weekdays(home & client)),
        ("union", "Nationwide holidays in either", weekdays(home | client)),
    ]


def bookable_in(contract: Contract, year: int) -> set[datetime.date]:
    """The days of a year Book off and Clear days off act on: the weekdays of its term no sent or issued invoice bills.

    Days gone by are included, so days off taken before the user started here count against the
    cap. A month billed by an invoice that has left the issuer's hands (in flight to KSeF, accepted
    or issued) is left as it is: a calendar changed under it would disagree with the invoice, which
    only a correction puts right. A draft or a rejected invoice leaves its month open.
    """
    first, last = _term_in(contract, year)
    days = set(_days(first, last))
    for start, end in billed_periods(contract, first, last, Invoice.SENT_STATES):
        days -= set(_days(start, end))

    return {day for day in days if not is_weekend(day)}


def billed_periods(
    contract: Contract, first: datetime.date, last: datetime.date, states: frozenset[str]
) -> list[tuple[datetime.date, datetime.date]]:
    """The periods billed by the contract's invoices in these states that reach into these days, in date order."""
    return list(
        contract.invoices.filter(state__in=states, period_start__lte=last, period_end__gte=first)
        .order_by("period_start")
        .values_list("period_start", "period_end")
    )


def _days(first: datetime.date, last: datetime.date) -> Iterator[datetime.date]:
    return (first + datetime.timedelta(days=offset) for offset in range((last - first).days + 1))


# Hours.


def opening_month(contract: Contract, year: int, requested: str, today: datetime.date) -> int:
    """The month shown in hours: the one asked for, else today's in today's year, else the term's last in that year."""
    first, last = _term_in(contract, year)
    try:
        month = int(requested)
    except ValueError:
        month = today.month if year == today.year else last.month

    return min(max(month, first.month), last.month)


def hours_terms(contract: Contract) -> str:
    cap = contract.max_hours_per_month
    return "" if cap is None else f"At most {figure(cap)} hours a month"


def hours_by_month(contract: Contract, logged: list, year: int) -> dict[int, decimal.Decimal]:
    """The hours logged in each month of the year the term covers."""
    return {
        entry["month"]: entry["hours"] for entry in compute_monthly_hours(contract, logged) if entry["year"] == year
    }


def hours_summary(
    contract: Contract, totals: dict[int, decimal.Decimal], days_worked: int, year: int, month: int
) -> Summary:
    """What the month shown comes to in hours: what its cap leaves, or with no cap the hours logged."""
    logged = totals.get(month, decimal.Decimal(0))
    in_year = sum(totals.values(), decimal.Decimal(0))
    name = f"{datetime.date(year, month, 1):%B}"
    cap = contract.max_hours_per_month

    if cap is None:
        return Summary(
            figure(logged),
            f"{_plural(logged, 'hour', 'hours')} logged in {name}",
            (("Days worked", str(days_worked)), (f"In {year}", figure(in_year))),
        )

    over = sum(1 for hours in totals.values() if hours > cap)
    sums = (("Logged", figure(logged)), (f"In {year}", figure(in_year)), ("Months over", str(over)))
    if logged > cap:
        excess = logged - cap
        return Summary(
            figure(excess), f"{_plural(excess, 'hour', 'hours')} over the limit in {name}", sums, over=True, bar=0
        )

    return Summary(figure(cap - logged), f"of {figure(cap)} hours left in {name}", sums, bar=_share(cap - logged, cap))


def month_strip(
    contract: Contract, totals: dict[int, decimal.Decimal], year: int, month: int
) -> list[dict[str, object]]:
    """The year's months at a glance: each one's hours over a bar, against the cap or against the fullest month."""
    url = reverse("calendar", kwargs={"pk": contract.pk})
    cap = contract.max_hours_per_month
    scale = cap if cap is not None else max(totals.values(), default=0) or 1
    first, last = _term_in(contract, year)

    strip: list[dict[str, object]] = []
    for each in range(1, MONTHS_IN_A_YEAR + 1):
        hours = totals.get(each, decimal.Decimal(0))
        strip.append(
            {
                "date": datetime.date(year, each, 1),
                "outside": not first.month <= each <= last.month,
                "hours": figure(hours),
                "total": hours,
                "over": cap is not None and hours > cap,
                "bar": min(PERCENT, _share(hours, scale)),
                "current": each == month,
                "url": f"{url}?year={year}&month={each}",
            }
        )

    return strip


def hours_weeks(
    contract: Contract,
    logged: dict[datetime.date, decimal.Decimal],
    holidays: tuple[list[Holiday], list[Holiday]],
    month: datetime.date,
    today: datetime.date,
) -> list[dict[str, object]]:
    """The month in hours, a week a row: each day's box, and the week's total, none for a week still to come."""
    home = {holiday.date: holiday.labelled_name for holiday in holidays[0]}
    client = {holiday.date: holiday.labelled_name for holiday in holidays[1]}

    rows: list[dict[str, object]] = []
    for week in get_month_calendar(month.year, month.month):
        days: list[dict[str, Any] | None] = []
        for day in week:
            if day is None:
                days.append(None)
                continue

            in_term = contract.start_date <= day <= contract.end_date
            hours = logged.get(day)
            days.append(
                {
                    "date": day,
                    "in_term": in_term,
                    "light": day < today or is_weekend(day),
                    "past": day < today,
                    "today": day == today,
                    "home": home.get(day, "") if in_term else "",
                    "client": client.get(day, "") if in_term else "",
                    "hours": figure(hours) if hours else "",
                    "saved": hours or 0,
                    "url": reverse("log_hours", kwargs={"pk": contract.pk, "date": day.isoformat()}),
                }
            )

        worked = [day for day in days if day is not None and day["in_term"]]
        started = bool(worked) and worked[0]["date"] <= today
        total = sum((logged.get(day["date"], decimal.Decimal(0)) for day in worked), decimal.Decimal(0))
        rows.append({"days": days, "total": f"{figure(total)} h" if started else ""})

    return rows


def neighbours(contract: Contract, year: int, month: int) -> tuple[str, str]:
    """Where the month before and the month after are, nothing past either end of the term."""
    url = reverse("calendar", kwargs={"pk": contract.pk})
    first = datetime.date(year, month, 1)
    before = (first - datetime.timedelta(days=1)).replace(day=1)
    after = (first + datetime.timedelta(days=32)).replace(day=1)
    start = contract.start_date.replace(day=1)

    return (
        f"{url}?year={before.year}&month={before.month}" if before >= start else "",
        f"{url}?year={after.year}&month={after.month}" if after <= contract.end_date else "",
    )


# Invoices.


@dataclasses.dataclass(frozen=True)
class Row:
    """One row of a year's invoices: an invoice, or a month over that has none yet."""

    month: datetime.date
    contract: Contract
    invoice: Invoice | None = None
    # What the row's Total says: an invoice's total, a correction's difference, a month's estimate.
    total: decimal.Decimal | None = None
    currency: str = ""
    # A month to invoice: what it comes to in the contract's unit, empty where its time is not tracked.
    worked: str = ""
    chip: str = ""
    chip_class: str = ""
    tag: str = ""
    issued: str = ""
    paid: str = ""
    # Which state the Invoices list files the row under: not started, draft, issued, late or paid.
    kind: str = "not-started"


@dataclasses.dataclass(frozen=True)
class YearOfInvoices:
    year: int
    rows: tuple[Row, ...]
    invoiced: tuple[tuple[str, decimal.Decimal], ...]
    outstanding: tuple[tuple[str, decimal.Decimal], ...]
    # Whether an unpaid invoice of a seller outside Poland is left out of `outstanding`: its payment
    # is not recorded here, so whether it is owed is not known.
    untracked: bool = False


def _day(day: datetime.date, year: int) -> str:
    """A date in a year's table: with its year only where that is not the table's."""
    return f"{day.day} {day:%b}" if day.year == year else f"{day.day} {day:%b %Y}"


def state_chip(invoice: Invoice, today: datetime.date) -> tuple[str, str]:
    """The chip saying where an invoice stands, and its class."""
    if invoice.state == Invoice.State.DRAFT:
        return "Draft", "chip-draft"
    if invoice.state == Invoice.State.SENDING:
        return "Sending", "chip-sending"
    if invoice.state == Invoice.State.REJECTED:
        return "Rejected", "chip-rejected"
    if invoice.is_paid:
        return "Paid", "chip-paid"
    if late(invoice, today):
        days = (today - invoice.due_date).days  # ty: ignore[unsupported-operator]
        return f"{days} day{'' if days == 1 else 's'} late", "chip-overdue"

    return "Issued", "chip-issued"


def _kind(invoice: Invoice, today: datetime.date) -> str:
    """Which state the Invoices list files an invoice under, as `state_chip` tells them apart.

    One sending or rejected is filed with the drafts, none of them issued yet.
    """
    if not invoice.is_issued:
        return "draft"
    if invoice.is_paid:
        return "paid"

    return "late" if late(invoice, today) else "issued"


def late(invoice: Invoice, today: datetime.date) -> bool:
    """Whether an issued invoice waits for a payment past its due date.

    Only one whose payment can be recorded here, a seller in Poland's: one from elsewhere would be
    late for good.
    """
    return (
        invoice.is_issued
        and not invoice.is_correction
        and invoice.paid_on is None
        and invoice.seller_country == POLAND
        and invoice.due_date is not None
        and invoice.due_date < today
    )


def _paid(invoice: Invoice, year: int, today: datetime.date) -> str:
    """What the Paid column says: when it was paid, or when it is due."""
    if invoice.is_correction or not invoice.is_issued:
        return ""
    if invoice.paid_on is not None:
        return f"paid {_day(invoice.paid_on, year)}"
    if invoice.due_date is None:
        return ""

    due = f"due {_day(invoice.due_date, year)}"
    days = (invoice.due_date - today).days
    if invoice.seller_country != POLAND:
        return due
    if days < 0:
        return f"was {due}"

    return f"{due}, today" if days == 0 else f"{due}, in {days} day{'' if days == 1 else 's'}"


def _amount(invoice: Invoice) -> decimal.Decimal:
    """What an invoice comes to in a list of them: its total, or for a correction the difference it makes.

    A correction's lines add up to the corrected invoice's new total, and printing that would read
    as a second invoice for the same month.
    """
    difference = invoice.gross_difference

    return invoice.gross_total if difference is None else difference


def _invoice_row(invoice: Invoice, corrected: set, today: datetime.date) -> Row:
    year = invoice.period_start.year
    chip, chip_class = state_chip(invoice, today)
    tag = "Correction" if invoice.is_correction else ("Corrected" if invoice.pk in corrected else "")

    return Row(
        month=invoice.period_start.replace(day=1),
        contract=invoice.contract,
        invoice=invoice,
        total=_amount(invoice),
        currency=invoice.currency,
        chip=chip,
        chip_class=chip_class,
        tag=tag,
        issued=_day(invoice.issue_date, year) if invoice.is_issued and invoice.issue_date else "",
        paid=_paid(invoice, year, today),
        kind=_kind(invoice, today),
    )


def months_to_invoice(contract: Contract, invoices: list[Invoice], today: datetime.date) -> list[Row]:
    """Each month of the term whose work is done, has work in it and no invoice yet: a row to create one from.
    Where its time is not tracked, each month without an invoice.

    A month invoiced elsewhere (`drafting.invoiced_elsewhere`) has none: one before the seller's first
    month in Work Another Day, one whose invoice to a buyer in Poland is in the register, one of construction with
    VAT, and every month of a contract with a private person.
    """
    if not contract.invoicing_enabled:
        return []

    billed = {invoice.period_start.replace(day=1) for invoice in invoices if not invoice.is_correction}
    if contract.tracked_in_hours:
        months = [
            (datetime.date(each["year"], each["month"], 1), float(each["hours"]))
            for each in compute_monthly_hours(contract, list(contract.logged_hours.all()))
        ]
    elif not contract.tracks_time:
        months = [
            (datetime.date(each["year"], each["month"], 1), None) for each in compute_monthly_summary(contract, [])
        ]
    else:
        months = [
            (datetime.date(each["year"], each["month"], 1), each["net_working_days"])
            for each in compute_monthly_summary(contract, list(contract.time_off.all()))
        ]

    unit = "h" if contract.tracked_in_hours else "days"
    rows = []
    for month, worked in months:
        if month in billed or (contract.tracks_time and not worked):
            continue
        if not work_is_done(contract, month.year, month.month, today) or invoiced_elsewhere(contract, month):
            continue

        if worked is None:
            shown = ""
        else:
            shown = f"{figure(worked)} h" if unit == "h" else f"{figure(worked)} {_plural(worked, 'day', 'days')}"

        rows.append(
            Row(
                month=month,
                contract=contract,
                total=None if worked is None else _estimate(contract, worked),
                currency=contract.currency,
                worked=shown,
                chip="Not invoiced",
                chip_class="chip-none",
            )
        )

    return rows


def _estimate(contract: Contract, worked: float) -> decimal.Decimal | None:
    """What the month's first line would come to: the work, to the hundredth, at the contract's rate."""
    if contract.rate is None:
        return None

    quantity = decimal.Decimal(str(worked)).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)

    return InvoiceLine(quantity=quantity, unit_net_price=contract.rate).net_value


def _owed(invoice: Invoice, corrections: dict) -> decimal.Decimal:
    """What is owed on an invoice now: the last issued correction's lines, or its own.

    `Invoice.total_after_corrections` read off corrections already loaded, rather than asked
    for an invoice at a time.
    """
    current = invoice
    while current.pk in corrections:
        current = corrections[current.pk]

    return current.gross_total


def _sums(amounts: list[tuple[str, decimal.Decimal]]) -> tuple[tuple[str, decimal.Decimal], ...]:
    """Amounts added up by currency, each currency once, in the order first met."""
    totals: dict[str, decimal.Decimal] = {}
    for currency, amount in amounts:
        totals[currency] = totals.get(currency, decimal.Decimal(0)) + amount

    return tuple((currency, total) for currency, total in totals.items() if total)


class InvoiceRows(NamedTuple):
    """The rows of a list of invoices, in the order they are listed, and what is owed on them."""

    rows: list[Row]
    # Each issued correction by the document it corrects, read off the invoices loaded, for what is
    # owed (`_owed`). Kept whole when the rows are narrowed: what is owed counts the corrections.
    corrections: dict


def invoice_rows(contracts: Iterable[Contract], today: datetime.date) -> InvoiceRows:
    """The contracts' invoices, with each month to invoice that has none yet, the latest month first.

    Within a month by contract, and a correction above the invoice it corrects.
    """
    contracts = list(contracts)
    invoices = list(
        Invoice.objects.filter(contract__in=contracts)
        .select_related("contract", "corrects")
        .prefetch_related("lines", "corrects__lines")
        .order_by("-period_start", "-created_at")
    )
    corrections = {invoice.corrects_id: invoice for invoice in invoices if invoice.is_correction and invoice.is_issued}
    corrected = set(corrections)

    rows = [_invoice_row(invoice, corrected, today) for invoice in invoices]
    for contract in contracts:
        rows += months_to_invoice(contract, [each for each in invoices if each.contract == contract], today)

    # The latest month first, within a month each contract by name, and within a contract each
    # invoice with its corrections above it, the latest correction first: a month can hold more
    # than one invoice.
    by_pk = {invoice.pk: invoice for invoice in invoices}

    def original(invoice: Invoice) -> Invoice:
        while invoice.corrects_id in by_pk:
            invoice = by_pk[invoice.corrects_id]  # ty: ignore[invalid-argument-type]
        return invoice

    def order(row: Row) -> tuple:
        # Sorted in reverse, so the larger comes first: a month to invoice before the invoices of
        # its month, a later invoice's chain before an earlier one's, and in a chain the corrections,
        # the latest first, before the invoice they correct.
        if row.invoice is None:
            return (row.month, True)

        root = original(row.invoice)
        return (row.month, False, root.created_at, str(root.pk), row.invoice.is_correction, row.invoice.created_at)

    # Then, the sort being stable, by month and contract, keeping that order within each.
    rows.sort(key=order, reverse=True)
    rows.sort(key=lambda row: (-row.month.toordinal(), row.contract.name.casefold(), str(row.contract.pk)))

    return InvoiceRows(rows, corrections)


def invoice_years(listed: InvoiceRows) -> list[YearOfInvoices]:
    """Rows by the year of the month each bills, the latest year first.

    Each year adds up what its rows invoiced, the corrections' differences included, and what is
    still to be paid.
    """
    years_shown: list[YearOfInvoices] = []
    for year in sorted({row.month.year for row in listed.rows}, reverse=True):
        in_year = [row for row in listed.rows if row.month.year == year]
        issued = [row.invoice for row in in_year if row.invoice is not None and row.invoice.is_issued]
        invoiced = _sums([(each.currency, _amount(each)) for each in issued])
        unpaid = [each for each in issued if not each.is_correction and each.paid_on is None]
        outstanding = _sums(
            [(each.currency, _owed(each, listed.corrections)) for each in unpaid if each.seller_country == POLAND]
        )
        untracked = any(each.seller_country != POLAND for each in unpaid)

        years_shown.append(YearOfInvoices(year, tuple(in_year), invoiced, outstanding, untracked))

    return years_shown


def weekdays_this_year(today: datetime.date) -> int:
    """The weekdays of today's year, which a cap typed into the form is said against."""
    return get_weekdays_in_range(datetime.date(today.year, 1, 1), datetime.date(today.year, 12, 31))
