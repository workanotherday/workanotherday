"""The ewidencja przychodów, and the figures a year's return is built from.

A ryczałt taxpayer keeps a revenue register rather than a KPiR, and from 1 January 2027 (2026 for
an active VAT payer) it has to be kept in software able to produce JPK_EWP XML. This is that
register: one entry per thing that gave rise to revenue, in the order the revenue arose.

Two kinds of entry arise here, and only one of them is an invoice. A third is kept here without
arising here: the entries of a taxpayer who joined mid-year, carried over from the register kept
elsewhere before the first month in Work Another Day (`RegisterEntry`), each as it was entered
there, with the difference on the receivable of one imported from KSeF in another currency
worked out here once its payment is recorded. Art. 6 ust. 1c of the
ryczałt act applies art. 24c PIT, which makes the difference on the receivable, ust. 2 pkt 1,
revenue in its own right. It is between what an invoice was booked at and what it was worth when
the money landed, is entered on the day of payment, and carries the rate of the invoice it came
from, the rate following the activity rather than the difference.

A correction invoice is an invoice for this purpose, entered for the difference it made. Which
month it is entered in is art. 14 ust. 1m PIT, which asks what caused it: a correction of a
mistake goes into the month the corrected invoice's revenue arose in, reopening a month already
paid and possibly already filed, and one caused by something that happened after the invoice
goes into the month the korekta was issued in. The correction is asked which it is when it is
drawn up, that being the only thing that can tell them apart.
"""

from __future__ import annotations

import collections
import dataclasses
import decimal
import enum
import re
from typing import TYPE_CHECKING

from django.db.models import Q

from wad.countries import EU_COUNTRY_CODES, bare_vat_number, vat_number_refusal
from wad.models import POLAND, Invoice, RegisterEntry, Seller
from wad.nip import valid_nip

if TYPE_CHECKING:
    import datetime
    import uuid
    from collections.abc import Iterable

# Art. 63 § 1 Ordynacji podatkowej rounds tax to whole złote, halves upward.
ZLOTY = decimal.Decimal(1)
GROSZ = decimal.Decimal("0.01")
PERCENT = decimal.Decimal(100)


def whole_zlote(amount: decimal.Decimal) -> decimal.Decimal:
    """Art. 63 § 1 Ordynacji podatkowej: końcówki under 50 groszy dropped, 50 and over raised.

    It rounds both of the figures a return states - the podstawa opodatkowania and the kwota
    podatku - and it does so for every period one is computed for, so a month's base and a
    year's alike go through here rather than through a copy of the rule.
    """
    return amount.quantize(ZLOTY, rounding=decimal.ROUND_HALF_UP)


# What K_10 says on an entry that is a difference rather than a document. Polish, because the
# register is read by whoever reads the file.
EXCHANGE_DIFFERENCE_NOTE = "Różnica kursowa od należności"

# And on a correction, which has a document of its own: what it names first is the invoice the
# entry restates, so the two rows can be read together, and then the services as it restates them.
CORRECTION_NOTE = "Korekta faktury {number}: {services}"

# The longest K_10 the schema takes: TZnakowyJPK is a token of at most 256 characters. A note cut
# to fit ends in the marker, so that a reader can see the record goes on past it.
NOTE_LENGTH = 256
CUT_MARKER = "..."


class EntryKind(enum.StrEnum):
    """What gave rise to an entry, set by whatever builds it rather than read off its note."""

    INVOICE = "invoice"
    CORRECTION = "correction"
    # On the receivable, when the money landed.
    DIFFERENCE = "difference"
    # A document entered in the register kept elsewhere before the first month in Work Another
    # Day. An FX difference carried over that way is a DIFFERENCE.
    EARLIER = "earlier"


