"""Suppliers' invoices read from KSeF and brought into purchases (wad/purchase_import.py)."""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING, Any, ClassVar
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils.html import escape
from ksef2 import ExceptionCode, KSeFApiError, KSeFAuthError, KSeFPermissionDeniedError, KSeFRateLimitError
from ksef2.clients import ExportedInvoices

from wad import keys, nbp, purchase_import, purchases, vat
from wad.calendar_utils import LAST_YEAR, POLAND_TZ
from wad.fakes import fa3
from wad.fakes.ksef import Ksef, Outcome
from wad.ksef import reading
from wad.mcp import tools
from wad.mcp.tools import ToolError
from wad.models import Purchase, Seller, VatReturn
from wad.tests.clock import today_is
from wad.tests.factories import log_in, seal_token
from wad.tests.http import NBP_API
from wad.tests.ksef import talking_to
from wad.tests.supplier_invoices import SUPPLIER, USED_GOODS_MARGIN, supplier_invoice, taken
from wad.tests.test_purchases import POLISH, PurchaseTestCase

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.test.client import _MonkeyPatchedWSGIResponse as HttpResponse

D = decimal.Decimal
TOKEN = "test-token"
ME = "5206611611"
KSEF_NUMBER = "1234563218-20261120-0100A0C0FFEE-12"
ISSUED = datetime.date(2026, 11, 20)
AT_23 = {"P_13_1": "100.00", "P_14_1": "23.00", "P_15": "123.00"}
LESS = {"P_13_1": "-50.00", "P_14_1": "-11.50", "P_15": "-61.50"}
# A lease paid by the quarter, whose period ends after the last month its VAT can be deducted in, February.
QUARTER = "<OkresFa><P_6_Od>2027-01-01</P_6_Od><P_6_Do>2027-03-31</P_6_Do></OkresFa>"


class ReadingTests(SimpleTestCase):
    """What is read of a supplier's invoice (`reading.read_purchase`)."""

    def _read(self, summary: Mapping[str, str] = AT_23, **invoice: object) -> reading.SupplierInvoice:
        xml = supplier_invoice("FV/1", summary, **{"issued": ISSUED, "buyer_nip": ME, **invoice})  # ty: ignore[invalid-argument-type]
        return reading.read_purchase(KSEF_NUMBER, xml)

    def test_an_invoice_in_pln(self) -> None:
        read = self._read(lines=["<P_7>Phone</P_7>", "<P_7>Case</P_7>", "<P_7>Phone</P_7>"])

        assert read == reading.SupplierInvoice(
            ksef_number=KSEF_NUMBER,
            number="FV/1",
            supplier_name="Sklep Sp. z o.o.",
            supplier_nip=SUPPLIER,
            issued_on=ISSUED,
            service_end=ISSUED,
            currency="PLN",
            net=D("100.00"),
            vat=D("23.00"),
            vat_pln=D("23.00"),
            total=D("123.00"),
            items="Phone, Case",
        )

    def test_the_rates_are_added_up_and_what_has_no_vat_is_only_in_the_total(self) -> None:
        read = self._read(
            {
                "P_13_1": "100.00",
                "P_14_1": "23.00",
                "P_13_2": "50.00",
                "P_14_2": "4.00",
                "P_13_3": "20.00",
                "P_14_3": "1.00",
                "P_13_4": "10.00",
                "P_14_4": "0.40",
                "P_13_7": "30.00",
                "P_15": "238.40",
            }
        )

        assert (read.net, read.vat, read.total) == (D("180.00"), D("28.40"), D("238.40"))
        assert not read.not_covered

    def test_vat_in_another_currency_is_the_pln_the_invoice_states(self) -> None:
        summary = {
            "P_13_1": "100.00",
            "P_14_1": "23.00",
            "P_14_1W": "97.75",
            "P_13_2": "10.00",
            "P_14_2": "0.80",
            "P_14_2W": "3.40",
            "P_15": "133.80",
        }
        line = "<P_7>Phone</P_7><KursWaluty>4.25</KursWaluty>"
        read = self._read(summary, currency="EUR", lines=[line, line])

        assert (read.net, read.vat, read.vat_pln, read.rate) == (D("110.00"), D("23.80"), D("101.15"), D("4.25"))

    def test_a_rate_stated_two_ways_or_not_at_all_is_none(self) -> None:
        summary = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"}
        rates = ["<P_7>A</P_7><KursWaluty>4.25</KursWaluty>", "<P_7>B</P_7><KursWaluty>4.30</KursWaluty>"]

        assert self._read(summary, currency="EUR", lines=rates).rate is None
        assert self._read(summary, currency="EUR").rate is None
        assert self._read(lines=rates[:1]).rate is None

    def test_no_vat_in_pln_is_not_covered(self) -> None:
        assert self._read(currency="EUR").not_covered == reading.NO_VAT_IN_PLN

    def test_each_kind_is_read_at_its_own_amounts(self) -> None:
        named = [("FV/0", "")]
        for kind, corrects, summary in (
            ("VAT", [], AT_23),
            ("UPR", [], AT_23),
            ("ZAL", [], AT_23),
            ("ROZ", [], AT_23),
            ("KOR", named, LESS),
            ("KOR_ZAL", named, LESS),
            ("KOR_ROZ", named, LESS),
        ):
            with self.subTest(kind):
                read = self._read(summary, kind=kind, corrects=corrects)

                assert (read.net, read.vat, read.total) == (
                    D(summary["P_13_1"]),
                    D(summary["P_14_1"]),
                    D(summary["P_15"]),
                )
                assert not read.not_covered

    def test_an_advance_states_its_own_rate_and_the_day_it_was_paid(self) -> None:
        summary = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "96.60", "P_15": "123.00"}
        read = self._read(summary, kind="ZAL", currency="EUR", dated="<P_6>2026-11-18</P_6>", advance_rate="4.20")

        assert (read.rate, read.service_end) == (D("4.20"), datetime.date(2026, 11, 18))

    def test_the_last_payment_of_an_advance_dates_it(self) -> None:
        parts = "".join(
            f"<ZaliczkaCzesciowa><P_6Z>{day}</P_6Z><P_15Z>61.50</P_15Z></ZaliczkaCzesciowa>"
            for day in ("2026-11-12", "2026-11-17")
        )

        period = "<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2027-11-30</P_6_Do></OkresFa>"

        for dated in ("", period):
            assert self._read(kind="ZAL", parts=parts, dated=dated).service_end == datetime.date(2026, 11, 17)
        assert self._read(kind="ROZ", parts=parts, dated=period).service_end == datetime.date(2027, 11, 30)

    def test_the_day_its_vat_falls_due(self) -> None:
        period = "<OkresFa><P_6_Od>2026-11-01</P_6_Od><P_6_Do>2026-11-30</P_6_Do></OkresFa>"
        days = ["<P_6A>2026-11-05</P_6A><P_7>A</P_7>", "<P_6A>2026-11-09</P_6A><P_7>B</P_7>"]
        cases: tuple[tuple[str, dict[str, Any], int], ...] = (
            ("the end of its period", {"dated": period}, 30),
            ("its delivery", {"dated": "<P_6>2026-11-03</P_6>"}, 3),
            ("its last line's", {"lines": days}, 9),
            ("a line without a day is its issue date's", {"lines": [*days, "<P_7>C</P_7>"]}, 20),
        )
        for case, invoice, day in cases:
            with self.subTest(case):
                assert self._read(**invoice).service_end == datetime.date(2026, 11, day)

    def test_the_day_it_was_paid_in_full(self) -> None:
        parts = "".join(
            f"<ZaplataCzesciowa><KwotaZaplatyCzesciowej>61.50</KwotaZaplatyCzesciowej>"
            f"<DataZaplatyCzesciowej>{day}</DataZaplatyCzesciowej></ZaplataCzesciowa>"
            for day in ("2026-11-19", "2026-11-12")
        )
        for case, payment, paid_on in (
            ("paid at once", "<Zaplacono>1</Zaplacono><DataZaplaty>2026-11-18</DataZaplaty>", 18),
            ("paid in parts", f"<ZnacznikZaplatyCzesciowej>2</ZnacznikZaplatyCzesciowej>{parts}", 19),
            ("part of it paid", f"<ZnacznikZaplatyCzesciowej>1</ZnacznikZaplatyCzesciowej>{parts}", None),
            ("to be paid", "<TerminPlatnosci><Termin>2026-12-04</Termin></TerminPlatnosci>", None),
            ("nothing said", "", None),
        ):
            with self.subTest(case):
                assert self._read(payment=payment).paid_on == (paid_on and datetime.date(2026, 11, paid_on))

    def test_what_a_correction_corrects(self) -> None:
        october = datetime.date(2026, 10, 5)
        read = self._read(LESS, kind="KOR", corrects=[("FV/0", KSEF_NUMBER), ("FV/9", "")], corrected_on=october)

        assert read.corrects == (
            reading.Corrected(october, "FV/0", KSEF_NUMBER),
            reading.Corrected(october, "FV/9", ""),
        )

    def test_what_is_not_covered_says_why(self) -> None:
        for reason, summary, invoice in (
            (reading.MARGIN_SCHEME, {"P_13_11": "100.00", "P_15": "100.00"}, {"margin": USED_GOODS_MARGIN}),
            (reading.MARGIN_SCHEME, {**AT_23, "P_15": "123.00"}, {"margin": USED_GOODS_MARGIN}),
            (reading.REVERSE_CHARGE, {"P_13_10": "100.00", "P_15": "100.00"}, {}),
            (reading.REVERSE_CHARGE, {"P_13_8": "100.00", "P_15": "100.00"}, {"reverse_charge": True}),
            (reading.CASH_ACCOUNTING, AT_23, {"cash": True}),
        ):
            with self.subTest(reason, summary=summary):
                assert self._read(summary, **invoice).not_covered == reason

    def test_a_settling_invoice_stating_the_advances_vat_again_is_not_covered(self) -> None:
        """What was left to pay (P_15) is less than its net and VAT come to."""
        for total, reason in (("123.00", ""), ("122.50", ""), ("61.50", reading.ADVANCES_NOT_TAKEN_OFF)):
            with self.subTest(total):
                assert self._read({**AT_23, "P_15": total}, kind="ROZ").not_covered == reason

    def test_an_invoice_of_fa_2_is_read_alike(self) -> None:
        xml = supplier_invoice("FV/1", AT_23, issued=ISSUED, buyer_nip=ME)
        fa_2 = xml.replace(
            b"http://crd.gov.pl/wzor/2025/06/25/13775/", b"http://crd.gov.pl/wzor/2023/06/29/12648/"
        ).replace(b"FA (3)", b"FA (2)")

        assert fa_2 != xml
        assert reading.read_purchase(KSEF_NUMBER, fa_2) == reading.read_purchase(KSEF_NUMBER, xml)

    def test_what_cannot_be_read_is_known_by_its_ksef_number(self) -> None:
        xml = supplier_invoice("FV/1", AT_23, issued=ISSUED, buyer_nip=ME)
        entity = b'<!DOCTYPE Faktura [<!ENTITY day SYSTEM "file:///etc/hostname">]>'
        for case, document in (
            ("not XML", b"FV/1"),
            ("another schema", b"<Invoice/>"),
            ("no supplier", xml.replace(b"Podmiot1", b"Podmiot9")),
            ("an amount that is no number", xml.replace(b"23.00", b"a lot")),
            ("an amount past any", xml.replace(b"123.00", b"9999999999999.00")),
            ("a year past any", xml.replace(b"<P_1>2026", b"<P_1>9026")),
            ("a day from outside it", entity + xml.replace(b"<P_1>2026-11-20", b"<P_1>&day;")),
        ):
            with self.subTest(case):
                read = reading.read_purchase(KSEF_NUMBER, document)

                assert (read.ksef_number, read.issued_on) == (KSEF_NUMBER, None)


