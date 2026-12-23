"""Joining mid-year's Earlier revenue: its ways in, its check of the entries kept elsewhere, and
when the step is done.

The taxpayer of the register's tests: in business since January of the year before the year under
test, joining in July of it, so January to June were handled elsewhere.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import itertools
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from ksef2 import ExceptionCode, KSeFApiError, KSeFPermissionDeniedError
from ksef2.raw import spec

from wad import dra_import, entries, ewidencja, joining, keys, views
from wad.fakes.eplatnik import kedu
from wad.fakes.ksef import Ksef, Outcome
from wad.ksef import reading
from wad.models import (
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Filing,
    Invoice,
    RegisterEntry,
    Seller,
    SocialContributionYear,
)
from wad.tests.factories import make_contract, make_seller, seal_token
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR, last_day, month
from wad.tests.test_dra_import import dra
from wad.tests.test_ksef_import import ImportTestCase
from wad.tests.test_register_entries import KSEF_NUMBER, EntriesTestCase, _row

# Of another invoice than KSEF_NUMBER's.
OTHER_KSEF_NUMBER = "5206611611-20260316-0A1B2C3D4E5F-7B"

D = decimal.Decimal
Kind = ewidencja.EntryKind


class RevenueTestCase(EntriesTestCase):
    def _url(self, name: str = "joining_revenue_check") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _check(self):  # noqa: ANN202
        return self.client.get(self._url())


class CheckPageTests(RevenueTestCase):
    def test_each_month_handled_elsewhere_is_listed_with_its_entries(self) -> None:
        """Every month from January to June, one with nothing entered among them, with how many
        entries it holds and their przychód. A month with entries links to them in the register."""
        self._entry()
        self._entry(document="FV/3b/2026", amount=D("500.00"))
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 3, 20), amount=D("-20.00"))
        self._entry(document="FV/5/2026", revenue_date=datetime.date(YEAR, 5, 31), amount=D("1000.00"))
        register = reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR})

        response = self._check()

        assert [(each.month, each.count, each.revenue) for each in response.context["months"]] == [
            (month(1), 0, D(0)),
            (month(2), 0, D(0)),
            (month(3), 3, D("70480.00")),
            (month(4), 0, D(0)),
            (month(5), 1, D("1000.00")),
            (month(6), 0, D(0)),
        ]
        self.assertContains(response, f'<a href="{register}#month-03" class="link">March</a>', html=True)
        self.assertContains(response, f'<a href="{register}#month-05" class="link">May</a>', html=True)
        self.assertNotContains(response, f"{register}#month-01")
        self.assertContains(response, "70\u2009480.00")
        self.assertContains(response, f"Check your entries for January to June {YEAR}.")
        self.assertNotContains(response, 'type="checkbox"')
        revenue = self._url("joining_revenue_entries")
        self.assertContains(
            response,
            f'Something missing? <a href="{revenue}?from=ksef" class="link">Import from KSeF</a> or '
            f'<a href="{revenue}?from=typed" class="link">add an entry</a>.',
        )

    def test_an_invoice_issued_here_for_an_earlier_month_is_counted(self) -> None:
        """As the register and the Overview count it. The Done page leaves it out of what was
        brought over."""
        self._entry()
        issued = self._issued(5)

        response = self._check()

        months = {each.month: (each.count, each.revenue) for each in response.context["months"]}
        assert months[month(3)] == (1, D("70000.00"))
        assert months[month(5)] == (1, issued.revenue_pln)
        self.seller.refresh_from_db()
        brought = joining.brought_over(self.seller, None)
        assert (brought.entries, brought.revenue) == (1, D("70000.00"))

    def test_an_fx_difference_from_the_first_month_on_is_not_listed(self) -> None:
        """It is dated in a month kept here, so the months handled elsewhere hold nothing."""
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 8, 5), amount=D("-20.00"))

        response = self._check()

        assert not any(each.count for each in response.context["months"])
        self.assertContains(response, f"No entries for January to June {YEAR}.")

    def test_with_no_entries_it_says_so(self) -> None:
        response = self._check()

        self.assertContains(response, f"No entries for January to June {YEAR}.")
        revenue = self._url("joining_revenue_entries")
        self.assertContains(
            response,
            f'<a href="{revenue}?from=app" class="link">Upload a JPK_EWP</a>, '
            f'<a href="{revenue}?from=ksef" class="link">import from KSeF</a> or '
            f'<a href="{revenue}?from=typed" class="link">add an entry</a>.',
        )
        self.assertNotContains(response, "<table")

    def test_a_business_started_in_the_year_lists_its_months_from_the_start(self) -> None:
        """Started on 10 May and joining in June: May alone was handled elsewhere."""
        self.seller.business_started_on = datetime.date(YEAR, 5, 10)
        self.seller.first_month = month(6)
        self.seller.save()

        response = self._check()

        assert [each.month for each in response.context["months"]] == [month(5)]
        self.assertContains(response, f"Check your entries for May {YEAR}.")

    def test_the_register_marks_the_newest_row_of_each_month(self) -> None:
        """The rows run newest first, so the month's id sits on the top row of its rows."""
        self._entry()
        newest = self._entry(document="FV/3b/2026", revenue_date=datetime.date(YEAR, 3, 31), amount=D(1))
        self._issued(7)

        page = self._register_page().content.decode()

        assert page.count('id="month-03"') == 1
        assert page.count('id="month-07"') == 1
        march = page.index('id="month-03"')
        assert page.index(newest.document, march) < page.index("FV/3/2026", march)

    def test_back_goes_to_the_ways_in_and_the_list_of_steps_marks_earlier_revenue(self) -> None:
        """The check is Earlier revenue's second page: Back opens its first, where entries come in,
        and the list of steps links Earlier revenue there."""
        response = self._check()

        self.assertContains(response, f'<a href="{self._url("joining_revenue")}" class="btn btn-secondary">Back</a>')
        self.assertContains(
            response,
            f'<a href="{self._url("joining_revenue")}" class="text-sm leading-7 font-semibold text-ink" '
            'aria-current="step">Earlier revenue<span class="sr-only">, not done</span></a>',
            html=True,
        )

    def test_a_first_month_in_january_has_no_earlier_revenue(self) -> None:
        """No month of the year was handled elsewhere: the step is left out and its page not found."""
        self.seller.first_month = month(1)
        self.seller.save()

        hub = self.client.get(self._url("joining"))

        assert self._check().status_code == 404
        self.assertNotContains(hub, "Earlier revenue")
        self.assertContains(hub, "0 of 2 steps done")


class StepDoneTests(RevenueTestCase):
    """Earlier revenue is done once its check is passed, by Continue on it or the answer that there
    was no revenue, for the entries the months handled elsewhere hold now. It is in progress once
    answered or checked, or once an entry is dated in those months."""

    def _status(self) -> joining.Status | None:
        steps = joining.progress(Seller.objects.get(pk=self.seller.pk)).steps
        return next(step for step in steps if step.name == "Earlier revenue").status

    def _continue(self):  # noqa: ANN202
        """Continue on the check, sent with the digest it was drawn with."""
        return self.client.post(self._url(), {"revision": self._check().context["revision"]})

    def _no_revenue(self) -> None:
        self.client.post(
            self._url("joining_revenue"),
            {"from": "none", "months": self.client.get(self._url("joining_revenue")).context["months"]},
        )

    def test_continue_on_the_check_opens_the_next_step(self) -> None:
        """Paid for the year before, the business having run then."""
        self.assertRedirects(self._continue(), self._url("joining_year_before"))

    def test_nothing_brought_over_is_not_started(self) -> None:
        assert self._status() is joining.Status.NOT_STARTED

    def test_an_entry_in_the_earlier_months_is_in_progress_until_checked(self) -> None:
        """Added, and the check not passed: the rest of the register may be missing."""
        self._entry()

        assert self._status() is joining.Status.IN_PROGRESS
        hub = self.client.get(self._url("joining"))
        self.assertContains(hub, "0 of 5 steps done")
        self.assertContains(hub, '<span class="chip chip-draft">In progress</span>', html=True)

    def test_an_answer_saved_with_no_entry_is_in_progress(self) -> None:
        self.client.post(self._url("joining_revenue"), {"from": "ksef"})

        assert self._status() is joining.Status.IN_PROGRESS

    def test_continue_on_the_check_with_an_entry_is_done(self) -> None:
        self._entry()

        self._continue()

        assert self._status() is joining.Status.DONE
        self.assertContains(self.client.get(self._url("joining")), "1 of 5 steps done")

    def test_continue_on_the_check_with_no_entry_is_done(self) -> None:
        """The check said there were no entries, whatever the answer saved."""
        self.client.post(self._url("joining_revenue"), {"from": "ksef"})

        self._continue()

        assert self._status() is joining.Status.DONE
        assert Seller.objects.get(pk=self.seller.pk).joining_register_kept == "ksef"

    def test_an_entry_added_after_an_empty_check_is_in_progress(self) -> None:
        """The check was of no entries: one brought in since is not checked."""
        self._continue()

        self._entry()

        assert self._status() is joining.Status.IN_PROGRESS

    def test_an_entry_added_after_no_revenue_is_in_progress(self) -> None:
        self._no_revenue()

        self._entry()

        assert self._status() is joining.Status.IN_PROGRESS

    def test_another_answer_after_no_revenue_is_in_progress(self) -> None:
        """Said to have had revenue after all, with nothing brought in yet: the check passed under
        no revenue no longer counts."""
        self._no_revenue()

        self.client.post(self._url("joining_revenue"), {"from": "app"})

        assert self._status() is joining.Status.IN_PROGRESS

    def test_the_same_answer_again_keeps_the_check(self) -> None:
        self.client.post(self._url("joining_revenue"), {"from": "typed"})
        self._entry()
        self._continue()

        self.client.post(self._url("joining_revenue"), {"from": "typed"})

        assert self._status() is joining.Status.DONE

    def test_continue_from_a_check_drawn_before_the_answer_changed_is_refused(self) -> None:
        """Drawn after no revenue, then the answer changed to an app in another tab: Continue on
        the old page doesn't pass the check for an answer it wasn't drawn under."""
        self._no_revenue()
        drawn = self._check().context["revision"]
        self.client.post(self._url("joining_revenue"), {"from": "app"})

        self.assertContains(self.client.post(self._url(), {"revision": drawn}), views.ENTRIES_CHANGED)
        assert self._status() is joining.Status.IN_PROGRESS

    def test_the_answer_saved_again_from_a_stale_read_keeps_the_check(self) -> None:
        """A way in read the seller at another answer, then the check was passed under KSeF before
        it saved KSeF too: the answer is the one checked, so the check stands."""
        stale = Seller.objects.get(pk=self.seller.pk)
        stale.joining_register_kept = "app"
        self.client.post(self._url("joining_revenue"), {"from": "ksef"})
        self._continue()

        views._keep_register_answer(stale, "ksef")

        assert self._status() is joining.Status.DONE

    def test_the_same_file_uploaded_again_after_the_check_keeps_it_done(self) -> None:
        """On the Register tab or on the step, the register holds what was checked."""
        xml = self._file(
            _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), _row(datetime.date(YEAR, 2, 28), "FV/2", "500.00")
        )
        self.client.post(
            self._url("joining_upload"), {"file": SimpleUploadedFile("JPK_EWP.xml", xml, content_type="text/xml")}
        )
        self._continue()

        for url in (self._url("joining_upload"), self._url("register_entries_upload")):
            with self.subTest(url=url):
                self.client.post(url, {"file": SimpleUploadedFile("JPK_EWP.xml", xml, content_type="text/xml")})

                assert self._status() is joining.Status.DONE

    def test_an_entry_s_document_number_changed_after_the_check_is_in_progress(self) -> None:
        """A typed FX difference is matched to its invoice by it, which the check's payment notice
        reads."""
        entry = self._entry()
        self._continue()

        RegisterEntry.objects.filter(pk=entry.pk).update(document="FV/3c/2026")

        assert self._status() is joining.Status.IN_PROGRESS

    def test_an_entry_changed_after_the_check_is_in_progress(self) -> None:
        entry = self._entry()
        self._continue()

        RegisterEntry.objects.filter(pk=entry.pk).update(amount=D("1000.00"))

        assert self._status() is joining.Status.IN_PROGRESS

    def test_the_last_entry_deleted_and_another_added_after_the_check_is_in_progress(self) -> None:
        """Neither the empty months nor the entry added are what was checked."""
        entry = self._entry()
        self._continue()

        entry.delete()
        assert self._status() is joining.Status.IN_PROGRESS
        self._entry(document="FV/3b/2026")

        assert self._status() is joining.Status.IN_PROGRESS

    def test_continue_from_a_check_drawn_before_an_entry_was_deleted_is_refused(self) -> None:
        """The page showed revenue that is gone: nothing is saved, and the check is drawn again as
        it stands."""
        entry = self._entry()
        drawn = self._check().context["revision"]
        entry.delete()

        response = self.client.post(self._url(), {"revision": drawn})

        assert response.status_code == 200
        self.assertContains(response, views.ENTRIES_CHANGED)
        self.assertContains(response, f"No entries for January to June {YEAR}.")
        assert Seller.objects.get(pk=self.seller.pk).joining_revenue_checked == ""

    def test_continue_from_a_check_drawn_before_an_entry_was_added_is_refused(self) -> None:
        drawn = self._check().context["revision"]
        self._entry()

        self.assertContains(self.client.post(self._url(), {"revision": drawn}), views.ENTRIES_CHANGED)
        assert self._status() is joining.Status.IN_PROGRESS

    def test_an_invoice_issued_here_since_asks_the_check_again(self) -> None:
        """Issued after the check was drawn, it is refused; after it was passed, the step is in
        progress until it is passed again."""
        self._entry()
        drawn = self._check().context["revision"]
        self._issued(5)

        self.assertContains(self.client.post(self._url(), {"revision": drawn}), views.ENTRIES_CHANGED)

        self._continue()
        assert self._status() is joining.Status.DONE

        self._issued(4)

        assert self._status() is joining.Status.IN_PROGRESS

    def test_continue_from_a_check_drawn_for_other_months_is_refused(self) -> None:
        """The first month moved since the check was drawn: the check is drawn again for the months
        handled elsewhere now."""
        self._entry()
        drawn = self._check().context["revision"]
        Seller.objects.filter(pk=self.seller.pk).update(first_month=month(5))

        response = self.client.post(self._url(), {"revision": drawn})

        self.assertContains(response, views.ENTRIES_CHANGED)
        self.assertContains(response, f"Check your entries for January to April {YEAR}.")
        assert Seller.objects.get(pk=self.seller.pk).joining_revenue_checked == ""

    def test_continue_from_a_check_drawn_before_the_start_date_moved_is_refused(self) -> None:
        """Moved within the year before, the months handled elsewhere are the same, but the
        wizard's answers were cleared: the check is to be passed again."""
        drawn = self._check().context["revision"]
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=datetime.date(YEAR - 1, 2, 1))

        self.assertContains(self.client.post(self._url(), {"revision": drawn}), views.ENTRIES_CHANGED)
        assert Seller.objects.get(pk=self.seller.pk).joining_revenue_checked == ""

    def test_an_fx_difference_from_the_first_month_on_is_not_done(self) -> None:
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 8, 5), amount=D("-20.00"))

        assert self._status() is not joining.Status.DONE

    def test_no_revenue_saved_is_done(self) -> None:
        self._no_revenue()

        assert self._status() is joining.Status.DONE


