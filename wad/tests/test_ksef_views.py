import datetime
import decimal
import json
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.shortcuts import resolve_url
from django.test import TestCase, override_settings
from django.urls import reverse
from ksef2 import ExceptionCode, KSeFApiError, KSeFTransportError

from wad import keys, views
from wad.calendar_utils import today_in_poland
from wad.fakes.ksef import TRANSPORT_FAILED, Ksef, Outcome, token_digest
from wad.ksef.submission import claim_for_sending, freeze, record_acceptance, record_rejection
from wad.models import Buyer, Contract, Invoice, InvoiceLine, KsefEnvironment, Seller
from wad.schema import SchemaValidationError
from wad.templatetags.money import money
from wad.tests.factories import chosen_parties, draft_form, log_in, make_contract, seal_token, store_invoice
from wad.tests.http import no_network
from wad.tests.ksef import sent, talking_to, tokens
from wad.tests.pages import refused

TODAY = today_in_poland()

# What a rehearsal authenticates with. Typed in each time rather than stored, so every test
# that asks for one hands one over.
DEMO_TOKEN = "demo-token"

# A Polish seller is refused without the day its business started, so every form posted here
# carries one. What it is does not matter to these tests: none of them reads a schedule.
STARTED = "2020-01-01"
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
NEXT_MONTH = (TODAY.replace(day=1) + datetime.timedelta(days=31)).replace(day=1)


class KsefViewTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()

        self.owner = User.objects.create_user(username="owner", password="pw", is_staff=True)
        self.other = User.objects.create_user(username="other", password="pw")
        self.seller = Seller.objects.create(
            user=self.owner,
            name="Sarniecki Software",
            address="ul. Przykladowa 1, 00-001 Warszawa",
            country="PL",
            nip="5206611611",
        )
        self.data_key = seal_token(self.seller, "test-token")
        self.buyer = Buyer.objects.create(
            user=self.owner,
            name="Example AG",
            address="Bahnhofstrasse 1, 8001 Zurich",
            country="CH",
            tax_id="CHE-123.456.789",
        )
        self.contract = make_contract(
            self.owner,
            name="FENNWERK",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
        )

    def _draft(self) -> Invoice:
        """Last month's draft, its parties copied as they stand now."""
        return store_invoice(self.contract, month=LAST_MONTH)

    def _send(self, record: Invoice | None = None):  # noqa: ANN202
        """Send to KSeF from the invoice's page, a draft of last month's made where none is given."""
        record = record or self._draft()

        return self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

    def _not_sent(self, response) -> str:  # noqa: ANN001
        """What the send was refused with, said in the KSeF step of the invoice's page."""
        record = Invoice.objects.get()
        assert record.state == Invoice.State.DRAFT

        return refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")

    def _invoice_page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()


class SendAuthorizationTests(KsefViewTestCase):
    def test_anonymous_users_cannot_send(self) -> None:
        response = self._send()

        assert response.status_code == 302
        assert response["Location"].startswith(resolve_url(settings.LOGIN_URL))

    def test_a_non_owner_cannot_send(self) -> None:
        """Issuing goes out under one NIP, so only the contract's owner may send."""
        record = self._draft()
        self.client.force_login(self.other)

        assert self._send(record).status_code == 404

    def test_any_contract_owner_may_send(self) -> None:
        """The credential belongs to the contract, so ownership is the only requirement.

        Nothing says the buyer is a business here, so the request stops at the readiness check instead
        of reaching KSeF; a refusal rather than a 404 shows authorization was satisfied.
        """
        self.owner.is_staff = False
        self.owner.save()
        self.buyer.tax_id = ""
        self.buyer.save()
        log_in(self.client, self.owner, self.data_key)

        assert self._not_sent(self._send()) == "Not sent: choose whether the buyer is a business or a private person."

    def test_a_contract_without_a_credential_refuses_to_send(self) -> None:
        self.seller.ksef_token_sealed = b""
        self.seller.save()
        log_in(self.client, self.owner, self.data_key)

        assert self._not_sent(self._send()) == "Not sent: the seller has no KSeF token."

    def test_a_private_person_is_not_sent_to(self) -> None:
        self.buyer.tax_id = ""
        self.buyer.is_business = False
        self.buyer.save()
        log_in(self.client, self.owner, self.data_key)

        assert self._not_sent(self._send()) == "Not sent: invoices to private persons can't be issued here."

    def test_work_done_outside_poland_refuses_to_send(self) -> None:
        """The obligation follows the seller, so a contract worked elsewhere is out of scope."""
        self.seller.country = "NL"
        self.seller.save()
        log_in(self.client, self.owner, self.data_key)

        assert "Poland" in self._not_sent(self._send())


class SchemaAvailabilityTests(KsefViewTestCase):
    """A send checks the FA(3) against the stored schema and reaches nobody for it.

    The Ministry of Finance serves the schema to Polish addresses alone, so a send that had to
    fetch it would fail wherever this runs outside Poland. KSeF is stood in for at the library,
    and every other connection is refused.
    """

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)

    def test_a_send_goes_out_with_the_network_refused(self) -> None:
        with talking_to() as ksef, no_network():
            response = self._send()

        assert response.status_code == 302, response.content
        assert sent(ksef) is not None

    def test_an_invoice_sent_with_the_network_refused_is_checked_and_frozen(self) -> None:
        """Checking is part of freezing, so a frozen invoice is one that passed the schema."""
        with talking_to(), no_network():
            self._send()

        record = Invoice.objects.get()
        assert record.state == Invoice.State.SENDING
        assert record.xml


