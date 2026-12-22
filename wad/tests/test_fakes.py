"""The fakes an instance runs against with WAD_FAKE_SUBMISSIONS on, and their page, /fake/.

The fake KSeF's answers to sending, rehearsing and resolving are the subject of
test_ksef_sending.py, which installs it as every test of KSeF does, and the fake gateway's are
the subject of test_jpk_gateway.py. What is here is what only the fakes have: the state they keep
across workers and threads, the answers they can be told to give, the switch that puts them in
the services' place, and the page.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
import shutil
import sqlite3
import tempfile
import threading
import types
from unittest import mock

import httpx
import pytest
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from ksef2 import (
    FormSchema,
    KSeFApiError,
    KSeFClientClosedError,
    KSeFPermissionDeniedError,
    KSeFRateLimitError,
    KSeFTransportError,
)
from ksef2.models import InvoicesFilter
from lxml import etree

from wad import accounts, jpk, schema
from wad.calendar_utils import today_in_poland
from wad.fakes import ceidg as fake_ceidg
from wad.fakes import gateway as fake_gateway
from wad.fakes.ksef import (
    ACCEPTED,
    DEFAULT_REASON,
    READING,
    REFUSED,
    SESSION_CLOSED,
    SESSION_EMPTY,
    SESSION_FAILED,
    SESSION_OPEN,
    SESSION_PROCESSED,
    Ksef,
    Outcome,
    Session,
    _crc8,
    _digest,
    token_digest,
)
from wad.jpk_gateway import metadata, payload
from wad.jpk_gateway import sending as gateway_sending
from wad.models import Buyer, Filing, Invoice, KsefEnvironment, Seller
from wad.tests.factories import log_in, make_contract, seal_token, store_invoice
from wad.tests.ksef import sent
from wad.tests.taxpayer import YEAR, TaxpayerTestCase

TODAY = today_in_poland()
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)

NIP = "5206611611"

# The id of an account sending to the fakes, for tests with no account of their own.
ACCOUNT = 7

# A minimal FA(3): the fake reads only the kind and the number off what it is sent.
FA3 = (
    '<Faktura xmlns="http://crd.gov.pl/wzor/2025/06/25/13775/">'
    "<Fa><RodzajFaktury>{kind}</RodzajFaktury><P_2>{number}</P_2></Fa>"
    "</Faktura>"
)


def _invoice(number: str, kind: str = "VAT") -> bytes:
    return FA3.format(kind=kind, number=number).encode()


def _opened(ksef: Ksef, environment: str = "TEST", nip: str = NIP, owner: int | None = None) -> Session:
    """A session opened as the application opens one, for the account `owner`."""
    with ksef.client(environment, owner) as client:
        return client.authentication.with_token(ksef_token="token", nip=nip).online_session(form_code=FormSchema.FA3)


class FakeKsefTestCase(SimpleTestCase):
    """A fake KSeF on a database of its own, in a directory that goes with the test."""

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.ksef = Ksef(self.path)

    def _opened(self, environment: str = "TEST", nip: str = NIP) -> Session:
        return _opened(self.ksef, environment, nip)

    def _send(self, xml: bytes, environment: str = "TEST", nip: str = NIP, owner: int | None = None) -> str:
        """Send one invoice in a session of its own, as the application does for the account `owner`, and
        give its reference."""
        session = _opened(self.ksef, environment, nip, owner)
        reference = session.send_invoice(invoice_xml=xml).reference_number
        session.close()

        return reference

    def _resumed(self, session: Session) -> Session:
        """The same session, resumed in a client of its own as the application resumes one."""
        with self.ksef.client(session.environment) as client:
            authenticated = client.authentication.with_token(ksef_token="token", nip=session.nip)
            return authenticated.online_session(state=session.resume_state())

    def _status(self, reference: str) -> int:
        [received] = [invoice for invoice in self.ksef.invoices() if invoice.reference == reference]

        return received.code


class FakeKsefTests(FakeKsefTestCase):
    def test_an_accepted_invoice_gets_a_well_formed_ksef_number(self) -> None:
        """The seller's NIP, the day it was received, twelve hex digits, and the CRC-8 KSeF ends
        every number in, checked against two example numbers from KSeF's documentation
        (github.com/CIRFMF/ksef-docs: faktury/numer-ksef.md and open-api.json)."""
        self._send(_invoice("FV/1"))

        [received] = self.ksef.invoices()
        assert re.fullmatch(rf"{NIP}-{today_in_poland():%Y%m%d}-[0-9A-F]{{12}}-[0-9A-F]{{2}}", received.ksef_number)
        assert f"{_crc8(received.ksef_number[:32].encode()):02X}" == received.ksef_number[-2:]

        assert f"{_crc8(b'5265877635-20250826-0100001AF629'):02X}" == "AF"
        assert f"{_crc8(b'5265877635-20250626-010080DD2B5E'):02X}" == "26"

    def test_a_metadata_query_answers_an_empty_page_unless_reading_is_refused(self) -> None:
        """Refuse reading refuses the next query, once, as KSeF refuses a token without
        Przeglądanie faktur."""
        day = datetime.datetime(2027, 3, 1, tzinfo=datetime.UTC)
        filters = InvoicesFilter(role="seller", date_type="issue_date", date_from=day, date_to=day, amount_type="netto")
        with self.ksef.client("TEST") as client:
            invoices = client.authentication.with_token(ksef_token="token", nip=NIP).invoices

            self.ksef.answer_next(Outcome.REFUSE_READ)
            with pytest.raises(KSeFPermissionDeniedError) as refused:
                invoices.search(filters).first_response()
            page = invoices.search(filters).first_response()

        assert refused.value.status_code == 403
        assert (page.invoices, page.has_more) == ([], False)

    def test_reading_fails_as_ksef_fails_once_for_each_answer_of_readings(self) -> None:
        """Refuse reading with a 403, Unreachable with the transport error `ksef2` raises, and Limit
        requests with the 429 and its Retry-After; each applies to the next export, metadata
        query or download, once."""
        day = datetime.datetime(2027, 3, 1, tzinfo=datetime.UTC)
        filters = InvoicesFilter(role="seller", date_type="issue_date", date_from=day, date_to=day, amount_type="netto")
        failures = {
            Outcome.REFUSE_READ: KSeFPermissionDeniedError,
            Outcome.UNREACHABLE: KSeFTransportError,
            Outcome.LIMIT_REQUESTS: KSeFRateLimitError,
        }
        assert set(failures) == READING
        with self.ksef.client("TEST") as client:
            self._send(_invoice("FV/1"))
            [accepted] = self.ksef.invoices()
            invoices = client.authentication.with_token(ksef_token="token", nip=NIP).invoices
            reads = {
                "download": lambda: invoices.download(accepted.ksef_number),
                "search": lambda: invoices.search(filters).first_response(),
                "export": lambda: invoices.export(filters),
            }

            for outcome, failure in failures.items():
                for name, read in reads.items():
                    with self.subTest(outcome=outcome, read=name):
                        self.ksef.answer_next(outcome)

                        with pytest.raises(failure):
                            read()
                        read()

                        assert self.ksef.next().outcome == Outcome.ACCEPT

    def test_limit_requests_says_how_long_to_wait_as_ksef_does(self) -> None:
        day = datetime.datetime(2027, 3, 1, tzinfo=datetime.UTC)
        filters = InvoicesFilter(role="seller", date_type="issue_date", date_from=day, date_to=day, amount_type="netto")
        self.ksef.answer_next(Outcome.LIMIT_REQUESTS)

        with self.ksef.client("TEST") as client, pytest.raises(KSeFRateLimitError) as raised:
            client.authentication.with_token(ksef_token="token", nip=NIP).invoices.search(filters).first_response()

        assert (raised.value.status_code, raised.value.retry_after) == (429, 30)

    def test_an_answer_of_readings_waits_for_a_read_and_sends_as_ksef_would(self) -> None:
        for outcome in READING:
            with self.subTest(outcome=outcome):
                self.ksef.answer_next(outcome)

                reference = self._send(_invoice(f"FV/{outcome}"))

                assert self._status(reference) == ACCEPTED
                assert self.ksef.next().outcome == outcome

    def test_a_chosen_answer_is_given_once(self) -> None:
        """Then the fake answers as KSeF would again, so one refusal does not refuse everything after it."""
        self.ksef.answer_next(Outcome.REFUSE, "Wrong buyer")

        refused = self._send(_invoice("FV/1"))
        accepted = self._send(_invoice("FV/2"))

        assert self.ksef.next().outcome == Outcome.ACCEPT
        assert self._status(accepted) == ACCEPTED
        [_, first] = self.ksef.invoices()
        assert first.reference == refused
        assert first.status == "refused"
        assert first.reason == "Wrong buyer"

    def test_a_refusal_without_a_reason_says_who_refused(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE)

        self._send(_invoice("FV/1"))

        assert self.ksef.invoices()[0].reason == DEFAULT_REASON

    def test_a_refused_token_opens_no_session_and_is_given_once(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        with pytest.raises(KSeFApiError, match="token was refused"):
            self._send(_invoice("FV/1"))
        self._send(_invoice("FV/1"))

        assert len(self.ksef.sessions()) == 1

    def test_a_refused_token_waits_for_the_next_authentication(self) -> None:
        """Chosen while a session is open, it does not refuse the invoice sent in it."""
        session = self._opened()
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)
        session.send_invoice(invoice_xml=_invoice("FV/1"))

        assert self.ksef.invoices()[0].status == "accepted"
        assert self.ksef.next().outcome == Outcome.REFUSE_TOKEN

    def test_a_dropped_connection_leaves_the_invoice_received(self) -> None:
        """KSeF processed it; only the answer was lost on the way back."""
        self.ksef.answer_next(Outcome.DROP)

        with pytest.raises(KSeFTransportError):
            self._send(_invoice("FV/1"))

        [received] = self.ksef.invoices()
        assert received.status == "accepted"
        assert received.ksef_number

    def test_a_connection_lost_on_the_way_leaves_nothing_received(self) -> None:
        """The invoice never arrived, and the answer is given once like any other."""
        self.ksef.answer_next(Outcome.LOSE)

        with pytest.raises(KSeFTransportError):
            self._send(_invoice("FV/1"))

        assert self.ksef.invoices() == []
        assert self.ksef.next().outcome == Outcome.ACCEPT

    def test_a_session_lists_what_it_received_in_pages(self) -> None:
        """In the order it came, a refused one included, each page handing on to the next."""
        session = self._opened()
        self.ksef.answer_next(Outcome.REFUSE)
        references = [session.send_invoice(invoice_xml=_invoice(f"FV/{each}")).reference_number for each in range(11)]

        first = session.list_invoices(page_size=10)
        second = session.list_invoices(page_size=10, continuation_token=first.continuation_token)

        listed = [*first.invoices, *second.invoices]
        assert [invoice.reference_number for invoice in listed] == references
        assert [invoice.ordinal_number for invoice in listed] == list(range(1, 12))
        assert listed[0].status.code == REFUSED
        assert listed[1].invoice_hash == _digest(_invoice("FV/1"))
        assert first.continuation_token
        assert second.continuation_token is None

    def test_a_page_size_ksef_does_not_take_is_refused(self) -> None:
        session = self._opened()

        with pytest.raises(KSeFApiError, match="pageSize"):
            session.list_invoices(page_size=5)

    def test_a_session_reports_where_it_stands(self) -> None:
        """Open, then closed until what it holds is processed, then how that went."""
        empty = self._opened()
        assert empty.get_status().status.code == SESSION_OPEN
        self._resumed(empty).close()
        assert empty.get_status().status.code == SESSION_EMPTY
        assert empty.get_status().status.details == ["Nie przesłano faktur"]

        self.ksef.answer_next(Outcome.PROCESS)
        processing = self._opened()
        reference = processing.send_invoice(invoice_xml=_invoice("FV/1")).reference_number
        self._resumed(processing).close()
        assert processing.get_status().status.code == SESSION_CLOSED

        self.ksef.settle(reference, accepted=True)
        reported = processing.get_status()
        assert reported.status.code == SESSION_PROCESSED
        assert (reported.invoice_count, reported.successful_invoice_count, reported.failed_invoice_count) == (1, 1, 0)

        self.ksef.answer_next(Outcome.REFUSE)
        refused = self._opened()
        refused.send_invoice(invoice_xml=_invoice("FV/2"))
        self._resumed(refused).close()
        assert refused.get_status().status.code == SESSION_FAILED

    def test_a_closed_session_takes_nothing_more(self) -> None:
        """Neither an invoice nor a second closing, as KSeF refuses both."""
        session = self._opened()
        self._resumed(session).close()

        with pytest.raises(KSeFApiError, match="uniemożliwia wysyłkę faktur"):
            session.send_invoice(invoice_xml=_invoice("FV/1"))
        with pytest.raises(KSeFApiError, match="uniemożliwia jej zamknięcie"):
            session.close()

        assert self.ksef.invoices() == []

    def test_a_client_answers_nothing_once_it_has_closed_its_session(self) -> None:
        """As the library's own refuses to; one resumed from the same state still answers."""
        session = self._opened()
        session.close()

        with pytest.raises(KSeFClientClosedError):
            session.get_status()

        assert self._resumed(session).get_status().status.code == SESSION_EMPTY

    def test_the_same_number_accepted_again_is_a_duplicate_of_the_first(self) -> None:
        """KSeF knows an invoice by its seller, its kind and its number, whatever its bytes."""
        first = self._send(_invoice("FV/1"), owner=ACCOUNT)
        again = self._send(_invoice("FV/1") + b"\n", owner=ACCOUNT)

        duplicate, original = self.ksef.invoices()
        assert duplicate.reference == again
        assert duplicate.status == "duplicate"
        assert duplicate.ksef_number == original.ksef_number
        assert original.reference == first

    def test_a_duplicate_reports_the_original_where_the_application_reads_it(self) -> None:
        self._send(_invoice("FV/1"))

        session = self._opened()
        reference = session.send_invoice(invoice_xml=_invoice("FV/1")).reference_number
        reported = session.get_invoice_status(invoice_reference_number=reference)

        assert reported.ksef_number is None
        assert reported.status.extensions is not None
        assert reported.status.extensions["originalKsefNumber"] == self.ksef.invoices()[1].ksef_number

    def test_what_is_not_a_duplicate(self) -> None:
        """Another environment, another seller, another kind, another account, or one refused the first time.

        Another account, whether it is a test without one or one with the same seller's NIP, is
        another taxpayer: any account can type in any NIP, and the fake takes any token.
        """
        self._send(_invoice("FV/1"))
        self._send(_invoice("FV/1"), environment="DEMO")
        self._send(_invoice("FV/1"), nip="1132480290")
        self._send(_invoice("FV/1", kind="KOR"))
        self._send(_invoice("FV/1"), owner=ACCOUNT)
        self._send(_invoice("FV/1"), owner=ACCOUNT + 1)
        self.ksef.answer_next(Outcome.REFUSE)
        self._send(_invoice("FV/2"))
        self._send(_invoice("FV/2"))

        assert [invoice.status for invoice in self.ksef.invoices()] == ["accepted", "refused", *["accepted"] * 6]

    def test_an_invoice_kept_processing_is_settled_once(self) -> None:
        self.ksef.answer_next(Outcome.PROCESS)
        reference = self._send(_invoice("FV/1"))

        assert self.ksef.invoices()[0].processing
        assert self.ksef.settle(reference, accepted=False, reason="Late")
        assert not self.ksef.settle(reference, accepted=True)

        [received] = self.ksef.invoices()
        assert received.status == "refused"
        assert received.reason == "Late"

    def test_an_invoice_settled_as_accepted_after_the_same_one_was_accepted_is_a_duplicate(self) -> None:
        """As it would have been had it been accepted on arrival: one number, one invoice."""
        self.ksef.answer_next(Outcome.PROCESS)
        kept = self._send(_invoice("FV/1"))
        self._send(_invoice("FV/1"))

        assert self.ksef.settle(kept, accepted=True)

        accepted, settled = self.ksef.invoices()
        assert settled.status == "duplicate"
        assert settled.ksef_number == accepted.ksef_number

    def test_an_invoice_settled_as_accepted_after_another_accounts_same_one_was_accepted_is_accepted(self) -> None:
        self.ksef.answer_next(Outcome.PROCESS)
        kept = self._send(_invoice("FV/1"), owner=ACCOUNT)
        self._send(_invoice("FV/1"), owner=ACCOUNT + 1)

        assert self.ksef.settle(kept, accepted=True)

        others, settled = self.ksef.invoices()
        assert settled.status == "accepted"
        assert settled.ksef_number != others.ksef_number

    def test_a_token_is_kept_only_as_a_digest(self) -> None:
        """A rehearsal's demo token or an exported sandbox token is a real credential, and the
        file leaves with the instance's data."""
        with self.ksef.client("DEMO") as client:
            client.authentication.with_token(ksef_token="a-real-demo-token", nip=NIP).online_session(
                form_code=FormSchema.FA3
            )

        assert b"a-real-demo-token" not in self.path.read_bytes()
        assert [session.token_digest for session in self.ksef.sessions()] == [token_digest("a-real-demo-token")]

    def test_a_session_resumed_in_another_environment_holds_nothing_there(self) -> None:
        session = self._opened()
        reference = session.send_invoice(invoice_xml=_invoice("FV/1")).reference_number

        with self.ksef.client("DEMO") as client:
            elsewhere = client.authentication.with_token(ksef_token="token", nip=NIP)
            resumed = elsewhere.online_session(state=session.resume_state())

        with pytest.raises(KSeFApiError, match="No invoice"):
            resumed.get_invoice_status(invoice_reference_number=reference)

    def test_a_session_resumed_in_another_environment_can_neither_send_nor_close(self) -> None:
        session = self._opened()

        with self.ksef.client("DEMO") as client:
            elsewhere = client.authentication.with_token(ksef_token="token", nip=NIP)
            resumed = elsewhere.online_session(state=session.resume_state())

        with pytest.raises(KSeFApiError, match="No session"):
            resumed.send_invoice(invoice_xml=_invoice("FV/1"))
        with pytest.raises(KSeFApiError, match="No session"):
            resumed.close()

        assert self.ksef.invoices() == []
        assert not self.ksef.sessions()[0].closed

    def test_a_session_resumed_as_another_taxpayer_holds_nothing_for_it(self) -> None:
        session = self._opened()
        reference = session.send_invoice(invoice_xml=_invoice("FV/1")).reference_number

        with self.ksef.client("TEST") as client:
            somebody = client.authentication.with_token(ksef_token="token", nip="1132480290")
            resumed = somebody.online_session(state=session.resume_state())

        with pytest.raises(KSeFApiError, match="No invoice"):
            resumed.download_invoice_upo(reference_number=reference)

    def test_a_reference_it_does_not_hold_is_refused(self) -> None:
        session = self._opened()

        with pytest.raises(KSeFApiError, match="No invoice"):
            session.get_invoice_status(invoice_reference_number="20260101-EE-0000000000-0000000000-00")

    def test_only_an_accepted_invoice_has_a_receipt(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE)

        session = self._opened()
        reference = session.send_invoice(invoice_xml=_invoice("FV/1")).reference_number

        with pytest.raises(KSeFApiError, match="No UPO"):
            session.download_invoice_upo(reference_number=reference)

    def test_what_it_received_outlives_the_fake_that_received_it(self) -> None:
        """A restarted worker opens the file afresh and finds the invoices and the next answer."""
        reference = self._send(_invoice("FV/1"))
        self.ksef.answer_next(Outcome.PROCESS)

        restarted = Ksef(self.path)

        assert [invoice.reference for invoice in restarted.invoices()] == [reference]
        assert restarted.next().outcome == Outcome.PROCESS
        assert restarted.xml(reference) == _invoice("FV/1")

    def test_threads_sending_at_once_lose_nothing(self) -> None:
        """The worker's four threads share the file, each answer committed before it is given."""
        errors: list[BaseException] = []

        def send_five(thread: int) -> None:
            try:
                for each in range(5):
                    self._send(_invoice(f"FV/{thread}/{each}"))
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=send_five, args=(thread,)) for thread in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert len(self.ksef.invoices()) == 20
        assert all(invoice.status == "accepted" for invoice in self.ksef.invoices())


