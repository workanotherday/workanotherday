"""Sending a PIT-28, a VAT-UE and a VAT-UEK through e-Deklaracje, and the fake that stands in for it.

What is tested here is the conversation and what travels in it: the return that arrives is the
return that was produced with the authorisation as its last element, each status the gateway can
answer settles the return as the specification says, and the revenue figure that authorises it
is kept nowhere.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import hashlib
import pathlib
from unittest import mock

import httpx
import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from lxml import etree

from wad import accounts, authorisation, submission, vatue, views
from wad.calendar_utils import POLAND_TZ, now_in_poland
from wad.edeklaracje import sending
from wad.fakes import edeklaracje as fake
from wad.fakes.edeklaracje import Outcome
from wad.mcp import tools
from wad.models import Buyer, Filing, Invoice, Seller, TaxPayment, TaxReturn, VatReturn, VatUeReturn, ViesResult
from wad.tests import edeklaracje
from wad.tests.clock import NOON, today_is
from wad.tests.pages import refused
from wad.tests.taxpayer import TODAY, YEAR
from wad.tests.test_pit28 import AFTER_IT, FORM_YEAR, ReturnTestCase
from wad.tests.test_vat_ue_pages import PageTestCase
from wad.tests.test_vatue import AUSTRIAN, GERMAN, NOVEMBER

D = decimal.Decimal

# What the taxpayer's PIT return two years back said, which is what stands in for a signature.
AUTHORISING_REVENUE = "480000.00"

SIGNATURE = f"{{{authorisation.NAMESPACE}}}"

# A UPO the test gateway answered with on 2026-12-20 for a PIT-28(28) of the sample taxpayer.
TEST_UPO = (pathlib.Path(__file__).parent / "documents" / "edeklaracje_test_upo.xml").read_text()

# And one it answered with on 2026-12-01 for a VAT-UEK(5) of another.
TEST_VAT_UEK_UPO = (pathlib.Path(__file__).parent / "documents" / "edeklaracje_test_vat_uek_upo.xml").read_text()


class SendTestCase(ReturnTestCase):
    """A taxpayer with the year's PIT-28 produced and ready to send, and the fake e-Deklaracje to send it to."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway = self.enterContext(edeklaracje.talking_to())

        self._issued_in(3)
        self._produce()

    def _produce(self) -> None:
        with today_is(AFTER_IT):
            self.client.post(
                reverse("tax_return_create", kwargs={"pk": self.seller.pk, "year": FORM_YEAR}),
                {"pouczenia": "on", "after": ""},
            )
        self.tax_return = TaxReturn.objects.get()

    def _send(self, revenue: str = AUTHORISING_REVENUE):  # noqa: ANN202
        with today_is(AFTER_IT):
            return self.client.post(reverse("tax_return_send", kwargs={"pk": self.tax_return.pk}), {"revenue": revenue})

    def _ask(self):  # noqa: ANN202
        with today_is(AFTER_IT):
            return self.client.post(reverse("tax_return_status", kwargs={"pk": self.tax_return.pk}))

    def _reload(self) -> TaxReturn:
        self.tax_return.refresh_from_db()

        return self.tax_return

    def _page(self) -> str:
        with today_is(AFTER_IT):
            return self.client.get(
                reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})
            ).content.decode()

    def _another(self, **fields: object) -> TaxReturn:
        """A copy of the year's return, as a correction or a second draft would be stored."""
        return TaxReturn.objects.create(
            seller=self.seller,
            year=FORM_YEAR,
            xml=bytes(self.tax_return.xml),
            xml_sha256=self.tax_return.xml_sha256,
            produced_at=self.tax_return.produced_at,
            **fields,
        )


class DocumentTests(SendTestCase):
    def test_the_return_sent_is_the_one_produced_with_the_authorisation_last(self) -> None:
        """Canonical form after the declaration, the authorisation appended as the last element of
        Deklaracja, as spec 4.2.1 places it."""
        self._send()

        sent = self.gateway.sent()
        assert sent.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n')
        root = etree.fromstring(sent)
        assert root[-1].tag == f"{SIGNATURE}DaneAutoryzujace"
        stored = etree.fromstring(bytes(self.tax_return.xml))
        stored.append(authorisation.element(self.seller, D(AUTHORISING_REVENUE)))
        assert sent == sending.DECLARATION + etree.tostring(stored, method="c14n")

    def test_the_authorisation_names_the_taxpayer_and_the_figure_typed_in(self) -> None:
        self._send("480 000,5")

        signature = etree.fromstring(self.gateway.sent())[-1]
        assert signature.findtext(f"{SIGNATURE}NIP") == self.seller.nip
        assert signature.findtext(f"{SIGNATURE}ImiePierwsze") == self.seller.first_name
        assert signature.findtext(f"{SIGNATURE}Nazwisko") == self.seller.last_name
        assert signature.findtext(f"{SIGNATURE}DataUrodzenia") == self.seller.date_of_birth.isoformat()  # ty: ignore[missing-union-attribute]
        assert signature.findtext(f"{SIGNATURE}Kwota") == "480000.50"

    def test_the_fake_keeps_the_return_without_the_authorisation(self) -> None:
        """What it kept is the stored return, which is what the gateway validates."""
        self._send()

        kept = self.gateway.kept()
        assert kept is not None
        assert kept == etree.tostring(etree.fromstring(bytes(self.tax_return.xml)), method="c14n")

    def test_the_figure_is_kept_nowhere(self) -> None:
        """Not on the return, and not in the fake's database, which leaves with the instance's data:
        not even as a plain digest of the document sent, which trying the amounts would match."""
        self._send("123456.78")
        self._ask()

        stored = self._reload()
        assert b"123456.78" not in bytes(stored.xml)
        assert "123456.78" not in stored.upo
        kept = self.gateway.path.read_bytes()
        assert b"123456.78" not in kept
        plain = hashlib.sha256(etree.tostring(etree.fromstring(self.gateway.sent()), method="c14n")).hexdigest()
        assert plain.encode() not in kept
        assert plain[:32].upper().encode() not in kept

    def test_the_envelope_is_soap_1_1_to_the_wsdl_address(self) -> None:
        self._send()

        request = self.gateway.last("sendUnsignDocument")
        assert str(request.url) == settings.EDEKLARACJE_URL
        assert str(request.url).endswith("/uslugi/dokumenty/")
        assert request.headers["Content-Type"] == "text/xml; charset=utf-8"
        assert request.headers["SOAPAction"] == '"urn:sendUnsignDocument"'
        body = etree.fromstring(request.content).find(
            f"{{{sending.SOAP}}}Body/{{{sending.NAMESPACE}}}sendUnsignDocument"
        )
        assert body is not None
        assert [etree.QName(field).localname for field in body] == ["document", "language", "signatureType"]
        assert body.findtext(f"{{{sending.NAMESPACE}}}signatureType") == "PIT"

    def test_the_upo_is_asked_for_by_the_reference(self) -> None:
        self._send()
        self._ask()

        request = self.gateway.last("requestUPO")
        assert request.headers["SOAPAction"] == '"urn:requestUPO"'
        assert etree.fromstring(request.content).findtext(f".//{{{sending.NAMESPACE}}}refId") == (
            self._reload().reference_number
        )


class AcceptedTests(SendTestCase):
    def test_a_send_leaves_the_return_in_flight_with_its_reference(self) -> None:
        response = self._send()

        assert response.status_code == 200
        assert response.json()["in_flight"]
        stored = self._reload()
        assert stored.is_in_flight
        assert stored.reference_number == self.gateway.returns()[0].reference

    def test_asking_files_it_on_the_day_the_upo_says_it_arrived(self) -> None:
        """DataWplyniecia, not the day it was sent: the test gateway's UPO says 20 December 2026,
        and the return was sent on another day."""
        self._send()

        with edeklaracje.answering(
            "upo", 200, "Przetwarzanie dokumentu zakończone poprawnie, pobierz UPO", upo=TEST_UPO
        ):
            response = self._ask()

        assert response.status_code == 200
        assert not response.json()["in_flight"]
        stored = self._reload()
        assert stored.is_filed
        assert stored.is_accepted
        assert stored.filed_on == datetime.date(2026, 12, 20)
        assert stored.filed_on != stored.sent_at.astimezone(POLAND_TZ).date()  # ty: ignore[missing-union-attribute]
        assert stored.upo == TEST_UPO

    def test_the_fakes_upo_dates_it_the_day_it_arrived(self) -> None:
        self._send()

        self._ask()

        stored = self._reload()
        assert stored.filed_on == AFTER_IT
        assert sending.received_on(stored.upo) == AFTER_IT
        assert "not a UPO" in stored.upo

    def test_the_tab_shows_it_filed_with_its_upo(self) -> None:
        self._send()
        self._ask()

        page = self._page()

        assert "Filed " in page
        assert "Show UPO" in page
        assert 'id="send-form"' not in page


