"""VAT-UE, the month's summary of services to businesses in other member states, and VAT-UEK, its
correction, as the electronic forms the Ministry of Finance publishes.

A seller, registered for VAT or exempt from it, who supplies services to a business in another member state reports
them, month by month (art. 100 ust. 1 pkt 4 of the VAT act): one row per buyer's VAT number, the
month's net value in whole złote. A month with nothing to report is not filed.

What goes on it is read from the invoices themselves, not from the register: every issued
invoice and correction of the month whose own copy of the parties names a Polish seller and a
business in another member state: a buyer with a VAT number, or one said to be a business without
it, whose invoice sends the month to e-Urząd Skarbowy. The register leaves out an invoice whose
contract has no ryczałt rate, and one with no PLN figure yet, so a return built from it would miss
them without a word. An invoice issued elsewhere is only in the register, and one to a buyer with a
VAT number sends its month to be filed elsewhere.

The month is the invoice's `vat_date`, here its `revenue_date`, and the amount its `revenue_pln`. For every invoice this
application issues, those are the VAT tax point (art. 19a ust. 3, the end of the settlement
period) and the art. 31a amount (the NBP rate of the last working day before it). Where they would
not be - an invoice issued or paid before its period ended, a price raised for a later event -
the month is refused and filed elsewhere, rather than stated on a date this does not know.

A correction is a separate form: VAT-UE allows only CelZlozenia 1, so a correction is a VAT-UEK
listing only the rows that changed, each as what was filed ("Było") and what it should be ("Jest").
Its "Było" is what the month's latest filed document states, which `VatUeReturn.rows` keeps.

Both forms put the taxpayer's details in the type definitions' namespace and everything else in
the form's own.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import time
from collections import defaultdict
from string.templatelib import Interpolation
from typing import TYPE_CHECKING, Final, NamedTuple, Self

from django.db.models import Q
from lxml import etree

from wad import schema, vies
from wad.countries import (
    EU_COUNTRY_CODES,
    bare_vat_number,
    is_prefixed_vat_number,
    vat_number_refusal,
    vat_prefix,
)
from wad.ewidencja import whole_zlote
from wad.feedback import listed
from wad.models import POLAND, Buyer, Contract, Invoice, Purchase, RegisterEntry, VatUeReturn, ViesResult

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Iterator, Sequence
    from string.templatelib import Template

    from django.db.models import QuerySet

    from wad.models import Seller


def _part(value: object) -> tuple[str, Invoice | Purchase | None]:
    """A piece of a `Reason`: the number of an invoice or a purchase with it, or any other value as text."""
    if isinstance(value, Purchase):
        return value.invoice_number, value
    if isinstance(value, Invoice):
        return value.number, value

    return str(value), None


def _list_parts(values: list[object]) -> Iterator[tuple[str, Invoice | Purchase | None]]:
    """The pieces of a list in a `Reason`, worded as `feedback.listed` words one: "a, b and c"."""
    last = len(values) - 1
    for position, value in enumerate(values):
        if position:
            yield " and " if position == last else ", ", None
        yield _part(value)


class Reason(str):
    """Why a month can't be filed, written as a template with each invoice or purchase it names, or a list
    of them, where its number goes. It is a sentence, and the JPK_V7M's page links what it names
    (`wad_filters.linked`)."""

    __slots__ = ("parts",)

    # The sentence in pieces, each that is a document's number with the document.
    parts: tuple[tuple[str, Invoice | Purchase | None], ...]

    def __new__(cls, template: Template) -> Self:
        parts: list[tuple[str, Invoice | Purchase | None]] = []
        for piece in template:
            value = piece.value if isinstance(piece, Interpolation) else piece
            parts += _list_parts(value) if isinstance(value, list) else [_part(value)]

        reason = super().__new__(cls, "".join(text for text, _ in parts))
        reason.parts = tuple(parts)

        return reason


class Form(NamedTuple):
    """One of the two forms, as the Centralne Repozytorium Wzorów publishes it."""

    namespace: str
    code: str
    system_code: str
    schema_version: str
    schema: str


class Purpose:
    """What a document is filed as. Both forms take only CelZlozenia 1, so the purpose is which
    form it is: a VAT-UE first, a VAT-UEK a correction. Named as `pit28.Purpose` names its own, so
    `submission.is_correction` reads either alike."""

    FIRST = "1"
    CORRECTION = "2"


# VAT-UE(5) at wersjaSchemy 2-0E and VAT-UEK(5) at 2-1E, for every month from January 2021 to
# December 2030. VAT-UEK(5) 2-0E is not used: it takes Northern Ireland (XI) in a services row.
FORMS: Final = {
    Purpose.FIRST: Form(
        namespace="http://crd.gov.pl/wzor/2021/01/12/10293/",
        code="VAT-UE",
        system_code="VAT-UE (5)",
        schema_version="2-0E",
        schema="VAT-UE(5)_v2-0E.xsd",
    ),
    Purpose.CORRECTION: Form(
        namespace="http://crd.gov.pl/wzor/2021/01/26/10316/",
        code="VAT-UEK",
        # Without the hyphen, as the schema fixes it.
        system_code="VATUEK (5)",
        schema_version="2-1E",
        schema="VAT-UEK(5)_v2-1E.xsd",
    ),
}

# Where the taxpayer's own elements are defined: OsobaFizyczna and its four details.
TYPES: Final = "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2020/03/11/eD/DefinicjeTypy/"

VARIANT: Final = "5"
FILED: Final = "1"
POUCZENIE: Final = "1"

# The first and the last month the forms take: the schemas' Rok runs from 2021 to 2030.
FIRST_MONTH: Final = (2021, 1)
LAST_MONTH: Final = (2030, 12)

# The day of the month after that the return is due on, before a weekend or a day off moves it
# (art. 100 ust. 3 of the VAT act).
DUE_DAY: Final = 25

# The member states whose businesses a service reported here is supplied to: every one but Poland.
MEMBER_STATES: Final = EU_COUNTRY_CODES - {POLAND}

# Treated as part of France (art. 2 pkt 3 lit. a of the VAT act), so a business there is reported by its
# French VAT number, which its country's code does not say.
MONACO: Final = "MC"

# The countries of the buyers a month has to report or refuse.
REPORTED: Final = MEMBER_STATES | {MONACO}

# What every sentence sending a month to be filed elsewhere ends with.
FILE_ELSEWHERE: Final = "File this month's VAT-UE in e-Urząd Skarbowy."


class UnfilableError(Exception):
    """Raised when a month cannot be stated as a VAT-UE this application produces."""


class Row(NamedTuple):
    """One row of the return: the buyer's member state as its VAT prefix (Greece as EL), its VAT
    number without the prefix, and the month's net value in whole złote, which may be negative."""

    country: str
    number: str
    amount: int


