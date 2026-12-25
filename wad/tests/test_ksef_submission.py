import datetime
import decimal
import hashlib
import itertools
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase

from wad.invoicing import next_number, refresh_drafts, to_domain
from wad.ksef import fa3, validation
from wad.ksef.invoice import UnsupportedSaleError
from wad.ksef.submission import (
    InvoiceStateError,
    claim_for_sending,
    freeze,
    record_acceptance,
    record_rejection,
    record_session,
    record_unresolved_failure,
    release_claim,
)
from wad.models import Buyer, Contract, Invoice, Seller
from wad.schema import SchemaValidationError
from wad.tests.factories import make_contract, seal_token, store_invoice
from wad.tests.pages import refused

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from wad.ksef.invoice import Invoice as DomainInvoice

PERIOD = (datetime.date(2026, 7, 1), datetime.date(2026, 7, 31))
CREATED_AT = datetime.datetime(2026, 8, 12, 9, 30, tzinfo=datetime.UTC)


class InvoiceTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1, 00-001 Warszawa",
            country="PL",
            nip="5206611611",
        )
        seal_token(self.seller, "tok")
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1, 8001 Zurich",
            country="CH",
            tax_id="CHE-123.456.789",
        )
        self.contract = self._contract("FENNWERK")

    def _contract(self, name: str) -> Contract:
        return make_contract(
            self.user,
            name=name,
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
        )

    def _draft(self, contract: Contract | None = None) -> Invoice:
        return store_invoice(contract or self.contract, month=PERIOD[0])


class NumberingTests(InvoiceTestCase):
    def test_numbers_run_in_a_monthly_series(self) -> None:
        assert next_number(self.user, PERIOD[0]) == "202607-1"

        self._draft()

        assert next_number(self.user, PERIOD[0]) == "202607-2"

    def test_the_series_is_shared_across_a_users_contracts(self) -> None:
        """A per-contract series lets two contracts mint the same number for one issuer."""
        first = self._draft()
        second = self._draft(self._contract("Other client"))

        assert first.number != second.number

    def test_a_number_cannot_be_reused_within_a_user(self) -> None:
        first = self._draft()

        with pytest.raises(IntegrityError), transaction.atomic():
            Invoice.objects.create(
                contract=self.contract,
                user=self.user,
                number=first.number,
                issue_date=first.issue_date,
                currency="CHF",
                period_start=PERIOD[0],
                period_end=PERIOD[1],
                seller_name="Sarniecki Software",
                seller_address="ul. X",
                buyer_name="B",
                buyer_address="C",
                buyer_country="CH",
            )

    def test_two_users_may_hold_the_same_number(self) -> None:
        """The series identifies invoices for one issuer, not across the whole instance."""
        other = User.objects.create_user(username="other")
        contract = make_contract(
            other,
            name="Theirs",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
            buyer=Buyer.objects.create(user=other, name="Theirs AG", address="Bahnhofstrasse 2", country="CH"),
        )

        assert next_number(other, PERIOD[0]) == next_number(self.user, PERIOD[0])
        assert store_invoice(contract, month=PERIOD[0], currency="EUR").number == self._draft().number


class DraftTests(InvoiceTestCase):
    def test_a_draft_copies_the_seller_from_the_contract(self) -> None:
        """An invoice already issued must not change when the seller is later edited."""
        record = self._draft()
        self.seller.name = "Renamed"
        self.seller.save()
        record.refresh_from_db()

        assert record.seller_name == "Sarniecki Software"

    def test_a_draft_holds_its_lines(self) -> None:
        record = self._draft()

        assert [line.description for line in record.lines.all()] == ["Software development services"]
        assert record.net_total == decimal.Decimal("14400.00")

    def test_a_draft_has_no_xml_until_it_is_frozen(self) -> None:
        record = self._draft()

        assert not record.xml
        assert record.frozen_at is None


