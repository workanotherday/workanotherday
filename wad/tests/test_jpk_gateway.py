"""Filing a JPK_EWP through the Ministry's document gateway.

What is tested here is the conversation and what travels in it: the document that arrives is
the document that was produced, the authorisation names the taxpayer and the figure typed in,
and every way the exchange can be interrupted leaves the record able to say what happened.

The fake gateway (`wad/fakes/gateway.py`) holds the private half of the certificate payloads are
sealed to, so these tests read what the tax office would read rather than asserting on
ciphertext.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import hashlib
import re
import time
import zoneinfo
from unittest import mock

import httpx
import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import QuerySet
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml import etree

from wad import jpk, submission
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.ewidencja import Entry, EntryKind, Year
from wad.fakes.gateway import OPEN, RECEIVED, STORAGE, Gateway, Outcome
from wad.jpk_gateway import metadata, payload
from wad.jpk_gateway import sending as gateway_sending
from wad.models import Filing, Invoice, Seller
from wad.tests import gateway
from wad.tests.clock import now_is
from wad.tests.http import NBP_API
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR, TaxpayerTestCase
from wad.views import AUTHORISING_REFUSED, OUTDATED_FILING, _authorising_revenue

D = decimal.Decimal

# What the taxpayer's PIT return two years back said, which is what stands in for a signature.
AUTHORISING_REVENUE = "480000.00"

MINUTE = datetime.timedelta(minutes=1)

SIGNATURE = "{http://e-deklaracje.mf.gov.pl/Repozytorium/Definicje/Podpis/}"

# Where a document may be filed from a test. Named so the assertion that guards the filing test
# reads as the address it is, rather than as a string nobody can place.
TEST_GATEWAY = "https://test-e-dokumenty.mf.gov.pl"


class GatewayTestCase(TaxpayerTestCase):
    """A taxpayer with one year's file produced and ready to be filed, and the fake gateway to file it with."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway = self.enterContext(gateway.talking_to())

        self._issued(3)
        self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.filing = Filing.objects.get()

    def _send(self, revenue: str = AUTHORISING_REVENUE):  # noqa: ANN202
        return self.client.post(reverse("filing_send", kwargs={"pk": self.filing.pk}), {"revenue": revenue})

    def _ask(self):  # noqa: ANN202
        return self.client.post(reverse("filing_status", kwargs={"pk": self.filing.pk}))

    def _reload(self) -> Filing:
        self.filing.refresh_from_db()

        return self.filing

    def _tab_url(self) -> str:
        """The year's JPK_EWP tab, where the file is sent from and where its refusals go back to."""
        return reverse("filing_list", kwargs={"pk": self.seller.pk, "year": self.filing.year})


class PayloadTests(GatewayTestCase):
    def test_the_document_that_arrives_is_the_document_that_was_produced(self) -> None:
        """Decrypted and taken out of its archive by the fake's own key, so this is what
        the tax office would read rather than what was hopefully sent."""
        self._send()

        assert self.gateway.document() == bytes(self.filing.xml)

    def test_the_metadata_states_the_document_the_gateway_is_about_to_receive(self) -> None:
        """Every figure in it is checked against what arrives, so one that is merely plausible
        gets the document stored and then rejected."""
        self._send()

        declared = self.gateway
        assert declared.declares("FormCode") == jpk.FORM_CODE
        assert declared.declares("FileName") == jpk.filename(self.seller.nip, YEAR)
        assert declared.declares("ContentLength") == str(len(bytes(self.filing.xml)))
        assert (
            declared.declares("HashValue") == base64.b64encode(hashlib.sha256(bytes(self.filing.xml)).digest()).decode()
        )

    def test_the_metadata_states_the_part_that_carries_it(self) -> None:
        """The part is the encrypted archive rather than the document, and it is the part's own
        size and digest the gateway and Azure both check."""
        self._send()

        uploaded = self.gateway.uploaded().content
        assert self.gateway.declares("FileSignature", "FileName").endswith(".xml.zip.aes")
        assert self.gateway.declares("FileSignature", "ContentLength") == str(len(uploaded))
        assert self.gateway.declares("FileSignature", "HashValue") == payload.md5(uploaded)

    def test_the_authorising_data_name_the_taxpayer_and_the_figure_typed_in(self) -> None:
        """Dane autoryzujące stand in for a signature, so what they carry is who is filing:
        four things already on the seller and one figure that only the taxpayer knows."""
        self._send()

        stated = etree.fromstring(self.gateway.authorisation())

        assert stated.findtext(f"{SIGNATURE}NIP") == self.seller.nip
        assert stated.findtext(f"{SIGNATURE}ImiePierwsze") == self.seller.first_name
        assert stated.findtext(f"{SIGNATURE}Nazwisko") == self.seller.last_name
        assert stated.findtext(f"{SIGNATURE}DataUrodzenia") == self.seller.date_of_birth.isoformat()  # ty: ignore[missing-union-attribute]
        assert stated.findtext(f"{SIGNATURE}Kwota") == AUTHORISING_REVENUE

    def test_the_figure_is_taken_as_a_page_groups_its_thousands(self) -> None:
        """Copied from a page, a figure groups its thousands with a thin or non-breaking space and may
        have a decimal comma."""
        self._send(revenue="480\u2009000,00")

        assert etree.fromstring(self.gateway.authorisation()).findtext(f"{SIGNATURE}Kwota") == AUTHORISING_REVENUE

    def test_every_space_a_page_groups_thousands_with_is_taken(self) -> None:
        """Ordinary, non-breaking, figure, thin and narrow no-break spaces all group the same figure."""
        for space in (" ", "\u00a0", "\u2007", "\u2009", "\u202f"):
            with self.subTest(space=hex(ord(space))):
                assert _authorising_revenue(f"480{space}000,00") == decimal.Decimal(AUTHORISING_REVENUE)

    def test_a_figure_in_scientific_notation_is_refused(self) -> None:
        """Read as one, 4.8e5 would stand for 480 000.00, a figure nobody typed off a return."""
        with pytest.raises(ValueError, match="Enter the przychód"):
            _authorising_revenue("4.8e5")

    def test_two_cells_pasted_together_are_refused(self) -> None:
        """A tab between digits is not a grouping space, so it never joins two figures into one."""
        response = self._send(revenue="480\t000,00")

        assert response.json()["errors"] == {"revenue": AUTHORISING_REFUSED}

    def test_the_figure_is_not_kept_anywhere_afterwards(self) -> None:
        """It authorises one submission. Keeping it would be keeping a credential for the
        taxpayer's whole tax account, and nothing here has a use for it a second time."""
        self._send()

        stored = Filing.objects.values().first() or {}
        kept = " ".join(str(value) for value in stored.values())

        # As a number of its own: the digits can turn up inside a random reference.
        assert not re.search(r"\b480000\b", kept)

    def test_the_session_is_closed_with_the_blob_that_was_uploaded(self) -> None:
        """A session left open is treated as abandoned, so closing it is what files anything."""
        self._send()

        closed = self.gateway.finished()
        assert closed["ReferenceNumber"] == self._reload().reference_number
        assert closed["AzureBlobNameList"] == [self.gateway.uploaded().url.path.rsplit("/", 1)[-1]]
        assert self.gateway.documents()[0].opened


