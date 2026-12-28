"""Payments and DRAs of the months before the first month in Work Another Day.

Those months were filed and paid elsewhere, at figures worked out there. Their payments are
recorded at what was paid, and their DRAs at the składka zdrowotna they declared, which the annual
settlement takes off (art. 81 ust. 2j). The year before the first month's year lists no months, but
its December's składki and its settlement are paid in the year after, which deducts them, so both
are entered on its Overview.

The taxpayer has been in business since January of the year before the year under test, on pełne
składki, and joins in July of the year under test.
"""

from __future__ import annotations

import contextlib
import datetime
import decimal
import json
import zipfile
from typing import TYPE_CHECKING
from unittest import mock

from django.db import transaction
from django.urls import reverse

from wad import contributions, dashboard, export, obligations, views
from wad.models import (
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    HealthContributionYear,
    Seller,
    SocialContributionYear,
    TaxPayment,
)
from wad.templatetags.money import money
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR
from wad.tests.test_first_month import FirstMonthTestCase
from wad.tests.test_mcp import CallerMixin
from wad.tests.test_obligations import (
    FORECAST_WAGE,
    FUNDS,
    INSURANCES,
    LOWER_AMOUNT,
    LOWER_YEAR,
    MINIMUM_WAGE,
    SOCIAL_TOTAL,
)

if TYPE_CHECKING:
    from collections.abc import Generator

D = decimal.Decimal

# What the DRA of each month before July declared: a figure of the other tool's, not this one's.
DECLARED = D("500.00")

# The whole of a month's DRA at that figure.
WHOLE = SOCIAL_TOTAL + DECLARED

# Made up: a woman born on 14 March 1960, whose DRAs owe no FP and FS.
PAST_FUNDS_AGE = "60031400028"

# Read in May after the year under test: the year is over and its settlement falls due.
MAY_AFTER = datetime.date(YEAR + 1, 5, 4)


class EarlierTestCase(FirstMonthTestCase):
    def _declare(self, month: int, health: str = str(DECLARED)):  # noqa: ANN202
        return self.client.post(
            reverse("declaration_health", kwargs={"pk": self.seller.pk, "year": YEAR, "month": month}),
            {"health": health},
        )

    def _declare_all(self) -> None:
        for month in range(1, 7):
            self._declare(month)

    def _pay(self, month: int, kind: obligations.Kind, amount: str, paid_on: datetime.date):  # noqa: ANN202
        return self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": month, "kind": kind}),
            {"paid_on": paid_on.isoformat(), "amount": amount},
        )


class ScheduleTests(EarlierTestCase):
    def test_a_month_before_it_has_no_health_figure_until_its_dra_is_entered(self) -> None:
        march = self._month(3)

        assert march.health is None
        assert march.dra_total is None
        assert march.dra_reason == obligations.UNDECLARED
        assert march.bracket is not None

    def test_the_settlement_states_no_figure_and_says_which_dras_are_missing(self) -> None:
        self._declare(1)

        schedule = self._schedule()

        assert schedule.health_monthly is None
        assert schedule.health_provision is None
        assert schedule.health_reason == (
            "Enter the składka zdrowotna from the DRAs for February, March, April, May and June."
        )
        settlement = next(each for each in schedule.deadlines if each.kind is obligations.DeadlineKind.SETTLEMENT)
        assert settlement.amount is None

    def test_one_dra_missing_is_named_alone(self) -> None:
        for number in (1, 2, 3, 4, 5):
            self._declare(number)

        assert self._schedule().health_reason == "Enter the składka zdrowotna from the DRA for June."

    def test_the_settlement_takes_off_what_the_dras_declared(self) -> None:
        """Art. 81 ust. 2j: the year's contribution less what the monthly DRAs declared."""
        self._declare_all()

        schedule = self._schedule()

        assert schedule.health_monthly == DECLARED * 6 + LOWER_AMOUNT * 6
        assert schedule.health_provision == LOWER_YEAR - (DECLARED * 6 + LOWER_AMOUNT * 6)
        assert self._month(3).health == DECLARED
        assert self._month(7).health == LOWER_AMOUNT

    def test_a_settlement_with_no_figure_is_still_due(self) -> None:
        schedule = obligations.schedule(self.seller, YEAR, set(), today=MAY_AFTER)

        assert schedule.settlement_due
        assert not schedule.settlement_payable
        assert dashboard.last_years_settlement(schedule, MAY_AFTER) is not None

    def test_without_the_years_bases_no_monthly_total_is_stated(self) -> None:
        """The earlier months' figures alone are not the year's, and the reminder still stands."""
        HealthContributionYear.objects.filter(year=YEAR).delete()

        assert obligations.schedule(self.seller, YEAR, set(), today=MAY_AFTER).settlement_due

        self._declare_all()
        schedule = self._schedule()

        assert schedule.health_monthly is None
        assert schedule.health_provision is None
        assert schedule.health_reason == obligations.NO_BASES.format(year=YEAR)
        assert obligations.schedule(self.seller, YEAR, set(), today=MAY_AFTER).settlement_due

    def test_a_payment_of_the_whole_dra_splits_into_its_figures(self) -> None:
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None

        assert obligations.split_paid(WHOLE, owed, DECLARED) == (INSURANCES, FUNDS, DECLARED)

    def test_a_part_payment_splits_in_proportion(self) -> None:
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None

        social, funds, health = obligations.split_paid(D("1000.00"), owed, DECLARED)

        assert social + funds + health == D("1000.00")
        assert social == (D("1000.00") * INSURANCES / WHOLE).quantize(D("0.01"))
        assert funds == (D("1000.00") * FUNDS / WHOLE).quantize(D("0.01"))


