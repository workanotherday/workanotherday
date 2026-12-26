"""Purchases by an active VAT payer: services from foreign suppliers, on which it accounts for the VAT
itself (import of services, art. 17 ust. 1 pkt 4 of the VAT act), and anything from suppliers in
Poland, whose VAT it deducts.

A purchase falls in one month's JPK_V7M (`Purchase.vat_month`), is converted at NBP's rate for the
last working day before its day (`Purchase.converted_on`), and is refused where this application does
not state its VAT: a supplier in another member state that gave no VAT number, a foreign credit note,
an invoice from Poland without VAT, and a purchase from before the seller was an active VAT payer or
of a month before those kept here.
"""

from __future__ import annotations

import copy
import datetime
import decimal
import logging
from typing import TYPE_CHECKING, NamedTuple

from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Length

from wad import addons, disk, entries, nbp, schema
from wad.calendar_utils import LAST_YEAR, today_in_poland
from wad.countries import COUNTRY_NAMES, EU_COUNTRY_CODES, bare_vat_number, vat_number_refusal
from wad.currencies import CURRENCY_CODES
from wad.invoicing import converted
from wad.models import GROSZ, POLAND, VAT_RATE, Purchase, PurchaseFile, VatReturn
from wad.nip import bare_nip, valid_nip
from wad.parties import nip_refusal

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping

    from django.db.models import QuerySet
    from django.http import QueryDict

    from wad.models import Seller

logger = logging.getLogger(__name__)

# The first month of the JPK_V7M(3), the only version produced here.
FIRST_PERIOD = datetime.date(2026, 2, 1)

# What Deduct VAT sends, on the form and in the list of imported purchases: whether the VAT is deducted, and
# whether by half, for a car.
DEDUCT = {"yes": (True, False), "half": (True, True), "no": (False, False)}

# What every PDF starts with (ISO 32000-1, 7.5.2).
PDF_HEADER = b"%PDF-"
NOT_PDF = "Choose a PDF file."

NO_VAT_IN_PLN = "Enter the VAT in PLN."

# How much one account's PDFs may take in all, in bytes: a thousand invoices of 100 KB, which a year of
# dozens a month doesn't reach. The disk they are on is everyone's.
KEPT_PDFS = 100 * 1024 * 1024
TOO_MANY_PDFS = (
    f"Your PDFs can take up to {KEPT_PDFS // (1024 * 1024)} MB in all. Delete one, or save without this one."
)
NO_ROOM = "PDFs can't be saved right now. Save without one, or try again later."

# What is refused with no more to enter.
CREDIT_NOTE = "Credit notes aren't covered."

NO_ANSWER = "Choose whether to deduct the VAT."

# What ends the reasons to confirm the amounts (`_to_confirm`).
CONFIRM = "Check the amounts, or confirm them."

# The form's fields in the order it shows them, which its error summary lists them in.
FORM_ORDER = (
    "file",
    "supplier_name",
    "supplier_country",
    "supplier_vat_number",
    "description",
    "invoice_number",
    "ksef_number",
    "net",
    "vat_charged",
    "amount",
    "currency",
    "vat_charged_pln",
    "amounts_confirmed",
    "invoice_date",
    "received_on",
    "service_end",
    "paid_on",
    "deduct",
    "deducted_in",
)

# The longest each line of text can be, as the model keeps it.
LONGEST = {"supplier_name": 256, "supplier_vat_number": 30, "description": 256, "invoice_number": 256}

PLN_FIELDS = ("amount_pln", "net_pln", "rate", "rate_table", "rate_date")

# How many months after the usual one the VAT charged in Poland can be deducted in without correcting a
# month filed (art. 86 ust. 11 of the VAT act).
MONTHS_AFTER = 3

# What an invoice from Poland is entered with, and one from abroad kept without, whatever the form sends.
ONLY_FROM_POLAND: dict[str, object] = {
    "net": None,
    "vat_charged": None,
    "vat_charged_pln": None,
    "ksef_number": "",
    "fixed_asset": False,
    "deducted_in": None,
}

# What changes of a purchase imported from KSeF, the rest being what the invoice states. The period's end
# does as an invoice doesn't say whether its VAT falls due once invoiced (`Purchase.tax_point`).
ANSWERS = frozenset({"deduct", "car", "fixed_asset", "service_end", "paid_on", "deducted_in"})
# Deleted, it would come back at the next import.
KEPT_FROM_KSEF = "A purchase imported from KSeF can't be deleted. Choose No under Deduct VAT instead."
# What to do about one that keeps the VAT registration or the first month from being moved.
NOT_DEDUCTED_FIRST = "For one imported from KSeF, choose No under Deduct VAT first."

