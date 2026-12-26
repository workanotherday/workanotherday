"""The limit on sales in Poland exempt from VAT (art. 113 of the VAT act), and the sales counted into it.

Sales are taken net and by the year their revenue arose in. Services to businesses abroad are not
among them: a sale is one in Poland (art. 2 pkt 22).
"""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import Q

from wad.ksef.invoice import VatTreatment
from wad.models import POLAND, Invoice, RegisterEntry

if TYPE_CHECKING:
    from wad.models import Seller

# Art. 113 ust. 1, and what it was before 2026 (Dz.U. 2025 poz. 896).
LIMIT = decimal.Decimal(240000)
LIMIT_BEFORE_2026 = decimal.Decimal(200000)
GROSZ = decimal.Decimal("0.01")

# The share of the limit from which the bell says how much of it is used.
NEAR = decimal.Decimal("0.8")

# What an invoice stores of KSeF, too large to load for a sum on every page (the bell).
DOCUMENTS = ("xml", "upo", "session_state")

OVER = "This invoice takes your sales in Poland over the VAT exemption limit."
REGISTER = "Register for VAT, then enter the date on the seller's page."
# Of a seller registered already, from a day after the invoice's period.
STARTS_LATER = "Your VAT registration starts after this invoice's period ends. Check its date on the seller's page."
# Of one whose registration has since been moved to before the invoice a correction raises.
CHECK_REGISTRATION = "Check the VAT registration date on the seller's page."
NO_RATE = "NBP's rate for this invoice is not available yet. Try again later."


class Year(NamedTuple):
    """A year's exempt sales in Poland, and the most they can come to."""

    sold: decimal.Decimal
    limit: decimal.Decimal

    @property
    def is_over(self) -> bool:
        return self.sold > self.limit

    @property
    def is_near(self) -> bool:
        return self.sold >= self.limit * NEAR


def year(seller: Seller, of: int, *, judged_in: int | None = None, without: Invoice | None = None) -> Year:
    """The seller's exempt sales in Poland in the year `of`, against its limit, as they decide the exemption
    in the year `judged_in`: the same one, or the next. Sales of 2025 are held in 2026 to the limit of 2026
    (Dz.U. 2025 poz. 896 art. 2). `without` is an invoice left out."""
    full = LIMIT if (judged_in or of) >= 2026 else LIMIT_BEFORE_2026

    return Year(_sold(seller, of, without), _in_proportion(full, seller.business_started_on, of))


def refusal(record: Invoice) -> str:
    """Why an exempt invoice can't be issued: it takes the year's sales over the limit, or those of the year
    before were over it. Empty when it can be, for any other invoice, and for a correction that raises
    nothing.

    The sale that crosses the limit is already taxed (art. 113 ust. 5 and 10), and one crossed takes the
    next year's exemption too (ust. 1 and 11).
    """
    if record.vat_treatment != VatTreatment.EXEMPT or record.seller is None:
        return ""
    if record.revenue_pln is None:
        return NO_RATE
    if record.revenue_pln <= 0:
        return ""

    if record.seller.vat_registered_from is None:
        remedy = REGISTER
    elif record.seller.charges_vat_on(record.period_end):
        remedy = CHECK_REGISTRATION
    else:
        remedy = STARTS_LATER
    of = record.revenue_date.year
    if year(record.seller, of - 1, judged_in=of).is_over:
        return f"Your sales in Poland in {of - 1} went over the VAT exemption limit. {remedy}"

    sold, limit = year(record.seller, of, without=record)

    return f"{OVER} {remedy}" if sold + record.revenue_pln > limit else ""


def _in_proportion(full: decimal.Decimal, started: datetime.date | None, of: int) -> decimal.Decimal:
    """The limit in the year `of`: in proportion to the days from the start, where the business started
    during it (art. 113 ust. 9)."""
    if started is None or started.year != of:
        return full

    last = datetime.date(of, 12, 31)
    days = (last - started).days + 1

    return (full * days / last.timetuple().tm_yday).quantize(GROSZ, rounding=decimal.ROUND_DOWN)


def _sold(seller: Seller, of: int, without: Invoice | None) -> decimal.Decimal:
    """The year's exempt invoices and their corrections, those being sent included, and the documents in the
    register whose buyer is in Poland, those since the seller was registered for VAT left out, as taxed."""
    # A correction may count in another year than its period's (`Invoice.revenue_date`).
    invoices = (
        Invoice.objects.filter(
            Q(period_end__year=of) | Q(corrects__isnull=False),
            seller=seller,
            vat_treatment=VatTreatment.EXEMPT,
            state__in=(*Invoice.ISSUED_STATES, Invoice.State.SENDING),
        )
        .select_related("corrects")
        .defer(*DOCUMENTS, *(f"corrects__{field}" for field in DOCUMENTS))
    )
    amounts = [
        invoice.revenue_pln or decimal.Decimal(0)
        for invoice in invoices
        if invoice.revenue_date.year == of and invoice != without
    ]

    if seller.keeps_taxes:
        documents = seller.register_entries.filter(
            kind=RegisterEntry.Kind.DOCUMENT, buyer_country=POLAND, revenue_date__year=of
        )
        if seller.vat_registered_from is not None:
            documents = documents.filter(revenue_date__lt=seller.vat_registered_from)
        amounts += documents.values_list("amount", flat=True)

    return sum(amounts, decimal.Decimal(0))