class Change(NamedTuple):
    """One row of a VAT-UEK: the row as filed ("Było") and as it should be ("Jest"). A buyer missed
    has nothing as filed, and one reported in error nothing as it should be."""

    filed: Row | None
    now: Row | None


@dataclasses.dataclass(frozen=True)
class Line:
    """A row as the month's page shows it: with the buyers it is for, as the invoices name them,
    and the invoices it adds up."""

    row: Row
    buyers: tuple[str, ...]
    invoices: tuple[Invoice, ...]
    # The buyer whose last check in VIES was of the row's VAT number, the latest VIES answered for
    # where several were; nothing where none was.
    vies_check: Buyer | None = None

    @property
    def unanswered(self) -> bool:
        """Whether VIES gave no answer the last time the row's number was checked."""
        return self.vies_check is not None and self.vies_check.vies_result == ViesResult.NOT_ANSWERED


@dataclasses.dataclass(frozen=True)
class Month:
    """A month's services to EU businesses: the rows its return states, and what stops it from
    being produced.

    What stands in the way is a sentence naming the invoice or the buyer, of three kinds. `waits`
    go once the invoice is issued, deleted or converted to PLN. `elsewhere` stay: the VAT act dates
    or values the invoice apart from its przychód, its buyer's VAT number is not built as its
    state's or is missing, its buyer is in Monaco, or it was issued elsewhere, and the month is filed in
    e-Urząd Skarbowy. A row is stated from the invoices that can
    be stated, so the rows of a month with either are short of them. `unconfirmed` are rows whose
    VAT number VIES does not confirm - it last said the number is not valid, or no buyer has the
    number any longer - which send the month to e-Urząd Skarbowy too, but are stated all the same,
    so its page can mark them. They come from what VIES says now, so they do not unsettle a month
    filed as it stands. `sold` is whether any invoice of the month is issued to an EU business,
    whatever stands in its way, and `incomplete` whether the month has a sale that never was in its
    rows: an invoice for a later month paid in this one, one issued elsewhere, or one to a buyer in
    Monaco or without a VAT number. It leaves the rows as they are and still makes wrong what was filed for them.
    """

    year: int
    month: int
    lines: tuple[Line, ...] = ()
    waits: tuple[str, ...] = ()
    elsewhere: tuple[str, ...] = ()
    unconfirmed: tuple[str, ...] = ()
    sold: bool = False
    incomplete: bool = False

    @property
    def refusals(self) -> tuple[str, ...]:
        """Everything that stands in the way, what is waited for first: until it goes, nothing about
        the month can be produced or recorded."""
        return (*self.waits, *self.elsewhere, *self.unconfirmed)

    @property
    def goes_elsewhere(self) -> tuple[str, ...]:
        """Why the month is filed in e-Urząd Skarbowy, or nothing: what does not go by waiting."""
        return (*self.elsewhere, *self.unconfirmed)

    @property
    def rows(self) -> tuple[Row, ...]:
        """The month's rows, in order, as a document states them."""
        return tuple(line.row for line in self.lines)

    @property
    def total(self) -> int:
        """The rows' amounts added up, in whole złote."""
        return sum(row.amount for row in self.rows)

    @property
    def date(self) -> datetime.date:
        """The first of the month, for a template that prints its name."""
        return datetime.date(self.year, self.month, 1)

    @property
    def name(self) -> str:
        """The month as a sentence names it: "November 2026"."""
        return f"{self.date:%B %Y}"

    @property
    def ends(self) -> datetime.date:
        """The first day after the month, which is when its tax point has come and its return can be
        produced."""
        return (self.date + datetime.timedelta(days=31)).replace(day=1)


