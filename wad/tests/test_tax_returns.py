"""The year's PIT-28 tab: producing the return, downloading it, and recording it as filed.

The return is a document of its own, kept as produced, a year holding several as it may hold
several JPK_EWPs; one filed elsewhere is recorded by hand, with no bytes.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import re
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from wad import dashboard, ical, notifications, obligations, pit28, views
from wad.calendar_utils import POLAND_TZ
from wad.models import (
    POLAND,
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    Invoice,
    Seller,
    TaxPayment,
    TaxReturn,
)
from wad.tests.clock import now_is, today_is
from wad.tests.pages import button_disabled, confirm_unrecord, refused
from wad.tests.test_pit28 import AFTER_IT, FORM_YEAR, ReturnTestCase

if TYPE_CHECKING:
    from collections.abc import Iterable

D = decimal.Decimal


class TabTestCase(ReturnTestCase):
    def _url(self, name: str = "tax_return_list", year: int = FORM_YEAR) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk, "year": year})

    def _page(self, year: int = FORM_YEAR, *, on: datetime.date = AFTER_IT):  # noqa: ANN202
        with today_is(on):
            return self.client.get(self._url(year=year))

    def _drawn_beside(self) -> str:
        """What a form names as the return it was drawn beside: the year's newest, or nothing."""
        newest = TaxReturn.objects.filter(seller=self.seller, year=FORM_YEAR).first()

        return str(newest.pk) if newest else ""

    def _produce(self, data: dict[str, str] | None = None, *, on: datetime.date = AFTER_IT):  # noqa: ANN202
        """Post the produce form as the tab draws it, the pouczenia accepted."""
        with today_is(on):
            return self.client.post(
                self._url("tax_return_create"), {"pouczenia": "on", "after": self._drawn_beside(), **(data or {})}
            )

    def _record(self, data: dict[str, str], *, on: datetime.date = AFTER_IT):  # noqa: ANN202
        """Post the Filed elsewhere form as the tab draws it."""
        with today_is(on):
            return self.client.post(self._url("tax_return_record"), {"after": self._drawn_beside(), **data})

    def _hand_record(self, filed_on: datetime.date = datetime.date(FORM_YEAR + 1, 2, 20)) -> TaxReturn:
        return TaxReturn.objects.create(
            seller=self.seller, year=FORM_YEAR, state=TaxReturn.State.FILED, filed_on=filed_on, upo="<Potwierdzenie/>"
        )

    def _below_nothing(self) -> None:
        """An invoice at 17% of the year before, paid in this one at a loss: the form takes no minus."""
        before = self._issued_in(12, year=FORM_YEAR - 1)
        Invoice.objects.filter(pk=before.pk).update(ryczalt_rate=D("17.00"))
        before.refresh_from_db()
        self._paid(before, datetime.date(FORM_YEAR, 1, 15), "3.9000")


class ProduceTests(TabTestCase):
    def test_producing_keeps_the_bytes_and_what_the_return_states(self) -> None:
        self._issued_in(3)
        self._paid_ryczalt(3, "4000.00")

        response = self._produce()

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        tax_return = TaxReturn.objects.get()
        xml = bytes(tax_return.xml)
        pit28.validate(xml)
        assert tax_return.year == FORM_YEAR
        assert tax_return.state == TaxReturn.State.PRODUCED
        assert tax_return.xml_sha256 == hashlib.sha256(xml).hexdigest()
        assert (tax_return.revenue, tax_return.ryczalt, tax_return.balance) == (D("40000"), D(4800), D(800))
        assert pit28.purpose_of(xml) == pit28.Purpose.FIRST

    def test_the_tab_states_the_return(self) -> None:
        self._issued_in(3)
        self._paid_ryczalt(3, "5000.00")
        self._produce()

        response = self._page()

        self.assertContains(response, "Original")
        self.assertContains(response, "Overpaid")
        self.assertContains(response, reverse("tax_return_download", kwargs={"pk": TaxReturn.objects.get().pk}))
        self.assertContains(response, 'data-opens="delete-dialog"')

    def test_before_the_year_is_over_the_button_says_from_when(self) -> None:
        self._issued_in(3)
        during = datetime.date(FORM_YEAR, 11, 2)

        page = self._page(on=during).content.decode()
        response = self._produce(on=during)

        assert button_disabled(page, "produce-button")
        assert f"From 1 January {FORM_YEAR + 1}." in page
        assert refused(response, to=self._url()) == f"Not produced: from 1 January {FORM_YEAR + 1}."
        assert not TaxReturn.objects.exists()

    def test_before_a_return_only_producing_is_the_current_step(self) -> None:
        """With no return for the year, Produce is the step to take and File waits for it, as on the JPK_EWP tab."""
        self._issued_in(3)

        page = self._page().content.decode()

        assert page.count('class="step step-current"') == 1
        assert '<li class="step">' in page
        assert "Produce it first." in page

    def test_a_seller_without_a_home_address_is_told_what_to_enter(self) -> None:
        self.seller.residence_building = ""
        self.seller.save()
        self._issued_in(3)

        response = self._produce()

        assert refused(response, to=self._url()) == "Not produced: enter the seller's house number."
        assert not TaxReturn.objects.exists()

    def test_a_return_its_schema_refuses_is_logged_without_what_it_holds(self) -> None:
        """Refused for a tax office the form would not take: one JPK_EWP knows and PIT-28 does not,
        a specialised office, which takes no PIT."""
        self.seller.kod_urzedu = "0271"
        self.seller.save()
        self._issued_in(3)

        with self.assertLogs("wad.views", level="ERROR") as logs:
            response = self._produce()

        assert refused(response, to=self._url()) == (
            "Not produced: some of the seller's details are in a form the return does not accept. "
            "Check them on the seller's page."
        )
        (record,) = logs.records
        assert record.getMessage() == f"A PIT-28 for seller {self.seller.pk} failed its schema at KodUrzedu"
        assert "0271" not in record.getMessage()
        assert not TaxReturn.objects.exists()

    def test_a_detail_the_return_refuses_is_named_as_the_sellers_page_names_it(self) -> None:
        """The schema's element names are no names the reader knows: a postcode and a town it refuses
        are named as the fields they are typed into, and one alone as it."""
        self.seller.residence_postcode = "00522"
        self.seller.save()
        self._issued_in(3)

        with self.assertLogs("wad.views", level="ERROR"):
            alone = self._produce()
        self.seller.residence_town = "W" * 57
        self.seller.save()
        with self.assertLogs("wad.views", level="ERROR"):
            both = self._produce()

        assert refused(alone, to=self._url()) == (
            "Not produced: the return does not accept the seller's postcode. Check it on the seller's page."
        )
        assert refused(both, to=self._url()) == (
            "Not produced: the return does not accept the seller's town and postcode. Check them on the seller's page."
        )
        assert not TaxReturn.objects.exists()

    def test_a_year_with_no_form_is_refused_with_a_sentence(self) -> None:
        formless = min(pit28.FORMS) - 1
        self.seller.business_started_on = datetime.date(formless, 1, 1)
        self.seller.save()

        response = self._page(formless)

        self.assertContains(
            response, f"PIT-28 for {formless} can&#x27;t be produced here. File it in e-Urząd Skarbowy."
        )

    def test_a_return_produced_once_the_year_is_filed_is_a_correction(self) -> None:
        """Filed by hand counts: the year's first return went from e-Urząd Skarbowy."""
        self._issued_in(3)
        self._hand_record()

        self._produce()

        produced = TaxReturn.objects.exclude(xml=b"").get()
        assert pit28.purpose_of(bytes(produced.xml)) == pit28.Purpose.CORRECTION
        self.assertContains(self._page(), "Correction")

    def test_the_tab_offers_the_correction_once_filed(self) -> None:
        self._issued_in(3)
        self._produce({"krs": "0009999999", "opp_purpose": "Cel szczegółowy"})
        self._record({"tax_return": str(TaxReturn.objects.get().pk), "filed_on": "2027-03-02"})

        page = self._page().content.decode()

        assert 'data-opens="correction-dialog"' in page
        assert 'id="correction-dialog"' in page
        assert 'value="0009999999"' in page
        assert 'value="Cel szczegółowy"' in page

    def test_a_correction_claiming_back_over_10_000_is_filed_and_recorded_elsewhere(self) -> None:
        """The first return may claim as much; its correction is not produced, and Filed elsewhere is offered,
        though the filed return was produced here."""
        self._issued_in(3)
        self._paid_ryczalt(3, "15000.00")
        self._produce()
        first = TaxReturn.objects.get()
        self._record({"tax_return": str(first.pk), "filed_on": "2027-03-02"})
        TaxReturn.objects.filter(pk=first.pk).update(reference_number="R", upo="<Potwierdzenie/>")

        page = self._page().content.decode()
        response = self._produce()
        self._record({"filed_on": "2027-03-02"})

        reason = "correction claiming back more than 10 000 zł needs written reasons. File it in e-Urząd Skarbowy."
        assert f"A {reason}" in page
        assert 'id="correction-dialog"' not in page
        assert ">Filed elsewhere</summary>" in page
        assert refused(response, to=self._url()) == f"Not produced: a {reason}"
        assert TaxReturn.objects.filter(xml=b"").get().filed_on == datetime.date(2027, 3, 2)

    def test_the_correction_is_offered_in_the_row_of_the_download(self) -> None:
        """Once a produced return is filed, Download and Produce a correction are one row of buttons, as on
        the JPK_EWP tab."""
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()
        self._record({"tax_return": str(tax_return.pk), "filed_on": "2027-03-02"})

        page = self._page().content.decode()
        row = page.split('<div class="mt-4 flex flex-wrap gap-3">', 1)[1].split("</div>", 1)[0]

        assert reverse("tax_return_download", kwargs={"pk": tax_return.pk}) in row
        assert 'data-opens="correction-dialog"' in row