class StatusTests(KsefViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.record = store_invoice(self.contract, month=LAST_MONTH)
        freeze(self.record)

    def test_a_settled_invoice_reports_without_contacting_ksef(self) -> None:
        """Only an in-flight invoice needs asking about, so this must not reach the network."""
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")
        log_in(self.client, self.owner, self.data_key)

        response = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))
        body = response.json()

        assert response.status_code == 200
        assert body["state"] == "accepted"
        assert body["ksef_number"] == "5206611611-20260812-AABBCC-DD"

    def test_the_page_asks_again_for_a_receipt_ksef_had_not_issued(self) -> None:
        """It asks the status, which fetches it, and once there is one the page asks no more."""
        log_in(self.client, self.owner, self.data_key)
        missing = KSeFApiError(400, ExceptionCode.UPO_NOT_FOUND, "No UPO yet.")
        record = self._draft()
        status = reverse("invoice_status", kwargs={"pk": record.pk})
        asks = f'data-awaits-upo="{status}"'

        with talking_to():
            self._send(record)
            with mock.patch.object(Ksef, "upo", side_effect=missing):
                self.client.get(status)
                with self.assertLogs("wad.views", "WARNING"):
                    assert self.client.get(status).status_code == 200
            assert asks in self._invoice_page(record)
            self.client.get(status)

        record.refresh_from_db()
        assert record.ksef_number in record.upo
        assert asks not in self._invoice_page(record)

    def test_a_session_that_cannot_open_the_token_stays_logged_in(self) -> None:
        """Nobody asked for the receipt, so its absence is no reason to log them out."""
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(
            state=Invoice.State.ACCEPTED, ksef_number="5206611611-20260812-AABBCC-DD", invoice_reference="EE-1"
        )
        self.client.force_login(self.owner)

        response = self.client.get(reverse("invoice_status", kwargs={"pk": record.pk}))

        assert response.status_code == 200
        assert self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).status_code == 200

    def test_an_accepted_invoice_carries_a_verification_link(self) -> None:
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")
        log_in(self.client, self.owner, self.data_key)

        body = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        assert "/invoice/5206611611/" in body["verification_url"]

    @override_settings(KSEF_ENVIRONMENT="PRODUCTION")
    def test_the_verification_link_is_addressed_to_the_ksef_that_was_sent_to(self) -> None:
        """A code resolving at the wrong host is a document nobody can check."""
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")
        log_in(self.client, self.owner, self.data_key)

        body = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        assert body["verification_url"].startswith("https://qr.ksef.mf.gov.pl/")

    def test_a_draft_invoice_reports_without_a_code(self) -> None:
        log_in(self.client, self.owner, self.data_key)

        body = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        assert body["state"] == "draft"
        assert body["verification_url"] == ""

    def test_another_user_cannot_read_an_invoice(self) -> None:
        self.client.force_login(self.other)

        response = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))

        assert response.status_code == 404


class InvoicePageTests(KsefViewTestCase):
    """The KSeF step of a draft's page."""

    def test_a_ready_draft_offers_to_send_it(self) -> None:
        log_in(self.client, self.owner, self.data_key)
        record = self._draft()

        page = self._invoice_page(record)

        assert ">Send to KSeF</button>" in page
        assert f"Send {record.number} to KSeF?" in page
        assert "Once KSeF accepts it, it can no longer be changed or deleted." in page

    def test_a_missing_token_is_named_with_where_to_add_it(self) -> None:
        """Hiding the feature silently would leave the operator guessing why it is absent."""
        self.seller.ksef_token_sealed = b""
        self.seller.save()
        log_in(self.client, self.owner, self.data_key)

        page = self._invoice_page(self._draft())

        assert 'data-opens="send-dialog"' not in page
        assert '<span class="chip chip-blocked">Blocked</span>' in page
        assert "The seller has no KSeF token." in page
        seller_page = reverse("seller_edit", kwargs={"pk": self.seller.pk})
        assert f'<a href="{seller_page}" class="btn btn-primary self-start">Add KSeF token</a>' in page

    def test_any_owner_is_told_why_it_cannot_be_issued(self) -> None:
        contract = make_contract(
            self.other,
            name="Other",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
        )
        self.client.force_login(self.other)

        page = self._invoice_page(store_invoice(contract, month=LAST_MONTH))

        assert 'data-opens="send-dialog"' not in page
        assert "The seller has no NIP" in page

    @override_settings(KSEF_ENVIRONMENT="PRODUCTION")
    def test_no_environment_is_marked(self) -> None:
        """The KSeF this instance sends to is the one; the page draws no badge for it."""
        log_in(self.client, self.owner, self.data_key)

        page = self._invoice_page(self._draft())

        assert "PRODUCTION" not in page
        assert "sandbox" not in page.lower()

    def test_the_token_never_reaches_the_page(self) -> None:
        log_in(self.client, self.owner, self.data_key)
        record = self._draft()

        assert "test-token" not in self._invoice_page(record)
        assert "test-token" not in self.client.get(reverse("invoice_edit", kwargs={"pk": record.pk})).content.decode()


CONTRACT_FORM = {
    "name": "FENNWERK",
    "max_working_days": "220",
    "working_hours_per_day": "8",
    "start_date": "2026-01-01",
    "end_date": "2026-12-31",
}


class ContractFormTests(TestCase):
    """The contract chooses a seller; the seller's own details are validated on its form."""

    def setUp(self) -> None:
        self.operator = User.objects.create_user(username="op", password="pw")
        self.ready = Seller.objects.create(
            user=self.operator,
            name="Sarniecki Software",
            address="ul. X 1",
            country="PL",
            nip="5206611611",
        )
        seal_token(self.ready, "tok")
        self.unready = Seller.objects.create(user=self.operator, name="No credential", address="ul. Y 2", country="PL")
        self.billable = Buyer.objects.create(
            user=self.operator, name="Example AG", address="Bahnhofstrasse 1", country="CH", tax_id="CHE-123.456.789"
        )
        self.unidentified = Buyer.objects.create(
            user=self.operator, name="No tax id", address="Bahnhofstrasse 2", country="CH"
        )
        self.client.force_login(self.operator)

    def _create(self, **overrides: str):  # noqa: ANN202
        data = {**CONTRACT_FORM, "seller": str(self.ready.pk), "buyer": str(self.billable.pk), **overrides}
        return self.client.post(reverse("contract_create"), data=data)

    def test_a_polish_sellers_invoice_to_a_buyer_with_a_tax_number_goes_to_ksef(self) -> None:
        """Since April 2026 a Polish taxpayer issues every invoice to a business through KSeF, so
        the form offers no switch to stop it, and nothing submitted turns it off."""
        form = self.client.get(reverse("contract_create")).content.decode()

        self._create(send_to_ksef="")

        contract = Contract.objects.get(name="FENNWERK")
        assert "send_to_ksef" not in form
        assert "Send invoices to KSeF" not in form
        assert contract.issues_through_ksef

    def test_only_a_private_person_is_outside_ksef(self) -> None:
        """A buyer without a tax number may be a business, so it is not taken for a private person."""
        self._create(buyer=str(self.unidentified.pk))
        contract = Contract.objects.get(name="FENNWERK")

        assert contract.issues_through_ksef

        contract.buyer.is_business = False

        assert not contract.issues_through_ksef

    def test_a_seller_outside_poland_is_outside_ksef(self) -> None:
        abroad = Seller.objects.create(user=self.operator, name="Abroad", address="Straat 1", country="NL")

        self._create(seller=str(abroad.pk))

        assert not Contract.objects.get(name="FENNWERK").issues_through_ksef

    def test_a_seller_without_a_credential_may_be_chosen(self) -> None:
        """The token may come later: it is an invoice that is not issued without it."""
        self._create(seller=str(self.unready.pk))

        assert Contract.objects.get(name="FENNWERK").seller == self.unready

    def test_a_seller_belonging_to_someone_else_is_not_offered(self) -> None:
        theirs = Seller.objects.create(
            user=User.objects.create_user(username="other-owner"),
            name="Theirs",
            address="ul. Z 3",
            country="PL",
            nip="5206611611",
        )
        seal_token(theirs, "tok")

        response = self._create(seller=str(theirs.pk))

        assert b"Choose a seller." in response.content
        assert not Contract.objects.exists()


