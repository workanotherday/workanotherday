"""Joining mid-year's Paid for <year before>: December's składki of the year before the first month's
year and its rozliczenie składki zdrowotnej, paid in the first month's year, which deducts them.

The taxpayer of the earlier payments' tests: in business since January of the year before the year
under test, on pełne składki, joining in July of the year under test. The year before is then the
one Paid for asks about, its payments made in the year under test.
"""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.urls import reverse

from wad import contributions, joining, obligations, tax_payments
from wad.models import ContributionHoliday, ContributionPayment, SocialContributionYear
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR, month
from wad.tests.test_earlier_payments import YearBeforeTestCase
from wad.tests.test_mcp import CallerMixin

D = decimal.Decimal

BEFORE = YEAR - 1
DECEMBER = datetime.date(BEFORE, 12, 1)

# A day in the year after the year under test, which the menus of months paid run to.
TODAY = datetime.date(YEAR + 1, 3, 10)

MONTH_REFUSED = "Choose a month from the list."
PAYMENTS_CHANGED = "Not saved: your payments or suspensions changed since you opened this page. Check them again."


class PaidForTestCase(YearBeforeTestCase):
    def _step_url(self, name: str = "joining_year_before") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _step(self):  # noqa: ANN202
        return self.client.get(self._step_url())

    def _save(self, **fields: str):  # noqa: ANN202
        """Continue on a page drawn now: with the digest of what it shows."""
        return self.client.post(self._step_url(), {"revision": self._revision(), **fields})

    def _revision(self) -> str:
        """The digest the step's page posts, drawn now."""
        return self._step().context["revision"]

    def _owed(self) -> contributions.Social:
        owed = contributions.social(self.seller, BEFORE, 12)
        assert owed is not None

        return owed

    def _hub(self):  # noqa: ANN202
        return self.client.get(self._step_url("joining"))

    def _status(self) -> joining.Status | None:
        self.seller.refresh_from_db()

        return next(
            step for step in joining.progress(self.seller).steps if step.url_name == "joining_year_before"
        ).status


class WhoTests(PaidForTestCase):
    def test_it_is_a_step_where_the_business_ran_the_year_before(self) -> None:
        response = self._hub()

        self.assertContains(response, f"Paid for {BEFORE}")
        assert self._step().status_code == 200

    def test_it_is_left_out_without_a_year_before(self) -> None:
        """Started in February of the year under test: no year before to have paid anything for."""
        self.seller.business_started_on = datetime.date(YEAR, 2, 1)
        self.seller.save()

        response = self._hub()

        self.assertNotContains(response, "Paid for")
        self.assertContains(response, "0 of 4 steps done")
        assert self._step().status_code == 404
        saved = self.client.post(self._step_url(), {"december_none": "1"})
        self.assertRedirects(saved, self._step_url("joining"), fetch_redirect_response=False)
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved

    def test_another_users_seller_finds_it_not(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._step().status_code == 404


class PageTests(PaidForTestCase):
    def test_it_asks_for_both_with_the_months_they_fall_due_in(self) -> None:
        """Nothing recorded: December offers January, the rozliczenie May, and the menus run from
        January of the first month's year to this month."""
        with today_is(TODAY):
            response = self._step()

        assert response.context["months"][0] == month(1)
        assert response.context["months"][-1] == datetime.date(YEAR + 1, 3, 1)
        assert len(response.context["months"]) == 12 + 3
        self.assertContains(response, f"Enter what you paid ZUS in {YEAR} for {BEFORE}.")
        self.assertContains(response, f"Składki for December {BEFORE}")
        self.assertContains(response, f"Rozliczenie składki zdrowotnej for {BEFORE}")
        self.assertContains(response, f'<option value="{YEAR}-01" selected>January {YEAR}</option>', html=True)
        self.assertContains(response, f'<option value="{YEAR}-05" selected>May {YEAR}</option>', html=True)
        self.assertContains(response, f"Paid in December {BEFORE}, or not at all")
        self.assertContains(response, f"If ZUS refunded part of it, file your PIT-28 for {YEAR} in e-Urząd Skarbowy.")

    def test_it_shows_what_is_recorded(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=DECEMBER,
            paid_on=datetime.date(YEAR, 2, 14),
            social=D("1000.00"),
            health=D("500.00"),
        )
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 4, 30), health=D("321.00")
        )

        response = self._step()

        self.assertContains(response, f'<option value="{YEAR}-02" selected>February {YEAR}</option>', html=True)
        self.assertContains(response, 'value="1500.00"')
        self.assertContains(response, f'<option value="{YEAR}-04" selected>April {YEAR}</option>', html=True)
        self.assertContains(response, 'value="321.00"')

    def test_a_rozliczenie_not_paid_this_way_is_not_asked(self) -> None:
        """A year before the first year settled annually had no rozliczenie of its own."""
        self.seller.business_started_on = datetime.date(obligations.FIRST_SETTLED_YEAR - 2, 1, 1)
        self.seller.first_month = datetime.date(obligations.FIRST_SETTLED_YEAR, 3, 1)
        self.seller.save()

        response = self._step()
        saved = self._save(
            december_none="1", settlement_month=f"{obligations.FIRST_SETTLED_YEAR}-05", settlement_amount="100.00"
        )

        self.assertNotContains(response, "Rozliczenie")
        self.assertNotContains(response, 'id="settlement_amount"')
        self.assertNotContains(response, "If you paid no rozliczenie")
        self.assertRedirects(saved, self._step_url("joining_zus"), fetch_redirect_response=False)
        self.seller.refresh_from_db()
        assert self.seller.joining_year_before_saved
        assert not ContributionPayment.objects.exists()


