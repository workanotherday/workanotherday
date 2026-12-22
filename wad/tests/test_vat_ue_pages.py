"""The year's VAT-UE tab and a month's VAT-UE page: producing a VAT-UE or the VAT-UEK a filed month
needs, downloading it, recording it as filed, and stopping a month being tracked here.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import logging
from unittest import mock

from django.urls import reverse
from django.utils.html import escape

from wad import vatue
from wad.models import RYCZALT_RATE, Buyer, RegisterEntry, VatUeReturn, ViesResult
from wad.tests.clock import today_is
from wad.tests.http import VIES_API, Publisher
from wad.tests.pages import confirm_unrecord, current_step, refused
from wad.tests.taxpayer import TODAY, YEAR, last_day
from wad.tests.test_vatue import AUSTRIAN, GERMAN, GREEK, NOVEMBER, VatUeTestCase

Row = vatue.Row

FILED_ON = datetime.date(YEAR, 12, 20)


class PageTestCase(VatUeTestCase):
    def _url(self, name: str = "vat_ue_month", month: int = NOVEMBER) -> str:
        kwargs: dict[str, object] = {"pk": self.seller.pk, "year": YEAR}
        if name != "vat_ue_list":
            kwargs["month"] = month

        return reverse(name, kwargs=kwargs)

    def _newest(self) -> str:
        newest = VatUeReturn.objects.filter(seller=self.seller, year=YEAR, month=NOVEMBER).first()

        return str(newest.pk) if newest else ""

    def _shown(self) -> str:
        return json.dumps(vatue.stored(vatue.month(self.seller, YEAR, NOVEMBER).rows))

    def _produce(self, **data: str):  # noqa: ANN202
        """Post the produce form as the page draws it."""
        return self.client.post(self._url("vat_ue_create"), {"after": self._newest(), **data})

    def _record(self, **data: str):  # noqa: ANN202
        """Post a form recording a filing as the page draws it."""
        return self.client.post(self._url("vat_ue_record"), {"after": self._newest(), "rows": self._shown(), **data})

    def _produced(self) -> VatUeReturn:
        response = self._produce()
        self.assertRedirects(response, self._url(), fetch_redirect_response=False)

        return VatUeReturn.objects.filter(seller=self.seller).first()  # ty: ignore[invalid-explicit-return]

    def _file(self, document: VatUeReturn, filed_on: datetime.date = TODAY) -> None:
        """Record a document produced here as filed: on the day it was produced at the earliest,
        which is today."""
        response = self._record(vat_ue_return=str(document.pk), filed_on=filed_on.isoformat())
        self.assertRedirects(response, self._url(), fetch_redirect_response=False)


class ProduceTests(PageTestCase):
    def test_producing_keeps_the_vat_ue_and_the_rows_it_states(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "2500.00")

        document = self._produced()

        xml = bytes(document.xml)
        vatue.validate(xml)
        assert vatue.purpose_of(xml) == vatue.Purpose.FIRST
        assert document.xml_sha256 == hashlib.sha256(xml).hexdigest()
        assert (document.year, document.month, document.state) == (YEAR, NOVEMBER, VatUeReturn.State.PRODUCED)
        assert (
            vatue.kept(document.rows)
            == vatue.rows_of(xml)
            == (
                Row("DE", "253821484", 4000),
                Row("EL", "092395199", 2500),
            )
        )
        assert document.based_on is None

    def test_the_page_states_the_rows_and_offers_the_vat_ue(self) -> None:
        self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")

        page = self.client.get(self._url()).content.decode()

        assert "Kernfeld Systeme GmbH" in page
        assert "253821484" in page
        assert "Produce VAT-UE" in page
        assert "False or missing data is punishable under the Kodeks karny skarbowy." in page

    def test_a_month_not_over_is_not_produced(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        url = reverse("vat_ue_create", kwargs={"pk": self.seller.pk, "year": TODAY.year, "month": TODAY.month})
        page = reverse("vat_ue_month", kwargs={"pk": self.seller.pk, "year": TODAY.year, "month": TODAY.month})

        response = self.client.post(url, {"after": ""})

        assert refused(response, to=page).startswith("Not produced: from 1 ")
        assert not VatUeReturn.objects.exists()

    def test_a_month_with_nothing_to_report_is_not_produced(self) -> None:
        response = self._produce()

        assert refused(response, to=self._url()) == f"Not produced: nothing to report for November {YEAR}."

    def test_a_contract_with_no_invoice_yet_asks_for_the_tick(self) -> None:
        self._contract(*AUSTRIAN, name="Alderpine")
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        page = self.client.get(self._url()).content.decode()
        response = self._produce()

        assert "No November invoice for <span data-unmarked>Alderpine contract</span> yet." in page
        assert refused(response, to=self._url(), field="complete") == (
            "Tick the box to confirm there is nothing else to report."
        )
        assert not VatUeReturn.objects.exists()

        self._produced_with(complete="on")

    def _produced_with(self, **data: str) -> None:
        self.assertRedirects(self._produce(**data), self._url(), fetch_redirect_response=False)
        assert VatUeReturn.objects.count() == 1

    def test_a_second_press_makes_no_second_document(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._produced()

        response = self.client.post(self._url("vat_ue_create"), {"after": ""})

        assert "has changed since you opened this page" in refused(response, to=self._url())
        assert VatUeReturn.objects.count() == 1

    def test_a_document_the_month_has_moved_on_from_is_marked(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._produced()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        page = self.client.get(self._url()).content.decode()

        assert (
            "The month changed after you produced this return. If you already filed it elsewhere, record it under "
            "Filed elsewhere. Otherwise delete it and produce it again."
        ) in page
        # The fold the notice points to, beside it.
        assert "Filed elsewhere</summary>" in page
        assert 'name="vat_ue_return"' in page

    def test_a_document_is_marked_once_a_later_invoice_was_paid_in_its_month(self) -> None:
        """The month's rows are the same, and the payment is taxed in it all the same."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._produced()
        self._sale(self._contract(*AUSTRIAN), 12, "100.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        self.assertContains(
            self.client.get(self._url()),
            "The month changed after you produced this return. If you already filed it elsewhere, record it under "
            "Filed elsewhere. Otherwise delete it and file the month in e-Urząd Skarbowy.",
        )


