"""What a purchase's form is filled in with from the PDF of its invoice, and what the user is told of
that invoice. Nothing is stored, and what is filled in is checked as typed values are on saving
(`wad.purchases.submitted`).

Read from the XML some PDFs carry (`wad/factur_x.py`), or by an add-on where the PDF holds no file at
all (`Addon.purchase_reader`). The form is left to the user where neither reads it, for one from a
supplier in Poland, and for a foreign credit note, which is not covered here.
"""

from __future__ import annotations

import dataclasses
import decimal
from typing import TYPE_CHECKING

from wad import addons, entries, factur_x, purchases, turns
from wad.countries import COUNTRY_NAMES, EU_COUNTRY_CODES, bare_vat_number
from wad.currencies import CURRENCY_CODES
from wad.models import POLAND, Purchase
from wad.nip import bare_nip

if TYPE_CHECKING:
    from wad.models import Seller

UNREADABLE = "The details can't be read from this PDF. Enter them below."
BUSY = "The site is busy. Choose the PDF again, or enter the details below."
POLISH_SUPPLIER = (
    "PDFs from Polish suppliers can't be read. Import the invoice from KSeF on the Purchases tab, or enter "
    "the details below."
)
SEVERAL_PERIODS = "The invoice bills several periods. Add a purchase for each, with its own total."
WITHOUT_POLISH_VAT = "Enter the total without any Polish VAT."

# What to ask the supplier for, by whether the invoice charges VAT and whether it has the seller's NIP.
ASK_FOR = {
    (True, True): "The invoice charges VAT. Ask the supplier for one without it.",
    (True, False): (
        "The invoice charges VAT and doesn't have your NIP. Ask the supplier for one with your NIP and without VAT."
    ),
    (False, False): "The invoice doesn't have your NIP. Ask the supplier for one that does.",
    (False, True): "",
}

# Poland's rates of VAT, the basic one and the two reduced.
POLISH_VAT_RATES = {decimal.Decimal(23), decimal.Decimal(8), decimal.Decimal(5)}

# The longest list of what an invoice's lines bill to go in the description.
LONGEST_DESCRIPTION = 100

# The form's fields that show the words they were read from, by the invoice's names for them. The
# description is put together from several.
SOURCED = {
    "supplier_name": "supplier_name",
    "supplier_country": "supplier_country",
    "supplier_vat_number": "supplier_vat_number",
    "number": "invoice_number",
    "issued_on": "invoice_date",
    "period_end": "service_end",
    "total": "amount",
    "currency": "currency",
}
LONGEST_SOURCE = 200


@dataclasses.dataclass(frozen=True)
class Found:
    """What an add-on read in a PDF: the invoice, as the XML would state it (`factur_x.Invoice`), or None
    where it read none, the words of the PDF each of the invoice's fields was read from, by the field's
    name, and what to tell the user, a sentence or two each."""

    invoice: factur_x.Invoice | None
    sources: dict[str, str] = dataclasses.field(default_factory=dict)
    notes: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class Reading:
    """What the form's fields are filled in with, by name, those not known left out, what the user is
    told, a sentence or two each, and the words fields were read from, by the form's names, where they
    are known."""

    fields: dict[str, str]
    notes: list[str]
    sources: dict[str, str] = dataclasses.field(default_factory=dict)


def read(seller: Seller, pdf: bytes, *, note_shown: str) -> Reading:
    """Read a purchase of the seller's from its invoice's PDF. An add-on is given the PDF only where the
    note the page showed, empty for none, is the add-on's: a page drawn before the add-on came, or
    before its note changed, showed another."""
    try:
        invoice = factur_x.read(pdf)
    except turns.BusyError:
        return Reading({}, [BUSY])

    if isinstance(invoice, factur_x.NoFiles):
        reader = addons.purchase_reader(seller)
        found = reader.read(pdf) if reader and note_shown and reader.note == note_shown else Found(None)
    else:
        found = Found(invoice)

    return _reading(seller, found)