class ImportWhileMovingTests(ImportTestCase):
    def test_a_first_month_saved_while_importing_refuses_the_import(self) -> None:
        """KSeF was read for the months the old first month left handled elsewhere: the import is
        refused rather than dated against months it did not read."""
        self._elsewhere("FV/1", 1)
        converted = entries._in_pln

        def moving(sales: list) -> object:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=month(5))
            return converted(sales)

        with mock.patch.object(entries, "_in_pln", side_effect=moving):
            response = self._import()

        self.assertContains(
            response, "Not imported: your business start date or first month changed while importing. Import again."
        )
        assert not RegisterEntry.objects.exists()

    def test_a_first_month_saved_while_ksef_found_nothing_refuses_the_import(self) -> None:
        """KSeF had nothing for the old months; the new ones may hold invoices, so the import says
        to import again rather than that KSeF has none."""
        sales = reading.sales

        def moving(*args: object, **kwargs: object) -> object:
            found = sales(*args, **kwargs)  # ty: ignore[invalid-argument-type]
            Seller.objects.filter(pk=self.seller.pk).update(first_month=month(9))
            return found

        with mock.patch.object(reading, "sales", side_effect=moving):
            response = self._import()

        self.assertContains(
            response, "Not imported: your business start date or first month changed while importing. Import again."
        )


class UnderTheLockTests(RevenueTestCase):
    def test_an_upload_dates_its_rows_against_the_first_month_saved_meanwhile(self) -> None:
        """The seller handed in was read before the first month moved to May: May's row is then a
        month kept here, and left out."""
        xml = self._file(
            _row(datetime.date(YEAR, 3, 31), "FV/3", "1000.00"), _row(datetime.date(YEAR, 5, 31), "FV/5", "1000.00")
        )
        read_before = Seller.objects.get(pk=self.seller.pk)
        Seller.objects.filter(pk=self.seller.pk).update(first_month=month(5))

        uploaded = entries.upload(read_before, xml)

        assert (uploaded.added, uploaded.left_out) == (1, 1)
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/3"]


class FilingTests(RevenueTestCase):
    def _filing_page(self, year: int = YEAR) -> str:
        return self.client.get(reverse("filing_list", kwargs={"pk": self.seller.pk, "year": year})).content.decode()

    def _produce(self):  # noqa: ANN202
        return self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_the_register_is_built_once(self) -> None:
        """Under the write lock, from the gaps filled before it."""
        self._issued(7)
        self._entry()

        with mock.patch.object(ewidencja, "register", wraps=ewidencja.register) as built:
            self._produce()

        assert Filing.objects.exists()
        assert built.call_count == 1

    def test_a_year_still_running_or_a_file_in_flight_is_refused_before_the_register_is_built(self) -> None:
        """Neither depends on what the register holds, so neither reads the year's invoices."""
        self._issued(7)
        self._produce()
        Filing.objects.update(state=Filing.State.SENDING, sent_at=timezone.now())

        with mock.patch.object(ewidencja, "register", wraps=ewidencja.register) as built:
            in_flight = self._produce()
            running = self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR + 1}))

        assert refused(in_flight, to=reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR})) == (
            f"Not produced: the Ministry is still processing a file for {YEAR}."
        )
        assert refused(running, to=reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR + 1})) == (
            f"Not produced: from 1 January {YEAR + 2}."
        )
        assert built.call_count == 0


class WaysInTestCase(RevenueTestCase):
    def _ways_in(self, query: str = ""):  # noqa: ANN202
        return self.client.get(f"{self._url('joining_revenue')}{query}")

    def _way_in(self, query: str = ""):  # noqa: ANN202
        return self.client.get(f"{self._url('joining_revenue_entries')}{query}")

    def _contract(self, rate: str, *, start: datetime.date, end: datetime.date, buyer: str = "Other GmbH") -> None:
        """Another contract of the seller's, at a ryczałt rate, for a client of its own."""
        make_contract(
            self.user,
            name=buyer.upper(),
            seller=self.seller,
            buyer_country="DE",
            start_date=start,
            end_date=end,
            ryczalt_rate=D(rate),
        )
        Buyer.objects.filter(contracts__name=buyer.upper()).update(name=buyer)


class WaysInPageTests(WaysInTestCase):
    def test_it_asks_where_the_register_was_kept(self) -> None:
        """Nothing chosen yet: each answer links to the page with it chosen."""
        response = self._ways_in()

        revenue = self._url("joining_revenue")
        self.assertContains(response, "Where did you keep your register?")
        self.assertContains(response, f'<a href="{revenue}?from=app">In an invoicing or accounting app</a>', html=True)
        self.assertContains(response, f'<a href="{revenue}?from=ksef">I issued my invoices in KSeF</a>', html=True)
        self.assertContains(response, f'<a href="{revenue}?from=typed">Somewhere else</a>', html=True)
        self.assertContains(response, f'<a href="{revenue}?from=none">I had no revenue before July</a>', html=True)
        self.assertNotContains(response, 'aria-current="true"')
        self.assertContains(response, f"<p>Bring over your register entries for January to June {YEAR}.</p>")
        self.assertContains(response, "<p>How depends on where you kept your register.</p>")
        self.assertContains(response, '<div class="info-box">', count=1)

    def test_continue_saves_the_answer_and_the_step_shows_it_again(self) -> None:
        """Opened again without `?from=`, as Back from the check opens it."""
        self.client.post(self._url("joining_revenue"), {"from": "none", "months": self._ways_in().context["months"]})

        self.seller.refresh_from_db()
        assert self.seller.joining_register_kept == "none"
        self.assertContains(self._ways_in(), 'aria-current="true">I had no revenue before July</a>')

    def test_an_answer_chosen_on_the_page_shows_over_the_saved_one(self) -> None:
        self.seller.joining_register_kept = "typed"
        self.seller.save()

        self.assertContains(self._ways_in("?from=app"), 'aria-current="true">In an invoicing or accounting app</a>')

    def test_continue_opens_the_way_in_of_the_answer(self) -> None:
        """Its own page, Back on it opening the question again."""
        response = self.client.post(self._url("joining_revenue"), {"from": "typed"})

        self.assertRedirects(response, self._url("joining_revenue_entries"))
        page = self._way_in()
        self.assertContains(page, "<p>Add each row of your register as an entry.</p>")
        self.assertNotContains(page, "Where did you keep your register?")
        self.assertContains(page, f'<a href="{self._url("joining_revenue")}" class="btn btn-secondary">Back</a>')

    def test_the_way_in_with_no_answer_that_brings_entries_opens_the_question(self) -> None:
        self.assertRedirects(self._way_in(), self._url("joining_revenue"))
        self.assertRedirects(self._way_in("?from=none"), self._url("joining_revenue"))

    def test_continue_with_nothing_chosen_keeps_the_saved_answer(self) -> None:
        self.seller.joining_register_kept = "typed"
        self.seller.save()

        self.client.post(self._url("joining_revenue"), {"from": ""})

        self.seller.refresh_from_db()
        assert self.seller.joining_register_kept == "typed"

    def test_no_revenue_sent_for_months_since_changed_is_refused(self) -> None:
        """Said of January to June; the first month moved to September meanwhile, so it would say
        nothing of July and August. The question is drawn again for the months as they stand."""
        drawn = self._ways_in().context["months"]
        Seller.objects.filter(pk=self.seller.pk).update(first_month=month(9))

        response = self.client.post(self._url("joining_revenue"), {"from": "none", "months": drawn})

        assert response.status_code == 200
        self.assertContains(response, views.MONTHS_CHANGED)
        self.assertContains(response, f"Bring over your register entries for January to August {YEAR}.")
        assert Seller.objects.get().joining_register_kept == ""

        self.client.post(self._url("joining_revenue"), {"from": "none", "months": response.context["months"]})

        assert Seller.objects.get().joining_register_kept == "none"

    def test_no_revenue_stays_on_the_page_and_continue_opens_the_check(self) -> None:
        self.assertContains(self._ways_in("?from=none"), 'aria-current="true">I had no revenue before July</a>')

        months = self._ways_in().context["months"]
        response = self.client.post(self._url("joining_revenue"), {"from": "none", "months": months})

        self.assertRedirects(response, self._url())

    def test_an_app_uploads_its_jpk_ewp_on_the_page(self) -> None:
        response = self._way_in("?from=app")

        self.assertContains(response, f"create a JPK_EWP for 1 January to 30 June {YEAR} and upload it below.")
        self.assertContains(
            response,
            f'formaction="{self._url("joining_upload")}" formenctype="multipart/form-data">Upload</button>',
        )
        self.assertNotContains(response, "Import from KSeF")

    def test_a_business_started_in_the_year_produces_its_jpk_ewp_from_the_start(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 5, 10)
        self.seller.save()

        self.assertContains(self._way_in("?from=app"), f"create a JPK_EWP for 10 May to 30 June {YEAR}")

    def test_an_answer_it_does_not_have_chooses_none(self) -> None:
        self.assertNotContains(self._ways_in("?from=elsewhere"), 'aria-current="true"')

    def test_continue_opens_the_check(self) -> None:
        response = self.client.post(self._url("joining_revenue"))

        self.assertRedirects(response, self._url())

    def test_a_first_month_in_january_has_no_ways_in(self) -> None:
        self.seller.first_month = month(1)
        self.seller.save()

        assert self._ways_in().status_code == 404
        for name in ("joining_upload", "joining_import", "joining_entry", "joining_token"):
            assert self.client.post(self._url(name)).status_code == 404


