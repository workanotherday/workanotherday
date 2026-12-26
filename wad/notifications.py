"""What an account has to do next, as the bell in the header lists it.

Worked out from the records each time it is asked for: recording a payment, a DRA or a filing
takes its line away the next time the list is read. Only what the account did with a line is
stored, under its key (`NotificationState`): whether it was seen, which the bell counts as new
until it is opened, and whether it was emailed.

Every line is something this application tracks, records as settled, or lets the user file or
record: a month's ryczałt, DRA and składki, a month's VAT-UE and the VAT-UEK a filed one needs,
the PIT-28, the JPK_EWP of a year that owes one (`obligations.lists_jpk_ewp`), last year's
rozliczenie składki zdrowotnej, the ZUS forms a change of regime asks for, an invoice unpaid
past its due date, the month's invoice not issued yet, an invoice KSeF rejected, and the limit on
sales exempt from VAT nearly used up or passed (`_exemption`). Staff are also
told of a year's contribution bases not entered once they can be (`_bases`). The add-ons list lines
of their own (`addons.Addon.dated_notifications`, `addons.Addon.notifications`). A tax date is
listed from `dashboard.LEAD` before it, and stays, late, until it is settled; a VAT-UEK, which is due
at once, from the day the month changed.

The account holder is also emailed about some of them, once each (`send_reminders`): a tax date
from `dashboard.LEAD` before it until its date, a staff account's contribution bases not entered,
once while they are listed, an invoice for `dashboard.LEAD` after its due date, and what the add-ons
remind of (`addons.Addon.reminders`), or email apart (`addons.Addon.emails`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import fcntl
import logging
import os
import smtplib
from pathlib import Path
from typing import TYPE_CHECKING

from allauth.account.adapter import get_adapter as get_account_adapter
from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import mailers
from django.urls import reverse
from django.utils.text import capfirst

from wad import (
    accounts,
    addons,
    dashboard,
    ical,
    obligations,
    vat_exemption,
)
from wad.calendar_utils import now_in_poland
from wad.contributions import Regime
from wad.mail import mail_available, unconfigured_mail_reason, undeliverable_reason
from wad.models import (
    POLAND,
    EmailReminders,
    HealthContributionYear,
    Holiday,
    Invoice,
    NotificationState,
    SocialContributionYear,
)
from wad.services import get_holidays_for_years
from wad.templatetags.money import money

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Generator

    from django.core.mail import EmailMessage

logger = logging.getLogger(__name__)

# More overdue invoices than this are one line, which leads to the dashboard's list of them.
OVERDUE_LINES = 3

DAY = datetime.timedelta(days=1)

# The day of the year before from which a year's social bases are asked for: both wages are usually
# out by then, the minimum wage by regulation by 15 September and the forecast wage by
# obwieszczenie, in most years by the end of November.
SOCIAL_BASES_ASKED = (12, 1)

# The day of its own year from which a year's health bases are asked for: GUS announces the wage
# on 20 to 22 January, on the 22nd in 2024, 2025 and 2026.
HEALTH_BASES_ASKED = (1, 22)


class Kind(enum.StrEnum):
    """What a notification is about. An add-on's lines have kinds of its own."""

    MONTH = "month"
    VAT_UE = "vat-ue"
    JPK_V7M = "jpk-v7m"
    VAT = "vat"
    RETURN = "return"
    RETURN_PAYMENT = "return-payment"
    FILING = "filing"
    SETTLEMENT = "settlement"
    REGISTRATION = "registration"
    INVOICE = "invoice"
    INVOICES = "invoices"
    UNISSUED = "unissued"
    REJECTED = "rejected"
    VAT_EXEMPTION = "vat-exemption"
    BASES = "bases"


# The year's dates, by the deadline each is. The application for wakacje składkowe has none, so the
# bell and the reminder emails leave it out: it is a relief, not an obligation.
DEADLINE_KINDS = {
    obligations.DeadlineKind.RETURN: Kind.RETURN,
    obligations.DeadlineKind.RETURN_PAYMENT: Kind.RETURN_PAYMENT,
    obligations.DeadlineKind.FILING: Kind.FILING,
    obligations.DeadlineKind.SETTLEMENT: Kind.SETTLEMENT,
}

# A month's dates apart from the 20th's, by the deadline each is.
MONTHLY_KINDS = {
    obligations.DeadlineKind.VAT_UE: Kind.VAT_UE,
    obligations.DeadlineKind.JPK_V7M: Kind.JPK_V7M,
    obligations.DeadlineKind.VAT: Kind.VAT,
}


