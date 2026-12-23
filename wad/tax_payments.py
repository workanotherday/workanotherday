"""A month's two transfers, ryczałt and składki, and what a year's filed PIT-28 leaves to pay:
recording one as paid, and taking it off again.

The month's page and the MCP tools both make these changes here, so each rule a payment is held
to is written once. A payment refused raises `RefusedError` with the sentence saying why, and
leaves the month as it was. The other payment forms read what was typed into them here too: the
day a transfer went (`read_paid_on`) and its amount (`read_paid_amount`).
"""

from __future__ import annotations

import datetime
import decimal
import itertools
from typing import TYPE_CHECKING

from wad import drafting, feedback, joining, obligations
from wad.calendar_utils import today_in_poland
from wad.invoicing import InvoiceInputError
from wad.models import GROSZ, ContributionDeclaration, ContributionPayment, TaxPayment

if TYPE_CHECKING:
    from wad.models import Seller

# What the payment columns can hold. A sole trader's whole year of ZUS or of ryczałt is a few
# tens of thousands of złote, so anything near this is a typo rather than a payment.
MAX_PAYMENT = decimal.Decimal(10) ** 10 - 1

# Why a payment form refuses the amount typed into it.
AMOUNT_REFUSED = "Enter the amount paid, such as 1234.56."
# Why an amount is refused for a transfer recorded at the figure worked out, which asks for none.
AMOUNT_UNASKED = "Not recorded: this payment takes no amount."
# Why a month handled elsewhere doesn't record its ryczałt.
RYCZALT_ELSEWHERE = "Not recorded: for months before your first month, enter the ryczałt in Ryczałt paid."

# The symbol a tax transfer names what it pays by (field 12 of the form in Dz. U. 2026 poz. 537):
# the ryczałt's, and a monthly JPK_V7M's VAT.
RYCZALT_SYMBOL = "PPE"
VAT_SYMBOL = "JPK-V7M"


class RefusedError(Exception):
    """A payment the month does not take: the sentence saying why, and the field it is about
    (`paid_on` or `amount`) where it is one field's."""

    def __init__(self, reason: str, field: str = "") -> None:
        super().__init__(reason)
        self.field = field

    def described(self) -> str:
        """The refusal as a model is told it, naming the field first where it is about one."""
        return f"{self.field}: {self}" if self.field else str(self)


def transfer_title(seller: Seller, month: datetime.date, symbol: str) -> str:
    """The title of a month's tax transfer, for a bank with no tax transfer form, or nothing for a
    seller without a NIP."""
    return f"/TI/N{seller.nip}/OKR/{month:%y}M{month:%m}/SFP/{symbol}" if seller.nip else ""


def month_of(seller: Seller, year: int, month: int) -> obligations.Month | None:
    """A month of the taxpayer's year, as its page finds it, or nothing for a month the year does
    not run to, such as one before the business started.

    Without holidays, which shift the due dates and bear on no figure or on what is recorded.
    """
    try:
        datetime.date(year, month, 1)
    except ValueError:
        return None

    schedule = obligations.schedule(seller, year, set())

    return next((each for each in schedule.months if each.month == month), None)


def ryczalt_in_wizard(seller: Seller, due: obligations.Month) -> bool:
    """Whether a month's ryczałt is entered in the joining mid-year wizard's Ryczałt paid, as one
    total for the months handled elsewhere, rather than on the month's page: for such a month while
    the wizard offers the step, which it doesn't while the year holds przychód at more than one
    rate, its months then stating no ryczałt (`Month.tax`)."""
    return due.handled_elsewhere and due.tax is not None and joining.applies(seller)


def asks_amount(due: obligations.Month, kind: obligations.Kind) -> bool:
    """Whether recording one of a month's transfers takes the amount paid: for a month handled
    elsewhere, and for a ryczałt with no figure worked out here (`Obligation.typed`)."""
    return due.handled_elsewhere or _obligation(due, kind).typed