class SeveralRatesTests(TabTestCase):
    """A year at two rates: 40 000 zł at 12% and 40 000 zł at 8.5%, 4 800 zł and 3 400 zł of ryczałt."""

    DURING_IT = datetime.date(FORM_YEAR, 12, 10)

    def setUp(self) -> None:
        super().setUp()
        self._issued_in(3)
        self.april = self._issued_in(4)
        Invoice.objects.filter(pk=self.april.pk).update(ryczalt_rate=D("8.50"))

    def test_it_is_produced_as_any_other(self) -> None:
        self._paid_ryczalt(3, "4800.00")

        self._produce()

        tax_return = TaxReturn.objects.get()
        pit28.validate(bytes(tax_return.xml))
        assert (tax_return.revenue, tax_return.ryczalt, tax_return.balance) == (D(80000), D(8200), D(3400))
        self.assertContains(self._page(), 'id="send-form"')

    def test_the_tab_and_the_overview_offer_it_once_the_year_is_over(self) -> None:
        self.assertContains(self._page(on=self.DURING_IT), f"From 1 January {FORM_YEAR + 1}.")
        assert not button_disabled(self._page().content.decode(), "produce-button")

        with today_is(AFTER_IT):
            overview = self.client.get(self._url("obligations"))

        assert '<span class="money">8 200.00</span> to pay.' in " ".join(overview.content.decode().split())
        self.assertContains(overview, "Produce the file</a>")
        self.assertNotContains(overview, "e-Urząd Skarbowy")
        assert "Produce it on the year's PIT-28 tab" in self._return_note()

    def test_one_produced_before_an_invoice_moved_to_another_rate_is_outdated(self) -> None:
        self._produce()
        assert views.OUTDATED_RETURN.replace("'", "&#x27;") not in self._page().content.decode()

        Invoice.objects.filter(pk=self.april.pk).update(ryczalt_rate=D("12.00"))

        self.assertContains(self._page(), views.OUTDATED_RETURN.replace("'", "&#x27;"))

    def test_one_to_file_elsewhere_instead_is_deleted_first(self) -> None:
        """The one filed, recorded against it, would be taken to state its figures."""
        self._produce()
        self._below_nothing()

        page = self._page()

        self.assertContains(page, "Delete this return. Przychód at 17% for 2026 is negative.")
        self.assertContains(page, "file your PIT-28 in e-Urząd Skarbowy.")
        with today_is(AFTER_IT):
            overview = self.client.get(self._url("obligations"))
        self.assertContains(overview, "not filed. Delete it and file your PIT-28 in e-Urząd Skarbowy.")
        self.assertContains(overview, "View the file</a>")
        self.assertNotContains(overview, "File it</a>")
        note = self._return_note()
        assert "If you filed the return produced on the year's PIT-28 tab, record that there." in note
        assert "If not, delete it, file your PIT-28 in e-Urząd Skarbowy and record it there" in note

    def test_so_is_one_of_a_year_below_nothing_in_all(self) -> None:
        Invoice.objects.exclude(pk=self.april.pk).delete()
        self._produce()
        self._below_nothing()
        Invoice.objects.filter(pk=self.april.pk).delete()
        assert self._schedule().register.revenue < 0

        page = self._page()

        self.assertContains(page, "Delete this return. Przychód at 17% for 2026 is negative.")
        self.assertContains(page, "file your PIT-28 in e-Urząd Skarbowy.")

    def test_a_year_below_nothing_at_one_rate_is_said_to_be_filed_elsewhere(self) -> None:
        """Once it is over: until then, what it still bills at the rate can make up for the loss."""
        self._below_nothing()
        assert "e-Urząd Skarbowy" not in self._return_note(on=self.DURING_IT)
        with today_is(self.DURING_IT):
            self.assertNotContains(self.client.get(self._url("obligations")), "e-Urząd Skarbowy")

        with today_is(AFTER_IT):
            overview = self.client.get(self._url("obligations"))
        tab = self._page()

        self.assertContains(overview, "File it in e-Urząd Skarbowy.")
        self.assertContains(overview, "Record filing</a>")
        self.assertNotContains(overview, "Produce the file")
        self.assertNotContains(tab, "Produce it first.")
        self.assertContains(tab, f"By 30 Apr {FORM_YEAR + 1}.")
        produce, file = re.findall(r'<li class="(step[^"]*)"', tab.content.decode())
        assert (produce, file) == ("step", "step step-current")
        assert "delete" not in self._return_note()
        assert "File your PIT-28 in e-Urząd Skarbowy and record it on the year's PIT-28 tab" in self._return_note()
        assert "Produce it" not in self._return_note()

        self._hand_record()

        assert "e-Urząd Skarbowy" not in self._return_note()

    def test_an_invoice_short_of_its_pln_figure_is_dealt_with_first(self) -> None:
        """It may be at the rate below nothing, and make up for the loss."""
        self._below_nothing()
        Invoice.objects.filter(pk=self.april.pk).update(revenue_pln=None, currency="XYZ")
        schedule = obligations.schedule(self.seller, FORM_YEAR, set(), today=AFTER_IT)
        assert schedule.register.rate_below_nothing == D(17)

        assert not obligations.files_elsewhere(schedule)
        assert "Don't file it yet: an invoice has no PLN amount." in self._return_note()
        assert "e-Urząd Skarbowy" not in self._return_note()
        assert "Produce it" not in self._return_note()

    def test_a_filed_year_is_not_told_to_file_its_return_again(self) -> None:
        self._below_nothing()
        self._hand_record()

        page = self._page()

        self.assertContains(page, "file any correction in e-Urząd Skarbowy.")
        self.assertNotContains(page, "file your PIT-28")

    def _produced_before(self, **fields: object) -> None:
        """A return produced before the year held what it now does."""
        TaxReturn.objects.create(
            seller=self.seller,
            year=FORM_YEAR,
            xml=b"<Deklaracja/>",
            produced_at=datetime.datetime.now(datetime.UTC),
            **fields,
        )

    def _return_note(self, *, on: datetime.date = AFTER_IT) -> str:
        """What the calendar and an assistant are told of the return."""
        schedule = obligations.schedule(self.seller, FORM_YEAR, set(), today=on)
        return next(each.note for each in schedule.deadlines if each.kind == obligations.DeadlineKind.RETURN)

    def _assert_note_warns(self) -> None:
        note = self._return_note()
        assert "may be filed already: check the year's PIT-28 tab before filing another" in note
        assert "Twój e-PIT" not in note
        assert "e-Urząd Skarbowy" not in note

    def test_a_return_that_may_have_arrived_is_not_filed_a_second_time_elsewhere(self) -> None:
        """Sent again as it is, it gets its UPO, though the year is one to file elsewhere now."""
        self._below_nothing()
        self._produced_before(may_have_arrived=True)

        with today_is(AFTER_IT):
            page = self.client.get(self._url("obligations"))

        self.assertContains(page, "File it</a>")
        self.assertContains(self._page(), 'id="send-form"')
        self._assert_note_warns()

    def test_a_return_refused_because_one_is_filed_is_looked_up_before_it_is_deleted(self) -> None:
        """The one filed may be this one, whose file and balance deleting it would lose."""
        self._produced_before(state=TaxReturn.State.REJECTED, error="Already filed (code 411). Find it.")

        with today_is(AFTER_IT):
            page = self.client.get(self._url("obligations"))

        self.assertContains(page, "File it</a>")
        tab = self._page()
        self.assertContains(tab, "Already filed (code 411). Find it.")
        self.assertNotContains(tab, "Delete this return")
        self.assertNotContains(tab, 'id="send-form"')
        self._assert_note_warns()

    def test_a_return_being_sent_is_waited_for(self) -> None:
        self._produced_before(state=TaxReturn.State.SENDING, reference_number="ref", sent_at=timezone.now())

        with today_is(AFTER_IT):
            page = self.client.get(self._url("obligations"))

        self.assertContains(page, "View status</a>")
        self._assert_note_warns()