class Stage(enum.StrEnum):
    """How near its date a notification is: coming up, or past it."""

    SOON = "soon"
    LATE = "late"
    # A VAT-UE, JPK_V7M or PIT-28 filed, and its month or year changed since: its correction, due at once.
    CORRECTION = "correction"


@dataclasses.dataclass(frozen=True)
class Notification:
    """One thing to do, and the page it is done from.

    `key` names the obligation and its stage, so one that turns late is a notification of its
    own. `about` is what a line names beside its title: the buyer of an overdue or a rejected
    invoice, the contract of one not issued, how much of the VAT exemption's limit is used.
    `seller` is named only where the account has several it could be. `covers` are the keys of
    what one line stands for, the overdue invoices of the line for several, which are seen along
    with it, and decide whether it is new.
    """

    key: str
    kind: str
    title: str
    url: str
    due: datetime.date | None = None
    # Due at once rather than by a date, as a correction is: `due` is then the day it is listed, which
    # orders it among the others, and the line says it is due now.
    due_now: bool = False
    late_days: int = 0
    about: str = ""
    seller: str = ""
    covers: tuple[str, ...] = ()
    # What a reminder email says of a tax date under its title: the amounts, as the calendar feed
    # words them, or for the forms of a change of regime why and where they are filed.
    note: str = ""
    # What a reminder email's subject calls it, where shorter than the title: a month's line
    # without its month, which the email's body still names.
    brief: str = ""
    # Where the line's Remind buyer leads, for an overdue invoice whose buyer can be reminded: its
    # page, opening the reminder's dialog. Empty for any other line.
    remind_url: str = ""

    @property
    def names(self) -> tuple[str, ...]:
        """What the line names under its title after the date, in the order it is read."""
        return tuple(part for part in (self.about, self.seller) if part)

    @property
    def keys(self) -> tuple[str, ...]:
        """What it is seen under: its own key, and those it covers."""
        return (self.key, *self.covers)


def current(user: User, today: datetime.date) -> list[Notification]:
    """Everything the account has to do now: tax dates and the add-ons' first, the late ones and then
    by date, those with no date last, then the VAT exemption's limit, then invoices, the late ones first,
    and last the add-ons' other lines."""
    installed = addons.installed()
    of_addons = [line for addon in installed for line in addon.dated_notifications(user, today)]
    dates = in_order([*_taxes(user, today), *of_addons])
    several = _several_invoicing(user)

    return [
        *dates,
        *_exemption(user, today, several=several),
        *_overdue(user, today, several=several),
        *_rejected(user, several=several),
        *_unissued(user, today),
        *_bases(user, today),
        *(line for addon in installed for line in addon.notifications(user, today)),
    ]


def keys_of(found: list[Notification]) -> set[str]:
    """What the notifications in `found` are seen under, with what each covers, so the invoices of
    the line for several are not new once it splits into a line each."""
    return {key for each in found for key in each.keys}


def unread(user: User, found: list[Notification]) -> set[str]:
    """The keys of the notifications in `found` the account has not seen. One that stands for
    several (`covers`) is new while one of them is, so it is not new again for one of them gone."""
    seen = set(
        NotificationState.objects.filter(user=user, key__in=keys_of(found), seen_at__isnull=False).values_list(
            "key", flat=True
        )
    )

    return {each.key for each in found if any(key not in seen for key in _judged_by(each))}


def _judged_by(notification: Notification) -> tuple[str, ...]:
    """The keys whose being seen decides whether a notification is new: those it covers, where it
    stands for several, else its own."""
    return notification.covers or (notification.key,)


def mark_seen(user: User, keys: set[str], now: datetime.datetime) -> None:
    """Record what is kept under `keys` (`keys_of`) as seen at `now`. One upsert that writes
    `seen_at` alone, so it leaves the rest of a row as it is and two at once cannot both insert a
    key."""
    NotificationState.objects.bulk_create(
        [NotificationState(user=user, key=key, seen_at=now) for key in sorted(keys)],
        update_conflicts=True,
        unique_fields=["user", "key"],
        update_fields=["seen_at"],
    )


def in_order(dates: list[Notification]) -> list[Notification]:
    """Dated lines, the late ones first, and then by date, those with no date last."""
    return sorted(dates, key=lambda each: (not each.late_days, each.due or datetime.date.max))


