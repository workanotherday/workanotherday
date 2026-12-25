"""Bringing the invoices suppliers in Poland issued to the seller into its purchases, from KSeF.

Every purchase added is what the invoice states, and waits for the user to say whether its VAT is
deducted (`purchases.to_answer`), but for a correction of an invoice answered already. Nothing is
fetched by itself: the seller's token is opened only for a request the user makes (`wad.keys`).
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING

from django.db import transaction

from wad import nbp, purchases
from wad.calendar_utils import today_in_poland
from wad.ksef import reading
from wad.models import GROSZ, POLAND, Purchase

if TYPE_CHECKING:
    from wad.models import Seller

# How long before the year its invoices are read from: one KSeF took in December can be for January,
# and the last days of December are easily missed once the year is over. As long as leaves a year at
# four exports (`reading.WINDOW`).
IN_ADVANCE = datetime.timedelta(days=30)


@dataclasses.dataclass(frozen=True)
class Same:
    """An invoice in KSeF that a purchase typed before, without a KSeF number, looks to be."""

    purchase: Purchase
    invoice: reading.SupplierInvoice


@dataclasses.dataclass(frozen=True)
class Imported:
    """What an import did: the purchases it added, those typed before that it found in KSeF, the
    invoices it doesn't cover, each saying why (`SupplierInvoice.not_covered`), the KSeF numbers of
    those it couldn't read, and how many it left out for having no VAT and for being taxed before the
    purchases kept here (`purchases.kept_from`). A purchase that has its KSeF number is not mentioned."""

    added: tuple[Purchase, ...]
    same: tuple[Same, ...]
    not_covered: tuple[reading.SupplierInvoice, ...]
    unread: tuple[str, ...]
    without_vat: int
    too_early: int


# What an import with nothing to say did.
NOTHING = Imported((), (), (), (), 0, 0)


def import_from_ksef(seller: Seller, ksef_token: str, year: int) -> Imported:
    """Add the invoices suppliers issued to the seller that KSeF took in `year`, or in the days before it
    (`IN_ADVANCE`), and that are not among its purchases yet.

    Raises reading.ReadError where KSeF could not be read, leaving the purchases as they were.
    """
    taken_from = datetime.date(year, 1, 1) - IN_ADVANCE
    taken_to = min(datetime.date(year, 12, 31), today_in_poland())
    read = reading.purchases(seller, ksef_token, taken_from=taken_from, taken_to=taken_to)

    imported = _add(seller, read)
    # NBP is asked outside the transaction, which holds the write lock while it lasts.
    purchases.fill_gaps(imported.added)

    return imported


@transaction.atomic
def _add(seller: Seller, read: list[reading.SupplierInvoice]) -> Imported:
    """Add the invoices read that are to be, in one transaction, which takes the write lock as it begins,
    so a purchase saved meanwhile is seen and not repeated."""
    seller.refresh_from_db()
    known = _Known(seller)

    added: list[Purchase] = []
    same: list[Same] = []
    not_covered: list[reading.SupplierInvoice] = []
    unread: list[str] = []
    without_vat = too_early = 0
    for invoice in read:
        if invoice.ksef_number in known.by_ksef_number:
            continue
        if invoice.issued_on is None:
            unread.append(invoice.ksef_number)
        elif invoice.not_covered:
            not_covered.append(invoice)
        elif not invoice.vat:
            without_vat += 1
        elif typed := known.typed(invoice):
            same.append(Same(typed, invoice))
        else:
            purchase = _purchase(seller, invoice)
            if purchases.tax_point_errors(seller, purchase):
                too_early += 1
                continue

            purchase.corrects = known.corrected(invoice)
            purchase.save()
            if (corrected := purchase.corrects) is not None and corrected.deduct is not None:
                purchases.answer(
                    purchase, deduct=corrected.deduct, car=corrected.car, fixed_asset=corrected.fixed_asset
                )
            known.add(purchase)
            added.append(purchase)

    return Imported(tuple(added), tuple(same), tuple(not_covered), tuple(unread), without_vat, too_early)


class _Known:
    """The seller's purchases from Poland, found by an invoice's KSeF number, or its supplier and number."""

    def __init__(self, seller: Seller) -> None:
        self.by_ksef_number: dict[str, Purchase] = {}
        self._by_number: dict[tuple[str, str], list[Purchase]] = {}
        for purchase in seller.purchases.filter(supplier_country=POLAND):
            self.add(purchase)

    def add(self, purchase: Purchase) -> None:
        if purchase.ksef_number:
            self.by_ksef_number[purchase.ksef_number] = purchase
        key = _number_key(purchase.supplier_vat_number, purchase.invoice_number)
        self._by_number.setdefault(key, []).append(purchase)

    def typed(self, invoice: reading.SupplierInvoice) -> Purchase | None:
        """The purchase typed without a KSeF number that has the invoice's supplier and number."""
        found = self._by_number.get(_number_key(invoice.supplier_nip, invoice.number), [])

        return next((purchase for purchase in found if not purchase.ksef_number), None)

    def corrected(self, correction: reading.SupplierInvoice) -> Purchase | None:
        """The invoice a correction names, by its KSeF number, or else by its number. Nothing where it
        names several, or one that is not here."""
        if len(correction.corrects) != 1:
            return None

        (named,) = correction.corrects
        if named.ksef_number in self.by_ksef_number:
            return self.by_ksef_number[named.ksef_number]

        found = self._by_number.get(_number_key(correction.supplier_nip, named.number), [])

        return found[0] if len(found) == 1 else None


def _number_key(nip: str, number: str) -> tuple[str, str]:
    return nip, number.casefold()


def _purchase(seller: Seller, invoice: reading.SupplierInvoice) -> Purchase:
    """An invoice as a purchase, not saved, whose VAT is still to be decided on. Its PLN amounts are there
    where the invoice is in PLN or states its own rate."""
    purchase = Purchase(
        seller=seller,
        supplier_name=invoice.supplier_name[: purchases.LONGEST["supplier_name"]],
        supplier_country=POLAND,
        supplier_vat_number=invoice.supplier_nip,
        description=invoice.items[: purchases.LONGEST["description"]],
        invoice_number=invoice.number,
        invoice_date=invoice.issued_on,
        received_on=purchases.ksef_day(invoice.ksef_number),
        service_end=invoice.service_end,
        ksef_number=invoice.ksef_number,
        from_ksef=True,
        amount=invoice.total,
        currency=invoice.currency,
        net=invoice.net,
        vat_charged=invoice.vat,
        vat_charged_pln=invoice.vat_pln,
    )
    if invoice.currency == nbp.PLN:
        purchase.amount_pln, purchase.net_pln = invoice.total, invoice.net
    elif invoice.rate is not None:
        purchase.rate = invoice.rate
        purchase.amount_pln, purchase.net_pln = (
            (amount * invoice.rate).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)
            for amount in (invoice.total, invoice.net)
        )

    return purchase
