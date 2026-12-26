"""A month's invoice while it is a draft: drawing it up, saving its form, and discarding it.

Create invoice, the draft's form and Delete on the invoice's page make these changes here, and
so do the MCP tools, so each rule a change is held to is written once. A change refused raises
`InvoiceInputError` with the sentence saying why, and leaves the invoice as it was.
"""

from __future__ import annotations

import calendar
import datetime
import decimal
import re
from typing import TYPE_CHECKING, NamedTuple

from django.conf import settings
from django.db import transaction
from django.http import QueryDict

from wad import figures, lengths, vat
from wad.calendar_utils import today_in_poland, worked_days, worked_in
from wad.countries import bare_vat_number
from wad.currencies import CURRENCY_CODES
from wad.invoicing import (
    InvoiceInputError,
    NumberTakenError,
    compact_iban,
    next_number,
    number_taken,
    party_snapshot,
    record_revenue,
    sale_refusal,
    states_old_basis,
    valid_iban,
    vat_treatment,
)
from wad.ksef.fa3 import MAX_DESCRIPTION_LENGTH
from wad.ksef.invoice import CONSTRUCTION_REFUSAL, VatTreatment
from wad.models import POLAND, Buyer, Invoice, InvoiceLine, LineUnit, RegisterEntry, Seller
from wad.vatue import REPORTED

if TYPE_CHECKING:
    from collections.abc import Sequence

    from wad.models import Contract


# What the quantity and price columns can hold, so a submission too large for them is
# refused with a sentence rather than a database error.
MAX_QUANTITY = decimal.Decimal(10) ** 6 - 1
MAX_UNIT_PRICE = decimal.Decimal(10) ** 12 - 1
# The most lines an invoice or a correction is saved with. An invoice already stored with more still
# opens, prints and is corrected.
MAX_LINES = 100
TOO_MANY_LINES = f"An invoice can have up to {MAX_LINES} lines."


# The days a first invoice gives to pay, there being no invoice before it to take its terms from.
DEFAULT_PAYMENT_TERMS = 30
# What a first invoice is raised in for a contract that states no currency: to a buyer abroad, and to one
# in Poland from a seller there.
DEFAULT_CURRENCY = "EUR"
DOMESTIC_CURRENCY = "PLN"
# A line's quantity as a month's first line takes it from the calendar: to the hundredth.
QUANTITY_STEP = decimal.Decimal("0.01")


class DraftLine(NamedTuple):
    """One billed item as a form or a new draft states it."""

    description: str
    quantity: decimal.Decimal
    unit_net_price: decimal.Decimal
    unit: str