class SwitchedOnTestCase(TestCase):
    """An instance with the fakes on: a seller with a token, and its draft for last month."""

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.ksef = Ksef(self.path)

        self.owner = User.objects.create_user(username="owner", password="pw")
        seller = Seller.objects.create(
            user=self.owner, name="Sarniecki Software", address="Warszawa", country="PL", nip=NIP
        )
        self.data_key = seal_token(seller, "any-token")
        buyer = Buyer.objects.create(
            user=self.owner, name="Example AG", address="Zurich", country="CH", tax_id="CHE-123.456.789"
        )
        contract = make_contract(
            self.owner,
            name="FENNWERK",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=seller,
            buyer=buyer,
        )
        self.record = store_invoice(contract, month=LAST_MONTH)

        log_in(self.client, self.owner, self.data_key)


class SwitchTests(SwitchedOnTestCase):
    """With the switch on, KSeF is the fake, whatever KSeF the instance is pointed at."""

    def _rehearse(self) -> dict:
        url = reverse("invoice_rehearse_stored", kwargs={"pk": self.record.pk})

        return self.client.post(url, data=json.dumps({"ksef_token": "typed"}), content_type="application/json").json()

    def test_sending_and_rehearsing_reach_the_fake(self) -> None:
        rehearsal = self._rehearse()
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))
        status = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        self.record.refresh_from_db()
        sent_after, rehearsed = self.ksef.invoices()
        assert rehearsal["accepted"]
        assert rehearsed.environment == KsefEnvironment.DEMO
        assert sent_after.environment == KsefEnvironment.TEST
        assert status["state"] == "accepted"
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == sent_after.ksef_number
        assert sent(self.ksef) == bytes(self.record.xml)  # ty: ignore[invalid-argument-type]

    @override_settings(KSEF_ENVIRONMENT="PRODUCTION")
    def test_an_instance_pointed_at_production_sends_to_the_fake(self) -> None:
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))

        [received] = self.ksef.invoices()
        assert received.environment == KsefEnvironment.PRODUCTION