# How far the VAT may be over the net at the highest rate, each line's VAT being rounded on its own.
ROUNDING = decimal.Decimal(1)

# How far the VAT in PLN may be from the VAT at NBP's rate for the invoice's date before it is asked about,
# besides ROUNDING. The supplier converts it at the rate of a day of its own, or at the European Central
# Bank's (art. 31a of the VAT act), and a correction at its invoice's.
RATES_APART = decimal.Decimal("0.1")


class Deduction(NamedTuple):
    """The part of a purchase deducted, in PLN: its net and its VAT."""

    net: decimal.Decimal
    vat: decimal.Decimal


def deduction(purchase: Purchase) -> Deduction | None:
    """What a purchase's month deducts for it, or nothing: its VAT is not deducted, not answered yet, or
    has no PLN amount yet.

    Half of it for a car used privately too (art. 86a ust. 1 pkt 1 and pkt 2 lit. a of the VAT act),
    each half rounded half up, away from nothing, so a correction of a whole invoice takes off exactly
    what the invoice deducted. The act halves the VAT alone. The net beside it is halved as accounting
    programs do. The brochure on JPK_V7M says only "wartość netto", but the Ministry's answer on the
    older JPK_VAT, as Infor quotes it, takes only the part of the invoice whose VAT is deducted. It
    changes no tax.
    """
    net, vat = (
        (purchase.net_pln, purchase.vat_charged_pln) if purchase.domestic else (purchase.amount_pln, purchase.vat)
    )
    if not purchase.deduct or net is None or vat is None:
        return None

    return Deduction(_half(net), _half(vat)) if purchase.car else Deduction(net, vat)


def _half(amount: decimal.Decimal) -> decimal.Decimal:
    return (amount / 2).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def vat_months(purchase: Purchase) -> list[datetime.date]:
    """The months the VAT of an invoice from Poland can be deducted in, each as its first: the usual one
    and the three after it (art. 86 ust. 11 of the VAT act)."""
    months = [purchase.usual_vat_month]
    for _ in range(MONTHS_AFTER):
        months.append((months[-1] + datetime.timedelta(days=31)).replace(day=1))

    return months


def months_filed(seller: Seller) -> set[datetime.date]:
    """The months, each as its first, whose JPK_V7M is filed, from here or elsewhere."""
    filed = seller.vat_returns.filter(state=VatReturn.State.FILED).values_list("year", "month")

    return {datetime.date(year, month, 1) for year, month in filed}


def kept_from(seller: Seller) -> datetime.date:
    """The first day a purchase may be taxed on: the day the seller became an active VAT payer, its
    first month kept here, or the first month of the JPK_V7M(3), whichever is the latest."""
    return max(day for day in (seller.vat_registered_from, seller.taxes_from, FIRST_PERIOD) if day is not None)


def with_pdf_names(purchases: QuerySet[Purchase]) -> QuerySet[Purchase]:
    """Purchases read with the name of each one's PDF, and not its content."""
    return purchases.select_related("file").defer("file__content")


def in_year(seller: Seller, year: int) -> list[Purchase]:
    """The seller's purchases stated in a year's JPK_V7Ms, by month and tax point."""
    # The month is the one of one of these days.
    days = ("service_end", "paid_on", "invoice_date", "received_on", "deducted_in")
    any_in_year = seller.purchases.filter(Q(*((f"{day}__year", year) for day in days), _connector=Q.OR))

    return _in_order(each for each in with_pdf_names(any_in_year) if each.vat_month.year == year)


def in_months(seller: Seller, months: Container[datetime.date]) -> list[Purchase]:
    """The seller's purchases stated in the JPK_V7Ms of these months, each given as its first, in the same order."""
    return _in_order(each for each in seller.purchases.all() if each.vat_month in months)


def _in_order(purchases: Iterable[Purchase]) -> list[Purchase]:
    """Purchases by month and tax point."""
    return sorted(
        purchases, key=lambda each: (each.vat_month, each.tax_point, each.supplier_name.casefold(), each.invoice_number)
    )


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


def rate_sent(data: QueryDict | Mapping[str, str], stored: Purchase | None = None) -> decimal.Decimal | None:
    """NBP's rate for the date of the invoice a form sent, for `submitted` to check its VAT in PLN by.
    Nothing where there is no such VAT, it is confirmed already or the amounts are as `stored`, or NBP
    gives no rate.

    Asked before the transaction the purchase is saved in, which holds the write lock while it lasts."""
    currency = str(data.get("currency", "")).strip().upper()
    from_poland = str(data.get("supplier_country", "")).strip().upper() == POLAND
    if not (from_poland and data.get("vat_charged_pln")) or data.get("amounts_confirmed"):
        return None

    if stored is not None and _amounts(data) == _amounts(stored_form(stored)):
        return None

    invoice_date = entries.submitted_date(data, "invoice_date", {}, "")
    if invoice_date is None or currency not in CURRENCY_CODES:
        return None

    conversion = converted(decimal.Decimal(1), currency, before=invoice_date)

    return conversion.rate if conversion else None


