"""A contract whose time is not tracked: how it is set, what its pages show and how its months are invoiced."""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad import dashboard, drafting, notifications
from wad.drafting import DraftLine
from wad.models import Contract, Invoice, LoggedHours, TimeOff, TimeUnit
from wad.tests.clock import today_is
from wad.tests.factories import make_contract, store_invoice
from wad.tests.pages import refused

D = decimal.Decimal
TODAY = datetime.date(2026, 11, 10)
SEPTEMBER = datetime.date(2026, 9, 1)
OCTOBER = datetime.date(2026, 10, 1)


class UntrackedTestCase(TestCase):
    """An account with one contract of 2026, its time not tracked, on 10 November."""

    def setUp(self) -> None:
        held = today_is(TODAY)
        held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)
        self.user = User.objects.create_user("contractor", password="x")
        self.client.force_login(self.user)
        self.contract = self._contract(unit=TimeUnit.NONE, currency="CHF")

    def _contract(self, **fields: object) -> Contract:
        contract = make_contract(
            self.user, name="Client", start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 12, 31)
        )
        for field, value in fields.items():
            setattr(contract, field, value)
        contract.save()

        return contract

    def _save(self, contract: Contract, **fields: str) -> dict[str, str]:
        """Save the contract's form as it stands with these fields, and return its errors."""
        response = self.client.post(
            reverse("contract_settings", kwargs={"pk": contract.pk}),
            {
                "name": contract.name,
                "start_date": contract.start_date.isoformat(),
                "end_date": contract.end_date.isoformat(),
                "seller": str(contract.seller.pk),
                "buyer": str(contract.buyer.pk),
                "invoicing_enabled": "1",
                "currency": contract.currency,
                **fields,
            },
        )
        contract.refresh_from_db()

        return {} if response.status_code == 302 else response.context["errors"]


class SwitchTests(UntrackedTestCase):
    """Which way a contract can change, and what a change leaves."""

    def test_a_contract_with_invoices_stops_tracking(self) -> None:
        """Its rate and cap are emptied, whatever the hidden fields sent, and its currency stays."""
        contract = self._contract(rate=D(800), currency="CHF", max_working_days=200)
        invoice = store_invoice(contract, month=OCTOBER)

        assert self._save(contract, unit="none", rate="800", max_working_days="200", working_hours_per_day="0") == {}

        assert (contract.unit, contract.rate, contract.max_working_days, contract.currency) == (
            "none",
            None,
            None,
            "CHF",
        )
        assert contract.working_hours_per_day == 8
        assert [line.unit for line in invoice.lines.all()] == ["day"]

    def test_recorded_time_keeps_it_tracked(self) -> None:
        in_days, in_hours = self._contract(), self._contract(unit=TimeUnit.HOUR)
        TimeOff.objects.create(contract=in_days, date=datetime.date(2026, 10, 5), hours=8)
        LoggedHours.objects.create(contract=in_hours, date=datetime.date(2026, 10, 5), hours=D(8))

        for contract in (in_days, in_hours):
            refusal = "You can't stop tracking time once days off or hours are recorded."
            assert self._save(contract, unit="none") == {"unit": refusal}

    def test_it_can_track_time_again_with_invoices(self) -> None:
        store_invoice(self.contract, month=OCTOBER)

        assert self._save(self.contract, unit="hour", rate="90") == {}
        assert (self.contract.unit, self.contract.rate) == ("hour", D(90))

    def test_with_invoices_the_form_greys_hours_alone(self) -> None:
        contract = self._contract()
        store_invoice(contract, month=OCTOBER)

        page = self.client.get(reverse("contract_settings", kwargs={"pk": contract.pk}))

        assert page.context["units"] == [
            ("day", "Days", False),
            ("hour", "Hours", True),
            ("none", "Not tracked", False),
        ]
        assert page.context["unit_fixed"] is False