class DecemberTests(PaidForTestCase):
    def test_it_is_stored_as_its_social_ones_and_the_rest_as_health_and_deducted_in_its_month(self) -> None:
        """The whole DRA paid: the social insurances and the funds as worked out here, the health
        contribution what is left, recorded on the 1st of the month paid and deducted from the
        first month's year."""
        owed = self._owed()
        self._issued(1)

        response = self._save(december_month=f"{YEAR}-01", december_amount=str(owed.total + D("500.00")))

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert payment.covers == DECEMBER
        assert payment.paid_on == datetime.date(YEAR, 1, 1)
        assert (payment.social, payment.funds, payment.health) == (owed.insurances, owed.funds, D("500.00"))
        assert self._month(1).deductible == owed.insurances + D("250.00")
        self.assertRedirects(response, self._step_url("joining_zus"), fetch_redirect_response=False)

    def test_under_ulga_na_start_it_is_all_health(self) -> None:
        """December within the six months of ulga na start owed no social ones."""
        self.seller.business_started_on = datetime.date(BEFORE, 10, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        assert self._owed().regime is contributions.Regime.ULGA

        self._save(december_month=f"{YEAR}-01", december_amount="456.78")

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (D(0), D(0), D("456.78"))

    def test_beside_a_job_it_is_all_health(self) -> None:
        """A December insured through a job owed no social ones either."""
        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = datetime.date(BEFORE, 12, 1)
        self.seller.save()

        self._save(december_month=f"{YEAR}-01", december_amount="456.78")

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (D(0), D(0), D("456.78"))

    def test_an_amount_below_its_social_ones_is_refused(self) -> None:
        """It could not have paid the whole DRA. Nothing is saved, the rozliczenie typed beside it
        included."""
        owed = self._owed()

        response = self._save(
            december_month=f"{YEAR}-01",
            december_amount=str(owed.total - D("0.01")),
            settlement_month=f"{YEAR}-05",
            settlement_amount="100.00",
        )

        assert response.status_code == 200
        assert response.context["errors"] == {
            "december_amount": (
                f"Enter the whole transfer. December's składki społeczne, FP and FS alone are {owed.total:.2f}."
            )
        }
        self.assertContains(response, f'value="{owed.total - D("0.01")}"')
        assert not ContributionPayment.objects.exists()
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved

    def test_its_social_ones_alone_are_taken(self) -> None:
        owed = self._owed()

        self._save(december_month=f"{YEAR}-01", december_amount=str(owed.total))

        assert ContributionPayment.objects.get(seller=self.seller).health == D(0)

    def test_an_amount_or_a_month_that_cannot_be_is_refused(self) -> None:
        for fields, errors in (
            (
                {"december_month": f"{YEAR}-01", "december_amount": "abc"},
                {"december_amount": tax_payments.AMOUNT_REFUSED},
            ),
            (
                {"december_month": f"{YEAR}-01", "december_amount": "-5"},
                {"december_amount": tax_payments.AMOUNT_REFUSED},
            ),
            (
                {"december_month": f"{YEAR}-01", "december_amount": "1e3"},
                {"december_amount": tax_payments.AMOUNT_REFUSED},
            ),
            (
                {"december_month": f"{YEAR}-01", "december_amount": "1,5e2"},
                {"december_amount": tax_payments.AMOUNT_REFUSED},
            ),
            ({"december_month": f"{BEFORE}-12", "december_amount": "2500.00"}, {"december_month": MONTH_REFUSED}),
            ({"december_amount": "2500.00"}, {"december_month": MONTH_REFUSED}),
        ):
            with self.subTest(fields):
                response = self._save(**fields)

                assert response.context["errors"] == errors
                assert not ContributionPayment.objects.exists()

    def test_a_month_after_this_one_is_refused(self) -> None:
        with today_is(TODAY):
            response = self._save(december_month=f"{YEAR + 1}-04", december_amount="2500.00")

        assert response.context["errors"] == {"december_month": MONTH_REFUSED}

    def test_it_is_refused_with_the_reliefs_not_chosen(self) -> None:
        self.seller.reliefs_chosen = False
        self.seller.save()

        response = self._save(december_month=f"{YEAR}-01", december_amount="2500.00")

        assert response.context["errors"] == {
            "december_amount": "Not recorded: choose your ZUS reliefs on the seller's page."
        }
        assert not ContributionPayment.objects.exists()

    def test_it_is_refused_where_no_social_ones_are_worked_out(self) -> None:
        """The bases of the year before not entered."""
        SocialContributionYear.objects.filter(year=BEFORE).delete()

        response = self._save(december_month=f"{YEAR}-01", december_amount="2500.00")

        assert response.context["errors"] == {
            "december_amount": f"Not recorded: Work Another Day doesn't work out składki for December {BEFORE}."
        }

    def test_one_left_as_it_was_keeps_its_row(self) -> None:
        """Recorded on the Overview under wakacje składkowe, on its exact day: the step sends it
        back as it shows it, and the row stays as it was, rather than split again."""
        kept = ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        self._save(december_month=f"{YEAR}-01", december_amount="500.00")

        (payment,) = ContributionPayment.objects.all()
        assert payment.pk == kept.pk
        assert (payment.paid_on, payment.social, payment.health) == (datetime.date(YEAR, 1, 20), D(0), D("500.00"))

    def test_one_changed_replaces_its_row(self) -> None:
        owed = self._owed()
        ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        self._save(december_month=f"{YEAR}-02", december_amount=str(owed.total + D("600.00")))

        (payment,) = ContributionPayment.objects.all()
        assert (payment.paid_on, payment.social, payment.funds, payment.health) == (
            datetime.date(YEAR, 2, 1),
            owed.insurances,
            owed.funds,
            D("600.00"),
        )

    def test_one_emptied_with_the_tick_takes_its_row_off(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        self._save(december_month=f"{YEAR}-01", december_amount="", december_none="1")

        assert not ContributionPayment.objects.exists()

    def test_one_emptied_without_the_tick_is_refused(self) -> None:
        """It would leave the step not done. Nothing is saved, the payment stays, and
        the step says what it needs."""
        kept = ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        response = self._save(december_month=f"{YEAR}-01", december_amount="")

        assert response.status_code == 200
        assert response.context["errors"] == {"december_amount": "Enter the amount paid, or tick the box below."}
        assert list(ContributionPayment.objects.all()) == [kept]
        assert self._status() is joining.Status.DONE


class MovedTests(PaidForTestCase):
    """A December whose amount is left as it was and whose month changed keeps its split."""

    def test_one_under_wakacje_skladkowe_stays_all_health(self) -> None:
        """Below December's social figure, which a whole DRA would be refused for."""
        ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        response = self._save(december_month=f"{YEAR}-02", december_amount="500.00")

        self.assertRedirects(response, self._step_url("joining_zus"), fetch_redirect_response=False)
        (payment,) = ContributionPayment.objects.all()
        assert (payment.paid_on, payment.social, payment.funds, payment.health) == (
            datetime.date(YEAR, 2, 1),
            D(0),
            D(0),
            D("500.00"),
        )

    def test_one_divided_by_its_dra_keeps_its_parts(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=DECEMBER,
            paid_on=datetime.date(YEAR, 1, 20),
            social=D("1000.00"),
            funds=D("100.00"),
            health=D("400.00"),
        )

        self._save(december_month=f"{YEAR}-03", december_amount="1500.00")

        (payment,) = ContributionPayment.objects.all()
        assert (payment.paid_on, payment.social, payment.funds, payment.health) == (
            datetime.date(YEAR, 3, 1),
            D("1000.00"),
            D("100.00"),
            D("400.00"),
        )


class RecordedTests(PaidForTestCase):
    """A row holding a payment for December made in that December itself, recorded on its month
    page while the year before was kept here, or several payments: one month and one amount can't
    stand for them, so the step shows them as recorded and leaves them as they are."""

    def _december_paid(self, paid_on: datetime.date, total: str = "1500.00") -> ContributionPayment:
        return ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=paid_on, social=D("1000.00"), health=D(total) - D("1000.00")
        )

    def test_one_made_in_december_is_shown_as_recorded_with_no_fields_or_tick(self) -> None:
        self._december_paid(datetime.date(BEFORE, 12, 28))

        response = self._step()

        self.assertContains(response, f'Paid <span class="money">{money(D("1500.00"))}</span> on 28 Dec {BEFORE}.')
        self.assertNotContains(response, 'id="december_amount"')
        self.assertNotContains(response, 'id="december_none"')
        self.assertContains(response, 'id="settlement_amount"')
        assert self._status() is joining.Status.DONE

    def test_continue_keeps_it_whatever_is_sent_for_december(self) -> None:
        paid = self._december_paid(datetime.date(BEFORE, 12, 28))

        response = self._save(december_month=f"{YEAR}-01", december_amount="", december_none="1")

        self.assertRedirects(response, self._step_url("joining_zus"), fetch_redirect_response=False)
        (payment,) = ContributionPayment.objects.all()
        assert (payment.pk, payment.paid_on, payment.social) == (paid.pk, datetime.date(BEFORE, 12, 28), D("1000.00"))
        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment

    def test_the_tick_stays_as_stored_beside_it(self) -> None:
        """The form doesn't offer the tick, so a save neither sets nor clears it."""
        self._december_paid(datetime.date(BEFORE, 12, 28))
        self.seller.joining_no_december_payment = True
        self.seller.save()

        self._save()

        self.seller.refresh_from_db()
        assert self.seller.joining_no_december_payment

    def test_several_rozliczenie_payments_are_shown_with_the_refund_note(self) -> None:
        for paid_on, health in ((datetime.date(YEAR, 4, 30), "100.00"), (datetime.date(YEAR, 5, 20), "221.00")):
            ContributionPayment.objects.create(
                seller=self.seller, settles_year=BEFORE, paid_on=paid_on, health=D(health)
            )

        response = self._step()

        self.assertContains(response, f'Paid <span class="money">{money(D("221.00"))}</span> on 20 May {YEAR}.')
        self.assertNotContains(response, 'id="settlement_amount"')
        self.assertContains(response, f"If ZUS refunded part of it, file your PIT-28 for {YEAR} in e-Urząd Skarbowy.")

    def test_several_are_shown_and_kept_as_they_are(self) -> None:
        self._december_paid(datetime.date(YEAR, 1, 20), "1000.00")
        self._december_paid(datetime.date(YEAR, 2, 10), "1200.00")

        response = self._step()
        self._save(december_month=f"{YEAR}-03", december_amount="2200.00")

        self.assertContains(response, f'Paid <span class="money">{money(D("1200.00"))}</span> on 10 Feb {YEAR}.')
        self.assertContains(response, f'Paid <span class="money">{money(D("1000.00"))}</span> on 20 Jan {YEAR}.')
        assert sorted(each.total for each in ContributionPayment.objects.all()) == [D("1000.00"), D("1200.00")]

    def test_the_tick_is_drawn_as_stored_only_while_december_holds_no_payment(self) -> None:
        """A January payment recorded on the Overview after the tick: the page as drawn saves."""
        self.seller.joining_no_december_payment = True
        self.seller.save()
        self._december_paid(datetime.date(YEAR, 1, 20))

        response = self._step()
        saved = self._save(december_month=f"{YEAR}-01", december_amount="1500.00")

        self.assertContains(response, 'name="december_none" value="1">')
        self.assertRedirects(saved, self._step_url("joining_zus"), fetch_redirect_response=False)
        assert ContributionPayment.objects.get().paid_on == datetime.date(YEAR, 1, 20)


class StaleTests(PaidForTestCase):
    """Continue on a page drawn before what it shows changed: refused, nothing saved, and the step
    drawn again as it stands."""

    def test_a_december_recorded_on_the_overview_meanwhile_stays(self) -> None:
        revision = self._revision()
        self._december(str(self._owed().total + D("500.00")))

        response = self.client.post(self._step_url(), {"revision": revision, "december_month": f"{YEAR}-01"})

        assert response.status_code == 200
        self.assertContains(response, PAYMENTS_CHANGED)
        assert ContributionPayment.objects.count() == 1
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved
        self.assertContains(response, f'value="{self._owed().total + D("500.00")}"')

    def test_a_first_month_moved_meanwhile_refuses_it(self) -> None:
        """The page was about another first month, whose year before may be another year."""
        revision = self._revision()
        self.seller.first_month = month(8)
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision, "december_none": "1"})

        self.assertContains(response, "Not saved: your payments or suspensions changed since you opened this page.")
        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment

    def test_a_tick_stored_meanwhile_refuses_it(self) -> None:
        revision = self._revision()
        self.seller.joining_no_december_payment = True
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision})

        self.assertContains(response, "Not saved: your payments or suspensions changed since you opened this page.")
        self.seller.refresh_from_db()
        assert self.seller.joining_no_december_payment

    def test_continue_pressed_again_after_a_save_goes_through(self) -> None:
        """The second press sends the digest of the page before the first saved: it changes
        nothing, so it is not refused."""
        revision = self._revision()
        fields = {
            "revision": revision,
            "december_none": "1",
            "settlement_month": f"{YEAR}-05",
            "settlement_amount": "321.00",
        }
        self.client.post(self._step_url(), fields)

        response = self.client.post(self._step_url(), fields)

        self.assertRedirects(response, self._step_url("joining_zus"), fetch_redirect_response=False)
        assert ContributionPayment.objects.get().health == D("321.00")

    def test_a_page_sent_again_after_a_refusal_is_checked_against_the_first(self) -> None:
        """The refused page carries the digest its typing was checked against: a December recorded
        on the Overview before it is sent again is not taken off by its empty amount."""
        response = self._save(settlement_month=f"{YEAR}-05", settlement_amount="abc")
        self._december(str(self._owed().total + D("500.00")))

        again = self.client.post(
            self._step_url(),
            {"revision": response.context["revision"], "settlement_month": f"{YEAR}-05", "settlement_amount": "321.00"},
        )

        self.assertContains(again, PAYMENTS_CHANGED)
        assert ContributionPayment.objects.get().covers == DECEMBER

    def test_an_empty_page_for_another_year_is_refused(self) -> None:
        """Drawn empty for one year before, then the start date and first month moved a year on:
        sending it would mark Paid for the new year saved without its page ever being seen."""
        revision = self._revision()
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.first_month = datetime.date(YEAR + 1, 2, 1)
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision})

        self.assertContains(response, PAYMENTS_CHANGED)
        assert response.context["year"] == YEAR
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved

    def test_a_save_once_the_step_is_gone_goes_back_to_the_hub(self) -> None:
        """The start date moved into the first month's year: no year before, the wizard still on."""
        revision = self._revision()
        self.seller.business_started_on = datetime.date(YEAR, 2, 1)
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision, "december_none": "1"})

        self.assertRedirects(response, self._step_url("joining"), fetch_redirect_response=False)
        self.assertContains(self._hub(), "Not saved: your business start date, first month or suspensions changed.")
        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment

    def test_a_save_once_the_wizard_is_gone_goes_to_the_dashboard(self) -> None:
        """The first month moved back to the month the business started: nothing to bring over."""
        revision = self._revision()
        self.seller.first_month = datetime.date(BEFORE, 1, 1)
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision, "december_none": "1"})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment

    def test_a_page_without_the_digest_is_refused(self) -> None:
        response = self.client.post(self._step_url(), {"december_none": "1"})

        self.assertContains(response, "Not saved: your payments or suspensions changed since you opened this page.")