class OutcomeTests(GatewayTestCase):
    def test_asking_is_refused_on_a_get(self) -> None:
        """What comes back is recorded, so asking moves the filing. A GET carries no CSRF token
        and a prefetch is not somebody asking, so the request that records is a POST."""
        self._send()

        assert self.client.get(reverse("filing_status", kwargs={"pk": self.filing.pk})).status_code == 405

    def test_a_document_the_gateway_accepts_is_filed_on_the_day_it_was_handed_over(self) -> None:
        """Processing runs for as long as it runs and a deadline is met by submitting, so the
        filing date is the day of the send rather than the day the receipt was collected."""
        self._send()

        response = self._ask()
        filing = self._reload()

        assert response.status_code == 200
        assert filing.is_filed
        assert filing.upo == self.gateway.reported(filing.reference_number)["Upo"]
        assert filing.filed_on == filing.sent_at.astimezone(zoneinfo.ZoneInfo("Europe/Warsaw")).date()  # ty: ignore[missing-union-attribute]

    def test_a_document_still_being_processed_stays_in_flight(self) -> None:
        """Nothing is settled while the gateway is still working, and asking again is the
        whole of what a caller does about it."""
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        self._ask()

        assert self._reload().is_in_flight

    def test_a_document_the_gateway_refuses_keeps_the_reason_and_can_be_sent_again(self) -> None:
        """A refusal is almost always about who is filing rather than what is in the file, so
        the same bytes are what goes again once the cause is fixed."""
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()

        self._ask()
        refused = self._reload()

        assert not refused.is_filed
        assert refused.error == "Weryfikacja negatywna - błąd w danych autoryzujących (code 419)"
        assert refused.is_sendable

        self._send()
        self._ask()

        assert self._reload().is_filed

    def test_the_reference_of_an_already_filed_document_is_kept_with_the_refusal(self) -> None:
        """The gateway reports a duplicate by naming the original's reference in the details,
        which is what says where the document that did go through is."""
        self._send()
        duplicate = {"Code": 407, "Description": "Przesłałeś duplikat dokumentu", "Details": "a1b2c3", "Upo": ""}

        with gateway.answering_status(duplicate):
            self._ask()

        assert self._reload().error == "Przesłałeś duplikat dokumentu a1b2c3 (code 407)"


