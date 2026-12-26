"""An active VAT payer's month: its own sales, the VAT on foreign purchases it accounts for itself, the
VAT it deducts, and the JPK_V7M that states them.

A sale in Poland goes in the records at the standard rate with its VAT (K_19, K_20). A sale abroad is
taxed where the buyer is, so it goes in with no VAT (K_11, and K_12 too for a business in another member
state). One exempt from VAT (K_10) was invoiced before the registration, so only a correction of it for a
later event is in a month kept here. A foreign purchase is import of services: its VAT is due
(K_28, K_30) and, where the purchase is used for the business alone, deducted in the same month. One
from Poland is only deducted. The VAT deducted is K_41 for a fixed asset and K_43 for anything else.

Invoices are read as `wad.vatue` reads them for the VAT-UE, for any buyer that is a business, in the
month of their `vat_date`. One whose tax point or rate this does not know sends its month to be filed
elsewhere, as there.

VAT deducted beyond what is due is carried over, or asked back to the bank account in the month's
first file (P_54), whose corrections keep the amount.

The months are a chain: what is carried over (P_62) goes into the next month (P_39), so a month waits
for the one before it to be filed, and asks for a correction when that one's correction changes what it
carries over.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import hashlib
import itertools
import json
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Final, NamedTuple

from django.db import transaction
from django.db.models import Exists, Q, Subquery

from wad import jpk_v7m, purchases, submission, vatue
from wad.calendar_utils import now_in_poland, today_in_poland
from wad.countries import EU_COUNTRY_CODES
from wad.ewidencja import whole_zlote
from wad.feedback import listed, not_done
from wad.ksef.invoice import VatTreatment
from wad.models import CONSTRUCTION_RATE, POLAND, Contract, Invoice, RegisterEntry, Seller, VatReturn

if TYPE_CHECKING:
    import uuid
    from collections.abc import Container, Iterable, Iterator, Sequence

    from wad.models import Purchase

# What every sentence sending a month to be filed elsewhere ends with.
FILE_ELSEWHERE: Final = "File this month's JPK_V7M elsewhere."

# The columns an own sale's net goes in, by how it is treated for VAT.
SALE_COLUMNS: Final = {
    VatTreatment.EXEMPT: ("K_10",),
    VatTreatment.OUTSIDE_EU: ("K_11",),
    VatTreatment.EU_SERVICES: ("K_11", "K_12"),
    VatTreatment.STANDARD: ("K_19",),
}

UNCONFIRMED_REFUSAL: Final = "Tick the box to confirm there is nothing else to report."
REFUND_REFUSAL: Final = "Enter an amount in whole złote, no more than the excess VAT."


class SalesRow(NamedTuple):
    """One SprzedazWiersz: an own sale, or a foreign purchase whose VAT is due."""

    country: str
    number: str
    name: str
    document: str
    issued_on: datetime.date
    taxed_on: datetime.date
    amounts: tuple[tuple[str, decimal.Decimal], ...]
    # Empty for a document outside KSeF, marked BFK.
    ksef_number: str = ""
    gtu_12: bool = False
    # The last two fields, as `_records_digest` counts on.
    related_party: bool = False
    # The day the service of an own sale ended, which `taxed_on` isn't for a correction that belongs to
    # the month it is issued in.
    service_end: datetime.date | None = None


class PurchaseRow(NamedTuple):
    """One ZakupWiersz: a purchase whose VAT is deducted."""

    country: str
    number: str
    name: str
    document: str
    issued_on: datetime.date
    received_on: datetime.date
    amounts: tuple[tuple[str, decimal.Decimal], ...]
    # Empty for a document outside KSeF, marked BFK. The last field, as `_records_digest` counts on.
    ksef_number: str = ""


@dataclasses.dataclass(frozen=True)
class Month:
    """A month's sales and purchases that can be stated, and what stops its file from being produced.

    `waits` go once something is done here: an invoice issued, a PLN amount found, the month before
    filed. `elsewhere` stay, and send the month to be filed elsewhere. `unconfirmed` send it there
    too, for a VAT number of an EU buyer that VIES does not confirm, as the VAT-UE of the month goes
    (`vatue.Month`): K_12 states only what a VAT-UE does (art. 100 ust. 1 pkt 4 of the VAT act). They
    come from what VIES says now, so they do not unsettle a month filed as it stands. `carried_in` is
    the VAT the month takes over, or nothing while it is not known. `refund` is what is asked back of
    the VAT deducted beyond what is due: for a month filed from here, what that file asked.
    """

    year: int
    month: int
    invoices: tuple[Invoice, ...] = ()
    purchases: tuple[Purchase, ...] = ()
    carried_in: int | None = None
    refund: int = 0
    waits: tuple[str, ...] = ()
    elsewhere: tuple[str, ...] = ()
    unconfirmed: tuple[str, ...] = ()

    @property
    def date(self) -> datetime.date:
        """The first of the month."""
        return datetime.date(self.year, self.month, 1)

    @property
    def name(self) -> str:
        """The month as a sentence names it: "November 2026"."""
        return f"{self.date:%B %Y}"

    @property
    def ends(self) -> datetime.date:
        """The first day after the month, from when its file can be produced."""
        return _next(self.date)

    @property
    def refusals(self) -> tuple[str, ...]:
        """Everything that stands in the way, what is waited for first."""
        return (*self.waits, *self.elsewhere, *self.unconfirmed)

    @property
    def goes_elsewhere(self) -> tuple[str, ...]:
        """Why the month is filed elsewhere, or nothing: what does not go by waiting."""
        return (*self.elsewhere, *self.unconfirmed)

    @property
    def sales_rows(self) -> tuple[SalesRow, ...]:
        """The sales side of the records: the own sales, then the purchases whose VAT is due, which one
        from Poland is not, its supplier having charged it."""
        return (*map(_sale, self.invoices), *(_import(each) for each in self.purchases if not each.domestic))

    @property
    def purchase_rows(self) -> tuple[PurchaseRow, ...]:
        """The purchases side of the records: the purchases whose VAT is deducted."""
        return tuple(_deduction(purchase) for purchase in self.purchases if purchase.deduct)

    @property
    def columns(self) -> defaultdict[str, decimal.Decimal]:
        """The columns of the records the month has, each added up to the grosz, and 0 for any other."""
        totals: defaultdict[str, decimal.Decimal] = defaultdict(decimal.Decimal)
        for row in (*self.sales_rows, *self.purchase_rows):
            for name, value in row.amounts:
                totals[name] += value

        return totals

    @property
    def declaration(self) -> dict[str, int]:
        """The declaration's figures by field, in the form's order, which is the fields' own, in whole
        złote: each column rounded on its own, and the totals added up from those (art. 63 Ordynacji
        podatkowej). A field with nothing to state is left out, but for the two the form requires
        (P_38, P_51). The VAT due (P_38) is negative where corrections lower it by more than the
        month's sales and purchases add, and is then carried over whole. The VAT deducted (P_48) is
        negative where suppliers' corrections take off more than the month deducts, and is then paid."""
        fields = {name.replace("K_", "P_"): int(whole_zlote(total)) for name, total in self.columns.items()}
        carried_in = self.carried_in or 0
        due = sum(fields.get(name, 0) for name in ("P_20", "P_28", "P_30"))
        deducted = carried_in + fields.get("P_41", 0) + fields.get("P_43", 0)
        over = max(deducted - due, 0)

        if self.sales_rows:
            fields["P_37"] = sum(fields.get(name, 0) for name in ("P_10", "P_11", "P_19", "P_27", "P_29"))
        if carried_in or self.purchase_rows:
            fields["P_48"] = deducted
        if carried_in:
            fields["P_39"] = carried_in
        if over:
            fields["P_53"] = over
            if self.refund:
                fields["P_54"] = self.refund
                fields["P_560" if self.has_sale else "P_58"] = 1
            if over > self.refund:
                fields["P_62"] = over - self.refund
        fields["P_38"] = due
        fields["P_51"] = max(due - deducted, 0)

        return dict(sorted(fields.items()))

    @property
    def excess(self) -> int:
        """The VAT deducted beyond what is due (P_53), to carry over or to ask back."""
        return self.declaration.get("P_53", 0)

    @property
    def has_sale(self) -> bool:
        """Whether the month has a sale taxed in Poland, or abroad, so that a refund is due within 40 days
        of filing and not 180 (art. 87 ust. 2, 5 and 5a of the VAT act). An exempt sale gives no right to
        deduct, so it is not one. Nor is a correction, whose sale was made in its own month, or a sale
        corrected to nothing. A purchase from abroad is not a sale: 180 days is what the act is sure to
        give for it."""
        totals: defaultdict[uuid.UUID, decimal.Decimal] = defaultdict(decimal.Decimal)
        for invoice in self.invoices:
            totals[invoice.original.pk] += invoice.revenue_pln or 0

        return any(
            totals[invoice.pk] > 0
            for invoice in self.invoices
            if not invoice.is_correction and invoice.vat_treatment != VatTreatment.EXEMPT
        )

    @property
    def refund_days(self) -> int:
        """How many days from filing the tax office has to pay a refund."""
        return 40 if self.has_sale else 180

    @property
    def to_pay(self) -> int | None:
        """The VAT to pay for the month, or nothing while it is not known."""
        return None if self.refusals else self.declaration["P_51"]