def _taxes(user: User, today: datetime.date) -> list[Notification]:
    """The tax dates of every seller whose taxes are kept here, its own name on each where there
    are several.

    The holidays are read as they are kept, the calendar feed's way: the bell is read on every
    page and is no reason to go and ask date.nager.at anything.
    """
    taxed = dashboard.taxed_sellers(user, today)
    years = [year for each in taxed for year in each.years]
    if not years:
        return []

    holidays = set(
        Holiday.objects.filter(country_code=POLAND, year__gte=min(years), year__lte=today.year + 1).values_list(
            "date", flat=True
        )
    )

    found = []
    for each in taxed:
        seller = each.seller.name if len(taxed) > 1 else ""
        schedules = dashboard.tax_schedules(each, holidays, today)

        found.extend(_months(each, schedules, today, seller))
        found.extend(_monthly(each, schedules, today, seller))
        for schedule in schedules:
            found.extend(_year_dates(schedule, today, seller))

    return found


def _months(
    taxed: dashboard.TaxedSeller,
    schedules: list[obligations.Schedule],
    today: datetime.date,
    seller: str,
) -> list[Notification]:
    """A month from `dashboard.LEAD` before its date until it is done, and the earliest month not
    done, late, once its date has passed (`dashboard.undone_months`)."""
    undone = dashboard.undone_months(taxed, schedules)

    found = []
    for month in undone:
        if month is undone[0] and month.due_on < today:
            stage = Stage.LATE
        elif dashboard.is_coming(month, today):
            stage = Stage.SOON
        else:
            continue

        found.append(
            Notification(
                key=f"month:{taxed.seller.pk}:{month.year}-{month.month:02d}:{stage}",
                kind=Kind.MONTH,
                title=month.what,
                url=reverse("month", kwargs={"pk": taxed.seller.pk, "year": month.year, "month": month.month}),
                due=month.due_on,
                late_days=dashboard.days_late(month.due_on, today),
                seller=seller,
                note=ical.month_note(month),
                brief=month.owed,
            )
        )

    return found


def _monthly(
    taxed: dashboard.TaxedSeller,
    schedules: list[obligations.Schedule],
    today: datetime.date,
    seller: str,
) -> list[Notification]:
    """A month's VAT-UE, JPK_V7M and VAT of the seller's open years, each from `dashboard.LEAD` before its
    date until it is filed or paid, and the correction a filed month needs from the day it changed, as
    due at once."""
    found = []
    for schedule in schedules:
        if schedule.year not in taxed.open_years:
            continue

        for month in schedule.months:
            for deadline, page in ical.monthly_deadlines(taxed.seller, month):
                if deadline.kind is None or deadline.is_settled:
                    continue
                if not deadline.correction and today < deadline.on - dashboard.LEAD:
                    continue

                stage, due = _stage(deadline, today)
                kind = MONTHLY_KINDS[deadline.kind]
                found.append(
                    Notification(
                        key=f"{kind}:{taxed.seller.pk}:{month.year}-{month.month:02d}:{stage}",
                        kind=kind,
                        title=deadline.what,
                        url=page,
                        due=due,
                        due_now=deadline.correction,
                        late_days=dashboard.days_late(due, today),
                        seller=seller,
                        note=ical.monthly_note(deadline),
                    )
                )

    return found


def _stage(deadline: obligations.Deadline, today: datetime.date) -> tuple[str, datetime.date]:
    """The stage a date's key carries, and the day it is due. A correction is due today, and keyed by
    the filed document it corrects, so one owed after another was filed is new on the bell and emailed
    again."""
    if deadline.correction:
        return f"{Stage.CORRECTION}-{deadline.corrects}", today

    return Stage.LATE if today > deadline.on else Stage.SOON, deadline.on


def _year_dates(schedule: obligations.Schedule, today: datetime.date, seller: str) -> list[Notification]:
    """The year's PIT-28 and JPK_EWP, what the filed PIT-28 leaves to pay, last year's health
    settlement where it is a payment, each from
    `dashboard.LEAD` before its date until it is settled; the correction a filed PIT-28 needs, as due at
    once; and the re-registrations from the day the change takes effect until they are recorded as filed,
    keyed by the regimes they move between and their codes as well as the day, so a change made another
    one by what the seller's page says is new again."""
    pk = schedule.seller.pk
    page = reverse("obligations", kwargs={"pk": pk, "year": schedule.year})
    correction_page = reverse("tax_return_list", kwargs={"pk": pk, "year": schedule.year})
    settlement = dashboard.last_years_settlement(schedule, today)

    found = []
    for deadline in schedule.deadlines:
        kind = DEADLINE_KINDS.get(deadline.kind) if deadline.kind else None
        if kind is None or (kind is Kind.SETTLEMENT and deadline is not settlement):
            continue
        if deadline.is_settled or (not deadline.correction and today < deadline.on - dashboard.LEAD):
            continue

        stage, due = _stage(deadline, today)
        found.append(
            Notification(
                key=f"{kind}:{pk}:{schedule.year}:{stage}",
                kind=kind,
                title=deadline.what,
                url=correction_page if deadline.correction else page,
                due=due,
                due_now=deadline.correction,
                late_days=dashboard.days_late(due, today),
                seller=seller,
                note=ical.stated(deadline),
            )
        )

    found.extend(
        Notification(
            key=f"{Kind.REGISTRATION}:{pk}:{_change_key(registration, registration.opens_on)}:"
            f"{Stage.LATE if today > registration.on else Stage.SOON}",
            kind=Kind.REGISTRATION,
            title=dashboard.registration_forms(registration),
            url=page,
            due=registration.on,
            late_days=dashboard.days_late(registration.on, today),
            seller=seller,
            note=_registration_note(registration, registration.opens_on),
        )
        for registration in schedule.registrations
        if registration.opens_on is not None and registration.opens_on <= today and not registration.is_settled
    )

    return found


