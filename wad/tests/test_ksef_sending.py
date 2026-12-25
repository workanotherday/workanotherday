from __future__ import annotations

import contextlib
import datetime
import json
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.conf import settings
from django.db.models import QuerySet
from django.test import TestCase
from ksef2 import (
    ExceptionCode,
    KSeFApiError,
    KSeFAuthError,
    KSeFException,
    KSeFPermissionDeniedError,
    KSeFTransportError,
)
from ksef2.models import InvoiceStatusInfo, SessionInvoiceStatusResponse
from ksef2.raw import spec

from wad import keys
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.fakes.ksef import (
    AES_KEY,
    IV,
    REFUSED,
    SESSION_CLOSED,
    SESSION_OPEN,
    TRANSPORT_FAILED,
    Ksef,
    Outcome,
    token_digest,
)
from wad.ksef import fa3
from wad.ksef.sending import SEND_LAPSES, _accepted_number, error_message, fetch_missing_upo, rehearse, resolve, send
from wad.ksef.submission import InvoiceStateError, claim_for_sending, freeze
from wad.ksef.verification import verification_url
from wad.models import Buyer, Contract, Invoice, KsefEnvironment, Seller
from wad.tests.clock import now_is
from wad.tests.factories import make_contract, seal_token, store_invoice
from wad.tests.ksef import SandboxTaxpayer, sandbox_taxpayer, sent, talking_to, tokens

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from ksef2.models import TokenPermission

    from wad.ksef.invoice import Invoice as DomainInvoice

# The seller's own token, as the views hand it in once they have unsealed it.
TOKEN = "test-token"

TODAY = today_in_poland()
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)


def _contract() -> Contract:
    """A contract set up to issue, as the KSeF view tests set one up."""
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="owner")
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. Przykladowa 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
    )
    seal_token(seller, TOKEN)
    buyer = Buyer.objects.create(
        user=user,
        name="Example AG",
        address="Bahnhofstrasse 1, 8001 Zurich",
        country="CH",
        tax_id="CHE-123.456.789",
    )

    return make_contract(
        user,
        name="FENNWERK",
        seller_country="PL",
        buyer_country="CH",
        max_working_days=220,
        start_date=datetime.date(2020, 1, 1),
        end_date=datetime.date(2030, 12, 31),
        seller=seller,
        buyer=buyer,
    )


def _connection_refused() -> KSeFTransportError:
    """What the library raises where the connection to KSeF fails before a request reaches it."""
    return KSeFTransportError(
        TRANSPORT_FAILED, cause_type="ConnectError", cause_message="[Errno 111] Connection refused"
    )


class WorkerKilled(BaseException):
    """A worker killed mid-send: nothing in the send catches it, as nothing runs on a SIGKILL."""


def _killed_after(step: Callable[..., object]) -> Callable[..., object]:
    """`step` as the fake carries it out, followed by the worker that asked for it being killed."""

    def killed(*args: object, **kwargs: object) -> object:
        step(*args, **kwargs)
        raise WorkerKilled

    return killed


def _reported(
    *,
    ksef_number: str | None,
    code: int,
    extensions: dict[str, str | None] | None = None,
) -> SessionInvoiceStatusResponse:
    return SessionInvoiceStatusResponse(
        ordinal_number=1,
        reference_number="20260813-EE-0000000001-0000000002-03",
        invoice_hash="thwZHAihCCweG9Gj72oVM2BGZyFdAfU71gufeH7AwMI=",
        invoicing_date=datetime.datetime(2026, 8, 13, 9, 30, tzinfo=datetime.UTC),
        ksef_number=ksef_number,
        status=InvoiceStatusInfo(code=code, description="", details=None, extensions=extensions),
    )


class ErrorMessageTests(TestCase):
    def test_a_refusal_says_what_ksef_said_without_the_librarys_hint(self) -> None:
        """The hint names the library's own methods, which mean nothing to the seller."""
        said = "KSeF rejected POST /auth/ksef-token (HTTP 401, KSeF code 21301): Brak autoryzacji."
        error = KSeFAuthError(401, said, hint="Authenticate again with `client.authentication.with_token()`.")

        assert error_message(error) == said

    def test_a_lost_connection_says_what_it_failed_with(self) -> None:
        error = KSeFTransportError(
            TRANSPORT_FAILED,
            hint="Check `session.list_invoices()` before resending the invoice.",
            cause_type="RemoteProtocolError",
            cause_message="Server disconnected without sending a response.",
            outcome_ambiguous=True,
        )

        assert error_message(error) == "Server disconnected without sending a response."

    def test_a_lost_connection_without_a_cause_says_ksef_could_not_be_reached(self) -> None:
        error = KSeFTransportError(TRANSPORT_FAILED, cause_type="ReadTimeout", cause_message="")

        assert error_message(error) == "KSeF could not be reached."

    def test_an_api_error_built_from_its_status_says_its_message(self) -> None:
        """Built status first, as the fake builds the ones it answers with."""
        error = KSeFApiError(400, ExceptionCode.VALIDATION_ERROR, "No session.", hint="Check the reference.")

        assert error_message(error) == "No session."