class CorrectionTests(PageTestCase):
    def test_a_filed_month_that_changed_gets_a_vat_uek_of_the_changed_rows(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        filed = self._produced()
        self._file(filed)
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        assert "Produce VAT-UEK" in self.client.get(self._url()).content.decode()
        correction = self._produced()

        xml = bytes(correction.xml)
        vatue.validate(xml)
        assert vatue.purpose_of(xml) == vatue.Purpose.CORRECTION
        assert correction.based_on == filed
        assert vatue.changes_of(xml) == (vatue.Change(filed=None, now=Row("AT", "U12345675", 100)),)
        assert vatue.kept(correction.rows) == (Row("AT", "U12345675", 100), Row("DE", "253821484", 4000))

    def test_a_second_correction_corrects_the_first(self) -> None:
        """Its "Było" is the month as the first correction left it."""
        german = self._contract(*GERMAN)
        self._sale(german, NOVEMBER, "4000.00")
        self._file(self._produced())
        austrian = self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        self._file(self._produced())
        self._correction(austrian, "-40.00", cause="mistake")

        second = self._produced()

        assert vatue.changes_of(bytes(second.xml)) == (
            vatue.Change(filed=Row("AT", "U12345675", 100), now=Row("AT", "U12345675", 60)),
        )

    def test_a_month_that_is_what_was_filed_needs_nothing(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())

        response = self._produce()

        assert refused(response, to=self._url()) == "Not produced: already filed, and nothing has changed since."


class RecordTests(PageTestCase):
    def test_a_month_filed_elsewhere_keeps_the_rows_the_page_showed(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        response = self._record(filed_on=FILED_ON.isoformat(), upo="<Potwierdzenie/>")

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        recorded = VatUeReturn.objects.get()
        assert recorded.is_filed
        assert recorded.is_recorded_by_hand
        assert recorded.filed_on == FILED_ON
        assert vatue.kept(recorded.rows) == (Row("DE", "253821484", 4000),)

    def test_a_correction_filed_elsewhere_is_listed_as_one_and_still_tracked(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        self._record(filed_on=TODAY.isoformat())

        page = " ".join(self.client.get(self._url()).content.decode().split())
        assert '<span class="text-subtle">Corrected elsewhere</span>' in page
        assert "No longer tracked here." not in page
        recorded = VatUeReturn.objects.filter(seller=self.seller).first()
        assert recorded is not None
        assert not recorded.stops_tracking

    def test_rows_moved_since_the_page_was_drawn_are_not_recorded(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        shown = self._shown()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        response = self.client.post(
            self._url("vat_ue_record"), {"after": "", "rows": shown, "filed_on": FILED_ON.isoformat()}
        )

        assert "has changed since you opened this page" in refused(response, to=self._url())
        assert not VatUeReturn.objects.exists()

    def test_a_date_before_the_month_is_over_is_refused(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        response = self._record(filed_on=datetime.date(YEAR, NOVEMBER, 30).isoformat())

        assert refused(response, to=self._url(), field="filed_on") == f"Enter a date from 1 December {YEAR} to today."

    def test_a_correction_filed_elsewhere_stops_the_month_being_tracked(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        response = self._record(untrack="1", filed_on=TODAY.isoformat())

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        stopped = VatUeReturn.objects.filter(seller=self.seller).first()
        assert stopped is not None
        assert stopped.stops_tracking
        page = " ".join(self.client.get(self._url()).content.decode().split())
        assert f"Corrected elsewhere on {TODAY.day} {TODAY:%b %Y}. No longer tracked here." in page
        assert "File any correction in e-Urząd Skarbowy." in page

    def test_a_month_with_nothing_filed_cannot_stop_being_tracked(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        response = self._record(untrack="1", filed_on=FILED_ON.isoformat())

        assert "has changed since you opened this page" in refused(response, to=self._url())

    def test_taking_off_a_record_by_hand_asks_first(self) -> None:
        """The dialog takes it off with no date."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._record(filed_on=FILED_ON.isoformat())
        page = self.client.get(self._url()).content.decode()

        response = confirm_unrecord(
            self.client, page, f"The filing date and UPO you entered for November {YEAR} are deleted."
        )

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        assert not VatUeReturn.objects.exists()

    def test_a_document_produced_here_is_recorded_as_filed_and_unfiled_again(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        document = self._produced()

        self._file(document)
        assert VatUeReturn.objects.get().filed_on == TODAY

        self._record(vat_ue_return=str(document.pk), unrecord="1")
        assert VatUeReturn.objects.get().state == VatUeReturn.State.PRODUCED


class DocumentPageTests(PageTestCase):
    def test_the_download_is_the_stored_bytes_named_by_form(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        document = self._produced()

        response = self.client.get(reverse("vat_ue_download", kwargs={"pk": document.pk}))

        assert response.content == bytes(document.xml)
        assert f'filename="VAT-UE-5206611611-{YEAR}-11.xml"' in response["Content-Disposition"]

    def test_a_document_not_filed_is_deleted_and_a_filed_one_is_not(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        document = self._produced()
        delete = reverse("vat_ue_delete", kwargs={"pk": document.pk})

        self._file(document)
        assert refused(self.client.post(delete), to=self._url()) == "Not deleted: this return has been filed."

        self._record(vat_ue_return=str(document.pk), unrecord="1")
        self.assertRedirects(self.client.post(delete), self._url(), fetch_redirect_response=False)
        assert not VatUeReturn.objects.exists()


class TabTests(PageTestCase):
    def test_the_tab_lists_the_months_with_their_totals_and_where_they_stand(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._sale(self._contract(*GERMAN), 3, "1000.00")
        self._record(filed_on=FILED_ON.isoformat())

        page = " ".join(self.client.get(self._url("vat_ue_list")).content.decode().split())

        assert "November" in page
        assert "March" in page
        assert f"Filed {FILED_ON:%-d %b}" in page
        assert "days late" in page
        assert '<th class="label text-right py-3 px-5">PLN</th>' in page
        assert ">Due</th>" not in page

    def test_a_filed_month_that_changed_says_its_vat_uek_is_due(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        page = self.client.get(self._url("vat_ue_list")).content.decode()

        assert '<span class="chip chip-due">VAT-UEK due</span>' in page

    def test_the_tab_is_offered_to_a_seller_billing_eu_businesses_only(self) -> None:
        overview = reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR})

        assert self._url("vat_ue_list") not in self.client.get(overview).content.decode()

        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        assert self._url("vat_ue_list") in self.client.get(overview).content.decode()

    def test_a_registered_seller_has_the_tab_before_billing_anyone(self) -> None:
        self.seller.vat_ue_registered_from = datetime.date(YEAR, 1, 1)
        self.seller.save()

        overview = reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR})

        assert self._url("vat_ue_list") in self.client.get(overview).content.decode()

    def test_the_month_page_links_to_its_vat_ue(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        month = reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": NOVEMBER})

        assert self._url() in self.client.get(month).content.decode()

    def test_a_month_billing_registration_due_says_so(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        page = self.client.get(self._url()).content.decode()
        assert "Register for VAT-UE" in page
        assert "If you already have, enter the date on the" in page

        self.seller.vat_ue_registered_from = datetime.date(YEAR, 12, 1)
        self.seller.save()

        assert "If you already have, check the date on the" in self.client.get(self._url()).content.decode()

        self.seller.vat_ue_registered_from = datetime.date(YEAR, NOVEMBER, 1)
        self.seller.save()

        assert "Register for VAT-UE" not in self.client.get(self._url()).content.decode()

    def test_a_month_whose_only_sale_was_invoiced_elsewhere_says_so_too(self) -> None:
        day = last_day(NOVEMBER)
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=day,
            revenue_date=day,
            document="X/1",
            amount=decimal.Decimal("100.00"),
            rate=RYCZALT_RATE,
            buyer_country="DE",
            buyer_tax_id="253821484",
            issued_elsewhere=True,
        )

        page = self.client.get(self._url()).content.decode()

        assert "Register for VAT-UE" in page
        assert "Invoice X/1 was issued elsewhere." in page


class ViesPageTests(PageTestCase):
    """The month's rows as VIES last answered for their VAT numbers, and the check made again as a
    return is produced. The stand-in answers as the fake VIES: valid but for a number whose digits
    begin with 999."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def test_producing_checks_the_buyers_and_the_page_marks_each_row(self) -> None:
        self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "2500.00")

        before = self.client.get(self._url()).content.decode()
        self._produced()
        after = self.client.get(self._url()).content.decode()

        assert before.count('<span class="text-subtle">Not checked</span>') == 2
        today = f"{TODAY.day} {TODAY:%b}"
        assert after.count(f'<span class="text-muted">Valid on {today}</span>') == 2
        assert Buyer.objects.get(name="Kernfeld Systeme GmbH").vies_result == ViesResult.VALID

    def test_a_buyer_vies_says_is_not_valid_is_refused_and_marked(self) -> None:
        self._sale(self._contract("DE", "999582762", name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        sentence = (
            "The VAT number of Kernfeld Systeme GmbH is not valid in VIES. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

        response = self._produce()
        page = self.client.get(self._url()).content.decode()

        assert refused(response, to=self._url()) == f"Not produced: t{sentence[1:]}"
        assert not VatUeReturn.objects.exists()
        assert '<span class="chip chip-rejected">Not valid on ' in page
        assert f'<span class="reason">{escape(sentence)}</span>' in page

    def test_no_answer_from_vies_is_produced_and_said_on_the_page(self) -> None:
        self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            self._produced()
        page = self.client.get(self._url()).content.decode()

        assert VatUeReturn.objects.count() == 1
        assert '<span class="chip chip-blocked">No answer on ' in page
        assert "VIES didn't answer for <span data-unmarked>Kernfeld Systeme GmbH</span>." in page
        assert ">Check its VAT number</a> before you file, or save the buyer later to try again." in page

    def test_a_month_filed_as_it_stands_is_not_sent_elsewhere_by_a_later_answer(self) -> None:
        """A number gone invalid after the month was filed undoes nothing filed: the month needs
        nothing, and its page does not ask for a check before filing."""
        self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        self._file(self._produced())
        Buyer.objects.filter(name="Kernfeld Systeme GmbH").update(vies_result=ViesResult.NOT_VALID)

        page = self.client.get(self._url()).content.decode()

        assert '<span class="reason">Already filed, and nothing has changed since.</span>' in page
        assert '<span class="chip chip-rejected">Not valid on ' in page

        Buyer.objects.filter(name="Kernfeld Systeme GmbH").update(vies_result=ViesResult.NOT_ANSWERED)

        assert "VIES didn't answer" not in self.client.get(self._url()).content.decode()

    def test_a_number_changed_since_the_invoice_offers_only_to_file_elsewhere(self) -> None:
        """Filed elsewhere then stops the checks rather than recording the row as filed."""
        invoice = self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        Buyer.objects.filter(name="Kernfeld Systeme GmbH").update(tax_id="111111111")

        response = self._produce()
        page = self.client.get(self._url()).content.decode()

        assert refused(response, to=self._url()) == (
            f"Not produced: the VAT number of Kernfeld Systeme GmbH changed after invoice {invoice.number} was issued. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )
        assert '<input type="hidden" name="untrack" value="1">' in page
        assert current_step(page) == "File"
        assert "Produce it first." not in page
        assert not [request for request in self.publisher.requests if request.url.host == VIES_API]

    def test_a_month_the_forms_do_not_take_is_left_to_file_elsewhere(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        assert current_step(self.client.get(self._url()).content.decode()) == "Produce"

        with mock.patch.object(vatue, "LAST_MONTH", (YEAR, NOVEMBER - 1)):
            page = self.client.get(self._url()).content.decode()
            with today_is(datetime.date(YEAR, NOVEMBER, 30)):
                running = self.client.get(self._url()).content.decode()

        assert current_step(page) == "File"
        assert "Produce it first." not in page
        assert current_step(running) == "Produce"

    def test_a_filed_month_whose_buyers_number_was_corrected_can_be_corrected_elsewhere(self) -> None:
        """The number was wrong: the VAT-UEK goes to e-Urząd Skarbowy, and is recorded here."""
        self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "4000.00")
        self._file(self._produced())
        Buyer.objects.filter(name="Kernfeld Systeme GmbH").update(tax_id="111111111")

        page = self.client.get(self._url()).content.decode()
        response = self._record(untrack="1", filed_on=TODAY.isoformat())

        assert "Corrected elsewhere</summary>" in page
        assert "Any later correction for this month is then filed in e-Urząd Skarbowy." in page
        assert ">Record correction</button>" in page
        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        stopped = VatUeReturn.objects.filter(seller=self.seller).first()
        assert stopped is not None
        assert stopped.stops_tracking

    def test_an_invoice_left_out_of_a_filed_month_is_still_sent_elsewhere(self) -> None:
        """Filed as it stands goes for what VIES says later, not for an invoice the rows leave out,
        which the month's correction filed elsewhere is recorded for."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())
        paid = self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        page = self.client.get(self._url()).content.decode()

        assert (
            f'<span class="reason">Invoice {paid.number} was paid before the end of the period it bills. '
            "File this month&#x27;s VAT-UE in e-Urząd Skarbowy.</span>"
        ) in page
        assert "Corrected elsewhere</summary>" in page

    def test_a_filed_month_a_later_invoice_was_paid_in_is_corrected_elsewhere(self) -> None:
        """A December invoice paid in November is taxed in November, filed before the payment was
        recorded. Its correction, filed and recorded elsewhere, settles the month."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._file(self._produced())
        paid = self._sale(self._contract(*AUSTRIAN), 12, "100.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        page = self.client.get(self._url()).content.decode()
        response = self._record(untrack="1", filed_on=TODAY.isoformat())

        assert "VAT-UEK due" in page
        assert f"Invoice {paid.number} was paid before the end of the period it bills." in page
        assert "Filed elsewhere</summary>" in page
        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        settled = self.client.get(self._url()).content.decode()
        assert "VAT-UEK due" not in settled
        assert "No longer tracked here." in settled

    def test_a_month_refused_for_something_else_asks_vies_nothing(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        self._produce()

        assert not [request for request in self.publisher.requests if request.url.host == VIES_API]


class BuyerFormTests(PageTestCase):
    def test_an_eu_buyers_number_not_built_as_its_states_is_refused(self) -> None:
        response = self.client.post(
            reverse("buyer_create"), {"name": "Kernfeld Systeme GmbH", "country": "DE", "tax_id": "5206611611"}
        )

        assert response.status_code == 200
        assert "Enter a valid VAT number: 9 digits." in response.content.decode()
        assert not Buyer.objects.filter(name="Kernfeld Systeme GmbH").exists()


class ReviewedCaseTests(PageTestCase):
    def test_a_return_the_month_moved_on_from_can_still_be_recorded_as_filed(self) -> None:
        """It may have been uploaded before the month changed; once recorded, the month's
        VAT-UEK corrects what it stated."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        document = self._produced()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        page = self.client.get(self._url()).content.decode()
        assert "The month changed after you produced this return." in page
        assert 'name="vat_ue_return"' in page

        self._file(document)

        correction = self._produced()
        assert correction.based_on == document
        assert vatue.changes_of(bytes(correction.xml)) == (vatue.Change(filed=None, now=Row("AT", "U12345675", 100)),)

    def test_a_month_an_invoice_is_still_waited_for_in_is_not_recorded_by_hand(self) -> None:
        """Its PLN figure, or its issuing, would change the rows, so the month waits for it."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, None)

        for untrack in ({}, {"untrack": "1"}):
            response = self._record(filed_on=FILED_ON.isoformat(), **untrack)
            assert refused(response, to=self._url()).startswith("Not recorded: no PLN amount yet for invoice ")

        assert "Filed elsewhere" not in self.client.get(self._url()).content.decode()
        assert not VatUeReturn.objects.exists()

    def test_a_month_an_invoice_sends_elsewhere_is_filed_elsewhere_as_no_longer_tracked(self) -> None:
        """Its rows here are short of that invoice, so they are not what was filed."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        refused_response = self._record(filed_on=FILED_ON.isoformat())
        assert "was paid before the end of the period it bills" in refused(refused_response, to=self._url())
        assert not VatUeReturn.objects.exists()

        response = self._record(untrack="1", filed_on=FILED_ON.isoformat())

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        assert VatUeReturn.objects.get().stops_tracking
        page = " ".join(self.client.get(self._url()).content.decode().split())
        assert f"Filed elsewhere on {FILED_ON.day} {FILED_ON:%b %Y}. No longer tracked here." in page
        assert "Corrected elsewhere" not in page