class RateTests(WaysInTestCase):
    """The rate an entry imported or typed in takes follows the year's contracts: the contracts
    whose term overlaps the first month's year."""

    def test_one_contract_gives_its_rate_as_text(self) -> None:
        """The menu for another rate is folded under the text, closed, at the contract's rate, so
        it sends that rate unless another is chosen, and opening it keeps what is typed."""
        response = self._way_in("?from=ksef")

        self.assertContains(response, "12%, as on your contract with <span data-unmarked>Example AG</span>.")
        self.assertContains(response, '<label for="rate">Ryczałt rate</label>')
        self.assertContains(response, '<details class="fold-line mt-2" data-rate-fold="12.00">')
        self.assertContains(response, "Different rate?</summary>")
        self.assertContains(response, '<option value="12.00" selected>12% · IT services</option>', html=True)
        self.assertNotContains(response, 'type="hidden" name="rate"')

    def test_several_contracts_at_one_rate_give_it_as_text(self) -> None:
        self._contract("12", start=month(3), end=month(12))

        self.assertContains(self._way_in("?from=typed"), "12%, as on your contracts.")

    def test_contracts_outside_the_year_are_not_counted(self) -> None:
        """One ended in the year before and one starts in the year after: neither overlaps it, so
        there is no contract, and the menu asks for the rate the contract will have."""
        self.contract.end_date = datetime.date(YEAR - 1, 12, 31)
        self.contract.save()
        self._contract("8.5", start=datetime.date(YEAR + 1, 1, 1), end=datetime.date(YEAR + 1, 12, 31))

        response = self._way_in("?from=ksef")

        assert entries.year_contracts(self.seller).contracts == ()
        self.assertContains(response, '<option value="12.00" selected>12% · IT services</option>', html=True)
        self.assertContains(response, "Choose the rate your contract will have.")
        self.assertNotContains(response, "as on your contract")

    def test_no_contract_offers_the_menu_at_twelve_percent(self) -> None:
        self.contract.delete()

        response = self._way_in("?from=typed")

        self.assertContains(response, '<option value="12.00" selected>12% · IT services</option>', html=True)
        self.assertContains(response, "Choose the rate your contract will have.")

    def test_contracts_at_several_rates_choose_nothing_and_say_so(self) -> None:
        """The notice opens the way in, whichever it is, before anything comes in."""
        self._contract("8.5", start=month(9), end=month(12))
        notice = f"Your contracts for {YEAR} have different ryczałt rates."

        response = self._way_in("?from=ksef")

        self.assertContains(response, '<option value="" selected>Choose a rate</option>', html=True)
        self.assertNotContains(response, "selected>12%")
        self.assertNotContains(response, "selected>8.5%")
        self.assertNotContains(response, "Choose the rate your contract will have.")
        self.assertContains(response, notice)
        self.assertContains(self._way_in("?from=app"), notice)
        assert entries.year_contracts(self.seller).rate is None

    def test_a_rate_carried_back_opens_the_menu_at_it(self) -> None:
        """An action coming back carries the rate it was sent, which stays chosen."""
        response = self._way_in("?from=ksef&rate=8.50")

        self.assertContains(response, '<details class="fold-line mt-2" data-rate-fold="12.00" open>')
        self.assertContains(response, '<option value="8.50" selected>8.5% · Other services</option>', html=True)
        self.assertNotContains(response, "Choose the rate your contract will have.")

    def test_the_menu_offers_the_rates_the_register_takes(self) -> None:
        """12.5% too, which no contract is at, as the Register tab's Add entry and Import from KSeF
        offer it."""
        response = self._way_in("?from=typed")

        rates = [value for value, _ in response.context["ryczalt_rates"]]
        assert [entries.chosen_rate(value) for value in rates] == list(entries.ENTRY_RATES)
        self.assertContains(response, '<option value="12.50">12.5% · Part over 100 000 zł</option>', html=True)

    def test_a_rate_no_contract_takes_is_carried_back(self) -> None:
        """An entry added at 12.5% comes back with the menu open at it."""
        response = self.client.post(
            self._url("joining_entry"),
            {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "70000.00", "rate": "12.50"},
            follow=True,
        )

        assert RegisterEntry.objects.get().rate == D("12.5")
        self.assertRedirects(response, f"{self._url('joining_revenue_entries')}?from=typed&rate=12.50")
        self.assertContains(response, '<details class="fold-line mt-2" data-rate-fold="12.00" open>')
        self.assertContains(response, '<option value="12.50" selected>12.5% · Part over 100 000 zł</option>', html=True)

    def test_a_rate_the_menu_does_not_hold_is_ignored(self) -> None:
        response = self._way_in("?from=ksef&rate=13")

        self.assertContains(response, '<details class="fold-line mt-2" data-rate-fold="12.00">')
        self.assertContains(response, '<option value="12.00" selected>12% · IT services</option>', html=True)

    def test_the_register_offers_the_same_rate(self) -> None:
        """Its import dialog reads the year's contracts too, so the two never offer different
        rates: nothing chosen where they have several."""
        seal_token(self.seller, "test-token")
        self._contract("8.5", start=month(9), end=month(12))

        response = self._register_page()

        self.assertContains(response, '<option value="" selected>Choose a rate</option>', html=True)
        self.assertNotContains(response, "selected>12%")