class AcceptedNumberTests(TestCase):
    def test_the_number_is_read_from_the_response(self) -> None:
        """It sits alongside the status, not inside it. Reading the wrong object would
        silently store an empty number for every accepted invoice.
        """
        reported = _reported(ksef_number="5206611611-20260813-0A1B2C3D4E5F-EC", code=200)

        assert _accepted_number(reported) == "5206611611-20260813-0A1B2C3D4E5F-EC"

    def test_a_duplicate_reports_the_original_number(self) -> None:
        """A duplicate carries no number of its own, only a pointer to the invoice it repeats."""
        reported = _reported(
            ksef_number=None,
            code=440,
            extensions={"originalKsefNumber": "5206611611-20260813-5F4E3D2C1B0A-34"},
        )

        assert _accepted_number(reported) == "5206611611-20260813-5F4E3D2C1B0A-34"

    def test_no_number_anywhere_yields_nothing(self) -> None:
        assert _accepted_number(_reported(ksef_number=None, code=150)) == ""


class SendTests(TestCase):
    """What a send leaves behind, at each point it can stop."""

    def setUp(self) -> None:
        super().setUp()

        self.contract = _contract()
        self.record = store_invoice(self.contract, month=LAST_MONTH)

    def test_a_successful_send_leaves_the_invoice_in_flight_with_its_references(self) -> None:
        """Sending does not settle an invoice: KSeF is asked afterwards what became of it."""
        with talking_to() as ksef:
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        [session] = ksef.sessions()
        [received] = ksef.invoices()
        assert self.record.state == Invoice.State.SENDING
        assert self.record.session_reference == session.reference
        assert self.record.invoice_reference == received.reference
        assert session.closed

    def test_the_bytes_sent_are_the_bytes_that_were_frozen(self) -> None:
        """The digest the verification page resolves is taken over exactly these bytes."""
        with talking_to() as ksef:
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert sent(ksef) == bytes(self.record.xml)  # ty: ignore[invalid-argument-type]

    def test_the_stored_session_keeps_its_key_material(self) -> None:
        """Resuming the session needs its AES key and IV, which the library's model dumps mask."""
        with talking_to():
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert AES_KEY in self.record.session_state
        assert IV in self.record.session_state

    def test_a_failure_before_a_session_exists_returns_the_invoice_to_draft(self) -> None:
        """Nothing was submitted, so the invoice can simply be sent again once fixed."""
        with talking_to() as ksef:
            ksef.answer_next(Outcome.REFUSE_TOKEN)

            with pytest.raises(KSeFException):
                send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert "The token was refused" in self.record.error

    def test_a_failure_after_a_session_exists_leaves_the_invoice_in_flight(self) -> None:
        """Losing the connection says nothing about whether KSeF accepted it, so it is not resent."""
        with talking_to() as ksef:
            ksef.answer_next(Outcome.DROP)

            with pytest.raises(KSeFTransportError):
                send(self.record, TOKEN)

        self.record.refresh_from_db()
        [session] = ksef.sessions()
        assert self.record.state == Invoice.State.SENDING
        assert self.record.session_reference == session.reference
        assert "Server disconnected" in self.record.error

    def test_a_connection_lost_before_a_session_exists_returns_the_invoice_to_draft(self) -> None:
        """Settled as a refusal before a session is."""
        lost = _connection_refused()

        with talking_to(), mock.patch.object(Ksef, "authenticate", side_effect=lost), pytest.raises(KSeFTransportError):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert "Connection refused" in self.record.error

    def test_a_ksef_failure_after_a_session_exists_leaves_the_invoice_in_flight(self) -> None:
        """Settled as a lost connection after a session is."""
        failed = KSeFApiError(500, ExceptionCode.UNKNOWN_ERROR, "Internal error")

        with talking_to() as ksef, mock.patch.object(Ksef, "receive", side_effect=failed), pytest.raises(KSeFApiError):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        [session] = ksef.sessions()
        assert self.record.state == Invoice.State.SENDING
        assert self.record.session_reference == session.reference
        assert "Internal error" in self.record.error

    def test_a_send_is_judged_by_its_own_references(self) -> None:
        """A refused invoice edited back to a draft still carries the references of the send KSeF
        refused. A resend that fails before its own session opens returns it to a draft, where
        those references would have left it in flight with nothing to ask about.
        """
        Invoice.objects.filter(pk=self.record.pk).update(
            session_reference="20260813-SO-0000000001-0000000002-03",
            invoice_reference="20260813-EE-0000000001-0000000002-03",
        )
        self.record.refresh_from_db()

        with talking_to() as ksef:
            ksef.answer_next(Outcome.REFUSE_TOKEN)

            with pytest.raises(KSeFException):
                send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.session_reference == ""
        assert self.record.invoice_reference == ""

    def test_an_invoice_whose_seller_no_longer_matches_is_not_sent(self) -> None:
        """A re-pointed seller leaves a token that opens a session for somebody else."""
        self.contract.seller.nip = "1132480290"
        self.contract.seller.save()

        with talking_to() as ksef, pytest.raises(InvoiceStateError, match="now has NIP"):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert ksef.invoices() == []

    def test_an_invoice_with_no_token_to_send_with_is_not_claimed(self) -> None:
        """Refused before the claim, which would otherwise strand the invoice in flight."""
        with talking_to() as ksef, pytest.raises(InvoiceStateError, match="Add a KSeF token to"):
            send(self.record, "")

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert ksef.sessions() == []