class SettlementTests(PaidForTestCase):
    def test_it_is_recorded_as_health_on_the_1st_of_its_month(self) -> None:
        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="1234.56")

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.settles_year, payment.covers, payment.paid_on) == (BEFORE, None, datetime.date(YEAR, 5, 1))
        assert (payment.social, payment.funds, payment.health) == (D(0), D(0), D("1234.56"))
        assert self._schedule().register.health_paid == D("1234.56")

    def test_one_emptied_takes_its_row_off(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 5, 20), health=D("321.00")
        )

        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="")

        assert not ContributionPayment.objects.exists()

    def test_one_left_as_it_was_keeps_its_day(self) -> None:
        kept = ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 5, 20), health=D("321.00")
        )

        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="321.00")

        (payment,) = ContributionPayment.objects.all()
        assert (payment.pk, payment.paid_on) == (kept.pk, datetime.date(YEAR, 5, 20))

    def test_one_changed_replaces_its_row(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 5, 20), health=D("321.00")
        )

        self._save(december_none="1", settlement_month=f"{YEAR}-06", settlement_amount="321.00")

        (payment,) = ContributionPayment.objects.all()
        assert (payment.paid_on, payment.health) == (datetime.date(YEAR, 6, 1), D("321.00"))

    def test_an_amount_that_cannot_be_is_refused(self) -> None:
        response = self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="12.345")

        assert response.context["errors"] == {"settlement_amount": tax_payments.AMOUNT_REFUSED}
        assert not ContributionPayment.objects.exists()