@dataclasses.dataclass(frozen=True)
class Entry:
    """One line of the register, which becomes one EWPWiersz.

    `document` is what the entry is based on, an invoice number: a difference has no document of
    its own, and naming the invoice it arose on is what identifies it. `position` is assigned when
    the year is ordered, not by the source.
    An entry has one of two ids: `invoice_id` is the invoice issued here it is based on, and
    `entry_id` the `RegisterEntry` an entry carried over from elsewhere is, which is where it is
    changed.
    """

    position: int
    entered_on: datetime.date
    revenue_date: datetime.date
    document: str
    amount: decimal.Decimal
    rate: decimal.Decimal
    kind: EntryKind
    ksef_number: str = ""
    counterparty_country: str = ""
    counterparty_tax_id: str = ""
    note: str = ""
    invoice_id: uuid.UUID | None = None
    entry_id: uuid.UUID | None = None


@dataclasses.dataclass(frozen=True)
class Year:
    """A year of the register, and everything the annual return needs from it."""

    seller: Seller
    year: int
    entries: tuple[Entry, ...]
    social_paid: decimal.Decimal
    health_paid: decimal.Decimal

    @property
    def revenue(self) -> decimal.Decimal:
        """Total revenue for the year, exchange differences included.

        This is `SumaPrzychodow`, and it can come out negative: a year whose differences
        outweigh its invoices is arithmetically possible even if it would be a strange year.
        """
        return sum((entry.amount for entry in self.entries), decimal.Decimal(0))

    @property
    def rates(self) -> tuple[decimal.Decimal, ...]:
        """Every rate the year's revenue was taxed at. A correction that moves no amount has none to
        tax, so its rate, the corrected invoice's, does not count.

        PIT-28 splits revenue by rate, so a year is only a single figure when it holds a
        single rate. Ordered highest first, as the return lists them.
        """
        return tuple(sorted({entry.rate for entry in self.entries if entry.amount}, reverse=True))

    def revenue_at(self, rate: decimal.Decimal) -> decimal.Decimal:
        """The year's revenue taxed at one rate."""
        return sum((entry.amount for entry in self.entries if entry.rate == rate), decimal.Decimal(0))

    @property
    def health_deduction(self) -> decimal.Decimal:
        """What art. 11 ust. 1a takes off revenue: half the health contribution paid.

        Halved and rounded here rather than where the year is totalled, so what the page
        subtracts is the figure the subtraction actually used.
        """
        return (self.health_paid / 2).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)

    @property
    def deductions(self) -> decimal.Decimal:
        """What comes off revenue before the rate is applied.

        Art. 11 ust. 1 allows social contributions paid, and art. 11 ust. 1a half of the
        health contribution paid. Both work on a cash basis, so what counts is what was paid
        during the year rather than what the year eventually settles at - the May true-up
        belongs to the following year's computation.
        """
        return self.social_paid + self.health_deduction

    @property
    def taxable(self) -> decimal.Decimal:
        """Revenue less deductions, never below nothing.

        Deductions larger than revenue do not make a loss: ryczałt is a tax on revenue and
        there is no such thing to carry anywhere.
        """
        return max(self.revenue - self.deductions, decimal.Decimal(0))

    @property
    def base(self) -> decimal.Decimal:
        """The podstawa the rate is applied to: revenue less deductions, to whole złote.

        Art. 63 § 1 Ordynacji podatkowej rounds the base as well as the tax, halves upward, so
        this rather than `taxable` is the figure PIT-28 carries and the one the rate touches.
        """
        return whole_zlote(self.taxable)

    @property
    def tax(self) -> decimal.Decimal | None:
        """The ryczałt due on the year, or nothing where no single figure can state it.

        Art. 63 § 1 Ordynacji podatkowej rounds the base as well as the tax to whole złote,
        halves upward, so the base is rounded before the rate touches it.

        Most years hold one rate. A year with
        several would need the base apportioned between them under art. 11 ust. 3, and
        nothing here does that, so no figure is stated rather than a wrong one.

        A year holding none states nothing owed rather than nothing at all: it billed nothing,
        and any rate on nothing comes to nothing.

        The rate's share of the base is stated in grosze first, as PIT-28 states it (part L), and
        only then rounded to the tax: at 5.5% or 8.5% a base can come to half a grosz, and rounded
        straight to złote it would land a złoty away from the return's.
        """
        if len(self.rates) > 1:
            return None

        if not self.rates:
            return decimal.Decimal(0)

        return whole_zlote((self.base * self.rates[0] / PERCENT).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP))