class FreezeTests(InvoiceTestCase):
    def test_freezing_stores_the_bytes_and_their_digest(self) -> None:
        record = self._draft()
        freeze(record)

        assert bytes(record.xml).startswith(b"<?xml")  # ty: ignore[invalid-argument-type]
        assert len(record.xml_sha256) == 64
        assert record.frozen_at is not None

    def test_freezing_twice_keeps_the_same_bytes(self) -> None:
        """The digest is what the verification code resolves to, and what stops one
        invoice becoming two. Re-rendering per attempt would change it every second.
        """
        record = self._draft()
        freeze(record)
        first = bytes(record.xml), record.xml_sha256, record.frozen_at  # ty: ignore[invalid-argument-type]

        freeze(record)

        assert (bytes(record.xml), record.xml_sha256, record.frozen_at) == first  # ty: ignore[invalid-argument-type]

    def test_a_retry_after_a_failed_send_sends_identical_bytes(self) -> None:
        record = self._draft()
        freeze(record)
        claim_for_sending(record)
        release_claim(record, error="401 rejected credential")
        digest = record.xml_sha256

        freeze(record)
        claim_for_sending(record)

        assert record.xml_sha256 == digest

    def _frozen_without_the_prefix(self) -> tuple[Invoice, bytes]:
        """A draft to an EU buyer whose file was made before files stated PL before the NIP."""
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(buyer_country="DE", buyer_tax_id="123456789", vat_treatment="np II")
        record.refresh_from_db()
        freeze(record)
        earlier = bytes(record.xml).replace(b"<PrefiksPodatnika>PL</PrefiksPodatnika>", b"")  # ty: ignore[invalid-argument-type]
        digest = hashlib.sha256(earlier).hexdigest()
        Invoice.objects.filter(pk=record.pk).update(xml=earlier, xml_sha256=digest)
        record.refresh_from_db()

        return record, earlier

    def test_a_draft_s_file_from_before_a_change_to_what_files_state_is_made_again(self) -> None:
        record, _ = self._frozen_without_the_prefix()

        freeze(record)
        claim_for_sending(record)

        stored = Invoice.objects.get(pk=record.pk)
        assert stored.xml is not None
        assert fa3.states_seller_prefix(bytes(stored.xml))
        assert stored.xml_sha256 == hashlib.sha256(bytes(stored.xml)).hexdigest()

    def test_an_invoice_past_a_draft_keeps_the_file_it_was_sent_with(self) -> None:
        for state in (Invoice.State.SENDING, Invoice.State.ACCEPTED, Invoice.State.REJECTED):
            with self.subTest(state=state):
                Invoice.objects.all().delete()
                record, earlier = self._frozen_without_the_prefix()
                Invoice.objects.filter(pk=record.pk).update(state=state)
                record.refresh_from_db()

                freeze(record)

                assert bytes(Invoice.objects.get(pk=record.pk).xml) == earlier  # ty: ignore[invalid-argument-type]

    def _rejected_and_saved_unchanged(self) -> tuple[Invoice, bytes]:
        """A draft again, with the file KSeF refused, as `drafting.save` leaves it."""
        record, earlier = self._frozen_without_the_prefix()
        claim_for_sending(record)
        record_rejection(record, error="KSeF already has an invoice with this number.")
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.DRAFT, error="", session_state="")
        record.refresh_from_db()

        return record, earlier

    def test_a_rejected_invoice_saved_unchanged_keeps_the_file_ksef_may_hold(self) -> None:
        """KSeF's copy is recognised by the digest of the stored file."""
        record, earlier = self._rejected_and_saved_unchanged()

        freeze(record)
        assert bytes(record.xml) == earlier  # ty: ignore[invalid-argument-type]

        # A send that then fails before it reaches KSeF says nothing of what KSeF holds.
        claim_for_sending(record)
        release_claim(record, error="KSeF could not be reached.")
        freeze(record)
        assert bytes(record.xml) == earlier  # ty: ignore[invalid-argument-type]

    def test_a_file_made_after_a_rejection_is_made_again(self) -> None:
        """The invoice was edited after KSeF refused it, so KSeF never got the file it has now."""
        record, earlier = self._rejected_and_saved_unchanged()
        Invoice.objects.filter(pk=record.pk).update(xml=None, xml_sha256="", frozen_at=None)
        record.refresh_from_db()
        freeze(record)
        Invoice.objects.filter(pk=record.pk).update(xml=earlier)
        record.refresh_from_db()

        freeze(record)

        assert fa3.states_seller_prefix(bytes(record.xml))  # ty: ignore[invalid-argument-type]

    def test_a_draft_whose_send_failed_before_ksef_got_it_is_made_again(self) -> None:
        record, _ = self._frozen_without_the_prefix()
        claim_for_sending(record)
        release_claim(record, error="KSeF could not be reached.")

        freeze(record)

        assert fa3.states_seller_prefix(bytes(record.xml))  # ty: ignore[invalid-argument-type]

    def test_a_correction_states_the_seller_as_the_corrected_invoice_s_file_does(self) -> None:
        """An invoice sent without PL before the NIP is corrected by one that adds it."""
        original, _ = self._frozen_without_the_prefix()
        correction = store_invoice(self._contract("Other client"), month=PERIOD[0])
        Invoice.objects.filter(pk=correction.pk).update(
            corrects=original,
            correction_reason="Days corrected",
            buyer_country="DE",
            buyer_tax_id="123456789",
            vat_treatment="np II",
        )
        correction.refresh_from_db()

        freeze(correction)
        assert b"<Podmiot1K>" in bytes(correction.xml)  # ty: ignore[invalid-argument-type]

        freeze(original)
        correction = Invoice.objects.get(pk=correction.pk)
        freeze(correction)
        assert b"<Podmiot1K>" not in bytes(correction.xml)  # ty: ignore[invalid-argument-type]

    def test_a_line_saved_at_0_after_the_page_checked_it_is_refused(self) -> None:
        """Send and Test in KSeF demo refuse a line priced 0 before they freeze, and a second
        tab can save one between the two. Both renders would read it, so the freeze refuses it."""
        record = self._draft()
        record.lines.update(unit_net_price=0)

        with pytest.raises(InvoiceStateError, match="has a price of 0"):
            freeze(record)

        stored = Invoice.objects.get(pk=record.pk)
        assert not stored.xml
        assert stored.xml_sha256 == ""

    def test_a_line_without_a_description_is_refused(self) -> None:
        """By the schema, before the lines are asked about: FA(3) cannot state one."""
        record = self._draft()
        record.lines.update(description="")

        with pytest.raises(SchemaValidationError, match="P_7"):
            freeze(record)

        assert not Invoice.objects.get(pk=record.pk).xml

    def test_a_document_the_library_refuses_to_build_is_refused_as_the_schema_refuses_one(self) -> None:
        """Its own exception is one of KSeF's too, and KSeF has not been asked."""
        record = self._draft()
        record.lines.update(quantity=0)

        with pytest.raises(SchemaValidationError):
            freeze(record)


