"""Joining mid-year's Ryczałt paid: the ryczałt paid for the months handled elsewhere, stored as one
total that the first month's year adds to the ryczałt paid its PIT-28 states.

The taxpayer of the earlier payments' tests: in business since January of the year before the year
under test, billing at 12%, joining in July of the year under test. An invoice for a month comes to
40 000 zł of przychód, 4 800 zł of ryczałt with nothing deducted.
"""

from __future__ import annotations

import contextlib
import datetime
import decimal
import json
import zipfile
from typing import TYPE_CHECKING
from unittest import mock

from django.contrib.auth.models import User
from django.db import transaction
from django.urls import reverse

from wad import export, joining, obligations, tax_payments, views
from wad.models import RegisterEntry, Seller, TaxPayment
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR, month
from wad.tests.test_earlier_payments import EarlierTestCase

if TYPE_CHECKING:
    from collections.abc import Generator

D = decimal.Decimal

# A month's ryczałt, worked out, for one invoice and nothing deducted.
MONTHLY = D("4800.00")

NOT_NEEDED = f"Not needed: {YEAR} has two ryczałt rates. File your PIT-28 in e-Urząd Skarbowy."


class RyczaltTestCase(EarlierTestCase):
    def setUp(self) -> None:
        super().setUp()

        self._issued(3)
        self._issued(5)

    def _url(self, name: str = "joining_ryczalt") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _step(self, answer: str = ""):  # noqa: ANN202
        return self.client.get(self._url() + (f"?paid={answer}" if answer else ""))

    def _save(self, **fields: str):  # noqa: ANN202
        """Continue on a page drawn now: with the digest of what it shows."""
        return self.client.post(self._url(), {"revision": self._revision(), **fields})

    def _revision(self) -> str:
        return self._step().context["revision"]

    def _hub(self):  # noqa: ANN202
        return self.client.get(self._url("joining"))

    def _stored(self) -> decimal.Decimal | None:
        self.seller.refresh_from_db()

        return self.seller.earlier_ryczalt_paid

    def _status(self) -> joining.Status | None:
        self.seller.refresh_from_db()

        return next(step for step in joining.progress(self.seller).steps if step.url_name == "joining_ryczalt").status

    def _paid_on_page(self, number: int, amount: str) -> None:
        """A ryczałt payment recorded on the month's page, as one could be before this step."""
        TaxPayment.objects.create(seller=self.seller, covers=month(number), paid_on=month(number + 1), amount=D(amount))

    def _second_rate(self) -> None:
        """February's przychód at 8.5%, beside the contract's 12%: the year holds two rates."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(2),
            revenue_date=datetime.date(YEAR, 2, 28),
            document="FV/2",
            amount=D("1000.00"),
            rate=D("8.5"),
        )


class WhoTests(RyczaltTestCase):
    def test_it_is_the_step_after_check_dras_and_is_counted(self) -> None:
        response = self._hub()

        self.assertContains(
            response, f'<a href="{self._url()}" class="link text-sm font-semibold text-ink">Ryczałt paid</a>'
        )
        self.assertContains(response, "0 of 5 steps done")
        progress = joining.progress(self.seller)
        assert [step.url_name for step in progress.steps][-3:-1] == ["joining_dras", "joining_ryczalt"]
        assert progress.after("joining_dras") == "joining_ryczalt"
        assert progress.before("joining_ryczalt") == "joining_dras"
        assert self._status() is joining.Status.NOT_STARTED

    def test_it_is_left_out_for_a_first_month_in_january(self) -> None:
        """No month of the year was handled elsewhere: nothing was paid elsewhere for it. A save
        sent from a page drawn before goes back to the hub."""
        revision = self._revision()
        self.seller.first_month = month(1)
        self.seller.save()

        response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, self._url("joining"), fetch_redirect_response=False)
        hub = self._hub()
        self.assertContains(hub, views.STEP_GONE)
        self.assertNotContains(hub, "Ryczałt paid")
        assert self._step().status_code == 404
        assert self._stored() is None

    def test_a_save_once_the_wizard_is_gone_goes_to_the_dashboard(self) -> None:
        """The first month moved to the month the business started: nothing handled elsewhere."""
        revision = self._revision()
        self.seller.first_month = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()

        response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert self._stored() is None

    def test_another_users_seller_finds_it_not(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._step().status_code == 404


class TwoRatesTests(RyczaltTestCase):
    """A year at two rates states no monthly ryczałt and no PIT-28, which alone reads the total."""

    def setUp(self) -> None:
        super().setUp()

        self._second_rate()

    def test_the_hub_greys_it_with_why_and_does_not_count_it(self) -> None:
        response = self._hub()

        self.assertContains(
            response,
            '<div class="text-sm font-semibold text-subtle"><span role="link" aria-disabled="true">Ryczałt paid</span>'
            f'<span class="reason font-normal">{NOT_NEEDED}</span></div>',
        )
        self.assertNotContains(response, f'href="{self._url()}"')
        # Earlier revenue is in progress, the entry at the other rate dated in the months handled
        # elsewhere not checked yet.
        self.assertContains(response, "0 of 4 steps done")
        step = next(step for step in joining.progress(self.seller).steps if step.url_name == "joining_ryczalt")
        assert step.skipped
        assert not step.optional
        assert step.status is None

    def test_its_page_is_not_found_and_the_list_of_steps_greys_it(self) -> None:
        response = self.client.get(self._url("joining_dras"))

        assert self._step().status_code == 404
        self.assertContains(
            response,
            '<div class="text-sm leading-7 text-subtle" role="link" aria-disabled="true">Ryczałt paid'
            f'<span class="reason leading-normal">Not needed: two ryczałt rates in {YEAR}.</span></div>',
        )
        self.assertNotContains(response, f'href="{self._url()}"')

    def test_check_dras_continues_past_it_to_the_done_page(self) -> None:
        response = self.client.post(self._url("joining_dras"))

        self.assertRedirects(response, self._url("joining_done"), fetch_redirect_response=False)

    def test_a_save_from_a_page_drawn_before_is_refused(self) -> None:
        """The second rate entered after the page was drawn."""
        RegisterEntry.objects.filter(rate=D("8.5")).delete()
        revision = self._revision()
        self._second_rate()

        response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, self._url("joining"), fetch_redirect_response=False)
        self.assertContains(self._hub(), f"Not saved: {YEAR} now has two ryczałt rates.")
        assert self._stored() is None

    def test_a_second_rate_entered_while_saving_still_opens_the_next_step(self) -> None:
        """Entered once the total is saved, before the next step is worked out: the step's
        navigation reads the months the save read, so Continue opens Check e-Urząd Skarbowy."""
        RegisterEntry.objects.filter(rate=D("8.5")).delete()
        atomic = transaction.atomic

        @contextlib.contextmanager
        def second_rate_after() -> Generator[None]:
            with atomic():
                yield
            self._second_rate()

        revision = self._revision()
        with mock.patch.object(views.transaction, "atomic", second_rate_after):
            response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, self._url("joining_tax_office"), fetch_redirect_response=False)
        assert self._stored() == 2 * MONTHLY

    def test_a_months_page_records_its_ryczalt_as_paid(self) -> None:
        """With the step not needed, the month's page takes the ryczałt at the amount paid, as it
        does for a month handled elsewhere of a seller the wizard isn't for."""
        response = self._month_page(3)

        self.assertContains(response, "Before your first month in Work Another Day.")
        self.assertNotContains(response, f'href="{self._url()}"')
        self.assertContains(response, 'id="ryczalt_amount"')

        self._pay(3, obligations.Kind.RYCZALT, "4750.00", datetime.date(YEAR, 4, 20))

        assert TaxPayment.objects.get(seller=self.seller).amount == D("4750.00")
        assert self._schedule().paid == D("4750.00")

    def test_recording_one_clears_a_total_stored_before_the_second_rate(self) -> None:
        """The total counted March as unpaid on its page, so the step asks again once it is
        offered."""
        self.seller.earlier_ryczalt_paid = 2 * MONTHLY
        self.seller.save()

        self._pay(3, obligations.Kind.RYCZALT, "4750.00", datetime.date(YEAR, 4, 20))

        assert self._stored() is None