def stored(rows: Iterable[Row]) -> list[list[object]]:
    """Rows as `VatUeReturn.rows` keeps them."""
    return [list(row) for row in rows]


def kept(rows: Iterable[Sequence[object]] | None) -> tuple[Row, ...]:
    """The rows `VatUeReturn.rows` keeps, read back. Nothing for a document that stopped the
    month being tracked here."""
    return tuple(Row(str(country), str(number), int(str(amount))) for country, number, amount in rows or ())


def months(seller: Seller, year: int) -> dict[int, Month]:
    """The year's months with an invoice to an EU business in them, by number, each as `month`
    reads it.

    Read off the seller's invoices and register once.
    """
    by_month = by_tax_month(_sold(seller), year) if seller.keeps_taxes else {}
    entered = _entered(seller, year)

    return {
        number: _month(year, number, by_month.get(number, []), entered.get(number, []))
        for number in sorted(by_month.keys() | entered.keys())
    }


def month(seller: Seller, year: int, number: int) -> Month:
    """One month's rows and what stops it from being produced."""
    return _month(year, number, sales(seller, year, number), _entered(seller, year).get(number, []))


def sales(seller: Seller, year: int, number: int) -> list[Invoice]:
    """The month's invoices and corrections to EU businesses, whatever their state, and the ones paid
    in it before their period ended. Nothing for a seller whose taxes are not kept here."""
    if not seller.keeps_taxes:
        return []

    read = Month(year, number)

    return _taxed_in(_sold(seller), read.date, read.ends)


def applies(seller: Seller) -> bool:
    """Whether the seller files VAT-UE returns, as far as this can tell: registered for VAT-UE, with
    a VAT-UE kept here, or with an invoice issued to an EU business, here or elsewhere."""
    if not seller.keeps_taxes:
        return False

    return (
        seller.vat_ue_registered_from is not None
        or seller.vat_ue_returns.exists()
        or _sold(seller).filter(state__in=Invoice.ISSUED_STATES).exists()
        or bool(_entries_to_eu_businesses(seller))
    )


def rows(seller: Seller, year: int, number: int) -> tuple[Row, ...]:
    """The month's rows, in order.

    Raises UnfilableError, with a sentence naming what stands in the way, for a month this cannot
    state (`refusal`).
    """
    read = month(seller, year, number)
    reason = refusal(seller, read)
    if reason:
        raise UnfilableError(reason)

    return read.rows


def refusal(seller: Seller, read: Month) -> str:
    """Why the month cannot be produced as stated, or nothing where it can: a period the forms do
    not take, a detail of the seller's missing, or an invoice that stands in the way."""
    return _unfilable(seller, read.year, read.month) or (read.refusals[0] if read.refusals else "")


def has_form(year: int, month: int) -> bool:
    """Whether the forms take the month."""
    return FIRST_MONTH <= (year, month) <= LAST_MONTH


def _unfilable(seller: Seller, year: int, month: int) -> str:
    """Why no document for the month can be rendered, or nothing: a period the forms do not take,
    or a detail of the seller's the form names it by that is missing."""
    if not has_form(year, month):
        return f"VAT-UE for {Month(year, month).name} can't be produced here. File it in e-Urząd Skarbowy."

    missing = seller.missing_for_vat_ue
    if missing:
        return f"Enter the seller's {listed(missing)}."

    return ""


def recheck(rows: Iterable[Line]) -> None:
    """Ask VIES again about each row's VAT number, as the month's next return is produced, and keep
    each answer on the buyers whose number it is, so the month reads it. A number already answered
    today is not asked about again (`vies.check`).

    Run outside any transaction: VIES may take seconds to answer. Once it has taken `vies.TIMEOUT` in
    all, the rest are kept as not answered, so a month of many buyers does not hold one of the few
    threads that answer everyone for that long each. A buyer saved or checked by another request
    meanwhile keeps what that one stored.
    """
    until = time.monotonic() + vies.TIMEOUT
    for line in rows:
        holders = _holders(line.row, line.invoices)
        if not holders:
            continue

        # The one with VIES's last answer, which no answer now may leave standing (`vies.check`).
        first = line.vies_check if line.vies_check in holders else holders[0]
        unchanged = [_as_read(buyer) for buyer in holders]
        vies.check(first, within=until - time.monotonic())
        answer = {field: getattr(first, field) for field in vies.FIELDS}
        for buyer in unchanged:
            buyer.update(**answer)


