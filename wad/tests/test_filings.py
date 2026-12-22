"""A JPK_EWP as a document that was produced, rather than a download that left no trace.

Kept for the same reason an invoice's XML is kept. The register is rebuilt from invoices every
time it is read, so the file produced one May is not necessarily the file the same code renders
two years later - and what was filed has to stay reproducible.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import itertools
from typing import TYPE_CHECKING
from unittest import mock

from django.contrib.auth.models import User
from django.urls import reverse
from lxml import etree

from wad import dashboard, ical, notifications, obligations
from wad.calendar_utils import POLAND_TZ, today_in_poland
from wad.models import RISING_RATE, RYCZALT_RATE, ContributionPayment, Filing, Invoice, RegisterEntry, TaxReturn
from wad.submission import claim_for_sending
from wad.templatetags.money import money
from wad.tests.clock import now_is, today_is
from wad.tests.factories import store_correction
from wad.tests.http import NBP_API, no_network
from wad.tests.pages import button_disabled, refused
from wad.tests.taxpayer import YEAR, TaxpayerTestCase
from wad.tests.test_pit28 import AFTER_IT, FORM_YEAR, ReturnTestCase

if TYPE_CHECKING:
    import contextlib

D = decimal.Decimal

TODAY = today_in_poland()

# The day after YEAR + 1 is over, the first on which a file for it can be generated.
AFTER_NEXT_YEAR = datetime.date(YEAR + 2, 1, 1)


def _claimed_on_first_read(check: str, filing: Filing) -> contextlib.AbstractContextManager[object]:
    """Answer the view's first reading of `check` as it stood, with the file claimed for the
    gateway straight after: the moment another request sends it."""
    stood = getattr(Filing, check).fget
    readings = itertools.count()

    def reading() -> bool:
        if next(readings) == 0:
            answer = stood(filing)
            claim_for_sending(Filing.objects.get(pk=filing.pk))
            return answer

        return stood(Filing.objects.get(pk=filing.pk))

    return mock.patch.object(Filing, check, new_callable=mock.PropertyMock, side_effect=reading)


class FilingTestCase(TaxpayerTestCase):
    def _produce(self, year: int = YEAR):  # noqa: ANN202
        return self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": year}))

    def _list_url(self, year: int = YEAR) -> str:
        return reverse("filing_list", kwargs={"pk": self.seller.pk, "year": year})

    def _page(self, year: int = YEAR):  # noqa: ANN202
        return self.client.get(reverse("filing_list", kwargs={"pk": self.seller.pk, "year": year}))

    def _record_filed(self, filing: Filing, filed_on: datetime.date = TODAY):  # noqa: ANN202
        return self.client.post(reverse("filing_record", kwargs={"pk": filing.pk}), {"filed_on": filed_on.isoformat()})


class RefusedFilingTests(FilingTestCase):
    def test_a_refused_date_comes_back_in_the_fold_holding_what_was_typed(self) -> None:
        """Filed elsewhere is folded under the send form; the refused date is drawn in it, and the
        fold opens on it (static/js/ui.js) rather than the message going to a notice."""
        self._issued(3)
        self._produce()
        typed = (TODAY + datetime.timedelta(days=3)).isoformat()

        self.client.post(reverse("filing_record", kwargs={"pk": Filing.objects.get().pk}), {"filed_on": typed})

        page = self._page().content.decode()
        assert f'value="{typed}"' in page
        assert 'id="filed_on-error"' in page

    def test_what_was_typed_is_drawn_only_on_the_year_it_was_typed_on(self) -> None:
        """Another tab opening another year's file, with fields of the same ids, is not filled in."""
        record = self._issued(12)
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.1000")
        self._produce()
        with today_is(AFTER_NEXT_YEAR):
            self._produce(YEAR + 1)
        typed = (TODAY + datetime.timedelta(days=3)).isoformat()

        self.client.post(reverse("filing_record", kwargs={"pk": Filing.objects.get(year=YEAR).pk}), {"filed_on": typed})

        other = self._page(YEAR + 1).content.decode()
        assert f'value="{typed}"' not in other
        assert 'id="filed_on-error"' not in other
        assert "Enter a date from" in other

    def test_a_file_its_schema_refuses_is_logged_without_what_it_holds(self) -> None:
        """A date of birth the schema does not take: the validator's message quotes it, so the
        log names the element it refused, not what it held, and the page where to look."""
        self._issued(3)
        self.seller.date_of_birth = datetime.date(1850, 1, 1)
        self.seller.save()

        with self.assertLogs("wad.views", level="ERROR") as logs:
            response = self._produce()

        said = refused(response, to=self._list_url())
        assert said == (
            "Not produced: some of the seller's details are in a form the file does not accept. "
            "Check them on the seller's page."
        )
        (record,) = logs.records
        assert record.getMessage() == f"A JPK_EWP for seller {self.seller.pk} failed its schema at DataUrodzenia"
        assert record.exc_info is None
        assert "1850" not in said
        assert "1850" not in record.getMessage()
        assert not Filing.objects.exists()

    def test_producing_a_year_keeps_the_bytes_and_what_identifies_them(self) -> None:
        self._issued(3)

        response = self._produce()

        filing = Filing.objects.get()
        self.assertRedirects(response, self._list_url())
        assert filing.year == YEAR
        assert filing.xml_sha256 == hashlib.sha256(bytes(filing.xml)).hexdigest()
        assert filing.revenue == D("40000.00")
        assert filing.entry_count == 1
        assert not filing.is_filed

    def test_the_stored_bytes_are_the_file_that_was_checked(self) -> None:
        """Parsed rather than pattern-matched, so a file that is not XML fails here."""
        self._issued(3)
        self._produce()

        root = etree.fromstring(bytes(Filing.objects.get().xml))

        assert etree.QName(root).localname == "JPK"

    def test_a_year_short_a_row_stores_nothing_and_names_the_invoice(self) -> None:
        """An invoice whose PLN figure cannot be established is revenue the file would be
        silently missing, so nothing is stored and the invoice is named. NBP is off the air
        here, or the gap would simply be filled on the way - the test below."""
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(revenue_pln=None)
        self.publisher.unreachable(NBP_API)

        with self.assertLogs("wad.invoicing", level="WARNING"):
            response = self._produce()

        assert refused(response, to=self._list_url()) == f"Not produced: no PLN figure yet for {record.number}."
        assert not Filing.objects.exists()

    def test_a_figure_that_can_still_be_established_is_filled_in_on_the_way(self) -> None:
        """Producing the file fills the same gaps the register page does when it is read, so a
        conversion NBP was down for does not stay missing once NBP is back."""
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(revenue_pln=None)

        response = self._produce()

        assert response.status_code == 302
        assert Filing.objects.get().entry_count == 1

    def test_a_taxpayer_missing_its_identity_stores_nothing(self) -> None:
        self._issued(3)
        self.seller.date_of_birth = None
        self.seller.save()

        response = self._produce()

        assert "date of birth" in refused(response, to=self._list_url())
        assert not Filing.objects.exists()

    def test_a_year_is_checked_and_kept_with_the_network_refused(self) -> None:
        """JPK_EWP(4) and the documents it imports are read from their stored copies, and
        the Ministry serves them to Polish addresses alone."""
        self._issued(3)

        with no_network():
            response = self._produce()

        assert response.status_code == 302
        assert Filing.objects.exists()

    def test_a_year_with_no_revenue_is_refused(self) -> None:
        self._issued(3)

        response = self._produce(YEAR - 1)

        assert refused(response, to=self._list_url(YEAR - 1)).startswith("Not produced: ")
        assert not Filing.objects.exists()

    def test_a_difference_realised_in_a_year_with_no_invoices_can_be_filed(self) -> None:
        """The last invoice of an engagement, paid after New Year, puts revenue into a year no
        invoice period touches - and that year still owes a register and a file."""
        record = self._issued(12)
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.1000")

        with today_is(AFTER_NEXT_YEAR):
            response = self._produce(YEAR + 1)

        assert response.status_code == 302
        filing = Filing.objects.get(year=YEAR + 1)
        assert filing.entry_count == 1
        assert filing.revenue == D("1000.00")

    def test_a_correction_that_moves_no_amount_is_a_row_the_schema_takes(self) -> None:
        store_correction(
            self._issued(3),
            "0.00",
            cause=Invoice.CorrectionCause.MISTAKE,
            issued_on=datetime.date(YEAR, 4, 10),
        )

        self._produce()

        rows = etree.fromstring(bytes(Filing.objects.get().xml)).findall(".//{*}EWPWiersz/{*}K_8")
        assert [row.text for row in rows] == ["40000.00", "0.00"]

    def test_a_year_still_running_is_refused(self) -> None:
        """A file generated before the year is over would be missing the rest of its revenue."""
        self._issued(3)

        with today_is(datetime.date(YEAR, 12, 31)):
            response = self._produce()

        assert refused(response, to=self._list_url()) == f"Not produced: from 1 January {YEAR + 1}."
        assert not Filing.objects.exists()

    def test_a_year_is_generated_from_the_first_of_january_after_it(self) -> None:
        self._issued(3)

        with today_is(datetime.date(YEAR + 1, 1, 1)):
            response = self._produce()

        assert response.status_code == 302
        assert Filing.objects.get().year == YEAR

    def test_the_year_ends_at_midnight_in_poland(self) -> None:
        """Polish midnight comes an hour or two before UTC's, and the year is over from it."""
        self._issued(3)
        midnight = datetime.datetime(YEAR + 1, 1, 1, tzinfo=POLAND_TZ)

        with now_is(midnight - datetime.timedelta(minutes=1)):
            assert refused(self._produce(), to=self._list_url())

        with now_is(midnight):
            assert midnight.astimezone(datetime.UTC).year == YEAR
            assert self._produce().status_code == 302

    def test_something_that_is_not_a_year_reaches_nothing(self) -> None:
        """The year is the address of the page, so anything that is not one is not an address."""
        response = self.client.post(f"/sellers/{self.seller.pk}/taxes/last/jpk/produce/")

        assert response.status_code == 404

    def test_the_first_file_for_a_year_is_a_first_submission(self) -> None:
        """CelZlozenia 1. The first submission for a period can only be made once."""
        self._issued(3)
        self._produce()

        assert b"<jpk:CelZlozenia>1</jpk:CelZlozenia>" in bytes(Filing.objects.get().xml)

    def test_a_file_produced_after_one_was_filed_is_a_correction(self) -> None:
        """CelZlozenia 2, and the first one stays: a correction is also a thing that was filed."""
        self._issued(3)
        self._produce()
        self._record_filed(Filing.objects.get(year=YEAR))

        self._produce()

        first, second = Filing.objects.filter(year=YEAR).order_by("produced_at")

        assert b"<jpk:CelZlozenia>1</jpk:CelZlozenia>" in bytes(first.xml)
        assert b"<jpk:CelZlozenia>2</jpk:CelZlozenia>" in bytes(second.xml)

    def test_regenerating_a_file_that_was_never_filed_is_still_a_first_submission(self) -> None:
        """A file generated, left unsent and generated again is nobody's first submission yet.
        Marking the second one a correction would have the gateway reject the only document
        the taxpayer means to send, there being nothing on record for it to correct."""
        self._issued(3)
        self._produce()
        self._produce()

        first, second = Filing.objects.filter(year=YEAR).order_by("produced_at")

        assert b"<jpk:CelZlozenia>1</jpk:CelZlozenia>" in bytes(first.xml)
        assert b"<jpk:CelZlozenia>1</jpk:CelZlozenia>" in bytes(second.xml)

    def test_a_file_keeps_the_figure_the_year_had_when_it_was_produced(self) -> None:
        """The year is live until it is filed, and the two disagreeing is the point of keeping it."""
        record = self._issued(3)
        self._produce()
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        assert Filing.objects.get().revenue == D("40000.00")