class PageTests(RyczaltTestCase):
    def test_it_lists_each_month_with_its_ryczalt_and_the_month_it_was_due_in(self) -> None:
        response = self._step()

        self.assertContains(response, f"<p>Check the ryczałt you paid for January to June {YEAR}.</p>")
        self.assertContains(response, "<p>Compare the amounts and months with your bank statement.</p>")
        held = response.context["held"]
        assert [each.month for each in held.months] == [1, 2, 3, 4, 5, 6]
        self.assertContains(
            response,
            f'<td class="py-2.5 pr-4">March</td>\n'
            f'                <td class="py-2.5 px-4 text-right money">{money(MONTHLY)}</td>\n'
            f'                <td class="py-2.5 pl-4">April {YEAR}</td>',
        )
        assert held.total == 2 * MONTHLY
        self.assertContains(response, f'<td class="py-2.5 px-4 text-right money">{money(2 * MONTHLY)}</td>', count=1)
        self.assertContains(response, "Did you pay all of these in full, in the month shown?")
        # Nothing chosen before anything is stored, and no total to type.
        self.assertContains(response, f'<a href="{self._url()}?paid=yes" aria-current="false">Yes</a>')
        self.assertContains(response, f'<a href="{self._url()}?paid=no" aria-current="false">No</a>')
        self.assertNotContains(response, 'id="total_paid"')

    def test_a_month_with_a_payment_on_its_page_is_shown_as_recorded_and_left_out_of_the_total(self) -> None:
        self._paid_on_page(3, "4750.00")

        response = self._step()

        self.assertContains(response, f'Paid <span class="money">{money(D("4750.00"))}</span> on 1 Apr')
        assert response.context["held"].total == MONTHLY
        self.assertContains(response, "Months whose payment is recorded on their page are left out of the total.")

    def test_no_opens_the_total_paid_filled_in_with_the_total_worked_out(self) -> None:
        response = self._step("no")

        self.assertContains(response, f'<a href="{self._url()}?paid=no" aria-current="true">No</a>')
        self.assertContains(response, '<input type="hidden" name="paid" value="no">')
        self.assertContains(response, '<label for="total_paid" class="form-label">Total paid</label>')
        self.assertContains(response, f'value="{2 * MONTHLY}"')

    def test_a_stored_total_is_shown_as_yes_where_it_is_the_one_worked_out(self) -> None:
        self._save(paid="yes")

        response = self._step()

        self.assertContains(response, f'<a href="{self._url()}?paid=yes" aria-current="true">Yes</a>')
        self.assertNotContains(response, 'id="total_paid"')

    def test_another_stored_total_is_shown_as_no_with_it(self) -> None:
        self._save(paid="no", total_paid="9000.00")

        response = self._step()

        self.assertContains(response, f'<a href="{self._url()}?paid=no" aria-current="true">No</a>')
        self.assertContains(response, 'value="9000.00"')

    def test_with_every_months_payment_recorded_there_is_nothing_to_ask(self) -> None:
        for number in range(1, 7):
            self._paid_on_page(number, "100.00")

        response = self._step()

        self.assertNotContains(response, "Did you pay all of these")
        self._save()
        assert self._stored() == D("0.00")
        assert self._status() is joining.Status.DONE


