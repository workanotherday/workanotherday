from __future__ import annotations

import datetime
import re
import urllib.parse
from typing import TYPE_CHECKING

from django.db.models import F
from django.urls import reverse
from django.utils.text import capfirst

if TYPE_CHECKING:
    import decimal

    from django.contrib.auth.models import User

from django.conf import settings

from wad import addons, obligations
from wad.calendar_utils import now_in_poland, today_in_poland
from wad.models import POLAND, Contract, Holiday, Seller, TimeOff

MAX_LINE_OCTETS = 75

# The documents a year files, whose correction keeps the event of the document it corrects.
YEARLY_FORMS = {obligations.DeadlineKind.RETURN: "PIT-28", obligations.DeadlineKind.FILING: "JPK_EWP"}


def escape(value: str) -> str:
    """Escape a text value so it cannot be read as iCalendar structure (RFC 5545 3.3.11).

    Contract names are written by users and these feeds are subscribed to by other
    people's calendar clients, so an unescaped newline would let a name close the
    calendar object and open whatever it liked in its place.
    """
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def uid(event: str) -> str:
    """An event's UID line. Unique by the UUID of the record it is about, with the instance's host
    after it, as RFC 5545 recommends."""
    return f"UID:{event}@{settings.CANONICAL_HOST or 'localhost'}"


def _fold(line: str) -> str:
    """Break a content line at the 75-octet limit RFC 5545 3.1 sets.

    The limit counts octets and the break has to fall between characters, so this walks
    the string a character at a time and starts a new line when the next one would not
    fit. Slicing the encoded bytes at 75 instead would cut a multi-byte character in half
    and lose it, which is a name in Polish or Greek quietly coming out wrong.
    """
    if len(line.encode()) <= MAX_LINE_OCTETS:
        return line

    folded: list[str] = []
    current = ""
    # One octet shorter after the first, because a continuation line begins with a space.
    budget = MAX_LINE_OCTETS
    for char in line:
        width = len(char.encode())
        if len(current.encode()) + width > budget:
            folded.append(current)
            current = ""
            budget = MAX_LINE_OCTETS - 1
        current += char

    folded.append(current)

    return "\r\n ".join(folded)


def _calendar(name: str, events: list[str]) -> str:
    """Wrap events in a calendar object, folded and terminated as the format requires.

    Each event, an add-on's included, is given its DTSTAMP here, which RFC 5545 3.6.1 requires: the
    time its information was last revised (3.8.7.2). That is now, as the events are worked out
    anew each time, most of them from many records.
    """
    stamp = f"DTSTAMP:{now_in_poland().astimezone(datetime.UTC):%Y%m%dT%H%M%SZ}"
    stamped = []
    for line in events:
        stamped.append(line)
        if line == "BEGIN:VEVENT":
            stamped.append(stamp)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Work Another Day//WAD//EN",
        f"X-WR-CALNAME:{escape(name)}",
        *stamped,
        "END:VCALENDAR",
    ]

    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def _entry_to_vevent(entry: TimeOff, summary: str) -> list[str]:
    date = entry.date if isinstance(entry.date, datetime.date) else datetime.date.fromisoformat(str(entry.date))
    return [
        "BEGIN:VEVENT",
        uid(str(entry.pk)),
        f"DTSTART;VALUE=DATE:{date.strftime('%Y%m%d')}",
        f"SUMMARY:{escape(summary)}",
        f"X-WAD-HOURS:{entry.hours}",
        "END:VEVENT",
    ]


def export_time_off(contract: Contract, time_off_entries: list[TimeOff]) -> str:
    """Generate an iCalendar (.ics) file from a contract's time-off entries."""
    events = [
        line
        for entry in sorted(time_off_entries, key=lambda e: e.date)
        for line in _entry_to_vevent(entry, f"Time Off ({entry.hours}h)")
    ]

    return _calendar(contract.name, events)


