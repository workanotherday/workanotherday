"""The joining mid-year wizard: what a seller whose first month in Work
Another Day is after the month its business started brings over from the months handled elsewhere.

A hub lists the steps and a page holds each. They go in any order, over days, each saving as it goes,
so each step's status is worked out here from what is stored, and the hub, the list of steps beside
each step's page and the count of steps done all read it from one place.
"""

from __future__ import annotations

import collections
import copy
import datetime
import decimal
import enum
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import models

from wad import contributions, entries, ewidencja, obligations, parties, ppe_import
from wad.calendar_utils import today_in_poland
from wad.feedback import listed
from wad.models import ContributionPayment, RegisterEntry

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from django.db.models import QuerySet

    from wad import dra_import
    from wad.models import Seller

# The URL name of the hub, where the first step's Back goes.
HUB = "joining"

# The URL name of the Done page, where the last step's Continue goes.
DONE = "joining_done"


class Status(enum.StrEnum):
    DONE = "done"
    IN_PROGRESS = "in progress"
    NOT_STARTED = "not started"


@dataclass(frozen=True)
class Step:
    """A step as the hub and the list of steps show it: its name, the URL name of its page, how
    far it has come, what the hub warns of while it is in progress, if anything, and whether it is
    optional, which leaves it out of the count of steps done. A step that applies but is not
    needed now has no status: it is greyed with why (`not_needed`, as the hub says it, and
    `brief`, as the list of steps beside a step's page says it) and has no page."""

    name: str
    url_name: str
    status: Status | None
    warning: str = ""
    not_needed: str = ""
    brief: str = ""
    optional: bool = False

    @property
    def done(self) -> bool:
        return self.status == Status.DONE

    @property
    def in_progress(self) -> bool:
        return self.status == Status.IN_PROGRESS

    @property
    def skipped(self) -> bool:
        return bool(self.not_needed)

    @property
    def required(self) -> bool:
        return not self.optional and not self.skipped


@dataclass(frozen=True)
class Progress:
    """The wizard's steps, in order, and how many of the required ones are done."""

    steps: tuple[Step, ...]

    @property
    def done(self) -> int:
        return sum(step.done for step in self.steps if step.required)

    @property
    def required(self) -> int:
        return sum(step.required for step in self.steps)

    @property
    def left(self) -> tuple[Step, ...]:
        """The required steps not done yet."""
        return tuple(step for step in self.steps if step.required and not step.done)

    def after(self, url_name: str) -> str:
        """The URL name of the page after the one named, which its Continue opens, passing over a
        step not needed: the Done page's after the last step. The hub's where what was saved leaves
        the step itself out, as taking off a payment for a suspended time does."""
        names = self._pages()
        if url_name not in names:
            return HUB

        following = names[names.index(url_name) + 1 :]

        return following[0] if following else HUB

    def before(self, url_name: str) -> str:
        """The URL name of the page before the one named, which its Back opens, passing over a
        step not needed: the hub's before the first step, the last step's before the Done page."""
        names = self._pages()
        preceding = names[: names.index(url_name)]

        return preceding[-1] if preceding else HUB

    def _pages(self) -> list[str]:
        """The URL names of the pages in order: the steps', all but those not needed, then the Done
        page."""
        return [*(step.url_name for step in self.steps if not step.skipped), DONE]


def applies(seller: Seller) -> bool:
    """Whether the wizard is offered to the seller: one taxed on ryczałt here whose first month is
    after the month its business started. Only ryczałt is worked out here, so for anyone else its
    steps would ask for what nothing reads."""
    return seller.on_ryczalt and entries.joined_late(seller)


def unfinished(seller: Seller) -> Progress | None:
    """The wizard's steps where it applies to the seller and its required steps aren't all done,
    which is when the dashboard, the welcome page and the Overview point to it; nothing otherwise."""
    if not applies(seller):
        return None

    found = progress(seller)

    return found if found.left else None


def earlier_revenue_due(seller: Seller) -> bool:
    """Whether Earlier revenue is a step of the seller's wizard and isn't done: the przychód of the
    months handled elsewhere not brought over yet. Without building the other steps."""
    return applies(seller) and entries.takes_documents(seller) and not _revenue_step(seller).done


def progress(seller: Seller, ryczalt: RyczaltPaid | None = None) -> Progress:
    """Each step of the wizard and its status, for a seller it applies to. Earlier revenue, Paid to
    ZUS, Check DRAs, Ryczałt paid and Check e-Urząd Skarbowy are left out for a first month in
    January, which leaves no month of its year handled elsewhere. So are Paid to ZUS, and Ryczałt
    paid with Check e-Urząd Skarbowy, where every such month was suspended and owed none
    (`zus_year`, `ryczalt_asked`), and Paid for <year before> where
    the business did not run in the year before the first month's, or owed nothing for it
    (`year_before_asked`). Ryczałt paid and Check e-Urząd
    Skarbowy say how far they have come, and whether they are needed, from the first month's
    year's months (`ryczalt`), read from its schedule unless the caller has read them already, so
    the step's page and its list of steps agree on them."""
    steps = [Step("First month", "joining_first_month", _status(saved=seller.joining_first_month_confirmed))]
    if entries.takes_documents(seller):
        steps.append(_revenue_step(seller))

    year = year_before_asked(seller)
    if year is not None:
        steps.append(_year_before_step(seller, year))

    if zus_year(seller) is not None:
        steps.append(_zus_step(seller))

    if entries.takes_documents(seller):
        steps.append(Step("Check DRAs", "joining_dras", _status(saved=seller.joining_dras_checked), optional=True))

    held = ryczalt or ryczalt_asked(seller)
    if held is not None:
        steps.append(_ryczalt_step(seller, held))
        steps.append(_tax_office_step(seller, held))

    return Progress(steps=tuple(steps))


def _revenue_step(seller: Seller) -> Step:
    """Earlier revenue: done once its check is passed (`check_revenue`) for the entries the
    months handled elsewhere hold now (`revenue_revision`); in progress once answered or checked,
    or once an entry is dated in those months."""
    name = "Earlier revenue"
    checked = seller.joining_revenue_checked
    if checked and checked == revenue_revision(seller):
        return Step(name, "joining_revenue", Status.DONE)

    if checked or seller.joining_register_kept or earlier_entries(seller).exists():
        return Step(name, "joining_revenue", Status.IN_PROGRESS)

    return Step(name, "joining_revenue", Status.NOT_STARTED)


# The columns of an entry dated in the months handled elsewhere that Earlier revenue's check shows
# or works out from: its months' count and przychód, the rate notice, the FX differences, and the
# document number a typed FX difference is matched to.
CHECKED_COLUMNS = (
    "pk",
    "kind",
    "revenue_date",
    "document",
    "amount",
    "rate",
    "currency_amount",
    "paid_on",
    "payment_rate",
)