def _change_key(registration: obligations.Deadline, opens_on: datetime.date) -> str:
    """What a change's line is stored under, its codes without their spaces: with them the longest
    is over `models.NOTIFICATION_KEY_LENGTH`."""
    codes = f"{registration.leaves_code}-{registration.joins_code}".replace(" ", "")

    return f"{opens_on.isoformat()}-{registration.leaves}-{registration.joins}-{codes}"


def _registration_note(registration: obligations.Deadline, opens_on: datetime.date) -> str:
    """What a reminder email says under a change's forms, which state no amount: the relief that
    ended the day before the change on `opens_on`, or for another change its day, where they
    are filed, and the family members to register again."""
    leaves, joins = registration.leaves, registration.joins
    if (leaves is Regime.ULGA and joins is not Regime.ULGA) or (leaves is Regime.PREFERENTIAL and joins is Regime.FULL):
        changed = f"{capfirst(leaves.label)} ended on {written(opens_on - DAY)}."
    else:
        changed = f"Your ZUS insurance changed on {written(opens_on)}."

    return f"{changed} To file in eZUS. {obligations.FAMILY_AGAIN}"


def _exemption(user: User, today: datetime.date, *, several: bool) -> list[Notification]:
    """How much of the limit on sales exempt from VAT an exempt seller has used this year, from
    `vat_exemption.NEAR` of it, and again once it is over. Last year's too while it is over, as that
    takes this year's exemption (`vat_exemption.refusal`). The first leads to the year's Overview where
    there is one, the second to the seller's page, where the VAT registration is entered."""
    exempt = user.sellers.filter(country=POLAND, vat_registered_from__isnull=True).order_by("name")  # ty: ignore[missing-attribute]

    found = []
    for seller in exempt:
        for year in (today.year - 1, today.year):
            used = vat_exemption.year(seller, year, judged_in=today.year)
            if not used.is_over and (year != today.year or not used.is_near):
                continue

            overview = seller.keeps_taxes and not used.is_over
            found.append(
                Notification(
                    key=f"{Kind.VAT_EXEMPTION}:{seller.pk}:{year}:{'over' if used.is_over else 'near'}",
                    kind=Kind.VAT_EXEMPTION,
                    title=f"VAT exemption limit {'exceeded' if used.is_over else 'nearly reached'}",
                    url=reverse("obligations", kwargs={"pk": seller.pk, "year": year})
                    if overview
                    else reverse("seller_edit", kwargs={"pk": seller.pk}),
                    about=f"PLN {money(used.sold)} of PLN {money(used.limit)} in {year}",
                    seller=seller.name if several else "",
                )
            )

    return found


