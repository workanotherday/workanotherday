"""An active VAT payer's month (wad/vat.py): the rows and the figures it states, what stops its
JPK_V7M from being produced, the corrections a change asks for, and the VAT carried from month to
month, which holds each file to the one before it.

The figures are read from the invoices and purchases themselves, so these store both with the PLN
amount each was converted to.
"""

from __future__ import annotations

import datetime
import decimal
import itertools
import uuid
from typing import Any
from unittest import mock

import pytest
from django.urls import reverse
from lxml import etree

from wad import ewidencja, jpk_v7m, obligations, submission, vat, vatue
from wad.mcp import tools
from wad.models import RYCZALT_RATE, Buyer, Contract, Invoice, Purchase, RegisterEntry, Seller, VatReturn, ViesResult
from wad.tests.clock import today_is
from wad.tests.factories import store_correction, store_invoice
from wad.tests.taxpayer import TaxpayerTestCase

D = decimal.Decimal

OCTOBER, NOVEMBER, DECEMBER = 10, 11, 12

STARTED = datetime.date(2024, 1, 1)
REGISTERED = datetime.date(2026, NOVEMBER, 1)
# Both November and December 2026 are over, and December's file is due.
TODAY = datetime.date(2027, 1, 12)

NAMESPACES = {"v7m": jpk_v7m.NAMESPACE}

AMERICAN = ("US", "12-3456789")
SWISS = ("CH", "CHE-123.456.789")
GERMAN = ("DE", "253821484")
POLISH = ("PL", "5261040828")
AUSTRIAN = ("AT", "U12345675")


def last_day(number: int) -> datetime.date:
    """The last day of a month of 2026."""
    return (datetime.date(2026, number, 1) + datetime.timedelta(days=31)).replace(day=1) - datetime.timedelta(days=1)


def vat_on(pln: str) -> decimal.Decimal:
    """23% of an amount, to the grosz."""
    return (D(pln) * D("0.23")).quantize(D("0.01"), rounding=decimal.ROUND_HALF_UP)


class VatTestCase(TaxpayerTestCase):
    """The taxpayer as an active VAT payer from 1 November 2026, on 12 January 2027."""

    _names = itertools.count(1)

    def setUp(self) -> None:
        super().setUp()

        clock = today_is(TODAY)
        clock.__enter__()
        self.addCleanup(clock.__exit__, None, None, None)

        # Each test says which contracts run.
        self.contract.delete()
        self._seller(business_started_on=STARTED, vat_registered_from=REGISTERED, email="me@example.com")

    def _seller(self, **fields: object) -> None:
        """Change the seller."""
        type(self.seller).objects.filter(pk=self.seller.pk).update(**fields)
        self.seller.refresh_from_db()

    def _contract(self, country: str, tax_id: str, number: int = NOVEMBER, *, name: str = "", **fields: object):  # noqa: ANN202
        """A contract running in one month of 2026, with a new buyer."""
        label = name or f"Buyer {next(self._names)}"
        buyer = Buyer.objects.create(
            user=self.user, name=label, address="1 Main Street", country=country, tax_id=tax_id
        )
        terms: dict[str, object] = {
            "name": f"{label} contract",
            "start_date": datetime.date(2026, number, 1),
            "end_date": last_day(number),
            "ryczalt_rate": RYCZALT_RATE,
            **fields,
        }

        return Contract.objects.create(user=self.user, seller=self.seller, buyer=buyer, **terms)

    def _sale(
        self,
        party: tuple[str, str],
        pln: str | None,
        month: int = NOVEMBER,
        *,
        name: str = "",
        contract: dict[str, object] | None = None,
        **fields: object,
    ) -> Invoice:
        """An invoice issued outside KSeF on the last day of a month of 2026 to a new buyer, worth
        `pln` in PLN. `contract` is what its contract has otherwise."""
        record = store_invoice(
            self._contract(*party, month, name=name, **(contract or {})),
            month=datetime.date(2026, month, 1),
            currency="EUR",
        )
        stored = {"state": Invoice.State.ISSUED, "issue_date": last_day(month), **fields}
        if pln is not None and record.vat_rate:
            stored = {"vat_pln": vat_on(pln), **stored}
        Invoice.objects.filter(pk=record.pk).update(revenue_pln=None if pln is None else D(pln), **stored)

        return Invoice.objects.get(pk=record.pk)

    def _purchase(self, pln: str | None, number: int = NOVEMBER, **fields: object) -> Purchase:
        """A purchase from an Irish supplier for a month of 2026, deducted, worth `pln` in PLN."""
        position = next(self._names)
        values: dict[str, object] = {
            "supplier_name": "Example Cloud Ireland Ltd",
            "supplier_country": "IE",
            "supplier_vat_number": "1234567T",
            "invoice_number": f"IE-{position}",
            "invoice_date": last_day(number),
            "service_end": last_day(number),
            "amount": D(pln or "10.00"),
            "currency": "PLN" if pln else "EUR",
            "amount_pln": None if pln is None else D(pln),
            "deduct": True,
            **fields,
        }

        return Purchase.objects.create(seller=self.seller, **values)

    def _polish_purchase(self, net: str, number: int = NOVEMBER, **fields: object) -> Purchase:
        """A purchase from a supplier in Poland for a month of 2026, with 23% VAT on `net`, in PLN."""
        charged = vat_on(net)
        values: dict[str, object] = {
            "supplier_name": "Biuro Lipowa sp. z o.o.",
            "supplier_country": "PL",
            "supplier_vat_number": POLISH[1],
            "invoice_number": f"FV/{next(self._names)}",
            "net": D(net),
            "net_pln": D(net),
            "vat_charged": charged,
            "vat_charged_pln": charged,
            **fields,
        }

        return self._purchase(str(D(net) + charged), number, **values)

    def _month(self, number: int = NOVEMBER, year: int = 2026) -> vat.Month:
        return vat.month(self.seller, year, number)

    def _documents(self, number: int = NOVEMBER) -> list[VatReturn]:
        return list(self.seller.vat_returns.filter(year=2026, month=number))

    def _try(self, number: int = NOVEMBER, *, complete: bool = False, refund: int = 0) -> str:
        """Produce a month's next file from a page showing what is there, and return what it says."""
        newest = next(iter(self._documents(number)), None)
        drawn_beside = str(newest.pk) if newest else ""

        return vat.produce(self.seller, 2026, number, drawn_beside=drawn_beside, complete=complete, refund=refund)

    def _produced(self, number: int = NOVEMBER, *, refund: int = 0) -> VatReturn:
        assert self._try(number, refund=refund) == ""

        return self._documents(number)[0]

    def _filed(self, number: int = NOVEMBER, filed_on: datetime.date = TODAY, *, refund: int = 0) -> VatReturn:
        """The month's next file, produced and filed."""
        document = self._produced(number, refund=refund)
        VatReturn.objects.filter(pk=document.pk).update(state=VatReturn.State.FILED, filed_on=filed_on)
        document.refresh_from_db()

        return document

    def _elsewhere(
        self,
        number: int = NOVEMBER,
        *,
        carried_in: int | None = None,
        to_pay: int = 0,
        refund: int = 0,
        carried_over: int = 0,
    ) -> str:
        """Record a month as filed elsewhere, with what it takes over now unless told otherwise, and
        return what it says."""
        if carried_in is None:
            carried_in = self._month(number).carried_in or 0
        newest = next(iter(self._documents(number)), None)

        return vat.record_elsewhere(
            self.seller,
            2026,
            number,
            drawn_beside=str(newest.pk) if newest else "",
            filed_on=TODAY,
            carried_in=carried_in,
            to_pay=to_pay,
            refund=refund,
            carried_over=carried_over,
        )

    def _status(self, number: int = NOVEMBER) -> vatue.Status:
        _, standing = vat.standings(self.seller, 2026, frozenset(), TODAY)[number]

        return standing.status


def parts_of(document: VatReturn) -> tuple[str, bool, bool]:
    """What a produced file is filed as (CelZlozenia), and whether it has records and a declaration."""
    root = etree.fromstring(bytes(document.xml))

    return (
        jpk_v7m.purpose_of(bytes(document.xml)),
        root.find("v7m:Ewidencja", NAMESPACES) is not None,
        root.find("v7m:Deklaracja", NAMESPACES) is not None,
    )


def declared(document: VatReturn) -> dict[str, int]:
    """The figures the declaration of a produced file states, by field."""
    positions = etree.fromstring(bytes(document.xml)).find("v7m:Deklaracja/v7m:PozycjeSzczegolowe", NAMESPACES)
    assert positions is not None

    return {etree.QName(each).localname: int(each.text or "") for each in positions}


FIRST = (jpk_v7m.Purpose.FIRST, True, True)
CORRECTS_BOTH = (jpk_v7m.Purpose.CORRECTION, True, True)
CORRECTS_RECORDS = (jpk_v7m.Purpose.CORRECTION, True, False)
CORRECTS_DECLARATION = (jpk_v7m.Purpose.CORRECTION, False, True)


class DigestTests(VatTestCase):
    def test_a_month_filed_before_still_reads_as_filed(self) -> None:
        """The digests a file was kept with stand: another field in a row, or another figure stated as
        0, would ask for a correction of every month already filed."""
        self._sale(AMERICAN, "4000.00", name="American")
        self._sale(GERMAN, "2500.55", name="German")
        self._purchase("1000.00", invoice_number="IE-1")

        filed = self._filed()

        assert filed.records == "fb14c6bcdfeb76dc3a5908b9f3dc047eb95e343393d8f6547f629bbf8e70cb7b"
        assert filed.declaration == "fe7f4f9f7cda41d6d39814432db653365ca2894a9e79ef25576dd6d155f7fb93"

    def test_a_month_filed_without_a_corrections_service_date_still_reads_as_filed(self) -> None:
        """As kept before the row stated it: the fields up to GTU_12 alone."""
        invoice = self._sale(AMERICAN, "4000.00")
        cause = Invoice.CorrectionCause.LATER_EVENT
        store_correction(invoice, "-100.00", cause=cause, issued_on=datetime.date(2026, DECEMBER, 5))
        read = self._month(DECEMBER)
        (row,) = read.sales_rows

        assert row.service_end != row.taxed_on
        assert vat._records_digest(read) == vat._digest([[row[:9]], []])

    def test_marking_a_related_party_corrects_the_records_of_a_filed_month(self) -> None:
        invoice = self._sale(AMERICAN, "4000.00")
        filed = self._filed()

        Contract.objects.filter(pk=invoice.contract_id).update(related_party=True)

        assert vat.changed(self._month(), filed) == vat.Parts(records=True, declaration=False)

    def test_a_month_filed_with_its_purchases_by_tax_point_still_reads_as_filed(self) -> None:
        self._purchase("1000.00", invoice_number="IE-2", service_end=datetime.date(2026, 11, 10))
        self._purchase("2000.00", invoice_number="IE-1", service_end=datetime.date(2026, 11, 20))
        filed = self._filed()
        filed.records = vat._records_digest(self._month(), by_tax_point=True)

        assert filed.records != vat._records_digest(self._month())
        assert not any(vat.changed(self._month(), filed))