def revenue_revision(seller: Seller) -> str:
    """A digest of what Earlier revenue's check is of: the start date, the first month, the answer
    to where the register was kept, and the columns of every entry dated in the months handled
    elsewhere (`CHECKED_COLUMNS`), and of every row the register has there of an invoice issued
    here. Posted with the check and stored once it is passed, so an entry
    added, changed or deleted since, other months, or another answer, leave the step not done until
    it is passed again."""
    rows = list(earlier_entries(seller).order_by("pk").values_list(*CHECKED_COLUMNS))
    issued = [
        (str(row.invoice_id), row.kind.value, row.revenue_date, row.amount, row.rate)
        for row in _earlier_rows(seller)
        if row.invoice_id is not None
    ]
    # Added only where there are any, so a check passed before they were part of it stays passed.
    shown = repr((seller.business_started_on, seller.taxes_from, seller.joining_register_kept, rows, *issued))

    return hashlib.sha256(shown.encode()).hexdigest()


def check_revenue(seller: Seller, revision: str) -> None:
    """Save Earlier revenue's check as passed for the entries whose digest is `revision`."""
    seller.joining_revenue_checked = revision
    seller.save(update_fields=["joining_revenue_checked"])


def _status(*, saved: bool) -> Status:
    return Status.DONE if saved else Status.NOT_STARTED


# What the hub and the step say while Ryczałt paid is in progress: its total was saved for other
# figures than its months show now.
RYCZALT_MOVED = "The ryczałt for your earlier months changed. Check the total paid."


def _ryczalt_step(seller: Seller, held: RyczaltPaid) -> Step:
    """Ryczałt paid: done once its total is stored for the months as they stand
    (`RyczaltPaid.figures`), and in progress, with a warning, where it was stored for other figures,
    as an earlier entry deleted since leaves it. Not needed while the first month's year holds
    przychód at more than one rate, which states no monthly ryczałt to add up and no PIT-28 to read
    the total (`pit28.refusal`)."""
    name = "Ryczałt paid"
    if held.mixed_rates:
        return _two_rates(name, "joining_ryczalt", held.year)

    if seller.earlier_ryczalt_paid is None:
        return Step(name, "joining_ryczalt", Status.NOT_STARTED)

    if seller.joining_ryczalt_checked != held.figures:
        return Step(name, "joining_ryczalt", Status.IN_PROGRESS, warning=RYCZALT_MOVED)

    return Step(name, "joining_ryczalt", Status.DONE)


def _tax_office_step(seller: Seller, held: RyczaltPaid) -> Step:
    """Check e-Urząd Skarbowy, optional: done while Ryczałt paid's total stored and its months are
    those the tax office's file set it for (`RyczaltPaid.revision_for`). Not needed while Ryczałt paid
    isn't: it checks the ryczałt and the total paid, which only the PIT-28 reads."""
    name = "Check e-Urząd Skarbowy"
    if held.mixed_rates:
        return _two_rates(name, "joining_tax_office", held.year)

    checked = seller.joining_tax_office_checked == held.revision_for(seller.earlier_ryczalt_paid)

    return Step(name, "joining_tax_office", _status(saved=checked), optional=True)


def _two_rates(name: str, url_name: str, year: int) -> Step:
    """A step not needed while `year` holds przychód at more than one rate."""
    return Step(
        name,
        url_name,
        None,
        not_needed=f"{year} has two ryczałt rates. File your PIT-28 in e-Urząd Skarbowy.",
        brief=f"two ryczałt rates in {year}.",
    )


# What the hub says while Paid for <year before> is in progress: składki paid in the first month's
# year come off its przychód, so without December's the ryczałt is worked out on too much.
DECEMBER_MISSING = (
    "December's składki not recorded. Until you enter them, your PIT-28 will show more ryczałt than you owe."
)


def _year_before_step(seller: Seller, year: int) -> Step:
    """Paid for <year before>: done once December's składki are recorded, or said to have been
    paid in that December or not at all, and in progress, with the hub's warning, once the step
    is saved or the rozliczenie is recorded without them. Where December isn't asked for, it is
    done once the step is saved or the rozliczenie is recorded."""
    name = f"Paid for {year}"
    payments = seller.contribution_payments.all()
    december = payments.filter(covers=datetime.date(year, obligations.DECEMBER, 1))
    if seller.joining_no_december_payment or december.exists():
        return Step(name, "joining_year_before", Status.DONE)

    if seller.joining_year_before_saved or payments.filter(settles_year=year).exists():
        if not asks_december(seller, year):
            return Step(name, "joining_year_before", Status.DONE)

        return Step(name, "joining_year_before", Status.IN_PROGRESS, warning=DECEMBER_MISSING)

    return Step(name, "joining_year_before", Status.NOT_STARTED)


def year_before(seller: Seller) -> int | None:
    """The year before the first month's year, where the business ran in it, whose December's
    składki and rozliczenie składki zdrowotnej are paid in the first month's year, which deducts
    them; nothing where it did not run then."""
    first = seller.taxes_from
    if first is None or not obligations.is_year_before(seller, first.year - 1):
        return None

    return first.year - 1


def asks_december(seller: Seller, year: int) -> bool:
    """Whether December's składki of `year`, the year before the first month's, are asked for: not
    where the business was suspended all that December, which owes none, unless a payment is recorded
    for it."""
    december = datetime.date(year, obligations.DECEMBER, 1)

    return (
        not contributions.suspended_throughout(seller, december)
        or seller.contribution_payments.filter(covers=december).exists()
    )


def asks_settlement(seller: Seller, year: int) -> bool:
    """Whether the rozliczenie składki zdrowotnej of `year` was worked out elsewhere and is asked for
    at what was paid: the year before the first month's, from the first year settled annually. Not
    where the business was suspended all that year, which leaves nothing to settle, unless a payment
    is recorded for it."""
    return (
        obligations.is_year_before(seller, year)
        and year >= obligations.FIRST_SETTLED_YEAR
        and (
            obligations.settles_year_before(seller, year + 1)
            or seller.contribution_payments.filter(settles_year=year).exists()
        )
    )


def year_before_asked(seller: Seller) -> int | None:
    """The year Paid for <year before> asks about (`year_before`), or nothing where it has neither
    December's składki nor the rozliczenie to ask for."""
    year = year_before(seller)
    if year is None or not (asks_december(seller, year) or asks_settlement(seller, year)):
        return None

    return year


def paid_after(year: int) -> models.Q:
    """The payments made from January of the year after `year` on, which the year after deducts:
    of the year before's December's, those not made in that December itself."""
    return models.Q(paid_on__gte=datetime.date(year + 1, 1, 1))


@dataclass(frozen=True)
class PaidFor:
    """What Paid for <year before> shows and saves: every payment recorded for the year before's
    December, and for its rozliczenie składki zdrowotnej, newest first, whether each is asked for
    (`asks_december`, `asks_settlement`), and a digest of the seller's dates, its tick, what is
    asked for and all of those payments (`revision`). The digest is posted with the
    form, so a save sent from a page drawn before any of them changed is told apart from one of
    what is stored now."""

    year: int
    december: tuple[ContributionPayment, ...]
    settlement: tuple[ContributionPayment, ...]
    asks_december: bool
    asks_settlement: bool
    revision: str

    def editable(self, payments: tuple[ContributionPayment, ...]) -> bool:
        """Whether the step asks for one of its rows as a month paid and an amount: where it holds
        no payment, or one made from January of the first month's year on, which that year
        deducts. Several payments, or one made in December itself, are shown as recorded and left
        as they are, since one month and one amount can't stand for them."""
        deducted_from = datetime.date(self.year + 1, 1, 1)

        return len(payments) <= 1 and all(each.paid_on >= deducted_from for each in payments)


