"""The dashboard: a card per contract still in hand, what waits for payment, and what is owed."""

from __future__ import annotations

import datetime
import decimal
import re
from typing import TYPE_CHECKING, Any

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import dashboard, obligations, tax_payments
from wad.models import (
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Delivery,
    Filing,
    Holiday,
    Invoice,
    InvoiceLine,
    LoggedHours,
    Seller,
    TaxPayment,
    TaxReturn,
    TimeOff,
)
from wad.tests.clock import today_is
from wad.tests.factories import enter_revenue, make_contract, seal_token, store_invoice
from wad.tests.taxpayer import YEAR, TaxpayerTestCase
from wad.tests.test_obligations import enter_bases

if TYPE_CHECKING:
    from wad.tests.http import Publisher

D = decimal.Decimal

# A Monday: October is the month just over.
TODAY = datetime.date(2026, 11, 16)
OCTOBER = datetime.date(2026, 10, 1)
# Every weekday of October 2026.
OCTOBER_WEEKDAYS = 22


class DashboardTestCase(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        # The rates a Polish seller's September and October revenue are converted at.
        self.publisher.add_rate("CHF", datetime.date(2026, 9, 29), "4.5000")
        self.publisher.add_rate("CHF", datetime.date(2026, 10, 30), "4.5000")

        self.user = User.objects.create_user(username="owner")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Prosta 1",
            country="PL",
            nip="5206611611",
            email="tomasz@example.com",
        )
        self.buyer = Buyer.objects.create(
            user=self.user, name="Muster AG", address="Bahnhofstrasse 1", country="CH", email="ap@muster.example"
        )
        self.client.force_login(self.user)

    def _contract(self, name: str = "Muster AG", **fields: object) -> Contract:
        terms: dict[str, Any] = {
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 12, 31),
            "max_working_days": 216,
            "rate": D("400.00"),
            "currency": "CHF",
            "seller": self.seller,
            "buyer": self.buyer,
        }
        terms.update(fields)

        return make_contract(self.user, name=name, **terms)

    def _invoice(self, contract: Contract, month: datetime.date = OCTOBER, **fields: object) -> Invoice:
        record = store_invoice(contract, month=month, lines=[("Services", D(22), D("400.00"))])
        Invoice.objects.filter(pk=record.pk).update(**fields)
        record.refresh_from_db()

        return record

    def _issued(self, contract: Contract, month: datetime.date = OCTOBER, **fields: object) -> Invoice:
        issued = {
            "state": Invoice.State.ISSUED,
            "issue_date": datetime.date(2026, 11, 2),
            "due_date": datetime.date(2026, 12, 2),
        }
        return self._invoice(contract, month, **(issued | fields))

    def _cards(self, today: datetime.date = TODAY) -> list[dashboard.Card]:
        return dashboard.cards(self.user, today, OCTOBER)

    def _card(self, today: datetime.date = TODAY) -> dashboard.Card:
        (card,) = self._cards(today)
        return card

    @staticmethod
    def _label(card: dashboard.Card) -> str:
        """What the card's button says."""
        assert card.action is not None
        return card.action.label

    def _page(self) -> str:
        """The dashboard as text, its whitespace run together as the browser draws it."""
        with today_is(TODAY):
            return " ".join(self.client.get(reverse("index")).content.decode().split())


class LandingTests(DashboardTestCase):
    def test_an_account_with_a_seller_and_no_contract_is_welcomed(self) -> None:
        """Its client or contract set up later: one thing to do, the first contract."""
        body = self._page()

        assert "Welcome" in body
        assert f'href="{reverse("contract_create")}" class="btn btn-primary">Add your first contract' in body

    def test_an_account_with_a_contract_lands_on_the_dashboard(self) -> None:
        self._contract()

        body = self._page()

        assert "Monday, 16 November 2026" in body
        assert "October, by contract" in body

    def test_logging_in_lands_on_the_dashboard(self) -> None:
        self.client.logout()
        self.user.email = "owner@example.com"
        self.user.set_password("devtoken")
        self.user.save()
        EmailAddress.objects.create(user=self.user, email="owner@example.com", verified=True, primary=True)

        response = self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": "devtoken"})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    def test_another_accounts_contracts_are_not_shown(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        make_contract(stranger, name="Theirs", start_date=TODAY, end_date=TODAY)
        self._contract(name="Mine")

        assert [card.contract.name for card in self._cards()] == ["Mine"]
        assert "Theirs" not in self._page()