class SellerFormTests(TestCase):
    """The token moved here with the NIP it authenticates."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.data_key = log_in(self.client, self.user)

    def _post(self, url: str, **overrides: str):  # noqa: ANN202
        data = {
            "name": "Sarniecki Software",
            "address": "ul. X 1",
            "country": "PL",
            "nip": "5206611611",
            "business_started_on": STARTED,
            "first_month_month": "1",
            "first_month_year": "2020",
            "invoicing_enabled": "1",
            "taxes_enabled": "1",
            **overrides,
        }
        return self.client.post(url, data=data)

    def test_a_seller_can_be_created_with_a_credential(self) -> None:
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="tok")

        seller = Seller.objects.get()
        assert seller.nip == "5206611611"
        assert keys.unseal(seller, self.data_key) == "tok"
        assert seller.can_reach_ksef

    def test_a_malformed_nip_is_reported(self) -> None:
        """Catching it here beats having KSeF reject the invoice later."""
        response = self._post(reverse("seller_create"), nip="123")

        assert b"10 digits" in response.content
        assert not Seller.objects.exists()

    def test_a_token_without_a_nip_is_refused(self) -> None:
        """A token is issued for a NIP, so one without the other cannot authenticate."""
        response = self._post(reverse("seller_create"), nip="", ksef_token="tok")

        assert response.context["errors"] == {"nip": "Enter the NIP to use a KSeF token."}
        assert not Seller.objects.exists()

    def test_a_seller_may_exist_before_it_can_send(self) -> None:
        self._post(reverse("seller_create"))

        seller = Seller.objects.get()
        assert not seller.can_reach_ksef

    def _control(self, body: str, field: str) -> str:
        """The tag the form renders for one field, so an attribute on it can be read."""
        start = body.index(f'id="{field}"')

        return body[start : body.index(">", start)]

    def test_a_seller_starts_on_full_contributions(self) -> None:
        """Nothing elected is an answer rather than an omission: no relief and no chorobowe."""
        self._post(reverse("seller_create"))

        seller = Seller.objects.get()
        assert not seller.ulga_na_start
        assert not seller.preferential_contributions
        assert not seller.chorobowe

    def test_the_elections_are_recorded(self) -> None:
        self._post(
            reverse("seller_create"),
            ulga_na_start="on",
            preferential_contributions="on",
            chorobowe="on",
        )

        seller = Seller.objects.get()
        assert seller.ulga_na_start
        assert seller.preferential_contributions
        assert seller.chorobowe

    def test_an_election_is_taken_off_again(self) -> None:
        """An unticked checkbox is not submitted at all, so saving has to clear what was set."""
        self._post(reverse("seller_create"), ulga_na_start="on")
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}))

        seller.refresh_from_db()
        assert not seller.ulga_na_start

    def test_the_elections_are_rendered_back(self) -> None:
        """The form is where they are read as well as set: nothing else states what a taxpayer
        elected, and the months the reliefs cover are worked out from these three boxes."""
        self._post(reverse("seller_create"), ulga_na_start="on")
        seller = Seller.objects.get()

        body = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk})).content.decode()

        assert "checked" in self._control(body, "ulga_na_start")
        assert "checked" not in self._control(body, "chorobowe")

    def test_reliefs_left_for_later_are_asked_for_and_saving_answers_them(self) -> None:
        """The setup wizard's ZUS step set up later leaves them open; the form says so instead of
        what they would produce, and saving it with none ticked is an answer."""
        self._post(reverse("seller_create"))
        seller = Seller.objects.get()
        seller.reliefs_chosen = False
        seller.save()

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        self.assertContains(response, "Tick your reliefs, if any, and save.")
        self.assertNotContains(response, 'class="reliefs"')

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}))

        seller.refresh_from_db()
        assert seller.reliefs_chosen
        self.assertNotContains(
            self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk})), "Tick your reliefs, if any, and save."
        )

    def test_the_form_states_what_the_elections_produce(self) -> None:
        """The dates are worked out from the start date rather than entered, so the bar under the
        boxes is the whole of the derivation being visible to whoever ticked them."""
        self._post(reverse("seller_create"), ulga_na_start="on", preferential_contributions="on")
        seller = Seller.objects.get()

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        for months in ("Jan to Jun 2020", "Jul 2020 to Jun 2022", "from Jul 2022"):
            self.assertContains(response, f'<span class="block text-xs text-subtle">{months}</span>')

    def test_the_form_asks_no_stopa_wypadkowa(self) -> None:
        """Every seller pays the rate of a payer reporting at most nine insured, which the law
        sets (`models.ACCIDENT_RATE`), so there is nothing to ask."""
        response = self.client.get(reverse("seller_create"))

        self.assertNotContains(response, 'name="accident_rate"')
        self.assertNotContains(response, "Stopa wypadkowa")

    def test_a_seller_established_elsewhere_carries_no_elections(self) -> None:
        """It pays no ZUS contributions, so naming another country takes them off with the NIP."""
        self._post(
            reverse("seller_create"),
            country="CH",
            ulga_na_start="on",
            chorobowe="on",
        )

        seller = Seller.objects.get()
        assert not seller.ulga_na_start
        assert not seller.chorobowe

    def test_the_form_asks_only_for_the_token_this_instance_sends_with(self) -> None:
        """The one a rehearsal uses is asked for on the invoice, not kept against the seller, and
        the token is generated in the KSeF this instance sends to."""
        page = self.client.get(reverse("seller_create")).content.decode()

        assert 'name="ksef_token"' in page
        assert 'name="ksef_token_demo"' not in page
        assert 'Generate at <a href="https://ap-test.ksef.mf.gov.pl/"' in page

    @override_settings(KSEF_ENVIRONMENT="PRODUCTION")
    def test_a_production_instance_sends_for_a_production_token(self) -> None:
        page = self.client.get(reverse("seller_create")).content.decode()

        assert 'Generate at <a href="https://ap.ksef.mf.gov.pl/"' in page

    def test_the_token_is_never_rendered_back(self) -> None:
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="original-token")
        seller = Seller.objects.get()

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        assert b"original-token" not in response.content

    def test_saving_without_retyping_keeps_the_token(self) -> None:
        """Otherwise changing an address would silently destroy the credential."""
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="original-token")
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), nip="5206611611", address="ul. Nowa 9")

        seller.refresh_from_db()
        assert keys.unseal(seller, self.data_key) == "original-token"
        assert seller.address == "ul. Nowa 9"

    def test_a_new_token_replaces_the_old_one(self) -> None:
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="original-token")
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), nip="5206611611", ksef_token="replacement")

        seller.refresh_from_db()
        assert keys.unseal(seller, self.data_key) == "replacement"

    def test_the_form_names_no_environment(self) -> None:
        """Which KSeF this instance sends to is its own setting, not a choice per seller."""
        page = self.client.get(reverse("seller_create")).content.decode()

        assert 'name="ksef_environment"' not in page

    def test_another_user_cannot_edit_a_seller(self) -> None:
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="tok")
        seller = Seller.objects.get()
        self.client.force_login(User.objects.create_user(username="stranger", password="pw"))

        assert self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk})).status_code == 404

    def test_a_seller_with_invoices_cannot_be_deleted(self) -> None:
        """An invoice already issued should not lose the identity it was issued under."""
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="tok")
        seller = Seller.objects.get()
        contract = make_contract(
            self.user,
            name="C",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=seller,
            buyer=Buyer.objects.create(user=self.user, name="B", address="A", country="CH"),
        )
        store_invoice(
            contract,
            month=LAST_MONTH,
            currency="EUR",
            lines=[("Dev", decimal.Decimal(1), decimal.Decimal("1.00"))],
        )

        response = self.client.post(reverse("seller_delete", kwargs={"pk": seller.pk}))

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": seller.pk})).startswith("Not deleted: ")
        assert Seller.objects.filter(pk=seller.pk).exists()

    def test_a_seller_named_on_a_contract_cannot_be_deleted(self) -> None:
        """The contract holds it under protection, and the answer is a sentence saying so
        rather than the error that reaching the database with it would raise."""
        self._post(reverse("seller_create"), nip="5206611611", ksef_token="tok")
        seller = Seller.objects.get()
        make_contract(
            self.user,
            name="C",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=seller,
            buyer=Buyer.objects.create(user=self.user, name="B", address="A", country="CH"),
        )

        response = self.client.post(reverse("seller_delete", kwargs={"pk": seller.pk}))

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": seller.pk})).startswith("Not deleted: ")
        assert Seller.objects.filter(pk=seller.pk).exists()


class BuyerFormTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.data_key = log_in(self.client, self.user)

    def test_a_buyer_can_be_created(self) -> None:
        self.client.post(
            reverse("buyer_create"),
            data={"name": "Example AG", "address": "Zurich", "country": "CH", "tax_id": "CHE-123.456.789"},
        )

        buyer = Buyer.objects.get()
        assert buyer.country == "CH"
        assert buyer.tax_id == "CHE-123.456.789"

    def test_a_buyer_needs_a_name_and_address(self) -> None:
        response = self.client.post(reverse("buyer_create"), data={"country": "CH", "type": "business"})

        assert response.context["errors"] == {"name": "Enter a name."}
        assert not Buyer.objects.exists()


class AddressLayoutTests(TestCase):
    """An address is kept laid out on the rows it was written on."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.data_key = log_in(self.client, self.user)

    def _create_seller(self, address: str) -> Seller:
        self.client.post(
            reverse("seller_create"),
            data={
                "name": "Sarniecki Software",
                "address": address,
                "country": "PL",
                "nip": "5206611611",
                "business_started_on": STARTED,
                "first_month_month": "1",
                "first_month_year": "2020",
                "invoicing_enabled": "1",
                "taxes_enabled": "1",
            },
        )
        return Seller.objects.get()

    def test_rows_survive_the_round_trip(self) -> None:
        seller = self._create_seller("ul. Przykladowa 1\r\n00-001 Warszawa")

        assert seller.address == "ul. Przykladowa 1\n00-001 Warszawa"

    def test_a_single_row_is_stored_unchanged(self) -> None:
        seller = self._create_seller("ul. Przykladowa 1, 00-001 Warszawa")

        assert seller.address == "ul. Przykladowa 1, 00-001 Warszawa"

    def test_padding_within_a_row_is_tidied(self) -> None:
        seller = self._create_seller("  ul.   Przykladowa  1  \r\n  00-001   Warszawa  ")

        assert seller.address == "ul. Przykladowa 1\n00-001 Warszawa"

    def test_empty_rows_are_dropped(self) -> None:
        seller = self._create_seller("ul. Przykladowa 1\r\n\r\n   \r\n00-001 Warszawa")

        assert seller.address == "ul. Przykladowa 1\n00-001 Warszawa"

    def test_a_whitespace_only_address_is_refused(self) -> None:
        response = self.client.post(
            reverse("seller_create"),
            data={"name": "Sarniecki Software", "address": "  \r\n  ", "country": "PL", "invoicing_enabled": "1"},
        )

        assert response.context["errors"]["address"] == "Enter the address."
        assert not Seller.objects.exists()

    def test_the_list_gives_the_nip_its_own_column(self) -> None:
        self.client.post(
            reverse("seller_create"),
            data={
                "name": "Sarniecki Software",
                "address": "ul. Przykladowa 1\r\n00-001 Warszawa",
                "country": "PL",
                "nip": "5206611611",
                "invoicing_enabled": "1",
            },
        )

        response = self.client.get(reverse("seller_list"))

        self.assertContains(response, '<td class="py-3 px-5 text-muted"><span class="figures">5206611611</span></td>')
        self.assertNotContains(response, "00-001 Warszawa")

    def test_the_list_gives_a_buyer_tax_id_its_own_column(self) -> None:
        self.client.post(
            reverse("buyer_create"),
            data={
                "name": "Example AG",
                "address": "Bahnhofstrasse 1\r\n8001 Zurich",
                "country": "CH",
                "tax_id": "CHE-123.456.789",
            },
        )

        response = self.client.get(reverse("buyer_list"))

        self.assertContains(
            response, '<td class="py-3 px-5 text-muted"><span class="figures">CHE-123.456.789</span></td>'
        )
        self.assertContains(response, '<td class="py-3 px-5 text-muted">Switzerland</td>')

    def test_the_form_offers_the_rows_back_for_editing(self) -> None:
        seller = self._create_seller("ul. Przykladowa 1\r\n00-001 Warszawa")

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        self.assertContains(response, "ul. Przykladowa 1\n00-001 Warszawa")

    def test_a_buyer_address_keeps_its_rows_too(self) -> None:
        self.client.post(
            reverse("buyer_create"),
            data={
                "name": "Example AG",
                "address": "Bahnhofstrasse 1\r\n8001 Zurich",
                "country": "CH",
                "type": "business",
            },
        )

        assert Buyer.objects.get().address == "Bahnhofstrasse 1\n8001 Zurich"