def paid_for(seller: Seller, year: int) -> PaidFor:
    """Paid for <year before>'s payments and their digest, worked out from one read of them."""
    december = datetime.date(year, obligations.DECEMBER, 1)
    payments = list(
        seller.contribution_payments.filter(models.Q(covers=december) | models.Q(settles_year=year)).order_by(
            "-paid_on", "-created_at", "pk"
        )
    )
    december_asked = asks_december(seller, year)
    settlement_asked = asks_settlement(seller, year)

    shown = repr(
        (
            seller.business_started_on,
            seller.taxes_from,
            seller.joining_no_december_payment,
            december_asked,
            settlement_asked,
            [
                (each.pk, each.paid_on, each.covers, each.settles_year, each.social, each.funds, each.health)
                for each in payments
            ],
        )
    )

    return PaidFor(
        year=year,
        december=tuple(each for each in payments if each.covers == december),
        settlement=tuple(each for each in payments if each.settles_year == year),
        asks_december=december_asked,
        asks_settlement=settlement_asked,
        revision=hashlib.sha256(shown.encode()).hexdigest(),
    )


def _zus_step(seller: Seller) -> Step:
    """Paid to ZUS: done once answered with every month handled elsewhere either holding its DRA's
    składka zdrowotna, which the answer records for a month paid, or left unpaid, which takes the
    one worked out here (`Schedule.undeclared` empty); in progress where answered and a paid
    month has no figure since. A month suspended whole is not asked about."""
    name = "Paid to ZUS"
    if seller.joining_zus_answer is None:
        return Step(name, "joining_zus", Status.NOT_STARTED)

    months = insured_months(seller)
    declared = set(
        seller.contribution_declarations.filter(month__in=months, health__isnull=False).values_list("month", flat=True)
    )
    paid = set(seller.contribution_payments.filter(covers__in=months).values_list("covers", flat=True))
    if all(month in declared or month not in paid for month in months):
        return Step(name, "joining_zus", Status.DONE)

    return Step(name, "joining_zus", Status.IN_PROGRESS)


@dataclass(frozen=True)
class ZusMonth:
    """A month handled elsewhere as Paid to ZUS shows it: its składki społeczne as worked out here
    (nothing where they are not, with why in `reason`), the składka zdrowotna its DRA declared as
    recorded, and whether that was worked out here for its payment (`estimated`), the one worked
    out here with the months before it paid, the payments recorded for it, newest first, and
    whether it is shown as not paid (`unpaid`): once the step is answered, a month with no payment
    recorded was left unpaid, as an emptied amount leaves it."""

    month: datetime.date
    social: contributions.Social | None
    declared: decimal.Decimal | None
    estimated: bool
    worked_out: decimal.Decimal | None
    payments: tuple[ContributionPayment, ...]
    reason: str
    unpaid: bool

    @property
    def health(self) -> decimal.Decimal | None:
        """The składka zdrowotna the month's payment is made of: its DRA's where one is recorded."""
        return self.declared if self.declared is not None else self.worked_out

    @property
    def amount(self) -> decimal.Decimal | None:
        """What the month was paid: the payments recorded for it, or else its whole DRA. Nothing
        where either half of the DRA is unknown."""
        if self.payments:
            return sum((each.total for each in self.payments), obligations.ZERO)

        health = self.health
        if self.unpaid or self.social is None or health is None:
            return None

        return self.social.total + health

    @property
    def paid_in(self) -> datetime.date:
        """The first of the month the payment was made in: the latest recorded, or else the month
        after, when the DRA's składki fall due."""
        if self.payments:
            return self.payments[0].paid_on.replace(day=1)

        return _next_month(self.month)

    @property
    def shown(self) -> Transfer | None:
        """The month's payment as the page shows it: the month paid in and the amount, or nothing
        where no amount is known."""
        amount = self.amount
        if amount is None:
            return None

        return Transfer(self.paid_in, amount)

    @property
    def editable(self) -> bool:
        """Whether Paid to ZUS's No offers to change the month's payment: not where several payments
        are recorded, which one month and one amount can't stand for."""
        return len(self.payments) <= 1


@dataclass(frozen=True)
class PaidTo:
    """What Paid to ZUS shows and saves: each month handled elsewhere (`ZusMonth`), worked out as
    Yes would save it, a month without a payment paid in full in the month after it until the step
    is answered and not paid after; why none of them can be answered for, where that is so
    (`reason`); the schedule they were worked out from; and a digest of the seller's dates, its
    answer and every figure shown (`revision`), posted with the form, so a save sent from a page
    drawn before any of them changed is told apart."""

    months: tuple[ZusMonth, ...]
    reason: str
    schedule: obligations.Schedule
    revision: str


def earlier_year(seller: Seller) -> int | None:
    """The year whose months handled elsewhere Paid to ZUS and Ryczałt paid ask about: the first
    month's, where the business ran before it in that year; nothing otherwise."""
    first = seller.taxes_from
    if first is None or not entries.takes_documents(seller):
        return None

    return first.year


def zus_year(seller: Seller) -> int | None:
    """The year whose months Paid to ZUS asks about (`earlier_year`), or nothing where the business
    was suspended all through each of them, which owes no składki."""
    return earlier_year(seller) if insured_months(seller) else None


def paid_to(seller: Seller, year: int) -> PaidTo:
    """Paid to ZUS's months of `year` (`zus_year`) and their digest. A month suspended whole owes no
    składki and is left out, a payment recorded for it staying on its own page."""
    built = obligations.schedule(seller, year, set())
    earlier = [month for month in built.months if month.handled_elsewhere and not month.suspended]
    payments = list(
        seller.contribution_payments.filter(covers__in=[month.date for month in earlier]).order_by(
            "-paid_on", "-created_at", "pk"
        )
    )
    held = {month.date: tuple(each for each in payments if each.covers == month.date) for month in earlier}

    answered = seller.joining_zus_answer is not None

    def worked_out_with(worked_out: Mapping[datetime.date, decimal.Decimal | None]) -> tuple[ZusMonth, ...]:
        return tuple(
            ZusMonth(
                month=month.date,
                social=month.social,
                declared=month.health_declared,
                estimated=month.health_estimated,
                worked_out=worked_out[month.date],
                payments=held[month.date],
                reason=month.dra_reason if month.social is None else "",
                unpaid=answered and not held[month.date],
            )
            for month in earlier
        )

    # The table is what Yes would save: each month settled as shown, from the schedule's bands as
    # it stands, then worked out with the bands those payments give (`_settle_all`).
    drafted = worked_out_with({month.date: month.health_worked_out for month in built.months})
    _, worked_out = _settle_all(seller, built, drafted, {each.month: each.shown for each in drafted})
    months = worked_out_with(worked_out)

    shown = repr(
        (
            seller.business_started_on,
            seller.taxes_from,
            seller.joining_zus_answer,
            [
                (
                    each.month,
                    each.social,
                    each.declared,
                    each.estimated,
                    each.worked_out,
                    [
                        (payment.pk, payment.paid_on, payment.social, payment.funds, payment.health)
                        for payment in each.payments
                    ],
                )
                for each in months
            ],
        )
    )

    return PaidTo(
        months=months,
        reason=_zus_reason(built, months),
        schedule=built,
        revision=hashlib.sha256(shown.encode()).hexdigest(),
    )