class TaxesOffTests(FilingTestCase):
    """A file made before the seller's taxes were turned off is no longer a page to act on."""

    def test_a_filing_is_not_found_once_taxes_are_off(self) -> None:
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()
        self.seller.taxes_enabled = False
        self.seller.save()

        assert self.client.get(self._list_url()).status_code == 404
        assert self.client.get(reverse("filing_download", kwargs={"pk": filing.pk})).status_code == 404
        for name in ("filing_send", "filing_status", "filing_record", "filing_delete"):
            with self.subTest(name=name):
                assert self.client.post(reverse(name, kwargs={"pk": filing.pk})).status_code == 404

        filing.refresh_from_db()
        assert filing.state == Filing.State.PRODUCED


class DownloadTests(FilingTestCase):
    def test_the_file_is_served_as_an_attachment_named_for_the_taxpayer_and_year(self) -> None:
        self._issued(3)
        self._produce()

        response = self.client.get(reverse("filing_download", kwargs={"pk": Filing.objects.get().pk}))

        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"
        assert f"JPK_EWP-5206611611-{YEAR}.xml" in response["Content-Disposition"]

    def test_downloading_twice_hands_back_the_same_bytes(self) -> None:
        """Rendering again on each download would be a second chance to produce something else."""
        self._issued(3)
        self._produce()
        url = reverse("filing_download", kwargs={"pk": Filing.objects.get().pk})

        assert self.client.get(url).content == self.client.get(url).content

    def test_it_does_not_reach_the_schema_publisher_again(self) -> None:
        """The bytes were checked when they were made, so nothing has to be checked to read them."""
        self._issued(3)
        self._produce()

        with no_network():
            response = self.client.get(reverse("filing_download", kwargs={"pk": Filing.objects.get().pk}))

        assert response.status_code == 200