class PaymentDateMissing(NamedTuple):
    """A purchase without its payment date, and the last day on which paying it changes what the month
    states."""

    purchase: Purchase
    by: datetime.date


class Parts(NamedTuple):
    """Which parts of the file a correction has."""

    records: bool
    declaration: bool


def first_month(seller: Seller) -> datetime.date:
    """The first month whose JPK_V7M is kept here."""
    return purchases.kept_from(seller).replace(day=1)


def covers(seller: Seller, day: datetime.date) -> bool:
    """Whether the JPK_V7M of the month `day` is in is kept here."""
    return seller.keeps_vat and first_month(seller) <= day


def has_page(seller: Seller, month: datetime.date) -> bool:
    """Whether a month, given as its first, has a page: its JPK_V7M is kept here, or a file of it is,
    from before the first month kept moved past it."""
    return covers(seller, month) or (
        seller.keeps_vat and seller.vat_returns.filter(year=month.year, month=month.month).exists()
    )


def asks_carry(seller: Seller, read: Month) -> bool:
    """Whether the month asks for the VAT carried over from a JPK_V7M filed elsewhere
    (`Seller.vat_carried_in`): the first month kept here, where the registration came before it."""
    return covers(seller, read.date) and read.date == first_month(seller) and not _registered_in(seller, read.date)