class SaveTests(RyczaltTestCase):
    def test_yes_stores_the_total_worked_out_and_the_step_is_done(self) -> None:
        """Continue opens the next step, Check e-Urząd Skarbowy."""
        response = self._save(paid="yes")

        self.assertRedirects(response, self._url("joining_tax_office"), fetch_redirect_response=False)
        assert self._stored() == 2 * MONTHLY
        assert self._status() is joining.Status.DONE
        self.assertContains(self._hub(), "1 of 5 steps done")
        self.assertContains(
            self.client.get(self._url("joining_dras")), 'Ryczałt paid<span class="sr-only">, done</span>'
        )

    def test_yes_leaves_out_a_month_recorded_on_its_page_so_nothing_is_counted_twice(self) -> None:
        self._paid_on_page(3, "4750.00")

        self._save(paid="yes")

        assert self._stored() == MONTHLY
        assert self._schedule().paid == MONTHLY + D("4750.00")

    def test_no_stores_the_total_typed(self) -> None:
        for typed, stored in (("9 000,50", D("9000.50")), ("0", D("0.00"))):
            with self.subTest(typed=typed):
                self._save(paid="no", total_paid=typed)

                assert self._stored() == stored
                assert self._status() is joining.Status.DONE

    def test_no_with_a_total_that_is_not_one_is_refused(self) -> None:
        for typed in ("", "-1", "12.345", "x", "1e3"):
            with self.subTest(typed=typed):
                response = self._save(paid="no", total_paid=typed)

                assert response.status_code == 200
                assert response.context["errors"] == {"total_paid": "Enter the total paid, such as 1234.56."}
                self.assertContains(response, f'<a href="{self._url()}?paid=no" aria-current="true">No</a>')
                self.assertContains(response, f'value="{typed}"')
                assert self._stored() is None

    def test_a_total_worked_out_beyond_what_is_stored_is_refused(self) -> None:
        """100 000 000 000 zł of przychód in March: 12 000 004 800 zł of ryczałt, more than a
        payment holds."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(3),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D("100000000000.00"),
            rate=D(12),
        )

        response = self._save(paid="yes")

        assert response.context["errors"] == {"paid": "Not saved: the total can be at most 9 999 999 999."}
        assert self._stored() is None

    def test_a_typed_total_beyond_what_is_stored_says_the_limit(self) -> None:
        response = self._save(paid="no", total_paid="10000000000")

        assert response.context["errors"] == {"total_paid": "Not saved: the total can be at most 9 999 999 999."}
        assert self._stored() is None

    def test_no_answer_is_refused(self) -> None:
        response = self._save()

        assert response.context["errors"] == {"paid": "Choose Yes or No."}
        self.assertContains(response, 'id="paid-error"')
        assert self._stored() is None

    def test_a_save_from_a_page_drawn_before_the_ryczalt_changed_is_refused(self) -> None:
        """An invoice issued for April meanwhile: the total the page showed is not the year's."""
        revision = self._revision()
        self._issued(4)

        response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        assert response.status_code == 200
        self.assertContains(response, "Not saved: the ryczałt changed since you opened this page. Check it again.")
        assert response.context["held"].total == 3 * MONTHLY
        assert self._stored() is None

    def test_one_that_changes_nothing_goes_through(self) -> None:
        """Continue pressed again, the first press having stored the total."""
        revision = self._revision()
        self._save(paid="yes")

        response = self.client.post(self._url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, self._url("joining_tax_office"), fetch_redirect_response=False)
        assert self._stored() == 2 * MONTHLY

    def test_a_new_first_month_sets_it_aside_and_the_first_month_back_brings_it_back(self) -> None:
        """The total was saved for the months before July."""
        self._save(paid="yes")

        self.client.post(self._url("joining_first_month"), {"first_month": f"{YEAR}-08"})

        assert self._stored() is None
        assert self._status() is joining.Status.NOT_STARTED

        self.client.post(self._url("joining_first_month"), {"first_month": f"{YEAR}-07"})

        assert self._stored() == 2 * MONTHLY
        assert self._status() is joining.Status.DONE