def register(seller: Seller, year: int) -> Year:
    """Build a seller's register for one year.

    Only issued invoices are entered, beside the entries carried over from elsewhere. A draft
    is a document nobody holds and a rejected one was never issued at all, so neither is revenue
    yet - whereas art. 14 ust. 1e makes an issued invoice revenue whether or not it has been
    paid.

    Ordered by the day the revenue arose, and numbered afterwards, because Lp. has to run
    with the register rather than with whatever order the rows came out of the database in.
    The sort is stable, so entries of one invoice falling on one day keep the order they are
    built in: the invoice, then its difference on payment.
    """
    invoices = list(
        Invoice.objects.filter(
            seller=seller,
            state__in=Invoice.ISSUED_STATES,
            ryczalt_rate__isnull=False,
        )
        .prefetch_related("lines")
        .order_by("period_end", "number")
    )

    unnumbered = sorted(
        [
            *_invoice_entries(invoices, year),
            *_difference_entries(invoices, year),
            *_carried_entries(seller, year),
            *_carried_difference_entries(seller, year),
        ],
        key=lambda entry: (entry.revenue_date, entry.document),
    )
    entries = tuple(dataclasses.replace(entry, position=position) for position, entry in enumerate(unnumbered, start=1))

    payments = seller.contribution_payments.filter(paid_on__year=year)

    return Year(
        seller=seller,
        year=year,
        entries=entries,
        social_paid=sum((payment.social for payment in payments), decimal.Decimal(0)),
        health_paid=sum((payment.health for payment in payments), decimal.Decimal(0)),
    )


def _invoice_entries(invoices: Iterable[Invoice], year: int) -> list[Entry]:
    """One entry per invoice whose revenue arose in the year.

    An invoice whose PLN figure was never established is left out rather than entered at
    nothing, because a register that quietly reads zero is worse than one that is visibly
    short a row. The page that shows the register reports them.

    A correction is one of these entries rather than a kind of its own. Its own figure is the
    difference it made, its date is whichever art. 14 ust. 1m gives it, and it is a document
    with a number - so what distinguishes it in the register is a note naming the invoice it
    restates.

    Every invoice, a correction included, notes the services it bills, as its lines name them.
    A correction's lines are the services as it restates them, which may name one the invoice
    did not. That makes the register the record art. 109 ust. 3a of the VAT act asks of a
    taxpayer supplying services whose place of supply is outside Poland: the name of the
    service, its value, and the date, which for a service settled in periods is the period's
    last day, the same as the revenue's.
    """
    return [
        Entry(
            position=0,
            entered_on=invoice.issue_date,
            revenue_date=invoice.revenue_date,
            document=invoice.number,
            amount=invoice.revenue_pln,
            rate=invoice.ryczalt_rate,  # ty: ignore[invalid-argument-type]
            kind=EntryKind.CORRECTION if invoice.is_correction else EntryKind.INVOICE,
            ksef_number=invoice.ksef_number,
            counterparty_country=invoice.buyer_country,
            counterparty_tax_id=_tax_id(invoice.buyer_country, invoice.buyer_tax_id),
            note=_note(invoice),
            invoice_id=invoice.pk,
        )
        for invoice in invoices
        if invoice.revenue_date.year == year and invoice.revenue_pln is not None
    ]