class InterruptionTests(GatewayTestCase):
    def test_a_gateway_that_will_not_open_a_session_leaves_the_file_sendable(self) -> None:
        """Nothing was submitted, so the file goes back to being unsent and can simply be sent
        again once the cause is fixed. What the gateway said is kept, in its own words."""
        with gateway.refusing_sessions(142, "Niepoprawne wartości w pliku metadanych"):
            response = self._send()
        filing = self._reload()

        assert response.status_code == 502
        assert filing.is_sendable
        assert filing.sent_at is None
        assert filing.error == "Niepoprawne wartości w pliku metadanych (code 142)"
        assert not filing.reference_number

    def test_a_gateway_that_cannot_be_reached_leaves_the_file_sendable(self) -> None:
        """What went wrong on the way is for the log; the reader can only try again."""
        with gateway.unreachable("open_session"), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            response = self._send()
        filing = self._reload()

        assert response.status_code == 502
        assert filing.is_sendable
        assert filing.error == "Could not reach the Ministry. Try again later."

    def test_a_send_that_dies_after_the_session_leaves_the_file_in_flight(self) -> None:
        """Losing the connection says nothing about what the gateway did with the document, and
        sending a second one for the same period is not a retry. The reference is stored before
        anything is uploaded, so what happened can be asked about."""
        with gateway.unreachable("store"), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            response = self._send()
        filing = self._reload()

        assert response.status_code == 502
        assert filing.is_in_flight
        assert self.gateway.reported(filing.reference_number)["Code"] == OPEN
        assert filing.error == gateway_sending.LOST

    def test_a_file_left_in_flight_is_settled_by_asking(self) -> None:
        """Which is the alternative to submitting a second document for the same period. Here the
        gateway processed the document and only its answer to the close was lost."""
        with gateway.answer_lost_on_closing(), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            response = self._send()

        assert response.status_code == 502
        assert self._reload().is_in_flight

        self._ask()

        assert self._reload().is_filed

    def _lost_at(self, handler: str) -> int:
        """Lose the connection as the send reaches this call of the gateway's, and say which code the
        session is left with."""
        with gateway.unreachable(handler), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            self._send()

        return self.gateway.reported(self._reload().reference_number)["Code"]

    def _sent_ago(self, ago: datetime.timedelta) -> None:
        Filing.objects.filter(pk=self.filing.pk).update(sent_at=submission.before_now(ago))

    def test_a_session_never_closed_puts_the_file_back_once_it_can_no_longer_be(self) -> None:
        """Before the part arrived or after it, the document was not handed over. Within the hour
        the send may still be running, and nothing is settled."""
        for handler, code in (("store", OPEN), ("finish", RECEIVED)):
            with self.subTest(handler=handler):
                assert self._lost_at(handler) == code

                self._sent_ago(submission.SESSION_LAPSES - MINUTE)
                assert self._ask().json()["in_flight"]

                self._sent_ago(submission.SESSION_LAPSES + MINUTE)
                answer = self._ask().json()

                assert not answer["in_flight"]
                assert answer["error"] == Filing.LAPSED
                filing = self._reload()
                assert filing.is_sendable
                assert not filing.reference_number

        self._send()
        self._ask()

        assert self._reload().is_filed

    def test_a_document_still_being_processed_after_an_hour_stays_in_flight(self) -> None:
        """Its session was closed, so the gateway has it."""
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        self._sent_ago(submission.SESSION_LAPSES + MINUTE)

        assert self._ask().json()["in_flight"]

    def test_storage_turning_the_part_away_leaves_the_file_in_flight(self) -> None:
        """Azure checks the arriving bytes against the digest the metadata declared. A part it
        turned away is one the gateway is still holding an open session for."""
        with (
            mock.patch("wad.jpk_gateway.payload.md5", return_value="AAAAAAAAAAAAAAAAAAAAAA=="),
            self.assertLogs("wad.jpk_gateway.sending", "WARNING") as logs,
        ):
            response = self._send()

        assert response.status_code == 502
        assert self._reload().is_in_flight
        assert response.json()["error"] == gateway_sending.LOST
        assert logs.output == [
            (
                f"WARNING:wad.jpk_gateway.sending:The JPK gateway failed sending the document for filing "
                f"{self.filing.pk}: GatewayError: Storage answered 400"
            )
        ]

    def test_a_file_never_sent_is_not_asked_about(self) -> None:
        """Only a file in flight has a fate to learn; anything else is answered as it stands."""
        response = self._ask()

        assert response.status_code == 200
        assert response.json()["in_flight"] is False
        assert not self.gateway.requests

    def test_a_gateway_that_cannot_be_asked_says_so_without_settling_anything(self) -> None:
        """The log names the failure by its type alone, since its message can quote the address."""
        self._send()

        with gateway.unreachable("status"), self.assertLogs("wad.jpk_gateway.sending", "WARNING") as logs:
            response = self._ask()

        assert response.status_code == 502
        assert response.json()["error"] == "Could not reach the Ministry."
        assert self._reload().is_in_flight
        assert logs.output == [
            (
                f"WARNING:wad.jpk_gateway.sending:The JPK gateway failed asking for a status for filing "
                f"{self.filing.pk}: ConnectError"
            )
        ]

    def test_a_status_that_is_not_an_object_is_unreadable_and_settles_nothing(self) -> None:
        """A gateway answering a status with JSON that is not an object, such as null, is
        unreadable rather than a server error, and the log names only the type it sent."""
        self._send()

        with gateway.answering_status(None), self.assertLogs("wad.jpk_gateway.sending", "WARNING") as logs:
            response = self._ask()

        assert response.status_code == 502
        assert response.json()["error"] == gateway_sending.UNREADABLE
        assert self._reload().is_in_flight
        assert logs.output == [
            f"WARNING:wad.jpk_gateway.sending:The gateway's status for filing {self.filing.pk} is a NoneType"
        ]

    def test_a_status_without_a_code_is_unreadable_and_its_content_is_not_logged(self) -> None:
        """The answer can carry the taxpayer's receipt, so none of it reaches the log."""
        self._send()

        with (
            gateway.answering_status({"Upo": "<Potwierdzenie/>"}),
            self.assertLogs("wad.jpk_gateway.sending", "WARNING") as logs,
        ):
            response = self._ask()

        assert response.json()["error"] == gateway_sending.UNREADABLE
        assert self._reload().is_in_flight
        assert logs.output == [
            f"WARNING:wad.jpk_gateway.sending:The gateway's status for filing {self.filing.pk} has no code: KeyError"
        ]