class ProduceGuardTests(TabTestCase):
    def test_the_pouczenia_have_to_be_accepted(self) -> None:
        """The return states they were read, so it is not produced until they are."""
        self._issued_in(3)

        with today_is(AFTER_IT):
            response = self.client.post(self._url("tax_return_create"), {"after": ""})

        assert refused(response, to=self._url(), field="pouczenia") == "Accept the pouczenia to produce the return."
        assert not TaxReturn.objects.exists()
        self.assertContains(self._page(), 'aria-describedby="pouczenia-error"')

    def test_a_second_press_makes_no_second_draft(self) -> None:
        """Both presses name the empty year they were drawn on; the second finds a return there."""
        self._issued_in(3)
        self._produce({"after": ""})

        response = self._produce({"after": ""})

        assert (
            refused(response, to=self._url())
            == f"Not produced: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        assert TaxReturn.objects.count() == 1

    def test_a_draft_is_not_corrected_by_another(self) -> None:
        """A form naming a return not filed, which the tab never offers to correct, is refused."""
        self._issued_in(3)
        self._produce()

        response = self._produce()

        assert (
            refused(response, to=self._url())
            == f"Not produced: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        assert TaxReturn.objects.count() == 1


class OutdatedTests(TabTestCase):
    def test_a_return_produced_before_the_ryczalt_paid_elsewhere_changed_reads_as_outdated(self) -> None:
        """Joined in July: Ryczałt paid's total for the months before is part of P_236, so a return
        produced before it was saved states that ryczałt as still to pay."""
        self.seller.first_month = datetime.date(FORM_YEAR, 7, 1)
        self.seller.save()
        self._issued_in(3)
        self._produce()
        assert views.OUTDATED_RETURN.replace("'", "&#x27;") not in self._page().content.decode()

        Seller.objects.filter(pk=self.seller.pk).update(earlier_ryczalt_paid=D("4800.00"))

        self.assertContains(self._page(), views.OUTDATED_RETURN.replace("'", "&#x27;"))

    def test_a_return_the_seller_lacks_a_detail_for_asks_for_it_and_not_to_delete_the_return(self) -> None:
        """With the detail back, it can be sent as it is."""
        self._issued_in(3)
        self._produce()
        Seller.objects.filter(pk=self.seller.pk).update(residence_postcode="")

        page = self._page().content.decode()

        assert '<p class="notice notice-error">Enter the seller&#x27;s postcode' in page
        assert "Delete this return" not in page

    def test_a_correction_not_sent_that_now_claims_back_over_10_000_says_why(self) -> None:
        """Producing it again would be refused, so it isn't asked for. Once it is deleted, the one filed
        elsewhere is recorded with no balance, not the deleted one's."""
        self._issued_in(3)
        self._produce()
        first = TaxReturn.objects.get()
        self._record({"tax_return": str(first.pk), "filed_on": "2027-03-02"})
        self._produce()
        draft = TaxReturn.objects.exclude(pk=first.pk).get()
        # Of two made at the one frozen moment, neither is the newest.
        TaxReturn.objects.filter(pk=first.pk).update(created_at=first.created_at - datetime.timedelta(days=1))
        self._paid_ryczalt(3, "15000.00")

        page = self._page().content.decode()

        reason = "A correction claiming back more than 10 000 zł needs written reasons. File it in e-Urząd Skarbowy."
        assert f"Delete this return. {reason}" in page
        assert views.OUTDATED_RETURN.replace("'", "&#x27;") not in page
        assert "You can produce it again." not in page
        assert 'id="send-form"' not in page

        self.client.post(reverse("tax_return_delete", kwargs={"pk": draft.pk}))
        self._record({"filed_on": "2027-03-02"})

        recorded = TaxReturn.objects.exclude(pk=first.pk).get()
        assert (recorded.filed_on, recorded.balance) == (datetime.date(2027, 3, 2), None)


class PouczeniaTests(TabTestCase):
    def test_the_pouczenia_open_where_the_years_form_and_the_guide_give_them(self) -> None:
        """The pouczenia open a panel naming the page of the Ministry's PDF of the year's form they are
        on, linking to it open there, and linking to their English for the year in the guide. The two
        years' forms word them differently."""
        self._issued_in(3, year=FORM_YEAR - 1)
        self._issued_in(3)
        guide_url = reverse("guide_chapter", args=["taxes"])

        for year in (FORM_YEAR - 1, FORM_YEAR):
            form = pit28.FORMS[year]
            with self.subTest(year=year):
                page = self._page(year).content.decode()

                assert 'aria-controls="pouczenia-panel"' in page
                assert f"on page {form.pouczenia_page}, the last page," in page
                assert f'<a href="{form.pouczenia_url}" target="_blank" rel="noopener" class="link">' in page
                assert f'<a href="{guide_url}#pouczenia-{year}" target="_blank" class="link">in English</a>' in page

    def test_the_guide_gives_every_forms_pouczenia_in_english(self) -> None:
        """Every year with a form has its section in the guide for the panel to link to, naming the page
        of the form's PDF they are on and linking to it there."""
        guide = self.client.get(reverse("guide_chapter", args=["taxes"]))

        for year, form in pit28.FORMS.items():
            self.assertContains(guide, f'id="pouczenia-{year}"')
            self.assertContains(guide, f'On page {form.pouczenia_page} of the <a href="{form.pouczenia_url}"')


class OppTests(TabTestCase):
    def test_the_return_asks_for_the_1_5_percent_named(self) -> None:
        self._issued_in(3)

        self._produce({"krs": "0009999999", "opp_purpose": "Cel  szczegółowy ", "opp_consent": "on"})

        xml = bytes(TaxReturn.objects.get().xml)
        assert pit28.opp_of(xml) == pit28.Opp(krs="0009999999", purpose="Cel szczegółowy", consent=True)

    def test_the_tab_offers_it_with_the_amount(self) -> None:
        self._issued_in(3)

        page = self._page().content.decode()

        assert 'id="krs"' in page
        assert "72.00" in page

    def test_a_year_with_no_tax_is_not_offered_it(self) -> None:
        page = self._page().content.decode()

        assert 'id="krs"' not in page

    def test_a_krs_number_that_is_not_one_is_refused_on_the_field(self) -> None:
        self._issued_in(3)

        response = self._produce({"krs": "99999"})

        assert refused(response, to=self._url(), field="krs") == "Enter a 10-digit KRS number."
        assert not TaxReturn.objects.exists()
        page = self._page().content.decode()
        assert 'value="99999"' in page

    def test_a_refused_form_keeps_the_consent_as_it_was_typed(self) -> None:
        """On a correction whose return gave consent, a consent taken off and a KRS number mistyped
        come back unticked, not as the corrected return had it."""
        self._issued_in(3)
        self._produce({"krs": "0009999999", "opp_consent": "on"})
        self._record({"tax_return": str(TaxReturn.objects.get().pk), "filed_on": "2027-03-02"})

        self._produce({"krs": "99999"})

        page = self._page().content.decode()
        consent = re.search(r'<input type="checkbox" name="opp_consent"[^>]*>', page)
        assert consent is not None
        assert "checked" not in consent.group()

    def test_a_long_purpose_comes_back_whole(self) -> None:
        """The longest purpose the form takes, refused for the pouczenia left unticked, is drawn
        again as typed, not cut short."""
        self._issued_in(3)
        purpose = "Cel szczegółowy " + "x" * 224

        with today_is(AFTER_IT):
            self.client.post(self._url("tax_return_create"), {"after": "", "krs": "0009999999", "opp_purpose": purpose})

        assert len(purpose) == 240
        assert f'value="{purpose}"' in self._page().content.decode()

    def test_a_purpose_without_a_krs_number_is_refused(self) -> None:
        self._issued_in(3)

        response = self._produce({"opp_purpose": "Cel szczegółowy"})

        assert refused(response, to=self._url(), field="krs") == "Enter the KRS number."
        assert not TaxReturn.objects.exists()


class DownloadTests(TabTestCase):
    def test_the_download_is_the_stored_bytes(self) -> None:
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()

        response = self.client.get(reverse("tax_return_download", kwargs={"pk": tax_return.pk}))

        assert response.content == bytes(tax_return.xml)
        assert response["Content-Disposition"] == f'attachment; filename="PIT-28-5206611611-{FORM_YEAR}.xml"'

    def test_a_return_recorded_by_hand_has_nothing_to_download(self) -> None:
        recorded = self._hand_record()

        assert self.client.get(reverse("tax_return_download", kwargs={"pk": recorded.pk})).status_code == 404


class DeleteTests(TabTestCase):
    def test_a_return_not_filed_is_deleted(self) -> None:
        self._issued_in(3)
        self._produce()

        response = self.client.post(reverse("tax_return_delete", kwargs={"pk": TaxReturn.objects.get().pk}))

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        assert not TaxReturn.objects.exists()

    def test_a_filed_return_is_kept(self) -> None:
        recorded = self._hand_record()

        response = self.client.post(reverse("tax_return_delete", kwargs={"pk": recorded.pk}))

        assert refused(response, to=self._url()) == "Not deleted: this return has been filed."
        assert TaxReturn.objects.exists()

    def test_a_return_with_the_ministry_is_kept(self) -> None:
        self._issued_in(3)
        self._produce()
        TaxReturn.objects.update(state=TaxReturn.State.SENDING, sent_at=timezone.now())

        response = self.client.post(reverse("tax_return_delete", kwargs={"pk": TaxReturn.objects.get().pk}))

        assert refused(response, to=self._url()) == "Not deleted: the Ministry is still processing this return."


class RecordTests(TabTestCase):
    def test_a_year_with_no_return_is_recorded_by_hand(self) -> None:
        response = self._record({"filed_on": "2027-02-20", "upo": "<Potwierdzenie/>"})

        self.assertRedirects(response, self._url(), fetch_redirect_response=False)
        recorded = TaxReturn.objects.get()
        assert recorded.is_recorded_by_hand
        assert recorded.is_filed
        assert recorded.filed_on == datetime.date(2027, 2, 20)
        assert recorded.upo == "<Potwierdzenie/>"
        self.assertContains(self._page(), "Filed 20 Feb.")

    def test_the_produced_return_is_recorded_as_filed(self) -> None:
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()

        self._record({"tax_return": str(tax_return.pk), "filed_on": "2027-03-02", "upo": "<Potwierdzenie/>"})

        stored = TaxReturn.objects.get()
        assert stored.is_filed
        assert stored.filed_on == datetime.date(2027, 3, 2)
        assert bytes(stored.xml) == bytes(tax_return.xml)

    def test_marking_a_hand_record_not_filed_asks_first(self) -> None:
        """The dialog takes it off with no date."""
        self._hand_record()
        page = self._page().content.decode()

        confirm_unrecord(self.client, page, f"The filing date and UPO you entered for {FORM_YEAR} are deleted.")

        assert not TaxReturn.objects.exists()

    def test_marking_a_produced_return_not_filed_keeps_it(self) -> None:
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()
        self._record({"tax_return": str(tax_return.pk), "filed_on": "2027-03-02"})

        self._record({"tax_return": str(tax_return.pk), "unrecord": "1"})

        stored = TaxReturn.objects.get()
        assert stored.state == TaxReturn.State.PRODUCED
        assert stored.filed_on is None

    def test_a_date_before_the_return_was_produced_is_refused(self) -> None:
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()

        response = self._record({"tax_return": str(tax_return.pk), "filed_on": "2027-01-10"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a date from 2 March 2027 to today."
        assert not TaxReturn.objects.get().is_filed

    def test_a_date_still_to_come_is_refused(self) -> None:
        response = self._record({"filed_on": "2027-03-03"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a date from 1 January 2027 to today."
        assert not TaxReturn.objects.exists()

    def test_something_that_is_not_a_date_is_refused(self) -> None:
        response = self._record({"filed_on": "last April"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a valid date."

    def test_no_date_records_nothing_and_says_so(self) -> None:
        """Only Mark as not filed posts no date; Filed elsewhere without one was a slip."""
        response = self._record({"filed_on": "", "upo": "<Potwierdzenie/>"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a valid date."
        assert not TaxReturn.objects.exists()

    def test_a_produced_return_given_no_date_keeps_no_upo(self) -> None:
        self._issued_in(3)
        self._produce()
        tax_return = TaxReturn.objects.get()

        response = self._record({"tax_return": str(tax_return.pk), "filed_on": "", "upo": "<Potwierdzenie/>"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a valid date."
        stored = TaxReturn.objects.get()
        assert stored.state == TaxReturn.State.PRODUCED
        assert stored.upo == ""

    def test_a_year_not_over_offers_no_filed_elsewhere(self) -> None:
        """Its form could only refuse: a return is filed once the year is over."""
        page = self._page(on=datetime.date(FORM_YEAR, 6, 1)).content.decode()

        assert "Filed elsewhere</summary>" not in page
        assert "Filed elsewhere</summary>" in self._page().content.decode()

    def test_a_return_with_the_ministry_is_not_recorded_over(self) -> None:
        self._issued_in(3)
        self._produce()
        # An hour before the moment the record is made at, well inside the day a send may take.
        TaxReturn.objects.update(
            state=TaxReturn.State.SENDING,
            sent_at=datetime.datetime.combine(AFTER_IT, datetime.time(11), tzinfo=POLAND_TZ),
        )

        response = self._record({"tax_return": str(TaxReturn.objects.get().pk), "filed_on": "2027-03-02"})

        assert refused(response, to=self._url()) == "Not recorded: the Ministry is still processing this return."
        assert TaxReturn.objects.get().is_in_flight

    def test_a_return_the_ministry_accepted_is_not_recorded_over(self) -> None:
        self._issued_in(3)
        self._produce()
        TaxReturn.objects.update(state=TaxReturn.State.FILED, reference_number="ref-1", filed_on=AFTER_IT)

        response = self._record({"tax_return": str(TaxReturn.objects.get().pk), "filed_on": ""})

        assert refused(response, to=self._url()) == "Not recorded: the Ministry accepted this return."
        assert TaxReturn.objects.get().is_filed

    def test_a_year_that_gained_a_return_meanwhile_is_not_recorded_twice(self) -> None:
        """The form named no return because the tab held none; another tab produced one since."""
        self._issued_in(3)
        self._produce()

        response = self._record({"filed_on": "2027-03-02", "after": ""})

        assert (
            refused(response, to=self._url())
            == f"Not recorded: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        assert TaxReturn.objects.count() == 1

    def test_a_return_named_by_what_is_not_an_id_is_not_found(self) -> None:
        assert self._record({"tax_return": "not-an-id", "filed_on": "2027-02-20"}).status_code == 404

    def test_a_return_filed_elsewhere_is_filed_once_the_year_is_over(self) -> None:
        response = self._record({"filed_on": "2026-12-31"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a date from 1 January 2027 to today."
        assert not TaxReturn.objects.exists()

    def test_a_correction_filed_elsewhere_is_recorded_beside_the_filed_return(self) -> None:
        """The year's first return was filed; its correction went from e-Urząd Skarbowy too."""
        first = self._hand_record()

        self._record({"filed_on": "2027-03-01", "upo": "<Korekta/>"})

        correction = TaxReturn.objects.exclude(pk=first.pk).get()
        assert correction.is_filed
        assert correction.upo == "<Korekta/>"
        assert TaxReturn.objects.get(pk=first.pk).upo == "<Potwierdzenie/>"
        self.assertContains(self._page(), "Filed elsewhere</summary>")

    def test_a_correction_filed_elsewhere_is_dated_from_the_return_it_corrects(self) -> None:
        first = self._hand_record(datetime.date(FORM_YEAR + 1, 2, 20))

        response = self._record({"filed_on": "2027-02-10"})

        assert refused(response, to=self._url(), field="filed_on") == "Enter a date from 20 February 2027 to today."
        assert list(TaxReturn.objects.all()) == [first]

    def test_a_correction_is_not_dated_before_its_return_filed_again_meanwhile(self) -> None:
        """The date passed against the return as the form read it, filed on 20 February; by the time
        the record takes the lock another tab has recorded that return again, on 1 March, under the
        same id. What is stored under the lock is checked against that."""
        first = self._hand_record(datetime.date(FORM_YEAR + 1, 3, 1))

        with today_is(AFTER_IT):
            refusal = views._record_by_hand(
                self.seller, FORM_YEAR, drawn_beside=str(first.pk), filed_on=datetime.date(FORM_YEAR + 1, 2, 25), upo=""
            )

        assert (
            refusal
            == f"Not recorded: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        assert list(TaxReturn.objects.all()) == [first]

    def test_a_stale_mark_as_not_filed_leaves_a_corrected_return_filed(self) -> None:
        """Another tab produced a correction beside the return this tab shows as filed: Mark as not
        filed from this tab, drawn beside the return, does not unfile it below its correction."""
        self._issued_in(3)
        self._produce()
        first = TaxReturn.objects.get()
        self._record({"tax_return": str(first.pk), "filed_on": "2027-03-02"})
        # A day on, so the correction is the newer, the test clock starting each block at noon.
        later = AFTER_IT + datetime.timedelta(days=1)
        self._produce(on=later)

        response = self._record({"tax_return": str(first.pk), "after": str(first.pk), "unrecord": "1"}, on=later)

        assert (
            refused(response, to=self._url())
            == f"Not recorded: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        assert TaxReturn.objects.get(pk=first.pk).is_filed

    def test_nothing_is_recorded_by_hand_beside_a_draft(self) -> None:
        """A return produced and not filed is the one the form names; one filed in e-Urząd
        Skarbowy instead is recorded once the draft is deleted."""
        self._issued_in(3)
        self._produce()

        response = self._record({"filed_on": "2027-03-02"})

        assert (
            refused(response, to=self._url())
            == f"Not recorded: PIT-28 for {FORM_YEAR} has changed since you opened this page. Check it and try again."
        )
        self.assertContains(self._page(), "Filed elsewhere</summary>")

    def test_another_users_taxpayer_cannot_be_recorded_against(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._record({"filed_on": "2027-02-20"}).status_code == 404
        assert not TaxReturn.objects.exists()


class OverviewTests(TabTestCase):
    def _overview(self) -> str:
        with today_is(AFTER_IT):
            return self.client.get(
                reverse("obligations", kwargs={"pk": self.seller.pk, "year": FORM_YEAR})
            ).content.decode()

    def test_the_return_is_produced_on_its_tab(self) -> None:
        self._issued_in(3)

        page = self._overview()

        assert f'href="{self._url()}" class="mt-3 btn btn-secondary">Produce the file</a>' in page
        assert "return-dialog" not in page

    def test_a_produced_return_is_filed_from_its_tab(self) -> None:
        self._issued_in(3)
        self._produce()

        page = self._overview()

        assert "Produced " in page
        assert "not filed." in page
        assert ">File it</a>" in page

    def test_the_day_produced_is_polish(self) -> None:
        """Half past midnight in Warsaw is the day before in UTC, which the server keeps."""
        self._issued_in(3)
        self._produce()
        TaxReturn.objects.update(produced_at=datetime.datetime(FORM_YEAR + 1, 3, 2, 0, 30, tzinfo=POLAND_TZ))

        assert "Produced 2 Mar 2027" in self._overview()

    def test_a_filed_return_says_when(self) -> None:
        self._hand_record()

        page = self._overview()

        assert "Filed 20 Feb 2027." in page
        assert f'href="{self._url()}" class="mt-3 btn btn-secondary">Produce the file</a>' not in page

    def test_the_years_with_a_return_are_offered(self) -> None:
        TaxReturn.objects.create(
            seller=self.seller, year=2019, state=TaxReturn.State.FILED, filed_on=datetime.date(2020, 4, 1)
        )

        self.assertContains(self._page(), reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": 2019}))


class CorrectionDueTests(TabTestCase):
    """A filed return the year no longer comes to: a correction is due, and only then."""

    # The day after the return was filed, when what changes since is recorded and corrected.
    SINCE = AFTER_IT + datetime.timedelta(days=1)

    def setUp(self) -> None:
        super().setUp()

        # March's ryczałt is 4 800, 4 000 of it paid, so the return leaves 800 to pay.
        self._issued_in(3)
        self._paid_ryczalt(3, "4000.00")
        self.filed = self._file()

    def _file(self, data: dict[str, str] | None = None, *, on: datetime.date = AFTER_IT) -> TaxReturn:
        """Produce the year's return, or its correction, and record it as filed the same day."""
        self._produce(data, on=on)
        produced = TaxReturn.objects.filter(state=TaxReturn.State.PRODUCED).get()
        self._record({"tax_return": str(produced.pk), "filed_on": on.isoformat()}, on=on)
        produced.refresh_from_db()
        assert produced.is_filed

        return produced

    def _deadline(self, kind: obligations.DeadlineKind = obligations.DeadlineKind.RETURN) -> obligations.Deadline:
        return next(each for each in self._schedule().deadlines if each.kind is kind)

    def _overview(self) -> str:
        with today_is(AFTER_IT):
            page = self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": FORM_YEAR}))

        return " ".join(page.content.decode().split())

    def _month(self, number: int) -> str:
        with today_is(AFTER_IT):
            page = self.client.get(reverse("month", kwargs={"pk": self.seller.pk, "year": FORM_YEAR, "month": number}))

        return " ".join(page.content.decode().split())

    def _pay_return(self, amount: str) -> None:
        TaxPayment.objects.create(seller=self.seller, settles_year=FORM_YEAR, paid_on=AFTER_IT, amount=D(amount))

    def _settle(self, months: Iterable[obligations.Month]) -> None:
        """Record the DRA and the składki of each as done, paid once the year is over."""
        for month in months:
            ContributionDeclaration.objects.create(seller=self.seller, month=month.date, filed_on=AFTER_IT)
            ContributionPayment.objects.create(
                seller=self.seller, covers=month.date, paid_on=AFTER_IT, social=D(9000), health=D(1000)
            )

    def test_an_unchanged_year_needs_none(self) -> None:
        assert self._deadline().is_settled
        assert "The year changed" not in self._overview()
        assert "The year changed" not in self._page().content.decode()

    def test_revenue_added_since_needs_one(self) -> None:
        self._issued_in(6, days="1")

        deadline = self._deadline()

        assert deadline.what == f"PIT-28 correction for {FORM_YEAR}"
        assert (deadline.is_settled, deadline.corrects) == (False, str(self.filed.pk))
        assert deadline.amount == D(480)

    def test_the_filed_balance_stays_due_beside_it(self) -> None:
        self._issued_in(6, days="1")

        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).amount == D(800)

    def test_the_tab_and_the_overview_ask_for_it(self) -> None:
        self._issued_in(6, days="1")

        for page in (self._overview(), " ".join(self._page().content.decode().split())):
            assert (
                'The year changed after it was filed. File a correction. <span class="money">480.00</span> more to pay.'
            ) in page
        assert "due now" in self._overview()
        assert "Correct the PIT-28</a>" in self._overview()
        tab = self._page().content.decode()
        assert 'class="btn btn-primary" data-opens="correction-dialog"' in tab
        assert "Filed elsewhere</summary>" in tab

    def test_contributions_recorded_since_lower_what_is_to_pay(self) -> None:
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1000.00", health="0.00")

        assert self._deadline().amount == D(-120)
        assert '<span class="money">120.00</span> less to pay.' in self._overview()

    def test_a_correction_that_changes_a_refund_says_what_comes_back(self) -> None:
        """Nothing is to pay on either side of it."""
        TaxReturn.objects.all().delete()
        self._paid_ryczalt(4, "2000.00")
        self._file()
        self._issued_in(6, days="1")

        assert self._deadline().amount == D(480)
        assert '<span class="money">480.00</span> less to get back.' in self._overview()
        assert ical.stated(self._deadline()).endswith(" 480.00 PLN less to get back.")

        self.contract.invoices.filter(period_end__month=6).delete()
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1000.00", health="0.00")

        assert '<span class="money">120.00</span> more to get back.' in self._overview()

    def test_revenue_moved_between_months_needs_one_that_changes_no_payment(self) -> None:
        self.contract.invoices.all().delete()
        self._issued_in(4)

        assert self._deadline().corrects
        assert self._deadline().amount == 0
        assert "File a correction.</p>" in self._overview()

    def test_a_payment_made_before_the_filing_and_recorded_since_needs_one(self) -> None:
        """The return states what was paid before it (P_236), and so asks for this money again."""
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR + 1, 2, 1),
            amount=D(800),
        )

        assert self._deadline().amount == D(-800)

    def test_a_payment_taken_off_since_needs_one(self) -> None:
        TaxPayment.objects.all().delete()

        assert self._deadline().amount == D(4000)

    def test_paying_what_the_return_left_needs_none(self) -> None:
        self._pay_return("800.00")

        assert self._deadline().is_settled

    def test_a_month_paid_after_the_filing_needs_none(self) -> None:
        """It paid what the return states, so nothing in the return is wrong."""
        with today_is(self.SINCE):
            TaxPayment.objects.create(
                seller=self.seller, covers=datetime.date(FORM_YEAR, 3, 1), paid_on=self.SINCE, amount=D(800)
            )

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_month_paid_the_day_the_return_was_filed_needs_none(self) -> None:
        """Paid while the return waited for its UPO, so recorded on the month and not the year."""
        with now_is(datetime.datetime.combine(AFTER_IT, datetime.time(15), tzinfo=POLAND_TZ)):
            TaxPayment.objects.create(
                seller=self.seller, covers=datetime.date(FORM_YEAR, 3, 1), paid_on=AFTER_IT, amount=D(800)
            )

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).is_settled

    def _paid_on_the_filing_day(self, amount: str, *, hour: int) -> TaxPayment:
        """A payment for March made the day the return is produced and filed, recorded at `hour` that day."""
        with now_is(datetime.datetime.combine(AFTER_IT, datetime.time(hour), tzinfo=POLAND_TZ)):
            return TaxPayment.objects.create(
                seller=self.seller, covers=datetime.date(FORM_YEAR, 3, 1), paid_on=AFTER_IT, amount=D(amount)
            )

    def test_a_payment_the_return_took_off_recorded_again_needs_none(self) -> None:
        """Taken off by mistake and entered as it was, it is still what the return states as paid."""
        TaxReturn.objects.all().delete()
        payment = self._paid_on_the_filing_day("300.40", hour=1)
        self._file()
        payment.delete()
        self._paid_on_the_filing_day("300.40", hour=22)

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).amount == D(500)

        self._paid_on_the_filing_day("200.00", hour=23)

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).amount == D(300)

    def test_two_payments_recorded_again_beside_a_larger_one_need_none(self) -> None:
        """The two are what the return states, though the larger one alone would fit it too."""
        TaxReturn.objects.all().delete()
        payments = [self._paid_on_the_filing_day(amount, hour=1) for amount in ("500.00", "300.00")]
        self._file()
        for payment in payments:
            payment.delete()
        for amount in ("500.00", "300.00", "600.00"):
            self._paid_on_the_filing_day(amount, hour=22)

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_payment_the_return_took_off_recorded_again_at_another_amount_needs_one(self) -> None:
        TaxReturn.objects.all().delete()
        payment = self._paid_on_the_filing_day("300.00", hour=1)
        self._file()
        payment.delete()
        self._paid_on_the_filing_day("350.00", hour=22)

        assert self._deadline().corrects
        assert obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_payment_made_later_does_not_stand_in_for_one_the_return_took_off(self) -> None:
        """The return cannot have taken off a payment made after it was produced."""
        TaxPayment.objects.all().delete()
        with today_is(self.SINCE):
            TaxPayment.objects.create(
                seller=self.seller, covers=datetime.date(FORM_YEAR, 3, 1), paid_on=self.SINCE, amount=D(4000)
            )

        assert self._deadline().amount == D(4000)
        assert obligations.needs_correction(self.seller, FORM_YEAR)

    def test_contributions_paid_in_the_next_year_need_none(self) -> None:
        """December's składki paid in January and the health settlement paid in spring come off the
        year they were paid in."""
        for paid_on, of in (
            (datetime.date(FORM_YEAR + 1, 1, 20), {"covers": datetime.date(FORM_YEAR, 12, 1)}),
            (datetime.date(FORM_YEAR + 1, 4, 20), {"settles_year": FORM_YEAR}),
            (datetime.date(FORM_YEAR + 1, 5, 20), {"settles_year": FORM_YEAR}),
        ):
            ContributionPayment.objects.create(seller=self.seller, paid_on=paid_on, social=D(1000), health=D(500), **of)

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_wakacje_month_granted_since_needs_none(self) -> None:
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(FORM_YEAR, 11, 1))

        assert self._deadline().is_settled

    def test_a_year_with_grosze_everywhere_needs_none(self) -> None:
        TaxReturn.objects.all().delete()
        self._issued_in(5, days="9.37", price="1033.33", mid="4.3219")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1773.45", health="831.13")
        self._paid_ryczalt(5, "1234.50")
        self._file()

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_year_partly_handled_elsewhere_needs_one_only_once_it_changes(self) -> None:
        TaxReturn.objects.all().delete()
        self.seller.first_month = datetime.date(FORM_YEAR, 7, 1)
        self.seller.earlier_ryczalt_paid = D("700.55")
        self.seller.save()
        self._file()

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

        self.seller.earlier_ryczalt_paid = D("800.00")
        self.seller.save()

        assert self._deadline().amount == D(-99)
        assert obligations.needs_correction(self.seller, FORM_YEAR)

    def test_a_start_date_moved_past_empty_months_needs_none(self) -> None:
        """January's ryczałt is then left out rather than stated as nothing."""
        self.seller.business_started_on = datetime.date(FORM_YEAR, 2, 10)
        self.seller.save()

        assert self._deadline().is_settled

    def test_the_sellers_details_and_the_opp_need_none(self) -> None:
        """What is stated as it was on the day of filing, or chosen then, is no figure of the year."""
        self._file({"krs": "0000123456"}, on=self.SINCE)
        self.seller.residence_building = ""
        self.seller.save()

        assert self._deadline().is_settled

    def test_a_return_recorded_by_hand_is_not_compared(self) -> None:
        TaxReturn.objects.all().delete()
        self._hand_record()
        self._issued_in(6, days="1")

        assert self._deadline().is_settled

    def test_a_correction_produced_and_not_filed_keeps_it_due(self) -> None:
        self._issued_in(6, days="1")
        self._produce(on=self.SINCE)

        overview = self._overview()

        assert self._deadline().corrects == str(self.filed.pk)
        assert "Filed 2 Mar 2027. Correction produced 3 Mar 2027, not filed." in overview
        assert "The year changed" not in overview
        assert "The year changed" not in self._page().content.decode()

    def test_filing_the_correction_settles_it_and_leaves_the_rest_to_pay(self) -> None:
        self._pay_return("800.00")
        self._issued_in(6, days="1")

        self._file(on=self.SINCE)

        assert self._deadline().is_settled
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).amount == D(480)

    def test_a_correction_below_what_was_paid_says_how_much_was_overpaid(self) -> None:
        self._pay_return("800.00")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1000.00", health="0.00")

        self._file(on=self.SINCE)

        assert '<span class="money">120.00</span> overpaid.' in self._overview()

    def _issued_at_8_5(self, number: int) -> None:
        invoice = self._issued_in(number, days="1")
        invoice.ryczalt_rate = D("8.5")
        invoice.save()

    def test_a_second_rate_added_since_is_corrected_here(self) -> None:
        """4 000 zł at 8.5% are 340 zł more, left to pay once the correction is filed. The 800 zł the first
        return left are paid."""
        self._pay_return("800.00")
        self._issued_at_8_5(6)

        deadline = self._deadline()
        assert (deadline.corrects, deadline.amount) == (str(self.filed.pk), D(340))
        assert "Produce a correction on the year's PIT-28 tab" in deadline.note
        assert [month.month for month in self._schedule().months if month.awaits_correction] == [6]
        assert "Correct the PIT-28</a>" in self._month(6)
        assert obligations.needs_correction(self.seller, FORM_YEAR)

        correction = self._file(on=self.SINCE)

        xml = bytes(correction.xml)
        pit28.validate(xml)
        assert pit28.purpose_of(xml) == pit28.Purpose.CORRECTION
        stated = dict(pit28.positions_of(xml))
        assert (stated["P_215"], stated["P_217"], stated["P_232"]) == ("340.00", "4800.00", "5140")
        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).amount == D(340)

        self._pay_return("340.00")

        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).is_settled

    def test_a_year_that_cannot_be_stated_any_longer_is_corrected_elsewhere(self) -> None:
        self._below_nothing()

        deadline = self._deadline()
        assert (deadline.corrects, deadline.amount) == (str(self.filed.pk), 0)
        assert "File a correction in e-Urząd Skarbowy and record it on the year's PIT-28 tab" in deadline.note
        assert "Produce" not in deadline.note
        assert "The year changed after it was filed. File a correction in e-Urząd Skarbowy." in self._overview()
        tab = self._page().content.decode()
        assert "Przychód at 17% for 2026 is negative." in tab
        assert "file any correction in e-Urząd Skarbowy." in tab
        assert 'data-opens="correction-dialog" disabled>' in tab
        assert "Filed elsewhere</summary>" in tab

        self._record({"filed_on": self.SINCE.isoformat()}, on=self.SINCE)

        assert TaxReturn.objects.count() == 2
        assert self._deadline().is_settled

    def test_a_correction_produced_before_that_is_deleted_and_filed_elsewhere(self) -> None:
        self._issued_in(6, days="1")
        self._produce(on=self.SINCE)
        self._below_nothing()

        assert "not filed. Delete it and file a correction in e-Urząd Skarbowy." in self._overview()
        assert "If not, delete it, file a correction in e-Urząd Skarbowy and record it there" in self._deadline().note

    def test_a_correction_that_may_have_arrived_is_not_filed_a_second_time_elsewhere(self) -> None:
        self._issued_in(6, days="1")
        self._produce(on=self.SINCE)
        TaxReturn.objects.filter(state=TaxReturn.State.PRODUCED).update(may_have_arrived=True)
        self._below_nothing()

        note = self._deadline().note

        assert "may be filed already: check the year's PIT-28 tab before filing another" in note
        assert "File a correction in" not in note
        assert "Delete it" not in self._overview()

    def test_a_correction_waits_for_an_invoice_short_of_its_pln_figure(self) -> None:
        self._issued_in(6, days="1")
        july = self._issued_in(7, days="1")
        Invoice.objects.filter(pk=july.pk).update(revenue_pln=None, currency="XYZ")

        note = self._deadline().note

        assert "Don't file it yet: an invoice has no PLN amount." in note
        assert "Produce a correction" not in note

    def test_a_year_at_several_rates_filed_elsewhere_needs_none(self) -> None:
        """A return recorded by hand states no figure to compare. What it leaves to pay is worked out
        here and typed when it is paid."""
        TaxReturn.objects.all().delete()
        self._issued_at_8_5(6)
        self._record({"filed_on": self.SINCE.isoformat()}, on=self.SINCE)
        self._issued_in(7, days="1")

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        payment = self._deadline(obligations.DeadlineKind.RETURN_PAYMENT)
        assert payment.asks_amount
        assert payment.amount == self._schedule().annual_tax - 4000
        assert "Settled in PIT-28." in self._month(6)

        self._pay_return("1140.00")

        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT).is_settled
        assert "The year changed" not in self._overview()

    def test_a_month_that_rose_goes_into_the_correction(self) -> None:
        self._issued_in(6, days="1")

        june, march = self._month(6), self._month(3)

        assert "Changed after the PIT-28 was filed." in june
        assert "Correct the PIT-28</a>" in june
        assert '<span class="chip chip-due">PIT-28 correction</span>' in june
        assert '<span class="chip chip-due">PIT-28 correction</span>' not in march
        assert "Settled in PIT-28." in march
        assert "Correct the PIT-28</a>" not in march
        assert "Ryczałt to correct in PIT-28" in ical.month_note(self._schedule().months[5])

    def test_a_paid_month_that_rose_goes_into_the_correction(self) -> None:
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(FORM_YEAR, 3, 1),
            paid_on=datetime.date(FORM_YEAR, 4, 20),
            amount=D(800),
        )
        self._issued_in(3, days="1")

        march = self._month(3).replace("\xa0", " ")

        assert "Changed after the PIT-28 was filed." in march
        assert 'New total: <span class="money">5 280.00</span>.</p>' in march

    def test_a_paid_month_that_fell_goes_into_the_correction(self) -> None:
        self._contributed(datetime.date(FORM_YEAR, 3, 20), social="10000.00", health="0.00")

        march = self._month(3)

        assert self._schedule().months[2].tax == D(3600)
        assert '<span class="chip chip-due">PIT-28 correction</span>' in march
        assert "Changed after the PIT-28 was filed." in march
        assert "Overpaid by" in march

    def test_an_unpaid_month_that_fell_to_nothing_goes_into_the_correction(self) -> None:
        self._issued_in(6, days="1")
        self._file(on=self.SINCE)
        self.contract.invoices.filter(period_end__month=6).delete()

        june = self._month(6)

        assert '<span class="chip chip-due">PIT-28 correction</span>' in june
        assert "Changed after the PIT-28 was filed." in june
        assert "Nothing to pay." not in june

    def test_next_due_does_not_call_the_month_settled(self) -> None:
        self._issued_in(6, days="1")
        self._settle([month for month in self._schedule().months if month.month != 6])

        assert "settled in PIT-28" not in self._overview()
        assert '<div class="text-sm mt-1 text-subtle">PIT-28 correction</div>' in self._overview()

    def test_the_dashboard_and_next_due_do_not_call_a_changed_month_paid(self) -> None:
        # The dashboard lists the earliest month left open, which this makes March.
        self.seller.first_month = datetime.date(FORM_YEAR, 1, 1)
        self.seller.save()
        self._issued_in(3, days="1")
        self._settle([month for month in self._schedule().months if month.month != 3])
        with today_is(AFTER_IT):
            home = self.client.get(reverse("index"))

        for page in (self._overview(), " ".join(home.content.decode().split())):
            assert (
                '<div class="label">Ryczałt</div> <div class="text-sm mt-1 text-subtle">PIT-28 correction</div>' in page
            )

    def test_the_overview_does_not_call_every_month_settled(self) -> None:
        self._settle(self._schedule().months)
        settled = f"Every month of {FORM_YEAR} is settled."
        assert settled in self._overview()

        self._issued_in(6, days="1")

        assert settled not in self._overview()

    def test_the_dashboard_lists_it_as_due_now(self) -> None:
        self._issued_in(6, days="1")
        with today_is(AFTER_IT):
            taxes = dashboard.taxes_due(self.user, AFTER_IT)

        assert taxes is not None
        (due,) = [date for date in taxes.dates if date.what == f"PIT-28 correction for {FORM_YEAR}"]
        assert (due.on, due.due_now, due.late_days) == (AFTER_IT, True, 0)

    def test_an_older_year_is_opened_again(self) -> None:
        """Its schedule is not read once it is done, so its totals say whether it changed."""
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

        self._issued_in(6, days="1")

        assert obligations.needs_correction(self.seller, FORM_YEAR)

    def test_the_bell_keys_it_by_the_return_it_corrects(self) -> None:
        self._issued_in(6, days="1")
        with today_is(AFTER_IT):
            lines = notifications.current(self.user, AFTER_IT)

        key = f"return:{self.seller.pk}:{FORM_YEAR}:correction-{self.filed.pk}"
        (line,) = [each for each in lines if each.key == key]
        assert (line.url, line.due, line.due_now) == (self._url(), AFTER_IT, True)
        assert line.note == "The year changed after it was filed. File a correction now. 480.00 PLN more to pay."

    def test_the_feed_renames_the_same_event(self) -> None:
        def event() -> str:
            with today_is(AFTER_IT):
                feed = ical.export_user_calendar(self.user, "https://wad.test", time_off=False, deadlines=True)
            blocks = feed.replace("\r\n ", "").split("BEGIN:VEVENT")

            return next(block for block in blocks if f"-pit-28-for-{FORM_YEAR}@" in block)

        assert f"PIT-28 for {FORM_YEAR}" in event()

        self._issued_in(6, days="1")

        assert f"PIT-28 correction for {FORM_YEAR}" in event()


class EarlyReturnTests(TabTestCase):
    """A return filed before December's ryczałt is due, 20 January: that ryczałt stays due on its own
    date, and paying it pays part of what the return left rather than changing the year."""

    FILED = datetime.date(FORM_YEAR + 1, 1, 5)
    PAID = datetime.date(FORM_YEAR + 1, 1, 18)

    def setUp(self) -> None:
        super().setUp()

        # 4 800 each for November and December, neither paid, so the return leaves 9 600 to pay.
        with today_is(self.FILED):
            self._issued_in(11)
            self._issued_in(12)
        self._produce(on=self.FILED)
        self.filed = TaxReturn.objects.get()
        self._record({"tax_return": str(self.filed.pk), "filed_on": self.FILED.isoformat()}, on=self.FILED)
        self.filed.refresh_from_db()
        assert self.filed.is_filed
        assert self.filed.balance == D(9600)

    def _on(self, day: datetime.date) -> obligations.Schedule:
        return obligations.schedule(self.seller, FORM_YEAR, frozenset(), today=day)

    def _december(self, day: datetime.date) -> obligations.Obligation:
        return self._on(day).months[-1].obligations[0]

    def _deadline(self, kind: obligations.DeadlineKind, day: datetime.date) -> obligations.Deadline:
        return next(each for each in self._on(day).deadlines if each.kind is kind)

    def _pay_december(self, on: datetime.date) -> None:
        # In the afternoon, as the return is produced earlier the same day.
        with now_is(datetime.datetime.combine(on, datetime.time(15), tzinfo=POLAND_TZ)):
            self.client.post(
                reverse(
                    "payments_record",
                    kwargs={"pk": self.seller.pk, "year": FORM_YEAR, "month": 12, "kind": "ryczalt"},
                ),
                {"paid_on": on.isoformat()},
            )
        assert TaxPayment.objects.filter(covers=datetime.date(FORM_YEAR, 12, 1), paid_on=on).exists()

    def _pay_return(self, on: datetime.date) -> None:
        with today_is(on):
            self.client.post(
                reverse("return_payment_record", kwargs={"pk": self.seller.pk, "year": FORM_YEAR}),
                {"paid_on": on.isoformat()},
            )
        assert TaxPayment.objects.filter(settles_year=FORM_YEAR, paid_on=on).exists()

    def test_decembers_ryczalt_paid_by_its_date_needs_no_correction(self) -> None:
        """Paid the day the return was filed, or later and on its own date at the latest."""
        for paid_on in (self.FILED, self.PAID, datetime.date(FORM_YEAR + 1, 1, 20)):
            with self.subTest(paid_on=paid_on):
                self._pay_december(paid_on)

                for day in (paid_on, AFTER_IT):
                    assert self._deadline(obligations.DeadlineKind.RETURN, day).is_settled
                    assert not self._on(day).awaits_correction
                    assert not self._december(day).is_payable
                    # November's is what is left of the return.
                    assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT, day).amount == D(4800)
                assert not obligations.needs_correction(self.seller, FORM_YEAR)
                TaxPayment.objects.all().delete()

    def test_a_correction_filed_after_it_takes_it_off_once(self) -> None:
        self._pay_december(self.PAID)
        self._issued_in(6, days="1")
        corrected_on = datetime.date(FORM_YEAR + 1, 1, 25)
        assert self._deadline(obligations.DeadlineKind.RETURN, corrected_on).amount == D(480)

        self._produce(on=corrected_on)
        correction = TaxReturn.objects.get(state=TaxReturn.State.PRODUCED)
        self._record({"tax_return": str(correction.pk), "filed_on": corrected_on.isoformat()}, on=corrected_on)

        assert self._deadline(obligations.DeadlineKind.RETURN, corrected_on).is_settled
        assert self._deadline(obligations.DeadlineKind.RETURN_PAYMENT, corrected_on).amount == D(5280)

    def test_paying_the_whole_return_first_leaves_december_nothing_to_pay(self) -> None:
        assert self._december(self.PAID).is_payable

        self._pay_return(self.PAID)

        assert self._december(self.PAID).settled_in_return
        assert self._deadline(obligations.DeadlineKind.RETURN, self.PAID).is_settled

    def test_a_refund_leaves_december_due_by_its_date(self) -> None:
        TaxReturn.objects.update(balance=D(-100))

        assert self._december(self.PAID).is_payable

    def test_a_refund_leaves_december_listed_until_its_date_with_all_else_done(self) -> None:
        """On the dashboard and the bell, as its own page asks for it."""
        for year in range(FORM_YEAR, FORM_YEAR + 3):
            self.publisher.add_country_year(POLAND, year)
        self.seller.first_month = datetime.date(FORM_YEAR, 1, 1)
        self.seller.save()
        TaxReturn.objects.all().delete()
        for month in self._on(self.FILED).months:
            assert month.social is not None
            ContributionDeclaration.objects.create(seller=self.seller, month=month.date, filed_on=self.FILED)
            ContributionPayment.objects.create(
                seller=self.seller,
                covers=month.date,
                paid_on=self.FILED,
                social=month.social.total,
                health=month.health,
            )
        self._paid_ryczalt(11, "9700.00")
        self._produce(on=self.FILED)
        refund = TaxReturn.objects.get()
        self._record({"tax_return": str(refund.pk), "filed_on": self.FILED.isoformat()}, on=self.FILED)
        assert refund.balance is not None
        assert refund.balance < 0

        def listed(day: datetime.date) -> tuple[bool, bool]:
            taxes = dashboard.taxes_due(self.user, day)
            assert taxes is not None
            return (
                (FORM_YEAR, 12) in [(due.month.year, due.month.month) for due in taxes.months],
                any(
                    line.key.startswith(f"month:{self.seller.pk}:{FORM_YEAR}-12:")
                    for line in notifications.current(self.user, day)
                ),
            )

        due_on = datetime.date(FORM_YEAR + 1, 1, 20)
        for day in (self.PAID, due_on):
            assert self._december(day).is_payable
            assert listed(day) == (True, True), day
        assert listed(due_on + datetime.timedelta(days=1)) == (False, False)

        self._pay_december(self.PAID)

        assert listed(self.PAID) == (False, False)

    def test_december_changed_before_its_date_states_what_is_due(self) -> None:
        """It is still paid on its own, so Next due gives its new amount and not the correction alone."""
        with today_is(self.PAID):
            self._issued_in(12, days="1")
        self.seller.first_month = datetime.date(FORM_YEAR, 12, 1)
        self.seller.save()

        with today_is(self.PAID):
            page = self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": FORM_YEAR}))

        assert self._december(self.PAID).awaits_correction
        assert '<div class="label">Ryczałt</div> <div class="money text-sm mt-1">5 280.00</div>' in " ".join(
            page.content.decode().replace("\xa0", " ").split()
        )


def test_a_seller_names_what_pit28_needs_of_it() -> None:
    seller = Seller(nip="5206611611", first_name="Tomasz", last_name="Sarniecki", kod_urzedu="0225")

    assert seller.missing_for_pit28 == [
        "date of birth",
        "województwo",
        "powiat",
        "gmina",
        "house number",
        "town",
        "postcode",
    ]