def months(seller: Seller, year: int, numbers: Iterable[int]) -> dict[int, Month]:
    """Months of a year by number, each as `month` reads it, off one reading of the seller's
    invoices, purchases, register and files."""
    if not seller.keeps_vat:
        return {number: Month(year, number) for number in numbers}

    issued = vatue.by_tax_month(Invoice.objects.filter(seller=seller, seller_country=POLAND), year)
    bought: dict[int, list[Purchase]] = defaultdict(list)
    for purchase in purchases.in_year(seller, year):
        bought[purchase.vat_month.month].append(purchase)
    filed = _latest_filed(seller, year)
    elsewhere: dict[int, list[str]] = defaultdict(list)
    for first, reason in (*_entered(seller, year, filed), *_construction_issued_later(seller, year, filed)):
        if first.year == year:
            elsewhere[first.month].append(reason)

    return {
        number: _month(
            seller,
            datetime.date(year, number, 1),
            issued.get(number, []),
            bought[number],
            elsewhere=elsewhere[number],
            filed=filed,
        )
        for number in numbers
    }


def _entered(seller: Seller, year: int, filed: dict[datetime.date, VatReturn]) -> Iterator[tuple[datetime.date, str]]:
    """The months, by their first days, that the invoices in the register send elsewhere
    (`RegisterEntry.vat_months`), each with the reason. Not the one an invoice was issued in where that month's
    file was made beside the entry, before this was asked of it: the rate covers other work than construction
    too, so what the file states may be right."""
    entries = seller.register_entries.filter(
        Q(issued_elsewhere=True) | Q(rate=CONSTRUCTION_RATE),
        Q(revenue_date__year=year) | Q(entered_on__year=year),
        kind=RegisterEntry.Kind.DOCUMENT,
    )
    for entry in entries:
        for first in entry.vat_months:
            file = filed.get(first)
            of_revenue = entry.issued_elsewhere and first == entry.revenue_date.replace(day=1)
            if of_revenue or file is None or file.created_at < entry.vat_months_changed_at:
                yield first, vatue.issued_elsewhere_reason(entry.document, FILE_ELSEWHERE)


def _construction_issued_later(
    seller: Seller, year: int, filed: dict[datetime.date, VatReturn]
) -> Iterator[tuple[datetime.date, str]]:
    """The months not filed yet, by their first days, that an invoice with VAT at the `CONSTRUCTION_RATE` sends
    elsewhere, each with the reason: the one its period ended in and the one it was issued in, where they
    differ. It was issued here before such invoices were refused (`sale_refusal`)."""
    invoices = Invoice.objects.filter(
        Q(period_end__year=year) | Q(issue_date__year=year),
        seller=seller,
        corrects__isnull=True,
        state__in=Invoice.ISSUED_STATES,
        ryczalt_rate=CONSTRUCTION_RATE,
        vat_treatment=VatTreatment.STANDARD,
    )
    for invoice in invoices:
        firsts = {invoice.period_end.replace(day=1), invoice.issue_date.replace(day=1)}
        if len(firsts) > 1:
            reason = vatue.Reason(
                t"Invoice {invoice} is at the 5.5% ryczałt rate, so its VAT may be due in the month it was "
                t"issued. {FILE_ELSEWHERE}"
            )
            yield from ((first, reason) for first in firsts if first not in filed)


def month(seller: Seller, year: int, number: int) -> Month:
    """One month, and what stops its file from being produced."""
    return months(seller, year, [number])[number]


def uninvoiced(seller: Seller, read: Month) -> list[Contract]:
    """The contracts that ran in the month, invoice here, and have no invoice for it. One with a
    private person, whose invoices are issued elsewhere, is among them until its invoice is added to the
    register, which sends the month elsewhere."""
    return vatue.without_invoice(Contract.objects.filter(seller=seller), read.date, read.ends)


def is_filed_for(contract: Contract) -> bool:
    """Whether a JPK_V7M produced here and filed is of a month an invoice of the contract is in."""
    filed = contract.seller.vat_returns.filter(state=VatReturn.State.FILED).exclude(xml=b"")
    months_filed = set(filed.values_list("year", "month"))
    issued = contract.invoices.filter(state__in=Invoice.ISSUED_STATES).select_related("corrects__corrects")

    return any((invoice.vat_date.year, invoice.vat_date.month) in months_filed for invoice in issued)


def _is_stated(seller: Seller, invoice: Invoice) -> bool:
    """Whether the JPK_V7M of an invoice's month, or for a correction the first invoice's, was filed once
    that invoice was issued, from here or elsewhere, and so states its VAT."""
    original = invoice.original
    ended = original.period_end

    return seller.vat_returns.filter(
        year=ended.year, month=ended.month, state=VatReturn.State.FILED, filed_on__gte=original.issue_date
    ).exists()