class LongWaitTests(GatewayTestCase):
    """A file the gateway has held for a day, which its reader settles by hand."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

    def _held(self, ago: datetime.timedelta = submission.LONG_WAIT + MINUTE) -> str:
        """Have the file sent this long ago, and say under which reference."""
        Filing.objects.update(sent_at=submission.before_now(ago))

        return self._reload().reference_number

    def _record(self, **fields: str):  # noqa: ANN202
        return self.client.post(reverse("filing_record", kwargs={"pk": self.filing.pk}), fields)

    def test_one_held_less_than_a_day_is_not_settled_by_hand(self) -> None:
        reference = self._held(submission.LONG_WAIT - MINUTE)

        self._record(reference=reference, unrecord="1")

        assert self._reload().is_in_flight
        assert "Mark as not sent" not in self.client.get(self._tab_url()).content.decode()

    def test_one_held_a_day_shows_its_reference_and_is_recorded_as_filed(self) -> None:
        reference = self._held()
        page = self.client.get(self._tab_url()).content.decode()

        self._record(reference=reference, filed_on=today_in_poland().isoformat(), upo="<Potwierdzenie/>")

        assert f'name="reference" value="{reference}"' in page
        filing = self._reload()
        assert filing.is_filed
        assert not filing.is_accepted
        assert filing.upo == "<Potwierdzenie/>"

    def test_one_held_a_day_is_marked_as_not_sent_and_sent_again(self) -> None:
        self._record(reference=self._held(), unrecord="1")

        assert self._reload().is_sendable
        assert self._send().json()["in_flight"]

    def test_record_filing_with_its_date_cleared_keeps_the_send(self) -> None:
        response = self._record(reference=self._held(), filed_on="")

        assert refused(response, to=self._tab_url(), field="filed_on") == "Enter a valid date."
        assert self._reload().is_in_flight

    def test_a_form_drawn_for_another_send_settles_nothing(self) -> None:
        self._held()

        response = self._record(reference="another", unrecord="1")

        assert "has changed since you opened this page" in refused(response, to=self._tab_url())
        assert self._reload().is_in_flight


class PageTests(GatewayTestCase):
    """The File step of the year's JPK_EWP tab, which sends the file through the gateway."""

    def _page(self) -> str:
        return self.client.get(self._tab_url()).content.decode()

    def test_a_file_not_yet_sent_asks_for_the_figure_and_names_the_year_it_comes_from(self) -> None:
        """Which year is the one decision the taxpayer would otherwise have to make, and it is
        two years before this one whatever year the file covers."""
        page = self._page()

        assert f"Przychód in your PIT return for {today_in_poland().year - 2}" in page
        assert ">Send</button>" in page

    def test_a_file_in_flight_waits_on_the_gateway_rather_than_offering_another_send(self) -> None:
        """The page asks after it by itself, so what it shows is the wait: a spinner already
        turning, and no form to send it again."""
        self._send()

        page = self._page()

        assert "Sent. Waiting for the UPO." in page
        assert 'id="gateway-spinner"' in page
        assert 'id="send-form"' not in page
        assert "data-in-flight" in page

    def test_a_file_not_in_flight_has_nothing_to_wait_for(self) -> None:
        page = self._page()

        assert 'id="gateway-spinner"' not in page
        assert "data-in-flight" not in page

    def test_what_the_authorisation_is_made_of_is_in_the_guide(self) -> None:
        """The card's mark leads to the guide's section, which names what the authorisation is
        made of."""
        page = self._page()

        assert "/guide/taxes/#jpk-ewp" in page

    def test_no_environment_is_named_on_the_page(self) -> None:
        """As for KSeF, the step shows no PRODUCTION or sandbox badge."""
        page = self._page()

        assert "Sandbox" not in page
        assert "PRODUCTION" not in page

    def test_a_refusal_is_shown_in_the_gateway_own_words(self) -> None:
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()
        self._ask()

        page = self._page()

        assert "Rejected: " in page
        assert "Weryfikacja negatywna" in page
        assert ">Send again</button>" in page

    def test_a_filed_file_shows_the_receipt(self) -> None:
        self._send()
        self._ask()

        page = self._page()

        assert "Filed " in page
        assert "Show UPO" in page
        assert "&lt;Potwierdzenie&gt;" in page


class PanelTests(GatewayTestCase):
    """What the page's gateway panel is driven by: the state, in its own words, as JSON."""

    def test_sending_answers_with_the_document_in_flight(self) -> None:
        response = self._send()

        assert response.status_code == 200
        assert response.json() == {
            "state": "sending",
            "in_flight": True,
            "reference_number": self.gateway.finished()["ReferenceNumber"],
            "error": "",
        }

    def test_asking_answers_with_what_became_of_it(self) -> None:
        """Which is what the page polls until: in flight is the one state it waits through."""
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        waiting = self._ask().json()
        assert waiting["in_flight"]

        self.gateway.settle(self._reload().reference_number, accepted=True)
        settled = self._ask().json()

        assert settled["state"] == "filed"
        assert not settled["in_flight"]

    def test_a_refusal_answers_with_the_reason_in_the_gateway_own_words(self) -> None:
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()

        answered = self._ask().json()

        assert not answered["in_flight"]
        assert "Weryfikacja negatywna" in answered["error"]

    def test_a_figure_that_is_not_an_amount_is_the_fields_error_in_an_ordinary_answer(self) -> None:
        """Answered as a form's field refused is, so the browser logs no failed request: the panel
        draws the message under the field, and the file is still where it was."""
        response = self._send(revenue="")

        assert response.status_code == 200
        assert response.json()["errors"] == {"revenue": AUTHORISING_REFUSED}
        assert response.json()["state"] == "produced"
        assert not response.json()["in_flight"]


