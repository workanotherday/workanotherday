"""Purchases by an active VAT payer (wad/purchases.py): the form, what it refuses, the tax point, the
month, the PLN amount, what is deducted, the PDF and the Purchases tab."""

import datetime
import decimal
from typing import ClassVar
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from wad import accounts, disk, entries, nbp, purchases, uploads
from wad.models import Purchase, PurchaseFile, Seller, VatReturn
from wad.tests.clock import today_is
from wad.tests.http import NBP_API
from wad.tests.pages import said
from wad.tests.taxpayer import TaxpayerTestCase

TODAY = datetime.date(2026, 12, 16)
STARTED = datetime.date(2024, 1, 1)
REGISTERED = datetime.date(2026, 10, 1)
PDF = b"%PDF-1.7 an invoice"
KSEF_NUMBER = "1234563218-20261120-0100A0C0FFEE-12"
D = decimal.Decimal

# A German supplier's monthly service billed in arrears.
FORM = {
    "supplier_name": "Hosting GmbH",
    "supplier_country": "DE",
    "supplier_vat_number": "DE 811 111 111",
    "description": "Servers",
    "invoice_number": "R-100",
    "invoice_date": "2026-12-02",
    "received_on": "",
    "service_end": "2026-11-30",
    "paid_on": "2026-12-05",
    "amount": "100.10",
    "currency": "EUR",
    "deduct": "yes",
}

# A Polish supplier's one-off, with a KSeF number of the day the invoice was issued.
POLISH = {
    "supplier_name": "Sklep Sp. z o.o.",
    "supplier_country": "PL",
    "supplier_vat_number": "PL 123-456-32-18",
    "description": "Phone",
    "invoice_number": "FV/11/7",
    "invoice_date": "2026-11-20",
    "service_end": "2026-11-20",
    "paid_on": "",
    "amount": "123.00",
    "net": "100.00",
    "vat_charged": "23.00",
    "currency": "PLN",
}


class PurchaseTestCase(TaxpayerTestCase):
    """The taxpayer as an active VAT payer from 1 October 2026, logged in on 16 December."""

    def setUp(self) -> None:
        super().setUp()

        clock = today_is(TODAY)
        clock.__enter__()
        self.addCleanup(clock.__exit__, None, None, None)

        Seller.objects.filter(pk=self.seller.pk).update(
            business_started_on=STARTED, vat_registered_from=REGISTERED, email="me@example.com"
        )
        self.seller.refresh_from_db()
        self.client = Client()
        self.client.force_login(self.user)

        # The working day before each tax point the tests use.
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 27), "4.2000", "230/A/NBP/2026")

    def _add(self, **overrides: object):  # noqa: ANN202
        data = {field: value for field, value in {**FORM, **overrides}.items() if value is not None}
        return self.client.post(reverse("purchase_create", kwargs={"pk": self.seller.pk}), data)

    def _edit(self, purchase: Purchase, **overrides: object):  # noqa: ANN202
        return self.client.post(
            reverse("purchase_edit", kwargs={"pk": purchase.pk}), {**purchases.stored_form(purchase), **overrides}
        )

    def _added(self, **overrides: object) -> Purchase:
        response = self._add(**overrides)
        assert response.status_code == 302, response.context["errors"]

        return Purchase.objects.latest("created_at")

    def _refused(self, **overrides: object) -> dict[str, str]:
        response = self._add(**overrides)
        assert response.status_code == 200
        assert not Purchase.objects.exists()

        return response.context["errors"]

    def _file(self, *months: int, year: int = 2026) -> None:
        """Record the JPK_V7M of these months as filed."""
        for month in months:
            VatReturn.objects.create(
                seller=self.seller,
                year=year,
                month=month,
                state=VatReturn.State.FILED,
                filed_on=TODAY,
                to_pay=0,
                carried_in=0,
                carried_over=0,
            )


class SavingTests(PurchaseTestCase):
    """What a purchase's form stores, and the PLN amount and VAT worked out from it."""

    def test_a_purchase_is_stored_with_its_pln_amount(self) -> None:
        """Converted at the Friday before a Monday tax point, the VAT to the grosz."""
        purchase = self._added()

        assert purchase.supplier_vat_number == "811111111"
        assert purchase.from_eu
        assert purchase.tax_point == datetime.date(2026, 11, 30)
        assert purchase.amount_pln == decimal.Decimal("420.42")
        assert (purchase.rate, purchase.rate_table) == (decimal.Decimal("4.2"), "230/A/NBP/2026")
        assert purchase.rate_date == datetime.date(2026, 11, 27)
        assert purchase.vat == decimal.Decimal("96.70")

    def test_half_a_grosz_of_vat_is_rounded_up(self) -> None:
        purchase = self._added(currency="PLN", amount="0.50")

        assert purchase.vat == decimal.Decimal("0.12")

    def test_an_invoice_in_pln_has_no_rate(self) -> None:
        purchase = self._added(currency="PLN")

        assert purchase.amount_pln == decimal.Decimal("100.10")
        assert (purchase.rate, purchase.rate_table, purchase.rate_date) == (None, "", None)

    def test_the_largest_amount_taken_converts(self) -> None:
        """Worth more in PLN than the form takes, and read back in full."""
        purchase = self._added(amount=str(entries.LARGEST_AMOUNT))

        assert purchase.amount_pln == decimal.Decimal("4199999999999.96")

    def test_a_supplier_outside_the_eu_needs_no_number(self) -> None:
        purchase = self._added(supplier_country="US", supplier_vat_number="", deduct="no")

        assert not purchase.from_eu
        assert purchase.deduct is False

    def test_a_number_outside_the_eu_is_kept_as_typed(self) -> None:
        purchase = self._added(supplier_country="US", supplier_vat_number="12-3456789")

        assert purchase.supplier_vat_number == "12-3456789"
        assert not purchase.from_eu

    def test_another_day_of_the_same_invoice_converts_it_again(self) -> None:
        purchase = self._added()
        self.publisher.add_rate("EUR", datetime.date(2026, 10, 30), "4.5000")

        self._edit(purchase, service_end="2026-10-31")
        purchase.refresh_from_db()

        assert purchase.amount_pln == decimal.Decimal("450.45")
        assert purchase.rate_date == datetime.date(2026, 10, 30)

    def test_a_change_that_moves_no_figure_keeps_the_conversion(self) -> None:
        """NBP has no rate for the day by then, so converting it again would lose the amount."""
        purchase = self._added()
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 27), "9.9999")

        self._edit(purchase, description="Two servers", deduct="no")
        purchase.refresh_from_db()

        assert (purchase.description, purchase.deduct) == ("Two servers", False)
        assert purchase.amount_pln == decimal.Decimal("420.42")

    def test_an_amount_changed_without_a_rate_waits_for_one(self) -> None:
        """A PLN amount never stands beside an amount it was not worked out from."""
        purchase = self._added()

        with self.assertLogs("wad.invoicing", level="WARNING"):
            self._edit(purchase, amount="200", service_end="2026-10-20")
        purchase.refresh_from_db()

        assert purchase.amount == decimal.Decimal(200)
        assert (purchase.amount_pln, purchase.rate, purchase.rate_table, purchase.rate_date) == (None, None, "", None)
        assert purchase.vat is None

    def test_a_service_ending_in_a_year_no_page_is_for_is_refused(self) -> None:
        assert self._refused(service_end="2101-01-01", paid_on="") == {
            "service_end": "Enter 31 December 2100 or earlier."
        }