def _overdue(user: User, today: datetime.date, *, several: bool) -> list[Notification]:
    """Every invoice unpaid past its due date, the longest late first; more than `OVERDUE_LINES`
    are one line, so an account that records no payments does not get a line for every invoice
    it ever issued. That line's key names the invoice due last of them, so one newly overdue makes
    the line new, and it covers each invoice's own line.

    The dashboard's Waiting for payment past their due date, so only a seller in Poland's, and
    never a correction. An invoice corrected to nothing or below is owed nothing. The seller is
    named where `several` invoice.
    """
    late = _late_invoices(user, today)

    if len(late) > OVERDUE_LINES:
        newest = max(late, key=lambda invoice: (invoice.due_date, invoice.issue_date, invoice.created_at))

        return [
            Notification(
                key=f"{Kind.INVOICES}:{newest.pk}:{Stage.LATE}",
                kind=Kind.INVOICES,
                title=f"{len(late)} invoices overdue",
                url=f"{reverse('index')}#waiting-for-payment",
                covers=tuple(_overdue_key(invoice) for invoice in late),
            )
        ]

    return [
        Notification(
            key=_overdue_key(invoice),
            kind=Kind.INVOICE,
            title=f"Invoice {invoice.number} overdue",
            url=reverse("invoice_detail", kwargs={"pk": invoice.pk}),
            due=invoice.due_date,
            late_days=dashboard.days_late(invoice.due_date, today),
            about=invoice.buyer_name,
            seller=invoice.seller_name if several else "",
            # Every one of them is overdue (`mail.overdue`), so whether its buyer can be reminded is
            # whether it can be mailed.
            remind_url=""
            if unconfigured_mail_reason() or undeliverable_reason(invoice)
            else reverse("invoice_detail", kwargs={"pk": invoice.pk}) + "#remind",
        )
        for invoice in sorted(late, key=lambda invoice: (invoice.due_date, invoice.number))
        if invoice.due_date is not None
    ]


def _late_invoices(user: User, today: datetime.date) -> list[Invoice]:
    """The account's invoices unpaid past their due date that are owed something, with the parties
    a reminder of one is sent between."""
    overdue = dashboard.unpaid_invoices(user).filter(due_date__lt=today).select_related("buyer", "seller", "user")

    return [invoice for invoice in overdue if invoice.total_after_corrections > 0]


def _overdue_key(invoice: Invoice) -> str:
    """The key of an overdue invoice's own line."""
    return f"{Kind.INVOICE}:{invoice.pk}:{Stage.LATE}"


def _rejected(user: User, *, several: bool) -> list[Notification]:
    """Every invoice KSeF rejected and not sent again, naming its buyer, and its seller where
    `several` invoice, as an overdue one's line does; by the buyer's name."""
    invoices = Invoice.objects.filter(user=user, state=Invoice.State.REJECTED)

    return [
        Notification(
            key=f"{Kind.REJECTED}:{invoice.pk}",
            kind=Kind.REJECTED,
            title=f"Invoice {invoice.number} rejected by KSeF",
            url=reverse("invoice_detail", kwargs={"pk": invoice.pk}),
            about=invoice.buyer_name,
            seller=invoice.seller_name if several else "",
        )
        for invoice in sorted(invoices, key=lambda invoice: (invoice.buyer_name, invoice.number))
    ]


def _unissued(user: User, today: datetime.date) -> list[Notification]:
    """Each contract whose month just over is worked and not issued, from the first day after the
    month, as its dashboard card says: not invoiced yet, or a draft. An ended contract's card is
    about its last month, so that month is listed until it is issued. It leads to the calendar
    at the month, or to the draft. A contract whose time is not tracked is listed only for a draft, as
    nothing says that its month is to be invoiced."""
    month_over = (today.replace(day=1) - DAY).replace(day=1)

    found = []
    for card in dashboard.cards(user, today, month_over):
        contract = card.contract
        if card.state not in {"not_started", "draft"} or (card.state == "not_started" and not contract.tracks_time):
            continue

        page = (
            reverse("invoice_detail", kwargs={"pk": card.invoice.pk})
            if card.invoice is not None
            else f"{reverse('calendar', kwargs={'pk': contract.pk})}?year={card.month.year}&month={card.month.month}"
        )
        found.append(
            Notification(
                key=f"{Kind.UNISSUED}:{contract.pk}:{card.month:%Y-%m}",
                kind=Kind.UNISSUED,
                title=f"Invoice for {card.month:%B %Y} not issued",
                url=page,
                about=contract.name,
            )
        )

    return found


def _bases(user: User, today: datetime.date) -> list[Notification]:
    """For staff, who enter them: last year's, this year's and next year's contribution bases not
    entered, each from the day it is asked for until it is, by year. Social bases from
    `SOCIAL_BASES_ASKED` in the year before, health bases from `HEALTH_BASES_ASKED` in their own
    year. Without them no account's składki for the year can be worked out, and last year's are
    still needed for December's and for the health settlement."""
    if not user.is_staff:
        return []

    years = (today.year - 1, today.year, today.year + 1)
    social = set(SocialContributionYear.objects.filter(year__in=years).values_list("year", flat=True))
    health = set(HealthContributionYear.objects.filter(year__in=years).values_list("year", flat=True))
    missing = []
    for year in years:
        if year not in social and today >= datetime.date(year - 1, *SOCIAL_BASES_ASKED):
            missing.append(("social", "składki społeczne", year))
        if year not in health and today >= datetime.date(year, *HEALTH_BASES_ASKED):
            missing.append(("health", "składka zdrowotna", year))

    return [
        Notification(
            key=f"{Kind.BASES}:{kind}:{year}",
            kind=Kind.BASES,
            title=f"{year} {name} bases not entered",
            url=reverse("contribution_bases", kwargs={"year": year}),
        )
        for kind, name, year in missing
    ]