def export_user_calendar(
    user: User,
    base_url: str,
    *,
    time_off: bool,
    deadlines: bool,
) -> str:
    """Generate an iCalendar (.ics) file with a user's time off and the dates their years carry.

    Two kinds of entry, and the second is the reason this feed is worth subscribing to: a date
    computed on a page has to be gone and looked at. The ryczałt, the ZUS DRA and the składki
    fall due every month, and the return, the file that goes with it, the health settlement and the RWS come
    round once a year, the RWS during one particular month or not at all. The ZWUA and ZUA a
    change of regime asks for come round once or twice in the life of the business.

    Which of the two the reader asked for is theirs to say, the days off and the dates going to
    different calendars as often as to the same one. Asking for neither is a calendar with
    nothing in it, which the format allows and a client subscribed to it reads as everything
    having been cancelled.

    No alarms: a calendar app mostly ignores those of a calendar it subscribes to, so a reader
    sets their own there.

    `base_url` is where this application answers, which the dates are linked back to: the page
    an event is acted on from is the whole of what the event has to say beyond its figures. The
    link is the event's URL and is not repeated in its body, a client that renders both showing
    it twice.
    """
    events = _time_off_events(user) if time_off else []

    if deadlines:
        events += _deadline_events(user, base_url, today_in_poland())

    return _calendar("Work Another Day", events)


def page_url(base_url: str, name: str, **kwargs: object) -> str:
    """The absolute address of one page of this application."""
    return urllib.parse.urljoin(base_url, reverse(name, kwargs=kwargs))


def _time_off_events(user: User) -> list[str]:
    """Every day off booked inside the terms of the user's contracts, named for the contract it was
    booked against."""
    entries = (
        TimeOff.objects.filter(
            contract__user=user,
            date__range=(F("contract__start_date"), F("contract__end_date")),
        )
        .select_related("contract")
        .order_by("date")
    )

    return [
        line
        for entry in entries
        for line in _entry_to_vevent(entry, f"{entry.contract.name} - Time Off ({entry.hours}h)")
    ]


def _deadline_events(user: User, base_url: str, today: datetime.date) -> list[str]:
    """Every dated obligation of the user's Polish taxpayers, for the year running and the one
    before, and the add-ons' (`addons.Addon.calendar_events`).

    Both what a year carries and what each of its months does: the monthly pair, and a month's
    VAT-UE where it has one, on a date of its own. The monthly pair is what a subscription is read
    for eleven months out of twelve: the annual dates come round once and leave the calendar
    saying nothing from one spring to the next.

    Two years, because a year's own dates fall in the spring after it: this year's page is
    what the RWS is read from, and last year's is what the return and the settlement are.

    Polish taxpayers keeping their taxes here only, and only years they carry months in. PIT-28,
    JPK_EWP and the health settlement are a Polish ryczałt year's dates: a seller established
    elsewhere, or with taxes off, keeps no ewidencja here and is offered no Taxes section either,
    and a year the business did not exist in has no return to file. Nor has a month or a year
    before the seller's first month in Work Another Day, which was handled elsewhere.

    The holidays are read from what has already been fetched rather than refreshed. A calendar
    client polls this feed on its own schedule, and a poll is no reason to go and ask
    date.nager.at anything; a deadline that should have moved off a public holiday nobody has
    fetched yet is a day early, which is the safe direction.
    """
    years = (today.year - 1, today.year)
    holidays = {
        holiday.date for holiday in Holiday.objects.filter(country_code=POLAND, year__in=[*years, years[-1] + 1])
    }

    dated: list[tuple[datetime.date, list[str]]] = []
    for seller in Seller.objects.filter(user=user, country=POLAND, taxes_enabled=True):
        for year in years:
            schedule = obligations.schedule(seller, year, holidays, today=today)
            if not schedule.months:
                continue

            # The year's page carries all of its dates, the return and the settlement with the
            # presses that record them, the file with a link to the list it is produced from, the
            # RWS with the note saying it goes in through eZUS and that recording the month it
            # claims waits on ZUS granting it, and each change of regime with the forms it takes.
            year_page = page_url(base_url, "obligations", pk=seller.pk, year=year)

            dated.extend(
                (deadline.on, _deadline_to_vevent(seller, year, deadline, year_page))
                for deadline in (*schedule.deadlines, schedule.holiday_application, *schedule.registrations)
                if deadline is not None
            )

            for month in schedule.months:
                month_page = page_url(base_url, "month", pk=seller.pk, year=month.year, month=month.month)
                if not month.handled_elsewhere:
                    dated.append((month.due_on, _month_to_vevent(seller, month, month_page)))

                dated.extend(
                    (deadline.on, _monthly_to_vevent(seller, month, deadline, urllib.parse.urljoin(base_url, page)))
                    for deadline, page in monthly_deadlines(seller, month)
                )

    for addon in addons.installed():
        dated.extend(addon.calendar_events(user, base_url, today))

    return [line for _, event in sorted(dated, key=lambda pair: pair[0]) for line in event]