def _amounts(data: QueryDict | Mapping[str, str]) -> list[str]:
    """What a form sent that `_to_confirm` asks about."""
    return [str(data.get(name, "")) for name in ("amount", "currency", "net", "vat_charged", "vat_charged_pln")]


def submitted(
    seller: Seller,
    data: QueryDict | Mapping[str, str],
    stored: Purchase | None = None,
    rate: decimal.Decimal | None = None,
) -> tuple[dict[str, object], dict[str, str]]:
    """Read a purchase as its form sends it: the model's fields, and what to enter in each field
    refused, by its name. `stored` is the purchase the form is for, as it was, or a new one. Of one
    imported from KSeF, only the fields it can change are read. The VAT in PLN is checked by `rate`
    (`rate_sent`), where it is given."""
    if stored is not None and stored.from_ksef:
        return _answers_submitted(seller, data, stored)

    errors: dict[str, str] = {}
    today = today_in_poland()

    fields: dict[str, object] = {
        "supplier_name": _text(data, "supplier_name", errors, "Enter the supplier's name."),
        **_supplier(data, errors),
        "description": _text(data, "description", errors),
        "invoice_number": _text(data, "invoice_number", errors, "Enter the invoice number."),
        "currency": str(data.get("currency", "")).strip().upper(),
        **_deduct_sent(data, errors),
    }
    from_poland = fields["supplier_country"] == POLAND
    # A correction of the rate alone moves the net into the VAT and leaves the total.
    amount = entries.submitted_amount(data, errors, zero=from_poland)
    if amount is not None and amount < 0 and not from_poland:
        errors["amount"] = CREDIT_NOTE
    fields["amount"] = amount
    if fields["currency"] not in CURRENCY_CODES:
        errors["currency"] = "Choose a currency."
    fields |= _charged(data, fields, errors, stored, rate) if from_poland else ONLY_FROM_POLAND

    invoice_date = entries.submitted_date(data, "invoice_date", errors, "Enter the invoice date.")
    service_end = _service_end(data, errors)
    # An invoice in KSeF is received on the day it gets its KSeF number (art. 106na ust. 3 of the VAT
    # act). A number typed says only the day KSeF took the invoice in, seconds before.
    taken_on = ksef_day(str(fields["ksef_number"]))
    received_on = taken_on or _optional_date(data, "received_on", errors)
    paid_on = _optional_date(data, "paid_on", errors)
    fields |= {
        "invoice_date": invoice_date,
        "service_end": service_end,
        "received_on": received_on,
        "paid_on": paid_on,
    }
    received_field = "ksef_number" if taken_on else "received_on"
    for field, day in (("invoice_date", invoice_date), (received_field, received_on), ("paid_on", paid_on)):
        if day is not None and day > today:
            errors[field] = "Enter a valid KSeF number." if field == "ksef_number" else "Enter today or earlier."
    if received_on is not None and invoice_date is not None and received_on < invoice_date:
        errors[received_field] = (
            f"This number is from {received_on:%-d %B %Y}. Check it and the invoice date."
            if taken_on
            else "Enter the invoice date or later."
        )

    if fields["ksef_number"] and "ksef_number" not in errors:
        others = seller.purchases.exclude(pk=stored.pk if stored else None)
        if others.filter(ksef_number=fields["ksef_number"]).exists():
            errors["ksef_number"] = "You already have a purchase with this KSeF number."

    if not errors:
        purchase = Purchase(seller=seller, **fields)
        errors = tax_point_errors(seller, purchase) or _month_errors(seller, purchase, stored)

    return fields, errors