class PastFundsAgeTests(EarlierTestCase):
    """A payment of a DRA that declared FP and FS, though their age had freed the seller of them: ZUS
    divided it by what the DRA declared, and FP and FS are not deducted."""

    def _past_age(self) -> None:
        self.seller.pesel = PAST_FUNDS_AGE
        self.seller.save()

    def _parts(self) -> tuple[D, D, D]:
        payment = ContributionPayment.objects.get(seller=self.seller)

        return payment.social, payment.funds, payment.health

    def test_a_recorded_payment_keeps_its_fp_and_fs_when_divided_again(self) -> None:
        """Recorded before the PESEL was entered, and divided again by each new DRA figure."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None
        self._past_age()

        for health in ("600.00", "550.00"):
            with self.subTest(health=health):
                self._declare(3, health)

                assert self._parts() == obligations.split_paid(WHOLE, owed, D(health))

    def test_a_payment_of_the_whole_dra_with_them_is_divided_by_it(self) -> None:
        self._past_age()
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        assert self._parts() == (INSURANCES, FUNDS, DECLARED)

    def test_a_payment_of_the_dra_without_them_loses_the_share_it_was_recorded_with(self) -> None:
        """Paid right, and recorded before the PESEL was entered, at the band worked out here."""
        self._declare(3, "498.35")
        self._pay(3, obligations.Kind.SKLADKI, str(INSURANCES + DECLARED), datetime.date(YEAR, 4, 20))
        assert self._parts()[1] > 0
        self._past_age()

        self._declare(3)

        assert self._parts() == (INSURANCES, D(0), DECLARED)

    def test_a_month_paid_in_two_transfers_is_judged_by_their_sum(self) -> None:
        """Each divided in proportion by a DRA with FP and FS only where the two pay the whole of it."""
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None
        self._past_age()
        spared = contributions.social(self.seller, YEAR, 3)
        assert spared is not None

        for paid, recorded_funds, declared in (
            (INSURANCES + DECLARED, D("60.00"), spared),
            (WHOLE, D(0), owed),
        ):
            with self.subTest(paid=paid):
                ContributionPayment.objects.all().delete()
                for part in (D("1000.00"), paid - D("1000.00")):
                    ContributionPayment.objects.create(
                        seller=self.seller,
                        covers=datetime.date(YEAR, 3, 1),
                        paid_on=datetime.date(YEAR, 4, 20),
                        social=part - recorded_funds,
                        funds=recorded_funds,
                    )

                obligations.resplit(self.seller, datetime.date(YEAR, 3, 1), spared, DECLARED)

                for payment in ContributionPayment.objects.all():
                    assert (payment.social, payment.funds, payment.health) == obligations.split_paid(
                        payment.total, declared, DECLARED
                    )

    def test_a_part_payment_recorded_now_has_none(self) -> None:
        self._past_age()
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, "1000.00", datetime.date(YEAR, 4, 20))

        assert self._parts()[1] == 0


class DeclaredHealthTests(EarlierTestCase):
    def test_the_month_page_asks_for_it(self) -> None:
        response = self._month_page(3)

        self.assertContains(response, 'id="dra_health"')
        self.assertContains(response, "Filed elsewhere.")
        self.assertContains(response, "Enter the DRA's składka zdrowotna first.")

    def test_it_is_stored_and_shown(self) -> None:
        response = self._declare(3, "512.34")

        assert response["Location"] == self._month_url(3)
        declaration = ContributionDeclaration.objects.get(seller=self.seller)
        assert declaration.health == D("512.34")
        assert declaration.filed_on is None
        self.assertContains(self._month_page(3), f'Składka zdrowotna <span class="money">{money(D("512.34"))}</span>.')

    def test_entering_it_again_replaces_it(self) -> None:
        self._declare(3, "512.34")
        self._declare(3, "498.35")

        assert ContributionDeclaration.objects.get(seller=self.seller).health == D("498.35")

    def test_clear_takes_it_off(self) -> None:
        self._declare(3)

        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        assert not ContributionDeclaration.objects.exists()

    def test_clear_on_a_paid_month_takes_what_was_paid_less_the_skladki_spoleczne(self) -> None:
        """March's DRA entered, its whole DRA at the lowest band paid, then its figure
        cleared. With no DRA's figure, the month takes what was paid less the składki społeczne,
        a band's amount, worked out here, and its payment stays divided by it, so the month and the
        składka zdrowotna deducted from the year count the same figure."""
        self._declare(3, str(LOWER_AMOUNT))
        self._pay(3, obligations.Kind.SKLADKI, str(SOCIAL_TOTAL + LOWER_AMOUNT), datetime.date(YEAR, 4, 20))

        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        declaration = ContributionDeclaration.objects.get(seller=self.seller)
        assert (declaration.health, declaration.worked_out) == (LOWER_AMOUNT, True)
        march = self._month(3)
        assert (march.health, march.health_estimated, march.undeclared) == (LOWER_AMOUNT, True, False)
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, LOWER_AMOUNT)
        page = self._month_page(3)
        self.assertContains(
            page, f'Składka zdrowotna <span class="money">{money(LOWER_AMOUNT)}</span>, worked out here.'
        )
        self.assertNotContains(
            page, reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3})
        )

    def test_clear_on_a_month_paid_short_takes_the_band_worked_out(self) -> None:
        """What was paid less the składki społeczne is no band's amount: the month takes the band
        worked out here, and its payment is divided by it again, keeping its total."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, "1000.00", datetime.date(YEAR, 4, 20))
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None
        band = self._month(3).health_worked_out
        assert band is not None

        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        declaration = ContributionDeclaration.objects.get(seller=self.seller)
        assert (declaration.health, declaration.worked_out) == (band, True)
        assert self._month(3).health == band
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == obligations.split_paid(D("1000.00"), owed, band)

    def test_an_amount_that_is_not_one_is_refused(self) -> None:
        for typed in ("", "0", "-5", "abc", "1.234"):
            with self.subTest(typed=typed):
                response = self._declare(3, typed)

                assert refused(response, to=self._month_url(3), field="dra_health") == (
                    "Enter the amount, such as 830.58."
                )
        assert not ContributionDeclaration.objects.exists()

    def test_the_same_figure_again_leaves_the_recorded_skladki_as_they_were_divided(self) -> None:
        """A setting changed since, chorobowe here, would divide them otherwise: the same figure is
        no new DRA, and moves no deduction."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        self.seller.chorobowe = not self.seller.chorobowe
        self.seller.save()

        self._declare(3)

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_a_first_month_moved_before_the_save_is_the_one_read(self) -> None:
        """Moved to March by a save that took the write lock first: March is kept here then, its DRA
        isn't recorded as filed, and its składki stay as they were divided."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        atomic = transaction.atomic

        @contextlib.contextmanager
        def moved_first() -> Generator[None]:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(YEAR, 3, 1))
            with atomic():
                yield

        with mock.patch.object(views.transaction, "atomic", moved_first):
            response = self._declare(3, "600.00")

        assert refused(response, to=self._month_url(3)) == (
            "Not saved: March's DRA isn't recorded as filed. Reload the page."
        )
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_a_new_figure_the_skladki_cannot_be_divided_again_by_is_refused(self) -> None:
        """With the reliefs not chosen, March's social contributions can't be worked out, so its
        składki would stay split by the figure replaced."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        self.seller.reliefs_chosen = False
        self.seller.save()

        response = self._declare(3, "600.00")

        assert refused(response, to=self._month_url(3)) == (views.UNSPLIT)
        assert ContributionDeclaration.objects.get(seller=self.seller).health == DECLARED
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_clear_where_the_skladki_cannot_be_divided_again_is_refused(self) -> None:
        """With the reliefs not chosen, March's social contributions can't be worked out, so neither
        can the figure its payment would take without its DRA's: the składki would stay split by
        the figure cleared."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        self.seller.reliefs_chosen = False
        self.seller.save()

        response = self.client.post(
            reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3})
        )

        assert refused(response, to=self._month_url(3)) == views.UNCLEARED
        assert ContributionDeclaration.objects.get(seller=self.seller).health == DECLARED
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_a_new_figure_divides_the_recorded_skladki_again(self) -> None:
        """The payment keeps its total, the bank's fact, and is divided by the figure that stands,
        as ZUS divides it by the last DRA it holds."""
        self._declare(3)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None

        self._declare(3, "600.00")

        assert ContributionDeclaration.objects.get(seller=self.seller).health == D("600.00")
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == obligations.split_paid(WHOLE, owed, D("600.00"))
        assert payment.total == WHOLE
        self.assertContains(
            self._month_page(3),
            'action="' + reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}),
        )
        self.assertNotContains(self._month_page(3), "Mark the składki as unpaid first.")

    def test_a_payment_recorded_while_the_month_was_kept_here_is_divided_by_its_figure(self) -> None:
        """Paid here in March at the figure worked out here, then the first month moved to after
        it: the DRA's figure goes in and divides the payment."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(YEAR, 3, 1),
            paid_on=datetime.date(YEAR, 4, 20),
            social=INSURANCES,
            funds=FUNDS,
            health=LOWER_AMOUNT,
        )

        self.assertContains(self._month_page(3), 'id="dra_health"')
        self._declare(3)

        assert ContributionDeclaration.objects.get(seller=self.seller).health == DECLARED
        payment = ContributionPayment.objects.get(seller=self.seller)
        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None
        assert (payment.social, payment.funds, payment.health) == obligations.split_paid(
            SOCIAL_TOTAL + LOWER_AMOUNT, owed, DECLARED
        )
        assert payment.total == SOCIAL_TOTAL + LOWER_AMOUNT

    def test_clear_keeps_a_filing_recorded_here(self) -> None:
        """Filed here in March, then the first month moved to April: clearing the figure keeps the day."""
        filed = datetime.date(YEAR, 4, 10)
        ContributionDeclaration.objects.create(
            seller=self.seller, month=datetime.date(YEAR, 3, 1), filed_on=filed, health=DECLARED
        )

        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        declaration = ContributionDeclaration.objects.get(seller=self.seller)
        assert (declaration.filed_on, declaration.health) == (filed, None)

    def test_a_month_kept_here_is_refused(self) -> None:
        response = self._declare(7)

        assert (
            refused(response, to=self._month_url(7))
            == "Not saved: July's DRA isn't recorded as filed. Reload the page."
        )

    def test_a_month_that_becomes_kept_here_records_its_filing(self) -> None:
        """Entered while handled elsewhere, then the first month moves earlier: Record filing dates it."""
        self._declare(3)
        self.seller.first_month = datetime.date(YEAR, 3, 1)
        self.seller.save()

        assert not self._month(3).is_declared

        self.client.post(
            reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}),
            {"filed_on": datetime.date(YEAR, 4, 10).isoformat(), "health": "600.00"},
        )

        assert self._month(3).dra_filed_on == datetime.date(YEAR, 4, 10)
        # The DRA filed now declares its own figure, not the one entered while it was elsewhere.
        assert self._month(3).health == D("600.00")


class PaymentTests(EarlierTestCase):
    def test_the_skladki_wait_for_the_dras_figure(self) -> None:
        response = self._pay(3, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 4, 20))

        assert refused(response, to=self._month_url(3)) == (
            "Not recorded: enter the składka zdrowotna from the month's DRA."
        )
        assert not ContributionPayment.objects.exists()

    def test_the_skladki_are_recorded_at_what_was_paid_and_split_as_zus_splits_them(self) -> None:
        self._declare(3)

        self.assertContains(self._month_page(3), f'value="{WHOLE}"')

        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.covers, payment.paid_on) == (datetime.date(YEAR, 3, 1), datetime.date(YEAR, 4, 20))
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_they_are_deducted_from_the_month_they_were_paid_in(self) -> None:
        """Art. 11 ust. 1 and 1a: all of the social insurances and half the health, in April."""
        self._issued(4)
        self._declare(3)

        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        assert self._month(4).deductible == INSURANCES + DECLARED / 2
        assert self._schedule().register.social_paid == INSURANCES
        assert self._schedule().register.health_paid == DECLARED

    def test_the_ryczalt_is_not_recorded_on_the_months_page(self) -> None:
        """Joining mid-year's Ryczałt paid stores what those months paid as one total, so the page
        points there and a payment sent from a page drawn before is refused."""
        self._issued(3)

        page = self._month_page(3)
        response = self._pay(3, obligations.Kind.RYCZALT, "4750.00", datetime.date(YEAR, 4, 20))

        self.assertNotContains(page, 'id="ryczalt_amount"')
        self.assertContains(
            page,
            "Before your first month in Work Another Day. Enter what you paid in"
            f' <a href="{reverse("joining_ryczalt", kwargs={"pk": self.seller.pk})}" class="link">Ryczałt paid</a>.',
        )
        assert refused(response, to=self._month_url(3)) == (
            "Not recorded: for months before your first month, enter the ryczałt in Ryczałt paid."
        )
        assert not TaxPayment.objects.exists()

    def test_a_ryczalt_payment_recorded_says_what_was_paid_and_can_be_taken_off(self) -> None:
        """A payment recorded on the month's page stays as it was."""
        TaxPayment.objects.create(
            seller=self.seller, covers=datetime.date(YEAR, 3, 1), paid_on=datetime.date(YEAR, 4, 20), amount=D("120.00")
        )

        response = self._month_page(3)

        self.assertContains(response, f'Paid <span class="money">{money(D("120.00"))}</span> on 20 Apr.')
        self.assertNotContains(response, "New total")
        self.assertContains(response, "Mark as unpaid")
        assert self._schedule().paid == D("120.00")

    def test_an_amount_that_is_not_one_is_refused(self) -> None:
        self._declare(3)

        for typed in ("", "0", "-1", "12,345", "x"):
            with self.subTest(typed=typed):
                response = self._pay(3, obligations.Kind.SKLADKI, typed, datetime.date(YEAR, 4, 20))

                assert refused(response, to=self._month_url(3), field="skladki_amount") == (
                    "Enter the amount paid, such as 1234.56."
                )
        assert not ContributionPayment.objects.exists()

    def test_a_comma_is_taken_for_a_point(self) -> None:
        self._declare(3)

        self._pay(3, obligations.Kind.SKLADKI, "2000,50", datetime.date(YEAR, 4, 20))

        assert ContributionPayment.objects.get(seller=self.seller).total == D("2000.50")

    def test_a_month_kept_here_still_pays_its_own_figure(self) -> None:
        self._issued(7)

        self._pay(7, obligations.Kind.RYCZALT, "1.00", datetime.date(YEAR, 8, 20))

        assert TaxPayment.objects.get(seller=self.seller).amount == self._month(7).tax