class FakesPageTests(SwitchedOnTestCase):
    """/fake/: what the fakes received, and what they answer next."""

    def _received(self) -> str:
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))

        return self.ksef.invoices()[0].reference

    def test_an_account_sees_only_what_it_sent(self) -> None:
        """As a taxpayer sees only their own invoices at KSeF: another account's are as unknown as none at all."""
        reference = self._received()
        self.client.force_login(User.objects.create_user(username="other"))

        page = self.client.get(reverse("fakes")).content.decode()

        assert self.record.number not in page
        assert reference not in page
        assert self.client.get(reverse("fake_ksef_xml", kwargs={"reference": reference})).status_code == 404

    def test_a_seller_with_the_same_nip_does_not_make_another_accounts_invoices_its_own(self) -> None:
        """Any account can save a seller with any well-formed NIP, so the NIP says nothing about who sent what."""
        reference = self._received()
        other = User.objects.create_user(username="other")
        Seller.objects.create(user=other, name="Copycat", address="Warszawa", country="PL", nip=NIP)
        self.client.force_login(other)

        assert reference not in self.client.get(reverse("fakes")).content.decode()
        assert self.client.get(reverse("fake_ksef_xml", kwargs={"reference": reference})).status_code == 404

    def test_another_account_cannot_settle_an_invoice_it_did_not_send(self) -> None:
        self.ksef.answer_next(Outcome.PROCESS)
        reference = self._received()
        self.client.force_login(User.objects.create_user(username="other"))

        response = self.client.post(reverse("fake_ksef_settle", kwargs={"reference": reference}), {"outcome": "accept"})

        assert response.status_code == 404
        assert self.ksef.invoices()[0].processing

    def test_the_next_answer_set_by_one_account_holds_for_every_account(self) -> None:
        """The fakes answer the instance, not an account."""
        self.client.force_login(User.objects.create_user(username="other"))

        self.client.post(reverse("fake_ksef_next"), {"outcome": "refuse"})

        assert self.ksef.next().outcome == Outcome.REFUSE

    def test_the_page_lists_what_ksef_received(self) -> None:
        reference = self._received()

        page = self.client.get(reverse("fakes")).content.decode()

        assert self.record.number in page
        assert self.ksef.invoices()[0].ksef_number in page
        assert reverse("fake_ksef_xml", kwargs={"reference": reference}) in page

    def test_an_invoice_is_shown_as_it_arrived(self) -> None:
        reference = self._received()

        response = self.client.get(reverse("fake_ksef_xml", kwargs={"reference": reference}))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"
        assert response.content == self.ksef.xml(reference)

    def test_an_unknown_invoice_is_not_found(self) -> None:
        response = self.client.get(reverse("fake_ksef_xml", kwargs={"reference": "nothing"}))

        assert response.status_code == 404

    def test_the_next_answer_is_chosen_from_the_page(self) -> None:
        response = self.client.post(reverse("fake_ksef_next"), {"outcome": "refuse", "reason": " Wrong NIP "})

        assert response.status_code == 302
        assert self.ksef.next().outcome == Outcome.REFUSE
        assert self.ksef.next().reason == "Wrong NIP"
        assert 'value="refuse" selected' in self.client.get(reverse("fakes")).content.decode()

    def test_an_answer_the_fake_does_not_give_is_refused(self) -> None:
        response = self.client.post(reverse("fake_ksef_next"), {"outcome": "explode"})

        assert response.status_code == 400
        assert self.ksef.next().outcome == Outcome.ACCEPT

    def test_an_invoice_kept_processing_is_settled_from_the_page(self) -> None:
        self.ksef.answer_next(Outcome.PROCESS)
        reference = self._received()
        settle = reverse("fake_ksef_settle", kwargs={"reference": reference})

        assert settle in self.client.get(reverse("fakes")).content.decode()

        self.client.post(settle, {"outcome": "accept"})

        assert self.ksef.invoices()[0].status == "accepted"
        assert settle not in self.client.get(reverse("fakes")).content.decode()

    def test_settling_with_no_answer_or_an_unknown_one_is_refused(self) -> None:
        """Rather than read as a refusal, which would settle the invoice for good."""
        self.ksef.answer_next(Outcome.PROCESS)
        reference = self._received()
        settle = reverse("fake_ksef_settle", kwargs={"reference": reference})

        responses = [self.client.post(settle, {}), self.client.post(settle, {"outcome": "explode"})]

        assert [response.status_code for response in responses] == [400, 400]
        assert self.ksef.invoices()[0].processing

    def test_settling_an_invoice_not_processing_is_refused(self) -> None:
        reference = self._received()

        response = self.client.post(reverse("fake_ksef_settle", kwargs={"reference": reference}), {"outcome": "refuse"})

        assert response.status_code == 302
        assert self.ksef.invoices()[0].status == "accepted"

    def test_without_the_switch_there_is_no_page(self) -> None:
        reference = self._received()

        with override_settings(FAKE_SUBMISSIONS=False):
            responses = [
                self.client.get(reverse("fakes")),
                self.client.get(reverse("fake_ksef_xml", kwargs={"reference": reference})),
                self.client.post(reverse("fake_ksef_next"), {"outcome": "refuse"}),
                self.client.post(reverse("fake_ksef_settle", kwargs={"reference": reference}), {"outcome": "accept"}),
            ]

        assert [response.status_code for response in responses] == [404] * 4
        assert self.ksef.next().outcome == Outcome.ACCEPT