class TaxPointTests(PurchaseTestCase):
    """The typical purchases, each in PLN so only the day is at stake."""

    def _tax_point(self, *, service_end: str, paid_on: str) -> datetime.date:
        return self._added(currency="PLN", service_end=service_end, paid_on=paid_on).tax_point

    def test_a_subscription_charged_at_the_start_of_its_period(self) -> None:
        assert self._tax_point(service_end="2026-12-31", paid_on="2026-12-01") == datetime.date(2026, 12, 1)

    def test_a_subscription_paid_after_its_period(self) -> None:
        assert self._tax_point(service_end="2026-11-30", paid_on="2026-12-10") == datetime.date(2026, 11, 30)

    def test_an_annual_subscription_paid_in_advance(self) -> None:
        assert self._tax_point(service_end="2027-11-13", paid_on="2026-11-14") == datetime.date(2026, 11, 14)

    def test_usage_not_paid_yet(self) -> None:
        assert self._tax_point(service_end="2026-11-30", paid_on="") == datetime.date(2026, 11, 30)

    def test_a_one_off_paid_before_its_delivery(self) -> None:
        assert self._tax_point(service_end="2026-12-03", paid_on="2026-11-28") == datetime.date(2026, 11, 28)

    def test_a_period_off_the_calendar_ends_on_its_own_day(self) -> None:
        assert self._tax_point(service_end="2026-11-13", paid_on="2026-11-14") == datetime.date(2026, 11, 13)

    def test_one_paid_and_supplied_in_different_years_is_in_the_year_of_its_tax_point_alone(self) -> None:
        with today_is(datetime.date(2027, 1, 12)):
            ahead = self._added(currency="PLN", service_end="2027-01-31", paid_on="2026-12-30")
            after = self._added(currency="PLN", service_end="2026-12-31", paid_on="2027-01-04", invoice_number="R-101")

        assert purchases.in_year(self.seller, 2026) == [ahead, after]
        assert purchases.in_year(self.seller, 2027) == []


class PaymentDateMissingTests(PurchaseTestCase):
    """A purchase whose payment date may move its tax point, and the list of them."""

    MARK = "Payment date missing"
    AHEAD: ClassVar = {"currency": "PLN", "invoice_date": "2026-12-15", "service_end": "2027-01-14", "paid_on": ""}

    def _missing(self) -> list[Purchase]:
        return purchases.missing_payment_date(self.seller)

    def _pages(self, purchase: Purchase) -> list[str]:
        """The purchase's tab and its form."""
        tab = reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": purchase.tax_point.year})
        form = reverse("purchase_edit", kwargs={"pk": purchase.pk})

        return [self.client.get(page).content.decode() for page in (tab, form)]

    def test_one_invoiced_before_its_period_ends_is_saved_and_says_so(self) -> None:
        purchase = self._added(**self.AHEAD)

        assert purchase.payment_date_missing
        assert self._missing() == [purchase]
        assert all(self.MARK in page for page in self._pages(purchase))

    def test_the_payment_date_settles_it(self) -> None:
        """Paid ahead, it moves to the month it was paid in, of the year before."""
        purchase = self._added(**self.AHEAD)

        self._edit(purchase, paid_on="2026-12-15")

        purchase.refresh_from_db()
        assert purchase.tax_point == datetime.date(2026, 12, 15)
        assert self._missing() == []
        assert not any(self.MARK in page for page in self._pages(purchase))

    def test_a_refused_edit_goes_by_the_date_sent(self) -> None:
        """The form then holds the date as it was sent, not as it is stored."""
        purchase = self._added(**self.AHEAD)

        for paid_on, says in (("2026-12-15", False), ("", True)):
            with self.subTest(paid_on):
                page = self._edit(purchase, paid_on=paid_on, supplier_name="").content.decode()

                assert "Enter the supplier&#x27;s name." in page
                assert (self.MARK in page) is says

    def test_one_invoiced_on_or_after_the_periods_last_day_never_asks(self) -> None:
        for invoice_date in ("2026-11-30", "2026-12-02"):
            with self.subTest(invoice_date):
                purchase = self._added(currency="PLN", invoice_date=invoice_date, paid_on="")

                assert not purchase.payment_date_missing
                assert not any(self.MARK in page for page in self._pages(purchase))

        assert self._missing() == []


class SameInvoiceTests(PurchaseTestCase):
    """The warning where a purchase's invoice is on another one too. Both are kept."""

    def setUp(self) -> None:
        super().setUp()
        self.first = self._added(currency="PLN")

    def _warned(self, **overrides: object) -> list[str]:
        """What adding a purchase in PLN says, once it is added."""
        before = Purchase.objects.count()
        response = self._add(currency="PLN", **overrides)
        assert response.status_code == 302
        assert Purchase.objects.count() == before + 1

        return said(response)

    def test_the_same_supplier_and_number(self) -> None:
        assert self._warned(service_end="2026-10-31") == [
            "Invoice R-100 from Hosting GmbH is already taxed on 30 November 2026. If this is a duplicate, delete it."
        ]
        assert self._warned() == [
            (
                "Invoice R-100 from Hosting GmbH is already taxed on 31 October 2026 and 30 November 2026. "
                "If this is a duplicate, delete it."
            )
        ]

    def test_the_supplier_is_known_by_its_name_or_its_vat_number(self) -> None:
        """Typed in other capitals, or under another name with the same number, or from its other country."""
        for changed in (
            {"supplier_name": "HOSTING GMBH", "invoice_number": "r-100"},
            {"supplier_name": "Hosting"},
            {"supplier_country": "US", "supplier_vat_number": ""},
        ):
            with self.subTest(changed):
                assert len(self._warned(**changed)) == 1

    def test_another_invoice_or_supplier(self) -> None:
        for changed in (
            {"invoice_number": "R-101"},
            {"supplier_name": "Cloud Inc.", "supplier_country": "US", "supplier_vat_number": ""},
            {"supplier_name": "Servers GmbH", "supplier_vat_number": "DE 811 111 112"},
        ):
            with self.subTest(changed):
                assert self._warned(**changed) == []

    def test_other_capitals_outside_ascii(self) -> None:
        abroad = {"supplier_country": "US", "supplier_vat_number": ""}
        self._added(currency="PLN", supplier_name="Éxample Inc.", invoice_number="Ä-1", **abroad)

        assert len(self._warned(supplier_name="éxample inc.", invoice_number="ä-1", **abroad)) == 1

    def test_a_change_warns_only_of_one_it_did_not_share_its_invoice_with(self) -> None:
        second = self._added(currency="PLN", service_end="2026-10-31")
        assert said(self._edit(second, description="Second period")) == []

        other = self._added(currency="PLN", invoice_number="R-101")
        assert len(said(self._edit(other, invoice_number="R-100"))) == 1

    def test_changing_the_only_one_says_nothing(self) -> None:
        assert said(self._edit(self.first, description="Server")) == []

    def test_another_sellers_purchases_are_not_looked_at(self) -> None:
        another = Seller.objects.create(user=self.user, name="Another", country="PL")
        Purchase.objects.update(seller=another)

        assert self._warned() == []


