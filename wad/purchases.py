"""Purchases of services from foreign suppliers by an active VAT payer, who accounts for the VAT on
them itself: import of services (art. 17 ust. 1 pkt 4 of the VAT act).

A purchase falls in the month of its tax point (`Purchase.tax_point`), is converted at NBP's rate
for the last working day before it, and is refused where this application does not state its VAT: a
supplier in Poland, one in another member state that gave no VAT number, a credit note, and a tax
point before the seller was an active VAT payer or before the months kept here.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Length

from wad import addons, disk, entries, nbp
from wad.calendar_utils import LAST_YEAR, today_in_poland
from wad.countries import COUNTRY_NAMES, EU_COUNTRY_CODES, bare_vat_number, vat_number_refusal
from wad.currencies import CURRENCY_CODES
from wad.invoicing import converted
from wad.models import POLAND, Purchase, PurchaseFile

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from django.db.models import QuerySet
    from django.http import QueryDict

    from wad.models import Seller

logger = logging.getLogger(__name__)

# The first month of the JPK_V7M(3), the only version produced here.
FIRST_PERIOD = datetime.date(2026, 2, 1)

# What the form and the MCP tools send for Deduct VAT.
DEDUCT = {"yes": True, "no": False}

# What every PDF starts with (ISO 32000-1, 7.5.2).
PDF_HEADER = b"%PDF-"
NOT_PDF = "Choose a PDF file."

# How much one account's PDFs may take in all, in bytes: a thousand invoices of 100 KB, which a year of
# dozens a month doesn't reach. The disk they are on is everyone's.
KEPT_PDFS = 100 * 1024 * 1024
TOO_MANY_PDFS = (
    f"Your PDFs can take up to {KEPT_PDFS // (1024 * 1024)} MB in all. Delete one, or save without this one."
)
NO_ROOM = "PDFs can't be saved right now. Save without one, or try again later."

# What is refused with no more to enter.
CREDIT_NOTE = "Credit notes aren't covered."
POLISH_SUPPLIER = "Purchases from Polish suppliers aren't covered."

# The longest each line of text can be, as the model keeps it.
LONGEST = {"supplier_name": 256, "supplier_vat_number": 30, "description": 256, "invoice_number": 256}

PLN_FIELDS = ("amount_pln", "rate", "rate_table", "rate_date")


def kept_from(seller: Seller) -> datetime.date:
    """The first day a purchase may be taxed on: the day the seller became an active VAT payer, its
    first month kept here, or the first month of the JPK_V7M(3), whichever is the latest."""
    return max(day for day in (seller.vat_registered_from, seller.taxes_from, FIRST_PERIOD) if day is not None)


def with_pdf_names(purchases: QuerySet[Purchase]) -> QuerySet[Purchase]:
    """Purchases read with the name of each one's PDF, and not its content."""
    return purchases.select_related("file").defer("file__content")


def in_year(seller: Seller, year: int) -> list[Purchase]:
    """The seller's purchases taxed in a year, by tax point."""
    # The tax point is one of these two days.
    either_in_year = seller.purchases.filter(Q(service_end__year=year) | Q(paid_on__year=year))
    found = [each for each in with_pdf_names(either_in_year) if each.tax_point.year == year]

    return sorted(found, key=lambda each: (each.tax_point, each.supplier_name.casefold(), each.invoice_number))


def missing_payment_date(seller: Seller) -> list[Purchase]:
    """The seller's purchases of any year whose payment date is missing
    (`Purchase.payment_date_missing`), by invoice date."""
    return [purchase for purchase in seller.purchases.filter(paid_on=None) if purchase.payment_date_missing]


def same_invoice(purchase: Purchase) -> list[Purchase]:
    """The seller's other purchases with this one's invoice number and supplier, by its name or its
    VAT number: the invoice added twice, or one that bills several periods. Compared here, as SQLite
    ignores the case of ASCII letters alone."""
    number = purchase.invoice_number.casefold()
    others = purchase.seller.purchases.exclude(pk=purchase.pk)

    return [other for other in others if other.invoice_number.casefold() == number and _same_supplier(other, purchase)]


def last_from_supplier(purchase: Purchase) -> Purchase | None:
    """The seller's last purchase, by invoice date, from the supplier of one not saved yet: the last
    with its VAT number, or else the last with its name where one of the two has no number, as two
    suppliers can share a name."""
    others = list(purchase.seller.purchases.order_by("-invoice_date", "-created_at"))
    same_number = [other for other in others if _same_vat_number(other, purchase)]
    same_name = [
        other
        for other in others
        if _same_name(other, purchase) and not (other.supplier_vat_number and purchase.supplier_vat_number)
    ]

    return next(iter(same_number or same_name), None)


def _same_supplier(one: Purchase, other: Purchase) -> bool:
    """Whether two purchases are from one supplier, by its name or its VAT number, in any capitals."""
    return _same_name(one, other) or _same_vat_number(one, other)


def _same_name(one: Purchase, other: Purchase) -> bool:
    return one.supplier_name.casefold() == other.supplier_name.casefold()