def _zus_reason(built: obligations.Schedule, months: tuple[ZusMonth, ...]) -> str:
    """Why Paid to ZUS can't be answered, or nothing where it can: a month's składki społeczne
    not worked out for a reason the seller can put right (the reliefs not chosen, the year's wages
    not entered), or a month without its DRA's składka zdrowotna where the year's health bases are
    not entered."""
    for each in months:
        if each.social is None and each.reason:
            return each.reason

        if each.health is None:
            return obligations.NO_BASES.format(year=built.year)

    return ""


@dataclass(frozen=True)
class Transfer:
    """A payment typed into a month of Paid to ZUS's No: the first of the month it was made in,
    its day not asked for, and the amount."""

    month: datetime.date
    paid: decimal.Decimal


@dataclass(frozen=True)
class ZusChanges:
    """What saving Paid to ZUS writes: the DRA figures to record, by month, the payments to take
    off, and the payments to save, recorded now or changed in their day or split."""

    figures: dict[datetime.date, decimal.Decimal]
    taken_off: tuple[ContributionPayment, ...]
    saved: tuple[ContributionPayment, ...]

    def __bool__(self) -> bool:
        return bool(self.figures or self.taken_off or self.saved)


@dataclass(frozen=True)
class _Settled:
    """A month of Paid to ZUS as saving it leaves it: the payments it holds then, each with its
    final day and split, and its DRA figure, nothing where the figure is the one worked out."""

    payments: tuple[ContributionPayment, ...]
    figure: decimal.Decimal | None


# A month settled with no payment and no figure: what its recorded payments are taken off for.
_NOTHING_PAID = _Settled((), None)


def zus_changes(seller: Seller, held: PaidTo, typed: Mapping[datetime.date, Transfer | None]) -> ZusChanges:
    """What saving Paid to ZUS changes.

    `typed` holds what was typed into the months the step offers to change (`ZusMonth.editable`),
    nothing for an amount left empty; every other month is taken as shown.

    Each month is settled first (`_settle`). The bands are then worked out with every payment as it
    will stand, and a month paid but left without a DRA figure, one whose składki społeczne aren't
    worked out, takes the one worked out. A month left unpaid records no figure: its DRA isn't
    filed yet, and its składka zdrowotna follows the band its przychód reaches
    (`obligations.Month.left_unpaid`).
    """
    transfers = {each.month: typed.get(each.month, each.shown) if each.editable else each.shown for each in held.months}
    settled, worked_out = _settle_all(seller, held.schedule, held.months, transfers)

    figures: dict[datetime.date, decimal.Decimal] = {}
    taken_off: list[ContributionPayment] = []
    saved: list[ContributionPayment] = []
    for each in held.months:
        month = settled[each.month]
        figure = month.figure
        if figure is None and each.declared is None:
            figure = worked_out[each.month]
        if month.payments and figure is not None and figure != each.declared:
            figures[each.month] = figure

        recorded = {payment.pk: payment for payment in each.payments}
        kept = {payment.pk for payment in month.payments}
        taken_off.extend(payment for payment in each.payments if payment.pk not in kept)
        saved.extend(
            payment
            for payment in month.payments
            if payment.pk not in recorded or _parts(payment) != _parts(recorded[payment.pk])
        )

    return ZusChanges(figures=figures, taken_off=tuple(taken_off), saved=tuple(saved))


def _settle_all(
    seller: Seller,
    built: obligations.Schedule,
    months: tuple[ZusMonth, ...],
    transfers: Mapping[datetime.date, Transfer | None],
) -> tuple[dict[datetime.date, _Settled], dict[datetime.date, decimal.Decimal | None]]:
    """Each month of Paid to ZUS settled with its transfer (`_settle`), and the health contribution
    worked out for every month with the settled payments in place of the recorded ones
    (`obligations.health_counting`).

    The months are settled in order, each with the band worked out from the months before it as
    they settle and without its own payments, as the month page works it out for a payment about
    to be recorded: a month's band reads the social insurances paid by then, which a month before
    it paying short or more than shown changes, and a payment is made in its own month or later.
    """
    settled: dict[datetime.date, _Settled] = {}
    done: list[tuple[ZusMonth, _Settled]] = []
    for each in months:
        # The month's own recorded payments taken off, as on the month page for a payment about to
        # be recorded.
        band = obligations.health_counting(built, _social_change([*done, (each, _NOTHING_PAID)]))[each.month]
        settled[each.month] = _settle(seller, each, transfers[each.month], built.brackets, band)
        done.append((each, settled[each.month]))

    return settled, obligations.health_counting(built, _social_change(done))


def _settle(
    seller: Seller,
    each: ZusMonth,
    transfer: Transfer | None,
    brackets: tuple[obligations.Bracket, ...],
    worked_out: decimal.Decimal | None,
) -> _Settled:
    """A month of Paid to ZUS as saving it leaves it, `worked_out` its band with the months before
    it settled.

    - Składki społeczne not worked out: its payments stay as recorded, nothing dividing them.
    - No transfer (an emptied amount): its payment is taken off.
    - The transfer it holds, as shown or moved to another month: its payments keep their totals,
      and their splits where it has a DRA figure.
    - Any other transfer replaces its payment, divided by its DRA figure (`obligations.split_paid`).
    - Without a DRA figure, or with one worked out here for a payment it no longer holds, or one
      that is none of the year's band amounts, the figure is the one the transfer gives
      (`obligations.health_paid`): the band it pays in full, or else `worked_out`. Its payments are
      divided by it, as on the month page (`obligations.resplit`). Without the year's bases, a
      figure worked out here stands.
    """
    social = each.social
    if social is None:
        return _Settled(each.payments, None)

    if transfer is None:
        return _Settled((), each.declared)

    holds = bool(each.payments) and each.shown is not None and transfer.paid == each.shown.paid
    declared = each.declared
    if declared is not None and _keeps_figure(each, holds=holds, brackets=brackets):
        payments = _held(each, transfer) if holds else (_recorded(seller, each.month, transfer, social, declared),)
        return _Settled(payments, declared)

    if worked_out is None:
        # No bands to work it out from: the step can't be answered (`_zus_reason`).
        return _Settled(each.payments, each.declared)

    figure = obligations.health_paid(transfer.paid, social, brackets, worked_out)
    if not holds:
        return _Settled((_recorded(seller, each.month, transfer, social, figure),), figure)

    payments = _held(each, transfer)
    declared_social = obligations.declared_social(payments, social, figure)
    for payment in payments:
        payment.social, payment.funds, payment.health = obligations.split_paid(payment.total, declared_social, figure)

    return _Settled(payments, figure)


def _keeps_figure(each: ZusMonth, *, holds: bool, brackets: tuple[obligations.Bracket, ...]) -> bool:
    """Whether a month of Paid to ZUS with a figure recorded keeps it, `holds` saying whether its
    transfer is the one it holds."""
    # Entered or imported from its DRA.
    if not each.estimated:
        return True

    # Without the year's bases, nothing else can be worked out.
    if not brackets:
        return True

    # A band's amount worked out here for the payment it still holds: paid, it keeps what it was
    # paid at. One no band gives is no DRA's figure, so it is worked out again.
    return holds and any(each.declared == band.amount for band in brackets)


