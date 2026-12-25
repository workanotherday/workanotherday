"""How a sale is treated for VAT, and the amounts that follow: the net an invoice's revenue is counted
from, and the gross its buyer owes.

No invoice to a buyer in Poland can be issued here, so these store the ones they need as issued.
"""

from __future__ import annotations

import datetime
import decimal
import importlib
from unittest import mock

import pytest
from django.apps import apps
from django.urls import reverse
from lxml import etree

from wad import contract_page, dashboard, ewidencja
from wad.invoicing import (
    record_payment,
    record_revenue,
    refresh_drafts,
    restate_payment,
    to_domain,
    vat_treatment,
)
from wad.ksef import fa3
from wad.ksef.invoice import UnsupportedSaleError
from wad.ksef.submission import freeze
from wad.ksef.validation import validate
from wad.mcp import tools
from wad.models import Buyer, Invoice, InvoiceLine, Seller
from wad.tests.factories import draft_form, store_correction, store_invoice
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month

D = decimal.Decimal

MARCH = 3
PAID_ON = datetime.date(YEAR, 4, 15)


class PolishSaleTestCase(TaxpayerTestCase):
    """The taxpayer, with ways to move its buyer to Poland and to register it for VAT."""

    def _registered(self, day: datetime.date | None) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=day)
        self.seller.refresh_from_db()

    def _started(self, day: datetime.date | None) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=day)

    def _buyer_in(self, country: str, tax_id: str = "", *, business: bool | None = None) -> None:
        Buyer.objects.filter(pk=self.buyer.pk).update(country=country, tax_id=tax_id, is_business=business)
        self.buyer.refresh_from_db()

    def _draft(self, *lines: tuple[str, str], currency: str = "PLN", number: int = MARCH) -> Invoice:
        return store_invoice(
            self.contract,
            month=month(number),
            currency=currency,
            lines=[("Work", D(quantity), D(price)) for quantity, price in lines or [("10", "1000.00")]],
        )

    def _issue(self, record: Invoice) -> Invoice:
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        return Invoice.objects.get(pk=record.pk)

    def _corrected(self, record: Invoice, quantity: str, price: str) -> Invoice:
        """An issued correction leaving one line on an issued invoice."""
        correction = store_correction(record, "0", cause=Invoice.CorrectionCause.MISTAKE, issued_on=record.issue_date)
        InvoiceLine.objects.create(
            invoice=correction, position=1, description="Work", quantity=D(quantity), unit_net_price=D(price)
        )
        correction = Invoice.objects.get(pk=correction.pk)
        record_revenue(correction)
        restate_payment(correction)

        return Invoice.objects.get(pk=correction.pk)


class TreatmentTests(PolishSaleTestCase):
    def test_each_kind_of_buyer(self) -> None:
        for country, tax_id, business, expected in (
            ("US", "12-3456789", True, "np I"),
            ("US", "", None, "np I"),
            ("DE", "253821484", True, "np II"),
            ("PL", "5261040828", True, "zw"),
            ("PL", "", None, "zw"),
            ("PL", "", False, ""),
            ("US", "", False, ""),
        ):
            with self.subTest(country=country, tax_id=tax_id, business=business):
                self._buyer_in(country, tax_id, business=business)

                assert self._draft().vat_treatment == expected

    def test_a_seller_outside_poland_has_none(self) -> None:
        self._buyer_in("PL", "5261040828")
        Seller.objects.filter(pk=self.seller.pk).update(country="NL")
        self.contract.refresh_from_db()

        assert self._draft().vat_treatment == ""

    def test_a_sale_in_poland_is_taxed_from_the_day_of_registration(self) -> None:
        self._buyer_in("PL", "5261040828")
        ends = last_day(MARCH)

        for registered, expected in ((ends + datetime.timedelta(days=1), "zw"), (ends, "23")):
            with self.subTest(registered=registered):
                self._registered(registered)

                assert self._draft().vat_treatment == expected

    def test_registration_changes_no_sale_abroad(self) -> None:
        self._registered(month(1))

        assert self._draft().vat_treatment == "np I"