class TypedEntryTests(WaysInTestCase):
    def _add(self, **fields: str):  # noqa: ANN202
        data = {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "70000.00", "rate": "12.00"}

        return self.client.post(self._url("joining_entry"), {**data, **fields})

    def test_the_form_asks_for_every_column_of_the_register(self) -> None:
        """The guide says to copy each column from the previous register."""
        response = self._way_in("?from=typed")

        self.assertContains(response, '<span data-kind="invoice">Date of przychód</span>', html=True)
        self.assertContains(response, '<input type="hidden" id="difference" name="difference" value="">', html=True)
        self.assertContains(
            response, '<button type="button" data-value="" aria-current="true">Invoice</button>', html=True
        )
        for field in ("document", "amount", "ksef_number", "entered_on", "buyer_country", "buyer_tax_id", "note"):
            self.assertContains(response, f'id="{field}"')
        self.assertContains(response, '<option value="DE">Germany</option>', html=True)
        self.assertContains(
            response, '<button type="button" class="btn btn-secondary" data-opens="entry-dialog">Add entry</button>'
        )
        self.assertContains(response, f'<form method="post" action="{self._url("joining_entry")}" novalidate>')

    def test_an_entry_keeps_every_column_typed(self) -> None:
        """So the JPK_EWP states the buyer, the KSeF number, the note and the day it was entered
        as the previous register does."""
        self._add(
            amount="-210.00",
            ksef_number=KSEF_NUMBER.lower(),
            entered_on=f"{YEAR}-04-02",
            buyer_country="DE",
            buyer_tax_id="284719356",
            note="Korekta faktury FV/2/2026",
        )

        entry = RegisterEntry.objects.get()
        assert (entry.revenue_date, entry.entered_on) == (datetime.date(YEAR, 3, 31), datetime.date(YEAR, 4, 2))
        assert (entry.ksef_number, entry.buyer_country, entry.buyer_tax_id) == (KSEF_NUMBER, "DE", "284719356")
        assert entry.note == "Korekta faktury FV/2/2026"

    def test_a_buyer_anywhere_the_file_takes_can_be_stated(self) -> None:
        """India, for example."""
        response = self._way_in("?from=typed")
        self._add(buyer_country="IN", buyer_tax_id="AAACI1234A")

        self.assertContains(response, '<option value="IN">India</option>', html=True)
        assert RegisterEntry.objects.get().buyer_country == "IN"

    def test_a_refused_entry_keeps_every_column_typed(self) -> None:
        response = self._add(
            document="", ksef_number="FV-1", entered_on=f"{YEAR}-04-02", buyer_country="DE", buyer_tax_id="284719356"
        )

        self.assertContains(response, "Enter a valid KSeF number.")
        self.assertContains(response, 'value="FV-1"')
        self.assertContains(response, f'value="{YEAR}-04-02"')
        self.assertContains(response, '<option value="DE" selected>Germany</option>', html=True)
        self.assertContains(response, 'value="284719356"')

    def test_a_refused_entry_comes_back_in_its_dialog_without_a_summary(self) -> None:
        """A dialog has no box at the page's head: its fields in error open it (static/js/ui.js), the
        first of them focused."""
        response = self._add(document="", entered_on=f"{YEAR + 5}-01-01")

        page = response.content.decode()
        start = page.index('<dialog id="entry-dialog"')
        dialog = page[start : page.index("</dialog>", start)]
        assert page.count('aria-invalid="true"') == dialog.count('aria-invalid="true"') == 2
        assert "Enter the document number." in dialog
        assert "Enter today or earlier." in dialog
        self.assertNotContains(response, "data-error-summary")

    def test_entered_on_says_which_date_it_defaults_to(self) -> None:
        """The date of przychód for an invoice, the payment date for an FX difference."""
        invoice = self._way_in("?from=typed")
        difference = self._add(difference="1", document="")

        self.assertContains(invoice, '<span data-kind="invoice">date of przychód</span>', html=True)
        self.assertContains(difference, '<span data-kind="difference">payment date</span>', html=True)

    def test_an_entry_is_added_at_the_chosen_rate_on_its_revenue_date(self) -> None:
        response = self._add(rate="8.50")

        self.assertRedirects(
            response, f"{self._url('joining_revenue_entries')}?from=typed&rate=8.50", fetch_redirect_response=False
        )
        entry = RegisterEntry.objects.get()
        assert (entry.source, entry.kind) == (RegisterEntry.Source.TYPED, RegisterEntry.Kind.DOCUMENT)
        assert (entry.revenue_date, entry.entered_on) == (datetime.date(YEAR, 3, 31), datetime.date(YEAR, 3, 31))
        assert (entry.document, entry.amount, entry.rate) == ("FV/3/2026", D("70000.00"), D("8.5"))
        assert (entry.buyer_country, entry.buyer_tax_id, entry.ksef_number, entry.note) == ("", "", "", "")
        assert Seller.objects.get().joining_register_kept == "typed"
        self.assertContains(self.client.get(response.url), "Entry FV/3/2026 added.")

    def test_an_fx_difference_is_added_on_its_payment_date_after_the_first_month(self) -> None:
        """As the Register tab's form adds one: named by the earlier invoice it arose on."""
        response = self._add(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-08-05", amount="-20.00")

        self.assertRedirects(
            response, f"{self._url('joining_revenue_entries')}?from=typed&rate=12.00", fetch_redirect_response=False
        )
        entry = RegisterEntry.objects.get()
        assert (entry.kind, entry.revenue_date, entry.amount) == (
            RegisterEntry.Kind.DIFFERENCE,
            datetime.date(YEAR, 8, 5),
            D("-20.00"),
        )

    def test_the_list_says_to_open_each_invoice_with_no_buyer_tax_id(self) -> None:
        """Above the entries brought over, as the register leaves the tax ID empty only for an
        internal document or a fiscal report; gone once each invoice has one."""
        entries_page = f"{self._url('joining_revenue_entries')}?from=typed"
        notice = '<p class="notice">Open each invoice without a buyer\'s tax ID to add it.</p>'
        self._add()

        without = self.client.get(entries_page)
        RegisterEntry.objects.update(buyer_country="DE", buyer_tax_id="284719356")
        with_tax_id = self.client.get(entries_page)

        self.assertContains(without, notice, count=1, html=True)
        page = without.content.decode()
        assert page.index("without a buyer") < page.index('<p class="form-label">Entries</p>')
        self.assertNotContains(with_tax_id, "without a buyer")

    def test_an_entry_uploaded_with_no_buyer_leaves_out_the_buyer_tax_id_notice(self) -> None:
        """No buyer's country in the other app's register: a fiscal report or a sale to a private
        person, which has no tax ID to add. One uploaded with a country and no tax ID is noticed."""
        entries_page = f"{self._url('joining_revenue_entries')}?from=typed"
        self._add()

        RegisterEntry.objects.update(source=RegisterEntry.Source.UPLOADED, buyer_country="", buyer_tax_id="")
        without_buyer = self.client.get(entries_page)
        RegisterEntry.objects.update(buyer_country="DE")
        with_country = self.client.get(entries_page)

        self.assertNotContains(without_buyer, "without a buyer")
        self.assertContains(with_country, "without a buyer")

    def test_an_fx_difference_leaves_out_the_buyer_tax_id_notice(self) -> None:
        """An FX difference names the earlier invoice it arose on, which holds the buyer."""
        self._add(difference="1", revenue_date=f"{YEAR}-08-05", amount="-20.00")

        response = self.client.get(f"{self._url('joining_revenue_entries')}?from=typed")

        self.assertContains(response, "FV/3/2026")
        self.assertNotContains(response, "without a buyer")

    def test_an_invoice_already_in_the_register_is_refused(self) -> None:
        """Imported from KSeF, then typed in again: a second entry would count its przychód twice."""
        imported = self._entry(source=RegisterEntry.Source.KSEF, ksef_number=KSEF_NUMBER)

        response = self._add()

        assert response.status_code == 200
        self.assertContains(response, "Invoice FV/3/2026 is already in the register.")
        assert RegisterEntry.objects.get() == imported

    def test_an_fx_difference_keeps_the_answer_saved(self) -> None:
        """Sent here from the KSeF way in: the answer stays KSeF, added or refused."""
        self.seller.joining_register_kept = "ksef"
        self.seller.save()

        self._add(difference="1", revenue_date=f"{YEAR}-08-05", amount="-20.00")
        self._add(difference="1", document="")

        assert RegisterEntry.objects.count() == 1
        assert Seller.objects.get().joining_register_kept == "ksef"

    def test_an_fx_difference_says_what_it_is_named_and_dated_by(self) -> None:
        response = self._way_in("?from=typed")

        self.assertContains(response, "Of the invoice it arose on.")
        self.assertContains(response, "The day the money arrived.")

    def test_a_refused_fx_difference_stays_an_fx_difference(self) -> None:
        response = self._add(difference="1", document="")

        assert response.status_code == 200
        self.assertContains(response, '<input type="hidden" id="difference" name="difference" value="1">', html=True)
        self.assertContains(
            response, '<button type="button" data-value="1" aria-current="true">FX difference</button>', html=True
        )
        self.assertContains(response, '<span data-kind="difference">Paid on</span>', html=True)

    def test_every_entry_brought_over_is_listed_under_the_form_earliest_first(self) -> None:
        """Paid on is a field only for a document in another currency; an FX difference dated after
        the first month is listed too."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 2, 27), "4.3000")
        self._add(document="FV/3/2026", revenue_date=f"{YEAR}-03-31", amount="2000.00")
        self._add(document="FV/2/2026", revenue_date=f"{YEAR}-02-28", amount="1000.00", currency="EUR")
        self._add(difference="1", document="FV/1/2026", revenue_date=f"{YEAR}-07-05", amount="-20.00")
        eur = RegisterEntry.objects.get(document="FV/2/2026")

        response = self._way_in("?from=typed")

        page = response.content.decode()
        table = page[page.index("<caption") : page.index("</table>")]
        assert table.index("FV/2/2026") < table.index("FV/3/2026") < table.index("FV/1/2026")
        self.assertContains(response, "EUR 1\u2009000.00")
        self.assertContains(response, "PLN 2\u2009000.00")
        self.assertContains(response, '<td class="py-2.5 px-4">FX</td>', html=True)
        self.assertContains(response, '<td class="py-2.5 px-4">Invoice</td>', count=2, html=True)
        assert 'type="date"' not in table
        assert eur.paid_on is None

    def test_the_currency_is_the_year_s_contracts_one_currency(self) -> None:
        """With Paid on shown; contracts in two currencies leave it at PLN."""
        Contract.objects.filter(pk=self.contract.pk).update(currency="EUR")

        eur = self._way_in("?from=typed")

        self.assertContains(eur, '<option value="EUR" selected>EUR</option>', html=True)
        self.assertContains(eur, "<div data-foreign>")

        self._contract("12", start=datetime.date(YEAR, 1, 1), end=datetime.date(YEAR, 12, 31))
        Contract.objects.exclude(pk=self.contract.pk).update(currency="USD")

        self.assertContains(self._way_in("?from=typed"), '<option value="PLN" selected>PLN</option>', html=True)

    def test_paid_on_is_offered_only_for_an_invoice_in_another_currency(self) -> None:
        pln = self._way_in("?from=typed")
        eur = self._add(currency="EUR", document="")

        self.assertContains(pln, "<div data-foreign hidden>")
        self.assertContains(eur, "<div data-foreign>")
        # Hidden, it is disabled too, so it sends nothing.
        self.assertContains(pln, 'class="field w-full" disabled')
        self.assertNotContains(eur, 'class="field w-full" disabled')

    def test_a_refused_entry_comes_back_with_its_fields(self) -> None:
        """Back on the way in for entries typed in, the rate sent kept in the menu."""
        response = self._add(document="", revenue_date=f"{YEAR}-08-31", rate="8.50")

        assert response.status_code == 200
        assert not RegisterEntry.objects.exists()
        self.assertContains(response, "<p>Add each row of your register as an entry.</p>")
        self.assertContains(response, "Enter the document number.")
        self.assertContains(response, f"Enter a date before July {YEAR}.")
        self.assertContains(response, f'value="{YEAR}-08-31"')
        self.assertContains(response, '<option value="8.50" selected>8.5% · Other services</option>', html=True)
        self.assertContains(response, '<details class="fold-line mt-2" data-rate-fold="12.00" open>')
        # Drawn at Add entry's address, Continue still opens the check.
        self.assertContains(response, f'<form method="post" action="{self._url("joining_revenue_entries")}"')

    def test_a_refused_entry_at_the_contracts_rate_keeps_the_text(self) -> None:
        response = self._add(amount="")

        self.assertContains(response, "Enter the amount.")
        self.assertContains(response, "12%, as on your contract with <span data-unmarked>Example AG</span>.")


class WizardUploadTests(RevenueTestCase):
    def _upload_here(self, xml: bytes):  # noqa: ANN202
        return self.client.post(
            self._url("joining_upload"),
            {"file": SimpleUploadedFile("JPK_EWP.xml", xml, content_type="text/xml")},
            follow=True,
        )

    def test_the_upload_adds_the_entries_and_comes_back_to_the_step(self) -> None:
        response = self._upload_here(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00", rate=D("8.5"))))

        self.assertRedirects(response, f"{self._url('joining_revenue_entries')}?from=app")
        self.assertContains(response, "Added 1 entry.")
        entry = RegisterEntry.objects.get()
        assert (entry.source, entry.rate) == (RegisterEntry.Source.UPLOADED, D("8.5"))
        assert Seller.objects.get().joining_register_kept == "app"

    def test_another_nip_is_refused_under_the_upload(self) -> None:
        response = self._upload_here(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), nip="1234563218"))

        self.assertRedirects(response, f"{self._url('joining_revenue_entries')}?from=app")
        self.assertContains(
            response,
            '<p class="mt-3 notice notice-error" role="alert">'
            "Not uploaded: the file is for NIP 1234563218, not yours (5206611611).</p>",
            html=True,
        )
        assert not RegisterEntry.objects.exists()

    def test_no_file_is_refused(self) -> None:
        response = self.client.post(self._url("joining_upload"), follow=True)

        self.assertContains(response, "Not uploaded: choose a file.")


class WizardImportTests(ImportTestCase):
    def _url(self, name: str) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _import_here(self, rate: str = "12.00"):  # noqa: ANN202
        return self.client.post(self._url("joining_import"), {"rate": rate}, follow=True)

    def test_the_invoices_come_in_at_the_rate_offered(self) -> None:
        """The contract is at 8.5%, which the step offers and the import posts."""
        self.contract.ryczalt_rate = D("8.5")
        self.contract.save()
        self._elsewhere("FV/1", 1)
        page = self.client.get(f"{self._url('joining_revenue_entries')}?from=ksef")
        self.assertContains(page, '<option value="8.50" selected>8.5% · Other services</option>', html=True)

        response = self._import_here(rate="8.50")

        self.assertRedirects(response, f"{self._url('joining_revenue_entries')}?from=ksef&rate=8.50")
        self.assertContains(response, "Added 1 entry.")
        entry = RegisterEntry.objects.get()
        assert (entry.source, entry.document, entry.rate) == (RegisterEntry.Source.KSEF, "FV/1", D("8.5"))

    def test_with_a_token_it_offers_import_alone(self) -> None:
        response = self.client.get(f"{self._url('joining_revenue_entries')}?from=ksef")

        self.assertContains(response, f'formaction="{self._url("joining_import")}">Import from KSeF</button>')
        self.assertNotContains(response, 'id="ksef_token"')

    def test_without_a_token_import_waits_for_one(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"")

        response = self.client.get(f"{self._url('joining_revenue_entries')}?from=ksef")

        self.assertContains(response, f'formaction="{self._url("joining_import")}" disabled>Import from KSeF</button>')
        self.assertContains(response, "Save a KSeF token first.")
        self.assertContains(response, f'formaction="{self._url("joining_token")}">Save token</button>')
        self.assertContains(response, "with the Wystawianie faktur and Przeglądanie faktur permissions.")

    def test_a_token_that_cannot_read_shows_the_field_replacing_it(self) -> None:
        self._elsewhere("FV/1", 1)
        self.ksef.answer_next(Outcome.REFUSE_READ)

        response = self._import_here()

        self.assertContains(
            response,
            '<p class="notice" role="alert">Not imported: your KSeF token can only send invoices. '
            "Replace it with one that also has the Przeglądanie faktur permission.</p>",
            html=True,
        )
        self.assertContains(response, 'id="ksef_token"')
        assert not RegisterEntry.objects.exists()

    def test_a_token_ksef_refuses_shows_the_field_replacing_it(self) -> None:
        """A revoked or expired token: replaced on the step, which has its own Save token."""
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        response = self._import_here()

        self.assertContains(
            response,
            '<p class="notice" role="alert">Not imported: KSeF refused your token. Enter a new one.</p>',
            html=True,
        )
        self.assertContains(response, 'id="ksef_token"')

    def test_the_rate_chosen_survives_a_refused_import_and_a_token_saved(self) -> None:
        """8.5% chosen over the contract's 12%: KSeF refuses the token, a new one is saved, and the
        import tried again still posts 8.5%, as the step drawn each time chose it."""
        self._elsewhere("FV/1", 1)
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        refused = self._import_here(rate="8.50")
        self.assertRedirects(refused, f"{self._url('joining_revenue_entries')}?from=ksef&rate=8.50")
        self.assertContains(refused, '<option value="8.50" selected>8.5% · Other services</option>', html=True)

        saved = self.client.post(self._url("joining_token"), {"ksef_token": "new-token", "rate": "8.50"}, follow=True)
        self.assertRedirects(saved, f"{self._url('joining_revenue_entries')}?from=ksef&rate=8.50")
        self.assertContains(saved, '<option value="8.50" selected>8.5% · Other services</option>', html=True)

        self._import_here(rate="8.50")
        assert RegisterEntry.objects.get().rate == D("8.5")

    def test_a_token_too_long_is_refused(self) -> None:
        sealed = self.seller.ksef_token_sealed

        response = self.client.post(self._url("joining_token"), {"ksef_token": "9" * 1001}, follow=True)

        self.assertContains(response, "Enter at most 1000 characters.")
        self.seller.refresh_from_db()
        assert self.seller.ksef_token_sealed == sealed

    def test_a_request_ksef_denies_shows_the_field_replacing_the_token(self) -> None:
        """A 403 other than a token that can only send: the message says to try again or generate a
        new token, so the field to enter one is there."""
        details = spec.ForbiddenProblemDetails(
            title="Forbidden",
            status=403,
            detail="Zablokowane.",
            reasonCode="security-service-blocked",
            security={"incidentId": "1", "clientIp": "192.0.2.1"},
            timestamp=timezone.now(),
        )
        error = KSeFPermissionDeniedError(403, "Forbidden", details)
        with mock.patch.object(Ksef, "schedule_export", side_effect=error), self.assertLogs("wad.ksef.reading"):
            response = self._import_here()

        self.assertContains(
            response,
            '<p class="notice" role="alert">Not imported: KSeF refused the request. '
            "Try again later, or generate a new token.</p>",
            html=True,
        )
        self.assertContains(response, 'id="ksef_token"')

    def test_ksef_unreachable_is_said_under_the_import(self) -> None:
        self._elsewhere("FV/1", 1)
        self.ksef.answer_next(Outcome.UNREACHABLE)

        response = self._import_here()

        self.assertContains(
            response,
            '<p class="mt-3 notice notice-error" role="alert">'
            "Not imported: KSeF could not be reached. Try again later.</p>",
            html=True,
        )
        self.assertNotContains(response, 'id="ksef_token"')
        assert not RegisterEntry.objects.exists()

    def test_ksef_limiting_requests_is_said_under_the_import(self) -> None:
        """With the wait KSeF asks for, in whole minutes."""
        self._elsewhere("FV/1", 1)
        self.ksef.answer_next(Outcome.LIMIT_REQUESTS)

        response = self._import_here()

        self.assertContains(
            response,
            '<p class="mt-3 notice notice-error" role="alert">'
            "Not imported: KSeF is limiting requests. Try again in 1 minute.</p>",
            html=True,
        )
        assert not RegisterEntry.objects.exists()

    def test_another_refusal_is_said_under_the_import(self) -> None:
        response = self._import_here()

        self.assertContains(
            response,
            '<p class="mt-3 notice notice-error" role="alert">'
            f"Not imported: KSeF has no invoices you issued from 1 January to 31 July {YEAR}.</p>",
            html=True,
        )
        self.assertNotContains(response, 'id="ksef_token"')

    def test_a_session_without_the_data_key_logs_in_again(self) -> None:
        del self.client.cookies[keys.COOKIE_NAME]

        self.assertContains(self._import_here(), "Log in again to import from KSeF.")


# The token typed into Earlier revenue, in place of none.
NEW_TOKEN = "new-token"


class TokenTests(ImportTestCase):
    """Saving a KSeF token on Earlier revenue checks at once, with one small read, whether it can
    read invoices."""

    def setUp(self) -> None:
        super().setUp()

        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"")

    def _url(self, name: str) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _save(self, token: str = NEW_TOKEN):  # noqa: ANN202
        return self.client.post(self._url("joining_token"), {"ksef_token": token}, follow=True)

    def _stored(self) -> str:
        self.seller.refresh_from_db()

        return keys.unseal(self.seller, self.data_key)

    def test_a_token_that_reads_is_saved(self) -> None:
        response = self._save()

        self.assertRedirects(response, f"{self._url('joining_revenue_entries')}?from=ksef")
        self.assertContains(response, "Token saved.")
        assert self._stored() == NEW_TOKEN
        self.assertContains(response, f'formaction="{self._url("joining_import")}">Import from KSeF</button>')
        self.assertNotContains(response, 'id="ksef_token"')

    def test_a_token_that_can_only_send_is_saved_with_the_field_replacing_it(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE_READ)

        response = self._save()

        assert self._stored() == NEW_TOKEN
        self.assertContains(
            response,
            '<p class="notice" role="alert">Token saved, but it can only send invoices. '
            "To import, replace it with one that also has the Przeglądanie faktur permission.</p>",
            html=True,
        )
        self.assertContains(response, 'id="ksef_token"')

    def test_a_token_ksef_refuses_is_not_saved(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        response = self._save()

        assert self._stored() == ""
        self.assertContains(response, "KSeF refused this token. Check it or generate a new one.")
        self.assertContains(response, 'aria-invalid="true"')

    def test_a_token_ksef_could_not_be_asked_about_is_saved(self) -> None:
        self.ksef.answer_next(Outcome.UNREACHABLE)

        response = self._save()

        assert self._stored() == NEW_TOKEN
        self.assertContains(response, "Token saved. Not checked: KSeF could not be reached. Try again later.")

    def test_ksef_limiting_requests_is_said_as_the_import_says_it(self) -> None:
        """The token is saved unchecked, and the step says KSeF is limiting requests, with the wait
        it asks for, as Import does, rather than that it could not be reached."""
        self.ksef.answer_next(Outcome.LIMIT_REQUESTS)

        response = self._save()

        assert self._stored() == NEW_TOKEN
        self.assertContains(response, "Token saved. Not checked: KSeF is limiting requests. Try again in 1 minute.")

    def test_a_read_ksef_refuses_for_another_reason_is_not_saved(self) -> None:
        """KSeF answered, refusing the query: the token is not saved as if it had not been asked."""
        error = KSeFApiError(400, ExceptionCode.VALIDATION_ERROR, "Invalid token.")
        with (
            mock.patch.object(Ksef, "search", side_effect=error),
            self.assertLogs("wad.ksef.reading", "WARNING") as logged,
        ):
            response = self._save()

        assert self._stored() == ""
        self.assertContains(
            response, "KSeF could not check this token. Make sure it&#x27;s correct, or try again later."
        )
        self.assertContains(response, 'aria-invalid="true"')
        assert logged.output[0].startswith("WARNING:wad.ksef.reading:KSeF refused a read of the invoices of seller")

    def test_a_refused_replacement_keeps_the_field_and_the_old_token(self) -> None:
        """A seller whose stored token KSeF refuses replaces it, mistypes the new one, and is shown
        the field again with why, the old token kept."""
        seal_token(self.seller, "old-token", self.data_key)
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        response = self._save()

        assert self._stored() == "old-token"
        self.assertContains(response, 'id="ksef_token"')
        self.assertContains(response, "KSeF refused this token. Check it or generate a new one.")
        self.assertContains(response, 'aria-invalid="true"')

    def test_a_nip_saved_while_ksef_checks_the_token_refuses_it(self) -> None:
        """Checked for the old NIP: the token is not saved under the new one."""
        checked = reading.can_read

        def moving(*args: object) -> bool:
            Seller.objects.filter(pk=self.seller.pk).update(nip="1234563218")
            return checked(*args)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(reading, "can_read", side_effect=moving):
            response = self._save()

        assert self._stored() == ""
        self.assertContains(
            response, "Not saved: your NIP or password changed while KSeF checked the token. Save it again."
        )

    def test_a_password_set_while_ksef_checks_the_token_refuses_it(self) -> None:
        """A password reset meanwhile replaced the data key this session holds: a token sealed under
        it would open nowhere, so it is not saved."""
        checked = reading.can_read

        def resetting(*args: object) -> bool:
            user = User.objects.get(pk=self.user.pk)
            user.set_password("another password")
            user.save()
            return checked(*args)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(reading, "can_read", side_effect=resetting):
            response = self.client.post(self._url("joining_token"), {"ksef_token": NEW_TOKEN})

        self.seller.refresh_from_db()
        assert not self.seller.ksef_token_sealed
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Not saved: your NIP or password changed while KSeF checked the token. Save it again."
        ]

    def test_a_403_for_another_reason_is_not_saved(self) -> None:
        """Blocked by KSeF's security, say: not a token that still sends, so nothing is replaced."""
        details = spec.ForbiddenProblemDetails(
            title="Forbidden",
            status=403,
            detail="Zablokowane.",
            reasonCode="security-service-blocked",
            security={"incidentId": "1", "clientIp": "192.0.2.1"},
            timestamp=timezone.now(),
        )
        error = KSeFPermissionDeniedError(403, "Forbidden", details)
        with (
            mock.patch.object(Ksef, "search", side_effect=error),
            self.assertLogs("wad.ksef.reading", "WARNING") as logged,
        ):
            response = self._save()

        assert self._stored() == ""
        self.assertContains(
            response, "KSeF could not check this token. Make sure it&#x27;s correct, or try again later."
        )
        assert logged.output == [
            (
                f"WARNING:wad.ksef.reading:KSeF refused a read of the invoices of seller {self.seller.pk}: "
                "security-service-blocked"
            )
        ]

    def test_an_empty_token_is_refused(self) -> None:
        self.assertContains(self._save("  "), "Enter the token.")
        assert self._stored() == ""

    def test_a_session_without_the_data_key_logs_in_again(self) -> None:
        del self.client.cookies[keys.COOKIE_NAME]

        response = self._save()

        self.assertContains(response, "Log in again to save the KSeF token.")
        assert self._stored() == ""


class MismatchTests(RevenueTestCase):
    """The check notices entries, however they came in, that leave the year at two rates."""

    def test_entries_at_a_rate_other_than_the_contracts_name_their_months(self) -> None:
        self._entry(rate=D("8.5"))
        self._entry(document="FV/5/2026", revenue_date=datetime.date(YEAR, 5, 31), rate=D("8.5"))
        self._entry(document="FV/1/2026", revenue_date=datetime.date(YEAR, 1, 31))

        response = self._check()

        self.assertContains(response, f"Your entries for March and May {YEAR} are at 8.5%. Your contract is at 12%.")
        self.assertContains(
            response,
            "If your contract's rate is wrong, change it. Otherwise, file your PIT-28 in e-Urząd Skarbowy: "
            "Work Another Day doesn't produce it for a year with two rates.",
        )

    def test_a_typed_entry_is_noticed(self) -> None:
        self.client.post(
            reverse("joining_entry", kwargs={"pk": self.seller.pk}),
            {"revenue_date": f"{YEAR}-02-28", "document": "FV/2", "amount": "100.00", "rate": "8.50"},
        )

        self.assertContains(self._check(), f"Your entries for February {YEAR} are at 8.5%.")

    def test_an_uploaded_entry_is_noticed(self) -> None:
        self._upload(self._file(_row(datetime.date(YEAR, 4, 30), "FV/4", "1000.00", rate=D("15"))))

        self.assertContains(self._check(), f"Your entries for April {YEAR} are at 15%.")

    def test_without_a_contract_two_rates_name_each_rates_months(self) -> None:
        self.contract.delete()
        self._entry()
        self._entry(document="FV/5/2026", revenue_date=datetime.date(YEAR, 5, 31), rate=D("8.5"))

        response = self._check()

        self.assertContains(
            response, f"Your entries for March {YEAR} are at 12%. Your entries for May {YEAR} are at 8.5%."
        )
        self.assertContains(response, "If an entry's rate is wrong, change it.")

    def test_entries_at_the_contracts_rate_are_not_noticed(self) -> None:
        self._entry()

        assert joining.rate_mismatch(self.seller) is None
        self.assertNotContains(self._check(), "a year with two rates")

    def test_entries_at_one_rate_without_a_contract_are_not_noticed(self) -> None:
        self.contract.delete()
        self._entry(rate=D("8.5"))

        assert joining.rate_mismatch(self.seller) is None

    def test_an_fx_difference_from_the_first_month_on_is_not_counted(self) -> None:
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 8, 5), rate=D("8.5"))

        assert joining.rate_mismatch(self.seller) is None

    def test_several_contracts_are_named_as_such(self) -> None:
        """Two contracts at 12% and 15% in the year: an entry at 8.5% is at neither."""
        make_contract(
            self.user, name="OTHER", seller=self.seller, start_date=month(8), end_date=month(12), ryczalt_rate=D(15)
        )
        self._entry(rate=D("8.5"))

        response = self._check()

        self.assertContains(response, "Your contracts are at 12% and 15%.")
        self.assertContains(response, "If a contract's rate is wrong, change it.")