def _deadline_to_vevent(seller: Seller, year: int, deadline: obligations.Deadline, page: str) -> list[str]:
    """One dated obligation as an all-day event.

    A deadline is computed rather than stored, so its identity is what it is for rather than a
    row: the same date exported again is the same event in the reader's calendar, and a figure
    that has moved since updates it in place instead of arriving twice. The event the
    correction of a filed PIT-28 or JPK_EWP becomes is that document's own, renamed.

    What it comes to, and the page as a link beside it. The page states what the obligation is,
    what it is filed in and what has become of it already, and it states all of that against
    figures current at the moment it is read, which a copy carried into a calendar client months
    earlier cannot.

    A deadline whose figure could not be worked out has nothing to say in its own right, and
    goes out with no body at all rather than an empty one. A filed PIT-28 says when it was filed,
    and the refund it claims: what it leaves to pay is the PIT-28 payment's event
    (`obligations.DeadlineKind.RETURN_PAYMENT`).
    """
    what = f"{seller.name} - {deadline.what}"
    named = f"{YEARLY_FORMS[deadline.kind]} for {year}" if deadline.kind in YEARLY_FORMS else deadline.what
    amount = stated(deadline)
    if deadline.kind is obligations.DeadlineKind.RETURN and deadline.settled_on is not None:
        refund = f" {amount}" if deadline.amount is not None and deadline.amount < 0 else ""
        amount = f"Filed {deadline.settled_on.day} {deadline.settled_on:%B %Y}.{refund}"

    return [
        "BEGIN:VEVENT",
        uid(f"{seller.pk}-{_slug(named)}"),
        f"DTSTART;VALUE=DATE:{deadline.on.strftime('%Y%m%d')}",
        f"SUMMARY:{escape(what)}",
        *([f"DESCRIPTION:{escape(amount)}"] if amount else []),
        f"URL:{page}",
        "END:VEVENT",
    ]


def stated(deadline: obligations.Deadline) -> str:
    """What a dated obligation comes to, said so the sign cannot be missed.

    Some can come out the other way: a PIT-28 for a year that was overpaid, which the tax office
    pays back; a health settlement of one, which ZUS pays back or puts towards later contributions
    (`obligations.LAST_CLAIMED_YEAR`); and the wakacje application, whose figure is
    a month of contributions the state pays rather than a transfer to make. A leading minus is easy
    to read past in a calendar client, and the amount is the one thing the event still states in
    its own right.

    Empty where the figure it is taken from is missing, which is a year at more than one ryczałt
    rate or one whose published bases nobody has entered. A zero is said in words. The
    correction of a filed PIT-28 or JPK_EWP says what it is for, and what it changes in what is to pay.
    """
    amount = deadline.amount
    if deadline.correction:
        changed = f" {money(abs(amount))} {'more' if amount > 0 else 'less'} to pay." if amount else ""
        return f"The year changed after it was filed. File a correction now.{changed}"

    if amount is None:
        return ""

    if not amount:
        return "Nothing to pay."

    if amount > 0:
        return f"{money(amount)}."

    if deadline.kind in {obligations.DeadlineKind.RETURN, obligations.DeadlineKind.SETTLEMENT}:
        said = "Refund of" if deadline.kind is obligations.DeadlineKind.RETURN else "Overpaid by"
        return f"{said} {money(-amount)}."

    return f"Saves {money(-amount)} in składki."