def _tax_id(country: str, number: str) -> str:
    """The counterparty's tax number as K_7 states it, K_6 giving the country that issued it.

    A member state's VAT number, a NIP among them, is stated without its prefix, as FA(3) states
    it and the entries brought over from KSeF carry it: the number is taken typed either way, and
    one buyer would otherwise have two identifiers in one file. A number is taken for one only
    where it has that state's structure. Anything else, another country's number or a member
    state's other tax identifier, is stated as it was entered.
    """
    if country == POLAND:
        bare = bare_vat_number(country, number)
        return bare if valid_nip(bare) else number

    if country in EU_COUNTRY_CODES and not vat_number_refusal(country, number):
        return bare_vat_number(country, number).upper()

    return number


def _note(invoice: Invoice) -> str:
    """What K_10 says on an invoice's entry, cut to what it takes.

    The services are named once each, in the order of the lines: two lines billing one service
    at two rates would otherwise spend the room on saying it twice.
    """
    services = "; ".join(dict.fromkeys(line.description for line in invoice.lines.all()))
    note = (
        CORRECTION_NOTE.format(number=invoice.original.number, services=services) if invoice.is_correction else services
    )

    return cut(note)


def cut(note: str) -> str:
    """A note cut to what K_10 takes, marked where it was cut."""
    if len(note) <= NOTE_LENGTH:
        return note

    return note[: NOTE_LENGTH - len(CUT_MARKER)].rstrip() + CUT_MARKER


def _difference_entries(invoices: Iterable[Invoice], year: int) -> list[Entry]:
    """One entry per exchange difference realised in the year.

    Dated the day the money landed, which is when the difference arises, and carrying the
    rate of the invoice it came from because the rate follows the activity rather than the
    difference. A difference of nothing is not entered: there is nothing to record.
    """
    return [
        Entry(
            position=0,
            entered_on=invoice.paid_on,
            revenue_date=invoice.paid_on,
            document=invoice.number,
            amount=invoice.exchange_difference,
            rate=invoice.ryczalt_rate,  # ty: ignore[invalid-argument-type]
            kind=EntryKind.DIFFERENCE,
            note=EXCHANGE_DIFFERENCE_NOTE,
            invoice_id=invoice.pk,
        )
        for invoice in invoices
        if invoice.paid_on is not None
        and invoice.paid_on.year == year
        and invoice.exchange_difference not in (None, decimal.Decimal(0))
    ]


def _carried_entries(seller: Seller, year: int) -> list[Entry]:
    """The entries of the year carried over from the register kept elsewhere, as they were entered
    there: nothing is converted or worked out, the amount being in PLN already."""
    return [
        Entry(
            position=0,
            entered_on=entry.entered_on,
            revenue_date=entry.revenue_date,
            document=entry.document,
            amount=entry.amount,
            rate=entry.rate,
            kind=EntryKind.DIFFERENCE if entry.kind == RegisterEntry.Kind.DIFFERENCE else EntryKind.EARLIER,
            ksef_number=entry.ksef_number,
            counterparty_country=entry.buyer_country,
            counterparty_tax_id=_tax_id(entry.buyer_country, entry.buyer_tax_id),
            # A difference typed in with no note is noted as the register's own are.
            note=entry.note or (EXCHANGE_DIFFERENCE_NOTE if entry.kind == RegisterEntry.Kind.DIFFERENCE else ""),
            entry_id=entry.pk,
        )
        for entry in seller.register_entries.filter(revenue_date__year=year)
    ]


def _carried_difference_entries(seller: Seller, year: int) -> list[Entry]:
    """One entry per exchange difference realised in the year on an entry in another currency,
    worked out from the payment recorded on it as an invoice issued here
    has its own (`_difference_entries`), and linking to the entry where the payment is changed."""
    return [
        Entry(
            position=0,
            entered_on=entry.paid_on,  # ty: ignore[invalid-argument-type]
            revenue_date=entry.paid_on,  # ty: ignore[invalid-argument-type]
            document=entry.document,
            amount=entry.exchange_difference,
            rate=entry.rate,
            kind=EntryKind.DIFFERENCE,
            note=EXCHANGE_DIFFERENCE_NOTE,
            entry_id=entry.pk,
        )
        for entry in seller.register_entries.filter(paid_on__year=year)
        if entry.exchange_difference not in (None, decimal.Decimal(0))
    ]