def drafted(contract: Contract, month_start: datetime.date) -> tuple[dict[str, object], list[DraftLine]]:
    """What a month's new draft says before anybody edits it, and its lines.

    The payment note, the bank details and the payment terms are the same most months, and they
    are already recorded on the contract's last invoice, so they are read back from it.

    What the contract states outranks what was billed last. The rate and the currency are terms
    of the engagement rather than details of a month, so one changed on the contract is what the
    next invoice is raised at without anybody retyping it - and the first invoice of a contract,
    with nothing behind it to read, starts from them too. A contract that states neither leaves
    last month's standing.

    The rate reaches the first line, which is the month's own work: its quantity is what the
    calendar counts, in the contract's unit. A line added beside it bills something else in a unit
    and at a price of its own, and the contract's rate stamped onto an expense would read as an
    ordinary carry-over while overcharging it.

    That line keeps the description it had last month. Where the contract's time is not tracked, there
    is no such line: every one carries over whole, and the first invoice starts with an empty one. In
    each description, the last invoice's month becomes this one where it is written as "November 2026"
    (`_moved_on`).

    Figures carry over only while the currency does. A contract billing in something other than
    what the last invoice was raised in leaves last month's prices at nothing rather than
    restating them in a currency they were never agreed in, so they are entered again against
    the currency they now mean.

    Corrections are passed over. One carries the lines of the invoice it corrects rather than a
    month's own, so a month starting from one would start from a figure that was withdrawn.
    """
    last = (
        contract.invoices.filter(corrects__isnull=True).order_by("-period_start", "-issue_date", "-created_at").first()
    )
    first_currency = DOMESTIC_CURRENCY if contract.domestic else DEFAULT_CURRENCY
    currency = contract.currency or (last.currency if last is not None else first_currency)
    restated = last is not None and currency != last.currency

    carried = (
        [
            DraftLine(
                _moved_on(line.description, last.period_start, month_start),
                line.quantity,
                decimal.Decimal(0) if restated else line.unit_net_price,
                line.unit,
            )
            for line in last.lines.all()
        ]
        if last is not None
        else []
    )
    lines = carried or [DraftLine("", decimal.Decimal(0), decimal.Decimal(0), contract.line_unit)]

    if contract.tracks_time:
        # Without a rate on the contract, last month's price stands, but only one of the same unit.
        last_price = lines[0].unit_net_price if lines[0].unit == contract.unit else decimal.Decimal(0)
        worked = decimal.Decimal(str(worked_in(contract, month_start.year, month_start.month)))
        lines[0] = DraftLine(
            lines[0].description,
            worked.quantize(QUANTITY_STEP, rounding=decimal.ROUND_HALF_UP),
            contract.rate if contract.rate is not None else last_price,
            contract.unit,
        )

    # The terms a due date was given, as the gap between it and the issue date.
    terms = (last.due_date - last.issue_date).days if last is not None and last.due_date else DEFAULT_PAYMENT_TERMS
    today = today_in_poland()

    return {
        "currency": currency,
        "issue_date": today,
        "due_date": today + datetime.timedelta(days=terms),
        "vat_note": last.vat_note if last is not None else "",
        "account_holder": last.account_holder if last is not None else "",
        "iban": last.iban if last is not None else "",
        "bic": last.bic if last is not None else "",
    }, lines


def _moved_on(description: str, last: datetime.date, month: datetime.date) -> str:
    """A line's description with the last invoice's month made this one, where it is written as "November
    2026". A day before it ("1-30 November 2026", "15th of November 2026") makes it a date, which is left as
    it is: moved, it would name a day nobody worked, or one that does not exist."""
    dated = rf"\b((?:0?[1-9]|[12]\d|3[01])(?:(?:st|nd|rd|th)(?:\s+of)?)?\s+)?{last:%B %Y}\b"

    return re.sub(dated, lambda found: found[0] if found[1] else f"{month:%B %Y}", description)


def ensure_invoiced_here(contract: Contract) -> None:
    """Refuse a contract whose months are not invoiced here: invoicing off, or a buyer whose invoices
    can't be issued here (`sale_refusal`)."""
    if not contract.invoicing_enabled:
        message = "Invoicing is off for this contract."
        raise InvoiceInputError(message)
    if refusal := sale_refusal(contract):
        raise InvoiceInputError(refusal)


def create(contract: Contract, year: int, month: int, *, confirmed: bool = False) -> Invoice:
    """Draw up a month's invoice as a draft, of a contract `ensure_invoiced_here` lets through.

    Numbered next in the month's series, dated today and filled in from the contract and its last
    invoice (`drafted`). A month that already has a draft gets that one back instead, so pressed
    twice, or asked twice, Create invoice does not draw up a second draft under the next number. A
    month invoiced and issued can still have another drawn up beside it.

    Raises InvoiceInputError for a month the contract has nothing to invoice for, each reason
    a sentence of its own. A month before the seller's first month here was invoiced elsewhere
    (`Seller.handled_elsewhere`), and one of construction with VAT has to be
    (`Contract.has_taxed_construction`). One whose invoice is in the register (`is_registered`) is invoiced
    again only once that is `confirmed`, as the entry may be for something else. A draft drawn up for any of
    them before still opens.
    """
    month_start = _month_start(year, month)
    if _months_draft(contract, month_start) is None:
        message = ""
        if contract.seller.handled_elsewhere(month_start):
            message = f"{month_start:%B %Y} was invoiced elsewhere."
        elif contract.has_taxed_construction(month_end(year, month)):
            message = f"{CONSTRUCTION_REFUSAL} Issue this one elsewhere, then add it on the Register tab."
        elif not confirmed and is_registered(contract, month_start):
            message = f"{month_start:%B %Y} is already in the register."
        if message:
            raise InvoiceInputError(message)

    fields, lines = drafted(contract, month_start)

    return draw_up(contract, month_start, fields, lines, reopen_draft=True)