def _as_read(buyer: Buyer) -> QuerySet[Buyer]:
    """The buyer, as long as its tax number and VIES's answer are the ones it was read with."""
    read = {field: getattr(buyer, field) for field in ("country", "tax_id", *vies.FIELDS)}

    return Buyer.objects.filter(pk=buyer.pk, **read)


def changes(filed: Iterable[Row], now: Iterable[Row]) -> tuple[Change, ...]:
    """What a VAT-UEK states to take the month from what was filed to what it is now: a row for
    every buyer's number whose total differs, with both halves where it is in both, in order.

    A number changed is one row taken off and one added: the form keys each half on its own, and
    which old number became which new one is nothing a VAT-UEK has to say.
    """
    before = {(row.country, row.number): row for row in filed}
    after = {(row.country, row.number): row for row in now}

    return tuple(
        Change(filed=before.get(key), now=after.get(key))
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    )


def render(seller: Seller, year: int, month: int, rows: Sequence[Row]) -> bytes:
    """Render a month as its VAT-UE, stating these rows.

    Raises UnfilableError for a month the forms do not take, or a seller the form cannot name.
    """
    form = FORMS[Purpose.FIRST]
    root, positions = _document(form, seller, year, month)
    for row in rows:
        group = etree.SubElement(positions, _name(form, "Grupa3"))
        _element(group, form, "P_Ua", row.country)
        _element(group, form, "P_Ub", row.number)
        _element(group, form, "P_Uc", str(row.amount))

    return _written(root, form)


def render_correction(seller: Seller, year: int, month: int, filed: Sequence[Row], rows: Sequence[Row]) -> bytes:
    """Render a month's VAT-UEK, taking it from the rows filed to these.

    Raises UnfilableError for a month the forms do not take, a seller the form cannot name, or
    rows that are what was filed, which leave nothing to correct.
    """
    corrected = changes(filed, rows)
    if not corrected:
        message = f"VAT-UE for {Month(year, month).name} is already filed, and nothing has changed since."
        raise UnfilableError(message)

    form = FORMS[Purpose.CORRECTION]
    root, positions = _document(form, seller, year, month)
    for change in corrected:
        group = etree.SubElement(positions, _name(form, "Grupa3"))
        for half, row in (("B", change.filed), ("J", change.now)):
            if row is not None:
                _element(group, form, f"P_U{half}a", row.country)
                _element(group, form, f"P_U{half}b", row.number)
                _element(group, form, f"P_U{half}c", str(row.amount))

    return _written(root, form)


def validate(xml: bytes) -> None:
    """Check a VAT-UE or a VAT-UEK against the schema of the form it is.

    Raises SchemaValidationError describing every violation found.
    """
    form = _form_of(xml)
    schema.validate(xml, name=form.schema, what=form.system_code)


def purpose_of(xml: bytes) -> str:
    """What a document was produced as, which is the form its namespace names."""
    form = _form_of(xml)

    return next(purpose for purpose, each in FORMS.items() if each is form)


def rows_of(xml: bytes) -> tuple[Row, ...]:
    """The rows a VAT-UE states, read back off it."""
    return tuple(row for row in (_row(group, "") for group in _groups(xml)) if row is not None)


def changes_of(xml: bytes) -> tuple[Change, ...]:
    """The rows a VAT-UEK states, read back off it."""
    return tuple(Change(filed=_row(group, "B"), now=_row(group, "J")) for group in _groups(xml))


def filename(nip: str, year: int, month: int, purpose: str) -> str:
    """What the downloaded document is called."""
    return f"{FORMS[purpose].code}-{nip}-{year}-{month:02}.xml"


def due_on(year: int, month: int, holidays: Container[datetime.date]) -> datetime.date:
    """The day the month's VAT-UE is due: the 25th of the month after, moved off a weekend or a day
    off (art. 12 § 5 of the Ordynacja podatkowa, an informacja being a deklaracja under its art. 3
    pkt 5)."""
    from wad.obligations import working_day  # obligations reads the months here

    ends = Month(year, month).ends

    return working_day(ends.replace(day=DUE_DAY), holidays)


def latest_filed(documents: Iterable[VatUeReturn]) -> VatUeReturn | None:
    """The month's latest filed document, which states what the month stands at with the tax
    office: the latest filed, then the latest made (`VatUeReturn.LATEST_FILED`)."""
    filed = sorted(
        (document for document in documents if document.is_filed),
        key=lambda document: (document.filed_on, document.created_at),
    )

    return filed[-1] if filed else None


class Status(enum.StrEnum):
    """Where a month's VAT-UE stands."""

    # Nothing to report: no rows, and nothing filed to correct.
    NOTHING = "nothing"
    # Rows and nothing filed: before the month is over, by its due date, or after it.
    NOT_DUE = "not_due"
    DUE = "due"
    LATE = "late"
    # Filed, and the month is what was filed; or no longer tracked here.
    FILED = "filed"
    # Filed, and the month has changed since: a VAT-UEK is due at once (art. 101).
    CORRECTION = "correction"