class UpoTests(SendTestCase):
    def test_the_test_gateways_upo_is_read_for_its_day(self) -> None:
        """The signed XAdES envelope with Potwierdzenie in its ds:Object, as the test gateway sent it."""
        assert sending.received_on(TEST_UPO) == datetime.date(2026, 12, 20)

    def test_a_time_with_no_offset_is_polish(self) -> None:
        upo = "<Potwierdzenie><DataWplyniecia>2027-04-30T23:59:59</DataWplyniecia></Potwierdzenie>"

        assert sending.received_on(upo) == datetime.date(2027, 4, 30)

    def test_a_time_in_utc_is_read_in_polish_time(self) -> None:
        upo = "<Potwierdzenie><DataWplyniecia>2027-04-30T22:30:00Z</DataWplyniecia></Potwierdzenie>"

        assert sending.received_on(upo) == datetime.date(2027, 5, 1)

    def test_a_upo_with_no_day_files_on_the_day_it_was_sent(self) -> None:
        self._send()
        sent_on = self._reload().sent_at.astimezone(POLAND_TZ).date()  # ty: ignore[missing-union-attribute]
        reference = self._reload().reference_number
        upo = (
            f"<Potwierdzenie><NumerReferencyjny>{reference}</NumerReferencyjny><Przyjeto>true</Przyjeto>"
            "</Potwierdzenie>"
        )

        with (
            edeklaracje.answering("upo", 200, "Przetwarzanie dokumentu zakończone poprawnie", upo=upo),
            self.assertLogs("wad.edeklaracje.sending", "WARNING"),
        ):
            self._ask()

        assert self._reload().is_filed
        assert self._reload().filed_on == sent_on

    def test_a_200_with_no_upo_saying_it_was_accepted_settles_nothing(self) -> None:
        """Spec 3.3 and 3.5: the UPO comes with 200, and its Przyjeto says whether the return was
        accepted. Without one that says so, and names the reference it was filed under, nothing
        here can say it was filed."""
        self._send()

        reference = self._reload().reference_number
        for upo in (
            "",
            "not xml",
            f"<Potwierdzenie><NumerReferencyjny>{reference}</NumerReferencyjny><Przyjeto>false</Przyjeto></Potwierdzenie>",
            # Accepted, but naming no reference: the receipt may be another send's.
            "<Potwierdzenie><Przyjeto>true</Przyjeto></Potwierdzenie>",
        ):
            with (
                edeklaracje.answering("upo", 200, "Przetwarzanie dokumentu zakończone poprawnie", upo=upo),
                self.assertLogs("wad.edeklaracje.sending", "WARNING"),
            ):
                response = self._ask()

            assert response.status_code == 502
            assert response.json()["error"] == sending.NOT_ACCEPTED
            assert self._reload().is_in_flight