def _month_to_vevent(seller: Seller, month: obligations.Month, page: str) -> list[str]:
    """What a month owes, as one all-day event on the day it falls due.

    One event for the DRA and both transfers. The month is the unit settled: all three fall on
    the same day and are done in one sitting from the month's own page, which is where the
    DRA's figures, the account numbers and the okres each transfer carries are stated. A month
    before 2022 owed no DRA of its own, and its event names the two transfers alone.

    Identified by the month it settles, so a figure that moves as invoices or payments are
    entered updates the event already in the reader's calendar instead of arriving beside it.
    """
    what = f"{seller.name} - {month.what}"

    return [
        "BEGIN:VEVENT",
        uid(f"{seller.pk}-{month.year}-{month.month:02d}"),
        f"DTSTART;VALUE=DATE:{month.due_on.strftime('%Y%m%d')}",
        f"SUMMARY:{escape(what)}",
        f"DESCRIPTION:{escape(month_note(month))}",
        f"URL:{page}",
        "END:VEVENT",
    ]


def monthly_deadlines(seller: Seller, month: obligations.Month) -> list[tuple[obligations.Deadline, str]]:
    """The month's dates apart from the 20th's (`obligations.Month.deadlines`), each with the path of
    the page it is done from: the month's VAT-UE or VAT."""
    month_of = {"pk": seller.pk, "year": month.year, "month": month.month}

    return [
        (
            deadline,
            reverse(
                "vat_ue_month" if deadline.kind is obligations.DeadlineKind.VAT_UE else "vat_month", kwargs=month_of
            ),
        )
        for deadline in month.deadlines
    ]


def _monthly_to_vevent(
    seller: Seller, month: obligations.Month, deadline: obligations.Deadline, page: str
) -> list[str]:
    """A month's VAT-UE, JPK_V7M or VAT as an all-day event on its date, identified by the month and
    which it is, so the event a filed month's correction becomes is the same event, renamed."""
    what = f"{seller.name} - {deadline.what}"
    slug = str(deadline.kind).replace("_", "-")

    return [
        "BEGIN:VEVENT",
        uid(f"{seller.pk}-{month.year}-{month.month:02d}-{slug}"),
        f"DTSTART;VALUE=DATE:{deadline.on.strftime('%Y%m%d')}",
        f"SUMMARY:{escape(what)}",
        f"DESCRIPTION:{escape(monthly_note(deadline))}",
        f"URL:{page}",
        "END:VEVENT",
    ]


def monthly_note(deadline: obligations.Deadline) -> str:
    """Where a month's VAT-UE, JPK_V7M or VAT stands: filed, to file, or a correction to file now, and
    for the VAT what was paid and what is left to pay."""
    if deadline.kind is obligations.DeadlineKind.VAT:
        return _vat_note(deadline)

    if deadline.settled_on is not None:
        return f"Filed {deadline.settled_on.day} {deadline.settled_on:%B %Y}."

    of_vat_ue = deadline.kind is obligations.DeadlineKind.VAT_UE
    if deadline.correction:
        return f"The month changed after it was filed. File {'the VAT-UEK' if of_vat_ue else 'a correction'} now."

    return f"Produce and file it from the month's {'VAT-UE' if of_vat_ue else 'VAT'} page."