def _answers_submitted(
    seller: Seller, data: QueryDict | Mapping[str, str], stored: Purchase
) -> tuple[dict[str, object], dict[str, str]]:
    """What the form changes of a purchase imported from KSeF: the answers about its VAT, the period's end,
    the payment date and the month. The rest is what KSeF holds."""
    errors: dict[str, str] = {}
    answer = _deduct_sent(data, errors)
    deduct = answer["deduct"]
    service_end = _service_end(data, errors)
    paid_on = _optional_date(data, "paid_on", errors)
    if paid_on is not None and paid_on > today_in_poland():
        errors["paid_on"] = "Enter today or earlier."

    fields: dict[str, object] = {
        **answer,
        "fixed_asset": bool(deduct and data.get("fixed_asset")),
        "service_end": service_end,
        "paid_on": paid_on,
        "deducted_in": _month_sent(data, errors) if deduct else None,
    }
    if not errors:
        purchase = copy.copy(stored)
        for name, value in fields.items():
            setattr(purchase, name, value)
        errors = tax_point_errors(seller, purchase) or _month_errors(seller, purchase, stored)

    return fields, errors


def _deduct_sent(data: QueryDict | Mapping[str, str], errors: dict[str, str]) -> dict[str, bool | None]:
    """The answer sent under Deduct VAT, as the model keeps it."""
    deduct, car = DEDUCT.get(str(data.get("deduct", "")), (None, False))
    if deduct is None:
        errors["deduct"] = NO_ANSWER

    return {"deduct": deduct, "car": car}


def deduct_answer(deduct: bool | None, *, car: bool) -> str:  # noqa: FBT001
    """The answer of `DEDUCT` that sends these, or nothing where there is none yet."""
    if deduct is None:
        return ""
    if not deduct:
        return "no"

    return "half" if car else "yes"


def _charged(
    data: QueryDict | Mapping[str, str],
    fields: Mapping[str, object],
    errors: dict[str, str],
    stored: Purchase | None,
    rate: decimal.Decimal | None,
) -> dict[str, object]:
    """What an invoice from Poland states, and the choices only one has: those about deducting its VAT
    are kept where it is deducted."""
    net = entries.submitted_amount(data, errors, "net", "Enter the net amount.", zero=True)
    vat = entries.submitted_amount(data, errors, "vat_charged", "Enter the VAT.")
    in_pln = vat
    if fields["currency"] != nbp.PLN:
        in_pln = entries.submitted_amount(data, errors, "vat_charged_pln", NO_VAT_IN_PLN)
        if in_pln is not None and vat is not None and (in_pln < 0) != (vat < 0):
            errors["vat_charged_pln"] = "Enter it with the same sign as the VAT."

    total = fields["amount"]
    if isinstance(total, decimal.Decimal) and net is not None and vat is not None:
        errors |= _mismatch(net, vat, total)
        # Those stored are not asked about again, as when only the payment date is entered.
        kept = stored is not None and (total, net, vat, in_pln, fields["currency"]) == (
            stored.amount,
            stored.net,
            stored.vat_charged,
            stored.vat_charged_pln,
            stored.currency,
        )
        if not (kept or data.get("amounts_confirmed")):
            errors |= _to_confirm(net, vat, total, None if "vat_charged_pln" in errors else in_pln, rate)

    ksef_number = entries.ksef_number_as_issued(str(data.get("ksef_number", "")).strip().upper())
    if ksef_number and ksef_day(ksef_number) is None:
        errors["ksef_number"] = "Enter a valid KSeF number."

    return {
        "net": net,
        "vat_charged": vat,
        "vat_charged_pln": in_pln,
        "ksef_number": ksef_number,
        "fixed_asset": bool(fields["deduct"] and data.get("fixed_asset")),
        "deducted_in": _month_sent(data, errors) if fields["deduct"] else None,
    }


def _mismatch(net: decimal.Decimal, vat: decimal.Decimal, total: decimal.Decimal) -> dict[str, str]:
    """Why an invoice's net, VAT and total can't be of one invoice, or nothing.

    Where the VAT is negative they are only asked about (`_to_confirm`). Where it isn't, they are refused, a
    correction moving a line without VAT to a rate among them: they look the same as an invoice settling
    advances that states their VAT again, which would be deducted twice (`reading.ADVANCES_NOT_TAKEN_OFF`)."""
    if net > 0 and vat > net * VAT_RATE + ROUNDING and total > 0:
        return {"vat_charged": f"Enter at most {VAT_RATE:.0%} of the net."}
    if vat < 0 or _add_up(net, vat, total):
        return {}

    return {"amount": f"{_together(net, vat)} Check the three amounts."}


def _add_up(net: decimal.Decimal, vat: decimal.Decimal, total: decimal.Decimal) -> bool:
    """Whether the net and the VAT come to the total. It has the lines without VAT too, so it may be
    further from nothing than the two together, but only where all three go the same way. A correction's may
    not: one of the rate alone moves the net into the VAT."""
    if net > 0 and vat > 0 and total > 0:
        return net + vat <= total
    if net < 0 and vat < 0 and total < 0:
        return net + vat >= total

    return net + vat == total