class BeforeIssuedTests(DashboardTestCase):
    def test_a_month_not_invoiced_offers_to_create_its_invoice(self) -> None:
        """At the contract's rate, as the invoice's first line will be."""
        contract = self._contract()

        card = self._card()

        assert (card.state, card.worked, card.estimate) == ("not_started", OCTOBER_WEEKDAYS, D("8800.00"))
        assert card.action == dashboard.Action(
            "Create invoice",
            reverse("invoice_create", kwargs={"pk": contract.pk, "year": 2026, "month": 10}),
            posts=True,
        )
        body = self._page()
        assert "Not invoiced" in body
        assert "22 days worked in October" in body

    def test_a_month_all_booked_off_has_no_work(self) -> None:
        contract = self._contract()
        day = OCTOBER
        while day.month == OCTOBER.month:
            if day.weekday() < 5:
                TimeOff.objects.create(contract=contract, date=day, hours=8)
            day += datetime.timedelta(days=1)

        assert self._card().state == "no_work"
        assert "All of October booked off." in self._page()

    def _suspend(self, day: datetime.date) -> None:
        self.seller.taxes_enabled = True
        self.seller.business_started_on = self.seller.first_month = datetime.date(2026, 1, 1)
        self.seller.save()
        self.seller.suspensions.create(suspended_on=day)

    def test_a_month_the_business_was_suspended_for_offers_no_invoice(self) -> None:
        self._contract()
        self._suspend(OCTOBER)

        card = self._card()

        assert (card.state, card.action) == ("suspended", None)
        body = self._page()
        assert "Business suspended all of October." in body
        assert "Create invoice" not in body

    def test_a_month_suspended_in_part_offers_its_invoice(self) -> None:
        self._contract()
        self._suspend(OCTOBER.replace(day=10))

        assert self._card().state == "not_started"

    def test_a_suspended_month_billing_a_buyer_in_poland_asks_for_no_register_entry(self) -> None:
        self.buyer.country = "PL"
        self.buyer.save()
        self._contract()
        self._suspend(datetime.date(2026, 11, 1))
        assert self._label(self._card()) == "Add invoice to register"

        self.seller.suspensions.update(suspended_on=OCTOBER)

        assert self._card().state == "suspended"

    def test_a_draft_is_reviewed_and_issued(self) -> None:
        """A buyer with no tax number is outside KSeF, so the draft is issued rather than sent."""
        record = self._invoice(self._contract())

        card = self._card()

        assert (card.state, card.worked) == ("draft", 22)
        assert card.action == dashboard.Action(
            "Review and issue", reverse("invoice_detail", kwargs={"pk": record.pk}), primary=True
        )
        body = self._page()
        assert f"{record.number}</a> &middot; 22 days</div>" in body
        assert '<div class="text-xs text-subtle mt-0.5">Saved ' in body

    def test_a_draft_going_to_ksef_is_reviewed_and_sent(self) -> None:
        self.buyer.tax_id = "DE123456789"
        self.buyer.save()
        seal_token(self.seller, "token")
        record = self._invoice(self._contract())

        assert self._card().action == dashboard.Action(
            "Review and send", reverse("invoice_detail", kwargs={"pk": record.pk}), primary=True
        )

    def test_an_invoice_with_ksef_waits_for_it(self) -> None:
        self._invoice(self._contract(), state=Invoice.State.SENDING)

        assert self._card().state == "sending"
        assert "Sending</span>" in self._page()

    def test_a_rejected_invoice_says_why_and_is_fixed(self) -> None:
        record = self._invoice(self._contract(), state=Invoice.State.REJECTED, error="450 Issue date before send")

        card = self._card()

        assert card.action == dashboard.Action(
            "Fix and send again", reverse("invoice_detail", kwargs={"pk": record.pk}), primary=True
        )
        assert f"KSeF rejected {record.number}: 450 Issue date before send." in self._page()

    def test_a_rejection_ending_its_own_sentence_is_not_stopped_twice(self) -> None:
        record = self._invoice(self._contract(), state=Invoice.State.REJECTED, error="Rejected by KSeF.")

        assert f"KSeF rejected {record.number}: Rejected by KSeF.</p>" in self._page()

    def test_a_month_missing_the_sellers_token_is_blocked(self) -> None:
        """A buyer with a tax number takes it to KSeF, which needs the seller's token."""
        self.buyer.tax_id = "DE123456789"
        self.buyer.save()
        self._contract()

        card = self._card()

        assert card.blocked
        assert card.missing_sentence == "The seller has no KSeF token."
        assert card.action == dashboard.Action(
            "Add KSeF token", reverse("seller_edit", kwargs={"pk": self.seller.pk}), primary=True
        )
        body = self._page()
        assert "Blocked" in body
        assert '<p class="notice">The seller has no KSeF token.</p>' in body

    def test_a_token_added_unblocks_it(self) -> None:
        self.buyer.tax_id = "DE123456789"
        self.buyer.save()
        seal_token(self.seller, "token")
        self._contract()

        assert not self._card().blocked

    def test_a_draft_missing_the_buyers_address_is_blocked(self) -> None:
        self._invoice(self._contract(), buyer_address="")

        card = self._card()

        assert (card.state, card.missing_sentence) == ("draft", "The buyer has no address.")
        assert card.action == dashboard.Action(
            "Add address", reverse("buyer_edit", kwargs={"pk": self.buyer.pk}), primary=True
        )

    def test_a_draft_without_its_account_is_sent_to_its_form(self) -> None:
        """As its page is: a first invoice has no last one to take the account from."""
        record = self._invoice(self._contract(), account_holder="", iban="")

        card = self._card()

        assert (card.state, card.missing_sentence) == ("draft", "The invoice has no account holder or IBAN.")
        assert card.action == dashboard.Action("Edit", reverse("invoice_edit", kwargs={"pk": record.pk}), primary=True)

    def test_a_draft_with_a_line_priced_0_is_blocked_and_sent_to_its_form(self) -> None:
        """As its page is: the line is named, and priced or removed on the draft's form."""
        record = self._invoice(self._contract())
        record.lines.update(unit_net_price=0)

        card = self._card()

        assert (card.state, card.blocked) == ("draft", True)
        assert card.at_zero == 'The line "Services" has a price of 0.'
        assert card.action == dashboard.Action("Edit", reverse("invoice_edit", kwargs={"pk": record.pk}), primary=True)
        body = self._page()
        assert "Blocked" in body
        assert '<p class="notice">The line &quot;Services&quot; has a price of 0.</p>' in body

    def test_a_draft_names_its_missing_iban_and_its_line_priced_0_together(self) -> None:
        """A first draft on a contract without a rate has neither, and one visit to its form puts
        both right, so the button is Edit rather than Add IBAN."""
        record = self._invoice(self._contract(), iban="")
        record.lines.update(unit_net_price=0)

        card = self._card()

        assert card.missing_sentence == 'The invoice has no IBAN. The line "Services" has a price of 0.'
        assert card.action == dashboard.Action("Edit", reverse("invoice_edit", kwargs={"pk": record.pk}), primary=True)

    def test_several_details_missing_open_the_seller_first(self) -> None:
        self.seller.nip = ""
        self.seller.save()
        self.buyer.address = ""
        self.buyer.tax_id = "DE123456789"
        self.buyer.save()
        self._contract()

        card = self._card()

        assert card.missing_sentence == "The seller has no NIP or KSeF token. The buyer has no address."
        assert card.action == dashboard.Action(
            "Open seller", reverse("seller_edit", kwargs={"pk": self.seller.pk}), primary=True
        )