class ImportMismatchTests(ImportTestCase):
    def test_an_imported_entry_is_noticed(self) -> None:
        self._elsewhere("FV/6", 6)
        self.client.post(reverse("joining_import", kwargs={"pk": self.seller.pk}), {"rate": "8.50"})

        response = self.client.get(reverse("joining_revenue_check", kwargs={"pk": self.seller.pk}))

        self.assertContains(response, f"Your entries for June {YEAR} are at 8.5%. Your contract is at 12%.")


class ContractFormRateTests(RevenueTestCase):
    """A seller's first contract is offered at the one rate its earlier entries hold."""

    def _form(self, query: str = ""):  # noqa: ANN202
        return self.client.get(f"{reverse('contract_create')}{query}")

    def test_the_only_seller_without_a_contract_gets_its_entries_rate(self) -> None:
        self.contract.delete()
        self._entry(rate=D("8.5"))

        self.assertContains(self._form(), '<option value="8.50" selected>', html=False)

    def test_a_seller_named_in_the_address_is_chosen_with_its_entries_rate(self) -> None:
        """With two sellers, the address names which one the contract is for."""
        self.contract.delete()
        self._entry(rate=D("8.5"))
        make_seller(self.user, "NL")

        response = self._form(f"?seller={self.seller.pk}")

        self.assertContains(response, '<option value="8.50" selected>', html=False)
        assert response.context["selected_seller"] == str(self.seller.pk)
        assert self._form().context["selected_ryczalt_rate"] == "12.00"

    def test_each_seller_carries_its_first_contract_rate_for_the_form_to_follow(self) -> None:
        """Choosing another seller on a new contract offers that seller's rate, not the first's
        (static/js/contract-form.js): each option carries its own, and the form the usual one."""
        self.contract.delete()
        self._entry(rate=D("8.5"))
        other = make_seller(self.user, "NL")

        page = self._form(f"?seller={self.seller.pk}").content.decode()

        assert 'data-default-rate="12.00"' in page
        assert f'value="{self.seller.pk}" data-name="{self.seller.name}"' in page
        assert 'data-ryczalt data-rate="8.50"' in page
        assert f'value="{other.pk}" data-name="{other.name}" data-country="NL" data-rate' not in page

    def test_a_rate_chosen_by_hand_is_remembered_on_a_refused_form(self) -> None:
        """Posted back, so a seller chosen while correcting the form no longer moves the rate."""
        response = self.client.post(reverse("contract_create"), {"ryczalt_rate": "15.00", "ryczalt_rate_chosen": "1"})

        self.assertContains(
            response, '<input type="hidden" id="ryczalt_rate_chosen" name="ryczalt_rate_chosen" value="1">', html=True
        )

    def test_editing_a_contract_follows_no_seller_rate(self) -> None:
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert "data-default-rate" not in page

    def test_a_seller_with_a_contract_gets_the_usual_rate(self) -> None:
        self._entry(rate=D("8.5"))

        assert self._form().context["selected_ryczalt_rate"] == "12.00"

    def test_entries_at_two_rates_give_the_usual_rate(self) -> None:
        self.contract.delete()
        self._entry(rate=D("8.5"))
        self._entry(document="FV/5/2026", revenue_date=datetime.date(YEAR, 5, 31))

        assert self._form().context["selected_ryczalt_rate"] == "12.00"

    def test_an_address_naming_no_seller_of_this_users_chooses_none(self) -> None:
        response = self._form("?seller=not-a-seller")

        assert response.context["selected_seller"] == ""