class AmountTests(PolishSaleTestCase):
    def setUp(self) -> None:
        super().setUp()

        self._registered(month(1))
        self._buyer_in("PL", "5261040828")

    def test_the_vat_is_rounded_line_by_line(self) -> None:
        """23% of 10.10 is 2.32, twice, and 23% of 20.20 would be 4.65."""
        record = self._draft(("1", "10.10"), ("1", "10.10"))

        assert (record.net_total, record.vat_total, record.gross_total) == (D("20.20"), D("4.64"), D("24.84"))
        assert (record.revenue_pln, record.vat_pln) == (D("20.20"), D("4.64"))

    def test_half_a_grosz_of_vat_is_rounded_up(self) -> None:
        """23% of 0.50 is 0.115."""
        assert self._draft(("1", "0.50")).vat_total == D("0.12")

    def test_an_exempt_invoice_charges_none(self) -> None:
        self._registered(None)

        record = self._draft()

        assert (record.vat_total, record.gross_total, record.vat_pln) == (D(0), D("10000.00"), None)

    def test_vat_is_no_revenue_and_has_no_exchange_difference(self) -> None:
        """Paid at another rate, an invoice with VAT and one without it to the same net total leave the
        same register."""
        self._rate(last_day(MARCH), "4.0000")
        self._rate(PAID_ON, "4.1000")

        registers = []
        for country in ("PL", "CH"):
            self._buyer_in(country, "5261040828")
            record = self._issue(self._draft(currency="CHF"))
            record_payment(record, PAID_ON)
            register = ewidencja.register(self.seller, YEAR)
            registers.append([(entry.kind, entry.revenue_date, entry.amount) for entry in register.entries])
            if country == "PL":
                assert (record.revenue_pln, record.vat_pln) == (D("40000.00"), D("9200.00"))
                assert (record.payment_pln, record.exchange_difference) == (D("41000.00"), D("1000.00"))
                assert record.total_after_corrections == D("12300.00")
                record.delete()

        assert registers[0] == registers[1]
        assert [amount for _, _, amount in registers[0]] == [D("40000.00"), D("1000.00")]

    def test_corrections_down_to_nothing_leave_no_vat(self) -> None:
        self._rate(last_day(MARCH), "4.3211")
        record = self._issue(self._draft(("1", "33.33"), currency="CHF"))
        record_payment(record, last_day(MARCH))

        first = self._corrected(record, "1", "11.11")
        record = Invoice.objects.get(pk=record.pk)
        assert (first.vat_treatment, first.difference, first.gross_difference) == ("23", D("-22.22"), D("-27.33"))
        assert (record.net_after_corrections, record.total_after_corrections) == (D("11.11"), D("13.67"))
        # 11.11 at 4.3211: the net that is left, and not what is owed.
        assert (record.payment_pln, record.exchange_difference) == (D("48.01"), D("0.00"))

        second = self._corrected(first, "1", "0.00")
        for field in ("vat_pln", "revenue_pln"):
            assert sum(getattr(document, field) for document in (record, first, second)) == 0

    def _file(self, record: Invoice) -> etree._Element:
        """The invoice's FA(3) XML, checked against the schema, as if one to a buyer in Poland could be
        issued here."""
        with mock.patch("wad.invoicing.sale_refusal", return_value=""):
            xml = fa3.render(to_domain(record), datetime.datetime(YEAR + 1, 4, 1, tzinfo=datetime.UTC))
        validate(xml)

        return etree.fromstring(xml)

    def test_the_file_states_the_vat_in_pln_as_the_invoice_has_it(self) -> None:
        """A correction from 33.33 to 10.40 takes the VAT from 7.67 to 2.39: from 33.14 PLN to 10.33. The
        difference of 5.28 converted on its own would be 22.82."""
        self._rate(last_day(MARCH), "4.3211")
        record = self._issue(self._draft(("1", "33.33"), currency="CHF"))
        correction = self._corrected(record, "1", "10.40")

        assert (record.vat_pln, correction.vat_pln) == (D("33.14"), D("-22.81"))
        for document in (record, correction):
            file = self._file(document)
            assert file.findtext(f".//{{{fa3.NAMESPACE}}}P_14_1W") == str(document.vat_pln)
            assert file.findtext(f".//{{{fa3.NAMESPACE}}}KursWaluty") == "4.321100"
            total = document.gross_difference if document.is_correction else document.gross_total
            assert file.findtext(f".//{{{fa3.NAMESPACE}}}P_15") == str(total)

    def test_an_exempt_sale_states_the_provision_of_its_year(self) -> None:
        """Art. 113 ust. 9 in the year the business started, other than on 1 January."""
        self._registered(None)
        record = self._draft()

        for started, paragraph in (
            (datetime.date(YEAR, 1, 2), 9),
            (datetime.date(YEAR, 1, 1), 1),
            (datetime.date(YEAR - 1, 5, 4), 1),
        ):
            with self.subTest(started=started):
                self._started(started)
                record = Invoice.objects.get(pk=record.pk)

                stated = self._file(record).findtext(f".//{{{fa3.NAMESPACE}}}P_19A")
                assert stated == f"art. 113 ust. {paragraph} ustawy o VAT"

    def test_no_file_is_made_of_an_exempt_sale_while_the_business_start_date_is_unknown(self) -> None:
        """The provision follows from it."""
        self._registered(None)
        self._started(None)

        record = Invoice.objects.get(pk=self._draft().pk)

        with pytest.raises(UnsupportedSaleError, match="provision"):
            self._file(record)

    def test_a_correction_states_the_provision_of_the_invoice_it_corrects(self) -> None:
        """Whatever day the seller says the business started on now."""
        self._registered(None)
        self._started(datetime.date(YEAR, 1, 2))
        record = Invoice.objects.get(pk=self._draft().pk)
        with mock.patch("wad.invoicing.sale_refusal", return_value=""):
            freeze(record)
        record = self._issue(record)
        first = self._corrected(record, "1", "10.40")
        self._started(None)

        for correction in (first, self._corrected(first, "1", "9.40")):
            stated = self._file(correction).findtext(f".//{{{fa3.NAMESPACE}}}P_19A")
            assert stated == "art. 113 ust. 9 ustawy o VAT"

    def test_no_file_is_made_while_a_sale_in_poland_is_refused(self) -> None:
        with pytest.raises(UnsupportedSaleError, match="buyers in Poland"):
            to_domain(self._draft())

    def test_a_correction_takes_the_treatment_of_the_invoice_it_corrects(self) -> None:
        """Not the one an invoice to that buyer would have now."""
        self._buyer_in("CH", "CHE-123.456.789")
        record = self._issue(self._draft())
        Invoice.objects.filter(pk=record.pk).update(vat_treatment="np II")

        self.client.post(
            reverse("invoice_correct", kwargs={"pk": record.pk}),
            {
                "reason": "Hours",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Work"],
                "days": ["5"],
                "rate": ["1000.00"],
            },
        )

        assert Invoice.objects.get(corrects=record).vat_treatment == "np II"

    def test_what_is_owed_is_shown_with_the_vat(self) -> None:
        record = self._issue(self._draft())

        [waiting] = dashboard.waiting_for_payment(self.user, TODAY)
        assert waiting.total == D("12300.00")
        assert contract_page._amount(record) == D("12300.00")
        assert contract_page._owed(record, {}) == D("12300.00")

        correction = self._corrected(record, "5", "1000.00")
        assert contract_page._amount(correction) == D("-6150.00")
        assert contract_page._owed(record, {record.pk: correction}) == D("6150.00")
        self.assertContains(self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})), "6\u2009150.00")

        stated = tools.get_invoice(self.user, {"invoice_id": str(record.pk)})
        assert (stated["net_total"], stated["total_after_corrections"]) == (D("10000.00"), D("6150.00"))
        assert stated["corrections"][0]["difference"] == D("-5000.00")