@dataclasses.dataclass(frozen=True)
class Standing:
    """Where a month's VAT-UE stands, read off the month and its documents."""

    status: Status
    due_on: datetime.date
    # The month's latest filed document, which says what the month stands at with the tax office.
    filed: VatUeReturn | None

    @property
    def is_settled(self) -> bool:
        """Whether nothing is left to do for the month's VAT-UE."""
        return self.status in {Status.NOTHING, Status.FILED}

    @property
    def is_tracked(self) -> bool:
        """Whether the month is still tracked here: not recorded as corrected elsewhere."""
        return self.filed is None or not self.filed.stops_tracking


def standing(read: Month, documents: Iterable[VatUeReturn], *, due_on: datetime.date, today: datetime.date) -> Standing:
    """Where the month's VAT-UE stands: settled by its latest filed document, while that states the
    rows the month has now and no sale is missing from them (`Month.incomplete`), or by one that
    stopped the month being tracked here.

    A month with a refusal standing in its way owes a return though no row can be stated yet.
    """
    filed = latest_filed(documents)
    if filed is not None:
        corrected = filed.stops_tracking or (kept(filed.rows) == read.rows and not read.incomplete)
        status = Status.FILED if corrected else Status.CORRECTION
    elif not read.rows and not read.refusals:
        status = Status.NOTHING
    elif today < read.ends:
        status = Status.NOT_DUE
    else:
        status = Status.DUE if today <= due_on else Status.LATE

    return Standing(status=status, due_on=due_on, filed=filed)


def standings(
    seller: Seller, year: int, holidays: Container[datetime.date], today: datetime.date
) -> dict[int, tuple[Month, Standing]]:
    """The year's months that have or had a VAT-UE to file, by number, each read and where it
    stands: those with services to EU businesses or a return kept for them, but for one with
    nothing to report and no return, and one before the seller's first month in Work Another Day
    with no return kept, which was filed elsewhere."""
    read = months(seller, year)
    documents: dict[int, list[VatUeReturn]] = defaultdict(list)
    for document in seller.vat_ue_returns.filter(year=year):
        documents[document.month].append(document)

    kept_from = seller.taxes_from
    found = {}
    for number in sorted(read.keys() | documents.keys()):
        each = read.get(number, Month(year, number))
        if kept_from is not None and each.date < kept_from and not documents[number]:
            continue

        where = standing(each, documents[number], due_on=due_on(year, number, holidays), today=today)
        if where.status is not Status.NOTHING or documents[number]:
            found[number] = (each, where)

    return found


def owes(seller: Seller, year: int, today: datetime.date) -> bool:
    """Whether a month of the year has a VAT-UE or a VAT-UEK left to file, whenever it is due."""
    return any(not where.is_settled for _, where in standings(seller, year, (), today).values())


def uninvoiced(seller: Seller, read: Month) -> list[Contract]:
    """The contracts with an EU business that ran in the month, invoice here, and have no invoice
    for it: a return produced before they are issued would leave a buyer out."""
    contracts = Contract.objects.filter(
        ~Q(buyer__tax_id="") | Q(buyer__is_business=True), seller=seller, buyer__country__in=REPORTED
    )

    return without_invoice(contracts, read.date, read.ends)


def without_invoice(contracts: QuerySet[Contract], start: datetime.date, end: datetime.date) -> list[Contract]:
    """Those of these contracts that ran in the month from `start` up to `end`, invoice here, and
    have no invoice for it."""
    ran = contracts.filter(invoicing_enabled=True, start_date__lt=end, end_date__gte=start)

    return [
        contract
        for contract in ran.order_by("name")
        if not contract.invoices.filter(corrects__isnull=True, period_end__gte=start, period_end__lt=end).exists()
    ]


def by_tax_month(invoices: QuerySet[Invoice], year: int) -> dict[int, list[Invoice]]:
    """The invoices and corrections each month of the year has to state or refuse, by its number: one
    paid in an earlier month than its period ended in is in both (`_tax_dates`)."""
    by_month: dict[int, list[Invoice]] = defaultdict(list)
    for invoice in _taxed_in(invoices, datetime.date(year, 1, 1), datetime.date(year + 1, 1, 1)):
        for number in {day.month for day in _tax_dates(invoice) if day.year == year}:
            by_month[number].append(invoice)

    return by_month


def _tax_dates(invoice: Invoice) -> tuple[datetime.date, ...]:
    """The days that put an invoice in a month: its VAT date, and the day it was paid where that
    came before its period ended, the payment being taxed on that day (art. 19a ust. 8)."""
    if _paid_early(invoice):
        return (invoice.paid_on, invoice.vat_date)  # ty: ignore[invalid-explicit-return]

    return (invoice.vat_date,)


def _paid_early(invoice: Invoice) -> bool:
    """Whether an invoice was paid before the period it bills ended."""
    return not invoice.is_correction and invoice.paid_on is not None and invoice.paid_on < invoice.period_end