class ContractBuyerTests(TestCase):
    """A contract names its client, which is who each month's invoice starts addressed to."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1\n8001 Zurich",
            country="CH",
            tax_id="CHE-123.456.789",
        )
        self.contract = make_contract(
            self.user,
            name="FENNWERK",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
        )
        self.data_key = log_in(self.client, self.user)

    def _edit(self, **overrides: str):  # noqa: ANN202
        data = {
            "name": "FENNWERK",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "220",
            "working_hours_per_day": "8",
            "start_date": "2020-01-01",
            "end_date": "2030-12-31",
            **overrides,
        }
        return self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), data=data)

    def test_the_form_offers_this_users_buyers(self) -> None:
        response = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))

        self.assertContains(response, 'name="buyer"')
        self.assertContains(response, f'value="{self.buyer.pk}"')
        self.assertContains(response, "Example AG")

    def test_a_buyer_can_be_chosen(self) -> None:
        self._edit(buyer=str(self.buyer.pk))

        self.contract.refresh_from_db()
        assert self.contract.buyer == self.buyer

    def test_the_chosen_buyer_comes_back_selected(self) -> None:
        self.contract.buyer = self.buyer
        self.contract.save()

        response = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        body = response.content.decode()
        option = body[body.index(f'value="{self.buyer.pk}"') :]

        assert option.startswith(f'value="{self.buyer.pk}" selected')

    def test_a_buyer_cannot_be_cleared(self) -> None:
        """Every contract has a buyer, so taking it away is refused."""
        self.contract.buyer = self.buyer
        self.contract.save()

        response = self._edit(buyer="")

        self.assertContains(response, "Choose a buyer.")
        self.contract.refresh_from_db()
        assert self.contract.buyer == self.buyer

    def test_another_users_buyer_cannot_be_chosen(self) -> None:
        """The choice is resolved against this user's own rows, so a stray id names nobody."""
        other = User.objects.create_user(username="other", password="pw")
        theirs = Buyer.objects.create(user=other, name="Not Mine", address="Elsewhere 1", country="DE")

        buyer = self.contract.buyer

        response = self._edit(buyer=str(theirs.pk))

        self.assertContains(response, "Choose a buyer.")
        self.contract.refresh_from_db()
        assert self.contract.buyer == buyer

    def test_both_party_fields_sit_outside_the_invoicing_block(self) -> None:
        """Every contract has both, whether or not it is invoiced here."""
        response = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        body = response.content.decode()
        invoicing = body.index("data-needs-invoicing")

        assert body.index('name="seller"') < invoicing
        assert body.index('name="buyer"') < invoicing

    def test_a_seller_can_be_chosen_for_work_done_outside_poland(self) -> None:
        """The seller fills the From block on every invoice, KSeF or not."""
        seller = Seller.objects.create(user=self.user, name="Sarniecki Software", address="Straat 1", country="NL")

        self._edit(seller=str(seller.pk))

        self.contract.refresh_from_db()
        assert self.contract.home_country == "NL"
        assert self.contract.seller == seller

    def test_that_seller_reaches_the_invoice(self) -> None:
        seller = Seller.objects.create(user=self.user, name="Sarniecki Software", address="Straat 1", country="NL")
        self.contract.seller = seller
        self.contract.save()

        month = {"year": LAST_MONTH.year, "month": LAST_MONTH.month}
        response = self.client.post(reverse("invoice_create", kwargs={"pk": self.contract.pk, **month}), follow=True)

        self.assertContains(response, "Sarniecki Software")
        assert Invoice.objects.get().seller == seller