class ChangedTests(RyczaltTestCase):
    """The total was saved for the months' ryczałt as it was then: once it changes, the
    step is in progress, saying so, until Continue saves it again."""

    def _earlier_entry(self) -> RegisterEntry:
        """An entry brought over for April: 10 000 zł of przychód, 1 200 zł of ryczałt."""
        return RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(4),
            revenue_date=datetime.date(YEAR, 4, 30),
            document="FV/2025/04/1",
            amount=D("10000.00"),
            rate=D(12),
        )

    def test_deleting_an_earlier_entry_puts_it_in_progress_with_a_warning(self) -> None:
        """The hub, the step's page and the dashboard say so; the total stored stays as saved."""
        entry = self._earlier_entry()
        self._save(paid="yes")
        assert self._status() is joining.Status.DONE

        self.client.post(reverse("register_entry_delete", kwargs={"pk": entry.pk}))

        assert self._status() is joining.Status.IN_PROGRESS
        assert self._stored() == 2 * MONTHLY + D("1200.00")
        warning = "The ryczałt for your earlier months changed. Check the total paid."
        hub = self._hub()
        self.assertContains(hub, f'<p class="mt-3 notice">{warning}</p>')
        self.assertContains(hub, '<span class="chip chip-draft">In progress</span>')
        self.assertContains(self._step(), f'<p class="notice">{warning}</p>')
        self.assertContains(self.client.get(reverse("index")), self._url("joining"))
        found = joining.unfinished(self.seller)
        assert found is not None
        assert "Ryczałt paid" in [step.name for step in found.left]

    def test_continue_saves_it_again_for_the_months_as_they_stand(self) -> None:
        """The total answered again, here the one stored, which the page now shows as No."""
        entry = self._earlier_entry()
        self._save(paid="yes")
        self.client.post(reverse("register_entry_delete", kwargs={"pk": entry.pk}))

        response = self._save(paid="no", total_paid=str(2 * MONTHLY + D("1200.00")))

        self.assertRedirects(response, self._url("joining_tax_office"), fetch_redirect_response=False)
        assert self._status() is joining.Status.DONE
        self.assertNotContains(self._hub(), "Check the total paid.")

    def test_a_save_of_the_same_total_from_a_page_drawn_before_the_change_is_refused(self) -> None:
        """The page showed other months' figures, so it can't save the total for these."""
        self._save(paid="yes")
        revision = self._revision()
        self._earlier_entry()

        response = self.client.post(self._url(), {"revision": revision, "paid": "no", "total_paid": str(2 * MONTHLY)})

        self.assertContains(response, views.RYCZALT_CHANGED)
        assert self._status() is joining.Status.IN_PROGRESS