class DeclarationTests(VatTestCase):
    def test_a_purchase_not_deducted_is_paid_and_one_deducted_is_not(self) -> None:
        """23% of 1000 is 230, due for both."""
        self._purchase("1000.00", deduct=False)

        assert self._month().declaration == {"P_29": 1000, "P_30": 230, "P_37": 1000, "P_38": 230, "P_51": 230}

        self._purchase("1000.00")

        assert self._month().declaration == {
            "P_29": 2000,
            "P_30": 460,
            "P_37": 2000,
            "P_38": 460,
            "P_42": 1000,
            "P_43": 230,
            "P_48": 230,
            "P_51": 230,
        }

    def test_49_groszy_are_rounded_down_and_50_up(self) -> None:
        """Each column's total is rounded: 23% of 100.49 is 23.11, of 50.00 is 11.50."""
        self._purchase("100.49", deduct=False)
        self._purchase("50.00", deduct=False, supplier_country="US", supplier_vat_number="")

        stated = self._month().declaration

        assert (stated["P_29"], stated["P_30"]) == (100, 23)
        assert (stated["P_27"], stated["P_28"]) == (50, 12)

        self._purchase("0.01", deduct=False)

        assert self._month().declaration["P_29"] == 101

    def test_the_rows_are_added_up_before_rounding(self) -> None:
        """Two of 10.40 are 20.80, so 21, where rounding each would state 20."""
        self._sale(AMERICAN, "10.40")
        self._sale(AMERICAN, "10.40")

        assert self._month().declaration["P_11"] == 21

    def test_two_kinds_rounded_down_apart_carry_a_zloty_over(self) -> None:
        """23% of 10.43 is 2.40: due 2 + 2, deducted 4.80 rounded to 5."""
        self._purchase("10.43")
        self._purchase("10.43", supplier_country="US", supplier_vat_number="")

        stated = self._month().declaration

        assert (stated["P_38"], stated["P_48"], stated["P_51"], stated["P_53"], stated["P_62"]) == (4, 5, 0, 1, 1)

        filed = self._filed()

        assert (filed.output_vat, filed.input_vat, filed.to_pay, filed.carried_over) == (4, 5, 0, 1)
        assert self._month(DECEMBER).declaration == {"P_38": 0, "P_39": 1, "P_48": 1, "P_51": 0, "P_53": 1, "P_62": 1}

    def test_two_kinds_rounded_up_apart_leave_a_zloty_to_pay(self) -> None:
        """23% of 50.00 is 11.50: due 12 + 12, deducted 23."""
        self._purchase("50.00")
        self._purchase("50.00", supplier_country="US", supplier_vat_number="")

        month = self._month()

        assert (month.declaration["P_38"], month.declaration["P_48"], month.to_pay) == (24, 23, 1)
        assert "P_62" not in month.declaration

    def test_eu_sales_come_to_the_months_vat_ue(self) -> None:
        """K_12 states what the VAT-UE does, before it rounds each buyer's."""
        self._sale(GERMAN, "100.40")
        self._sale(AUSTRIAN, "200.40")
        self._sale(AMERICAN, "1000.00")

        reported = vatue.month(self.seller, 2026, NOVEMBER)

        assert self._month().columns["K_12"] == D("300.80")
        assert self._month().columns["K_11"] == D("1300.80")
        assert {each.revenue_pln for line in reported.lines for each in line.invoices} == {D("100.40"), D("200.40")}

    def test_a_price_cut_for_a_later_event_is_stated_in_its_own_month(self) -> None:
        """Nothing else was sold, so the month states less than nothing."""
        invoice = self._sale(GERMAN, "1000.00")
        self._filed()
        self._correct(invoice, "-100.50", Invoice.CorrectionCause.LATER_EVENT)

        month = self._month(DECEMBER)

        assert (month.declaration["P_11"], month.declaration["P_37"], month.to_pay) == (-101, -101, 0)
        assert self._status() is vatue.Status.FILED
        assert parts_of(self._produced(DECEMBER)) == FIRST

    def test_a_mistake_corrects_the_month_of_the_invoice(self) -> None:
        invoice = self._sale(GERMAN, "1000.00")
        self._filed()
        self._correct(invoice, "-100.00", Invoice.CorrectionCause.MISTAKE)

        assert self._month().columns["K_11"] == D("900.00")
        assert self._status() is vatue.Status.CORRECTION

    def test_a_mistake_that_moves_no_amount_leaves_the_month_as_filed(self) -> None:
        """A description put right is nothing the file states."""
        invoice = self._sale(GERMAN, "1000.00")
        self._filed()
        self._correct(invoice, "0.00", Invoice.CorrectionCause.MISTAKE)

        assert [row.document for row in self._month().sales_rows] == [invoice.number]
        assert self._status() is vatue.Status.FILED

    def _correct(self, invoice: Invoice, pln: str, cause: str) -> None:
        """Issue a correction of the invoice on 10 December."""
        store_correction(invoice, pln, cause=cause, issued_on=datetime.date(2026, DECEMBER, 10))


class PolishSaleTests(VatTestCase):
    """Sales in Poland with 23% VAT."""

    @staticmethod
    def corrected(
        invoice: Invoice,
        pln: str,
        *,
        cause: str = Invoice.CorrectionCause.MISTAKE,
        issued_on: datetime.date = datetime.date(2026, DECEMBER, 10),
    ) -> Invoice:
        """An issued correction of the invoice, by an amount in PLN before VAT."""
        correction = store_correction(invoice, pln, cause=cause, issued_on=issued_on)
        if correction.vat_rate:
            Invoice.objects.filter(pk=correction.pk).update(vat_pln=vat_on(pln))

        return Invoice.objects.get(pk=correction.pk)

    def test_a_month_with_every_kind_of_sale_and_a_purchase(self) -> None:
        """23% of 1000.50 is 230.12. The file is checked against the schema as it is produced."""
        for party, pln in ((POLISH, "1000.50"), (GERMAN, "2000.00"), (AMERICAN, "3000.00")):
            self._sale(party, pln)
        self._purchase("1000.00")

        month = self._month()
        assert month.declaration == {
            "P_11": 5000,
            "P_12": 2000,
            "P_19": 1001,
            "P_20": 230,
            "P_29": 1000,
            "P_30": 230,
            "P_37": 7001,
            "P_38": 460,
            "P_42": 1000,
            "P_43": 230,
            "P_48": 230,
            "P_51": 230,
        }
        (polish,) = [row for row in month.sales_rows if row.country == "PL"]
        assert (polish.number, polish.amounts) == ("5261040828", (("K_19", D("1000.50")), ("K_20", D("230.12"))))

        document = self._produced()
        file = etree.fromstring(bytes(document.xml))
        assert file.findtext("v7m:Ewidencja/v7m:SprzedazCtrl/v7m:PodatekNalezny", None, NAMESPACES) == "460.12"
        assert (document.output_vat, document.to_pay) == (460, 230)
        assert [line.row.country for line in vatue.month(self.seller, 2026, NOVEMBER).lines] == ["DE"]

    def test_a_price_lowered_by_mistake_is_in_the_month_of_the_correction(self) -> None:
        """Art. 29a ust. 13 of the VAT act, whatever caused it. For ryczałt it stays in the month of the
        invoice (art. 14 ust. 1m PIT)."""
        invoice = self._sale(POLISH, "4000.00")
        self._filed()

        lowered = self.corrected(invoice, "-1000.00", issued_on=datetime.date(2027, 1, 10))

        assert (lowered.revenue_date, lowered.vat_date) == (last_day(NOVEMBER), datetime.date(2027, 1, 10))
        assert self._status() is vatue.Status.FILED
        january = self._month(1, 2027)
        assert (january.columns["K_19"], january.columns["K_20"]) == (D("-1000.00"), D("-230.00"))
        register = ewidencja.register(self.seller, 2026)
        assert sum(entry.amount for entry in register.entries) == D("3000.00")

    def test_a_price_raised_by_mistake_is_in_the_month_of_the_document_corrected(self) -> None:
        """Art. 29a ust. 17. One raising what a correction lowered too far is in that correction's month."""
        invoice = self._sale(POLISH, "4000.00")
        self._filed()

        raised = self.corrected(invoice, "1000.00")

        assert raised.vat_date == last_day(NOVEMBER)
        assert self._status() is vatue.Status.CORRECTION
        lowered = self.corrected(raised, "-2000.00", issued_on=datetime.date(2026, DECEMBER, 12))
        again = self.corrected(lowered, "500.00", issued_on=datetime.date(2027, 1, 10))
        assert again.vat_date == lowered.vat_date == datetime.date(2026, DECEMBER, 12)
        assert self._month().columns["K_20"] == D("1150.00")
        assert self._month(DECEMBER).columns["K_20"] == D("-345.00")

    def test_a_correction_that_moves_the_vat_alone_is_stated(self) -> None:
        """The VAT is rounded line by line, so lines split otherwise can move it by a grosz."""
        invoice = self._sale(POLISH, "4000.00")
        correction = self.corrected(invoice, "0.00")
        Invoice.objects.filter(pk=correction.pk).update(vat_pln=D("-0.01"))

        assert self._month(DECEMBER).columns["K_20"] == D("-0.01")

    def test_a_month_of_less_vat_than_nothing_carries_it_over(self) -> None:
        """The month's file is checked against the schema as it is produced, and the next one takes the
        VAT over."""
        invoice = self._sale(POLISH, "4000.00")
        self._filed()
        self.corrected(invoice, "-1000.00")

        assert self._month(DECEMBER).declaration == {
            "P_19": -1000,
            "P_20": -230,
            "P_37": -1000,
            "P_38": -230,
            "P_51": 0,
            "P_53": 230,
            "P_62": 230,
        }
        filed = self._filed(DECEMBER)
        assert (filed.output_vat, filed.to_pay, filed.carried_over) == (-230, 0, 230)
        assert self._month(1, 2027).declaration == {
            "P_38": 0,
            "P_39": 230,
            "P_48": 230,
            "P_51": 0,
            "P_53": 230,
            "P_62": 230,
        }

    def test_a_registration_during_the_year(self) -> None:
        """Exempt before it, and taxed from it. An exempt price cut for a later event is stated with no
        VAT in the month it is issued in."""
        exempt, taxed = self._sale(POLISH, "1000.00", 10), self._sale(POLISH, "2000.00")

        assert [(each.vat_treatment, each.vat_pln) for each in (exempt, taxed)] == [("zw", None), ("23", D("460.00"))]
        assert self._month().declaration["P_19"] == 2000
        self._filed()

        self.corrected(exempt, "-100.00", cause=Invoice.CorrectionCause.LATER_EVENT)

        assert self._month(DECEMBER).declaration == {"P_10": -100, "P_37": -100, "P_38": 0, "P_51": 0}
        assert parts_of(self._produced(DECEMBER)) == FIRST

    def test_a_contract_is_filed_for_in_the_month_of_its_vat(self) -> None:
        invoice = self._sale(POLISH, "4000.00", DECEMBER)
        self._filed()
        assert not vat.is_filed_for(invoice.contract)

        self._filed(DECEMBER)
        assert vat.is_filed_for(invoice.contract)