class RefusalTests(PurchaseTestCase):
    """What a purchase's form refuses, under the field at fault, storing nothing."""

    def test_the_fields_required(self) -> None:
        errors = self._refused(**dict.fromkeys(FORM, ""))

        assert errors == {
            "supplier_name": "Enter the supplier's name.",
            "supplier_country": "Choose a country.",
            "invoice_number": "Enter the invoice number.",
            "amount": "Enter the amount.",
            "currency": "Choose a currency.",
            "invoice_date": "Enter the invoice date.",
            "service_end": "Enter the date.",
            "deduct": "Choose whether to deduct the VAT.",
        }
        assert list(errors) == [field for field in purchases.FORM_ORDER if field in errors]

    def test_an_eu_supplier_without_a_vat_number(self) -> None:
        assert self._refused(supplier_vat_number="") == {"supplier_vat_number": "Enter the supplier's VAT number."}

    def test_a_vat_number_not_built_as_its_countrys(self) -> None:
        assert self._refused(supplier_vat_number="DE12") == {
            "supplier_vat_number": "Enter a valid VAT number: 9 digits."
        }

    def test_another_states_number_for_a_dutch_supplier(self) -> None:
        errors = self._refused(supplier_country="NL", supplier_vat_number="BE0123456789")

        assert errors == {"supplier_vat_number": "Enter a Dutch VAT number, or change the supplier's country."}

    def test_a_negative_amount(self) -> None:
        assert self._refused(amount="-5") == {"amount": "Credit notes aren't covered."}

    def test_a_day_to_come(self) -> None:
        errors = self._refused(invoice_date="2026-12-17", received_on="2026-12-18", paid_on="2026-12-17")

        assert errors == dict.fromkeys(("invoice_date", "received_on", "paid_on"), "Enter today or earlier.")

    def test_an_invoice_received_before_its_date(self) -> None:
        assert self._refused(received_on="2026-12-01") == {"received_on": "Enter the invoice date or later."}

    def test_text_longer_than_the_return_takes(self) -> None:
        assert self._refused(supplier_name="x" * 257) == {"supplier_name": "Enter at most 256 characters."}

    def test_a_tax_point_before_the_registration(self) -> None:
        """Under the date the tax point comes from: the period's end, or an earlier payment."""
        message = "You weren't an active VAT payer before 1 October 2026."

        assert self._refused(service_end="2026-09-30") == {"service_end": message}
        assert self._refused(paid_on="2026-09-30") == {"paid_on": message}

    def test_a_tax_point_on_the_day_of_the_registration(self) -> None:
        assert self._added(currency="PLN", service_end="2026-10-01").tax_point == REGISTERED

    def test_a_tax_point_before_the_first_month(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 11, 1))

        assert self._refused(service_end="2026-10-31") == {
            "service_end": "Purchases before 1 November 2026 aren't kept here."
        }

    def test_a_tax_point_before_the_form_produced_here(self) -> None:
        """The JPK_V7M(3) starts in February 2026, whenever the seller registered."""
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(2025, 3, 1))

        assert self._refused(service_end="2026-01-31") == {
            "service_end": "Purchases before 1 February 2026 aren't kept here."
        }

    def test_a_refused_form_keeps_what_was_typed(self) -> None:
        response = self._add(amount="-5", description="Two servers", deduct="no")

        self.assertContains(response, 'value="Two servers"')
        self.assertContains(
            response, '<button type="button" data-value="no" aria-current="true">No</button>', html=True
        )


class PolishTestCase(PurchaseTestCase):
    """The same taxpayer, whose purchases are from a supplier in Poland unless said otherwise."""

    def _add(self, **overrides: object):  # noqa: ANN202
        return super()._add(**{**POLISH, **overrides})