def unstated(seller: Seller) -> str:
    """What the seller's page says of invoices with VAT whose period ended before its registration, dated
    later or taken off since: no month kept here states them, unless a file filed before that does. Empty
    where there is none."""
    if not seller.keeps_taxes:
        return ""

    charged = Invoice.objects.filter(
        seller=seller, corrects__isnull=True, vat_treatment=VatTreatment.STANDARD, state__in=Invoice.SENT_STATES
    )
    numbers = [
        invoice.number
        for invoice in charged.only("number", "period_end", "issue_date", "corrects").order_by("period_end", "number")
        if not seller.charges_vat_on(invoice.period_end) and not _is_stated(seller, invoice)
    ]
    if not numbers:
        return ""

    several = len(numbers) > 1
    documents = f"invoice{'s' if several else ''} {listed(numbers)}"
    ended = "their periods" if several else "its period"

    if seller.vat_registered_from is None:
        return f"No JPK_V7M here has the VAT on {documents}, as the seller is set to VAT-exempt. Check that setting."

    return (
        f"No JPK_V7M here has the VAT on {documents}: {ended} ended before your VAT registration. "
        "Check the registration date."
    )


def payment_dates_missing(seller: Seller, read: Month) -> list[PaymentDateMissing]:
    """The purchases without their payment date that may be taxed in the month, whichever month they are
    listed in. One paid by the month's last day belongs to it or to an earlier month. In the month its
    period ends in, one from abroad paid before that end has another tax point, whose date and rate the
    month states, and one from Poland, of which it states neither, has to be paid before the month to
    leave it."""
    day = datetime.timedelta(days=1)

    def paid_before(purchase: Purchase) -> datetime.date:
        if purchase.service_end >= read.ends:
            return read.ends

        return read.date if purchase.domestic else purchase.service_end

    return [
        PaymentDateMissing(purchase, by=paid_before(purchase) - day)
        for purchase in purchases.missing_payment_date(seller)
        if (purchase.received if purchase.domestic else purchase.invoice_date) < read.ends
        and read.date <= purchase.service_end
    ]


def changed(read: Month, filed: VatReturn) -> Parts:
    """Which parts of the file the month states otherwise now than when `filed` was made, read with the
    refund that file asks for. While the VAT the month takes over is not known, it is read as what it was
    then."""
    carried_in = filed.carried_in if read.carried_in is None else read.carried_in
    declaration = dataclasses.replace(read, carried_in=carried_in, refund=filed.refund).declaration

    return Parts(
        records=filed.records not in (_records_digest(read), _records_digest(read, by_tax_point=True)),
        declaration=_digest(declaration) != filed.declaration,
    )


def filed_purchases(seller: Seller) -> dict[datetime.date, str]:
    """What the purchases of each month whose JPK_V7M is filed, from here or elsewhere, come to in its records
    now, by the month's first: read before a change, for `filed_months_changed` to compare after it."""
    bought: dict[datetime.date, list[Purchase]] = {first: [] for first in purchases.months_filed(seller)}
    for purchase in purchases.in_months(seller, bought) if bought else ():
        bought[purchase.vat_month].append(purchase)

    return {
        first: _records_digest(Month(first.year, first.month, purchases=_converted(_to_state(each))))
        for first, each in bought.items()
    }


def filed_months_changed(seller: Seller, before: dict[datetime.date, str]) -> list[datetime.date]:
    """The filed months whose purchases changed since `filed_purchases` read them, each as its first. Not one
    whose records are again as its file states them, as after a purchase added by mistake is deleted, nor one
    recorded as not filed meanwhile. What a file recorded by hand states is not known, so its month is named."""
    after = filed_purchases(seller)
    moved = [first for first in sorted(before.keys() & after.keys()) if after[first] != before[first]]

    named: list[datetime.date] = []
    for year, firsts in itertools.groupby(moved, key=lambda first: first.year):
        latest = _latest_filed(seller, year)
        filed = {first: latest[first] for first in firsts if first in latest}
        made_here = [first.month for first, file in filed.items() if file.records]
        read = months(seller, year, made_here) if made_here else {}
        named += [
            first
            for first, file in filed.items()
            if first.month not in read or changed(read[first.month], file).records
        ]

    return named


@dataclasses.dataclass(frozen=True)
class Standing:
    """Where a month's JPK_V7M stands, read off the month and its files. Never
    `vatue.Status.NOTHING`, as an empty month is filed too."""

    status: vatue.Status
    due_on: datetime.date
    # The month's latest filed file, which says what the month stands at with the tax office.
    filed: VatReturn | None

    @property
    def is_settled(self) -> bool:
        """Whether nothing is left to file for the month."""
        return self.status is vatue.Status.FILED


def standing(read: Month, documents: Iterable[VatReturn], *, due_on: datetime.date, today: datetime.date) -> Standing:
    """Where the month's JPK_V7M stands: settled by its latest filed file, while the month is what that
    states and nothing sends it elsewhere. One filed elsewhere is settled while the VAT carried over
    from the month before is what it stated."""
    filed = latest_filed(documents)
    if filed is None:
        if today < read.ends:
            status = vatue.Status.NOT_DUE
        else:
            status = vatue.Status.DUE if today <= due_on else vatue.Status.LATE
    elif filed.is_recorded_by_hand:
        moved = read.carried_in is not None and read.carried_in != filed.carried_in
        status = vatue.Status.CORRECTION if moved else vatue.Status.FILED
    else:
        moved = any(changed(read, filed)) or bool(read.elsewhere)
        status = vatue.Status.CORRECTION if moved else vatue.Status.FILED

    return Standing(status=status, due_on=due_on, filed=filed)