def draw_up(
    contract: Contract,
    month: datetime.date,
    fields: dict[str, object],
    lines: Sequence[DraftLine],
    *,
    reopen_draft: bool = False,
) -> Invoice:
    """Store a month's invoice as a draft, with its parties as they stand, and convert its revenue.

    `fields` are its own columns: dates, currency and payment details. Create invoice draws one up
    this way, and so do the seed and the tests, so a seeded document is one somebody could have
    drawn up. Raises InvoiceInputError for a month the contract has nothing to invoice for.

    Numbered next in the month's series unless `fields` names a number (only the test factory's
    do), inside the transaction that stores it: that takes the write lock as it begins, so two drawn
    up at once cannot both read the same number as the next. With `reopen_draft`, a month that
    already has a draft gets that one back instead, looked for under the same lock, so two drawn up
    at once cannot both find none.
    """
    with transaction.atomic():
        # Before the month is checked, so a draft its contract's dates have since left out still opens.
        existing = _months_draft(contract, month) if reopen_draft else None
        if existing is not None:
            return existing

        period_start, period_end = _invoiceable_period(contract, month.year, month.month)
        if "number" not in fields:
            fields = {**fields, "number": next_number(contract.user, month)}
        record = Invoice(
            contract=contract,
            user=contract.user,
            period_start=period_start,
            period_end=period_end,
            seller=contract.seller,
            buyer=contract.buyer,
            # Copied in like the parties are, and for the same reason: a JPK_EWP row states the
            # rate its revenue was taxed at, so an invoice has to keep the rate that was in force
            # for it rather than whatever the contract says years later.
            **contract.rate_fields,
            **fields,
            **_parties_now(contract.seller, contract.buyer),
        )
        record.vat_treatment = vat_treatment(record)
        record.save()
        _replace_lines(record, lines)

    # After the lines, because the revenue being converted is their total.
    record_revenue(record)

    return record


def _months_draft(contract: Contract, month: datetime.date) -> Invoice | None:
    """The month's latest draft of this contract, corrections aside, or nothing."""
    return (
        contract.invoices.filter(
            corrects__isnull=True,
            state=Invoice.State.DRAFT,
            period_start__year=month.year,
            period_start__month=month.month,
        )
        .order_by("-created_at")
        .first()
    )


def invoiced_elsewhere(contract: Contract, month: datetime.date) -> bool:
    """Whether `month`, its first day, is invoiced elsewhere: always (`Contract.invoiced_elsewhere`), or as
    far as the register shows (`is_registered`)."""
    return contract.invoiced_elsewhere(month) or is_registered(contract, month)


def is_registered(contract: Contract, month: datetime.date) -> bool:
    """Whether the register has the invoice of `month`, its first day, to a buyer in Poland, added while none
    could be issued here."""
    return contract.domestic and contract.seller.keeps_taxes and in_register(contract, month)


def month_invoice(contract: Contract, month: datetime.date) -> Invoice | None:
    """The latest invoice of the contract's month, if any.

    Where the month is invoiced elsewhere (`Contract.invoiced_elsewhere`), the drafts that can't be issued
    here (`sale_refusal`) are passed over for an invoice issued before the buyer or the rate changed. They
    stay on the Invoices list.
    """
    invoices = contract.invoices.filter(
        corrects__isnull=True, period_start__year=month.year, period_start__month=month.month
    )
    elsewhere = contract.invoiced_elsewhere(month)

    return next(
        (
            each
            for each in invoices.prefetch_related("lines", "deliveries").order_by("-created_at")
            if not (elsewhere and each.state == Invoice.State.DRAFT and sale_refusal(each))
        ),
        None,
    )


