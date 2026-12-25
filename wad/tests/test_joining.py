"""The joining mid-year wizard's hub, its First month, its Done page and the ways in to it.

The taxpayer has been in business since January of the year before the year under test, and joins
in July of the year under test, so the months before July were handled elsewhere.
"""

from __future__ import annotations

import datetime
import decimal
from unittest import mock

from django.contrib.auth.models import User
from django.urls import reverse

from wad import joining, notifications, obligations, views
from wad.calendar_utils import today_in_poland
from wad.models import ContributionPayment, EmailReminders, RegisterEntry, Seller, TaxPayment, TaxReturn
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.taxpayer import YEAR, TaxpayerTestCase, month
from wad.tests.test_obligations import enter_bases
from wad.tests.test_parties import SellerFormTestCase

D = decimal.Decimal

JOINED = month(7)
STARTED = datetime.date(YEAR - 1, 1, 1)

# A day in the year after the year under test, which First month's menu runs to.
TODAY = datetime.date(YEAR + 1, 3, 10)


class JoiningTestCase(TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()

        enter_bases(YEAR)
        self.seller.first_month = JOINED
        self.seller.save()

    def _hub(self):  # noqa: ANN202
        return self.client.get(reverse("joining", kwargs={"pk": self.seller.pk}))

    def _step(self):  # noqa: ANN202
        return self.client.get(reverse("joining_first_month", kwargs={"pk": self.seller.pk}))

    def _choose(self, chosen: datetime.date | str):  # noqa: ANN202
        value = chosen if isinstance(chosen, str) else f"{chosen:%Y-%m}"

        return self.client.post(reverse("joining_first_month", kwargs={"pk": self.seller.pk}), {"first_month": value})

    def _pass_check(self) -> None:
        """Continue on Earlier revenue's check, sent with the digest it was drawn with."""
        check = reverse("joining_revenue_check", kwargs={"pk": self.seller.pk})
        self.client.post(check, {"revision": self.client.get(check).context["revision"]})

    def _finish(self) -> None:
        """Every required step done, each through its own page: the first month kept, no earlier
        revenue, December said to be paid in December, Paid to ZUS and Ryczałt paid answered Yes."""
        self._choose(JOINED)
        revenue = reverse("joining_revenue", kwargs={"pk": self.seller.pk})
        self.client.post(revenue, {"from": "none", "months": self.client.get(revenue).context["months"]})
        self.seller.refresh_from_db()
        self.client.post(
            reverse("joining_year_before", kwargs={"pk": self.seller.pk}),
            {"december_none": "1", "revision": joining.paid_for(self.seller, YEAR - 1).revision},
        )
        self.seller.refresh_from_db()
        self.client.post(
            reverse("joining_zus", kwargs={"pk": self.seller.pk}),
            {"paid": "yes", "revision": joining.paid_to(self.seller, YEAR).revision},
        )
        self.seller.refresh_from_db()
        self.client.post(
            reverse("joining_ryczalt", kwargs={"pk": self.seller.pk}),
            {"paid": "yes", "revision": joining.ryczalt_paid(self.seller, YEAR).revision},
        )
        self.seller.refresh_from_db()


class WhoTests(JoiningTestCase):
    def test_a_seller_who_joined_late_reaches_both_pages(self) -> None:
        assert self._hub().status_code == 200
        assert self._step().status_code == 200

    def test_with_taxes_off_neither_is_found(self) -> None:
        self.seller.taxes_enabled = False
        self.seller.save()

        assert self._hub().status_code == 404
        assert self._step().status_code == 404

    def test_a_first_month_that_is_the_start_month_finds_neither(self) -> None:
        self.seller.first_month = STARTED
        self.seller.save()

        assert self._hub().status_code == 404
        assert self._step().status_code == 404

    def test_another_users_seller_finds_neither(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._hub().status_code == 404
        assert self._step().status_code == 404


class HubTests(JoiningTestCase):
    def test_it_lists_first_month_not_started(self) -> None:
        response = self._hub()

        self.assertContains(response, f"Bring over your records from before July {YEAR}.")
        self.assertContains(response, "0 of 5 steps done")
        self.assertContains(
            response,
            f'<a href="{reverse("joining_first_month", kwargs={"pk": self.seller.pk})}"'
            ' class="link text-sm font-semibold text-ink">First month</a>',
        )
        self.assertContains(response, '<span class="chip chip-none">Not started</span>')
        self.assertContains(response, f'href="{reverse("guide_chapter", args=["taxes"])}#joining"')

    def test_it_lists_first_month_done_once_saved(self) -> None:
        self._choose(JOINED)

        response = self._hub()

        self.assertContains(response, "1 of 5 steps done")
        self.assertContains(response, '<span class="chip chip-paid">Done</span>', count=1)

    def test_it_stays_reachable_once_every_step_is_done(self) -> None:
        """Only its entry points go: an answer can still be changed from it."""
        self._finish()

        progress = joining.progress(self.seller)
        assert progress.done == progress.required
        assert self._hub().status_code == 200


class StepPageTests(JoiningTestCase):
    def test_it_shows_the_start_date_and_the_first_month_chosen(self) -> None:
        response = self._step()

        self.assertContains(response, f"1 January {YEAR - 1}")
        self.assertContains(response, f'<option value="{YEAR}-07" selected>July {YEAR}</option>', html=True)

    def test_the_menu_runs_from_the_start_month_to_this_month(self) -> None:
        with today_is(TODAY):
            response = self._step()

        assert response.context["months"][0] == STARTED
        assert response.context["months"][-1] == datetime.date(YEAR + 1, 3, 1)
        assert len(response.context["months"]) == 12 + 12 + 3
        self.assertNotContains(response, f'value="{YEAR + 1}-04"')

    def test_the_info_box_names_last_month(self) -> None:
        with today_is(TODAY):
            response = self._step()

        self.assertContains(
            response, f"If you haven't invoiced February {YEAR + 1} yet, choose February {YEAR + 1}.</p>"
        )

    def test_the_list_of_steps_marks_the_step_in_hand_and_its_state(self) -> None:
        url = reverse("joining_first_month", kwargs={"pk": self.seller.pk})

        response = self._step()

        self.assertContains(response, '<li class="step step-open">')
        self.assertContains(
            response,
            f'<a href="{url}" class="text-sm leading-7 font-semibold text-ink" aria-current="step">'
            'First month<span class="sr-only">, not done</span></a>',
        )

        self._choose(JOINED)

        self.assertContains(self._step(), '<span class="sr-only">, done</span>')
        self.assertContains(self._step(), '<li class="step step-done">')

    def test_back_goes_to_the_hub(self) -> None:
        hub = reverse("joining", kwargs={"pk": self.seller.pk})

        self.assertContains(self._step(), f'<a href="{hub}" class="btn btn-secondary">Back</a>')


class SavingTests(JoiningTestCase):
    def test_saving_moves_the_first_month_and_marks_the_step_done(self) -> None:
        """Continue opens the next step, Earlier revenue."""
        response = self._choose(month(5))

        self.assertRedirects(response, reverse("joining_revenue", kwargs={"pk": self.seller.pk}))
        self.seller.refresh_from_db()
        assert self.seller.first_month == month(5)
        assert self.seller.joining_first_month_confirmed

    def test_saving_the_same_month_marks_the_step_done(self) -> None:
        self._choose(JOINED)

        self.seller.refresh_from_db()
        assert self.seller.first_month == JOINED
        assert self.seller.joining_first_month_confirmed

    def test_a_month_off_the_menu_is_refused(self) -> None:
        """A month after this one, or before the business started, as the seller form refuses it. The
        menu comes back under its prompt, so its first month, which would end the wizard, does not
        read as the choice."""
        for chosen in (f"{YEAR + 2}-01", f"{YEAR - 2}-12", "July"):
            with self.subTest(chosen=chosen):
                response = self._choose(chosen)

                assert response.status_code == 200
                assert response.context["errors"] == {"first_month": "Choose a month from the list."}
                self.assertContains(response, '<option value="" selected>Choose a month</option>', html=True)
                self.assertNotContains(response, f'<option value="{YEAR}-07" selected>July {YEAR}</option>', html=True)
                self.seller.refresh_from_db()
                assert self.seller.first_month == JOINED
                assert not self.seller.joining_first_month_confirmed

    def test_a_month_whose_year_before_has_no_page_is_refused(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=datetime.date(1985, 3, 15))

        assert self._choose("1990-12").context["errors"] == {"first_month": "Choose a month from the list."}
        assert self._choose("1991-01").status_code == 302

    def test_a_first_month_stranding_an_entry_is_refused(self) -> None:
        """March's entry would be dated in the first month's months, where an invoice issued here
        would repeat it, as the seller form refuses it."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(3),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D(1),
            rate=D(12),
        )

        response = self._choose(month(3))

        assert response.status_code == 200
        self.assertContains(
            response, f"1 entry you added is dated March {YEAR} or later. Choose a later month or delete it.", count=2
        )
        self.assertContains(response, f'<option value="{YEAR}-03" selected>March {YEAR}</option>', html=True)
        self.seller.refresh_from_db()
        assert self.seller.first_month == JOINED
        assert not self.seller.joining_first_month_confirmed

    def test_the_start_month_is_refused_while_entries_are_held(self) -> None:
        """No month before the start month was kept elsewhere, so no earlier entry fits it."""
        for day in (datetime.date(YEAR, 3, 31), datetime.date(YEAR, 5, 31)):
            RegisterEntry.objects.create(
                seller=self.seller, entered_on=day, revenue_date=day, document="FV/1", amount=D(1), rate=D(12)
            )

        response = self._choose(STARTED)

        assert response.context["errors"] == {
            "first_month": (
                f"2 entries you added are dated January {YEAR - 1} or later. Choose a later month or delete them."
            )
        }
        self.seller.refresh_from_db()
        assert self.seller.first_month == JOINED

    def test_choosing_the_start_month_leaves_the_wizard(self) -> None:
        """Nothing was handled elsewhere, so the wizard no longer applies and the dashboard says so."""
        response = self._choose(STARTED)

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        self.seller.refresh_from_db()
        assert self.seller.first_month == STARTED
        assert not joining.applies(self.seller)
        self.assertContains(self.client.get(reverse("index")), "No earlier months to bring over.")
        assert self._hub().status_code == 404


class SetAsideTests(SellerFormTestCase):
    """The seller form sets the wizard's answers aside where the start date or the first month
    changes: they were about the months before the first month, which are then other months. Going
    back to the dates they were given for brings them back."""

    def setUp(self) -> None:
        super().setUp()

        self._post(reverse("seller_create"), first_month_month="7")
        self.seller = Seller.objects.get()
        self.seller.joining_first_month_confirmed = True
        self.seller.joining_year_before_saved = True
        self.seller.joining_no_december_payment = True
        self.seller.joining_zus_answer = True
        self.seller.joining_register_kept = "typed"
        self.seller.joining_revenue_checked = "checked"
        self.seller.earlier_ryczalt_paid = D("1234.50")
        self.seller.joining_ryczalt_checked = joining.ryczalt_paid(self.seller, 2020).figures
        self.seller.joining_dras_checked = True
        self.seller.joining_tax_office_checked = "tax office"
        self.seller.vat_carried_in = 1250
        self.seller.save()
        self.given = {answer: getattr(self.seller, answer) for answer in joining.ANSWERS}

    def _edit(self, **overrides: str) -> Seller:
        self._post(reverse("seller_edit", kwargs={"pk": self.seller.pk}), **{"first_month_month": "7", **overrides})
        self.seller.refresh_from_db()

        return self.seller

    def _answers(self) -> dict[str, object]:
        return {answer: getattr(self.seller, answer) for answer in joining.ANSWERS}

    def test_a_new_first_month_sets_them_aside(self) -> None:
        seller = self._edit(first_month_month="8")

        assert self._answers() == joining.ANSWERS
        assert not seller.joining_first_month_confirmed
        assert seller.joining_register_kept == ""

    def test_the_first_month_back_brings_them_back(self) -> None:
        """Moved to the start month, which leaves nothing to bring over, and back: every answer is
        what it was, the total a Decimal again. The start month's answers, none given, aren't kept."""
        started = self.seller.business_started_on
        self._edit(first_month_month=str(started.month), first_month_year=str(started.year))  # ty: ignore[missing-union-attribute]
        assert len(self.seller.joining_set_aside) == 1

        self._edit()

        assert self._answers() == self.given
        assert isinstance(self.seller.earlier_ryczalt_paid, decimal.Decimal)
        assert self.seller.joining_set_aside == []

    def test_nothing_is_set_aside_where_no_answer_was_given(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(**joining.ANSWERS)

        self._edit(first_month_month="8")

        assert self.seller.joining_set_aside == []

    def test_answers_given_for_each_first_month_come_back_with_it(self) -> None:
        """Answers given for August, after July's were set aside, are set aside in turn."""
        self._edit(first_month_month="8")
        Seller.objects.filter(pk=self.seller.pk).update(joining_register_kept="ksef")

        self._edit()
        assert self._answers() == self.given

        self._edit(first_month_month="8")
        assert self._answers() == {**joining.ANSWERS, "joining_register_kept": "ksef"}

    def test_a_new_start_date_sets_them_aside(self) -> None:
        seller = self._edit(business_started_on="2020-02-01")

        assert not seller.joining_first_month_confirmed
        assert not seller.joining_year_before_saved
        assert not seller.joining_no_december_payment
        assert seller.joining_zus_answer is None
        assert seller.joining_register_kept == ""
        assert seller.joining_revenue_checked == ""

    def test_another_change_keeps_them(self) -> None:
        seller = self._edit(name="Renamed Software")

        assert seller.name == "Renamed Software"
        assert seller.joining_first_month_confirmed
        assert seller.joining_year_before_saved
        assert seller.joining_no_december_payment
        assert seller.joining_zus_answer is True
        assert seller.joining_register_kept == "typed"
        assert seller.joining_revenue_checked == "checked"

    def test_an_answer_written_while_the_form_is_saved_stands(self) -> None:
        """The form's seller was read with the answers set; Paid to ZUS's answer changed before its
        save took the lock, and the form, which holds no answer, leaves the new one."""
        ready = views._ready_to_save

        def answering(*args: object) -> object:
            Seller.objects.filter(pk=self.seller.pk).update(joining_zus_answer=False)
            return ready(*args)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(views, "_ready_to_save", side_effect=answering):
            seller = self._edit(name="Renamed Software")

        assert seller.name == "Renamed Software"
        assert seller.joining_first_month_confirmed
        assert seller.joining_zus_answer is False

    def test_dates_differing_from_those_stored_meanwhile_set_them_aside(self) -> None:
        """First month moved the first month to August before the form's save took the lock: the
        form's July is then a new first month, and the answers, given for August, are set aside."""
        ready = views._ready_to_save

        def moving(*args: object) -> object:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=self.seller.first_month.replace(month=8))  # ty: ignore[missing-union-attribute]
            return ready(*args)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(views, "_ready_to_save", side_effect=moving):
            seller = self._edit(name="Renamed Software")

        assert seller.first_month.month == 7  # ty: ignore[missing-union-attribute]
        assert not seller.joining_first_month_confirmed
        assert seller.joining_register_kept == ""


class FormLeftOpenTests(SellerFormTestCase):
    """The seller form left open while its start date or first month changes elsewhere, in another
    tab or in Joining mid-year."""

    def setUp(self) -> None:
        super().setUp()

        self._post(reverse("seller_create"), first_month_month="7")
        self.seller = Seller.objects.get()
        self.url = reverse("seller_edit", kwargs={"pk": self.seller.pk})
        self.drawn = {"business_started_on_drawn": "2020-01-01", "first_month_drawn": "2020-07-01"}

    def _move(self, **dates: datetime.date) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(**dates)

    def _stored(self) -> Seller:
        self.seller.refresh_from_db()

        return self.seller

    def test_the_form_carries_the_dates_it_is_drawn_with(self) -> None:
        response = self.client.get(self.url)

        for name, value in self.drawn.items():
            self.assertContains(response, f'<input type="hidden" name="{name}" value="{value}">', html=True)

    def test_a_first_month_changed_since_is_not_undone(self) -> None:
        """The form shows the new month, and saves it once sent again."""
        self._move(first_month=datetime.date(2020, 9, 1))

        response = self._post(self.url, first_month_month="7", name="Renamed", **self.drawn)

        assert response.context["errors"] == {"first_month_month": views.DATE_MOVED}
        self.assertContains(response, '<option value="9" selected>September</option>', html=True)
        self.assertContains(response, '<input type="hidden" name="first_month_drawn" value="2020-09-01">', html=True)
        self.assertContains(response, 'value="Renamed"')
        assert self._stored().first_month == datetime.date(2020, 9, 1)

        self._post(self.url, first_month_month="9", name="Renamed", **{**self.drawn, "first_month_drawn": "2020-09-01"})

        assert (self._stored().name, self.seller.first_month) == ("Renamed", datetime.date(2020, 9, 1))

    def test_a_start_date_changed_since_is_not_undone(self) -> None:
        self._move(business_started_on=datetime.date(2020, 3, 5))

        response = self._post(self.url, first_month_month="7", **self.drawn)

        assert response.context["errors"] == {"business_started_on": views.DATE_MOVED}
        assert response.context["form_data"]["business_started_on"] == "2020-03-05"
        assert self._stored().business_started_on == datetime.date(2020, 3, 5)

    def test_a_start_date_changed_since_is_not_undone_with_taxes_off(self) -> None:
        """The first month, which the form then sends none of, stays as stored."""
        self._move(business_started_on=datetime.date(2020, 3, 5), first_month=datetime.date(2020, 9, 1))
        sent = {"name": "Renamed", "address": "ul. X 1", "country": "PL", "nip": self.seller.nip}
        sent |= {"invoicing_enabled": "1", "business_started_on": "2020-01-01", **self.drawn}

        response = self.client.post(self.url, sent)

        assert response.context["errors"] == {"business_started_on": views.DATE_MOVED}
        assert self._stored().business_started_on == datetime.date(2020, 3, 5)

    def test_a_form_shown_again_with_an_error_still_carries_the_dates_it_was_drawn_with(self) -> None:
        """Its first month is still the one sent, so saving it would undo the change unseen."""
        self._move(first_month=datetime.date(2020, 9, 1))

        response = self._post(self.url, first_month_month="7", name="", **self.drawn)

        self.assertContains(response, '<input type="hidden" name="first_month_drawn" value="2020-07-01">', html=True)

    def test_the_date_changed_in_the_form_is_saved(self) -> None:
        self._post(self.url, first_month_month="8", **self.drawn)

        assert self._stored().first_month == datetime.date(2020, 8, 1)


class ProgressTests(JoiningTestCase):
    def test_after_and_before_name_the_neighbouring_steps(self) -> None:
        """The hub comes before the first step, and the Done page after the last."""
        progress = joining.Progress(
            steps=(
                joining.Step("First month", "first", joining.Status.DONE),
                joining.Step("Earlier revenue", "second", joining.Status.NOT_STARTED),
            )
        )

        assert progress.before("first") == joining.HUB
        assert progress.after("first") == "second"
        assert progress.before("second") == "first"
        assert progress.after("second") == joining.DONE
        assert progress.before(joining.DONE) == "second"
        assert (progress.done, progress.required) == (1, 2)


class DoneTests(JoiningTestCase):
    """The Done page, which the last step's Continue opens."""

    def _url(self, name: str = "joining_done") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _done(self):  # noqa: ANN202
        return self.client.get(self._url())

    def _entry(self, number: int, amount: str, rate: str = "12") -> RegisterEntry:
        return RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(number),
            revenue_date=datetime.date(YEAR, number, 28),
            document=f"FV/{number}",
            amount=D(amount),
            rate=D(rate),
        )

    def test_it_names_the_required_steps_not_done_each_a_link(self) -> None:
        """The optional steps, which have no status, are not named."""
        self._choose(JOINED)

        response = self._done()

        self.assertContains(
            response,
            f'Not done yet: <a href="{self._url("joining_revenue")}" class="link">Earlier revenue</a>, '
            f'<a href="{self._url("joining_year_before")}" class="link">Paid for {YEAR - 1}</a>, '
            f'<a href="{self._url("joining_zus")}" class="link">Paid to ZUS</a> and '
            f'<a href="{self._url("joining_ryczalt")}" class="link">Ryczałt paid</a>.',
        )

    def test_once_the_required_steps_are_done_it_names_none(self) -> None:
        self._finish()

        self.assertNotContains(self._done(), "Not done yet")

    def test_it_says_what_was_brought_over(self) -> None:
        """The entries of the months handled elsewhere and their przychód; the składki paid for
        those months, for the year before's December and for its rozliczenie, but not for a month
        kept here; and the ryczałt paid, Ryczałt paid's total and a payment recorded on a month's
        page alike."""
        self._entry(3, "1000.00")
        self._entry(5, "2500.00")
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 4, 10), covers=month(3), social=D(1000), health=D(400)
        )
        ContributionPayment.objects.create(
            seller=self.seller,
            paid_on=datetime.date(YEAR, 1, 15),
            covers=datetime.date(YEAR - 1, 12, 1),
            social=D(1200),
            health=D(300),
        )
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 5, 15), settles_year=YEAR - 1, health=D(250)
        )
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 9, 10), covers=month(8), social=D(1000), health=D(400)
        )
        TaxPayment.objects.create(
            seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, 10), amount=D(380)
        )
        Seller.objects.filter(pk=self.seller.pk).update(earlier_ryczalt_paid=D(1000))

        response = self._done()

        brought = response.context["brought"]
        assert (brought.entries, brought.revenue) == (2, D("3500.00"))
        assert len(brought.contributions) == 3
        assert brought.contributions_paid == D("3150.00")
        assert brought.ryczalt == D("1380.00")
        page = response.content.decode()
        for figure in ("3500.00", "3150.00", "1380.00"):
            assert money(D(figure)) in page
        assert "3 payments" in page

    def test_it_leaves_out_the_year_befores_december_paid_in_that_december(self) -> None:
        """Recorded on December's month page while that December was kept here, before the first
        month moved on: paid in the year before, which the first month's year doesn't
        deduct, so not brought over, as with Paid for's tick."""
        ContributionPayment.objects.create(
            seller=self.seller,
            paid_on=datetime.date(YEAR - 1, 12, 28),
            covers=datetime.date(YEAR - 1, 12, 1),
            social=D(1200),
            health=D(300),
        )

        brought = self._done().context["brought"]

        assert (brought.contributions, brought.contributions_paid) == ((), D(0))

    def test_it_lists_what_the_filed_return_leaves_to_pay_until_it_is_recorded(self) -> None:
        """A month's ryczałt never paid goes into the return's balance: once the return is filed,
        that balance is the year's due date, and recording it as paid takes it off."""
        self._entry(3, "1000.00")
        TaxReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(YEAR + 1, 2, 15),
            balance=D("120.00"),
        )
        what = f"PIT-28 payment for {YEAR}"

        self.assertContains(self._done(), what)

        TaxPayment.objects.create(
            seller=self.seller, settles_year=YEAR, paid_on=datetime.date(YEAR + 1, 2, 20), amount=D("120.00")
        )

        self.assertNotContains(self._done(), what)

    def test_in_a_year_at_two_rates_it_adds_up_the_months_pages_and_the_total_stored(self) -> None:
        """The ryczałt recorded on a month's page, and Ryczałt paid's total beside it."""
        self._entry(3, "1000.00")
        self._entry(5, "2500.00", rate="8.5")
        TaxPayment.objects.create(
            seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, 20), amount=D(120)
        )
        TaxPayment.objects.create(
            seller=self.seller, covers=month(5), paid_on=datetime.date(YEAR, 6, 22), amount=D("212.50")
        )

        response = self._done()

        assert response.context["brought"].ryczalt == D("332.50")
        self.assertContains(response, '<td class="py-2 w-full text-muted">Ryczałt paid</td>')
        self.assertContains(response, money(D("332.50")))

        Seller.objects.filter(pk=self.seller.pk).update(earlier_ryczalt_paid=D(1000))

        response = self._done()

        assert response.context["brought"].ryczalt == D("1332.50")
        self.assertContains(response, money(D("1332.50")))

    def test_a_first_month_in_january_lists_only_the_year_before(self) -> None:
        """Earlier revenue, Paid to ZUS and Ryczałt paid are left out, so are their parts; the year
        before's December still counts."""
        self.seller.first_month = month(1)
        self.seller.save()
        ContributionPayment.objects.create(
            seller=self.seller,
            paid_on=datetime.date(YEAR, 1, 15),
            covers=datetime.date(YEAR - 1, 12, 1),
            social=D(1200),
            health=D(300),
        )

        brought = self._done().context["brought"]

        assert (brought.entries, brought.revenue, brought.ryczalt) == (None, None, None)
        assert brought.contributions_paid == D("1500.00")

    def test_it_shows_what_the_first_month_s_year_has_due_next(self) -> None:
        """Its earliest month still open, as its Overview shows it, and its dates."""
        response = self._done()

        schedule = response.context["schedule"]
        assert schedule.year == YEAR
        assert schedule.next_due is not None
        self.assertContains(response, 'aria-label="Next due"')
        self.assertContains(
            response, reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": schedule.next_due.month})
        )
        assert response.context["dates"]
        for date in response.context["dates"]:
            self.assertContains(response, date.what)

    def test_back_opens_the_last_step(self) -> None:
        self.assertContains(
            self._done(), f'<a href="{self._url("joining_tax_office")}" class="btn btn-secondary">Back</a>'
        )

    def test_where_the_wizard_does_not_apply_it_is_not_found(self) -> None:
        self.seller.first_month = STARTED
        self.seller.save()

        assert self._done().status_code == 404