def _together(net: decimal.Decimal, vat: decimal.Decimal) -> str:
    return f"The net and the VAT come to {net + vat}."


def _to_confirm(
    net: decimal.Decimal,
    vat: decimal.Decimal,
    total: decimal.Decimal,
    in_pln: decimal.Decimal | None,
    rate: decimal.Decimal | None,
) -> dict[str, str]:
    """Why to ask whether the amounts are as on the invoice, which they can be, or nothing: those of a
    correction lowering the VAT don't add up, as where a line without VAT goes up too, or the VAT in PLN is
    far from the VAT at NBP's rate."""
    reasons = []
    if vat < 0 and not _add_up(net, vat, total):
        reasons.append(_together(net, vat))
    if in_pln is not None and rate is not None:
        expected = vat * rate
        if abs(in_pln - expected) > abs(expected) * RATES_APART + ROUNDING:
            reasons.append(f"At NBP's rate, the VAT is about PLN {expected:.2f}.")

    return {"amounts_confirmed": " ".join([*reasons, CONFIRM])} if reasons else {}


def _month_sent(data: QueryDict | Mapping[str, str], errors: dict[str, str]) -> datetime.date | None:
    """The month chosen to deduct the VAT in, sent as 2026-12, or nothing for the usual one."""
    value = str(data.get("deducted_in", "")).strip()
    if not value:
        return None

    try:
        return datetime.date.fromisoformat(f"{value}-01")
    except ValueError:
        errors["deducted_in"] = "Choose a month."
        return None


def ksef_day(number: str) -> datetime.date | None:
    """The day KSeF took in the invoice with this number, its second part, or nothing where it is not a KSeF
    number."""
    if not entries.KSEF_NUMBER.fullmatch(number):
        return None

    try:
        return datetime.date.fromisoformat(number.split("-")[1])
    except ValueError:
        return None


def _text(data: QueryDict | Mapping[str, str], field: str, errors: dict[str, str], missing: str = "") -> str:
    """A line of text the form sent, no longer than the model keeps, without the hidden characters a JPK_V7M
    can't state, which come in with text pasted from a PDF. Required where `missing` says what to enter."""
    words = (schema.writable(word) for word in str(data.get(field, "")).split())
    value = " ".join(word for word in words if word)
    longest = LONGEST[field]
    if not value and missing:
        errors[field] = missing
    elif len(value) > longest:
        errors[field] = f"Enter at most {longest} characters."

    return value


def _service_end(data: QueryDict | Mapping[str, str], errors: dict[str, str]) -> datetime.date | None:
    """The day the period billed ends, which may be ahead."""
    day = entries.submitted_date(data, "service_end", errors, "Enter the date.")
    if day is not None and day.year > LAST_YEAR:
        errors["service_end"] = f"Enter 31 December {LAST_YEAR} or earlier."

    return day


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
        number = bare_nip(number)
        if not valid_nip(number):
            errors["supplier_vat_number"] = nip_refusal(number) if number else "Enter the supplier's NIP."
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
        "deduct": deduct_answer(purchase.deduct, car=purchase.car),
        "net": _typed(purchase.net),
        "vat_charged": _typed(purchase.vat_charged),
        "vat_charged_pln": _typed(purchase.vat_charged_pln),
        "ksef_number": purchase.ksef_number,
        "fixed_asset": "1" if purchase.fixed_asset else "",
        "deducted_in": f"{purchase.deducted_in:%Y-%m}" if purchase.deducted_in else "",
    }


def _typed(amount: decimal.Decimal | None) -> str:
    return "" if amount is None else str(amount)


def tax_point_errors(seller: Seller, purchase: Purchase) -> dict[str, str]:
    """Why a purchase's tax point is not one covered here, under the date it comes from, or under the month
    its VAT is deducted in."""
    field = "paid_on" if purchase.tax_point == purchase.paid_on else "service_end"
    registered = seller.vat_registered_from
    earliest = kept_from(seller)
    first_month = earliest.replace(day=1)

    if registered is not None and purchase.tax_point < registered:
        return {field: f"You weren't an active VAT payer before {registered:%-d %B %Y}."}

    if purchase.vat_month < first_month:
        if not (purchase.domestic and purchase.deduct):
            return {field: f"Purchases before {earliest:%-d %B %Y} aren't kept here."}
        # Where the usual month is kept here, only the month chosen is wrong, which `_month_errors` says.
        if purchase.usual_vat_month < first_month:
            return {"deducted_in": _too_early(seller, purchase, first_month)}

    return {}