@dataclasses.dataclass(frozen=True)
class CountedTwice:
    """An entry of a month that may be the revenue of other entries of it: their total, or the same
    invoice under another number."""

    # The entry, the first of its rows where its document has one at each rate, and what they come to.
    entry: Entry
    amount: decimal.Decimal
    # The documents it may count again, and what they come to.
    others: tuple[str, ...]
    others_amount: decimal.Decimal


# How near two amounts are to count as the same revenue, as a share of the greater: one may have been
# converted to PLN at another day's rate than the other.
CLOSE = decimal.Decimal("0.01")

# The most documents a month may hold to be looked through (`counted_twice`): each is compared with
# every other, and a year may hold thousands (`entries.MOST_ENTRIES`).
MOST_COMPARED = 100

DIGITS = re.compile(r"\d+")


def counted_twice(entries: Iterable[Entry]) -> tuple[CountedTwice, ...]:
    """The entries that may count a month's revenue a second time, such as a month's total typed in
    beside the invoices KSeF holds for it, in the order of the register.

    One is an entry carried over with no KSeF number, which comes to the same as all the month's
    other documents together, or as one of them. A KSeF number makes it an invoice of its own, and
    so does a number of the same series as one of the others: FV/2/2026 beside FV/1/2026 is a second
    invoice, whatever its amount. Two invoices of the same amount to buyers of different tax numbers
    are two as well. So an ordinary month of several invoices raises nothing, and a total with some
    of its invoices missing is not found, nor anything in a month of over `MOST_COMPARED` documents.
    """
    months: dict[tuple[int, int], dict[str, list[Entry]]] = collections.defaultdict(dict)
    for entry in entries:
        if entry.kind is not EntryKind.DIFFERENCE:
            month = months[entry.revenue_date.year, entry.revenue_date.month]
            month.setdefault(entry.document, []).append(entry)

    found = []
    for documents in months.values():
        if len(documents) > MOST_COMPARED:
            continue

        amounts = {document: _total(rows) for document, rows in documents.items()}
        paired: set[str] = set()
        for document, rows in documents.items():
            if document in paired or any(row.ksef_number or row.entry_id is None for row in rows):
                continue

            others = tuple(other for other in documents if other != document)
            for matched in (others, *((other,) for other in others)):
                together = sum((amounts[other] for other in matched), decimal.Decimal(0))
                if not matched or not _close(amounts[document], together):
                    continue
                if any(_one_series(document, other) for other in matched):
                    continue
                if len(matched) == 1 and _other_buyer(rows[0], documents[matched[0]][0]):
                    continue

                found.append(CountedTwice(rows[0], amounts[document], matched, together))
                # Two typed in, neither with a KSeF number, are said once.
                paired.update(matched if len(matched) == 1 else ())
                break

    return tuple(found)


def _total(rows: Iterable[Entry]) -> decimal.Decimal:
    return sum((row.amount for row in rows), decimal.Decimal(0))


def _close(amount: decimal.Decimal, other: decimal.Decimal) -> bool:
    """Whether two amounts may be the same revenue, one of them converted at another day's rate."""
    return bool(amount) and abs(amount - other) <= max(abs(amount), abs(other)) * CLOSE


def _one_series(document: str, other: str) -> bool:
    """Whether two numbers are of different invoices of one series, written alike but for their
    figures. FV/3/2026 and FV/03/2026 are the same number."""
    written = [DIGITS.sub("#", "".join(each.casefold().split())) for each in (document, other)]
    figures = [[int(figure) for figure in DIGITS.findall(each)] for each in (document, other)]

    return written[0] == written[1] and figures[0] != figures[1]