def record(
    seller: Seller, due: obligations.Month, kind: obligations.Kind, typed_on: str, typed_amount: str | None
) -> bool:
    """Record one of a month's transfers, at the figure worked out for it, on the day it was made.

    A month owes a ryczałt transfer and a składki transfer to two payees, and each is recorded
    on its own: the two need not go on the same day, and the day each went is what its own
    year is decided by. The amount comes from the schedule rather than from what was typed:
    there is nothing for a payer to type that the month has not already computed, and what a
    return settles is the tax for the year's own months rather than a number somebody supplied.

    Kept rather than recomputed on every read: a correction that later moves the month's
    revenue moves what the month owes, and the payment has to stay what was paid for the
    disagreement between the two to be visible at all.

    The day is typed, never one that has not arrived, and never one before the month it covers
    began. A ryczałt's is never one after the year's PIT-28 was filed (`obligations.ryczalt_until`):
    a transfer made since pays what the return left, and is recorded against the year
    (`record_return_payment`).

    A month handled elsewhere is the exception: it was paid elsewhere, at a figure worked out
    there, so the amount paid is typed as well (`asks_amount`) and recorded as it was
    (`_record_elsewhere`). Its ryczałt is refused while the joining mid-year wizard's Ryczałt paid
    takes it in its total (`ryczalt_in_wizard`). So is the ryczałt of a year at more than one
    rate, which has no figure here (`Obligation.typed`). An amount typed where the month asks for
    none is refused; `typed_amount` is None where none was.

    Returns whether it cleared the total the joining mid-year wizard's Ryczałt paid stored
    (`_record_elsewhere`).

    A transfer with no figure to state is refused, and so is one already recorded. The caller
    reads the seller and the month and calls this inside one transaction, which on this database
    begins by taking the write lock, so a second submission arriving while the first is in flight
    waits for it and then sees what it wrote, rather than both reading an unpaid transfer and
    recording it twice. A first month moved meanwhile is then the one that decides whether the
    month is handled elsewhere.
    """
    if reason := refusal(seller, due, kind):
        raise RefusedError(reason)

    obligation = _obligation(due, kind)

    asked = asks_amount(due, kind)
    if typed_amount is not None and not asked:
        raise RefusedError(AMOUNT_UNASKED, "amount")

    paid_on = read_paid_on(typed_on, due.date)
    if isinstance(paid_on, str):
        raise RefusedError(paid_on, "paid_on")

    until = obligations.ryczalt_until(seller, due) if kind is obligations.Kind.RYCZALT else None
    if until is not None and paid_on > until:
        too_late = (
            f"PIT-28 for {due.year} was filed on {obligations.return_filed_on(seller, due.year):%-d %B %Y}. "
            "Record a later payment under PIT-28 on the year's Overview."
        )
        raise RefusedError(too_late, "paid_on")

    # A typed ryczałt may come to nothing once rounded (`Obligation.typed`).
    paid = read_paid_amount(typed_amount or "", none_paid=obligation.typed) if asked else obligation.amount
    if paid is None:
        raise RefusedError(AMOUNT_REFUSED, "amount")

    if due.handled_elsewhere:
        return _record_elsewhere(seller, due, kind, paid_on, paid)

    _record_here(seller, due, obligation, paid_on, paid)

    return False


def remove(seller: Seller, due: obligations.Month, kind: obligations.Kind) -> bool:
    """Take one of a month's transfers off as paid again.

    Keyed by the month and the kind rather than by the payment, because that is what the page
    shows as paid: everything of that kind recorded against the month goes, and the month is
    back to owing it. A contribution recorded against no month is not touched, having
    settled no month. Nothing recorded is nothing to take off.

    A month handled elsewhere whose ryczałt payment goes was left out of the total the joining
    mid-year wizard's Ryczałt paid stores, which then stands for no payment of it, so the total is
    cleared and the step asks again; this returns whether it was. The caller reads the seller and
    the month and calls this under the write lock, as the step saves.
    """
    if kind is obligations.Kind.SKLADKI:
        seller.contribution_payments.filter(covers=due.date).delete()
        obligations.take_off_worked_out(seller, due.date)
        return False

    taken_off, _ = seller.tax_payments.filter(covers=due.date).delete()
    if not (taken_off and due.handled_elsewhere):
        return False

    return _clear_ryczalt_paid(seller)