class RefusalTests(GatewayTestCase):
    def _refused_as_outdated(self) -> None:
        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == OUTDATED_FILING
        assert not self.gateway.requests

        page = self.client.get(self._tab_url())
        self.assertContains(page, OUTDATED_FILING, html=True)
        self.assertNotContains(page, 'id="send-form"')

    def test_a_file_the_register_has_moved_on_from_is_refused(self) -> None:
        self._paid(Invoice.objects.get(), datetime.date(YEAR, 5, 20), "4.2000")

        self._refused_as_outdated()

    def test_a_file_is_refused_while_a_payment_since_has_no_pln_figure(self) -> None:
        self.publisher.unreachable(NBP_API)
        self.client.post(
            reverse("invoice_payment", kwargs={"pk": Invoice.objects.get().pk}), {"paid_on": f"{YEAR}-05-20"}
        )

        self._refused_as_outdated()

    def test_a_hidden_character_holds_up_no_file(self) -> None:
        """XML has no form for a control character, and the texts of an issued invoice can no longer
        be changed, so the file is produced without it. So is one from the seller's name."""
        invoice = Invoice.objects.get()
        invoice.lines.update(description="Pasted\x02 service")
        Seller.objects.update(last_name="Sar\x02niecki")

        self._refused_as_outdated()

        self.filing.delete()
        self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.filing = Filing.objects.get()
        assert b"<jpk:K_10>Pasted service</jpk:K_10>" in bytes(self.filing.xml)
        assert b"Nazwisko>Sarniecki</" in bytes(self.filing.xml)
        assert self._send().status_code == 200

    def test_a_file_in_flight_is_not_sent_a_second_time(self) -> None:
        """The claim is one conditional update, so two requests arriving together cannot both
        submit the same period."""
        self._send()

        response = self._send()

        assert response.status_code == 409

    def test_a_file_already_filed_is_not_sent_again(self) -> None:
        self._send()
        self._ask()

        response = self._send()

        assert response.status_code == 409

    def test_the_figure_has_to_be_an_amount(self) -> None:
        """It is checked against what the tax office holds, so there is nothing to guess at."""
        response = self._send(revenue="about half a million")

        assert response.json()["errors"] == {"revenue": AUTHORISING_REFUSED}
        assert not self.gateway.requests
        assert self._reload().is_sendable

    def test_a_taxpayer_missing_what_the_authorisation_names_files_nothing(self) -> None:
        """Checked again at sending rather than trusted from the day the file was produced: the
        authorisation and the document both name the taxpayer, and a seller edited in between
        would put one identity in each."""
        Seller.objects.filter(pk=self.seller.pk).update(first_name="")

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == "Enter the seller's first name."
        assert not self.gateway.requests

    def test_a_file_produced_under_another_nip_is_not_filed_under_this_one(self) -> None:
        """The bytes name the NIP they were produced for. Filing them under a taxpayer who now
        has a different one authorises a document about somebody else."""
        Seller.objects.filter(pk=self.seller.pk).update(nip="5307635843")

        response = self._send()

        assert response.status_code == 409
        assert not self.gateway.requests

    def test_an_expired_certificate_seals_nothing(self) -> None:
        """A rotated certificate seals a payload nothing at the other end can open, which
        arrives as a status hours later rather than as a refusal here."""
        with (
            override_settings(JPK_GATEWAY_CERTIFICATE=str(gateway.expired())),
            self.assertLogs("wad.jpk_gateway.payload", "ERROR") as logs,
        ):
            response = self._send()

        assert response.status_code == 500
        assert (
            response.json()["error"]
            == "Cannot send to the Ministry from here. Download the file, send it with Klient JPK_WEB and record "
            "its UPO."
        )
        assert "expired" in logs.output[0]
        assert self._reload().is_sendable

    def test_hand_recording_is_refused_while_the_gateway_holds_the_file(self) -> None:
        """What it made of that submission is not this to say."""
        self._send()

        response = self.client.post(
            reverse("filing_record", kwargs={"pk": self.filing.pk}),
            {"filed_on": today_in_poland().isoformat(), "upo": "typed in"},
        )

        assert refused(response, to=self._tab_url()) == ("Not recorded: the Ministry is still processing this file.")
        assert self._reload().is_in_flight

    def test_a_file_in_flight_is_not_discarded(self) -> None:
        self._send()

        response = self.client.post(reverse("filing_delete", kwargs={"pk": self.filing.pk}))

        assert refused(response, to=self._tab_url()) == "Not deleted: the Ministry is still processing this file."
        assert Filing.objects.exists()

    def test_a_file_recorded_by_hand_is_filed_and_one_unrecorded_is_not(self) -> None:
        """The Ministry's own client sends files too, and the UPO from there is the same proof.
        Clearing the date takes the record off again."""
        recorded = self.client.post(
            reverse("filing_record", kwargs={"pk": self.filing.pk}),
            {"filed_on": self.filing.produced_at.astimezone(POLAND_TZ).date().isoformat(), "upo": "typed in"},
        )

        assert recorded.status_code == 302
        assert self._reload().is_filed

        self.client.post(reverse("filing_record", kwargs={"pk": self.filing.pk}), {"filed_on": ""})

        assert self._reload().is_sendable

    def test_a_file_the_gateway_accepted_is_not_recorded_over(self) -> None:
        """Its date and UPO are the Ministry's. Put back to unfiled it could be sent again, or
        deleted, and the next file of the year would be produced as a first filing."""
        self._send()
        self._ask()
        accepted = self._reload()

        for typed in ("", today_in_poland().isoformat()):
            with self.subTest(filed_on=typed):
                response = self.client.post(
                    reverse("filing_record", kwargs={"pk": self.filing.pk}), {"filed_on": typed, "upo": "typed in"}
                )

                assert refused(response, to=self._tab_url()) == "Not recorded: the Ministry accepted this file."
                recorded = self._reload()
                assert recorded.is_filed
                assert (recorded.filed_on, recorded.upo) == (accepted.filed_on, accepted.upo)

    def _another_file(self, **fields: object) -> Filing:
        """A second file of the same year, the same bytes as the first: a first filing too."""
        return Filing.objects.create(
            seller=self.seller,
            year=self.filing.year,
            xml=bytes(self.filing.xml),
            xml_sha256=self.filing.xml_sha256,
            produced_at=self.filing.produced_at,
            revenue=self.filing.revenue,
            entry_count=self.filing.entry_count,
            **fields,
        )

    def test_another_file_of_the_year_is_not_sent_while_one_is_in_flight(self) -> None:
        """What the gateway makes of the first decides what the second would be."""
        second = self._another_file()
        self._send()

        response = self.client.post(reverse("filing_send", kwargs={"pk": second.pk}), {"revenue": AUTHORISING_REVENUE})

        assert response.status_code == 409
        assert "still processing another file" in response.json()["error"]
        assert Filing.objects.get(pk=second.pk).is_sendable

    def test_no_file_is_produced_while_one_is_in_flight(self) -> None:
        self._send()

        response = self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))

        assert (
            refused(response, to=self._tab_url())
            == f"Not produced: the Ministry is still processing a file for {YEAR}."
        )
        assert Filing.objects.count() == 1

    def test_a_file_in_flight_is_the_one_the_tab_waits_on(self) -> None:
        """Even where a newer file was produced beside it, the tab asks after the one the gateway
        holds, so it is not left unasked in the list of other files."""
        self._send()
        newer = self._another_file()
        Filing.objects.filter(pk=newer.pk).update(produced_at=self.filing.produced_at + datetime.timedelta(hours=1))

        page = self.client.get(self._tab_url()).content.decode()

        assert reverse("filing_status", kwargs={"pk": self.filing.pk}) in page
        assert "data-in-flight" in page
        assert reverse("filing_download", kwargs={"pk": newer.pk}) in page.split("Earlier files")[1]

    def test_a_claim_that_never_reached_the_gateway_lapses(self) -> None:
        """A send whose worker died before the gateway gave it a session has no reference to ask
        about. Waited on for a while, as any claim is, it is then put back to unsent, saying so,
        and holds its year no longer."""
        stuck = self._another_file(state=Filing.State.SENDING, sent_at=timezone.now())

        assert self._send().status_code == 409

        Filing.objects.filter(pk=stuck.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)

        assert self._send().status_code == 200
        assert self._reload().is_in_flight
        stuck.refresh_from_db()
        assert stuck.is_sendable
        assert stuck.error == submission.lapsed(Filing)

    def test_a_lapsed_claim_alone_in_its_year_is_offered_again(self) -> None:
        """The tab does not wait on it: it is released as the tab is read, to send, delete or
        record again."""
        Filing.objects.filter(pk=self.filing.pk).update(
            state=Filing.State.SENDING, sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE
        )

        page = self.client.get(self._tab_url()).content.decode()

        assert "data-in-flight" not in page
        assert 'id="send-form"' in page
        assert submission.lapsed(Filing) in page
        assert self._reload().is_sendable

    def test_a_lapsed_claim_is_released_by_a_send_refused_for_its_figure(self) -> None:
        """Sent from a tab open since before the claim, which then stops waiting on it."""
        Filing.objects.filter(pk=self.filing.pk).update(
            state=Filing.State.SENDING, sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE
        )

        answer = self._send(revenue="").json()

        assert answer["errors"] == {"revenue": AUTHORISING_REFUSED}
        assert not answer["in_flight"]
        assert answer["error"] == submission.lapsed(Filing)
        assert not self.gateway.requests

    def test_a_send_whose_claim_was_released_uploads_nothing(self) -> None:
        """A worker back after its claim lapsed finds it released when it records its session,
        and stops before anything is uploaded under it."""
        submission.claim_for_sending(self.filing)
        Filing.objects.filter(pk=self.filing.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)
        submission.release_lapsed_claims(Filing, self.seller.pk, year=self.filing.year)

        assert not submission.record_reference(self.filing, reference_number="late")
        assert self._reload().reference_number == ""
        assert self._reload().is_sendable

    def test_a_claim_lapses_after_the_same_time_across_the_change_to_summer_time(self) -> None:
        """Claimed at 01:55 on the night the clocks go forward, it is ten minutes old at 03:05, and
        still held."""
        claimed = datetime.datetime(2027, 3, 28, 1, 55, tzinfo=POLAND_TZ)
        Filing.objects.filter(pk=self.filing.pk).update(state=Filing.State.SENDING, sent_at=claimed)

        with now_is(datetime.datetime(2027, 3, 28, 3, 5, tzinfo=POLAND_TZ)):
            submission.release_lapsed_claims(Filing, self.seller.pk, year=self.filing.year)

        assert self._reload().is_in_flight

    def _sent_again(self) -> Filing:
        """The file as a second send claims it, once the claim of the send under way has lapsed."""
        Filing.objects.filter(pk=self.filing.pk).update(sent_at=timezone.now() - submission.CLAIM_LAPSES - MINUTE)
        again = Filing.objects.get(pk=self.filing.pk)
        submission.claim_for_sending(again)

        return again

    def test_a_send_that_outlives_its_claim_uploads_nothing_under_the_next_one(self) -> None:
        """A send whose session takes longer than the lapse to open is released while it still
        runs, and the file is sent again. The first finds the file claimed by the second when it
        records its session, and stops before uploading under the second's claim, so the second
        can still record its own session."""
        open_session = Gateway.open_session
        sent_again: list[Filing] = []

        def sent_again_meanwhile(fake: Gateway, request: httpx.Request, owner: int | None) -> httpx.Response:
            sent_again.append(self._sent_again())

            return open_session(fake, request, owner)

        with mock.patch.object(Gateway, "open_session", autospec=True, side_effect=sent_again_meanwhile):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == submission.lapsed(Filing)
        assert not [request for request in self.gateway.requests if STORAGE.fullmatch(request.url.host)]
        assert self.gateway.documents() == []

        [second] = sent_again
        filing = self._reload()
        assert filing.is_in_flight
        assert filing.sent_at == second.sent_at
        assert filing.reference_number == ""
        assert submission.record_reference(second, reference_number="second")

    def test_a_send_that_stalls_once_its_claim_is_written_uploads_nothing_under_the_next_one(self) -> None:
        """A send can stall right after its claim is written, for longer than the lapse, and the
        file be sent again meanwhile. It still records its session only onto its own claim, so it
        finds the file claimed by the second send and stops before uploading."""
        update = QuerySet.update
        claimed_at: list[object] = []

        def sent_again_once_claimed(queryset: QuerySet, **fields: object) -> int:
            updated = update(queryset, **fields)
            if fields.get("state") == Filing.State.SENDING:
                claimed_at.append(fields["sent_at"])
                if len(claimed_at) == 1:
                    self._sent_again()

            return updated

        with mock.patch.object(QuerySet, "update", autospec=True, side_effect=sent_again_once_claimed):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == submission.lapsed(Filing)
        assert not [request for request in self.gateway.requests if STORAGE.fullmatch(request.url.host)]

        [_, second] = claimed_at
        filing = self._reload()
        assert filing.is_in_flight
        assert filing.sent_at == second
        assert filing.reference_number == ""

    def test_a_send_refused_its_session_after_its_claim_lapsed_leaves_the_next_send_in_flight(self) -> None:
        """What the gateway said to the first send is about that send alone: the file stays with
        the second, which may already be uploading."""
        sent_again: list[Filing] = []

        def sent_again_then_lost(*_args: object) -> httpx.Response:
            sent_again.append(self._sent_again())

            message = "No route to open_session."
            raise httpx.ConnectError(message)

        with (
            mock.patch.object(Gateway, "open_session", autospec=True, side_effect=sent_again_then_lost),
            self.assertLogs("wad.jpk_gateway.sending", "WARNING"),
        ):
            response = self._send()

        assert response.status_code == 502
        [second] = sent_again
        filing = self._reload()
        assert filing.is_in_flight
        assert filing.sent_at == second.sent_at
        assert filing.error == ""

    def test_a_send_that_loses_its_upload_after_the_file_was_sent_again_leaves_the_next_send_alone(self) -> None:
        """The first send's session was refused and the file sent again while the first was still
        uploading. Its lost connection is not recorded onto the second, whose session it is not."""
        refusal = {"Code": 419, "Description": "Weryfikacja negatywna", "Details": "", "Upo": ""}
        store = Gateway.store
        sent_again: list[Filing] = []

        def refused_and_sent_again(fake: Gateway, request: httpx.Request) -> httpx.Response:
            with gateway.answering_status(refusal):
                gateway_sending.resolve(Filing.objects.get(pk=self.filing.pk))
            again = Filing.objects.get(pk=self.filing.pk)
            submission.claim_for_sending(again)
            sent_again.append(again)

            store(fake, request)
            message = "No route to store."
            raise httpx.ConnectError(message)

        with (
            mock.patch.object(Gateway, "store", autospec=True, side_effect=refused_and_sent_again),
            self.assertLogs("wad.jpk_gateway.sending", "WARNING"),
        ):
            response = self._send()

        assert response.status_code == 502
        [second] = sent_again
        filing = self._reload()
        assert filing.is_in_flight
        assert filing.sent_at == second.sent_at
        assert filing.error == ""

    def test_a_send_released_after_its_upload_does_not_close_its_session(self) -> None:
        """A send can stall between the upload and the close until its session counts as broken off.
        The file is unsent again by then, and may be deleted or sent again, so it is not handed over."""
        store = Gateway.store

        def released_meanwhile(fake: Gateway, request: httpx.Request) -> httpx.Response:
            stored = store(fake, request)
            with now_is(now_in_poland() + submission.SESSION_LAPSES + MINUTE):
                gateway_sending.resolve(self._reload())

            return stored

        with mock.patch.object(Gateway, "store", autospec=True, side_effect=released_meanwhile):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == submission.lapsed(Filing)
        assert self._reload().is_sendable
        assert not [request for request in self.gateway.requests if request.url.path.endswith("/FinishUpload")]

    def test_a_send_closing_its_session_late_is_not_released_meanwhile(self) -> None:
        """One that stalled but was not released holds the file for as long again to close the session."""
        store, finish = Gateway.store, Gateway.finish
        late = now_in_poland() + submission.SESSION_LAPSES + MINUTE

        def stalled(fake: Gateway, request: httpx.Request) -> httpx.Response:
            stored = store(fake, request)
            self.enterContext(now_is(late))

            return stored

        def asked_meanwhile(fake: Gateway, request: httpx.Request) -> httpx.Response:
            assert not gateway_sending.resolve(self._reload())

            return finish(fake, request)

        with (
            mock.patch.object(Gateway, "store", autospec=True, side_effect=stalled),
            mock.patch.object(Gateway, "finish", autospec=True, side_effect=asked_meanwhile),
        ):
            self._send()
        self._ask()

        assert self._reload().is_filed

    def test_an_answer_about_an_earlier_send_does_not_settle_the_next_one(self) -> None:
        """A tab that read the file while the first send was in flight asks after it once another
        tab has had it refused and sent it again. What the gateway says of the first session is
        not recorded onto the second, which the gateway accepts."""
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()
        first_tab = Filing.objects.get(pk=self.filing.pk)

        self._ask()
        assert self._reload().state == Filing.State.REJECTED
        self._send()

        with pytest.raises(submission.FilingStateError, match="is with the Ministry"):
            gateway_sending.resolve(first_tab)

        filing = self._reload()
        assert filing.is_in_flight
        assert filing.error == ""

        self._ask()

        assert self._reload().is_filed

    def test_a_first_filing_is_not_sent_once_another_file_was_filed(self) -> None:
        """Two files produced before either went: once one is accepted the other is still a first
        filing, which the year no longer takes, and is to be produced again as a correction."""
        second = self._another_file()
        self._send()
        self._ask()

        response = self.client.post(reverse("filing_send", kwargs={"pk": second.pk}), {"revenue": AUTHORISING_REVENUE})

        assert response.status_code == 409
        assert response.json()["error"] == (
            f"JPK_EWP for {YEAR} is already filed. Delete this file and produce it again as a correction."
        )
        assert Filing.objects.get(pk=second.pk).is_sendable


