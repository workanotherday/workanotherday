"""A contract whose time is not tracked: how it is set, what its pages show and how its months are invoiced."""

from __future__ import annotations

import datetime
import decimal
import itertools
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from wad import dashboard, drafting, notifications, services
from wad.documents import records_html
from wad.drafting import DraftLine
from wad.models import Contract, Holiday, Invoice, LoggedHours, RegisterEntry, TimeOff, TimeUnit
from wad.tests.clock import today_is
from wad.tests.factories import make_buyer, make_contract, make_seller, store_invoice
from wad.tests.pages import refused
from wad.tests.test_setup import SETUP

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


class RecordingTests(UntrackedTestCase):
    """Time is recorded under the write lock, so none lands on a contract that has just stopped tracking."""

    def test_a_day_is_recorded_on_the_contract_read_under_the_lock(self) -> None:
        in_days, in_hours = self._contract(), self._contract(unit=TimeUnit.HOUR)

        for name, contract in (("toggle_day", in_days), ("log_hours", in_hours)):
            page = reverse(name, kwargs={"pk": contract.pk, "date": "2026-10-05"})
            with self.subTest(name), CaptureQueriesContext(connection) as queries:
                self.client.post(page, {"hours": "8"})

            statements = [query["sql"] for query in queries]
            read = next(at for at, sql in enumerate(statements) if 'FROM "wad_contract"' in sql)
            assert any(sql.startswith("SAVEPOINT") for sql in statements[:read])

    def test_a_contract_changed_while_the_holidays_are_read_takes_only_what_it_still_does(self) -> None:
        """Neither one that has stopped tracking nor one whose term now ends before the days gets any."""
        holiday = Holiday(date=datetime.date(2026, 10, 5))
        changes = ({"unit": TimeUnit.NONE}, {"end_date": datetime.date(2026, 9, 30)})

        for change, unit in itertools.product(changes, (TimeUnit.DAY, TimeUnit.HOUR)):
            contract = self._contract(unit=unit)
            page = (
                reverse("bulk_book", kwargs={"pk": contract.pk})
                if unit == TimeUnit.DAY
                else reverse("fill_hours", kwargs={"pk": contract.pk, "year": 2026, "month": 10})
            )

            def answer(asked: Contract, *_: object, change: dict = change) -> services.YearHolidays:
                Contract.objects.filter(pk=asked.pk).update(**change)
                return services.YearHolidays(holidays=[holiday], stale=False, missing=set())

            with self.subTest(change=change, unit=unit):
                with mock.patch("wad.views.holidays_in_year", side_effect=answer) as read:
                    self.client.post(page, {"mode": "union", "year": "2026"})
                read.assert_called()
                assert not contract.time_off.exists()
                assert not contract.logged_hours.exists()


class CreateTests(UntrackedTestCase):
    """A contract made not tracked, whatever the fields its form hides sent."""

    def _assert_made(self, contract: Contract) -> None:
        assert (contract.unit, contract.currency) == ("none", "CHF")
        assert contract.rate is contract.max_working_days is contract.max_hours_per_month is None
        assert contract.working_hours_per_day == 8

    def test_by_the_contract_form(self) -> None:
        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "Retainer",
                "seller": str(self.contract.seller.pk),
                "buyer": str(self.contract.buyer.pk),
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "invoicing_enabled": "1",
                "unit": "none",
                "max_working_days": "200",
                "max_hours_per_month": "0",
                "working_hours_per_day": "",
                "rate": "-1",
                "currency": "CHF",
            },
            follow=True,
        )

        contract = Contract.objects.get(name="Retainer")
        self.assertRedirects(response, reverse("invoice_list", kwargs={"pk": contract.pk}))
        self._assert_made(contract)

    def test_by_setup(self) -> None:
        self.client.force_login(User.objects.create_user("new"))

        self.client.post(reverse("setup"), {**SETUP, "unit": "none"})

        self._assert_made(Contract.objects.get(user__username="new"))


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

    def test_a_full_date_keeps_its_month(self) -> None:
        """Moved, it would name a day nobody worked, or one that does not exist."""
        dated = ["Retainer, 1-31 October 2026", "Workshop on 15th October 2026", "Audit, the 31st of October 2026"]
        numbered = ["Office 365 October 2026", "Support, week 1 of October 2026"]
        lines = [DraftLine(each, D(1), D(500), "item") for each in (*dated, *numbered)]
        store_invoice(self.contract, month=OCTOBER, lines=lines)

        with today_is(datetime.date(2026, 12, 1)):
            assert [line[0] for line in self._lines(self.contract, 11)] == [
                *dated,
                "Office 365 November 2026",
                "Support, week 1 of November 2026",
            ]

    def test_of_two_invoices_of_a_day_the_later_is_copied(self) -> None:
        for description in ("Retainer", "Workshop", "Audit"):
            store_invoice(self.contract, month=SEPTEMBER, lines=[DraftLine(description, D(1), D(500), "item")])

        assert self._lines(self.contract, 10) == [("Audit", D(1), "item", D(500))]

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

    def test_deleting_it_names_no_days_off(self) -> None:
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))

        self.assertContains(page, "The contract is deleted permanently.")


