"""What a purchase's form is filled in with from the PDF of its invoice, and what the user is told of
that invoice. Nothing is stored, and what is filled in is checked as typed values are on saving
(`wad.purchases.submitted`).

Read from the XML some PDFs carry (`wad/factur_x.py`). The form is left to the user where there is
none, for one from a supplier in Poland, and for a foreign credit note, which is not covered here.
"""

from __future__ import annotations

import dataclasses
import decimal
from typing import TYPE_CHECKING

from wad import entries, factur_x, purchases, turns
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


@dataclasses.dataclass(frozen=True)
class Reading:
    """What the form's fields are filled in with, by name, those not known left out, and what the
    user is told, a sentence or two each."""

    fields: dict[str, str]
    notes: list[str]


def read(seller: Seller, pdf: bytes) -> Reading:
    """Read a purchase of the seller's from its invoice's PDF."""
    try:
        invoice = factur_x.read(pdf)
    except turns.BusyError:
        return Reading({}, [BUSY])

    if invoice is None:
        return Reading({}, [UNREADABLE])
    if invoice.supplier_country == POLAND:
        return Reading({}, [POLISH_SUPPLIER])
    if invoice.credit_note or (invoice.total is not None and invoice.total < 0):
        return Reading({}, [purchases.CREDIT_NOTE])

    # Whose VAT it is can't be read, only its rate. Where it comes from doesn't say either: an EU
    # supplier charges a private buyer in Poland Polish VAT under its own country's VAT number. At one
    # of Poland's rates it may be Polish, which stays out of the total, and at any other it is not.
    polish_vat = not invoice.vat_rates.isdisjoint({*POLISH_VAT_RATES, None})
    # Paid on is left to the user: the XML has only a due date, and the payment can decide the tax point.
    fields = {
        **_supplier(seller, invoice),
        "description": _description(invoice.items),
        "invoice_number": invoice.number,
        "invoice_date": invoice.issued_on.isoformat() if invoice.issued_on else "",
        "service_end": invoice.period_end.isoformat() if invoice.period_end else "",
        **_total(invoice, known=not (polish_vat or invoice.several_periods)),
    }

    notes = [
        SEVERAL_PERIODS if invoice.several_periods else "",
        ASK_FOR[bool(invoice.vat_rates), _names_buyer(seller, invoice)],
        WITHOUT_POLISH_VAT if polish_vat else "",
    ]

    return Reading({name: value for name, value in fields.items() if value}, [note for note in notes if note])


def _supplier(seller: Seller, invoice: factur_x.Invoice) -> dict[str, str]:
    """The supplier's fields, and from the last purchase from it Deduct VAT, which no invoice says,
    and the VAT number where the invoice has none. Deduct VAT is left to the user where that one was
    for a car: only the tick beside it, which nothing fills in, says that half is deducted."""
    country = invoice.supplier_country if invoice.supplier_country in COUNTRY_NAMES else ""
    number = invoice.supplier_vat_number
    if country in EU_COUNTRY_CODES:
        number = bare_vat_number(country, number).upper()

    fields = {"supplier_name": invoice.supplier_name, "supplier_country": country, "supplier_vat_number": number}
    last = purchases.last_from_supplier(Purchase(seller=seller, **fields))
    if last is None:
        return fields

    stored = purchases.stored_form(last)
    if not number and last.supplier_country == country:
        fields["supplier_vat_number"] = stored["supplier_vat_number"]

    return {**fields, "deduct": "" if last.car else stored["deduct"]}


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