def _too_early(seller: Seller, purchase: Purchase, first_month: datetime.date) -> str:
    """What to do with an invoice from Poland whose usual month is before the first one kept here."""
    if purchase.lowers_vat:
        return (
            f"If the invoice it corrects is in Purchases, deducted in {first_month:%B %Y} or later, choose that month. "
            "If not, take the VAT off in a JPK_V7M filed elsewhere."
        )

    kept = [month for month in vat_months(purchase) if month >= first_month]
    if not kept:
        return f"Its VAT belongs in a JPK_V7M from before {first_month:%B %Y}, filed elsewhere."

    filed = months_filed(seller)
    month = next((month for month in kept if month not in filed), kept[0])
    choice = f"{month:%B %Y}" if month == kept[-1] else f"a month from {month:%B %Y} to {kept[-1]:%B %Y}"

    return f"Choose {choice}, or deduct the VAT in a JPK_V7M filed elsewhere."


def _month_errors(seller: Seller, purchase: Purchase, stored: Purchase | None) -> dict[str, str]:
    """Why the VAT of an invoice from Poland can't be deducted in the month chosen, or what to choose
    where none was and the usual month is filed."""
    if not (purchase.domestic and purchase.deduct):
        return {}

    usual, *after = vat_months(purchase)
    chosen = purchase.deducted_in
    if purchase.lowers_vat:
        # Taken off in the month it was received in, or together with the invoice it corrects where that
        # is deducted later (art. 86 ust. 19a of the VAT act).
        allowed = chosen in (None, usual) or (chosen > usual and _deducts_from(purchase, chosen, stored))
        message = f"Choose {usual:%B %Y}, or the later month you deduct the invoice it corrects in."
    elif chosen is None:
        return _filed_errors(seller, usual, after, stored)
    else:
        allowed = chosen in (usual, *after)
        message = f"Choose {usual:%B %Y} or one of the three months after it."

    if allowed:
        return {}

    first_month = kept_from(seller).replace(day=1)

    return {"deducted_in": _too_early(seller, purchase, first_month) if usual < first_month else message}


def _filed_errors(
    seller: Seller, usual: datetime.date, after: list[datetime.date], stored: Purchase | None
) -> dict[str, str]:
    """What to choose where the usual month is filed and one of those after it is not."""
    # Deducted there already, from before the month was filed.
    if stored is not None and stored.deduct and stored.vat_month == usual:
        return {}

    filed = months_filed(seller)
    not_filed = [month for month in after if month not in filed]
    if usual not in filed or not not_filed:
        return {}

    return {
        "deducted_in": (
            f"JPK_V7M for {usual:%B %Y} is filed. Choose {not_filed[0]:%B %Y}, or {usual:%B %Y} to correct it."
        )
    }


def _deducts_from(correction: Purchase, month: datetime.date, stored: Purchase | None) -> bool:
    """Whether the month deducts another invoice of a correction's supplier, the correction as it was
    (`stored`) being none."""
    others = correction.seller.purchases.filter(
        supplier_country=POLAND, supplier_vat_number=correction.supplier_vat_number, deduct=True, vat_charged__gt=0
    ).exclude(pk=stored.pk if stored else None)

    return any(other.vat_month == month for other in others)


def store(purchase: Purchase, fields: Mapping[str, object]) -> None:
    """Save a purchase with the fields `submitted` read. Its PLN amounts stay while what they are worked
    out from does (`_basis`), and are otherwise dropped for `record_pln` to work out again. The corrections
    naming it follow a change of whether, how or when its VAT is deducted.

    The add-ons are told of one left without a payment date (`addons.Addon.payment_cleared`)."""
    adding = purchase._state.adding  # noqa: SLF001
    before = None if adding else _basis(purchase)
    answered = None if adding else _answered(purchase)
    for name, value in fields.items():
        setattr(purchase, name, value)

    if _basis(purchase) != before:
        purchase.amount_pln = purchase.net_pln = purchase.rate = purchase.rate_date = None
        purchase.rate_table = ""

    purchase.save()
    if not adding and _answered(purchase) != answered:
        _answer_corrections(purchase)
    if purchase.paid_on is None:
        for addon in addons.installed():
            addon.payment_cleared(purchase)


def answer(purchase: Purchase, *, deduct: bool, car: bool = False, fixed_asset: bool = False) -> None:
    """Save whether the VAT of an invoice from Poland is deducted, as the list of imported ones asks, with
    the period's end it has (`as_invoiced`), and answer the corrections naming it the same.

    It is deducted in its usual month, or in the first of the three after it not filed where that one is.
    One deducted before keeps its month. A correction lowering the VAT goes by the invoice it corrects.
    """
    if not deduct:
        purchase.deducted_in = None
    elif purchase.lowers_vat or not purchase.deduct:
        purchase.deducted_in = _month_to_choose(purchase)

    purchase.deduct = deduct
    purchase.car = deduct and car
    purchase.fixed_asset = deduct and fixed_asset
    purchase.save(update_fields=["deduct", "car", "fixed_asset", "service_end", "deducted_in"])
    _answer_corrections(purchase)