class OverviewTests(EarlierTestCase):
    def test_it_says_which_dras_are_missing(self) -> None:
        response = self._page()

        self.assertContains(
            response, "Enter the składka zdrowotna from the DRAs for January, February, March, April, May and June."
        )

    def test_it_states_the_settlement_once_they_are_entered(self) -> None:
        self._declare_all()

        response = self._page()

        provision = self._schedule().health_provision
        assert provision is not None
        self.assertContains(response, money(provision))
        self.assertNotContains(response, "Enter the składka zdrowotna from the DRA")

    def test_it_points_at_the_year_before(self) -> None:
        response = self._page()

        self.assertContains(response, f"ZUS payments for {YEAR - 1} made in {YEAR} are recorded on")
        assert any(link.label == str(YEAR - 1) for link in response.context["year_links"])


class YearBeforeTestCase(EarlierTestCase):
    def setUp(self) -> None:
        super().setUp()

        SocialContributionYear.objects.update_or_create(
            year=YEAR - 1,
            defaults={
                "minimum_wage": MINIMUM_WAGE,
                "minimum_wage_from_july": None,
                "forecast_average_wage": FORECAST_WAGE,
            },
        )

    def _url(self, name: str) -> str:
        return reverse(name, kwargs={"pk": self.seller.pk, "year": YEAR - 1})

    def _december(self, amount: str = "2300.00", health: str = "500.00", paid_on: datetime.date | None = None):  # noqa: ANN202
        return self.client.post(
            self._url("december_record"),
            {
                "paid_on": (paid_on or datetime.date(YEAR, 1, 20)).isoformat(),
                "amount": amount,
                "health": health,
            },
        )