class RefusedTests(SendTestCase):
    def test_the_authorising_data_refused_are_said_in_the_gateways_words_and_it_can_go_again(self) -> None:
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()

        self._ask()

        stored = self._reload()
        assert stored.state == TaxReturn.State.REJECTED
        assert stored.error == f"Błąd w danych autoryzujących (code 414). {sending.WRONG_AUTHORISING_HINT}"
        assert stored.is_sendable
        assert "Rejected: Błąd w danych autoryzujących (code 414)" in self._page()
        assert self._send().status_code == 200

    def test_a_return_kept_processing_waits_and_is_then_settled(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        assert self._ask().json()["in_flight"]
        assert "Sent. Waiting for the UPO." in self._page()

        reference = self._reload().reference_number
        assert self.gateway.settle(reference, accepted=True)
        self._ask()

        assert self._reload().is_filed

    def test_a_return_kept_processing_can_have_its_authorising_data_refused(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        self._ask()

        self.gateway.settle(self._reload().reference_number, accepted=False)
        self._ask()

        assert self._reload().error.endswith(f"(code 414). {sending.WRONG_AUTHORISING_HINT}")

    def test_a_return_not_valid_against_its_schema_is_refused_with_401(self) -> None:
        """The fake checks what it keeps against the stored schema, as the gateway does."""
        broken = bytes(self.tax_return.xml).replace(b"<tns:Pouczenia>1</tns:Pouczenia>", b"")
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(xml=broken)
        self._send()

        self._ask()

        assert self._reload().error.startswith("Dokument niezgodny ze schematem xsd")
        assert self._reload().error.endswith("(code 401)")

    def test_an_authorisation_naming_someone_else_is_refused_with_412(self) -> None:
        self._send()
        document = etree.fromstring(self.gateway.sent())
        surname = document[-1].find(f"{SIGNATURE}Nazwisko")
        assert surname is not None
        surname.text = "Kowalski"
        encoded = base64.b64encode(etree.tostring(document)).decode()

        self.gateway.send({"document": encoded})

        assert self.gateway.returns()[0].code == fake.SOMEONE_ELSE

    def test_a_return_with_no_authorisation_last_is_refused_with_409(self) -> None:
        encoded = base64.b64encode(bytes(self.tax_return.xml)).decode()

        self.gateway.send({"document": encoded})

        assert self.gateway.returns()[0].code == fake.WRONG_ELEMENTS

    def test_the_fake_refuses_a_second_first_return_with_411(self) -> None:
        """A first return for a NIP and year it accepted one for, other than that one."""
        self._send()
        self._ask()
        document = etree.fromstring(self.gateway.sent())
        balance = document.find("{*}PozycjeSzczegolowe/{*}P_237")
        assert balance is not None
        balance.text = "1"

        self.gateway.send({"document": base64.b64encode(etree.tostring(document)).decode()})

        assert self.gateway.returns()[0].code == fake.ALREADY_FILED

    def test_a_second_first_return_says_one_is_filed_and_is_not_offered_again(self) -> None:
        """411: a first return for the year is filed, this one or another (FAQ question 5), and
        sending it again can only be refused again."""
        self._send()

        with edeklaracje.answering("upo", 411, fake.DESCRIPTIONS[fake.ALREADY_FILED]):
            self._ask()

        assert self._reload().error == (
            f"{fake.DESCRIPTIONS[fake.ALREADY_FILED]} (code 411). {sending.filed_already(self.tax_return)}"
        )
        page = self._page()
        assert 'id="send-form"' not in page
        assert "Filed elsewhere</summary>" in page

    def test_an_identical_return_is_answered_with_the_originals_upo_and_reference(self) -> None:
        """The duplicate the gateway recognises, which makes sending again after a lost answer safe.
        The original's reference is the one kept (FAQ question 44)."""
        self._send()
        self._ask()
        original = self._reload()
        upo, reference = original.upo, original.reference_number
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(
            state=TaxReturn.State.PRODUCED, upo="", filed_on=None, reference_number=""
        )

        self._send()
        assert self._reload().reference_number != reference
        self._ask()

        stored = self._reload()
        assert stored.is_filed
        assert stored.upo == upo
        assert stored.reference_number == reference

    def test_the_same_return_with_another_kwota_is_not_a_duplicate(self) -> None:
        """The gateway compares the whole document sent, its authorisation included."""
        self._send()
        self._ask()
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(
            state=TaxReturn.State.PRODUCED, upo="", filed_on=None, reference_number=""
        )

        self._send("480000.01")
        self._ask()

        assert self._reload().error.startswith(f"{fake.DESCRIPTIONS[fake.ALREADY_FILED]} (code 411)")

    def _refused_after_a_lost_answer(self, refused_with: int) -> TaxReturn:
        """A send whose answer was lost, sent again and refused with `refused_with`."""
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(state=TaxReturn.State.PRODUCED, error="")
        with edeklaracje.unreachable("send", httpx.ReadTimeout), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
        assert self._reload().may_have_arrived
        self._send()

        with edeklaracje.answering("upo", refused_with, fake.DESCRIPTIONS[refused_with]):
            self._ask()

        assert self._reload().state == TaxReturn.State.REJECTED

        return self._reload()

    def test_a_refusal_of_a_return_that_may_have_arrived_clears_the_mark(self) -> None:
        """An accepted identical return would have been answered with its UPO. A 411 says a return
        for the year is filed, and the reader is told to look it up before deleting this one."""
        for refused_with in (fake.NOT_VALID, fake.ALREADY_FILED):
            assert not self._refused_after_a_lost_answer(refused_with).may_have_arrived

    def test_a_refusal_of_the_authorisation_keeps_the_mark(self) -> None:
        """The kwota is typed again on every send: sent again with another one, the return is not
        the identical document, and its refusal says nothing of whether the original arrived."""
        for refused_with in (fake.SOMEONE_ELSE, fake.AUTHORISATION_REFUSED):
            stored = self._refused_after_a_lost_answer(refused_with)

            assert stored.may_have_arrived
            assert stored.is_sendable

    def test_a_return_refused_with_411_is_not_sent_again(self) -> None:
        """Whatever the words around its code: the gateway can only refuse it again."""
        self._send()
        with edeklaracje.answering("upo", 411, fake.DESCRIPTIONS[fake.ALREADY_FILED]):
            self._ask()
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(error="Code 411")
        sent = len(self.gateway.requests)

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == sending.filed_already(self.tax_return)
        assert len(self.gateway.requests) == sent
        assert 'id="send-form"' not in self._page()


class BrokenConversationTests(SendTestCase):
    def test_a_send_refused_with_no_reference_is_put_back_in_the_gateways_words(self) -> None:
        with edeklaracje.answering("send", 101, "Proszę o ponowne przesłanie dokumentu"):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == "Proszę o ponowne przesłanie dokumentu (code 101)"
        stored = self._reload()
        assert stored.state == TaxReturn.State.PRODUCED
        assert stored.sent_at is None
        assert not stored.may_have_arrived

    def test_a_send_answered_with_no_reference_otherwise_may_have_arrived(self) -> None:
        """Only 100 and 101 say the gateway did not take the return; any other answer came after
        it went whole in the request."""
        with (
            edeklaracje.answering("send", 301, "Dokument w trakcie przetwarzania"),
            self.assertLogs("wad.edeklaracje.sending", "WARNING"),
        ):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == TaxReturn.LAPSED
        stored = self._reload()
        assert stored.is_sendable
        assert stored.may_have_arrived

    def test_a_connection_lost_while_sending_puts_it_back_as_one_that_may_have_arrived(self) -> None:
        """The return went whole in the request, so the Ministry may hold it: it is sent again to
        get the UPO, the gateway answering a duplicate with the original's."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING") as logs:
            response = self._send()

        assert response.json()["error"] == sending.LOST
        stored = self._reload()
        assert stored.is_sendable
        assert stored.error == sending.LOST
        assert stored.may_have_arrived
        assert "RemoteProtocolError" in logs.output[0]
        assert "disconnected" not in logs.output[0]

    def test_a_return_that_may_have_arrived_is_deleted_only_once_confirmed_not_filed(self) -> None:
        """Its bytes may be the return the Ministry holds for the year."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
        delete = reverse("tax_return_delete", kwargs={"pk": self.tax_return.pk})
        tab = reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})

        response = self.client.post(delete)

        assert refused(response, to=tab, field="confirmed") == views.MAY_HAVE_ARRIVED
        assert TaxReturn.objects.filter(pk=self.tax_return.pk).exists()
        page = self._page()
        assert 'data-opens="delete-dialog"' in page
        assert 'aria-describedby="confirmed-error"' in page

        response = self.client.post(delete, {"confirmed": "on", "sends": "1"})

        self.assertRedirects(response, tab)
        assert not TaxReturn.objects.exists()

    def test_a_box_ticked_before_a_later_send_lost_its_answer_deletes_nothing(self) -> None:
        """The page was opened after the first send, and e-Urząd Skarbowy checked before the second."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
            page = self._page()
            self._send()

        assert '<input type="hidden" name="sends" value="1">' in page
        response = self.client.post(
            reverse("tax_return_delete", kwargs={"pk": self.tax_return.pk}), {"confirmed": "on", "sends": "1"}
        )

        tab = reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})
        assert refused(response, to=tab, field="confirmed") == views.SENT_AGAIN
        assert TaxReturn.objects.filter(pk=self.tax_return.pk).exists()
        assert '<input type="hidden" name="sends" value="2">' in self._page()

    def test_a_return_sent_again_is_not_deleted_once_confirmed(self) -> None:
        """The box ticked on a page opened before the return went again says nothing of that send."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
        self._send()

        response = self.client.post(
            reverse("tax_return_delete", kwargs={"pk": self.tax_return.pk}), {"confirmed": "on", "sends": "1"}
        )

        tab = reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})
        assert refused(response, to=tab) == "Not deleted: the Ministry is still processing this return."
        assert TaxReturn.objects.filter(pk=self.tax_return.pk).exists()

    def test_only_a_return_that_may_have_arrived_asks_for_confirmation_to_be_deleted(self) -> None:
        assert 'data-opens="delete-dialog"' in self._page()
        assert 'name="confirmed"' not in self._page()

    def test_a_return_that_may_have_arrived_goes_again_as_it_is_even_once_the_year_moved(self) -> None:
        """To get the UPO of what may be filed; what it stated is put right by a correction."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR, 4, 20),
            amount=D(1),
        )

        self._send()
        self._ask()

        assert self._reload().is_filed

    def test_a_gateway_not_reached_says_to_try_later(self) -> None:
        for error in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            with edeklaracje.unreachable("send", error), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
                response = self._send()

            assert response.json()["error"] == sending.UNREACHABLE
            assert self._reload().is_sendable
            assert not self._reload().may_have_arrived

    def test_a_soap_fault_on_sending_settles_nothing_and_names_only_its_code(self) -> None:
        with edeklaracje.faulting("send"), self.assertLogs("wad.edeklaracje.sending", "WARNING") as logs:
            response = self._send()

        assert response.json()["error"] == TaxReturn.LAPSED
        assert self._reload().is_sendable
        assert self._reload().may_have_arrived
        assert "SOAP fault soapenv:Server" in logs.output[0]
        assert "Awaria" not in logs.output[0]

    def test_an_unknown_reference_stays_in_flight(self) -> None:
        """300 is filed under processing: a refusal would invite a second filing."""
        self._send()

        with edeklaracje.answering("upo", 300, "Brak dokumentu"):
            response = self._ask()

        assert response.json()["in_flight"]
        assert self._reload().is_in_flight

    def test_a_request_to_ask_again_is_asked_again(self) -> None:
        """102 asks for the UPO to be requested again, so the tab goes on asking."""
        self._send()

        with edeklaracje.answering("upo", 102, "Proszę o ponowne przesłanie żądania UPO"):
            response = self._ask()

        assert response.status_code == 200
        assert response.json()["in_flight"]
        assert self._reload().is_in_flight

    def test_a_soap_fault_on_asking_settles_nothing(self) -> None:
        """The Ministry answered, so it is not said to be unreachable."""
        self._send()

        with edeklaracje.faulting("upo"), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            response = self._ask()

        assert response.json()["error"] == sending.UNREADABLE
        assert self._reload().is_in_flight

    def test_a_return_not_in_flight_is_not_asked_about(self) -> None:
        self._send()
        self._ask()
        asked = len(self.gateway.requests)

        response = self._ask()

        assert response.status_code == 200
        assert not response.json()["in_flight"]
        assert len(self.gateway.requests) == asked

    def test_asking_after_a_claim_lapsed_puts_it_back(self) -> None:
        """A tab left waiting on a send whose worker died stops waiting once the claim lapses."""
        with today_is(AFTER_IT):
            submission.claim_for_sending(self.tax_return)
            TaxReturn.objects.update(sent_at=now_in_poland() - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1))

        response = self._ask()

        assert not response.json()["in_flight"]
        assert response.json()["error"] == TaxReturn.LAPSED
        assert self._reload().may_have_arrived
        assert not self.gateway.requests

    def test_a_claim_that_lapsed_goes_again_even_once_the_year_moved(self) -> None:
        """The return may be with the Ministry, so it goes again as it is, for its UPO."""
        with today_is(AFTER_IT):
            submission.claim_for_sending(self.tax_return)
            TaxReturn.objects.update(sent_at=now_in_poland() - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1))
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR, 4, 20),
            amount=D(1),
        )

        assert self._send().json()["in_flight"]

        self._ask()
        assert self._reload().is_accepted

    def test_a_return_not_yet_given_a_reference_is_waited_on(self) -> None:
        """A tab opened while the send waits for its reference goes on asking: nothing is wrong yet."""
        with today_is(AFTER_IT):
            submission.claim_for_sending(self.tax_return)

        response = self._ask()

        assert response.status_code == 200
        assert response.json()["in_flight"]
        assert not self.gateway.requests

    def test_a_claim_that_lapsed_before_the_gateway_answered_is_left_unsent(self) -> None:
        """The gateway answers after the claim was released (`CLAIM_LAPSES`): the answer is not
        recorded onto a claim no longer this send's, and the return is unsent, saying so."""
        send = fake.Edeklaracje.send

        def answered_late(
            gateway: fake.Edeklaracje, fields: dict[str, str], owner: int | None = None
        ) -> httpx.Response:
            # On the clock that expires it, the business clock the send runs on.
            lapsed_at = (
                now_in_poland().astimezone(datetime.UTC) - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1)
            )
            TaxReturn.objects.update(sent_at=lapsed_at)
            submission.release_lapsed_claims(TaxReturn, self.seller.pk, year=FORM_YEAR)
            return send(gateway, fields, owner)

        with (
            mock.patch.object(fake.Edeklaracje, "send", answered_late),
            self.assertLogs("wad.edeklaracje.sending", "WARNING"),
        ):
            response = self._send()

        assert response.status_code == 502
        assert response.json()["error"] == sending.LATE
        stored = self._reload()
        assert stored.state == TaxReturn.State.PRODUCED
        assert not stored.reference_number
        assert stored.error == submission.lapsed(TaxReturn)
        assert stored.may_have_arrived