class FirstMonthMovedTests(RyczaltTestCase):
    """The first month moved earlier and back: the total comes back with it, unless a month it
    stands for changed meanwhile."""

    def _move(self, number: int) -> None:
        self.client.post(self._url("joining_first_month"), {"first_month": f"{month(number):%Y-%m}"})

    def test_the_total_comes_back_with_the_first_month(self) -> None:
        self._save(paid="yes")

        self._move(4)
        assert self._stored() is None
        self._move(7)

        assert self._stored() == 2 * MONTHLY
        assert self._status() is joining.Status.DONE

    def test_a_payment_recorded_meanwhile_drops_the_total(self) -> None:
        """May's payment, recorded on its page while it was kept here, is in the total too: the step
        asks for the total again, of March alone."""
        self._save(paid="yes")

        self._move(4)
        self._paid_on_page(5, str(MONTHLY))
        self._move(7)

        assert self._stored() is None
        assert self._status() is joining.Status.NOT_STARTED
        assert self._schedule().paid == MONTHLY
        assert self._step().context["held"].total == MONTHLY


class MonthPageTests(RyczaltTestCase):
    def test_taking_off_a_ryczalt_payment_recorded_before_asks_the_step_again(self) -> None:
        """March was left out of the total while it held a payment: with the payment gone, the
        total stands for nothing of March, so it is cleared and the step is not done."""
        self._paid_on_page(3, "4750.00")
        self._save(paid="yes")

        self._remove(3, obligations.Kind.RYCZALT)

        assert not TaxPayment.objects.exists()
        assert self._stored() is None
        assert self._status() is joining.Status.NOT_STARTED
        assert self._schedule().paid == 0
        assert self._step().context["held"].total == 2 * MONTHLY

    def test_taking_off_a_payment_of_a_month_kept_here_leaves_the_total(self) -> None:
        self._issued(8)
        self._record(8, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 9, 20))
        self._save(paid="yes")

        self._remove(8, obligations.Kind.RYCZALT)

        assert self._stored() == 2 * MONTHLY

    def test_a_payment_of_the_year_before_leaves_the_total(self) -> None:
        """The year before the first month's year lists no months, so it has no month page to take
        a payment off: the total stands."""
        before = datetime.date(YEAR - 1, 3, 1)
        TaxPayment.objects.create(seller=self.seller, covers=before, paid_on=before, amount=D("100.00"))
        self._save(paid="yes")

        response = self._remove(3, obligations.Kind.RYCZALT, year=YEAR - 1)

        assert response.status_code == 404
        assert TaxPayment.objects.filter(covers=before).exists()
        assert self._stored() == 2 * MONTHLY

    def test_a_first_month_moved_before_a_payment_is_recorded_is_the_one_read(self) -> None:
        """Moved to August by a save that took the write lock first: July is handled elsewhere
        then, so its ryczałt is refused rather than recorded beside a total that may cover it."""
        self._issued(7)
        atomic = transaction.atomic

        @contextlib.contextmanager
        def moved_first() -> Generator[None]:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=month(8))
            with atomic():
                yield

        with mock.patch.object(views.transaction, "atomic", moved_first):
            response = self._record(7, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 8, 20))

        assert refused(response, to=self._month_url(7)) == tax_payments.RYCZALT_ELSEWHERE
        assert not TaxPayment.objects.exists()