class YearBeforeTests(YearBeforeTestCase):
    def test_its_overview_offers_both_payments(self) -> None:
        response = self._page(YEAR - 1)

        self.assertContains(response, f"Paid in {YEAR}")
        self.assertContains(response, 'data-opens="december-dialog"')
        self.assertContains(response, 'data-opens="settlement-dialog"')
        self.assertContains(response, 'id="settled_amount"')

    def test_a_year_kept_here_offers_neither(self) -> None:
        self.seller.first_month = None
        self.seller.save()

        response = self._page(YEAR - 1)

        self.assertNotContains(response, f"Paid in {YEAR}")
        self.assertNotContains(response, 'id="settled_amount"')

    def test_decembers_skladki_are_split_and_deducted_in_january(self) -> None:
        owed = contributions.social(self.seller, YEAR - 1, 12)
        assert owed is not None
        whole = owed.total + D("500.00")
        self._issued(1)

        self._december(str(whole))

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert payment.covers == datetime.date(YEAR - 1, 12, 1)
        assert (payment.social, payment.funds, payment.health) == (owed.insurances, owed.funds, D("500.00"))
        assert self._month(1).deductible == owed.insurances + D("250.00")
        self.assertContains(self._page(YEAR - 1), f'Paid <span class="money">{money(whole)}</span> on 20 Jan {YEAR}.')

    def test_december_paid_in_its_own_year_is_refused(self) -> None:
        response = self._december(paid_on=datetime.date(YEAR - 1, 12, 28))

        assert refused(response, to=self._year_url(YEAR - 1), field="december_paid_on") == (
            f"Enter a date from 1 January {YEAR} to today."
        )

    def test_december_paid_in_its_own_year_is_said_to_be_and_left_as_it_is(self) -> None:
        """Recorded on December's month page while that December was kept here, before the first
        month moved on: it is not paid in the year after, so the card neither lists it
        as paid then nor offers to record or take it off, and Mark as unpaid sent anyway keeps it."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(YEAR - 1, 12, 1),
            paid_on=datetime.date(YEAR - 1, 12, 28),
            social=D("1000.00"),
            health=D("500.00"),
        )

        response = self._page(YEAR - 1)
        self.client.post(self._url("december_remove"))

        self.assertContains(response, f"Paid in December {YEAR - 1}.")
        self.assertNotContains(response, f"28 Dec {YEAR - 1}")
        self.assertNotContains(response, "Mark as unpaid")
        self.assertNotContains(response, 'data-opens="december-dialog"')
        self.assertNotContains(response, 'id="december-dialog"')
        assert ContributionPayment.objects.exists()

    def test_december_under_wakacje_skladkowe_is_all_health(self) -> None:
        response = self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "health": "", "holiday": "1"},
        )

        assert response["Location"] == self._year_url(YEAR - 1)
        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.social, payment.funds, payment.health) == (D(0), D(0), D("500.00"))
        # Recorded as a month page records the grant, which December's social contributions follow.
        assert ContributionHoliday.objects.get(seller=self.seller).month == datetime.date(YEAR - 1, 12, 1)
        owed = contributions.social(self.seller, YEAR - 1, 12)
        assert owed is not None
        assert owed.exempt

    def test_december_under_wakacje_skladkowe_needs_no_social_bases(self) -> None:
        SocialContributionYear.objects.filter(year=YEAR - 1).delete()

        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        assert ContributionPayment.objects.get(seller=self.seller).health == D("500.00")

    def test_december_that_could_not_be_under_wakacje_skladkowe_is_refused(self) -> None:
        """Started in mid-December: no składki społeczne were owed two months before."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 12, 15)
        self.seller.save()

        response = self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        assert refused(response, to=self._year_url(YEAR - 1)).startswith(
            "Not recorded: wakacje składkowe need składki społeczne owed two months before."
        )
        assert not ContributionPayment.objects.exists()

    def test_a_refused_december_keeps_the_wakacje_tick(self) -> None:
        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR - 1, 12, 1).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        response = self._page(YEAR - 1)

        self.assertContains(response, 'name="holiday" value="1" checked>')

    def test_december_needs_its_dras_figure(self) -> None:
        response = self._december(health="")

        assert refused(response, to=self._year_url(YEAR - 1), field="december_health") == (
            "Enter the amount, such as 830.58."
        )

    def test_december_is_recorded_once(self) -> None:
        self._december()

        response = self._december()

        assert (
            refused(response, to=self._year_url(YEAR - 1))
            == f"Not recorded: December {YEAR - 1}'s składki are already recorded. Reload the page."
        )
        assert ContributionPayment.objects.count() == 1

    def test_december_is_taken_off_again(self) -> None:
        self._december()

        self.client.post(self._url("december_remove"))

        assert not ContributionPayment.objects.exists()

    def test_a_grant_recorded_on_decembers_month_page_stays(self) -> None:
        """Recorded while December was a month kept here, before the first month moved on."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR - 1, 12, 1))
        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )
        assert not ContributionHoliday.objects.get().with_december_payment

        self.client.post(self._url("december_remove"))

        assert not ContributionPayment.objects.exists()
        assert ContributionHoliday.objects.get().month == datetime.date(YEAR - 1, 12, 1)

    def test_december_under_wakacje_skladkowe_is_refused_with_another_month_taken_that_year(self) -> None:
        """One month a calendar year, as a month page refuses a second."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR - 1, 11, 1))

        response = self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        assert refused(response, to=self._year_url(YEAR - 1)) == (
            "Not recorded: wakacje składkowe already taken in November. You can take one month a year."
        )
        assert not ContributionPayment.objects.exists()
        assert ContributionHoliday.objects.count() == 1

    def test_december_is_taken_off_for_the_first_month_read_under_the_lock(self) -> None:
        """Moved to December's year by a save that took the write lock first: that year is no longer
        the year before, and its December is a month with a page of its own."""
        self._december()
        atomic = transaction.atomic

        @contextlib.contextmanager
        def moved_first() -> Generator[None]:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(YEAR - 1, 6, 1))
            with atomic():
                yield

        with mock.patch.object(views.transaction, "atomic", moved_first):
            self.client.post(self._url("december_remove"))

        assert ContributionPayment.objects.exists()

    def test_december_under_wakacje_skladkowe_is_taken_off_with_its_grant(self) -> None:
        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        self.client.post(self._url("december_remove"))

        assert not ContributionPayment.objects.exists()
        assert not ContributionHoliday.objects.exists()

    def test_a_year_kept_here_refuses_it(self) -> None:
        self.seller.first_month = None
        self.seller.save()

        response = self._december()

        assert refused(response, to=self._year_url(YEAR - 1)) == (
            "Not recorded: your business start date or first month changed. Reload the page."
        )

    def test_its_settlement_is_recorded_at_what_was_paid(self) -> None:
        self.client.post(
            self._url("settlement_record"),
            {"settled_on": datetime.date(YEAR, 5, 20).isoformat(), "amount": "1234.56"},
        )

        payment = ContributionPayment.objects.get(seller=self.seller)
        assert (payment.settles_year, payment.health) == (YEAR - 1, D("1234.56"))
        assert self._schedule().register.health_paid == D("1234.56")

    def test_its_settlement_paid_in_two_parts_states_both(self) -> None:
        """Recorded so while it was a year kept here, whose settlement rose after it was paid."""
        for day, health in ((20, "1000.00"), (30, "234.56")):
            ContributionPayment.objects.create(
                seller=self.seller, settles_year=YEAR - 1, paid_on=datetime.date(YEAR, 5, day), health=D(health)
            )

        page = self._page(YEAR - 1)
        self.assertContains(page, f'Paid <span class="money">{money(D("1000.00"))}</span> on 20 May {YEAR}.')
        self.assertContains(page, f'Paid <span class="money">{money(D("234.56"))}</span> on 30 May {YEAR}.')

    def test_its_settlement_needs_an_amount(self) -> None:
        response = self.client.post(
            self._url("settlement_record"), {"settled_on": datetime.date(YEAR, 5, 20).isoformat(), "amount": ""}
        )

        assert refused(response, to=self._year_url(YEAR - 1), field="settled_amount") == (
            "Enter the amount paid, such as 1234.56."
        )