def record_return_payment(seller: Seller, year: int, typed_on: str, typed_amount: str | None) -> None:
    """Record what the year's filed PIT-28 leaves to pay as paid, on the day it went.

    As a month's ryczałt is (`record`): the day is typed, never one that has not arrived nor one
    before the year ended, and the amount is what is left to pay
    (`obligations.DeadlineKind.RETURN_PAYMENT`), except where it is typed
    (`obligations.Deadline.asks_amount`): for a return recorded by hand, which states none and whose
    amount may be nothing, and for one corrected since. An amount typed where none is asked for is
    refused; `typed_amount` is None where none was. Refused where the year has nothing of the kind
    to pay, its return not filed or leaving nothing, and where it is paid already, other than a
    return recorded by hand. The caller calls this under the write lock, as `record` asks.
    """
    # Without holidays, which shift the date and bear on no figure.
    deadlines = obligations.schedule(seller, year, set()).deadlines
    due = next((each for each in deadlines if each.kind is obligations.DeadlineKind.RETURN_PAYMENT), None)
    if due is None:
        refusal = f"Not recorded: no PIT-28 payment is due for {year}."
        raise RefusedError(refusal)

    # A return recorded by hand takes a further payment, for a correction filed elsewhere that
    # asks for more (`obligations.ReturnPaid.corrected`).
    filed = obligations.filed_return(seller, year)
    by_hand = filed is not None and filed.balance is None
    if due.is_settled and not by_hand:
        refusal = f"Not recorded: PIT-28 for {year} already paid."
        raise RefusedError(refusal)

    if typed_amount is not None and not due.asks_amount:
        raise RefusedError(AMOUNT_UNASKED, "amount")

    paid_on = read_paid_on(typed_on, datetime.date(year + 1, 1, 1))
    if isinstance(paid_on, str):
        raise RefusedError(paid_on, "paid_on")

    paid = read_paid_amount(typed_amount or "", none_paid=by_hand) if due.asks_amount else due.amount
    if paid is None:
        raise RefusedError(AMOUNT_REFUSED, "amount")

    TaxPayment.objects.create(seller=seller, settles_year=year, paid_on=paid_on, amount=paid)


def remove_return_payment(seller: Seller, year: int) -> None:
    """Take what the year's PIT-28 left to pay off as paid again, keyed by the year as `remove` is
    by the month."""
    seller.tax_payments.filter(settles_year=year).delete()


def read_paid_on(typed: str, earliest: datetime.date) -> datetime.date | str:
    """The day a payment form says a transfer went, or why it cannot be that day: never one that
    has not arrived, and never one before `earliest`."""
    try:
        paid_on = datetime.date.fromisoformat(typed)
    except ValueError:
        return "Enter a valid date."

    if not earliest <= paid_on <= today_in_poland():
        return f"Enter a date from {earliest:%-d %B %Y} to today."

    return paid_on


def read_paid_amount(typed: str, *, none_paid: bool = False) -> decimal.Decimal | None:
    """An amount typed into a payment form, to the grosz, or nothing where what was typed cannot
    be a transfer: nothing at all, unless `none_paid` takes it for a total of which nothing was
    paid, or more than the payment columns hold."""
    try:
        paid = drafting.submitted_number(typed.replace(" ", "").replace(",", "."), "Amount", maximum=MAX_PAYMENT)
    except InvoiceInputError:
        return None

    if (paid == 0 and not none_paid) or paid != paid.quantize(GROSZ):
        return None

    return paid


def _obligation(due: obligations.Month, kind: obligations.Kind) -> obligations.Obligation:
    return next(each for each in due.obligations if each.kind is kind)


def refusal(seller: Seller, due: obligations.Month, kind: obligations.Kind) -> str:
    """Why one of a month's transfers cannot be recorded, whatever the day and the amount, or
    nothing where it can: one already recorded, one with no figure to state, the ryczałt of a month
    handled elsewhere while Ryczałt paid takes it in its total (`ryczalt_in_wizard`), and the
    składki of such a month whose DRA states no figure to divide the payment by."""
    obligation = _obligation(due, kind)
    label = obligation.kind.label
    if obligation.is_settled:
        return f"Not recorded: {label} for {due.date:%B} already paid."

    if not due.handled_elsewhere:
        return "" if obligation.amount or obligation.typed else f"Not recorded: no {label} due for {due.date:%B}."

    if obligation.kind is obligations.Kind.RYCZALT and ryczalt_in_wizard(seller, due):
        return RYCZALT_ELSEWHERE

    if obligation.kind is obligations.Kind.SKLADKI and obligation.amount is None:
        return feedback.not_done("recorded", obligation.reason)

    return ""