def _ticking() -> Iterator[datetime.datetime]:
    """A clock a minute further on at every reading, so two renders never share a timestamp."""
    for minutes in itertools.count():
        yield CREATED_AT + datetime.timedelta(minutes=minutes)


class ConcurrentFreezeTests(InvoiceTestCase):
    """Two requests freezing one draft, the slower still validating while the other moves on.

    Validation is where a request spends long enough for another to run. Each test does the other
    request's work at that moment, inside the slower one's call to validate.
    """

    def _freezing_slowly(self, record: Invoice, meanwhile: Callable[[], object]) -> None:
        """Freeze `record`, running `meanwhile` once while its bytes are being validated."""
        pending = [meanwhile]

        def validating(xml: bytes) -> None:
            validation.validate(xml)
            if pending:
                pending.pop()()

        with (
            mock.patch("wad.ksef.submission.validate", side_effect=validating),
            mock.patch("wad.ksef.submission.now_in_poland", side_effect=_ticking()),
        ):
            freeze(record)

    def test_the_bytes_frozen_first_are_the_ones_kept(self) -> None:
        """What KSeF received has to stay on the row, or the verification code resolves to
        a document KSeF does not hold."""
        faster = self._draft()
        slower = Invoice.objects.get(pk=faster.pk)

        def faster_freezes_and_sends() -> None:
            freeze(faster)
            claim_for_sending(faster)

        self._freezing_slowly(slower, faster_freezes_and_sends)

        stored = Invoice.objects.get(pk=faster.pk)
        assert stored.state == Invoice.State.SENDING
        assert stored.xml_sha256 == faster.xml_sha256
        assert bytes(stored.xml) == bytes(faster.xml)  # ty: ignore[invalid-argument-type]
        assert slower.xml_sha256 == faster.xml_sha256

    def test_bytes_for_details_edited_meanwhile_are_refused(self) -> None:
        """They describe an invoice that no longer exists, so storing them would send it."""
        record = self._draft()

        def edited() -> None:
            Invoice.objects.filter(pk=record.pk).update(buyer_name="Another AG")

        with pytest.raises(InvoiceStateError, match="changed while it was being prepared"):
            self._freezing_slowly(record, edited)

        stored = Invoice.objects.get(pk=record.pk)
        assert not stored.xml
        assert stored.xml_sha256 == ""

    def test_bytes_for_a_party_saved_meanwhile_are_refused(self) -> None:
        """Saving a party copies it onto the draft, which then no longer renders to those bytes."""
        record = self._draft()

        def party_saved() -> None:
            self.buyer.name = "Another AG"
            self.buyer.save()
            refresh_drafts(self.buyer)

        with pytest.raises(InvoiceStateError, match="changed while it was being prepared"):
            self._freezing_slowly(record, party_saved)

        stored = Invoice.objects.get(pk=record.pk)
        assert stored.buyer_name == "Another AG"
        assert stored.xml_sha256 == ""