class PolishOnlySellerFieldTests(TestCase):
    """A NIP and a KSeF token belong to a Polish taxpayer and to no other."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.data_key = log_in(self.client, self.user)

    def _post(self, **overrides: str):  # noqa: ANN202
        data = {"name": "Sarniecki Software", "address": "Straat 1", "country": "NL", **overrides}
        return self.client.post(reverse("seller_create"), data=data)

    def test_the_fields_are_hidden_for_a_seller_established_elsewhere(self) -> None:
        response = self.client.get(reverse("seller_create"))

        body = response.content.decode()

        assert "block.hidden = country.value !== 'PL';" in body
        for field in ("nip", "ksef_token", "taxes_enabled"):
            container = body[: body.index(f'id="{field}"')]
            assert container.rindex("data-polish") > container.rindex("</section>"), field

    def test_a_nip_is_not_kept_for_a_seller_established_elsewhere(self) -> None:
        """The field is hidden, and a hidden field still submits, so the server drops it."""
        self._post(nip="5206611611")

        assert Seller.objects.get().nip == ""

    def test_a_token_is_not_kept_for_a_seller_established_elsewhere(self) -> None:
        self._post(nip="5206611611", ksef_token="tok")

        seller = Seller.objects.get()
        assert not seller.ksef_token_sealed
        assert not seller.can_reach_ksef

    def test_moving_a_seller_out_of_poland_drops_both(self) -> None:
        """Keeping them would show a NIP against a seller that has none."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1",
            country="PL",
            nip="5206611611",
        )
        seal_token(seller, "tok")

        self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}),
            data={"name": "Sarniecki Software", "address": "Straat 1", "country": "NL"},
        )

        seller.refresh_from_db()
        assert seller.country == "NL"
        assert seller.nip == ""
        assert not seller.ksef_token_sealed

    def test_a_malformed_nip_is_not_reported_for_a_seller_established_elsewhere(self) -> None:
        """It is not asked for, so it is not checked either."""
        response = self._post(nip="123")

        assert b"10 digits" not in response.content
        assert Seller.objects.get().nip == ""

    def test_a_polish_seller_still_keeps_both(self) -> None:
        self._post(
            country="PL",
            address="ul. Przykladowa 1",
            nip="5206611611",
            ksef_token="tok",
            business_started_on=STARTED,
            invoicing_enabled="1",
        )

        seller = Seller.objects.get()
        assert seller.nip == "5206611611"
        assert keys.unseal(seller, self.data_key) == "tok"
        assert seller.can_reach_ksef

    def test_a_polish_seller_still_has_its_nip_checked(self) -> None:
        response = self._post(country="PL", address="ul. Przykladowa 1", nip="123")

        assert b"10 digits" in response.content
        assert not Seller.objects.exists()