class EntryPointTests(JoiningTestCase):
    """The dashboard's card, the welcome page's and the Overview's notice, shown only while the
    required steps aren't done; never the bell or the reminder emails."""

    def _hub_url(self) -> str:
        return reverse("joining", kwargs={"pk": self.seller.pk})

    def _card(self, done: int) -> str:
        return f'Sarniecki Software</p>\n        <p class="text-sm text-muted mt-1">{done} of 5 required steps done'

    def _overview(self, year: int = YEAR):  # noqa: ANN202
        return self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": year}))

    def test_the_dashboard_card_counts_the_required_steps(self) -> None:
        """With a button to the hub."""
        self._choose(JOINED)

        response = self.client.get(reverse("index"))

        self.assertContains(response, self._card(1))
        self.assertContains(
            response, f'<a href="{self._hub_url()}" class="btn btn-primary">Bring over your earlier records</a>'
        )

    def test_the_card_is_gone_once_the_required_steps_are_done(self) -> None:
        self._finish()

        self.assertNotContains(self.client.get(reverse("index")), self._hub_url())

    def test_the_card_comes_back_when_an_earlier_entry_is_deleted(self) -> None:
        """The check was passed with it: with the entry gone, the months hold other entries than
        those checked, and the step is not done again."""
        entry = RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(3),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D(1000),
            rate=D(12),
        )
        self._finish()
        self.assertNotContains(self.client.get(reverse("index")), self._hub_url())

        self.client.post(reverse("register_entry_delete", kwargs={"pk": entry.pk}))

        self.assertContains(self.client.get(reverse("index")), self._card(4))

    def test_the_card_stays_until_the_earlier_entries_are_checked(self) -> None:
        """Every step done, then an entry typed in: Earlier revenue is done again, and
        the card gone, only once Continue on its check is pressed."""
        self._finish()
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=month(3),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D(1000),
            rate=D(12),
        )
        self.assertContains(self.client.get(reverse("index")), self._card(4))

        self._pass_check()

        self.assertNotContains(self.client.get(reverse("index")), self._hub_url())

    def test_a_finished_wizard_builds_one_schedule_for_them(self) -> None:
        """Every dashboard and Overview load asks: Ryczałt paid is done only while its months'
        figures are those its total was saved for, which one schedule of the year gives."""
        self._finish()

        with mock.patch.object(obligations, "schedule", wraps=obligations.schedule) as built:
            assert joining.unfinished(self.seller) is None

        built.assert_called_once()

    def test_the_first_month_moved_and_back_leaves_it_finished(self) -> None:
        """Every answer given for July comes back with July, and the card stays away."""
        self._finish()
        self._choose(month(8))
        self.seller.refresh_from_db()
        assert joining.unfinished(self.seller) is not None

        self._choose(JOINED)

        self.seller.refresh_from_db()
        assert joining.unfinished(self.seller) is None
        self.assertNotContains(self.client.get(reverse("index")), self._hub_url())
        self.assertContains(self._hub(), "5 of 5 steps done")

    def test_with_the_total_stored_a_step_left_is_counted_among_all_of_them(self) -> None:
        """First month undone: the card counts Ryczałt paid, done, among the required steps."""
        self._finish()
        Seller.objects.filter(pk=self.seller.pk).update(joining_first_month_confirmed=False)
        self.seller.refresh_from_db()

        found = joining.unfinished(self.seller)

        assert found is not None
        assert (found.done, found.required) == (4, 5)
        assert [step.name for step in found.left] == ["First month"]

    def test_a_second_rate_in_the_earlier_months_asks_for_the_total_again(self) -> None:
        """The other steps are done, Earlier revenue's check passed again for the entries."""
        self._finish()
        for number, rate in ((2, D(12)), (3, D("8.5"))):
            RegisterEntry.objects.create(
                seller=self.seller,
                entered_on=month(number),
                revenue_date=datetime.date(YEAR, number, 28),
                document=f"FV/{number}",
                amount=D(20000),
                rate=rate,
            )
        self._pass_check()
        self.seller.refresh_from_db()

        unfinished = joining.unfinished(self.seller)

        assert unfinished is not None
        assert [(step.url_name, step.warning) for step in unfinished.left] == [
            ("joining_ryczalt", joining.RYCZALT_MOVED)
        ]

    def test_the_welcome_page_has_the_card_too(self) -> None:
        """A seller set up without a contract lands there."""
        self.contract.delete()

        response = self.client.get(reverse("index"))

        self.assertTemplateUsed(response, "wad/welcome.html")
        self.assertContains(response, self._card(0))

    def test_the_overview_notice_shows_on_the_first_month_s_year_only(self) -> None:
        notice = f'<a href="{self._hub_url()}" class="link">Bring over your earlier records</a>.'

        self.assertContains(self._overview(), notice)
        self.assertNotContains(self._overview(YEAR - 1), notice)
        self.assertNotContains(self._overview(YEAR + 1), notice)

        self._finish()

        self.assertNotContains(self._overview(), notice)

    def test_neither_the_bell_nor_the_reminder_emails_list_it(self) -> None:
        """The bell lists the seller's tax dates, the wizard's steps not among them."""
        today = today_in_poland()

        listed = notifications.current(self.user, today)
        emailed = notifications.reminders(self.user, today, EmailReminders(user=self.user), "https://example.com")

        assert listed
        assert not [each for each in listed if "/joining/" in each.url or "Joining" in each.title]
        assert not [each for each in emailed.lines if "/joining/" in each.url or "Joining" in each.headline]