def standings(
    seller: Seller,
    year: int,
    holidays: Container[datetime.date],
    today: datetime.date,
    *,
    numbers: Iterable[int] = range(1, 13),
) -> dict[int, tuple[Month, Standing]]:
    """The year's months that have a JPK_V7M kept here, by number, up to the current one, each read
    and where it stands: all of them, or those of `numbers`. A month with a file kept for it is one
    whatever the seller is now."""
    documents: dict[int, list[VatReturn]] = defaultdict(list)
    for document in seller.vat_returns.filter(year=year).defer("upo"):
        documents[document.month].append(document)

    each_month = (datetime.date(year, number, 1) for number in numbers)
    kept = [day.month for day in each_month if documents[day.month] or (day <= today and covers(seller, day))]

    return {
        number: (
            read,
            standing(read, documents[number], due_on=vatue.due_on(year, number, holidays), today=today),
        )
        for number, read in months(seller, year, kept).items()
    }


def latest_filed(documents: Iterable[VatReturn]) -> VatReturn | None:
    """The month's latest filed file: the latest filed, then the latest made
    (`VatReturn.LATEST_FILED`)."""
    filed = [document for document in documents if document.is_filed]

    return max(filed, key=lambda document: (document.filed_on, document.created_at), default=None)


def refusal(seller: Seller, read: Month, documents: Sequence[VatReturn]) -> str:
    """Why the month's next file cannot be produced now, or nothing where it can."""
    if not covers(seller, read.date):
        return f"JPK_V7M for {read.name} can't be produced here."

    if today_in_poland() < read.ends:
        return f"From {read.ends:%-d %B %Y}."

    if any(document.is_in_flight for document in documents):
        return f"The Ministry is still processing a file for {read.name}."

    filed = latest_filed(documents)
    if filed is not None and filed.is_recorded_by_hand:
        return "File any correction elsewhere."

    if filed is not None and not read.waits and not read.elsewhere and not any(changed(read, filed)):
        return "Already filed, and nothing has changed since."

    return jpk_v7m.unfilable(seller, read) or next(iter(read.refusals), "")


def produce(  # noqa: PLR0913
    seller: Seller,
    year: int,
    number: int,
    *,
    drawn_beside: str,
    complete: bool,
    refund: int = 0,
    produced_at: datetime.datetime | None = None,
) -> str:
    """Produce the month's next file and keep it, or say why not, the whole sentence: both parts where
    none is filed, otherwise a correction with the parts that changed.

    `drawn_beside` is the key of the month's newest file on the page it was asked from, so a second
    press or another tab makes no second file. `complete` is the tick that nothing else is to be
    reported, where a contract has no invoice for the month (`uninvoiced`) or a purchase that may belong
    to it has no payment date (`payment_dates_missing`). `refund` is what the month's first file asks
    back: a correction keeps what the file it corrects asked. `produced_at` is now but where the seed
    produces a file of an earlier day.

    Read and written inside one transaction, which on this database takes the write lock first.

    Raises SchemaValidationError where the file breaks its schema. Its message quotes what the file
    holds, so only its elements are for a page or a log.
    """
    with transaction.atomic():
        read = month(seller, year, number)
        documents = list(seller.vat_returns.filter(year=year, month=number))
        if reason := refusal(seller, read, documents):
            return not_done("produced", reason)

        newest = documents[0] if documents else None
        if _key(newest) != drawn_beside or (newest is not None and not newest.is_filed):
            return _moved("produced", read)

        if not complete and (uninvoiced(seller, read) or payment_dates_missing(seller, read)):
            return UNCONFIRMED_REFUSAL

        filed = latest_filed(documents)
        if filed is None:
            if refund > read.excess:
                return REFUND_REFUSAL

            read = dataclasses.replace(read, refund=refund)

        parts = Parts(records=True, declaration=True) if filed is None else changed(read, filed)
        produced_at = produced_at or now_in_poland()
        purpose = jpk_v7m.Purpose.FIRST if filed is None else jpk_v7m.Purpose.CORRECTION
        xml = jpk_v7m.render(seller, read, produced_at=produced_at, purpose=purpose, **parts._asdict())
        jpk_v7m.validate(xml)

        figures = read.declaration
        VatReturn.objects.create(
            seller=seller,
            year=year,
            month=number,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=produced_at,
            based_on=filed,
            output_vat=figures["P_38"],
            input_vat=figures.get("P_48", 0),
            to_pay=figures["P_51"],
            refund=read.refund,
            carried_over=figures.get("P_62", 0),
            carried_in=read.carried_in,
            records=_records_digest(read),
            declaration=_digest(figures),
        )

    return ""