class WizardPaymentTests(ImportTestCase):
    """The day each invoice in another currency was paid, as Earlier revenue asks for it and lists it."""

    def _url(self, name: str) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _imported(self, *months: int) -> list[RegisterEntry]:
        """An invoice of 1,000 EUR at 4.2000 for each month, imported through the step."""
        for each in months:
            self._elsewhere(f"FV/{each}", each)
        self.client.post(self._url("joining_import"), {"rate": "12.00"})

        return list(RegisterEntry.objects.order_by("revenue_date"))

    def test_without_invoices_in_another_currency_there_are_no_payment_dates(self) -> None:
        self._elsewhere("FV/3", 3, domestic=True)

        response = self.client.post(self._url("joining_import"), {"rate": "12.00"}, follow=True)

        self.assertContains(response, "Added 1 entry.")
        self.assertNotContains(response, "Enter the payment date")

    def test_after_the_import_the_payment_dates_are_asked_for(self) -> None:
        self._elsewhere("FV/1", 1)
        self._elsewhere("FV/3", 3, domestic=True)

        response = self.client.post(self._url("joining_import"), {"rate": "12.00"}, follow=True)

        self.assertContains(response, "Added 2 entries. Enter the payment date on each foreign-currency invoice.")
        self.assertContains(response, "EUR 1\u2009000.00")
        self.assertContains(response, "PLN 5\u2009000.00")
        self.assertNotContains(response, 'name="paid_on_')

    def test_the_list_says_to_open_each_invoice_with_no_payment_date(self) -> None:
        """Above the entries brought over, while an invoice in another currency has no payment date;
        gone once each has one."""
        entries_page = f"{self._url('joining_revenue_entries')}?from=ksef"
        notice = '<p class="notice">Open each foreign-currency invoice to enter its payment date.</p>'
        self._elsewhere("FV/3", 3, domestic=True)
        (eur, _) = self._imported(1)

        unpaid = self.client.get(entries_page)
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 9), "4.3000")
        self.client.post(reverse("register_entry_payment", kwargs={"pk": eur.pk}), {"paid_on": f"{YEAR}-03-10"})
        paid = self.client.get(entries_page)

        self.assertContains(unpaid, notice, count=1, html=True)
        page = unpaid.content.decode()
        assert page.index("Open each foreign-currency invoice") < page.index('<p class="form-label">Entries</p>')
        self.assertNotContains(paid, "Open each foreign-currency invoice")

    def test_invoices_in_pln_leave_out_the_payment_date_notice(self) -> None:
        self._elsewhere("FV/3", 3, domestic=True)
        self.client.post(self._url("joining_import"), {"rate": "12.00"})

        response = self.client.get(f"{self._url('joining_revenue_entries')}?from=ksef")

        self.assertContains(response, "PLN 5\u2009000.00")
        self.assertNotContains(response, "Open each foreign-currency invoice")

    def test_the_check_names_the_invoices_with_no_payment_date(self) -> None:
        self._imported(1, 2)

        response = self.client.get(self._url("joining_revenue_check"))

        self.assertContains(
            response,
            "2 foreign-currency invoices have no payment date. "
            f'<a href="{self._url("joining_revenue_entries")}" class="link">Enter payment dates</a>.',
        )

    def test_the_check_leaves_out_an_invoice_with_its_fx_difference_typed_in(self) -> None:
        """An invoice corrected later takes its difference typed in rather than a payment date."""
        self._imported(1, 2)

        added = self.client.post(
            self._url("joining_entry"),
            {
                "difference": "1",
                "document": "FV/1",
                "revenue_date": f"{YEAR}-02-10",
                "amount": "35.00",
                "rate": "12.00",
            },
        )
        response = self.client.get(self._url("joining_revenue_check"))

        assert added.status_code == 302
        assert response.context["unpaid"] == 1
        self.assertContains(response, "1 foreign-currency invoice has no payment date.")

    def _early_difference(self):  # noqa: ANN202
        """Add an FX difference on February's invoice dated in January, before the invoice."""
        return self.client.post(
            self._url("joining_entry"),
            {
                "difference": "1",
                "document": "FV/2",
                "revenue_date": f"{YEAR}-01-10",
                "amount": "35.00",
                "rate": "12.00",
            },
            follow=True,
        )

    def test_an_fx_difference_dated_before_its_invoice_is_refused(self) -> None:
        """It arises on the invoice's payment, which comes after its date of przychód."""
        self._imported(2)

        response = self._early_difference()

        self.assertContains(response, f"Enter {last_day(2):%-d %B %Y} or later.")
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_an_fx_difference_on_a_paid_invoice_is_refused_whatever_its_date(self) -> None:
        """Its payment gives the invoice its difference already."""
        (invoice,) = self._imported(2)
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 9), "4.3000")
        self.client.post(reverse("register_entry_payment", kwargs={"pk": invoice.pk}), {"paid_on": f"{YEAR}-03-10"})

        response = self._early_difference()

        self.assertContains(
            response, "Invoice FV/2 has a payment date, so its FX difference is in the register already."
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_the_check_leaves_out_an_invoice_with_an_fx_difference_dated_before_it(self) -> None:
        """An invoice number names one invoice, so a difference typed in before the invoice was
        imported is the invoice's whatever its date."""
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            document="FV/2",
            entered_on=datetime.date(YEAR, 1, 10),
            revenue_date=datetime.date(YEAR, 1, 10),
            amount=D("35.00"),
        )
        self._imported(2)

        response = self.client.get(self._url("joining_revenue_check"))

        assert response.context["unpaid"] == 0

    def test_the_check_counts_the_fx_differences_worked_out_in_their_payment_months(self) -> None:
        """March's invoice paid in April counts its difference in April, as the register has it, and
        so does the Done page's Brought over; one paid in the first month counts in none of the
        months handled elsewhere."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")
        self.publisher.add_rate("EUR", datetime.date(YEAR, 4, 9), "4.2500")
        self.publisher.add_rate("EUR", datetime.date(YEAR, 5, 29), "4.3000")
        self.publisher.add_rate("EUR", datetime.date(YEAR, 7, 2), "4.4000")
        for revenue_date, document, paid_on in ((f"{YEAR}-03-31", "FV/3", "04-10"), (f"{YEAR}-05-31", "FV/5", "07-03")):
            self.client.post(
                self._url("joining_entry"),
                {
                    "revenue_date": revenue_date,
                    "document": document,
                    "amount": "1000.00",
                    "currency": "EUR",
                    "rate": "12.00",
                    "paid_on": f"{YEAR}-{paid_on}",
                },
            )

        months = self.client.get(self._url("joining_revenue_check")).context["months"]

        assert [(each.month, each.count, each.revenue) for each in months] == [
            (month(1), 0, D(0)),
            (month(2), 0, D(0)),
            (month(3), 1, D("4300.00")),
            (month(4), 1, D("-50.00")),
            (month(5), 1, D("4300.00")),
            (month(6), 0, D(0)),
        ]
        differences = [each for each in ewidencja.register(self.seller, YEAR).entries if each.kind == Kind.DIFFERENCE]
        assert sorted(each.amount for each in differences) == [D("-50.00"), D("100.00")]
        brought = joining.brought_over(self.seller, None)
        assert (brought.entries, brought.revenue) == (3, D("8550.00"))

    def test_an_entry_typed_in_another_currency_can_come_with_the_day_it_was_paid(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")
        self.publisher.add_rate("EUR", datetime.date(YEAR, 4, 9), "4.2500")

        response = self.client.post(
            self._url("joining_entry"),
            {
                "revenue_date": f"{YEAR}-03-31",
                "document": "FV/3",
                "amount": "1000.00",
                "currency": "EUR",
                "rate": "12.00",
                "paid_on": f"{YEAR}-04-10",
            },
            follow=True,
        )

        self.assertContains(response, "Entry FV/3 added.")
        entry = RegisterEntry.objects.get()
        assert (entry.paid_on, entry.exchange_difference) == (datetime.date(YEAR, 4, 10), D("-50.00"))

    def test_the_day_it_was_paid_is_listed(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")
        self.publisher.add_rate("EUR", datetime.date(YEAR, 4, 9), "4.2500")
        data = {"revenue_date": f"{YEAR}-03-31", "document": "FV/3", "amount": "1000.00", "currency": "EUR"}
        self.client.post(self._url("joining_entry"), {**data, "rate": "12.00", "paid_on": f"{YEAR}-04-10"})

        response = self.client.get(f"{self._url('joining_revenue_entries')}?from=typed")

        self.assertContains(response, f'<td class="py-2.5 pl-4">10 Apr {YEAR}</td>', html=True)


class CountedTwiceTests(RevenueTestCase):
    """An entry that may count a month's revenue again: its total, or an invoice under another
    number. It is noticed, never refused, and only where no KSeF number makes it an invoice of its
    own."""

    def _twice(self) -> list[tuple[str, tuple[str, ...]]]:
        found = ewidencja.counted_twice(joining.earlier_rows(self.seller))

        return [
            (each.entry.document, tuple(document for documents, _ in each.others for document in documents))
            for each in found
        ]

    def test_a_total_beside_its_invoices_is_noticed_on_the_check(self) -> None:
        total = self._entry(document=f"March {YEAR}", amount=D("70000.00"))
        self._entry(document="FV/1/2026", amount=D("40000.00"))
        self._entry(document="FV/2/2026", amount=D("30000.00"))

        response = self._check()

        edit = reverse("register_entry_edit", kwargs={"pk": total.pk})
        self.assertContains(
            response,
            f'<li>March: <a href="{edit}" class="link figures">March {YEAR}</a> (<span class="money">PLN 70\u2009000.00'
            '</span>) and <span class="figures">FV/1/2026, FV/2/2026</span> '
            '(<span class="money">PLN 70\u2009000.00</span>)</li>',
            html=True,
        )

    def test_adding_an_invoice_to_a_month_holding_its_total_is_noticed(self) -> None:
        """Added all the same: which of them is wrong only the seller can say. The step's page the
        entry comes back to says so, and so does the register."""
        self._entry(document=f"March {YEAR}")

        response = self.client.post(
            self._url("joining_entry"),
            {"revenue_date": f"{YEAR}-03-31", "document": "FV/7/2026", "amount": "70000.00", "rate": "12"},
            follow=True,
        )

        self.assertContains(response, "Entry FV/7/2026 added.")
        self.assertContains(response, "Revenue that may be counted twice:")
        assert self._twice() == [(f"March {YEAR}", ("FV/7/2026",))]
        self.assertContains(self._register_page(), "Revenue that may be counted twice:")

    def test_an_invoice_under_a_slightly_different_number_is_noticed(self) -> None:
        """Converted at another day's rate, it comes to a little less."""
        self._entry(document="FV 3/2026", amount=D("69500.00"))
        self._entry(ksef_number=KSEF_NUMBER)

        assert self._twice() == [("FV 3/2026", ("FV/3/2026",))]

    def test_the_same_number_written_with_a_zero_is_noticed(self) -> None:
        self._entry(document="FV/03/2026")
        self._entry(ksef_number=KSEF_NUMBER)

        assert self._twice() == [("FV/03/2026", ("FV/3/2026",))]

    def test_a_space_parts_two_figures_of_a_number(self) -> None:
        """As a slash does, so one typed inside a figure makes it another number."""
        spaced = self._entry(document="FV 7 2026")
        self._entry(document="FV/7/2026", ksef_number=KSEF_NUMBER)
        assert self._twice() == [("FV 7 2026", ("FV/7/2026",))]

        RegisterEntry.objects.filter(pk=spaced.pk).update(document="FV/12 34/2026")
        RegisterEntry.objects.filter(ksef_number=KSEF_NUMBER).update(document="FV/1234/2026")
        assert self._twice() == []

    def test_the_same_number_is_noticed_among_others_of_its_amount(self) -> None:
        """The same fee billed several times a month: only the one entered again is named."""
        self._entry(document="FV 3/2026")
        self._entry(ksef_number=KSEF_NUMBER)
        self._entry(document="FV/4/2026", ksef_number=OTHER_KSEF_NUMBER)

        assert self._twice() == [("FV 3/2026", ("FV/3/2026",))]

    def test_an_ordinary_month_of_several_invoices_is_not(self) -> None:
        """Of the same amount, or one coming to the others together: they are of one series."""
        self._entry(document="FV/3/2026", amount=D("5000.00"))
        self._entry(document="FV/4/2026", amount=D("5000.00"))
        self._entry(document="FV/5/2026", amount=D("10000.00"))

        assert self._twice() == []

    def test_invoices_of_the_same_amount_under_unlike_numbers_are_not(self) -> None:
        """Two apps' numbers, or a number each buyer gives: two invoices, to one buyer or to buyers
        with no tax number."""
        self._entry(document="A-17")
        invoice = self._entry(document="FV/5/2026")
        assert self._twice() == []

        # The month's own number, as one invoice a month from January has.
        for number in (f"FV/3/{YEAR}", f"3/{YEAR}", f"03/{YEAR}"):
            RegisterEntry.objects.filter(pk=invoice.pk).update(document=number)
            assert self._twice() == []

        self._entry(document="3F2A9C1B-0004", amount=D("140000.00"))
        assert self._twice() == []

    def test_the_same_figures_in_another_order_or_part_of_them_are_not(self) -> None:
        """The first invoice of 2 March and the second of 1 March, and two of a series with no year,
        numbered as the year and the month are."""
        for number, other in ((f"FV/1/2/03/{YEAR}", f"FV/2/1/03/{YEAR}"), (f"FV/{YEAR % 100}", "FV/3")):
            with self.subTest(number=number):
                RegisterEntry.objects.all().delete()
                self._entry(document=number)
                self._entry(document=other)

                assert self._twice() == []

    def test_a_name_beside_the_same_name_with_a_number_is_not(self) -> None:
        self._entry(document="Consulting")
        self._entry(document="Consulting 2")

        assert self._twice() == []

    def test_each_invoice_of_the_number_is_noticed_with_its_own_amount(self) -> None:
        """A number written with no letters may be that of either series: of its buyer's alone, or of
        both where neither names one."""
        self._entry(document="3/2026", buyer_country="DE", buyer_tax_id="123456789")
        self._entry(document="A/3/2026", buyer_country="DE", buyer_tax_id="123456789")
        other = self._entry(document="FV/3/2026", buyer_country="DE", buyer_tax_id="987654321")
        assert self._twice() == [("3/2026", ("A/3/2026",))]

        RegisterEntry.objects.filter(pk=other.pk).update(buyer_tax_id="")
        assert self._twice() == [("3/2026", ("A/3/2026", "FV/3/2026"))]
        self.assertContains(
            self._check(),
            '<span class="figures">A/3/2026</span> (<span class="money">PLN 70\u2009000.00</span>), '
            '<span class="figures">FV/3/2026</span> (<span class="money">PLN 70\u2009000.00</span>)</li>',
        )

    def test_one_that_may_be_either_of_two_buyers_is_noticed_with_both(self) -> None:
        self._entry(document="FV 3/2026", buyer_country="DE", buyer_tax_id="123456789")
        self._entry(document="FV/03/2026")
        self._entry(ksef_number=KSEF_NUMBER, buyer_country="DE", buyer_tax_id="987654321")

        assert self._twice() == [("FV 3/2026", ("FV/03/2026", "FV/3/2026"))]

    def test_an_invoice_is_found_behind_many_of_other_series(self) -> None:
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            self._entry(document=f"{letter}/3/2026", amount=D("100.00"), ksef_number=f"{KSEF_NUMBER[:-1]}{letter}")
        self._entry(document="3/2026")
        self._entry(ksef_number=KSEF_NUMBER)

        assert self._twice() == [("3/2026", ("FV/3/2026",))]

    def test_a_total_and_an_invoice_entered_again_are_both_noticed(self) -> None:
        self._entry(document=f"March {YEAR}", amount=D("140000.00"))
        self._entry(document="FV 3/2026")
        self._entry(ksef_number=KSEF_NUMBER)

        assert self._twice() == [
            ("FV 3/2026", ("FV/3/2026",)),
            (f"March {YEAR}", ("FV 3/2026", "FV/3/2026")),
        ]

    def test_an_invoice_of_another_amount_is_not(self) -> None:
        self._entry(document=f"March {YEAR}")
        self._entry(document="FV/3/2026", amount=D("60000.00"))

        assert self._twice() == []

    def test_a_correction_is_not(self) -> None:
        """Lowering its invoice, under a number of its own or its invoice's."""
        self._entry()
        self._entry(document="KOR/3/2026", amount=D("-70000.00"))
        self._entry(amount=D("-70000.00"))

        assert self._twice() == []

    def test_an_invoice_corrected_under_its_own_number_is_still_noticed(self) -> None:
        self._entry(document="FV 3/2026")
        self._entry(ksef_number=KSEF_NUMBER)
        self._entry(amount=D("-7000.00"))

        assert self._twice() == [("FV 3/2026", ("FV/3/2026",))]

    def test_an_entry_with_its_ksef_number_is_not(self) -> None:
        self._entry(document="FV 3/2026", ksef_number=KSEF_NUMBER)
        self._entry(ksef_number=OTHER_KSEF_NUMBER)

        assert self._twice() == []

    def test_entries_of_different_buyers_are_not(self) -> None:
        """By tax number, or by country where a buyer has none. A total of two buyers names none."""
        invoice = self._entry(document="3/2026", buyer_country="DE", buyer_tax_id="123456789")
        other = self._entry(document="FV/3/2026", buyer_country="DE", buyer_tax_id="987654321")
        assert self._twice() == []

        RegisterEntry.objects.filter(pk=invoice.pk).update(buyer_country="US", buyer_tax_id="")
        assert self._twice() == []

        RegisterEntry.objects.filter(pk=invoice.pk).update(document="Acme", amount=D("140000.00"))
        self._entry(document="FV/4/2026", buyer_country="DE", buyer_tax_id="987654321")
        assert self._twice() == []

        RegisterEntry.objects.filter(pk=invoice.pk).update(buyer_country="")
        assert self._twice() == [("Acme", (other.document, "FV/4/2026"))]

    def test_a_tax_number_typed_with_no_country_is_the_same_buyer(self) -> None:
        self._entry(document="FV 3/2026", buyer_tax_id="PL 526-000-12-46")
        self._entry(ksef_number=KSEF_NUMBER, buyer_country="PL", buyer_tax_id="5260001246")

        assert self._twice() == [("FV 3/2026", ("FV/3/2026",))]

    def test_a_tax_number_ending_as_another_is_another_buyers(self) -> None:
        self._entry(document="FV 3/2026", buyer_tax_id="9123456789")
        self._entry(ksef_number=KSEF_NUMBER, buyer_tax_id="123456789")

        assert self._twice() == []

    def test_an_invoice_issued_here_to_a_buyer_without_a_tax_number_is_noticed(self) -> None:
        issued = self._issued(5)
        Invoice.objects.filter(pk=issued.pk).update(buyer_country="US", buyer_tax_id="", buyer_is_business=True)
        document = issued.number.replace("-", "/")
        typed = self._entry(
            document=document, revenue_date=issued.revenue_date, amount=issued.revenue_pln, buyer_country="US"
        )
        assert self._twice() == [(document, (issued.number,))]

        RegisterEntry.objects.filter(pk=typed.pk).update(buyer_country="CA")
        assert self._twice() == []

    # An entry of March typed in, for a month of more than are worth storing. A year may hold 5,000
    # (`entries.MOST_ENTRIES`).
    ROW = ewidencja.Entry(
        position=1,
        entered_on=month(3),
        revenue_date=month(3),
        document="",
        amount=D("49.00"),
        rate=D(12),
        kind=ewidencja.EntryKind.EARLIER,
        entry_id=uuid.uuid4(),
    )

    def test_a_number_written_in_thousands_of_ways_is_compared_with_a_few(self) -> None:
        marks = itertools.islice(itertools.product("-/. ", repeat=7), 5000)
        rows = [
            dataclasses.replace(self.ROW, document=f"FV{''.join(each)}3/2026", counterparty_tax_id=str(number))
            for number, each in enumerate(marks)
        ]

        with mock.patch.object(ewidencja, "_close", wraps=ewidencja._close) as close:
            assert ewidencja.counted_twice(rows) == ()

        assert close.call_count <= len(rows) * ewidencja.MOST_ALIKE

        (found,) = ewidencja.counted_twice([dataclasses.replace(row, counterparty_tax_id="") for row in rows])
        assert len(found.others) < ewidencja.MOST_ALIKE

    def test_a_month_of_thousands_is_looked_through(self) -> None:
        """All of one price."""
        row = self.ROW
        rows = [dataclasses.replace(row, document=f"A{number}/2026") for number in range(100, 5100)]
        total = dataclasses.replace(row, document=f"March {YEAR}", amount=D("245000.00"))

        (found,) = ewidencja.counted_twice([*rows, total])

        ((documents, amount),) = found.others
        assert (found.entry.document, len(documents), amount) == (f"March {YEAR}", 5000, D("245000.00"))

    def test_an_invoice_at_two_rates_is_not(self) -> None:
        self._entry(rate=D("8.5"))
        self._entry()

        assert self._twice() == []

    def test_other_months_and_fx_differences_are_not(self) -> None:
        self._entry()
        self._entry(document=f"April {YEAR}", revenue_date=datetime.date(YEAR, 4, 30))
        self._entry(document="FV/9/2025", kind=RegisterEntry.Kind.DIFFERENCE)

        assert self._twice() == []


