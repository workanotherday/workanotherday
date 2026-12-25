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
the money landed, is entered on the day of payment, or on the revenue date of an invoice paid before
it (`Invoice.difference_date`), and carries the rate of the invoice it came
from, the rate following the activity rather than the difference.

A correction invoice is an invoice for this purpose, entered for the difference it made. Which
month it is entered in is art. 14 ust. 1m PIT, which asks what caused it: a correction of a
mistake goes into the month the corrected invoice's revenue arose in, reopening a month already
paid and possibly already filed, and one caused by something that happened after the invoice
goes into the month the korekta was issued in. The correction is asked which it is when it is
drawn up, that being the only thing that can tell them apart.
"""

from __future__ import annotations

import bisect
import collections
import dataclasses
import decimal
import enum
import itertools
import re
from typing import TYPE_CHECKING

from django.db.models import Q

from wad import contributions
from wad.countries import EU_COUNTRY_CODES, bare_vat_number, vat_number_refusal
from wad.models import POLAND, RISING_RATE, Invoice, RegisterEntry, Seller
from wad.nip import valid_nip

if TYPE_CHECKING:
    import datetime
    import uuid
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from wad.models import Contract

# Art. 63 § 1 Ordynacji podatkowej rounds tax to whole złote, halves upward.
ZLOTY = decimal.Decimal(1)
GROSZ = decimal.Decimal("0.01")
PERCENT = decimal.Decimal(100)
ZERO = decimal.Decimal(0)

# What the services of art. 12 ust. 1 pkt 4 of the ryczałt act earn in a year at 8.5%, and the rate
# of the part over it. One limit covers all of that point's services together. Private rental has a
# limit of its own (ust. 14), and is not business revenue, which is all the register holds.
RISING_LIMIT = decimal.Decimal(100_000)
RATE_OVER_LIMIT = decimal.Decimal("12.50")


def whole_zlote(amount: decimal.Decimal) -> decimal.Decimal:
    """Art. 63 § 1 Ordynacji podatkowej: końcówki under 50 groszy dropped, 50 and over raised.

    It rounds both of the figures a return states - the podstawa opodatkowania and the kwota
    podatku - and it does so for every period one is computed for, so a month's base and a
    year's alike go through here rather than through a copy of the rule.
    """
    return amount.quantize(ZLOTY, rounding=decimal.ROUND_HALF_UP)


def whole_grosze(value: decimal.Decimal) -> decimal.Decimal:
    """To two decimal places, halves upward."""
    return value.quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def apportioned(total: decimal.Decimal, weights: Sequence[decimal.Decimal]) -> list[decimal.Decimal]:
    """A total of whole grosze split in proportion to the weights, to the grosz.

    The parts come to the total: the grosze rounding down leaves go one each to the parts that lost
    the most by it. Nothing is split where the weights come to nothing.
    """
    whole = sum(weights, ZERO)
    if not whole:
        return [ZERO for _ in weights]

    exact = [total * weight / whole for weight in weights]
    parts = [part.quantize(GROSZ, rounding=decimal.ROUND_DOWN) for part in exact]
    left = int((total - sum(parts, ZERO)) / GROSZ)
    for index in sorted(range(len(parts)), key=lambda index: parts[index] - exact[index])[:left]:
        parts[index] += GROSZ

    return parts


@dataclasses.dataclass(frozen=True)
class RateShare:
    """What a year or a month taxes at one rate it has revenue at: that revenue, and its part of the
    deductions."""

    rate: decimal.Decimal
    revenue: decimal.Decimal
    deducted: decimal.Decimal

    @property
    def taxable(self) -> decimal.Decimal:
        return self.revenue - self.deducted

    @property
    def base(self) -> decimal.Decimal:
        """The podstawa at this rate, rounded on its own as part K of PIT-28 rounds it."""
        return whole_zlote(self.taxable)

    @property
    def ryczalt(self) -> decimal.Decimal:
        """The rate applied to the base, before any rounding."""
        return self.base * self.rate / PERCENT


@dataclasses.dataclass(frozen=True)
class YearShare(RateShare):
    """A year's `RateShare`, with what the PIT-28 states of it besides: the rate's share of the year's
    revenue in percent, and how much of the deduction is the social contributions'."""

    percent: decimal.Decimal
    social: decimal.Decimal

    @property
    def health(self) -> decimal.Decimal:
        """The rest of the deduction, half the health contribution's part."""
        return self.deducted - self.social