def _held(each: ZusMonth, transfer: Transfer) -> tuple[ContributionPayment, ...]:
    """The payments a month of Paid to ZUS holds, each copied to save in its place where its day or
    split changes, moved to the month typed, its day no longer known, only where one was."""
    if transfer == each.shown:
        return tuple(_copied(payment, payment.paid_on, month_only=payment.month_only) for payment in each.payments)

    return tuple(_copied(payment, transfer.month, month_only=True) for payment in each.payments)


def _recorded(
    seller: Seller, month: datetime.date, transfer: Transfer, social: contributions.Social, figure: decimal.Decimal
) -> ContributionPayment:
    """A payment of `transfer` for `month`, divided by its DRA figure (`obligations.split_paid`)."""
    insurances, funds, health = obligations.split_paid(transfer.paid, social, figure)

    return ContributionPayment(
        seller=seller,
        covers=month,
        paid_on=transfer.month,
        month_only=True,
        social=insurances,
        funds=funds,
        health=health,
    )


def _social_change(settled: Iterable[tuple[ZusMonth, _Settled]]) -> dict[datetime.date, decimal.Decimal]:
    """How much more social insurance is paid in each month, the first of it, once each month's
    recorded payments are replaced by its settled ones: what the bands are worked out with."""
    change: dict[datetime.date, decimal.Decimal] = collections.defaultdict(decimal.Decimal)
    for each, month in settled:
        for payment in each.payments:
            change[payment.paid_on.replace(day=1)] -= payment.social
        for payment in month.payments:
            change[payment.paid_on.replace(day=1)] += payment.social

    return change


def _copied(payment: ContributionPayment, paid_on: datetime.date, *, month_only: bool) -> ContributionPayment:
    """A copy of a recorded payment made on `paid_on`, its day not known where `month_only`, to save
    in its place where it changes."""
    copied = copy.copy(payment)
    copied.paid_on = paid_on
    copied.month_only = month_only

    return copied


def _parts(payment: ContributionPayment) -> tuple[object, ...]:
    """What saving a payment writes, to tell a changed one from one left as it was."""
    return (payment.paid_on, payment.month_only, payment.social, payment.funds, payment.health)


def _next_month(month: datetime.date) -> datetime.date:
    """The first of the month after `month`, itself the first of a month."""
    return (month + datetime.timedelta(days=31)).replace(day=1)


@dataclass(frozen=True)
class RyczaltPaid:
    """What Ryczałt paid shows and saves: the first month's year, whether it holds przychód at
    more than one rate, each month handled elsewhere as its schedule works it out, a digest of the
    seller's dates and every figure the months show (`figures`), which the step's total is saved
    for, and a digest of those and the stored total (`revision`). The latter is posted with the
    form, so a save sent from a page drawn before any of them changed is told apart from one of
    what is stored now."""

    year: int
    mixed_rates: bool
    months: tuple[obligations.Month, ...]
    figures: str
    revision: str

    @property
    def asked(self) -> tuple[obligations.Month, ...]:
        """The months whose ryczałt the stored total stands for: those with no payment recorded on
        their page, which the year counts already."""
        return tuple(month for month in self.months if month.paid_on is None)

    @property
    def rows(self) -> tuple[obligations.Month, ...]:
        """The months the step lists: not one suspended whole that owes no ryczałt and holds no
        payment. All of them where that leaves none, for the total stored before."""
        listed_months = tuple(month for month in self.months if _owed_ryczalt(month))

        return listed_months or self.months

    @property
    def waiting(self) -> tuple[obligations.Month, ...]:
        """The months asked about, suspended whole, whose ryczałt is still to fall due, after the
        business resumes: it may well not be paid yet."""
        today = today_in_poland()

        return tuple(month for month in self.asked if month.suspended and month.tax and month.due_on >= today)

    @property
    def recorded(self) -> bool:
        """Whether any of the months has its payment recorded on its page."""
        return len(self.asked) < len(self.months)

    @property
    def total(self) -> decimal.Decimal:
        """The ryczałt worked out for the months asked about, which Yes stores."""
        return sum((month.tax or obligations.ZERO for month in self.asked), obligations.ZERO)

    def revision_for(self, stored: decimal.Decimal | None) -> str:
        """The digest `revision` is with `stored` as the total stored."""
        return _ryczalt_revision(self.figures, stored)


def _owed_ryczalt(month: obligations.Month) -> bool:
    """Whether a month may have had ryczałt to pay: any but one suspended whole with none worked out
    and no payment recorded."""
    return not month.suspended or bool(month.tax) or month.paid_on is not None


def ryczalt_asked(seller: Seller) -> RyczaltPaid | None:
    """Ryczałt paid's months, where the wizard asks for it: the first month's year has months handled
    elsewhere (`earlier_year`), and one of them may have had ryczałt to pay (`_owed_ryczalt`), or a
    total is stored for them already."""
    year = earlier_year(seller)
    if year is None:
        return None

    held = ryczalt_paid(seller, year)
    if seller.earlier_ryczalt_paid is None and not any(_owed_ryczalt(month) for month in held.months):
        return None

    return held


def ryczalt_paid(seller: Seller, year: int) -> RyczaltPaid:
    """Ryczałt paid's months and their digests, worked out from one schedule of the first month's
    year."""
    schedule = obligations.schedule(seller, year, set())
    months = tuple(month for month in schedule.months if month.handled_elsewhere)

    shown = repr(
        (
            seller.business_started_on,
            seller.taxes_from,
            schedule.mixed_rates,
            [(month.date, month.tax, month.paid, month.paid_on) for month in months],
        )
    )
    figures = hashlib.sha256(shown.encode()).hexdigest()

    return RyczaltPaid(
        year=year,
        mixed_rates=schedule.mixed_rates,
        months=months,
        figures=figures,
        revision=_ryczalt_revision(figures, seller.earlier_ryczalt_paid),
    )


def _ryczalt_revision(figures: str, stored: decimal.Decimal | None) -> str:
    """The digest of the months' figures and a total, to the grosz as the total is stored, so one
    worked out in whole złote digests as it reads back."""
    total = None if stored is None else f"{stored:.2f}"

    return hashlib.sha256(repr((figures, total)).encode()).hexdigest()


# The wizard's answers on the seller, each with the value it has before it is given, which
# `set_aside` clears it to where none were given for the seller's dates. The VAT carried over is
# asked on the first month's VAT page, and is about the month before the first month as they are.
ANSWERS: dict[str, bool | str | None] = {
    "joining_first_month_confirmed": False,
    "joining_year_before_saved": False,
    "joining_no_december_payment": False,
    "joining_zus_answer": None,
    "joining_register_kept": "",
    "joining_revenue_checked": "",
    "earlier_ryczalt_paid": None,
    "joining_ryczalt_checked": "",
    "joining_dras_checked": False,
    "joining_tax_office_checked": "",
    "vat_carried_in": None,
}

# The seller's fields `set_aside` writes, which its caller saves.
ANSWER_FIELDS = (*ANSWERS, "joining_set_aside")


