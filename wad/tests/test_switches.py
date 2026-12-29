"""What a seller and a contract say they do here: invoicing, email, and the refusals to issue.

A contract kept for its days off has invoicing off and offers no invoice. A seller that does not
invoice is a name and a country, every contract under it has invoicing off, and its taxes are off.
An invoice is not issued while a party lacks what it states: an address, a Polish seller's NIP,
and for one going to KSeF the seller's token; nor while a line is priced 0. A seller in Poland
invoices no buyer there.
"""

from __future__ import annotations

import datetime
import decimal
import html
import re
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad import notifications
from wad.calendar_utils import today_in_poland
from wad.drafting import month_end
from wad.invoicing import refresh_draft_rates, refresh_drafts
from wad.models import RYCZALT_RATE, Buyer, Contract, Invoice, RegisterEntry, Seller, TimeOff
from wad.notifications import Kind
from wad.tests.factories import (
    chosen_parties,
    draft_form,
    make_buyer,
    make_contract,
    make_seller,
    seal_token,
    store_invoice,
)
from wad.tests.pages import refused, said

if TYPE_CHECKING:
    from wad.dashboard import Card

TODAY = today_in_poland()
# The latest month that is over: this one on its last day, the one before on any other.
LAST_MONTH = (
    TODAY if month_end(TODAY.year, TODAY.month) == TODAY else TODAY.replace(day=1) - datetime.timedelta(days=1)
).replace(day=1)
START = datetime.date(2020, 1, 1)
END = datetime.date(2030, 12, 31)


def _contract_form(contract: Contract, **overrides: str) -> dict[str, str]:
    """The contract's form as it stands, with invoicing and email on, and what a test changes."""
    return {
        "name": contract.name,
        "seller": str(contract.seller.pk),
        "buyer": str(contract.buyer.pk),
        "max_working_days": "200",
        "working_hours_per_day": "8",
        "start_date": START.isoformat(),
        "end_date": END.isoformat(),
        "invoicing_enabled": "1",
        "email_invoices": "1",
        **overrides,
    }