def _several_invoicing(user: User) -> bool:
    """Whether more than one of the account's sellers invoices, which is when an invoice's number
    alone does not say whose it is, as the dashboard's cards count them."""
    return user.sellers.filter(invoicing_enabled=True).count() > 1  # ty: ignore[missing-attribute]


@dataclasses.dataclass(frozen=True)
class Reminder:
    """One line of a reminder email: what is due and by when, then the amounts and whose it is,
    and the page it is done from, as an absolute link. `subject` is the headline as the email's
    subject says it where the line comes first."""

    key: str
    headline: str
    subject: str
    details: str
    url: str


@dataclasses.dataclass(frozen=True)
class Reminders:
    """What one reminder email lists: its lines under their heading, a heading for each kind there are
    lines of."""

    sections: list[tuple[str, list[Reminder]]]

    @property
    def lines(self) -> list[Reminder]:
        return [line for _, lines in self.sections for line in lines]


def reminders(user: User, today: datetime.date, choice: EmailReminders, address: str) -> Reminders:
    """What the account is emailed about today, of the kinds it gets, less what was emailed already.

    A tax date from `dashboard.LEAD` before it until its date: the line's soon stage. With the tax
    dates, a staff account's contribution bases not entered, by the first
    run that finds them listed: their lines have no stage, so each is emailed once. A late tax date is
    left to the bell and the dashboard, as is an invoice not issued or rejected, and the VAT
    exemption's limit to the bell. An overdue invoice
    for `dashboard.LEAD` days from the day after its due date, so a payment made but not recorded,
    or an address that refuses mail, is not emailed about for good, and turning the emails back on
    does not bring every invoice ever left unrecorded. Each invoice on its own line, however many
    the bell puts in one. Then the add-ons' sections (`addons.Addon.reminders`). Links lead to the
    instance at `address`.
    """
    taxes = []
    if choice.tax_dates:
        taxes = [dated_reminder(each, address) for each in in_order(_taxes(user, today)) if not each.late_days]
        taxes += [dated_reminder(each, address) for each in _bases(user, today)]

    invoices = []
    if choice.overdue_invoices:
        several = _several_invoicing(user)
        recent = [
            invoice
            for invoice in _late_invoices(user, today)
            if invoice.due_date is not None and dashboard.days_late(invoice.due_date, today) <= dashboard.LEAD.days
        ]
        invoices = [
            _invoice_reminder(invoice, address, several=several)
            for invoice in sorted(recent, key=lambda invoice: (invoice.due_date, invoice.number))
        ]

    sections = [("Taxes", taxes), ("Invoices", invoices)]
    for addon in addons.installed():
        sections += addon.reminders(user, today, choice, address)

    before = emailed(user, [each.key for _, lines in sections for each in lines])
    new = [(heading, [each for each in lines if each.key not in before]) for heading, lines in sections]

    return Reminders([(heading, lines) for heading, lines in new if lines])


def emailed(user: User, keys: list[str]) -> set[str]:
    """Those of `keys` the account was emailed about."""
    return set(
        NotificationState.objects.filter(user=user, key__in=keys, emailed_at__isnull=False).values_list(
            "key", flat=True
        )
    )


def dated_reminder(notification: Notification, address: str) -> Reminder:
    """A line of the bell with a date, or a bases line: whose it is where the account keeps several,
    its date in full, then what it comes to. Its subject calls it by its brief name where it has one.
    A bases line has neither seller nor date, and comes to nothing, so it is its title alone."""
    seller = notification.seller

    return Reminder(
        key=notification.key,
        headline=whose(_dated(notification.title, notification), seller),
        subject=whose(_dated(notification.brief or notification.title, notification), seller),
        details=notification.note,
        url=f"{address}{notification.url}",
    )


def _invoice_reminder(invoice: Invoice, address: str, *, several: bool) -> Reminder:
    """An overdue invoice, to whom, what it is owed now and since when, and whose it is where
    `several` invoice."""
    headline = whose(
        f"Invoice {invoice.number} to {invoice.buyer_name} overdue", invoice.seller_name if several else ""
    )

    return Reminder(
        key=_overdue_key(invoice),
        headline=headline,
        subject=headline,
        details=f"{ical.money(invoice.total_after_corrections, invoice.currency)}, due {written(invoice.due_date)}.",
        url=f"{address}{reverse('invoice_detail', kwargs={'pk': invoice.pk})}",
    )


