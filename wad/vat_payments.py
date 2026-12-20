"""A month's VAT to pay: what is owed for it, recording it as paid, and taking that off again.

The VAT month's page and the MCP tools both make these changes here. A payment refused raises
`tax_payments.RefusedError`, as a month's other transfers do.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING, Final

from wad import tax_payments, vat
from wad.models import VatPayment

# What a month's VAT is named by beside its other transfers (`obligations.Kind`), in a form's value.
KIND: Final = "vat"

NOTHING = decimal.Decimal("0.00")

ALREADY_RECORDED = "Not recorded: this payment is already recorded."

if TYPE_CHECKING:
    from collections.abc import Container, Iterable

    from wad.models import Seller


@dataclasses.dataclass(frozen=True)
class Owed:
    """A month's VAT, against what is recorded as paid of it."""

    # The first of the month, and where its JPK_V7M stands.
    month: datetime.date
    standing: vat.Standing
    # What its latest filed JPK_V7M states, or what the month comes to until one is filed. None
    # while the month waits for something or is filed elsewhere, its amount not yet known.
    to_pay: int | None
    payments: tuple[VatPayment, ...]

    @property
    def due_on(self) -> datetime.date:
        """The day the VAT is due, the one its JPK_V7M is due too."""
        return self.standing.due_on

    @property
    def paid(self) -> decimal.Decimal:
        """What is recorded as paid for the month."""
        return sum((payment.amount for payment in self.payments), NOTHING)

    @property
    def paid_on(self) -> datetime.date | None:
        """The day the last payment was made, or nothing where there is none."""
        return max((payment.paid_on for payment in self.payments), default=None)

    @property
    def rest(self) -> decimal.Decimal | None:
        """What is left to pay, or None while the month's amount is not known."""
        return None if self.to_pay is None else max(self.to_pay - self.paid, NOTHING)

    @property
    def overpayment(self) -> decimal.Decimal:
        """What was paid above the month's VAT."""
        return NOTHING if self.to_pay is None else max(self.paid - self.to_pay, NOTHING)

    @property
    def is_settled(self) -> bool:
        """Whether nothing is left to pay, of a month whose amount is known."""
        return self.rest == 0

    def interest_from(self, today: datetime.date) -> datetime.date | None:
        """The day interest may be owed from, the one after the due date, where VAT was paid after
        that or is still owed after it, as a correction leaves it. None otherwise."""
        late = any(payment.paid_on > self.due_on for payment in self.payments)

        return self.due_on + datetime.timedelta(days=1) if late or (self.rest and today > self.due_on) else None


def owed(read: vat.Month, standing: vat.Standing, payments: Iterable[VatPayment]) -> Owed:
    """What a month read with its standing owes, against its payments."""
    return Owed(
        month=read.date,
        standing=standing,
        to_pay=standing.filed.to_pay if standing.filed else read.to_pay,
        payments=tuple(payments),
    )


def year_owed(
    seller: Seller,
    year: int,
    holidays: Container[datetime.date],
    today: datetime.date,
    *,
    numbers: Iterable[int] = range(1, 13),
) -> dict[int, Owed]:
    """What each of the year's months kept here owes, by number, up to the current one: all of them,
    or those of `numbers`. Empty for a seller whose VAT is not kept here."""
    if not seller.keeps_vat:
        return {}

    paid: dict[int, list[VatPayment]] = {}
    for payment in seller.vat_payments.filter(covers__year=year):
        paid.setdefault(payment.covers.month, []).append(payment)

    return {
        number: owed(read, standing, paid.get(number, []))
        for number, (read, standing) in vat.standings(seller, year, holidays, today, numbers=numbers).items()
    }


def owes(seller: Seller, year: int, today: datetime.date) -> bool:
    """Whether a month of the year has a JPK_V7M or its correction left to file, or VAT left to pay,
    whenever it is due."""
    read = year_owed(seller, year, (), today).values()

    return any(not (owing.standing.is_settled and owing.is_settled) for owing in read)


def refusal(due: Owed) -> str:
    """Why a month takes no payment, or nothing where it does."""
    if due.rest is None:
        return f"Not recorded: the VAT for {due.month:%B} is not known yet."

    if due.rest:
        return ""

    return f"Not recorded: VAT for {due.month:%B} {'already paid' if due.payments else 'is 0'}."


def record(
    seller: Seller, due: Owed, typed_on: str, typed_amount: str | None = None, *, paid_before: str | None = None
) -> VatPayment:
    """Record a payment of a month's VAT, made on the day typed: what is left to pay, unless another
    amount is typed, as for a transfer made before a correction changed the figure. The caller
    reads the seller and the month and calls this under the write lock.

    So that nothing is recorded twice, `paid_before` is what the form submitted showed as paid for the
    month, and a payment recorded since refuses it. Without it, as through the MCP, an amount typed
    that the month already has a payment of on that day is refused.
    """
    if reason := refusal(due):
        raise tax_payments.RefusedError(reason)

    if paid_before not in (None, f"{due.paid:.2f}"):
        changed = f"Not recorded: {due.month:%B}'s payments changed. Check what is left to pay."
        raise tax_payments.RefusedError(changed)

    paid_on = tax_payments.read_paid_on(typed_on, due.month)
    if isinstance(paid_on, str):
        raise tax_payments.RefusedError(paid_on, "paid_on")

    amount = due.rest if typed_amount is None else tax_payments.read_paid_amount(typed_amount)
    if amount is None:
        raise tax_payments.RefusedError(tax_payments.AMOUNT_REFUSED, "amount")

    repeated = any((each.paid_on, each.amount) == (paid_on, amount) for each in due.payments)
    if typed_amount is not None and paid_before is None and repeated:
        raise tax_payments.RefusedError(ALREADY_RECORDED)

    return VatPayment.objects.create(seller=seller, covers=due.month, paid_on=paid_on, amount=amount)


def remove(seller: Seller, month: datetime.date) -> None:
    """Take everything recorded as paid of a month's VAT off again, as `tax_payments.remove` does."""
    seller.vat_payments.filter(covers=month).delete()