def record_elsewhere(  # noqa: PLR0913
    seller: Seller,
    year: int,
    number: int,
    *,
    drawn_beside: str,
    filed_on: datetime.date,
    carried_in: int,
    to_pay: int,
    refund: int,
    carried_over: int,
    upo: str = "",
) -> str:
    """Record a JPK_V7M of the month filed elsewhere, its first or a correction, with the VAT carried
    in, to pay, asked back and carried over it stated (P_39, P_51, P_54, P_62), or say why not, the whole
    sentence. The month is no longer checked here after, but for the VAT carried over from the month before.

    Not while that is not known, nor beside a file produced here and not filed.
    """
    with transaction.atomic():
        read = month(seller, year, number)
        documents = list(seller.vat_returns.filter(year=year, month=number))
        newest = documents[0] if documents else None
        filed = latest_filed(documents)

        if not covers(seller, read.date) or today_in_poland() < read.ends:
            return not_done("recorded", f"JPK_V7M for {read.name} can't be filed yet.")

        earlier = filed is not None and filed.filed_on is not None and filed_on < filed.filed_on
        if _key(newest) != drawn_beside or earlier or any(not document.is_filed for document in documents):
            return _moved("recorded", read)

        if read.carried_in is None:
            return not_done("recorded", _carry_wait(seller, read.date))

        VatReturn.objects.create(
            seller=seller,
            year=year,
            month=number,
            state=VatReturn.State.FILED,
            filed_on=filed_on,
            upo=upo,
            based_on=filed,
            to_pay=to_pay,
            refund=refund,
            carried_over=carried_over,
            carried_in=carried_in,
        )

    return ""


def record_filed(
    document: VatReturn, *, drawn_beside: str, filed_on: datetime.date | None, upo: str, sent: str = ""
) -> str:
    """Record a file as filed elsewhere, or as not filed after all, or say why not, the whole sentence.
    One recorded by hand and not filed after all is deleted, there being nothing else of it.

    Only the month's newest file, so nothing made against it is left on another, and conditional on
    its state, so a send or an acceptance meanwhile stands. One the gateway has held for longer than
    `submission.LONG_WAIT` is settled only by the form drawn for that send, which names it by its
    reference (`sent`).
    """
    with transaction.atomic():
        newest = VatReturn.objects.filter(seller=document.seller, **document.period).first()
        if newest is None or newest.pk != document.pk or _key(newest) != drawn_beside:
            return _moved("recorded", Month(document.year, document.month))

        if sent:
            settled = submission.record_long_wait(document, sent=sent, filed_on=filed_on, upo=upo)
            return "" if settled else _moved("recorded", Month(document.year, document.month))

        standing_file = (
            VatReturn.objects.filter(pk=document.pk)
            .exclude(state=VatReturn.State.SENDING)
            .exclude(VatReturn.accepted())
        )
        if filed_on is None and document.is_recorded_by_hand:
            recorded, _ = standing_file.delete()
        else:
            state = VatReturn.State.FILED if filed_on else VatReturn.State.PRODUCED
            recorded = standing_file.update(filed_on=filed_on, upo=upo, state=state)

    if recorded:
        return ""

    return f"Not recorded: this file {newest.state_phrase}."


def claim_condition(document: VatReturn) -> Q:
    """What must hold of a file for it to be sent: its month is filed here, the VAT it carried in is
    what the month before carries over now, and no file of that month is on its way, whose acceptance
    would change it."""
    seller, day = document.seller, datetime.date(document.year, document.month, 1)
    if not covers(seller, day) or _split(seller, day):
        return Q(pk__in=[])

    if day > first_month(seller):
        before = _before(day)
        others = VatReturn.objects.filter(seller=seller, year=before.year, month=before.month)
        carried = VatReturn.latest_filed(seller, before.year, before.month).values("carried_over")

        return Q(carried_in=Subquery(carried)) & ~Q(Exists(others.filter(state=VatReturn.State.SENDING)))

    if _registered_in(seller, day):
        return Q(carried_in=0)

    return Q(carried_in=Subquery(Seller.objects.filter(pk=seller.pk).values("vat_carried_in")[:1]))


def claim_refusal(document: VatReturn) -> str:
    """What a file the `claim_condition` refused says, or nothing where it holds now."""
    if type(document).objects.filter(claim_condition(document), pk=document.pk).exists():
        return ""

    seller, day = document.seller, datetime.date(document.year, document.month, 1)
    if not covers(seller, day):
        return f"JPK_V7M for {day:%B %Y} can't be sent from here."

    if split := _split(seller, day):
        return split

    before = _before(day)
    others = VatReturn.objects.filter(seller=seller, year=before.year, month=before.month)
    if others.filter(state=VatReturn.State.SENDING).exists():
        return f"The Ministry is still processing JPK_V7M for {before:%B %Y}."

    if _carry(seller, day, _latest_filed(seller, day.year)) is None:
        return _carry_wait(seller, day)

    return f"The VAT carried over from {before:%B %Y} changed. Delete this file and produce it again."