class IssuedTests(DashboardTestCase):
    def test_an_issued_invoice_not_emailed_is_emailed(self) -> None:
        record = self._issued(self._contract())

        card = self._card()

        assert (card.state, card.action) == (
            "issued",
            dashboard.Action("Email to buyer", reverse("invoice_detail", kwargs={"pk": record.pk})),
        )
        assert "Issued 2 Nov &middot; due 2 Dec" in self._page()

    def test_an_emailed_invoice_waits_for_its_payment(self) -> None:
        record = self._issued(self._contract())
        Delivery.objects.create(invoice=record, recipient="ap@muster.example")

        assert self._card().action == dashboard.Action(
            "Record payment", reverse("invoice_detail", kwargs={"pk": record.pk})
        )
        assert '<div class="text-xs text-subtle mt-0.5">Emailed ' in self._page()

    def test_with_emailing_off_it_waits_for_its_payment_at_once(self) -> None:
        self._issued(self._contract(email_invoices=False))

        assert self._label(self._card()) == "Record payment"

    def test_an_email_that_failed_is_sent_again(self) -> None:
        record = self._issued(self._contract())
        Delivery.objects.create(invoice=record, recipient="ap@muster.example", error="550 no such mailbox")

        card = self._card()

        assert card.failed_delivery is not None
        assert self._label(card) == "Email again"
        assert "The email to ap@muster.example failed on " in self._page()

    def test_times_are_shown_as_their_day_in_poland(self) -> None:
        """Half past midnight on 3 November in Warsaw is still 2 November in UTC, as the times are stored."""
        after_midnight = datetime.datetime(2026, 11, 2, 23, 30, tzinfo=datetime.UTC)
        self._invoice(self._contract("Drafted"), created_at=after_midnight)
        emailed = self._issued(self._contract("Emailed"))
        Delivery.objects.create(invoice=emailed, recipient="ap@muster.example", attempted_at=after_midnight)
        failed = self._issued(self._contract("Failed"))
        Delivery.objects.create(
            invoice=failed, recipient="ap@muster.example", error="550 no such mailbox", attempted_at=after_midnight
        )

        body = self._page()

        assert "Saved 3 Nov" in body
        assert "Emailed 3 Nov" in body
        assert "The email to ap@muster.example failed on 3 Nov." in body

    def test_an_invoice_past_its_due_date_is_late(self) -> None:
        self._issued(self._contract(), due_date=datetime.date(2026, 11, 5))

        card = self._card()

        assert (card.state, card.late_days) == ("late", 11)
        body = self._page()
        assert '<span class="chip chip-overdue">11 days late</span>' in body
        assert "was due 5 Nov" in body

    def test_a_paid_invoice_says_when_and_at_what_rate(self) -> None:
        self._issued(
            self._contract(),
            paid_on=datetime.date(2026, 10, 28),
            payment_pln=D("40868.47"),
            payment_rate=D("4.579100"),
        )

        assert self._card().state == "paid"
        body = self._page()
        assert '<span class="chip chip-paid">Paid</span>' in body
        assert "Paid 28 Oct" in body
        assert "at NBP rate 4.5791" in body

    def test_a_corrected_invoice_says_by_what(self) -> None:
        record = self._issued(self._contract(), paid_on=datetime.date(2026, 11, 10))
        correction = Invoice.objects.get(pk=record.pk)
        correction.pk = None  # ty: ignore[invalid-assignment]
        correction.id = None  # ty: ignore[invalid-assignment]
        correction.number = "202610-KOR-2"
        correction.corrects = record
        correction.paid_on = None
        correction.save()
        InvoiceLine.objects.create(
            invoice=correction, position=1, description="Services", quantity=D(20), unit_net_price=D("400.00")
        )

        card = self._card()

        assert (card.correction, card.correction_difference, card.total) == (correction, D("-800.00"), D("8000.00"))
        assert "corrected by 202610-KOR-2" in self._page()

    def test_a_correction_of_a_correction_is_named_with_its_own_difference(self) -> None:
        """The card names the last correction beside what that one changed, not what all of them did."""
        record = self._issued(self._contract(), paid_on=datetime.date(2026, 11, 10))
        previous = record
        for number, days in (("202610-KOR-2", 20), ("202610-KOR-3", 21)):
            correction = Invoice.objects.get(pk=record.pk)
            correction.pk = None  # ty: ignore[invalid-assignment]
            correction.id = None  # ty: ignore[invalid-assignment]
            correction.number = number
            correction.corrects = previous
            correction.paid_on = None
            correction.save()
            InvoiceLine.objects.create(
                invoice=correction, position=1, description="Services", quantity=D(days), unit_net_price=D("400.00")
            )
            previous = correction

        card = self._card()

        assert (card.correction, card.correction_difference, card.total) == (previous, D("400.00"), D("8400.00"))

    def test_a_payment_without_a_rate_says_no_rate(self) -> None:
        """A payment in PLN needs no rate, so none is said."""
        self._issued(self._contract(), paid_on=datetime.date(2026, 10, 28), payment_pln=D("8800.00"))

        body = self._page()

        assert "Paid 28 Oct" in body
        assert "NBP" not in body

    def test_a_buyer_without_an_email_address_is_sent_to_add_one(self) -> None:
        """The invoice's page refuses to email until there is somewhere to send it."""
        self.buyer.email = ""
        self.buyer.save()
        self._issued(self._contract())

        card = self._card()

        assert card.state == "issued"
        assert not card.blocked
        assert card.missing_sentence == "The buyer has no email address."
        assert card.action == dashboard.Action(
            "Add email address", reverse("buyer_edit", kwargs={"pk": self.buyer.pk}), primary=True
        )
        body = self._page()
        assert '<span class="chip chip-issued">Issued</span>' in body
        assert '<p class="notice">The buyer has no email address.</p>' in body

    @override_settings(DEMO=True)
    def test_on_the_demo_a_buyer_mailed_elsewhere_than_the_account_leads_to_the_invoice(self) -> None:
        """Whose page says why the email will not go, with the buyer to change."""
        self.user.email = "visitor@example.com"
        self.user.save()
        record = self._issued(self._contract())

        card = self._card()

        assert card.action == dashboard.Action("Open invoice", reverse("invoice_detail", kwargs={"pk": record.pk}))

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_an_instance_with_no_mail_server_goes_straight_to_the_payment(self) -> None:
        self._issued(self._contract())

        assert self._label(self._card()) == "Record payment"

    def test_a_sending_invoice_leads_to_its_page(self) -> None:
        """Where its status is checked, which the dashboard does not do."""
        record = self._invoice(self._contract(), state=Invoice.State.SENDING)

        assert f'href="{reverse("invoice_detail", kwargs={"pk": record.pk})}"' in self._page()

    def test_a_seller_abroad_has_no_payment_to_record(self) -> None:
        """Its revenue is not counted in PLN, so no payment is recorded against it here."""
        self.seller.country = "NL"
        self.seller.save()
        record = self._issued(self._contract(email_invoices=False))

        card = self._card()

        assert (card.state, self._label(card)) == ("issued", "Open invoice")
        assert dashboard.waiting_for_payment(self.user, TODAY) == []
        assert "Waiting for payment" not in self._page()
        body = self._page()
        assert f"{record.number}</a> &middot; 22 days</div>" in body
        assert "Issued 2 Nov &middot; due 2 Dec" in body