class PolishPurchaseTests(VatTestCase):
    """Purchases from suppliers in Poland, whose VAT is deducted and never due. Every file produced is
    checked against the schema."""

    def test_each_answer_to_deduct_vat(self) -> None:
        """All of it, half for a car, each half rounded up, or nothing. JPK_V7M states a fixed asset apart."""
        answers: tuple[tuple[dict[str, Any], dict[str, decimal.Decimal], dict[str, int]], ...] = (
            ({"deduct": False}, {}, {"P_38": 0, "P_51": 0}),
            (
                {},
                {"K_42": D("100.01"), "K_43": D("23.00")},
                {"P_38": 0, "P_42": 100, "P_43": 23, "P_48": 23, "P_51": 0, "P_53": 23, "P_62": 23},
            ),
            (
                {"car": True},
                {"K_42": D("50.01"), "K_43": D("11.50")},
                {"P_38": 0, "P_42": 50, "P_43": 12, "P_48": 12, "P_51": 0, "P_53": 12, "P_62": 12},
            ),
            (
                {"fixed_asset": True},
                {"K_40": D("100.01"), "K_41": D("23.00")},
                {"P_38": 0, "P_40": 100, "P_41": 23, "P_48": 23, "P_51": 0, "P_53": 23, "P_62": 23},
            ),
            (
                {"fixed_asset": True, "car": True},
                {"K_40": D("50.01"), "K_41": D("11.50")},
                {"P_38": 0, "P_40": 50, "P_41": 12, "P_48": 12, "P_51": 0, "P_53": 12, "P_62": 12},
            ),
        )
        for answer, columns, declaration in answers:
            with self.subTest(answer):
                Purchase.objects.all().delete()
                VatReturn.objects.all().delete()
                self._polish_purchase("100.01", **answer)
                month = self._month()

                assert month.sales_rows == ()
                assert dict(month.columns) == columns
                assert month.declaration == declaration
                assert parts_of(self._produced()) == FIRST

    def test_a_month_with_every_kind_of_purchase(self) -> None:
        """23% of a sale of 10 000 is 2300, and of an import of 1000 is 230. Deducted: 460 on a laptop,
        half of 69 on fuel, and the import's 230. 2530 - 460 - 265 = 1805."""
        self._sale(POLISH, "10000.00")
        self._purchase("1000.00")
        self._polish_purchase("2000.00", fixed_asset=True)
        self._polish_purchase("300.00", car=True)

        assert self._month().declaration == {
            "P_19": 10000,
            "P_20": 2300,
            "P_29": 1000,
            "P_30": 230,
            "P_37": 11000,
            "P_38": 2530,
            "P_40": 2000,
            "P_41": 460,
            "P_42": 1150,
            "P_43": 265,
            "P_48": 725,
            "P_51": 1805,
        }
        assert parts_of(self._produced()) == FIRST

    def test_an_invoice_received_the_month_after_the_service(self) -> None:
        """Art. 86 ust. 10b pkt 1 of the VAT act."""
        self._polish_purchase("100.00", received_on=datetime.date(2026, DECEMBER, 2))

        assert self._month().purchase_rows == ()
        (row,) = self._month(DECEMBER).purchase_rows
        assert (row.issued_on, row.received_on) == (last_day(NOVEMBER), datetime.date(2026, DECEMBER, 2))

    def test_an_invoice_deducted_two_months_later(self) -> None:
        """Art. 86 ust. 11 of the VAT act."""
        self._polish_purchase("100.00", deducted_in=datetime.date(2027, 1, 1))

        assert self._month().purchase_rows == self._month(DECEMBER).purchase_rows == ()
        assert self._month(1, 2027).columns["K_43"] == D("23.00")

    def test_an_invoice_entered_after_its_month_was_filed(self) -> None:
        """It corrects that month, or leaves it as filed where a later one is chosen."""
        self._filed()
        purchase = self._polish_purchase("100.00", deducted_in=datetime.date(2026, DECEMBER, 1))

        assert self._status() is vatue.Status.FILED
        assert self._month(DECEMBER).declaration["P_43"] == 23

        Purchase.objects.filter(pk=purchase.pk).update(deducted_in=None)

        assert self._status() is vatue.Status.CORRECTION
        assert parts_of(self._produced()) == CORRECTS_BOTH

    def test_an_invoice_not_deducted_leaves_a_filed_month_as_it_was(self) -> None:
        self._filed()
        self._polish_purchase("100.00", deduct=False)

        assert self._status() is vatue.Status.FILED

    def test_a_correction_that_takes_off_more_than_the_month_deducts(self) -> None:
        """The VAT taken off is paid: 23 due on a purchase from abroad, less 23 - 230 deducted."""
        self._purchase("100.00")
        self._polish_purchase("-1000.00")

        assert self._month().declaration == {
            "P_29": 100,
            "P_30": 23,
            "P_37": 100,
            "P_38": 23,
            "P_42": -900,
            "P_43": -207,
            "P_48": -207,
            "P_51": 230,
        }
        assert parts_of(self._produced()) == FIRST

    def test_a_correction_comes_off_the_vat_carried_over(self) -> None:
        """1000 carried in, less 230."""
        self._elsewhere(carried_over=1000)
        self._polish_purchase("-1000.00", DECEMBER, fixed_asset=True)

        assert self._month(DECEMBER).declaration == {
            "P_38": 0,
            "P_39": 1000,
            "P_40": -1000,
            "P_41": -230,
            "P_48": 770,
            "P_51": 0,
            "P_53": 770,
            "P_62": 770,
        }
        assert parts_of(self._produced(DECEMBER)) == FIRST

    def test_a_ksef_number_entered_after_filing_corrects_the_records(self) -> None:
        purchase = self._polish_purchase("100.00")
        self._filed()

        Purchase.objects.filter(pk=purchase.pk).update(ksef_number="5261040828-20261130-010080DD2B5E-26")

        assert parts_of(self._produced()) == CORRECTS_RECORDS