def _month(  # noqa: PLR0913
    seller: Seller,
    day: datetime.date,
    invoices: list[Invoice],
    bought: list[Purchase],
    *,
    elsewhere: list[str],
    filed: dict[datetime.date, VatReturn],
) -> Month:
    """A month read off its invoices, its purchases, what else sends it `elsewhere` and the files its
    seller's months stand at (`_latest_filed`)."""
    waits: list[str] = []
    refused: list[str] = []
    unconverted: list[Invoice] = []
    stated: list[Invoice] = []
    for invoice in invoices:
        if waiting := vatue.waited_on(invoice):
            waits.append(waiting)
        elif reason := _refused(seller, invoice):
            refused.append(reason)
        elif invoice.revenue_pln is None:
            unconverted.append(invoice)
        elif not invoice.is_correction or invoice.revenue_pln or invoice.vat_pln:
            # A correction of nothing but an item's name, or of a quantity and a price that come to
            # the same, moves nothing the file states, which has no field for either, and so gives a
            # month already filed nothing to correct (art. 109 ust. 3e).
            stated.append(invoice)

    if unconverted:
        waits.append(vatue.unconverted_wait("invoice", unconverted))
    if unanswered := [purchase for purchase in bought if purchase.deduct is None]:
        noun = "purchases" if len(unanswered) > 1 else "purchase"
        waits.append(vatue.Reason(t"Choose whether to deduct the VAT on {noun} {unanswered}."))
    bought = _to_state(bought)
    if without_pln := [purchase for purchase in bought if purchase.amount_pln is None]:
        waits.append(vatue.unconverted_wait("purchase", without_pln))

    carried_in = _carry(seller, day, filed)
    if carried_in is None:
        waits.append(_carry_wait(seller, day))

    refused += elsewhere
    if split := _split(seller, day):
        refused.append(split)

    # One recorded by hand, which has no digests, is not checked here any more.
    own = filed.get(day)
    read = Month(
        year=day.year,
        month=day.month,
        invoices=tuple(stated),
        purchases=_converted(bought),
        carried_in=carried_in,
        refund=own.refund if own and own.records else 0,
        waits=tuple(waits),
        elsewhere=tuple(refused),
        unconfirmed=vatue.unconfirmed(vatue.lines(stated), FILE_ELSEWHERE),
    )
    if read.refund > read.excess and not waits and not refused:
        # The refund may have been paid, and the part not due is then paid back, which is not kept here.
        too_much = f"The excess VAT is now less than the refund you asked for. {FILE_ELSEWHERE}"
        return dataclasses.replace(read, elsewhere=(too_much,))

    return read


def _to_state(bought: Iterable[Purchase]) -> list[Purchase]:
    """The purchases a month's records are to state: those answered, but for an invoice from Poland whose VAT
    is not deducted, which nothing states."""
    return [purchase for purchase in bought if purchase.deduct or (purchase.deduct is False and not purchase.domestic)]


def _converted(bought: Iterable[Purchase]) -> tuple[Purchase, ...]:
    """The purchases with a PLN amount, which the records can state."""
    return tuple(purchase for purchase in bought if purchase.amount_pln is not None)


def _refused(seller: Seller, invoice: Invoice) -> str:
    """Why this issued invoice sends its month to be filed elsewhere, or nothing: a sale in Poland that
    states no VAT treatment, an exemption or VAT that the seller's registration, moved since, doesn't bear
    out, or one the VAT-UE's rules send elsewhere too."""
    if invoice.domestic and not invoice.vat_treatment:
        return vatue.Reason(t"Invoice {invoice} is to a buyer in Poland. {FILE_ELSEWHERE}")

    if invoice.vat_treatment == VatTreatment.EXEMPT and seller.charges_vat_on(invoice.period_end):
        return vatue.Reason(
            t"Invoice {invoice} is VAT-exempt, but you were already an active VAT payer when its period ended. "
            t"{FILE_ELSEWHERE}"
        )

    # Its own month is not kept here, so a correction of it in a later one would take off VAT no month
    # stated, unless it was filed before the registration moved.
    if invoice.vat_rate and not seller.charges_vat_on(invoice.period_end) and not _is_stated(seller, invoice):
        return vatue.Reason(
            t"Invoice {invoice} charges VAT, but you weren't an active VAT payer yet when its period ended. "
            t"{FILE_ELSEWHERE}"
        )

    if not invoice.buyer_tax_id:
        return vatue.Reason(t"The buyer on invoice {invoice} has no tax number. {FILE_ELSEWHERE}")

    return vatue.filed_elsewhere(invoice, FILE_ELSEWHERE)


def _latest_filed(seller: Seller, year: int) -> dict[datetime.date, VatReturn]:
    """The latest filed file of each month of the year and the one before it, by the month's first."""
    filed = VatReturn.objects.filter(seller=seller, year__in=(year - 1, year), state=VatReturn.State.FILED)

    latest: dict[datetime.date, VatReturn] = {}
    for document in filed.order_by(*VatReturn.LATEST_FILED).defer("xml", "upo"):
        latest.setdefault(datetime.date(document.year, document.month, 1), document)

    return latest


def _carry(seller: Seller, day: datetime.date, filed: dict[datetime.date, VatReturn]) -> int | None:
    """The VAT the month takes over, or nothing while it is not known: none in the month the
    registration took effect, what was typed for the first month kept here otherwise, and for a later
    one what the month before carries over as filed."""
    if day > first_month(seller):
        before = filed.get(_before(day))
        return before.carried_over if before else None

    return 0 if _registered_in(seller, day) else seller.vat_carried_in