class PaidInTests(CallerMixin, PaidForTestCase):
    """The step asks for the month a payment was made in, not its day."""

    def test_the_overview_names_the_month_paid_in_and_no_day(self) -> None:
        owed = self._owed()
        december = owed.total + D("500.00")

        self._save(
            december_month=f"{YEAR}-01",
            december_amount=str(december),
            settlement_month=f"{YEAR}-05",
            settlement_amount="1234.56",
        )

        assert all(payment.month_only for payment in ContributionPayment.objects.all())
        overview = self._page(BEFORE)
        self.assertContains(overview, f'Paid <span class="money">{money(december)}</span> in January {YEAR}.')
        self.assertContains(overview, f'Paid <span class="money">{money(D("1234.56"))}</span> in May {YEAR}.')
        self.assertNotContains(overview, f"on 1 Jan {YEAR}")
        self.assertNotContains(overview, f"on 1 May {YEAR}")

    def test_a_first_month_moved_into_the_year_settled_names_no_day_either(self) -> None:
        """The rozliczenie becomes the settlement of a year kept here, on its Overview's card and in
        its deadlines."""
        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="1234.56")
        self.seller.first_month = datetime.date(BEFORE, 3, 1)
        self.seller.save()

        self.assertContains(self._page(BEFORE), f"Paid in May {YEAR}.")

        self.authorise()
        found = self.found("list_deadlines", {"seller_id": str(self.seller.id), "year": BEFORE})
        settlement = next(each for each in found["deadlines"] if each["kind"] == "settlement")
        assert (settlement["settled_on"], settlement["month_only"]) == (month(5).isoformat(), True)

    def test_one_left_as_it_was_keeps_its_day(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 5, 20), health=D("321.00")
        )

        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="321.00")

        (payment,) = ContributionPayment.objects.all()
        assert not payment.month_only
        self.assertContains(
            self._page(BEFORE), f'Paid <span class="money">{money(D("321.00"))}</span> on 20 May {YEAR}.'
        )

    def test_a_recorded_one_shown_on_the_step_names_no_day(self) -> None:
        """Two December payments the step lists as recorded, one brought over by month."""
        for paid_on, month_only in ((datetime.date(YEAR, 1, 1), True), (datetime.date(YEAR, 1, 12), False)):
            ContributionPayment.objects.create(
                seller=self.seller, covers=DECEMBER, paid_on=paid_on, month_only=month_only, health=D("100.00")
            )

        response = self._step()

        self.assertContains(response, f'Paid <span class="money">{money(D("100.00"))}</span> in January {YEAR}.')
        self.assertContains(response, f'Paid <span class="money">{money(D("100.00"))}</span> on 12 Jan {YEAR}.')