def _vat_note(deadline: obligations.Deadline) -> str:
    """What was paid of a month's VAT and what is left to pay, worded as the month's other transfers
    (`month_note`)."""
    paid = f"Paid: {money(deadline.paid)}." if deadline.paid else ""
    if deadline.left is None:
        return f"{paid} What is left to pay is not known yet." if paid else "The amount is not known yet."

    if not deadline.left:
        return paid

    return f"{paid} Still to pay: {money(deadline.left)}." if paid else f"To pay: {money(deadline.left)}."


def month_note(month: obligations.Month) -> str:
    """Where the month's DRA stands, what was paid of each of its transfers, and what is left to
    pay. A transfer paid short of a figure that has grown since is both: what was paid, and the
    rest still to pay, as the month's page says. A transfer that comes to nothing says so in words,
    as does a ryczałt the year's filed PIT-28 settled, or its correction will.

    The DRA first, being filed before the składki are paid. The transfers are named separately
    rather than totalled, the two going to different offices, so a figure covering both is one
    nobody sends. A transfer whose figure could not be worked out says why instead (`_unknown`).
    Each part is a sentence, joined with a full stop.
    """
    filed_on = month.dra_filed_on
    if not month.owes_declaration:
        sentences = []
    elif filed_on:
        sentences = [f"DRA filed {filed_on.day} {filed_on:%B %Y}"]
    else:
        sentences = ["DRA to file in eZUS"]

    to_pay = []
    paid = []
    nothing = []
    for obligation in month.obligations:
        label = obligation.kind.label
        if obligation.settled_in_return:
            nothing.append(f"{capfirst(label)} {'to correct' if obligation.awaits_correction else 'settled'} in PIT-28")
            continue

        # A ryczałt typed in for a year at more than one rate has no figure, but what was paid.
        if obligation.amount is None and obligation.is_settled:
            paid.append(f"{label} {money(obligation.paid)}")
            continue

        if obligation.amount is None:
            continue

        if not obligation.amount and not obligation.paid:
            nothing.append(f"No {label} to pay")
            continue

        if not obligation.is_settled:
            to_pay.append(f"{label} {money(obligation.amount)}")
            continue

        paid.append(f"{label} {money(obligation.paid)}")
        if obligation.rest:
            to_pay.append(f"{label} {money(obligation.rest)}")

    if paid:
        sentences.append(f"Paid: {', '.join(paid)}")
    if to_pay:
        sentences.append(f"{'Still to pay' if paid else 'To pay'}: {', '.join(to_pay)}")
    sentences.extend(nothing)
    sentences.extend(
        _unknown(obligation, month.year)
        for obligation in month.obligations
        if obligation.amount is None and not obligation.is_settled and not obligation.settled_in_return
    )

    return ". ".join(sentences) + "."


def _unknown(obligation: obligations.Obligation, year: int) -> str:
    """Why a transfer states no figure, after its name: a year whose contribution bases staff
    have not entered, a year at more than one ryczałt rate, or what the month's page says to put
    right."""
    named = capfirst(obligation.kind.label)
    reason = obligation.reason

    if reason == obligations.NO_BASES.format(year=year):
        return f"{named} for {year} not added yet"

    if reason == obligations.MIXED_RATES.format(year=year):
        return f"{named}: not calculated, because {year} has more than one rate"

    return f"{named}: {reason[:1].lower()}{reason[1:].rstrip('.')}"


def money(amount: decimal.Decimal, currency: str = "PLN") -> str:
    """An amount as this feed and the reminder emails write one: to the grosz, and named in the
    currency it is owed in.

    Ungrouped, unlike everywhere the application shows an amount on a page. A description is
    read in somebody else's calendar client or an email, and as often as not copied out of it
    into a transfer form, and a figure with gaps in it is one that has to be cleaned up before it
    can be pasted.
    """
    return f"{amount:.2f} {currency}"


def _slug(what: str) -> str:
    """What a deadline is, as something a UID can carry."""
    return re.sub(r"[^a-z0-9]+", "-", what.lower()).strip("-")