def _taxed_in(invoices: QuerySet[Invoice], start: datetime.date, end: datetime.date) -> list[Invoice]:
    """Those of these invoices and corrections, whatever their state, with one of their `_tax_dates`
    from `start` up to `end`.

    An invoice's VAT date is the end of its period. A correction's is its own issue date, or
    the one of the document it corrects, which ended its period before the correction was issued:
    either way no later than the day it was issued, so one issued before `start` is not one of
    these. (An invoice is issued before its period ends only in the period's last month, so its
    correction is not issued before `start` either. Under DEBUG it can be, and its month is refused
    for it whatever its corrections are.)
    """
    period = (
        Q(corrects__isnull=True, period_end__gte=start, period_end__lt=end)
        | Q(corrects__isnull=True, period_end__gte=end, paid_on__gte=start, paid_on__lt=end)
        | Q(corrects__isnull=False, issue_date__gte=start)
    )
    found = invoices.filter(period).select_related("buyer", "contract", "corrects__corrects")

    return [
        invoice
        for invoice in found.order_by("period_end", "number")
        if any(start <= day < end for day in _tax_dates(invoice))
    ]


def _sold(seller: Seller) -> QuerySet[Invoice]:
    """The seller's invoices and corrections to businesses in the EU, whatever their state: to a buyer
    with a tax number, or one said to be a business without it, which a VAT-UE can't state."""
    return Invoice.objects.filter(
        ~Q(buyer_tax_id="") | Q(buyer_is_business=True),
        seller=seller,
        seller_country=POLAND,
        buyer_country__in=REPORTED,
    )


def _entries_to_eu_businesses(seller: Seller) -> list[RegisterEntry]:
    """The invoices `issued_elsewhere` to businesses in the EU, by the buyer's country, or by its VAT
    number for an entry kept without one, from before the form asked for it."""
    entries = issued_elsewhere(seller).filter(buyer_country__in=(*REPORTED, "")).exclude(buyer_tax_id="")

    return [entry for entry in entries if entry.buyer_country or is_prefixed_vat_number(entry.buyer_tax_id)]


def issued_elsewhere(seller: Seller) -> QuerySet[RegisterEntry]:
    """The invoices and corrections issued elsewhere and added to the register, each in the month of
    its revenue date."""
    return seller.register_entries.filter(kind=RegisterEntry.Kind.DOCUMENT, issued_elsewhere=True)


def issued_elsewhere_reason(document: str, instruction: str) -> str:
    """What a month says of an invoice issued elsewhere, whose VAT dates and amounts nothing here
    records."""
    return f"Invoice {document} was issued elsewhere. {instruction}"


def _entered(seller: Seller, year: int) -> dict[int, list[str]]:
    """The numbers of the invoices to EU businesses issued elsewhere in the year (`issued_elsewhere`),
    by month. Nothing for a seller whose taxes are not kept here."""
    entered: dict[int, list[str]] = defaultdict(list)
    if seller.keeps_taxes:
        for entry in _entries_to_eu_businesses(seller):
            if entry.revenue_date.year == year:
                entered[entry.revenue_date.month].append(entry.document)

    return entered


def _month(year: int, number: int, invoices: list[Invoice], entered: list[str]) -> Month:
    """A month read off its invoices to EU businesses: the rows, and each invoice standing in the way.

    What stands in the way, by invoice: one not issued yet, one whose VAT number is not one of its
    member state's or is missing, one to a buyer in Monaco, and the three whose date or amount the VAT act would
    put elsewhere - issued or paid before its period ended, or a price raised for a later event.
    Then every issued one still without a PLN figure, together, and each issued elsewhere
    (`entered`). Then, by row, a VAT number VIES last said is not valid,
    which a VAT-UE may not report (art. 100 ust. 8 pkt 2): the invoice keeps the number it was
    issued with, so the month goes elsewhere, unless VIES says otherwise when the buyer is saved
    again. And a number no buyer of the row has any longer, changed since the invoice, which
    VIES's answer cannot be kept for, most likely because it was wrong.
    """
    waits: list[str] = []
    elsewhere: list[str] = []
    unconverted: list[Invoice] = []
    stated: list[Invoice] = []
    for invoice in invoices:
        if waiting := waited_on(invoice):
            waits.append(waiting)
        elif reason := filed_elsewhere(invoice, FILE_ELSEWHERE):
            elsewhere.append(reason)
        elif invoice.revenue_pln is None:
            unconverted.append(invoice)
        else:
            stated.append(invoice)

    if unconverted:
        waits.append(unconverted_wait("invoice", unconverted))
    elsewhere += [issued_elsewhere_reason(document, FILE_ELSEWHERE) for document in entered]

    # An invoice and a credit note for its mistake in the same month come to nothing, and a row of
    # nothing reports nothing.
    rows = tuple(line for line in lines(stated) if line.row.amount)
    paid_in_advance = any(
        (invoice.revenue_date.year, invoice.revenue_date.month) != (year, number) for invoice in invoices
    )
    unstatable = any(
        invoice.is_issued and (invoice.buyer_country == MONACO or not invoice.buyer_tax_id) for invoice in invoices
    )

    return Month(
        year=year,
        month=number,
        lines=rows,
        waits=tuple(waits),
        elsewhere=tuple(elsewhere),
        unconfirmed=unconfirmed(rows, FILE_ELSEWHERE),
        sold=bool(entered) or any(invoice.is_issued for invoice in invoices),
        incomplete=bool(entered) or paid_in_advance or unstatable,
    )


