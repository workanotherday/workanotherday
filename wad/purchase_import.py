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
    """An invoice in KSeF that a purchase typed before, without its KSeF number, looks to be."""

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
            continue

        purchase = _purchase(seller, invoice)
        if not (invoice.vat or invoice.not_covered):
            without_vat += 1
        elif not invoice.not_covered and (typed := known.typed(purchase)):
            same.append(Same(typed, invoice))
        elif purchases.tax_point_errors(seller, purchase):
            too_early += 1
        elif invoice.not_covered:
            not_covered.append(invoice)
        else:
            purchase.save()
            known.add(purchase)
            added.append(purchase)
    known.link_corrections()

    return Imported(tuple(added), tuple(same), tuple(not_covered), tuple(unread), without_vat, too_early)


class _Known:
    """The seller's purchases from Poland, found by an invoice's KSeF number, or its supplier and number."""

    def __init__(self, seller: Seller) -> None:
        self._all: list[Purchase] = []
        self.by_ksef_number: dict[str, Purchase] = {}
        self._by_number: dict[tuple[str, str], list[Purchase]] = {}
        for purchase in seller.purchases.filter(supplier_country=POLAND):
            self.add(purchase)

    def add(self, purchase: Purchase) -> None:
        self._all.append(purchase)
        if purchase.ksef_number:
            self.by_ksef_number[purchase.ksef_number] = purchase
        key = _number_key(purchase.supplier_vat_number, purchase.invoice_number)
        self._by_number.setdefault(key, []).append(purchase)

    def typed(self, imported: Purchase) -> Purchase | None:
        """The purchase typed with an imported one's supplier and number and without a KSeF number, or, the
        total being the same too, with another one, which was mistyped. One of another year is another
        invoice, as a supplier can start its numbers again each year."""
        found = self._by_number.get(_number_key(imported.supplier_vat_number, imported.invoice_number), [])
        typed = [
            purchase
            for purchase in found
            if not purchase.from_ksef and purchase.invoice_date.year == imported.invoice_date.year
        ]
        without_number = [purchase for purchase in typed if not purchase.ksef_number]
        mistyped = [purchase for purchase in typed if purchase.ksef_number and purchase.amount == imported.amount]

        return next(iter(without_number or mistyped), None)

    def link_corrections(self) -> None:
        """Link each correction to the invoice it names once both are here, whichever came first, and answer
        one not answered yet as that invoice is."""
        for correction in self._all:
            if correction.corrects_id is not None or (corrected := self._corrected(correction)) is None:
                continue

            correction.corrects = corrected
            correction.save(update_fields=["corrects"])
            if correction.deduct is None and corrected.deduct is not None:
                purchases.answer(
                    correction, deduct=corrected.deduct, car=corrected.car, fixed_asset=corrected.fixed_asset
                )

    def _corrected(self, correction: Purchase) -> Purchase | None:
        """The supplier's invoice a correction names, by its KSeF number, or else by its number, which a
        later invoice can repeat: not one dated after the correction, nor one imported under another KSeF
        number than the correction names. Nothing where that is not here, or is itself a correction leading
        back to this one."""
        nip = correction.supplier_vat_number
        if not correction.corrects_number:
            return None

        found = [
            purchase
            for purchase in self._by_number.get(_number_key(nip, correction.corrects_number), [])
            if purchase.invoice_date <= correction.invoice_date
            and not (correction.corrects_ksef_number and purchase.from_ksef)
        ]
        corrected = self.by_ksef_number.get(correction.corrects_ksef_number) or (found[0] if len(found) == 1 else None)
        if corrected is None or corrected.supplier_vat_number != nip:
            return None

        above: Purchase | None = corrected
        while above is not None:
            if above == correction:
                return None
            above = above.corrects

        return corrected


def _number_key(nip: str, number: str) -> tuple[str, str]:
    return nip, number.casefold()


def _purchase(seller: Seller, invoice: reading.SupplierInvoice) -> Purchase:
    """An invoice as a purchase, not saved, whose VAT is still to be decided on. Its PLN amounts are there
    where the invoice is in PLN or states its own rate. A correction of several invoices names none."""
    corrected = invoice.corrects[0] if len(invoice.corrects) == 1 else reading.Corrected("", "")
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
        corrects_number=corrected.number,
        corrects_ksef_number=corrected.ksef_number,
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