class RefusedBeforeSendingTests(SendTestCase):
    def test_a_figure_that_is_not_an_amount_is_the_fields(self) -> None:
        """Answered as a form's field refused is, so the browser logs no failed request."""
        response = self._send("")

        assert response.status_code == 200
        assert response.json()["errors"] == {"revenue": views.AUTHORISING_REFUSED}
        assert not response.json()["in_flight"]
        assert not self.gateway.requests

    def test_a_seller_changed_since_the_return_was_produced_is_refused(self) -> None:
        """The gateway would refuse an authorisation naming someone the return does not (412)."""
        Seller.objects.filter(pk=self.seller.pk).update(last_name="Nowak")

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == sending.CHANGED
        assert not self.gateway.requests

    def test_a_hidden_character_in_the_name_holds_up_no_return(self) -> None:
        """XML has no form for one. The return and its authorisation name the seller alike without it."""
        self.tax_return.delete()
        Seller.objects.filter(pk=self.seller.pk).update(last_name="Sar\x02niecki", residence_street="Pol\x0bna")
        self._produce()

        assert self._send().json()["in_flight"]

        sent = etree.fromstring(self.gateway.sent())
        assert authorisation.person(sent[-1]) == authorisation.taxpayer(sent)
        assert sent[-1].findtext(f"{SIGNATURE}Nazwisko") == "Sarniecki"
        assert sent.findtext(".//{*}Ulica") == "Polna"

    def test_a_return_the_year_has_moved_on_from_is_refused(self) -> None:
        """Produced before a payment was recorded, it would state that ryczałt as still to pay."""
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR, 4, 20),
            amount=D(1),
        )

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == views.OUTDATED_RETURN
        assert not self.gateway.requests

    def test_a_return_whose_months_moved_is_refused_though_the_year_adds_up_the_same(self) -> None:
        """Revenue moved from March to April changes part Q and none of the year's totals."""
        Invoice.objects.update(period_end=datetime.date(FORM_YEAR, 4, 30))

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == views.OUTDATED_RETURN
        assert not self.gateway.requests

    def test_a_return_with_an_invoice_issued_since_without_a_pln_figure_is_refused(self) -> None:
        """Revenue the year is short, which the year's figures leave out until NBP's rate is in."""
        later = self._issued_in(5)
        Invoice.objects.filter(pk=later.pk).update(revenue_pln=None)

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == views.OUTDATED_RETURN
        assert not self.gateway.requests

    def test_a_return_that_is_not_the_years_newest_is_not_sent(self) -> None:
        self._another(created_at=self.tax_return.created_at + datetime.timedelta(hours=1))

        response = self._send()

        assert response.status_code == 409
        assert "has changed since you opened this page" in response.json()["error"]
        assert not self.gateway.requests

    def test_a_figure_with_a_minus_sign_is_refused_even_at_zero(self) -> None:
        """SIG-2008's Kwota is not below nothing, and "-0" would be sent as -0.00."""
        for figure in ("-1", "-0", "-0.00"):
            response = self._send(figure)

            assert response.json()["errors"] == {"revenue": views.AUTHORISING_REFUSED}
        assert not self.gateway.requests

    def test_a_figure_finer_than_a_grosz_is_refused_rather_than_rounded(self) -> None:
        """Rounded, it would authorise with another figure than the one typed."""
        response = self._send("1234.567")

        assert response.json()["errors"] == {"revenue": views.AUTHORISING_REFUSED}
        assert not self.gateway.requests

    def test_a_return_recorded_by_hand_has_nothing_to_send(self) -> None:
        TaxReturn.objects.filter(pk=self.tax_return.pk).delete()
        self.tax_return = TaxReturn.objects.create(
            seller=self.seller, year=FORM_YEAR, state=TaxReturn.State.FILED, filed_on=AFTER_IT
        )

        response = self._send()

        assert response.status_code == 409
        assert not self.gateway.requests

    def test_asking_and_sending_are_posts(self) -> None:
        assert self.client.get(reverse("tax_return_status", kwargs={"pk": self.tax_return.pk})).status_code == 405
        assert self.client.get(reverse("tax_return_send", kwargs={"pk": self.tax_return.pk})).status_code == 405

    def test_another_accounts_return_is_not_found(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._send().status_code == 404
        assert self._ask().status_code == 404


class PageTests(SendTestCase):
    def test_a_return_not_sent_asks_for_the_figure_and_names_the_year_it_comes_from(self) -> None:
        page = self._page()

        assert 'id="send-form"' in page
        assert f"Przychód in your PIT return for {AFTER_IT.year - 2}" in page
        assert reverse("tax_return_status", kwargs={"pk": self.tax_return.pk}) in page
        assert "Filed elsewhere</summary>" in page
        assert "data-in-flight" not in page

    def test_a_return_the_year_has_moved_on_from_says_so_in_place_of_sending(self) -> None:
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR, 4, 20),
            amount=D(1),
        )

        page = self._page()

        assert views.OUTDATED_RETURN.replace("'", "&#x27;") in page
        assert 'id="send-form"' not in page

    def test_a_return_in_flight_waits_rather_than_offering_another_send(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        page = self._page()

        assert "Sent. Waiting for the UPO." in page
        assert "data-in-flight" in page
        assert 'id="send-form"' not in page
        assert "Filed elsewhere</summary>" not in page

    def test_a_return_filed_from_here_is_corrected_rather_than_filed_elsewhere(self) -> None:
        """Once the gateway accepts it, the tab offers a correction to produce and no form recording a
        filing made elsewhere, as the JPK_EWP tab does."""
        self._send()
        self._ask()

        page = self._page()

        assert self._reload().is_accepted
        assert 'data-opens="correction-dialog"' in page
        assert "Filed elsewhere</summary>" not in page

    def test_before_15_february_it_says_when_it_counts_as_filed(self) -> None:
        with today_is(datetime.date(FORM_YEAR + 1, 1, 20)):
            page = self.client.get(
                reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})
            ).content.decode()

        assert "it counts as filed on 15 February" in page
        assert "it counts as filed on 15 February" not in self._page()