def in_register(contract: Contract, month: datetime.date) -> bool:
    """Whether the month's invoice to the contract's buyer is in the register: a document dated in
    the month, for more than nothing, naming the buyer's tax number however it was typed. An entry
    names no contract, so one for the buyer counts for each of the seller's contracts with that buyer.

    A buyer without a number can't be told from the others in its country, so its invoice counts as
    entered once the month has as many entries naming the country and no number as such buyers are to be
    invoiced elsewhere for it: this one, and each other with work in it, or whose time is not tracked, and
    no invoice here."""
    country = contract.buyer.country
    entered = contract.seller.register_entries.filter(
        kind=RegisterEntry.Kind.DOCUMENT,
        amount__gt=0,
        revenue_date__year=month.year,
        revenue_date__month=month.month,
    )

    if contract.buyer.tax_id:
        number = bare_vat_number(country, contract.buyer.tax_id)
        numbers = entered.filter(buyer_country__in=("", country)).values_list("buyer_tax_id", flat=True)
        return bool(number) and any(bare_vat_number(country, tax_id) == number for tax_id in numbers)

    unnumbered = entered.filter(buyer_country=country, buyer_tax_id="").count()
    if not unnumbered:
        return False

    unnumbered_buyers = contract.seller.contracts.filter(
        start_date__lte=month_end(month.year, month.month),
        end_date__gte=month,
        buyer__country=country,
        buyer__tax_id="",
        invoicing_enabled=True,
    ).exclude(buyer=contract.buyer)
    others = {
        each.buyer_id
        for each in unnumbered_buyers.select_related("seller", "buyer")
        if (each.to_private_person or each.domestic)
        and month_invoice(each, month) is None
        and (not each.tracks_time or worked_in(each, month.year, month.month))
    }

    return unnumbered > len(others)


def submitted(payload: QueryDict) -> tuple[dict[str, object], list[DraftLine], dict[str, str]]:
    """Read a draft's form into its columns and lines, and what to enter in each field refused.

    The errors are in the order the fields stand on the form, after those for a text too long. The
    parties are not on it: both come from their own rows, as they are copied in when the draft is
    saved.
    """
    errors: dict[str, str] = {}

    # One already used is refused as the draft is saved (`save`), under the write lock.
    number = payload.get("number", "").strip()
    if not number:
        errors["number"] = "Enter the number."

    currency = payload.get("currency", "").strip().upper()
    if currency not in CURRENCY_CODES:
        errors["currency"] = "Choose a currency."

    # An invoice is dated the day it is sent: KSeF treats one dated earlier as issued offline,
    # which needs a certificate and a second QR code this does not produce.
    issue_date = _submitted_date(payload, "issue_date", errors, "Enter the issue date.")
    if issue_date is not None and issue_date != today_in_poland():
        errors["issue_date"] = "Issue date must be today."

    # Not stored: the due date is, which the form moves by the terms. Terms it cannot move it by
    # would leave the date as it was, saved as if they had been applied. Negative ones are what a
    # due date before the issue date reads back as (`form_dates`), and four digits keep the
    # date one the browser can work out.
    if not PAYMENT_TERMS.fullmatch(payload.get("payment_terms", "").strip()):
        errors["payment_terms"] = "Payment terms must be a whole number of days."

    due_date = _submitted_date(payload, "due_date", errors, "Enter the due date.")

    lines = _submitted_lines(payload, errors)

    # The note is sent as an additional description, which FA(3) caps, and the schema rejects the
    # whole invoice for it once the number is spent.
    vat_note = payload.get("vat_note", "").strip()
    if len(vat_note) > MAX_DESCRIPTION_LENGTH:
        errors["vat_note"] = f"Note must be at most {MAX_DESCRIPTION_LENGTH} characters."

    account_holder = payload.get("account_holder", "").strip()
    if not account_holder:
        errors["account_holder"] = "Enter the account holder."

    # The check digits are the only thing that tells a mistyped account number from a real one,
    # and neither KSeF nor the FA(3) schema looks at them: an invoice stating an account nobody
    # can pay into is issued, and unwinding it takes a correction invoice. Stored compact, as the
    # form shows it in fours: saved untouched, it is not an edit.
    iban = compact_iban(payload.get("iban", ""))
    if not iban:
        errors["iban"] = "Enter the IBAN."
    elif not valid_iban(iban):
        errors["iban"] = "Enter a valid IBAN."

    fields = {
        "number": number,
        "currency": currency,
        "issue_date": issue_date,
        "due_date": due_date,
        "vat_note": vat_note,
        "account_holder": account_holder,
        "iban": iban,
        "bic": payload.get("bic", "").strip(),
        "payment_reference": payload.get("payment_reference", "").strip(),
    }
    errors = lengths.refusals(Invoice, fields) | errors

    return fields, lines, errors