class PolishSavingTests(PolishTestCase):
    """What the form stores of an invoice from Poland, and what it leaves out of one from abroad."""

    def test_an_invoice_in_pln(self) -> None:
        purchase = self._added()

        assert purchase.domestic
        assert purchase.supplier_vat_number == "1234563218"
        assert (purchase.net, purchase.vat_charged) == (D("100.00"), D("23.00"))
        assert (purchase.amount_pln, purchase.net_pln, purchase.vat_charged_pln) == (D("123.00"), D("100.00"), D("23"))
        assert (purchase.car, purchase.fixed_asset, purchase.deducted_in) == (False, False, None)
        # The supplier charges the VAT, so none is due from the buyer.
        assert purchase.vat is None

    def test_an_invoice_in_another_currency(self) -> None:
        """The VAT in PLN as the invoice states it. The rate is of the working day before the invoice,
        issued before the service was done."""
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000")

        purchase = self._added(currency="EUR", vat_charged_pln="98.90", service_end="2026-11-30")

        assert purchase.rate_date == datetime.date(2026, 11, 19)
        assert (purchase.amount_pln, purchase.net_pln) == (D("528.90"), D("430.00"))
        assert purchase.vat_charged_pln == D("98.90")

    def test_a_net_changed_converts_again(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000")
        purchase = self._added(currency="EUR", vat_charged_pln="98.90", amount="150")

        self._edit(purchase, net="110.00")
        purchase.refresh_from_db()

        assert purchase.net_pln == D("473.00")

    def test_a_hidden_character_is_left_out(self) -> None:
        """One comes in with text pasted from a PDF, and no JPK_V7M can state it."""
        purchase = self._added(supplier_name="Sklep\x02 Sp. \x03 z\x0bo.o.", invoice_number="FV\x00/1")

        assert (purchase.supplier_name, purchase.invoice_number) == ("Sklep Sp. z o.o.", "FV/1")
        assert self._add(supplier_name="\x02").context["errors"]["supplier_name"] == "Enter the supplier's name."

    def test_a_filed_month_changed_by_one_added_or_deleted_is_named(self) -> None:
        said = "It now needs a correction."
        tab = reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026})
        self._file(11)

        self._added(deducted_in="2026-12")
        self.assertNotContains(self.client.get(tab), said)
        purchase = self._added(invoice_number="FV/2", net="-100", vat_charged="-23", amount="-123")
        self.assertContains(self.client.get(tab), said)
        self.client.post(reverse("purchase_delete", kwargs={"pk": purchase.pk}))
        self.assertContains(self.client.get(tab), said)

    def test_a_line_without_vat_is_in_the_total_alone(self) -> None:
        assert self._added(amount="150.00").amount == D("150.00")

    def test_one_from_abroad_ignores_what_only_a_polish_one_has(self) -> None:
        purchase = self._added(
            **{**FORM, "currency": "PLN"},
            net="100",
            vat_charged="junk",
            vat_charged_pln="23",
            ksef_number="junk",
            fixed_asset="1",
            deducted_in="junk",
        )

        assert (purchase.net, purchase.vat_charged, purchase.net_pln, purchase.vat_charged_pln) == (None,) * 4
        assert (purchase.ksef_number, purchase.fixed_asset, purchase.deducted_in) == ("", False, None)
        assert purchase.vat == D("23.02")

    def test_a_polish_one_changed_to_one_from_abroad_loses_them(self) -> None:
        purchase = self._added(fixed_asset="1", deducted_in="2026-12")

        response = self._edit(purchase, supplier_country="DE", supplier_vat_number="811111111")
        purchase.refresh_from_db()

        assert response.status_code == 302
        assert (purchase.net, purchase.net_pln, purchase.fixed_asset, purchase.deducted_in) == (None, None, False, None)
        assert purchase.vat_month == datetime.date(2026, 11, 1)

    def test_the_choices_of_a_deduction_go_with_it(self) -> None:
        purchase = self._added(deduct="no", fixed_asset="1", deducted_in="2026-12")

        assert (purchase.car, purchase.fixed_asset, purchase.deducted_in) == (False, False, None)

    def test_the_form_sends_back_what_is_stored(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000")
        purchase = self._added(
            currency="EUR",
            vat_charged_pln="98.90",
            ksef_number=KSEF_NUMBER,
            deduct="half",
            fixed_asset="1",
            deducted_in="2027-01",
        )
        stored = Purchase.objects.filter(pk=purchase.pk).values().get()

        assert self._edit(purchase).status_code == 302
        assert Purchase.objects.filter(pk=purchase.pk).values().get() == stored


class KsefNumberTests(PolishTestCase):
    """The KSeF number of an invoice from Poland, which says when it was received."""

    def test_its_day_is_the_day_received(self) -> None:
        """Whatever day was typed, and with the hyphen JPK_EWP's files have."""
        purchase = self._added(ksef_number="1234563218-20261202-0100a0-c0ffee-12", received_on="2026-12-10")

        assert purchase.ksef_number == "1234563218-20261202-0100A0C0FFEE-12"
        assert purchase.received == datetime.date(2026, 12, 2)
        assert purchase.vat_month == datetime.date(2026, 12, 1)

    def test_what_is_no_ksef_number(self) -> None:
        for number in ("123", "1234563218-20260230-0100A0C0FFEE-12", "1234563218-20261224-0100A0C0FFEE-12"):
            with self.subTest(number):
                assert self._refused(ksef_number=number) == {"ksef_number": "Enter a valid KSeF number."}

    def test_a_number_from_before_the_invoice(self) -> None:
        assert self._refused(ksef_number="1234563218-20261119-0100A0C0FFEE-12") == {
            "ksef_number": "This number is from 19 November 2026. Check it and the invoice date."
        }

    def test_the_same_number_twice(self) -> None:
        """Refused for one seller, and for no other."""
        purchase = self._added(ksef_number=KSEF_NUMBER)

        response = self._add(ksef_number=KSEF_NUMBER)

        assert response.context["errors"] == {"ksef_number": "You already have a purchase with this KSeF number."}
        assert self._edit(purchase, description="Another phone").status_code == 302

        other = Seller.objects.create(user=self.user, name="Other", country="PL")
        assert not purchases.submitted(other, {**purchases.stored_form(purchase)})[1]


class PolishPageTests(PolishTestCase):
    """The form of an invoice from Poland, and its row on the Purchases tab."""

    def test_a_refused_form_keeps_a_tick_taken_off(self) -> None:
        purchase = self._added(fixed_asset="1")
        ticked = 'name="fixed_asset" value="1" checked'
        self.assertContains(self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk})), ticked)

        page = self._edit(purchase, fixed_asset="", net="").content.decode()

        assert "Enter the net amount." in page
        assert ticked not in page

    def test_the_tab_lists_it_with_the_net_and_the_vat_charged(self) -> None:
        self._added(deduct="half", received_on="2026-12-03")

        page = self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))

        assert [each["month"] for each in page.context["months"]] == [datetime.date(2026, 12, 1)]
        for amount in ("100.00", "23.00"):
            self.assertContains(page, f'<td class="py-2.5 px-5 text-right money">{amount}</td>', html=True)
        self.assertContains(page, '<td class="py-2.5 px-5">Half</td>', html=True)