class RecordTests(FilingTestCase):
    def _filing(self) -> Filing:
        self._issued(3)
        self._produce()

        return Filing.objects.get()

    def _record(self, filing: Filing, **data: str):  # noqa: ANN202
        return self.client.post(reverse("filing_record", kwargs={"pk": filing.pk}), data)

    def test_the_filing_date_and_the_upo_are_recorded(self) -> None:
        filing = self._filing()

        response = self._record(filing, filed_on=TODAY.isoformat(), upo="<Potwierdzenie/>")
        filing.refresh_from_db()

        self.assertRedirects(response, self._list_url())
        assert filing.filed_on == TODAY
        assert filing.upo == "<Potwierdzenie/>"
        assert filing.is_filed

    def test_a_date_still_to_come_is_refused(self) -> None:
        filing = self._filing()

        response = self._record(filing, filed_on=(TODAY + datetime.timedelta(days=1)).isoformat())

        assert refused(response, to=self._list_url(), field="filed_on").startswith("Enter a date from ")

    def test_a_date_before_the_file_existed_is_refused(self) -> None:
        filing = self._filing()

        response = self._record(filing, filed_on=(filing.produced_at.date() - datetime.timedelta(days=1)).isoformat())

        assert refused(response, to=self._list_url(), field="filed_on").startswith("Enter a date from ")

    def test_clearing_the_date_takes_the_filing_off_again(self) -> None:
        filing = self._filing()
        self._record(filing, filed_on=TODAY.isoformat())

        self._record(filing, filed_on="")
        filing.refresh_from_db()

        assert filing.filed_on is None
        assert not filing.is_filed

    def test_a_file_deleted_after_the_check_is_said_to_be_gone(self) -> None:
        """Deleted from another tab between this request's check and its write: nothing is
        written, and the tab says why rather than failing."""
        filing = self._filing()

        def deleted_meanwhile() -> bool:
            Filing.objects.filter(pk=filing.pk).delete()
            return False

        with mock.patch.object(Filing, "is_in_flight", new_callable=mock.PropertyMock, side_effect=deleted_meanwhile):
            response = self._record(filing, filed_on=TODAY.isoformat())

        assert refused(response, to=self._list_url()) == "Not recorded: this file was deleted."
        assert not Filing.objects.exists()

    def test_a_file_sent_after_the_check_stays_in_flight(self) -> None:
        """Another request hands it to the gateway between this one's check and its write.
        Marked unsent while the gateway holds it, it could be sent a second time."""
        filing = self._filing()

        with _claimed_on_first_read("is_in_flight", filing):
            response = self._record(filing, filed_on="")

        assert refused(response, to=self._list_url()).startswith("Not recorded: ")
        assert Filing.objects.get(pk=filing.pk).state == Filing.State.SENDING