class ElsewhereTests(UntrackedTestCase):
    """One billing a private person, whose invoices can't be issued here."""

    def setUp(self) -> None:
        super().setUp()
        self.seller = make_seller(self.user, "PL")
        self.contract = self._private_contract("Client")

    def _private_contract(self, name: str) -> Contract:
        buyer = make_buyer(self.user, "CH")
        buyer.is_business = False
        buyer.save()

        return self._contract(name=name, unit=TimeUnit.NONE, seller=self.seller, buyer=buyer)

    def _states(self) -> dict[str, str]:
        return {card.contract.name: card.state for card in dashboard.cards(self.user, TODAY, OCTOBER)}

    def _keep_taxes(self) -> None:
        self.seller.taxes_enabled = True
        self.seller.business_started_on = datetime.date(2026, 9, 1)
        self.seller.save()

    def test_it_has_no_card_where_the_taxes_are_kept_elsewhere(self) -> None:
        Contract.objects.exclude(pk=self.contract.pk).delete()

        assert self._states() == {}

        for start in (datetime.date(2026, 11, 2), datetime.date(2026, 12, 1)):
            Contract.objects.update(start_date=start)
            assert self._states() == {}

    def test_its_month_may_need_an_entry_in_the_register_as_another_buyers_does(self) -> None:
        """Two private persons in one country, whose entries can't be told apart: with one entry, neither
        month is known to be in the register."""
        self._keep_taxes()
        self._private_contract("Other")
        Contract.objects.exclude(seller=self.seller).delete()

        asked = self._states()
        self.assertContains(self.client.get(reverse("index")), "Add invoice to register", count=2)
        self._register()
        one_entered = self._states()
        self._register()

        assert asked == one_entered == {"Client": "elsewhere", "Other": "elsewhere"}
        assert self._states() == {"Client": "registered", "Other": "registered"}
        self.assertNotContains(self.client.get(reverse("index")), "0 days")

    def _register(self) -> None:
        """Enter an invoice issued elsewhere to a buyer in Switzerland without a tax number."""
        RegisterEntry.objects.create(
            seller=self.seller,
            issued_elsewhere=True,
            entered_on=TODAY,
            revenue_date=OCTOBER,
            document="1/10/2026",
            buyer_country="CH",
            amount=D(5000),
            rate=D(12),
        )


class RecordsTests(UntrackedTestCase):
    """Download records: its issued invoices alone."""

    def _offered(self) -> bool:
        page = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk}))

        return reverse("contract_records", kwargs={"pk": self.contract.pk}) in page.content.decode()

    def test_they_are_offered_once_an_invoice_is_issued(self) -> None:
        invoice = store_invoice(self.contract, month=SEPTEMBER)
        assert not self._offered()

        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)

        assert self._offered()

    def test_an_invoice_issued_before_its_month_is_over_is_in_them(self) -> None:
        """October 2026 ends on a Saturday, so it can be invoiced on Friday the 30th."""
        invoice = store_invoice(self.contract, month=OCTOBER)
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)

        with today_is(datetime.date(2026, 10, 30)), mock.patch("wad.views.records_pdf", return_value=b"%PDF") as pdf:
            assert self._offered()
            self.client.get(reverse("contract_records", kwargs={"pk": self.contract.pk}), {"period": "2026"})

        pdf.assert_called_once_with(self.contract, datetime.date(2026, 1, 1), OCTOBER)

    def test_they_hold_the_invoices_with_no_timesheet(self) -> None:
        invoice = store_invoice(self.contract, month=SEPTEMBER)
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)

        page = records_html(self.contract, SEPTEMBER, OCTOBER)

        assert page.count('<section class="sheet">') == 1
        assert invoice.number in page