class InvoicingOffTests(TestCase):
    """A contract kept for its days off, invoiced by an agency or elsewhere, offers no invoice."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user, name="Agency", max_working_days=200, start_date=START, end_date=END, invoicing_enabled=False
        )

    def _month(self, name: str) -> str:
        return reverse(name, kwargs={"pk": self.contract.pk, "year": LAST_MONTH.year, "month": LAST_MONTH.month})

    def test_a_contract_with_invoicing_off_offers_no_invoice(self) -> None:
        """No month to invoice on the calendar, no Invoices to list, and none on the Invoices list."""
        summary = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk})).content.decode()
        calendar = self.client.get(reverse("calendar", kwargs={"pk": self.contract.pk})).content.decode()
        listed = self.client.get(reverse("invoices")).content.decode()

        assert "Create invoice" not in summary
        assert reverse("invoice_list", kwargs={"pk": self.contract.pk}) not in calendar
        assert "Create invoice" not in listed

    def test_no_invoice_is_stored_for_it(self) -> None:
        """Create invoice not being offered is not what stops it: the endpoint answers for itself."""
        response = self.client.post(self._month("invoice_create"))

        assert refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk})) == (
            "Not created: invoicing is off for this contract."
        )
        assert not Invoice.objects.exists()

    def test_a_new_contract_has_invoicing_and_email_on(self) -> None:
        body = self.client.get(reverse("contract_create")).content.decode()

        for field in ("invoicing_enabled", "email_invoices"):
            tag = body[body.index(f'id="{field}"') : body.index(">", body.index(f'id="{field}"'))]
            assert "checked" in tag, field

    def test_the_form_turns_it_on_and_off(self) -> None:
        self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), _contract_form(self.contract))
        self.contract.refresh_from_db()
        assert self.contract.invoicing_enabled
        assert self.contract.email_invoices

        form = _contract_form(self.contract)
        del form["invoicing_enabled"], form["email_invoices"]
        self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), form)
        self.contract.refresh_from_db()
        assert not self.contract.invoicing_enabled
        assert not self.contract.email_invoices


class SellerInvoicingOffTests(TestCase):
    """A seller that does not invoice is a name and a country, and invoices none of its contracts."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def test_a_seller_that_does_not_invoice_needs_only_a_name_and_a_country(self) -> None:
        response = self.client.post(reverse("seller_create"), {"name": "Agency work", "country": "PL"})

        assert response.status_code == 302
        seller = Seller.objects.get()
        assert not seller.invoicing_enabled
        assert not seller.taxes_enabled

    def test_one_that_invoices_needs_its_address_and_a_polish_one_its_nip(self) -> None:
        response = self.client.post(
            reverse("seller_create"), {"name": "Sarniecki Software", "country": "PL", "invoicing_enabled": "1"}
        )

        self.assertContains(response, "Enter the address.")
        self.assertContains(response, "Enter the NIP.")
        assert not Seller.objects.exists()

    def test_taxes_off_ask_for_no_business_start(self) -> None:
        """The taxpayer and contributions fields are asked for only while taxes are kept here."""
        data = {
            "name": "Sarniecki Software",
            "country": "PL",
            "invoicing_enabled": "1",
            "address": "ul. X 1",
            "nip": "5206611611",
        }

        self.client.post(reverse("seller_create"), data)
        assert Seller.objects.exists()

        response = self.client.post(reverse("seller_create"), {**data, "taxes_enabled": "1"})
        self.assertContains(response, "Enter the business start date.")

    def test_what_a_switch_turned_off_hides_is_kept(self) -> None:
        """The form stops sending a hidden block's fields, and what is not sent is left as stored."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            country="PL",
            address="ul. X 1",
            nip="5206611611",
            pesel="85031401237",
            business_started_on=datetime.date(2024, 1, 1),
            taxes_enabled=True,
        )

        self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}), {"name": "Sarniecki Software", "country": "PL"}
        )

        seller.refresh_from_db()
        assert (seller.invoicing_enabled, seller.taxes_enabled) == (False, False)
        assert (seller.address, seller.nip, seller.pesel) == ("ul. X 1", "5206611611", "85031401237")
        assert seller.business_started_on == datetime.date(2024, 1, 1)

    def test_the_form_disables_what_a_switch_hides(self) -> None:
        """A field out of sight is disabled rather than only hidden, so its constraints cannot stop
        the form; the computed mikrorachunek is no field at all, and the tax forms not built are
        choices tagged Soon that cannot be made."""
        body = self.client.get(reverse("seller_create")).content.decode()

        assert "field.disabled = field.closest('[hidden]') !== null;" in body
        assert 'name="mikrorachunek"' not in body
        assert body.count('aria-disabled="true">') == 2
        assert body.count('<span class="soon">Soon</span>') == 2

    def test_a_refused_save_shows_the_elections_it_did_not_send_as_stored(self) -> None:
        """With taxes off the form sends no elections, so a refused save must not show them unticked."""
        seller = Seller.objects.create(
            user=self.user, name="Sarniecki Software", country="PL", ulga_na_start=True, chorobowe=True
        )

        response = self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}),
            {
                "name": "Sarniecki Software",
                "country": "PL",
                "invoicing_enabled": "1",
                "address": "ul. X 1",
                "nip": "123",
            },
        )
        body = response.content.decode()

        assert "Enter a valid NIP: 10 digits." in body
        for field, ticked in (("ulga_na_start", True), ("preferential_contributions", False), ("chorobowe", True)):
            tag = body[body.index(f'id="{field}"') : body.index(">", body.index(f'id="{field}"'))]
            assert ("checked" in tag) is ticked, field

    def test_taxes_are_stored_off_without_invoicing(self) -> None:
        """The box is greyed then, and the server stores it off whatever is submitted, without
        checking the taxpayer fields it would otherwise ask for."""
        response = self.client.post(
            reverse("seller_create"),
            {"name": "Sarniecki Software", "country": "PL", "taxes_enabled": "1", "zus_account": "not an account"},
        )

        assert response.status_code == 302
        seller = Seller.objects.get()
        assert (seller.invoicing_enabled, seller.taxes_enabled) == (False, False)
        assert seller.zus_account == ""

    def test_turning_invoicing_off_turns_taxes_off_and_keeps_what_was_entered(self) -> None:
        """The tax fields and the contract's rate stay as stored, for when both are turned on again."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            country="PL",
            address="ul. X 1",
            nip="5206611611",
            pesel="85031401237",
            business_started_on=datetime.date(2024, 1, 1),
            zus_account="06600000020260015206611611",
            chorobowe=True,
            taxes_enabled=True,
        )
        contract = make_contract(
            self.user,
            seller=seller,
            name="Rated",
            max_working_days=200,
            start_date=START,
            end_date=END,
            ryczalt_rate=decimal.Decimal("8.50"),
        )

        self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}),
            {"name": "Sarniecki Software", "country": "PL", "taxes_enabled": "1"},
        )

        seller.refresh_from_db()
        contract.refresh_from_db()
        assert (seller.invoicing_enabled, seller.taxes_enabled) == (False, False)
        assert (seller.nip, seller.pesel, seller.zus_account, seller.chorobowe) == (
            "5206611611",
            "85031401237",
            "06600000020260015206611611",
            True,
        )
        assert seller.business_started_on == datetime.date(2024, 1, 1)
        assert contract.ryczalt_rate == decimal.Decimal("8.50")

    def test_the_form_greys_taxes_while_invoicing_is_off(self) -> None:
        """Off and greyed, with the reason beside it, as a contract's Enable invoicing is under a
        seller that does not invoice."""
        body = self.client.get(reverse("seller_create")).content.decode()

        assert "if (!invoicing.checked) taxes.checked = false;" in body
        assert "taxes.disabled ||= !invoicing.checked;" in body
        taxes = body[body.index('id="taxes_enabled"') :]
        assert taxes.index('<span class="reason">Requires invoicing.</span>') < taxes.index("data-taxes")

    def test_turning_it_off_turns_its_contracts_off(self) -> None:
        contract = make_contract(self.user, name="Agency", max_working_days=200, start_date=START, end_date=END)

        self.client.post(reverse("seller_edit", kwargs={"pk": contract.seller.pk}), {"name": "Seller", "country": "NL"})

        contract.refresh_from_db()
        assert not contract.invoicing_enabled

    def test_a_contract_under_it_cannot_turn_invoicing_on(self) -> None:
        """The box is greyed under it, and the server stores it off whatever is submitted."""
        seller = make_seller(self.user)
        seller.invoicing_enabled = False
        seller.save()
        contract = make_contract(
            self.user,
            seller=seller,
            name="Agency",
            max_working_days=200,
            start_date=START,
            end_date=END,
            invoicing_enabled=False,
        )

        self.client.post(reverse("contract_settings", kwargs={"pk": contract.pk}), _contract_form(contract))
        body = self.client.get(reverse("contract_settings", kwargs={"pk": contract.pk})).content.decode()

        contract.refresh_from_db()
        assert not contract.invoicing_enabled
        option = body[body.index(f'value="{seller.pk}"') :].split(">", 1)[0]
        assert "data-invoicing" not in option

    def test_a_buyers_address_is_optional(self) -> None:
        """Only an invoice needs it, and one is not issued without it."""
        response = self.client.post(reverse("buyer_create"), {"name": "Muster AG", "country": "CH", "type": "business"})

        assert response.status_code == 302
        assert Buyer.objects.get().address == ""