def _submitted_date(payload: QueryDict, field: str, errors: dict[str, str], empty: str) -> datetime.date | None:
    """A date the form sent, or nothing, with what to enter where it sent none or no date."""
    value = payload.get(field, "").strip()
    if not value:
        errors[field] = empty
        return None

    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        errors[field] = "Enter a valid date."
        return None


def _submitted_lines(payload: QueryDict, errors: dict[str, str]) -> list[DraftLine]:
    """The billed items the form sent, each field refused under its own id, line-1-quantity say.

    Bounded by `MAX_LINES` and by what their columns can hold. A negative quantity and a negative
    price multiply back into a positive total, so a line nobody meant reads as an ordinary one on
    the finished invoice.
    """
    columns = [payload.getlist(name) for name in ("description", "quantity", "unit", "price")]
    if any(len(column) > MAX_LINES for column in columns):
        errors["lines"] = TOO_MANY_LINES
        return []

    # A line missing a field cannot be told from its neighbours, so none is guessed at.
    if len({len(column) for column in columns}) > 1:
        errors["lines"] = "Each line needs a description, quantity, unit and price."
        return []

    lines = []
    for position, (typed, quantity, unit, price) in enumerate(zip(*columns, strict=True), start=1):
        description = typed.strip()
        if not description:
            errors[f"line-{position}-description"] = "Enter a description."
        elif refusal := lengths.refusals(InvoiceLine, {"description": description}):
            errors[f"line-{position}-description"] = refusal["description"]

        # In the order the fields stand on the form, as the errors are listed.
        counted = submitted_amount(quantity, f"line-{position}-quantity", QUANTITY, errors)
        if unit not in LineUnit:
            errors[f"line-{position}-unit"] = "Choose a unit."
        net_price = submitted_amount(price, f"line-{position}-price", PRICE, errors)

        lines.append(DraftLine(description, counted, net_price, unit))

    if not lines:
        errors["lines"] = "Add a line."

    return lines


class Amount(NamedTuple):
    """What one of a line's figures may be: how it is named, its largest and its places."""

    name: str
    maximum: decimal.Decimal
    places: int


# Payment terms as the form moves the due date by them (static/js/invoice-form.js), or none:
# whole days, at most four digits either way, which keeps the date one the browser can work out.
MAX_PAYMENT_TERMS = 9999
PAYMENT_TERMS = re.compile(r"(?:-?[0-9]{1,4})?")
# What the columns hold, so a figure finer than that is refused rather than rounded into them.
QUANTITY = Amount("quantity", MAX_QUANTITY, 6)
PRICE = Amount("price", MAX_UNIT_PRICE, 2)


def grouped(limit: decimal.Decimal) -> str:
    """A limit as a message states it: "999 999"."""
    return f"{limit:,}".replace(",", " ")


def submitted_number(value: object, field: str, *, maximum: decimal.Decimal | None = None) -> decimal.Decimal:
    """Read a submitted number (`figures.read`), refusing, where `maximum` is given, a negative one
    and one over it."""
    number = figures.read(str(value))
    if number is None:
        message = f"{field} is not a number."
        raise InvoiceInputError(message)

    if maximum is None:
        return number

    if number < 0:
        message = f"{field} cannot be negative."
        raise InvoiceInputError(message)
    if number > maximum:
        message = f"{field} must be at most {grouped(maximum)}."
        raise InvoiceInputError(message)

    return number