class ClaimTests(InvoiceTestCase):
    def test_bytes_an_edit_discarded_cannot_be_claimed(self) -> None:
        """An edit between freezing and claiming leaves nothing validated to send."""
        record = self._draft()
        freeze(record)
        Invoice.objects.filter(pk=record.pk).update(buyer_name="Another AG", xml=None, xml_sha256="", frozen_at=None)

        with pytest.raises(InvoiceStateError, match="changed while it was being sent"):
            claim_for_sending(record)

        assert Invoice.objects.get(pk=record.pk).state == Invoice.State.DRAFT

    def test_a_party_saved_between_freezing_and_claiming_leaves_what_goes_out(self) -> None:
        """The frozen bytes keep the draft out of the party's refresh, so they and the copy they
        were rendered from are what is claimed."""
        record = self._draft()
        freeze(record)
        self.buyer.name = "Another AG"
        self.buyer.save()
        refresh_drafts(self.buyer)

        claim_for_sending(record)

        stored = Invoice.objects.get(pk=record.pk)
        assert stored.state == Invoice.State.SENDING
        assert stored.buyer_name == "Example AG"
        assert bytes(stored.xml) == fa3.render(to_domain(stored), stored.frozen_at)  # ty: ignore[invalid-argument-type]

    def test_claiming_moves_the_invoice_into_sending(self) -> None:
        record = self._draft()
        claim_for_sending(record)

        assert record.state == Invoice.State.SENDING
        assert record.sent_at is not None

    def test_only_one_claim_can_succeed(self) -> None:
        """Two requests arriving together must not both reach KSeF with the same invoice."""
        record = self._draft()
        claim_for_sending(record)

        with pytest.raises(InvoiceStateError, match="is being sent to KSeF"):
            claim_for_sending(Invoice.objects.get(pk=record.pk))

    def test_an_accepted_invoice_cannot_be_sent_again(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        with pytest.raises(InvoiceStateError, match="is already issued"):
            claim_for_sending(record)


class SettlementTests(InvoiceTestCase):
    def test_acceptance_stores_the_ksef_number_and_receipt(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        assert record.state == Invoice.State.ACCEPTED
        assert record.ksef_number == "5206611611-20260813-AABBCC-DD"
        assert record.settled_at is not None

    def test_rejection_records_the_reason(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        record_rejection(record, error="21001 Niepoprawny format")

        assert record.state == Invoice.State.REJECTED
        assert "21001" in record.error

    def test_an_invoice_cannot_be_settled_twice(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        with pytest.raises(InvoiceStateError, match="is already issued"):
            record_rejection(record, error="late rejection")

    def test_settling_requires_a_claim_first(self) -> None:
        record = self._draft()

        with pytest.raises(InvoiceStateError, match="is a draft"):
            record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")


class UnresolvedFailureTests(InvoiceTestCase):
    def test_a_transport_failure_leaves_the_invoice_in_flight(self) -> None:
        """Losing the connection says nothing about what KSeF did, so it stays unsettled."""
        record = self._draft()
        claim_for_sending(record)
        record_unresolved_failure(record, error="connection reset")

        assert record.state == Invoice.State.SENDING
        assert record.error == "connection reset"

    def test_an_unresolved_invoice_cannot_be_resent(self) -> None:
        """The whole point: an unknown outcome must never be retried blindly."""
        record = self._draft()
        claim_for_sending(record)
        record_unresolved_failure(record, error="connection reset")

        with pytest.raises(InvoiceStateError, match="is being sent to KSeF"):
            claim_for_sending(record)

    def test_references_survive_for_later_resolution(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        record_session(record, session_reference="20260813-SE-ABC", invoice_reference="20260813-EE-XYZ")

        assert record.session_reference == "20260813-SE-ABC"
        assert record.invoice_reference == "20260813-EE-XYZ"

    def test_references_of_an_earlier_send_are_not_written_onto_a_later_one(self) -> None:
        """Asking KSeF takes a while, and the invoice can be released and sent again meanwhile."""
        record = self._draft()
        claim_for_sending(record)
        stale = Invoice.objects.get(pk=record.pk)
        release_claim(record, error="Lost")
        claim_for_sending(record)

        with pytest.raises(InvoiceStateError, match="changed while it was with KSeF"):
            record_session(stale, invoice_reference="20260813-EE-XYZ")

        record.refresh_from_db()
        assert record.state == Invoice.State.SENDING
        assert record.invoice_reference == ""
        # Refreshed, so whoever asked reports where the invoice stands now.
        assert stale.sent_at == record.sent_at

    def test_recording_references_keeps_the_record_one_of_its_own_send(self) -> None:
        """Only what was written is set on it. Reloading it whole could pick up a later send's
        claim, which what is settled next with this record would then match.
        """
        record = self._draft()
        claim_for_sending(record)
        Invoice.objects.filter(pk=record.pk).update(error="Written elsewhere")

        record_session(record, invoice_reference="20260813-EE-XYZ")

        assert record.invoice_reference == "20260813-EE-XYZ"
        assert record.error == ""

    def test_a_failure_of_an_earlier_send_is_not_written_onto_a_later_one(self) -> None:
        """A recorded failure lets resolving close the send's session, which a later send may
        still be using.
        """
        record = self._draft()
        claim_for_sending(record)
        stale = Invoice.objects.get(pk=record.pk)
        release_claim(record, error="Lost")
        claim_for_sending(record)

        record_unresolved_failure(stale, error="Late")

        record.refresh_from_db()
        assert record.error == ""


class ReleaseTests(InvoiceTestCase):
    def test_a_send_that_never_opened_a_session_returns_to_draft(self) -> None:
        record = self._draft()
        claim_for_sending(record)
        release_claim(record, error="401 Nieprawidlowy token")

        assert record.state == Invoice.State.DRAFT
        assert record.sent_at is None

    def test_releasing_a_settled_invoice_changes_nothing(self) -> None:
        """This runs while handling a failure, so it must never undo a known outcome."""
        record = self._draft()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        release_claim(record, error="late failure")

        assert record.state == Invoice.State.ACCEPTED


class ContractDeletionTests(InvoiceTestCase):
    def test_a_contract_with_invoices_is_protected(self) -> None:
        """Invoices are legal records and must outlive the contract they were billed against."""
        self._draft()

        self.client.force_login(self.user)
        response = self.client.post(f"/contracts/{self.contract.pk}/delete/", {"name": self.contract.name})

        edit_url = f"/contracts/{self.contract.pk}/settings/"
        assert refused(response, to=edit_url) == f"Not deleted: {self.contract.name} has invoices."
        self.assertContains(self.client.get(edit_url), f"Not deleted: {self.contract.name} has invoices.")
        assert Contract.objects.filter(pk=self.contract.pk).exists()


class BuyerMappingTests(InvoiceTestCase):
    def test_an_invoice_to_a_private_person_is_not_rendered(self) -> None:
        """Such a sale is usually taxed in Poland, which FA(3) as rendered here never states."""
        self.buyer.tax_id = ""
        self.buyer.is_business = False
        self.buyer.save()
        record = self._draft()

        with pytest.raises(UnsupportedSaleError, match="private persons"):
            to_domain(record)


class PaymentMappingTests(InvoiceTestCase):
    """What a stored invoice's payment details become on the way to FA(3).

    The record holds them as the seller typed them, for a document to print. What FA(3) takes
    is narrower, and this is where the two are reconciled.
    """

    def _domain(self, **fields: object) -> DomainInvoice:
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(**fields)
        record.refresh_from_db()

        return to_domain(record)

    def test_the_account_loses_the_spaces_it_is_written_with(self) -> None:
        """An IBAN is readable in groups of four and paid in one run of characters."""
        domain = self._domain(iban="PL61 1090 1014 0000 0712 1981 2874")

        assert domain.payment is not None
        assert domain.payment.account_number == "PL61109010140000071219812874"

    def test_the_due_date_is_carried(self) -> None:
        domain = self._domain(due_date=datetime.date(2026, 9, 16))

        assert domain.payment is not None
        assert domain.payment.due_date == datetime.date(2026, 9, 16)

    def test_an_invoice_that_says_nothing_about_paying_has_no_terms(self) -> None:
        assert self._domain(iban="", due_date=None).payment is None

    def test_the_account_holder_is_not_sent(self) -> None:
        """FA(3) says an account belongs to somebody else with its factoring fields, so a name
        in the account's description would be saying it the wrong way. Where the holder is
        the seller, the XML names them already."""
        domain = self._domain(iban="PL61109010140000071219812874", account_holder="Somebody Else")
        xml = fa3.render(domain, CREATED_AT)

        assert b"Somebody Else" not in xml

    def test_the_payment_reference_is_not_sent(self) -> None:
        """FA(3) keeps no field for one, and it defaults to the number the invoice carries."""
        domain = self._domain(iban="PL61109010140000071219812874", payment_reference="Ref 12345")

        assert b"Ref 12345" not in fa3.render(domain, CREATED_AT)

    def test_the_sellers_note_is_sent(self) -> None:
        domain = self._domain(vat_note="Reverse charge applies.")

        assert domain.note == "Reverse charge applies."
        assert b"Reverse charge applies." in fa3.render(domain, CREATED_AT)

    def test_the_printed_tax_ids_are_not_sent(self) -> None:
        """KSeF identifies both parties by the structured identifiers the XML already holds."""
        domain = self._domain(seller_tax_ids="KVK 12345678", buyer_tax_ids="CHE-123.456.789 MWST")
        xml = fa3.render(domain, CREATED_AT)

        assert b"KVK" not in xml
        assert b"MWST" not in xml