@pytest.mark.live
class PublishedGatewayFilingTests(TestCase):
    """Carrying a document the whole way, against the Ministry rather than the fake.

    The test below this one opens a session and stops, which leaves the half that decides
    whether anything was filed - the upload, the close, and the verdict - checked only against
    the fake in `wad/fakes/gateway.py`. A fake is this application's own reading of the
    specification, so anything misread in it is agreed with rather than caught. This goes through
    `send` and `resolve`, which is what a taxpayer runs, and settles on whatever the gateway says.

    The verdict it settles on is a refusal, and deliberately so. The gateway checks dane
    autoryzujące against the Ministry's own records, so a taxpayer invented for a test is
    refused as `419 Dane niezgodne z prawdą` however well formed the document is. That refusal
    is reached only after the package has been stored, decrypted and read, so everything up to
    it is what this proves: the metadata, the seal, the part naming, the upload, the close, the
    poll, and the reading of a real terminal status. What it cannot prove is the receipt, which
    would need a real taxpayer's own figures and is left to the fake.
    """

    # None here, because the autouse fixture stands aside for a test marked live.
    publisher: object | None

    # 419 is the refusal for authorising data the Ministry cannot match. Named because the
    # test asserts on the code rather than on the sentence, which is Polish prose and may be
    # reworded without anything having changed.
    AUTHORISATION_REFUSED = "419"

    # The year filed for, which cannot be the one the rest of this module uses. JPK_EWP(4)
    # covers tax years from 2026, and the gateway checks that before it checks anything about
    # the taxpayer: a 2025 period comes back as `425 Nieprawidłowy okres raportowania`, which
    # is a refusal reached too early to prove the document was read at all.
    #
    # Fixed rather than tracking the calendar. 2026 is the earliest year the structure covers
    # and it stays filable for good, whereas the year in progress is a period that has not
    # ended - which risks the same early refusal for a reason that has nothing to do with what
    # is being tested.
    FILED_YEAR = 2026

    # Verification takes a few seconds. Ten tries at two seconds is generous against that and
    # short enough that a gateway which has stopped answering fails the test rather than
    # holding it up.
    ATTEMPTS = 10
    INTERVAL = 2

    def test_a_document_is_carried_to_a_verdict(self) -> None:
        assert self.publisher is None, "Nothing reached the gateway, so this proves nothing."
        # Checked rather than assumed, because this one uploads and closes the session, which is
        # what decides whether anything was filed. Asserted rather than overridden: the URL and
        # the certificate are chosen together when settings load, so pinning the environment
        # afterwards would move neither.
        assert settings.JPK_GATEWAY_URL == TEST_GATEWAY, (
            "This files a document, so it files to the test gateway or not at all."
        )

        filing = _invented_filing(self.FILED_YEAR)

        gateway_sending.send(filing, revenue=D(AUTHORISING_REVENUE))

        assert filing.reference_number, "The gateway opened no session, so nothing was uploaded."
        assert filing.is_in_flight

        settled = self._settled(filing)

        assert settled, f"The gateway had not finished after {self.ATTEMPTS * self.INTERVAL}s."
        assert filing.state == Filing.State.REJECTED
        assert filing.error.endswith(f"(code {self.AUTHORISATION_REFUSED})")
        assert not filing.upo

    def _settled(self, filing: Filing) -> bool:
        """Ask until the gateway has made up its mind, or until we stop waiting.

        The wait goes between attempts rather than after the last one, so the whole allowance is
        spent asking rather than a final interval being slept through and then given up on.
        """
        for attempt in range(self.ATTEMPTS):
            if gateway_sending.resolve(filing):
                return True

            if attempt < self.ATTEMPTS - 1:
                time.sleep(self.INTERVAL)

        return False


