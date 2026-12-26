"""How a sale is treated for VAT, and the amounts that follow: the net an invoice's revenue is counted
from, and the gross its buyer owes."""

from __future__ import annotations

import datetime
import decimal
import importlib
import re
from typing import ClassVar

import pytest
from django.apps import apps
from django.test import override_settings
from django.urls import reverse
from lxml import etree

from wad import contract_page, dashboard, drafting, ewidencja, vat_exemption
from wad.invoicing import (
    record_payment,
    record_revenue,
    refresh_draft_rates,
    refresh_drafts,
    restate_payment,
    sale_refusal,
    to_domain,
    vat_treatment,
)
from wad.ksef import fa3
from wad.ksef.invoice import UnsupportedSaleError
from wad.ksef.submission import InvoiceStateError, claim_for_sending, freeze
from wad.ksef.validation import validate
from wad.mcp import tools
from wad.models import Buyer, Contract, Invoice, InvoiceLine, Seller, VatReturn
from wad.tests.clock import today_is
from wad.tests.factories import draft_form, store_correction, store_invoice
from wad.tests.pages import said
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month

D = decimal.Decimal

MARCH = 3
PAID_ON = datetime.date(YEAR, 4, 15)


class PolishSaleTestCase(TaxpayerTestCase):
    """The taxpayer, with ways to move its buyer to Poland and to register it for VAT."""

    # What the seller's form sends with the taxes kept here.
    TAXES: ClassVar = {
        "taxes_enabled": "1",
        "first_name": "Tomasz",
        "last_name": "Sarniecki",
        "date_of_birth": "1985-03-14",
        "kod_urzedu": "0225",
        "business_started_on": f"{YEAR - 1}-01-01",
        "first_month_month": "1",
        "first_month_year": str(YEAR - 1),
    }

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

    def _save_seller(self, registered: datetime.date | None, **fields: str):  # noqa: ANN202
        """The answer to the seller's form saved with a VAT registration, or without one."""
        return self.client.post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            {
                "name": self.seller.name,
                "address": self.seller.address,
                "country": "PL",
                "nip": self.seller.nip,
                "invoicing_enabled": "1",
                "vat_registered": "1" if registered else "",
                "vat_registered_from": registered.isoformat() if registered else "",
                "email": "me@example.com",
                **fields,
            },
        )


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
        """The invoice's FA(3) XML, checked against the schema."""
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
        freeze(record)
        record = self._issue(record)
        first = self._corrected(record, "1", "10.40")
        self._started(None)

        for correction in (first, self._corrected(first, "1", "9.40")):
            stated = self._file(correction).findtext(f".//{{{fa3.NAMESPACE}}}P_19A")
            assert stated == "art. 113 ust. 9 ustawy o VAT"

    def test_no_file_is_made_of_a_sale_to_a_private_person(self) -> None:
        self._buyer_in("PL", business=False)

        with pytest.raises(UnsupportedSaleError, match="private persons"):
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