def lines(stated: Iterable[Invoice]) -> tuple[Line, ...]:
    """The rows these issued invoices come to, those to EU businesses among them, in order. One whose
    amount comes to 0 is not a VAT-UE's, but a JPK_V7M states its invoices all the same."""
    grouped: dict[tuple[str, str], list[Invoice]] = defaultdict(list)
    for invoice in stated:
        if invoice.buyer_country in MEMBER_STATES:
            grouped[_key(invoice)].append(invoice)

    rows = []
    for (country, vat_number), billed in sorted(grouped.items()):
        amount = int(whole_zlote(sum((invoice.revenue_pln for invoice in billed), decimal.Decimal(0))))  # ty: ignore[no-matching-overload]
        buyers = tuple(dict.fromkeys(invoice.buyer_name for invoice in billed))
        row = Row(country, vat_number, amount)
        rows.append(Line(row=row, buyers=buyers, invoices=tuple(billed), vies_check=_vies_check(row, billed)))

    return tuple(rows)


def unconfirmed(rows: Iterable[Line], instruction: str) -> tuple[str, ...]:
    """Why the VAT numbers of these rows send their month to be filed elsewhere: one VIES last said is
    not valid, or one no buyer has any longer. Every reason ends with `instruction`, which says what to
    file and where."""
    reasons = []
    for line in rows:
        first, checked = line.invoices[0], line.vies_check
        if not _holders(line.row, line.invoices):
            reasons.append(
                Reason(t"The VAT number of {first.buyer_name} changed after invoice {first} was issued. {instruction}")
            )
        elif checked is not None and checked.vies_result == ViesResult.NOT_VALID:
            reasons.append(f"The VAT number of {checked.name} is not valid in VIES. {instruction}")

    return tuple(reasons)


def unconverted_wait(what: str, documents: list[Invoice] | list[Purchase]) -> Reason:
    """What a month says of the documents of it that have no PLN figure yet."""
    return Reason(t"No PLN amount yet for {what}{'s' if len(documents) > 1 else ''} {documents}.")


def waited_on(invoice: Invoice) -> str:
    """Why this invoice stops its month from being produced until it is issued or deleted, or
    nothing."""
    if invoice.is_in_flight:
        return Reason(t"Invoice {invoice} is still being sent to KSeF. Try again in a few minutes.")

    if not invoice.is_issued:
        return Reason(t"Issue or delete invoice {invoice} first.")

    return ""


def filed_elsewhere(invoice: Invoice, instruction: str) -> str:
    """Why this issued invoice sends its month to be filed elsewhere, or nothing. Every reason ends
    with `instruction`, which says what to file and where.

    The rate is the invoice date's where the invoice came first (art. 31a ust. 2), and the tax point and
    the rate a payment's where it came first (art. 19a ust. 8). In PLN there is no rate, so only a payment
    in an earlier month changes what is filed. A price raised for a later event goes into the month the
    event arose in, which nothing here records.
    """
    converted = invoice.currency != "PLN"
    reasons = (
        (invoice.buyer_country == MONACO, t"Invoice {invoice} is to a buyer in Monaco. {instruction}"),
        (
            invoice.buyer_country in MEMBER_STATES and not invoice.buyer_tax_id,
            t"The buyer on invoice {invoice} has no tax number. {instruction}",
        ),
        (
            invoice.buyer_country in MEMBER_STATES
            and bool(vat_number_refusal(invoice.buyer_country, invoice.buyer_tax_id)),
            t"The buyer's VAT number on invoice {invoice} has the wrong format. {instruction}",
        ),
        (
            converted and not invoice.is_correction and invoice.issue_date < invoice.period_end,
            t"Invoice {invoice} was issued before the end of the period it bills. {instruction}",
        ),
        (
            _paid_early(invoice) and (converted or invoice.paid_on < invoice.period_end.replace(day=1)),  # ty: ignore[unsupported-operator]
            t"Invoice {invoice} was paid before the end of the period it bills. {instruction}",
        ),
        (
            invoice.follows_later_event and invoice.gross_pln is not None and invoice.gross_pln > 0,
            t"Correction {invoice} raises the price because of a later event. {instruction}",
        ),
    )

    return next((Reason(reason) for applies, reason in reasons if applies), "")