def set_aside(seller: Seller, given_for: tuple[datetime.date | None, datetime.date | None]) -> None:
    """Set the wizard's answers on the seller (`ANSWERS`) aside under the start date and first
    month they were given for (`given_for`), and take up those set aside for the seller's own
    dates, or else clear them; the caller saves. The answers are about the months before the first
    month, which other dates make other months, so going back to the dates they were given for
    brings them back. The records the steps wrote stay.

    Ryczałt paid's total is brought back only while the months are as it was saved for: a payment
    recorded for one of them meanwhile, on the page it had here, would count twice. Dropped, the
    step asks for it again.

    Each set of answers is set aside with its dates, as they are stored (`Seller.joining_set_aside`):
    `business_started_on` and `first_month`, as ISO dates, and `answers`, by field. Answers none of
    which was given are not kept."""
    given = _dates(*given_for)
    now = _dates(seller.business_started_on, seller.taxes_from)
    stored = seller.joining_set_aside
    taken_up = next((each["answers"] for each in stored if _dates_of(each) == now), {})
    aside = [each for each in stored if _dates_of(each) not in (given, now)]
    answers = {answer: getattr(seller, answer) for answer in ANSWERS}
    if answers != ANSWERS:
        aside.append({**given, "answers": answers})
    seller.joining_set_aside = aside

    # Each answer read back as its field holds it: the total was stored in JSON as text.
    for answer, cleared in ANSWERS.items():
        field = seller._meta.get_field(answer)  # noqa: SLF001
        setattr(seller, answer, field.to_python(taken_up.get(answer, cleared)))  # ty: ignore[missing-union-attribute]

    year = earlier_year(seller)
    if seller.earlier_ryczalt_paid is not None and (
        year is None or ryczalt_paid(seller, year).figures != seller.joining_ryczalt_checked
    ):
        seller.earlier_ryczalt_paid = None


def _dates(started: datetime.date | None, first: datetime.date | None) -> dict[str, str | None]:
    """A start date and a first month as answers set aside for them are stored with."""
    return {
        "business_started_on": started.isoformat() if started else None,
        "first_month": first.isoformat() if first else None,
    }


def _dates_of(aside: Mapping[str, object]) -> dict[str, object]:
    """The dates a set of answers was set aside for."""
    return {"business_started_on": aside["business_started_on"], "first_month": aside["first_month"]}


def earlier_months(seller: Seller) -> tuple[datetime.date, ...]:
    """The months of the first month's year handled elsewhere, the first of each: from the month
    the business started, or January, to the month before the first month."""
    opens = entries.earliest(seller)
    first = seller.taxes_from
    if opens is None or first is None:
        return ()

    return tuple(datetime.date(first.year, number, 1) for number in range(opens.month, first.month))


def insured_months(seller: Seller) -> tuple[datetime.date, ...]:
    """The months handled elsewhere (`earlier_months`) that owed składki: not those the business was
    suspended all through."""
    return tuple(month for month in earlier_months(seller) if not contributions.suspended_throughout(seller, month))


def earlier_period(seller: Seller) -> str:
    """The months handled elsewhere as one period (`period`)."""
    return period(earlier_months(seller))


def period(months: tuple[datetime.date, ...]) -> str:
    """Months of one year as one period: June 2026, or January to June 2026."""
    if not months:
        return ""

    if len(months) == 1:
        return f"{months[0]:%B %Y}"

    return f"{months[0]:%B} to {months[-1]:%B %Y}"


@dataclass(frozen=True)
class EarlierMonth:
    """A month handled elsewhere as Earlier revenue lists it: how many rows the register holds of
    it, and the przychód they come to."""

    month: datetime.date
    count: int
    revenue: decimal.Decimal


def earlier_revenue(seller: Seller) -> tuple[EarlierMonth, ...]:
    """Each month handled elsewhere with its rows' count and przychód as the register and the
    Overview hold them, an invoice issued here for it among them, every month listed, so one with
    nothing entered shows, as Earlier revenue's check shows them."""
    counts: dict[datetime.date, int] = collections.Counter()
    revenues: dict[datetime.date, decimal.Decimal] = collections.defaultdict(decimal.Decimal)
    for row in _earlier_rows(seller):
        month = row.revenue_date.replace(day=1)
        counts[month] += 1
        revenues[month] += row.amount

    return tuple(EarlierMonth(month, counts[month], revenues[month]) for month in earlier_months(seller))


def _earlier_rows(seller: Seller) -> list[ewidencja.Entry]:
    """The register's rows dated in the months handled elsewhere: the entries brought over, the FX
    differences worked out from the payments recorded on them, and the invoices issued here."""
    months = earlier_months(seller)
    if not months:
        return []

    rows = ewidencja.register(seller, months[0].year).entries

    return [row for row in rows if row.revenue_date.replace(day=1) in months]


@dataclass(frozen=True)
class BroughtOver:
    """What the Done page says was brought over, each part nothing where its step is left out:

    - the entries of the months handled elsewhere, how many and their przychód, without the invoices
      issued here (Earlier revenue);
    - the składki recorded as paid for those months, and for the year before's December and
      rozliczenie składki zdrowotnej where paid after it ended (Paid to ZUS, Paid for <year
      before>);
    - the ryczałt paid for those months: Ryczałt paid's total and any payment recorded on a month's
      page, as the year counts them (Ryczałt paid).
    """

    entries: int | None
    revenue: decimal.Decimal | None
    contributions: tuple[ContributionPayment, ...] | None
    ryczalt: decimal.Decimal | None

    @property
    def contributions_paid(self) -> decimal.Decimal:
        return sum((each.total for each in self.contributions or ()), obligations.ZERO)


def brought_over(seller: Seller, held: RyczaltPaid | None) -> BroughtOver:
    """What was brought over from the months handled elsewhere. `held` is Ryczałt paid's months,
    nothing where that step is left out."""
    count = revenue = None
    if entries.takes_documents(seller):
        rows = [row for row in _earlier_rows(seller) if row.invoice_id is None]
        count = len(rows)
        revenue = sum((row.amount for row in rows), obligations.ZERO)

    covered = models.Q(covers__in=earlier_months(seller))
    year = year_before(seller)
    if year is not None:
        covered |= (
            models.Q(covers=datetime.date(year, obligations.DECEMBER, 1)) | models.Q(settles_year=year)
        ) & paid_after(year)

    contributions = tuple(seller.contribution_payments.filter(covered))
    if not contributions and zus_year(seller) is None and year_before_asked(seller) is None:
        contributions = None

    ryczalt = None
    if held is not None:
        stored = seller.earlier_ryczalt_paid or obligations.ZERO
        ryczalt = sum((month.paid for month in held.months), stored)

    return BroughtOver(entries=count, revenue=revenue, contributions=contributions, ryczalt=ryczalt)


def earlier_entries(seller: Seller) -> QuerySet[RegisterEntry]:
    """The seller's entries dated in the months handled elsewhere: none where there are none."""
    months = earlier_months(seller)
    held = seller.register_entries.all()
    if not months:
        return held.none()

    return held.filter(revenue_date__gte=months[0], revenue_date__lt=seller.taxes_from)


def entries_brought_over(seller: Seller) -> QuerySet[RegisterEntry]:
    """What Earlier revenue lists of what came in, the earliest first: the entries dated in the
    months handled elsewhere, and every FX difference on an earlier invoice, which may be dated in
    a month kept here, the payment arriving after the first month."""
    difference = models.Q(kind=RegisterEntry.Kind.DIFFERENCE)

    return seller.register_entries.filter(models.Q(pk__in=earlier_entries(seller)) | difference).order_by(
        "revenue_date", "created_at"
    )