class TaxedSaleTests(PolishSaleTestCase):
    """Drawing up, issuing and correcting an invoice with 23% VAT."""

    def setUp(self) -> None:
        super().setUp()

        self._registered(month(MARCH))
        self._buyer_in("PL", "5261040828")
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")
        self.contract = Contract.objects.get(pk=self.contract.pk)

    def _ready(self, record: Invoice) -> Invoice:
        """The draft with an account to pay into, which a first invoice lacks."""
        Invoice.objects.filter(pk=record.pk).update(account_holder="X", iban="PL61109010140000071219812874")

        return Invoice.objects.get(pk=record.pk)

    def _page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def _send(self, record: Invoice) -> str:
        """Its page after Send is refused."""
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        assert Invoice.objects.get(pk=record.pk).state == Invoice.State.DRAFT

        return self._page(record)

    def test_a_month_before_the_registration_is_exempt_and_one_from_it_taxed(self) -> None:
        """Registered on 1 March. The later month is drawn up first, as the order decides nothing."""
        drawn = {number: drafting.create(self.contract, YEAR, number) for number in (MARCH, MARCH - 1)}

        assert [drawn[number].vat_treatment for number in (MARCH - 1, MARCH)] == ["zw", "23"]
        assert (drawn[MARCH].currency, drawn[MARCH].vat_total) == ("PLN", drawn[MARCH].vat_pln)

    def test_one_can_be_sent(self) -> None:
        record = self._ready(self._draft())
        assert 'data-opens="send-dialog"' in self._page(record)

        freeze(record)
        claim_for_sending(record)

        assert record.state == Invoice.State.SENDING

    def test_one_waits_for_the_end_of_its_period_wherever_the_taxes_are_kept(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)
        waits = f"his invoice can be issued from {last_day(MARCH):%-d %B %Y}."
        taxed, exempt = self._ready(self._draft()), self._ready(self._draft(number=MARCH - 1))

        with override_settings(DEBUG=False):
            with today_is(last_day(MARCH) - datetime.timedelta(days=1)):
                assert f"T{waits}" in self._page(taxed)
                assert f"Not sent: t{waits}" in self._send(taxed)
            with today_is(last_day(MARCH)):
                assert waits not in self._page(taxed)
            with today_is(last_day(MARCH - 1) - datetime.timedelta(days=1)):
                assert "can be issued from" not in self._page(exempt)

    def test_one_in_another_currency_waits_for_nbp(self) -> None:
        """Its VAT is stated in PLN too (art. 106e ust. 11 of the VAT act)."""
        record = self._ready(self._draft(currency="CHF"))
        assert record.vat_pln is None

        assert vat_exemption.NO_RATE in self._page(record)
        assert f"Not sent: {vat_exemption.NO_RATE}" in self._send(record)

        self._rate(last_day(MARCH), "4.0000")
        assert vat_exemption.NO_RATE not in self._page(record)
        assert Invoice.objects.get(pk=record.pk).vat_pln == D("9200.00")

    def _correct(self, record: Invoice):  # noqa: ANN202
        return self.client.post(
            reverse("invoice_correct", kwargs={"pk": record.pk}),
            {
                "reason": "Wrong number of days",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Work"],
                "days": ["8"],
                "rate": ["1000.00"],
            },
        )

    def test_one_is_corrected_from_its_page(self) -> None:
        issued = self._issue(self._draft())
        self._registered(None)

        self._correct(issued)

        correction = Invoice.objects.get(corrects=issued)
        assert (correction.vat_treatment, correction.revenue_pln, correction.vat_pln) == ("23", D(-2000), D(-460))
        assert 'data-opens="send-dialog"' in self._page(correction)

    def test_the_correction_form_says_where_the_przychod_and_the_vat_count(self) -> None:
        """They part where the price goes down (`Invoice.vat_date`), and may start apart: here at a mistake
        in a correction that lowered the price itself."""

        def says(record: Invoice, number: int) -> None:
            page = self.client.get(reverse("invoice_correct", kwargs={"pk": record.pk})).content.decode()
            assert (
                f"Przychód counts in {month(MARCH):%B %Y}. VAT counts in {month(number):%B %Y} or, if the price "
                "goes down, in the month of the issue date."
            ) in " ".join(page.split())

        issued = self._issue(self._draft())
        says(issued, MARCH)

        lowered = self._corrected(issued, "8", "1000.00")
        Invoice.objects.filter(pk=lowered.pk).update(issue_date=last_day(MARCH + 2))
        says(lowered, MARCH + 2)

    def test_the_correction_form_names_the_jpk_v7m_where_it_is_kept_here(self) -> None:
        """From the month of the VAT registration on."""
        issued = self._issue(self._draft())
        registered = self.seller.vat_registered_from
        to_come = TODAY + datetime.timedelta(days=31)

        for taxes, since, kept in ((True, registered, True), (True, to_come, False), (False, registered, False)):
            Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=taxes, vat_registered_from=since)
            page = self.client.get(reverse("invoice_correct", kwargs={"pk": issued.pk})).content.decode()
            page = " ".join(page.split())
            with self.subTest(taxes=taxes, since=since):
                assert ("ryczałt paid or its JPK_V7M filed, or the year's JPK_EWP" in page) is kept
                assert (
                    "If the price goes up, file the JPK_V7M for that month and for the month of the event elsewhere."
                    in page
                ) is kept

    def test_the_correction_form_names_the_filed_jpk_v7m_of_a_month_the_registration_moved_past(self) -> None:
        """A price raised because of a mistake changes it. The month of the issue date has none."""
        issued = self._issue(self._draft())
        filed = {"state": VatReturn.State.FILED, "filed_on": TODAY, "to_pay": 2300, "carried_over": 0, "carried_in": 0}
        VatReturn.objects.create(seller=self.seller, year=YEAR, month=MARCH, **filed)
        self._registered(TODAY + datetime.timedelta(days=31))

        page = self.client.get(reverse("invoice_correct", kwargs={"pk": issued.pk})).content.decode()
        page = " ".join(page.split())

        assert "ryczałt paid or its JPK_V7M filed, or the year's JPK_EWP" in page
        assert (
            "If the price goes up, file the JPK_V7M for that month and for the month of the event elsewhere."
            not in page
        )

    def test_a_payment_in_pln_is_stated_without_its_vat(self) -> None:
        """It is what the exchange difference compares. The buyer paid the VAT on top."""
        self._rate(last_day(MARCH), "4.0000")
        self._rate(PAID_ON, "4.1000")
        record = self._draft(currency="CHF")
        record_revenue(record)
        paid = self._issue(record)
        record_payment(paid, PAID_ON)

        assert '<dt class="text-muted">Paid without VAT</dt><dd class="money">PLN 41\u2009000.00</dd>' in self._page(
            paid
        )
        with today_is(PAID_ON):
            assert "without VAT at NBP rate 4.1" in self.client.get(reverse("index")).content.decode()

    def test_a_paid_invoice_in_pln_states_no_exchange_difference(self) -> None:
        """Its payment is worth what the invoice is, and the buyer paid more than the net amount."""
        paid = self._issue(self._draft())
        record_payment(paid, PAID_ON)
        page = self._page(paid)

        assert "Przychód in PLN" in page
        assert "Paid without VAT" not in page
        assert "FX difference" not in page

    def test_a_test_in_ksef_demo_says_the_buyer_can_see_it(self) -> None:
        """Only a buyer in Poland, by its NIP."""
        line = "The buyer can see the test invoice in KSeF demo."
        assert line in self._page(self._ready(self._draft()))

        self._buyer_in("US", "12-3456789")
        page = self._page(self._ready(self._draft()))
        assert "Test in KSeF demo" in page
        assert line not in page

    def test_one_from_before_its_vat_was_stored_is_not_corrected_here(self) -> None:
        issued = self._issue(self._draft())
        Invoice.objects.filter(pk=issued.pk).update(vat_treatment="")

        self._correct(issued)

        assert not Invoice.objects.filter(corrects=issued).exists()
        assert (
            "Invoices that state no VAT rate or exemption can&#x27;t be corrected here. To correct this one, "
            "issue the correction elsewhere, then add it on the Register tab."
        ) in self._page(issued)

    def test_a_registration_moved_past_an_issued_invoice_says_its_vat_is_stated_nowhere(self) -> None:
        """Said as it moves, for a seller whose JPK_V7M is kept here."""
        issued = self._issue(self._draft())
        stated_nowhere = (
            f"No JPK_V7M here has the VAT on invoice {issued.number}: its period ended before your VAT registration. "
            "Check the registration date."
        )
        set_exempt = (
            f"No JPK_V7M here has the VAT on invoice {issued.number}, as the seller is set to VAT-exempt. "
            "Check that setting."
        )

        assert said(self._save_seller(last_day(MARCH), **self.TAXES)) == ["Seller saved."]
        assert said(self._save_seller(month(MARCH + 1), **self.TAXES)) == ["Seller saved.", stated_nowhere]
        assert said(self._save_seller(month(MARCH + 1), **self.TAXES)) == ["Seller saved."]
        assert said(self._save_seller(None, **self.TAXES)) == ["Seller saved.", set_exempt]
        assert said(self._save_seller(month(MARCH + 1))) == ["Seller saved."]

    def test_registering_for_vat_asks_for_the_marks_of_the_contracts_invoiced_from_then_on(self) -> None:
        """The contract form asks for them only of an active VAT payer."""
        marks = (
            "If a contract's services are marked GTU_12, or its client is a related party, select that on the "
            'contract. <a href="/guide/taxes/#vat-gtu-12" class="link">More in the guide</a>'
        )
        ends = self.contract.end_date

        for registered, asked in ((ends, [marks]), (ends + datetime.timedelta(days=1), [])):
            with self.subTest(registered=registered):
                self._registered(None)

                assert said(self._save_seller(registered, **self.TAXES)) == ["Seller saved.", *asked]
                assert said(self._save_seller(month(1), **self.TAXES)) == ["Seller saved."]

    def test_registering_for_vat_on_the_sellers_page_discards_the_file_of_a_tested_draft(self) -> None:
        """It states the sale as exempt, and a send would go out with it."""
        self._registered(None)
        tested, before = self._ready(self._draft()), self._ready(self._draft(number=MARCH - 1))
        for record in (tested, before):
            freeze(record)

        self._save_seller(month(MARCH))

        tested.refresh_from_db()
        before.refresh_from_db()
        assert (tested.vat_treatment, tested.xml, tested.xml_sha256) == ("23", None, "")
        assert (tested.revenue_pln, tested.vat_pln) == (D("10000.00"), D("2300.00"))
        assert (before.vat_treatment, bool(before.xml)) == ("zw", True)