def _record_elsewhere(
    seller: Seller, due: obligations.Month, paying: obligations.Kind, paid_on: datetime.date, paid: decimal.Decimal
) -> bool:
    """Create the row a transfer for a month handled elsewhere leaves behind, at what was paid.

    A ryczałt payment is recorded here only while Ryczałt paid is not offered. A total that step
    stored before then counted this month as unpaid on its page, so it is cleared, and the step
    asks again once it is offered. Returns whether a total was cleared.

    The składki are divided as ZUS divides them, by what the month's DRA declared of each part
    (`obligations.split_paid`): the social insurances worked out here and the health
    contribution entered from the DRA. `record` refuses a month stating neither. A month
    Paid to ZUS left unpaid (`obligations.Month.left_unpaid`) has no DRA figure yet: it takes the
    one the payment gives (`obligations.health_paid`), the band it pays in full or else the one
    worked out here, as Paid to ZUS does for a month paid, and the payment is divided by it.
    Paid, the month keeps what it was paid at.
    """
    if paying is obligations.Kind.RYCZALT:
        TaxPayment.objects.create(seller=seller, covers=due.date, paid_on=paid_on, amount=paid)
        return _clear_ryczalt_paid(seller)

    if due.social is None or due.health is None:
        return False

    figure = due.health
    unfiled = due.left_unpaid and due.health_declared is None
    if unfiled:
        figure = obligations.health_paid(paid, due.social, obligations.brackets_for(due.year), figure)

    social, funds, health = obligations.split_paid(paid, due.social, figure)
    ContributionPayment.objects.create(
        seller=seller, covers=due.date, paid_on=paid_on, social=social, funds=funds, health=health
    )
    if unfiled:
        ContributionDeclaration.objects.update_or_create(
            seller=seller, month=due.date, defaults={"health": figure, "worked_out": True}
        )

    return False


def stranding(seller: Seller, *, started: datetime.date) -> str:
    """Why a business start date the seller form was sent is refused, or nothing: a month before it,
    or a year before its year, holds a payment or a DRA's figure. The składki would still be deducted
    from the year they were paid in, with no page left to remove them on. A DRA of which only the
    przychód is kept holds nothing: it is read for Earlier revenue's months alone."""
    first = started.replace(day=1)
    months = {
        *seller.contribution_payments.filter(covers__lt=first).values_list("covers", flat=True),
        *seller.contribution_declarations.filter(month__lt=first)
        .exclude(health=None, filed_on=None)
        .values_list("month", flat=True),
        *seller.tax_payments.filter(covers__lt=first).values_list("covers", flat=True),
        *seller.vat_payments.filter(covers__lt=first).values_list("covers", flat=True),
    }
    settled = seller.contribution_payments.filter(settles_year__lt=started.year)

    recorded = [
        joining.named(tuple(in_year)) for _, in_year in itertools.groupby(sorted(months), key=lambda month: month.year)
    ]
    recorded += [f"the {year} rozliczenie" for year in sorted(set(settled.values_list("settles_year", flat=True)))]
    if not recorded:
        return ""

    return (
        f"You recorded payments or a DRA for {feedback.listed(recorded)}. Remove them first or enter an earlier date."
    )


def _clear_ryczalt_paid(seller: Seller) -> bool:
    """Clear the total the joining mid-year wizard's Ryczałt paid stored, and say whether there was one."""
    if seller.earlier_ryczalt_paid is None:
        return False

    seller.earlier_ryczalt_paid = None
    seller.save(update_fields=["earlier_ryczalt_paid"])

    return True


def _record_here(
    seller: Seller,
    due: obligations.Month,
    obligation: obligations.Obligation,
    paid_on: datetime.date,
    paid: decimal.Decimal,
) -> None:
    """Create the row a transfer leaves behind: a ryczałt payment at `paid`, the figure worked out
    or the one typed where there is none (`Obligation.typed`).

    The two kinds of row date different things: a ryczałt payment belongs to the year of the
    month it covers, and a contribution to the year it was paid in, art. 11 ust. 1 deducting on
    a cash basis. A December pair paid in January therefore belongs to two different years.
    """
    if obligation.kind is obligations.Kind.RYCZALT:
        TaxPayment.objects.create(seller=seller, covers=due.date, paid_on=paid_on, amount=paid)
    elif due.social is not None and due.health is not None:
        # Split as the deduction needs it: the insurances in full under art. 11 ust. 1, FP and
        # FS not at all, health at half under ust. 1a. The transfer itself is one payment of
        # their total.
        ContributionPayment.objects.create(
            seller=seller,
            covers=due.date,
            paid_on=paid_on,
            social=due.social.insurances,
            funds=due.social.funds,
            health=due.health,
        )