def _other_buyer(entry: Entry, other: Entry) -> bool:
    """Whether two entries name buyers of different tax numbers."""
    numbers = {entry.counterparty_tax_id, other.counterparty_tax_id}

    return "" not in numbers and len(numbers) > 1


def incomplete(seller: Seller) -> list[Invoice]:
    """Every issued invoice of this taxpayer the register is short a row for, whatever its year.

    Not per year, because a year whose invoices all lack a rate is a year the register does not
    know about at all: `years` reads the years off the rates. Anything that fills these in has to
    be able to find them before there is a year to look under.
    """
    # Only those without a rate or a PLN figure can be short a row (`gaps`).
    issued = (
        Invoice.objects.filter(seller=seller, state__in=Invoice.ISSUED_STATES)
        .filter(
            Q(ryczalt_rate__isnull=True)
            | Q(revenue_pln__isnull=True)
            | Q(paid_on__isnull=False, payment_pln__isnull=True)
        )
        .select_related("contract__seller")
    )

    return [invoice for invoice in issued.order_by("period_end", "number") if gaps(invoice)]


def unconverted(invoices: Iterable[Invoice], year: int) -> list[Invoice]:
    """The ones of those one year's register is still short a row for (`gaps`).

    Each is named rather than counted, because the register is only complete once every one of
    them has been dealt with.

    Reads the rows it is handed rather than fetching its own, so a page that has just filled
    what it could asks what is left of the invoices it filled. Whether one is still short is
    asked again for that reason.
    """
    return [invoice for invoice in invoices if any(day.year == year for day in gaps(invoice))]


def gaps(invoice: Invoice) -> tuple[datetime.date, ...]:
    """The days the register is short a row on for this invoice, where opening it would fill it in.

    On its revenue date, two ways. An invoice stating no rate at all was stored before its contract
    said anything about ryczałt, and belongs in the register only once the contract can supply
    one; without that it is not ryczałt revenue and there is nothing missing. An invoice with a
    rate but no PLN figure is one NBP could not be reached for.

    On the day it was paid, whose exchange difference cannot be stated while NBP could not be
    reached for the payment, nor while the revenue it is measured against is missing, a
    correction's included.
    """
    if invoice.ryczalt_rate is None and invoice.contract.taxed_at is None:
        return ()

    unbooked = invoice.ryczalt_rate is None or invoice.revenue_pln is None
    # A payment is recorded on the invoice at the head of the chain.
    paid_on = invoice.original.paid_on
    undetermined = unbooked or (not invoice.is_correction and invoice.payment_pln is None)

    days = [invoice.revenue_date] if unbooked else []
    if paid_on is not None and undetermined:
        days.append(paid_on)

    return tuple(days)


def years(seller: Seller) -> list[int]:
    """The years this seller has revenue in, most recent first.

    A year earns its place two ways: an invoice whose revenue arose in it, or a difference on
    the receivable realised in it, one still to be worked out (`gaps`) included. Neither implies
    the other - the last invoice of an engagement, paid after New Year, puts revenue into a year no
    invoice period touches, and that year still owes a register and a file. An entry carried over
    from elsewhere puts its own year in, and the year it was paid in where its difference is worked
    out here.
    """
    invoices = Invoice.objects.filter(
        seller=seller,
        state__in=Invoice.ISSUED_STATES,
        ryczalt_rate__isnull=False,
    )

    found: set[int] = set()
    for invoice in invoices:
        found.add(invoice.revenue_date.year)
        if invoice.paid_on is not None and invoice.exchange_difference != 0:
            found.add(invoice.paid_on.year)

    found.update(date.year for date in seller.register_entries.values_list("revenue_date", flat=True))
    paid = seller.register_entries.filter(paid_on__isnull=False)
    found.update(entry.paid_on.year for entry in paid if entry.exchange_difference not in (None, decimal.Decimal(0)))  # ty: ignore[missing-union-attribute]

    return sorted(found, reverse=True)