class PurchaseImportTestCase(PurchaseTestCase):
    """The taxpayer of `test_purchases`, whose suppliers' invoices the fake KSeF holds."""

    def setUp(self) -> None:
        super().setUp()

        Seller.objects.filter(pk=self.seller.pk).update(nip=ME)
        self.seller.refresh_from_db()

        talking = talking_to()
        self.ksef = talking.__enter__()
        self.addCleanup(talking.__exit__, None, None, None)

    def _taken(
        self, number: str, summary: Mapping[str, str] = AT_23, *, on: datetime.date = ISSUED, **invoice: object
    ) -> str:
        """An invoice a supplier issued and KSeF took on a day, by its KSeF number."""
        xml = supplier_invoice(number, summary, **{"issued": on, "buyer_nip": ME, **invoice})  # ty: ignore[invalid-argument-type]
        return taken(self.ksef, self.user.pk, xml, on)

    def _import(self, year: int = 2026) -> purchase_import.Imported:
        return purchase_import.import_from_ksef(self.seller, TOKEN, year)


class ImportTests(PurchaseImportTestCase):
    def test_an_invoice_becomes_a_purchase_waiting_for_its_answer(self) -> None:
        ksef_number = self._taken("FV/1", issued=datetime.date(2026, 10, 30), on=datetime.date(2026, 11, 2))

        (purchase,) = self._import().added

        purchase.refresh_from_db()
        assert purchase.from_ksef
        assert purchase.ksef_number == ksef_number
        assert (purchase.supplier_name, purchase.supplier_country) == ("Sklep Sp. z o.o.", "PL")
        assert (purchase.supplier_vat_number, purchase.invoice_number) == (SUPPLIER, "FV/1")
        assert purchase.description == "Phone"
        assert purchase.invoice_date == datetime.date(2026, 10, 30)
        assert purchase.received_on == datetime.date(2026, 11, 2)
        assert purchase.vat_month == datetime.date(2026, 11, 1)
        assert (purchase.amount, purchase.net, purchase.vat_charged) == (D(123), D(100), D(23))
        assert (purchase.amount_pln, purchase.net_pln, purchase.vat_charged_pln) == (D(123), D(100), D(23))
        assert purchase.deduct is None
        assert "Choose whether to deduct the VAT on purchase FV/1." in vat.month(self.seller, 2026, 11).waits

    def test_imported_again_nothing_doubles(self) -> None:
        self._taken("FV/1")
        self._import()

        assert self._import() == purchase_import.NOTHING
        assert Purchase.objects.count() == 1

    def test_only_what_suppliers_issued_to_the_seller_is_read(self) -> None:
        self._taken("FV/1", buyer_nip="5252248481")
        own = supplier_invoice("FV/2", AT_23, issued=ISSUED, buyer_nip="5252248481")
        taken(self.ksef, self.user.pk, own, ISSUED, nip=ME)

        assert not self._import().added

    def test_a_year_is_the_days_ksef_took_them_and_a_month_before(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(2026, 1, 1))
        for number, on in (
            ("FV/1", datetime.date(2026, 12, 1)),
            ("FV/2", datetime.date(2026, 12, 2)),
            ("FV/3", datetime.date(2027, 12, 31)),
            ("FV/4", datetime.date(2028, 1, 1)),
        ):
            self._taken(number, on=on, issued=datetime.date(2026, 11, 30))

        with (
            today_is(datetime.date(2028, 1, 10)),
            mock.patch.object(Ksef, "schedule_export", autospec=True, side_effect=Ksef.schedule_export) as scheduled,
        ):
            added = self._import(2027).added

        assert [purchase.invoice_number for purchase in added] == ["FV/2", "FV/3"]
        assert scheduled.call_count == 4
        assert {(call.args[4].role, call.args[4].date_type) for call in scheduled.call_args_list} == {
            ("buyer", "permanent_storage")
        }

    def test_what_is_left_out_is_counted_or_named(self) -> None:
        self._taken("FV/1", {"P_13_7": "100.00", "P_15": "100.00"})
        self._taken("FV/2", on=datetime.date(2026, 9, 30))
        self._taken("FV/3", cash=True)
        broken = self._taken("FV/4")
        read_purchase = reading.read_purchase

        def unread(ksef_number: str, xml: bytes) -> reading.SupplierInvoice:
            return read_purchase(ksef_number, b"" if ksef_number == broken else xml)

        with mock.patch.object(reading, "read_purchase", unread):
            imported = self._import()

        assert not imported.added
        assert (imported.without_vat, imported.too_early) == (1, 1)
        assert [(each.number, each.not_covered) for each in imported.not_covered] == [("FV/3", reading.CASH_ACCOUNTING)]
        assert imported.unread == (broken,)
        assert not Purchase.objects.exists()

    def test_one_not_covered_from_before_the_registration_is_only_counted(self) -> None:
        before = datetime.date(2026, 9, 30)
        self._taken("FV/1", on=before, cash=True)
        self._taken("FV/2", {"P_13_10": "100.00", "P_15": "100.00"}, on=before)

        imported = self._import()

        assert (imported.not_covered, imported.too_early) == ((), 2)

    def test_one_typed_with_another_ksef_number_is_offered_where_the_total_is_the_same(self) -> None:
        typed = self._added(**POLISH, deduct="yes", ksef_number=KSEF_NUMBER)
        self._taken("FV/11/7", {"P_13_1": "110.00", "P_14_1": "25.30", "P_15": str(typed.amount)})

        imported = self._import()

        assert (imported.added, [same.purchase for same in imported.same]) == ((), [typed])

    def test_one_typed_before_is_offered_as_the_same_and_not_added(self) -> None:
        typed = self._added(**POLISH, deduct="yes")
        self._taken("fv/11/7")

        for _ in range(2):
            imported = self._import()

            assert not imported.added
            assert [(same.purchase, same.invoice.number) for same in imported.same] == [(typed, "fv/11/7")]

    def test_one_typed_with_its_number_written_otherwise_is_offered(self) -> None:
        """By its supplier, date, currency and total."""
        typed = self._added(**{**POLISH, "invoice_number": "FV 11 7"}, deduct="yes")
        self._taken("FV/11/7")

        imported = self._import()

        assert (imported.added, [same.purchase for same in imported.same]) == ((), [typed])

    def test_two_typed_alike_are_offered_each_for_its_own_invoice(self) -> None:
        """By the letters and digits of the number, whichever KSeF gives first."""
        first, second = (
            self._added(**{**POLISH, "invoice_number": number}, deduct="yes") for number in ("FV 1", "FV 2")
        )
        self._taken("FV/2")
        self._taken("FV/1")

        imported = self._import()

        assert {same.invoice.number: same.purchase for same in imported.same} == {"FV/1": first, "FV/2": second}

    def test_one_typed_alike_is_left_for_an_invoice_read_later(self) -> None:
        second = self._added(**{**POLISH, "invoice_number": "FV 2"}, deduct="yes")
        other = self._added(**{**POLISH, "invoice_number": "Phone"}, deduct="yes")
        self._taken("FV/1")
        self._taken("FV/2")
        days = (datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))
        read = reading.purchases(self.seller, TOKEN, taken_from=days[0], taken_to=days[1])

        for descending in (False, True):
            in_order = sorted(read, key=lambda invoice: invoice.number, reverse=descending)
            with (
                self.subTest([invoice.number for invoice in in_order]),
                mock.patch.object(reading, "purchases", return_value=in_order),
            ):
                offered = {same.invoice.number: same.purchase for same in self._import().same}
                assert offered == {"FV/1": other, "FV/2": second}

    def test_of_two_typed_alike_neither_is_left_out(self) -> None:
        typed = {self._added(**{**POLISH, "invoice_number": number}, deduct="yes") for number in ("Phone", "Phone 2")}
        self._taken("FV/1")
        self._taken("FV/2")

        assert {same.purchase for same in self._import().same} == typed

    def test_one_typed_with_another_number_and_date_or_total_is_another_invoice(self) -> None:
        self._added(**{**POLISH, "invoice_number": "FV 1", "invoice_date": "2026-11-19"}, deduct="yes")
        self._added(**{**POLISH, "invoice_number": "FV 2", "amount": "123.01"}, deduct="yes")
        self._added(**{**POLISH, "invoice_number": "FV 3", "ksef_number": KSEF_NUMBER}, deduct="yes")
        self._taken("FV/11/7")

        imported = self._import()

        assert (len(imported.added), imported.same) == (1, ())

    def test_one_found_by_its_number_is_not_offered_for_another_invoice(self) -> None:
        """Whichever KSeF gives first: two alike of one day, one of them typed."""
        typed = self._added(**POLISH, deduct="yes")
        self._taken("FV/11/6")
        self._taken("FV/11/7")
        self._taken("FV/11/8")

        imported = self._import()

        assert {purchase.invoice_number for purchase in imported.added} == {"FV/11/6", "FV/11/8"}
        assert [(same.purchase, same.invoice.number) for same in imported.same] == [(typed, "FV/11/7")]

    def test_one_typed_with_the_number_in_another_year_is_another_invoice(self) -> None:
        self._added(**POLISH, deduct="yes")
        self._taken("FV/11/7", on=datetime.date(2027, 1, 5))

        with today_is(datetime.date(2027, 1, 8)):
            imported = self._import(2027)

        assert ([purchase.invoice_number for purchase in imported.added], imported.same) == (["FV/11/7"], ())

    def test_the_same_one_saved_with_its_ksef_number_is_left_alone(self) -> None:
        typed = self._added(**POLISH, deduct="yes")
        ksef_number = self._taken("FV/11/7")
        self._edit(typed, ksef_number=ksef_number)

        assert self._import() == purchase_import.NOTHING
        typed.refresh_from_db()
        assert (typed.ksef_number, typed.from_ksef) == (ksef_number, False)

    def test_another_supplier_s_invoice_of_the_same_number_is_added(self) -> None:
        self._added(**{**POLISH, "supplier_vat_number": "5252248481"}, deduct="yes")
        self._taken("FV/11/7")

        assert len(self._import().added) == 1

    def test_the_longest_names_are_cut_to_what_a_purchase_keeps(self) -> None:
        self._taken("FV/1", lines=[f"<P_7>{'a' * 500}</P_7>"])

        (purchase,) = self._import().added

        assert len(purchase.description) == 256