def submitted_amount(value: str, field: str, amount: Amount, errors: dict[str, str]) -> decimal.Decimal:
    """A line's quantity or price as the form sent it, nothing where it is refused."""
    value = value.strip()
    if not value:
        errors[field] = f"Enter the {amount.name}."
        return decimal.Decimal(0)

    # A figure is all the form's running total (static/js/invoice-form.js) counts.
    number = figures.read(value)
    if number is None:
        errors[field] = f"Enter the {amount.name} as a number."
    elif number < 0:
        errors[field] = f"Enter a {amount.name} of 0 or more."
    elif number > amount.maximum:
        errors[field] = f"{amount.name.capitalize()} must be at most {grouped(amount.maximum)}."
    elif number != round(number, amount.places):
        errors[field] = f"{amount.name.capitalize()} can have at most {amount.places} decimal places."
    else:
        return number

    return decimal.Decimal(0)


def save(record: Invoice, fields: dict[str, object], lines: list[DraftLine]) -> None:
    """Write a draft's form onto it, with its parties as they now stand.

    Checked and written in one transaction, which takes the write lock as it begins, so a send
    cannot claim the invoice between the check and the write and go out with details this edit
    then replaces. The lines go in the same transaction, so nothing reads the invoice with its
    old lines gone and its new ones not yet written.

    Frozen XML is discarded only when the details actually changed. Rewriting it on every save
    would give each attempt different bytes, and a different digest.

    Raises InvoiceInputError where the invoice is no longer a draft (`ensure_editable`), and
    NumberTakenError, saying so of the number field, where another invoice, or an entry of the
    register kept elsewhere, has its new number: checked here rather than with the form, so two
    saved at once cannot both find it free.
    """
    contract = record.contract

    with transaction.atomic():
        record.refresh_from_db()
        ensure_editable(record)
        if number_taken(record.user, str(fields["number"]), invoice=record):
            message = "That number is already used."
            raise NumberTakenError(message)

        fields = {
            **fields,
            "seller": contract.seller,
            "buyer": contract.buyer,
            **contract.rate_fields,
            **_parties_now(contract.seller, contract.buyer),
        }
        fields["vat_treatment"] = vat_treatment(Invoice(**fields, period_end=record.period_end))
        # An IBAN stored with its spaces is the same account.
        stored = {name: getattr(record, name) for name in fields} | {"iban": compact_iban(record.iban)}
        changed = (
            any(stored[name] != value for name, value in fields.items())
            or lines
            != [(line.description, line.quantity, line.unit_net_price, line.unit) for line in record.lines.all()]
            or states_old_basis(record)
        )
        # Saving a rejected invoice makes it a draft to send again, changed or not: KSeF may have
        # rejected it over a failure of its own or the token, with nothing on it to change. Unchanged,
        # it keeps its frozen XML. A draft was never anything else, so it stays one.
        revert = (
            {"state": Invoice.State.DRAFT, "error": "", "session_state": ""}
            if record.state == Invoice.State.REJECTED
            else {}
        )
        if changed:
            Invoice.objects.filter(pk=record.pk).update(**fields, **revert, xml=None, xml_sha256="", frozen_at=None)
            record.refresh_from_db()
            _replace_lines(record, lines)
        elif revert or record.iban != fields["iban"]:
            # Of an IBAN only the spaces differ: stored compact, so later drafts copy it so, and not an edit.
            Invoice.objects.filter(pk=record.pk).update(iban=fields["iban"], **revert)
            record.refresh_from_db()

    if changed:
        # The currency and the total are both things an edit can move, and each of them moves the
        # conversion. Outside the transaction, because it asks NBP, and the write lock would be
        # held for as long as NBP takes.
        record_revenue(record)


def ensure_editable(record: Invoice) -> None:
    """Refuse an invoice that is no longer the user's own to change: one sent, accepted or issued."""
    if not record.is_editable:
        raise _uneditable(record)