class ContractsWithoutAMonthTests(DashboardTestCase):
    def test_a_contract_invoiced_elsewhere_shows_its_days(self) -> None:
        contract = self._contract(invoicing_enabled=False)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 10, 5), hours=8)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 10, 6), hours=8)

        card = self._card()

        assert (card.state, card.worked, card.off) == ("calendar", 20, 2)
        assert self._label(card) == "Open calendar"
        body = self._page()
        assert "Invoicing off" in body
        assert "worked in October, 2 off" in body

    def test_a_contract_not_started_yet_shows_its_first_years_days_off(self) -> None:
        self._contract(start_date=datetime.date(2027, 1, 4), end_date=datetime.date(2027, 12, 31))

        card = self._card()

        assert (card.state, card.foot) == ("starts", None)
        assert card.first_year_days_off is not None
        body = self._page()
        assert "Starts 4 Jan" in body
        assert f"{card.first_year_days_off} days off for 2027." in body

    def test_an_ended_contract_stays_until_its_last_invoice_is_paid(self) -> None:
        contract = self._contract(end_date=datetime.date(2026, 9, 30))
        record = self._issued(contract, datetime.date(2026, 9, 1))

        card = self._card()

        assert (card.month, card.state, card.terms[-1], card.foot) == (
            datetime.date(2026, 9, 1),
            "issued",
            dashboard.Term("ended 30 Sep 2026"),
            None,
        )
        assert "ended 30 Sep 2026" in self._page()

        Invoice.objects.filter(pk=record.pk).update(paid_on=datetime.date(2026, 11, 1))

        assert self._cards() == []
        assert "No running contracts." in self._page()

    def test_a_contract_ended_this_month_stays_until_its_last_month_is_over(self) -> None:
        """Ended on 10 November, its October paid: November is its last month, not invoiced yet."""
        contract = self._contract(end_date=datetime.date(2026, 11, 10))
        self._issued(contract, paid_on=datetime.date(2026, 11, 12))

        (card,) = self._cards()

        assert (card.month, card.state) == (OCTOBER, "paid")

    def test_a_month_before_the_first_month_was_handled_elsewhere(self) -> None:
        """Joined in November: October was invoiced elsewhere, so its days are shown, with no Create invoice."""
        self._joined_in(datetime.date(2026, 11, 1))
        contract = self._contract()
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 10, 5), hours=8)

        card = self._card()

        assert (card.state, card.worked, card.off, card.estimate) == ("elsewhere", 21, 1, None)
        assert self._label(card) == "Open calendar"
        body = self._page()
        assert "Handled elsewhere" in body
        assert "worked in October, 1 off" in body
        assert "Not invoiced" not in body

    def test_a_month_before_the_first_month_invoiced_here_shows_its_invoice(self) -> None:
        self._joined_in(datetime.date(2026, 11, 1))
        contract = self._contract()
        record = self._issued(contract)

        card = self._card()

        assert (card.state, card.invoice) == ("issued", record)

    def test_a_contract_ended_before_the_first_month_leaves_at_once(self) -> None:
        self._joined_in(datetime.date(2026, 11, 1))
        self._contract(end_date=datetime.date(2026, 9, 30))

        assert self._cards() == []

    def test_a_draft_in_a_last_month_before_the_first_month_stays(self) -> None:
        """Ended in September, joined in November, with September's draft drawn up here: the card
        stays about the draft until it is issued."""
        self._joined_in(datetime.date(2026, 11, 1))
        contract = self._contract(end_date=datetime.date(2026, 9, 30))
        record = self._invoice(contract, datetime.date(2026, 9, 1))

        card = self._card()

        assert (card.month, card.state, card.invoice) == (datetime.date(2026, 9, 1), "draft", record)

    def test_a_first_month_that_is_the_business_start_leaves_earlier_months_to_invoice(self) -> None:
        """Business and Work Another Day both from November: October was not handled elsewhere, so
        a contract running since January still offers to invoice it."""
        self.seller.taxes_enabled = True
        self.seller.business_started_on = datetime.date(2026, 11, 2)
        self.seller.first_month = datetime.date(2026, 11, 1)
        self.seller.save()
        self._contract()

        assert self._card().state == "not_started"

    def _joined_in(self, first_month: datetime.date) -> None:
        """The seller keeps its taxes here from `first_month`, its business having started in 2025."""
        self.seller.taxes_enabled = True
        self.seller.business_started_on = datetime.date(2025, 6, 2)
        self.seller.first_month = first_month
        self.seller.save()

    def test_an_ended_contract_invoiced_elsewhere_leaves_at_once(self) -> None:
        self._contract(end_date=datetime.date(2026, 9, 30), invoicing_enabled=False)

        assert self._cards() == []

    def test_cards_run_invoiced_then_elsewhere_then_not_started(self) -> None:
        self._contract(name="A later", start_date=datetime.date(2027, 1, 4), end_date=datetime.date(2027, 12, 31))
        self._contract(name="B elsewhere", invoicing_enabled=False)
        self._contract(name="C invoiced")
        self._contract(name="D invoiced")

        assert [card.contract.name for card in self._cards()] == ["C invoiced", "D invoiced", "B elsewhere", "A later"]

    def test_one_invoiced_elsewhere_that_started_after_the_month_stays_with_them(self) -> None:
        self._contract(name="A elsewhere", invoicing_enabled=False, start_date=datetime.date(2026, 11, 2))
        self._contract(name="B invoiced")

        assert [card.contract.name for card in self._cards()] == ["B invoiced", "A elsewhere"]

    def test_contracts_not_started_yet_keep_their_name_order(self) -> None:
        later = {"start_date": datetime.date(2027, 1, 4), "end_date": datetime.date(2027, 12, 31)}
        self._contract(name="A elsewhere", invoicing_enabled=False, **later)
        self._contract(name="B invoiced", **later)

        assert [card.contract.name for card in self._cards()] == ["A elsewhere", "B invoiced"]