class PolishRefusalTests(PolishTestCase):
    """What the form refuses of an invoice from Poland, storing nothing."""

    def test_the_fields_required(self) -> None:
        errors = self._refused(supplier_vat_number="", net="", vat_charged="", amount="")

        assert errors == {
            "supplier_vat_number": "Enter the supplier's NIP.",
            "amount": "Enter the amount.",
            "net": "Enter the net amount.",
            "vat_charged": "Enter the VAT.",
        }

    def test_a_nip_with_a_typo(self) -> None:
        assert self._refused(supplier_vat_number="1234563217") == {"supplier_vat_number": "Check the NIP for a typo."}

    def test_an_invoice_without_vat(self) -> None:
        assert self._refused(vat_charged="0", amount="100") == {"vat_charged": "Enter an amount other than 0."}

    def test_the_vat_in_pln_of_another_currency(self) -> None:
        assert self._refused(currency="EUR") == {"vat_charged_pln": "Enter the VAT in PLN."}
        assert self._refused(currency="EUR", vat_charged_pln="-98.90") == {
            "vat_charged_pln": "Enter it with the same sign as the VAT."
        }

    def test_amounts_that_are_not_of_one_invoice(self) -> None:
        """A total below the two, the net and the VAT the wrong way round, and a minus left out."""
        together = "The net and the VAT come to {}. Check the three amounts."

        assert self._refused(amount="100") == {"amount": together.format("123.00")}
        assert self._refused(net="23", vat_charged="100") == {"vat_charged": "Enter at most 23% of the net."}
        assert self._refused(amount="-123", net="-100") == {"amount": together.format("-77.00")}
        # A line moved from exempt to 23% looks as an advance's VAT stated again does. No tick saves it.
        assert self._refused(amount="0", amounts_confirmed="1") == {"amount": together.format("123.00")}

    def test_the_vat_in_pln_far_from_nbps_rate_is_confirmed(self) -> None:
        """10% and 1 PLN either way is as another day's rate, or another bank's, makes it."""
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000")
        euro = {"currency": "EUR", "vat_charged_pln": "99999"}
        asked = {"amounts_confirmed": "At NBP's rate, the VAT is about PLN 98.90. Check the amounts, or confirm them."}

        assert self._refused(**euro) == asked
        assert self._refused(currency="EUR", vat_charged_pln="23") == asked
        for in_pln in ("88.02", "109.78"):
            assert self._added(currency="EUR", vat_charged_pln=in_pln, invoice_number=in_pln).vat_charged_pln == D(
                in_pln
            )

        confirmed = self._added(**euro, amounts_confirmed="1")
        assert confirmed.vat_charged_pln == D("99999")
        # Not asked again where only another field changes.
        assert self._edit(confirmed, paid_on="2026-11-21").status_code == 302
        assert self._edit(confirmed, vat_charged_pln="9999").context["errors"] == asked

    def test_without_a_rate_the_vat_in_pln_is_not_checked(self) -> None:
        """NBP is asked before the write lock is taken, and an outage keeps no purchase from being saved."""
        self.publisher.unreachable(NBP_API)

        assert self._added(currency="EUR", vat_charged_pln="99999").vat_charged_pln == D("99999")

    def test_nbp_is_asked_outside_the_transaction(self) -> None:
        asked_in = []
        outside = len(connection.savepoint_ids)

        def converted(*_: object, **__: object) -> None:
            asked_in.append(len(connection.savepoint_ids))

        with patch("wad.purchases.converted", side_effect=converted):
            purchase = self._added(currency="EUR", vat_charged_pln="98.90")
            self._edit(purchase, vat_charged_pln="98.91")
            # The amounts are not checked again where none changes.
            purchase.refresh_from_db()
            self._edit(purchase, description="Phone")

        # Asked for the check of the first two, and converted after each is saved.
        assert asked_in == [outside] * 5

    def test_a_tax_point_before_the_registration(self) -> None:
        """Whenever the invoice was received: it was not bought by an active VAT payer."""
        errors = self._refused(service_end="2026-09-30", invoice_date="2026-10-02")

        assert errors == {"service_end": "You weren't an active VAT payer before 1 October 2026."}