def _vies_check(row: Row, invoices: Iterable[Invoice]) -> Buyer | None:
    """Of the invoices' buyers, the one whose last check in VIES was of the row's number: of several,
    the latest VIES answered for, or the latest checked where it answered for none."""
    number = f"{row.country}{row.number}"
    checked = [buyer for buyer in _buyers(invoices) if buyer.vies_number == number and buyer.vies_checked_on]
    if not checked:
        return None

    return max(checked, key=lambda buyer: (buyer.vies_result != ViesResult.NOT_ANSWERED, buyer.vies_checked_on))


def _buyers(invoices: Iterable[Invoice]) -> list[Buyer]:
    """The buyers the invoices were drawn up for, as they are now, each once."""
    return list({invoice.buyer.pk: invoice.buyer for invoice in invoices if invoice.buyer is not None}.values())


def _holders(row: Row, invoices: Iterable[Invoice]) -> list[Buyer]:
    """The invoices' buyers whose VAT number is still the row's, which VIES's answer for it is kept on."""
    number = f"{row.country}{row.number}"

    return [buyer for buyer in _buyers(invoices) if vies.applies(buyer) and vies.number(buyer) == number]


def _key(invoice: Invoice) -> tuple[str, str]:
    """The row an invoice goes into: its buyer's member state and VAT number."""
    return stated_number(invoice.buyer_country, invoice.buyer_tax_id)


def stated_number(country: str, number: str) -> tuple[str, str]:
    """A member state as a VAT prefix, and a VAT number of it without its prefix, spacing or
    punctuation, in capitals, as P_Ub takes it."""
    return vat_prefix(country), bare_vat_number(country, number).upper()


def _document(form: Form, seller: Seller, year: int, month: int) -> tuple[etree._Element, etree._Element]:
    """The document up to its rows: the header, the taxpayer and the empty PozycjeSzczegolowe, which
    is returned for the rows to go into."""
    reason = _unfilable(seller, year, month)
    if reason:
        raise UnfilableError(reason)

    root = etree.Element(_name(form, "Deklaracja"), nsmap={None: form.namespace, "etd": TYPES})

    header = etree.SubElement(root, _name(form, "Naglowek"))
    _element(header, form, "KodFormularza", form.code, kodSystemowy=form.system_code, wersjaSchemy=form.schema_version)
    _element(header, form, "WariantFormularza", VARIANT)
    _element(header, form, "Rok", str(year))
    # A byte, written without a leading zero.
    _element(header, form, "Miesiac", str(month))
    _element(header, form, "CelZlozenia", FILED)
    _element(header, form, "KodUrzedu", seller.kod_urzedu)

    # The taxpayer by NIP, never PESEL, and no address: the form asks for none.
    taxpayer = etree.SubElement(root, _name(form, "Podmiot1"), rola="Podatnik")
    person = etree.SubElement(taxpayer, f"{{{TYPES}}}OsobaFizyczna")
    for name, value in (
        ("NIP", seller.nip),
        ("ImiePierwsze", seller.first_name),
        ("Nazwisko", seller.last_name),
        ("DataUrodzenia", seller.date_of_birth.isoformat()),  # ty: ignore[missing-union-attribute]
    ):
        etree.SubElement(person, f"{{{TYPES}}}{name}").text = schema.writable(value)

    positions = etree.SubElement(root, _name(form, "PozycjeSzczegolowe"))

    return root, positions


def _written(root: etree._Element, form: Form) -> bytes:
    """The document closed with its Pouczenie, the KKS warning, and written out."""
    _element(root, form, "Pouczenie", POUCZENIE)

    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _form_of(xml: bytes) -> Form:
    """The form a document is, read off its namespace.

    Raises ValueError for a document that is neither form.
    """
    namespace = etree.QName(etree.fromstring(xml, schema.parser())).namespace

    form = next((form for form in FORMS.values() if form.namespace == namespace), None)
    if form is None:
        message = f"No VAT-UE form is kept here for the namespace {namespace}."
        raise ValueError(message)

    return form


def _groups(xml: bytes) -> list[etree._Element]:
    root = etree.fromstring(xml, schema.parser())
    namespace = etree.QName(root).namespace

    return root.findall(f"{{{namespace}}}PozycjeSzczegolowe/{{{namespace}}}Grupa3")


def _row(group: etree._Element, half: str) -> Row | None:
    """One half of a VAT-UEK's row ("B" as filed, "J" as it should be), or a VAT-UE's row (no
    half), or nothing where the group has none."""
    namespace = etree.QName(group).namespace
    country = group.findtext(f"{{{namespace}}}P_U{half}a")
    if country is None:
        return None

    number = group.findtext(f"{{{namespace}}}P_U{half}b") or ""
    amount = group.findtext(f"{{{namespace}}}P_U{half}c") or "0"

    return Row(country, number, int(amount))


def _name(form: Form, local: str) -> str:
    return f"{{{form.namespace}}}{local}"


def _element(parent: etree._Element, form: Form, name: str, text: str, **attributes: str) -> etree._Element:
    child = etree.SubElement(parent, _name(form, name), attributes)
    child.text = schema.writable(text)
    return child