class RefundTests(VatTestCase):
    """VAT to deduct beyond what is due, asked back to the bank account. Every file produced is checked
    against the schema."""

    TOO_LITTLE = "The excess VAT is now less than the refund you asked for. File this month's JPK_V7M elsewhere."

    def test_all_of_it_after_a_sale_abroad(self) -> None:
        """23% of 10 000. A sale abroad gives the right to 40 days (art. 87 ust. 5 of the VAT act)."""
        self._sale(AMERICAN, "4000.00")
        self._polish_purchase("10000.00")

        document = self._produced(refund=2300)

        assert declared(document) == {
            "P_11": 4000,
            "P_37": 4000,
            "P_38": 0,
            "P_42": 10000,
            "P_43": 2300,
            "P_48": 2300,
            "P_51": 0,
            "P_53": 2300,
            "P_54": 2300,
            "P_560": 1,
        }
        assert (document.refund, document.carried_over) == (2300, 0)

    def test_part_of_it_in_a_month_without_a_sale(self) -> None:
        """180 days (art. 87 ust. 5a of the VAT act), and the rest carried over."""
        self._polish_purchase("10000.00", fixed_asset=True)

        document = self._produced(refund=1000)

        assert declared(document) == {
            "P_38": 0,
            "P_40": 10000,
            "P_41": 2300,
            "P_48": 2300,
            "P_51": 0,
            "P_53": 2300,
            "P_54": 1000,
            "P_58": 1,
            "P_62": 1300,
        }
        assert (document.refund, document.carried_over) == (1000, 1300)

    def test_the_months_that_have_a_sale(self) -> None:
        def price_cut() -> None:
            """December's correction of a sale of November."""
            sale = self._sale(AMERICAN, "4000.00")
            store_correction(
                sale, "-10.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(2026, DECEMBER, 10)
            )

        def taken_back() -> None:
            """A sale of December corrected to nothing."""
            sale = self._sale(AMERICAN, "4000.00", DECEMBER)
            store_correction(
                sale, "-4000.00", cause=Invoice.CorrectionCause.MISTAKE, issued_on=datetime.date(2027, 1, 5)
            )

        self._elsewhere()
        for name, sold, term in (
            ("in Poland", lambda: self._sale(POLISH, "100.00", DECEMBER), "P_560"),
            ("in the EU", lambda: self._sale(GERMAN, "100.00", DECEMBER), "P_560"),
            ("outside the EU", lambda: self._sale(AMERICAN, "100.00", DECEMBER), "P_560"),
            ("a purchase from abroad", lambda: self._purchase("100.00", DECEMBER), "P_58"),
            ("a correction of an earlier sale", price_cut, "P_58"),
            ("a sale corrected to nothing", taken_back, "P_58"),
        ):
            with self.subTest(name):
                Invoice.objects.filter(corrects__isnull=False).delete()
                Invoice.objects.all().delete()
                Contract.objects.all().delete()
                Purchase.objects.all().delete()
                self.seller.vat_returns.filter(month=DECEMBER).delete()
                self._polish_purchase("10000.00", DECEMBER)
                sold()

                figures = declared(self._produced(DECEMBER, refund=100))

                assert [field for field in ("P_560", "P_58") if field in figures] == [term]

    def test_an_exempt_sale_is_not_one(self) -> None:
        """It gives no right to deduct (art. 86 ust. 1 of the VAT act). It is in a month kept here only
        through a correction."""
        exempt = self._sale(POLISH, "1000.00", OCTOBER)
        assert exempt.vat_treatment == "zw"

        assert not vat.Month(2026, OCTOBER, invoices=(exempt,)).has_sale

    def test_three_months_carry_what_was_not_asked_back(self) -> None:
        """October 2300 - 1000 = 1300. November 1300 + 230 - 1530 = 0. December starts from nothing."""
        self._seller(vat_registered_from=datetime.date(2026, OCTOBER, 1))
        self._polish_purchase("10000.00", OCTOBER)
        self._polish_purchase("1000.00")
        self._polish_purchase("100.00", DECEMBER)

        assert self._filed(OCTOBER, refund=1000).carried_over == 1300
        november = self._month().declaration
        assert (november["P_39"], november["P_53"]) == (1300, 1530)
        assert self._filed(refund=1530).carried_over == 0
        december = self._month(DECEMBER).declaration
        assert "P_39" not in december
        assert december["P_62"] == 23

    def test_an_amount_the_month_does_not_have_is_refused(self) -> None:
        self._polish_purchase("100.00")

        assert self._try(refund=24) == vat.REFUND_REFUSAL
        assert self._documents() == []
        assert self._produced(refund=23).refund == 23

    def test_a_filed_month_is_compared_with_the_refund_it_was_filed_with(self) -> None:
        self._polish_purchase("10000.00")
        self._filed(refund=1000)

        assert self._month().declaration["P_54"] == 1000
        assert self._status() is vatue.Status.FILED
        assert self._try() == "Not produced: already filed, and nothing has changed since."

    def test_a_correction_keeps_the_refund(self) -> None:
        self._polish_purchase("10000.00")
        self._filed(refund=1000)
        self._polish_purchase("-5000.00")

        assert self._status() is vatue.Status.CORRECTION
        correction = self._filed()

        assert parts_of(correction) == CORRECTS_BOTH
        assert (correction.refund, correction.carried_over) == (1000, 150)
        figures = declared(correction)
        assert (figures["P_53"], figures["P_54"], figures["P_62"]) == (1150, 1000, 150)
        assert self._status() is vatue.Status.FILED
        assert self._month(DECEMBER).carried_in == 150

    def test_a_month_left_with_less_than_the_refund_goes_elsewhere(self) -> None:
        """Where a correction leaves 805, and then 805 less than nothing."""
        self._polish_purchase("10000.00")
        self._filed(refund=1000)

        for taken_off in ("-6500.00", "-7000.00"):
            with self.subTest(taken_off):
                self._polish_purchase(taken_off)

                assert self._month().elsewhere == (self.TOO_LITTLE,)
                assert self._status() is vatue.Status.CORRECTION
                assert self._try() == f"Not produced: {self.TOO_LITTLE[0].lower()}{self.TOO_LITTLE[1:]}"

        assert self._elsewhere(to_pay=805) == ""
        assert self._status() is vatue.Status.FILED
        assert self._month().elsewhere == ()

    def test_less_carried_in_can_leave_less_than_the_refund(self) -> None:
        self._elsewhere(carried_over=100)
        self._polish_purchase("100.00", DECEMBER)
        self._filed(DECEMBER, refund=120)
        self._elsewhere(carried_over=90)

        assert self._month(DECEMBER).elsewhere == (self.TOO_LITTLE,)

    def test_a_month_that_waits_is_not_sent_elsewhere_yet(self) -> None:
        """What it waits for may bring the refund back."""
        purchase = self._polish_purchase("10000.00")
        self._filed(refund=1000)
        Purchase.objects.filter(pk=purchase.pk).update(deduct=None)

        read = self._month()

        assert read.waits
        assert read.elsewhere == ()

    def test_a_month_filed_elsewhere_with_a_refund(self) -> None:
        assert self._elsewhere(refund=2000, carried_over=300) == ""

        (record,) = self._documents()
        assert (record.refund, record.carried_over) == (2000, 300)
        assert self._month().elsewhere == ()
        assert self._month(DECEMBER).carried_in == 300


class RowTests(VatTestCase):
    def test_tax_numbers_are_stated_as_the_form_takes_them(self) -> None:
        """A member state's as the VAT-UE states it, another's with its prefix and no punctuation."""
        for party in (AMERICAN, SWISS, GERMAN, ("GR", "EL 092395199")):
            self._sale(party, "100.00")

        assert {(row.country, row.number) for row in self._month().sales_rows} == {
            ("US", "123456789"),
            ("CH", "CHE123456789"),
            ("DE", "253821484"),
            ("EL", "092395199"),
        }

    def test_a_suppliers_number_is_stated_the_same_way(self) -> None:
        """One outside the EU may have none."""
        for country, number in (AMERICAN, SWISS, ("GB", "")):
            self._purchase("100.00", supplier_country=country, supplier_vat_number=number)

        stated = {("US", "123456789"), ("CH", "CHE123456789"), ("GB", "BRAK")}
        month = self._month()

        assert {(row.country, row.number) for row in month.sales_rows} == stated
        assert {(row.country, row.number) for row in month.purchase_rows} == stated

    def test_a_car_from_abroad_is_due_whole_and_deducted_by_half(self) -> None:
        """Art. 86a ust. 1 pkt 2 lit. a of the VAT act."""
        self._purchase("100.01", car=True)

        columns = self._month().columns

        assert (columns["K_29"], columns["K_30"]) == (D("100.01"), D("23.00"))
        assert (columns["K_42"], columns["K_43"]) == (D("50.01"), D("11.50"))

    def test_a_purchase_paid_before_its_period_ended_is_in_the_month_it_was_paid(self) -> None:
        self._purchase("100.00", DECEMBER, paid_on=datetime.date(2026, NOVEMBER, 20))

        (row,) = self._month().sales_rows

        assert (row.issued_on, row.taxed_on) == (last_day(DECEMBER), datetime.date(2026, NOVEMBER, 20))
        assert self._month(DECEMBER).sales_rows == ()


class WaitTests(VatTestCase):
    def _waits(self, number: int = NOVEMBER) -> str:
        """The month's one wait, which Produce is refused for."""
        (wait,) = self._month(number).waits

        assert self._month(number).elsewhere == ()
        assert self._month(number).to_pay is None
        assert self._try(number) == f"Not produced: {wait[0].lower()}{wait[1:]}"
        assert not self._documents(number)

        return wait

    def test_an_invoice_not_issued(self) -> None:
        draft = self._sale(GERMAN, None, state=Invoice.State.DRAFT)

        assert self._waits() == f"Issue or delete invoice {draft.number} first."

    def test_an_invoice_with_ksef(self) -> None:
        sent = self._sale(GERMAN, None, state=Invoice.State.SENDING)

        assert self._month().waits == (
            f"Invoice {sent.number} is still being sent to KSeF. Try again in a few minutes.",
        )

    def test_an_invoice_with_no_pln_amount(self) -> None:
        invoice = self._sale(AMERICAN, None)

        assert self._waits() == f"No PLN amount yet for invoice {invoice.number}."

    def test_purchases_with_no_pln_amount(self) -> None:
        self._purchase(None, invoice_number="R-1")

        assert self._waits() == "No PLN amount yet for purchase R-1."

        self._purchase(None, invoice_number="R-2")

        assert self._waits() == "No PLN amount yet for purchases R-1 and R-2."

    def test_purchases_whose_vat_is_not_answered(self) -> None:
        self._polish_purchase("100.00", invoice_number="FV/1", deduct=None)

        assert self._waits() == "Choose whether to deduct the VAT on purchase FV/1."

        # Its PLN amount is not waited for before that.
        self._purchase(None, invoice_number="FV/2", supplier_country="PL", deduct=None)

        assert self._waits() == "Choose whether to deduct the VAT on purchases FV/1 and FV/2."

    def test_the_month_before_not_filed(self) -> None:
        assert self._waits(DECEMBER) == "File JPK_V7M for November 2026 first."

        self._produced()

        assert self._waits(DECEMBER) == "File JPK_V7M for November 2026 first."

    def test_the_vat_carried_from_a_month_filed_elsewhere_not_entered(self) -> None:
        """Registered before the first month kept here, so the last JPK_V7M filed elsewhere says it."""
        self._seller(vat_registered_from=datetime.date(2026, 3, 1), first_month=REGISTERED)

        assert vat.asks_carry(self.seller, self._month())
        assert self._waits() == "Enter the VAT carried over from October 2026."

        self._seller(vat_carried_in=7)

        assert self._month().waits == ()
        assert self._month().declaration["P_39"] == 7

    def test_the_month_of_the_registration_carries_nothing(self) -> None:
        """Whatever was typed while the registration was another day."""
        self._seller(vat_carried_in=7)

        assert not vat.asks_carry(self.seller, self._month())
        assert self._month().carried_in == 0

    def test_the_first_month_of_the_form_asks_for_the_vat_carried_over(self) -> None:
        """A seller registered in 2025 has filed January 2026 on the form before."""
        self._seller(vat_registered_from=datetime.date(2025, 5, 1))

        assert vat.first_month(self.seller) == datetime.date(2026, 2, 1)
        assert self._month(2).waits == ("Enter the VAT carried over from January 2026.",)


