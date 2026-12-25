"""From which day a month can be invoiced: its last working day, or its last day where VAT needs it.

December 2026 throughout: the 31st is a Thursday, and the 23rd the Wednesday before Christmas.
"""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import ewidencja
from wad.calendar_utils import is_weekend
from wad.drafting import can_invoice_month, early_refusal
from wad.invoicing import refresh_drafts
from wad.models import Invoice, InvoiceLine, LoggedHours, TimeOff
from wad.tests.clock import today_is
from wad.tests.factories import log_in, make_contract, seal_token
from wad.tests.pages import refused

if TYPE_CHECKING:
    from wad.models import Contract
    from wad.tests.http import Publisher


def december(day: int) -> datetime.date:
    return datetime.date(2026, 12, day)


def early(invoice: Invoice, day: int) -> str:
    """Why the draft cannot be issued on this day of December."""
    with today_is(december(day)):
        return early_refusal(invoice)


class InvoiceableMonthTests(TestCase):
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _contract(
        self,
        *,
        buyer_country: str = "CH",
        unit: str = "day",
        start_date: datetime.date = datetime.date(2026, 9, 1),
        end_date: datetime.date = datetime.date(2027, 3, 31),
    ) -> Contract:
        return make_contract(
            self.user,
            seller_country="PL",
            buyer_country=buyer_country,
            unit=unit,
            start_date=start_date,
            end_date=end_date,
            rate=425,
            currency="EUR",
        )

    def _book_off(self, contract: Contract, first: int, last: int, hours: int = 8) -> None:
        for day in range(first, last + 1):
            if not is_weekend(december(day)):
                TimeOff.objects.create(contract=contract, date=december(day), hours=hours)

    def _keep_taxes(self, contract: Contract, **fields: object) -> None:
        seller = contract.seller
        seller.taxes_enabled = True
        seller.business_started_on = datetime.date(2026, 9, 1)
        for name, value in fields.items():
            setattr(seller, name, value)
        seller.save()

    def _first_day(self, contract: Contract) -> datetime.date | None:
        """The first day of December on which December can be invoiced."""
        for day in range(1, 32):
            with today_is(december(day)):
                if can_invoice_month(contract, 2026, 12):
                    return december(day)

        return None

    def test_with_no_days_off_it_is_the_last_weekday(self) -> None:
        assert self._first_day(self._contract()) == december(31)

    def test_a_month_ending_on_a_weekend_can_be_invoiced_on_its_last_friday(self) -> None:
        """31 October 2026 is a Saturday."""
        contract = self._contract()

        for day, invoiceable in ((29, False), (30, True)):
            with self.subTest(day=day), today_is(datetime.date(2026, 10, day)):
                assert can_invoice_month(contract, 2026, 10) is invoiceable

    def test_days_booked_off_at_the_end_bring_it_forward(self) -> None:
        contract = self._contract()
        self._book_off(contract, 24, 31)

        assert self._first_day(contract) == december(23)

    def test_a_half_day_off_is_still_a_working_day(self) -> None:
        contract = self._contract()
        self._book_off(contract, 30, 31, hours=4)

        assert self._first_day(contract) == december(31)

    def test_a_month_booked_off_whole_waits_for_its_last_day(self) -> None:
        contract = self._contract()
        self._book_off(contract, 1, 31)

        assert self._first_day(contract) == december(31)

    def test_a_contract_ending_in_the_month_can_be_invoiced_on_its_last_working_day(self) -> None:
        """Its term ends on Sunday the 13th."""
        assert self._first_day(self._contract(end_date=december(13))) == december(11)

    def test_a_contract_in_hours_has_the_last_weekday(self) -> None:
        """Whatever is logged, as hours can still be logged up to that day."""
        contract = self._contract(unit="hour", end_date=december(20))
        LoggedHours.objects.create(contract=contract, date=december(1), hours=8)

        assert self._first_day(contract) == december(18)

    def test_a_contract_not_tracked_has_the_last_weekday(self) -> None:
        """Its term ends on Sunday the 20th, the last day its VAT-UE would need it to wait for."""
        contract = self._contract(unit="none", buyer_country="DE", end_date=december(20))
        assert self._first_day(contract) == december(18)

        self._keep_taxes(contract)

        assert self._first_day(contract) == december(20)

    def test_hours_logged_ahead_on_a_weekend_are_waited_for(self) -> None:
        """The term ends on Sunday the 20th, with hours logged on Saturday and, left from a longer
        term, on Monday."""
        contract = self._contract(unit="hour", end_date=december(20))
        for day in (19, 21):
            LoggedHours.objects.create(contract=contract, date=december(day), hours=8)

        assert self._first_day(contract) == december(19)

    def test_a_contract_starting_on_the_months_last_weekend_waits_for_its_last_day(self) -> None:
        """From Saturday 30 January 2027: with no weekday in the term, no earlier day will do, nor
        hours left on the 29th from a longer term."""
        contract = self._contract(unit="hour", start_date=datetime.date(2027, 1, 30))
        LoggedHours.objects.create(contract=contract, date=datetime.date(2027, 1, 29), hours=8)

        for day, invoiceable in ((29, False), (30, False), (31, True)):
            with self.subTest(day=day), today_is(datetime.date(2027, 1, day)):
                assert can_invoice_month(contract, 2027, 1) is invoiceable

    def test_a_later_month_is_never_invoiceable(self) -> None:
        with today_is(december(31)):
            assert not can_invoice_month(self._contract(), 2027, 1)

    @override_settings(DEBUG=True)
    def test_in_development_any_month_is(self) -> None:
        with today_is(december(1)):
            assert can_invoice_month(self._contract(), 2027, 1)

    def test_a_buyer_in_the_eu_waits_while_taxes_are_kept_here(self) -> None:
        """The month's VAT-UE can't include an invoice issued before its period ended."""
        contract = self._contract(buyer_country="DE")
        self._book_off(contract, 24, 31)
        assert self._first_day(contract) == december(23)

        self._keep_taxes(contract)

        assert self._first_day(contract) == december(31)

    def test_a_buyer_in_the_eu_waits_no_longer_than_the_contract(self) -> None:
        """Its term ends on Sunday the 13th, which is where the invoice's period ends."""
        contract = self._contract(buyer_country="DE", end_date=december(13))
        self._keep_taxes(contract)

        assert self._first_day(contract) == december(13)

    def test_an_active_vat_payer_waits_whoever_the_buyer_is(self) -> None:
        """The month's JPK_V7M can't include one either, and lists a buyer in Switzerland too."""
        contract = self._contract()
        self._book_off(contract, 24, 31)
        self._keep_taxes(contract)
        assert self._first_day(contract) == december(23)

        self._keep_taxes(contract, vat_registered_from=datetime.date(2026, 9, 1))

        assert self._first_day(contract) == december(31)

    def test_a_vat_registration_from_a_later_month_does_not_hold_this_one(self) -> None:
        """December's JPK_V7M is not kept here for one registered from 1 January."""
        contract = self._contract()
        self._book_off(contract, 24, 31)
        self._keep_taxes(contract, vat_registered_from=datetime.date(2027, 1, 1))

        assert self._first_day(contract) == december(23)

    def test_a_month_with_vat_waits_wherever_the_taxes_are_kept(self) -> None:
        """Registered by the day the period ends, on Sunday the 13th, and not later."""
        contract = self._contract(buyer_country="PL", end_date=december(13))
        assert self._first_day(contract) == december(11)

        for registered, first in ((14, 11), (13, 13)):
            with self.subTest(registered=registered):
                contract.seller.vat_registered_from = december(registered)
                assert self._first_day(contract) == december(first)

    def _early_draft(self, contract: Contract) -> Invoice:
        """December's draft drawn up on the 23rd, with all it needs to be issued."""
        self._book_off(contract, 24, 31)
        with today_is(december(23)):
            self.client.post(reverse("invoice_create", kwargs={"pk": contract.pk, "year": 2026, "month": 12}))
        Invoice.objects.update(account_holder="Seller", iban="PL61109010140000071219812874")
        InvoiceLine.objects.update(description="Services")

        return Invoice.objects.get()

    def test_a_draft_whose_buyer_moved_into_the_eu_is_not_issued_before_its_period_ends(self) -> None:
        """Refused before the period's last day and not on it, on its page as well."""
        contract = self._contract()
        self._keep_taxes(contract)
        invoice = self._early_draft(contract)
        assert early(invoice, 23) == ""

        contract.buyer.country = "DE"
        contract.buyer.save()
        refresh_drafts(contract.buyer)
        invoice.refresh_from_db()

        assert early(invoice, 23) == "This invoice can be issued from 31 December 2026."
        assert early(invoice, 31) == ""

    def test_a_draft_held_up_says_so_and_is_not_sent(self) -> None:
        """Ready to go to KSeF but for its buyer, moved into the EU after it was drawn up."""
        contract = self._contract()
        self._keep_taxes(contract, nip="5261040828")
        log_in(self.client, self.user, seal_token(contract.seller, "token"))
        invoice = self._early_draft(contract)
        buyer = contract.buyer
        buyer.country, buyer.tax_id, buyer.is_business = "DE", "DE136695976", True
        buyer.save()
        refresh_drafts(buyer)
        page = reverse("invoice_detail", kwargs={"pk": invoice.pk})

        with today_is(december(23)):
            self.assertContains(self.client.get(page), "This invoice can be issued from 31 December 2026.")
            response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": invoice.pk}))

        assert refused(response, to=page, field="issue") == (
            "Not sent: this invoice can be issued from 31 December 2026."
        )
        invoice.refresh_from_db()
        assert invoice.state == Invoice.State.DRAFT

    def _early_invoice(self) -> Invoice:
        """December's invoice, issued on the 23rd, with NBP's rates for the days its figures need:
        4.3000 before the 28th and 4.2000 before the 31st."""
        contract = self._contract()
        self._keep_taxes(contract)
        invoice = self._early_draft(contract)
        Invoice.objects.update(state=Invoice.State.ACCEPTED, ryczalt_rate=decimal.Decimal(12))
        self.publisher.add_rate("EUR", december(23), "4.3000")
        self.publisher.add_rate("EUR", december(30), "4.2000")
        invoice.refresh_from_db()

        return invoice

    def _pay(self, invoice: Invoice, day: int):  # noqa: ANN202
        return self.client.post(
            reverse("invoice_payment", kwargs={"pk": invoice.pk}), {"paid_on": december(day).isoformat()}
        )

    def test_a_payment_before_the_period_ends_is_converted_at_its_own_day(self) -> None:
        """Paid on Monday the 28th, it takes the rate of the 23rd, the last working day before
        Christmas. Its revenue and its FX difference are still to arise."""
        invoice = self._early_invoice()

        with today_is(december(28)):
            page = self.client.get(reverse("invoice_detail", kwargs={"pk": invoice.pk})).content.decode()
            assert "Record payment</button>" in page
            assert 'min="2026-12-23" max="2026-12-28"' in page

            self._pay(invoice, 28)
            entries = ewidencja.register(invoice.contract.seller, 2026).entries

        invoice.refresh_from_db()
        assert (invoice.paid_on, invoice.payment_rate) == (december(28), decimal.Decimal("4.3000"))
        assert (invoice.payment_pln, invoice.exchange_difference) == (invoice.net_total * decimal.Decimal("4.3"), None)
        assert entries == ()

    def test_the_fx_difference_of_an_early_payment_is_dated_the_periods_last_day(self) -> None:
        """Opening the register on the 31st converts the revenue, at the 30th's rate, and enters the
        difference beside it."""
        invoice = self._early_invoice()
        with today_is(december(28)):
            self._pay(invoice, 28)

        with today_is(december(31)):
            self.client.get(reverse("ewidencja", kwargs={"pk": invoice.contract.seller.pk, "year": 2026}))
            revenue, difference = ewidencja.register(invoice.contract.seller, 2026).entries

        assert (revenue.kind, revenue.revenue_date) == (ewidencja.EntryKind.INVOICE, december(31))
        assert revenue.amount == invoice.net_total * decimal.Decimal("4.2")
        assert (difference.kind, difference.revenue_date) == (ewidencja.EntryKind.DIFFERENCE, december(31))
        assert difference.entered_on == december(31)
        assert difference.amount == invoice.net_total * decimal.Decimal("0.1")

    def test_an_early_payment_in_pln_has_no_fx_difference_until_the_periods_last_day(self) -> None:
        """Its revenue needs no rate, so its amount in PLN is known before the revenue arises."""
        invoice = self._early_invoice()
        Invoice.objects.update(currency="PLN", revenue_pln=invoice.net_total)

        with today_is(december(28)):
            self._pay(invoice, 28)
            invoice = Invoice.objects.get()
            assert (invoice.payment_pln, invoice.exchange_difference) == (invoice.net_total, None)

        with today_is(december(31)):
            assert invoice.exchange_difference == 0

    def test_an_early_payment_is_refused_before_the_issue_date_and_after_today(self) -> None:
        invoice = self._early_invoice()
        page = reverse("invoice_detail", kwargs={"pk": invoice.pk})

        with today_is(december(28)):
            for day, refusal in (
                (22, "Enter a date from 23 December 2026 to today."),
                (29, "Enter a date up to today."),
            ):
                with self.subTest(day=day):
                    assert refused(self._pay(invoice, day), to=page, field="paid_on") == refusal

        invoice.refresh_from_db()
        assert invoice.paid_on is None

    def test_an_early_invoice_bills_the_whole_period_and_has_no_pln_yet(self) -> None:
        """Drawn up on the 23rd, it bills December's 17 days worked up to the 31st, whose rate NBP
        has yet to publish."""
        contract = self._contract()
        self._book_off(contract, 24, 31)
        url = reverse("invoice_create", kwargs={"pk": contract.pk, "year": 2026, "month": 12})

        with today_is(december(22)):
            self.client.post(url)
            assert not Invoice.objects.exists()

        with today_is(december(23)):
            self.client.post(url)

        invoice = Invoice.objects.get()
        assert (invoice.issue_date, invoice.period_start, invoice.period_end) == (
            december(23),
            december(1),
            december(31),
        )
        assert (invoice.lines.get().quantity, invoice.net_total) == (17, 7225)
        assert (invoice.revenue_date, invoice.revenue_pln) == (december(31), None)