class DraftsFollowTests(PolishSaleTestCase):
    def test_a_seller_registered_for_vat_moves_its_drafts_and_no_issued_invoice(self) -> None:
        self._buyer_in("PL", "5261040828")
        draft, issued = self._draft(), self._issue(self._draft())
        Invoice.objects.filter(pk=draft.pk).update(xml=b"<exempt/>", xml_sha256="a" * 64)
        self._registered(month(1))

        [moved] = refresh_drafts(self.seller)

        assert (moved.pk, moved.vat_treatment, moved.xml, moved.xml_sha256) == (draft.pk, "23", None, "")
        assert moved.revenue_pln is None
        record_revenue(moved)
        assert (moved.revenue_pln, moved.vat_pln) == (D("10000.00"), D("2300.00"))
        issued.refresh_from_db()
        assert (issued.vat_treatment, issued.vat_pln) == ("zw", None)

        self._registered(None)
        [back] = refresh_drafts(self.seller)
        record_revenue(back)
        assert (back.vat_treatment, back.revenue_pln, back.vat_pln) == ("zw", D("10000.00"), None)

    def test_a_frozen_draft_that_loses_its_file_states_its_parties_as_they_are_now(self) -> None:
        """It kept its copies of them for the file's sake alone."""
        self._buyer_in("PL", "5261040828")
        draft = self._draft()
        Invoice.objects.filter(pk=draft.pk).update(xml=b"<exempt/>", xml_sha256="a" * 64)
        Buyer.objects.filter(pk=self.buyer.pk).update(address="ul. Nowa 1, 00-001 Warszawa")
        Seller.objects.filter(pk=self.seller.pk).update(address="ul. Nowa 2, 00-002 Warszawa")
        self._registered(month(1))

        [moved] = refresh_drafts(self.seller)

        assert (moved.vat_treatment, moved.xml_sha256) == ("23", "")
        assert (moved.buyer_address, moved.seller_address) == (
            "ul. Nowa 1, 00-001 Warszawa",
            "ul. Nowa 2, 00-002 Warszawa",
        )

    def test_a_draft_that_turns_out_to_have_a_seller_abroad_loses_its_revenue(self) -> None:
        """Its file kept the seller in Poland until its buyer became a private person."""
        draft = self._draft()
        Invoice.objects.filter(pk=draft.pk).update(xml=b"<frozen/>", xml_sha256="a" * 64)
        Seller.objects.filter(pk=self.seller.pk).update(country="NL")
        self._buyer_in("US", business=False)

        [moved] = refresh_drafts(self.buyer)

        assert (moved.seller_country, moved.vat_treatment, moved.revenue_pln) == ("NL", "", None)

    def test_a_buyer_moved_moves_its_drafts(self) -> None:
        """Between two countries abroad the PLN figure stands, with nothing to convert again."""
        draft = self._draft()
        self._buyer_in("DE", "253821484")

        assert refresh_drafts(self.buyer) == []

        draft.refresh_from_db()
        assert (draft.vat_treatment, draft.revenue_pln) == ("np II", D("10000.00"))

    def test_a_frozen_draft_whose_treatment_stands_keeps_its_file(self) -> None:
        draft = self._draft()
        Invoice.objects.filter(pk=draft.pk).update(xml=b"<frozen/>", xml_sha256="a" * 64)
        self._registered(month(1))

        assert refresh_drafts(self.seller) == []
        assert Invoice.objects.get(pk=draft.pk).xml_sha256 == "a" * 64