class PolishMonthTests(PolishTestCase):
    """The month an invoice from Poland is deducted in (art. 86 ust. 10 to 11 and 19a of the VAT act)."""

    NOVEMBER, DECEMBER, JANUARY = (datetime.date(2026, 11, 1), datetime.date(2026, 12, 1), datetime.date(2027, 1, 1))

    def test_the_later_of_the_tax_point_and_the_receipt(self) -> None:
        cases = {
            "both in November": ({}, self.NOVEMBER),
            "received the month after": ({"received_on": "2026-12-03"}, self.DECEMBER),
            "issued the month after": ({"invoice_date": "2026-12-03"}, self.DECEMBER),
            "supplied the month after": ({"service_end": "2026-12-10"}, self.DECEMBER),
            "paid ahead of its supply": ({"service_end": "2026-12-10", "paid_on": "2026-11-21"}, self.NOVEMBER),
            "paid before it was received": (
                {"service_end": "2027-06-30", "paid_on": "2026-11-21", "received_on": "2026-12-03"},
                self.DECEMBER,
            ),
        }
        for name, (fields, month) in cases.items():
            with self.subTest(name):
                assert self._added(**fields).vat_month == month

    def test_one_received_the_year_after_is_in_that_year(self) -> None:
        with today_is(datetime.date(2027, 1, 12)):
            purchase = self._added(service_end="2026-12-20", invoice_date="2026-12-20", received_on="2027-01-04")

        assert purchases.in_year(self.seller, 2026) == []
        assert purchases.in_year(self.seller, 2027) == [purchase]

    def test_one_of_the_three_months_after(self) -> None:
        assert self._added(deducted_in="2027-02").vat_month == datetime.date(2027, 2, 1)
        assert purchases.in_year(self.seller, 2026) == []

    def test_any_other_month_is_refused(self) -> None:
        for month in ("2026-10", "2027-03"):
            with self.subTest(month):
                assert self._refused(deducted_in=month) == {
                    "deducted_in": "Choose November 2026 or one of the three months after it."
                }
        assert self._refused(deducted_in="soon") == {"deducted_in": "Choose a month."}

    def test_a_filed_month_asks_which(self) -> None:
        self._file(11)
        asks = {
            "deducted_in": "JPK_V7M for November 2026 is filed. Choose December 2026, or November 2026 to correct it."
        }

        assert self._refused() == asks
        assert self._added(deducted_in="2026-12").vat_month == self.DECEMBER
        assert self._added(deducted_in="2026-11").vat_month == self.NOVEMBER

    def test_the_first_month_not_filed_is_suggested(self) -> None:
        self._file(11, 12)
        assert "Choose January 2027, or November 2026 to correct it." in self._refused()["deducted_in"]

        self._file(1, 2, year=2027)
        assert self._added().vat_month == self.NOVEMBER

    def test_one_deducted_before_its_month_was_filed_is_not_asked_of(self) -> None:
        purchase = self._added()
        self._file(11)

        assert self._edit(purchase, description="Another phone").status_code == 302

    def test_one_not_deducted_is_not_asked_of(self) -> None:
        self._file(11)

        assert self._added(deduct="no").vat_month == self.NOVEMBER

    def test_a_month_before_the_first_kept_here(self) -> None:
        """One supplied before it and received in it is in it."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=self.DECEMBER)

        assert self._refused() == {
            "deducted_in": (
                "Choose a month from December 2026 to February 2027, or deduct the VAT in a JPK_V7M filed elsewhere."
            )
        }
        assert self._refused(deducted_in="2027-03") == self._refused()
        assert self._added(received_on="2026-12-03").vat_month == self.DECEMBER
        assert self._added(deducted_in="2026-12").vat_month == self.DECEMBER

    def test_a_filed_first_month_is_passed_over(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(first_month=self.DECEMBER)
        self._file(12)
        assert self._refused()["deducted_in"].startswith("Choose a month from January 2027 to February 2027, or deduct")

        self._file(1, year=2027)
        assert self._refused()["deducted_in"].startswith("Choose February 2027, or deduct")

    def test_a_month_chosen_before_the_first_kept_here_and_the_usual_one(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(first_month=self.DECEMBER)

        assert self._refused(received_on="2026-12-03", deducted_in="2026-11") == {
            "deducted_in": "Choose December 2026 or one of the three months after it."
        }

    def test_one_whose_months_are_all_before_the_first_kept_here(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2027, 3, 1))

        for month in ("", "2027-02"):
            with self.subTest(month):
                assert self._refused(deducted_in=month) == {
                    "deducted_in": "Its VAT belongs in a JPK_V7M from before March 2027, filed elsewhere."
                }

    def test_a_first_month_after_a_purchases_is_refused(self) -> None:
        self._added(received_on="2026-12-03")

        def stranding(first_month: datetime.date) -> dict[str, str]:
            return purchases.stranding(self.seller, registered=REGISTERED, first_month=first_month)

        assert stranding(self.DECEMBER) == {}
        assert stranding(self.JANUARY) == {"first_month_month": "You have a purchase taxed on 20 November 2026."}

    def test_the_payment_date_is_missing_only_where_it_decides_the_month(self) -> None:
        """A subscription for a year, but not a service that ends in the month its invoice came in."""
        year_ahead = {"service_end": "2027-11-19"}
        cases = {
            "a year ahead": (year_ahead, True),
            "a year ahead, paid": ({**year_ahead, "paid_on": "2026-11-21"}, False),
            "a year ahead, not deducted": ({**year_ahead, "deduct": "no"}, False),
            "to the end of the month": ({"service_end": "2026-11-30"}, False),
            "to the end of the month it was received in": (
                {"service_end": "2026-12-31", "received_on": "2026-12-03"},
                False,
            ),
        }
        for name, (fields, missing) in cases.items():
            with self.subTest(name):
                assert self._added(**fields).payment_date_missing is missing


class PolishCorrectionTests(PolishTestCase):
    """A supplier's correction, a purchase of its own."""

    LOWER: ClassVar = {"invoice_number": "KOR/1", "amount": "-12.30", "net": "-10.00", "vat_charged": "-2.30"}

    def test_one_that_lowers_the_vat_is_in_the_month_it_was_received(self) -> None:
        """Even where the service it bills ends later."""
        correction = self._added(**self.LOWER, service_end="2027-11-19", received_on="2026-12-03")

        assert correction.lowers_vat
        assert correction.vat_month == datetime.date(2026, 12, 1)
        assert not correction.payment_date_missing

    def test_in_a_filed_month_it_corrects_that_month(self) -> None:
        self._file(11)

        assert self._added(**self.LOWER).vat_month == datetime.date(2026, 11, 1)

    def test_it_goes_with_an_invoice_deducted_later(self) -> None:
        """Only in the month the supplier's invoice is in."""
        asks = {"deducted_in": "Choose November 2026, or the later month you deduct the invoice it corrects in."}
        assert self._refused(**self.LOWER, deducted_in="2026-12") == asks

        self._added(deducted_in="2026-12")

        assert self._added(**self.LOWER, deducted_in="2026-12").vat_month == datetime.date(2026, 12, 1)
        assert self._add(**self.LOWER, deducted_in="2027-01").context["errors"] == asks

    def test_one_received_before_the_first_month_kept_here(self) -> None:
        """Which invoice it corrects isn't known, so no month is named for it."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 12, 1))

        for month in ("", "2026-12"):
            with self.subTest(month):
                assert self._refused(**self.LOWER, deducted_in=month) == {
                    "deducted_in": (
                        "If the invoice it corrects is in Purchases, deducted in December 2026 or later, choose that "
                        "month. If not, take the VAT off in a JPK_V7M filed elsewhere."
                    )
                }
        assert self._refused(**self.LOWER, received_on="2026-12-03", deducted_in="2026-11") == {
            "deducted_in": "Choose December 2026, or the later month you deduct the invoice it corrects in."
        }

    def test_one_entered_without_its_minus_is_not_the_invoice_it_corrects(self) -> None:
        """Edited, it is not taken off in the month it was itself deducted in."""
        entered = self._added(deducted_in="2026-12")

        errors = self._edit(entered, **self.LOWER).context["errors"]

        assert errors == {
            "deducted_in": "Choose November 2026, or the later month you deduct the invoice it corrects in."
        }

    def test_one_that_raises_the_vat_goes_as_an_invoice_does(self) -> None:
        raised = self._added(received_on="2026-12-03", deducted_in="2027-03")

        assert raised.vat_month == datetime.date(2027, 3, 1)

    def test_one_of_the_rate_alone(self) -> None:
        """The net moves into the VAT, or the other way, and the total stays."""
        up = self._added(amount="0", net="-13.89", vat_charged="13.89")
        down = self._added(amount="0", net="13.89", vat_charged="-13.89")

        assert (up.lowers_vat, down.lowers_vat) == (False, True)

    def test_one_whose_exempt_line_rises_is_confirmed(self) -> None:
        """The taxed line falls by 100 and the exempt one rises by 50, or by more than the taxed one falls."""
        sent = {"amount": "-73", "net": "-100", "vat_charged": "-23"}
        asked = {"amounts_confirmed": "The net and the VAT come to -123.00. Check the amounts, or confirm them."}

        assert self._refused(**sent) == asked
        assert self._refused(**sent | {"amount": "27"}) == asked

        corrected = self._added(**sent, amounts_confirmed="1")
        assert (corrected.amount, corrected.vat_charged) == (D("-73"), D("-23"))
        assert self._edit(corrected, description="Phone").status_code == 302

    def test_both_reasons_to_confirm_are_given_at_once(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 11, 19), "4.3000")

        response = self._add(
            amount="-73", net="-100", vat_charged="-23", currency="EUR", vat_charged_pln="-9.89", deduct="yes"
        )

        assert response.context["errors"] == {
            "amounts_confirmed": "The net and the VAT come to -123.00. At NBP's rate, the VAT is about PLN -98.90. "
            "Check the amounts, or confirm them."
        }
        self.assertContains(response, "The amounts are as on the invoice")
        self.assertNotContains(self.client.get(response.request["PATH_INFO"]), "The amounts are as on the invoice")

    def test_one_from_abroad_stays_refused(self) -> None:
        errors = self._refused(**{**FORM, "amount": "-5"})

        assert errors == {"amount": "Credit notes aren't covered."}


class DeductionTests(PolishTestCase):
    """How much of a purchase its month deducts."""

    def _deduction(self, **fields: object) -> tuple[decimal.Decimal, decimal.Decimal] | None:
        return purchases.deduction(self._added(**fields))

    def test_the_choices(self) -> None:
        assert self._deduction() == (D("100.00"), D("23.00"))
        assert self._deduction(deduct="no") is None
        assert self._deduction(net="100.01", vat_charged="23.01", deduct="half", amount="123.02") == (
            D("50.01"),
            D("11.51"),
        )

    def test_a_correction_takes_off_the_same_half(self) -> None:
        lowered = self._deduction(net="-100.01", vat_charged="-23.01", deduct="half", amount="-123.02")

        assert lowered == (D("-50.01"), D("-11.51"))

    def test_one_not_answered(self) -> None:
        purchase = self._added()
        purchase.deduct = None

        assert purchases.deduction(purchase) is None

    def test_a_car_from_abroad_is_deducted_by_half(self) -> None:
        """Its VAT is due whole."""
        purchase = self._added(**{**FORM, "currency": "PLN", "deduct": "half"})

        assert purchase.vat == D("23.02")
        assert purchases.deduction(purchase) == (D("50.05"), D("11.51"))


class RateNotPublishedTests(PurchaseTestCase):
    """A purchase NBP has no rate for yet is kept without a PLN amount, and given it once there is one."""

    def test_a_tax_point_to_come(self) -> None:
        purchase = self._added(service_end="2026-12-31", paid_on="")
        page = self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))

        assert purchase.amount_pln is None
        self.assertContains(page, "No PLN amount yet:")
        self.assertContains(page, "converted on 31 December 2026.")

        self.publisher.add_rate("EUR", datetime.date(2026, 12, 30), "4.1000")
        with today_is(datetime.date(2027, 1, 2)):
            page = self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))
        purchase.refresh_from_db()

        self.assertNotContains(page, "No PLN amount yet:")
        assert purchase.amount_pln == decimal.Decimal("410.41")

    def test_nbp_without_a_rate(self) -> None:
        with self.assertLogs("wad.invoicing", level="WARNING"):
            purchase = self._added(currency="USD")
        with self.assertLogs("wad.purchases", level="WARNING"):
            page = self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))

        assert purchase.amount_pln is None
        self.assertContains(page, "could not be fetched. Reload to try again.")

    def _waiting(self, *currencies: str) -> list[Purchase]:
        """A purchase in each currency without a PLN amount, in the order the Purchases tab converts them."""
        return [
            Purchase.objects.create(
                seller=self.seller,
                supplier_name=f"Supplier {number}",
                supplier_country="US",
                invoice_number="1",
                invoice_date=datetime.date(2026, 11, 30),
                service_end=datetime.date(2026, 11, 30),
                amount=100,
                currency=currency,
                deduct=True,
            )
            for number, currency in enumerate(currencies)
        ]

    def _opened(self) -> list[str]:
        """Open the Purchases tab, and answer with the currency of each request NBP got."""
        before = len(self.publisher.requests)
        self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))

        return [request.url.path.split("/")[5].upper() for request in self.publisher.requests[before:]]

    def test_a_currency_without_a_rate_is_asked_about_once_and_holds_up_no_other(self) -> None:
        waiting = self._waiting("USD", "USD", "EUR")

        with self.assertLogs("wad.purchases", level="WARNING") as logs:
            asked = self._opened()
        for purchase in waiting:
            purchase.refresh_from_db()

        assert [purchase.amount_pln for purchase in waiting] == [None, None, decimal.Decimal("420.00")]
        assert asked.count("USD") == nbp.MAX_LOOKBACK_DAYS
        assert [record.getMessage() for record in logs.records] == ["No NBP rate for USD before 2026-11-30"]

    def test_an_outage_is_waited_for_once(self) -> None:
        self._waiting("USD", "EUR")
        self.publisher.unreachable(NBP_API)

        with self.assertLogs("wad.purchases", level="WARNING") as logs:
            asked = self._opened()

        assert asked == ["USD"]
        assert [record.getMessage() for record in logs.records] == [
            "NBP could not be asked for the USD rate before 2026-11-30"
        ]

    def test_a_figure_worked_out_from_an_amount_changed_meanwhile_is_not_kept(self) -> None:
        purchase = self._added(service_end="2026-12-31", paid_on="")
        Purchase.objects.filter(pk=purchase.pk).update(amount=decimal.Decimal(7))
        purchase.service_end = datetime.date(2026, 11, 30)

        purchases.record_pln(purchase)
        purchase.refresh_from_db()

        assert purchase.amount_pln is None


class PdfTests(PurchaseTestCase):
    """The PDF kept with a purchase: taken, refused, downloaded, replaced and removed."""

    def _with_pdf(self) -> Purchase:
        return self._added(file=SimpleUploadedFile("R-100.pdf", PDF, content_type="application/pdf"))

    def test_it_is_kept_and_downloaded_as_it_was(self) -> None:
        purchase = self._with_pdf()
        response = self.client.get(reverse("purchase_pdf", kwargs={"pk": purchase.pk}))

        assert response.content == PDF
        assert response["Content-Type"] == "application/pdf"
        assert response["Content-Disposition"] == 'attachment; filename="R-100.pdf"'

    def test_a_purchase_without_one_has_none_to_download(self) -> None:
        purchase = self._added()

        assert self.client.get(reverse("purchase_pdf", kwargs={"pk": purchase.pk})).status_code == 404

    def test_a_file_that_is_no_pdf_is_refused(self) -> None:
        errors = self._refused(file=SimpleUploadedFile("R-100.pdf", b"PK\x03\x04", content_type="application/pdf"))

        assert errors == {"file": "Choose a PDF file."}

    def test_a_file_too_large_is_refused(self) -> None:
        content = PDF + b"x" * uploads.LARGEST

        assert self._refused(file=SimpleUploadedFile("R-100.pdf", content)) == {"file": "Choose a file under 5 MB."}

    def test_the_largest_file_is_taken(self) -> None:
        content = PDF + b"x" * (uploads.LARGEST - len(PDF))
        purchase = self._added(file=SimpleUploadedFile("R-100.pdf", content))

        assert bytes(purchase.file.content) == content

    def test_one_account_s_pdfs_are_limited_together(self) -> None:
        """The one a PDF replaces doesn't count, nor do another account's. Without a PDF the purchase is
        saved."""
        other = Purchase.objects.create(
            seller=Seller.objects.create(user=User.objects.create_user(username="other")),
            invoice_date=TODAY,
            service_end=TODAY,
            amount=1,
            deduct=True,
        )
        purchases.keep_pdf(other, "R-1.pdf", PDF)

        with patch.object(purchases, "KEPT_PDFS", len(PDF)):
            purchase = self._with_pdf()
            self._edit(purchase, file=SimpleUploadedFile("R-100-2.pdf", PDF))
            refused = self._add(file=SimpleUploadedFile("R-101.pdf", PDF))
            self._added(invoice_number="R-101")

        assert refused.context["errors"] == {"file": purchases.TOO_MANY_PDFS}
        assert set(PurchaseFile.objects.values_list("name", flat=True)) == {"R-1.pdf", "R-100-2.pdf"}

    def test_a_disk_filling_up_takes_no_more(self) -> None:
        """A purchase without one is saved."""
        with patch.object(disk, "room", return_value=disk.RESERVED + len(PDF) - 1):
            refused = self._add(file=SimpleUploadedFile("R-100.pdf", PDF))
            self._added()

        assert refused.context["errors"] == {"file": purchases.NO_ROOM}

        with patch.object(disk, "room", return_value=disk.RESERVED + len(PDF)):
            self._added(invoice_number="R-101", file=SimpleUploadedFile("R-101.pdf", PDF))

    def test_room_a_deleted_pdf_took_is_room_again(self) -> None:
        """The database's file doesn't shrink, and is filled again before it grows."""
        purchase = self._added()
        purchases.keep_pdf(purchase, "R-100.pdf", PDF + b"x" * 1024 * 1024)

        with patch.object(disk.shutil, "disk_usage", return_value=Mock(free=0)):
            full = disk.room()
            purchase.delete()

            assert disk.room() >= full + 1024 * 1024

    def test_a_form_refused_for_another_field_asks_for_it_again(self) -> None:
        errors = self._refused(amount="-5", file=SimpleUploadedFile("R-100.pdf", PDF))

        assert errors == {"amount": "Credit notes aren't covered.", "file": "Choose the PDF again."}

    def test_the_form_names_it_without_reading_its_content(self) -> None:
        purchase = self._with_pdf()

        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk}))

        self.assertContains(page, "R-100.pdf")
        assert not [query["sql"] for query in queries if '"wad_purchasefile"."content"' in query["sql"]]

    def test_another_replaces_it(self) -> None:
        purchase = self._with_pdf()
        self._edit(purchase, file=SimpleUploadedFile("R-100-2.pdf", PDF + b"2"), remove_file="1")

        kept = PurchaseFile.objects.get()
        assert (kept.name, bytes(kept.content)) == ("R-100-2.pdf", PDF + b"2")

    def test_it_stays_until_it_is_removed(self) -> None:
        purchase = self._with_pdf()

        self._edit(purchase, description="Servers")
        assert PurchaseFile.objects.exists()

        self._edit(purchase, remove_file="1")
        assert not PurchaseFile.objects.exists()


class PageTests(PurchaseTestCase):
    """The Purchases tab, who has it, and deleting a purchase from its form."""

    def _tab(self, year: int = 2026):  # noqa: ANN202
        return self.client.get(reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": year}))

    def test_purchases_are_listed_by_the_month_they_are_taxed_in(self) -> None:
        """Newest month first, whatever the invoice's date, and not in another year."""
        self._added(currency="PLN", invoice_number="NOV")
        self._added(currency="PLN", invoice_number="OCT", service_end="2026-10-31", paid_on="")
        self._added(currency="PLN", invoice_number="JAN", service_end="2027-01-31", paid_on="")

        months = self._tab().context["months"]
        listed = [(each["month"].month, [purchase.invoice_number for purchase in each["purchases"]]) for each in months]

        assert listed == [(11, ["NOV"]), (10, ["OCT"])]
        assert next(link.label for link in self._tab().context["year_links"]) == "2027"
        self.assertContains(self._tab(2027), "JAN")

    def test_a_year_without_any(self) -> None:
        self.assertContains(self._tab(), "No purchases in 2026.")

    def test_a_seller_not_registered_has_no_purchases(self) -> None:
        purchase = self._added()
        overview = reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026})
        self.assertContains(self.client.get(overview), "/purchases/")

        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=None)

        self.assertNotContains(self.client.get(overview), "/purchases/")
        assert self._tab().status_code == 404
        assert self.client.get(reverse("purchase_create", kwargs={"pk": self.seller.pk})).status_code == 404
        assert self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk})).status_code == 404

    def test_one_billed_in_pln_shows_its_vat(self) -> None:
        """Without the amount in PLN, which is the total itself."""
        purchase = self._added(currency="PLN", amount="100.00")

        page = self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk}))

        self.assertContains(
            page, '<p class="field-note figures">VAT <span class="money">PLN 23.00</span></p>', html=True
        )

    def test_a_refused_form_leaves_out_the_saved_pln_amounts(self) -> None:
        """They would stand under another total."""
        for currency in ("PLN", "EUR"):
            with self.subTest(currency):
                purchase = self._added(currency=currency)

                page = self._edit(purchase, currency=currency, amount="200.00", supplier_name="")

                self.assertContains(page, 'value="200.00"')
                self.assertNotContains(page, '<span class="money">PLN')

    def test_a_stored_purchase_opens_in_its_form(self) -> None:
        purchase = self._added(file=SimpleUploadedFile("R-100.pdf", PDF))
        page = self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk}))

        self.assertContains(page, 'value="811111111"')
        self.assertContains(page, "at NBP 4.2000 (27 Nov)")
        self.assertContains(page, "Remove PDF")
        self.assertContains(page, '<button type="button" data-value="yes" aria-current="true">Yes</button>', html=True)

    def test_deleting_one_takes_its_pdf(self) -> None:
        purchase = self._added(file=SimpleUploadedFile("R-100.pdf", PDF))

        response = self.client.post(reverse("purchase_delete", kwargs={"pk": purchase.pk}))

        self.assertRedirects(response, reverse("purchase_list", kwargs={"pk": self.seller.pk, "year": 2026}))
        assert not Purchase.objects.exists()
        assert not PurchaseFile.objects.exists()

    def test_deleting_the_account_takes_them(self) -> None:
        self._added(file=SimpleUploadedFile("R-100.pdf", PDF))

        accounts.delete_account(self.user)

        assert not PurchaseFile.objects.exists()


class StrandingTests(PurchaseTestCase):
    """A registration date or first month that would leave a purchase out is refused."""

    def test_joining_mid_year_refuses_a_first_month_after_a_purchase(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 11, 1))
        self._added()

        response = self.client.post(
            reverse("joining_first_month", kwargs={"pk": self.seller.pk}), {"first_month": "2026-12"}
        )

        assert response.context["errors"] == {"first_month": "You have a purchase taxed on 30 November 2026."}

    def test_a_purchase_holds_the_registration_and_first_month(self) -> None:
        assert purchases.stranding(self.seller, registered=None, first_month=None) == {}

        self._added()
        november = datetime.date(2026, 11, 1)
        december = datetime.date(2026, 12, 1)
        message = "You have a purchase taxed on 30 November 2026."

        assert purchases.stranding(self.seller, registered=november, first_month=november) == {}
        assert purchases.stranding(self.seller, registered=None, first_month=None) == {
            "vat_registered": "Choose Active VAT payer, or delete your purchases first."
        }
        assert purchases.stranding(self.seller, registered=december, first_month=None) == {
            "vat_registered_from": message
        }
        assert purchases.stranding(self.seller, registered=november, first_month=december) == {
            "first_month_month": message
        }