class DatesTests(PurchaseImportTestCase):
    """The day an imported invoice was received on and the day it was paid."""

    YEAR = "<OkresFa><P_6_Od>2026-11-20</P_6_Od><P_6_Do>2027-11-19</P_6_Do></OkresFa>"
    PAID = "<Zaplacono>1</Zaplacono><DataZaplaty>2026-11-20</DataZaplaty>"
    NOVEMBER = datetime.date(2026, 11, 1)

    def _imported_before(self) -> Purchase:
        """A yearly subscription imported before its invoice's payment date was read."""
        self._taken("FV/1", dated=self.YEAR, payment=self.PAID)
        with mock.patch.object(reading, "_paid_on", return_value=None):
            (bought,) = self._import().added
        assert (bought.paid_on, bought.vat_month) == (None, datetime.date(2027, 11, 1))

        return bought

    def test_a_yearly_subscription_paid_ahead_is_deducted_at_once(self) -> None:
        self._taken("FV/1", dated=self.YEAR, payment=self.PAID)

        (bought,) = self._import().added

        assert (bought.paid_on, bought.payment_date_missing) == (ISSUED, False)
        assert purchases.vat_months(bought)[0] == self.NOVEMBER

    def test_a_payment_after_the_invoice_came_is_not_taken(self) -> None:
        self._taken("FV/1", dated=self.YEAR, payment=self.PAID.replace("2026-11-20", "2026-11-21"))

        (bought,) = self._import().added

        assert (bought.paid_on, bought.payment_date_missing) == (None, True)

    def test_importing_again_dates_the_payment_of_one_not_answered(self) -> None:
        bought = self._imported_before()

        imported = self._import()

        bought.refresh_from_db()
        assert (imported.added, imported.dated) == ((), (bought,))
        assert (bought.paid_on, bought.vat_month, bought.amount_pln) == (ISSUED, self.NOVEMBER, D(123))
        assert self._import() == purchase_import.NOTHING

    def test_importing_again_leaves_one_answered_as_it_is(self) -> None:
        bought = self._imported_before()
        purchases.answer(bought, deduct=True)

        assert self._import() == purchase_import.NOTHING
        bought.refresh_from_db()
        assert bought.paid_on is None

    def _taken_at_midnight(self, payment: str = "") -> None:
        """An invoice sent in the last second of November and numbered in December."""
        xml = supplier_invoice("FV/1", AT_23, issued=datetime.date(2026, 11, 30), buyer_nip=ME, payment=payment)
        sent = datetime.datetime(2026, 11, 30, 23, 59, 59, 500000, tzinfo=POLAND_TZ)
        with mock.patch("wad.fakes.ksef.now_in_poland", return_value=sent):
            assert "-20261130-" in fa3.issued_elsewhere(self.ksef, self.user.pk, xml, nip=SUPPLIER)

    def test_one_is_received_on_the_day_it_is_numbered(self) -> None:
        """Also once answered, and with the number's day still where the metadata can't be read."""
        self._taken_at_midnight()

        (bought,) = self._import().added
        assert (bought.received_on, bought.vat_month) == (datetime.date(2026, 12, 1), datetime.date(2026, 12, 1))
        self._edit(bought, deduct="yes")
        bought.refresh_from_db()
        assert (bought.received_on, bought.vat_month) == (datetime.date(2026, 12, 1), datetime.date(2026, 12, 1))

    def test_without_the_metadata_it_is_the_day_in_the_number(self) -> None:
        self._taken_at_midnight()

        for case, metadata in (
            ("not readable", mock.patch("wad.fakes.ksef._metadata", return_value={})),
            ("no such file", mock.patch.object(ExportedInvoices, "metadata", None)),
            ("not in it", mock.patch.object(ExportedInvoices, "metadata", [])),
        ):
            with self.subTest(case), metadata, self.assertLogs("wad.ksef.reading", "WARNING") as logged:
                (bought,) = self._import().added

                assert bought.received_on == datetime.date(2026, 11, 30)
                (said,) = logged.output
                assert said.endswith("An export from KSeF doesn't say when 1 of its 1 invoices came")
                bought.delete()

    def test_a_payment_on_the_day_one_came_is_dated_though_an_earlier_day_was_kept(self) -> None:
        self._taken_at_midnight(self.PAID.replace("2026-11-20", "2026-12-01"))
        with mock.patch.object(reading, "_received", return_value={}):
            (bought,) = self._import().added
        assert bought.paid_on is None

        self._import()

        bought.refresh_from_db()
        assert (bought.received_on, bought.paid_on) == (datetime.date(2026, 11, 30), datetime.date(2026, 12, 1))

    def test_one_imported_before_keeps_its_day_and_its_filed_month(self) -> None:
        self._taken_at_midnight()
        with mock.patch.object(reading, "_received", return_value={}):
            (bought,) = self._import().added
        purchases.answer(bought, deduct=True)
        self._file(11)

        assert self._import() == purchase_import.NOTHING
        bought.refresh_from_db()
        assert (bought.received_on, bought.vat_month) == (datetime.date(2026, 11, 30), self.NOVEMBER)