@dataclass(frozen=True)
class RateMismatch:
    """The rates the entries of the months handled elsewhere hold that the year can't be worked out
    with, each with the months holding it: those other than the year's contracts' rates, or every
    rate where there is no contract and the entries hold more than one."""

    contract_rates: tuple[decimal.Decimal, ...]
    several_contracts: bool
    rates: tuple[tuple[decimal.Decimal, tuple[datetime.date, ...]], ...]

    @property
    def held(self) -> tuple[tuple[str, str], ...]:
        """Each rate as the notice names it, 8.5%, with its months: March and May 2026."""
        return tuple((_percent(rate), named(months)) for rate, months in self.rates)

    @property
    def contracts_at(self) -> str:
        """The contracts' rates as the notice names them: 12%, or 12% and 15%."""
        return listed([_percent(rate) for rate in sorted(self.contract_rates)])


def rate_mismatch(seller: Seller) -> RateMismatch | None:
    """Where the entries of the months handled elsewhere, however they came in, leave the year at
    two rates, which neither the ryczałt nor the PIT-28 is worked out at here (`pit28.refusal`):
    the rates and the months holding them. Nothing where they don't."""
    held: dict[decimal.Decimal, set[datetime.date]] = collections.defaultdict(set)
    for revenue_date, rate in earlier_entries(seller).values_list("revenue_date", "rate"):
        held[rate].add(revenue_date.replace(day=1))

    contracts = entries.year_contracts(seller)
    contract_rates = contracts.rates
    if contract_rates:
        outside = {rate: months for rate, months in held.items() if rate not in contract_rates}
    else:
        outside = held if len(held) > 1 else {}
    if not outside:
        return None

    return RateMismatch(
        contract_rates=contract_rates,
        several_contracts=len(contracts.contracts) > 1,
        rates=tuple((rate, tuple(sorted(months))) for rate, months in sorted(outside.items(), reverse=True)),
    )


def _percent(rate: decimal.Decimal) -> str:
    return f"{rate.normalize():f}%"


def named(months: tuple[datetime.date, ...]) -> str:
    """Months of one year in a sentence: March and May 2026."""
    return f"{listed([f'{month:%B}' for month in months])} {months[-1]:%Y}"


def entries_rate(seller: Seller) -> decimal.Decimal | None:
    """The one rate the entries of the months handled elsewhere hold, which a first contract is
    offered at. Nothing where they hold none, or several."""
    rates = set(earlier_entries(seller).values_list("rate", flat=True))

    return rates.pop() if len(rates) == 1 else None


def first_months(seller: Seller) -> tuple[datetime.date, ...]:
    """The months First month offers, the first of each: the ones the seller form takes, from the
    month the business started, which leaves nothing to bring over."""
    started = seller.business_started_on
    if started is None:
        return ()

    return _months(parties.earliest_first_month(started), parties.latest_first_month(started))


def paid_months(seller: Seller) -> tuple[datetime.date, ...]:
    """The months Paid for <year before> offers as when a payment was made, the first of each: from
    January of the first month's year, when the year before's December and rozliczenie fall due
    from, to this month."""
    first = seller.taxes_from
    if first is None:
        return ()

    return _months(datetime.date(first.year, 1, 1), today_in_poland().replace(day=1))


def paid_in_months(month: datetime.date) -> tuple[datetime.date, ...]:
    """The months Paid to ZUS offers as when a month handled elsewhere was paid, the first of each:
    from that month, when a payment for it can be made from, to this month."""
    return _months(month, today_in_poland().replace(day=1))


def _months(month: datetime.date, latest: datetime.date) -> tuple[datetime.date, ...]:
    """The first of each month from `month` to `latest`, both firsts of months themselves."""
    months = []
    while month <= latest:
        months.append(month)
        month = _next_month(month)

    return tuple(months)


@dataclass(frozen=True)
class Difference:
    """A figure a file read declared, a DRA in Check DRAs or the tax office's account in Check
    e-Urząd Skarbowy, beside the one Work Another Day holds for it (nothing where it holds or
    works out none), and why they differ (`details`), empty where they agree."""

    month: datetime.date
    what: str
    theirs: decimal.Decimal
    ours: decimal.Decimal | None
    details: str


# Why a DRA's figure differs from Work Another Day's, each saying what to check.
BAND_DIFFERS = "The DRA uses a different przychód band. Check Earlier revenue."
SOCIAL_DIFFERS = (
    "Check the PESEL, ZUS reliefs, chorobowe, any job or pension and any suspension on the seller's page, "
    "and wakacje on {where}."
)
PAID_DIFFERS = "The amount paid differs from the DRA's total. Check {step}."
SEVERAL_PAYMENTS = "Paid in several transfers that don't add up to the DRA's total. Check {step}."
SETTLEMENT_DIFFERS = "The amount paid differs from the DRA's rozliczenie. Check Paid for {year}."
NOT_PAID = "No payment recorded. Check {step}."
SUSPENDED = "Suspended all month, so no składki are owed. Check the suspension on the seller's page."
SUSPENDED_YEAR = "Suspended all year, so no rozliczenie is owed. Check the suspension on the seller's page."


def differences(imported: dra_import.Imported) -> tuple[Difference, ...]:
    """What the DRAs an import read declared, beside what Work Another Day works out and holds for
    each month after the import recorded them, for the first month the import read:

    - the składka zdrowotna, against the one the month's band gives (December of the year before,
      whose revenue is not kept here, is left out);
    - the social contributions, the DRA's own total less its health, against those worked out (none
      for a December of the year before its Overview recorded under wakacje składkowe);
    - the total, against the składki recorded as paid for the month;
    - on April's DRA, what its settlement of the year before is to pay, against what is recorded
      as paid on it (nothing to pay agreeing with no payment).

    A month suspended whole owed no składki, so a DRA of nothing with nothing paid agrees, and any
    difference comes down to the suspension.

    A figure Work Another Day can't work out or holds none of is listed as nothing, saying why.
    """
    seller = imported.seller
    kept_from = seller.taxes_from
    if kept_from is None:
        return ()

    schedule = obligations.schedule(seller, kept_from.year, set())
    months = {month.date: month for month in schedule.months if month.handled_elsewhere}
    december = datetime.date(kept_from.year - 1, obligations.DECEMBER, 1)
    payments = list(seller.contribution_payments.all())

    rows: list[Difference] = []
    for each in imported.read:
        paid = [payment.total for payment in payments if payment.covers == each.month]
        month = months.get(each.month)
        if month is not None:
            step, where, suspended = "Paid to ZUS", "the month's page", month.suspended
            ours_social, social_missing = _social(month)
            if each.health is not None:
                health = month.health_worked_out
                reason = BAND_DIFFERS if health is not None else obligations.NO_BASES.format(year=month.year)
                reason = SUSPENDED if suspended else reason
                rows.append(_difference(each.month, "Składka zdrowotna", each.health, health, reason))
        elif each.month == december:
            step, where = f"Paid for {december.year}", f"the {december.year} Overview"
            suspended = contributions.suspended_throughout(seller, december)
            ours_social, social_missing = _december_social(seller, december)
        else:
            continue

        own_total = each.own_total
        if own_total is not None and each.health is not None:
            reason = SOCIAL_DIFFERS.format(where=where) if ours_social is not None else social_missing
            reason = SUSPENDED if suspended else reason
            rows.append(
                _difference(each.month, contributions.SOCIAL_AND_FUNDS, own_total - each.health, ours_social, reason)
            )

        if own_total is not None and paid:
            reason = (SEVERAL_PAYMENTS if len(paid) > 1 else PAID_DIFFERS).format(step=step)
            reason = SUSPENDED if suspended else reason
            rows.append(_difference(each.month, "Paid", own_total, sum(paid, obligations.ZERO), reason))
        elif own_total or (own_total is not None and not suspended):
            reason = SUSPENDED if suspended else NOT_PAID.format(step=step)
            rows.append(_difference(each.month, "Paid", own_total, None, reason))

        if each.settlement is not None:
            settled_year = each.month.year - 1
            settled = [payment.total for payment in payments if payment.settles_year == settled_year]
            if settled or not each.settlement:
                reason = SETTLEMENT_DIFFERS.format(year=settled_year)
                rows.append(
                    _difference(each.month, "Rozliczenie", each.settlement, sum(settled, obligations.ZERO), reason)
                )
            else:
                reason = NOT_PAID.format(step=f"Paid for {settled_year}")
                last = datetime.date(settled_year, obligations.DECEMBER, 1)
                if contributions.suspended_throughout(seller, last) and not asks_settlement(seller, settled_year):
                    reason = SUSPENDED_YEAR
                rows.append(_difference(each.month, "Rozliczenie", each.settlement, None, reason))

    return tuple(rows)