def _invented_filing(year: int) -> Filing:
    """A year's file for a taxpayer who does not exist, ready to be handed over.

    Invented rather than real because filing is not free of consequence: this runs every
    day, and what it puts through the Ministry's test system should not be somebody's actual
    identity over and over. The NIP is well formed and matches nothing, which is exactly what
    produces the refusal this test settles on.
    """
    user = User.objects.create_user(username="live-gateway")
    seller = Seller.objects.create(
        user=user,
        name="Jan Kowalski",
        address="ul. Testowa 1, 00-001 Warszawa",
        country="PL",
        nip="3333333333",
        first_name="Jan",
        last_name="Kowalski",
        date_of_birth=datetime.date(1980, 1, 1),
        kod_urzedu="0225",
        business_started_on=datetime.date(year, 1, 1),
    )
    produced_at = datetime.datetime.now(tz=datetime.UTC)
    document = jpk.render(_year(seller=seller, year=year), produced_at=produced_at)

    return Filing.objects.create(
        seller=seller,
        year=year,
        xml=document,
        xml_sha256=hashlib.sha256(document).hexdigest(),
        produced_at=produced_at,
        revenue=D("40000.00"),
        entry_count=1,
    )


@pytest.mark.live
class PublishedGatewayTests(TestCase):
    """The metadata and the session, against the Ministry rather than the fake.

    The lighter of the two live tests here. Everything outside them answers against the
    fake, which cannot notice that the endpoint moved, that the metadata schema gained a
    required element, or that the certificate payloads are sealed to has been reissued. This
    can, so any of those arrives as a failing live run rather than as a file that will not go on
    the day it is due.

    It opens a session and stops there: nothing is uploaded, and a session nothing is uploaded
    into is abandoned by the gateway rather than being anything filed. Carrying a document the
    whole way to a verdict is `PublishedGatewayFilingTests` above.
    """

    # None here, because the autouse fixture stands aside for a test marked live.
    publisher: object | None

    def test_the_gateway_still_opens_a_session_for_our_metadata(self) -> None:
        assert self.publisher is None, "Nothing was sent to the gateway, so this proves nothing."

        document = jpk.render(_year(), produced_at=datetime.datetime.now(tz=datetime.UTC))
        name = jpk.filename(_SELLER.nip, YEAR)
        package = payload.package(document, name=name)

        with httpx.Client(timeout=gateway_sending.TIMEOUT) as client:
            session = gateway_sending._open_session(
                client,
                metadata.render(
                    package,
                    document_name=name,
                    part_name=f"{name}.zip.aes",
                    authorising_data=metadata.authorising_data(_SELLER, D(AUTHORISING_REVENUE)),
                ),
            )

        assert session["ReferenceNumber"]
        assert session["RequestToUploadFileList"][0]["Url"].startswith("https://taxdocumentstorage")


_SELLER = Seller(
    name="Sarniecki Software",
    address="ul. Przykladowa 1, 00-001 Warszawa",
    country="PL",
    nip="5206611611",
    first_name="Tomasz",
    last_name="Sarniecki",
    date_of_birth=datetime.date(1985, 3, 14),
    kod_urzedu="0225",
)


def _year(seller: Seller = _SELLER, year: int = YEAR) -> Year:
    """One entry, which is the least a JPK_EWP can carry and all this needs to be one."""
    return Year(
        seller=seller,
        year=year,
        entries=(
            Entry(
                position=1,
                entered_on=datetime.date(year, 3, 31),
                revenue_date=datetime.date(year, 3, 31),
                document=f"1/03/{year}",
                amount=D("40000.00"),
                rate=D("12.00"),
                kind=EntryKind.INVOICE,
            ),
        ),
        social_paid=D(0),
        health_paid=D(0),
    )