class DeleteTests(FilingTestCase):
    def test_a_file_produced_by_mistake_can_be_discarded(self) -> None:
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()

        response = self.client.post(reverse("filing_delete", kwargs={"pk": filing.pk}))

        self.assertRedirects(response, reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR}))
        assert not Filing.objects.exists()

    def test_a_file_already_filed_is_kept(self) -> None:
        """What was sent to the tax office happened, and this is the only record of which bytes."""
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()
        self.client.post(reverse("filing_record", kwargs={"pk": filing.pk}), {"filed_on": TODAY.isoformat()})

        response = self.client.post(reverse("filing_delete", kwargs={"pk": filing.pk}))

        assert refused(response, to=self._list_url()) == ("Not deleted: this file has been filed.")
        assert Filing.objects.exists()

    def test_a_file_sent_after_the_check_is_kept(self) -> None:
        """Another request hands it to the gateway between this one's checks and its delete."""
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()

        with _claimed_on_first_read("is_filed", filing):
            response = self.client.post(reverse("filing_delete", kwargs={"pk": filing.pk}))

        assert refused(response, to=self._list_url()).startswith("Not deleted: ")
        assert Filing.objects.get(pk=filing.pk).state == Filing.State.SENDING


class PageTests(FilingTestCase):
    def test_the_file_is_shown_with_its_own_figures(self) -> None:
        """The figures are the file's rather than the year's: a year is live until it is filed,
        and the two disagreeing is the reason the bytes are kept."""
        record = self._issued(3)
        self._produce()
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        response = self._page()

        self.assertContains(response, "First filing")
        self.assertContains(response, money(D("40000.00")))
        self.assertContains(response, reverse("filing_download", kwargs={"pk": Filing.objects.get().pk}))
        self.assertContains(response, "Produced ")

    def test_a_file_produced_for_another_year_is_not_shown(self) -> None:
        record = self._issued(12)
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.1000")
        with today_is(AFTER_NEXT_YEAR):
            self._produce(YEAR + 1)

        response = self._page(YEAR)

        self.assertNotContains(response, reverse("filing_download", kwargs={"pk": Filing.objects.get().pk}))

    def test_a_correction_is_the_file_shown_and_the_first_is_listed_under_it(self) -> None:
        """A correction supersedes the file it corrects without replacing it, so both stay
        downloadable: the correction is the year's file, the first one an earlier file."""
        self._issued(3)
        self._produce()
        first = Filing.objects.get()
        self._record_filed(first)
        self._produce()
        correction = Filing.objects.exclude(pk=first.pk).get()

        body = self._page().content.decode()

        assert "Correction" in body
        assert "Earlier files" in body
        assert body.index(reverse("filing_download", kwargs={"pk": correction.pk})) < body.index(
            reverse("filing_download", kwargs={"pk": first.pk})
        )

    def test_a_file_not_filed_is_deleted_by_its_year(self) -> None:
        """The dialog names the file it deletes."""
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()

        response = self._page()

        self.assertContains(response, f"Delete JPK_EWP for {YEAR}?")
        self.assertContains(response, reverse("filing_delete", kwargs={"pk": filing.pk}))

    def test_a_filed_file_offers_a_correction_and_no_delete(self) -> None:
        """What was sent to the tax office happened; what is left to do is correct it."""
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()
        self._record_filed(filing, filed_on=TODAY)

        response = self._page()

        self.assertContains(response, "Produce a correction")
        self.assertContains(response, f"Filed {TODAY:%-d %b}.")
        self.assertNotContains(response, reverse("filing_delete", kwargs={"pk": filing.pk}))

    def test_a_correction_is_greyed_for_the_reason_producing_would_be_refused(self) -> None:
        self._issued(3)
        self._produce()
        self._record_filed(Filing.objects.get())
        self.seller.date_of_birth = None
        self.seller.save()

        body = self._page().content.decode()

        assert 'class="btn btn-secondary" disabled>Produce a correction</button>' in body
        assert '<span class="reason">Enter the seller&#x27;s date of birth.</span>' in body

    def test_an_earlier_filed_file_keeps_its_receipt(self) -> None:
        """A correction supersedes the file it corrects, whose UPO is still the receipt for it."""
        self._issued(3)
        self._produce()
        first = Filing.objects.get()
        self.client.post(
            reverse("filing_record", kwargs={"pk": first.pk}), {"filed_on": TODAY.isoformat(), "upo": "<Pierwszy/>"}
        )
        self._produce()

        body = self._page().content.decode()

        assert f'data-opens="upo-{first.pk}-dialog">UPO</button>' in body
        assert f'id="upo-{first.pk}-dialog"' in body
        assert "&lt;Pierwszy/&gt;" in body

    def test_a_file_recorded_as_filed_elsewhere_can_be_taken_back(self) -> None:
        """Mark as not filed posts the filing record with no date, which takes it off again."""
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()
        self._record_filed(filing)

        response = self._page()
        self.assertContains(response, '<input type="hidden" name="filed_on" value="">')
        self.assertContains(response, ">Mark as not filed</button>")

    def test_producing_asks_for_no_year_because_the_page_is_one(self) -> None:
        self._issued(3)

        self.assertContains(self._page(), reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_a_year_still_running_is_greyed_with_the_day_it_can_be_generated(self) -> None:
        self._issued(3)

        with today_is(datetime.date(YEAR, 12, 31)):
            response = self._page()

        assert button_disabled(response.content.decode(), "produce-button")
        self.assertContains(response, f'<span class="reason">From 1 January {YEAR + 1}.</span>')

    def test_a_year_that_is_over_can_be_generated(self) -> None:
        self._issued(3)

        with today_is(datetime.date(YEAR + 1, 1, 1)):
            response = self._page()

        assert not button_disabled(response.content.decode(), "produce-button")
        self.assertContains(response, '<span class="reason"></span>')

    def test_a_year_with_nothing_in_it_is_offered_nothing_to_produce(self) -> None:
        """An empty year has no valid file, the schema requiring at least one row."""
        with today_is(AFTER_NEXT_YEAR):
            response = self._page()

        assert button_disabled(response.content.decode(), "produce-button")
        reason = f"No invoices in the register for {YEAR}, so there is no file to produce."
        self.assertContains(response, f'<span class="reason">{reason}</span>')

    def test_a_taxpayer_missing_its_identity_is_told_before_it_tries(self) -> None:
        self._issued(3)
        self.seller.date_of_birth = None
        self.seller.save()

        with today_is(AFTER_NEXT_YEAR):
            response = self._page()

        assert button_disabled(response.content.decode(), "produce-button")
        self.assertContains(response, '<span class="reason">Enter the seller&#x27;s date of birth.</span>')

    def test_another_users_filings_are_not_reachable(self) -> None:
        self._issued(3)
        self._produce()
        filing = Filing.objects.get()
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._page().status_code == 404
        assert self.client.get(reverse("filing_download", kwargs={"pk": filing.pk})).status_code == 404
        assert self._produce().status_code == 404


class InvoiceRateTests(FilingTestCase):
    def test_a_year_whose_only_invoice_has_no_rate_is_not_a_year_to_file(self) -> None:
        """An invoice stating no ryczalt rate is not ryczalt revenue, so the year holds none.
        The contract states none either, or the rate would be filled from it on the way."""
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=None)
        self.contract.ryczalt_rate = None
        self.contract.save()

        assert refused(self._produce(), to=self._list_url()).startswith("Not produced: ")
        assert not Filing.objects.exists()

    def test_a_rate_the_contract_can_supply_is_filled_in_on_the_way(self) -> None:
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=None)

        assert self._produce().status_code == 302
        record.refresh_from_db()
        assert record.ryczalt_rate == RYCZALT_RATE