def _uneditable(record: Invoice) -> InvoiceInputError:
    """The refusal of a change to an invoice no longer the user's own to change."""
    return InvoiceInputError(f"Invoice {record.number} {record.state_phrase}.")


def delete(record: Invoice) -> None:
    """Discard an invoice that is still the user's own to change (`ensure_editable`).

    An invoice that has gone out is not ours to remove. KSeF or the buyer holds a copy of
    it, and deleting this one would not undo that.
    """
    ensure_editable(record)

    # Conditional on the state, so a send that claimed it since the check above keeps it.
    deleted, _ = Invoice.objects.filter(pk=record.pk, state__in=Invoice.EDITABLE_STATES).delete()
    if not deleted:
        record.refresh_from_db()
        raise _uneditable(record)


def form_dates(record: Invoice) -> tuple[datetime.date, int | str, datetime.date | None]:
    """The issue date, payment terms and due date a draft's form starts from.

    The issue date starts at today, the day it has to be sent on, and the due date moves with it
    by the terms it was given. Terms the form cannot take (`PAYMENT_TERMS`) are left blank, the
    due date standing as stored.
    """
    today = today_in_poland()
    terms = (record.due_date - record.issue_date).days if record.due_date else DEFAULT_PAYMENT_TERMS
    if abs(terms) > MAX_PAYMENT_TERMS:
        return today, "", record.due_date

    return today, terms, today + datetime.timedelta(days=terms)


def stored_form(record: Invoice) -> QueryDict:
    """A draft's form as it starts (`form_dates`), filled in from the draft: what Save on it unchanged posts."""
    issue_date, terms, due_date = form_dates(record)
    lines = list(record.lines.all())

    form = QueryDict(mutable=True)
    form["number"] = record.number
    form["currency"] = record.currency
    form["issue_date"] = issue_date.isoformat()
    form["payment_terms"] = str(terms)
    form["due_date"] = due_date.isoformat() if due_date else ""
    form.setlist("description", [line.description for line in lines])
    form.setlist("quantity", [str(line.quantity) for line in lines])
    form.setlist("unit", [line.unit for line in lines])
    form.setlist("price", [str(line.unit_net_price) for line in lines])
    form["vat_note"] = record.vat_note
    form["account_holder"] = record.account_holder
    form["iban"] = record.iban
    form["bic"] = record.bic
    form["payment_reference"] = record.payment_reference

    return form


def _invoiceable_period(contract: Contract, year: int, month: int) -> tuple[datetime.date, datetime.date]:
    """The stretch of this contract a month's invoice bills, refusing months that have none.

    Asked when a month's draft is drawn up, rather than only by the pages offering the month: a
    POST can name any month, and where the two disagree, the record is what survives.

    That the month exists is settled first, because neither of the questions after it can be
    put to a month that does not. The overlap is settled before the period is clamped, for
    the same reason: a month the contract never reached would clamp to a period starting
    after it ended, which is not a period at all and cannot be rendered as one.

    Raises InvoiceInputError, which Create invoice reports as a refusal.
    """
    month_start = _month_start(year, month)
    last = month_end(year, month)

    if last < contract.start_date or month_start > contract.end_date:
        message = f"{contract.name} was not running in {month_start:%B %Y}."
        raise InvoiceInputError(message)

    if not can_invoice_month(contract, year, month):
        message = f"{month_start:%B %Y} can't be invoiced yet."
        raise InvoiceInputError(message)

    return max(month_start, contract.start_date), min(last, contract.end_date)


def _month_start(year: int, month: int) -> datetime.date:
    """The first day of a month, refusing a month that does not exist."""
    try:
        return datetime.date(year, month, 1)
    except ValueError as error:
        message = f"{year}-{month} is not a month."
        raise InvoiceInputError(message) from error