class ConversionTests(PurchaseImportTestCase):
    IN_EUR: ClassVar = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"}

    def test_the_net_is_converted_at_the_rate_the_invoice_states(self) -> None:
        """Kept when a payment date moves the day NBP's rate would be of."""
        self.publisher.unreachable(NBP_API)
        self._taken("FV/1", self.IN_EUR, currency="EUR", lines=["<P_7>A</P_7><KursWaluty>4.25</KursWaluty>"])

        (purchase,) = self._import().added
        self._edit(purchase, deduct="yes", paid_on="2026-11-10")

        purchase.refresh_from_db()
        assert purchase.paid_on == datetime.date(2026, 11, 10)
        assert (purchase.net_pln, purchase.amount_pln, purchase.vat_charged_pln) == (D(425), D("522.75"), D("97.75"))
        assert (purchase.rate, purchase.rate_table, purchase.rate_date) == (D("4.25"), "", None)

    def test_without_one_it_is_nbps(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000", "224/A/NBP/2026")
        self._taken("FV/1", self.IN_EUR, currency="EUR")

        (purchase,) = self._import().added

        purchase.refresh_from_db()
        assert (purchase.net_pln, purchase.rate_table) == (D(430), "224/A/NBP/2026")
        assert purchase.vat_charged_pln == D("97.75")

    def test_nbp_unreachable_leaves_the_purchase_to_be_converted_later(self) -> None:
        self._taken("FV/1", self.IN_EUR, currency="EUR")
        with (
            mock.patch.object(nbp, "convert", side_effect=nbp.RateUnavailableError),
            self.assertLogs("wad.purchases", "WARNING"),
        ):
            (purchase,) = self._import().added

        purchase.refresh_from_db()
        assert purchase.amount_pln is None


class CorrectionTests(PurchaseImportTestCase):
    """A supplier's correction is deducted as the invoice it names is."""

    def _answers(self, purchase: Purchase) -> tuple[bool | None, bool, bool]:
        purchase.refresh_from_db()
        return purchase.deduct, purchase.car, purchase.fixed_asset

    def test_it_takes_the_answers_of_an_invoice_answered_before(self) -> None:
        original = self._taken("FV/1")
        (bought,) = self._import().added
        purchases.answer(bought, deduct=True, car=True, fixed_asset=True)
        self._taken("KOR/1", LESS, kind="KOR", on=datetime.date(2026, 12, 3), corrects=[("FV/1", original)])

        (correction,) = self._import().added

        assert correction.corrects == bought
        assert self._answers(correction) == (True, True, True)
        assert correction.vat_month == datetime.date(2026, 12, 1)

    def test_one_that_comes_with_its_invoice_is_answered_with_it(self) -> None:
        """Also taken in the same day, and named by a number alone."""
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/1", "")])
        self._taken("FV/1")
        bought, correction = self._import().added

        assert (bought.invoice_number, correction.corrects) == ("FV/1", bought)
        assert purchases.to_answer(self.seller) == [(bought, None)]

        self._edit(bought, deduct="half")
        assert self._answers(correction) == (True, True, False)
        self._edit(bought, deduct="no")
        assert self._answers(correction) == (False, False, False)

    def test_an_invoice_typed_by_hand_is_named_by_its_number(self) -> None:
        typed = self._added(**POLISH, deduct="yes")
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/11/7", KSEF_NUMBER)])

        (correction,) = self._import().added

        assert (correction.corrects, correction.deduct) == (typed, True)

    def test_one_imported_before_its_invoice_follows_it_once_it_comes(self) -> None:
        """The import of 2027 reads December too, and the user then imports 2026."""
        for number, by_ksef_number in (("FV/1", False), ("FV/2", True)):
            with self.subTest(by_ksef_number=by_ksef_number):
                original = self._taken(number, on=datetime.date(2026, 10, 5))
                corrects = [(number, original if by_ksef_number else "")]
                self._taken(f"KOR/{number}", LESS, kind="KOR", on=datetime.date(2026, 12, 20), corrects=corrects)
                with today_is(datetime.date(2027, 1, 8)):
                    (correction,) = self._import(2027).added
                    assert [each for each, _ in purchases.to_answer(self.seller)] == [correction]
                    (bought,) = self._import(2026).added

                correction.refresh_from_db()
                assert correction.corrects == bought
                assert [each for each, _ in purchases.to_answer(self.seller)] == [bought]
                purchases.answer(bought, deduct=True, car=True)
                assert self._answers(correction) == (True, True, False)

    def test_one_already_answered_keeps_its_answer_when_its_invoice_comes(self) -> None:
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/11/7", "")])
        (correction,) = self._import().added
        purchases.answer(correction, deduct=False)
        typed = self._added(**POLISH, deduct="yes")

        self._import()

        assert self._answers(correction) == (False, False, False)
        assert correction.corrects == typed

    def test_one_is_not_linked_to_a_later_invoice_of_the_same_number(self) -> None:
        """The supplier starts its numbers again each year, and the invoice corrected is not here."""
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("15", KSEF_NUMBER)])
        self._taken("KOR/2", LESS, kind="KOR", corrects=[("15", "")])
        corrections = self._import().added
        for correction in corrections:
            purchases.answer(correction, deduct=True)
        self._taken("15", on=datetime.date(2027, 1, 5))

        with today_is(datetime.date(2027, 1, 8)):
            (later,) = self._import(2027).added
            purchases.answer(later, deduct=False)

        for correction in corrections:
            assert self._answers(correction) == (True, False, False)
            assert correction.corrects is None

    def test_one_is_not_linked_to_an_invoice_of_the_same_number_from_the_year_it_comes_in(self) -> None:
        """It corrects one of 2026 that is not here, after the supplier used its number again, both on an
        invoice from KSeF and on one typed."""
        self._taken("15", on=datetime.date(2027, 1, 5))
        with today_is(datetime.date(2027, 3, 8)):
            again = {"invoice_date": "2027-01-05", "received_on": "", "service_end": "2027-01-05"}
            ksef_number = KSEF_NUMBER.replace("20261120", "20270105")
            typed = self._added(**{**POLISH, **again}, deduct="yes", ksef_number=ksef_number)
            for day, named in ((2, ("15", "")), (3, (typed.invoice_number, KSEF_NUMBER))):
                on = datetime.date(2027, 3, day)
                self._taken(f"KOR/{day}", LESS, kind="KOR", on=on, corrected_on=ISSUED, corrects=[named])

            added = self._import(2027).added

        assert [(each.invoice_number, each.corrects, each.deduct) for each in added] == [
            ("15", None, None),
            ("KOR/2", None, None),
            ("KOR/3", None, None),
        ]

    def test_one_is_not_linked_to_an_invoice_imported_under_another_ksef_number(self) -> None:
        self._taken("15", on=datetime.date(2026, 11, 2))
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("15", KSEF_NUMBER)])

        _, correction = self._import().added

        assert correction.corrects is None

    def test_one_naming_another_suppliers_invoice_waits_for_its_answer(self) -> None:
        bought = self._added(**{**POLISH, "supplier_vat_number": "5252248481"}, deduct="yes", ksef_number=KSEF_NUMBER)
        self._taken("KOR/1", AT_23, kind="KOR", corrects=[(bought.invoice_number, KSEF_NUMBER)])

        (correction,) = self._import().added

        assert (correction.corrects, correction.deduct) == (None, None)

    def test_two_naming_each_other_are_not_linked_both_ways(self) -> None:
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("KOR/2", "")])
        self._taken("KOR/2", LESS, kind="KOR", corrects=[("KOR/1", "")])
        self._import()

        ((first, _),) = purchases.to_answer(self.seller)
        purchases.answer(first, deduct=True)

        assert set(Purchase.objects.values_list("deduct", flat=True)) == {True}

    def test_one_of_several_invoices_or_of_none_here_waits_for_its_answer(self) -> None:
        self._added(**POLISH, deduct="yes")
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/11/7", ""), ("FV/12", "")])
        self._taken("KOR/2", LESS, kind="KOR", corrects=[("FV/12", "")])

        added = self._import().added

        assert [(each.corrects, each.deduct) for each in added] == [(None, None), (None, None)]
        assert len(purchases.to_answer(self.seller)) == 2

    def test_one_lowering_the_vat_is_taken_off_with_an_invoice_deducted_later(self) -> None:
        """The month both came in is filed: the invoice goes into the next, and so does its correction."""
        original = self._taken("FV/1", on=datetime.date(2026, 10, 5))
        self._taken("KOR/1", LESS, kind="KOR", on=datetime.date(2026, 10, 20), corrects=[("FV/1", original)])
        self._file(10)
        bought, correction = self._import().added

        purchases.answer(bought, deduct=True)

        correction.refresh_from_db()
        assert (bought.deducted_in, correction.deducted_in) == (datetime.date(2026, 11, 1),) * 2

    def test_one_lowering_the_vat_waits_for_an_invoice_deducted_much_later(self) -> None:
        """A yearly subscription not paid yet, whose period ends more than three months after."""
        period = "<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2027-11-30</P_6_Do></OkresFa>"
        original = self._taken("FV/1", dated=period)
        self._taken("KOR/1", LESS, kind="KOR", on=datetime.date(2026, 12, 3), corrects=[("FV/1", original)])
        bought, correction = self._import().added
        purchases.answer(bought, deduct=True)

        correction.refresh_from_db()
        assert correction.vat_month == bought.vat_month == datetime.date(2027, 11, 1)
        page = self._edit(correction)
        assert page.status_code == 302, page.context["errors"]

        self._edit(bought, paid_on="2026-12-02")

        correction.refresh_from_db()
        assert correction.vat_month == datetime.date(2026, 12, 1)

    def test_its_own_answer_stays_until_its_invoices_changes(self) -> None:
        original = self._taken("FV/1")
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/1", original)])
        bought, correction = self._import().added
        purchases.answer(bought, deduct=True)
        correction.refresh_from_db()
        self._edit(correction, deduct="no")

        bought.refresh_from_db()
        self._edit(bought)
        assert self._answers(correction) == (False, False, False)

        self._edit(bought, deduct="half")
        assert self._answers(correction) == (True, True, False)

    def test_one_raising_the_vat_keeps_the_month_it_was_deducted_in(self) -> None:
        original = self._taken("FV/1")
        self._taken("KOR/1", AT_23, kind="KOR", corrects=[("FV/1", original)])
        bought, correction = self._import().added
        purchases.answer(bought, deduct=True)
        self._file(11)

        self._edit(bought, deduct="half")

        assert self._answers(correction) == (True, True, False)
        assert correction.deducted_in is None