class NoDecemberTests(PaidForTestCase):
    """December paid in that December, or not paid: the first month's year has none of it to
    deduct, so the tick stands for the payment."""

    def test_the_tick_marks_the_step_done_with_no_warning(self) -> None:
        self._save(december_none="1")

        assert self._status() is joining.Status.DONE
        response = self._hub()
        self.assertNotContains(response, joining.DECEMBER_MISSING.replace("'", "&#x27;"))
        self.assertContains(response, "1 of 5 steps done")
        assert self.seller.joining_no_december_payment
        self.assertContains(self._step(), 'name="december_none" value="1" checked>')

    def test_unticked_with_an_amount_it_is_cleared(self) -> None:
        self._save(december_none="1")

        self._save(december_month=f"{YEAR}-01", december_amount=str(self._owed().total))

        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment
        assert self._status() is joining.Status.DONE

    def test_unticked_with_no_amount_it_is_refused(self) -> None:
        """Continue would undo the step. It stays on the step, says what it needs, and
        keeps the tick stored."""
        self._save(december_none="1")

        response = self._save()

        assert response.status_code == 200
        assert response.context["errors"] == {"december_amount": "Enter the amount paid, or tick the box below."}
        self.assertContains(response, "Enter the amount paid, or tick the box below.")
        self.seller.refresh_from_db()
        assert self.seller.joining_no_december_payment
        assert self._status() is joining.Status.DONE

    def test_an_amount_beside_it_is_refused(self) -> None:
        response = self._save(december_none="1", december_month=f"{YEAR}-01", december_amount="2500.00")

        assert response.context["errors"] == {"december_amount": "Clear the amount, or untick the box below."}
        self.assertContains(response, 'name="december_none" value="1" checked>')
        self.seller.refresh_from_db()
        assert not self.seller.joining_no_december_payment
        assert not ContributionPayment.objects.exists()

    def test_a_refused_page_keeps_it_unticked(self) -> None:
        self.seller.joining_no_december_payment = True
        self.seller.save()

        response = self._save(december_month=f"{YEAR}-01", december_amount="abc")

        self.assertContains(response, 'name="december_none" value="1">')

    def test_with_the_amount_cleared_it_takes_the_recorded_payment_off(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, covers=DECEMBER, paid_on=datetime.date(YEAR, 1, 20), health=D("500.00")
        )

        self._save(december_none="1", december_month=f"{YEAR}-01", december_amount="")

        assert not ContributionPayment.objects.exists()
        assert self._status() is joining.Status.DONE