class ReliefsNotChosenTests(YearBeforeTestCase):
    """Reliefs the setup wizard left for later: the months before the first month have no
    składki społeczne to divide a payment by either, and say why."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.reliefs_chosen = False
        self.seller.save()

    def test_a_month_before_the_first_gives_the_reason_on_its_transfer(self) -> None:
        self._declare(3)

        response = self._month_page(3)

        self.assertContains(response, obligations.NO_RELIEFS.replace("'", "&#x27;"))
        # The ryczałt's step alone still says so.
        self.assertContains(response, "Before your first month in Work Another Day.", count=1)

    def test_decembers_skladki_are_not_offered_and_are_refused(self) -> None:
        """With or without wakacje składkowe, which a month under ulga na start cannot be under."""
        response = self._page(YEAR - 1)

        self.assertNotContains(response, 'data-opens="december-dialog"')
        self.assertContains(response, "Choose your ZUS reliefs on")

        for holiday in ({}, {"holiday": "1"}):
            with self.subTest(holiday):
                response = self.client.post(
                    self._url("december_record"),
                    {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "2300.00", "health": "500.00"}
                    | holiday,
                )

                assert refused(response, to=self._year_url(YEAR - 1)) == (
                    "Not recorded: choose your ZUS reliefs on the seller's page."
                )
                assert not ContributionPayment.objects.exists()


class ReliefsNotChosenMcpTests(CallerMixin, EarlierTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.seller.reliefs_chosen = False
        self.seller.save()
        self.authorise()

    def test_the_seller_and_its_year_say_the_reliefs_are_missing(self) -> None:
        (seller,) = self.found("list_sellers")["sellers"]
        year = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert seller["reliefs_chosen"] is False
        assert seller["missing_for_contributions"] == ["the ZUS reliefs"]
        assert seller["contribution_sequence"] == ""
        assert year["social_monthly"] is None


class ExportTests(EarlierTestCase):
    def test_the_dras_figure_is_exported(self) -> None:
        self._declare(3)

        with zipfile.ZipFile(export.archive(self.user)) as archive:
            records = json.loads(archive.read("records.json"))

        (declaration,) = records["sellers"][0]["contribution_declarations"]
        written = ContributionDeclaration.objects.get(seller=self.seller).created_at
        assert datetime.datetime.fromisoformat(declaration.pop("created_at")) == written
        assert declaration == {
            "month": f"{YEAR}-03-01",
            "filed_on": None,
            "health": str(DECLARED),
            "worked_out": False,
            "revenue": None,
        }


class McpTests(CallerMixin, EarlierTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_the_year_says_why_it_has_no_settlement(self) -> None:
        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["health_monthly"] is None
        assert found["health_provision"] is None
        assert found["health_unknown_because"].startswith("Enter the składka zdrowotna from the DRAs for January")

    def test_a_month_states_what_its_dra_declared(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=DECLARED)

        found = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert found["health_declared"] == str(DECLARED)
        assert found["health"] == str(DECLARED)
        assert found["contributions_total"] == str(WHOLE)

    def test_a_month_kept_here_states_its_dras_figure_beside_the_one_worked_out(self) -> None:
        """Filed here at a figure the band has since moved past: a corrected DRA may be due."""
        ContributionDeclaration.objects.create(
            seller=self.seller, month=datetime.date(YEAR, 7, 1), filed_on=datetime.date(YEAR, 8, 10), health=DECLARED
        )

        july = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 7})
        march = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert july["health_declared"] == str(DECLARED)
        assert july["health"] == str(DECLARED)
        assert july["health_worked_out"] == str(self._month(7).health_worked_out)
        assert july["health_worked_out"] != str(DECLARED)
        assert march["health_worked_out"] is None