def _dated(what: str, notification: Notification) -> str:
    """What is due, with its date in full where it has one, or now where it is due at once."""
    if notification.due_now:
        return f"{what} due now"

    return f"{what} due {written(notification.due)}" if notification.due else what


def whose(headline: str, seller: str) -> str:
    """A reminder's headline, led by its seller where one is named, so two sellers' lines for the
    same month or invoice number read apart."""
    return f"{seller}: {headline}" if seller else headline


def written(day: datetime.date | None) -> str:
    """A date in full, with its year."""
    return f"{day:%-d %B %Y}" if day else ""


def reminder_message(user: User, found: Reminders, address: str) -> EmailMessage:
    """The reminder email to the account's login address (account/email/reminders_*): the first
    line's subject as its subject, and every line in the body, under Taxes and Invoices where it
    has both.

    Marked as sent by a machine (RFC 3834), so an out-of-office reply is not sent back to it, and
    carrying a List-Unsubscribe that leads to the checkboxes in Settings.
    """
    settings_url = email_settings_url(address)

    return reminder_email(user, "account/email/reminders", reminder_context(found, settings_url), settings_url)


def email_settings_url(address: str) -> str:
    """Where the reminder emails are turned off: Settings' Email reminders."""
    return f"{address}{reverse('settings')}#email-reminders"


def reminder_email(user: User, prefix: str, context: dict[str, object], settings_url: str) -> EmailMessage:
    """A reminder email of the templates under `prefix` to the account's login address, marked as
    sent by a machine and carrying a List-Unsubscribe that leads to `settings_url`."""
    headers = {"Auto-Submitted": "auto-generated", "List-Unsubscribe": f"<{settings_url}>"}

    return get_account_adapter().render_mail(prefix, user.email, context, headers=headers)


def reminder_context(found: Reminders, settings_url: str) -> dict[str, object]:
    """What the reminder email's templates are given: its lines under their headings, the first
    one's subject and how many more for the subject, and the link to the checkboxes in Settings.
    /design/ draws the email from it too (wad.design.EMAILS)."""
    lines = found.lines

    return {
        "sections": found.sections,
        "first": lines[0].subject,
        "more": len(lines) - 1,
        "settings_url": settings_url,
    }


def mark_emailed(user: User, keys: list[str], now: datetime.datetime) -> None:
    """Record the lines under `keys` as emailed at `now`. One upsert that writes `emailed_at`
    alone, as `mark_seen` writes `seen_at` alone, so neither writes over the other."""
    NotificationState.objects.bulk_create(
        [NotificationState(user=user, key=key, emailed_at=now) for key in sorted(set(keys))],
        update_conflicts=True,
        unique_fields=["user", "key"],
        update_fields=["emailed_at"],
    )


@dataclasses.dataclass
class Run:
    """What a reminder run did: how many accounts it emailed, how many it skipped for an error, and
    why it stopped short of the end, if it did."""

    sent: int = 0
    skipped: int = 0
    stopped: str = ""

    @property
    def failed(self) -> bool:
        return bool(self.skipped or self.stopped)


def lock_path() -> Path:
    """The file a run holds its lock on: beside the database it guards, in the directory the
    application's user owns, so a run started by hand as another user leaves a file it can still
    lock."""
    return Path(settings.DATABASES["default"]["NAME"]).with_name("send_reminders.lock")


@contextlib.contextmanager
def locked(path: Path) -> Generator[bool]:
    """Hold a run's lock on the file at `path`, giving whether it was free. A lock on a file opened
    apart, so a second run is kept out whether it is another process or another thread of this one.
    Opened for reading, which is all `flock` needs, so a file another user created works too."""
    descriptor = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)