class ScheduleTests(RyczaltTestCase):
    def test_the_total_counts_as_ryczalt_paid_for_the_first_months_year_alone(self) -> None:
        """Beside the payments recorded on month pages, so the balance, the PIT-28's P_236 and
        the MCP's tax year all follow."""
        self._issued(8)
        self._record(8, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 9, 20))
        self.seller.earlier_ryczalt_paid = D("9000.00")
        self.seller.save()

        schedule = self._schedule()

        assert schedule.paid == D("9000.00") + MONTHLY
        assert schedule.annual_tax is not None
        assert schedule.balance == schedule.annual_tax - D("9000.00") - MONTHLY
        assert obligations.schedule(self.seller, YEAR + 1, set()).paid == 0


class ExportTests(RyczaltTestCase):
    def test_the_total_is_exported(self) -> None:
        self._save(paid="yes")

        with zipfile.ZipFile(export.archive(self.user)) as archive:
            records = json.loads(archive.read("records.json"))

        assert records["sellers"][0]["earlier_ryczalt_paid"] == str(2 * MONTHLY)


class SuspendedTests(RyczaltTestCase):
    """The business suspended in the months handled elsewhere: March and May hold przychód."""

    def _months(self) -> list[int]:
        return [each.month for each in self._step().context["held"].rows]

    def test_a_suspended_month_with_no_ryczalt_is_not_listed(self) -> None:
        self._suspend(month(2), month(4))

        assert self._months() == [1, 3, 4, 5, 6]

    def test_a_suspended_month_with_ryczalt_shows_the_month_it_falls_due_in(self) -> None:
        """Resumed on 1 May: March's is due by 20 June."""
        self._suspend(month(2), month(5))

        [march] = [each for each in self._step().context["held"].rows if each.month == 3]

        assert march.tax == MONTHLY
        assert march.due_on.replace(day=1) == month(6)

    def test_ryczalt_still_to_fall_due_is_said_to_be_left_out_of_the_total(self) -> None:
        self._suspend(month(5), month(8))

        with today_is(datetime.date(YEAR, 7, 10)):
            waiting = self._step()
        with today_is(datetime.date(YEAR, 10, 10)):
            due = self._step()

        said = f"If you haven't paid for May {YEAR} yet, answer No and leave it out of the total."
        self.assertContains(waiting, said, html=False)
        self.assertNotContains(due, "answer No and leave")

    def test_it_is_done_without_the_suspended_months(self) -> None:
        self._suspend(month(2), month(4))

        self._save(paid="yes")

        self.seller.refresh_from_db()
        assert self.seller.earlier_ryczalt_paid == 2 * MONTHLY
        steps = {step.url_name: step for step in joining.progress(self.seller).steps}
        assert steps["joining_ryczalt"].done

    def test_a_suspension_of_a_month_without_ryczalt_keeps_the_answer(self) -> None:
        self._save(paid="yes")

        self._suspend(month(1), month(3))

        steps = {step.url_name: step for step in joining.progress(self.seller).steps}
        assert steps["joining_ryczalt"].done

    def test_the_month_page_of_one_with_no_ryczalt_asks_for_no_payment(self) -> None:
        self._suspend(month(2), month(4))

        february, march = (
            self.client.get(reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": number}))
            for number in (2, 3)
        )

        self.assertNotContains(february, self._url())
        self.assertContains(march, self._url())


class SuspendedThroughoutTests(EarlierTestCase):
    """Every month handled elsewhere suspended, with no przychód."""

    def setUp(self) -> None:
        super().setUp()

        self._suspend(month(1), month(7))

    def _url(self, name: str = "joining_ryczalt") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def test_the_step_and_the_tax_offices_are_left_out(self) -> None:
        names = {step.url_name for step in joining.progress(self.seller).steps}

        assert not names & {"joining_ryczalt", "joining_tax_office"}
        for name in ("joining_ryczalt", "joining_tax_office"):
            assert self.client.get(self._url(name)).status_code == 404
            saved = self.client.post(self._url(name), {"paid": "yes", "import": "1"})
            self.assertRedirects(saved, self._url("joining"), fetch_redirect_response=False)

    def test_a_total_stored_before_can_still_be_corrected(self) -> None:
        self.seller.earlier_ryczalt_paid = MONTHLY
        self.seller.save()

        response = self.client.get(self._url())
        assert len(response.context["held"].rows) == 6
        self.client.post(self._url(), {"revision": response.context["revision"], "paid": "yes"})

        self.seller.refresh_from_db()
        assert self.seller.earlier_ryczalt_paid == 0