class CeidgPageTests(SwitchedOnTestCase):
    """/fake/'s CEIDG card: the answer the fake CEIDG gives the next lookup."""

    def setUp(self) -> None:
        super().setUp()

        self.ceidg = fake_ceidg.Ceidg(self.path)

    def test_the_next_answer_is_chosen_from_the_page(self) -> None:
        page = self.client.get(reverse("fakes")).content.decode()
        assert 'value="found" selected' in page
        assert [option for option in fake_ceidg.Outcome if f'value="{option.value}"' not in page] == []

        response = self.client.post(reverse("fake_ceidg_next"), {"outcome": "suspended"}, follow=True)

        assert self.ceidg.next() == fake_ceidg.Outcome.SUSPENDED
        self.assertContains(response, "Next CEIDG answer: Suspended.")
        self.assertContains(response, 'value="suspended" selected')

    def test_an_answer_the_fake_does_not_give_is_refused(self) -> None:
        response = self.client.post(reverse("fake_ceidg_next"), {"outcome": "explode"})

        assert response.status_code == 400
        assert self.ceidg.next() == fake_ceidg.Outcome.FOUND

    def test_without_the_switch_or_on_the_demo_it_cannot_be_chosen(self) -> None:
        """The demo's visitors share one instance, so none of them chooses what the next one is told."""
        for switched in ({"FAKE_SUBMISSIONS": False}, {"DEMO": True}):
            with self.subTest(**switched), override_settings(**switched):
                response = self.client.post(reverse("fake_ceidg_next"), {"outcome": "closed"})

                assert response.status_code == 404

        assert self.ceidg.next() == fake_ceidg.Outcome.FOUND