def month_deducted_in(purchase: Purchase) -> datetime.date:
    """The first of the month a purchase not answered yet is deducted in once it is (`answer`)."""
    return _month_to_choose(purchase) or purchase.usual_vat_month


def as_invoiced(purchase: Purchase) -> Purchase | None:
    """A purchase not answered yet as it is where its VAT falls due once invoiced, as for phone, energy,
    rent and leasing (art. 19a ust. 5 pkt 4 of the VAT act): with the invoice's date as its period's end,
    not saved. Nothing where that deducts it no sooner, or taxes it before the days covered here. Its day
    at NBP's rate stays, as the invoice's date came first already."""
    dated = _ending_as_invoiced(purchase)
    if dated is None or month_deducted_in(dated) >= month_deducted_in(purchase):
        return None

    return dated


def _ending_as_invoiced(purchase: Purchase) -> Purchase | None:
    """A purchase with the invoice's date as its period's end, not saved, or nothing where its usual month is no
    sooner then, or it would be taxed before the days covered here."""
    dated = copy.copy(purchase)
    dated.service_end = purchase.invoice_date
    if dated.usual_vat_month >= purchase.usual_vat_month or tax_point_errors(purchase.seller, dated):
        return None

    return dated


def _month_to_choose(purchase: Purchase) -> datetime.date | None:
    """The month to deduct a purchase in where that is not its usual one."""
    return _month_with_corrected(purchase) if purchase.lowers_vat else _first_not_filed(purchase)


def answer_as(correction: Purchase, corrected: Purchase) -> None:
    """Answer a correction as the invoice it corrects is. One raising the VAT goes by its own period's end,
    so where that invoice ends its period on its own date, as one whose VAT falls due once invoiced does, it
    is left to answer in the list, which asks whether its VAT does too (`as_invoiced`). One deducted before
    keeps its date, which `corrections_dated_otherwise` tells of."""
    if corrected.deduct and ends_as_invoiced(corrected) and not correction.deduct and as_invoiced(correction):
        # It may have been answered No with that invoice.
        correction.deduct = None
        correction.save(update_fields=["deduct"])
        return

    answer(correction, deduct=bool(corrected.deduct), car=corrected.car, fixed_asset=corrected.fixed_asset)


def ends_as_invoiced(purchase: Purchase) -> bool:
    """Whether a purchase's period ends on its invoice's date, as it does for one whose VAT falls due once
    invoiced (`as_invoiced`)."""
    return purchase.service_end == purchase.invoice_date


def ended_as_invoiced(purchase: Purchase) -> bool:
    """Whether the user said a purchase `ends_as_invoiced`: an imported invoice can state that day itself, as
    one for a delivery that day does."""
    return ends_as_invoiced(purchase) and purchase.stated_service_end != purchase.service_end


def corrections_dated_otherwise(purchase: Purchase) -> list[Purchase]:
    """The corrections raising the VAT of a purchase that are deducted by the invoice's date where it is not,
    or not where it is. When the supplier's VAT on each falls due decides from when it can be deducted (art. 86
    ust. 10 of the VAT act), so they should go alike, but the month one is in may be filed."""
    raising = [each for each in purchase.corrections.all() if each.deduct and not each.lowers_vat]
    if purchase.deduct and ended_as_invoiced(purchase):
        return [each for each in raising if _ending_as_invoiced(each)]

    return [each for each in raising if ended_as_invoiced(each)]


def _answer_corrections(purchase: Purchase) -> None:
    """Deduct the corrections naming a purchase as it is deducted, once that is answered."""
    if purchase.deduct is None:
        return

    for correction in purchase.corrections.all():
        answer_as(correction, purchase)


def _answered(purchase: Purchase) -> tuple[object, ...]:
    """What the corrections naming a purchase follow."""
    return (purchase.deduct, purchase.car, purchase.fixed_asset, purchase.vat_month)


def _first_not_filed(purchase: Purchase) -> datetime.date | None:
    """The first month after the usual one to deduct a purchase's VAT in where the usual one is filed:
    nothing where it is not, or where they all are, which leaves the usual one to correct."""
    usual, *after = vat_months(purchase)
    filed = months_filed(purchase.seller)

    return next((month for month in after if month not in filed), None) if usual in filed else None