class DeclaredTests(RevenueTestCase):
    """The przychód the DRAs declared beside the entries. A DRA states it from 1 January to the
    end of its month, less the social contributions paid, which are not known here for certain."""

    def _declared(self, **declared: str) -> None:
        for name, revenue in declared.items():
            ContributionDeclaration.objects.update_or_create(
                seller=self.seller, month=month(int(name[1:])), defaults={"health": D("830.58"), "revenue": D(revenue)}
            )

    def _gaps(self) -> list[tuple[int, str]]:
        return [(each.month.month, each.gap) for each in joining.earlier_revenue(self.seller) if each.gap]

    def test_it_stands_beside_the_years_przychod_so_far(self) -> None:
        self._entry(document="FV/1/2026", revenue_date=month(1), amount=D("20000.00"))
        self._entry()
        self._declared(m1="18211.71", m3="84634.13")

        response = self._check()

        months = response.context["months"]
        assert [(each.so_far, each.declared) for each in months[:4]] == [
            (D("20000.00"), D("18211.71")),
            (D("20000.00"), None),
            (D("90000.00"), D("84634.13")),
            (D("90000.00"), None),
        ]
        assert self._gaps() == []
        self.assertContains(response, "In your DRA")
        self.assertContains(response, "84\u2009634.13")
        self.assertNotContains(response, ">Gap<")

    def test_a_month_with_no_dra_known_says_nothing(self) -> None:
        self._entry()

        self.assertNotContains(self._check(), "In your DRA")

    def test_a_declared_figure_with_no_contributions_taken_off_agrees(self) -> None:
        self._entry()
        self._declared(m3="70000.00")

        assert self._gaps() == []

    def test_a_month_counted_twice_is_marked_from_there_on(self) -> None:
        self._entry(document="March 2026")
        self._entry()
        self._declared(m1="0.00", m3="66423.42", m4="64635.13")

        response = self._check()

        assert self._gaps() == [(3, "more"), (4, "more")]
        self.assertContains(
            response,
            f"From January to March {YEAR}, your entries come to more than your DRA declared. "
            "Check that nothing is entered twice.",
        )
        self.assertContains(response, ">Gap<", count=2)

    def test_a_business_beside_a_job_declares_its_przychod_whole(self) -> None:
        """It pays no social contributions to take off, only the składka zdrowotna."""
        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = month(1)
        self.seller.save()
        self._entry()
        self._declared(m3="70000.00")
        assert self._gaps() == []

        self._entry(document="March 2026")
        assert self._gaps() == [(3, "more")]

    def test_a_missing_invoice_is_marked(self) -> None:
        """The table shows though the register holds nothing."""
        self._declared(m1="18211.71")

        response = self._check()

        assert self._gaps() == [(1, "less")]
        self.assertContains(
            response,
            f"For January {YEAR}, your entries come to less than your DRA declared. Check that nothing is missing.",
        )
        self.assertContains(response, "18\u2009211.71")

    def test_contributions_recorded_above_the_usual_explain_a_lower_figure(self) -> None:
        """A base higher than the full one, which a payer may declare."""
        self._entry()
        self._declared(m3="55000.00")
        assert self._gaps() == [(3, "more")]

        for number in (1, 2, 3):
            ContributionPayment.objects.create(
                seller=self.seller, paid_on=datetime.date(YEAR, number, 20), covers=None, social=D("5000.00")
            )

        assert self._gaps() == []

    def test_a_smaller_invoice_missing_from_a_large_year_is_marked(self) -> None:
        self._entry(amount=D("500000.00"))
        self._declared(m3="504000.00")

        assert self._gaps() == [(3, "less")]

    def test_a_business_started_mid_year_takes_off_its_own_months_alone(self) -> None:
        """In May, one month's składki and the next one's, not five months'."""
        self.seller.business_started_on = month(5)
        self.seller.save()
        self._entry(document="FV/5/2026", revenue_date=month(5), amount=D("20000.00"))
        self._declared(m5="16500.00")
        assert self._gaps() == []

        self._declared(m5="12000.00")
        assert self._gaps() == [(5, "more")]

    def test_a_declared_nothing_beside_no_entries_is_shown(self) -> None:
        self._declared(m1="0.00")

        response = self._check()

        assert self._gaps() == []
        self.assertContains(response, "In your DRA")

    def test_a_year_without_its_wages_marks_only_a_missing_invoice(self) -> None:
        """What the contributions come to isn't known, but they only lower what a DRA declares."""
        SocialContributionYear.objects.filter(year=YEAR).delete()
        self._entry()
        self._declared(m3="1.00")
        assert self._gaps() == []

        self._declared(m3="90000.00")
        assert self._gaps() == [(3, "less")]

    def _import(self, revenue: str, number: str = "01") -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, revenue=revenue, number=number)))

    def test_a_dra_imported_after_the_check_opens_the_step_again(self) -> None:
        """Only where it declared another przychód. Passed again, it stays done: the same file
        imported again shows nothing new, and a correction that agrees leaves nothing to check."""
        self._entry()
        joining.check_revenue(self.seller, joining.revenue_revision(self.seller))
        self._import("66423.42")
        assert self._done()

        self._import("20000.00")
        assert not self._done()

        self.client.post(self._url(), {"revision": self._check().context["revision"]})
        assert self._done()

        self._import("20000.00")
        assert self._done()

        self._import("66423.42", number="02")
        assert self._gaps() == []
        assert self._done()

    def test_continue_from_a_check_drawn_before_a_dra_was_imported_is_refused(self) -> None:
        """The page showed nothing of what the DRA declared: the check is drawn again with it."""
        self._entry()
        drawn = self._check().context["revision"]
        self._import("20000.00")

        response = self.client.post(self._url(), {"revision": drawn})

        self.assertContains(response, views.ENTRIES_CHANGED)
        self.assertContains(response, ">Gap<")
        assert not self._done()

    def test_a_dra_imported_under_another_first_month_opens_the_step_again(self) -> None:
        """The check passed for July is set aside while the first month is May, and comes back with
        July: the DRA imported meanwhile declared a przychód it did not show."""
        self._entry()
        self.client.post(self._url(), {"revision": self._check().context["revision"]})
        self._move_first_month(5)
        self._import("20000.00")

        self._move_first_month(7)

        assert not self._done()

    def _move_first_month(self, number: int) -> None:
        seller = Seller.objects.get(pk=self.seller.pk)
        given_for = (seller.business_started_on, seller.taxes_from)
        seller.first_month = month(number)
        joining.set_aside(seller, given_for)
        seller.save()

    def _done(self) -> bool:
        seller = Seller.objects.get(pk=self.seller.pk)
        return next(step for step in joining.progress(seller).steps if step.url_name == "joining_revenue").done
