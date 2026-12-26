"""Bringing the invoices suppliers in Poland issued to the seller into its purchases, from KSeF.

Every purchase added is what the invoice states, and waits for the user to say whether its VAT is
deducted (`purchases.to_answer`), but for most corrections of an invoice answered already
(`purchases.answer_as`). Nothing is fetched by itself: the seller's token is opened only for a request
the user makes (`wad.keys`).
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING

from django.db import transaction

from wad import nbp, purchases, vat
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
    """An invoice in KSeF that a purchase typed before, without its KSeF number, looks to be: by its number, or
    else by its date and total, the number being typed otherwise, or it being another invoice."""

    purchase: Purchase
    invoice: reading.SupplierInvoice


@dataclasses.dataclass(frozen=True)
class Imported:
    """What an import did: the purchases it added, those typed before that it found in KSeF, the
    invoices it doesn't cover, each saying why (`SupplierInvoice.not_covered`), the KSeF numbers of
    those it couldn't read, and how many it left out for having no VAT and for being taxed before the
    purchases kept here (`purchases.kept_from`), and the purchases imported before that it gave the payment
    date their invoice states (`_date_payment`). Any other that has its KSeF number is not mentioned. And the
    filed months it changed (`vat.filed_months_changed`)."""

    added: tuple[Purchase, ...]
    same: tuple[Same, ...]
    not_covered: tuple[reading.SupplierInvoice, ...]
    unread: tuple[str, ...]
    without_vat: int
    too_early: int
    dated: tuple[Purchase, ...] = ()
    filed_months_changed: tuple[datetime.date, ...] = ()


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

    with transaction.atomic():
        # Read once KSeF has answered, which can take long, so a month filed meanwhile is among them.
        filed = vat.filed_purchases(seller)
        imported = _add(seller, read)
    # NBP is asked outside the transaction, which holds the write lock while it lasts.
    purchases.fill_gaps([*imported.added, *imported.dated])

    return dataclasses.replace(imported, filed_months_changed=tuple(vat.filed_months_changed(seller, filed)))


def _add(seller: Seller, read: list[reading.SupplierInvoice]) -> Imported:
    """Add the invoices read that are to be, in the transaction around it, which takes the write lock as it
    begins, so a purchase saved meanwhile is seen and not repeated."""
    seller.refresh_from_db()
    known = _Known(seller, read)

    added: list[Purchase] = []
    same: list[Same] = []
    not_covered: list[reading.SupplierInvoice] = []
    unread: list[str] = []
    dated: list[Purchase] = []
    without_vat = too_early = 0
    for invoice in read:
        if (kept := known.by_ksef_number.get(invoice.ksef_number)) is not None:
            _keep_stated_end(kept, invoice)
            if _date_payment(seller, kept, invoice):
                dated.append(kept)
            continue
        if invoice.issued_on is None:
            unread.append(invoice.ksef_number)
            continue

        purchase = _purchase(seller, invoice)
        if not (invoice.vat or invoice.not_covered):
            without_vat += 1
        elif not invoice.not_covered and (typed := known.typed(purchase) or known.typed_otherwise(purchase)):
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

    return Imported(tuple(added), tuple(same), tuple(not_covered), tuple(unread), without_vat, too_early, tuple(dated))


def _date_payment(seller: Seller, purchase: Purchase, invoice: reading.SupplierInvoice) -> bool:
    """Give a purchase imported before the payment date its invoice states, where it has none and is not
    answered yet, so no month states it. One answered keeps what the user saw when answering. Gives
    whether it did."""
    if not purchase.from_ksef or purchase.deduct is not None or purchase.paid_on is not None:
        return False

    dated = copy.copy(purchase)
    dated.paid_on = _paid_on(purchase, invoice)
    if dated.paid_on is None or purchases.tax_point_errors(seller, dated):
        return False

    purchases.store(purchase, {"paid_on": dated.paid_on})

    return True


def _keep_stated_end(purchase: Purchase, invoice: reading.SupplierInvoice) -> None:
    """Keep the period's end an invoice states for a purchase imported before that was kept. The one the
    purchase goes by stays, as the user may have changed it."""
    if purchase.from_ksef and purchase.stated_service_end is None and invoice.service_end is not None:
        purchase.stated_service_end = invoice.service_end
        purchase.save(update_fields=["stated_service_end"])


def _paid_on(purchase: Purchase, invoice: reading.SupplierInvoice) -> datetime.date | None:
    """The payment date an invoice states, unless it is after the day it was received: it states only payments
    made before it was issued, so that is a date to pay by, entered wrongly. A purchase imported before can
    have an earlier day of receipt than KSeF states (`purchases.ksef_day`)."""
    received = invoice.received_on or purchase.received

    return invoice.paid_on if invoice.paid_on and invoice.paid_on <= received else None


class _Known:
    """The seller's purchases from Poland, found by an invoice's KSeF number, or its supplier, number and
    year, as a supplier can start its numbers again each year."""

    def __init__(self, seller: Seller, read: list[reading.SupplierInvoice]) -> None:
        self._all: list[Purchase] = []
        self.by_ksef_number: dict[str, Purchase] = {}
        self._by_number: dict[tuple[str, str, int], list[Purchase]] = {}
        # What `typed_otherwise` goes by: those typed without a KSeF number, which of them were offered, and
        # the numbers of the invoices read, whole and by their letters and digits.
        self._by_date_and_total: dict[tuple[object, ...], list[Purchase]] = {}
        self._offered: set[Purchase] = set()
        stated = [(each.supplier_nip, each.number, each.issued_on) for each in read if each.issued_on is not None]
        self._stated = {_number_key(nip, number, day) for nip, number, day in stated}
        self._stated_alike = {_number_key(nip, _letters_and_digits(number), day) for nip, number, day in stated}
        for purchase in seller.purchases.filter(supplier_country=POLAND):
            self.add(purchase)

    def add(self, purchase: Purchase) -> None:
        self._all.append(purchase)
        if purchase.ksef_number:
            self.by_ksef_number[purchase.ksef_number] = purchase
        key = _number_key(purchase.supplier_vat_number, purchase.invoice_number, purchase.invoice_date)
        self._by_number.setdefault(key, []).append(purchase)
        if not (purchase.from_ksef or purchase.ksef_number):
            self._by_date_and_total.setdefault(_date_and_total(purchase), []).append(purchase)

    def typed(self, imported: Purchase) -> Purchase | None:
        """The purchase typed with an imported one's supplier, number and year and without a KSeF number, or,
        the total being the same too, with another one, which was mistyped."""
        key = _number_key(imported.supplier_vat_number, imported.invoice_number, imported.invoice_date)
        typed = [purchase for purchase in self._by_number.get(key, []) if not purchase.from_ksef]
        without_number = [purchase for purchase in typed if not purchase.ksef_number]
        mistyped = [purchase for purchase in typed if purchase.ksef_number and purchase.amount == imported.amount]

        return next(iter(without_number or mistyped), None)

    def typed_otherwise(self, imported: Purchase) -> Purchase | None:
        """The purchase typed with an imported one's supplier, date and total, but another number and no KSeF
        number, such as FV 1/11 for FV/1/11. One whose number an invoice read has is that one.

        Of several, the one whose number has the same letters and digits comes first, and one that has those of
        another invoice read comes last. Between them comes one not offered yet: one never offered would be taken
        for an invoice KSeF doesn't have."""
        found = [
            purchase
            for purchase in self._by_date_and_total.get(_date_and_total(imported), [])
            if _number_key(purchase.supplier_vat_number, purchase.invoice_number, purchase.invoice_date)
            not in self._stated
        ]
        if not found:
            return None

        def rank(purchase: Purchase) -> tuple[bool, bool, bool]:
            number = _letters_and_digits(purchase.invoice_number)
            key = _number_key(purchase.supplier_vat_number, number, purchase.invoice_date)
            this = number == _letters_and_digits(imported.invoice_number)

            return not this, key in self._stated_alike, purchase in self._offered

        offered = min(found, key=rank)
        self._offered.add(offered)

        return offered

    def link_corrections(self) -> None:
        """Link each correction to the invoice it names once both are here, whichever came first, and answer
        one not answered yet as that invoice is."""
        for correction in self._all:
            if correction.corrects_id is not None or (corrected := self._corrected(correction)) is None:
                continue

            correction.corrects = corrected
            correction.save(update_fields=["corrects"])
            if correction.deduct is None and corrected.deduct is not None:
                purchases.answer_as(correction, corrected)

    def _corrected(self, correction: Purchase) -> Purchase | None:
        """The supplier's invoice a correction names, by its KSeF number, or else by its number and
        year, where that was not imported under another KSeF number than the correction names. Nothing where
        it is not here, or is itself a correction leading back to this one."""
        nip = correction.supplier_vat_number
        if correction.corrects_date is None:
            return None

        found = [
            purchase
            for purchase in self._by_number.get(
                _number_key(nip, correction.corrects_number, correction.corrects_date), []
            )
            if not (correction.corrects_ksef_number and purchase.from_ksef)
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


def _number_key(nip: str, number: str, issued_on: datetime.date) -> tuple[str, str, int]:
    return nip, number.casefold(), issued_on.year


def _letters_and_digits(number: str) -> str:
    return "".join(filter(str.isalnum, number)).casefold()


def _date_and_total(purchase: Purchase) -> tuple[object, ...]:
    return purchase.supplier_vat_number, purchase.invoice_date, purchase.currency, purchase.amount


def _purchase(seller: Seller, invoice: reading.SupplierInvoice) -> Purchase:
    """An invoice as a purchase, not saved, whose VAT is still to be decided on. Its PLN amounts are there
    where the invoice is in PLN or states its own rate. A correction of several invoices names none."""
    corrected = invoice.corrects[0] if len(invoice.corrects) == 1 else None
    purchase = Purchase(
        seller=seller,
        supplier_name=invoice.supplier_name[: purchases.LONGEST["supplier_name"]],
        supplier_country=POLAND,
        supplier_vat_number=invoice.supplier_nip,
        description=invoice.items[: purchases.LONGEST["description"]],
        invoice_number=invoice.number,
        invoice_date=invoice.issued_on,
        received_on=invoice.received_on or purchases.ksef_day(invoice.ksef_number),
        service_end=invoice.service_end,
        stated_service_end=invoice.service_end,
        ksef_number=invoice.ksef_number,
        from_ksef=True,
        corrects_date=corrected.issued_on if corrected else None,
        corrects_number=corrected.number if corrected else "",
        corrects_ksef_number=corrected.ksef_number if corrected else "",
        amount=invoice.total,
        currency=invoice.currency,
        net=invoice.net,
        vat_charged=invoice.vat,
        vat_charged_pln=invoice.vat_pln,
    )
    purchase.paid_on = _paid_on(purchase, invoice)
    if invoice.currency == nbp.PLN:
        purchase.amount_pln, purchase.net_pln = invoice.total, invoice.net
    elif invoice.rate is not None:
        purchase.rate = invoice.rate
        purchase.amount_pln, purchase.net_pln = (
            (amount * invoice.rate).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)
            for amount in (invoice.total, invoice.net)
        )

    return purchase