# A JPK_EWP as small as the fake reads: it takes the NIP off the document and checks the rest of
# it against what the metadata declared.
JPK_EWP = f'<JPK xmlns:etd="{jpk.ETD}"><Podmiot1><etd:NIP>{NIP}</etd:NIP></Podmiot1></JPK>'.encode()
DOCUMENT_NAME = f"JPK_EWP-{NIP}-2025.xml"
# A JPK_V7M, as small, whose NIP is in a later version of the type definitions than a JPK_EWP's.
JPK_V7M = (
    '<JPK xmlns="http://crd.gov.pl/wzor/2025/12/19/14090/" '
    'xmlns:etd="http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/09/13/eD/DefinicjeTypy/">'
    f"<Podmiot1><OsobaFizyczna><etd:NIP>{NIP}</etd:NIP></OsobaFizyczna></Podmiot1></JPK>"
).encode()
AUTHORISATION = b"<DaneAutoryzujace><Kwota>480000.00</Kwota></DaneAutoryzujace>"


class FakeGatewayTestCase(SimpleTestCase):
    """A fake gateway on a database of its own, with payloads sealed to its certificate."""

    def setUp(self) -> None:
        super().setUp()

        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "fakes.sqlite3"
        self.gateway = fake_gateway.Gateway(self.path)

        certificate = self.directory / "gateway.pem"
        certificate.write_bytes(self.gateway.certificate())
        self.enterContext(override_settings(JPK_GATEWAY_CERTIFICATE=str(certificate)))

    def _init(self, package: payload.Package) -> bytes:
        return metadata.render(
            package, document_name=DOCUMENT_NAME, part_name=f"{DOCUMENT_NAME}.zip.aes", authorising_data=AUTHORISATION
        )

    def _hand_over(
        self, package: payload.Package | None = None, *, declared: bytes | None = None, owner: int | None = None
    ) -> str:
        """Open a session, upload the part and close the session, as the application does, and give its reference.

        `declared` is the document the metadata states, when it is not the one packaged; `owner` the
        account that sends it.
        """
        package = package or payload.package(JPK_EWP, name=DOCUMENT_NAME)
        self.init = self._init(package if declared is None else package._replace(document=declared))

        with httpx.Client(transport=self.gateway.transport(owner)) as client:
            session = gateway_sending._open_session(client, self.init)
            reference = str(session["ReferenceNumber"])
            blobs = gateway_sending._upload(client, session, package.encrypted)
            gateway_sending._finish(client, reference=reference, blobs=blobs)

        return reference

    def _status(self, reference: str) -> dict:
        with httpx.Client(transport=self.gateway.transport()) as client:
            status = gateway_sending._status(client, reference)

        assert isinstance(status, dict)

        return status


class FakeGatewayPageTests(FakeGatewayTestCase, TestCase):
    """/fake/'s gateway card: the documents the account's own sellers filed."""

    def setUp(self) -> None:
        super().setUp()

        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.owner = User.objects.create_user(username="owner")
        Seller.objects.create(user=self.owner, name="Sarniecki Software", address="Warszawa", country="PL", nip=NIP)
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)
        self.reference = self._hand_over(owner=self.owner.pk)

    def _visit(self, user: User) -> tuple[str, list[int]]:
        """The page as `user` sees it, and what the document's XML and settling answer them."""
        self.client.force_login(user)

        page = self.client.get(reverse("fakes")).content.decode()
        responses = [
            self.client.get(reverse("fake_gateway_xml", kwargs={"reference": self.reference})),
            self.client.post(
                reverse("fake_gateway_settle", kwargs={"reference": self.reference}), {"outcome": "refuse"}
            ),
        ]

        return page, [response.status_code for response in responses]

    def test_the_filer_sees_its_document_and_settles_it(self) -> None:
        page, statuses = self._visit(self.owner)

        assert self.reference in page
        assert statuses == [200, 302]
        assert self._status(self.reference)["Code"] == fake_gateway.AUTHORISATION_REFUSED

    def test_another_account_neither_sees_nor_settles_it(self) -> None:
        """Even one whose seller has the same NIP, or none: the document is the account's that sent it."""
        for nip in (NIP, ""):
            other = User.objects.create_user(username=f"other-{nip}")
            Seller.objects.create(user=other, name="Other", address="Warszawa", country="PL", nip=nip)

            page, statuses = self._visit(other)

            assert self.reference not in page
            assert statuses == [404, 404]
            assert self._status(self.reference)["Code"] == fake_gateway.PROCESSING

    def test_a_document_that_did_not_open_is_still_its_filers(self) -> None:
        """Opening it is what gives the fake its NIP, so a document that would not open has none, and is
        still shown to the account that sent it as refused."""
        other_key = self.directory / "other.pem"
        other_key.write_bytes(fake_gateway.Gateway(self.directory / "other.sqlite3").certificate())
        # With the fakes on, a package is sealed to the instance's own fake whatever certificate is named.
        with override_settings(FAKE_SUBMISSIONS=False, JPK_GATEWAY_CERTIFICATE=str(other_key)):
            package = payload.package(JPK_EWP, name=DOCUMENT_NAME)
        unopened = self._hand_over(package, owner=self.owner.pk)

        received = self.gateway.received(unopened, owner=self.owner.pk)
        assert received is not None
        assert not received.opened

        own, _ = self._visit(self.owner)
        others, _ = self._visit(User.objects.create_user(username="other"))

        assert unopened in own
        assert unopened not in others