def _month_with_corrected(correction: Purchase) -> datetime.date | None:
    """The month to take a correction's VAT off in: nothing for the usual one, in which it was received,
    or the one the invoice it corrects is deducted in, where that is later (art. 86 ust. 19a of the VAT
    act), however much: a period billed can end long after."""
    corrected = correction.corrects
    if corrected is None or corrected.vat_month <= correction.usual_vat_month:
        return None

    return corrected.vat_month


def to_answer(seller: Seller) -> list[tuple[Purchase, Purchase | None]]:
    """The seller's invoices from Poland whose VAT is still to be decided on, by invoice date, each with
    the one it is likely answered as: the invoice a correction names, or the last one answered from the same
    supplier, or nothing where there is none. A correction whose invoice is not answered yet is left out."""
    bought = list(seller.purchases.select_related("corrects").filter(supplier_country=POLAND))
    answered = {purchase.supplier_vat_number: purchase for purchase in bought if purchase.deduct is not None}

    return [
        (purchase, purchase.corrects or answered.get(purchase.supplier_vat_number))
        for purchase in bought
        if purchase.deduct is None and (purchase.corrects is None or purchase.corrects.deduct is not None)
    ]


def record_pln(purchase: Purchase) -> None:
    """Freeze what a purchase without a PLN amount is worth in PLN, at NBP's rate for the last
    working day before its day (`Purchase.converted_on`). One NBP has no rate for yet is left without.

    As `invoicing.record_revenue` does, NBP is asked outside any transaction.
    """
    if purchase.amount_pln is not None:
        return

    conversion = converted(purchase.amount, purchase.currency, before=purchase.converted_on)
    if conversion is not None:
        _keep_pln(purchase, conversion)


def _keep_pln(purchase: Purchase, conversion: nbp.Conversion) -> None:
    """Write a purchase's PLN amounts and the rate they were converted at, only where the purchase still
    converts from what they were worked out from."""
    with transaction.atomic():
        stored = Purchase.objects.filter(pk=purchase.pk).first()
        if stored is None or _basis(stored) != _basis(purchase):
            return

        purchase.amount_pln = conversion.amount
        if purchase.net is not None:
            rate = decimal.Decimal(1) if conversion.rate is None else conversion.rate
            purchase.net_pln = (purchase.net * rate).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)
        purchase.rate = conversion.rate
        purchase.rate_table = conversion.table
        purchase.rate_date = conversion.effective_date
        purchase.save(update_fields=PLN_FIELDS)


def _basis(purchase: Purchase) -> tuple[object, ...]:
    """What the PLN amounts are worked out from. A rate the invoice states is of no other day."""
    converted_on = None if purchase.own_rate else purchase.converted_on

    return (purchase.amount, purchase.net, purchase.currency, converted_on)


def fill_gaps(purchases: Iterable[Purchase]) -> None:
    """Convert the purchases without a PLN amount whose day (`Purchase.converted_on`) has come. Stops
    where NBP cannot be reached, so an outage costs one wait. A currency and day it has no rate for is
    asked about once, and holds up no other."""
    today = today_in_poland()
    unpublished: set[tuple[str, datetime.date]] = set()
    for purchase in purchases:
        wanted = (purchase.currency, purchase.converted_on)
        if purchase.amount_pln is not None or purchase.converted_on > today or wanted in unpublished:
            continue

        try:
            conversion = nbp.convert(purchase.amount, purchase.currency, before=purchase.converted_on)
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
    a purchase taxed, or stated in a month, outside what its form takes, where nothing would report it.
    One imported from KSeF can't be deleted, and with its VAT not deducted no month states it anyway."""
    bought = [purchase for purchase in seller.purchases.all() if not (purchase.from_ksef and purchase.deduct is False)]
    if not bought:
        return {}

    if registered is None:
        message = "Choose Active VAT payer, or delete your purchases first."
        if any(purchase.from_ksef for purchase in bought):
            message += f" {NOT_DEDUCTED_FIRST}"
        return {"vat_registered": message}

    def taxed_on(purchase: Purchase) -> str:
        message = f"You have a purchase taxed on {purchase.tax_point:%-d %B %Y}."
        return f"{message} {NOT_DEDUCTED_FIRST}" if purchase.from_ksef else message

    earliest = min(bought, key=lambda purchase: purchase.tax_point)
    if earliest.tax_point < registered:
        return {"vat_registered_from": taxed_on(earliest)}

    first = min(bought, key=lambda purchase: (purchase.vat_month, purchase.tax_point))
    if first_month is not None and first.vat_month < first_month:
        return {"first_month_month": taxed_on(first)}

    return {}