def _carry_wait(seller: Seller, day: datetime.date) -> str:
    """What a month says while the VAT it takes over is not known."""
    before = f"{_before(day):%B %Y}"
    if day > first_month(seller):
        return f"File JPK_V7M for {before} first."

    return f"Enter the VAT carried over from {before}."


def _registered_in(seller: Seller, day: datetime.date) -> bool:
    """Whether the VAT registration took effect in the month whose first day this is."""
    return seller.vat_registered_from is not None and seller.vat_registered_from.replace(day=1) == day


def _split(seller: Seller, day: datetime.date) -> str:
    """Why the month whose first day this is is filed elsewhere, where the VAT registration took
    effect later in it, or nothing."""
    registered = seller.vat_registered_from
    if registered is None or registered == day or not _registered_in(seller, day):
        return ""

    return f"You became an active VAT payer on {registered:%-d %B %Y}. {FILE_ELSEWHERE}"


def _sale(invoice: Invoice) -> SalesRow:
    country, number = _stated_number(invoice.buyer_country, invoice.buyer_tax_id)
    amounts = [(column, invoice.revenue_pln) for column in SALE_COLUMNS[VatTreatment(invoice.vat_treatment)]]
    if invoice.vat_rate:
        amounts.append(("K_20", invoice.vat_pln))

    return SalesRow(
        country=country,
        number=number,
        name=invoice.buyer_name,
        document=invoice.number,
        issued_on=invoice.issue_date,
        taxed_on=invoice.vat_date,
        amounts=tuple(amounts),  # ty: ignore[invalid-argument-type]
        ksef_number=invoice.ksef_number,
        gtu_12=invoice.contract.gtu_12,
        related_party=invoice.contract.related_party,
        service_end=invoice.period_end,
    )


def _import(purchase: Purchase) -> SalesRow:
    country, number = _stated_number(purchase.supplier_country, purchase.supplier_vat_number)
    base, vat = ("K_29", "K_30") if purchase.from_eu else ("K_27", "K_28")

    return SalesRow(
        country=country,
        number=number,
        name=purchase.supplier_name,
        document=purchase.invoice_number,
        issued_on=purchase.invoice_date,
        taxed_on=purchase.tax_point,
        amounts=((base, purchase.amount_pln), (vat, purchase.vat)),  # ty: ignore[invalid-argument-type]
    )


def _deduction(purchase: Purchase) -> PurchaseRow:
    base, vat = ("K_40", "K_41") if purchase.fixed_asset else ("K_42", "K_43")
    net, deducted = purchases.deduction(purchase)  # ty: ignore[not-iterable]
    country, number = _stated_number(purchase.supplier_country, purchase.supplier_vat_number)

    return PurchaseRow(
        country=country,
        number=number,
        name=purchase.supplier_name,
        document=purchase.invoice_number,
        issued_on=purchase.invoice_date,
        received_on=purchase.received,
        amounts=((base, net), (vat, deducted)),
        ksef_number=purchase.ksef_number,
    )


def _stated_number(country: str, number: str) -> tuple[str, str]:
    """A business's country and tax number as the form takes them: a member state's as the VAT-UE
    states it, and another's in capitals, letters and digits alone. How the form
    writes a British number, or none, is its own (`jpk_v7m._identity`)."""
    if country in EU_COUNTRY_CODES:
        return vatue.stated_number(country, number)

    return country, re.sub(r"[^0-9A-Z]", "", number.upper()) or jpk_v7m.NO_NUMBER


def _records_digest(read: Month, *, by_tax_point: bool = False) -> str:
    """A digest of what the month's records state. A purchase's KSeF number and a sale's mark of a related
    party are in it only where there is one: the files made before rows had these fields were kept
    without them, and would all ask for a correction.

    A sale's service end is never in it. It doesn't change once the invoice is issued, so all it could do
    is ask for a correction of each month filed before corrections stated it. Those files have the
    right sales and VAT, and name the invoice, its dates and its buyer, so nothing in them keeps the
    office from checking the sale (art. 109 ust. 3f of the VAT act), and the Ministry's brochure calls
    the field optional.

    The purchases deducted are put in the order of what their rows state. The month has them by tax point,
    which no row states, so a new payment date alone would move them and ask for a correction. The files
    made before that were kept `by_tax_point`."""
    bought = [row if row.ksef_number else row[:-1] for row in read.purchase_rows]

    sold = [row[:-1] if row.related_party else row[:-2] for row in read.sales_rows]

    return _digest([sold, bought if by_tax_point else sorted(bought)])


def _digest(part: object) -> str:
    """A digest of what a part of the file states, the same for the same figures."""
    return hashlib.sha256(json.dumps(part, default=str).encode()).hexdigest()


def _key(document: VatReturn | None) -> str:
    return str(document.pk) if document else ""


def _moved(what: str, read: Month) -> str:
    """What is said where the month's files are not the ones the page showed."""
    return f"Not {what}: JPK_V7M for {read.name} has changed since you opened this page. Check it and try again."


def _before(day: datetime.date) -> datetime.date:
    return (day - datetime.timedelta(days=1)).replace(day=1)


def _next(day: datetime.date) -> datetime.date:
    return (day + datetime.timedelta(days=31)).replace(day=1)