def month_by_rate(
    revenue: Mapping[decimal.Decimal, decimal.Decimal], deducted: decimal.Decimal
) -> tuple[RateShare, ...]:
    """A month's revenue at each rate that has any, with its part of what the month deducts, which is
    no more than the revenue.

    Split by the month's own revenue: art. 21 ust. 1 of the ryczałt act taxes each month by itself,
    and a rate that earned nothing in it has nothing to deduct from. The PIT-28 then splits the
    year's deductions by the year's revenue (art. 11 ust. 3).
    """
    parts = apportioned(deducted, list(revenue.values()))

    return tuple(
        RateShare(rate=rate, revenue=amount, deducted=part)
        for (rate, amount), part in zip(revenue.items(), parts, strict=True)
        if amount
    )


def month_tax(shares: Iterable[RateShare]) -> decimal.Decimal:
    """The ryczałt of a month, rounded once for all its rates."""
    return whole_zlote(sum((share.ryczalt for share in shares), ZERO))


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
    the year is ordered, not by the source (`_numbered`).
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
    # Whether the services are of art. 12 ust. 1 pkt 4, whose rate rises over `RISING_LIMIT`.
    rate_rises: bool = False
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
    def rate_below_nothing(self) -> decimal.Decimal | None:
        """A rate the year's revenue is below nothing at, which the PIT-28 can't state, or nothing
        where there is none. A year below nothing in all has one."""
        return next((rate for rate in self.rates if self.revenue_at(rate) < 0), None)

    @property
    def by_rate(self) -> tuple[YearShare, ...]:
        """The year's revenue at each rate, and its part of the deductions (art. 11 ust. 3), worked out
        as PIT-28 does: each rate's share of the revenue in percent to two places (part D), and the
        social contributions (F.1), then half the health contribution (F.2), times that share,
        neither more than the rate's revenue leaves.

        The shares are rounded one by one, so they can come to 99.99% or 100.01%, and the parts to
        slightly less or more than was paid. The form asks for no adjustment, and the Ministry's own
        interactive PIT-28(27) makes none: it puts 33.33% over a 33.34% it is given
        (e-formularze.mf.gov.pl, 23 December 2026).

        For F.1 the form names part D's rounded share. For F.2 it names the rate's revenue over the
        year's, which could be read as unrounded, but the interactive form takes the rounded share
        there too. So does this, to come to the figures the Ministry's form does.

        A rate whose corrections outweigh its invoices has no revenue to tax or to deduct from, and
        takes nothing off the others.
        """
        earning = {rate: amount for rate in self.rates if (amount := self.revenue_at(rate)) > 0}
        revenue = sum(earning.values(), ZERO)
        social_paid = min(self.social_paid, revenue)

        shares = []
        for rate, earned in earning.items():
            percent = whole_grosze(earned * PERCENT / revenue)
            social = min(whole_grosze(social_paid * percent / PERCENT), earned)
            health = min(whole_grosze(self.health_deduction * percent / PERCENT), earned - social)
            shares.append(
                YearShare(rate=rate, revenue=earned, deducted=social + health, percent=percent, social=social)
            )

        return tuple(shares)

    @property
    def health_deduction(self) -> decimal.Decimal:
        """What art. 11 ust. 1a takes off revenue: half the health contribution paid.

        Halved and rounded here rather than where the year is totalled, so what the page
        subtracts is the figure the subtraction actually used.
        """
        return whole_grosze(self.health_paid / 2)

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
        return sum((share.taxable for share in self.by_rate), ZERO)

    @property
    def base(self) -> decimal.Decimal:
        """The podstawa the rates are applied to: revenue less deductions, each rate's to whole złote.

        Art. 63 § 1 Ordynacji podatkowej rounds the base as well as the tax, halves upward, so
        this rather than `taxable` is the figure PIT-28 carries and the one the rate touches.
        """
        return sum((share.base for share in self.by_rate), ZERO)

    @property
    def tax(self) -> decimal.Decimal:
        """The ryczałt due on the year.

        Each rate's ryczałt is stated in grosze first, as PIT-28 states it (part L), and only their
        sum rounded to the tax: at 5.5% or 8.5% a base can come to half a grosz, and rounded
        straight to złote it would land a złoty away from the return's.
        """
        ryczalt = (whole_grosze(share.ryczalt) for share in self.by_rate)

        return whole_zlote(sum(ryczalt, ZERO))