class RehearsalTests(TestCase):
    """What a rehearsal answers, and what it leaves the invoice as.

    The point of one is that it changes nothing: whatever KSeF says, the invoice is still a
    draft afterwards and the send that follows is its first.
    """

    def setUp(self) -> None:
        super().setUp()

        self.contract = _contract()
        self.seller = self.contract.seller
        self.record = store_invoice(self.contract, month=LAST_MONTH)

    def test_an_accepted_rehearsal_reports_the_number_and_leaves_a_draft(self) -> None:
        with talking_to() as ksef:
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        self.record.refresh_from_db()
        [received] = ksef.invoices()
        assert rehearsal.accepted
        assert rehearsal.ksef_number == received.ksef_number
        assert rehearsal.ksef_number.startswith("5206611611-")
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.ksef_number == ""
        assert self.record.sent_at is None

    def test_an_accepted_rehearsal_says_where_the_invoice_can_be_read(self) -> None:
        """A verdict worth having is one that can be checked, which means a link to follow."""
        with talking_to():
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        self.record.refresh_from_db()
        assert rehearsal.verification_url.startswith("https://qr-demo.ksef.mf.gov.pl/invoice/5206611611/")
        # Over the bytes that were rehearsed, so the link resolves to what was actually sent.
        assert rehearsal.verification_url == verification_url(
            self.record.seller_nip,
            self.record.issue_date,
            self.record.xml_sha256,
            "https://qr-demo.ksef.mf.gov.pl",
        )

    def test_a_refused_rehearsal_has_nowhere_to_point(self) -> None:
        """KSeF holds no invoice it refused, so a link would resolve to nothing."""
        with talking_to() as ksef:
            ksef.answer_next(Outcome.REFUSE, "Refused")
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert rehearsal.verification_url == ""

    def test_a_rehearsal_goes_somewhere_other_than_where_the_seller_issues(self) -> None:
        """Rehearsing where it issues would be the send it is standing in for."""
        with talking_to() as ksef:
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert [session.environment for session in ksef.sessions()] == [KsefEnvironment.DEMO]
        assert rehearsal.environment == KsefEnvironment.DEMO

    def test_a_refused_rehearsal_reports_what_ksef_objected_to(self) -> None:
        """The details are the whole point: they name the field, and the description alone
        rarely says enough to fix the document with.
        """
        with talking_to() as ksef:
            ksef.answer_next(Outcome.REFUSE, "Podmiot2 is not valid")
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        self.record.refresh_from_db()
        assert not rehearsal.accepted
        assert "Podmiot2 is not valid" in rehearsal.error
        assert str(REFUSED) in rehearsal.error
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.error == ""

    def test_a_duplicate_counts_as_accepted(self) -> None:
        """The same frozen bytes rehearsed twice are an invoice that KSeF already holds."""
        with talking_to() as ksef:
            first = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")
            again = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert [received.status for received in ksef.invoices()] == ["duplicate", "accepted"]
        assert again.accepted
        assert again.ksef_number == first.ksef_number

    def _edited(self) -> None:
        """Change the draft, as saving its form does: the bytes frozen for the last rehearsal go."""
        Invoice.objects.filter(pk=self.record.pk).update(
            vat_note="Reverse charge", xml=None, xml_sha256="", frozen_at=None
        )
        self.record.refresh_from_db()

    def test_an_edited_draft_is_not_reported_accepted_for_what_it_was(self) -> None:
        """KSeF refuses it by its number, without judging it."""
        with talking_to():
            first = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")
            self._edited()
            again = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert not again.accepted
        assert again.error == (
            f"KSeF demo already has a different invoice {self.record.number}, KSeF number {first.ksef_number}."
        )

    def test_a_draft_whose_file_is_made_again_is_not_reported_accepted_for_the_last_one(self) -> None:
        """Rehearsed before a release that changes what files state, and again after it, unedited."""
        Invoice.objects.filter(pk=self.record.pk).update(
            buyer_country="DE", buyer_tax_id="123456789", vat_treatment="np II"
        )
        self.record.refresh_from_db()
        render = fa3.render

        def without_the_prefix(invoice: DomainInvoice, frozen_at: datetime.datetime) -> bytes:
            return render(invoice, frozen_at).replace(b"<PrefiksPodatnika>PL</PrefiksPodatnika>", b"")

        with talking_to():
            with mock.patch("wad.ksef.submission.fa3.render", without_the_prefix):
                first = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")
            again = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert first.accepted
        assert not again.accepted
        assert again.error == (
            f"KSeF demo already has a different invoice {self.record.number}, KSeF number {first.ksef_number}."
        )
        assert again.verification_url == ""

    def test_the_send_that_follows_sends_the_bytes_that_were_rehearsed(self) -> None:
        """Otherwise the rehearsal proved something about a different document."""
        with talking_to() as ksef:
            rehearse(self.record, KsefEnvironment.DEMO, "demo-token")
            send(self.record, TOKEN)

        sent_after, rehearsed = ksef.invoices()
        assert ksef.xml(rehearsed.reference) == ksef.xml(sent_after.reference)

    def test_a_rehearsal_that_never_settles_returns_no_verdict(self) -> None:
        """Silence is not acceptance, and must not be reported as one."""
        with (
            mock.patch("wad.ksef.sending.REHEARSAL_ATTEMPTS", 2),
            mock.patch("wad.ksef.sending.REHEARSAL_INTERVAL", 0),
            talking_to() as ksef,
        ):
            ksef.answer_next(Outcome.PROCESS)
            rehearsal = rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert not rehearsal.accepted
        assert rehearsal.error == f"KSeF demo is still processing invoice {self.record.number}. Send it to demo again."

    def test_a_rehearsal_without_a_token_is_refused(self) -> None:
        """A rehearsal authenticates as the taxpayer exactly as a send does."""
        with talking_to() as ksef, pytest.raises(InvoiceStateError, match="Enter your KSeF demo token"):
            rehearse(self.record, KsefEnvironment.DEMO, "")

        assert ksef.invoices() == []

    def test_the_token_handed_in_is_the_one_authenticated_with(self) -> None:
        """The seller's own token opens production, which is not where a rehearsal goes."""
        with talking_to() as ksef:
            rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        assert tokens(ksef) == [token_digest("demo-token")]

    def test_the_demo_session_is_closed_even_when_the_send_fails(self) -> None:
        """A rehearsal has nothing to come back for, so a session left open in demo is
        abandoned rather than kept - unlike a send, where it is what resolves an invoice.
        """
        with talking_to() as ksef:
            ksef.answer_next(Outcome.DROP)

            with pytest.raises(KSeFTransportError):
                rehearse(self.record, KsefEnvironment.DEMO, "demo-token")

        [session] = ksef.sessions()
        assert session.closed

    def test_rehearsing_in_production_is_refused(self) -> None:
        """An invoice production accepts is issued, which is the one thing a rehearsal
        must not do - so naming it is refused here rather than trusted to the caller.
        """
        with talking_to() as ksef, pytest.raises(InvoiceStateError, match="cannot be sent to production as a test"):
            rehearse(self.record, KsefEnvironment.PRODUCTION, "production-token")

        assert ksef.invoices() == []