class FakeGatewayTests(FakeGatewayTestCase):
    def test_a_document_that_opens_as_declared_is_accepted_with_a_receipt(self) -> None:
        """Decrypted with the fake's key, taken out of its archive, and checked against the
        digest and size the metadata declared."""
        reference = self._hand_over()

        status = self._status(reference)
        [received] = self.gateway.documents()

        assert status["Code"] == fake_gateway.ACCEPTED
        assert reference in status["Upo"]
        assert self.gateway.xml(reference) == JPK_EWP
        assert (received.name, received.nip, received.status) == (DOCUMENT_NAME, NIP, "accepted")

    def test_a_document_that_is_not_what_was_declared_is_refused(self) -> None:
        reference = self._hand_over(declared=b"<JPK>Something else</JPK>")

        status = self._status(reference)

        assert status["Code"] == fake_gateway.DIGEST_DIFFERS
        assert status["Description"] == fake_gateway.DESCRIPTIONS[fake_gateway.DIGEST_DIFFERS]
        assert not status["Upo"]
        assert self.gateway.xml(reference) == JPK_EWP

    def test_a_document_that_breaks_its_forms_schema_is_refused(self) -> None:
        """A JPK_EWP of nothing but its root, told by its namespace, and one that is not XML at all.
        Each can be read on /fake/, and leaves the chosen answer for the next document."""
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)

        for malformed in (f'<JPK xmlns="{jpk.NAMESPACE}"/>'.encode(), b"<JPK>"):
            with self.subTest(document=malformed):
                reference = self._hand_over(payload.package(malformed, name=DOCUMENT_NAME))

                assert self._status(reference)["Code"] == fake_gateway.NOT_AS_SCHEMA
                assert self.gateway.xml(reference) == malformed
                assert self.gateway.next() == fake_gateway.Outcome.PROCESS

    def test_each_form_is_checked_against_its_own_schema(self) -> None:
        """With another form beside JPK_EWP, whose documents are a date, one holding a date is accepted
        and one holding anything else refused, as is one declaring an entity."""
        (self.directory / "date.xsd").write_text(
            '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:date">'
            '<element name="JPK" type="date"/></schema>'
        )
        form = types.SimpleNamespace(SCHEMA="date.xsd")

        with (
            mock.patch.object(schema, "STORED", self.directory),
            mock.patch.dict(fake_gateway.FORMS, {"urn:date": form}),
        ):
            conforming = self._hand_over(payload.package(b'<JPK xmlns="urn:date">2026-11-30</JPK>', name=DOCUMENT_NAME))
            malformed = self._hand_over(payload.package(b'<JPK xmlns="urn:date">November</JPK>', name=DOCUMENT_NAME))
            entity = b'<!DOCTYPE JPK [<!ENTITY day "2026-11-30">]><JPK xmlns="urn:date">&day;</JPK>'
            declaring = self._hand_over(payload.package(entity, name=DOCUMENT_NAME))

        assert self._status(conforming)["Code"] == fake_gateway.ACCEPTED
        assert self._status(malformed)["Code"] == fake_gateway.NOT_AS_SCHEMA
        assert self._status(declaring)["Code"] == fake_gateway.NOT_AS_SCHEMA

    def test_the_nip_is_read_from_a_document_of_any_form(self) -> None:
        self._hand_over(payload.package(JPK_V7M, name="JPK_V7M.xml"))

        [received] = self.gateway.documents()
        assert received.nip == NIP

    def test_a_document_sealed_to_another_key_does_not_open(self) -> None:
        """Refused, with nothing to show. Mostly as 412; a wrong key can also come out as an
        archive that is not one, since RSA's implicit rejection hands back a key rather than an error."""
        other = self.directory / "other.pem"
        other.write_bytes(fake_gateway.Gateway(self.directory / "other.sqlite3").certificate())
        with override_settings(JPK_GATEWAY_CERTIFICATE=str(other)):
            package = payload.package(JPK_EWP, name=DOCUMENT_NAME)

        reference = self._hand_over(package)

        [received] = self.gateway.documents()
        assert received.code in {fake_gateway.NOT_DECRYPTED, fake_gateway.NOT_A_ZIP}
        assert received.status == "refused"
        assert not received.opened
        assert self.gateway.xml(reference) is None

    def test_a_chosen_answer_is_given_once(self) -> None:
        """Then the fake answers as the gateway would again."""
        self.gateway.answer_next(fake_gateway.Outcome.REFUSE)

        refused = self._hand_over()
        accepted = self._hand_over()

        assert self._status(refused)["Code"] == fake_gateway.AUTHORISATION_REFUSED
        assert self._status(accepted)["Code"] == fake_gateway.ACCEPTED
        assert self.gateway.next() == fake_gateway.Outcome.ACCEPT

    def test_a_document_that_does_not_open_leaves_the_chosen_answer_for_the_next(self) -> None:
        """Its refusal is its own, so the answer goes to the next document that opens."""
        self.gateway.answer_next(fake_gateway.Outcome.REFUSE)

        self._hand_over(declared=b"<JPK>Something else</JPK>")

        assert self.gateway.next() == fake_gateway.Outcome.REFUSE

    def test_a_document_kept_processing_is_settled_once(self) -> None:
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)
        reference = self._hand_over()

        assert self._status(reference)["Code"] == fake_gateway.PROCESSING
        assert self.gateway.documents()[0].processing

        assert self.gateway.settle(reference, accepted=True)
        assert not self.gateway.settle(reference, accepted=False)

        status = self._status(reference)
        assert status["Code"] == fake_gateway.ACCEPTED
        assert reference in status["Upo"]

    def test_a_document_kept_processing_can_have_its_authorising_data_refused(self) -> None:
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)
        reference = self._hand_over()

        self.gateway.settle(reference, accepted=False)

        assert self._status(reference)["Code"] == fake_gateway.AUTHORISATION_REFUSED

    def test_a_reference_it_does_not_hold_is_answered_as_unknown(self) -> None:
        """As the gateway answers one: a status, code 300, rather than an error."""
        status = self._status("0" * 32)

        assert status["Code"] == fake_gateway.UNKNOWN
        assert status["Description"] == "Nieprawidłowy numer referencyjny"

    def test_a_session_not_closed_has_received_its_part_and_nothing_was_handed_over(self) -> None:
        package = payload.package(JPK_EWP, name=DOCUMENT_NAME)

        with httpx.Client(transport=self.gateway.transport()) as client:
            session = gateway_sending._open_session(client, self._init(package))
            gateway_sending._upload(client, session, package.encrypted)

        assert self._status(session["ReferenceNumber"])["Code"] == fake_gateway.RECEIVED
        assert self.gateway.documents() == []

    def test_storage_keeps_a_part_only_with_its_md5_and_where_a_session_said(self) -> None:
        """Azure checks the bytes against Content-MD5, and the address, account and signature
        included, against the one the session gave."""
        package = payload.package(JPK_EWP, name=DOCUMENT_NAME)

        with httpx.Client(transport=self.gateway.transport()) as client:
            [wanted] = gateway_sending._open_session(client, self._init(package))["RequestToUploadFileList"]
            headers = {header["Key"]: header["Value"] for header in wanted["HeaderList"]}
            url = httpx.URL(wanted["Url"])

            mismatched = client.put(url, content=package.encrypted + b"x", headers=headers)
            elsewhere = [
                client.put(address, content=package.encrypted, headers=headers)
                for address in (
                    url.copy_with(path=url.path.replace(wanted["BlobName"], "another-blob")),
                    url.copy_with(host="taxdocumentstorage99tst.blob.core.windows.net")
                    if url.host != "taxdocumentstorage99tst.blob.core.windows.net"
                    else url.copy_with(host="taxdocumentstorage98tst.blob.core.windows.net"),
                    url.copy_with(query=None),
                )
            ]

        assert mismatched.status_code == 400
        assert b"Md5Mismatch" in mismatched.content
        assert [response.status_code for response in elsewhere] == [403] * 3

    def test_a_part_that_is_not_the_one_declared_is_refused(self) -> None:
        """Storage checks the bytes against the MD5 sent with them; the gateway checks that MD5
        against the metadata once the session is closed, so a part changed on the way, its MD5
        with it, is refused."""
        package = payload.package(JPK_EWP, name=DOCUMENT_NAME)
        changed = package.encrypted[:-16] + bytes(16)

        with httpx.Client(transport=self.gateway.transport()) as client:
            session = gateway_sending._open_session(client, self._init(package))
            [wanted] = session["RequestToUploadFileList"]
            stored = client.put(wanted["Url"], content=changed, headers={"Content-MD5": payload.md5(changed)})
            gateway_sending._finish(client, reference=session["ReferenceNumber"], blobs=[wanted["BlobName"]])

        [received] = self.gateway.documents()
        assert stored.status_code == 201
        assert received.code == fake_gateway.PART_DIFFERS
        assert not received.opened

    def test_an_archive_whose_document_does_not_inflate_is_refused(self) -> None:
        """A ZIP whose directory reads but whose document is not a deflate stream is not a ZIP to the gateway."""
        archive = bytearray(payload._zipped(JPK_EWP, name=DOCUMENT_NAME))
        archive[30 + len(DOCUMENT_NAME)] = 0xFF
        with mock.patch("wad.jpk_gateway.payload._zipped", return_value=bytes(archive)):
            package = payload.package(JPK_EWP, name=DOCUMENT_NAME)

        reference = self._hand_over(package)

        assert self._status(reference)["Code"] == fake_gateway.NOT_A_ZIP
        assert self.gateway.xml(reference) is None

    def test_documents_are_listed_by_when_they_were_handed_over(self) -> None:
        """A session opened first and closed last is the latest document."""
        first = payload.package(JPK_EWP, name=DOCUMENT_NAME)

        with httpx.Client(transport=self.gateway.transport()) as client:
            session = gateway_sending._open_session(client, self._init(first))
            blobs = gateway_sending._upload(client, session, first.encrypted)
            other = self._hand_over()
            gateway_sending._finish(client, reference=session["ReferenceNumber"], blobs=blobs)

        assert [document.reference for document in self.gateway.documents()] == [session["ReferenceNumber"], other]

    def test_the_authorising_data_are_not_kept(self) -> None:
        """The revenue in them is a credential, and the file leaves with the instance's data."""
        self._hand_over()

        sealed = etree.fromstring(self.init).findtext(f"{{{metadata.NAMESPACE}}}AuthData")

        assert sealed
        assert sealed.encode() not in self.path.read_bytes()

    def test_what_it_received_outlives_the_fake_that_received_it(self) -> None:
        """A restarted worker opens the file afresh and finds the key, the documents and the next answer."""
        reference = self._hand_over()
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)

        restarted = fake_gateway.Gateway(self.path)

        assert restarted.certificate() == self.gateway.certificate()
        assert [document.reference for document in restarted.documents()] == [reference]
        assert restarted.xml(reference) == JPK_EWP
        assert restarted.next() == fake_gateway.Outcome.PROCESS

    def test_processes_asking_at_once_make_one_key(self) -> None:
        """The worker's threads and the seed seal to the one key, whichever asks first."""
        fresh = fake_gateway.Gateway(self.directory / "fresh.sqlite3")
        certificates: list[bytes] = []

        threads = [threading.Thread(target=lambda: certificates.append(fresh.certificate())) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(certificates) == 4
        assert len(set(certificates)) == 1


class AccountDeletionTests(FakeGatewayTestCase, TestCase):
    """Deleting an account deletes what both fakes hold for it, and nothing of another account's."""

    def setUp(self) -> None:
        super().setUp()

        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.ksef = Ksef(self.path)

        self.leaving = User.objects.create_user(username="leaving")
        self.staying = User.objects.create_user(username="staying")
        self.invoices, self.documents = {}, {}
        for user in (self.leaving, self.staying):
            session = _opened(self.ksef, owner=user.pk)
            self.invoices[user.username] = session.send_invoice(invoice_xml=_invoice("FV/1")).reference_number
            self.documents[user.username] = self._hand_over(owner=user.pk)

    def test_it_deletes_what_the_fakes_hold_for_the_account(self) -> None:
        accounts.delete_account(self.leaving)

        assert [invoice.reference for invoice in self.ksef.invoices()] == [self.invoices["staying"]]
        assert len(self.ksef.sessions()) == 1
        assert [document.reference for document in self.gateway.documents()] == [self.documents["staying"]]
        assert self._status(self.documents["leaving"])["Code"] == fake_gateway.UNKNOWN

    def test_a_failure_clearing_them_leaves_both_fakes_and_the_account_as_they_were(self) -> None:
        """The fakes are cleared in one transaction of their own, the last thing the deletion does, so
        a failure in the second fake's part undoes the first's and the account's."""
        locked = sqlite3.OperationalError("database is locked")
        pk = self.leaving.pk

        with mock.patch("wad.fakes.gateway.delete_account", side_effect=locked), pytest.raises(type(locked)):
            accounts.delete_account(self.leaving)

        assert User.objects.filter(pk=pk).exists()
        assert len(self.ksef.invoices(owner=pk)) == 1
        assert len(self.gateway.documents(owner=pk)) == 1

    def test_with_the_fakes_off_it_leaves_them_as_they_were(self) -> None:
        """An instance without the fakes has no business with their database."""
        with override_settings(FAKE_SUBMISSIONS=False):
            accounts.delete_account(self.leaving)

        assert len(self.ksef.invoices()) == 2
        assert len(self.gateway.documents()) == 2


class SwitchedOnGatewayTestCase(TaxpayerTestCase):
    """An instance with the fakes on, and a year's file produced."""

    def setUp(self) -> None:
        super().setUp()

        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "fake-submissions" / "db.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.gateway = fake_gateway.Gateway(self.path)

        self._issued(3)
        self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.filing = Filing.objects.get()

    def _send(self) -> None:
        self.client.post(reverse("filing_send", kwargs={"pk": self.filing.pk}), {"revenue": "480000.00"})
        self.filing.refresh_from_db()

    def _ask(self) -> None:
        self.client.post(reverse("filing_status", kwargs={"pk": self.filing.pk}))
        self.filing.refresh_from_db()


class GatewaySwitchTests(SwitchedOnGatewayTestCase):
    """With the switch on, the JPK gateway is the fake, whatever gateway the instance is pointed at."""

    @override_settings(JPK_GATEWAY_CERTIFICATE="/nowhere/reissued.pem")
    def test_a_jpk_ewp_is_sealed_to_the_fake_whatever_certificate_is_configured(self) -> None:
        self._send()
        self._ask()

        assert self.filing.is_filed

    def test_a_jpk_ewp_is_filed_after_the_fakes_are_cleared(self) -> None:
        """Deleting what the fakes hold makes a new key, and the next send is sealed to it."""
        before = self.gateway.certificate()
        shutil.rmtree(self.path.parent)

        self._send()
        self._ask()

        assert self.filing.is_filed
        assert self.gateway.certificate() != before

    def test_a_jpk_ewp_is_filed_with_the_fake(self) -> None:
        """Nothing stands in for the real gateway in the tests, so a request that went there would fail."""
        self._send()
        self._ask()

        assert self.filing.is_filed
        assert self.gateway.xml(self.filing.reference_number) == bytes(self.filing.xml)
        assert self.filing.reference_number in self.filing.upo

    @override_settings(JPK_GATEWAY_URL="https://e-dokumenty.mf.gov.pl")
    def test_an_instance_pointed_at_production_files_with_the_fake(self) -> None:
        self._send()

        assert [document.reference for document in self.gateway.documents()] == [self.filing.reference_number]

    def test_a_reference_the_fake_does_not_hold_is_recorded_as_a_rejection(self) -> None:
        """So a lookup by the wrong reference shows."""
        Filing.objects.filter(pk=self.filing.pk).update(
            state=Filing.State.SENDING, sent_at=self.filing.produced_at, reference_number="0" * 32
        )

        self._ask()

        assert self.filing.state == Filing.State.REJECTED
        assert self.filing.error == "Nieprawidłowy numer referencyjny (code 300)"


class GatewayPageTests(SwitchedOnGatewayTestCase):
    """The gateway's card on /fake/."""

    def test_the_page_lists_what_the_gateway_opened(self) -> None:
        self._send()

        page = self.client.get(reverse("fakes")).content.decode()

        assert jpk.filename(self.seller.nip, YEAR) in page
        assert self.filing.reference_number in page
        assert reverse("fake_gateway_xml", kwargs={"reference": self.filing.reference_number}) in page

    def test_a_document_is_shown_as_the_gateway_opened_it(self) -> None:
        self._send()

        response = self.client.get(reverse("fake_gateway_xml", kwargs={"reference": self.filing.reference_number}))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"
        assert response.content == bytes(self.filing.xml)

    def test_an_unknown_document_is_not_found(self) -> None:
        response = self.client.get(reverse("fake_gateway_xml", kwargs={"reference": "nothing"}))

        assert response.status_code == 404

    def test_the_next_answer_is_chosen_from_the_page(self) -> None:
        response = self.client.post(reverse("fake_gateway_next"), {"outcome": "process"})

        assert response.status_code == 302
        assert self.gateway.next() == fake_gateway.Outcome.PROCESS
        assert 'value="process" selected' in self.client.get(reverse("fakes")).content.decode()

    def test_an_answer_the_fake_does_not_give_is_refused(self) -> None:
        response = self.client.post(reverse("fake_gateway_next"), {"outcome": "explode"})

        assert response.status_code == 400
        assert self.gateway.next() == fake_gateway.Outcome.ACCEPT

    def test_a_document_kept_processing_is_settled_from_the_page(self) -> None:
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)
        self._send()
        settle = reverse("fake_gateway_settle", kwargs={"reference": self.filing.reference_number})

        assert settle in self.client.get(reverse("fakes")).content.decode()

        self.client.post(settle, {"outcome": "refuse"})
        self._ask()

        assert self.gateway.documents()[0].code == fake_gateway.AUTHORISATION_REFUSED
        assert self.filing.state == Filing.State.REJECTED
        assert settle not in self.client.get(reverse("fakes")).content.decode()

    def test_settling_with_no_answer_or_an_unknown_one_is_refused(self) -> None:
        """Keep processing is not a verdict, so it is refused too."""
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)
        self._send()
        settle = reverse("fake_gateway_settle", kwargs={"reference": self.filing.reference_number})

        responses = [self.client.post(settle, {}), self.client.post(settle, {"outcome": "process"})]

        assert [response.status_code for response in responses] == [400, 400]
        assert self.gateway.documents()[0].processing

    def test_settling_a_document_not_processing_is_refused(self) -> None:
        self._send()

        response = self.client.post(
            reverse("fake_gateway_settle", kwargs={"reference": self.filing.reference_number}), {"outcome": "refuse"}
        )

        assert response.status_code == 302
        assert self.gateway.documents()[0].status == "accepted"

    def test_without_the_switch_there_is_no_gateway_card(self) -> None:
        self._send()
        reference = self.filing.reference_number

        with override_settings(FAKE_SUBMISSIONS=False):
            responses = [
                self.client.get(reverse("fake_gateway_xml", kwargs={"reference": reference})),
                self.client.post(reverse("fake_gateway_next"), {"outcome": "refuse"}),
                self.client.post(
                    reverse("fake_gateway_settle", kwargs={"reference": reference}), {"outcome": "accept"}
                ),
            ]

        assert [response.status_code for response in responses] == [404] * 3
        assert self.gateway.next() == fake_gateway.Outcome.ACCEPT