class AnswerTests(PurchaseImportTestCase):
    def test_each_comes_with_the_last_answered_from_its_supplier(self) -> None:
        self._added(**POLISH, deduct="no")
        last = self._added(**{**POLISH, "invoice_number": "FV/11/8", "invoice_date": "2026-11-21"}, deduct="half")
        self._taken("FV/1", {"P_13_1": "10.00", "P_14_1": "2.30", "P_15": "12.30"})
        (bought,) = self._import().added

        assert purchases.to_answer(self.seller) == [(bought, last)]

    def test_the_form_changes_only_the_answers_the_dates_and_the_month(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added

        self._edit(
            bought, deduct="yes", fixed_asset="1", paid_on="2026-12-01", deducted_in="2026-12", amount="1", net="1"
        )

        bought.refresh_from_db()
        assert (bought.amount, bought.net, bought.invoice_number) == (D(123), D(100), "FV/1")
        assert (bought.deduct, bought.car, bought.fixed_asset) == (True, False, True)
        assert (bought.paid_on, bought.deducted_in) == (datetime.date(2026, 12, 1), datetime.date(2026, 12, 1))

    def test_it_holds_the_registration_until_its_vat_is_not_deducted(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added
        december = datetime.date(2026, 12, 1)
        first = "For one imported from KSeF, choose No under Deduct VAT first."

        assert purchases.stranding(self.seller, registered=None, first_month=None) == {
            "vat_registered": f"Choose Active VAT payer, or delete your purchases first. {first}"
        }
        taxed_on = f"You have a purchase taxed on 20 November 2026. {first}"
        assert purchases.stranding(self.seller, registered=december, first_month=None) == {
            "vat_registered_from": taxed_on
        }
        assert purchases.stranding(self.seller, registered=ISSUED, first_month=december) == {
            "first_month_month": taxed_on
        }

        purchases.answer(bought, deduct=False)

        assert purchases.stranding(self.seller, registered=None, first_month=None) == {}
        assert purchases.stranding(self.seller, registered=december, first_month=december) == {}

    def test_it_is_not_deleted(self) -> None:
        """The next import would bring it back."""
        self._taken("FV/1")
        (bought,) = self._import().added

        response = self.client.post(reverse("purchase_delete", kwargs={"pk": bought.pk}), follow=True)

        self.assertContains(response, escape(purchases.KEPT_FROM_KSEF))
        self.assertRedirects(response, reverse("purchase_edit", kwargs={"pk": bought.pk}))
        with self.assertRaisesMessage(ToolError, purchases.KEPT_FROM_KSEF):
            tools.delete_purchase(self.user, {"purchase_id": str(bought.pk)})
        assert Purchase.objects.filter(pk=bought.pk).exists()

    def test_an_assistant_answers_it_and_changes_nothing_else(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added

        with self.assertRaisesMessage(ToolError, "amount: An invoice imported from KSeF states this."):
            tools.update_purchase(self.user, {"purchase_id": str(bought.pk), "amount": 1, "deduct": True})
        answered = tools.update_purchase(self.user, {"purchase_id": str(bought.pk), "deduct": True, "car": True})

        assert (answered["from_ksef"], answered["deduct"], answered["car"]) == (True, True, True)

    def test_an_assistant_answers_one_in_another_currency(self) -> None:
        """Its VAT in PLN is the invoice's, so it isn't asked for."""
        line = "<P_7>Phone</P_7><KursWaluty>4.25</KursWaluty>"
        in_eur = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"}
        self._taken("FV/1", in_eur, currency="EUR", lines=[line])
        (bought,) = self._import().added

        tools.update_purchase(self.user, {"purchase_id": str(bought.pk), "deduct": True})

        bought.refresh_from_db()
        assert (bought.deduct, bought.vat_charged_pln, bought.net_pln) == (True, D("97.75"), D("425.00"))

    def test_the_form_refuses_an_answer_missing_or_a_month_too_late(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added

        for sent, field in (
            ({"deduct": ""}, "deduct"),
            ({"deduct": "yes", "deducted_in": "2027-04"}, "deducted_in"),
            ({"deduct": "yes", "paid_on": "2026-12-17"}, "paid_on"),
        ):
            with self.subTest(field):
                assert list(self._edit(bought, **sent).context["errors"]) == [field]


class PeriodEndTests(PurchaseImportTestCase):
    """The end of an imported purchase's period, changed to the invoice's date, as for a lease."""

    NOVEMBER = datetime.date(2026, 11, 1)
    MARCH = datetime.date(2027, 3, 1)

    def _bought(self) -> Purchase:
        self._taken("FV/1", dated=QUARTER)
        (bought,) = self._import().added
        assert bought.vat_month == self.MARCH

        return bought

    def _dated_as_invoiced(self, purchase: Purchase, **sent: object) -> HttpResponse:
        return self._edit(purchase, **{"deduct": "yes", "service_end": ISSUED.isoformat(), **sent})

    def test_it_is_deducted_from_the_month_it_was_received_in(self) -> None:
        bought = self._bought()

        assert self._dated_as_invoiced(bought, deducted_in="2027-03").context["errors"] == {
            "deducted_in": "Choose November 2026 or one of the three months after it."
        }
        for chosen in ("2027-02", ""):
            assert self._dated_as_invoiced(bought, deducted_in=chosen).status_code == 302

        bought.refresh_from_db()
        assert (bought.service_end, bought.vat_month) == (ISSUED, self.NOVEMBER)
        assert vat.month(self.seller, 2026, 11).purchases == (bought,)
        assert vat.month(self.seller, 2027, 3).purchases == ()

    def test_a_filed_month_is_passed_over(self) -> None:
        bought = self._bought()
        self._file(11)

        assert self._dated_as_invoiced(bought).context["errors"] == {
            "deducted_in": "JPK_V7M for November 2026 is filed. Choose December 2026, or November 2026 to correct it."
        }

        self._dated_as_invoiced(bought, deducted_in="2026-12")
        bought.refresh_from_db()
        assert bought.vat_month == datetime.date(2026, 12, 1)

    def test_only_a_filed_month_it_moves_into_asks_for_a_correction(self) -> None:
        self._taken("FV/0", on=datetime.date(2026, 10, 5))
        (october,) = self._import().added
        purchases.answer(october, deduct=True)
        bought = self._bought()
        for month in (10, 11):
            self._filed_here(month)

        self._dated_as_invoiced(bought, deducted_in="2026-11")

        assert not self._changed(10).records
        assert self._changed(11).records

    def test_leaving_a_filed_month_asks_for_a_correction(self) -> None:
        """December, in which KSeF took the invoice dated in November."""
        self._taken("FV/0")
        self._taken("FV/1", on=datetime.date(2026, 12, 3), issued=ISSUED, dated=QUARTER)
        other, bought = self._import().added
        purchases.answer(other, deduct=True)
        self._dated_as_invoiced(bought)
        for month in (11, 12):
            self._filed_here(month)

        self._dated_as_invoiced(bought, service_end="2027-03-31")

        assert not self._changed(11).records
        assert self._changed(12) == vat.Parts(records=True, declaration=True)

    def test_a_date_that_leaves_a_filed_month_as_it_is_asks_for_none(self) -> None:
        """The month has its purchases by tax point, which none of its rows states."""
        self._taken("FV/1", dated=QUARTER)
        self._taken("FV/2", dated="<P_6>2026-11-19</P_6>")
        for bought in self._import().added:
            purchases.answer(bought, deduct=True)
        lease = Purchase.objects.get(invoice_number="FV/1")
        self._dated_as_invoiced(lease, service_end="2027-03-31", paid_on="2026-11-18")
        self._filed_here(11)

        self._dated_as_invoiced(lease)

        assert [each.invoice_number for each in vat.month(self.seller, 2026, 11).purchases] == ["FV/2", "FV/1"]
        assert not self._changed(11).records

    def test_a_filed_month_back_as_its_file_states_is_not_named(self) -> None:
        said = "It now needs a correction."
        self._taken("FV/1")
        (bought,) = self._import().added
        purchases.answer(bought, deduct=True)
        self._filed_here(11)
        url = reverse("purchase_edit", kwargs={"pk": bought.pk})

        moved = self.client.post(url, {**purchases.stored_form(bought), "deduct": "half"}, follow=True)
        self.assertContains(moved, said)
        back = self.client.post(url, {**purchases.stored_form(bought), "deduct": "yes"}, follow=True)
        self.assertNotContains(back, said)

    def _filed_here(self, month: int) -> None:
        """The month filed from here, by the digests of what it states."""
        read = vat.month(self.seller, 2026, month)
        self._file(month)
        self.seller.vat_returns.filter(month=month).update(
            records=vat._records_digest(read),
            declaration=vat._digest(read.declaration),
        )

    def _changed(self, month: int) -> vat.Parts:
        return vat.changed(vat.month(self.seller, 2026, month), self.seller.vat_returns.get(month=month))

    def test_another_import_keeps_it(self) -> None:
        bought = self._bought()
        self._dated_as_invoiced(bought)

        # As one imported before the invoice's own was kept.
        Purchase.objects.update(stated_service_end=None)

        assert self._import() == purchase_import.NOTHING

        bought.refresh_from_db()
        assert (bought.service_end, bought.stated_service_end) == (ISSUED, datetime.date(2027, 3, 31))
        page = self.client.get(reverse("purchase_edit", kwargs={"pk": bought.pk}))
        self.assertContains(page, 'data-stated-end="2027-03-31">Use 31 March 2027, as on the invoice</button>')

    def test_its_correction_moves_with_it(self) -> None:
        bought = self._bought()
        self._taken("KOR/1", LESS, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added
        purchases.answer(bought, deduct=True)
        correction.refresh_from_db()
        assert correction.vat_month == self.MARCH

        self._dated_as_invoiced(bought)

        correction.refresh_from_db()
        assert correction.vat_month == self.NOVEMBER

    def test_a_correction_raising_the_vat_is_asked_about(self) -> None:
        """Whether it came with the invoice or later, as it has a period's end of its own."""
        bought = self._bought()
        added = []
        for number in ("KOR/1", "KOR/2"):
            self._taken(number, AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
            added += self._import().added
            self._dated_as_invoiced(bought)
            assert purchases.to_answer(self.seller) == [(each, bought) for each in added]

        self._dated_as_invoiced(bought, service_end="2027-03-31")

        assert purchases.to_answer(self.seller) == []
        for correction in added:
            correction.refresh_from_db()
            assert (correction.deduct, correction.vat_month) == (True, self.MARCH)

    def test_a_correction_answered_no_with_its_invoice_is_asked_about_once_that_is_deducted(self) -> None:
        bought = self._bought()
        self._taken("KOR/1", AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added
        self._edit(bought, deduct="no")
        assert purchases.to_answer(self.seller) == []

        self._dated_as_invoiced(bought)

        assert purchases.to_answer(self.seller) == [(correction, bought)]

    def test_a_correction_raising_the_vat_answered_before_keeps_its_date(self) -> None:
        bought = self._bought()
        self._taken("KOR/1", AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added
        purchases.answer(bought, deduct=True)

        self._dated_as_invoiced(bought)

        correction.refresh_from_db()
        assert (correction.deduct, correction.vat_month) == (True, self.MARCH)

    def test_a_correction_dated_otherwise_than_its_invoice_is_named_on_saving(self) -> None:
        """Either way, and only where the invoice's date was changed."""
        bought = self._bought()
        self._taken("KOR/1", AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added
        purchases.answer(bought, deduct=True)

        def named(response: HttpResponse) -> bool:
            return "Check Service period ends on correction" in self.client.get(response["Location"]).content.decode()

        assert named(self._dated_as_invoiced(bought))
        assert not named(self._dated_as_invoiced(bought))
        assert not named(self._dated_as_invoiced(correction))
        assert named(self._dated_as_invoiced(bought, service_end="2027-03-31"))

    def test_a_correction_is_named_whatever_month_is_filed(self) -> None:
        """Its own date is of a later month than its invoice's still, though it is deducted in one month."""
        ahead = "<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2026-12-31</P_6_Do></OkresFa>"
        bought = self._bought()
        self._taken("KOR/1", AT_23, kind="KOR", dated=ahead, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added
        purchases.answer(bought, deduct=True)
        self._file(11)

        assert purchases.as_invoiced(correction) is None
        assert self._dated_as_invoiced(bought, deducted_in="2026-12").status_code == 302

        bought.refresh_from_db()
        assert purchases.corrections_dated_otherwise(bought) == [correction]

    def test_the_rate_is_of_another_day_only_where_the_invoice_states_none(self) -> None:
        """NBP's is of the day before the earlier of the invoice's date and the period's end."""
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 9), "4.1000", "216/A/NBP/2026")
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000", "224/A/NBP/2026")
        in_eur = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"}
        self._taken("FV/1", in_eur, currency="EUR", dated=QUARTER)
        self._taken("FV/2", in_eur, currency="EUR", dated=QUARTER, lines=["<KursWaluty>4.25</KursWaluty>"])
        by_number = {purchase.invoice_number: purchase for purchase in self._import().added}

        for number, sent, net in (
            ("FV/1", "2026-11-20", D(430)),
            ("FV/1", "2026-11-10", D(410)),
            ("FV/2", "2026-11-10", D(425)),
        ):
            with self.subTest(number=number, sent=sent):
                purchase = by_number[number]
                self._dated_as_invoiced(purchase, service_end=sent)
                purchase.refresh_from_db()
                assert (purchase.net_pln, purchase.vat_charged_pln) == (net, D("97.75"))

    def test_a_date_missing_or_not_covered_is_refused(self) -> None:
        bought = self._bought()

        for sent, message in (
            ("", "Enter the date."),
            (f"{LAST_YEAR + 1}-01-01", f"Enter 31 December {LAST_YEAR} or earlier."),
            ("2026-09-30", "You weren't an active VAT payer before 1 October 2026."),
        ):
            with self.subTest(sent):
                assert self._dated_as_invoiced(bought, service_end=sent).context["errors"] == {"service_end": message}

    def test_an_assistant_changes_it(self) -> None:
        bought = self._bought()

        changed = tools.update_purchase(
            self.user, {"purchase_id": str(bought.pk), "deduct": True, "service_end": ISSUED.isoformat()}
        )

        assert (changed["service_end"], changed["vat_month"]) == (ISSUED, self.NOVEMBER)

    def test_another_users_purchase_is_not_found(self) -> None:
        bought = self._bought()
        self.client.force_login(User.objects.create_user(username="other"))

        assert self._dated_as_invoiced(bought).status_code == 404

        bought.refresh_from_db()
        assert bought.service_end == datetime.date(2027, 3, 31)


class ReadErrorTests(PurchaseImportTestCase):
    """What keeps suppliers' invoices from being read is said as for sales, but for what names sales."""

    def test_each_says_why_and_adds_nothing(self) -> None:
        self._taken("FV/1")
        unprepared = mock.Mock(status=mock.Mock(code=reading.EXPORTING))
        failed = KSeFApiError(400, ExceptionCode.VALIDATION_ERROR, "'dateRange' must not exceed 100 days.")
        blocked = KSeFPermissionDeniedError(403, "Blocked.")
        for error, message, ksef in (
            (reading.TokenRefusedError, "KSeF refused your token.", {"authenticate": KSeFAuthError(401, "No.")}),
            (reading.AccessDeniedError, "KSeF refused the request.", {"schedule_export": blocked}),
            (reading.UnavailableError, "Try again in 2 minutes.", {"schedule_export": KSeFRateLimitError(90, "Wait.")}),
            (reading.ReadError, "KSeF could not provide your invoices.", {"schedule_export": failed}),
            (reading.ReadError, "KSeF is still preparing your invoices.", {"export_status": [unprepared]}),
        ):
            with (
                self.subTest(message),
                mock.patch.object(reading, "WAIT", 0),
                mock.patch.multiple(Ksef, **{name: mock.Mock(side_effect=effect) for name, effect in ksef.items()}),
                pytest.raises(error, match=message) as raised,
            ):
                self._import()
            assert type(raised.value) is error

        for outcome, error, message in (
            (Outcome.REFUSE_READ, reading.ForbiddenError, "Generate one with Przeglądanie faktur too"),
            (Outcome.UNREACHABLE, reading.UnavailableError, "KSeF could not be reached."),
        ):
            with self.subTest(outcome):
                self.ksef.answer_next(outcome)
                with pytest.raises(error, match=message):
                    self._import()

        assert not Purchase.objects.exists()

    def test_what_an_invoice_says_is_not_logged(self) -> None:
        """Also of one that can't be read."""
        self._taken("FV/1", lines=["<P_7>Private</P_7>"])
        with mock.patch.object(reading, "LARGEST_AMOUNT", 1), self.assertNoLogs("wad"):
            assert len(self._import().unread) == 1

    def test_too_many_invoices_name_no_sales_file(self) -> None:
        self._taken("FV/1")
        with (
            mock.patch.object(reading, "LARGEST_PACKAGE", 1),
            self.assertRaisesMessage(
                reading.ReadError, "KSeF holds too many invoices to import. Add your purchases yourself."
            ),
        ):
            self._import()


class PageTests(PurchaseImportTestCase):
    """The import and the answers on the Purchases tab, and an imported purchase's form."""

    def setUp(self) -> None:
        super().setUp()

        log_in(self.client, self.user, seal_token(self.seller, TOKEN))

    def _url(self, name: str, year: int = 2026) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk, "year": year})

    def _press(self) -> HttpResponse:
        """Import from KSeF pressed, and the Purchases tab it leads to."""
        return self.client.post(self._url("purchases_import"), follow=True)

    def _tab(self) -> HttpResponse:
        return self.client.get(self._url("purchase_list"))

    def _answer(self, answers: Mapping[Purchase, str], *equipment: Purchase) -> HttpResponse:
        return self.client.post(
            self._url("purchases_answer"),
            {f"deduct-{purchase.pk}": answer for purchase, answer in answers.items()}
            | {f"fixed_asset-{purchase.pk}": "1" for purchase in equipment},
            follow=True,
        )

    def test_what_was_added_is_said_and_listed_to_answer(self) -> None:
        self._taken("FV/1")

        response = self._press()

        self.assertRedirects(response, self._url("purchase_list"))
        self.assertContains(response, "Added 1 purchase.")
        self.assertContains(response, "Deduct VAT?")
        self.assertNotContains(response, "Deducted in")

        self.assertContains(self._press(), "Nothing new in KSeF.")
        assert Purchase.objects.count() == 1

    def test_what_was_left_out_is_counted(self) -> None:
        for number in ("FV/1", "FV/2"):
            self._taken(number, {"P_13_7": "100.00", "P_15": "100.00"})
        self._taken("FV/3", on=datetime.date(2026, 9, 30))

        self.assertContains(
            self._press(),
            "No purchases added. Left out 2 invoices without VAT. Left out 1 invoice from before 1 October 2026.",
        )

    def test_an_invoice_not_covered_is_named_until_it_is_added(self) -> None:
        ksef_number = self._taken("FV/1", cash=True)

        response = self._press()

        self.assertContains(response, "Not imported:")
        self.assertContains(response, reading.CASH_ACCOUNTING)
        self.assertContains(response, f"KSeF number {ksef_number}")
        self.assertContains(self._tab(), reading.CASH_ACCOUNTING)

        self._added(**POLISH, deduct="yes", ksef_number=ksef_number)

        self.assertNotContains(self._tab(), "Not imported:")

    def test_an_invoice_that_could_not_be_read_is_named_by_its_ksef_number(self) -> None:
        ksef_number = self._taken("FV/1")
        with mock.patch.object(reading, "LARGEST_AMOUNT", 1):
            response = self._press()

        self.assertContains(response, "An invoice that couldn't be read. Look it up in KSeF")
        self.assertContains(response, f"KSeF number {ksef_number}")

    def test_one_typed_before_is_offered_until_it_has_its_ksef_number(self) -> None:
        typed = self._added(**POLISH, deduct="yes")
        ksef_number = self._taken("FV/11/7", {"P_13_1": "110.00", "P_14_1": "25.30", "P_15": "135.30"})
        form = f"{reverse('purchase_edit', kwargs={'pk': typed.pk})}?ksef_number={ksef_number}"

        self._press()
        response = self._tab()

        self.assertContains(response, f'href="{form}"')
        self.assertContains(response, "PLN 135.30")
        self.assertContains(self.client.get(form), f'value="{ksef_number}"')

        self._edit(typed, ksef_number=ksef_number)

        self.assertNotContains(self._tab(), "You added this purchase yourself")
        self.assertContains(self._press(), "Nothing new in KSeF.")

    def test_one_that_may_be_typed_with_another_number_is_shown_beside_it(self) -> None:
        """For two invoices alike, until it is saved as one of them. The next import adds the other."""
        typed = self._added(**{**POLISH, "invoice_number": "FV 11 7"}, deduct="yes")
        ksef_number = self._taken("FV/11/7")
        other = self._taken("FV/11/8")

        response = self._press()

        self.assertContains(response, "with the same date and total as purchases you added, but another number")
        self.assertNotContains(response, "You added this purchase yourself")
        for each in (ksef_number, other):
            self.assertContains(response, f"?ksef_number={each}")
            self.assertContains(response, f"KSeF number {each}")

        self._edit(typed, invoice_number="FV/11/7", ksef_number=ksef_number)

        self.assertNotContains(self._tab(), "but another number")
        self.assertContains(self._press(), "Added 1 purchase.")
        assert Purchase.objects.get(from_ksef=True).ksef_number == other

    def test_one_changed_since_is_no_longer_shown_as_alike(self) -> None:
        typed = self._added(**{**POLISH, "invoice_number": "FV 11 7"}, deduct="yes")
        self._taken("FV/11/7")
        self.assertContains(self._press(), "but another number")

        self._edit(typed, invoice_date="2026-11-19")

        self.assertNotContains(self._tab(), "but another number")
        self.assertContains(self._press(), "Added 1 purchase.")

    def test_one_that_is_another_invoice_is_added_with_its_ksef_number(self) -> None:
        self._added(**{**POLISH, "invoice_number": "FV 11 6"}, deduct="yes")
        ksef_number = self._taken("FV/11/7")
        self.assertContains(self._press(), "with the same date and total as a purchase you added")

        self._added(**POLISH, deduct="yes", ksef_number=ksef_number)

        self.assertNotContains(self._tab(), "but another number")
        self.assertContains(self._press(), "Nothing new in KSeF.")

    def test_only_a_ksef_number_is_offered_and_only_to_a_typed_purchase_without_it(self) -> None:
        typed = self._added(**POLISH, deduct="yes", ksef_number=KSEF_NUMBER)
        abroad = self._added()
        self._taken("FV/1")
        (imported,) = self._import().added
        other = KSEF_NUMBER.replace("0100", "0200")
        offered = "From KSeF. Save to keep it."

        for purchase, number in ((typed, KSEF_NUMBER), (abroad, other), (imported, other), (typed, "<b>")):
            page = self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk}), {"ksef_number": number})

            self.assertNotContains(page, offered)

        page = self.client.get(reverse("purchase_edit", kwargs={"pk": typed.pk}), {"ksef_number": other})
        self.assertContains(page, offered)
        self.assertContains(page, f'value="{other}"')

    def test_the_answers_are_saved_together(self) -> None:
        for number in ("FV/1", "FV/2", "FV/3", "FV/4"):
            self._taken(number)
        bought = {purchase.invoice_number: purchase for purchase in self._import().added}
        fuel, laptop, dinner, unsure = (bought[f"FV/{number}"] for number in range(1, 5))

        response = self._answer({fuel: "half", laptop: "yes", dinner: "no", unsure: ""}, laptop, dinner)

        for purchase in bought.values():
            purchase.refresh_from_db()
        assert [(each.deduct, each.car, each.fixed_asset) for each in (fuel, laptop, dinner, unsure)] == [
            (True, True, False),
            (True, False, True),
            (False, False, False),
            (None, False, False),
        ]
        assert [each["purchase"] for each in response.context["to_answer"]] == [unsure]

    def test_the_last_answer_for_the_supplier_is_filled_in(self) -> None:
        last = ""
        for answer in ("half", "no", "yes", "yes"):
            self._taken(f"FV/{last}-{answer}")
            (bought,) = self._import().added

            (listed,) = self._tab().context["to_answer"]

            assert (listed["purchase"], listed["answer"]) == (bought, last)
            self._answer({bought: answer})
            last = answer

    def test_no_answer_at_all_is_refused(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added

        for answer in ("", "maybe"):
            self.assertContains(self._answer({bought: answer}), "Not saved: choose Yes, Half for a car or No.")

        bought.refresh_from_db()
        assert bought.deduct is None

    def test_one_answered_meanwhile_keeps_its_answer(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added
        purchases.answer(bought, deduct=False)

        self._answer({bought: "yes"})

        bought.refresh_from_db()
        assert bought.deduct is False

    def test_the_list_names_the_month_after_a_filed_one(self) -> None:
        self._taken("FV/1")
        self._file(11)
        (bought,) = self._import().added

        self.assertContains(self._tab(), "Deducted in December 2026.")

        self._answer({bought: "yes"})
        bought.refresh_from_db()
        assert bought.vat_month == datetime.date(2026, 12, 1)

    def test_a_filed_month_changed_by_an_answer_or_an_import_is_named(self) -> None:
        said = "It now needs a correction."
        self._taken("FV/1")
        (bought,) = self._import().added
        self._file(11)
        self.assertNotContains(self._answer({bought: "yes"}), said)

        Purchase.objects.update(deducted_in=None)
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/1", bought.ksef_number)])
        page = self._press()
        self.assertContains(page, said)
        self.assertContains(page, f'{reverse("vat_month", kwargs={"pk": self.seller.pk, "year": 2026, "month": 11})}"')
        self.assertNotContains(self._press(), said)

        Purchase.objects.filter(invoice_number="KOR/1").update(deduct=None)
        self.assertContains(self._tab(), "Deducted in November 2026 (JPK_V7M filed).")
        self.assertContains(self._answer({Purchase.objects.get(invoice_number="KOR/1"): "yes"}), said)

    def test_a_period_ending_after_the_month_asks_for_the_payment_date(self) -> None:
        """A phone bill for the month ahead: listed whatever the year of the tab."""
        self._taken("FV/1", dated="<OkresFa><P_6_Od>2026-12-05</P_6_Od><P_6_Do>2027-01-04</P_6_Do></OkresFa>")
        self._import()

        response = self._tab()

        self.assertContains(response, "Deducted in January 2027.")
        self.assertContains(response, "enter the payment date</a> to deduct it sooner.")

    def test_a_lease_is_ticked_to_be_deducted_when_invoiced(self) -> None:
        for number, dated in (("FV/1", QUARTER), ("FV/2", QUARTER), ("FV/3", QUARTER), ("FV/4", "")):
            self._taken(number, dated=dated)
        bought = {purchase.invoice_number: purchase for purchase in self._import().added}
        lease, hosting, private, laptop = (bought[f"FV/{number}"] for number in range(1, 5))

        page = self._tab()
        self.assertContains(page, "Phone, energy, rent, leasing or similar (deduct in November 2026)", count=3)
        self.assertNotContains(page, f"as_invoiced-{laptop.pk}")
        self.client.post(
            self._url("purchases_answer"),
            {
                f"deduct-{lease.pk}": "half",
                f"deduct-{hosting.pk}": "yes",
                f"deduct-{private.pk}": "no",
                **{f"as_invoiced-{each.pk}": "1" for each in (lease, private, laptop)},
            },
        )

        for purchase in bought.values():
            purchase.refresh_from_db()
        end = datetime.date(2027, 3, 31)
        assert [(each.service_end, each.deduct) for each in (lease, hosting, private, laptop)] == [
            (ISSUED, True),
            (end, True),
            (end, False),
            (ISSUED, None),
        ]
        assert (lease.car, lease.vat_month) == (True, datetime.date(2026, 11, 1))

    def test_a_correction_asked_about_comes_with_the_answer_of_its_invoice(self) -> None:
        """And not of a later invoice from the same supplier."""
        self._taken("FV/1", dated=QUARTER)
        (car,) = self._import().added
        purchases.store(car, {"deduct": True, "car": True, "fixed_asset": True, "service_end": ISSUED})
        self._taken("FV/2", on=datetime.date(2026, 11, 25))
        (later,) = self._import().added
        purchases.answer(later, deduct=False)
        self._taken("KOR/1", AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", car.ksef_number)])
        (correction,) = self._import().added

        (asked,) = self._tab().context["to_answer"]

        assert (asked["purchase"], asked["answer"]) == (correction, "half")
        self.assertContains(self._tab(), f'name="as_invoiced-{correction.pk}" value="1" checked>')
        self.assertContains(self._tab(), f'to <a href="{reverse("purchase_edit", kwargs={"pk": car.pk})}"')
        self.assertContains(self._tab(), f'name="fixed_asset-{correction.pk}" value="1" checked>')

    def test_a_correction_of_an_invoice_stating_its_own_date_is_not_ticked(self) -> None:
        """That invoice can be for anything delivered that day."""
        self._taken("FV/1")
        (bought,) = self._import().added
        purchases.answer(bought, deduct=True)
        self._taken("KOR/1", AT_23, kind="KOR", dated=QUARTER, corrects=[("FV/1", bought.ksef_number)])
        (correction,) = self._import().added

        self.assertContains(self._tab(), f'name="as_invoiced-{correction.pk}" value="1">')
        # Nor where what it states is not known, as it was imported before that was kept.
        Purchase.objects.filter(pk=bought.pk).update(stated_service_end=None)
        self.assertContains(self._tab(), f'name="as_invoiced-{correction.pk}" value="1">')

    def test_a_filed_month_is_named_as_such_for_the_tick_too(self) -> None:
        """The first month can be filed with the three after it, and the period end later still."""
        self._taken("FV/1", dated=QUARTER)
        self._import()
        self._file(11, 12)
        self._file(1, 2, year=2027)

        page = self._tab()

        self.assertContains(page, "Deducted in March 2027.")
        self.assertContains(page, "Deducted in November 2026 (JPK_V7M filed).")

    def test_a_month_filed_while_ksef_answers_is_named(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added
        purchases.answer(bought, deduct=True)
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/1", bought.ksef_number)])
        read = reading.purchases

        def filed_meanwhile(*args: object, **sent: object) -> list[reading.SupplierInvoice]:
            self._file(11)
            return read(*args, **sent)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(reading, "purchases", filed_meanwhile):
            self.assertContains(self._press(), "It now needs a correction.")

    def test_one_in_another_currency_is_ticked_for_the_month_it_was_received_in(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000", "224/A/NBP/2026")
        in_eur = {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"}
        december = datetime.date(2026, 12, 3)
        self._taken("FV/1", in_eur, currency="EUR", dated=QUARTER, issued=ISSUED, on=december)
        (bought,) = self._import().added

        self.assertContains(self._tab(), "(deduct in December 2026)")
        self.client.post(
            self._url("purchases_answer"), {f"deduct-{bought.pk}": "half", f"as_invoiced-{bought.pk}": "1"}
        )

        bought.refresh_from_db()
        assert (bought.service_end, bought.vat_month) == (ISSUED, december.replace(day=1))
        assert (bought.net_pln, bought.rate_table) == (D(430), "224/A/NBP/2026")
        assert purchases.deduction(bought) == (D(215), D("48.88"))

    def test_the_tick_is_only_where_it_deducts_the_vat_sooner(self) -> None:
        """Not where the same month is the first not filed either way, nor where the invoice is dated before
        the registration."""
        ahead = "<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2026-12-31</P_6_Do></OkresFa>"
        self._taken("FV/1", dated=ahead)
        self._import()
        self.assertContains(self._tab(), "(deduct in November 2026)")

        self._file(11)
        self.assertContains(self._tab(), "Deducted in December 2026.")
        self.assertNotContains(self._tab(), "as_invoiced-")

        VatReturn.objects.all().delete()
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(2026, 12, 1))
        self.assertNotContains(self._tab(), "as_invoiced-")

    def test_an_imported_purchase_shows_its_invoice_as_text(self) -> None:
        self._taken("FV/1")
        (bought,) = self._import().added

        page = self.client.get(reverse("purchase_edit", kwargs={"pk": bought.pk}))

        self.assertContains(page, "Invoice in KSeF")
        self.assertContains(page, "PLN 123.00")
        for left_out in ('id="supplier_name"', 'id="amount"', 'id="file"', "Delete purchase"):
            self.assertNotContains(page, left_out)
        for asked in (
            'id="service_end"',
            'id="paid_on"',
            'id="deduct"',
            'id="deducted_in"',
            'name="fixed_asset"',
        ):
            self.assertContains(page, asked)

    def test_a_correction_offers_the_later_month_of_its_invoice(self) -> None:
        period = "<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2027-11-30</P_6_Do></OkresFa>"
        self._taken("FV/1", dated=period)
        self._taken("KOR/1", LESS, kind="KOR", corrects=[("FV/1", "")])
        _, correction = self._import().added

        page = self.client.get(reverse("purchase_edit", kwargs={"pk": correction.pk}))

        self.assertContains(page, 'data-corrected-in="2027-11"')

    def test_a_seller_without_a_token_is_told_to_add_one(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"")

        self.assertContains(self._press(), escape("Not imported: add a KSeF token on the seller's page."))
        self.assertContains(self._tab(), 'class="btn btn-secondary" disabled>Import from KSeF</button>')

    def test_a_session_without_the_data_key_logs_in_again(self) -> None:
        del self.client.cookies[keys.COOKIE_NAME]

        self.assertContains(self._press(), "Log in again to import from KSeF.")

    def test_what_kept_ksef_from_being_read_is_said(self) -> None:
        self._taken("FV/1")
        with mock.patch.object(reading, "LARGEST_PACKAGE", 1):
            self.assertContains(self._press(), "Not imported: KSeF holds too many invoices to import.")

    def test_what_one_sellers_import_left_is_not_on_anothers_tab(self) -> None:
        self._taken("FV/1", cash=True)
        other = Seller.objects.create(
            user=self.user,
            name="Other",
            country="PL",
            nip="5252248481",
            business_started_on=self.seller.business_started_on,
            taxes_enabled=True,
            vat_registered_from=self.seller.vat_registered_from,
        )
        self.client.post(self._url("purchases_import"))

        page = self.client.get(reverse("purchase_list", kwargs={"pk": other.pk, "year": 2026}))

        self.assertNotContains(page, "Not imported:")
        self.assertContains(self._tab(), "Not imported:")