def over_limit(entries: Iterable[Entry]) -> list[Entry]:
    """The year's entries, in the order the revenue arose, with what the services of art. 12 ust. 1
    pkt 4 earned over `RISING_LIMIT` at 12.5%.

    The entry that crosses the limit becomes two, since a row of the register holds one rate. The
    limit is on the year's revenue before deductions, so a correction takes off the part over it
    first. That part includes what the register kept elsewhere entered at 12.5% itself, which leaves
    the room under the limit to the entries it holds at 8.5%.
    """
    found = []
    earned_under = earned_over = ZERO
    for entry in entries:
        if entry.rate == RATE_OVER_LIMIT:
            earned_over += entry.amount
        if not entry.rate_rises or not entry.amount:
            found.append(entry)
            continue

        if entry.amount > 0:
            over = max(entry.amount - (RISING_LIMIT - earned_under), ZERO)
        else:
            over = max(entry.amount, -max(earned_over, ZERO))
        under = entry.amount - over
        earned_under += under
        earned_over += over
        if under:
            found.append(dataclasses.replace(entry, amount=under))
        if over:
            found.append(dataclasses.replace(entry, amount=over, rate=RATE_OVER_LIMIT))

    return found


def _numbered(entries: Iterable[Entry]) -> Iterator[Entry]:
    """The year's entries with their Lp. (`Entry.position`).

    An invoice at several rates is one entry of the register, whose rows, one per rate, repeat its
    Lp. with everything else but the amount and the rate: the Ministry's answer 144,
    https://podatki.gov.pl/podatki-firmowe/jednolity-plik-kontrolny/jpk_pd/pytania-i-odpowiedzi-jpk_pd.
    So one split at `RISING_LIMIT`, here or by the tool used before, or typed in at two rates.
    """
    position = 0
    before = None
    rates: set[decimal.Decimal] = set()
    for entry in entries:
        repeated = (
            entry.kind,
            entry.entered_on,
            entry.revenue_date,
            entry.document,
            entry.ksef_number,
            entry.counterparty_country,
            entry.counterparty_tax_id,
            entry.note,
        )
        if repeated != before or entry.rate in rates:
            position += 1
            rates = set()
        before = repeated
        rates.add(entry.rate)
        yield dataclasses.replace(entry, position=position)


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
    entries = tuple(_numbered(over_limit(unnumbered)))

    payments = list(seller.contribution_payments.filter(paid_on__year=year))
    credited = contributions.credited(seller, payments)

    return Year(
        seller=seller,
        year=year,
        entries=entries,
        social_paid=sum((payment.social - credited[payment.pk].social for payment in payments), decimal.Decimal(0)),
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
            rate_rises=invoice.rate_rises,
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

    Dated the day the difference arises (`Invoice.difference_date`), and carrying the rate of the
    invoice it came from because the rate follows the activity rather than the difference. A
    difference of nothing is not entered: there is nothing to record.
    """
    return [
        Entry(
            position=0,
            entered_on=invoice.difference_date,
            revenue_date=invoice.difference_date,
            document=invoice.number,
            amount=invoice.exchange_difference,
            rate=invoice.ryczalt_rate,  # ty: ignore[invalid-argument-type]
            rate_rises=invoice.rate_rises,
            kind=EntryKind.DIFFERENCE,
            note=EXCHANGE_DIFFERENCE_NOTE,
            invoice_id=invoice.pk,
        )
        for invoice in invoices
        if invoice.difference_date is not None
        and invoice.difference_date.year == year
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
            rate_rises=entry.rate_rises,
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
            entered_on=entry.difference_date,
            revenue_date=entry.difference_date,
            document=entry.document,
            amount=entry.exchange_difference,
            rate=entry.rate,
            rate_rises=entry.rate_rises,
            kind=EntryKind.DIFFERENCE,
            note=EXCHANGE_DIFFERENCE_NOTE,
            entry_id=entry.pk,
        )
        for entry in seller.register_entries.filter(
            Q(paid_on__year=year) | Q(revenue_date__year=year), paid_on__isnull=False
        )
        if entry.difference_date is not None
        and entry.difference_date.year == year
        and entry.exchange_difference not in (None, decimal.Decimal(0))
    ]


@dataclasses.dataclass(frozen=True)
class CountedTwice:
    """An entry of a month that may be the revenue of other entries of it: their total, or the same
    invoice under another number."""

    # The entry, the first of its rows where its document has one at each rate, and what they come to.
    entry: Entry
    amount: decimal.Decimal
    # What it may count again, each with what it comes to: a month's other documents together, or each
    # invoice by itself.
    others: tuple[tuple[tuple[str, ...], decimal.Decimal], ...]


# How near two amounts are to be the same revenue, as a share of the greater: one may have been converted
# to PLN at another day's rate than the other.
CLOSE = decimal.Decimal("0.01")

DIGITS = re.compile(r"\d+")

# How many documents of its number and amount an entry is compared with. Nobody writes a number in more
# ways, and comparing every entry with every other would take a month of thousands too long.
MOST_ALIKE = 20


def counted_twice(entries: Iterable[Entry]) -> tuple[CountedTwice, ...]:
    """The entries that may count a month's revenue a second time, such as a month's total typed in
    beside the invoices KSeF holds for it, month by month.

    One is an entry typed in or uploaded with no KSeF number, which would make it an invoice of its
    own, in one of two cases:

    - it comes to the same as another document of its month under the same number written another
      way, such as FV 3/2026 beside FV/03/2026;
    - it comes to the same as all the month's other documents together and is named as a total is,
      with no figure but the year, such as March 2026.

    Nobody can dismiss the notice, so nothing an ordinary month holds may raise it: two invoices of
    the same amount are two under two numbers, and so are those to different buyers. A total with
    some of its invoices missing or named 03/2026, which may be an invoice's number, is not found,
    nor is an invoice again under an unlike number.
    """
    months: dict[tuple[int, int], dict[Document, list[Entry]]] = collections.defaultdict(dict)
    for entry in entries:
        if entry.kind is not EntryKind.DIFFERENCE:
            month = months[entry.revenue_date.year, entry.revenue_date.month]
            month.setdefault((entry.document, entry.amount < 0), []).append(entry)

    return tuple(found for documents in months.values() for found in _counted_twice_in(documents))


# A document's number, and whether it lowers revenue: a correction may be entered under the number of
# the invoice it corrects, and is a document of its own.
type Document = tuple[str, bool]


def _counted_twice_in(documents: dict[Document, list[Entry]]) -> list[CountedTwice]:
    """`counted_twice` for one month's rows by their document."""
    amounts = {document: sum((row.amount for row in rows), decimal.Decimal(0)) for document, rows in documents.items()}
    again = _under_one_number(documents, amounts)

    found = []
    said: set[Document] = set()
    for document, rows in documents.items():
        if document in said or not _typed(rows):
            continue

        # With all that are again one of these, so that each is said once and none is left out.
        group = [document]
        said.add(document)
        for each in group:
            new = [other for other in again[each] if other not in said]
            said.update(new)
            group.extend(new)

        if len(group) > 1:
            others = tuple(((other[0],), amounts[other]) for other in group[1:])
            found.append(CountedTwice(rows[0], amounts[document], others))

    everything = sum(amounts.values(), decimal.Decimal(0))
    for document, rows in documents.items():
        entry, rest = rows[0], everything - amounts[document]
        letters, figures = _number(document[0])
        named_as_total = set(figures) <= {entry.revenue_date.year}
        if again[document] or not _typed(rows) or not named_as_total or not _close(amounts[document], rest):
            continue

        others = [other for other in documents if other != document]
        # One of the same letters is of its series: Consulting beside Consulting 2.
        if not any(letters == _number(other[0])[0] or _other_buyer(entry, documents[other][0]) for other in others):
            named = tuple(dict.fromkeys(number for number, _ in others))
            found.append(CountedTwice(entry, amounts[document], ((named, rest),)))
            break

    return found


def _under_one_number(
    documents: dict[Document, list[Entry]], amounts: dict[Document, decimal.Decimal]
) -> dict[Document, list[Document]]:
    """The documents each of a month's may be again: of its number, amount and buyer, one of the two
    typed in."""
    numbers = {document: _number(document[0]) for document in documents}
    # The documents of each number by their amounts: of its figures with its letters, and with any.
    numbered: dict[tuple[tuple[int, ...], str | None], list[Document]] = collections.defaultdict(list)
    for document in sorted(documents, key=amounts.__getitem__):
        letters, figures = numbers[document]
        numbered[figures, letters].append(document)
        numbered[figures, None].append(document)

    again = {}
    for document, rows in documents.items():
        letters, figures = numbers[document]
        # One written with no letters, 3/2026, is the same number as FV/3/2026 and A/3/2026 alike.
        series = (letters, "") if letters else (None,)
        near = [other for each in series for other in _near(numbered.get((figures, each), []), amounts, document)]
        again[document] = [
            other
            for other in near
            if other != document
            and (_typed(rows) or _typed(documents[other]))
            and not _other_buyer(rows[0], documents[other][0])
        ]

    return again


def _near(ordered: list[Document], amounts: dict[Document, decimal.Decimal], document: Document) -> Iterable[Document]:
    """The first `MOST_ALIKE` of the documents `ordered` by amount that are close to this one's."""
    amount = amounts[document]
    lowest = min(amount * (1 - CLOSE), amount / (1 - CLOSE))
    start = bisect.bisect_left(ordered, lowest, key=amounts.__getitem__)

    return itertools.takewhile(lambda other: _close(amount, amounts[other]), ordered[start : start + MOST_ALIKE])


def _typed(rows: list[Entry]) -> bool:
    """Whether a document was typed in or uploaded with no KSeF number, which would make it an
    invoice of its own."""
    return not any(row.ksef_number or row.entry_id is None for row in rows)


def _number(document: str) -> tuple[str, tuple[int, ...]]:
    """A document's letters, and its figures in the order they are written: what is left of its
    number whatever parts them, and with or without leading zeros."""
    letters = "".join(filter(str.isalpha, document.casefold()))

    return letters, tuple(int(figure) for figure in DIGITS.findall(document))


def _close(amount: decimal.Decimal, other: decimal.Decimal) -> bool:
    """Whether two amounts may be the same revenue, one of them converted at another day's rate."""
    return bool(amount) and abs(amount - other) <= max(abs(amount), abs(other)) * CLOSE


def _other_buyer(entry: Entry, other: Entry) -> bool:
    """Whether two entries name different buyers, by country or tax number. A number entered with no
    country may carry the prefix, or punctuation, that the other's is stated without (`_tax_id`)."""
    countries = {entry.counterparty_country, other.counterparty_country} - {""}
    if len(countries) > 1:
        return True

    country = next(iter(countries), "")
    numbers = {bare_vat_number(country, each.counterparty_tax_id).upper() for each in (entry, other)}

    return len(numbers - {""}) > 1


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


def issued_at_plain_rate(contract: Contract, year: int) -> bool:
    """Whether an invoice of the contract with revenue in the year was issued at the 8.5% that stays
    (`RISING_RATE`): it doesn't count towards `RISING_LIMIT`, even if its services are of pkt 4."""
    issued = contract.invoices.filter(
        state__in=Invoice.ISSUED_STATES, ryczalt_rate=RISING_RATE.rate, rate_rises=False
    ).select_related("corrects__corrects")

    return any(invoice.revenue_date.year == year for invoice in issued)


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

    On the day its exchange difference arises, which cannot be stated while NBP could not be reached
    for the payment, nor while the revenue it is measured against is missing, a
    correction's included.
    """
    if invoice.ryczalt_rate is None and invoice.contract.taxed_at is None:
        return ()

    unbooked = invoice.ryczalt_rate is None or invoice.revenue_pln is None
    # A payment is recorded on the invoice at the head of the chain.
    difference_date = invoice.original.difference_date
    undetermined = unbooked or (not invoice.is_correction and invoice.payment_pln is None)

    days = [invoice.revenue_date] if unbooked else []
    if difference_date is not None and undetermined:
        days.append(difference_date)

    return tuple(days)


def years(seller: Seller) -> list[int]:
    """The years this seller has revenue in, most recent first.

    A year earns its place two ways: an invoice whose revenue arose in it, or a difference on
    the receivable realised in it, one still to be worked out (`gaps`) included. Neither implies
    the other - the last invoice of an engagement, paid after New Year, puts revenue into a year no
    invoice period touches, and that year still owes a register and a file. An entry carried over
    from elsewhere puts its own year in, and the year its difference arises in where that is worked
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
        if invoice.difference_date is not None and invoice.exchange_difference != 0:
            found.add(invoice.difference_date.year)

    found.update(date.year for date in seller.register_entries.values_list("revenue_date", flat=True))
    for entry in seller.register_entries.filter(paid_on__isnull=False):
        if entry.difference_date is not None and entry.exchange_difference not in (None, decimal.Decimal(0)):
            found.add(entry.difference_date.year)

    return sorted(found, reverse=True)