def _reading(seller: Seller, found: Found) -> Reading:
    """What an invoice found fills in, by the same rules whatever it was read from."""
    invoice = found.invoice
    if invoice is None:
        return Reading({}, found.notes or [UNREADABLE])
    if invoice.supplier_country == POLAND:
        return Reading({}, [*found.notes, POLISH_SUPPLIER])
    if invoice.credit_note or (invoice.total is not None and invoice.total < 0):
        return Reading({}, [*found.notes, purchases.CREDIT_NOTE])

    # Whose VAT it is can't be read, only its rate. Where it comes from doesn't say either: an EU
    # supplier charges a private buyer in Poland Polish VAT under its own country's VAT number. At one
    # of Poland's rates it may be Polish, which stays out of the total, and at any other it is not.
    polish_vat = not invoice.vat_rates.isdisjoint({*POLISH_VAT_RATES, None})
    # Paid on is left to the user: an invoice has only a due date, and the payment can decide the tax point.
    stated = {
        **_supplier(invoice),
        "description": _description(invoice.items),
        "invoice_number": invoice.number,
        "invoice_date": invoice.issued_on.isoformat() if invoice.issued_on else "",
        "service_end": invoice.period_end.isoformat() if invoice.period_end else "",
        **_total(invoice, known=not (polish_vat or invoice.several_periods)),
    }

    filled = {**stated, **_from_last_purchase(seller, stated)}
    sources = {
        field: words[:LONGEST_SOURCE]
        for name, field in SOURCED.items()
        if stated.get(field) and (words := found.sources.get(name))
    }

    notes = [
        *found.notes,
        SEVERAL_PERIODS if invoice.several_periods else "",
        ASK_FOR[bool(invoice.vat_rates), _names_buyer(seller, invoice)],
        WITHOUT_POLISH_VAT if polish_vat else "",
    ]

    return Reading({name: value for name, value in filled.items() if value}, [note for note in notes if note], sources)


def _supplier(invoice: factur_x.Invoice) -> dict[str, str]:
    """The supplier's fields, as the invoice states them."""
    country = invoice.supplier_country if invoice.supplier_country in COUNTRY_NAMES else ""
    number = invoice.supplier_vat_number
    if country in EU_COUNTRY_CODES:
        number = bare_vat_number(country, number).upper()

    return {"supplier_name": invoice.supplier_name, "supplier_country": country, "supplier_vat_number": number}


def _from_last_purchase(seller: Seller, stated: dict[str, str]) -> dict[str, str]:
    """What the last purchase from the supplier says: Deduct VAT, which no invoice does, and the VAT
    number where the invoice has none."""
    supplier = {name: stated[name] for name in ("supplier_name", "supplier_country", "supplier_vat_number")}
    last = purchases.last_from_supplier(Purchase(seller=seller, **supplier))
    if last is None:
        return {}

    stored = purchases.stored_form(last)
    if supplier["supplier_vat_number"] or last.supplier_country != supplier["supplier_country"]:
        return {"deduct": stored["deduct"]}

    return {"supplier_vat_number": stored["supplier_vat_number"], "deduct": stored["deduct"]}


def _description(items: tuple[str, ...]) -> str:
    """What the invoice bills, each item once: all of them where they are short, and otherwise the
    first and how many more."""
    names = list(dict.fromkeys(items))
    listed = ", ".join(names)
    if len(listed) <= LONGEST_DESCRIPTION:
        return listed

    first = names[0][:LONGEST_DESCRIPTION].rstrip()

    return f"{first} and {len(names) - 1} more" if len(names) > 1 else first


def _total(invoice: factur_x.Invoice, *, known: bool) -> dict[str, str]:
    """The invoice's currency, and its total where it is the one to enter. Neither without a currency
    the form has, which would leave the total in another."""
    if invoice.currency not in CURRENCY_CODES:
        return {}

    amount = entries.submitted_amount({"amount": f"{invoice.total:f}"}, {}) if known and invoice.total else None

    return {"currency": invoice.currency, "amount": str(amount) if amount is not None else ""}


def _names_buyer(seller: Seller, invoice: factur_x.Invoice) -> bool:
    """Whether the invoice is made out to the seller's NIP, or has no place to say so."""
    numbers = invoice.buyer_tax_numbers

    return numbers is None or bare_nip(seller.nip) in {bare_nip(number) for number in numbers}