class CorrectionDueTests(ReturnTestCase):
    """A filed JPK_EWP the register no longer matches: a correction is due, and only then."""

    # The day after the file was filed, when what changes since is corrected.
    SINCE = AFTER_IT + datetime.timedelta(days=1)

    def setUp(self) -> None:
        super().setUp()

        # An active VAT payer as its 2026 books were opened, who owes the year's file.
        self.seller.vat_registered_from = datetime.date(FORM_YEAR - 1, 1, 1)
        self.seller.save()
        self.march = self._issued_in(3)
        self.filed = self._file()

    def _url(self, name: str = "filing_list") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk, "year": FORM_YEAR})

    def _get(self, url: str) -> str:
        with today_is(AFTER_IT):
            return " ".join(self.client.get(url).content.decode().split())

    def _tab(self) -> str:
        return self._get(self._url())

    def _overview(self) -> str:
        return self._get(self._url("obligations"))

    def _produce(self, *, on: datetime.date = AFTER_IT) -> Filing:
        with today_is(on):
            self.client.post(self._url("filing_create"))

        return Filing.objects.get(state=Filing.State.PRODUCED)

    def _file(self, *, on: datetime.date = AFTER_IT) -> Filing:
        """Produce the year's file, or its correction, and record it as filed elsewhere the same day."""
        filing = self._produce(on=on)
        with today_is(on):
            self.client.post(reverse("filing_record", kwargs={"pk": filing.pk}), {"filed_on": on.isoformat()})
        filing.refresh_from_db()
        assert filing.is_filed

        return filing

    def _entry(self, **fields: object) -> RegisterEntry:
        """An entry of the register kept elsewhere before the first month, as typed in or uploaded."""
        stated = {
            "entered_on": datetime.date(FORM_YEAR, 1, 31),
            "revenue_date": datetime.date(FORM_YEAR, 1, 31),
            "document": "FV/1",
            "amount": D(1000),
            "rate": D(12),
            **fields,
        }

        return RegisterEntry.objects.create(seller=self.seller, **stated)

    def _deadline(self) -> obligations.Deadline:
        (deadline,) = [each for each in self._schedule().deadlines if each.kind is obligations.DeadlineKind.FILING]

        return deadline

    def test_an_unchanged_register_needs_none(self) -> None:
        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" not in self._overview()
        assert "The year changed" not in self._tab()
        assert 'class="btn btn-secondary">Produce a correction</button>' in self._tab()

    def test_revenue_added_since_needs_one(self) -> None:
        self._issued_in(6)

        deadline = self._deadline()

        assert deadline.what == f"JPK_EWP correction for {FORM_YEAR}"
        assert (deadline.is_settled, deadline.corrects, deadline.amount) == (False, str(self.filed.pk), None)
        assert obligations.needs_correction(self.seller, FORM_YEAR)

    def test_the_tab_and_the_overview_ask_for_it(self) -> None:
        self._issued_in(6)

        overview, tab = self._overview(), self._tab()

        for page in (overview, tab):
            assert "The year changed after it was filed. File a correction.</p>" in page
        assert 'whitespace-nowrap">due now</span>' in overview
        assert f'<a href="{self._url()}" class="mt-3 btn btn-secondary">Correct the JPK_EWP</a>' in overview
        assert 'class="btn btn-primary">Produce a correction</button>' in tab

    def test_what_the_file_states_is_compared(self) -> None:
        """A row stated otherwise needs a correction though no total moved."""
        for field, value in (("ryczalt_rate", D("8.5")), ("ksef_number", "5206611611-20260331-0123456789AB-CD")):
            with self.subTest(field):
                stood = getattr(self.march, field)
                Invoice.objects.filter(pk=self.march.pk).update(**{field: value})
                assert self._deadline().corrects

                Invoice.objects.filter(pk=self.march.pk).update(**{field: stood})
                assert self._deadline().is_settled

    def test_an_entry_typed_changed_and_deleted_needs_one_until_the_register_is_as_filed(self) -> None:
        self.seller.first_month = datetime.date(FORM_YEAR, 3, 1)
        self.seller.save()

        entry = self._entry()
        assert self._deadline().corrects

        entry.delete()
        assert self._deadline().is_settled
        assert "The year changed" not in self._overview()

        entry = self._entry()
        self.filed = self._file(on=self.SINCE)
        assert self._deadline().is_settled

        RegisterEntry.objects.filter(pk=entry.pk).update(amount=D(1001))
        assert self._deadline().corrects == str(self.filed.pk)

    def test_an_entry_uploaded_again_as_it_was_needs_none(self) -> None:
        """An upload replaces the entries it brought before with others of the same rows."""
        self.seller.first_month = datetime.date(FORM_YEAR, 3, 1)
        self.seller.save()
        entry = self._entry()
        self._file(on=self.SINCE)

        entry.delete()
        self._entry()

        assert self._deadline().is_settled

    def test_a_difference_on_a_payment_recorded_since_needs_one(self) -> None:
        with today_is(AFTER_IT):
            self._paid(self.march, datetime.date(FORM_YEAR, 4, 10), "4.1000")

        assert self._deadline().corrects

    def test_a_payment_made_in_the_next_year_needs_none(self) -> None:
        """Its difference is an entry of the year it was paid in."""
        with today_is(AFTER_IT):
            self._paid(self.march, datetime.date(FORM_YEAR + 1, 1, 12), "4.1000")

        assert self._deadline().is_settled

    def test_an_invoice_corrected_since_needs_one(self) -> None:
        """One that moves no amount is still a row of its own."""
        store_correction(self.march, "0.00", cause=Invoice.CorrectionCause.MISTAKE, issued_on=AFTER_IT)

        assert self._deadline().corrects

    def test_what_no_row_states_needs_none(self) -> None:
        """The taxpayer's details, the buyer's name, and the contributions, which only the PIT-28 states."""
        self.seller.last_name = "Nowak"
        self.seller.kod_urzedu = "1433"
        self.seller.save()
        Invoice.objects.filter(pk=self.march.pk).update(buyer_name="Example Holding AG")
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(FORM_YEAR, 5, 20), social=D(1000), health=D(500)
        )

        assert self._deadline().is_settled

    def test_an_invoice_without_its_pln_figure_needs_one(self) -> None:
        """It is a row the register is short."""
        june = self._issued_in(6)
        Invoice.objects.filter(pk=june.pk).update(revenue_pln=None)

        assert self._deadline().corrects

    def test_a_register_with_nothing_left_needs_none(self) -> None:
        """The file takes at least one entry, so no correction could ever be produced."""
        self.march.delete()

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" not in self._tab()

    def test_a_year_that_owes_no_file_needs_none(self) -> None:
        self.seller.vat_registered_from = None
        self.seller.save()
        self._issued_in(6)

        assert not [each for each in self._schedule().deadlines if each.kind is obligations.DeadlineKind.FILING]
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" not in self._tab()
        assert "The year changed" not in self._overview()

    def _crossing(self) -> Invoice:
        """June's invoice for 120 000 zl at the 8.5% that rises: two rows of the register, one Lp."""
        self.contract.ryczalt_rate, self.contract.rate_rises = RISING_RATE
        self.contract.save()

        return self._issued_in(6, days="30")

    def test_an_invoice_in_two_rows_needs_one_only_once_they_change(self) -> None:
        june = self._crossing()
        assert self._deadline().corrects == str(self.filed.pk)

        self.filed = self._file(on=self.SINCE)

        assert [row.position for row in self._schedule().register.entries] == [1, 2, 2]
        assert self.filed.entry_count == 3
        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" not in self._overview()
        assert "The year changed" not in self._tab()

        # One row at 8.5%, for the same revenue.
        Invoice.objects.filter(pk=june.pk).update(rate_rises=False)

        assert self._deadline().corrects == str(self.filed.pk)
        assert obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" in self._tab()

    def test_a_limit_crossed_earlier_needs_one(self) -> None:
        """March's 40 000 at the rate that rises leave June 60 000 at 8.5%, with no total moved."""
        self._crossing()
        self.filed = self._file(on=self.SINCE)

        Invoice.objects.filter(pk=self.march.pk).update(ryczalt_rate=RISING_RATE.rate, rate_rises=True)

        assert self._deadline().corrects == str(self.filed.pk)

    def test_both_corrections_of_a_year_at_several_rates_are_asked_for(self) -> None:
        """The PIT-28's says how much more to pay and is filed elsewhere. The JPK_EWP's has no amount."""
        with today_is(AFTER_IT):
            self.client.post(self._url("tax_return_create"), {"pouczenia": "on"})
            produced = str(TaxReturn.objects.get().pk)
            self.client.post(
                self._url("tax_return_record"),
                {"after": produced, "tax_return": produced, "filed_on": AFTER_IT.isoformat()},
            )
        assert "The year changed" not in self._overview()

        self._crossing()

        # 12.5% of June's 20 000 over the limit and 8.5% of the rest of it.
        (tax_return,) = [each for each in self._schedule().deadlines if each.kind is obligations.DeadlineKind.RETURN]
        assert (tax_return.corrects, tax_return.amount) == (produced, D(11000))
        assert "File a correction in e-Urząd Skarbowy" in tax_return.note
        assert self._deadline().corrects == str(self.filed.pk)
        assert "Produce a correction on the year's JPK_EWP tab" in self._deadline().note
        overview = self._overview()
        assert overview.count("The year changed after it was filed. File a correction.") == 2
        assert 'File a correction. <span class="money">11 000.00</span> more to pay.</p>' in overview
        assert "The year changed after it was filed. File a correction.</p>" in overview
        assert 'class="btn btn-primary">Produce a correction</button>' in self._tab()

    def test_a_correction_produced_and_not_filed_keeps_it_due(self) -> None:
        self._issued_in(6)
        self._produce(on=self.SINCE)

        overview = self._overview()

        assert self._deadline().corrects == str(self.filed.pk)
        assert "Filed 2 Mar 2027. Correction produced 3 Mar 2027, not filed." in overview
        assert "The year changed" not in overview
        assert "The year changed" not in self._tab()

    def test_a_correction_filed_the_same_day_settles_it(self) -> None:
        self._issued_in(6)

        # Recorded in the hours after the first, as `today_is` would put both at noon.
        with now_is(datetime.datetime.combine(AFTER_IT, datetime.time(15), tzinfo=POLAND_TZ)):
            self.client.post(self._url("filing_create"))
            correction = Filing.objects.get(state=Filing.State.PRODUCED)
            self.client.post(reverse("filing_record", kwargs={"pk": correction.pk}), {"filed_on": AFTER_IT.isoformat()})

        assert self._deadline().is_settled
        assert not obligations.needs_correction(self.seller, FORM_YEAR)
        assert "The year changed" not in self._overview()

        with today_is(AFTER_IT):
            self.client.post(reverse("filing_record", kwargs={"pk": correction.pk}), {"filed_on": ""})
        assert self._deadline().corrects == str(self.filed.pk)

    def test_the_dashboard_lists_it_as_due_now(self) -> None:
        self._issued_in(6)
        with today_is(AFTER_IT):
            taxes = dashboard.taxes_due(self.user, AFTER_IT)

        assert taxes is not None
        (due,) = [date for date in taxes.dates if date.what == f"JPK_EWP correction for {FORM_YEAR}"]
        assert (due.on, due.due_now, due.late_days) == (AFTER_IT, True, 0)

    def test_the_bell_and_the_emails_key_it_by_the_file_it_corrects(self) -> None:
        self._issued_in(6)
        with today_is(AFTER_IT):
            lines = notifications.current(self.user, AFTER_IT)

        key = f"filing:{self.seller.pk}:{FORM_YEAR}:correction-{self.filed.pk}"
        (line,) = [each for each in lines if each.key == key]
        assert (line.url, line.due, line.due_now) == (self._url(), AFTER_IT, True)
        assert line.note == "The year changed after it was filed. File a correction now."

    def test_the_feed_renames_the_same_event(self) -> None:
        def event() -> str:
            with today_is(AFTER_IT):
                feed = ical.export_user_calendar(self.user, "https://wad.test", time_off=False, deadlines=True)
            blocks = feed.replace("\r\n ", "").split("BEGIN:VEVENT")

            return next(block for block in blocks if f"-jpk-ewp-for-{FORM_YEAR}@" in block)

        assert f"JPK_EWP for {FORM_YEAR}" in event()

        self._issued_in(6)

        assert f"JPK_EWP correction for {FORM_YEAR}" in event()