class StatusTests(PaidForTestCase):
    def test_not_started_until_saved(self) -> None:
        assert self._status() is joining.Status.NOT_STARTED
        self.assertContains(self._hub(), '<span class="chip chip-none">Not started</span>', count=5)

    def test_continue_with_neither_december_nor_the_tick_saves_nothing(self) -> None:
        """The page as it first opens, sent as it is, stays on the step and says what
        it needs, the rozliczenie typed beside it included."""
        response = self._save(settlement_month=f"{YEAR}-05", settlement_amount="321.00")

        assert response.status_code == 200
        assert response.context["errors"] == {"december_amount": "Enter the amount paid, or tick the box below."}
        assert not ContributionPayment.objects.exists()
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved
        assert self._status() is joining.Status.NOT_STARTED

    def test_a_rozliczenie_recorded_without_december_puts_it_in_progress(self) -> None:
        """Recorded on the Overview, without the step ever being saved."""
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=BEFORE, paid_on=datetime.date(YEAR, 5, 20), health=D("321.00")
        )

        assert self._status() is joining.Status.IN_PROGRESS

    def test_done_once_december_is_recorded(self) -> None:
        owed = self._owed()

        self._save(december_month=f"{YEAR}-01", december_amount=str(owed.total + D("500.00")))

        assert self._status() is joining.Status.DONE
        response = self._hub()
        self.assertContains(response, "1 of 5 steps done")
        self.assertNotContains(response, "December&#x27;s składki not recorded")
        self.assertContains(self._step(), f'Paid for {BEFORE}<span class="sr-only">, done</span>')

    def test_done_once_december_is_recorded_on_the_overview(self) -> None:
        self._december(str(self._owed().total + D("500.00")))

        assert self._status() is joining.Status.DONE

    def test_back_in_progress_once_december_is_taken_off_on_the_overview(self) -> None:
        self._save(december_month=f"{YEAR}-01", december_amount=str(self._owed().total + D("500.00")))

        self.client.post(reverse("december_remove", kwargs={"pk": self.seller.pk, "year": BEFORE}))

        assert self._status() is joining.Status.IN_PROGRESS
        response = self._hub()
        self.assertContains(response, '<span class="chip chip-draft">In progress</span>', count=1)
        self.assertContains(
            response,
            '<p class="mt-3 notice">December&#x27;s składki not recorded. Until you enter them, your PIT-28 will show'
            " more ryczałt than you owe.</p>",
        )
        self.assertContains(response, "0 of 5 steps done")