class ConstructionTests(PolishSaleTestCase):
    """An invoice with VAT at the 5.5% ryczałt rate, which can't be issued here."""

    REFUSAL = "Invoices with 23% VAT at the 5.5% ryczałt rate can't be issued here."

    def setUp(self) -> None:
        super().setUp()

        self._registered(month(MARCH))
        self._buyer_in("PL", "5261040828")
        self._at("5.50")

    def _at(self, rate: str) -> None:
        self.contract.ryczalt_rate = D(rate)
        self.contract.save()
        refresh_draft_rates(self.contract)

    def test_its_month_is_invoiced_elsewhere_and_an_exempt_one_or_another_rate_s_here(self) -> None:
        contract = Contract.objects.get(pk=self.contract.pk)

        assert contract.invoiced_elsewhere(month(MARCH))
        assert not contract.invoiced_elsewhere(month(MARCH - 1))
        with pytest.raises(drafting.InvoiceInputError, match=f"{re.escape(self.REFUSAL)} Issue this one elsewhere"):
            drafting.create(contract, YEAR, MARCH, confirmed=True)
        assert drafting.create(contract, YEAR, MARCH - 1).vat_treatment == "zw"

        for rate in ("3.00", "8.50"):
            self._at(rate)
            assert not Contract.objects.get(pk=contract.pk).invoiced_elsewhere(month(MARCH))

        self._at("5.50")
        self._buyer_in("DE", "DE129273398")
        assert not Contract.objects.get(pk=contract.pk).invoiced_elsewhere(month(MARCH))

    def test_a_draft_from_before_opens_and_says_so_and_is_never_sent(self) -> None:
        """Its contract may move to the rate after its file was made, which doesn't state it."""
        self._at("12.00")
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")
        record = Invoice.objects.get(pk=self._draft().pk)
        freeze(record)
        self._at("5.50")

        assert drafting.create(Contract.objects.get(pk=self.contract.pk), YEAR, MARCH) == record
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))
        self.assertContains(
            page,
            f"{self.REFUSAL} Issue this one elsewhere, then add it on the Register tab.".replace("'", "&#x27;"),
        )
        with pytest.raises(InvoiceStateError, match=re.escape(self.REFUSAL)):
            claim_for_sending(record)

    def test_an_issued_one_is_still_corrected(self) -> None:
        issued = self._issue(self._draft())
        correction = self._corrected(issued, "9", "1000.00")

        assert correction.has_taxed_construction
        assert sale_refusal(correction) == ""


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