class FakePageTests(SendTestCase):
    def test_the_fakes_page_lists_the_accounts_returns_and_settles_one(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        reference = self._reload().reference_number

        with override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.gateway.path):
            page = self.client.get(reverse("fakes")).content.decode()
            settled = self.client.post(
                reverse("fake_edeklaracje_settle", kwargs={"reference": reference}), {"outcome": "accept"}
            )
            xml = self.client.get(reverse("fake_edeklaracje_xml", kwargs={"reference": reference}))

        assert f"PIT-28 {FORM_YEAR}" in page
        assert reference in page
        assert settled.status_code == 302
        assert self.gateway.returns()[0].status == "accepted"
        assert xml.content == self.gateway.kept()

    def test_the_next_answer_is_chosen_for_everyone(self) -> None:
        with override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.gateway.path):
            self.client.post(reverse("fake_edeklaracje_next"), {"outcome": "refuse"})

        assert self.gateway.next() == Outcome.REFUSE

    def test_another_accounts_return_is_not_shown_or_settled(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        reference = self._reload().reference_number
        self.client.force_login(User.objects.create_user(username="stranger"))

        with override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.gateway.path):
            page = self.client.get(reverse("fakes")).content.decode()
            settled = self.client.post(
                reverse("fake_edeklaracje_settle", kwargs={"reference": reference}), {"outcome": "accept"}
            )
            xml = self.client.get(reverse("fake_edeklaracje_xml", kwargs={"reference": reference}))

        assert reference not in page
        assert settled.status_code == 404
        assert xml.status_code == 404

    def test_the_demo_serves_no_fakes_page(self) -> None:
        with override_settings(DEMO=True, FAKE_SUBMISSIONS=True):
            assert self.client.get(reverse("fakes")).status_code == 404


class AccountDeletionTests(SendTestCase):
    def test_a_return_in_flight_keeps_the_account(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        with pytest.raises(accounts.InFlightError, match=f"the Ministry is still processing PIT-28 for {FORM_YEAR}"):
            accounts.delete_account(self.user)

    def test_a_return_that_may_have_arrived_keeps_the_account(self) -> None:
        """As it keeps its seller: its bytes may be the return filed for the year."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()

        with pytest.raises(accounts.InFlightError, match=f"PIT-28 for {FORM_YEAR} may have reached the Ministry"):
            accounts.delete_account(self.user)

        assert TaxReturn.objects.filter(pk=self.tax_return.pk).exists()

    def test_on_the_demo_a_send_long_dead_does_not(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        TaxReturn.objects.update(sent_at=timezone.now() - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1))

        with override_settings(DEMO=True, FAKE_SUBMISSIONS=False):
            accounts.delete_account(self.user)

        assert not TaxReturn.objects.exists()

    def test_the_fakes_returns_go_with_the_account(self) -> None:
        self._send()
        self._ask()

        with override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.gateway.path):
            accounts.delete_account(self.user)

        assert self.gateway.returns() == []


def test_the_fake_answers_an_unknown_reference_with_300(tmp_path: pathlib.Path) -> None:
    gateway = fake.Edeklaracje(tmp_path / "fakes.sqlite3")
    with httpx.Client(transport=gateway.transport()) as client:
        response = client.post(
            settings.EDEKLARACJE_URL,
            content=sending._envelope("requestUPO", {"refId": "nothing"}),
        )

    assert sending._answer(response, "requestUPO").status == fake.UNKNOWN


class ListFilingsTests(SendTestCase):
    def test_each_return_is_stated_with_its_purpose_state_and_reference(self) -> None:
        """What the AI reads: the return sent and refused, with the gateway's words, and a hand
        record beside it, which states no purpose."""
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()
        self._ask()
        recorded = TaxReturn.objects.create(
            seller=self.seller, year=FORM_YEAR - 1, state=TaxReturn.State.FILED, filed_on=AFTER_IT
        )

        stated = tools.list_filings(self.user, {"seller_id": str(self.seller.id)})["tax_returns"]

        sent = next(each for each in stated if each["id"] == self.tax_return.pk)
        assert sent["purpose"] == "first"
        assert sent["state"] == TaxReturn.State.REJECTED
        assert sent["reference_number"] == self._reload().reference_number
        assert sent["error"].startswith("Błąd w danych autoryzujących (code 414)")
        by_hand = next(each for each in stated if each["id"] == recorded.pk)
        assert by_hand["purpose"] is None
        described = next(tool for tool in tools.catalogue() if tool.name == "list_filings").description
        assert "purpose" in described


class LongWaitTests(SendTestCase):
    """A return the gateway has held for a day: its reference may be lost for good ("Brak dokumentu"),
    so the reader settles it by hand from what e-Urząd Skarbowy shows."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

    def _held(self, *, for_: datetime.timedelta) -> None:
        """Sent `for_` before noon on AFTER_IT, the moment the tab is read at."""
        TaxReturn.objects.update(sent_at=datetime.datetime.combine(AFTER_IT, NOON, tzinfo=POLAND_TZ) - for_)

    def _record(self, filed_on: str, upo: str = "", *, reference: str | None = None):  # noqa: ANN202
        """Post the long-wait form's Record filing as the tab draws it, naming the send by its reference."""
        return self._post(
            {
                "reference": self._reload().reference_number if reference is None else reference,
                "filed_on": filed_on,
                "upo": upo,
            }
        )

    def _mark_not_sent(self, *, reference: str | None = None):  # noqa: ANN202
        """Post the long-wait form's Mark as not sent, which carries no date."""
        return self._post(
            {"reference": self._reload().reference_number if reference is None else reference, "unrecord": "1"}
        )

    def _post(self, fields: dict[str, str]):  # noqa: ANN202
        with today_is(AFTER_IT):
            return self.client.post(
                reverse("tax_return_record", kwargs={"pk": self.seller.pk, "year": FORM_YEAR}),
                {"tax_return": str(self.tax_return.pk), "after": str(self.tax_return.pk), **fields},
            )

    def test_a_return_held_less_than_a_day_cannot_be_settled_by_hand(self) -> None:
        self._held(for_=datetime.timedelta(hours=23))

        self._record(AFTER_IT.isoformat(), "<Potwierdzenie/>")

        assert self._reload().is_in_flight
        assert "Record what e-Urząd Skarbowy shows" not in self._page()

    def test_a_return_held_a_day_shows_its_reference_and_is_recorded_as_filed(self) -> None:
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))
        reference = self._reload().reference_number

        page = self._page()
        self._record(AFTER_IT.isoformat(), "<Potwierdzenie/>")

        assert reference in page
        assert "Record what e-Urząd Skarbowy shows" in page
        stored = self._reload()
        assert stored.is_filed
        assert not stored.is_accepted
        assert stored.upo == "<Potwierdzenie/>"
        assert not stored.reference_number

    def test_a_stale_form_does_not_undo_what_another_tab_recorded(self) -> None:
        """Recorded as filed in one tab; Mark as not sent from another, drawn for the same send."""
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))
        drawn_for = self._reload().reference_number
        self._record(AFTER_IT.isoformat(), "<Potwierdzenie/>")

        response = self._mark_not_sent(reference=drawn_for)

        assert "has changed since you opened this page" in refused(response, to=self._tab())
        assert self._reload().is_filed
        assert self._reload().upo == "<Potwierdzenie/>"

    def test_no_other_form_settles_a_return_held_a_day(self) -> None:
        """Only the long-wait form, which names the send; the Filed elsewhere form names none."""
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))

        self._record(AFTER_IT.isoformat(), "<Potwierdzenie/>", reference="")

        assert self._reload().is_in_flight

    def _tab(self) -> str:
        return reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})

    def test_a_form_drawn_for_an_earlier_send_does_not_settle_a_later_one(self) -> None:
        """Marked as not sent and sent again: the form drawn for the first send names its
        reference, and the second, held as long, keeps its state and its own reference."""
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))
        first = self._reload().reference_number
        self._mark_not_sent()
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))
        second = self._reload().reference_number

        response = self._record(AFTER_IT.isoformat(), "<Potwierdzenie/>", reference=first)

        assert "has changed since you opened this page" in refused(response, to=self._tab())
        stored = self._reload()
        assert stored.is_in_flight
        assert stored.reference_number == second != first

    def test_record_filing_with_its_date_cleared_is_refused_and_keeps_the_send(self) -> None:
        """It posts the reference as Mark as not sent does, and is not taken for it."""
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))
        reference = self._reload().reference_number

        response = self._record("", "<Potwierdzenie/>")

        assert refused(response, to=self._tab(), field="filed_on") == "Enter a valid date."
        stored = self._reload()
        assert stored.is_in_flight
        assert stored.reference_number == reference

    def test_a_return_held_a_day_can_be_marked_as_not_sent_and_sent_again(self) -> None:
        self._held(for_=submission.LONG_WAIT + datetime.timedelta(minutes=1))

        self._mark_not_sent()

        stored = self._reload()
        assert stored.state == TaxReturn.State.PRODUCED
        assert stored.sent_at is None
        assert stored.may_have_arrived
        assert self._send().status_code == 200