class KsefNoteTests(KsefViewTestCase):
    """KSeF is only spoken of on invoices it could apply to."""

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)

    def test_a_seller_established_outside_poland_is_told_nothing(self) -> None:
        """Sending was never on offer, so there is no absence to explain: its first step is issuing."""
        self.seller.country = "NL"
        self.seller.save()

        page = self._invoice_page(self._draft())

        assert '<h2 class="font-semibold leading-7">Issue</h2>' in page
        assert 'data-opens="send-dialog"' not in page
        assert 'data-opens="issue-dialog"' in page

    def test_a_polish_seller_without_a_token_is_told_why(self) -> None:
        self.seller.ksef_token_sealed = b""
        self.seller.save()

        assert "The seller has no KSeF token." in self._invoice_page(self._draft())

    def test_sending_still_refuses_a_seller_established_outside_poland(self) -> None:
        """Saying nothing on the page must not loosen the guard on sending."""
        self.seller.country = "NL"
        self.seller.save()

        assert "Poland" in self._not_sent(self._send())


class InvoiceListStatusTests(KsefViewTestCase):
    """The column reports where an invoice stands, in KSeF's terms only where they apply."""

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)
        self.record = store_invoice(self.contract, month=LAST_MONTH)

    def _page(self) -> str:
        response = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk}))
        assert response.status_code == 200
        return response.content.decode()

    def test_the_column_is_never_headed_ksef(self) -> None:
        """It reports status, which a contract outside KSeF has just as much as one inside."""
        page = self._page()

        assert ">State</th>" in page
        assert ">KSeF</th>" not in page

    def test_a_contract_outside_ksef_still_reports_status(self) -> None:
        self.seller.country = "NL"
        self.seller.save()

        page = self._page()

        assert ">State</th>" in page
        assert "Draft</span>" in page

    def test_an_issued_invoice_reads_as_issued(self) -> None:
        self.seller.country = "NL"
        self.seller.save()
        Invoice.objects.filter(pk=self.record.pk).update(state=Invoice.State.ISSUED)

        assert "Issued</span>" in self._page()

    def test_the_rest_of_the_row_survives(self) -> None:
        self.seller.country = "NL"
        self.seller.save()

        page = self._page()

        assert f'<span>CHF</span><span class="money">{money(decimal.Decimal("14400.00"))}</span>' in page
        assert f">{LAST_MONTH:%B}</td>" in page


class SendLandsOnTheStoredInvoiceTests(KsefViewTestCase):
    """A send goes back to the invoice's page, which follows it until KSeF answers."""

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)
        self.record = self._draft()
        freeze(self.record)

    def test_the_state_carries_the_records_own_page(self) -> None:
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")

        body = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        assert body["url"] == reverse("invoice_detail", kwargs={"pk": self.record.pk})

    def test_a_send_goes_back_to_the_invoices_page(self) -> None:
        with talking_to():
            response = self._send(self.record)

        self.assertRedirects(
            response, reverse("invoice_detail", kwargs={"pk": self.record.pk}), fetch_redirect_response=False
        )

    def test_a_sent_invoice_can_no_longer_be_saved(self) -> None:
        claim_for_sending(self.record)

        response = self.client.post(reverse("invoice_edit", kwargs={"pk": self.record.pk}), draft_form(self.record))

        page = reverse("invoice_detail", kwargs={"pk": self.record.pk})
        assert refused(response, to=page) == f"Not editable: invoice {self.record.number} is being sent to KSeF."


class SendButtonStateTests(KsefViewTestCase):
    """The step offers only what the invoice can actually do."""

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)
        self.record = self._draft()
        freeze(self.record)

    def _send_offered(self) -> bool:
        return 'data-opens="send-dialog"' in self._invoice_page(self.record)

    def test_a_draft_can_be_sent(self) -> None:
        assert self._send_offered()

    def test_an_accepted_invoice_cannot(self) -> None:
        """KSeF already holds it; sending again would issue a second invoice."""
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")

        assert not self._send_offered()
        assert "5206611611-20260812-AABBCC-DD" in self._invoice_page(self.record)

    def test_an_invoice_in_flight_cannot(self) -> None:
        claim_for_sending(self.record)

        assert not self._send_offered()

    def test_a_rejected_invoice_cannot_be_sent_as_it_stands(self) -> None:
        """Claiming requires a draft, and editing a rejected invoice is what returns it there."""
        claim_for_sending(self.record)
        record_rejection(self.record, error="Rejected by KSeF.")

        page = self._invoice_page(self.record)

        assert not self._send_offered()
        assert "KSeF rejected it: Rejected by KSeF.</p>" in page
        edit = reverse("invoice_edit", kwargs={"pk": self.record.pk})
        assert f'<a href="{edit}" class="btn btn-primary self-start">Edit</a>' in page

    def test_sending_an_accepted_invoice_is_refused_anyway(self) -> None:
        """The step is a courtesy; the state machine is the guard."""
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260812-AABBCC-DD", upo="<UPO/>")

        response = self._send(self.record)

        page = reverse("invoice_detail", kwargs={"pk": self.record.pk})
        assert refused(response, to=page, field="issue").startswith("Not sent:")


class SendingSpinnerTests(KsefViewTestCase):
    """The wait while KSeF has the invoice: the chip and the step turn while it does, and not otherwise."""

    WAITING = "Waiting for KSeF."

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)
        self.record = self._draft()
        freeze(self.record)

    def test_a_draft_is_waiting_for_nothing(self) -> None:
        assert self.WAITING not in self._invoice_page(self.record)

    def test_an_invoice_in_flight_is_waited_for(self) -> None:
        """Reopening the page mid-send has to look like the send it walked back into."""
        claim_for_sending(self.record)

        page = self._invoice_page(self.record)

        assert self.WAITING in page
        assert '<span class="chip chip-sending">' in page

    def test_an_answer_ends_the_wait(self) -> None:
        claim_for_sending(self.record)
        record_rejection(self.record, error="Rejected by KSeF.")

        assert self.WAITING not in self._invoice_page(self.record)

    def test_a_failure_kept_on_an_invoice_in_flight_is_said(self) -> None:
        """Losing the connection says nothing about what KSeF did, so the wait goes on, said."""
        claim_for_sending(self.record)
        Invoice.objects.filter(pk=self.record.pk).update(error="Connection reset.")

        page = self._invoice_page(self.record)

        assert self.WAITING in page
        assert '<p class="notice notice-error">Connection reset.</p>' in page