class ForgetTests(PaidForTestCase):
    def test_a_new_first_month_forgets_the_step_and_keeps_the_payments(self) -> None:
        """Saved on First month: the answers were about other months, the records stay."""
        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="321.00")

        self.client.post(self._step_url("joining_first_month"), {"first_month": f"{YEAR}-08"})

        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved
        assert not self.seller.joining_no_december_payment
        assert ContributionPayment.objects.get().health == D("321.00")


class WholeDraTests(PaidForTestCase):
    def test_it_splits_the_whole_dra_and_refuses_less_than_its_social_ones(self) -> None:
        owed = self._owed()

        assert obligations.split_whole_dra(owed.total + D("1.23"), owed) == (owed.insurances, owed.funds, D("1.23"))
        assert obligations.split_whole_dra(owed.total - D("0.01"), owed) is None


class GrantTests(PaidForTestCase):
    """Wakacje składkowe recorded for December on the year before's Overview go with its payment."""

    def _record_under_wakacje(self) -> None:
        self.client.post(
            reverse("december_record", kwargs={"pk": self.seller.pk, "year": BEFORE}),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

    def test_emptying_december_takes_off_the_grant_recorded_with_it(self) -> None:
        self._record_under_wakacje()

        self._save(december_none="1", december_month=f"{YEAR}-01", december_amount="")

        assert not ContributionPayment.objects.exists()
        assert not ContributionHoliday.objects.exists()

    def test_emptying_december_keeps_a_grant_recorded_on_its_month_page(self) -> None:
        ContributionHoliday.objects.create(seller=self.seller, month=DECEMBER)
        self._record_under_wakacje()

        self._save(december_none="1", december_month=f"{YEAR}-01", december_amount="")

        assert not ContributionPayment.objects.exists()
        assert ContributionHoliday.objects.get().month == DECEMBER

    def test_a_december_moved_to_another_month_keeps_its_grant(self) -> None:
        self._record_under_wakacje()

        self._save(december_month=f"{YEAR}-02", december_amount="500.00")

        (payment,) = ContributionPayment.objects.all()
        assert (payment.social, payment.funds, payment.health) == (0, 0, D("500.00"))
        assert ContributionHoliday.objects.get().with_december_payment


class SuspendedTests(PaidForTestCase):
    """The business suspended in the year before: a December suspended whole owes no składki, and a
    year suspended whole no rozliczenie, so neither is asked for."""

    def _suspend_december(self) -> None:
        self._suspend(datetime.date(BEFORE, 12, 1), datetime.date(YEAR, 2, 1))

    def _suspend_year(self) -> None:
        self._suspend(datetime.date(BEFORE, 1, 1), datetime.date(YEAR, 2, 1))

    def _overview(self):  # noqa: ANN202
        return self.client.get(self._url("obligations"))

    def test_a_december_suspended_whole_is_not_asked_for(self) -> None:
        self._suspend_december()

        response = self._step()

        self.assertNotContains(response, f"Składki for December {BEFORE}")
        self.assertNotContains(response, "december_none")
        self.assertNotContains(response, "DRA for December")
        self.assertContains(response, f"Rozliczenie składki zdrowotnej for {BEFORE}")

    def test_the_step_is_done_once_saved_without_december(self) -> None:
        self._suspend_december()
        assert self._status() == joining.Status.NOT_STARTED

        response = self._save(settlement_amount="")

        assert response.status_code == 302
        self.seller.refresh_from_db()
        assert self.seller.joining_year_before_saved
        assert self._status() == joining.Status.DONE

    def test_the_step_is_done_once_the_rozliczenie_is_recorded(self) -> None:
        self._suspend_december()

        self._save(settlement_month=f"{YEAR}-05", settlement_amount="300.00")

        assert ContributionPayment.objects.get().settles_year == BEFORE
        assert self._status() == joining.Status.DONE

    def test_the_tick_stays_as_stored_without_december(self) -> None:
        self.seller.joining_no_december_payment = True
        self.seller.save()
        self._suspend_december()

        self._save(settlement_amount="")

        self.seller.refresh_from_db()
        assert self.seller.joining_no_december_payment

    def test_a_december_suspended_in_part_is_asked_for(self) -> None:
        self._suspend(datetime.date(BEFORE, 12, 2), datetime.date(YEAR, 2, 1))

        self.assertContains(self._step(), f"Składki for December {BEFORE}")
        self.assertContains(self._overview(), "Składki for December")

    def test_a_payment_recorded_for_it_is_still_shown(self) -> None:
        self._save(december_month=f"{YEAR}-01", december_amount="2300.00")
        self._suspend_december()

        response = self._step()

        assert response.context["december"]["amount"] == "2300.00"
        assert self._status() == joining.Status.DONE
        self.assertContains(self._overview(), "Składki for December")

    def test_a_december_no_longer_suspended_is_asked_for(self) -> None:
        self._suspend_december()
        self._save(settlement_amount="")

        self.seller.suspensions.all().delete()

        assert self._status() == joining.Status.IN_PROGRESS

    def test_a_suspension_recorded_meanwhile_refuses_the_save(self) -> None:
        revision = self._revision()
        self._suspend_december()

        response = self.client.post(self._step_url(), {"revision": revision, "december_none": "1"})

        self.assertContains(response, PAYMENTS_CHANGED)
        self.seller.refresh_from_db()
        assert not self.seller.joining_year_before_saved

    def test_a_year_suspended_whole_leaves_the_step_out(self) -> None:
        self._suspend_year()

        self.assertNotContains(self._hub(), "Paid for")
        assert self._step().status_code == 404
        saved = self.client.post(self._step_url(), {"december_none": "1"})
        self.assertRedirects(saved, self._step_url("joining"), fetch_redirect_response=False)

    def test_a_rozliczenie_recorded_for_a_year_suspended_whole_is_still_shown(self) -> None:
        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="300.00")
        self._suspend_year()

        response = self._step()

        assert response.context["settlement"]["amount"] == "300.00"
        self.assertNotContains(response, f"Składki for December {BEFORE}")

    def test_a_rozliczenie_taken_off_a_year_suspended_whole_goes_to_the_hub(self) -> None:
        """Nothing is left to ask for, so the step itself is gone."""
        self._save(december_none="1", settlement_month=f"{YEAR}-05", settlement_amount="300.00")
        self._suspend_year()

        response = self._save(settlement_amount="")

        self.assertRedirects(response, self._step_url("joining"), fetch_redirect_response=False)
        assert not ContributionPayment.objects.exists()

    def test_the_overview_asks_for_no_december(self) -> None:
        self._suspend_december()

        response = self._overview()

        self.assertContains(response, f"Paid in {YEAR}")
        self.assertNotContains(response, "Składki for December")
        self.assertNotContains(response, "december-dialog")
        assert refused(self._december(), to=self._url("obligations")) == (
            f"Not recorded: your business was suspended all of December {BEFORE}."
        )
        assert not ContributionPayment.objects.exists()

    def test_the_overview_asks_for_nothing_of_a_year_suspended_whole(self) -> None:
        self._suspend_year()

        self.assertNotContains(self._overview(), f"Paid in {YEAR}")
        first = self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.assertNotContains(first, f"ZUS payments for {BEFORE}")