class SellerDeletionTests(SendTestCase):
    """A seller that could otherwise be deleted, with no invoice or contract: a PIT-28 of a year
    with no revenue can still be sent for it."""

    def setUp(self) -> None:
        super().setUp()

        self.alone = Seller.objects.create(
            user=self.user, name="Bare Seller", country="PL", nip="5201398911", taxes_enabled=True
        )

    def _in_flight(self, **fields: object) -> TaxReturn:
        return TaxReturn.objects.create(
            seller=self.alone,
            year=FORM_YEAR,
            xml=bytes(self.tax_return.xml),
            produced_at=timezone.now(),
            state=TaxReturn.State.SENDING,
            **fields,
        )

    def _delete(self):  # noqa: ANN202
        return self.client.post(reverse("seller_delete", kwargs={"pk": self.alone.pk}), {"name": self.alone.name})

    def test_a_seller_whose_return_is_with_the_ministry_is_kept(self) -> None:
        """Deleting it would lose the return sent and the reference its UPO is collected by."""
        self._in_flight(reference_number="ref-1", sent_at=timezone.now())

        response = self._delete()

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": self.alone.pk})) == (
            f"Not deleted: the Ministry is still processing PIT-28 for {FORM_YEAR}."
        )
        assert Seller.objects.filter(pk=self.alone.pk).exists()

    def test_a_seller_whose_jpk_v7m_is_with_the_ministry_is_kept(self) -> None:
        VatReturn.objects.create(
            seller=self.alone,
            year=YEAR,
            month=NOVEMBER,
            xml=b"<JPK/>",
            produced_at=timezone.now(),
            state=VatReturn.State.SENDING,
            reference_number="ref-1",
            sent_at=timezone.now(),
            to_pay=0,
            carried_over=0,
            carried_in=0,
        )

        response = self._delete()

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": self.alone.pk})) == (
            f"Not deleted: the Ministry is still processing JPK_V7M for November {YEAR}."
        )
        assert Seller.objects.filter(pk=self.alone.pk).exists()

    def test_a_jpk_ewp_send_that_died_before_the_gateway_answered_does_not_keep_it(self) -> None:
        """Its claim, past its lapse and with no session, holds nothing: nothing was uploaded."""
        Filing.objects.create(
            seller=self.alone,
            year=FORM_YEAR,
            xml=b"<JPK/>",
            produced_at=timezone.now(),
            revenue=D(0),
            entry_count=0,
            state=Filing.State.SENDING,
            sent_at=timezone.now() - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1),
        )

        self._delete()

        assert not Seller.objects.filter(pk=self.alone.pk).exists()

    def test_a_pit_28_send_that_died_before_the_gateway_answered_keeps_it(self) -> None:
        """A PIT-28 is uploaded before its reference comes back, so it may have reached the Ministry.
        The claim is put back to unsent, and the refusal says what to do."""
        self._in_flight(sent_at=timezone.now() - submission.CLAIM_LAPSES - datetime.timedelta(minutes=1))

        response = self._delete()

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": self.alone.pk})) == (
            f"Not deleted: PIT-28 for {FORM_YEAR} may have reached the Ministry. "
            "Send it again from its tab to get the UPO."
        )
        assert Seller.objects.filter(pk=self.alone.pk).exists()
        assert TaxReturn.objects.get(seller=self.alone).is_sendable

    def test_settling_a_return_deleted_meanwhile_says_so_rather_than_failing(self) -> None:
        """A return deleted while its send waited, its claim lapsed: what the send learns has
        nowhere to go."""
        with today_is(AFTER_IT):
            submission.claim_for_sending(self.tax_return)
        TaxReturn.objects.filter(pk=self.tax_return.pk).delete()

        assert not submission.record_reference(self.tax_return, reference_number="ref-1")
        submission.release_claim(self.tax_return, error="lost")
        with pytest.raises(submission.FilingStateError, match=f"PIT-28 for {FORM_YEAR} was deleted"):
            submission.record_acceptance(self.tax_return, upo="<Potwierdzenie/>")


class FakeHistoryTests(SendTestCase):
    def test_a_return_with_two_authorisations_is_refused_and_keeps_no_kwota(self) -> None:
        self._send("987654.32")
        document = etree.fromstring(self.gateway.sent())
        document.insert(0, authorisation.element(self.seller, D("111222.33")))

        self.gateway.send({"document": base64.b64encode(etree.tostring(document)).decode()})

        assert self.gateway.returns()[0].code == fake.WRONG_ELEMENTS
        assert b"111222.33" not in self.gateway.path.read_bytes()
        assert b"987654.32" not in self.gateway.path.read_bytes()

    def test_a_held_return_accepted_after_an_identical_one_gets_the_originals_upo(self) -> None:
        """Settled as it would have been answered had it arrived after the original."""
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        held = self._reload().reference_number
        encoded = base64.b64encode(self.gateway.sent()).decode()
        self.gateway.send({"document": encoded}, self.user.pk)
        original = next(each for each in self.gateway.returns() if each.reference != held)
        assert original.status == "accepted"

        self.gateway.settle(held, accepted=True)
        self._ask()

        stored = self._reload()
        assert stored.is_filed
        assert sending.received_on(stored.upo) is not None
        assert original.reference in stored.upo

    def test_another_account_asking_after_a_reference_is_told_it_does_not_exist(self) -> None:
        """Each account's returns are its own, their status and UPO included."""
        self._send()
        reference = self._reload().reference_number
        stranger = User.objects.create_user(username="stranger")

        answer = etree.fromstring(self.gateway.upo({"refId": reference}, stranger.pk).content)
        status = answer.findtext(f".//{{{fake.NAMESPACE}}}status")

        assert status == str(fake.UNKNOWN)