class DraftTests(UntrackedTestCase):
    """What a month's draft starts from."""

    def _lines(self, contract: Contract, month: int) -> list[tuple]:
        lines = drafting.create(contract, 2026, month).lines.all()
        return [(line.description, line.quantity, line.unit, line.unit_net_price) for line in lines]

    def test_the_first_has_one_empty_line_in_items(self) -> None:
        assert self._lines(self.contract, 10) == [("", D(0), "item", D(0))]

    def test_the_next_copies_the_lines_whole_with_the_month_moved(self) -> None:
        """Only the last invoice's own month written in full moves, in every line."""
        store_invoice(
            self.contract,
            month=SEPTEMBER,
            lines=[
                DraftLine("Retainer - September 2026", D(1), D(5000), "month"),
                DraftLine("Hosting, September 2026, since August 2026 (09/2026)", D(2), D(40), "item"),
            ],
        )

        assert self._lines(self.contract, 10) == [
            ("Retainer - October 2026", D(1), "month", D(5000)),
            ("Hosting, October 2026, since August 2026 (09/2026)", D(2), "item", D(40)),
        ]

    def test_prices_start_at_0_once_the_currency_changed(self) -> None:
        store_invoice(self.contract, month=SEPTEMBER, currency="EUR", lines=[DraftLine("Fee", D(1), D(5000), "month")])

        assert self._lines(self.contract, 10) == [("Fee", D(1), "month", D(0))]

    def test_a_contract_in_days_keeps_its_description_with_the_month_moved(self) -> None:
        contract = self._contract(rate=D(800))
        store_invoice(contract, month=SEPTEMBER, lines=[("Design - September 2026", D(3), D(700))])

        assert self._lines(contract, 10) == [("Design - October 2026", D(22), "day", D(800))]


class IssuingTests(UntrackedTestCase):
    """A line without a description holds a draft back."""

    def test_an_empty_description_is_refused(self) -> None:
        lines = [
            DraftLine("", D(0), D(0), "item"),
            DraftLine("", D(1), D(5), "item"),
            DraftLine("Fee", D(1), D(0), "item"),
        ]
        invoice = store_invoice(self.contract, month=OCTOBER, lines=lines)
        page = reverse("invoice_detail", kwargs={"pk": invoice.pk})

        response = self.client.post(reverse("invoice_mark_issued", kwargs={"pk": invoice.pk}))

        assert refused(response, to=page, field="issue") == (
            "Not issued: line 1 has no description, quantity or price. Line 2 has no description. "
            'The line "Fee" has a price of 0.'
        )
        invoice.refresh_from_db()
        assert invoice.state == Invoice.State.DRAFT


class PageTests(UntrackedTestCase):
    """What the contract's pages, the dashboard and the bell show of it."""

    def _card(self, today: datetime.date = TODAY) -> dashboard.Card | None:
        month_over = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        return next(iter(dashboard.cards(self.user, today, month_over)), None)

    def test_it_opens_on_its_invoices(self) -> None:
        """With every month over offered, and no calendar to go to."""
        response = self.client.get(reverse("calendar", kwargs={"pk": self.contract.pk}), follow=True)

        self.assertRedirects(response, reverse("invoice_list", kwargs={"pk": self.contract.pk}))
        self.assertNotContains(response, ">Calendar</a>")
        self.assertContains(response, 'btn-row">Create invoice', count=2)

    def test_new_invoice_lists_its_months_without_figures(self) -> None:
        response = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk}))

        self.assertContains(response, "October 2026")
        self.assertNotContains(response, "Weekdays")

    def test_the_dashboard_offers_the_month_and_the_bell_waits_for_a_draft(self) -> None:
        card = self._card()
        assert card is not None
        assert card.action is not None
        assert (card.state, card.action.label, card.estimate, card.foot) == (
            "not_started",
            "Create invoice",
            None,
            None,
        )
        self.assertNotContains(self.client.get(reverse("index")), "0 days")
        assert notifications.current(self.user, TODAY) == []

        store_invoice(self.contract, month=OCTOBER)

        assert [each.title for each in notifications.current(self.user, TODAY)] == [
            "Invoice for October 2026 not issued"
        ]

    def test_an_ended_contracts_card_leaves_a_month_later(self) -> None:
        Contract.objects.update(end_date=datetime.date(2026, 10, 31))

        assert self._card() is not None
        assert self._card(datetime.date(2026, 12, 1)) is None

    def test_with_invoicing_off_it_has_no_card(self) -> None:
        Contract.objects.update(invoicing_enabled=False)

        assert self._card() is None
        assert self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).status_code == 200