class TaxedSellerTests(TestCase):
    """Every contract of a seller whose taxes are kept here is invoiced, so all of its revenue reaches the register."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            country="PL",
            address="ul. X 1",
            nip="5206611611",
            business_started_on=datetime.date(2024, 1, 1),
        )

    def _contract(self) -> Contract:
        return make_contract(
            self.user,
            seller=self.seller,
            name="Agency",
            max_working_days=200,
            start_date=START,
            end_date=END,
            invoicing_enabled=False,
            ryczalt_rate=decimal.Decimal("12.00"),
        )

    def _turn_taxes_on(self) -> None:
        self.client.post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            {
                "name": "Sarniecki Software",
                "country": "PL",
                "invoicing_enabled": "1",
                "address": "ul. X 1",
                "nip": "5206611611",
                "taxes_enabled": "1",
                "business_started_on": "2024-01-01",
                "first_month_month": "1",
                "first_month_year": "2024",
            },
        )

    def test_a_contract_under_it_cannot_turn_invoicing_off(self) -> None:
        """The box is on and greyed under it, and the server stores it on whatever is submitted."""
        self.seller.taxes_enabled = True
        self.seller.save()
        contract = self._contract()
        form = _contract_form(contract, ryczalt_rate="12.00")
        del form["invoicing_enabled"]

        self.client.post(reverse("contract_settings", kwargs={"pk": contract.pk}), form)
        body = self.client.get(reverse("contract_settings", kwargs={"pk": contract.pk})).content.decode()

        contract.refresh_from_db()
        assert contract.invoicing_enabled
        option = body[body.index(f'value="{self.seller.pk}"') :].split(">", 1)[0]
        assert "data-taxes" in option

    def test_turning_taxes_on_turns_its_contracts_invoicing_on(self) -> None:
        contract = self._contract()

        self._turn_taxes_on()

        contract.refresh_from_db()
        assert contract.invoicing_enabled

    def test_the_year_counts_invoices_issued_before_taxes_at_the_rate_the_contract_has_by_then(self) -> None:
        """Turning taxes on gives the contract the usual rate, which its form can still change first."""
        contract = self._contract()
        Contract.objects.filter(pk=contract.pk).update(ryczalt_rate=None)
        invoice = store_invoice(contract, month=LAST_MONTH)
        issued = Invoice.objects.filter(pk=invoice.pk)
        issued.update(state=Invoice.State.ACCEPTED, revenue_pln=decimal.Decimal("40000.00"))

        self._turn_taxes_on()

        contract.refresh_from_db()
        assert contract.ryczalt_rate == RYCZALT_RATE
        assert issued.get().ryczalt_rate is None

        Contract.objects.filter(pk=contract.pk).update(ryczalt_rate=decimal.Decimal("8.50"))
        year = {"pk": self.seller.pk, "year": LAST_MONTH.year}
        for page in (reverse("obligations", kwargs=year), reverse("month", kwargs={**year, "month": LAST_MONTH.month})):
            with self.subTest(page=page):
                issued.update(ryczalt_rate=None)

                assert self.client.get(page).context["schedule"].revenue == decimal.Decimal("40000.00")
                assert issued.get().ryczalt_rate == decimal.Decimal("8.50")

    def test_without_taxes_a_contract_may_turn_invoicing_off(self) -> None:
        """Only a taxed seller holds the box on."""
        contract = self._contract()
        contract.invoicing_enabled = True
        contract.save()
        form = _contract_form(contract)
        del form["invoicing_enabled"]

        self.client.post(reverse("contract_settings", kwargs={"pk": contract.pk}), form)
        body = self.client.get(reverse("contract_settings", kwargs={"pk": contract.pk})).content.decode()

        contract.refresh_from_db()
        assert not contract.invoicing_enabled
        option = body[body.index(f'value="{self.seller.pk}"') :].split(">", 1)[0]
        assert "data-taxes" not in option

    def test_the_contract_form_says_why_the_box_is_held_on(self) -> None:
        body = self.client.get(reverse("contract_create")).content.decode()
        script = (settings.BASE_DIR / "static" / "js" / "contract-form.js").read_text()

        assert '<span class="reason" id="invoicing-reason"></span>' in body
        assert "contract-form" in body
        assert "if (required) invoicing.checked = true;" in script
        assert "'The seller has taxes enabled.'" in script


class IssueRefusalTests(TestCase):
    """An invoice is refused while what it states is missing, each named."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def _draft(self, seller: Seller, buyer: Buyer) -> Invoice:
        contract = make_contract(
            self.user, seller=seller, buyer=buyer, name="Work", max_working_days=200, start_date=START, end_date=END
        )

        return store_invoice(contract, month=LAST_MONTH)

    def _issue(self, record: Invoice):  # noqa: ANN202
        return self.client.post(reverse("invoice_mark_issued", kwargs={"pk": record.pk}))

    def _detail(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def test_an_invoice_is_refused_while_a_party_has_no_address(self) -> None:
        seller = make_seller(self.user)
        seller.address = ""
        seller.save()
        buyer = make_buyer(self.user)
        buyer.address = ""
        buyer.save()
        record = self._draft(seller, buyer)

        response = self._issue(record)

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue") == (
            "Not issued: the seller has no address. The buyer has no address."
        )
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        page = self._detail(record)
        assert "The seller has no address. The buyer has no address." in page
        assert 'data-opens="issue-dialog"' not in page

    def test_it_is_issued_once_the_address_is_added_and_the_invoice_saved_again(self) -> None:
        """Saving the invoice copies the parties as they are, as saving a party does."""
        buyer = make_buyer(self.user)
        buyer.address = ""
        buyer.save()
        record = self._draft(make_seller(self.user), buyer)
        buyer.address = "Bahnhofstrasse 1\n8001 Zurich"
        buyer.save()

        assert refused(self._issue(record), to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")
        self.client.post(reverse("invoice_edit", kwargs={"pk": record.pk}), draft_form(record))

        assert self._issue(record).status_code == 302
        record.refresh_from_db()
        assert record.state == Invoice.State.ISSUED

    def test_a_polish_seller_without_a_nip_is_refused(self) -> None:
        seller = make_seller(self.user, "PL")
        seal_token(seller, "tok")
        buyer = make_buyer(self.user)
        buyer.is_business = True
        buyer.save()
        record = self._draft(seller, buyer)

        response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")
            == "Not sent: the seller has no NIP."
        )

    def _without_a_number(self, country: str, *, business: bool | None) -> Invoice:
        """A Polish seller's draft to a buyer without a tax number, nothing else missing."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seal_token(seller, "tok")
        buyer = make_buyer(self.user, country)
        buyer.is_business = business
        buyer.save()

        return self._draft(seller, buyer)

    def _held_up(self, record: Invoice, reason: str) -> None:
        """Assert a draft can be neither sent nor marked as issued, its page saying why and where to fix it."""
        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        body = self._detail(record)
        sent = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        issued = self._issue(record)

        assert f'<p class="notice">{reason}</p>' in body
        assert reverse("buyer_edit", kwargs={"pk": record.buyer_id}) in body
        assert 'data-opens="send-dialog"' not in body
        assert 'data-opens="issue-dialog"' not in body
        assert refused(sent, to=page, field="issue") == f"Not sent: {reason[0].lower()}{reason[1:]}"
        assert refused(issued, to=page, field="issue") == "Not issued: this invoice is issued by sending it to KSeF."
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT

    def test_a_buyer_nothing_says_is_a_business_is_never_issued_outside_ksef(self) -> None:
        """Stored without a tax number before it was asked: it may be a company, whose invoice has to
        go to KSeF, so the draft waits for the answer."""
        for country in ("US", "DE"):
            with self.subTest(country):
                self._held_up(
                    self._without_a_number(country, business=None),
                    "Choose whether the buyer is a business or a private person.",
                )

    def test_a_token_is_asked_for_only_once_the_buyer_is_a_business(self) -> None:
        """A private person's invoice needs none, so the type comes first."""
        record = self._without_a_number("US", business=None)
        Seller.objects.update(ksef_token_sealed=b"")
        unanswered = self._detail(record)

        Buyer.objects.update(is_business=True)
        refresh_drafts(Buyer.objects.get(pk=record.buyer_id))

        assert '<p class="notice">Choose whether the buyer is a business or a private person.</p>' in unanswered
        assert '<p class="notice">The seller has no KSeF token.</p>' in self._detail(record)

    def test_a_business_in_the_eu_needs_its_vat_number(self) -> None:
        self._held_up(self._without_a_number("DE", business=True), "The buyer has no VAT number.")

    def test_a_business_outside_the_eu_goes_to_ksef_without_a_number(self) -> None:
        body = self._detail(self._without_a_number("US", business=True))

        assert 'data-opens="send-dialog"' in body
        assert '<p class="notice">' not in body

    def test_a_polish_seller_without_a_token_is_refused_by_ksef_sending(self) -> None:
        """An invoice to a business goes to KSeF, which takes the seller's token."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seller.save()
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.789"
        buyer.save()
        record = self._draft(seller, buyer)

        sent = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        issued = self._issue(record)

        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert refused(sent, to=page, field="issue") == "Not sent: the seller has no KSeF token."
        assert refused(issued, to=page, field="issue") == "Not issued: this invoice is issued by sending it to KSeF."

    def _ksef_draft(self, lines: list[tuple[str, decimal.Decimal, decimal.Decimal]]) -> Invoice:
        """A draft that goes to KSeF with nothing missing, billing these lines."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seal_token(seller, "tok")
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.789"
        buyer.save()
        contract = make_contract(
            self.user, seller=seller, buyer=buyer, name="Work", max_working_days=200, start_date=START, end_date=END
        )

        return store_invoice(contract, month=LAST_MONTH, lines=lines)

    def test_a_line_priced_0_is_refused_named(self) -> None:
        """A placeholder price would be charged as 0, and an issued invoice is only undone by a
        correction. Its page says which line, sends to the form, and offers no way to issue it."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))
        record.lines.update(unit_net_price=0)

        response = self._issue(record)

        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert refused(response, to=page, field="issue") == (
            'Not issued: the line "Software development services" has a price of 0.'
        )
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        body = self._detail(record)
        assert '<p class="notice">The line &quot;Software development services&quot; has a price of 0.</p>' in body
        edit = reverse("invoice_edit", kwargs={"pk": record.pk})
        assert f'<a href="{edit}" class="btn btn-primary self-start">Edit</a>' in body
        assert 'data-opens="issue-dialog"' not in body

    def test_every_line_priced_0_is_named(self) -> None:
        record = self._ksef_draft(
            [
                ("Development", decimal.Decimal(18), decimal.Decimal("800.00")),
                ("Travel", decimal.Decimal(1), decimal.Decimal(0)),
                ("Hotel", decimal.Decimal(2), decimal.Decimal(0)),
                ("Parking", decimal.Decimal(1), decimal.Decimal(0)),
            ]
        )

        response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue") == (
            'Not sent: the lines "Travel", "Hotel" and "Parking" have a price of 0.'
        )

    def test_a_line_with_a_quantity_of_0_is_refused_named(self) -> None:
        """As a month with nothing worked starts, and FA(3) cannot state it."""
        record = self._ksef_draft([("Development", decimal.Decimal(0), decimal.Decimal("800.00"))])

        response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

        reason = 'line "Development" has a quantity of 0.'
        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert refused(response, to=page, field="issue") == f"Not sent: the {reason}"
        assert f"The {reason}".replace('"', "&quot;") in self._detail(record)

    def test_a_draft_with_an_unfinished_line_is_neither_sent_nor_rehearsed(self) -> None:
        for description, reason in (
            ("Development", 'the line "Development" has a price of 0.'),
            ("", "line 1 has no description or price."),
        ):
            with self.subTest(description=description):
                self._assert_not_sent(
                    self._ksef_draft([(description, decimal.Decimal(18), decimal.Decimal(0))]), reason
                )

    def _assert_not_sent(self, record: Invoice, reason: str) -> None:
        """Neither Send nor Test in KSeF demo takes the draft, and its page offers neither."""

        sent = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        rehearsed = self.client.post(
            reverse("invoice_rehearse_stored", kwargs={"pk": record.pk}),
            '{"ksef_token": "demo"}',
            content_type="application/json",
        )

        assert refused(sent, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue") == (
            f"Not sent: {reason}"
        )
        assert rehearsed.status_code == 409
        assert rehearsed.json() == {"error": f"Not sent to demo: {reason}"}
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        body = self._detail(record)
        assert 'data-opens="send-dialog"' not in body
        assert "data-rehearsal=" not in body

    def test_a_ready_invoice_goes_to_ksef_with_no_switch_to_stop_it(self) -> None:
        """Nothing missing, its page offers sending to KSeF and nothing else to issue it with."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seal_token(seller, "tok")
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.789"
        buyer.save()
        record = self._draft(seller, buyer)

        page = self._detail(record)

        assert 'data-opens="send-dialog"' in page
        assert 'data-opens="issue-dialog"' not in page
        assert '<p class="notice">' not in page