def _same_vat_number(one: Purchase, other: Purchase) -> bool:
    return (
        bool(one.supplier_vat_number)
        and one.supplier_country == other.supplier_country
        and one.supplier_vat_number.casefold() == other.supplier_vat_number.casefold()
    )


def submitted(seller: Seller, data: QueryDict | Mapping[str, str]) -> tuple[dict[str, object], dict[str, str]]:
    """Read a purchase as its form sends it: the model's fields, and what to enter in each field
    refused, by its name."""
    errors: dict[str, str] = {}
    today = today_in_poland()

    fields: dict[str, object] = {
        "supplier_name": _text(data, "supplier_name", errors, "Enter the supplier's name."),
        **_supplier(data, errors),
        "description": _text(data, "description", errors),
        "invoice_number": _text(data, "invoice_number", errors, "Enter the invoice number."),
        "currency": str(data.get("currency", "")).strip().upper(),
        "deduct": DEDUCT.get(str(data.get("deduct", ""))),
    }
    amount = entries.submitted_amount(data, errors)
    if amount is not None and amount < 0:
        errors["amount"] = CREDIT_NOTE
    fields["amount"] = amount
    if fields["currency"] not in CURRENCY_CODES:
        errors["currency"] = "Choose a currency."
    if fields["deduct"] is None:
        errors["deduct"] = "Choose Yes or No."

    invoice_date = entries.submitted_date(data, "invoice_date", errors, "Enter the invoice date.")
    service_end = entries.submitted_date(data, "service_end", errors, "Enter the date.")
    received_on = _optional_date(data, "received_on", errors)
    paid_on = _optional_date(data, "paid_on", errors)
    fields |= {
        "invoice_date": invoice_date,
        "service_end": service_end,
        "received_on": received_on,
        "paid_on": paid_on,
    }
    for field, day in (("invoice_date", invoice_date), ("received_on", received_on), ("paid_on", paid_on)):
        if day is not None and day > today:
            errors[field] = "Enter today or earlier."
    if service_end is not None and service_end.year > LAST_YEAR:
        errors["service_end"] = f"Enter 31 December {LAST_YEAR} or earlier."
    if received_on is not None and invoice_date is not None and received_on < invoice_date:
        errors["received_on"] = "Enter the invoice date or later."

    if not errors:
        errors = _tax_point_errors(seller, Purchase(service_end=service_end, paid_on=paid_on))

    return fields, errors


def _text(data: QueryDict | Mapping[str, str], field: str, errors: dict[str, str], missing: str = "") -> str:
    """A line of text the form sent, no longer than the model keeps. Required where `missing` says
    what to enter."""
    value = " ".join(str(data.get(field, "")).split())
    longest = LONGEST[field]
    if not value and missing:
        errors[field] = missing
    elif len(value) > longest:
        errors[field] = f"Enter at most {longest} characters."

    return value


def _optional_date(data: QueryDict | Mapping[str, str], field: str, errors: dict[str, str]) -> datetime.date | None:
    if not str(data.get(field, "")).strip():
        return None

    return entries.submitted_date(data, field, errors, "")


def _supplier(data: QueryDict | Mapping[str, str], errors: dict[str, str]) -> dict[str, object]:
    """The supplier's country and tax number: a business in another member state always has a VAT
    number, built as that state's are, and one elsewhere may have none."""
    country = str(data.get("supplier_country", "")).strip().upper()
    number = _text(data, "supplier_vat_number", errors)

    if country not in COUNTRY_NAMES:
        errors["supplier_country"] = "Choose a country."
    elif country == POLAND:
        errors["supplier_country"] = POLISH_SUPPLIER
    elif country in EU_COUNTRY_CODES:
        refusal = vat_number_refusal(country, number, of="supplier") if number else "Enter the supplier's VAT number."
        if refusal:
            errors["supplier_vat_number"] = refusal
        number = bare_vat_number(country, number).upper()

    return {"supplier_country": country, "supplier_vat_number": number}


def stored_form(purchase: Purchase) -> dict[str, str]:
    """A purchase as its form sends it, which `submitted` reads back unchanged."""
    return {
        "supplier_name": purchase.supplier_name,
        "supplier_country": purchase.supplier_country,
        "supplier_vat_number": purchase.supplier_vat_number,
        "description": purchase.description,
        "invoice_number": purchase.invoice_number,
        "invoice_date": purchase.invoice_date.isoformat(),
        "received_on": purchase.received_on.isoformat() if purchase.received_on else "",
        "service_end": purchase.service_end.isoformat(),
        "paid_on": purchase.paid_on.isoformat() if purchase.paid_on else "",
        "amount": str(purchase.amount),
        "currency": purchase.currency,
        "deduct": "yes" if purchase.deduct else "no",
    }


def _tax_point_errors(seller: Seller, purchase: Purchase) -> dict[str, str]:
    """Why a purchase's tax point is not one covered here, under the date it comes from."""
    field = "paid_on" if purchase.tax_point == purchase.paid_on else "service_end"
    registered = seller.vat_registered_from
    earliest = kept_from(seller)

    if registered is not None and purchase.tax_point < registered:
        return {field: f"You weren't an active VAT payer before {registered:%-d %B %Y}."}

    if purchase.tax_point < earliest:
        return {field: f"Purchases before {earliest:%-d %B %Y} aren't kept here."}

    return {}


