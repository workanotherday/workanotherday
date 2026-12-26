"""The limit on sales in Poland a seller exempt from VAT may have (art. 113 of the VAT act), the sales counted
into it, and coming back to the exemption.

Sales are taken net and by the year their revenue arose in, those with VAT too (ust. 1). Services to
businesses abroad are not among them: a sale is one in Poland (art. 2 pkt 22).
"""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import Q

from wad.ksef.invoice import VatTreatment
from wad.models import POLAND, Invoice, RegisterEntry, VatReturn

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
    """A year's sales in Poland that count, and the most they can come to."""

    sold: decimal.Decimal
    limit: decimal.Decimal

    @property
    def is_over(self) -> bool:
        return self.sold > self.limit

    @property
    def is_near(self) -> bool:
        return self.sold >= self.limit * NEAR


def year(seller: Seller, of: int, *, judged_in: int | None = None, without: Invoice | None = None) -> Year:
    """The seller's sales in Poland in the year `of`, against its limit, as they decide the exemption in
    the year `judged_in`: the same one, or the next. Sales of 2025 are held in 2026 to the limit of 2026
    (Dz.U. 2025 poz. 896 art. 2). `without` is an invoice left out, whose own exemption they decide."""
    full = LIMIT if (judged_in or of) >= 2026 else LIMIT_BEFORE_2026

    return Year(_sold(seller, of, without), _in_proportion(full, seller.business_started_on, of))


def refusal(record: Invoice) -> str:
    """Why an exempt invoice can't be issued: it is too early to come back to the exemption, it takes the
    year's sales over the limit, or those of the year before were over it. Empty when it can be, for any
    other invoice, and for a correction that raises nothing.

    The sale that crosses the limit is already taxed (art. 113 ust. 5 and 10), and one crossed takes the
    next year's exemption too (ust. 1). An exemption lost or given up can be used again once the year after
    that one is over (ust. 11). A correction is held to the year before its original sale, which decided
    whether that sale was exempt.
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
    # A correction states the period of the invoice it corrects.
    sold_on = record.period_end
    if again := _exempt_again_from(record.seller, sold_on):
        return f"You can't be VAT-exempt again before {again:%-d %B %Y}. {remedy}"
    if year(record.seller, sold_on.year - 1, judged_in=sold_on.year).is_over:
        return f"Your sales in Poland in {sold_on.year - 1} went over the VAT exemption limit. {remedy}"

    sold, limit = year(record.seller, record.revenue_date.year, without=record)

    return f"{OVER} {remedy}" if sold + record.revenue_pln > limit else ""


def former_registrations(seller: Seller, before: Seller) -> list[str]:
    """The former VAT registrations to store with a seller being saved, `before` being the seller as stored:
    each day one took effect that has since been taken off or moved later, in order. Whether one was used is
    asked again when it matters (`_exempt_again_from`), as an invoice may be corrected since.

    A stored day after the one now entered goes where nothing was done from it: it was a mistake, and would
    be held to what the registration from the day now entered does. One that was used stays, as the day now
    entered may be the mistake."""
    left, now = before.vat_registered_from, seller.vat_registered_from
    days = {started for started, end in _former(before) if now is None or started <= now or _used(before, started, end)}
    if left is not None and (now is None or now > left):
        days.add(left)

    return [day.isoformat() for day in sorted(days)]


def _former(seller: Seller) -> list[tuple[datetime.date, datetime.date]]:
    """The seller's former registrations, latest first: the day each took effect, and the day the next one
    did, the seller's own included."""
    periods = []
    own = seller.vat_registered_from or datetime.date.max
    after = datetime.date.max
    for started in map(datetime.date.fromisoformat, reversed(seller.former_vat_registrations)):
        # The seller's own is not the next one where it starts earlier.
        periods.append((started, min(after, own) if own > started else after))
        after = started

    return periods


def _exempt_again_from(seller: Seller, day: datetime.date) -> datetime.date | None:
    """The first day the seller can be exempt again, where a sale on `day` comes too early for it: a full
    year after the year the exemption was lost or given up in (art. 113 ust. 11)."""
    for started, end in _former(seller):
        # Asked first, as the year after next of a far day entered by mistake can be past the last one.
        if started > day:
            continue
        again = datetime.date(started.year + 2, 1, 1)
        if day < again and _used(seller, started, end):
            return again

    return None


def _used(seller: Seller, registered: datetime.date, end: datetime.date) -> bool:
    """Whether a registration for VAT from the day `registered` until the day `end` was used here: a JPK_V7M
    was sent or filed for one of its months, or an invoice with VAT stands. One entered by mistake and put
    right has neither. The month the day `end` is in is not one of them, as the registration that starts
    that day owes its JPK_V7M too."""
    first, last = registered.replace(day=1), end.replace(day=1)
    sent = seller.vat_returns.filter(state__in=(VatReturn.State.SENDING, VatReturn.State.FILED))
    if any(first <= datetime.date(year, month, 1) < last for year, month in sent.values_list("year", "month")):
        return True

    charged = Invoice.objects.filter(
        seller=seller,
        corrects__isnull=True,
        vat_treatment=VatTreatment.STANDARD,
        state__in=Invoice.SENT_STATES,
        period_end__gte=registered,
        period_end__lt=end,
    )

    return any(invoice.total_after_corrections for invoice in charged.defer(*DOCUMENTS))


def _in_proportion(full: decimal.Decimal, started: datetime.date | None, of: int) -> decimal.Decimal:
    """The limit in the year `of`: in proportion to the days from the start, where the business started
    during it (art. 113 ust. 9)."""
    if started is None or started.year != of:
        return full

    last = datetime.date(of, 12, 31)
    days = (last - started).days + 1

    return (full * days / last.timetuple().tm_yday).quantize(GROSZ, rounding=decimal.ROUND_DOWN)


def _sold(seller: Seller, of: int, without: Invoice | None) -> decimal.Decimal:
    """The year's invoices to buyers in Poland and their corrections, those being sent included, and the
    documents in the register whose buyer is there. The sales since the seller was registered for VAT are left
    out, as taxed, and so are those with VAT after the sale of the invoice left out, which was exempt before
    they were made."""
    # A correction may count in another year than its period's (`Invoice.revenue_date`).
    invoices = (
        Invoice.objects.filter(
            Q(period_end__year=of) | Q(corrects__isnull=False),
            seller=seller,
            vat_treatment__in=(VatTreatment.EXEMPT, VatTreatment.STANDARD),
            state__in=(*Invoice.ISSUED_STATES, Invoice.State.SENDING),
        )
        .select_related("corrects")
        .defer(*DOCUMENTS, *(f"corrects__{field}" for field in DOCUMENTS))
    )
    # The first day whose sales with VAT don't count. A correction goes with its sale, whenever it was issued.
    taxed_from = seller.vat_registered_from or datetime.date.max
    if without is not None:
        taxed_from = min(taxed_from, without.period_end + datetime.timedelta(days=1))
    amounts = [
        invoice.revenue_pln or decimal.Decimal(0)
        for invoice in invoices
        if invoice.revenue_date.year == of
        and invoice != without
        and (invoice.vat_treatment == VatTreatment.EXEMPT or invoice.period_end < taxed_from)
    ]

    if seller.keeps_taxes:
        documents = seller.register_entries.filter(
            kind=RegisterEntry.Kind.DOCUMENT, buyer_country=POLAND, revenue_date__year=of
        )
        if seller.vat_registered_from is not None:
            documents = documents.filter(revenue_date__lt=seller.vat_registered_from)
        amounts += documents.values_list("amount", flat=True)

    return sum(amounts, decimal.Decimal(0))