class ResolveTests(TestCase):
    """What asking KSeF about an invoice in flight settles it as."""

    def setUp(self) -> None:
        super().setUp()

        self.contract = _contract()
        self.record = store_invoice(self.contract, month=LAST_MONTH)
        self.ksef = self.enterContext(talking_to())

    def _sent(self, outcome: Outcome = Outcome.ACCEPT, reason: str = "") -> None:
        """Send the invoice, the fake answering as chosen."""
        self.ksef.answer_next(outcome, reason)
        send(self.record, TOKEN)
        self.record.refresh_from_db()

    def test_an_accepted_invoice_settles_with_its_number_and_receipt(self) -> None:
        self._sent()

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        [received] = self.ksef.invoices()
        assert settled
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == received.ksef_number
        assert received.ksef_number in self.record.upo

    def test_a_session_stored_with_an_access_token_still_resumes(self) -> None:
        """As an invoice in flight across the upgrade to ksef2 1.x has it stored: an empty access
        token, the form code as a list and no format version."""
        self._sent()
        state = json.loads(self.record.session_state)
        stored = {
            "reference_number": state["reference_number"],
            "aes_key": AES_KEY,
            "iv": IV,
            "access_token": "",
            "form_code": ["FA (3)", "1-0E", "FA"],
            "valid_until": state["valid_until"],
        }
        Invoice.objects.filter(pk=self.record.pk).update(session_state=json.dumps(stored))
        self.record.refresh_from_db()

        with pytest.warns(DeprecationWarning, match="access_token"):
            settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.record.state == Invoice.State.ACCEPTED

    def test_a_duplicate_settles_as_accepted_under_the_original_number(self) -> None:
        """A duplicate is the outcome of a send that worked without us hearing about it: here,
        the same invoice accepted in the same KSeF before."""
        original = rehearse(self.record, KsefEnvironment.TEST, TOKEN)
        self._sent()

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.ksef.invoices()[0].status == "duplicate"
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == original.ksef_number
        assert not self.record.awaits_upo

    def _number_taken(self) -> str:
        """Have KSeF hold a different invoice under this one's number, and send this one. Gives that
        invoice's KSeF number."""
        original = rehearse(self.record, KsefEnvironment.TEST, TOKEN)
        Invoice.objects.filter(pk=self.record.pk).update(
            vat_note="Reverse charge", xml=None, xml_sha256="", frozen_at=None
        )
        self.record.refresh_from_db()
        self._sent()

        return original.ksef_number

    def test_an_invoice_whose_number_ksef_holds_for_another_is_rejected(self) -> None:
        """KSeF compares the seller, the kind and the number alone, so its duplicate can be an invoice
        issued elsewhere, and this one was never issued."""
        taken_by = self._number_taken()

        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.REJECTED
        assert self.record.ksef_number == ""
        assert self.record.error == (
            f"KSeF already has a different invoice {self.record.number}, KSeF number {taken_by}."
        )

    def test_a_token_that_cannot_read_the_original_says_so(self) -> None:
        taken_by = self._number_taken()
        self.ksef.answer_next(Outcome.REFUSE_READ)

        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.REJECTED
        assert self.record.error == (
            f"KSeF already has an invoice {self.record.number}, KSeF number {taken_by}. "
            "Your token can't read it to check that it is this one."
        )

    def test_this_very_invoice_is_recognised_once_the_token_can_read_it(self) -> None:
        """Rejected for a token that can't read KSeF's copy, then saved unchanged and sent again after
        a release that changed what files state."""
        original = rehearse(self.record, KsefEnvironment.TEST, TOKEN)
        self._sent()
        self.ksef.answer_next(Outcome.REFUSE_READ)
        assert resolve(self.record, TOKEN)
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.REJECTED

        Invoice.objects.filter(pk=self.record.pk).update(state=Invoice.State.DRAFT, error="", session_state="")
        self.record.refresh_from_db()
        render = fa3.render

        def with_a_change(invoice: DomainInvoice, frozen_at: datetime.datetime) -> bytes:
            return render(invoice, frozen_at) + b"<!-- changed -->"

        with mock.patch("wad.ksef.submission.fa3.render", with_a_change):
            self._sent()
        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == original.ksef_number

    def test_an_original_that_could_not_be_downloaded_leaves_the_invoice_in_flight(self) -> None:
        self._number_taken()
        self.ksef.answer_next(Outcome.UNREACHABLE)

        with pytest.raises(KSeFTransportError):
            resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING

    def test_an_original_ksef_blocks_the_reading_of_leaves_the_invoice_in_flight(self) -> None:
        """A 403 that is not for want of the permission to read: it says nothing about the token."""
        self._number_taken()
        details = spec.ForbiddenProblemDetails(
            title="Forbidden",
            status=403,
            detail="Zablokowane.",
            reasonCode="security-service-blocked",
            security={"incidentId": "1", "clientIp": "192.0.2.1"},
            timestamp=now_in_poland(),
        )
        blocked = KSeFPermissionDeniedError(403, "Forbidden", details)

        with mock.patch.object(Ksef, "download", side_effect=blocked), pytest.raises(KSeFPermissionDeniedError):
            resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING

    def test_a_duplicate_accepted_with_its_reference_stops_asking_for_a_receipt(self) -> None:
        """As duplicates were stored before their reference was dropped. KSeF has no receipt for them."""
        rehearse(self.record, KsefEnvironment.TEST, TOKEN)
        self._sent()
        reference = self.record.invoice_reference
        resolve(self.record, TOKEN)
        Invoice.objects.filter(pk=self.record.pk).update(invoice_reference=reference)
        self.record.refresh_from_db()
        assert self.record.awaits_upo

        fetch_missing_upo(self.record, TOKEN)

        assert self.record.state == Invoice.State.ACCEPTED
        assert not self.record.awaits_upo

    def test_a_duplicate_within_its_own_session_is_accepted_unread(self) -> None:
        """Only this invoice was sent in it, so the original is this one whatever the token can read."""
        self._sent()
        reported = _reported(
            ksef_number=None,
            code=440,
            extensions={
                "originalKsefNumber": "5206611611-20260813-5F4E3D2C1B0A-34",
                "originalSessionReferenceNumber": self.record.session_reference,
            },
        )

        with mock.patch.object(Ksef, "status", return_value=reported):
            assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == "5206611611-20260813-5F4E3D2C1B0A-34"

    def test_an_invoice_still_being_processed_is_left_alone(self) -> None:
        """Returning False is what lets a caller poll rather than settle it early."""
        self._sent(Outcome.PROCESS)

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert not settled
        assert self.record.state == Invoice.State.SENDING

    def test_an_invoice_settled_after_processing_is_accepted_when_asked_again(self) -> None:
        """What /fake/ does with an invoice the fake kept processing, the next poll finds."""
        self._sent(Outcome.PROCESS)
        resolve(self.record, TOKEN)

        assert self.ksef.settle(self.record.invoice_reference, accepted=True)
        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == self.ksef.invoices()[0].ksef_number

    def test_a_rejected_invoice_settles_with_what_ksef_said(self) -> None:
        self._sent(Outcome.REFUSE, "P_12 is malformed")

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.record.state == Invoice.State.REJECTED
        assert str(REFUSED) in self.record.error
        assert "semantyki" in self.record.error
        assert "P_12 is malformed" in self.record.error

    def test_a_missing_receipt_does_not_hold_up_acceptance(self) -> None:
        """The receipt is generated after the session closes, so it can lag behind."""
        self._sent()
        missing = KSeFApiError(400, ExceptionCode.UPO_NOT_FOUND, "No UPO yet.")

        with mock.patch.object(Ksef, "upo", side_effect=missing):
            settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.upo == ""

        with mock.patch.object(Ksef, "status") as status:
            fetch_missing_upo(self.record, TOKEN)

        status.assert_not_called()
        assert self.record.ksef_number in self.record.upo
        assert not self.record.awaits_upo

    def test_an_invoice_whose_answer_was_lost_is_found_in_its_session(self) -> None:
        """KSeF took it and the answer never came back, so there is no reference to ask about.
        Found in its session by its digest, it settles as it would have, and is not sent twice.
        """
        with pytest.raises(KSeFTransportError):
            self._sent(Outcome.DROP)

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        [session] = self.ksef.sessions()
        [received] = self.ksef.invoices()
        assert settled
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.invoice_reference == received.reference
        assert self.record.ksef_number == received.ksef_number
        assert session.closed

    def test_an_invoice_that_never_arrived_goes_back_to_draft(self) -> None:
        """Once its session is closed and processed and holds nothing, KSeF cannot take it any
        more, so sending it again issues it once.
        """
        with pytest.raises(KSeFTransportError):
            self._sent(Outcome.LOSE)

        settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert settled
        assert self.ksef.invoices() == []
        assert self.ksef.sessions()[0].closed
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.error == "The send did not reach KSeF. Send it again."

        send(self.record, TOKEN)
        resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert [received.status for received in self.ksef.invoices()] == ["accepted"]

    def test_an_invoice_not_found_stays_in_flight_while_its_session_is_processed(self) -> None:
        """A closed session KSeF has not finished processing may still list more, so finding
        nothing in it yet settles nothing.
        """
        with pytest.raises(KSeFTransportError):
            self._sent(Outcome.LOSE)

        def processing(*, closed: bool, codes: list[int]) -> int:
            del codes
            return SESSION_CLOSED if closed else SESSION_OPEN

        with mock.patch("wad.fakes.ksef._session_code", side_effect=processing):
            settled = resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert not settled
        assert self.record.state == Invoice.State.SENDING

        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT

    def test_a_send_still_running_is_left_alone(self) -> None:
        """The invoice page polls while the invoice is in flight, so another tab can ask about a
        send that has its session and is still waiting on the invoice. Closing that session would
        refuse an invoice that was about to go through.
        """
        polled = []
        receive = Ksef.receive

        def polled_while_sending(ksef: Ksef, session: object, xml: bytes) -> str:
            polled.append(resolve(Invoice.objects.get(pk=self.record.pk), TOKEN))
            return receive(ksef, session, xml)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(Ksef, "receive", autospec=True, side_effect=polled_while_sending):
            self._sent()

        # The send went on to close its session itself, which KSeF refuses for one closed already.
        assert polled == [False]
        assert self.record.error == ""
        assert self.record.invoice_reference == self.ksef.invoices()[0].reference
        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED

    def test_a_send_whose_worker_died_is_looked_for_once_it_has_lapsed(self) -> None:
        """A send killed with its worker records no failure, so it is looked for in its session
        once it has been claimed for longer than any send takes.
        """
        with pytest.raises(KSeFTransportError):
            self._sent(Outcome.LOSE)
        Invoice.objects.filter(pk=self.record.pk).update(error="")
        self.record.refresh_from_db()

        # Told apart without asking KSeF, which a page polling every few seconds would otherwise
        # authenticate with each time.
        with mock.patch("wad.ksef.sending.open_client") as client:
            assert not resolve(self.record, TOKEN)
        client.assert_not_called()

        claimed = self.record.sent_at - SEND_LAPSES  # ty: ignore[unsupported-operator]
        Invoice.objects.filter(pk=self.record.pk).update(sent_at=claimed)
        self.record.refresh_from_db()

        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT

    def test_a_send_whose_worker_died_before_its_session_was_recorded_goes_back_to_draft(self) -> None:
        """A send records its session before it uploads the invoice, so one killed with its worker
        before then left KSeF at most an empty session. Once it has lapsed, the invoice goes back
        to a draft and is sent once.
        """
        with (
            mock.patch.object(Ksef, "open_session", autospec=True, side_effect=_killed_after(Ksef.open_session)),
            pytest.raises(WorkerKilled),
        ):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING
        assert self.record.session_state == ""

        # Told apart without asking KSeF, as for a send whose answer was lost.
        with mock.patch("wad.ksef.sending.open_client") as client:
            assert not resolve(self.record, TOKEN)
        client.assert_not_called()

        claimed = self.record.sent_at - SEND_LAPSES  # ty: ignore[unsupported-operator]
        Invoice.objects.filter(pk=self.record.pk).update(sent_at=claimed)
        self.record.refresh_from_db()
        # Read by a second tab, which asks once the first has returned the invoice to a draft.
        other_tab = Invoice.objects.get(pk=self.record.pk)

        assert resolve(self.record, TOKEN)
        assert resolve(other_tab, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.error == "The send did not reach KSeF. Send it again."
        assert self.ksef.invoices() == []

        send(self.record, TOKEN)
        resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert len(self.ksef.sessions()) == 2
        assert [received.status for received in self.ksef.invoices()] == ["accepted"]

    def test_a_send_lapses_after_the_same_time_across_the_change_from_summer_time(self) -> None:
        """Claimed at 02:50 summer time on the night the clocks go back, a send that stopped before
        recording its session is an hour and five minutes old at 02:55 winter time, and has lapsed.
        The claimed record is the one the send holds, its time of claim in Polish time.
        """
        freeze(self.record)
        with now_is(datetime.datetime(2026, 10, 25, 2, 50, tzinfo=POLAND_TZ)):
            claim_for_sending(self.record)

        with now_is(datetime.datetime(2026, 10, 25, 2, 55, fold=1, tzinfo=POLAND_TZ)):
            assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT

    def test_a_send_that_outlives_its_release_uploads_nothing(self) -> None:
        """A send that hangs past the lapse is returned to a draft while it still runs. It finds
        its claim gone when it records its session, and stops before uploading.
        """
        open_session = Ksef.open_session

        def released_meanwhile(ksef: Ksef, *args: object) -> str:
            reference = open_session(ksef, *args)  # ty: ignore[invalid-argument-type]
            with mock.patch("wad.ksef.sending.SEND_LAPSES", datetime.timedelta(0)):
                resolve(Invoice.objects.get(pk=self.record.pk), TOKEN)

            return reference

        with (
            mock.patch.object(Ksef, "open_session", autospec=True, side_effect=released_meanwhile),
            pytest.raises(InvoiceStateError, match="Nothing was recorded"),
        ):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        assert self.record.error == "The send did not reach KSeF. Send it again."
        assert self.ksef.invoices() == []

    @contextlib.contextmanager
    def _sent_again_once_claimed(self) -> Generator[list[object]]:
        """Return the invoice to a draft and send it again, to the end, the moment a send's claim is
        written, as if that send stalled there for longer than the lapse.

        Yields when each send claimed it, the stalled one first.
        """
        update = QuerySet.update
        claimed_at: list[object] = []

        def sent_again_once_claimed(queryset: QuerySet, **fields: object) -> int:
            updated = update(queryset, **fields)
            if fields.get("state") == Invoice.State.SENDING:
                claimed_at.append(fields["sent_at"])
                if len(claimed_at) == 1:
                    with mock.patch("wad.ksef.sending.SEND_LAPSES", datetime.timedelta(0)):
                        resolve(Invoice.objects.get(pk=self.record.pk), TOKEN)
                    send(Invoice.objects.get(pk=self.record.pk), TOKEN)

            return updated

        with mock.patch.object(QuerySet, "update", autospec=True, side_effect=sent_again_once_claimed):
            yield claimed_at

    def _assert_left_with_the_second_send(self, claimed_at: list[object]) -> None:
        """The invoice is in flight with the second send alone, which settles as KSeF accepted it."""
        [_, second] = claimed_at
        [received] = self.ksef.invoices()
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING
        assert self.record.sent_at == second
        assert self.record.error == ""
        assert self.record.session_reference == received.session_reference
        assert self.record.invoice_reference == received.reference
        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == received.ksef_number

    def test_a_send_that_stalls_once_its_claim_is_written_leaves_the_next_send_alone(self) -> None:
        """A send can stall right after its claim is written, for longer than the lapse, and the
        invoice be returned to a draft and sent again meanwhile. It records its session only onto
        its own claim, so it finds the invoice claimed by the second send and stops before
        uploading, leaving the second send's references in place.
        """
        with (
            self._sent_again_once_claimed() as claimed_at,
            pytest.raises(InvoiceStateError, match="Nothing was recorded"),
        ):
            send(self.record, TOKEN)

        self._assert_left_with_the_second_send(claimed_at)

    def test_a_send_that_stalls_once_its_claim_is_written_and_then_fails_leaves_the_next_send_alone(self) -> None:
        """The stalled send loses its connection before opening a session, once the invoice was sent
        again. Its failure is its own: the second send is neither returned to a draft nor given an
        error, which would let resolving close its session while it may still be uploading.
        """
        authenticate = Ksef.authenticate
        authenticated: list[Ksef] = []

        def lost_for_the_stalled_send(ksef: Ksef) -> None:
            # The second send authenticates first, inside the stalled send's claim.
            authenticated.append(ksef)
            if len(authenticated) == 2:
                raise _connection_refused()

            authenticate(ksef)

        with (
            mock.patch.object(Ksef, "authenticate", autospec=True, side_effect=lost_for_the_stalled_send),
            self._sent_again_once_claimed() as claimed_at,
            pytest.raises(KSeFTransportError),
        ):
            send(self.record, TOKEN)

        self._assert_left_with_the_second_send(claimed_at)

    def test_a_session_recorded_since_the_invoice_was_read_keeps_it_in_flight(self) -> None:
        """A tab can read the invoice before its send records its session, and decide only after
        the send has uploaded it. Returning it to a draft then would let it be issued twice.
        """
        open_session = Ksef.open_session
        receive = Ksef.receive
        read_before: list[Invoice] = []
        released: list[bool] = []

        def read_after_opening(ksef: Ksef, *args: object) -> str:
            reference = open_session(ksef, *args)  # ty: ignore[invalid-argument-type]
            read_before.append(Invoice.objects.get(pk=self.record.pk))
            assert read_before[0].session_state == ""

            return reference

        def decided_while_uploading(ksef: Ksef, session: object, xml: bytes) -> str:
            with mock.patch("wad.ksef.sending.SEND_LAPSES", datetime.timedelta(0)):
                released.append(resolve(read_before[0], TOKEN))

            return receive(ksef, session, xml)  # ty: ignore[invalid-argument-type]

        with (
            mock.patch.object(Ksef, "open_session", autospec=True, side_effect=read_after_opening),
            mock.patch.object(Ksef, "receive", autospec=True, side_effect=decided_while_uploading),
        ):
            send(self.record, TOKEN)

        self.record.refresh_from_db()
        assert released == [False]
        assert self.record.state == Invoice.State.SENDING
        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert [received.status for received in self.ksef.invoices()] == ["accepted"]

    def test_an_answer_about_an_earlier_send_does_not_settle_a_later_one(self) -> None:
        """Two tabs can both find the session empty. If the first returns the invoice to a
        draft and it is sent again, the second must not return that new send to a draft too.
        """
        with pytest.raises(KSeFTransportError):
            self._sent(Outcome.LOSE)
        stale = Invoice.objects.get(pk=self.record.pk)

        resolve(self.record, TOKEN)
        self._sent()
        resolve(stale, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING
        assert resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.ACCEPTED
        assert [received.status for received in self.ksef.invoices()] == ["accepted"]

    def test_an_invoice_ksef_does_not_hold_stays_in_flight(self) -> None:
        """Asked about a reference it never received, KSeF refuses the question, which settles nothing."""
        self._sent()

        with talking_to(), pytest.raises(KSeFApiError):
            resolve(self.record, TOKEN)

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING


# What the sandbox taxpayer's owner logs in with, which their data key is wrapped under.
SANDBOX_PASSWORD = "a-long-and-unusual-passphrase"


@pytest.mark.live
class PublishedKSeFTests(TestCase):
    """The tests that issue an invoice in a KSeF rather than against the stand-in.

    Everything else in this file answers from the fake in `wad/fakes/ksef.py`, which is this
    application's own account of what KSeF does. That account cannot notice that the API moved, that a field
    it fills in is no longer accepted, or that what comes back is shaped differently - and the
    cost of finding out at the counter is an invoice that cannot be issued on the day it is
    dated, which is the day it has to be sent.

    They run against the test environment, where an accepted invoice is a test invoice and has
    no legal effect. Each issues a real one there each time it runs, which is what the
    environment is for.

    The invoice is dated today because KSeF reads an earlier date as an invoice issued offline,
    and demands a second QR code and a certificate for one. `store_invoice` dates it that way
    already.
    """

    # None here, because the autouse fixture stands aside for a test marked live.
    publisher: object | None

    # Acceptance takes a moment. Fifteen tries at two seconds outlasts that and still fails the
    # build rather than hanging it when KSeF stops answering.
    ATTEMPTS = 15
    INTERVAL = 2

    def test_an_invoice_is_issued_and_comes_back_with_a_number(self) -> None:
        record, _ = self._issued("invoice_write")

        assert record.xml, "The invoice was sent without its bytes being kept."
        assert record.ksef_number.startswith(record.seller_nip)

    def test_an_invoice_ksef_already_holds_is_told_from_another_with_its_number(self) -> None:
        """KSeF gives back the bytes it was sent, so the same invoice sent again is accepted under the
        number it has. Changed, it is refused."""
        record, token = self._issued("invoice_write", "invoice_read")
        held = record.ksef_number

        self._send_again(record, token)
        assert (record.state, record.ksef_number) == (Invoice.State.ACCEPTED, held), record.error

        self._send_again(record, token, vat_note="Reverse charge", xml=None, xml_sha256="", frozen_at=None)
        assert record.state == Invoice.State.REJECTED
        assert record.error == f"KSeF already has a different invoice {record.number}, KSeF number {held}."

    def test_a_token_that_only_sends_cannot_tell_them_apart(self) -> None:
        record, token = self._issued("invoice_write")

        self._send_again(record, token)

        assert record.state == Invoice.State.REJECTED
        assert "Your token can't read it" in record.error

    def _issued(self, *permissions: TokenPermission) -> tuple[Invoice, str]:
        """An invoice KSeF accepted, and the token it was sent with, holding these permissions."""
        assert self.publisher is None, "Nothing reached KSeF, so this proves nothing."

        # An invoice KSeF accepts in production is issued the moment it is accepted, and cannot
        # be withdrawn, only corrected - so the tests that really send say out loud which
        # KSeF they are sending to, and refuse before they send anything if that is not the sandbox.
        assert settings.KSEF_ENVIRONMENT == "TEST", "This issues an invoice, so it runs in the sandbox or not at all."
        assert not settings.FAKE_SUBMISSIONS, "KSeF is the fake, so this would prove nothing about KSeF."

        # On the real clock, rather than LAST_MONTH, which the module read on the clock the run is
        # held on, a month early in a run started before midnight on the last of a month.
        last_month = (today_in_poland().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        taxpayer = self.enterContext(sandbox_taxpayer(*permissions))
        contract = _sandbox_contract(taxpayer, last_month)
        record = store_invoice(contract, month=last_month)

        # Unsealed as a send from the page unseals it: under the data key logging in opens with
        # the password, from the seller as stored.
        data_key = keys.unlock(contract.user, SANDBOX_PASSWORD)
        token = keys.unseal(Seller.objects.get(pk=contract.seller.pk), data_key)

        self._send_settled(record, token)
        assert record.state == Invoice.State.ACCEPTED, record.error

        return record, token

    def _send_again(self, record: Invoice, token: str, **changes: object) -> None:
        """Send an accepted invoice once more, as if its acceptance had been lost, with these changes."""
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.DRAFT, ksef_number="", upo="", **changes)
        record.refresh_from_db()

        self._send_settled(record, token)

    def _send_settled(self, record: Invoice, token: str) -> None:
        """Send an invoice and wait until KSeF has settled it."""
        send(record, token)

        assert record.invoice_reference, "KSeF took no invoice, so there is nothing to resolve."
        assert record.state == Invoice.State.SENDING

        # Asserted by name: pytest prints the arguments of a call inside an assertion, and one is the token.
        settled = self._settled(record, token)
        assert settled, f"KSeF had not settled after {self.ATTEMPTS * self.INTERVAL}s."

    def _settled(self, record: Invoice, token: str) -> bool:
        """Ask until KSeF has made up its mind, or until we stop waiting.

        The wait goes between attempts rather than after the last one, so the whole allowance is
        spent asking rather than a final interval being slept through and then given up on.
        """
        for attempt in range(self.ATTEMPTS):
            if resolve(record, token):
                return True

            if attempt < self.ATTEMPTS - 1:
                time.sleep(self.INTERVAL)

        return False


def _sandbox_contract(taxpayer: SandboxTaxpayer, month: datetime.date) -> Contract:
    """A contract that issues as the sandbox taxpayer, billing a buyer outside the EU in `month`.

    The seller's NIP is the one the token was issued for, because a token opens a session for
    one taxpayer and the invoice has to be submitted as the taxpayer it names. The token is
    sealed under its owner's data key, made from the owner's password, as signing up makes it.
    """
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="live-ksef", password=SANDBOX_PASSWORD)
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. Przykladowa 1, 00-001 Warszawa",
        country="PL",
        nip=taxpayer.nip,
    )
    seal_token(seller, taxpayer.token, keys.create(user, SANDBOX_PASSWORD))
    buyer = Buyer.objects.create(
        user=user,
        name="Example AG",
        address="Bahnhofstrasse 1, 8001 Zurich",
        country="CH",
        tax_id="CHE-123.456.789",
    )

    return make_contract(
        user,
        name="Sandbox",
        seller_country="PL",
        buyer_country="CH",
        max_working_days=220,
        # Relative to the month being billed. A permanent test with a hardcoded end date stops
        # working on the day it passes, and stops by failing to bill rather than by saying so.
        start_date=month - datetime.timedelta(days=365),
        end_date=month + datetime.timedelta(days=365),
        seller=seller,
        buyer=buyer,
    )