def store(purchase: Purchase, fields: Mapping[str, object]) -> None:
    """Save a purchase with the fields `submitted` read. Its PLN amount stays while the tax point,
    the amount and the currency do, and is otherwise dropped for `record_pln` to work out again.

    The add-ons are told of one left without a payment date (`addons.Addon.payment_cleared`)."""
    before = None if purchase._state.adding else _basis(purchase)  # noqa: SLF001
    for name, value in fields.items():
        setattr(purchase, name, value)

    if _basis(purchase) != before:
        purchase.amount_pln = purchase.rate = purchase.rate_date = None
        purchase.rate_table = ""

    purchase.save()
    if purchase.paid_on is None:
        for addon in addons.installed():
            addon.payment_cleared(purchase)


def record_pln(purchase: Purchase) -> None:
    """Freeze what a purchase without a PLN amount is worth in PLN, at NBP's rate for the last
    working day before its tax point (art. 31a ust. 1 of the VAT act). One NBP has no rate for yet
    is left without.

    As `invoicing.record_revenue` does, NBP is asked outside any transaction.
    """
    if purchase.amount_pln is not None:
        return

    conversion = converted(purchase.amount, purchase.currency, before=purchase.tax_point)
    if conversion is not None:
        _keep_pln(purchase, conversion)


def _keep_pln(purchase: Purchase, conversion: nbp.Conversion) -> None:
    """Write a purchase's PLN amount and the rate it was converted at, only where the purchase still
    converts from what they were worked out from."""
    with transaction.atomic():
        stored = Purchase.objects.filter(pk=purchase.pk).first()
        if stored is None or _basis(stored) != _basis(purchase):
            return

        purchase.amount_pln = conversion.amount
        purchase.rate = conversion.rate
        purchase.rate_table = conversion.table
        purchase.rate_date = conversion.effective_date
        purchase.save(update_fields=PLN_FIELDS)


def _basis(purchase: Purchase) -> tuple[object, ...]:
    """What the PLN amount is worked out from."""
    return (purchase.amount, purchase.currency, purchase.tax_point)


def fill_gaps(purchases: Iterable[Purchase]) -> None:
    """Convert the purchases without a PLN amount whose tax point has come. Stops where NBP cannot
    be reached, so an outage costs one wait. A currency and day it has no rate for is asked about
    once, and holds up no other."""
    today = today_in_poland()
    unpublished: set[tuple[str, datetime.date]] = set()
    for purchase in purchases:
        wanted = (purchase.currency, purchase.tax_point)
        if purchase.amount_pln is not None or purchase.tax_point > today or wanted in unpublished:
            continue

        try:
            conversion = nbp.convert(purchase.amount, purchase.currency, before=purchase.tax_point)
        except nbp.NoTablePublishedError:
            logger.warning("No NBP rate for %s before %s", *wanted, exc_info=True)
            unpublished.add(wanted)
            continue
        except nbp.RateUnavailableError:
            logger.warning("NBP could not be asked for the %s rate before %s", *wanted, exc_info=True)
            return

        _keep_pln(purchase, conversion)


def pdf_refusal(content: bytes) -> str:
    """Why a file is not taken as an invoice's PDF, or nothing where it is."""
    return "" if content.startswith(PDF_HEADER) else NOT_PDF


def no_room_for(purchase: Purchase, content: bytes) -> str:
    """Why the PDF of a purchase can't be kept, or nothing where it can: with it the account's would
    pass KEPT_PDFS, or the disk be left less room than is kept for everything else (`disk.RESERVED`).
    The one it replaces doesn't count as the account's."""
    others = PurchaseFile.objects.filter(purchase__seller__user=purchase.seller.user_id).exclude(purchase=purchase.pk)
    # The length of a BLOB is read without its content.
    taken = others.aggregate(taken=Sum(Length("content")))["taken"] or 0
    if taken + len(content) > KEPT_PDFS:
        return TOO_MANY_PDFS

    return NO_ROOM if disk.room() - len(content) < disk.RESERVED else ""


def keep_pdf(purchase: Purchase, name: str, content: bytes) -> None:
    """Keep the PDF of a purchase's invoice, in place of any kept before."""
    PurchaseFile.objects.update_or_create(purchase=purchase, defaults={"name": name, "content": content})


def stranding(seller: Seller, *, registered: datetime.date | None, first_month: datetime.date | None) -> dict[str, str]:
    """The seller form's error where the VAT registration or the first month it was sent would leave
    a purchase taxed outside what its form takes, where nothing would report it."""
    earliest = min((purchase.tax_point for purchase in seller.purchases.all()), default=None)
    if earliest is None:
        return {}

    if registered is None:
        return {"vat_registered": "Choose Active VAT payer, or delete your purchases first."}

    message = f"You have a purchase taxed on {earliest:%-d %B %Y}."
    if earliest < registered:
        return {"vat_registered_from": message}

    if first_month is not None and earliest < first_month:
        return {"first_month_month": message}

    return {}