class FiledElsewhereRefusalTests(VatTestCase):
    """What sends a month to be filed elsewhere."""

    def _refusal(self, number: int = NOVEMBER) -> str:
        """The month's one reason, which Produce is refused for and the month can be recorded with."""
        (reason,) = self._month(number).elsewhere

        assert self._month(number).to_pay is None
        sentence = self._try(number)
        assert sentence.startswith("Not produced: ")
        assert sentence.removeprefix("Not produced: ").casefold() == reason.casefold()

        return reason

    def test_an_invoice_issued_before_its_period_ended(self) -> None:
        early = self._sale(AMERICAN, "100.00", issue_date=datetime.date(2026, NOVEMBER, 29))

        assert self._refusal() == (
            f"Invoice {early.number} was issued before the end of the period it bills. "
            "File this month's JPK_V7M elsewhere."
        )

    def test_an_invoice_in_pln_issued_and_paid_early_in_its_month_changes_nothing(self) -> None:
        """There is no rate to change (art. 31a), and the payment's month is the same."""
        early = datetime.date(2026, NOVEMBER, 27)
        invoice = self._sale(AMERICAN, "100.00", issue_date=early, currency="PLN", paid_on=early)
        assert self._month().elsewhere == ()

        Invoice.objects.filter(pk=invoice.pk).update(paid_on=datetime.date(2026, NOVEMBER - 1, 30))
        assert "was paid before the end of the period" in self._refusal()

    def _construction(self, entered_on: datetime.date, **fields: object) -> RegisterEntry:
        """November's invoice for construction, issued elsewhere on `entered_on` and in the register."""
        return RegisterEntry.objects.create(
            **{
                "seller": self.seller,
                "issued_elsewhere": True,
                "entered_on": entered_on,
                "revenue_date": datetime.date(2026, NOVEMBER, 30),
                "document": "FV/1",
                "buyer_country": "PL",
                "buyer_tax_id": "5261040828",
                "amount": 20000,
                "rate": "5.50",
            }
            | fields
        )

    def test_construction_issued_elsewhere_sends_the_month_it_was_issued_in_too(self) -> None:
        """Its VAT is due when it is issued (art. 19a ust. 5 pkt 3 lit. a), from a business alone."""
        entry = self._construction(datetime.date(2026, DECEMBER, 2))
        reason = "Invoice FV/1 was issued elsewhere. File this month's JPK_V7M elsewhere."
        assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((reason,), (reason,))

        for fields in ({"rate": "12.00"}, {"buyer_tax_id": ""}, {"buyer_country": "DE"}):
            with self.subTest(fields=fields):
                entry.delete()
                entry = self._construction(datetime.date(2026, DECEMBER, 2), **fields)
                assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((reason,), ())

    def test_a_month_filed_beside_such_an_entry_asks_for_no_correction(self) -> None:
        """One filed before the entry was added does: the invoice was left out of it."""
        self._construction(datetime.date(2026, NOVEMBER, 30))
        assert self._elsewhere() == ""
        filed = self._filed(DECEMBER)
        minute = datetime.timedelta(minutes=1)

        for changed_at, status in (
            (filed.created_at - minute, vatue.Status.FILED),
            (filed.created_at + minute, vatue.Status.CORRECTION),
        ):
            with self.subTest(status=status):
                RegisterEntry.objects.update(
                    entered_on=datetime.date(2026, DECEMBER, 2), vat_months_changed_at=changed_at
                )
                assert self._status(DECEMBER) is status

    def test_construction_in_the_earlier_register_sends_the_month_it_was_issued_in(self) -> None:
        """Not that of its revenue, which was kept elsewhere."""
        self._construction(datetime.date(2026, DECEMBER, 2), issued_elsewhere=False)
        reason = "Invoice FV/1 was issued elsewhere. File this month's JPK_V7M elsewhere."
        assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((), (reason,))

        # Its revenue may have come before the registration.
        self._seller(vat_registered_from=datetime.date(2026, DECEMBER, 1))
        assert self._month(DECEMBER).elsewhere == (reason,)

        RegisterEntry.objects.update(kind=RegisterEntry.Kind.DIFFERENCE)
        assert self._month(DECEMBER).elsewhere == ()

    def test_an_entry_changed_to_construction_after_its_month_was_filed_asks_for_a_correction(self) -> None:
        """A change that puts it in no other month doesn't."""
        self.client.force_login(self.user)
        november, december = datetime.date(2026, NOVEMBER, 30), datetime.date(2026, DECEMBER, 2)
        for entered_on, rate, tax_id in (
            (december, "12.00", "5261040828"),
            (december, "5.50", ""),
            (november, "5.50", "5261040828"),
        ):
            with self.subTest(entered_on=entered_on, rate=rate, tax_id=tax_id):
                VatReturn.objects.all().delete()
                RegisterEntry.objects.all().delete()
                entry = self._construction(entered_on, rate=rate, buyer_tax_id=tax_id)
                assert self._elsewhere() == ""
                self._filed(DECEMBER)
                form = {
                    "revenue_date": "2026-11-30",
                    "document": "FV/1",
                    "buyer_country": "PL",
                    "buyer_tax_id": tax_id,
                    "amount": "20000.00",
                    "rate": rate,
                    "entered_on": entered_on.isoformat(),
                }
                edit = reverse("register_entry_edit", kwargs={"pk": entry.pk})

                self.client.post(edit, {**form, "note": "Site A"})
                assert RegisterEntry.objects.get().note == "Site A"
                assert self._status(DECEMBER) is vatue.Status.FILED

                self.client.post(
                    edit, {**form, "rate": "5.50", "buyer_tax_id": "5261040828", "entered_on": "2026-12-02"}
                )
                assert self._status(DECEMBER) is vatue.Status.CORRECTION

    def test_construction_issued_here_in_a_later_month_sends_both_months_not_filed_yet(self) -> None:
        """From before such invoices were refused. One issued in the month it bills is due in it either way."""
        december = datetime.date(2026, DECEMBER, 2)
        rate: dict[str, object] = {"ryczalt_rate": "5.50"}
        self._sale(("PL", "5261040828"), "1000.00", contract=rate)
        assert self._month().elsewhere == ()

        self._sale(("PL", "5261040828"), "1000.00", contract={"ryczalt_rate": "12.00"}, issue_date=december)
        assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((), ())

        invoice = self._sale(("PL", "5261040828"), "1000.00", contract=rate, issue_date=december)
        reason = (
            f"Invoice {invoice.number} is at the 5.5% ryczałt rate, so its VAT may be due in the month it was issued. "
            "File this month's JPK_V7M elsewhere."
        )
        assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((reason,), (reason,))

        assert self._elsewhere() == ""
        assert (self._month().elsewhere, self._month(DECEMBER).elsewhere) == ((), (reason,))

    def test_an_invoice_paid_before_its_period_ended(self) -> None:
        """Paid in the month before, it refuses both, and both can be recorded as filed elsewhere."""
        paid = self._sale(AMERICAN, "100.00", DECEMBER, paid_on=datetime.date(2026, NOVEMBER, 20))
        reason = (
            f"Invoice {paid.number} was paid before the end of the period it bills. "
            "File this month's JPK_V7M elsewhere."
        )

        assert self._refusal() == reason
        assert self._elsewhere() == ""
        assert self._refusal(DECEMBER) == reason
        assert self._elsewhere(DECEMBER) == ""

    def test_a_filed_month_a_later_invoice_was_paid_in_is_corrected(self) -> None:
        self._filed()
        self._sale(AMERICAN, "100.00", DECEMBER, paid_on=datetime.date(2026, NOVEMBER, 20))

        assert self._status() is vatue.Status.CORRECTION
        assert self._refusal().endswith("File this month's JPK_V7M elsewhere.")
        assert self._elsewhere(to_pay=23) == ""
        assert self._status() is vatue.Status.FILED

    def test_a_buyer_without_a_tax_number(self) -> None:
        invoice = self._sale(("US", ""), "100.00")

        assert self._refusal() == (
            f"The buyer on invoice {invoice.number} has no tax number. File this month's JPK_V7M elsewhere."
        )

    def test_a_buyers_vat_number_of_the_wrong_format(self) -> None:
        invoice = self._sale(("DE", "5206611611"), "100.00")

        assert self._refusal() == (
            f"The buyer's VAT number on invoice {invoice.number} has the wrong format. "
            "File this month's JPK_V7M elsewhere."
        )

    def test_a_buyer_in_poland_whose_invoice_states_no_vat_treatment(self) -> None:
        invoice = self._sale(POLISH, "100.00", vat_treatment="", vat_pln=None)

        assert self._refusal() == (
            f"Invoice {invoice.number} is to a buyer in Poland. File this month's JPK_V7M elsewhere."
        )

    def test_an_exempt_invoice_of_a_month_the_registration_was_dated_back_to(self) -> None:
        self._seller(vat_registered_from=datetime.date(2026, DECEMBER, 1))
        invoice = self._sale(POLISH, "100.00")
        self._seller(vat_registered_from=REGISTERED)

        assert self._refusal() == (
            f"Invoice {invoice.number} is VAT-exempt, but you were already an active VAT payer when its period ended. "
            "File this month's JPK_V7M elsewhere."
        )

    def test_a_correction_of_an_invoice_with_vat_the_registration_was_dated_past(self) -> None:
        """November is not kept here any more and was not filed, so no month stated the VAT December would take off."""
        invoice = self._sale(POLISH, "100.00")
        self._seller(vat_registered_from=datetime.date(2026, DECEMBER, 1))
        lowered = PolishSaleTests.corrected(Invoice.objects.get(pk=invoice.pk), "-50.00")

        assert self._refusal(DECEMBER) == (
            f"Invoice {lowered.number} charges VAT, but you weren't an active VAT payer yet when its period ended. "
            "File this month's JPK_V7M elsewhere."
        )

    def _dated_past_november(self, invoice: Invoice) -> None:
        """Move the registration past the filed November, and check nothing is left to file or say of its
        VAT, which December takes off."""
        self._seller(vat_registered_from=datetime.date(2026, DECEMBER, 1))
        PolishSaleTests.corrected(Invoice.objects.get(pk=invoice.pk), "-50.00")

        assert self._status() is vatue.Status.FILED
        assert vat.unstated(self.seller) == ""
        assert self._month(DECEMBER).elsewhere == ()
        assert [row.amounts for row in self._month(DECEMBER).sales_rows] == [
            (("K_19", D("-50.00")), ("K_20", D("-11.50")))
        ]

    def test_a_registration_dated_past_a_month_filed_here(self) -> None:
        invoice = self._sale(POLISH, "100.00")
        self._filed()

        self._dated_past_november(invoice)

    def test_a_registration_dated_past_a_month_recorded_as_filed_elsewhere(self) -> None:
        invoice = self._sale(POLISH, "100.00")
        assert self._elsewhere() == ""

        self._dated_past_november(invoice)

    def test_a_registration_dated_past_an_invoice_issued_after_its_month_was_filed(self) -> None:
        """The file doesn't state it, so its VAT is still stated nowhere, and December can't take it off."""
        self._filed(filed_on=datetime.date(2026, DECEMBER, 5))
        late = self._sale(POLISH, "100.00", issue_date=datetime.date(2026, DECEMBER, 6))
        self._seller(vat_registered_from=datetime.date(2026, DECEMBER, 1))
        first = PolishSaleTests.corrected(Invoice.objects.get(pk=late.pk), "-50.00")

        assert vat.unstated(self.seller) == (
            f"No JPK_V7M here has the VAT on invoice {late.number}: its period ended before your VAT registration. "
            "Check the registration date."
        )
        assert self._refusal(DECEMBER).startswith(f"Invoice {first.number} charges VAT, but you weren't")

    def test_a_price_raised_with_vat_for_a_later_event(self) -> None:
        """Its month is the one the event arose in, which nothing here records."""
        invoice = self._sale(POLISH, "100.00")
        self._filed()
        raised = PolishSaleTests.corrected(invoice, "50.00", cause=Invoice.CorrectionCause.LATER_EVENT)

        assert self._refusal(DECEMBER) == (
            f"Correction {raised.number} raises the price because of a later event. "
            "File this month's JPK_V7M elsewhere."
        )
        assert self._status() is vatue.Status.FILED

    def test_a_buyer_in_monaco(self) -> None:
        """Its sale is an EU one (art. 2 pkt 3 lit. a of the VAT act), and the VAT-UE is refused too."""
        invoice = self._sale(("MC", "FR24365542273"), "100.00")

        assert self._refusal() == (
            f"Invoice {invoice.number} is to a buyer in Monaco. File this month's JPK_V7M elsewhere."
        )
        assert vatue.month(self.seller, 2026, NOVEMBER).elsewhere

    def test_an_invoice_issued_elsewhere(self) -> None:
        """Only in the month of its revenue."""
        RegisterEntry.objects.create(
            seller=self.seller,
            issued_elsewhere=True,
            entered_on=last_day(NOVEMBER),
            revenue_date=last_day(NOVEMBER),
            document="X/1",
            amount=D("100.00"),
            rate=D("12.00"),
        )

        assert self._refusal() == "Invoice X/1 was issued elsewhere. File this month's JPK_V7M elsewhere."
        assert self._month(DECEMBER).elsewhere == ()

    def test_a_month_a_business_starting_as_a_vat_payer_splits(self) -> None:
        """Registered the day it started, so it owes JPK_EWP for 2026 too."""
        started = datetime.date(2026, NOVEMBER, 15)
        self._seller(business_started_on=started, vat_registered_from=started)

        assert self._refusal() == (
            "You became an active VAT payer on 15 November 2026. File this month's JPK_V7M elsewhere."
        )
        assert obligations.owes_jpk_ewp(self.seller, 2026)

    def test_a_month_the_registration_splits(self) -> None:
        """Above the limit for the exemption that day: the books opened in January owe no JPK_EWP."""
        self._seller(vat_registered_from=datetime.date(2026, NOVEMBER, 15))

        assert self._refusal() == (
            "You became an active VAT payer on 15 November 2026. File this month's JPK_V7M elsewhere."
        )
        assert not obligations.owes_jpk_ewp(self.seller, 2026)
        assert self._elsewhere(to_pay=12) == ""
        assert self._month(DECEMBER).refusals == ()