def _parties_now(seller: Seller, buyer: Buyer) -> dict[str, object]:
    """The details of an invoice's two parties as stored, to be copied onto it.

    Read inside the transaction that writes the invoice rather than off the rows the request
    loaded, so a party saved meanwhile is copied as saved: its `refresh_drafts` either committed
    before the transaction began and is read here, or runs after it and reaches the draft it
    wrote. Read by the rows the invoice names (`_invoice_fields`), so the copy is of the parties
    it references even where the contract was repointed meanwhile.
    """
    return party_snapshot(Seller.objects.get(pk=seller.pk), Buyer.objects.get(pk=buyer.pk))


def _replace_lines(record: Invoice, lines: Sequence[DraftLine]) -> None:
    """Store an invoice's lines in place of the ones it has."""
    record.lines.all().delete()
    InvoiceLine.objects.bulk_create(
        InvoiceLine(
            invoice=record,
            position=position,
            description=line.description,
            quantity=line.quantity,
            unit=line.unit,
            unit_net_price=line.unit_net_price,
        )
        for position, line in enumerate(lines, start=1)
    )


def month_end(year: int, month: int) -> datetime.date:
    """The last day of a month."""
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, last_day)


def can_invoice_month(contract: Contract, year: int, month: int) -> bool:
    """Whether an invoice of this contract can be generated for this month.

    In production, a month is invoiceable once its work is done (`work_is_done`). In
    development (DEBUG=True) all months are invoiceable so future months can be exercised
    locally.
    """
    return settings.DEBUG or work_is_done(contract, year, month, today_in_poland())


def work_is_done(contract: Contract, year: int, month: int, today: datetime.date) -> bool:
    """Whether the month's last working day on this contract has come, so its invoice bills no day
    still to be worked.

    In days, that is the last one not booked off in full; in hours, the last weekday, or a later
    day with hours logged ahead; where time is not tracked, the last weekday. A month without one,
    and one whose VAT `_needs_whole_month`, wait for the last day the invoice bills: the month's, or
    the contract's where it ends first.
    """
    first = datetime.date(year, month, 1)
    starts, ends = max(first, contract.start_date), min(month_end(year, month), contract.end_date)
    if ends <= today:
        return True
    if first > today or _needs_whole_month(contract.seller, contract.buyer.country, ends):
        return False

    if contract.tracked_in_hours:
        days = [day.date for day in worked_days(contract, [], year, month)]
        days += [entry.date for entry in contract.logged_hours.all() if starts <= entry.date <= ends]
    else:
        days = [day.date for day in worked_days(contract, contract.time_off.all(), year, month)]

    return bool(days) and max(days) <= today


def early_refusal(record: Invoice) -> str:
    """Why a draft cannot be issued before its period ends. Empty when it can, or the period has ended.

    Create invoice holds a month to the same rule (`work_is_done`), but the buyer's country and the
    seller's taxes and VAT can change on a draft drawn up since. An exempt sale in another currency waits
    too: its amount in PLN counts into a limit (`vat_exemption.refusal`), at a rate known from that day.
    """
    if settings.DEBUG or record.is_correction or record.seller is None or record.period_end <= today_in_poland():
        return ""
    unconverted = record.vat_treatment == VatTreatment.EXEMPT and record.currency != DOMESTIC_CURRENCY
    if not unconverted and not _needs_whole_month(record.seller, record.buyer_country, record.period_end):
        return ""

    return f"This invoice can be issued from {record.period_end:%-d %B %Y}."


def _needs_whole_month(seller: Seller, buyer_country: str, ends: datetime.date) -> bool:
    """Whether the seller's invoice of a period ending on `ends` to a buyer in this country goes into a
    VAT-UE or a JPK_V7M produced here, or charges VAT, wherever that is filed.

    One in another currency issued before its period ends is converted for VAT at another day's rate
    (art. 31a ust. 2 of the VAT act), so its month would have to be filed elsewhere
    (`vatue.filed_elsewhere`), and it would state its VAT in PLN at a rate not NBP's for that day. One in PLN
    waits too, as the draft's currency can still change.
    """
    taxed = seller.country == POLAND == buyer_country and seller.charges_vat_on(ends)

    return taxed or vat.covers(seller, ends) or (seller.keeps_taxes and buyer_country in REPORTED)