def _social(month: obligations.Month) -> tuple[decimal.Decimal | None, str]:
    """A month's social contributions as worked out, or nothing and why they can't be."""
    if month.social is not None:
        return month.social.total, ""

    return None, month.dra_reason


def _december_social(seller: Seller, december: datetime.date) -> tuple[decimal.Decimal | None, str]:
    """December of the year before's social contributions: none where its Overview recorded
    wakacje składkowe, whether or not that year's bases are known; otherwise those worked out, or
    nothing and why they can't be."""
    if seller.contribution_holidays.filter(month=december).exists():
        return obligations.ZERO, ""

    published = contributions.Year.read(seller, december.year)
    owed = contributions.social(seller, december.year, december.month, published)
    if owed is not None:
        return owed.total, ""

    # The health bases bear only on a month whose social contributions are worked out.
    reason = obligations.dra_reason(seller, december, owed=None, bases=True, wages=published.announced is not None)

    return None, reason


def _difference(
    month: datetime.date, what: str, theirs: decimal.Decimal, ours: decimal.Decimal | None, reason: str
) -> Difference:
    return Difference(month, what, theirs, ours, "" if theirs == ours else reason)


# Why the tax office's figure for a month's ryczałt differs from Work Another Day's, each saying
# what to check.
RYCZALT_DIFFERS = "The przychód or the składki deducted differ. Check Earlier revenue and Paid to ZUS."
TAX_PAID_DIFFERS = "The amount paid differs from the ryczałt worked out here. Check Ryczałt paid."
SEVERAL_TAX_PAYMENTS = "Paid in several transfers that don't add up to the ryczałt worked out here. Check Ryczałt paid."
PAGE_PAID_DIFFERS = "The amount paid differs from the payment recorded on the month's page. Check the month's page."


@dataclass(frozen=True)
class TaxOffice:
    """What Check e-Urząd Skarbowy makes of the tax office's account: the total Ryczałt paid then
    stores; the months owing ryczałt it counts as not paid, the file holding their Ryczałt and no
    payment, or their ryczałt still to fall due (`unpaid`); those it counts at the ryczałt worked
    out here, the file holding no row for them (`missing`) or several payments (`several`); and the
    differences."""

    total: decimal.Decimal
    unpaid: tuple[datetime.date, ...]
    missing: tuple[datetime.date, ...]
    several: tuple[datetime.date, ...]
    differences: tuple[Difference, ...]


def tax_office(held: RyczaltPaid, statement: ppe_import.Statement) -> TaxOffice | None:
    """The tax office's account (`statement`) set against Ryczałt paid's months, or nothing where
    it has no row for any of them. Raises ppe_import.ImportRefusedError for a Wpłata the total
    counts that the tax office has not booked (`ppe_import.check_booked`), which could put ryczałt
    never paid into the PIT-28; the status of any other row, only compared, is not read.

    The total is what the tax office received for the months whose payment is not recorded on
    their page: each month's one Wpłata; nothing for a month whose Ryczałt the file holds with no
    Wpłata, the export reaching back to it, or one suspended whole whose ryczałt is still to fall
    due (`RyczaltPaid.waiting`), which no file can show; or its ryczałt worked out here where the
    file has no row for it (the export may not reach back that far) or several Wpłata, which one
    figure can't be told from.

    The differences, for each month the file has rows for: its Ryczałt, against the ryczałt worked
    out; and its Wpłata, against the payment recorded on its page, or else the ryczałt worked out.
    """
    months = {month.date for month in held.months}
    due: dict[datetime.date, decimal.Decimal] = collections.defaultdict(decimal.Decimal)
    paid: dict[datetime.date, list[ppe_import.Transaction]] = collections.defaultdict(list)
    for each in statement.transactions:
        if each.month not in months:
            continue

        if each.kind is ppe_import.Kind.PAYMENT:
            paid[each.month].append(each)
        else:
            due[each.month] += each.amount

    if not due and not paid:
        return None

    rows: list[Difference] = []
    for month in held.months:
        worked_out = month.tax or obligations.ZERO
        if month.date in due:
            rows.append(_difference(month.date, "Ryczałt", due[month.date], worked_out, RYCZALT_DIFFERS))

        payments = paid.get(month.date)
        if payments:
            received = sum((each.amount for each in payments), obligations.ZERO)
            if month.paid_on is not None:
                rows.append(_difference(month.date, "Paid", received, month.paid, PAGE_PAID_DIFFERS))
            else:
                reason = SEVERAL_TAX_PAYMENTS if len(payments) > 1 else TAX_PAID_DIFFERS
                rows.append(_difference(month.date, "Paid", received, worked_out, reason))

    # The months the file leaves no doubt of: it holds their Ryczałt, or their ryczałt, of a month
    # suspended whole, is still to fall due.
    known = {*due, *(month.date for month in held.waiting)}

    def counted(month: obligations.Month) -> decimal.Decimal:
        payments = paid.get(month.date, [])
        if not payments and month.date in known:
            return obligations.ZERO

        if len(payments) != 1:
            return month.tax or obligations.ZERO

        ppe_import.check_booked(payments[0])
        return payments[0].amount

    no_payment = [month for month in held.asked if not paid.get(month.date)]

    return TaxOffice(
        total=sum((counted(month) for month in held.asked), obligations.ZERO),
        unpaid=tuple(month.date for month in no_payment if month.date in known and month.tax),
        missing=tuple(month.date for month in no_payment if month.date not in known and month.tax),
        several=tuple(month.date for month in held.asked if len(paid.get(month.date, [])) > 1),
        differences=tuple(rows),
    )