class FiledMonthsChangedTests(VatTestCase):
    """The filed months a change to the purchases reaches (`vat.filed_months_changed`)."""

    def test_the_purchases_of_filed_months_are_read_at_once(self) -> None:
        """However many are filed, as every change to a purchase reads them twice."""
        self._seller(vat_registered_from=datetime.date(2026, OCTOBER, 1))
        for number in (OCTOBER, NOVEMBER, DECEMBER):
            self._purchase("100.00", number)
            self._elsewhere(number)

        with self.assertNumQueries(2):
            assert len(vat.filed_purchases(self.seller)) == 3

    def test_a_year_is_read_once_however_many_of_its_months_changed(self) -> None:
        """And not at all for months recorded by hand, which have nothing to compare it to."""
        self._seller(vat_registered_from=datetime.date(2026, OCTOBER, 1))
        self._purchase("100.00", OCTOBER)
        self._elsewhere(OCTOBER)
        for number in (NOVEMBER, DECEMBER):
            self._purchase("100.00", number)
            self._filed(number)
        before = vat.filed_purchases(self.seller)

        with mock.patch.object(vat, "months", wraps=vat.months) as months:
            self._purchase("50.00", OCTOBER)
            assert vat.filed_months_changed(self.seller, before) == [datetime.date(2026, OCTOBER, 1)]
            months.assert_not_called()

            self._purchase("50.00", NOVEMBER)
            self._purchase("50.00", DECEMBER)
            assert vat.filed_months_changed(self.seller, before) == [
                datetime.date(2026, number, 1) for number in (OCTOBER, NOVEMBER, DECEMBER)
            ]
            months.assert_called_once_with(self.seller, 2026, [NOVEMBER, DECEMBER])

    def test_a_month_recorded_as_not_filed_meanwhile_is_not_named(self) -> None:
        self._elsewhere()
        before = vat.filed_purchases(self.seller)
        self._purchase("100.00")
        read = vat.filed_purchases

        def taken_back_after(seller: Seller) -> dict[datetime.date, str]:
            stated = read(seller)
            seller.vat_returns.all().delete()
            return stated

        with mock.patch.object(vat, "filed_purchases", taken_back_after):
            assert vat.filed_months_changed(self.seller, before) == []


class UnconfirmedTests(VatTestCase):
    """A VAT number of an EU buyer that VIES does not confirm, which K_12 may not state."""

    def _not_valid(self, invoice: Invoice) -> None:
        """Keep VIES's answer that the number of the invoice's buyer is not valid."""
        Buyer.objects.filter(pk=invoice.buyer_id).update(
            vies_number=f"DE{GERMAN[1]}", vies_result=ViesResult.NOT_VALID, vies_checked_on=TODAY
        )

    def test_a_number_not_valid_in_vies_refuses_the_month_as_its_vat_ue(self) -> None:
        invoice = self._sale(GERMAN, "100.00", name="Kernfeld")
        self._not_valid(invoice)

        assert self._month().unconfirmed == (
            "The VAT number of Kernfeld is not valid in VIES. File this month's JPK_V7M elsewhere.",
        )
        assert self._try().startswith("Not produced: the VAT number of Kernfeld is not valid in VIES.")
        assert vatue.month(self.seller, 2026, NOVEMBER).unconfirmed
        assert self._elsewhere() == ""

    def test_sales_that_come_to_nothing_are_checked_too(self) -> None:
        """The VAT-UE has no row for them, and the JPK_V7M states each."""
        invoice = self._sale(GERMAN, "0.40", name="Kernfeld")
        self._not_valid(invoice)

        assert self._month().unconfirmed
        assert vatue.month(self.seller, 2026, NOVEMBER).refusals == ()

    def test_a_number_changed_after_the_invoice_refuses_the_month(self) -> None:
        invoice = self._sale(GERMAN, "100.00", name="Kernfeld")
        Buyer.objects.filter(pk=invoice.buyer_id).update(tax_id="111111111")

        assert self._month().unconfirmed == (
            (
                f"The VAT number of Kernfeld changed after invoice {invoice.number} was issued. "
                "File this month's JPK_V7M elsewhere."
            ),
        )

    def test_a_filed_month_stays_filed(self) -> None:
        """VIES's answer comes later than the month."""
        invoice = self._sale(GERMAN, "100.00")
        self._filed()
        self._not_valid(invoice)

        assert self._status() is vatue.Status.FILED
        assert self._try() == "Not produced: already filed, and nothing has changed since."


class ProduceTests(VatTestCase):
    def test_a_first_file_keeps_the_months_figures(self) -> None:
        self._sale(GERMAN, "1000.00")
        self._purchase("1000.00", deduct=False)
        self._purchase("100.00")

        document = self._produced()

        assert parts_of(document) == FIRST
        assert document.based_on is None
        assert (document.output_vat, document.input_vat, document.to_pay, document.carried_over) == (253, 23, 230, 0)
        assert document.carried_in == 0
        assert jpk_v7m.filename_of(document) == "JPK_V7M-5206611611-2026-11.xml"

    def test_a_month_before_the_registration_is_not_kept_here(self) -> None:
        assert self._try(OCTOBER) == "Not produced: JPK_V7M for October 2026 can't be produced here."
        assert OCTOBER not in vat.standings(self.seller, 2026, frozenset(), TODAY)

    def test_a_seller_not_registered_keeps_none(self) -> None:
        self._seller(vat_registered_from=None)

        assert self._try() == "Not produced: JPK_V7M for November 2026 can't be produced here."
        assert vat.standings(self.seller, 2026, frozenset(), TODAY) == {}

    def test_only_the_months_asked_for_are_read(self) -> None:
        with mock.patch.object(vat, "months", wraps=vat.months) as read:
            found = vat.standings(self.seller, 2026, frozenset(), TODAY, numbers=[OCTOBER, DECEMBER])

        assert list(found) == [DECEMBER]
        read.assert_called_once_with(self.seller, 2026, [DECEMBER])

    def test_a_month_not_over_yet(self) -> None:
        with today_is(last_day(NOVEMBER)):
            assert self._try() == "Not produced: from 1 December 2026."
        with today_is(datetime.date(2026, DECEMBER, 1)):
            assert self._try() == ""

    def test_a_seller_without_an_email(self) -> None:
        self._seller(email="")

        assert self._try() == "Not produced: enter the seller's email."

    def test_a_file_not_filed_yet_is_not_produced_beside(self) -> None:
        self._produced()

        assert self._try() == (
            "Not produced: JPK_V7M for November 2026 has changed since you opened this page. Check it and try again."
        )
        assert len(self._documents()) == 1

    def test_a_second_press_produces_nothing(self) -> None:
        self._filed()
        self._purchase("100.00")

        assert vat.produce(self.seller, 2026, NOVEMBER, drawn_beside="", complete=False) == (
            "Not produced: JPK_V7M for November 2026 has changed since you opened this page. Check it and try again."
        )

    def test_a_month_with_a_file_on_its_way(self) -> None:
        document = self._produced()
        VatReturn.objects.filter(pk=document.pk).update(state=VatReturn.State.SENDING)

        assert self._try() == "Not produced: the Ministry is still processing a file for November 2026."

    def test_a_filed_month_that_has_not_changed(self) -> None:
        self._filed()

        assert self._try() == "Not produced: already filed, and nothing has changed since."

    def test_a_contract_without_an_invoice_asks_for_the_tick(self) -> None:
        """Every contract that ran in the month. One with a buyer in Poland is invoiced elsewhere."""
        abroad = self._contract(*AMERICAN, name="Northwind")
        domestic = self._contract("PL", "5206611611", name="Polna")
        self._contract(*SWISS, DECEMBER)

        assert vat.uninvoiced(self.seller, self._month()) == [abroad, domestic]
        assert self._try() == "Tick the box to confirm there is nothing else to report."
        assert self._try(complete=True) == ""