def send_reminders(
    today: datetime.date,
    stop: threading.Event | None = None,
    started: Callable[[], object] | None = None,
) -> Run:
    """Have the add-ons do their work before the emails (`_before_reminders`), then email every active
    account what it has to do (`reminders`), one email each, and the add-ons' own
    (`addons.Addon.emails`), where there is something new; and record what went.

    Never on the demo, whose visitors' addresses are real and whose business is not. Not without
    mail: an instance given no mail server runs without the emails, so that is an error only where
    the server is half set (MAIL_HALF_SET). Not while another run holds the lock. Poland's holidays
    for this year and the next are refreshed first; a refresh that fails leaves the stored days.

    An account whose email cannot be worked out is logged and skipped, and the run goes on. A
    message the server refuses, its recipient or its content, is logged and skipped, and sent at a
    later run while its line is still due. Any other failure to send would fail every message after
    it, so it is logged and the run stops. Logged by the account's id and the error's type alone,
    as an address can be in an error's text. A message handed over is recorded at once, in a write
    of its own: no transaction is held while the server is spoken to. So a run cut off sends at
    most the one message it was on again.

    Between accounts it checks `stop`, and stops there once it is set. `started` is called once the
    run holds the lock, before anything else is done.
    """
    if settings.DEMO:
        logger.warning("Reminders not sent: this is the demo")
        return Run(stopped="Not sent on the demo.")

    if not mail_available():
        if settings.MAIL_HALF_SET:
            logger.error("Reminders not sent: the mail server's settings are incomplete")
            return Run(stopped="Not sent: the mail server's settings are incomplete.")

        logger.info("Reminders not sent: no mail server is configured")
        return Run(stopped="Not sent: no mail server is configured.")

    address = accounts.instance_address()

    with locked(lock_path()) as free:
        if not free:
            logger.warning("Reminders not sent: another run is going")
            return Run(stopped="Not sent: another run is going.")

        if started is not None:
            started()

        get_holidays_for_years(POLAND, [today.year, today.year + 1])
        _before_reminders(stop)

        return _send(today, address, stop)


def _before_reminders(stop: threading.Event | None) -> None:
    """Each add-on's work the emails depend on in turn (`addons.Addon.before_reminders`), until asked to
    stop. One that fails is logged at ERROR, and the others and the emails go on."""
    for addon in addons.installed():
        if stop is not None and stop.is_set():
            return

        try:
            addon.before_reminders(stop)
        except Exception as error:  # noqa: BLE001
            logger.error("Add-on %s failed before the reminders: %s", addon.name, type(error).__name__)  # noqa: TRY400


def _emails(
    user: User, today: datetime.date, choice: EmailReminders, address: str
) -> list[tuple[EmailMessage, list[str]]]:
    """The emails the account gets today, each with the keys of what it lists: its reminders, and the
    add-ons' own."""
    found = reminders(user, today, choice, address)
    emails = [(reminder_message(user, found, address), [each.key for each in found.lines])] if found.lines else []

    for addon in addons.installed():
        emails += addon.emails(user, today, choice, address)

    return emails


def _gets_any(user: User, choice: EmailReminders) -> bool:
    """Whether the account gets any kind of reminder email, the application's own or an add-on's."""
    return (
        choice.tax_dates or choice.overdue_invoices or any(choice.gets(kind) for kind in addons.email_kinds_for(user))
    )


def _send(today: datetime.date, address: str, stop: threading.Event | None) -> Run:
    """Email each active account its emails, one connection to the mail server for the run, opened
    once there is a message to send. A message the server refuses skips the account's others."""
    run = Run()
    choices = {choice.user_id: choice for choice in EmailReminders.objects.all()}
    connection = None

    try:
        for user in User.objects.filter(is_active=True).order_by("pk"):
            if stop is not None and stop.is_set():
                logger.info("Reminders stopped before account %s", user.pk)
                run.stopped = "Stopped before every account was done."
                break

            choice = choices.get(user.pk, EmailReminders(user=user))
            try:
                if not _gets_any(user, choice):
                    continue

                emails = _emails(user, today, choice, address)
            except Exception as error:  # noqa: BLE001
                logger.error("Reminders for account %s not worked out: %s", user.pk, type(error).__name__)  # noqa: TRY400
                run.skipped += 1
                continue

            sent = 0
            for message, keys in emails:
                try:
                    if connection is None:
                        connection = mailers.default
                        connection.open()
                    connection.send_messages([message])
                except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError) as error:
                    logger.error("Reminders for account %s refused: %s", user.pk, type(error).__name__)  # noqa: TRY400
                    run.skipped += 1
                    break
                # A connection or a login that fails, a timeout, and anything unforeseen, which would
                # fail every message after it the same way.
                except Exception as error:  # noqa: BLE001
                    logger.error(  # noqa: TRY400
                        "Reminders stopped at account %s: %s", user.pk, type(error).__name__
                    )
                    run.stopped = "Stopped: a message could not be sent."
                    break

                mark_emailed(user, keys, now_in_poland())
                sent += 1

            if sent:
                run.sent += 1
            if run.stopped:
                break
    finally:
        if connection is not None:
            connection.close()

    return run
