"""From which day a month can be invoiced: its last working day, or its last day where VAT needs it.

December 2026 throughout: the 31st is a Thursday, and the 23rd the Wednesday before Christmas.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad.calendar_utils import is_weekend
from wad.drafting import can_invoice_month
from wad.models import Invoice, LoggedHours, TimeOff
from wad.tests.clock import today_is
from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from wad.models import Contract


def december(day: int) -> datetime.date:
    return datetime.date(2026, 12, day)


class InvoiceableMonthTests(TestCase):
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

    def test_a_contract_starting_on_the_months_last_weekend_waits_for_its_last_day(self) -> None:
        """From Saturday 30 January 2027: with no weekday in the term, no earlier day will do."""
        contract = self._contract(unit="hour", start_date=datetime.date(2027, 1, 30))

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

    def test_an_active_vat_payer_waits_whoever_the_buyer_is(self) -> None:
        """The month's JPK_V7M can't include one either, and lists a buyer in Switzerland too."""
        contract = self._contract()
        self._book_off(contract, 24, 31)
        self._keep_taxes(contract)
        assert self._first_day(contract) == december(23)

        self._keep_taxes(contract, vat_registered_from=datetime.date(2026, 9, 1))

        assert self._first_day(contract) == december(31)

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
