"""A draft states its seller and buyer as they are now; an invoice past drafting keeps its copy.

Saving a party copies it onto every draft naming it, so a draft refused for a missing detail is
ready once the detail is added, without being saved again. What has frozen bytes, is in flight
or has been issued keeps the copy it was rendered from.
"""

from __future__ import annotations

import datetime
import importlib
from typing import TYPE_CHECKING
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from wad import views
from wad.calendar_utils import today_in_poland
from wad.invoicing import refresh_drafts
from wad.models import Buyer, Invoice, Seller
from wad.tests.factories import (
    PARTY_ADDRESS,
    draft_form,
    log_in,
    make_buyer,
    make_contract,
    make_seller,
    seal_token,
    store_invoice,
)
from wad.tests.http import NBP_API
from wad.tests.pages import refused

if TYPE_CHECKING:
    from wad.middleware import AuthenticatedHttpRequest
    from wad.tests.http import Publisher

LAST_MONTH = (today_in_poland().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
START = datetime.date(2020, 1, 1)
END = datetime.date(2030, 12, 31)

NIP = "5206611611"
NEW_ADDRESS = "2 Other Street\n2000 Town"


class DraftsFollowPartiesTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        log_in(self.client, self.user)

    def _draft(self, seller: Seller, buyer: Buyer) -> Invoice:
        contract = make_contract(
            self.user, seller=seller, buyer=buyer, name="Work", max_working_days=200, start_date=START, end_date=END
        )

        return store_invoice(contract, month=LAST_MONTH)

    def _save_seller(self, seller: Seller, **overrides: str) -> None:
        """Submit the seller's form as it stands, with what a test changes."""
        form = {
            "name": seller.name,
            "address": seller.address,
            "country": seller.country,
            "nip": seller.nip,
            "invoicing_enabled": "1",
            **overrides,
        }

        response = self.client.post(reverse("seller_edit", kwargs={"pk": seller.pk}), form)

        assert response.status_code == 302, response.content

    def _save_buyer(self, buyer: Buyer, **overrides: str) -> None:
        """Submit the buyer's form as it stands, with what a test changes."""
        form = {
            "name": buyer.name,
            "address": buyer.address,
            "country": buyer.country,
            "type": "business",
            "tax_id": buyer.tax_id,
        }

        response = self.client.post(reverse("buyer_edit", kwargs={"pk": buyer.pk}), {**form, **overrides})

        assert response.status_code == 302, response.content

    def _issue(self, record: Invoice):  # noqa: ANN202
        return self.client.post(reverse("invoice_mark_issued", kwargs={"pk": record.pk}))

    def _detail(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def test_a_buyer_s_address_added_unblocks_its_draft(self) -> None:
        """Refused while the buyer has no address, issued once the buyer's form adds one."""
        buyer = make_buyer(self.user)
        buyer.address = ""
        buyer.save()
        record = self._draft(make_seller(self.user), buyer)
        blocked = self._issue(record)

        self._save_buyer(buyer, address=NEW_ADDRESS)

        assert (
            refused(blocked, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")
            == "Not issued: the buyer has no address."
        )
        assert self._issue(record).status_code == 302
        record.refresh_from_db()
        assert record.state == Invoice.State.ISSUED
        assert record.buyer_address == NEW_ADDRESS

    def test_a_seller_s_nip_added_unblocks_its_draft(self) -> None:
        seller = make_seller(self.user, "PL")
        seal_token(seller, "tok")
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.789"
        buyer.save()
        record = self._draft(seller, buyer)
        blocked = self._detail(record)

        self._save_seller(seller, nip=NIP)

        assert "The seller has no NIP." in blocked
        assert 'data-opens="send-dialog"' in self._detail(record)
        record.refresh_from_db()
        assert record.seller_nip == NIP

    def test_a_ksef_token_added_unblocks_its_draft(self) -> None:
        """The page names the token as missing, then offers to send to KSeF once the seller has one."""
        seller = make_seller(self.user, "PL")
        seller.nip = NIP
        seller.save()
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.789"
        buyer.save()
        record = self._draft(seller, buyer)
        blocked = self._detail(record)

        self._save_seller(seller, ksef_token="tok")

        assert "The seller has no KSeF token." in blocked
        assert 'data-opens="send-dialog"' not in blocked
        page = self._detail(record)
        assert "The seller has no KSeF token." not in page
        assert 'data-opens="send-dialog"' in page

    def test_a_draft_takes_every_detail_of_a_party_saved(self) -> None:
        """Not only what was missing: the page and the PDF state the parties as they are now."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))

        self._save_seller(record.seller, name="Renamed BV", address=NEW_ADDRESS, tax_ids="KvK 1234")  # ty: ignore[invalid-argument-type]
        self._save_buyer(record.buyer, name="Renamed AG", country="DE", tax_id="DE123456789")  # ty: ignore[invalid-argument-type]

        record.refresh_from_db()
        assert (record.seller_name, record.seller_address, record.seller_tax_ids) == (
            "Renamed BV",
            NEW_ADDRESS,
            "KvK 1234",
        )
        assert (record.buyer_name, record.buyer_country, record.buyer_tax_id) == ("Renamed AG", "DE", "DE123456789")
        assert "Renamed AG" in self._detail(record)

    def test_a_seller_moved_to_poland_has_its_draft_converted_to_pln(self) -> None:
        """Whether its revenue is stated in PLN is a question about the seller's country."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))
        self.publisher.add_rate("CHF", record.revenue_date - datetime.timedelta(days=1), "4.5000")

        self._save_seller(record.seller, country="PL", nip=NIP)  # ty: ignore[invalid-argument-type]

        record.refresh_from_db()
        assert record.converts_to_pln
        assert record.revenue_pln is not None

    def test_a_seller_moved_to_poland_stops_converting_once_nbp_is_unreachable(self) -> None:
        """NBP unreachable for one draft is unreachable for the next, so the save asks it once
        and leaves the rest without a figure, which opening each page converts later."""
        seller = make_seller(self.user)
        buyer = make_buyer(self.user)
        drafts = [
            store_invoice(
                make_contract(
                    self.user,
                    seller=seller,
                    buyer=buyer,
                    name=name,
                    max_working_days=200,
                    start_date=START,
                    end_date=END,
                ),
                month=LAST_MONTH,
                number=f"{name}-1",
            )
            for name in ("First", "Second")
        ]
        self.publisher.unreachable(NBP_API)

        with self.assertLogs("wad.invoicing", "WARNING") as logged:
            self._save_seller(seller, country="PL", nip=NIP)

        assert len([request for request in self.publisher.requests if request.url.host == NBP_API]) == 1
        assert len(logged.records) == 1
        for record in drafts:
            record.refresh_from_db()
            assert record.converts_to_pln
            assert record.revenue_pln is None

    def test_a_draft_whose_revenue_date_is_to_come_does_not_stop_the_others_converting(self) -> None:
        """No rate exists yet for a month still running, which a development instance lets be
        invoiced. Skipped, it leaves the drafts after it to be converted."""
        seller = make_seller(self.user)
        contract = make_contract(
            self.user, seller=seller, name="Work", max_working_days=200, start_date=START, end_date=END
        )
        past = store_invoice(contract, month=LAST_MONTH)
        with self.settings(DEBUG=True):
            store_invoice(contract, month=(today_in_poland().replace(day=28) + datetime.timedelta(days=4)))
        self.publisher.add_rate("CHF", past.revenue_date - datetime.timedelta(days=1), "4.5000")

        self._save_seller(seller, country="PL", nip=NIP)

        past.refresh_from_db()
        assert past.revenue_pln is not None

    def test_a_seller_moved_abroad_takes_the_figure_off_a_draft_whatever_its_date(self) -> None:
        """Losing the figure asks NBP nothing, so a draft whose revenue date is to come loses it too."""
        seller = make_seller(self.user, "PL")
        seller.nip = NIP
        seller.save()
        contract = make_contract(
            self.user, seller=seller, name="Work", max_working_days=200, start_date=START, end_date=END
        )
        with self.settings(DEBUG=True):
            record = store_invoice(contract, month=(today_in_poland().replace(day=28) + datetime.timedelta(days=4)))
        Invoice.objects.filter(pk=record.pk).update(revenue_pln="100.00")

        self._save_seller(seller, country="NL", nip="")

        record.refresh_from_db()
        assert not record.converts_to_pln
        assert record.revenue_pln is None

    def test_a_party_saved_after_mark_as_issued_read_the_draft_is_checked_again(self) -> None:
        """A buyer given a tax number moves a Polish seller's draft into KSeF. Saved after the
        request read the draft and before it wrote, it still stops the draft being issued by hand."""
        seller = make_seller(self.user, "PL")
        seller.nip = NIP
        seller.save()
        buyer = make_buyer(self.user)
        record = self._draft(seller, buyer)
        owned = views._owned

        def read_then_buyer_saved(request: AuthenticatedHttpRequest, model: type[Invoice], pk: str) -> Invoice:
            found = owned(request, model, pk)
            buyer.tax_id = "CHE-123.456.789"
            buyer.save()
            refresh_drafts(buyer)
            return found

        with mock.patch("wad.views._owned", side_effect=read_then_buyer_saved):
            response = self._issue(record)

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")
            == "Not issued: this invoice is issued by sending it to KSeF."
        )
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT

    def test_an_invoice_names_and_copies_the_same_parties_when_its_contract_is_repointed(self) -> None:
        """The contract repointed at another seller after the request loaded it: the invoice
        references the seller the request read, and copies that seller's details, as stored."""
        contract = make_contract(self.user, name="Work", max_working_days=200, start_date=START, end_date=END)
        named = contract.seller
        other = Seller.objects.create(user=self.user, name="Other BV", address=NEW_ADDRESS, country="NL")
        type(contract).objects.filter(pk=contract.pk).update(seller=other)
        Seller.objects.filter(pk=named.pk).update(address=NEW_ADDRESS)

        record = store_invoice(contract, month=LAST_MONTH)

        assert record.seller == named
        assert (record.seller_name, record.seller_address) == (named.name, NEW_ADDRESS)

    def test_an_issued_invoice_keeps_its_copy(self) -> None:
        """Issued by hand, the buyer holds a copy, so neither party saved afterwards reaches it."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))
        assert self._issue(record).status_code == 302

        self._save_seller(record.seller, address=NEW_ADDRESS)  # ty: ignore[invalid-argument-type]
        self._save_buyer(record.buyer, address=NEW_ADDRESS)  # ty: ignore[invalid-argument-type]

        record.refresh_from_db()
        assert record.seller_address == PARTY_ADDRESS
        assert record.buyer_address == PARTY_ADDRESS

    def test_a_draft_with_frozen_bytes_keeps_its_copy(self) -> None:
        """A send or a rehearsal goes out with the bytes, which were rendered from the copy."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))
        Invoice.objects.filter(pk=record.pk).update(xml=b"<Faktura/>", xml_sha256="digest", frozen_at=timezone.now())

        self._save_buyer(record.buyer, address=NEW_ADDRESS)  # ty: ignore[invalid-argument-type]

        record.refresh_from_db()
        assert record.buyer_address == PARTY_ADDRESS
        assert record.xml_sha256 == "digest"

    def test_a_draft_with_frozen_bytes_takes_a_buyer_said_to_be_a_private_person(self) -> None:
        """Its bytes name a business, so they go. A correction keeps them, restating the business its
        invoice was issued to."""
        buyer = make_buyer(self.user)
        buyer.tax_id = "CHE-123.456.788"
        buyer.save()
        record = self._draft(make_seller(self.user, "PL"), buyer)
        correction = store_invoice(record.contract, month=LAST_MONTH, number="KOR-1")
        Invoice.objects.filter(pk=correction.pk).update(corrects=record)
        Invoice.objects.update(xml=b"<Faktura/>", xml_sha256="digest", frozen_at=timezone.now())

        self._save_buyer(buyer, type="private")

        record.refresh_from_db()
        assert (record.buyer_tax_id, record.buyer_is_business) == ("", False)
        assert (record.xml, record.xml_sha256, record.frozen_at) == (None, "", None)
        correction.refresh_from_db()
        assert (correction.buyer_tax_id, correction.xml_sha256) == ("CHE-123.456.788", "digest")

    def test_an_invoice_sent_or_settled_keeps_its_copy(self) -> None:
        """In flight, accepted or rejected, KSeF was given what the copy says."""
        seller = make_seller(self.user)
        buyer = make_buyer(self.user)
        contract = make_contract(
            self.user, seller=seller, buyer=buyer, name="Work", max_working_days=200, start_date=START, end_date=END
        )
        states = (Invoice.State.SENDING, Invoice.State.ACCEPTED, Invoice.State.REJECTED)
        records = [store_invoice(contract, month=LAST_MONTH, number=f"S-{state}") for state in states]
        for record, state in zip(records, states, strict=True):
            Invoice.objects.filter(pk=record.pk).update(state=state)

        self._save_seller(seller, address=NEW_ADDRESS)

        for record in records:
            record.refresh_from_db()
            assert record.seller_address == PARTY_ADDRESS, record.state

    def test_another_user_s_party_saved_touches_nothing_of_this_user_s(self) -> None:
        """A stranger saving their own buyer leaves this user's draft alone, and this user's
        buyer cannot be saved by them at all."""
        record = self._draft(make_seller(self.user), make_buyer(self.user))
        stranger = User.objects.create_user(username="stranger")
        theirs = Buyer.objects.create(user=stranger, name="Buyer", address=PARTY_ADDRESS, country="CH")
        self.client.logout()
        log_in(self.client, stranger)

        self._save_buyer(theirs, address=NEW_ADDRESS)
        mine = self.client.post(
            reverse("buyer_edit", kwargs={"pk": record.buyer.pk}),  # ty: ignore[missing-union-attribute]
            {"name": "Taken", "address": NEW_ADDRESS, "country": "CH"},
        )

        assert mine.status_code == 404
        record.refresh_from_db()
        assert record.buyer_name == "Buyer"
        assert record.buyer_address == PARTY_ADDRESS

    def test_an_invoice_saved_copies_the_parties_as_stored(self) -> None:
        """A party saved while the invoice was being drawn up or saved is copied as saved, whatever
        the request had loaded, both for a new invoice and for a draft saved again."""
        contract = make_contract(self.user, name="Work", max_working_days=200, start_date=START, end_date=END)
        loaded = contract.seller
        Seller.objects.filter(pk=loaded.pk).update(address=NEW_ADDRESS)

        created = store_invoice(contract, month=LAST_MONTH)
        Buyer.objects.filter(pk=contract.buyer.pk).update(address=NEW_ADDRESS)
        self.client.post(reverse("invoice_edit", kwargs={"pk": created.pk}), draft_form(created))
        saved_again = Invoice.objects.get(pk=created.pk)

        assert loaded.address == PARTY_ADDRESS
        assert created.seller_address == NEW_ADDRESS
        assert saved_again.buyer_address == NEW_ADDRESS

    def test_the_migration_leaves_an_invoice_to_a_business_as_saving_it_does(self) -> None:
        """One frozen before buyers had a type keeps its bytes when saved unchanged. A buyer without a
        tax number is left unanswered."""
        numbered, unnumbered = make_buyer(self.user), make_buyer(self.user)
        numbered.tax_id = "CHE-123.456.788"
        numbered.save()
        frozen, unanswered = (self._draft(make_seller(self.user, "PL"), buyer) for buyer in (numbered, unnumbered))
        Invoice.objects.update(buyer_is_business=None)
        # The due date its form posts unchanged.
        Invoice.objects.filter(pk=frozen.pk).update(xml=b"<frozen/>", xml_sha256="b" * 64, due_date=frozen.issue_date)

        migration = importlib.import_module("wad.migrations.0008_buyer_is_business")
        migration.tax_numbers_say_business(apps, None)
        self.client.post(reverse("invoice_edit", kwargs={"pk": frozen.pk}), draft_form(frozen))

        for record in (numbered, unnumbered, frozen, unanswered):
            record.refresh_from_db()
        assert (numbered.is_business, unnumbered.is_business) == (True, None)
        assert unanswered.buyer_is_business is None
        assert bytes(frozen.xml) == b"<frozen/>"  # ty: ignore[invalid-argument-type]