class PaymentDateMissingTests(VatTestCase):
    """Months a purchase without its payment date may belong to ask for the tick, and no other does."""

    def _undated(self, invoice_date: str, service_end: str) -> Purchase:
        return self._purchase(
            "100.00",
            invoice_date=datetime.date.fromisoformat(invoice_date),
            service_end=datetime.date.fromisoformat(service_end),
        )

    def _asked(self, *months: tuple[int, int]) -> list[str | None]:
        """The day each month, given by year and number, names for the only purchase, or nothing."""
        asked = []
        for year, number in months:
            found = vat.payment_dates_missing(self.seller, self._month(number, year))
            asked.append(found[0].by.isoformat() if found else None)

        return asked

    def test_every_month_from_the_invoices_to_the_periods_end(self) -> None:
        """Across the year's end: the months it isn't listed in too, each with its last day, and the
        period's own with the day before its end."""
        purchase = self._undated("2026-11-15", "2027-01-14")

        assert self._asked((2026, OCTOBER), (2026, NOVEMBER), (2026, DECEMBER), (2027, 1), (2027, 2)) == [
            None,
            "2026-11-30",
            "2026-12-31",
            "2027-01-13",
            None,
        ]
        assert self._month().purchases == ()

        purchase.paid_on = datetime.date(2026, NOVEMBER, 15)
        purchase.save()

        assert self._asked((2026, NOVEMBER), (2026, DECEMBER), (2027, 1)) == [None, None, None]
        assert self._month().purchases == (purchase,)

    def test_one_from_poland_leaves_its_periods_month_only_if_paid_before_it(self) -> None:
        """Asked about from the month it was received in. In the period's last month a payment moves
        neither the month nor anything it states."""
        self._polish_purchase(
            "100.00",
            invoice_date=datetime.date(2026, OCTOBER, 30),
            received_on=datetime.date(2026, NOVEMBER, 3),
            service_end=datetime.date(2027, 1, 14),
        )

        assert self._asked((2026, OCTOBER), (2026, NOVEMBER), (2026, DECEMBER), (2027, 1), (2027, 2)) == [
            None,
            "2026-11-30",
            "2026-12-31",
            "2026-12-31",
            None,
        ]

    def test_a_period_ending_on_the_first_names_the_month_before(self) -> None:
        self._undated("2026-11-15", "2026-12-01")

        assert self._asked((2026, NOVEMBER), (2026, DECEMBER)) == ["2026-11-30", "2026-11-30"]

    def test_one_invoiced_after_its_period_is_not_asked_about(self) -> None:
        self._undated("2026-12-02", "2026-11-30")

        assert self._asked((2026, NOVEMBER), (2026, DECEMBER)) == [None, None]
        assert self._try() == ""

    def test_the_month_is_produced_once_ticked(self) -> None:
        self._undated("2026-11-15", "2027-01-14")

        assert self._try() == vat.UNCONFIRMED_REFUSAL
        assert self._documents() == []
        assert self._try(complete=True) == ""

    def test_the_month_is_produced_once_the_date_is_entered(self) -> None:
        purchase = self._undated("2026-11-15", "2027-01-14")
        Purchase.objects.filter(pk=purchase.pk).update(paid_on=datetime.date(2026, NOVEMBER, 15))

        assert self._try() == ""
        assert self._documents()[0].output_vat == 23

    def test_a_filed_month_stays_filed(self) -> None:
        """One added after the month was filed asks nothing of it until its payment date moves it there."""
        self._filed()

        purchase = self._undated("2026-11-15", "2027-01-14")

        assert self._status() is vatue.Status.FILED
        assert self._try() == "Not produced: already filed, and nothing has changed since."

        Purchase.objects.filter(pk=purchase.pk).update(paid_on=datetime.date(2026, NOVEMBER, 15))

        assert self._status() is vatue.Status.CORRECTION

    def test_a_correction_asks_too(self) -> None:
        self._filed()
        self._undated("2026-11-15", "2027-01-14")
        self._purchase("100.00")

        assert self._try() == vat.UNCONFIRMED_REFUSAL
        assert self._try(complete=True) == ""


class CorrectionTests(VatTestCase):
    def test_a_purchase_edited_after_filing_corrects_both_parts(self) -> None:
        purchase = self._purchase("1000.00", deduct=False)
        first = self._filed()

        assert self._status() is vatue.Status.FILED

        Purchase.objects.filter(pk=purchase.pk).update(amount_pln=D("1200.00"))

        assert self._status() is vatue.Status.CORRECTION

        correction = self._filed()

        assert parts_of(correction) == CORRECTS_BOTH
        assert correction.based_on == first
        assert correction.to_pay == 276
        assert jpk_v7m.filename_of(correction) == "JPK_V7M-5206611611-2026-11-K1.xml"
        assert self._status() is vatue.Status.FILED

    def test_a_change_of_the_records_alone_keeps_the_months_figures(self) -> None:
        """The file states no VAT to pay, and the month's is still what it was."""
        invoice = self._sale(GERMAN, "1000.00")
        self._purchase("1000.00", deduct=False)
        self._purchase("10.43")
        self._purchase("10.43", supplier_country="US", supplier_vat_number="")
        first = self._filed()
        Contract.objects.filter(pk=invoice.contract_id).update(gtu_12=True)

        correction = self._produced()

        assert parts_of(correction) == CORRECTS_RECORDS
        assert (correction.output_vat, correction.input_vat, correction.to_pay, correction.carried_over) == (
            first.output_vat,
            first.input_vat,
            first.to_pay,
            first.carried_over,
        )
        assert correction.to_pay == 229

    def test_a_change_of_the_carried_vat_alone_corrects_the_declaration(self) -> None:
        """November comes to 1 zloty more than it has to pay, which December takes over once
        November's correction is filed."""
        self._filed()
        self._filed(DECEMBER)
        self._purchase("10.43")
        self._purchase("10.43", supplier_country="US", supplier_vat_number="")

        assert self._status(DECEMBER) is vatue.Status.FILED

        self._filed()

        assert self._status(DECEMBER) is vatue.Status.CORRECTION

        correction = self._produced(DECEMBER)

        assert parts_of(correction) == CORRECTS_DECLARATION
        assert (correction.carried_in, correction.carried_over) == (1, 1)

    def test_the_latest_filed_file_counts(self) -> None:
        """The second correction is held to the first, whatever the first filing stated."""
        purchase = self._purchase("1000.00")
        self._filed()
        for amount in ("1200.00", "1000.00"):
            Purchase.objects.filter(pk=purchase.pk).update(amount_pln=D(amount))
            latest = self._filed()

        assert latest.based_on is not None
        assert latest.based_on.based_on is not None
        assert jpk_v7m.filename_of(latest).endswith("-K2.xml")
        assert self._status() is vatue.Status.FILED


class StandingTests(VatTestCase):
    def test_a_month_is_due_by_the_25th_shifted_to_a_working_day(self) -> None:
        """25 December 2026 is a Friday and a public holiday, and 26 December a Saturday."""
        holidays = frozenset({datetime.date(2026, DECEMBER, 25), datetime.date(2026, DECEMBER, 26)})
        due_on = datetime.date(2026, DECEMBER, 28)

        for today, status in (
            (last_day(NOVEMBER), vatue.Status.NOT_DUE),
            (datetime.date(2026, DECEMBER, 1), vatue.Status.DUE),
            (due_on, vatue.Status.DUE),
            (due_on + datetime.timedelta(days=1), vatue.Status.LATE),
        ):
            _, standing = vat.standings(self.seller, 2026, holidays, today)[NOVEMBER]

            assert (standing.due_on, standing.status, standing.is_settled) == (due_on, status, False)

    def test_the_months_kept_here_up_to_the_current_one(self) -> None:
        """Each with a JPK_V7M due, an empty one included."""
        with today_is(datetime.date(2026, DECEMBER, 10)):
            found = vat.standings(self.seller, 2026, frozenset(), datetime.date(2026, DECEMBER, 10))

        assert list(found) == [NOVEMBER, DECEMBER]
        assert found[DECEMBER][1].status is vatue.Status.NOT_DUE

    def test_a_filed_month_is_not_corrected_for_a_carry_not_known(self) -> None:
        """December is compared again once November, taken back, says what it carries over."""
        self._elsewhere(carried_over=5)
        self._filed(DECEMBER)
        (november,) = self._documents()
        assert vat.record_filed(november, drawn_beside=str(november.pk), filed_on=None, upo="") == ""

        assert self._month(DECEMBER).carried_in is None
        assert self._status(DECEMBER) is vatue.Status.FILED

        self._purchase("100.00", DECEMBER)

        assert self._status(DECEMBER) is vatue.Status.CORRECTION

        Purchase.objects.all().delete()
        self._elsewhere(carried_over=8)

        assert self._status(DECEMBER) is vatue.Status.CORRECTION