class PolishBuyerTests(TestCase):
    """An active VAT payer invoices a buyer in Poland as any other, with 23% VAT, but for a month whose
    invoice is in the register already."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        self.seller = make_seller(self.user, "PL")
        self.seller.nip = "5206611611"
        self.seller.vat_registered_from = START
        seal_token(self.seller, "tok")
        self.buyer = make_buyer(self.user, "PL")
        self.buyer.tax_id = "7783142084"
        self.buyer.save()

    def _contract(self) -> Contract:
        return make_contract(
            self.user,
            seller=self.seller,
            buyer=self.buyer,
            name="Wielkopolskie",
            max_working_days=200,
            start_date=START,
            end_date=END,
        )

    def _new_contract(self, **overrides: str | None):  # noqa: ANN202
        """Create a contract with these parties, invoiced and emailed, as changed; a box changed to
        None left unticked."""
        form = {
            "name": "Wielkopolskie",
            "seller": str(self.seller.pk),
            "buyer": str(self.buyer.pk),
            "max_working_days": "200",
            "working_hours_per_day": "8",
            "start_date": START.isoformat(),
            "end_date": END.isoformat(),
            "invoicing_enabled": "1",
            "email_invoices": "1",
            **overrides,
        }

        return self.client.post(
            reverse("contract_create"), {field: value for field, value in form.items() if value is not None}
        )

    def test_saving_the_contract_warns_of_nothing(self) -> None:
        """Created and saved again."""
        created = self._new_contract()
        contract = Contract.objects.get()
        form = _contract_form(contract)
        saved = self.client.post(reverse("contract_settings", kwargs={"pk": contract.pk}), form)

        assert said(created) == ["Contract created."]
        assert said(saved) == ["Contract saved."]

    def test_a_contract_not_invoiced_here_is_saved_without_it(self) -> None:
        response = self._new_contract(invoicing_enabled=None)

        assert said(response) == ["Contract created."]
        assert not Contract.objects.get().invoicing_enabled

    def test_a_seller_elsewhere_invoices_a_buyer_in_poland(self) -> None:
        """No Polish VAT arises for a seller established in another country."""
        self.seller.country = "NL"
        self.seller.save()

        assert said(self._new_contract()) == ["Contract created."]
        assert not Contract.objects.get().domestic

    def test_its_months_are_offered(self) -> None:
        contract = self._contract()

        response = self.client.get(reverse("index"))
        summary = self.client.get(reverse("monthly_summary", kwargs={"pk": contract.pk}))

        assert [card.state for card in response.context["cards"]] == ["not_started"]
        for page in (response, summary):
            self.assertContains(page, "Create invoice")

    def test_a_months_invoice_charges_vat(self) -> None:
        contract = self._contract()

        self.client.post(
            reverse("invoice_create", kwargs={"pk": contract.pk, "year": LAST_MONTH.year, "month": LAST_MONTH.month})
        )

        assert Invoice.objects.get().vat_treatment == "23"

    def test_an_exempt_seller_is_told_what_the_exemption_and_ryczalt_leave_out(self) -> None:
        """Each links to its part of the guide. What concerns ryczałt only where it is worked out here."""
        self.seller.vat_registered_from = None
        self.seller.save()
        exempt, employee = (
            f'<a href="/guide/starting-a-jdg/#{part}" class="link">More in the guide</a>'
            for part in ("vat-exempt", "ryczalt")
        )

        response = self._new_contract()
        created = self.client.get(response["Location"]).content.decode()
        self._keep_taxes()
        contract = Contract.objects.get()
        settings = reverse("contract_settings", kwargs={"pk": contract.pk})
        response = self.client.post(settings, _contract_form(contract, ryczalt_rate="12.00"))
        saved = self.client.get(response["Location"]).content.decode()

        assert "can't be issued here" not in created + saved
        assert (exempt in created, employee in created) == (True, False)
        assert (exempt in saved, employee in saved) == (True, True)

    def test_a_contract_at_the_construction_rate_is_told_to_invoice_elsewhere(self) -> None:
        """Where its seller charges VAT by the contract's end, not where it is exempt."""
        contract = self._contract()
        self._keep_taxes()
        settings = reverse("contract_settings", kwargs={"pk": contract.pk})
        refusal = (
            "Invoices with 23% VAT at the 5.5% ryczałt rate can't be issued here. "
            "Issue them elsewhere, then add each on the Register tab."
        )

        for registered, rate, warned in (
            (START, "5.50", True),
            (END, "5.50", True),
            (START, "12.00", False),
            (None, "5.50", False),
        ):
            with self.subTest(registered=registered, rate=rate):
                Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=registered)
                saved = self.client.post(settings, _contract_form(contract, ryczalt_rate=rate))
                assert (refusal in said(saved)) is warned

    def test_the_dashboard_asks_for_a_construction_invoice_in_the_register(self) -> None:
        """Rather than its draft, from before the contract was at the rate, and after the contract ended too,
        until the invoice is there. A last month without work has none."""
        contract = self._contract()
        self._keep_taxes()
        store_invoice(contract, month=LAST_MONTH, currency="PLN")
        last_day = LAST_MONTH.replace(day=28)

        for ends, after in ((END, ["registered"]), (last_day, [])):
            with self.subTest(ends=ends):
                Contract.objects.filter(pk=contract.pk).update(end_date=ends, ryczalt_rate="12.00")
                refresh_draft_rates(Contract.objects.get(pk=contract.pk))
                assert [card.state for card in self._cards()] == ["draft"]

                Contract.objects.filter(pk=contract.pk).update(ryczalt_rate="5.50")
                refresh_draft_rates(Contract.objects.get(pk=contract.pk))
                (card,) = self._cards()
                assert card.action is not None
                assert (card.state, card.action.label) == ("elsewhere", "Add invoice to register")
                assert not [each for each in notifications.current(self.user, TODAY) if each.kind == Kind.UNISSUED]

                entry = self._entry(revenue_date=last_day, rate=decimal.Decimal("5.50"))
                assert [card.state for card in self._cards()] == after
                entry.delete()

        Contract.objects.filter(pk=contract.pk).update(start_date=LAST_MONTH, end_date=LAST_MONTH)
        TimeOff.objects.create(contract=contract, date=LAST_MONTH, hours=8)
        assert self._cards() == []

    def test_an_ended_untracked_contract_s_construction_draft_keeps_asking_for_the_register(self) -> None:
        """Its last month over a month ago. Without a draft, nothing says that month is to be invoiced."""
        contract = self._contract()
        self._keep_taxes()
        last_day = LAST_MONTH - datetime.timedelta(days=1)
        month = last_day.replace(day=1)
        Contract.objects.filter(pk=contract.pk).update(end_date=last_day, unit="none", ryczalt_rate="5.50")
        assert self._cards() == []

        contract.refresh_from_db()
        draft = store_invoice(contract, month=month, currency="PLN")
        (card,) = self._cards()
        assert card.action is not None
        assert (card.month, card.action.label) == (month, "Add invoice to register")

        self._entry(revenue_date=last_day, rate=decimal.Decimal("5.50"))
        assert self._cards() == []
        RegisterEntry.objects.all().delete()
        draft.delete()
        assert self._cards() == []

    def _cards(self) -> list[Card]:
        return self.client.get(reverse("index")).context["cards"]

    def test_the_dashboard_says_the_month_is_in_the_register_once_its_invoice_is(self) -> None:
        """An invoice dated in the month, to the contract's buyer, however its NIP is typed or
        pasted. Another buyer's, one naming no buyer, one with a tax ID that leaves nothing
        of a NIP, a correction lowering one, or another month's is not the month's invoice."""
        self._contract()
        self._keep_taxes()
        day = LAST_MONTH.replace(day=28)
        others = (
            {"buyer_tax_id": "5206611611"},
            # Normalised to nothing, as a full-width digit is: a tax ID typed in, so a buyer named.
            {"buyer_tax_id": "\N{FULLWIDTH DIGIT FIVE}"},
            {"buyer_country": "DE", "buyer_tax_id": ""},
            {"buyer_country": "", "buyer_tax_id": ""},
            {"amount": decimal.Decimal("-100.00")},
            {"revenue_date": LAST_MONTH - datetime.timedelta(days=1)},
        )
        for fields in others:
            with self.subTest(**{name: str(value) for name, value in fields.items()}):
                entry = self._entry(**{"revenue_date": day, **fields})
                dashboard = self.client.get(reverse("index")).content.decode()
                entry.delete()

                assert "Create invoice" in dashboard
                assert "In register" not in dashboard

        typed = ({"buyer_tax_id": "PL 778-314-20-84"}, {"buyer_tax_id": "778\u2011314\u201120\u201184"})
        for fields in typed:
            with self.subTest(**fields):
                entry = self._entry(revenue_date=day, **fields)
                dashboard = self.client.get(reverse("index")).content.decode()
                entry.delete()

                assert "Create invoice" not in dashboard
                assert '<span class="chip chip-paid">In register</span>' in dashboard
                assert "Open calendar" in dashboard

    def _keep_taxes(self) -> None:
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()

    def _entry(self, **fields: object) -> RegisterEntry:
        """An invoice issued elsewhere, added on the Register tab, to the contract's buyer."""
        return RegisterEntry.objects.create(
            seller=self.seller,
            **{
                "issued_elsewhere": True,
                "entered_on": fields["revenue_date"],
                "document": "12/2026",
                "buyer_country": "PL",
                "buyer_tax_id": "7783142084",
                "amount": decimal.Decimal("6800.00"),
                "rate": decimal.Decimal("12.00"),
                **fields,
            },
        )

    def test_a_draft_can_be_sent_once_the_buyer_has_a_nip(self) -> None:
        for tax_id, ready in (("", False), ("7783142084", True)):
            with self.subTest(tax_id=tax_id):
                self.buyer.tax_id = tax_id
                self.buyer.save()
                record = store_invoice(self._contract(), month=LAST_MONTH, currency="PLN")
                Invoice.objects.filter(pk=record.pk).update(
                    account_holder="Seller", iban="PL61109010140000071219812874"
                )
                record.lines.update(description="Services")

                body = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

                assert "elsewhere" not in body
                assert ("The buyer has no NIP." in body, 'data-opens="send-dialog"' in body) == (not ready, ready)