class MigrationTests(PolishSaleTestCase):
    def test_it_treats_each_stored_invoice_as_saving_it_would(self) -> None:
        parties = {
            "np I": ("US", "12-3456789", True),
            "np II": ("DE", "253821484", True),
            "zw": ("PL", "5261040828", True),
            "": ("US", "", False),
        }
        drafts = {}
        for expected, (country, tax_id, business) in parties.items():
            self._buyer_in(country, tax_id, business=business)
            drafts[expected] = self._draft()
        self._registered(month(MARCH + 1))
        self._buyer_in("PL", "5261040828", business=True)
        drafts["23"] = self._draft(number=MARCH + 1)
        issued = self._issue(self._draft())
        correction = self._corrected(self._issue(drafts["np II"]), "1", "10.00")
        Invoice.objects.update(vat_treatment="", vat_pln=None)

        importlib.import_module("wad.migrations.0012_vat_on_invoices").treat_stored_invoices(apps, None)

        for expected, draft in drafts.items():
            draft.refresh_from_db()
            assert draft.vat_treatment == expected == vat_treatment(draft)
        # Worked out again with the VAT's when it is opened.
        assert (drafts["zw"].revenue_pln, drafts["23"].revenue_pln) == (D("10000.00"), None)
        self.client.get(reverse("invoice_detail", kwargs={"pk": drafts["23"].pk}))
        drafts["23"].refresh_from_db()
        assert (drafts["23"].revenue_pln, drafts["23"].vat_pln) == (D("10000.00"), D("2300.00"))
        issued.refresh_from_db()
        correction.refresh_from_db()
        assert (issued.vat_treatment, correction.vat_treatment) == ("", "np II")

    def test_a_frozen_draft_saved_unchanged_after_it_keeps_its_file(self) -> None:
        draft = self._draft()
        Invoice.objects.filter(pk=draft.pk).update(
            vat_treatment="", xml=b"<frozen/>", xml_sha256="a" * 64, due_date=draft.issue_date
        )

        importlib.import_module("wad.migrations.0012_vat_on_invoices").treat_stored_invoices(apps, None)
        self.client.post(reverse("invoice_edit", kwargs={"pk": draft.pk}), draft_form(draft))

        assert Invoice.objects.get(pk=draft.pk).xml_sha256 == "a" * 64