class SendingACorrectionTests(KsefViewTestCase):
    """A correction goes to KSeF the same way an invoice does, and says what it corrects.

    End to end through the application's own path: drawn up on the corrected invoice's page,
    frozen, checked against the schema and handed to a session, so what is asserted is the
    bytes that would have left the machine.
    """

    KSEF_NUMBER = "5206611611-20260812-0100AA-BBCCDD-EF"

    def setUp(self) -> None:
        super().setUp()

        log_in(self.client, self.owner, self.data_key)
        self.invoice = store_invoice(self.contract, month=LAST_MONTH)
        freeze(self.invoice)
        claim_for_sending(self.invoice)
        record_acceptance(self.invoice, ksef_number=self.KSEF_NUMBER, upo="<UPO/>")

        self.client.post(
            reverse("invoice_correct", kwargs={"pk": self.invoice.pk}),
            {
                "reason": "Day count corrected to the days approved",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["16"],
                "rate": ["800.00"],
            },
        )
        self.correction = Invoice.objects.get(corrects=self.invoice)

    def test_the_correction_sent_names_the_invoice_it_corrects(self) -> None:
        with talking_to() as ksef:
            response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.correction.pk}))

        assert response.status_code == 302
        xml = sent(ksef)
        assert xml is not None

        document = xml.decode()
        assert "<RodzajFaktury>KOR</RodzajFaktury>" in document
        assert f"<NrFaKorygowanej>{self.invoice.number}</NrFaKorygowanej>" in document
        assert f"<NrKSeFFaKorygowanej>{self.KSEF_NUMBER}</NrKSeFFaKorygowanej>" in document
        assert "<PrzyczynaKorekty>Day count corrected to the days approved</PrzyczynaKorekty>" in document

    def test_the_difference_is_what_the_correction_carries(self) -> None:
        """Both states go in as rows, and FA(3) takes P_15 as the difference between them."""
        with talking_to() as ksef:
            self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.correction.pk}))

        xml = sent(ksef)
        assert xml is not None

        document = xml.decode()
        assert "<StanPrzed>1</StanPrzed>" in document
        assert "<P_15>-1600.00</P_15>" in document

    def test_acceptance_issues_the_correction(self) -> None:
        with talking_to() as ksef:
            self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.correction.pk}))
            body = self.client.get(reverse("invoice_status", kwargs={"pk": self.correction.pk})).json()

        self.correction.refresh_from_db()

        assert body["state"] == "accepted"
        assert self.correction.is_issued
        assert self.correction.ksef_number == ksef.invoices()[0].ksef_number


class RehearsalViewTests(KsefViewTestCase):
    """Putting a draft through a KSeF that issues nothing, from the page that offers it."""

    def setUp(self) -> None:
        super().setUp()

        self.record = store_invoice(self.contract, month=LAST_MONTH)
        self.url = reverse("invoice_rehearse_stored", kwargs={"pk": self.record.pk})
        log_in(self.client, self.owner, self.data_key)

    def _rehearse(self, ksef_token: str = DEMO_TOKEN):  # noqa: ANN202
        return self.client.post(self.url, data=json.dumps({"ksef_token": ksef_token}), content_type="application/json")

    def _page(self) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).content.decode()

    def test_a_verdict_comes_back_and_the_invoice_is_still_a_draft(self) -> None:
        with talking_to():
            response = self._rehearse()

        self.record.refresh_from_db()
        assert response.status_code == 200
        assert response.json()["accepted"]
        assert response.json()["environment"] == KsefEnvironment.DEMO
        assert self.record.state == Invoice.State.DRAFT

    def test_a_rehearsal_leaves_nothing_for_the_register_to_count(self) -> None:
        """An accepted rehearsal that became revenue would land in the ryczalt and JPK_EWP."""
        with talking_to():
            self._rehearse()

        assert not Invoice.objects.filter(state__in=Invoice.ISSUED_STATES).exists()

    def test_one_rehearsed_is_not_sent_once_its_buyer_is_said_to_be_a_private_person(self) -> None:
        """What was rehearsed names a business, and would go out as its invoice."""
        buyer = {"name": self.buyer.name, "address": self.buyer.address, "country": "CH", "type": "private"}

        with talking_to():
            self._rehearse()
            self.client.post(reverse("buyer_edit", kwargs={"pk": self.buyer.pk}), buyer)
            response = self._send(self.record)

        assert self._not_sent(response) == "Not sent: invoices to private persons can't be issued here."

    def test_an_invoice_dated_another_day_is_not_rehearsed(self) -> None:
        """Freezing bytes that cannot be sent as they stand is the one thing a rehearsal
        must not do: redating to send discards them, so production would receive a
        rendering nothing rehearsed - which is the whole of what a rehearsal promises.
        """
        Invoice.objects.filter(pk=self.record.pk).update(issue_date=TODAY - datetime.timedelta(days=1))

        with talking_to() as ksef:
            response = self._rehearse()

        self.record.refresh_from_db()
        assert response.status_code == 409
        assert response.json()["error"] == "Not sent to demo: the issue date must be today. Edit the invoice first."
        assert sent(ksef) is None
        assert not self.record.xml, "The bytes were frozen for an invoice that cannot be sent."

    def test_an_issued_invoice_has_nothing_left_to_rehearse(self) -> None:
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        response = self._rehearse()

        assert response.status_code == 409
        assert response.json()["error"] == f"Not sent to demo: invoice {self.record.number} is already issued."

    def test_a_rehearsal_asked_for_without_a_token_is_refused(self) -> None:
        """The seller's own token opens production, which is not where a rehearsal goes."""
        with talking_to() as ksef:
            response = self._rehearse("")

        assert response.status_code == 409
        assert "Enter your KSeF demo token" in response.json()["error"]
        assert sent(ksef) is None

    def test_the_token_typed_in_is_the_one_authenticated_with(self) -> None:
        """It is the whole point of asking: the stored one opens the wrong KSeF."""
        with talking_to() as ksef:
            self._rehearse("typed-in-demo-token")

        assert tokens(ksef) == [token_digest("typed-in-demo-token")]

    def test_the_token_is_not_stored_anywhere(self) -> None:
        """The demo token is used for the rehearsal and kept nowhere."""
        with talking_to():
            body = self._rehearse("typed-in-demo-token").json()

        self.seller.refresh_from_db()
        assert keys.unseal(self.seller, self.data_key) == "test-token"
        assert "typed-in-demo-token" not in json.dumps(body)

    def test_another_user_cannot_rehearse_a_stored_invoice(self) -> None:
        self.client.force_login(self.other)

        assert self._rehearse().status_code == 404

    def test_the_page_asks_for_the_token_where_the_rehearsal_is_started(self) -> None:
        """Which KSeF is about to be spoken to is the one thing worth being sure of."""
        page = self._page()

        assert f'data-rehearsal="{self.url}"' in page
        assert 'id="rehearsal-token"' in page
        assert "KSeF demo token" in page
        assert "Test in KSeF demo" in page

    def test_the_verdict_carries_the_link_it_can_be_checked_at(self) -> None:
        with talking_to():
            body = self._rehearse().json()

        assert body["verification_url"].startswith("https://qr-demo.ksef.mf.gov.pl/invoice/5206611611/")

    def test_an_issued_invoice_is_offered_nothing(self) -> None:
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5304858525-20260813-AABBCC-DD", upo="<UPO/>")

        assert "data-rehearsal" not in self._page()

    def test_the_invoice_can_still_be_sent_after_being_rehearsed(self) -> None:
        """A rehearsal that left the draft unsendable would have cost the thing it was checking."""
        with talking_to() as ksef:
            self._rehearse()
            response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))

        assert response.status_code == 302
        assert Invoice.objects.get().state == Invoice.State.SENDING
        environments = [session.environment for session in ksef.sessions()]
        assert environments == [KsefEnvironment.DEMO, KsefEnvironment.TEST]