class PrivateBuyerTests(TestCase):
    """An invoice from a seller in Poland to a private person anywhere is refused, as the sale is usually
    taxed in Poland. The contract is kept for its calendar, its months invoiced elsewhere, and every step
    that meets one says so in the same words, saving the contract first."""

    REASON = "Invoices to private persons can't be issued here."

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        self.seller = make_seller(self.user, "PL")
        self.seller.nip = "5206611611"
        seal_token(self.seller, "tok")
        self.buyer = make_buyer(self.user, "US")
        self.buyer.is_business = False
        self.buyer.save()
        self.contract = make_contract(
            self.user,
            seller=self.seller,
            buyer=self.buyer,
            name="Work",
            max_working_days=200,
            start_date=START,
            end_date=END,
        )

    def test_saving_the_contract_says_so(self) -> None:
        saved = self.client.post(
            reverse("contract_settings", kwargs={"pk": self.contract.pk}), _contract_form(self.contract)
        )

        assert said(saved) == ["Contract saved.", self.REASON]

    def test_a_seller_whose_taxes_are_kept_here_is_told_to_add_them_to_the_register(self) -> None:
        """An invoice issued elsewhere from the first month on counts once it is added there."""
        self._keep_taxes()

        saved = self.client.post(
            reverse("contract_settings", kwargs={"pk": self.contract.pk}),
            _contract_form(self.contract, ryczalt_rate="12.00"),
        )

        assert said(saved) == [
            "Contract saved.",
            f"{self.REASON} Issue them elsewhere, then add each on the Register tab.",
        ]

    def test_no_month_is_drawn_up(self) -> None:
        response = self.client.post(
            reverse(
                "invoice_create",
                kwargs={"pk": self.contract.pk, "year": LAST_MONTH.year, "month": LAST_MONTH.month},
            )
        )

        assert refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk})) == (
            "Not created: invoices to private persons can't be issued here."
        )
        assert not Invoice.objects.exists()

    def test_a_draft_says_so_and_is_neither_sent_rehearsed_nor_issued(self) -> None:
        """One drawn up before its buyer was said to be a private person."""
        record = store_invoice(self.contract, month=LAST_MONTH)
        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        reason = "invoices to private persons can't be issued here."

        body = self.client.get(page).content.decode()
        sent = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        rehearsed = self.client.post(
            reverse("invoice_rehearse_stored", kwargs={"pk": record.pk}),
            '{"ksef_token": "demo"}',
            content_type="application/json",
        )
        issued = self.client.post(reverse("invoice_mark_issued", kwargs={"pk": record.pk}))

        assert f'<p class="notice">{html.escape(self.REASON)} Issue this one elsewhere.</p>' in body
        for dialog in ('data-opens="send-dialog"', "data-rehearsal=", 'data-opens="issue-dialog"'):
            assert dialog not in body
        assert refused(sent, to=page, field="issue") == f"Not sent: {reason}"
        assert rehearsed.json() == {"error": f"Not sent to demo: {reason}"}
        assert refused(issued, to=page, field="issue") == f"Not issued: {reason}"
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT

    def test_a_draft_goes_to_the_register_where_taxes_are_kept_here(self) -> None:
        self.seller.taxes_enabled = True
        self.seller.save()
        record = store_invoice(self.contract, month=LAST_MONTH)

        body = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "Issue this one elsewhere, then add it on the Register tab." in body

    def test_its_months_are_invoiced_elsewhere(self) -> None:
        """No Create invoice on the dashboard, the calendar or the Invoices list: the dashboard's card
        leads to the calendar, with no chip, as it is so for good. A draft of the month is left to the
        Invoices list, with no reminder of it."""
        record = store_invoice(self.contract, month=LAST_MONTH)

        response = self.client.get(reverse("index"))
        dashboard = response.content.decode()
        summary = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk})).content.decode()
        listed = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).content.decode()

        assert [card.state for card in response.context["cards"]] == ["unissuable"]
        assert ">Open calendar</a>" in dashboard
        for absent in ("Handled elsewhere", "Review and send"):
            assert absent not in dashboard
        for page in (dashboard, summary, listed):
            assert "Create invoice" not in page
        assert reverse("invoice_detail", kwargs={"pk": record.pk}) in listed
        assert not [each for each in notifications.current(self.user, TODAY) if each.kind == Kind.UNISSUED]

    def test_the_dashboard_keeps_an_invoice_issued_before_the_buyer_was_said_to_be_one(self) -> None:
        """A later draft of the month is passed over for it, and the card stays about it."""
        self.buyer.is_business = True
        self.buyer.save()
        issued = store_invoice(self.contract, month=LAST_MONTH)
        Invoice.objects.filter(pk=issued.pk).update(state=Invoice.State.ISSUED)
        store_invoice(self.contract, month=LAST_MONTH)
        # Saved as its form saves it, which copies it onto the draft.
        self.buyer.is_business = False
        self.buyer.save()
        refresh_drafts(self.buyer)

        (card,) = self.client.get(reverse("index")).context["cards"]

        assert (card.state, card.invoice) == ("issued", issued)

    def test_a_contract_moved_to_one_keeps_its_draft_on_the_dashboard(self) -> None:
        """Its draft still names the business, so it can be issued, and the card stays about it."""
        self._move(make_buyer(self.user, "DE"))
        record = store_invoice(self.contract, month=LAST_MONTH)
        self._move(self.buyer)

        (card,) = self.client.get(reverse("index")).context["cards"]

        assert (card.state, card.invoice) == ("draft", record)

    def test_a_contract_moved_to_a_business_keeps_its_draft_on_the_dashboard(self) -> None:
        """Its draft still names the private person, so the card shows it, whose page says why it can't
        be issued, rather than offer a Create invoice that would reopen it."""
        record = store_invoice(self.contract, month=LAST_MONTH)
        self._move(make_buyer(self.user, "DE"))

        response = self.client.get(reverse("index"))

        (card,) = response.context["cards"]
        assert card.invoice == record
        self.assertNotContains(response, "Create invoice")

    def _move(self, buyer: Buyer) -> None:
        self.contract.buyer = buyer
        self.contract.save()

    def _keep_taxes(self) -> None:
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()

    def test_the_dashboard_offers_to_add_the_month_to_the_register_where_taxes_are_kept_here(self) -> None:
        """Its link opens the form naming the contract's buyer, and Cancel goes to the month's year."""
        self.buyer.country = "PL"
        self.buyer.save()
        add = reverse("register_entry_create", kwargs={"pk": self.seller.pk})

        assert add not in self.client.get(reverse("index")).content.decode()

        self._keep_taxes()
        dashboard = self.client.get(reverse("index")).content.decode()
        query = f"year={LAST_MONTH.year}&amp;buyer_country=PL&amp;buyer_tax_id="
        form = self.client.get(f"{add}?{query.replace('&amp;', '&')}&document=12/2026")

        assert "Handled elsewhere" in dashboard
        assert f'<a href="{add}?{query}" class="btn btn-secondary">Add invoice to register</a>' in dashboard
        assert form.context["back_year"] == LAST_MONTH.year
        assert '<option value="PL" selected>' in form.content.decode()
        assert 'name="buyer_tax_id" maxlength="50" value=""' in form.content.decode()
        assert 'name="document" maxlength="256" value=""' in form.content.decode()

    def test_the_dashboard_asks_for_the_month_in_the_register_where_taxes_are_kept_here(self) -> None:
        """Until an entry dated in the month names nobody else, in the buyer's own country."""
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()
        add = reverse("register_entry_create", kwargs={"pk": self.seller.pk})
        asked = self.client.get(reverse("index")).content.decode()

        day = LAST_MONTH.replace(day=28)
        RegisterEntry.objects.create(
            seller=self.seller,
            issued_elsewhere=True,
            entered_on=day,
            revenue_date=day,
            document="12/2026",
            buyer_country="US",
            amount=decimal.Decimal("6800.00"),
            rate=decimal.Decimal("12.00"),
        )
        entered = self.client.get(reverse("index")).content.decode()

        assert f'{add}?year={LAST_MONTH.year}&amp;buyer_country=US&amp;buyer_tax_id="' in asked
        assert '<span class="chip chip-paid">In register</span>' in entered

    def test_an_entry_naming_no_buyer_does_not_stand_for_two_private_persons(self) -> None:
        """Nor does one naming no country: neither says whose invoice it is."""
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()
        self._other_private_contract()

        states = [self._states()]
        for document, country in (("12/2026", "US"), ("13/2026", ""), ("14/2026", "US")):
            self._register(document, country)
            states.append(self._states())

        assert states == [["elsewhere"] * 2, ["elsewhere"] * 2, ["elsewhere"] * 2, ["registered"] * 2]

    def test_a_private_person_invoiced_here_that_month_needs_no_entry(self) -> None:
        """One whose invoice was issued before the buyer was said to be a private person."""
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()
        issued = store_invoice(self._other_private_contract(), month=LAST_MONTH)
        Invoice.objects.filter(pk=issued.pk).update(state=Invoice.State.ISSUED, buyer_is_business=None)

        asked = self._states()
        self._register("12/2026", "US")

        assert "elsewhere" in asked
        assert "registered" in self._states()
        assert "elsewhere" not in self._states()

    def test_a_private_person_not_worked_for_that_month_does_not_hold_up_another(self) -> None:
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.taxes_enabled = True
        self.seller.save()
        idle = self._other_private_contract()
        for day in range(month_end(LAST_MONTH.year, LAST_MONTH.month).day):
            date = LAST_MONTH + datetime.timedelta(days=day)
            if date.weekday() < 5:
                TimeOff.objects.create(contract=idle, date=date, hours=idle.working_hours_per_day)

        self._register("12/2026", "US")

        cards = self.client.get(reverse("index")).context["cards"]
        assert {card.contract.name: card.state for card in cards} == {"Work": "registered", "Other": "elsewhere"}

    def _other_private_contract(self) -> Contract:
        """The seller's contract with another private person in the same country."""
        other = make_buyer(self.user, "US")
        other.is_business = False
        other.save()

        return make_contract(
            self.user,
            seller=self.seller,
            buyer=other,
            name="Other",
            max_working_days=200,
            start_date=START,
            end_date=END,
        )

    def _register(self, document: str, country: str) -> None:
        RegisterEntry.objects.create(
            seller=self.seller,
            issued_elsewhere=True,
            entered_on=LAST_MONTH,
            revenue_date=LAST_MONTH,
            document=document,
            buyer_country=country,
            amount=decimal.Decimal("6800.00"),
            rate=decimal.Decimal("12.00"),
        )

    def _states(self) -> list[str]:
        return [card.state for card in self.client.get(reverse("index")).context["cards"]]

    def test_a_tax_number_makes_the_buyer_a_business(self) -> None:
        self.buyer.tax_id = "12-3456789"
        self.buyer.save()

        assert self.contract.issues_through_ksef
        assert not self.contract.to_private_person

    def test_a_seller_elsewhere_invoices_a_private_person(self) -> None:
        self.seller.country = "NL"
        self.seller.save()
        self.contract.refresh_from_db()
        record = store_invoice(self.contract, month=LAST_MONTH)

        self.client.post(reverse("invoice_mark_issued", kwargs={"pk": record.pk}))

        record.refresh_from_db()
        assert record.state == Invoice.State.ISSUED