class TermsTests(DashboardTestCase):
    def test_the_rate_and_a_near_end_are_said(self) -> None:
        self._contract()

        body = self._page()

        assert '<span class="money">CHF 400.00</span>&nbsp;a day' in body
        assert "ends 31 Dec 2026" in body

    def test_a_recent_start_and_the_seller_where_several_invoice(self) -> None:
        other = Seller.objects.create(user=self.user, name="Lipowa Software", address="ul. Krzywa 2", country="PL")
        self._contract(seller=other, start_date=datetime.date(2026, 10, 1), end_date=datetime.date(2027, 4, 30))

        assert self._card().terms == (
            dashboard.Term("a day", D("400.00"), "CHF"),
            dashboard.Term("Lipowa Software"),
            dashboard.Term("since 1 Oct 2026"),
        )

    def test_one_seller_is_not_named(self) -> None:
        self._contract(end_date=datetime.date(2027, 6, 30))

        assert self._card().terms == (dashboard.Term("a day", D("400.00"), "CHF"),)

    def test_a_contract_invoiced_elsewhere_says_so_in_place_of_its_rate(self) -> None:
        self._contract(invoicing_enabled=False, end_date=datetime.date(2027, 6, 30))

        assert self._card().terms == (dashboard.Term("Invoicing off"),)


class FootTests(DashboardTestCase):
    def test_days_off_left_in_the_year_against_the_limit(self) -> None:
        """2026 has 261 weekdays, 45 of which a 216-day year leaves off; one booked leaves 44."""
        contract = self._contract()
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 2), hours=8)

        assert self._card().foot == dashboard.Foot("Days off left in 2026", "44", of=45, bar=98)

    def test_a_contract_ending_this_year_counts_until_its_end(self) -> None:
        self._contract(end_date=datetime.date(2026, 11, 30))

        foot = self._card().foot

        assert foot is not None
        assert foot.label == "Days off left until 30 Nov 2026"

    def test_more_days_off_than_needed_are_by_how_many_in_red(self) -> None:
        contract = self._contract(max_working_days=260)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 2), hours=8)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 3), hours=4)

        assert self._card().foot == dashboard.Foot("Days off over the limit in 2026", "0.5", over=True, bar=0)
        assert '<strong class="text-red-700">0.5</strong>' in self._page()

    def test_days_with_no_limit_are_the_working_days(self) -> None:
        self._contract(max_working_days=None)

        assert self._card().foot == dashboard.Foot("Working days in 2026", "261")

    def _hours(self, cap: int | None, logged: list[str]) -> dashboard.Foot | None:
        contract = self._contract(unit="hour", max_working_days=None, max_hours_per_month=cap, rate=D("95.00"))
        for day, hours in enumerate(logged, start=2):
            LoggedHours.objects.create(contract=contract, date=datetime.date(2026, 11, day), hours=D(hours))

        return self._card().foot

    def test_hours_left_in_the_month_against_the_limit(self) -> None:
        assert self._hours(160, ["24", "24", "14.5"]) == dashboard.Foot(
            "Hours left in November", "97.5", of=160, bar=61
        )

    def test_hours_past_the_limit_are_by_how_many_in_red(self) -> None:
        assert self._hours(50, ["24", "24", "14.5"]) == dashboard.Foot(
            "Over the limit in November", "12.5 hours", over=True, bar=0
        )

    def test_hours_with_no_limit_are_the_months_hours(self) -> None:
        assert self._hours(None, ["24", "24", "14.5"]) == dashboard.Foot("Hours in November", "62.5")

    def test_a_month_not_invoiced_in_hours_is_counted_in_hours(self) -> None:
        contract = self._contract(unit="hour", max_working_days=None, rate=D("95.00"))
        LoggedHours.objects.create(contract=contract, date=datetime.date(2026, 10, 5), hours=D("7.5"))

        card = self._card()

        assert (card.worked, card.estimate) == (7.5, D("712.50"))
        assert "7.5 hours worked in October" in self._page()

    def test_the_estimate_rounds_as_the_invoice_does(self) -> None:
        """Half an hour at 100.01 is 50.005, which the invoice's line rounds half up."""
        contract = self._contract(unit="hour", max_working_days=None, rate=D("100.01"))
        LoggedHours.objects.create(contract=contract, date=datetime.date(2026, 10, 5), hours=D("0.5"))

        assert self._card().estimate == D("50.01")