class SchemaRefusalTests(KsefViewTestCase):
    """A detail FA(3) does not take refuses the send without quoting the validator, whose
    message holds what the invoice states, and logs only which element it refused."""

    def setUp(self) -> None:
        super().setUp()
        log_in(self.client, self.owner, self.data_key)
        self.record = self._draft()
        Invoice.objects.filter(pk=self.record.pk).update(buyer_name="B" * 600)

    def test_a_send_is_refused_with_where_to_look(self) -> None:
        with talking_to() as ksef, self.assertLogs("wad.views", level="ERROR") as logs:
            response = self._send(self.record)

        assert self._not_sent(response) == (
            "Not sent: a detail on this invoice is not valid for KSeF. Check the buyer's details."
        )
        assert sent(ksef) is None
        (logged,) = logs.records
        assert logged.getMessage() == f"Invoice {self.record.number} failed its schema at Nazwa"
        assert "BBBB" not in logged.getMessage()

    def test_a_rehearsal_is_refused_with_where_to_look(self) -> None:
        url = reverse("invoice_rehearse_stored", kwargs={"pk": self.record.pk})
        with talking_to() as ksef, self.assertLogs("wad.views", level="ERROR"):
            response = self.client.post(url, data=json.dumps({"ksef_token": "demo"}), content_type="application/json")

        assert response.status_code == 422
        assert response.json() == {
            "error": "Not sent to demo: a detail on this invoice is not valid for KSeF. Check the buyer's details."
        }
        assert sent(ksef) is None

    def test_a_line_the_schema_refuses_points_at_the_lines(self) -> None:
        """A line's description is no party's detail, so the parties are not where to look."""
        Invoice.objects.filter(pk=self.record.pk).update(buyer_name="Buyer")
        InvoiceLine.objects.filter(invoice=self.record).update(description="D" * 600)

        with talking_to(), self.assertLogs("wad.views", level="ERROR") as logs:
            response = self._send(self.record)

        assert self._not_sent(response) == (
            "Not sent: a detail on this invoice is not valid for KSeF. Check the invoice's lines."
        )
        assert logs.records[0].getMessage() == f"Invoice {self.record.number} failed its schema at P_7"

    def test_a_refusal_in_no_part_named_points_at_the_whole_invoice(self) -> None:
        """An element outside the lines and the parties, or none found at all, is looked for
        everywhere, the invoice included."""
        error = SchemaValidationError(
            "Document does not conform", elements=("P_1",), within=(("P_1", "Fa", "Faktura"),)
        )

        assert views._invoice_schema_refusal(error) == (
            "a detail on this invoice is not valid for KSeF. Check the invoice and the seller's and buyer's details."
        )

    def test_a_refusal_in_both_parties_names_both(self) -> None:
        error = SchemaValidationError(
            "Document does not conform",
            elements=("Nazwa",),
            within=(
                ("Nazwa", "DaneIdentyfikacyjne", "Podmiot1", "Faktura"),
                ("Nazwa", "DaneIdentyfikacyjne", "Podmiot2", "Faktura"),
            ),
        )

        assert views._invoice_schema_refusal(error) == (
            "a detail on this invoice is not valid for KSeF. Check the seller's and buyer's details."
        )

    def test_a_refusal_also_outside_the_named_parts_adds_the_rest_of_the_invoice(self) -> None:
        """Fixing the lines alone would leave the invoice refused again, for a reason never named."""
        error = SchemaValidationError(
            "Document does not conform",
            elements=("P_7", "P_15"),
            within=(("P_7", "FaWiersz", "Fa", "Faktura"), ("P_15", "Fa", "Faktura")),
        )

        assert views._invoice_schema_refusal(error) == (
            "a detail on this invoice is not valid for KSeF. Check the invoice's lines and the rest of the invoice."
        )


class LostConnectionTests(KsefViewTestCase):
    """A connection to KSeF lost part way, which the library raises as a KSeFTransportError. Each
    page says what the connection failed with."""

    def setUp(self) -> None:
        super().setUp()

        log_in(self.client, self.owner, self.data_key)
        self.record = self._draft()

    def test_a_send_goes_back_to_the_invoice_left_in_flight(self) -> None:
        with talking_to() as ksef:
            ksef.answer_next(Outcome.DROP)
            response = self._send(self.record)

        self.assertRedirects(
            response, reverse("invoice_detail", kwargs={"pk": self.record.pk}), fetch_redirect_response=False
        )
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING
        assert "Server disconnected" in self.record.error

    def test_a_rehearsal_reports_it(self) -> None:
        url = reverse("invoice_rehearse_stored", kwargs={"pk": self.record.pk})

        with talking_to() as ksef:
            ksef.answer_next(Outcome.DROP)
            response = self.client.post(
                url, data=json.dumps({"ksef_token": DEMO_TOKEN}), content_type="application/json"
            )

        assert response.status_code == 502
        assert "Server disconnected" in response.json()["error"]

    def test_asking_about_an_invoice_in_flight_reports_it(self) -> None:
        lost = KSeFTransportError(
            TRANSPORT_FAILED,
            cause_type="ReadTimeout",
            cause_message="The read operation timed out",
            outcome_ambiguous=True,
        )

        with talking_to():
            self._send(self.record)

            with mock.patch.object(Ksef, "status", side_effect=lost):
                response = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))

        self.record.refresh_from_db()
        assert response.status_code == 502
        assert "timed out" in response.json()["error"]
        assert self.record.state == Invoice.State.SENDING