class VatUeSendTestCase(PageTestCase):
    """A month of services to a German business with its VAT-UE produced and ready to send, and the
    fake e-Deklaracje to send it to. A VAT-UE goes as a PIT-28 goes, so what is tested here is what
    differs: the form, the month, and what the refusals say."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway = self.enterContext(edeklaracje.talking_to())

        self.german = self._contract(*GERMAN)
        self._sale(self.german, NOVEMBER, "4000.00")
        self.document = self._produced()

    def _send(self, document: VatUeReturn | None = None, revenue: str = AUTHORISING_REVENUE):  # noqa: ANN202
        return self.client.post(
            reverse("vat_ue_send", kwargs={"pk": (document or self.document).pk}), {"revenue": revenue}
        )

    def _ask(self, document: VatUeReturn | None = None):  # noqa: ANN202
        return self.client.post(reverse("vat_ue_status", kwargs={"pk": (document or self.document).pk}))

    def _reload(self, document: VatUeReturn | None = None) -> VatUeReturn:
        document = document or self.document
        document.refresh_from_db()

        return document

    def _page(self) -> str:
        return self.client.get(self._url()).content.decode()

    def _filed_then_corrected(self) -> VatUeReturn:
        """The VAT-UE sent and filed, then an Austrian buyer billed for the month, and the VAT-UEK
        that adds it produced."""
        self._send()
        self._ask()
        assert self._reload().is_filed
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        return self._produced()


class VatUeSendTests(VatUeSendTestCase):
    def test_a_vat_ue_goes_with_the_authorisation_last_and_is_filed_on_the_day_it_arrived(self) -> None:
        response = self._send()

        assert response.json()["in_flight"]
        sent = etree.fromstring(self.gateway.sent())
        assert sent[-1].tag == f"{SIGNATURE}DaneAutoryzujace"
        assert sent[-1].findtext(f"{SIGNATURE}Kwota") == AUTHORISING_REVENUE
        assert self.gateway.kept() == etree.tostring(etree.fromstring(bytes(self.document.xml)), method="c14n")

        self._ask()

        stored = self._reload()
        assert stored.is_filed
        assert stored.is_accepted
        assert stored.filed_on == TODAY
        assert "<KodFormularza>VAT-UE</KodFormularza>" in stored.upo
        assert "Filed " in self._page()
        assert 'id="send-form"' not in self._page()

    def test_a_hidden_character_in_the_name_holds_up_no_vat_ue(self) -> None:
        self.document.delete()
        Seller.objects.filter(pk=self.seller.pk).update(first_name="To\x02masz")

        self.document = self._produced()

        assert self._send().json()["in_flight"]
        assert etree.fromstring(self.gateway.sent())[-1].findtext(f"{SIGNATURE}ImiePierwsze") == "Tomasz"

    def test_a_vat_uek_goes_and_is_filed(self) -> None:
        correction = self._filed_then_corrected()

        assert self._send(correction).json()["in_flight"]
        self._ask(correction)

        assert self._reload(correction).is_filed
        assert "<KodFormularza>VAT-UEK</KodFormularza>" in self._reload(correction).upo
        assert [each.name for each in self.gateway.returns()] == [f"VAT-UEK November {YEAR}", f"VAT-UE November {YEAR}"]
        assert vatue.standing(
            vatue.month(self.seller, YEAR, NOVEMBER),
            list(VatUeReturn.objects.all()),
            due_on=vatue.due_on(YEAR, NOVEMBER, set()),
            today=TODAY,
        ).is_settled

    def test_the_page_asks_for_the_przychod_of_two_years_before(self) -> None:
        page = self._page()

        assert f"Przychód in your PIT return for {TODAY.year - 2}" in page
        assert 'id="send-form"' in page
        assert "Filed elsewhere" in page

    def test_a_return_kept_processing_waits_and_is_then_settled(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        assert self._ask().json()["in_flight"]
        page = self._page()
        assert "Sent. Waiting for the UPO." in page
        assert "data-in-flight" in page

        assert self.gateway.settle(self._reload().reference_number, accepted=True)
        self._ask()

        assert self._reload().is_filed

    def test_the_test_gateways_upo_for_a_vat_uek_files_it_on_its_day(self) -> None:
        """Its Potwierdzenie names the form as the fake's does."""
        correction = self._filed_then_corrected()
        self._send(correction)

        with edeklaracje.answering(
            "upo", 200, "Przetwarzanie dokumentu zakończone poprawnie, pobierz UPO", upo=TEST_VAT_UEK_UPO
        ):
            self._ask(correction)

        stored = self._reload(correction)
        assert stored.is_filed
        assert stored.filed_on == datetime.date(2026, 12, 1)
        assert stored.reference_number == "3370b3ef179e657d3e10790afba88361"
        assert f"<NazwaStrukturyLogicznej>{fake._structure('VAT-UEK', YEAR)}</NazwaStrukturyLogicznej>" in (
            TEST_VAT_UEK_UPO
        )

    def test_a_vat_uek_kept_processing_waits_and_is_then_settled(self) -> None:
        correction = self._filed_then_corrected()
        self.gateway.answer_next(Outcome.PROCESS)
        self._send(correction)

        assert self._ask(correction).json()["in_flight"]
        assert self.gateway.settle(self._reload(correction).reference_number, accepted=True)
        self._ask(correction)

        assert self._reload(correction).is_filed

    def test_the_authorising_data_refused_are_said_and_it_can_go_again(self) -> None:
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()

        self._ask()

        stored = self._reload()
        assert stored.state == VatUeReturn.State.REJECTED
        assert stored.error == f"Błąd w danych autoryzujących (code 414). {sending.WRONG_AUTHORISING_HINT}"
        assert "Send again" in self._page()
        assert self._send().status_code == 200

    def test_a_vat_uek_refused_with_414_can_go_again(self) -> None:
        correction = self._filed_then_corrected()
        self.gateway.answer_next(Outcome.REFUSE)
        self._send(correction)

        self._ask(correction)

        assert "(code 414)" in self._reload(correction).error
        assert self._send(correction).status_code == 200

    def test_sent_in_january_the_przychod_is_of_the_year_before_last(self) -> None:
        """The year moved on since the month: the figure is the PIT return's of two years before
        the year the return is sent in, not the month's."""
        january = datetime.date(TODAY.year + 1, 1, 12)

        with today_is(january):
            page = self._page()

        assert f"Przychód in your PIT return for {january.year - 2}" in page

    def test_a_414_refusal_from_december_points_at_januarys_year_after_new_year(self) -> None:
        """The refusal is shown until the return goes again, so it names no year of its own: the
        form's label names the year a send takes now."""
        self.gateway.answer_next(Outcome.REFUSE)
        with today_is(datetime.date(TODAY.year, 12, 30)):
            self._send()
            self._ask()

        with today_is(datetime.date(TODAY.year + 1, 1, 2)):
            page = self._page()

        assert escape(f"Rejected: Błąd w danych autoryzujących (code 414). {sending.WRONG_AUTHORISING_HINT}") in page
        assert f"Przychód in your PIT return for {TODAY.year - 1}" in page

    def test_a_vat_ue_whose_answer_was_lost_is_kept_and_sent_again_for_its_upo(self) -> None:
        """It went whole in the request, so it may be with the Ministry: it is not deleted unless
        confirmed not filed, and the gateway answers the identical return with the original's UPO."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            response = self._send()

        assert response.json()["error"] == sending.LOST
        stored = self._reload()
        assert stored.is_sendable
        assert stored.may_have_arrived
        deleted = self.client.post(reverse("vat_ue_delete", kwargs={"pk": stored.pk}))
        assert refused(deleted, to=self._url(), field="confirmed") == views.MAY_HAVE_ARRIVED
        page = self._page()
        assert 'data-opens="delete-dialog"' in page
        assert 'aria-describedby="confirmed-error"' in page

        self._send()
        self._ask()

        stored = self._reload()
        assert stored.is_filed
        assert fake.DUPLICATE in self.gateway.returns()[0].description
        original = self.gateway.returns()[1]
        assert stored.reference_number == original.reference

    def test_a_vat_ue_that_may_have_arrived_is_deleted_once_confirmed_not_filed(self) -> None:
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()

        assert '<input type="hidden" name="sends" value="1">' in self._page()
        response = self.client.post(
            reverse("vat_ue_delete", kwargs={"pk": self.document.pk}), {"confirmed": "on", "sends": "1"}
        )

        self.assertRedirects(response, self._url())
        assert not VatUeReturn.objects.exists()

    def test_a_vat_ue_that_may_have_arrived_goes_again_once_the_month_moved(self) -> None:
        """What it stated, filed, is put right by a VAT-UEK."""
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        assert self._send().status_code == 200

    def test_a_vat_ue_whose_claim_lapsed_goes_again_once_the_month_moved(self) -> None:
        """It may be with the Ministry too."""
        VatUeReturn.objects.filter(pk=self.document.pk).update(
            state=VatUeReturn.State.SENDING,
            sent_at=submission.before_now(submission.CLAIM_LAPSES + datetime.timedelta(minutes=1)),
        )
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        assert self._send().json()["in_flight"]

        self._ask()
        assert self._reload().is_accepted

    def test_a_vat_ue_deleted_before_its_send_is_claimed_says_so(self) -> None:
        """Deleted in another tab, once the send had read it."""
        read = views._authorising_revenue

        def deleted_meanwhile(typed: object) -> D:
            VatUeReturn.objects.all().delete()

            return read(typed)

        with mock.patch.object(views, "_authorising_revenue", side_effect=deleted_meanwhile):
            response = self._send()

        assert (response.status_code, response.json()["error"]) == (409, f"VAT-UE for November {YEAR} was deleted.")
        assert not self.gateway.requests

    def test_a_vat_ue_the_month_moved_on_from_is_not_sent(self) -> None:
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == views.OUTDATED_VAT_UE
        assert self.gateway.requests == []
        assert 'id="send-form"' not in self._page()

    def test_a_vat_ue_is_not_sent_once_an_invoice_sends_its_month_elsewhere(self) -> None:
        """One paid before its period ended, in this month or for it, which changes no row."""
        for month, paid_on in (
            (12, datetime.date(YEAR, NOVEMBER, 20)),
            (NOVEMBER, datetime.date(YEAR, NOVEMBER, 20)),
            (NOVEMBER, datetime.date(YEAR, 10, 20)),
        ):
            with self.subTest(month=month, paid_on=paid_on):
                paid = self._sale(self._contract(*AUSTRIAN), month, "100.00", paid_on=paid_on)

                response = self._send()

                assert response.status_code == 409
                assert response.json()["error"] == views.OUTDATED_VAT_UE_ELSEWHERE
                assert self.gateway.requests == []
                paid.delete()

    def test_a_vat_ue_is_not_sent_once_vies_says_a_number_is_not_valid(self) -> None:
        """Asked again since, as the month's JPK_V7M was produced or its buyer saved."""
        for line in vatue.month(self.seller, YEAR, NOVEMBER).lines:
            for invoice in line.invoices:
                Buyer.objects.filter(pk=invoice.buyer_id).update(
                    vies_number=f"{line.row.country}{line.row.number}",
                    vies_result=ViesResult.NOT_VALID,
                    vies_checked_on=TODAY,
                )

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"] == views.OUTDATED_VAT_UE_ELSEWHERE
        assert self.gateway.requests == []

    def test_a_vat_uek_whose_baseline_was_superseded_is_not_sent(self) -> None:
        correction = self._filed_then_corrected()
        VatUeReturn.objects.create(
            seller=self.seller, year=YEAR, month=NOVEMBER, state=VatUeReturn.State.FILED, filed_on=TODAY, rows=[]
        )
        sent = len(self.gateway.requests)

        response = self._send(correction)

        assert response.status_code == 409
        assert len(self.gateway.requests) == sent

    def test_a_document_that_is_not_the_months_newest_is_not_sent(self) -> None:
        correction = self._filed_then_corrected()
        VatUeReturn.objects.filter(pk=self.document.pk).update(state=VatUeReturn.State.PRODUCED, filed_on=None)

        response = self._send()

        assert response.status_code == 409
        assert response.json()["error"].endswith("has changed since you opened this page. Check it and try again.")
        assert correction.pk != self.document.pk

    def test_a_figure_that_is_not_an_amount_is_the_fields_error_in_an_ordinary_answer(self) -> None:
        """Answered as a form's field refused is, so the browser logs no failed request."""
        response = self._send(revenue="")

        assert response.status_code == 200
        assert response.json()["errors"] == {"revenue": views.AUTHORISING_REFUSED}
        assert not response.json()["in_flight"]
        assert not self.gateway.requests
        assert self._reload().is_sendable

    def test_a_vat_ue_refused_because_one_is_filed_names_the_month_and_is_not_offered_again(self) -> None:
        self._send()
        with edeklaracje.answering("upo", 411, fake.DESCRIPTIONS[fake.ALREADY_FILED]):
            self._ask()

        stored = self._reload()
        assert stored.error == (
            f"{fake.DESCRIPTIONS[fake.ALREADY_FILED]} (code 411). A VAT-UE for November {YEAR} is already filed. "
            "Find it in e-Urząd Skarbowy and record it under Filed elsewhere. If it isn't this return, delete this "
            "one first."
        )
        assert 'id="send-form"' not in self._page()
        response = self._send()
        assert response.status_code == 409
        assert response.json()["error"] == sending.filed_already(stored)

    def test_a_vat_number_refused_with_461_says_to_check_the_buyers_numbers(self) -> None:
        """A precaution: the specification documents 461 for the MOSS forms only, but it names the
        field every VAT-UE row carries."""
        said = "Nieprawidłowa struktura Numeru identyfikacyjnego VAT lub go brak"
        self._send()
        with edeklaracje.answering("upo", 461, said):
            self._ask()

        stored = self._reload()
        assert stored.state == VatUeReturn.State.REJECTED
        assert stored.error == (
            f"{said} (code 461). Check the buyers' VAT numbers. If they are right, file this month's VAT-UE in "
            "e-Urząd Skarbowy."
        )
        assert not stored.may_have_arrived

    def test_another_accounts_return_is_not_found(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._send().status_code == 404
        assert self._ask().status_code == 404


class VatUeLongWaitTests(VatUeSendTestCase):
    """A VAT-UE the gateway has held for a day is settled by hand, as a PIT-28 is."""

    def setUp(self) -> None:
        super().setUp()

        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        VatUeReturn.objects.update(sent_at=now_in_poland() - datetime.timedelta(days=2))

    def _post(self, fields: dict[str, str]):  # noqa: ANN202
        document = self._reload()
        return self.client.post(
            self._url("vat_ue_record"),
            {
                "vat_ue_return": str(document.pk),
                "after": str(document.pk),
                "reference": document.reference_number,
                **fields,
            },
        )

    def test_it_shows_its_reference_and_is_recorded_as_filed(self) -> None:
        page = self._page()
        assert "Record what e-Urząd Skarbowy shows" in page
        assert self._reload().reference_number in page

        response = self._post({"filed_on": TODAY.isoformat(), "upo": "<Potwierdzenie/>"})

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        stored = self._reload()
        assert stored.is_filed
        assert stored.filed_on == TODAY
        assert stored.reference_number == ""

    def test_it_can_be_marked_as_not_sent_and_sent_again(self) -> None:
        self._post({"unrecord": "1"})

        stored = self._reload()
        assert stored.is_sendable
        assert stored.may_have_arrived
        assert self._send().status_code == 200

    def test_no_other_form_settles_it(self) -> None:
        response = self._post({"reference": "", "filed_on": TODAY.isoformat()})

        assert refused(response, to=self._url()) == views.IN_FLIGHT_RETURN
        assert self._reload().is_in_flight


class VatUeDeletionTests(VatUeSendTestCase):
    def test_a_vat_ue_in_flight_keeps_the_account(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()

        with pytest.raises(
            accounts.InFlightError, match=f"the Ministry is still processing VAT-UE for November {YEAR}"
        ):
            accounts.delete_account(self.user)

    def test_a_vat_ue_that_may_have_arrived_keeps_the_account(self) -> None:
        with edeklaracje.answer_lost_on_sending(), self.assertLogs("wad.edeklaracje.sending", "WARNING"):
            self._send()

        with pytest.raises(accounts.InFlightError, match=f"VAT-UE for November {YEAR} may have reached the Ministry"):
            accounts.delete_account(self.user)

    def test_a_seller_whose_vat_ue_is_with_the_ministry_is_kept(self) -> None:
        alone = Seller.objects.create(
            user=self.user, name="Bare Seller", country="PL", nip="5201398911", taxes_enabled=True
        )
        VatUeReturn.objects.create(
            seller=alone,
            year=YEAR,
            month=NOVEMBER,
            xml=bytes(self.document.xml),
            produced_at=timezone.now(),
            state=VatUeReturn.State.SENDING,
            reference_number="ref-1",
            sent_at=timezone.now(),
        )

        response = self.client.post(reverse("seller_delete", kwargs={"pk": alone.pk}))

        assert refused(response, to=reverse("seller_edit", kwargs={"pk": alone.pk})) == (
            f"Not deleted: the Ministry is still processing VAT-UE for November {YEAR}."
        )
        assert Seller.objects.filter(pk=alone.pk).exists()


class VatUeFakeTests(VatUeSendTestCase):
    def test_the_fakes_page_names_the_form_and_the_month(self) -> None:
        self.gateway.answer_next(Outcome.PROCESS)
        self._send()
        reference = self._reload().reference_number

        with override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.gateway.path):
            page = self.client.get(reverse("fakes")).content.decode()
            self.client.post(reverse("fake_edeklaracje_settle", kwargs={"reference": reference}), {"outcome": "accept"})

        assert f"VAT-UE November {YEAR}" in page
        received = self.gateway.returns()[0]
        assert (received.form, received.year, received.month) == ("VAT-UE", YEAR, NOVEMBER)
        assert received.purpose == vatue.Purpose.FIRST
        assert received.status == "accepted"

    def test_a_second_vat_ue_for_a_month_is_not_refused_with_411(self) -> None:
        """Undocumented for the gateway, whose catalog takes several VAT-UE for a month, so the fake
        does not invent it. A PIT-28 still gets it (`RefusedTests`)."""
        for kwota in ("1.00", "2.00"):
            encoded = base64.b64encode(sending.signed(self.document, D(kwota))).decode()
            self.gateway.send({"document": encoded}, self.user.pk)

        assert [each.status for each in self.gateway.returns()] == ["accepted", "accepted"]

    def test_a_vat_ue_invalid_against_its_schema_is_refused_with_401(self) -> None:
        document = etree.fromstring(sending.signed(self.document, D(0)))
        positions = document.find(f"{{{vatue.FORMS[vatue.Purpose.FIRST].namespace}}}PozycjeSzczegolowe")
        positions[0][0].text = "XX"  # ty: ignore[not-subscriptable]

        self.gateway.send({"document": base64.b64encode(etree.tostring(document)).decode()})

        assert self.gateway.returns()[0].code == fake.NOT_VALID