class WaitingForPaymentTests(DashboardTestCase):
    def test_unpaid_invoices_are_listed_the_soonest_due_first(self) -> None:
        late = self._issued(self._contract(name="A"), due_date=datetime.date(2026, 11, 5))
        due = self._issued(self._contract(name="B"))
        self._issued(self._contract(name="C"), paid_on=datetime.date(2026, 11, 1))
        self._invoice(self._contract(name="D"))

        waiting = dashboard.waiting_for_payment(self.user, TODAY)

        assert [(row.invoice, row.total, row.late_days, row.days_left) for row in waiting] == [
            (late, D("8800.00"), 11, 0),
            (due, D("8800.00"), 0, 16),
        ]
        body = self._page()
        assert "Waiting for payment" in body
        assert "in 16 days" in body

    def test_nothing_waiting_shows_no_table(self) -> None:
        self._contract()

        assert "Waiting for payment" not in self._page()


class SidebarTests(DashboardTestCase):
    def test_the_dashboard_heads_the_sidebar(self) -> None:
        with today_is(TODAY):
            sections = self.client.get(reverse("contract_list")).context["nav_sections"]

        assert (sections[0]["label"], sections[0]["url"]) == ("Dashboard", reverse("index"))


class TaxesDueTests(TaxpayerTestCase):
    """For a seller whose taxes are kept here: the earliest month still open, and the year's dates."""

    def setUp(self) -> None:
        super().setUp()

        # Poland's holidays move the due dates; the years the dashboard reads have none here.
        for year in range(YEAR - 1, YEAR + 3):
            self.publisher.add_country_year("PL", year)

    def _taxes(self, today: datetime.date) -> dashboard.TaxesDue | None:
        return dashboard.taxes_due(self.user, today)

    def _body(self, today: datetime.date) -> str:
        with today_is(today):
            return " ".join(self.client.get(reverse("index")).content.decode().split())

    def test_the_earliest_open_month_is_offered_once_it_is_over(self) -> None:
        """Nothing recorded as paid since the business started, two years before, so that January is first."""
        today = datetime.date(YEAR + 1, 2, 10)

        taxes = self._taxes(today)

        assert taxes is not None
        (due,) = taxes.months
        assert (due.seller, due.month.year, due.month.month) == (self.seller, YEAR - 1, 1)
        assert due.late_days > 0
        body = self._body(today)
        assert f"January {YEAR - 1} &middot; <span data-unmarked>Sarniecki Software</span>" in body
        assert reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR - 1, "month": 1}) in body

    def test_only_a_late_month_has_a_chip(self) -> None:
        """March, the business's first month, is due by 20 April: on 10 April it is listed with no
        chip, and on 10 May with how many days late it is."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 1)
        self.seller.save()
        self._issued(3)

        on_time = self._body(datetime.date(YEAR, 4, 10))
        late = self._body(datetime.date(YEAR, 5, 10))

        assert "March &middot; <span data-unmarked>Sarniecki Software</span>" in on_time
        assert "chip-due" not in on_time
        assert "chip-overdue" not in on_time
        assert "March &middot; <span data-unmarked>Sarniecki Software</span>" in late
        assert re.search(r'<span class="chip chip-overdue">\d+ days late</span>', late)

    def test_an_account_with_no_contract_is_told_its_taxes_due(self) -> None:
        """Its client set up later: the welcome page still lists the months and dates owed, as the
        dashboard does, beside the first contract to add."""
        today = datetime.date(YEAR + 1, 2, 10)
        self.contract.delete()

        body = self._body(today)

        assert "Add your first contract" in body
        assert "<h2>Taxes due</h2>" in body
        assert f"January {YEAR - 1} &middot; <span data-unmarked>Sarniecki Software</span>" in body
        assert reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR - 1, "month": 1}) in body
        year = YEAR + 1
        assert (f"PIT-28 and JPK_EWP for {year}" if year >= obligations.JPK_EWP_FROM else f"PIT-28 for {year}") in body

    def test_an_account_with_no_contract_and_no_taxes_kept_has_no_taxes_due(self) -> None:
        self.contract.delete()
        self.seller.taxes_enabled = False
        self.seller.save()

        body = self._body(datetime.date(YEAR + 1, 2, 10))

        assert "Add your first contract" in body
        assert "Taxes due" not in body

    def test_transfers_paid_with_the_dra_still_to_file_say_so(self) -> None:
        """A month stays open until its DRA is filed, and its transfers are not asked for twice."""
        today = datetime.date(YEAR + 1, 2, 10)
        first = datetime.date(YEAR - 1, 1, 1)
        enter_bases(first.year)
        january = tax_payments.month_of(self.seller, first.year, first.month)
        assert january is not None
        TaxPayment.objects.create(seller=self.seller, covers=first, paid_on=first, amount=D(1))
        tax_payments.record(self.seller, january, obligations.Kind.SKLADKI, first.isoformat(), None)

        taxes = self._taxes(today)

        assert taxes is not None
        (due,) = taxes.months
        assert (due.month.year, due.month.month) == (YEAR - 1, 1)
        assert (due.ryczalt.is_settled, due.skladki.is_settled) == (True, True)
        body = self._body(today)
        assert "DRA to file" in body
        assert '<div class="text-sm mt-1 text-subtle">paid</div>' in body

    def test_a_ryczalt_risen_after_it_was_paid_is_due_for_the_rest(self) -> None:
        """March's DRA filed and both transfers recorded, the ryczałt at 100.00 less than March now
        owes: March is offered again with the 100.00 left to transfer."""
        today = datetime.date(YEAR, 4, 10)
        march = datetime.date(YEAR, 3, 1)
        enter_bases(YEAR)
        self.seller.business_started_on = march
        self.seller.save()
        self._issued(3)
        due = tax_payments.month_of(self.seller, YEAR, 3)
        assert due is not None
        assert due.tax
        ContributionDeclaration.objects.create(seller=self.seller, month=march, filed_on=march, health=due.health)
        tax_payments.record(self.seller, due, obligations.Kind.SKLADKI, march.isoformat(), None)
        # Read again: składki paid in March come off March's przychód.
        due = tax_payments.month_of(self.seller, YEAR, 3)
        assert due is not None
        assert due.tax
        TaxPayment.objects.create(seller=self.seller, covers=march, paid_on=march, amount=due.tax - 100)

        taxes = self._taxes(today)

        assert taxes is not None
        (owing,) = taxes.months
        assert (owing.month.year, owing.month.month) == (YEAR, 3)
        assert not owing.only_dra
        body = self._body(today)
        assert '<div class="money text-sm mt-1">100.00 left</div>' in body

    def test_each_years_return_and_file_are_one_line_late_once_past(self) -> None:
        """A year before JPK_EWP applies owes the return alone."""
        today = datetime.date(YEAR + 1, 6, 1)
        for year in (YEAR - 1, YEAR):
            enter_revenue(self.seller, datetime.date(year, 3, 31))

        taxes = self._taxes(today)

        assert taxes is not None
        lines = {each.what: each for each in taxes.dates}
        for year in range(YEAR - 1, YEAR + 2):
            what = f"PIT-28 and JPK_EWP for {year}" if year >= obligations.JPK_EWP_FROM else f"PIT-28 for {year}"
            assert what in lines, (what, list(lines))
            on = lines[what].on
            assert on is not None
            assert (lines[what].late_days > 0) == (on < today)
            assert lines[what].sellers == ("Sarniecki Software",)

    def test_holidays_out_of_reach_are_said(self) -> None:
        """The holiday API knows nothing of the years ahead here, so the dates may not have moved off one."""
        today = datetime.date(YEAR + 3, 2, 10)

        with self.assertLogs("wad.services", "WARNING") as logged:
            body = self._body(today)

        assert f"Could not refresh holidays for PL {YEAR + 3}" in " ".join(logged.output)
        assert "A due date that falls on a holiday may be shown too early." in body

    def test_holidays_out_of_reach_are_said_with_no_contract(self) -> None:
        """The welcome page lists the same dates as the dashboard, so it says the same of them."""
        today = datetime.date(YEAR + 3, 2, 10)
        self.contract.delete()

        with self.assertLogs("wad.services", "WARNING") as logged:
            body = self._body(today)

        assert f"Could not refresh holidays for PL {YEAR + 3}" in " ".join(logged.output)
        assert "Add your first contract" in body
        assert "A due date that falls on a holiday may be shown too early." in body

    def test_several_taxpayers_are_named_on_each_line(self) -> None:
        other = Seller.objects.create(
            user=self.user,
            name="Lipowa Software",
            address="ul. Krzywa 2",
            country="PL",
            nip="7010012345",
            business_started_on=datetime.date(YEAR + 1, 1, 1),
            taxes_enabled=True,
        )

        taxes = self._taxes(datetime.date(YEAR + 1, 2, 10))

        assert taxes is not None
        assert taxes.several
        year = YEAR + 1
        what = f"PIT-28 and JPK_EWP for {year}" if year >= obligations.JPK_EWP_FROM else f"PIT-28 for {year}"
        (both,) = [each for each in taxes.dates if each.what == what]
        assert both.sellers == (other.name, "Sarniecki Software")

    def _settle(self, year: int, *, but: int | None = None) -> None:
        """Record a year's return and, for each month but `but`, its DRA and both transfers."""
        TaxReturn.objects.create(
            seller=self.seller, year=year, state=TaxReturn.State.FILED, filed_on=datetime.date(year + 1, 4, 1)
        )
        for number in range(1, 13):
            if number == but:
                continue
            first = datetime.date(year, number, 1)
            ContributionDeclaration.objects.create(seller=self.seller, month=first, filed_on=first)
            ContributionPayment.objects.create(
                seller=self.seller, covers=first, paid_on=first, social=D(1), health=D(1)
            )
            TaxPayment.objects.create(seller=self.seller, covers=first, paid_on=first, amount=D(1))

    def test_a_year_settled_and_filed_is_not_read_again(self) -> None:
        """2019 to 2023 filed, every month recorded, before JPK_EWP applies: 2024 is the first read."""
        today = datetime.date(2026, 2, 10)
        self.seller.business_started_on = datetime.date(2019, 1, 1)
        self.seller.save()
        for year in range(2019, 2024):
            self._settle(year)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2024, 2025, 2026]

        taxes = self._taxes(today)

        assert taxes is not None
        (due,) = taxes.months
        assert (due.month.year, due.month.month) == (2024, 1)
        assert "PIT-28 for 2023" not in [each.what for each in taxes.dates]

    def test_a_settled_year_with_nothing_billed_is_done_without_a_file_until_revenue_is_entered(self) -> None:
        """No JPK_EWP can be produced for it. Revenue entered later brings its date back."""
        year = obligations.JPK_EWP_FROM
        today = datetime.date(year + 1, 2, 10)
        self.seller.business_started_on = datetime.date(year, 1, 1)
        self.seller.save()
        self._settle(year)
        TaxReturn.objects.update(balance=D(0))

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [year + 1]

        enter_revenue(self.seller, datetime.date(year, 12, 31))

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [year, year + 1]

    def test_a_year_whose_return_is_only_produced_is_still_open(self) -> None:
        """A return produced and never filed closes nothing."""
        today = datetime.date(2026, 2, 10)
        self.seller.business_started_on = datetime.date(2022, 1, 1)
        self.seller.save()
        self._settle(2022)
        self._settle(2023)
        TaxReturn.objects.filter(year=2023).update(state=TaxReturn.State.PRODUCED, filed_on=None)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2023, 2024, 2025, 2026]

    def test_a_month_left_open_in_a_filed_year_is_still_offered(self) -> None:
        """The return closes the year's own dates, not its months: a December never recorded comes first."""
        today = datetime.date(2026, 2, 10)
        self.seller.business_started_on = datetime.date(2023, 1, 1)
        self.seller.save()
        self.publisher.add_country_year("PL", 2023)
        self._settle(2023, but=12)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2023, 2024, 2025, 2026]

        taxes = self._taxes(today)

        assert taxes is not None
        (due,) = taxes.months
        assert (due.month.year, due.month.month) == (2023, 12)
        assert "PIT-28 for 2023" not in [each.what for each in taxes.dates]

    def test_what_a_filed_return_leaves_to_pay_is_due_until_recorded_paid(self) -> None:
        """Filing the return settles its own date, not the balance it states: that stays listed,
        late once the return's date has passed, until a payment of it is recorded."""
        TaxReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(YEAR + 1, 2, 15),
            balance=D("1885.00"),
        )
        today = datetime.date(YEAR + 1, 5, 11)
        what = f"PIT-28 payment for {YEAR}"

        taxes = self._taxes(today)

        assert taxes is not None
        (line,) = [each for each in taxes.dates if each.what == what]
        assert line.late_days > 0
        assert what in self._body(today)

        TaxPayment.objects.create(
            seller=self.seller, settles_year=YEAR, paid_on=datetime.date(YEAR + 1, 4, 20), amount=D("1885.00")
        )

        taxes = self._taxes(today)

        assert taxes is not None
        assert what not in [each.what for each in taxes.dates]

    def test_a_filed_year_with_its_balance_unpaid_is_still_read(self) -> None:
        """Every month recorded and the return filed, but what it states to pay not recorded as
        paid: the year stays open, and its payment is still listed years later."""
        today = datetime.date(2026, 2, 10)
        self.seller.business_started_on = datetime.date(2022, 1, 1)
        self.seller.save()
        self._settle(2022)
        self._settle(2023)
        TaxReturn.objects.filter(year=2023).update(balance=D("100.00"))

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2023, 2024, 2025, 2026]
        taxes = self._taxes(today)
        assert taxes is not None
        assert "PIT-28 payment for 2023" in [each.what for each in taxes.dates]

        TaxPayment.objects.create(seller=self.seller, settles_year=2023, paid_on=today, amount=D("100.00"))

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2024, 2025, 2026]

    def test_a_year_filed_by_hand_with_a_balance_worked_out_is_still_read(self) -> None:
        """A return recorded by hand states no balance: one the year works out to keeps the year
        open until a payment of it is recorded, at whatever amount."""
        today = datetime.date(YEAR + 2, 2, 10)
        for year in (YEAR - 1, YEAR):
            self._settle(year)
            Filing.objects.create(
                seller=self.seller,
                year=year,
                xml=b"<JPK_EWP/>",
                xml_sha256="0" * 64,
                produced_at=datetime.datetime(year + 1, 4, 1, tzinfo=datetime.UTC),
                revenue=D(0),
                entry_count=1,
                state=Filing.State.FILED,
                filed_on=datetime.date(year + 1, 4, 1),
            )
        self._issued(3)

        assert YEAR in dashboard.taxed_sellers(self.user, today)[0].open_years

        TaxPayment.objects.create(seller=self.seller, settles_year=YEAR, paid_on=today, amount=D(0))

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [YEAR + 1, YEAR + 2]

    def test_a_past_year_with_no_holidays_kept_has_them_fetched(self) -> None:
        """Its dates move off a holiday as the tax pages' do, however long ago it was."""
        today = datetime.date(2026, 2, 10)
        self.seller.business_started_on = datetime.date(2023, 1, 1)
        self.seller.save()
        self.publisher.add_holiday("PL", datetime.date(2023, 2, 20))

        taxes = self._taxes(today)

        assert taxes is not None
        (due,) = taxes.months
        assert (due.month.year, due.month.month, due.month.due_on) == (2023, 1, datetime.date(2023, 2, 21))
        assert Holiday.objects.filter(country_code="PL", year=2023).exists()

    def test_a_seller_abroad_has_no_taxes(self) -> None:
        self.seller.taxes_enabled = False
        self.seller.save()

        assert self._taxes(datetime.date(YEAR + 1, 2, 10)) is None