class QuickAddTests(TestCase):
    """A seller or buyer made from the contract form's dialog, chosen without leaving the form."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def test_the_contract_form_offers_both(self) -> None:
        chosen_parties(self.user)
        body = self.client.get(reverse("contract_create")).content.decode()

        assert '<option value="" data-add>Add seller</option>' in body
        assert '<option value="" data-add>Add buyer</option>' in body
        assert 'id="new-seller-dialog"' in body
        assert 'id="new-buyer-dialog"' in body

    def test_a_seller_is_made_and_answered_with_its_option(self) -> None:
        response = self.client.post(
            reverse("seller_quick_add"),
            {
                "name": "Sarniecki Software",
                "country": "PL",
                "invoicing_enabled": "1",
                "address": "ul. X 1",
                "nip": "5206611611",
            },
        )

        seller = Seller.objects.get(user=self.user)
        option = response.json()["option"]
        assert f'value="{seller.pk}"' in option
        assert "data-invoicing" in option
        assert "selected" in option
        assert "Sarniecki Software &middot; NIP 5206611611" in option

    def test_a_seller_nip_is_taken_as_its_form_takes_it(self) -> None:
        """Written with dashes and taken bare, the dialog's field not cutting it at ten characters."""
        chosen_parties(self.user)
        body = self.client.get(reverse("contract_create")).content.decode()
        nip_field = re.search(r'<input[^>]*\sid="new-seller-nip"[^>]*>', body)
        assert nip_field is not None
        assert "maxlength" not in nip_field.group()

        self.client.post(
            reverse("seller_quick_add"),
            {
                "name": "Sarniecki Software",
                "country": "PL",
                "invoicing_enabled": "1",
                "address": "ul. X 1",
                "nip": "520-661-16-11",
            },
        )

        assert Seller.objects.get(user=self.user, name="Sarniecki Software").nip == "5206611611"

    def test_what_a_seller_requires_is_checked_as_its_form_checks_it(self) -> None:
        response = self.client.post(
            reverse("seller_quick_add"), {"name": "Sarniecki Software", "country": "PL", "invoicing_enabled": "1"}
        )

        assert response.status_code == 200
        assert response.json()["errors"] == {"address": "Enter the address.", "nip": "Enter the NIP."}
        assert not Seller.objects.exists()

    def test_a_seller_made_without_invoicing_has_taxes_off(self) -> None:
        """The dialog offers no Enable taxes, and one posted to it anyway follows the seller form's rule."""
        response = self.client.post(
            reverse("seller_quick_add"), {"name": "Sarniecki Software", "country": "PL", "taxes_enabled": "1"}
        )

        assert response.status_code == 200
        seller = Seller.objects.get(user=self.user)
        assert (seller.invoicing_enabled, seller.taxes_enabled) == (False, False)

    def test_a_buyer_needs_only_a_name_a_country_and_a_type(self) -> None:
        response = self.client.post(
            reverse("buyer_quick_add"), {"name": "Muster AG", "country": "CH", "type": "business"}
        )

        buyer = Buyer.objects.get(user=self.user)
        assert f'value="{buyer.pk}"' in response.json()["option"]
        assert buyer.address == ""
        assert buyer.is_business is True

    def test_a_buyer_keeps_the_address_the_tax_number_and_the_email_sent_with_it(self) -> None:
        self.client.post(
            reverse("buyer_quick_add"),
            {
                "name": "Cloud Inc.",
                "country": "US",
                "type": "business",
                "address": "1 Main St\r\nSpringfield",
                "tax_id": "12-3456789",
                "email": "ap@cloud.example",
            },
        )

        buyer = Buyer.objects.get(user=self.user)
        assert buyer.address.splitlines() == ["1 Main St", "Springfield"]
        assert (buyer.tax_id, buyer.email) == ("12-3456789", "ap@cloud.example")