class FiledElsewhereTests(VatTestCase):
    def test_the_next_month_carries_what_was_typed(self) -> None:
        assert self._elsewhere(to_pay=0, carried_over=5) == ""

        (record,) = self._documents()
        assert record.is_recorded_by_hand
        assert (record.to_pay, record.carried_over, record.carried_in) == (0, 5, 0)
        assert self._status() is vatue.Status.FILED
        assert self._month(DECEMBER).declaration["P_39"] == 5

    def test_the_month_is_no_longer_checked_here(self) -> None:
        self._elsewhere()
        self._purchase("1000.00")

        assert self._status() is vatue.Status.FILED
        assert self._try() == "Not produced: file any correction elsewhere."

    def test_its_correction_moves_the_next_month_filed_elsewhere_too(self) -> None:
        """December, filed elsewhere, is asked to be corrected while its carry is not November's."""
        self._elsewhere(carried_over=5)
        self._elsewhere(DECEMBER, carried_over=5)

        assert self._status(DECEMBER) is vatue.Status.FILED

        assert self._elsewhere(carried_over=8) == ""

        assert self._documents()[0].based_on == self._documents()[1]
        assert self._month(DECEMBER).carried_in == 8
        assert self._status(DECEMBER) is vatue.Status.CORRECTION

        assert self._elsewhere(DECEMBER, carried_over=8) == ""

        assert self._status(DECEMBER) is vatue.Status.FILED

    def test_a_month_recorded_after_its_carry_changed_is_corrected(self) -> None:
        """December was filed with the 5 zł November carried over, and recorded only once a correction
        of November made that 8 zł."""
        self._elsewhere(carried_over=5)
        self._elsewhere(carried_over=8)

        assert self._elsewhere(DECEMBER, carried_in=5, carried_over=5) == ""

        assert self._documents(DECEMBER)[0].carried_in == 5
        assert self._status(DECEMBER) is vatue.Status.CORRECTION

        assert self._elsewhere(DECEMBER, carried_in=8, carried_over=8) == ""

        assert self._status(DECEMBER) is vatue.Status.FILED

    def test_a_file_not_filed_is_settled_first(self) -> None:
        """What it states may have been filed, so nothing is recorded beside it."""
        self._produced()

        assert self._elsewhere() == (
            "Not recorded: JPK_V7M for November 2026 has changed since you opened this page. Check it and try again."
        )

    def test_a_month_not_over_is_not_recorded(self) -> None:
        with today_is(last_day(NOVEMBER)):
            assert self._elsewhere() == "Not recorded: JPK_V7M for November 2026 can't be filed yet."

    def test_a_month_is_not_recorded_before_the_one_before_it(self) -> None:
        assert self._elsewhere(DECEMBER) == "Not recorded: file JPK_V7M for November 2026 first."

    def test_a_produced_file_is_recorded_as_filed_and_taken_back(self) -> None:
        document = self._produced()

        assert vat.record_filed(document, drawn_beside=str(document.pk), filed_on=TODAY, upo="<UPO/>") == ""

        document.refresh_from_db()
        assert (document.is_filed, document.filed_on, document.upo) == (True, TODAY, "<UPO/>")

        assert vat.record_filed(document, drawn_beside=str(document.pk), filed_on=None, upo="") == ""

        document.refresh_from_db()
        assert (document.state, document.filed_on) == (VatReturn.State.PRODUCED, None)

    def test_a_record_taken_back_is_deleted(self) -> None:
        self._elsewhere()
        (record,) = self._documents()

        assert vat.record_filed(record, drawn_beside=str(record.pk), filed_on=None, upo="") == ""
        assert self._documents() == []

    def test_only_the_newest_file_is_recorded(self) -> None:
        purchase = self._purchase("1000.00")
        first = self._filed()
        Purchase.objects.filter(pk=purchase.pk).update(amount_pln=D("1200.00"))
        self._produced()

        assert vat.record_filed(first, drawn_beside=str(first.pk), filed_on=None, upo="") == (
            "Not recorded: JPK_V7M for November 2026 has changed since you opened this page. Check it and try again."
        )

    def test_a_file_on_its_way_is_not_recorded(self) -> None:
        document = self._produced()
        VatReturn.objects.filter(pk=document.pk).update(state=VatReturn.State.SENDING)

        assert vat.record_filed(document, drawn_beside=str(document.pk), filed_on=TODAY, upo="") == (
            "Not recorded: this file is with the Ministry."
        )


class ListFilingsTests(VatTestCase):
    def test_each_months_figures_are_stated_as_they_stood_after_its_file(self) -> None:
        """What an assistant reads: a correction of the records alone states the month's figures, and a
        month filed elsewhere what was typed, with no purpose."""
        bought = self._purchase("100.00", deduct=False)
        self._filed()
        Purchase.objects.filter(pk=bought.pk).update(invoice_number="IE-corrected")
        self._filed()
        assert self._elsewhere(DECEMBER, to_pay=5, carried_over=7) == ""

        stated = tools.list_filings(self.user, {"seller_id": str(self.seller.pk), "year": 2026})["vat_returns"]

        fields = ("month", "state", "purpose", "output_vat", "input_vat", "to_pay", "carried_in", "carried_over")
        assert [tuple(each[field] for field in fields) for each in stated] == [
            (DECEMBER, "filed", None, None, None, 5, 0, 7),
            (NOVEMBER, "filed", "correction", 23, 0, 23, 0, 0),
            (NOVEMBER, "filed", "first", 23, 0, 23, 0, 0),
        ]


class ClaimTests(VatTestCase):
    """What the claim for sending holds a file to: it corrects the month's latest filed file, and
    carries in what the month before carries over."""

    def _claim(self, document: VatReturn) -> None:
        """Claim a file, read afresh as the request sending it does."""
        submission.claim_for_sending(VatReturn.objects.get(pk=document.pk))

        assert VatReturn.objects.get(pk=document.pk).is_in_flight

    def _refused(self, document: VatReturn) -> str:
        """What the claim of a file is refused with, which leaves it to be sent later."""
        with pytest.raises(submission.FilingStateError) as refused:
            submission.claim_for_sending(VatReturn.objects.get(pk=document.pk))

        assert VatReturn.objects.get(pk=document.pk).is_sendable

        return str(refused.value)

    def _carries(self, number: int, carried_over: int) -> VatReturn:
        """Record a month filed elsewhere with what it carries over, and return the record."""
        assert self._elsewhere(number, carried_over=carried_over) == ""

        return self._documents(number)[0]

    def test_the_first_month_is_sent_with_nothing_carried_in(self) -> None:
        self._claim(self._produced())

    def test_the_first_month_is_sent_with_the_typed_carry_until_it_changes(self) -> None:
        self._seller(vat_registered_from=datetime.date(2026, 3, 1), first_month=REGISTERED, vat_carried_in=7)
        document = self._produced()

        for changed, reason in (
            (8, "The VAT carried over from October 2026 changed. Delete this file and produce it again."),
            (None, "Enter the VAT carried over from October 2026."),
        ):
            self._seller(vat_carried_in=changed)

            assert self._refused(document) == reason

        self._seller(vat_carried_in=7)

        self._claim(document)

    def test_a_first_filing_is_held_to_the_carry_of_the_month_before(self) -> None:
        self._carries(NOVEMBER, 5)
        document = self._produced(DECEMBER)
        self._carries(NOVEMBER, 8)

        assert self._refused(document) == (
            "The VAT carried over from November 2026 changed. Delete this file and produce it again."
        )

        self._carries(NOVEMBER, 5)

        self._claim(document)

    def test_a_file_is_not_sent_once_the_month_before_is_no_longer_filed(self) -> None:
        november = self._filed()
        document = self._produced(DECEMBER)

        assert vat.record_filed(november, drawn_beside=str(november.pk), filed_on=None, upo="") == ""

        assert self._refused(document) == "File JPK_V7M for November 2026 first."

    def test_the_claim_reads_the_registration_as_it_is_now(self) -> None:
        """Moved after the send read the file: November is no longer the first month, is split, or is
        not kept here."""
        pk = self._produced().pk

        for registered, reason in (
            (datetime.date(2026, 10, 1), "File JPK_V7M for October 2026 first."),
            (
                datetime.date(2026, NOVEMBER, 15),
                "You became an active VAT payer on 15 November 2026. File this month's JPK_V7M elsewhere.",
            ),
            (datetime.date(2026, DECEMBER, 1), "JPK_V7M for November 2026 can't be sent from here."),
            (None, "JPK_V7M for November 2026 can't be sent from here."),
        ):
            self._seller(vat_registered_from=REGISTERED)
            document = VatReturn.objects.select_related("seller").get(pk=pk)
            self._seller(vat_registered_from=registered)

            with self.subTest(registered=registered), pytest.raises(submission.FilingStateError) as refused:
                submission.claim_for_sending(document)

            assert str(refused.value) == reason

    def test_a_correction_is_held_to_the_carry_of_the_month_before(self) -> None:
        self._carries(NOVEMBER, 5)
        self._filed(DECEMBER)
        self._purchase("100.00", DECEMBER)
        correction = self._produced(DECEMBER)
        self._carries(NOVEMBER, 8)

        assert self._refused(correction) == (
            "The VAT carried over from November 2026 changed. Delete this file and produce it again."
        )

    def test_a_first_filing_is_not_sent_once_another_is_filed(self) -> None:
        """Made beside a filed one by a restore or a race, it corrects nothing."""
        document = self._produced()
        self._copy(document, state=VatReturn.State.FILED, filed_on=TODAY)

        assert self._refused(document) == (
            "JPK_V7M for November 2026 is already filed. Delete this file and produce it again as a correction."
        )

    def test_a_correction_is_not_sent_once_another_is_filed(self) -> None:
        self._filed()
        self._purchase("100.00")
        correction = self._produced()
        self._copy(correction, state=VatReturn.State.FILED, filed_on=TODAY)

        assert self._refused(correction) == (
            "Another JPK_V7M for November 2026 was filed after this correction was produced. "
            "Delete the correction and produce it again."
        )

    def test_nothing_is_sent_while_the_month_before_has_a_correction_on_its_way(self) -> None:
        """Its acceptance may change the carry. A first filing and a correction alike wait for it,
        and go once it is settled."""
        self._filed()
        first = self._produced(DECEMBER)
        self._purchase("100.00")
        earlier = self._produced()
        self._claim(earlier)

        assert self._refused(first) == "The Ministry is still processing JPK_V7M for November 2026."

        VatReturn.objects.filter(pk=first.pk).update(state=VatReturn.State.FILED, filed_on=TODAY)
        self._purchase("100.00", DECEMBER)
        correction = self._produced(DECEMBER)

        assert self._refused(correction) == "The Ministry is still processing JPK_V7M for November 2026."

        VatReturn.objects.filter(pk=earlier.pk).update(state=VatReturn.State.FILED, filed_on=TODAY)

        self._claim(correction)

    def test_a_claim_of_the_month_before_that_lapsed_holds_nothing(self) -> None:
        """It never got the gateway's reference, so nothing of it is on its way."""
        self._filed()
        december = self._produced(DECEMBER)
        self._purchase("100.00")
        earlier = self._produced()
        self._claim(earlier)
        VatReturn.objects.filter(pk=earlier.pk).update(sent_at=submission.before_now(2 * submission.CLAIM_LAPSES))

        self._claim(december)

        assert VatReturn.objects.get(pk=earlier.pk).is_sendable

    def _copy(self, document: VatReturn, **fields: object) -> None:
        """Another file of the document's month."""
        copy = VatReturn.objects.get(pk=document.pk)
        copy.pk = uuid.uuid4()
        copy._state.adding = True
        for field, value in fields.items():
            setattr(copy, field, value)
        copy.save()
