"""What falls due month by month, the day it falls due, and where the health contribution lands.

The dates are law rather than convention: the 20th for both monthly payments, and art. 12 § 5
Ordynacji podatkowej moving one off a Saturday or a day off work. The health contribution is
the part worth computing, because the annual settlement recomputes a whole year at the band the
year's total revenue lands in, and the difference is a lump sum somebody has to have kept.
"""

from __future__ import annotations

import calendar
import datetime
import decimal
import re
from unittest import TestCase as PlainTestCase
from unittest import mock

import lxml.html
import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from lxml import etree

from wad import contributions, dra, dra_import, ewidencja, joining, nrb, obligations, tax_payments
from wad.calendar_utils import today_in_poland
from wad.models import (
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    Filing,
    HealthContributionYear,
    Invoice,
    RegisterEntry,
    SocialContributionYear,
    TaxPayment,
    TaxReturn,
    ZusRegistration,
)
from wad.schema import SchemaValidationError
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.factories import enter_revenue, give_admin_access, store_correction, store_invoice
from wad.tests.http import no_network
from wad.tests.pages import marked_terms, refused
from wad.tests.taxpayer import YEAR, TaxpayerTestCase

D = decimal.Decimal

# The first year a JPK_EWP is listed for, which the tests of the file's date read, and the
# file's row under After the year (the tab beside it is named the same).
FILED_YEAR = obligations.JPK_EWP_FROM
# While it runs, its date is listed whatever its register holds.
IN_FILED_YEAR = datetime.date(FILED_YEAR, 12, 1)
FILE_ROW = '<span class="text-sm font-semibold">JPK_EWP</span>'

# The bases ZUS published for 2026, which are 60, 100 and 180 percent of 9 228.64 PLN. Entered
# per test rather than relied on from the migration, so what these tests assert does not move
# with the calendar.
LOWER = D("5537.18")
MIDDLE = D("9228.64")
UPPER = D("16611.55")

# 9% of each of them, which is what a month of each band costs.
LOWER_AMOUNT = D("498.35")
MIDDLE_AMOUNT = D("830.58")
UPPER_AMOUNT = D("1495.04")

# What twelve months at each of the lower two settle at: 9% of the year's base, 12 x the band's
# share of 9 228.64 (66 446.21 and 110 743.68), rounded once rather than twelve monthly amounts.
LOWER_YEAR = D("5980.16")
MIDDLE_YEAR = D("9966.93")

# The wages ZUS's 2026 social bases come from, entered here for the same reason, and what a
# month of full contributions comes to on them without chorobowe.
MINIMUM_WAGE = D("4806.00")
FORECAST_WAGE = D("9420.00")
SOCIAL_TOTAL = D("1788.29")
# FP and FS within it, 2.45% of the full base, which no deduction takes.
FUNDS = D("138.47")
INSURANCES = SOCIAL_TOTAL - FUNDS


class WorkingDayTests(PlainTestCase):
    """Art. 12 § 5: a term whose last day is a Saturday or a day off ends on the next one that
    is neither."""

    def test_a_working_day_is_left_where_it_is(self) -> None:
        assert obligations.working_day(datetime.date(2026, 10, 20), set()) == datetime.date(2026, 10, 20)

    def test_a_saturday_moves_to_the_monday(self) -> None:
        """20 February 2027, the deadline for changing the form of taxation, is a Saturday."""
        assert obligations.working_day(datetime.date(2027, 2, 20), set()) == datetime.date(2027, 2, 22)

    def test_a_holiday_on_a_working_day_moves_the_deadline(self) -> None:
        assert obligations.working_day(
            datetime.date(2026, 11, 20),
            {datetime.date(2026, 11, 20)},
        ) == datetime.date(2026, 11, 23)

    def test_a_run_of_weekend_and_holidays_is_stepped_over(self) -> None:
        """30 April 2028 is a Sunday, 1 May a holiday and 3 May another, so PIT-28 lands on 2 May."""
        holidays = {datetime.date(2028, 5, 1), datetime.date(2028, 5, 3)}

        assert obligations.working_day(datetime.date(2028, 4, 30), holidays) == datetime.date(2028, 5, 2)


def enter_bases(year: int) -> None:
    """Enter 2026's figures as a year's contribution bases.

    Replaced rather than added: the migration enters the years already published, and which of
    them a year under test is depends on when the suite is run.
    """
    HealthContributionYear.objects.update_or_create(
        year=year,
        defaults={"lower_base": LOWER, "middle_base": MIDDLE, "upper_base": UPPER},
    )
    SocialContributionYear.objects.update_or_create(
        year=year,
        defaults={
            "minimum_wage": MINIMUM_WAGE,
            "minimum_wage_from_july": None,
            "forecast_average_wage": FORECAST_WAGE,
        },
    )


class ScheduleTestCase(TaxpayerTestCase):
    """The taxpayer of the register, with the year's published bases entered."""

    def setUp(self) -> None:
        super().setUp()

        enter_bases(YEAR)

    def _schedule(
        self,
        holidays: set[datetime.date] | None = None,
        today: datetime.date | None = None,
    ) -> obligations.Schedule:
        """The year under test, read on a named day where the day matters.

        Only the wakacje application, the last day to correct a DRA and what a filed PIT-28 settles
        read it, and the year under test is one that is over, so a schedule that did not name the
        day would state no application at all.
        """
        return obligations.schedule(self.seller, YEAR, holidays or set(), today=today or datetime.date(YEAR, 1, 1))

    def _month(self, month: int, today: datetime.date | None = None) -> obligations.Month:
        """The schedule's entry for one month of the year.

        Found by its number rather than by its place in the list: the schedule runs from the
        month the business started, which is not the month the first invoice was raised.
        """
        return next(each for each in self._schedule(today=today).months if each.month == month)

    def _paid_zus(self, on: datetime.date, *, social: str = "0", health: str = "0") -> None:
        ContributionPayment.objects.create(seller=self.seller, paid_on=on, social=D(social), health=D(health))

    def _paid_ryczalt(self, covers: datetime.date, amount: str, *, on: datetime.date | None = None) -> None:
        """A ryczalt payment for a month, made on the 20th of the month after it by default."""
        year, month = (covers.year + 1, 1) if covers.month == 12 else (covers.year, covers.month + 1)

        TaxPayment.objects.create(
            seller=self.seller,
            covers=covers,
            paid_on=on or datetime.date(year, month, 20),
            amount=D(amount),
        )

    def _settles(
        self,
        covers: datetime.date,
        *,
        social: str = str(SOCIAL_TOTAL),
        health: str = str(LOWER_AMOUNT),
        on: datetime.date | None = None,
    ) -> None:
        """A contribution payment recorded against the month whose DRA it settles."""
        year, month = (covers.year + 1, 1) if covers.month == 12 else (covers.year, covers.month + 1)

        ContributionPayment.objects.create(
            seller=self.seller,
            covers=covers,
            paid_on=on or datetime.date(year, month, 20),
            social=D(social),
            health=D(health),
        )

    def _declares(self, covers: datetime.date) -> None:
        """The month's DRA recorded as filed, on the 5th of the month after it."""
        year, month = (covers.year + 1, 1) if covers.month == 12 else (covers.year, covers.month + 1)

        ContributionDeclaration.objects.create(seller=self.seller, month=covers, filed_on=datetime.date(year, month, 5))


class MonthlyTaxTests(ScheduleTestCase):
    def test_a_month_owes_twelve_percent_of_its_revenue(self) -> None:
        self._issued(3)

        march = self._month(3)

        assert march.month == 3
        assert march.revenue == D("40000.00")
        assert march.taxable == D("40000.00")
        assert march.tax == D(4800)

    def test_the_tax_is_rounded_to_whole_zlote(self) -> None:
        """Art. 63 § 1 Ordynacji podatkowej, halves upward: 502.50 becomes 503."""
        self._issued(3, mid="4.1875", days="1")

        assert self._month(3).tax == D(503)

    def test_a_month_before_the_business_started_is_not_listed(self) -> None:
        """The year runs from the month it started, which owes nothing before it existed."""
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()
        self._issued(9)

        schedule = self._schedule()

        assert [each.month for each in schedule.months] == [9, 10, 11, 12]

    def test_a_year_after_the_one_it_started_in_runs_from_january(self) -> None:
        """Those months are insured months whether or not anything was billed in them, and the
        first invoice of the year falling in September does not move the start."""
        self._issued(9)

        assert self._schedule().months[0].month == 1

    def test_a_year_with_nothing_issued_still_owes_its_contributions(self) -> None:
        """No revenue is no ryczalt, and no relief whatever from the health contribution: a
        month is insured because the business was carried on in it, not because it billed."""
        schedule = self._schedule()

        assert [each.month for each in schedule.months] == list(range(1, 13))
        assert all(each.revenue == D(0) for each in schedule.months)
        assert all(each.health == LOWER_AMOUNT for each in schedule.months)

    def test_the_months_run_to_december_whether_or_not_they_earn(self) -> None:
        """The DRA is monthly on ryczalt regardless, so an empty month still has a date."""
        self._issued(11)

        december = self._schedule().months[-1]

        assert december.month == 12
        assert december.revenue == D(0)
        assert december.tax == D(0)

    def test_a_year_at_two_rates_taxes_each_month_at_its_own(self) -> None:
        """12% of 40 000 in March, and 8.5% of 40 000 in April."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        schedule = self._schedule()

        assert schedule.rate is None
        assert [self._month(number).tax for number in (3, 4, 5)] == [D(4800), D(3400), D(0)]
        assert schedule.tax == schedule.annual_tax == D(8200)

    def test_a_month_at_two_rates_splits_its_deductions_by_its_revenue(self) -> None:
        """40 000 at 12% and 40 000 at 8.5% take half of 2 000 each: 39 000 of both is taxed, at
        4 680 and 3 315."""
        self._issued(3)
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=datetime.date(YEAR, 3, 31),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D("40000.00"),
            rate=D("8.50"),
        )
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 3, 20), social=D("2000.00"), health=D(0)
        )

        march = self._month(3)

        assert [share.deducted for share in march.by_rate] == [D("1000.00"), D("1000.00")]
        assert (march.base, march.tax) == (D(78000), D(7995))

    def test_a_price_cut_is_carried_to_the_next_revenue_at_its_own_rate(self) -> None:
        """50 000 off March's invoice at 12%, agreed in April, which has 40 000 at 8.5%: April pays
        its 3 400 in full, and May's 40 000 at 12% is used up."""
        march = self._issued(3, days="20")
        store_correction(
            march, "-50000.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, 4, 10)
        )
        self._issued(5)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        april, may, june = (self._month(number) for number in (4, 5, 6))

        assert (april.tax, april.cut_left) == (D(3400), D("50000.00"))
        assert (may.cut, may.cut_left, may.tax) == (D("40000.00"), D("10000.00"), D(0))
        assert june.cut_left == D("10000.00")


class DeductionTests(ScheduleTestCase):
    def test_contributions_come_off_revenue_social_in_full_and_health_at_half(self) -> None:
        """Art. 11 ust. 1 and ust. 1a."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 3, 20), social="1600.00", health="900.00")

        march = self._month(3)

        assert march.deducted == D("2050.00")
        assert march.taxable == D("37950.00")
        assert march.tax == D(4554)

    def test_the_base_is_rounded_before_the_rate_is_applied(self) -> None:
        """Art. 63 § 1 rounds the base as well as the tax: 4 170.83 rounds to 4 171, whose 12%
        rounds to 501, where 12% of the unrounded base would have rounded to 500."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 3, 20), social="35829.17")

        march = self._month(3)

        assert march.taxable == D("4170.83")
        assert march.base == D("4171.00")
        assert march.tax == D(501)

    def test_a_payment_made_before_the_revenue_is_still_deducted_from_it(self) -> None:
        """What a year deducts is what was paid during it, so an earlier month does not lose it."""
        self._paid_zus(datetime.date(YEAR, 2, 20), social="1000.00")
        self._issued(3)

        assert self._month(3).deducted == D("1000.00")

    def test_what_a_month_cannot_use_stays_available_to_the_next(self) -> None:
        """A month cannot deduct into a loss: ryczalt is a tax on revenue."""
        self._paid_zus(datetime.date(YEAR, 3, 20), social="50000.00")
        self._issued(3)
        self._issued(4)

        march, april = self._month(3), self._month(4)

        assert march.deducted == D("40000.00")
        assert march.taxable == D(0)
        assert march.tax == D(0)
        assert april.deducted == D("10000.00")

    def test_a_month_names_the_payment_it_deducts(self) -> None:
        """A single source deducted in full goes without its amount, which is the deduction's."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 3, 20), health="900.00")

        march = self._month(3)

        assert march.deductible == D("450.00")
        assert march.carried_out == D(0)
        assert march.deduction_sources == ((None, "from payments in March"),)

    def test_what_a_month_cannot_use_is_named_with_the_month_it_moves_to(self) -> None:
        """March takes 40 000 of the 50 000 paid in it; April takes the rest, from March."""
        self._paid_zus(datetime.date(YEAR, 3, 20), social="50000.00")
        self._issued(3)
        self._issued(4)

        march, april = self._month(3), self._month(4)

        assert march.carried_out == D("10000.00")
        assert march.deduction_sources == (
            (None, "from payments in March"),
            (D("10000.00"), "moves to April"),
        )
        assert april.carried_in == D("10000.00")
        assert april.carried_out == D(0)
        assert april.deduction_sources == ((None, "from March"),)

    def test_a_month_deducting_from_two_sources_names_both(self) -> None:
        """What March left and what April paid, each with its amount, as neither is the whole."""
        self._paid_zus(datetime.date(YEAR, 3, 20), social="50000.00")
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 4, 20), social="1000.00")
        self._issued(4)

        april = self._month(4)

        assert april.deducted == D("11000.00")
        assert april.deduction_sources == (
            (D("10000.00"), "from March"),
            (D("1000.00"), "from payments in April"),
        )

    def test_what_december_cannot_use_is_left_for_the_pit28(self) -> None:
        """No month follows it in the year, and the PIT-28 deducts the year's składki from the
        whole year's przychód, so what December cannot take still comes off there."""
        self._paid_zus(datetime.date(YEAR, 12, 20), health="900.00")

        december = self._month(12)

        assert december.deducted == D(0)
        assert december.deduction_sources == (
            (None, "from payments in December"),
            (D("450.00"), "left for the PIT-28"),
        )

    def test_a_payment_before_the_first_month_is_carried_into_it(self) -> None:
        """The schedule starts with the business, in September, and a payment made in August is
        deducted from September all the same, named as paid before it."""
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()
        self._paid_zus(datetime.date(YEAR, 8, 20), health="900.00")
        self._paid_zus(datetime.date(YEAR, 9, 20), health="400.00")
        self._issued(9)

        september = self._month(9)

        assert (september.carried_in, september.deductible, september.deducted) == (
            D("450.00"),
            D("200.00"),
            D("650.00"),
        )
        assert september.deduction_sources == (
            (D("450.00"), "from payments before September"),
            (D("200.00"), "from payments in September"),
        )

    def test_a_month_with_nothing_to_deduct_names_nothing(self) -> None:
        self._issued(3)

        assert self._month(3).deduction_sources == ()

    def test_a_month_holds_the_register_entries_its_revenue_adds_up(self) -> None:
        """An exchange difference is revenue of the month the money landed in, so May has
        revenue though nothing was invoiced for it."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        march, april, may = self._month(3), self._month(4), self._month(5)

        assert [entry.document for entry in march.revenue_entries] == [record.number]
        assert april.revenue_entries == ()
        assert [entry.kind for entry in may.revenue_entries] == [ewidencja.EntryKind.DIFFERENCE]
        assert may.revenue == sum(entry.amount for entry in may.revenue_entries)

    def test_a_negative_month_pays_nothing_and_carries_nothing_into_the_next(self) -> None:
        """Ryczalt is not cumulative across months, so the unused part waits for the return."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "3.9000")
        self._issued(6)

        may, june = (each for each in self._schedule().months if each.month in (5, 6))

        assert may.revenue == D("-1000.00")
        assert may.taxable == D(0)
        assert may.tax == D(0)
        assert june.tax == D(4800)


class PriceCutTests(ScheduleTestCase):
    """Art. 6 ust. 1e of the ryczalt act: a price cut larger than the month's revenue is taken off
    the months after it. An invoice here is 40 000.00 PLN, whose ryczalt at 12% is 4 800."""

    def _cut(self, invoice: Invoice, pln: str, month: int) -> None:
        store_correction(
            invoice, pln, cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, month, 10)
        )

    def test_a_cut_is_taken_off_the_months_after_it_until_nothing_is_left(self) -> None:
        """70 000.00 agreed in April, which has no invoice: 40 000.00 of it comes off May and the
        other 30 000.00 off June, whose tax is 12% of 10 000."""
        march = self._issued(3, days="20")
        self._cut(march, "-70000.00", 4)
        self._issued(5)
        self._issued(6)

        april, may, june, july = (self._month(number) for number in (4, 5, 6, 7))

        assert [(each.revenue, each.cut, each.cut_left, each.tax) for each in (april, may, june, july)] == [
            (D("-70000.00"), D(0), D("70000.00"), D(0)),
            (D("40000.00"), D("40000.00"), D("30000.00"), D(0)),
            (D("40000.00"), D("30000.00"), D(0), D(1200)),
            (D(0), D(0), D(0), D(0)),
        ]
        assert april.cut_sources == ((D("70000.00"), "moves to May"),)
        assert may.cut_sources == ((D("70000.00"), "from April"), (D("30000.00"), "moves to June"))
        assert june.cut_sources == ((None, "from May"),)
        assert july.cut_sources == ()

    def test_the_months_then_come_to_the_year_s_tax(self) -> None:
        self._cut(self._issued(3, days="20"), "-70000.00", 4)
        self._issued(5)
        self._issued(6)

        year = self._schedule()

        assert year.tax == year.annual_tax == D(10800)

    def test_a_cut_smaller_than_the_month_s_revenue_leaves_nothing(self) -> None:
        self._cut(self._issued(3), "-10000.00", 4)
        self._issued(4)

        april, may = self._month(4), self._month(5)

        assert (april.revenue, april.tax) == (D("30000.00"), D(3600))
        assert (april.cut, april.cut_left, may.cut) == (D(0), D(0), D(0))

    def test_an_exchange_loss_beside_a_cut_is_not_carried_over(self) -> None:
        """May has a cut of 15 000.00 and an exchange loss of 1 000.00 with no invoice. Only the cut
        moves to June: 12% of 40 000 less 15 000."""
        march = self._issued(3, mid="4.0000")
        self._paid(march, datetime.date(YEAR, 5, 20), "3.9000")
        self._cut(self._issued(4), "-15000.00", 5)
        self._issued(6)

        may, june = self._month(5), self._month(6)

        assert (may.revenue, may.tax, may.cut_left) == (D("-16000.00"), D(0), D("15000.00"))
        assert (june.cut, june.taxable, june.tax) == (D("15000.00"), D("25000.00"), D(3000))

    def test_a_cut_is_compared_with_the_revenue_before_an_exchange_loss(self) -> None:
        """May's invoice takes the whole cut of 40 000.00, so the loss of 1 000.00 beside them
        leaves nothing to carry."""
        march = self._issued(3, mid="4.0000")
        self._cut(self._issued(4), "-40000.00", 5)
        self._issued(5)
        self._paid(march, datetime.date(YEAR, 5, 20), "3.9000")
        self._issued(6)

        may, june = self._month(5), self._month(6)

        assert (may.revenue, may.taxable, may.cut_left) == (D("-1000.00"), D(0), D(0))
        assert (june.cut, june.tax) == (D(0), D(4800))

    def test_an_exchange_loss_comes_off_what_a_carried_cut_leaves(self) -> None:
        """June has 40 000.00, less 15 000.00 carried over and a loss of 1 000.00: 12% of 24 000."""
        march = self._issued(3, mid="4.0000")
        self._cut(self._issued(4), "-15000.00", 5)
        self._issued(6)
        self._paid(march, datetime.date(YEAR, 6, 20), "3.9000")

        june = self._month(6)

        assert (june.revenue, june.cut, june.taxable, june.tax) == (
            D("39000.00"),
            D("15000.00"),
            D("24000.00"),
            D(2880),
        )

    def test_the_contributions_come_off_what_the_cut_leaves(self) -> None:
        """June's 40 000.00 less 35 000.00 takes 5 000.00 of the 6 000.00 paid; July gets the rest."""
        self._cut(self._issued(4), "-35000.00", 5)
        self._issued(6)
        self._paid_zus(datetime.date(YEAR, 6, 20), social="6000.00")

        june = self._month(6)

        assert (june.cut, june.deducted, june.carried_out, june.tax) == (
            D("35000.00"),
            D("5000.00"),
            D("1000.00"),
            D(0),
        )

    def test_what_december_cannot_take_is_left_for_the_pit28(self) -> None:
        """The PIT-28 takes the whole cut off the year's revenue: 12% of 40 000 less 10 000."""
        self._cut(self._issued(3), "-10000.00", 12)

        year = self._schedule()
        december = year.months[-1]

        assert (december.cut_left, december.tax) == (D("10000.00"), D(0))
        assert december.cut_sources == ((D("10000.00"), "left for the PIT-28"),)
        assert (year.tax, year.annual_tax) == (D(4800), D(3600))

    def test_the_health_band_follows_the_revenue_before_the_cut_is_moved(self) -> None:
        """The band's running revenue takes the whole cut in the cut's own month."""
        self._cut(self._issued(3, days="20"), "-70000.00", 4)
        self._issued(5)

        assert [self._month(number).cumulative for number in (3, 4, 5)] == [
            D("80000.00"),
            D("10000.00"),
            D("50000.00"),
        ]


class PaymentDateTests(ScheduleTestCase):
    def test_a_month_falls_due_on_the_twentieth_of_the_month_after_it(self) -> None:
        self._issued(3)

        assert self._month(3).due_on == obligations.working_day(datetime.date(YEAR, 4, 20), set())

    def test_december_falls_due_on_the_twentieth_of_january(self) -> None:
        """Art. 21 ust. 1 as in force. The biznes.gov.pl help text still says otherwise."""
        self._issued(12)

        assert self._schedule().months[-1].due_on == obligations.working_day(
            datetime.date(YEAR + 1, 1, 20),
            set(),
        )

    def test_a_deadline_never_lands_on_a_day_off(self) -> None:
        self._issued(1)
        holidays = {datetime.date(YEAR, month_number, 20) for month_number in range(1, 13)}

        for each in self._schedule(holidays).months:
            assert each.due_on.weekday() < 5
            assert each.due_on not in holidays
            assert each.due_on >= datetime.date(YEAR, 1, 20)


class HealthBracketTests(ScheduleTestCase):
    def test_the_monthly_amount_is_nine_percent_of_the_base(self) -> None:
        """Art. 79 ust. 1."""
        self._issued(1)

        bands = self._schedule().brackets

        assert [band.share for band in bands] == [60, 100, 180]
        assert [band.amount for band in bands] == [LOWER_AMOUNT, MIDDLE_AMOUNT, UPPER_AMOUNT]

    def test_each_band_s_base_is_the_one_stored(self) -> None:
        """Worked out from the wage, as the bases page and the fake's DRAs read them stored."""
        stored = HealthContributionYear.objects.get(year=YEAR)

        assert [band.base for band in obligations.brackets_for(YEAR)] == [
            stored.lower_base,
            stored.middle_base,
            stored.upper_base,
        ]

    def test_the_band_follows_revenue_accumulated_from_the_start_of_the_year(self) -> None:
        """January and February together pass the first threshold."""
        self._issued(1)
        self._issued(2)

        january, february = self._schedule().months[:2]

        assert january.health == LOWER_AMOUNT
        assert february.cumulative == D("80000.00")
        assert february.health == MIDDLE_AMOUNT

    def test_a_threshold_has_to_be_exceeded_rather_than_reached(self) -> None:
        """Art. 81 ust. 2f: the lower base holds while revenue has not exceeded 60 000."""
        self._issued(1, mid="6.0000")

        schedule = self._schedule()

        assert schedule.bracket_revenue == obligations.FIRST_THRESHOLD
        assert schedule.bracket == schedule.brackets[0]

    def test_the_band_does_not_step_back_down(self) -> None:
        """A negative exchange difference can take the total back under a threshold crossed."""
        record = self._issued(1)
        self._issued(2)
        self._paid(record, datetime.date(YEAR, 3, 20), "1.9000")

        schedule = self._schedule()
        march = schedule.months[2]

        assert march.cumulative == D("59000.00")
        assert march.health == MIDDLE_AMOUNT

    def test_social_contributions_paid_come_off_the_revenue_the_band_is_read_from(self) -> None:
        """Art. 81 ust. 2g: 2 000 paid takes 61 000 back under the threshold."""
        self._issued(1, mid="6.1000")
        self._paid_zus(datetime.date(YEAR, 1, 20), social="2000.00")

        schedule = self._schedule()

        assert schedule.bracket_revenue == D("59000.00")
        assert schedule.bracket == schedule.brackets[0]

    def test_a_contribution_paid_before_the_first_revenue_still_counts(self) -> None:
        """The months a year lists start at its first revenue, and a payment made earlier in
        the year is not lost by falling outside them."""
        self._paid_zus(datetime.date(YEAR, 1, 20), social="2000.00")
        self._issued(3, mid="6.1000")

        assert self._schedule().bracket_revenue == D("59000.00")

    def test_the_distance_to_the_next_threshold_is_stated(self) -> None:
        self._issued(1)

        schedule = self._schedule()

        assert schedule.next_bracket == schedule.brackets[1]
        assert schedule.to_next_threshold == D("20000.00")

    def test_the_top_band_has_nothing_above_it(self) -> None:
        for number in range(1, 9):
            self._issued(number, mid="10.0000")

        schedule = self._schedule()

        assert schedule.bracket == schedule.brackets[2]
        assert schedule.next_bracket is None
        assert schedule.to_next_threshold is None

    def test_a_year_whose_bases_nobody_entered_invents_no_figure(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        schedule = self._schedule()

        assert schedule.brackets == ()
        assert schedule.bracket is None
        assert all(each.health is None for each in schedule.months)
        assert schedule.health_provision is None


class GuideSettlementTests(PlainTestCase):
    """2025's rozliczenie for ryczałt as ZUS's guide to the DRA (May 2026) works it out, from the
    average wage of 8549.18: the year's base, and 9% of it rounded once."""

    def setUp(self) -> None:
        self.lower, self.middle, self.upper = (
            obligations.Bracket(share=share, threshold=None, wage=D("8549.18")) for share in (60, 100, 180)
        )

    def test_a_year_insured_throughout_has_the_bases_it_states(self) -> None:
        """P. 34: the months times the band's share of the wage, not times the rounded monthly base,
        which for the lowest would be 12 x 5129.51 = 61 554.12."""
        assert [band.year_base(12) for band in (self.lower, self.middle, self.upper)] == [
            D("61554.10"),
            D("102590.16"),
            D("184662.29"),
        ]

    def test_example_13(self) -> None:
        """Two months insured at the lowest band: 923.31 for the year against 923.32 paid month by
        month, a grosz to refund."""
        base = self.lower.year_base(2)

        assert base == D("10259.02")
        assert obligations.health_contribution(base) == D("923.31")
        assert 2 * self.lower.amount == D("923.32")

    def test_example_14(self) -> None:
        """Twelve months at the middle band: 9233.11, where twelve months of 769.43 come to 9233.16."""
        base = self.middle.year_base(12)

        assert base == D("102590.16")
        assert obligations.health_contribution(base) == D("9233.11")
        assert 12 * self.middle.amount == D("9233.16")


class SettlementTests(ScheduleTestCase):
    def test_the_provision_is_the_year_recomputed_at_the_band_it_ends_in(self) -> None:
        """Crossed in February, so January alone was paid at the lower band and is trued up."""
        self._issued(1)
        self._issued(2)

        schedule = self._schedule()

        assert len(schedule.months) == 12
        assert schedule.health_monthly == LOWER_AMOUNT + 11 * MIDDLE_AMOUNT
        assert schedule.health_year_base == D("110743.68")
        assert schedule.health_settled == MIDDLE_YEAR
        assert schedule.health_provision == MIDDLE_YEAR - LOWER_AMOUNT - 11 * MIDDLE_AMOUNT

    def test_a_year_that_falls_back_under_a_threshold_settles_at_the_band_below(self) -> None:
        """Art. 81 ust. 2e sets the year's base by the year's przychód as a whole: a negative
        exchange difference takes it back to 59 000, so the year settles at 60% although its
        months from February on were charged at 100%, and the difference comes back."""
        record = self._issued(1)
        self._issued(2)
        self._paid(record, datetime.date(YEAR, 3, 20), "1.9000")

        schedule = self._schedule()

        assert schedule.bracket == schedule.brackets[1]
        assert schedule.settled_bracket == schedule.brackets[0]
        assert schedule.health_settled == LOWER_YEAR
        assert schedule.health_provision == LOWER_YEAR - LOWER_AMOUNT - 11 * MIDDLE_AMOUNT

    def test_a_year_that_never_crossed_a_threshold_gets_back_what_rounding_each_month_added(self) -> None:
        """Twelve months of 498.35 come to 5980.20, against the year's 5980.16."""
        self._issued(6, mid="1.0000")

        schedule = self._schedule()

        assert schedule.health_provision == D("-0.04")

    def test_a_year_counts_only_the_months_the_business_existed_for(self) -> None:
        """Starting in September puts four months in the settlement rather than twelve."""
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()
        self._issued(9)
        self._issued(10)

        schedule = self._schedule()

        assert len(schedule.months) == 4
        assert schedule.health_year_base == 4 * MIDDLE
        assert schedule.health_settled == D("3322.31")

    def test_the_months_run_from_the_day_the_business_started(self) -> None:
        """A business started in January that raises its first invoice in September owes
        contributions for all twelve months: what makes a month insured is that the activity
        was carried on in it. Read from the revenue alone this would settle four months."""
        self.seller.business_started_on = datetime.date(YEAR, 1, 15)
        self.seller.save()
        self._issued(9)

        schedule = self._schedule()

        assert len(schedule.months) == 12
        assert schedule.months[0].month == 1

    def test_a_business_that_started_mid_year_owes_from_the_month_it_started(self) -> None:
        """Not from January, which it did not exist for, and not from its first invoice."""
        self.seller.business_started_on = datetime.date(YEAR, 6, 1)
        self.seller.save()
        self._issued(9)

        schedule = self._schedule()

        assert len(schedule.months) == 7
        assert schedule.months[0].month == 6

    def test_a_year_after_the_one_the_business_started_in_runs_from_january(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR - 1, 6, 1)
        self.seller.save()
        self._issued(9)

        schedule = self._schedule()

        assert len(schedule.months) == 12
        assert schedule.months[0].month == 1


class DeadlineTests(ScheduleTestCase):
    def test_the_return_and_the_file_share_a_date_and_the_settlement_follows_it(self) -> None:
        year = FILED_YEAR

        return_due, file_due, settlement = obligations.schedule(self.seller, year, set(), today=IN_FILED_YEAR).deadlines

        assert return_due.what == f"PIT-28 for {year}"
        assert file_due.what == f"JPK_EWP for {year}"
        assert file_due.note == "Due by the PIT-28 deadline, filed separately."
        assert return_due.on == file_due.on == obligations.working_day(datetime.date(year + 1, 4, 30), set())
        assert settlement.on == obligations.working_day(datetime.date(year + 1, 5, 20), set())

    def test_the_2026_file_is_listed_for_who_was_an_active_vat_payer_as_its_books_were_opened(self) -> None:
        """The books are opened on 1 January, or the day a business started during the year, and a
        registration after that day leaves 2026 without a file, as the Ministry of Finance reads the rule."""
        january = datetime.date(2026, 1, 1)
        june = datetime.date(2026, 6, 15)
        cases = (
            ("started in 2026 as an active VAT payer", june, june, True),
            ("started in 2026 and registered before it", june, datetime.date(2026, 6, 1), True),
            ("started in 2026 exempt, registered later", june, datetime.date(2026, 9, 1), False),
            ("registered before 2026", datetime.date(2020, 3, 1), datetime.date(2021, 1, 1), True),
            ("registered on 1 January", datetime.date(2020, 3, 1), january, True),
            ("registered during 2026", datetime.date(2020, 3, 1), datetime.date(2026, 1, 2), False),
            ("never registered", datetime.date(2020, 3, 1), None, False),
        )
        for name, started, registered, owed in cases:
            with self.subTest(name):
                self.seller.business_started_on = started
                self.seller.vat_registered_from = registered

                during = datetime.date(2026, 12, 1)
                schedule = obligations.schedule(self.seller, 2026, set(), today=during)
                listed = [each.kind for each in schedule.deadlines]

                assert (obligations.DeadlineKind.FILING in listed) is owed
                assert not obligations.owes_jpk_ewp(self.seller, 2025)
                assert obligations.owes_jpk_ewp(self.seller, 2027)

    def test_no_file_is_listed_for_a_year_over_with_nothing_in_its_register(self) -> None:
        """None could be produced for it, so its date would never be done. One whose only invoice still
        waits for its PLN figure is not empty."""

        def listed(today: datetime.date) -> bool:
            deadlines = obligations.schedule(self.seller, FILED_YEAR, set(), today=today).deadlines

            return obligations.DeadlineKind.FILING in [deadline.kind for deadline in deadlines]

        self.seller.business_started_on = datetime.date(FILED_YEAR - 1, 1, 1)
        self.seller.save()
        after = datetime.date(FILED_YEAR + 1, 1, 1)

        assert listed(datetime.date(FILED_YEAR, 12, 31))
        assert not listed(after)

        entry = enter_revenue(self.seller, datetime.date(FILED_YEAR, 3, 31))
        assert listed(after)

        entry.delete()
        self.contract.end_date = datetime.date(FILED_YEAR, 12, 31)
        self.contract.save()
        with today_is(after):
            invoice = store_invoice(self.contract, month=datetime.date(FILED_YEAR, 3, 1))
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED, ryczalt_rate=D(12), revenue_pln=None)
        assert listed(after)

    def test_no_file_is_listed_before_the_2027_year(self) -> None:
        """For a seller not registered for VAT, the year before carries the return and the settlement
        alone."""
        self.seller.business_started_on = datetime.date(FILED_YEAR - 1, 1, 1)
        before = obligations.schedule(self.seller, FILED_YEAR - 1, set()).deadlines

        assert FILED_YEAR == 2027
        assert [deadline.kind for deadline in before] == [
            obligations.DeadlineKind.RETURN,
            obligations.DeadlineKind.SETTLEMENT,
        ]

    def test_an_overpayment_is_claimed_until_the_settlement_of_2027(self) -> None:
        """Dz.U. 2026 poz. 1713 art. 1 pkt 25, in force from September 2027, has ZUS refund it unasked."""
        claimed, refunded = (obligations.schedule(self.seller, year, set()).deadlines[-1] for year in (2026, 2027))

        assert "A refund must be claimed by 1 June." in claimed.note
        assert "claimed" not in refunded.note
        assert "An overpayment needs no claim." in refunded.note

    def test_the_settlement_carries_the_figure_to_provision_for(self) -> None:
        """The one deadline here whose amount this application can work out."""
        self._issued(1)
        self._issued(2)

        settlement = self._schedule().deadlines[-1]

        assert settlement.amount == MIDDLE_YEAR - LOWER_AMOUNT - 11 * MIDDLE_AMOUNT

    def test_the_return_carries_the_balance_it_settles(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "800")

        assert self._schedule().deadlines[0].amount == D(4000)

    def test_a_file_is_not_a_payment_and_carries_no_amount(self) -> None:
        deadlines = obligations.schedule(self.seller, FILED_YEAR, set(), today=IN_FILED_YEAR).deadlines

        assert deadlines[1].kind is obligations.DeadlineKind.FILING
        assert deadlines[1].amount is None

    def test_a_year_before_the_business_started_lists_no_dates(self) -> None:
        """It has no months at all, so there is no return to file and no settlement to pay. A year
        the business did exist for always has both, revenue or no revenue."""
        schedule = obligations.schedule(self.seller, YEAR - 2, set())

        assert schedule.months == ()
        assert schedule.deadlines == ()


class DeadlineStateTests(ScheduleTestCase):
    """What became of each of the year's three dates, which is what makes the list a checklist.

    Two of the three are recorded where they are produced - the return by its date and UPO, the
    file by the state the gateway left it in - and are read back rather than kept twice.
    """

    def _filing(self, *, filed_on: datetime.date | None) -> Filing:
        """A JPK_EWP for the first year one is listed for, either filed or merely produced."""
        return Filing.objects.create(
            seller=self.seller,
            year=FILED_YEAR,
            xml=b"<JPK_EWP/>",
            xml_sha256="0" * 64,
            produced_at=datetime.datetime(FILED_YEAR + 1, 4, 1, tzinfo=datetime.UTC),
            revenue=D(0),
            entry_count=1,
            state=Filing.State.FILED if filed_on else Filing.State.PRODUCED,
            filed_on=filed_on,
        )

    def _file_deadline(self) -> obligations.Deadline:
        """The JPK_EWP's date in the first year one is listed for."""
        deadlines = obligations.schedule(self.seller, FILED_YEAR, set(), today=IN_FILED_YEAR).deadlines

        return next(each for each in deadlines if each.kind is obligations.DeadlineKind.FILING)

    def test_all_three_stand_open_until_something_is_done_about_them(self) -> None:
        deadlines = obligations.schedule(self.seller, FILED_YEAR, set(), today=IN_FILED_YEAR).deadlines

        assert len(deadlines) == 3
        assert not any(deadline.is_settled for deadline in deadlines)

    def test_the_return_is_settled_by_the_date_it_was_filed_on(self) -> None:
        self._issued(3)
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 2, 15)
        )

        deadline = self._schedule().deadlines[0]

        assert deadline.settled_as == "filed"
        assert deadline.settled_on == datetime.date(YEAR + 1, 2, 15)

    def test_a_return_only_produced_leaves_its_date_open(self) -> None:
        """Producing a return is not filing it; of two filed, the later one settles the date."""
        self._issued(3)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, xml=b"<Deklaracja/>", produced_at=timezone.now())

        assert not self._schedule().deadlines[0].is_settled

        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 2, 15)
        )
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 3, 9)
        )

        assert self._schedule().deadlines[0].settled_on == datetime.date(YEAR + 1, 3, 9)

    def test_a_filed_file_keeps_its_date_though_the_register_is_empty_once_the_year_is_over(self) -> None:
        self._filing(filed_on=datetime.date(FILED_YEAR + 1, 4, 20))

        after = datetime.date(FILED_YEAR + 1, 6, 1)
        schedule = obligations.schedule(self.seller, FILED_YEAR, set(), today=after)

        assert not schedule.register.entries
        (deadline,) = [each for each in schedule.deadlines if each.kind is obligations.DeadlineKind.FILING]
        assert deadline.settled_on == datetime.date(FILED_YEAR + 1, 4, 20)

    def test_a_file_that_never_went_leaves_its_date_open(self) -> None:
        """Producing a file is not filing it, and only the filing discharges anything."""
        self._filing(filed_on=None)

        assert not self._file_deadline().is_settled

    def test_the_last_file_to_have_gone_is_what_stands_for_the_year(self) -> None:
        """A correction is itself a thing that was filed, so it supersedes without replacing."""
        self._filing(filed_on=datetime.date(FILED_YEAR + 1, 4, 20))
        self._filing(filed_on=datetime.date(FILED_YEAR + 1, 6, 1))

        assert self._file_deadline().settled_on == datetime.date(FILED_YEAR + 1, 6, 1)

    def test_the_settlement_is_settled_by_a_payment_recorded_against_the_year(self) -> None:
        self._issued(1)
        self._issued(2)
        ContributionPayment.objects.create(
            seller=self.seller,
            settles_year=YEAR,
            paid_on=datetime.date(YEAR + 1, 5, 20),
            health=MIDDLE_AMOUNT - LOWER_AMOUNT,
        )

        deadline = self._schedule().deadlines[-1]

        assert deadline.settled_as == "paid"
        assert deadline.settled_on == datetime.date(YEAR + 1, 5, 20)

    def test_a_payment_covering_a_month_does_not_settle_the_year(self) -> None:
        """The settlement recomputes every month, so no one month's payment discharges it."""
        self._issued(3)
        self._settles(datetime.date(YEAR, 3, 1))

        assert not self._schedule().deadlines[-1].is_settled


class SettlementPayableTests(ScheduleTestCase):
    """Whether the settlement is a payment this application can state a press for.

    Read in the May after the year, which is when it falls due. A year still running is the
    case below: the band follows revenue to December, so its provision is not a figure to pay.
    """

    def _settlement(self) -> obligations.Schedule:
        return self._schedule(today=datetime.date(YEAR + 1, 5, 1))

    def test_a_settlement_that_charges_something_is_payable(self) -> None:
        self._issued(1)
        self._issued(2)

        assert self._settlement().settlement_payable

    def test_a_year_that_has_not_ended_is_not_payable(self) -> None:
        """The provision is worked out all the same - it is what the crossing already costs -
        but it is not a payment: December's revenue can still move the band, and the DRA that
        declares it is the one for the April after."""
        self._issued(1)
        self._issued(2)

        schedule = self._schedule(today=datetime.date(YEAR, 12, 31))

        assert schedule.health_provision is not None
        assert schedule.health_provision > 0
        assert not schedule.settlement_payable

    def test_a_settlement_coming_out_a_refund_is_not_a_payment(self) -> None:
        """Money claimed back is claimed in the DRA rather than sent, so there is nothing to record."""
        self._issued(1)
        self._paid_zus(datetime.date(YEAR, 2, 10), social="200000.00")

        schedule = self._settlement()

        assert schedule.health_provision is not None
        assert schedule.health_provision <= 0
        assert not schedule.settlement_payable

    def test_a_year_with_no_band_states_no_settlement_to_pay(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        assert not self._settlement().settlement_payable


class ScheduleQueryTests(ScheduleTestCase):
    """What a schedule costs to build, which is worth holding down for one caller in particular.

    The calendar feed builds one per taxpayer per year for two years, on a poll no person asked
    for and an endpoint a calendar client hits on its own schedule. Anything read once a month
    inside the loop is paid twelve times over there for a row that never changes.
    """

    def test_the_years_wages_and_granted_months_are_read_once_for_the_whole_year(self) -> None:
        """Both are year-wide: the announced wages are one row and the granted months at most
        one. Read per month, a twelve-month schedule pays twenty-four queries for them."""
        self._issued(3)

        with CaptureQueriesContext(connection) as captured:
            schedule = self._schedule()

        statements = [query["sql"].lower() for query in captured.captured_queries]
        assert len(schedule.months) == 12
        assert sum("socialcontributionyear" in sql for sql in statements) == 1
        # The months of the year, and then the years a claim could still fall in.
        assert sum("contributionholiday" in sql for sql in statements) == 2
        assert sum("contributiondeclaration" in sql for sql in statements) == 1


class ContributionDueTests(ScheduleTestCase):
    """What a month's contributions come to, which is not what any month deducts.

    The components are asserted in `test_contributions.py`, against the figures ZUS publishes.
    What is asserted here is that the schedule states the whole DRA total beside the ryczałt,
    and that stating it moves nothing else on the page.
    """

    def test_a_month_states_the_social_half_and_the_health_one_together(self) -> None:
        """One transfer covers both, so the figure to pay is their total."""
        self._issued(3)

        march = self._month(3)

        assert march.social is not None
        assert march.social.regime is contributions.Regime.FULL
        assert march.social.total == SOCIAL_TOTAL
        assert march.dra_total == SOCIAL_TOTAL + LOWER_AMOUNT

    def test_a_month_follows_the_band_the_health_contribution_is_in(self) -> None:
        """The social half holds all year and the health one steps, so the total steps too."""
        self._issued(1)
        self._issued(2)

        assert self._month(2).dra_total == SOCIAL_TOTAL + MIDDLE_AMOUNT

    def test_a_year_whose_wages_nobody_entered_states_no_total(self) -> None:
        """Nothing rather than the health half on its own, which would read as the DRA total."""
        SocialContributionYear.objects.all().delete()
        self._issued(3)

        march = self._month(3)

        assert march.social is None
        assert march.dra_total is None
        assert march.health == LOWER_AMOUNT

    def test_a_year_whose_health_bases_nobody_entered_states_no_total_either(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        march = self._month(3)

        assert march.social is not None
        assert march.dra_total is None

    def test_the_year_totals_each_half_over_the_months_it_can_work_out(self) -> None:
        """One total per column, and a month stating no figure adds nothing to either."""
        self._issued(3)
        schedule = self._schedule()

        assert schedule.social_monthly == SOCIAL_TOTAL * len(schedule.months)
        assert schedule.health_monthly == LOWER_AMOUNT * len(schedule.months)

    def test_what_is_owed_moves_no_deduction(self) -> None:
        """Art. 11 deducts contributions paid, on a cash basis, and these are contributions
        owed. A month with a figure computed and nothing recorded deducts nothing, is taxed on
        the whole of its revenue, and leaves the health band where the revenue alone puts it."""
        self._issued(3)

        march = self._month(3)

        assert march.dra_total == SOCIAL_TOTAL + LOWER_AMOUNT
        assert march.deducted == D(0)
        assert march.taxable == D("40000.00")
        assert march.tax == D(4800)
        assert march.cumulative == D("40000.00")
        assert march.bracket is not None
        assert march.bracket.share == 60


class ObligationTests(ScheduleTestCase):
    """The transfers a month owes, which is what the page lists and one press records."""

    def _obligations(
        self, month: int, today: datetime.date | None = None
    ) -> dict[obligations.Kind, obligations.Obligation]:
        return {each.kind: each for each in self._month(month, today).obligations}

    def test_a_month_owes_a_ryczalt_transfer_and_a_skladki_one(self) -> None:
        """Two payees, so two transfers, both falling due on the same day."""
        self._issued(3)

        owed = self._obligations(3)

        assert owed[obligations.Kind.RYCZALT].amount == D(4800)
        assert owed[obligations.Kind.SKLADKI].amount == SOCIAL_TOTAL + LOWER_AMOUNT

    def test_neither_is_settled_until_something_is_recorded(self) -> None:
        self._issued(3)

        assert all(not each.is_settled for each in self._month(3).obligations)
        assert all(each.is_payable for each in self._month(3).obligations)
        assert not self._month(3).is_settled

    def test_a_month_is_settled_once_both_have_been_recorded(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")
        self._settles(datetime.date(YEAR, 3, 1), social=str(SOCIAL_TOTAL), health=str(LOWER_AMOUNT))

        assert self._month(3).is_settled
        assert all(not each.is_payable for each in self._month(3).obligations)

    def test_one_of_the_two_recorded_leaves_the_month_unsettled(self) -> None:
        """Such as składki recorded against no month, or a transfer forgotten."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        owed = self._obligations(3)

        assert owed[obligations.Kind.RYCZALT].is_settled
        assert owed[obligations.Kind.SKLADKI].is_payable
        assert not self._month(3).is_settled

    def test_a_figure_risen_past_what_was_paid_leaves_the_rest_to_pay(self) -> None:
        """Revenue added after the ryczałt was recorded as paid raises it, so the month owes the
        difference by its date and is not settled until it is paid."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4700")
        self._settles(datetime.date(YEAR, 3, 1))

        ryczalt = self._obligations(3)[obligations.Kind.RYCZALT]

        assert ryczalt.is_settled
        assert ryczalt.shortfall == D(100)
        assert ryczalt.is_payable
        assert self._month(3).is_open
        assert not self._month(3).is_settled

    def test_a_filed_pit_28_settles_what_a_ryczalt_rose_by_after_it_was_paid(self) -> None:
        """The return's balance is the year's tax less what was paid, so it took in the rest and
        the month stays settled."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4700")
        self._settles(datetime.date(YEAR, 3, 1))
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        assert not self._obligations(3, filed_on)[obligations.Kind.RYCZALT].is_payable
        assert self._month(3, filed_on).is_settled

    def test_a_filed_pit_28_settles_a_ryczalt_never_recorded_as_paid(self) -> None:
        """The return's balance took it in whole, so there is no transfer of its own left to make.
        The składki are not the return's, so they still leave the month unsettled."""
        self._issued(3)
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        assert not self._obligations(3, filed_on)[obligations.Kind.RYCZALT].is_payable
        assert self._obligations(3, filed_on)[obligations.Kind.SKLADKI].is_payable
        assert not self._month(3, filed_on).is_settled

        self._settles(datetime.date(YEAR, 3, 1))

        assert not self._month(3, filed_on).is_payable
        assert self._month(3, filed_on).is_settled

    def test_a_filed_pit_28_settles_a_ryczalt_at_two_rates(self) -> None:
        """It is owed until the return is filed."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)
        assert self._obligations(3)[obligations.Kind.RYCZALT].is_payable

        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        assert not self._obligations(3, filed_on)[obligations.Kind.RYCZALT].is_payable

        # With no składki figure either, the return is all that settles the month.
        SocialContributionYear.objects.all().delete()
        assert self._obligations(3, filed_on)[obligations.Kind.SKLADKI].amount is None
        assert self._month(3, filed_on).is_settled

        # Nor does recording one paid before the filing leave it unsettled.
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4000")
        assert self._month(3, filed_on).is_settled

    def test_a_figure_fallen_below_what_was_paid_leaves_nothing_to_pay(self) -> None:
        """An overpayment is no transfer to make: the month stays settled."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4900")
        self._settles(datetime.date(YEAR, 3, 1))

        assert not self._obligations(3)[obligations.Kind.RYCZALT].is_payable
        assert self._month(3).is_settled

    def test_a_contribution_recorded_against_no_month_settles_none(self) -> None:
        """It says what was paid and when and nothing about which DRA it went with, so it is
        deducted and settles nothing."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 4, 20), social=str(SOCIAL_TOTAL), health=str(LOWER_AMOUNT))

        assert not self._month(3).is_settled
        assert self._month(3).contributions_paid == D(0)

    def test_a_month_owing_only_contributions_is_settled_by_them_alone(self) -> None:
        """A month that billed nothing owes no ryczałt, and there is no transfer to record."""
        self._issued(3)
        self._settles(datetime.date(YEAR, 5, 1), social=str(SOCIAL_TOTAL), health=str(LOWER_AMOUNT))

        owed = self._obligations(5)

        assert owed[obligations.Kind.RYCZALT].amount == D(0)
        assert not owed[obligations.Kind.RYCZALT].is_payable
        assert self._month(5).is_settled

    def test_a_month_with_nothing_payable_is_not_settled(self) -> None:
        """Nothing was owed, so nothing was settled, and a date beside it would say it was."""
        SocialContributionYear.objects.all().delete()

        march = self._month(3)

        assert march.dra_total is None
        assert march.tax == D(0)
        assert not march.is_settled

    def test_a_ryczalt_at_two_rates_is_owed_at_its_figure(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        ryczalt = self._obligations(4)[obligations.Kind.RYCZALT]

        assert (ryczalt.amount, ryczalt.reason) == (D(3400), "")
        assert ryczalt.is_payable

    def test_a_month_at_two_rates_leaving_no_podstawa_owes_no_ryczalt(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        ryczalt = self._obligations(5)[obligations.Kind.RYCZALT]

        assert not ryczalt.is_payable

    def test_contributions_with_no_figure_say_which_year_is_missing_its_wages(self) -> None:
        SocialContributionYear.objects.all().delete()

        skladki = self._obligations(3)[obligations.Kind.SKLADKI]

        assert skladki.amount is None
        assert skladki.reason == f"No contribution bases for {YEAR} yet."

    def test_contributions_with_no_health_band_say_so_instead(self) -> None:
        HealthContributionYear.objects.all().delete()

        skladki = self._obligations(3)[obligations.Kind.SKLADKI]

        assert skladki.amount is None
        assert skladki.reason == f"No contribution bases for {YEAR} yet."

    def test_a_month_the_business_started_part_way_through_is_owed_and_deducted(self) -> None:
        """From 15 March, 17 of 31 days: 904.74 insurances and 75.94 FP + FS on 3 099.48, and the
        whole 498.35 of health. Paid in April, the insurances and half the health come off."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 15)
        self.seller.save()
        self._issued(4)

        skladki = self._obligations(3)[obligations.Kind.SKLADKI]
        assert (skladki.amount, skladki.reason) == (D("1479.03"), "")

        self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3, "kind": "skladki"}),
            {"paid_on": datetime.date(YEAR, 4, 20).isoformat()},
        )

        paid = ContributionPayment.objects.get(seller=self.seller, covers=datetime.date(YEAR, 3, 1))
        assert (paid.social, paid.funds, paid.health) == (D("904.74"), D("75.94"), LOWER_AMOUNT)
        assert self._schedule().months[1].deductible == D("904.74") + D("249.18")


class NextDueTests(ScheduleTestCase):
    """The month a year is waiting on, which is what its page opens with."""

    def test_the_earliest_month_still_owing_something_is_the_one(self) -> None:
        """Earliest rather than nearest to today: a month left behind is what the year owes."""
        self._issued(3)
        self._issued(5)

        due = self._schedule().next_due

        assert due is not None
        assert due.month == 1

    def test_a_month_settled_and_declared_hands_the_year_on_to_the_next_one(self) -> None:
        self._issued(3)
        for number in range(1, 4):
            self._settles(datetime.date(YEAR, number, 1))
            self._declares(datetime.date(YEAR, number, 1))
            self._paid_ryczalt(datetime.date(YEAR, number, 1), str(self._month(number).tax))

        due = self._schedule().next_due

        assert due is not None
        assert due.month == 4

    def test_a_year_with_every_month_recorded_is_waiting_on_nothing(self) -> None:
        for number in range(1, 13):
            self._paid_ryczalt(datetime.date(YEAR, number, 1), "0")
            self._settles(datetime.date(YEAR, number, 1))
            self._declares(datetime.date(YEAR, number, 1))

        assert self._schedule().next_due is None

    def test_a_month_paid_but_not_declared_is_still_the_one(self) -> None:
        """The same measure the calendar's alarms use: the DRA is owed whatever the transfers
        stand at, so a month with only its DRA left is what the year is waiting on."""
        self._paid_ryczalt(datetime.date(YEAR, 1, 1), "0")
        self._settles(datetime.date(YEAR, 1, 1))

        due = self._schedule().next_due

        assert due is not None
        assert due.month == 1
        assert not due.is_payable

    def test_a_month_with_no_figure_still_owes_its_dra(self) -> None:
        """Nobody has entered the year's wages, so no transfer states a figure; the DRA is owed
        all the same."""
        SocialContributionYear.objects.filter(year=YEAR).delete()
        self._paid_ryczalt(datetime.date(YEAR, 1, 1), "0")

        due = self._schedule().next_due

        assert due is not None
        assert due.month == 1


class NoRevenueTests(ScheduleTestCase):
    """A year that billed nothing at all, which is a business in its first months.

    It holds no ryczałt rate, and that is not the same as holding several: any rate on nothing
    comes to nothing, so the months owe zero tax rather than an unknown one, and the page
    states no apportionment problem it does not have.
    """

    def test_a_month_that_billed_nothing_owes_no_tax(self) -> None:
        march = self._month(3)

        assert march.tax == D(0)
        assert not self._schedule().mixed_rates

    def test_the_year_states_a_figure_and_a_balance(self) -> None:
        schedule = self._schedule()

        assert schedule.tax == D(0)
        assert schedule.annual_tax == D(0)
        assert schedule.balance == D(0)

    def test_the_page_offers_the_ryczalt_column_and_no_apportionment_notice(self) -> None:
        response = self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR}))

        self.assertContains(response, ">Ryczałt<")
        self.assertNotContains(response, "More than one ryczałt rate")


class TaxPaidTests(ScheduleTestCase):
    """The ryczalt recorded as paid, which settles a month without changing what it owes."""

    def test_a_month_shows_what_was_paid_for_it(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        march = self._month(3)

        assert march.tax == D(4800)
        assert march.paid == D(4800)

    def test_a_month_settled_in_two_transfers_adds_them_up(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4000")
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "800")

        assert self._month(3).paid == D(4800)

    def test_a_payment_changes_no_base_and_no_monthly_figure(self) -> None:
        """Art. 11 deducts contributions, not tax, so nothing a month owes moves."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        march = self._month(3)

        assert march.deducted == D(0)
        assert march.taxable == D("40000.00")
        assert march.tax == D(4800)
        assert march.cumulative == D("40000.00")

    def test_a_month_nobody_paid_for_shows_nothing_rather_than_zero(self) -> None:
        self._issued(3)

        assert self._month(3).paid == D(0)

    def test_december_belongs_to_the_year_it_covers_rather_than_the_one_it_was_paid_in(self) -> None:
        """It falls due on 20 January, and PIT-28 takes it against the year it settles."""
        self._issued(12)
        self._paid_ryczalt(datetime.date(YEAR, 12, 1), "4800", on=datetime.date(YEAR + 1, 1, 20))

        schedule = self._schedule()

        assert schedule.months[-1].paid == D(4800)
        assert schedule.paid == D(4800)

    def test_a_payment_for_another_year_is_not_counted(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR - 1, 12, 1), "4800")

        assert self._schedule().paid == D(0)


class BalanceTests(ScheduleTestCase):
    """What the return settles: the year's tax less the ryczalt already paid for its months."""

    def test_the_balance_is_the_years_tax_less_what_was_paid(self) -> None:
        self._issued(3)
        self._issued(4)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        schedule = self._schedule()

        assert schedule.annual_tax == D(9600)
        assert schedule.paid == D(4800)
        assert schedule.balance == D(4800)

    def test_a_year_paid_in_full_settles_nothing(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        assert self._schedule().balance == D(0)

    def test_an_overpayment_comes_out_negative(self) -> None:
        """Which the return claims back rather than carrying anywhere."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "5000")

        assert self._schedule().balance == D(-200)

    def test_the_balance_is_settled_against_the_returns_figure_not_the_monthly_ones(self) -> None:
        """A negative month pays nothing and carries nothing into the next, so the twelve
        monthly figures come to more than the year does. What the return settles is the year."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "3.9000")
        self._issued(6)

        schedule = self._schedule()

        assert schedule.tax == D(9600)
        assert schedule.annual_tax == D(9480)
        assert schedule.balance == D(9480)

    def test_a_year_at_two_rates_states_its_balance(self) -> None:
        """4 800 and 3 400, less the 4 800 paid."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        schedule = self._schedule()

        assert schedule.annual_tax == D(8200)
        assert schedule.balance == D(3400)


class HolidayApplicationTests(ScheduleTestCase):
    """The one date a year carries inside itself: the RWS for wakacje składkowe.

    Art. 17a ust. 1 pkt 4 tests the month before the application, so a year opening under ulga
    na start cannot claim its first months at all - which is what makes the date worth working
    out rather than stating "one month a year" and leaving it there.
    """

    def _under_reliefs(self, started: datetime.date) -> None:
        self.seller.business_started_on = started
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.save()

    def test_the_earliest_claimable_month_is_the_third_after_the_reliefs_end(self) -> None:
        """Started 1 September, ulga through February: March is the first insured month, so
        the first application is April and the first month claimable is May."""
        self._under_reliefs(datetime.date(YEAR - 1, 9, 1))

        application = self._schedule().holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 4, 30)
        assert f"for May {YEAR}" in application.what

    def test_a_year_insured_throughout_can_claim_from_february(self) -> None:
        """December before it was insured, so January's application claims February."""
        self.seller.business_started_on = datetime.date(YEAR - 2, 1, 1)
        self.seller.save()

        application = self._schedule().holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 1, 31)

    def test_the_amount_is_negative_because_nothing_goes_out(self) -> None:
        """The whole of what the relief is worth is the month's social half, and it is money
        that stays rather than money to find: a positive figure beside a date reads as a
        payment to make, which this is the opposite of."""
        application = self._schedule().holiday_application

        assert application is not None
        assert application.amount == -SOCIAL_TOTAL

    def test_a_year_whose_wages_nobody_entered_still_states_the_date(self) -> None:
        """The date follows the regime and the amount follows the wages, so the one that can
        be worked out is stated: this is a deadline before it is a figure."""
        SocialContributionYear.objects.all().delete()

        application = self._schedule().holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 1, 31)
        assert application.amount is None

    def test_a_year_that_is_all_ulga_can_claim_nothing(self) -> None:
        """The relief needs insurances the relief before it leaves unpaid."""
        self._under_reliefs(datetime.date(YEAR, 7, 1))

        assert self._schedule().holiday_application is None

    def test_a_year_that_already_holds_a_granted_month_skips_to_the_next_year_s(self) -> None:
        """One a calendar year, so none of this year's months is left to apply for. The January
        after it falls in a year holding none, and its application still goes in this December."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1))

        application = self._schedule().holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 12, 31)
        assert f"for January {YEAR + 1}" in application.what

    def test_a_january_is_claimed_by_applying_during_the_december_before_it(self) -> None:
        """Art. 17a ust. 1 pkt 4 tests the month before the application, which for a January
        claim is November - so a continuously insured taxpayer can have January, and the only
        window for asking falls in the year before it."""
        application = self._schedule(today=datetime.date(YEAR, 12, 1)).holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 12, 31)
        assert f"for January {YEAR + 1}" in application.what

    def test_a_year_already_over_has_no_application_month_left(self) -> None:
        """Every month it could have claimed was applied for during it, so a year read after
        it states no date at all."""
        assert self._schedule(today=datetime.date(YEAR + 1, 2, 1)).holiday_application is None

    def test_the_note_says_who_a_former_employer_as_a_client_rules_out(self) -> None:
        """Art. 17a ust. 1 pkt 3: from the start of the year before the application, for a client
        that employed the taxpayer in the year the business started or the one before."""
        self.seller.business_started_on = datetime.date(YEAR - 2, 5, 1)
        self.seller.save()

        application = self._schedule().holiday_application

        assert application is not None
        assert (
            f"You can't apply if since 1 January {YEAR - 1} your business has worked for a client that employed "
            f"you to do the same work in {YEAR - 3} or {YEAR - 2}."
        ) in application.note

    def test_the_date_is_not_moved_off_a_weekend(self) -> None:
        """Art. 12 § 5 moves a term ending at an office; the RWS goes in through eZUS, which
        has no opening hours. The last day of the month is the last day."""
        application = self._schedule().holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 1, 31)


class PageTestCase(ScheduleTestCase):
    """The taxpayer, with the page reachable: anything posted to it redirects back to it."""

    def setUp(self) -> None:
        super().setUp()

        # Poland's holidays, which the deadlines are shifted against. Registered for both years
        # because the December payment, the return and the settlement all fall in the next one.
        for year in (YEAR, YEAR + 1):
            self.publisher.add_country_year("PL", year)

    def _entry_at_8_5(self, month: int, amount: str) -> None:
        """An entry at 8.5%, beside the contract's 12%."""
        day = datetime.date(YEAR, month, 28)
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=day,
            revenue_date=day,
            document=f"FV/{month}",
            amount=D(amount),
            rate=D("8.50"),
        )

    def _page(self, year: int = YEAR):  # noqa: ANN202
        return self.client.get(self._year_url(year))

    def _year_url(self, year: int = YEAR) -> str:
        return reverse("obligations", kwargs={"pk": self.seller.pk, "year": year})

    def _month_page(self, month: int, year: int = YEAR):  # noqa: ANN202
        """The month's own page, which is where everything acting on a month lives."""
        return self.client.get(self._month_url(month, year))

    def _month_url(self, month: int, year: int = YEAR) -> str:
        return reverse("month", kwargs={"pk": self.seller.pk, "year": year, "month": month})

    def _record(  # noqa: ANN202
        self,
        month: int,
        kind: obligations.Kind,
        year: int = YEAR,
        paid_on: datetime.date | None = None,
    ):
        """Record one of the month's transfers as paid, today unless a day is given."""
        return self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": year, "month": month, "kind": kind}),
            {"paid_on": (paid_on or today_in_poland()).isoformat()},
        )

    def _record_both(self, month: int, year: int = YEAR) -> None:
        """Record both of the month's transfers as paid today, which settles it."""
        for kind in obligations.Kind:
            self._record(month, kind, year)

    def _remove(self, month: int, kind: obligations.Kind, year: int = YEAR):  # noqa: ANN202
        return self.client.post(
            reverse("payments_remove", kwargs={"pk": self.seller.pk, "year": year, "month": month, "kind": kind}),
        )


class PageTests(PageTestCase):
    def test_the_next_band_is_stated_as_above_its_threshold(self) -> None:
        """Art. 81 ust. 2e: the band changes once przychód exceeds a threshold, so a year at
        exactly the threshold is at it rather than past it."""
        self._issued(1, mid="6.0000")

        response = self._page()

        assert self._schedule().bracket_revenue == obligations.FIRST_THRESHOLD
        self.assertContains(response, f'above <span class="money">{money(obligations.FIRST_THRESHOLD)}</span> przychód')
        self.assertContains(response, "at the threshold")
        self.assertNotContains(response, ">crossed</td>")

    def test_the_months_are_shown_with_what_each_owes_and_when(self) -> None:
        self._issued(3)

        response = self._page()

        self.assertContains(response, "Month by month")
        self.assertContains(response, money(D("40000.00")))
        self.assertContains(response, money(D(4800)))
        for number in range(1, 13):
            self.assertContains(response, self._month_url(number))

    def test_the_page_opens_with_the_month_the_year_is_waiting_on(self) -> None:
        """The question the page is opened for, answered before the table is read down."""
        for number in range(1, 3):
            self._paid_ryczalt(datetime.date(YEAR, number, 1), "0")
            self._settles(datetime.date(YEAR, number, 1))
            self._declares(datetime.date(YEAR, number, 1))

        self._issued(3)

        response = self._page()

        due = obligations.working_day(datetime.date(YEAR, 4, 20), set())
        self.assertContains(response, "Next due")
        self.assertContains(response, f">{datetime.date(YEAR, 3, 1):%B}</span>")
        self.assertContains(response, f"by {due:%A %-d %B}")
        self.assertContains(response, f'<a href="{self._month_url(3)}" class="btn btn-primary">Open month</a>')

    def test_a_year_with_nothing_outstanding_says_so(self) -> None:
        """The card being absent is not itself an answer."""
        for number in range(1, 13):
            self._paid_ryczalt(datetime.date(YEAR, number, 1), "0")
            self._settles(datetime.date(YEAR, number, 1))
            self._declares(datetime.date(YEAR, number, 1))

        response = self._page()

        self.assertNotContains(response, "Next due")
        self.assertContains(response, f"Every month of {YEAR} is settled.")

    def test_a_year_that_billed_nothing_states_no_rate(self) -> None:
        """The return's sum holds no rate for the base to be struck at: the year holds none,
        and a percent sign with nothing before it is not one."""
        response = self._page()

        self.assertContains(response, f"PIT-28 for {YEAR}")
        self.assertNotContains(response, "Ryczałt rate")

    def test_the_register_and_the_files_are_reached_from_the_year(self) -> None:
        """They are the year's own source and its own output, so the year is where they hang."""
        self._issued(3)

        response = self._page()

        self.assertContains(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.assertContains(response, reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_the_dates_say_what_has_already_been_done_about_them(self) -> None:
        """A list of three dates that stays the same however much has been done is not a checklist."""
        self._issued(3)
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 2, 15)
        )

        response = self._page()

        self.assertContains(response, f"Filed {datetime.date(YEAR + 1, 2, 15):%-d %b %Y}")

    def test_the_health_band_and_the_provision_are_shown(self) -> None:
        self._issued(1)
        self._issued(2)

        response = self._page()

        self.assertContains(response, "Składka zdrowotna")
        self.assertContains(response, str(MIDDLE_AMOUNT))
        self.assertContains(response, str(MIDDLE_YEAR - LOWER_AMOUNT - 11 * MIDDLE_AMOUNT))

    def test_the_settlement_is_written_out_as_the_subtraction_it_is(self) -> None:
        """A lump sum next May is a figure somebody wants both sides of: the year at the band it
        ended in, less what its months were charged at whichever band applied at the time. The
        provision on its own says nothing about which of them made it."""
        self._issued(1)
        self._issued(2)

        response = self._page()

        self.assertContains(response, "The year at 100%")
        self.assertContains(response, "Charged month by month")
        self.assertContains(response, money(MIDDLE_YEAR))
        self.assertContains(response, money(D("110743.68")))
        self.assertContains(response, money(LOWER_AMOUNT + 11 * MIDDLE_AMOUNT))

    def test_an_overpaid_year_says_whether_to_claim_it_back(self) -> None:
        """Twelve months in one band come to 0.04 more than the year (art. 81 ust. 2i)."""
        overpaid = '<span class="money">0.04</span>'

        with mock.patch.object(obligations, "LAST_CLAIMED_YEAR", YEAR):
            self.assertContains(self._page(), f"{overpaid} to claim back by 1 June.")

        with mock.patch.object(obligations, "LAST_CLAIMED_YEAR", YEAR - 1):
            self.assertContains(self._page(), f"{overpaid} overpaid.")

    def test_a_year_whose_bases_are_missing_says_so_on_the_page(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        self.assertContains(self._page(), f"No contribution bases for {YEAR} yet")

    def test_a_reader_who_cannot_enter_the_bases_is_given_nothing_to_press(self) -> None:
        """The figures are national and one set serves the instance, so a reader who does not
        run it is told they are missing and offered no way to enter them."""
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        response = self._page()

        self.assertContains(response, f"No contribution bases for {YEAR} yet")
        self.assertNotContains(response, reverse("contribution_bases", kwargs={"year": YEAR}))

    def test_staff_with_admin_access_are_given_the_page_that_enters_them(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)
        give_admin_access(self.client, self.user)

        response = self._page()

        self.assertContains(response, reverse("contribution_bases", kwargs={"year": YEAR}))
        self.assertContains(response, "Enter them</a>.")

    def test_staff_without_two_factor_are_given_nothing_to_press(self) -> None:
        """They read the bases as any account with Taxes does, so they are offered no page to
        enter them on."""
        HealthContributionYear.objects.all().delete()
        self._issued(3)
        self.user.is_staff = True
        self.user.save()

        response = self._page()

        self.assertContains(response, f"No contribution bases for {YEAR} yet")
        self.assertNotContains(response, "Enter them")

    def test_a_year_before_the_business_started_says_nothing_falls_due(self) -> None:
        """A year with no invoices is not one of these: it still owes its contributions."""
        self.assertContains(self._page(YEAR - 2), f"Nothing is due for {YEAR - 2}: the business started")

    def test_a_taxpayer_with_no_start_date_is_told_to_enter_one(self) -> None:
        """Rather than being shown an empty year, which would read as nothing being owed."""
        self.seller.business_started_on = None
        self.seller.save()

        response = self._page()

        self.assertContains(response, "Enter the business start date")
        self.assertContains(response, reverse("seller_edit", kwargs={"pk": self.seller.pk}))

    def test_the_deadlines_after_the_year_are_listed(self) -> None:
        """Before the 2027 year with no file produced, the return and the settlement alone."""
        year = FILED_YEAR - 1
        self.seller.business_started_on = datetime.date(year, 1, 1)
        self.seller.save()

        response = self._page(year)

        due = obligations.working_day(datetime.date(year + 1, 4, 30), set())
        self.assertContains(response, "After the year")
        self.assertContains(response, ">PIT-28<")
        self.assertNotContains(response, FILE_ROW)
        self.assertContains(response, "Rozliczenie składki zdrowotnej")
        self.assertContains(response, f"by {due:%-d %b %Y}", count=1)

    def test_the_file_is_listed_from_the_2027_year_on_the_returns_date(self) -> None:
        with today_is(IN_FILED_YEAR):
            response = self._page(FILED_YEAR)

        due = obligations.working_day(datetime.date(FILED_YEAR + 1, 4, 30), set())
        self.assertContains(response, FILE_ROW)
        self.assertContains(response, f"by {due:%-d %b %Y}", count=2)

    def test_a_year_with_no_file_leads_to_its_tab_to_produce_one(self) -> None:
        """Producing it is the tab's, which says when it can be done."""
        with today_is(IN_FILED_YEAR):
            response = self._page(FILED_YEAR)

        tab = reverse("filing_list", kwargs={"pk": self.seller.pk, "year": FILED_YEAR})
        self.assertContains(response, "Not produced yet.")
        self.assertContains(response, f'<a href="{tab}" class="mt-3 btn btn-secondary">Produce the file</a>')

    def test_a_correction_of_a_file_filed_before_2027_keeps_the_day_it_was_filed(self) -> None:
        """No date for the year, the file being listed from 2027, but what went and when still shows."""
        year = FILED_YEAR - 1
        self.seller.business_started_on = datetime.date(year, 1, 1)
        self.seller.save()
        for produced, filed_on in (
            (datetime.datetime(year + 1, 4, 1, tzinfo=datetime.UTC), datetime.date(year + 1, 4, 20)),
            (datetime.datetime(year + 1, 5, 1, tzinfo=datetime.UTC), None),
        ):
            Filing.objects.create(
                seller=self.seller,
                year=year,
                xml=b"<JPK_EWP/>",
                xml_sha256="0" * 64,
                produced_at=produced,
                revenue=D(0),
                entry_count=1,
                state=Filing.State.FILED if filed_on else Filing.State.PRODUCED,
                filed_on=filed_on,
            )

        response = self._page(year)

        self.assertContains(response, FILE_ROW)
        self.assertContains(response, f"Filed 20 Apr {year + 1}. Correction produced")

    def test_a_file_not_filed_leads_to_its_tab_to_file_it(self) -> None:
        self._issued(3)
        with today_is(datetime.date(YEAR + 1, 1, 1)):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))

        response = self._page()

        self.assertContains(response, ", not filed.")
        self.assertContains(response, ">File it</a>")

    def test_a_file_with_the_ministry_says_so_and_leads_to_its_status(self) -> None:
        """Sent and not yet answered: neither not filed nor a file to send."""
        self._issued(3)
        with today_is(datetime.date(YEAR + 1, 1, 1)):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        Filing.objects.update(state=Filing.State.SENDING)

        response = self._page()

        self.assertContains(response, ", awaiting UPO.")
        self.assertNotContains(response, ", not filed.")
        self.assertContains(response, ">View status</a>")

    def test_a_rejected_file_says_so_and_leads_to_its_tab_to_file_it(self) -> None:
        self._issued(3)
        with today_is(datetime.date(YEAR + 1, 1, 1)):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        Filing.objects.update(state=Filing.State.REJECTED, error="Błąd")

        response = self._page()

        self.assertContains(response, ", rejected.")
        self.assertNotContains(response, ", not filed.")
        self.assertContains(response, ">File it</a>")

    def test_a_filed_file_says_when_and_offers_nothing(self) -> None:
        self._issued(3)
        with today_is(datetime.date(YEAR + 1, 1, 1)):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))
        filed_on = Filing.objects.get().produced_at.date() + datetime.timedelta(days=1)
        Filing.objects.update(state=Filing.State.FILED, filed_on=filed_on)

        response = self._page()

        self.assertContains(response, f"Filed {filed_on:%-d %b %Y}.")
        self.assertNotContains(response, ">File it</a>")

    def test_holidays_that_could_not_be_refreshed_are_flagged(self) -> None:
        """A deadline that should have moved off a public holiday may not have."""
        self._issued(3)
        self.publisher.unreachable("date.nager.at")

        self.assertContains(self._page(), "A due date that falls on a holiday may be shown too early.")

    def test_another_users_taxpayer_is_not_reachable(self) -> None:
        self._issued(3)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._page().status_code == 404


class TransferTests(PageTestCase):
    """What each of the two payments is addressed to, and what else has to be written on it.

    Stated on the month's own page, which is where a transfer is made from: the amounts, the
    okres the tax carries and the deadline they share all belong to one month.

    The account numbers are asserted in `test_nrb.py`, against numbers worked out apart from the code.
    What is asserted here is that the page states them and the rest of the transfer with them:
    the symbol and the period for the tax, neither of them for the contributions.
    """

    # Made up, for the NIP of the test taxpayer: ZUS chooses the digits between its constant and
    # the NIP, so a payer's account can't be worked out. `test_nrb.py` tests the checks it passes.
    ZUS_ACCOUNT = "06 6000 0002 0260 0152 0661 1611"

    def test_the_tax_account_is_stated_with_its_symbol(self) -> None:
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "96 1010 0071 2222 5206 6116 1100")
        self.assertContains(response, "PPE")

    def test_the_zus_account_is_stated_once_zus_has_given_one(self) -> None:
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self.seller.zus_account = nrb.digits(self.ZUS_ACCOUNT)
        self.seller.save()

        self.assertContains(self._month_page(3), self.ZUS_ACCOUNT)

    def test_an_account_zus_has_not_given_yet_is_shown_as_missing(self) -> None:
        """Rather than as a blank row, which reads as a transfer needing no account."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))

        self.assertContains(
            self._month_page(3),
            f'<a href="{reverse("seller_edit", kwargs={"pk": self.seller.pk})}" class="link">'
            "Add the ZUS account to the seller</a>",
        )

    def test_the_title_a_bank_without_a_tax_form_needs_is_stated(self) -> None:
        """A przelew podatkowy is an ordinary transfer with this structured title, so a bank
        offering no such form is paid by writing the title out."""
        self._issued(3)

        self.assertContains(self._month_page(3), f"/TI/N{self.seller.nip}/OKR/{YEAR % 100}M03/SFP/PPE")

    def test_the_contribution_transfer_is_titled_skladki(self) -> None:
        """And carries neither okres nor symbol: the account identifies the payer by itself."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))

        response = self._month_page(3)
        dialog = response.content.decode().split('id="zus-dialog"')[1]

        assert "A regular transfer" in dialog
        assert 'data-copies="składki"' in dialog
        assert "Okres" not in dialog
        assert "Symbol" not in dialog

    def test_the_contribution_transfer_waits_for_the_dra(self) -> None:
        """ZUS divides a payment up according to the last DRA it holds, so the transfer's
        details are offered once the DRA is filed."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Once the DRA is filed.")
        self.assertNotContains(response, 'id="zus-dialog"')

    def test_each_field_of_a_transfer_is_copied_as_a_bank_takes_it(self) -> None:
        """The amount ungrouped, as a bank's field takes it, and the account without spaces."""
        self._issued(3)

        dialog = self._month_page(3).content.decode().split('id="tax-dialog"')[1]

        assert 'data-copies="4800.00"' in dialog
        assert 'data-copies="96101000712222520661161100"' in dialog

    def test_the_transfers_are_set_out_on_the_months_alone(self) -> None:
        """Each month's page states its own, at that month's figures."""
        self._issued(3)

        self.assertContains(self._month_page(3), "Rachunek odbiorcy")
        self.assertNotContains(self._page(), "Rachunek odbiorcy")


class HolidayApplicationPageTests(PageTestCase):
    """Where the date is stated: with the contribution it is about, not with the year's own.

    Read on a named day, because which application is still open depends on it and a test
    that read the same clock the page does would say something different every month.
    """

    def test_the_year_states_the_date_the_application_has_to_go_in_by(self) -> None:
        with today_is(datetime.date(YEAR, 1, 5)):
            response = self._page()

        self.assertContains(response, f">February {YEAR}</span>")
        self.assertContains(response, "apply by 31 Jan")
        self.assertContains(response, "Apply in eZUS during the month before.")

    def test_the_month_named_is_the_earliest_still_open(self) -> None:
        """Read in September, January's application is long gone: what is left to apply for
        is October, filed during the month the reader is standing in."""
        with today_is(datetime.date(YEAR, 9, 11)):
            response = self._page()

        self.assertContains(response, f">October {YEAR}</span>")
        self.assertNotContains(response, f">February {YEAR}</span>")

    def test_a_year_read_in_december_offers_the_january_after_it(self) -> None:
        """December's own application went in during November, but January's goes in during
        December: the last claim a year can carry is the January on the other side of it."""
        with today_is(datetime.date(YEAR, 12, 1)):
            response = self._page()

        self.assertContains(response, f">January {YEAR + 1}</span>")

    def test_a_year_already_over_states_nothing(self) -> None:
        """Every application month it carries has gone, and a date already past is not a
        deadline."""
        with today_is(datetime.date(YEAR + 1, 2, 1)):
            self.assertNotContains(self._page(), "apply by")

    def test_a_year_that_already_holds_a_granted_month_states_none_of_its_own(self) -> None:
        """One a calendar year, so what is left is the January after it, which falls in a year
        holding none."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1))

        with today_is(datetime.date(YEAR, 1, 5)):
            response = self._page()

        self.assertNotContains(response, f">February {YEAR}</span>")
        self.assertContains(response, "Taken in ")
        self.assertContains(response, f">January {YEAR + 1}</span>")


class ContributionColumnTests(PageTestCase):
    """The two ZUS columns: each half of the DRA, the regime, and the relief a month can carry."""

    def test_each_half_has_a_column_of_its_own(self) -> None:
        """They are worked out from different things and deducted differently, so they are
        stated apart; what one transfer comes to is their total, which the dialog states."""
        self._issued(3)

        response = self._page()

        self.assertContains(response, ">Społ. + FP + FS</th>")
        self.assertContains(response, ">Zdrowotne</th>")
        self.assertContains(response, money(SOCIAL_TOTAL))
        self.assertContains(response, money(LOWER_AMOUNT))

    def test_each_polish_heading_of_the_months_is_marked(self) -> None:
        self._issued(3)

        page = self._page().as_drawn
        marked = marked_terms(page[page.index(">Month</th>") : page.index(">Status</th>")])

        assert marked == ["Przychód", "Odliczenia", "Podstawa", "Ryczałt", "Społ.", "FP", "FS", "Zdrowotne"]

    def test_the_columns_carry_the_figures_and_nothing_else(self) -> None:
        """What each was worked out under is on the month's page: the table is read down for
        the amounts, and a line of explanation under every one of twelve rows is noise."""
        self._issued(3)

        response = self._page()

        self.assertNotContains(response, "pełne składki")
        self.assertContains(response, money(SOCIAL_TOTAL))

    def test_a_half_that_cannot_be_worked_out_states_no_figure(self) -> None:
        """A dash rather than a zero, and the other half is stated all the same: they are two
        figures, and one of them being unknown says nothing about the other."""
        SocialContributionYear.objects.all().delete()
        self._issued(3)

        response = self._page()

        self.assertNotContains(response, money(SOCIAL_TOTAL))
        self.assertContains(response, money(LOWER_AMOUNT))
        self.assertContains(response, "&mdash;")

    def test_the_footer_totals_each_column(self) -> None:
        self._issued(3)

        response = self._page()

        self.assertContains(response, money(SOCIAL_TOTAL * 12))
        self.assertContains(response, money(LOWER_AMOUNT * 12))

    def test_a_granted_month_shows_what_is_left_of_the_social_half(self) -> None:
        """The whole of it has fallen away, the state paying the four insurances and the two
        funds alike, which the month's page explains. Only the health half is still owed."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1))

        response = self._page()

        self.assertContains(response, money(D("0.00")))
        self.assertContains(self._month_page(3), "wakacje składkowe")

    def test_the_column_carries_no_control_of_its_own(self) -> None:
        """A row opens the month, so nothing in it is a press: claiming the relief is on the
        month's page, with everything else that acts on a month."""
        self._issued(3)

        self.assertNotContains(self._page(), "/months/3/holiday/")

    def test_a_ulga_month_states_nothing_owed_rather_than_no_figure(self) -> None:
        """Started in July, so every month the year lists is one of the six: the social half
        is zero and the health one is still owed."""
        self.seller.business_started_on = datetime.date(YEAR, 7, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        response = self._page()

        self.assertContains(response, money(D(0)))
        self.assertContains(response, money(LOWER_AMOUNT))


class ReliefsNotChosenTests(PageTestCase):
    """A seller whose reliefs the setup wizard left for later: every month's składki społeczne
    follow from them, so none is stated, and each says where to choose them instead. The health
    half does not depend on them, and is stated as ever."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.reliefs_chosen = False
        self.seller.save()
        self._issued(3)

    def test_no_month_states_the_social_half_and_each_says_why(self) -> None:
        march = self._month(3)
        skladki = march.obligations[1]

        assert march.social is None
        assert march.health == LOWER_AMOUNT
        assert (skladki.amount, skladki.reason) == (None, obligations.NO_RELIEFS)
        assert self._schedule().social_monthly is None

    def test_nothing_turning_on_the_regime_is_dated(self) -> None:
        """Neither the wakacje application, which a month under ulga na start cannot make, nor a
        re-registration, both being read off the regime the reliefs give a month."""
        schedule = self._schedule()

        assert schedule.holiday_application is None
        assert schedule.registrations == ()

    def test_the_year_says_where_to_choose_them(self) -> None:
        response = self._page()

        self.assertContains(response, "Choose your ZUS reliefs on")
        self.assertContains(response, reverse("seller_edit", kwargs={"pk": self.seller.pk}))
        self.assertNotContains(response, money(SOCIAL_TOTAL))
        self.assertContains(response, money(LOWER_AMOUNT))

    def test_the_month_states_the_reason_where_the_amount_would_be(self) -> None:
        response = self._month_page(3)

        self.assertContains(response, obligations.NO_RELIEFS.replace("'", "&#x27;"))
        self.assertNotContains(response, money(SOCIAL_TOTAL))
        self.assertNotContains(response, "Record as granted")

    def test_the_dra_is_refused_for_the_same_reason(self) -> None:
        assert dra.refusal(self._month(3), self.seller, today=datetime.date(YEAR + 1, 1, 1)) == obligations.NO_RELIEFS

    def test_a_month_whose_dra_is_filed_stays_due(self) -> None:
        """Its składki are owed whatever the reliefs are, so the month is not settled by its DRA
        and ryczałt alone: it stays due, with no figure, rather than saying Nothing to pay."""
        self._declares(datetime.date(YEAR, 3, 1))
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), str(self._month(3).tax))

        march = self._month(3)

        assert march.is_open
        assert not march.is_settled
        assert march.obligations[1].is_payable
        self.assertNotContains(self._month_page(3), "Nothing to pay")

    def test_reliefs_chosen_with_none_ticked_state_full_contributions(self) -> None:
        """Ticking none is an answer, and full contributions follow from it."""
        self.seller.reliefs_chosen = True
        self.seller.save()

        owed = self._month(3).social
        assert owed is not None
        assert owed.total == SOCIAL_TOTAL


class MonthPageTests(PageTestCase):
    """The month's own page, which is where a month is read in full and acted on."""

    def test_a_row_opens_the_month_it_is_about(self) -> None:
        """The month's name is a real link, which is what a keyboard follows, and the row
        carries the same destination for a mouse to click anywhere in."""
        self._issued(3)

        response = self._page()

        self.assertContains(response, f'data-opens-url="{self._month_url(3)}"')
        self.assertContains(response, f'<a href="{self._month_url(3)}"')

    def test_a_row_stays_a_row_of_the_table(self) -> None:
        """Overriding the implicit role of a `tr` takes its cells out of the table for a
        screen reader, and the Status, Ryczałt and ZUS columns are what the table is for."""
        self._issued(3)

        response = self._page()

        self.assertNotContains(response, 'role="link"')

    def test_the_month_states_what_it_owes_and_what_it_is_worked_out_from(self) -> None:
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "March")
        self.assertContains(response, money(D("40000.00")))
        self.assertContains(response, money(D(4800)))
        self.assertContains(response, money(SOCIAL_TOTAL + LOWER_AMOUNT))
        self.assertContains(response, "pełne składki")

    def test_the_ryczalt_is_written_out_as_the_sum_it_is(self) -> None:
        """Revenue, the deduction, the podstawa the two come to and the rate it is struck at:
        what a reader is checking is the arithmetic, so the rate stands in it rather than being
        something to work backwards from the tax."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Przychód")
        self.assertContains(response, "Odliczenia")
        self.assertContains(response, "Ryczałt rate")
        self.assertContains(response, "12%")

    @staticmethod
    def _entry(label: str, document: str, invoice: Invoice) -> str:
        """A register entry's line as the card writes it: on one line, cut short where the card is
        narrow, its label before its document, linked to the invoice."""
        link = reverse("invoice_detail", kwargs={"pk": invoice.pk})
        named = f'<a href="{link}" target="_blank" class="link shrink-0 max-w-full truncate">{document}</a>'

        return (
            '<td class="py-1 pr-3 w-full text-subtle"><div class="flex gap-1 whitespace-nowrap [contain:inline-size]" '
            f'title="{label} {document}"><span class="truncate" data-unmarked>{label}</span>{named}</div></td>'
        )

    def test_a_price_cut_carried_over_is_a_line_of_its_own(self) -> None:
        store_correction(
            self._issued(3),
            "-15000.00",
            cause=Invoice.CorrectionCause.LATER_EVENT,
            issued_on=datetime.date(YEAR, 4, 10),
        )
        self._issued(5)

        self.assertContains(self._month_page(4), f'<span class="money">{money(D("15000.00"))}</span> moves to May')
        self.assertContains(self._month_page(5), "From April")
        self.assertNotContains(self._month_page(3), "Corrections")
        self.assertContains(self._page(), f"less {money(D('15000.00'))} from April")

    def test_the_revenue_and_the_deduction_say_where_they_come_from(self) -> None:
        """The month deducts what was paid in it, usually the previous month's składki, so the
        line under it names the payment and what the next month takes; the line under the
        revenue names the invoice."""
        self._paid_zus(datetime.date(YEAR, 3, 20), social="50000.00")
        record = self._issued(3)

        month = re.sub(r"[ \n]+", " ", self._month_page(3).content.decode())

        assert self._entry("Invoice", record.number, record) in month
        assert "From payments in March, " in month
        assert f'<span class="money">{money(D("10000.00"))}</span> moves to April' in month

    def test_revenue_from_several_entries_is_written_as_their_sum(self) -> None:
        """Each entry on a line of its own, linked to the invoice it is based on, its sign
        carried by the operator beside it and, for a screen reader, by the amount, and the
        przychód struck under them."""
        march = self._issued(3, mid="4.0000")
        self._paid(march, datetime.date(YEAR, 4, 20), "3.9000")
        april = self._issued(4, mid="4.0000")

        # Spaces and newlines alone: the gap inside an amount is whitespace too.
        page = re.sub(r"[ \n]+", " ", self._month_page(4).content.decode())

        assert (
            self._entry("FX difference on", march.number, march) + " "
            '<td class="py-1 pr-5 text-right text-subtle" '
            f'aria-hidden="true">&minus;</td> <td class="py-1 text-right money text-subtle whitespace-nowrap">'
            f'<span class="sr-only">minus </span>{money(D("1000.00"))}</td>'
        ) in page
        assert (
            self._entry("Invoice", april.number, april) + " "
            '<td class="py-1 pr-5 text-right text-subtle" aria-hidden="true">+</td> '
            f'<td class="py-1 text-right money text-subtle whitespace-nowrap">{money(D("40000.00"))}</td>'
        ) in page
        assert (
            'Przychód</td> <td class="py-2 pr-5 text-right text-subtle" aria-hidden="true">=</td> '
            f'<td class="py-2 text-right money whitespace-nowrap">{money(D("39000.00"))}</td>'
        ) in page

    def test_revenue_from_one_entry_is_a_sum_like_any_other(self) -> None:
        """So the card has the same shape every month, the entry repeating the total."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        page = re.sub(r"[ \n]+", " ", self._month_page(5).content.decode())

        assert (
            self._entry("FX difference on", record.number, record) + " "
            '<td class="py-1 pr-5 text-right text-subtle" aria-hidden="true"></td>'
        ) in page
        assert (
            '<tr class="border-t border-edge"> <td class="py-2 w-full text-muted">Przychód</td> '
            '<td class="py-2 pr-5 text-right text-subtle" aria-hidden="true">=</td> '
            f'<td class="py-2 text-right money whitespace-nowrap">{money(D("1000.00"))}</td>'
        ) in page

    def test_a_month_with_no_revenue_states_it_alone(self) -> None:
        """Nothing to add up, so no sum is struck."""
        page = re.sub(r"[ \n]+", " ", self._month_page(3).content.decode())

        assert (
            '<tr> <td class="py-2 w-full text-muted">Przychód</td> '
            '<td class="py-2 pr-5 text-right text-subtle" aria-hidden="true"></td> '
            f'<td class="py-2 text-right money whitespace-nowrap">{money(D("0.00"))}</td>'
        ) in page

    def test_a_year_at_two_rates_states_the_month_s_ryczalt(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        self.assertContains(self._month_page(4), f'<span class="money text-sm">{money(D(3400))}</span>')

    def test_a_month_at_two_rates_has_a_line_for_each(self) -> None:
        """40 000 at 12% and 20 000 at 8.5% take 1 000 and 500 of the 1 500 paid: 4 680 and
        1 657.50, together 6 337.50, so 6 338."""
        self._issued(3)
        self._entry_at_8_5(3, "20000.00")
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 3, 20), social=D("1500.00"), health=D(0)
        )

        response = self._month_page(3)

        for rate, base, revenue, deducted, ryczalt in (
            ("12", D(39000), D(40000), D(1000), D(4680)),
            ("8.50", D(19500), D(20000), D(500), D("1657.50")),
        ):
            self.assertContains(
                response,
                f'{rate}% of <span class="money">{money(base)}</span><div class="text-xs text-subtle mt-0.5">'
                f'<span class="money">{money(revenue)}</span> &minus; '
                f'<span class="money">{money(deducted)}</span></div>',
            )
            self.assertContains(response, f'align-top whitespace-nowrap">{money(ryczalt)}</td>')
        self.assertContains(response, f'<span class="money text-sm">{money(D(6338))}</span>')
        self.assertNotContains(response, "Ryczałt rate")
        self.assertNotContains(response, "rounded to whole złote")

    def test_a_month_leaves_out_a_rate_it_earned_nothing_at(self) -> None:
        self._issued(3)
        self._entry_at_8_5(4, "20000.00")

        response = self._month_page(4)

        self.assertContains(response, '8.50% of <span class="money">')
        self.assertNotContains(response, '12% of <span class="money">')

    def test_an_amount_the_payer_worked_out_stays_beside_the_one_worked_out_here(self) -> None:
        """Recorded when a year at two rates had no figure: what was paid stands, against the
        register's figure, which is not a new total."""
        self._issued(3)
        self._entry_at_8_5(4, "20000.00")
        self._paid_ryczalt(datetime.date(YEAR, 4, 1), "1690.50")

        response = self._month_page(4)

        self.assertContains(
            response,
            f'<p class="notice">Paid <span class="money">{money(D("1690.50"))}</span>. Worked out from your register: '
            f'<span class="money">{money(D(1700))}</span>. Transfer the remaining '
            f'<span class="money">{money(D("9.50"))}</span>.</p>',
        )
        assert self._schedule().paid == D("1690.50")

    def test_a_year_that_billed_nothing_states_no_rate(self) -> None:
        """It holds no rate for a month to be struck at, and the month owes nothing whatever
        rate its first invoice would have carried."""
        response = self._month_page(3)

        self.assertNotContains(response, "Ryczałt rate")

    def test_each_contribution_states_the_base_and_the_rate_it_came_from(self) -> None:
        """The five differ by rate alone, all of them percentages of the one base, so the base
        heads the sum and each line carries what it was struck at."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, money(D("5652.00")))
        self.assertContains(response, "19.52%")
        self.assertContains(response, "8.00%")
        self.assertContains(response, "1.67%")
        self.assertContains(response, money(D("1103.27")))

    def test_the_base_is_not_an_addend_of_the_sum_it_heads(self) -> None:
        """Each component is a percentage of the base rather than something added to it, so the
        line that opens the sum carries no operator and the column adds up as it is read:
        1 103.27 + 452.16 + 94.39 + 0.00 comes to the 1 649.82 struck under it."""
        self._issued(3)

        body = self._month_page(3).content.decode()
        opening = body[body.index("Emerytalne") : body.index("Rentowe")]

        assert "+" not in opening

    def test_the_funds_are_added_after_the_sum_of_the_social_contributions(self) -> None:
        """FP and FS are not among the społeczne: 1 649.82, then 138.47 for the two funds."""
        self._issued(3)

        page = lxml.html.fromstring(self._month_page(3).content.decode())
        rows = [[" ".join(cell.text_content().split()) for cell in row] for row in page.iter("tr")]
        social = rows.index(["Społeczne", "=", "1 649.82"])

        assert rows[social - 1][0].startswith("Chorobowe")
        assert rows[social + 1] == ["FP + FS 2.45%", "+", "138.47"]
        assert rows[social + 2][0].startswith("Zdrowotne")

    def test_a_contribution_the_month_does_not_charge_states_the_rule(self) -> None:
        """Chorobowe is not elected here, and its zero against 2.45 percent would read as a
        base of nothing rather than as a contribution nobody is owed."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Chorobowe")
        self.assertContains(response, "not elected")

    def test_the_health_contribution_states_the_band_it_was_struck_from(self) -> None:
        """It is charged on a base of its own rather than on the social one, and which band
        applies is what moves it."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "9% of")
        self.assertContains(response, money(LOWER))
        self.assertContains(response, "the 60% band")

    def test_a_granted_month_states_that_the_state_pays_its_contributions(self) -> None:
        """The payer transfers none of them, so the components fall away and the rule that took
        them off stands in their place. The base stays: it stands for the month all the same,
        and the DRA and the two RCAs still filed on it declare what it charges."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1))
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Paid by the state for wakacje składkowe")
        self.assertContains(response, money(D("5652.00")))
        self.assertNotContains(response, "19.52%")

    def test_a_ulga_month_states_that_none_are_owed(self) -> None:
        """There is no base here at all, so there is no line of percentages to state."""
        self.seller.business_started_on = datetime.date(YEAR, 7, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        response = self._month_page(7)

        self.assertContains(response, "None owed under ulga na start")
        self.assertNotContains(response, "19.52%")

    def test_a_month_offers_the_relief_against_itself(self) -> None:
        """One month a calendar year, claimed against the month it covers."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Not taken for March.")
        self.assertContains(response, 'data-opens="holiday-dialog">Record as granted</button>')
        self.assertContains(response, "Record March as wakacje składkowe?")
        self.assertContains(response, "/months/3/holiday/")

    def test_a_year_holding_a_granted_month_greys_the_relief_and_says_which(self) -> None:
        """One month a calendar year, so another month's record is the reason."""
        self._issued(3)
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 5, 1))

        response = self._month_page(3)

        self.assertContains(response, "disabled>Record as granted</button>")
        self.assertContains(response, '<span class="reason">Taken in May.</span>')
        self.assertNotContains(response, "/months/3/holiday/")

    def test_a_granted_month_offers_to_take_it_off_again(self) -> None:
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1))

        response = self._month_page(3)

        self.assertContains(response, "/months/3/holiday/remove/")
        self.assertContains(response, "Granted for March: no składki społeczne.")
        self.assertContains(response, ">Mark as not granted</button>")

    def test_a_ulga_month_is_not_offered_the_relief(self) -> None:
        """Art. 17a ust. 1 pkt 4 asks for the insurances the relief leaves unpaid, and the
        month owes none of them for it to take off."""
        self.seller.business_started_on = datetime.date(YEAR, 7, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        response = self._month_page(7)

        self.assertContains(response, "ulga na start")
        self.assertNotContains(response, "/holiday/")

    def test_the_first_step_in_hand_has_the_filled_button(self) -> None:
        """The DRA first, then the ryczałt, which does not wait for it; the składki wait for the
        DRA and offer nothing to record yet."""
        self._issued(3)

        body = self._month_page(3).content.decode()

        assert '<button type="submit" class="btn btn-primary">Record filing</button>' in body
        assert '<button type="submit" class="btn btn-secondary">Record payment</button>' in body
        assert body.count(">Record payment</button>") == 1

    def test_the_skladki_are_in_hand_once_the_dra_is_filed(self) -> None:
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))

        body = self._month_page(3).content.decode()

        assert "Filed " in body
        assert body.count(">Record payment</button>") == 2
        assert body.index('class="btn btn-primary">Record payment') < body.index(
            'class="btn btn-secondary">Record payment'
        )

    def test_a_transfer_of_nothing_is_not_stated(self) -> None:
        """A month that billed nothing owes no ryczałt, and an account and an okres beside a
        zero would read as something to go and do."""
        response = self._month_page(3)

        self.assertContains(response, "Nothing to pay.")
        self.assertNotContains(response, 'id="tax-dialog"')

    def test_a_month_owing_nothing_at_all_says_so(self) -> None:
        SocialContributionYear.objects.all().delete()

        response = self._month_page(3)

        self.assertContains(response, "Nothing to pay.")
        self.assertContains(response, f"No contribution bases for {YEAR} yet.")

    def test_holidays_that_could_not_be_refreshed_are_flagged(self) -> None:
        """The due date stated may sit on a public holiday it should have moved off."""
        self.publisher.unreachable("date.nager.at")

        self.assertContains(self._month_page(3), "A due date that falls on a holiday may be shown too early.")

    def test_the_przychod_a_dra_declares_is_stated(self) -> None:
        """XI.13 takes the year's przychód so far, which a DRA filled in by hand needs and the
        month's own revenue does not give."""
        self._issued(3)

        self.assertContains(
            self._month_page(3),
            f'Przychód for the band: <span class="money">{money(self._month(3).declared_revenue)}</span>',
        )

    def test_a_taxpayer_with_no_nip_is_offered_no_title_to_copy(self) -> None:
        """The account, the identifier and the title all follow from the NIP."""
        self._issued(3)
        self.seller.nip = ""
        self.seller.save()

        dialog = self._month_page(3).content.decode().split('id="tax-dialog"')[1]

        assert dialog.count("Needs a NIP") == 3
        assert "/TI/N/" not in dialog
        assert 'data-copies=""' not in dialog

    def test_a_month_the_year_does_not_have_is_not_a_page(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()

        assert self._month_page(3).status_code == 404
        assert self._month_page(13).status_code == 404

    def test_another_users_taxpayer_is_not_reachable(self) -> None:
        self._issued(3)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._month_page(3).status_code == 404


class MonthStatusTests(PageTestCase):
    """The word the year's table and the month's page both say about where a month stands."""

    def _status(self, month: int, year: int = YEAR) -> str:
        """What the month's own page says, which is the same include the table uses: its chips."""
        body = self._month_page(month, year).content.decode()
        heading = body[body.index("<h1") : body.index("<p", body.index("<h1"))]

        return " + ".join(re.findall(r'<span class="chip [\w-]+">([^<]+)</span>', heading))

    def _late(self, month: int) -> str:
        days = (today_in_poland() - self._month(month).due_on).days
        return f"{days} day{'s' if days != 1 else ''} late"

    def test_a_month_still_running_is_upcoming(self) -> None:
        """December of the year running, which nothing can be paid or filed for yet."""
        assert self._status(12, YEAR + 1) == "Upcoming"

    def test_a_month_over_whose_date_has_not_come_is_due(self) -> None:
        """Its transfers and its DRA can be made, and the date they are due by is still ahead."""
        self._issued(3)

        with today_is(datetime.date(YEAR, 4, 10)):
            assert self._status(3) == "Due + DRA to file"

    def test_next_due_leaves_out_a_plain_due(self) -> None:
        """Its label says Due already; the DRA still to file is a chip of its own."""
        for number in range(1, 3):
            self._paid_ryczalt(datetime.date(YEAR, number, 1), "0")
            self._settles(datetime.date(YEAR, number, 1))
            self._declares(datetime.date(YEAR, number, 1))
        self._issued(3)

        with today_is(datetime.date(YEAR, 4, 10)):
            body = self._page().content.decode()

        card = body[body.index('aria-label="Next due"') : body.index("</section>", body.index('aria-label="Next due"'))]
        assert re.findall(r'<span class="chip [\w-]+">([^<]+)</span>', card) == ["DRA to file"]

    def test_a_month_past_its_date_is_late_by_so_many_days(self) -> None:
        """Read against today rather than against the year: an unpaid month in a year that is
        over is the thing this column exists to show."""
        self._issued(3)
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()

        assert self._month(3).due_on < today_in_poland()
        assert self._status(3) == f"{self._late(3)} + DRA to file"

    def test_a_month_with_one_transfer_recorded_is_still_owing(self) -> None:
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        assert self._status(3) == self._late(3)

    def test_a_month_with_its_transfers_recorded_still_owes_its_dra(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")
        self._settles(datetime.date(YEAR, 3, 1))

        assert self._status(3) == "DRA to file"

    def test_a_month_with_everything_recorded_is_settled(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")
        self._settles(datetime.date(YEAR, 3, 1))
        self._declares(datetime.date(YEAR, 3, 1))

        assert self._status(3) == "Settled"

    def test_a_figure_entered_after_the_press_leaves_the_month_owing(self) -> None:
        """The January sequence. Before anybody entered the year's wages the ryczałt is the
        only transfer with a figure, so recording it (and the DRA) settles the month: an
        obligation with no figure is not one this application can record. Entering the wages
        afterwards gives the month a second transfer it has not made."""
        SocialContributionYear.objects.all().delete()
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self._record(3, obligations.Kind.RYCZALT)

        assert self._status(3) == "Settled"

        SocialContributionYear.objects.create(
            year=YEAR,
            minimum_wage=MINIMUM_WAGE,
            forecast_average_wage=FORECAST_WAGE,
        )

        assert self._status(3) == self._late(3)
        assert TaxPayment.objects.count() == 1
        assert not ContributionPayment.objects.exists()

    def test_revenue_arriving_after_the_press_leaves_the_month_owing(self) -> None:
        """The other way to it. A month that billed nothing owes ZUS and no ryczałt, so
        recording the contribution (and the DRA) settles it; an invoice issued for that month
        afterwards - or a correction moving revenue into it - gives it a ryczałt still to pay."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 5, 1))
        self._record(5, obligations.Kind.SKLADKI)

        assert self._status(5) == "Settled"

        self._issued(5)

        assert self._status(5) == self._late(5)
        assert ContributionPayment.objects.count() == 1
        assert not TaxPayment.objects.filter(covers=datetime.date(YEAR, 5, 1)).exists()

    def test_a_month_nothing_can_be_worked_out_for_owes_nothing_here(self) -> None:
        """Rather than a deadline it cannot put an amount against, once its DRA is filed."""
        SocialContributionYear.objects.all().delete()
        self._declares(datetime.date(YEAR, 3, 1))

        assert self._status(3) == "Nothing to pay"


class UnpublishedYearTests(PageTestCase):
    """The year being paid for month by month is not usually the year on the page.

    ZUS announces a year's bases in January, when whoever opens this page is opening the year
    before it for the return. Left to the year's own page, an instance could be months into a
    year it cannot place a contribution in without anybody finding out.
    """

    def _current_year(self) -> int:
        return today_in_poland().year

    def test_a_current_year_nobody_has_entered_is_flagged_from_another_years_page(self) -> None:
        HealthContributionYear.objects.filter(year=self._current_year()).delete()

        self.assertContains(self._page(), f"No contribution bases for {self._current_year()} yet")

    def test_nothing_is_said_when_the_current_year_is_on_file(self) -> None:
        HealthContributionYear.objects.update_or_create(
            year=self._current_year(),
            defaults={"lower_base": LOWER, "middle_base": MIDDLE, "upper_base": UPPER},
        )

        assert f"No contribution bases for {self._current_year()}" not in self._page().content.decode()

    def test_the_year_on_the_page_is_not_flagged_twice(self) -> None:
        """Its own card says it where the year has months, and says more than this would."""
        current = self._current_year()
        HealthContributionYear.objects.filter(year=current).delete()
        self.publisher.add_country_year("PL", current + 1)

        assert self._page(year=current).content.decode().count(f"No contribution bases for {current}") == 1

    def test_a_year_with_no_months_at_all_is_still_flagged(self) -> None:
        """The case this exists for. A page with no months on it draws no health card, so the
        flag has to come from outside it - and the bases are announced in January, when the
        year being looked at is still very often another one.
        """
        HealthContributionYear.objects.filter(year=self._current_year()).delete()
        Invoice.objects.all().delete()

        response = self._page(YEAR - 2)

        self.assertContains(response, f"Nothing is due for {YEAR - 2}")
        self.assertContains(response, f"No contribution bases for {self._current_year()} yet")


class RefusedOnAMonthTests(PageTestCase):
    """What the month page shows after one of its actions is refused."""

    def test_a_refused_day_comes_back_as_it_was_typed(self) -> None:
        """Under its message, rather than the page's own default of today."""
        self._issued(3)
        typed = datetime.date(YEAR, 2, 28)

        self._record(3, obligations.Kind.RYCZALT, paid_on=typed)

        page = self._month_page(3).content.decode()
        field = re.search(r'<input[^>]*\sid="ryczalt_paid_on"[^>]*>', page, re.DOTALL)
        assert field is not None
        assert f'value="{typed.isoformat()}"' in field.group()
        assert 'aria-invalid="true"' in field.group()

    def test_a_transfer_recorded_from_another_tab_is_said_before_the_date_is_read(self) -> None:
        """The form is gone from the page, so a message under it would be said nowhere."""
        self._issued(3)
        self._record(3, obligations.Kind.RYCZALT)

        response = self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3, "kind": "ryczalt"}),
            {"paid_on": "not a day"},
        )

        assert refused(response, to=self._month_url(3)) == "Not recorded: ryczałt for March already paid."

    def test_a_month_the_year_does_not_have_takes_nothing_off(self) -> None:
        """A month before the business started has no page, and nothing is removed from it."""
        self._issued(3)
        self._record(3, obligations.Kind.RYCZALT)
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()

        assert self._remove(3, obligations.Kind.RYCZALT).status_code == 404
        assert TaxPayment.objects.exists()


class PaymentRecordTests(PageTestCase):
    """Recording what a month owed, which is the only way it can be seen to be settled.

    One press per transfer, each with the day it went: the ryczałt and the składki go to two
    payees and need not go on the same day. The amount is not typed - what is kept is what this
    application worked out.
    """

    def test_the_ryczalt_is_recorded_at_the_month_s_figure_on_the_day_given(self) -> None:
        """Only the ryczałt: the składki are a transfer of their own, still to make."""
        self._issued(3)

        response = self._record(3, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 4, 15))

        tax = TaxPayment.objects.get()
        self.assertRedirects(response, self._month_url(3))
        assert (tax.covers, tax.paid_on, tax.amount) == (datetime.date(YEAR, 3, 1), datetime.date(YEAR, 4, 15), D(4800))
        assert not ContributionPayment.objects.exists()
        assert not self._month(3).is_settled

    def test_the_skladki_are_recorded_split_for_the_deduction_on_the_day_given(self) -> None:
        """One transfer, three figures: art. 11 ust. 1 deducts the social insurances in full,
        FP and FS not at all, and ust. 1a takes half the health contribution, so a single total
        would deduct the wrong amount."""
        self._issued(3)

        response = self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 4, 18))

        contribution = ContributionPayment.objects.get()
        self.assertRedirects(response, self._month_url(3))
        assert (contribution.covers, contribution.paid_on) == (datetime.date(YEAR, 3, 1), datetime.date(YEAR, 4, 18))
        assert (contribution.social, contribution.funds, contribution.health) == (INSURANCES, FUNDS, LOWER_AMOUNT)
        assert contribution.total == SOCIAL_TOTAL + LOWER_AMOUNT
        assert self._month(3).contributions_paid == SOCIAL_TOTAL + LOWER_AMOUNT
        assert not TaxPayment.objects.exists()

    def test_fp_and_fs_paid_deduct_nothing(self) -> None:
        """Art. 26 ust. 1 pkt 2 lit. a of the PIT act, which art. 11 ust. 1 points to, names the
        pension, disability, sickness and accident insurances alone."""
        self._issued(3)

        self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 4, 18))

        register = self._schedule().register
        assert register.social_paid == INSURANCES
        assert register.deductions == INSURANCES + (LOWER_AMOUNT / 2).quantize(D("0.01"))

    def test_both_recorded_settle_the_month_on_the_later_day(self) -> None:
        """Each keeps the day it went, and the month is settled on the last of them."""
        self._issued(3)

        self._record(3, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 4, 15))
        self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 4, 18))

        month = self._month(3)
        assert month.is_settled
        assert (month.paid_on, month.contributions_paid_on) == (datetime.date(YEAR, 4, 15), datetime.date(YEAR, 4, 18))
        assert month.settled_on == datetime.date(YEAR, 4, 18)

    def test_the_figures_are_the_schedule_s_rather_than_the_request_s(self) -> None:
        """A posted amount is not what a return settles or what a DRA declares, so none is
        read: what is kept is what this application worked out, for both rows."""
        self._issued(3)

        for kind in obligations.Kind:
            self.client.post(
                reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3, "kind": kind}),
                {
                    "paid_on": today_in_poland().isoformat(),
                    "amount": "1.00",
                    "social": "1.00",
                    "health": "1.00",
                    "covers": f"{YEAR}-07-01",
                },
            )

        payment = TaxPayment.objects.get()
        assert payment.amount == D(4800)
        assert payment.covers == datetime.date(YEAR, 3, 1)
        assert ContributionPayment.objects.get().total == SOCIAL_TOTAL + LOWER_AMOUNT

    def test_what_was_kept_stays_kept_when_the_month_moves(self) -> None:
        """The reason it is stored rather than recomputed: a correction after the transfer moves
        what the month owes, and the payment has to stay what was paid for the two to disagree."""
        march = self._issued(3)
        self._issued(4)
        self._record(3, obligations.Kind.RYCZALT)

        march.delete()

        assert TaxPayment.objects.get().amount == D(4800)
        assert self._month(3).tax == D(0)

    @today_is(datetime.date(YEAR + 1, 7, 1))
    def test_a_ryczalt_paid_before_the_pit_28_was_filed_is_recorded_after_it(self) -> None:
        """A later one pays what the return left, so it is recorded against the year. The first
        filing decides: a correction filed since moves nothing."""
        self._issued(3)
        first = datetime.date(YEAR + 1, 4, 1)
        for filed_on in (first, datetime.date(YEAR + 1, 6, 1)):
            TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        refused = self.client.get(
            self._record(3, obligations.Kind.RYCZALT, paid_on=first + datetime.timedelta(days=1)).url
        )

        assert not TaxPayment.objects.exists()
        self.assertContains(
            refused,
            f"PIT-28 for {YEAR} was filed on 1 April {YEAR + 1}. "
            "Record a later payment under PIT-28 on the year&#x27;s Overview.",
        )
        self.assertContains(refused, '<details class="fold-line" open>')

        self._record(3, obligations.Kind.SKLADKI, paid_on=first + datetime.timedelta(days=1))
        self._record(3, obligations.Kind.RYCZALT, paid_on=first)

        assert TaxPayment.objects.get().paid_on == first
        assert ContributionPayment.objects.get().paid_on == first + datetime.timedelta(days=1)

    def test_decembers_ryczalt_stays_due_on_its_own_date_after_a_pit_28_sent_before_it(self) -> None:
        """It is due by 20 January whatever is filed (art. 21 ust. 1). Recorded then, it comes off what
        the return left to pay, which covers November's, due already when the return was sent."""
        self._issued(11)
        self._issued(12)
        filed_on = datetime.date(YEAR + 1, 1, 5)
        paid_on = datetime.date(YEAR + 1, 1, 18)
        with today_is(filed_on):
            balance = self._schedule().balance
            TaxReturn.objects.create(
                seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on, balance=balance
            )

        with today_is(paid_on):
            assert not self._month(11, paid_on).obligations[0].is_payable
            december = self._month(12, paid_on).obligations[0]
            assert december.is_payable
            self.assertContains(self._month_page(12), f'value="{paid_on.isoformat()}"')

            self._record(12, obligations.Kind.RYCZALT, paid_on=paid_on)

            assert TaxPayment.objects.get().covers == datetime.date(YEAR, 12, 1)
            left = [each.amount for each in self._schedule().deadlines if each.what.startswith("PIT-28 payment")]
            assert balance is not None
            assert december.amount
            assert left == [balance - december.amount]
            TaxPayment.objects.all().delete()

        overdue = datetime.date(YEAR + 1, 2, 1)
        with today_is(overdue):
            assert self._month(12, overdue).obligations[0].settled_in_return
            self.assertContains(self._month_page(12), f'max="{self._month(12).due_on.isoformat()}"')

    @today_is(datetime.date(YEAR + 1, 7, 1))
    def test_a_ryczalt_recorded_with_a_day_after_the_filing_stays_readable_and_can_be_taken_off(self) -> None:
        """One recorded before such days were refused. Taken off, it is recorded against the year
        instead, and the two are never both asked for."""
        self._issued(3)
        first = datetime.date(YEAR + 1, 4, 1)
        paid_on = first + datetime.timedelta(days=9)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=first)
        TaxPayment.objects.create(
            seller=self.seller, covers=datetime.date(YEAR, 3, 1), paid_on=paid_on, amount=self._month(3).tax
        )

        self.assertContains(self._month_page(3), "Paid on 10 Apr.")
        assert self._schedule().balance == 0
        assert obligations.DeadlineKind.RETURN_PAYMENT not in {each.kind for each in self._schedule().deadlines}

        self._remove(3, obligations.Kind.RYCZALT)

        self.assertContains(self._month_page(3), "Settled in PIT-28.")
        assert self._schedule().balance == D(4800)
        self.client.post(
            reverse("return_payment_record", kwargs={"pk": self.seller.pk, "year": YEAR}),
            {"paid_on": paid_on.isoformat(), "amount": "4800.00"},
        )
        payment = TaxPayment.objects.get()
        assert (payment.covers, payment.settles_year, payment.amount) == (None, YEAR, D(4800))
        assert all(
            each.is_settled
            for each in self._schedule().deadlines
            if each.kind is obligations.DeadlineKind.RETURN_PAYMENT
        )

    @today_is(datetime.date(YEAR + 1, 7, 1))
    def test_a_ryczalt_at_two_rates_paid_before_the_filing_is_recorded_at_its_figure(self) -> None:
        """The fold asks for the day alone, the month having a figure, and one refused comes back in the
        fold, open."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)
        record = reverse(
            "payments_record",
            kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3, "kind": obligations.Kind.RYCZALT},
        )

        page = self._month_page(3)
        self.assertContains(page, '<details class="fold-line">')
        self.assertNotContains(page, 'id="ryczalt_amount"')

        self.client.post(record, {"paid_on": ""})
        self.assertContains(self._month_page(3), '<details class="fold-line" open>')

        self.client.post(record, {"paid_on": filed_on.isoformat()})

        payment = TaxPayment.objects.get()
        assert (payment.covers, payment.paid_on) == (datetime.date(YEAR, 3, 1), filed_on)
        assert payment.amount == D(4800)
        self.assertContains(self._month_page(3), "Mark as unpaid")

    def test_december_lands_on_the_year_it_covers(self) -> None:
        """Paid in January, and it is the year it settles that the page for it belongs to."""
        self._issued(12)
        paid_on = datetime.date(YEAR + 1, 1, 20)

        with today_is(paid_on):
            response = self._record(12, obligations.Kind.RYCZALT, paid_on=paid_on)

        self.assertRedirects(response, self._month_url(12))
        assert TaxPayment.objects.get().covers == datetime.date(YEAR, 12, 1)

    def test_a_month_that_billed_nothing_has_no_ryczalt_to_record(self) -> None:
        """No revenue is no ryczałt, and a payment of nothing is not a payment - but the
        contributions are owed for the month whether or not it billed."""
        self._issued(3)

        assert refused(self._record(5, obligations.Kind.RYCZALT), to=self._month_url(5)) == (
            "Not recorded: no ryczałt due for May."
        )

        self._record(5, obligations.Kind.SKLADKI)

        assert not TaxPayment.objects.exists()
        assert ContributionPayment.objects.get().covers == datetime.date(YEAR, 5, 1)
        assert self._month(5).is_settled

    def test_a_year_whose_wages_are_missing_has_no_skladki_to_record(self) -> None:
        """There is no figure to keep, and the ZUS column carries the dash and the reason."""
        SocialContributionYear.objects.all().delete()
        self._issued(3)

        assert refused(self._record(3, obligations.Kind.SKLADKI), to=self._month_url(3)) == (
            "Not recorded: no składki due for March."
        )

        self._record(3, obligations.Kind.RYCZALT)

        assert TaxPayment.objects.count() == 1
        assert not ContributionPayment.objects.exists()
        assert self._month(3).is_settled

    def test_a_ryczalt_at_two_rates_is_recorded_at_its_figure(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        self._record(4, obligations.Kind.RYCZALT)

        assert TaxPayment.objects.get().amount == D(3400)

    def test_a_month_the_year_does_not_have_cannot_be_recorded(self) -> None:
        """It has no page to go back to, as it has none of its own."""
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()
        self._issued(9)

        response = self._record(3, obligations.Kind.RYCZALT)

        assert response.status_code == 404
        assert not TaxPayment.objects.exists()

    def test_a_transfer_already_recorded_is_not_recorded_twice(self) -> None:
        """Pressed again - a second tab, a double click - it is the same transfer, already
        recorded, and the day first recorded stands."""
        self._issued(3)
        self._record(3, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 4, 15))

        response = self._record(3, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 4, 16))

        assert refused(response, to=self._month_url(3)) == "Not recorded: ryczałt for March already paid."
        assert TaxPayment.objects.get().paid_on == datetime.date(YEAR, 4, 15)

    def test_the_other_transfer_can_still_be_recorded(self) -> None:
        """Half a month settled is not a conflict: składki recorded already leave the ryczałt
        still to pay."""
        self._issued(3)
        self._settles(datetime.date(YEAR, 3, 1))

        response = self._record(3, obligations.Kind.RYCZALT)

        self.assertRedirects(response, self._month_url(3))
        assert TaxPayment.objects.count() == 1
        assert self._month(3).is_settled

    def test_a_day_that_has_not_arrived_is_refused(self) -> None:
        self._issued(3)

        response = self._record(3, obligations.Kind.RYCZALT, paid_on=today_in_poland() + datetime.timedelta(days=1))

        assert refused(response, to=self._month_url(3), field="ryczalt_paid_on") == (
            f"Enter a date from 1 March {YEAR} to today."
        )
        assert not TaxPayment.objects.exists()

    def test_a_day_before_the_month_began_is_refused(self) -> None:
        """A transfer for March cannot have gone in February."""
        self._issued(3)

        response = self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 2, 28))

        assert refused(response, to=self._month_url(3), field="skladki_paid_on") == (
            f"Enter a date from 1 March {YEAR} to today."
        )
        assert not ContributionPayment.objects.exists()

    def test_the_first_of_the_month_is_accepted(self) -> None:
        self._issued(3)

        self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 3, 1))

        assert ContributionPayment.objects.get().paid_on == datetime.date(YEAR, 3, 1)

    def test_a_day_that_is_not_a_date_is_refused(self) -> None:
        self._issued(3)

        response = self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3, "kind": "ryczalt"}),
            {"paid_on": "the twentieth"},
        )

        assert refused(response, to=self._month_url(3), field="ryczalt_paid_on") == "Enter a valid date."
        assert not TaxPayment.objects.exists()

    def test_a_transfer_that_is_neither_kind_is_not_found(self) -> None:
        self._issued(3)

        assert self._record(3, "vat").status_code == 404  # ty: ignore[invalid-argument-type]
        assert self._remove(3, "vat").status_code == 404  # ty: ignore[invalid-argument-type]

    def test_each_transfer_carries_its_own_press_until_it_is_recorded(self) -> None:
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))

        self.assertContains(self._month_page(3), ">Record payment</button>", count=2)

        self._record(3, obligations.Kind.RYCZALT)

        self.assertContains(self._month_page(3), ">Record payment</button>", count=1)
        self.assertContains(self._month_page(3), '/months/3/payments/skladki/"')

        self._record(3, obligations.Kind.SKLADKI)

        self.assertNotContains(self._month_page(3), ">Record payment</button>")

    def test_a_month_not_yet_begun_offers_no_press(self) -> None:
        """No transfer for it can have gone yet, so the day it can be recorded from is said."""
        self._issued(3)

        with today_is(datetime.date(YEAR, 2, 10)):
            response = self._month_page(3)

        self.assertNotContains(response, ">Record payment</button>")
        self.assertContains(response, "From 1 March.")

    def test_the_month_page_states_both_of_that_month_s_transfers(self) -> None:
        """What to put in each field of each: the amounts, the two accounts, the okres the tax
        one carries and the deadline they share."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))

        response = self._month_page(3)

        self.assertContains(response, "Ryczałt for March")
        self.assertContains(response, ">PPE<")
        self.assertContains(response, money(D(4800)))
        self.assertContains(response, f"/TI/N{self.seller.nip}/OKR/{YEAR % 100}M03/SFP/PPE")
        self.assertContains(response, "Składki for March")
        self.assertContains(response, "Zakład Ubezpieczeń Społecznych")
        self.assertContains(response, money(SOCIAL_TOTAL + LOWER_AMOUNT))

    def test_the_month_page_breaks_the_contribution_down_by_component(self) -> None:
        """It is one transfer, and the components are what its DRA is checked against."""
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, "Emerytalne")
        self.assertContains(response, money(D("1103.27")))
        self.assertContains(response, "FP + FS")

    def test_the_month_states_the_podstawa_it_declares(self) -> None:
        """Art. 63 § 1 rounds the podstawa for every period one is computed for, so a month
        declares the whole-złote figure and the ryczałt beside it comes from that. Revenue less
        the deduction is stated under it, that subtraction being the one a reader checks."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 3, 20), social="35829.17")

        response = self._month_page(3)

        self.assertContains(response, money(D("4171.00")))
        self.assertContains(response, money(D("4170.83")))
        self.assertContains(response, "to whole złote")

    def test_the_month_page_says_what_it_could_not_work_out(self) -> None:
        """The month still owes it, so the half that cannot be stated is named rather than
        quietly left off the page."""
        SocialContributionYear.objects.all().delete()
        self._issued(3)

        response = self._month_page(3)

        self.assertContains(response, f"No contribution bases for {YEAR} yet.")

    def test_a_month_already_recorded_shows_as_settled(self) -> None:
        """Nothing left to pay, so nothing to press, and the year's row says so in a word."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self._record_both(3)

        self.assertNotContains(self._month_page(3), ">Record payment</button>")
        self.assertContains(self._page(), "Settled")

    def test_a_month_whose_ryczalt_rose_after_it_was_paid_is_not_settled(self) -> None:
        """Revenue added after the ryczałt was paid leaves the rest to transfer: the month's page,
        the year's row and its Next due all say the month is still owed. The business starts in
        March, so March is the year's only month."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 1)
        self.seller.save()
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self._record_both(3)
        TaxPayment.objects.update(amount=F("amount") - 100)
        settled = '<span class="chip chip-paid">Settled</span>'

        month_page = self._month_page(3)
        year_page = self._page()

        self.assertContains(month_page, 'Transfer the remaining <span class="money">100.00</span>.')
        self.assertNotContains(month_page, settled)
        self.assertNotContains(year_page, settled)
        self.assertNotContains(year_page, f"Every month of {YEAR} is settled.")
        self.assertContains(year_page, f">{datetime.date(YEAR, 3, 1):%B}</span>")
        self.assertContains(year_page, '<div class="money text-sm mt-1">100.00 left</div>')

    def test_a_ryczalt_rise_a_filed_pit_28_settled_is_not_asked_for_again(self) -> None:
        """The return's balance took in the rest, so the month's ryczałt card says so and the
        month reads Settled."""
        self._issued(3)
        self._declares(datetime.date(YEAR, 3, 1))
        self._record_both(3)
        TaxPayment.objects.update(amount=F("amount") - 100)
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 4, 1)
        )

        response = self._month_page(3)

        self.assertContains(response, "Settled in PIT-28.")
        self.assertNotContains(response, "Transfer the remaining")
        self.assertContains(response, '<span class="chip chip-paid">Settled</span>')

    def test_a_ryczalt_unpaid_when_the_pit_28_was_filed_is_settled_by_it(self) -> None:
        """The PIT-28 payment is what is due, so neither the month's page nor the year's row asks
        for the month's transfer too. One made before the filing can still be recorded, in a fold."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 1)
        self.seller.save()
        self._issued(3)
        for month in range(3, 13):
            self._declares(datetime.date(YEAR, month, 1))
            self._settles(datetime.date(YEAR, month, 1))
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR + 1, 4, 1)
        )

        month_page = self._month_page(3)

        self.assertContains(month_page, "Settled in PIT-28.")
        self.assertContains(month_page, '<span class="chip chip-paid">Settled</span>')
        self.assertContains(month_page, "Paid before the PIT-28 was filed")
        self.assertContains(month_page, f'max="{YEAR + 1}-04-01"')
        self.assertNotContains(month_page, "Transfer details")
        self.assertContains(self._page(), f"Every month of {YEAR} is settled.")

    def test_each_transfer_can_be_taken_off_as_paid_on_its_own(self) -> None:
        """One marked wrongly misstates what the return settles, and the other one stands."""
        self._issued(3)
        self._record_both(3)

        response = self._remove(3, obligations.Kind.RYCZALT)

        self.assertRedirects(response, self._month_url(3))
        assert not TaxPayment.objects.exists()
        assert ContributionPayment.objects.count() == 1

        self._remove(3, obligations.Kind.SKLADKI)

        assert not ContributionPayment.objects.exists()

    def test_taking_the_ryczalt_off_clears_every_ryczalt_payment_recorded_for_the_month(self) -> None:
        """The page states the transfer as paid, so what comes off is the transfer, however
        many payments made it up."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "2000")
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "2800")

        self._remove(3, obligations.Kind.RYCZALT)

        assert not TaxPayment.objects.exists()

    def test_taking_the_skladki_off_leaves_a_contribution_covering_no_month_alone(self) -> None:
        """One recorded against no month settled none, so it is not one of the month's to clear -
        and it is still what a year deducts under art. 11."""
        self._issued(3)
        self._record(3, obligations.Kind.SKLADKI)
        self._paid_zus(datetime.date(YEAR, 3, 20), social="500", health="100")

        self._remove(3, obligations.Kind.SKLADKI)

        assert [payment.covers for payment in ContributionPayment.objects.all()] == [None]

    def test_taking_off_a_month_leaves_the_others_alone(self) -> None:
        self._issued(3)
        self._issued(4)
        self._record(3, obligations.Kind.RYCZALT)
        self._record(4, obligations.Kind.RYCZALT)

        self._remove(3, obligations.Kind.RYCZALT)

        assert [payment.covers.month for payment in TaxPayment.objects.all()] == [4]  # ty: ignore[missing-union-attribute]

    def test_a_month_that_is_not_a_month_cannot_be_taken_off(self) -> None:
        assert self._remove(13, obligations.Kind.RYCZALT).status_code == 404

    def test_the_press_that_takes_it_off_is_under_the_transfer(self) -> None:
        self._issued(3)
        self._record(3, obligations.Kind.RYCZALT)

        response = self._month_page(3)

        self.assertContains(response, "/months/3/payments/ryczalt/remove/")
        self.assertNotContains(response, "/months/3/payments/skladki/remove/")

    def test_a_transfer_paid_at_a_figure_now_nothing_can_still_be_taken_off(self) -> None:
        """A correction that took the month's revenue away after the ryczałt went leaves no
        transfer to state, and the one recorded is still there to be taken off."""
        march = self._issued(3)
        self._record(3, obligations.Kind.RYCZALT)

        march.delete()

        self.assertContains(self._month_page(3), "/months/3/payments/ryczalt/remove/")

    def test_a_settled_month_states_the_day_it_was_settled(self) -> None:
        """The last of its transfers to be recorded, on the month's own page; the year's table
        says only that it is settled."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800", on=datetime.date(YEAR, 4, 15))
        self._settles(datetime.date(YEAR, 3, 1), on=datetime.date(YEAR, 4, 18))
        self._declares(datetime.date(YEAR, 3, 1))

        response = self._month_page(3)

        self.assertContains(response, "Paid on 15 Apr.")
        self.assertContains(response, "Paid on 18 Apr.")
        self.assertContains(response, ">Mark as unpaid</button>", count=2)
        self.assertContains(self._page(), "Settled")

    def test_a_month_paid_at_a_figure_it_no_longer_owes_states_that_figure(self) -> None:
        """The one time an amount is worth restating: a correction moved the month after the
        transfer went, so what was paid and what is owed have come apart. Which of the two
        transfers it was is named, the month having made both. The figure is stated as the total,
        and what is left to transfer apart from it."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4500")
        self._settles(datetime.date(YEAR, 3, 1))
        owed = self._month(3).tax

        response = self._month_page(3)

        assert owed is not None
        assert owed > D(4500)
        self.assertContains(response, f'Paid <span class="money">{money(D("4500.00"))}</span>.')
        self.assertContains(response, f'New total: <span class="money">{money(owed)}</span>.')
        self.assertContains(response, f'Transfer the remaining <span class="money">{money(owed - D(4500))}</span>.')
        self.assertNotContains(response, "Overpaid by")

    def test_a_payment_with_fp_and_fs_no_longer_owed_is_overpaid_by_them(self) -> None:
        """Recorded before the PESEL was entered, which says a woman past 55. The payment keeps its
        split, so the deduction leaves FP and FS out as before."""
        self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 4, 18))
        self.seller.pesel = "60031400028"
        self.seller.save()

        response = self._month_page(3)

        self.assertContains(response, f'Overpaid by <span class="money">{money(FUNDS)}</span>.')
        self.assertContains(response, "not owed from age 55")
        paid = ContributionPayment.objects.get(seller=self.seller)
        assert (paid.social, paid.funds, paid.health) == (INSURANCES, FUNDS, LOWER_AMOUNT)
        assert self._schedule().months[3].deductible == INSURANCES + D("249.18")

    def test_a_contribution_recorded_later_but_paid_earlier_shows_the_ryczalt_it_moved(self) -> None:
        """Entered out of order: April's ryczałt first, then March's składki, which went in
        April. Art. 11 deducts that contribution from April, so April now owes less than the
        ryczałt recorded for it, and its page says so."""
        self._issued(3)
        self._issued(4)
        self._record(4, obligations.Kind.RYCZALT, paid_on=datetime.date(YEAR, 5, 20))

        self._record(3, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 4, 18))

        owed = self._month(4).tax
        paid = TaxPayment.objects.get().amount
        assert owed < paid
        response = self._month_page(4)
        self.assertContains(response, f'New total: <span class="money">{money(owed)}</span>.')
        self.assertContains(response, f'Overpaid by <span class="money">{money(paid - owed)}</span>.')
        self.assertNotContains(response, "Transfer the remaining")

    def test_the_year_states_its_own_figure_and_the_balance(self) -> None:
        """The annual figure is taken over the whole year rather than the twelve monthly ones
        added up, and the balance is what the return settles."""
        self._issued(3)
        self._issued(4)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")

        response = self._page()

        self.assertContains(response, f"PIT-28 for {YEAR}")
        self.assertContains(response, money(D(9600)))
        self.assertContains(response, money(D("4800.00")))
        self.assertContains(response, "Left to pay")
        self.assertNotContains(response, "Overpaid")

    def test_a_year_at_two_rates_states_its_balance(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        response = self._page()

        self.assertContains(response, money(D(8200)))
        self.assertContains(response, "Left to pay")
        self.assertContains(response, f'12% of <span class="money">{money(D(40000))}</span>')
        self.assertContains(response, f'8.50% of <span class="money">{money(D(40000))}</span>')
        self.assertNotContains(response, "Ryczałt rate")

    def test_another_users_taxpayer_cannot_be_recorded_against(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")
        payment = TaxPayment.objects.get()
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._record(4, obligations.Kind.RYCZALT).status_code == 404
        assert self._remove(3, obligations.Kind.RYCZALT).status_code == 404
        assert TaxPayment.objects.filter(pk=payment.pk).exists()
        assert TaxPayment.objects.count() == 1


class AnnualFigureTests(PageTestCase):
    """The year as the return takes it, which is one card rather than a figure per page.

    The whole computation stands together - revenue, the contributions deducted against it,
    the base, the tax, and what is left to send - because a return is filled in from it and a
    figure assembled out of two pages is one nobody can check.
    """

    def test_the_computation_runs_from_revenue_to_the_balance(self) -> None:
        """The ryczałt paid comes to more than the year's, so the balance is said to be overpaid,
        as an amount rather than a negative one left to pay."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 4, 20), social="1600.00", health="900.00")
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4560")

        response = self._page()

        self.assertContains(response, f"PIT-28 for {YEAR}")
        self.assertContains(response, money(D("40000.00")))
        self.assertContains(response, money(D("1600.00")))
        self.assertContains(response, money(D("37950.00")))
        self.assertContains(response, "Overpaid")
        self.assertNotContains(response, "Left to pay")
        self.assertContains(response, f'whitespace-nowrap">{money(D("6.00"))}</td>')

    def test_the_podstawa_stated_is_the_one_the_rate_touches(self) -> None:
        """Art. 63 § 1 rounds the base as well as the tax, so the figure PIT-28 carries is the
        whole-złote one and multiplying the unrounded sum by the rate does not reproduce the
        tax below it. What the subtractions came to is stated under it, being a figure a reader
        checks too."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 4, 20), social="1600.00", health="900.01")

        response = self._page()

        self.assertContains(response, money(D("37950.00")))
        self.assertContains(response, money(D("37949.99")))
        self.assertContains(response, "to whole")

    def test_the_health_half_is_subtracted_rather_than_the_whole(self) -> None:
        """The column is a sum somebody checks by adding it up, so what stands in it is the
        figure art. 11 ust. 1a actually takes off. What was paid is the working beneath it."""
        self._issued(3)
        self._paid_zus(datetime.date(YEAR, 4, 20), social="1600.00", health="900.00")

        response = self._page()

        self.assertContains(response, money(D("450.00")))
        self.assertContains(response, money(D("900.00")))
        self.assertContains(response, "&divide; 2")

    def test_the_contributions_the_deduction_is_made_of_are_listed(self) -> None:
        """What answers a year that deducts a surprising amount: the transfers themselves,
        each saying what it settles."""
        self._issued(3)
        self._settles(datetime.date(YEAR, 3, 1))

        response = self._page()

        self.assertContains(response, "ZUS payments")
        self.assertContains(response, f'<td class="py-2.5 px-5 text-muted">{datetime.date(YEAR, 3, 1):%B}</td>')

    def test_the_listed_contributions_add_up_to_the_transfers_fp_and_fs_included(self) -> None:
        """FP and FS are not deducted, but each transfer carries them, so the card states them in
        a column of their own and its total."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller,
            paid_on=datetime.date(YEAR, 4, 20),
            social=D("1600.00"),
            funds=D("123.45"),
            health=D("900.00"),
        )
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 5, 20), social=D("1600.00"), funds=D("100.00")
        )

        response = self._page()

        self.assertContains(response, ">FP + FS</th>")
        self.assertContains(response, money(D("123.45")))
        self.assertContains(response, money(D("223.45")))

    def test_a_year_that_paid_no_contributions_says_so(self) -> None:
        """The absence of a table is not an answer, and a year deducting nothing is worth
        stating outright - it is the reason the base equals the revenue."""
        self._issued(3)

        self.assertContains(self._page(), f"None in {YEAR}.")

    def test_no_contribution_is_entered_on_the_year_s_page(self) -> None:
        """In a year kept here each is recorded on its month's page, so the same transfer is not
        recorded twice, which would deduct it twice."""
        self._issued(3)

        self.assertContains(self._month_page(3), 'name="health"')
        self.assertNotContains(self._page(), 'name="health"')


class HolidayRecordTests(PageTestCase):
    """Wakacje składkowe, art. 17a: one month a year the state pays the whole social half.

    Recorded rather than worked out, the month being a choice ZUS grants or refuses. What the
    arithmetic then does with it is asserted in `test_contributions.py`; what is asserted here
    is which months this application will accept.
    """

    def _claim(self, month: int, year: int = YEAR):  # noqa: ANN202
        return self.client.post(
            reverse("contribution_holiday_record", kwargs={"pk": self.seller.pk, "year": year, "month": month}),
        )

    def _release(self, month: int, year: int = YEAR):  # noqa: ANN202
        return self.client.post(
            reverse("contribution_holiday_remove", kwargs={"pk": self.seller.pk, "year": year, "month": month}),
        )

    def test_a_granted_month_is_recorded_and_falls_away(self) -> None:
        """The whole social half goes, FP and FS with the four insurances, and the health
        contribution is all the month still owes."""
        response = self._claim(3)

        self.assertRedirects(response, self._month_url(3))
        assert ContributionHoliday.objects.get().month == datetime.date(YEAR, 3, 1)

        march = self._month(3)
        assert march.social is not None
        assert march.social.exempt
        assert march.social.total == D(0)
        assert march.dra_total == LOWER_AMOUNT

    def test_a_month_the_deadline_cannot_offer_is_refused(self) -> None:
        """One predicate for the date and for the press. Started in January under ulga na
        start through June, July is the first insured month and September the first claimable
        one: August is insured itself but the month before its application is not."""
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        response = self._claim(8)

        assert refused(response, to=self._month_url(8)) == (
            "Not recorded: wakacje składkowe need składki społeczne owed two months before. "
            "Months on ulga na start or insured elsewhere don't count."
        )
        assert not ContributionHoliday.objects.exists()
        assert obligations.is_claimable(self.seller, datetime.date(YEAR, 9, 1))

    def test_a_month_under_ulga_na_start_is_refused(self) -> None:
        """Art. 17a ust. 1 pkt 4 asks for the insurances the relief leaves unpaid."""
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        response = self._claim(3)

        assert "ulga na start" in refused(response, to=self._month_url(3))
        assert not ContributionHoliday.objects.exists()

    def test_a_year_that_already_holds_one_says_which_month_has_it(self) -> None:
        self._claim(3)

        response = self._claim(7)

        assert refused(response, to=self._month_url(7)) == (
            "Not recorded: wakacje składkowe already taken in March. You can take one month a year."
        )
        assert ContributionHoliday.objects.count() == 1

    def test_claiming_the_same_month_again_changes_nothing(self) -> None:
        """A second press is the month already recorded rather than a second application."""
        self._claim(3)

        response = self._claim(3)

        self.assertRedirects(response, self._month_url(3))
        assert ContributionHoliday.objects.count() == 1

    def test_a_month_before_the_business_started_is_refused(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()

        assert self._claim(3).status_code == 404
        assert not ContributionHoliday.objects.exists()

    def test_a_month_that_is_not_a_month_is_refused(self) -> None:
        assert self._claim(13).status_code == 404
        assert self._release(13).status_code == 404

    def test_a_granted_month_can_be_taken_off_again(self) -> None:
        """An application refused, or one recorded against the wrong month."""
        self._claim(3)

        response = self._release(3)

        self.assertRedirects(response, self._month_url(3))
        assert not ContributionHoliday.objects.exists()
        assert self._month(3).dra_total == SOCIAL_TOTAL + LOWER_AMOUNT

    def test_the_year_can_hold_another_one_once_it_is_taken_off(self) -> None:
        self._claim(3)
        self._release(3)

        self._claim(7)

        assert ContributionHoliday.objects.get().month == datetime.date(YEAR, 7, 1)

    def test_another_users_taxpayer_cannot_be_claimed_for(self) -> None:
        self._claim(3)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._claim(7).status_code == 404
        assert self._release(3).status_code == 404
        assert ContributionHoliday.objects.count() == 1


class DeclarationTests(PageTestCase):
    """The month's ZUS DRA, filed in eZUS and recorded here as filed.

    Every insured month owes one by the 20th, whatever its transfers stand at, so it is stated
    and tracked on its own: a month whose transfers are recorded still has the DRA to file.
    """

    def _declare(  # noqa: ANN202
        self, month: int, year: int = YEAR, filed_on: datetime.date | None = None, health: str = str(LOWER_AMOUNT)
    ):
        return self.client.post(
            self._record_url(month, year),
            {"filed_on": (filed_on or today_in_poland()).isoformat(), "health": health},
        )

    def _record_url(self, month: int, year: int = YEAR) -> str:
        """Where the press recording the DRA as filed posts, which is how a page offering it is told."""
        return reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": year, "month": month})

    def _undeclare(self, month: int, year: int = YEAR):  # noqa: ANN202
        return self.client.post(
            reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": year, "month": month}),
        )

    def test_a_filed_dra_is_recorded_against_its_month_dated_today(self) -> None:
        response = self._declare(3)

        declaration = ContributionDeclaration.objects.get()
        self.assertRedirects(response, self._month_url(3))
        assert (declaration.month, declaration.filed_on, declaration.health) == (
            datetime.date(YEAR, 3, 1),
            today_in_poland(),
            LOWER_AMOUNT,
        )
        assert self._month(3).dra_filed_on == today_in_poland()

    def test_the_press_offers_the_health_contribution_worked_out(self) -> None:
        """What the KEDU file states, which is what a DRA imported from it declared."""
        response = self._month_page(3)

        self.assertContains(response, 'id="dra_health"')
        self.assertContains(response, f'value="{LOWER_AMOUNT}"')

    def test_a_health_contribution_that_is_not_one_is_refused(self) -> None:
        for typed in ("", "0", "-5", "abc", "1.234", "4e2", "1_000", "NaN", "Infinity"):
            with self.subTest(typed=typed):
                response = self._declare(3, health=typed)

                assert refused(response, to=self._month_url(3), field="dra_health") == (
                    "Enter the amount, such as 830.58."
                )
        assert not ContributionDeclaration.objects.exists()

    def test_a_figure_typed_in_is_the_one_kept(self) -> None:
        """A DRA filled in with ePłatnik's wizard declares what was typed there."""
        self._declare(3, health="512.34")

        assert ContributionDeclaration.objects.get().health == D("512.34")
        assert self._month(3).health == D("512.34")

    def test_a_dra_filed_before_it_was_recorded_keeps_the_day_it_went(self) -> None:
        """The day is the one thing kept, and it is shown as fact wherever the month is."""
        filed_on = datetime.date(YEAR, 4, 14)

        response = self._declare(3, filed_on=filed_on)

        self.assertRedirects(response, self._month_url(3))
        assert ContributionDeclaration.objects.get().filed_on == filed_on

    def test_a_day_that_has_not_arrived_is_refused(self) -> None:
        response = self._declare(3, filed_on=today_in_poland() + datetime.timedelta(days=1))

        assert refused(response, to=self._month_url(3), field="dra_filed_on") == (
            f"Enter a date from 1 April {YEAR} to today."
        )
        assert not ContributionDeclaration.objects.exists()

    def test_a_day_before_the_month_is_over_is_refused(self) -> None:
        """No DRA for a month can be filed until the month has ended."""
        response = self._declare(3, filed_on=datetime.date(YEAR, 3, 31))

        assert refused(response, to=self._month_url(3), field="dra_filed_on") == (
            f"Enter a date from 1 April {YEAR} to today."
        )
        assert not ContributionDeclaration.objects.exists()

    def test_a_month_not_over_yet_is_refused(self) -> None:
        """A mis-press on the month under way, which would silence its alarms."""
        with today_is(datetime.date(YEAR, 3, 15)):
            response = self._declare(3)

        assert refused(response, to=self._month_url(3), field="dra_filed_on") == (
            f"Enter a date from 1 April {YEAR} to today."
        )
        assert not ContributionDeclaration.objects.exists()

    def test_something_that_is_not_a_date_is_refused(self) -> None:
        response = self.client.post(
            reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}),
            {"filed_on": "soon"},
        )

        assert refused(response, to=self._month_url(3), field="dra_filed_on") == "Enter a valid date."
        assert not ContributionDeclaration.objects.exists()

    def test_recording_it_again_keeps_what_it_was_first_recorded_with(self) -> None:
        first = datetime.date(YEAR, 4, 3)
        ContributionDeclaration.objects.create(
            seller=self.seller, month=datetime.date(YEAR, 3, 1), filed_on=first, health=LOWER_AMOUNT
        )

        response = self._declare(3, health="600.00")

        self.assertRedirects(response, self._month_url(3))
        declaration = ContributionDeclaration.objects.get()
        assert (declaration.filed_on, declaration.health) == (first, LOWER_AMOUNT)

    def test_it_can_be_taken_off_again(self) -> None:
        """A DRA recorded against the wrong month."""
        self._declare(3)

        response = self._undeclare(3)

        self.assertRedirects(response, self._month_url(3))
        assert not ContributionDeclaration.objects.exists()
        assert not self._month(3).is_declared

    def test_a_month_before_the_business_started_is_refused(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()

        assert self._declare(3).status_code == 404
        assert not ContributionDeclaration.objects.exists()

    def test_a_month_that_is_not_a_month_is_refused(self) -> None:
        assert self._declare(13).status_code == 404
        assert self._undeclare(13).status_code == 404

    def test_another_users_taxpayer_cannot_be_declared_for(self) -> None:
        self._declare(3)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._declare(7).status_code == 404
        assert self._undeclare(3).status_code == 404
        assert ContributionDeclaration.objects.count() == 1

    def test_a_month_paid_but_not_declared_is_still_open(self) -> None:
        """ZUS divides a payment up by the last declaration it holds, so a transfer with no DRA
        behind it leaves the month undone."""
        self._issued(3)
        self._record_both(3)

        assert self._month(3).is_settled
        assert self._month(3).is_open

        self._declare(3)

        assert not self._month(3).is_open

    def test_the_month_page_offers_the_file_and_the_press(self) -> None:
        """The DRA is offered as the KEDU file to import; how to import it is the guide's, behind
        the step's mark."""
        self.seller.pesel = "85031401237"
        self.seller.regon = "123456785"
        self.seller.short_name = "Sarniecki Software"
        self.seller.save()

        response = self._month_page(3)

        self.assertContains(response, ">DRA</h2>")
        self.assertContains(response, "Not filed.")
        self.assertContains(
            response, reverse("declaration_file", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3})
        )
        self.assertContains(response, "/guide/taxes/#dra")
        self.assertContains(response, f'action="{self._record_url(3)}"')
        self.assertContains(response, f'min="{YEAR}-04-01"')

    def test_the_press_is_offered_only_once_the_month_is_over(self) -> None:
        with today_is(datetime.date(YEAR, 3, 15)):
            response = self._month_page(3)

        self.assertContains(response, ">DRA</h2>")
        self.assertNotContains(response, f'action="{self._record_url(3)}"')
        self.assertContains(response, f"From 1 April {YEAR}.")

    def test_a_filed_dra_shows_the_day_it_was_recorded(self) -> None:
        ContributionDeclaration.objects.create(
            seller=self.seller, month=datetime.date(YEAR, 3, 1), filed_on=datetime.date(YEAR, 4, 3), health=LOWER_AMOUNT
        )

        response = self._month_page(3)

        self.assertContains(
            response, f'Filed 3 Apr. Składka zdrowotna <span class="money">{money(LOWER_AMOUNT)}</span>.'
        )
        self.assertContains(
            response, reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3})
        )
        self.assertContains(response, ">Mark as not filed</button>")
        self.assertNotContains(response, f'action="{self._record_url(3)}"')

    def test_the_month_the_business_started_part_way_through_has_its_file(self) -> None:
        """A DRA of one insurance title goes alone, on the base of the days insured."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 15)
        self.seller.pesel = "85031401237"
        self.seller.regon = "123456785"
        self.seller.short_name = "Sarniecki Software"
        self.seller.save()

        response = self._month_page(3)

        self.assertContains(response, "Download KEDU file")
        self.assertContains(response, f'Podstawa <span class="money text-ink">{money(D("3099.48"))}</span>')
        self.assertContains(response, "pełne składki, 17 days insured")
        self.assertNotContains(self._month_page(4), "days insured")

    def test_a_wakacje_month_is_filled_in_by_hand(self) -> None:
        """Its DRA goes with two ZUS RCA, which the file does not carry: the step says so in
        place of the download."""
        self.client.post(
            reverse("contribution_holiday_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}),
        )

        self.assertContains(
            self._month_page(3), "This month needs two ZUS RCA. Fill in the DRA with ePłatnik's wizard."
        )
        self.assertNotContains(self._month_page(4), "two ZUS RCA")

    def test_april_carries_the_settlement_of_the_year_before(self) -> None:
        """Only once there is a year before: the business started in January of it."""
        self.assertContains(self._month_page(4), "April&#x27;s DRA includes the rozliczenie składki zdrowotnej")
        self.assertNotContains(self._month_page(3), "April&#x27;s DRA includes the rozliczenie")

    def test_april_2022_carries_no_settlement(self) -> None:
        """The annual settlement began with 2022's contributions, first settled in April 2023."""
        self.seller.business_started_on = datetime.date(2021, 1, 1)
        self.seller.save()
        self.publisher.add_country_year("PL", 2022)
        self.publisher.add_country_year("PL", 2023)
        (april_2022,) = [month for month in obligations.schedule(self.seller, 2022, set()).months if month.month == 4]
        (april_2023,) = [month for month in obligations.schedule(self.seller, 2023, set()).months if month.month == 4]

        self.assertNotContains(self._month_page(4, year=2022), "April&#x27;s DRA includes the rozliczenie")
        assert not dra.settles(april_2022, self.seller)
        assert dra.settles(april_2023, self.seller)

    def test_a_month_before_2022_owes_no_dra(self) -> None:
        """Art. 47 ust. 2a let a payer insuring only themselves skip it until then."""
        self.seller.business_started_on = datetime.date(2021, 1, 1)
        self.seller.save()
        self.publisher.add_country_year("PL", 2021)
        self.publisher.add_country_year("PL", 2022)

        (march,) = [month for month in obligations.schedule(self.seller, 2021, set()).months if month.month == 3]
        assert not march.owes_declaration
        assert march.is_open == march.is_payable

        response = self._month_page(3, year=2021)
        self.assertNotContains(response, ">DRA</h2>")
        self.assertNotContains(response, "DRA to file")

        assert refused(self._declare(3, year=2021), to=self._month_url(3, year=2021)) == (
            "Not recorded: no DRA is owed for March."
        )
        assert not ContributionDeclaration.objects.exists()

    def test_january_2022_owes_one(self) -> None:
        self.seller.business_started_on = datetime.date(2021, 1, 1)
        self.seller.save()

        (january,) = [month for month in obligations.schedule(self.seller, 2022, set()).months if month.month == 1]
        assert january.owes_declaration
        assert january.is_open

    def test_the_first_april_carries_no_settlement(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.save()

        self.assertNotContains(self._month_page(4), "April&#x27;s DRA includes the rozliczenie")

    def test_the_status_says_the_dra_is_to_file_once_the_month_is_over(self) -> None:
        with today_is(datetime.date(YEAR, 3, 15)):
            self.assertNotContains(self._month_page(3), "DRA to file")

        with today_is(datetime.date(YEAR, 4, 5)):
            self.assertContains(self._month_page(3), "DRA to file")

    def test_the_status_says_the_dra_is_late_past_its_date(self) -> None:
        self.assertContains(self._month_page(3), '<span class="chip chip-overdue">DRA to file</span>')

        self._declare(3)

        self.assertNotContains(self._month_page(3), "DRA to file")


class FiledHealthTests(PageTestCase):
    """The składka zdrowotna a DRA filed here declared, which stands for the month once filed.

    The annual settlement takes off what the monthly DRAs declared (art. 81 ust. 2j ustawy o
    świadczeniach). January is filed in the lower band; an invoice put in afterwards takes its
    przychód past 60 000, so the month now works out in the middle one. Read while ZUS still takes a
    corrected DRA for it.
    """

    # The last day it does (art. 81 ust. 2y), which a weekend moves.
    CORRECT_BY = obligations.working_day(datetime.date(YEAR + 1, 6, 30), set())

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(today_is(datetime.date(YEAR + 1, 1, 15)))

        ContributionDeclaration.objects.create(
            seller=self.seller,
            month=datetime.date(YEAR, 1, 1),
            filed_on=datetime.date(YEAR, 2, 10),
            health=LOWER_AMOUNT,
        )
        self._issued(1, mid="7.0000")

    def _correct(self, health: str, month: int = 1):  # noqa: ANN202
        return self.client.post(
            reverse("declaration_health", kwargs={"pk": self.seller.pk, "year": YEAR, "month": month}),
            {"health": health},
        )

    def test_the_month_takes_the_figure_its_dra_declared(self) -> None:
        january = self._month(1)

        assert january.health_worked_out == MIDDLE_AMOUNT
        assert january.health == LOWER_AMOUNT
        assert january.dra_total == SOCIAL_TOTAL + LOWER_AMOUNT
        assert january.health_differs

    def test_the_settlement_takes_off_what_the_dra_declared(self) -> None:
        """Every month of the year ends in the middle band, January declared in the lower one."""
        schedule = self._schedule()

        assert schedule.health_monthly == LOWER_AMOUNT + MIDDLE_AMOUNT * 11
        assert schedule.health_provision == MIDDLE_YEAR - LOWER_AMOUNT - MIDDLE_AMOUNT * 11

    def test_the_page_says_a_correction_may_be_due_and_takes_its_figure(self) -> None:
        response = self._month_page(1)

        self.assertContains(
            response,
            f'Now <span class="money">{money(MIDDLE_AMOUNT)}</span>: '
            f'9% of <span class="money">{money(MIDDLE)}</span>, przychód for the band '
            f'<span class="money">{money(self._month(1).declared_revenue)}</span>. '
            f"If that's right, file a corrected DRA by {self.CORRECT_BY:%-d %B %Y} and enter its składka zdrowotna.",
        )
        self.assertContains(response, f'value="{MIDDLE_AMOUNT}"')

        self.assertRedirects(self._correct(str(MIDDLE_AMOUNT)), self._month_url(1))

        assert self._month(1).health == MIDDLE_AMOUNT
        assert not self._month(1).health_differs
        self.assertNotContains(self._month_page(1), "If that's right, file a corrected DRA")

    def test_past_the_last_day_for_a_correction_nothing_asks_for_one(self) -> None:
        """ZUS takes one until 30 June of the year after (art. 81 ust. 2y ustawy o świadczeniach)."""
        with today_is(self.CORRECT_BY):
            self.assertContains(self._month_page(1), "file a corrected DRA")

        with today_is(self.CORRECT_BY + datetime.timedelta(days=1)):
            response = self._month_page(1)

        self.assertNotContains(response, "file a corrected DRA")
        self.assertContains(response, f'value="{LOWER_AMOUNT}"')

    def test_a_last_day_for_a_correction_on_a_day_off_moves_to_the_next_working_day(self) -> None:
        """30 June 2029 is a Saturday. ZUS moved the term the same way in 2024."""
        monday = datetime.date(2029, 7, 2)

        for day, correct_by in ((monday, monday), (datetime.date(2029, 7, 3), None)):
            months = obligations.schedule(self.seller, 2028, set(), today=day).months
            assert {month.correct_by for month in months} == {correct_by}

    def test_a_month_whose_figure_agrees_says_nothing(self) -> None:
        ContributionDeclaration.objects.create(
            seller=self.seller,
            month=datetime.date(YEAR, 2, 1),
            filed_on=datetime.date(YEAR, 3, 10),
            health=MIDDLE_AMOUNT,
        )

        response = self._month_page(2)

        self.assertNotContains(response, "If that's right, file a corrected DRA")
        # Still changeable, for a DRA that declared another figure than the one recorded.
        self.assertContains(response, f'value="{MIDDLE_AMOUNT}"')
        self._correct("812.00", month=2)
        assert self._month(2).health == D("812.00")

    def test_the_breakdown_says_the_figure_is_the_dras(self) -> None:
        """Not the band's 9%, which is no longer what the amount beside it is."""
        response = self._month_page(1)

        self.assertContains(response, "From the DRA")
        self.assertNotContains(response, "Przychód for the band:")

    def test_a_filing_with_no_figure_can_have_one_entered(self) -> None:
        ContributionDeclaration.objects.update(health=None)

        self.assertContains(self._month_page(1), f'value="{MIDDLE_AMOUNT}"')
        self._correct(str(LOWER_AMOUNT))
        assert self._month(1).health == LOWER_AMOUNT

    def test_without_the_years_bases_the_dras_figure_still_states_the_month(self) -> None:
        HealthContributionYear.objects.filter(year=YEAR).delete()

        january = self._month(1)

        assert january.dra_reason == ""
        assert january.dra_total == SOCIAL_TOTAL + LOWER_AMOUNT
        assert self._month(2).dra_reason == obligations.NO_BASES.format(year=YEAR)

    def test_a_correction_needs_the_month_filed(self) -> None:
        response = self._correct("600.00", month=3)

        assert (
            refused(response, to=self._month_url(3))
            == "Not saved: March's DRA isn't recorded as filed. Reload the page."
        )
        assert not ContributionDeclaration.objects.filter(month=datetime.date(YEAR, 3, 1)).exists()

    def test_a_correction_that_is_not_an_amount_is_refused(self) -> None:
        for typed in ("abc", "4e2"):
            with self.subTest(typed=typed):
                response = self._correct(typed)

                assert refused(response, to=self._month_url(1), field="dra_health") == (
                    "Enter the amount, such as 830.58."
                )
                assert ContributionDeclaration.objects.get().health == LOWER_AMOUNT

    def test_marking_it_as_not_filed_takes_the_figure_off_too(self) -> None:
        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 1}))

        assert not ContributionDeclaration.objects.exists()
        assert self._month(1).health == MIDDLE_AMOUNT

    def test_a_filing_with_no_figure_takes_the_one_worked_out(self) -> None:
        """One recorded before the figure was kept, whose month had none to fill it with."""
        ContributionDeclaration.objects.update(health=None)

        assert self._month(1).health == MIDDLE_AMOUNT
        assert not self._month(1).health_differs

    def test_the_skladki_owe_what_the_dra_declared(self) -> None:
        self._record(1, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 2, 15))

        assert ContributionPayment.objects.get().health == LOWER_AMOUNT


class InsuredElsewhereTests(PageTestCase):
    """A job from 1 April to 10 September beside a business on pełne składki: only the składka
    zdrowotna is owed from April to August, and September's składki społeczne for 20 days."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = datetime.date(YEAR, 4, 1)
        self.seller.insured_elsewhere_until = datetime.date(YEAR, 9, 10)
        self.seller.pesel = "85031401237"
        self.seller.regon = "123456785"
        self.seller.short_name = "Sarniecki Software"
        self.seller.save()

    def _social(self, month: int) -> contributions.Social:
        social = self._month(month).social
        assert social is not None

        return social

    def _file(self, month: int) -> str:
        response = self.client.get(
            reverse("declaration_file", kwargs={"pk": self.seller.pk, "year": YEAR, "month": month})
        )
        assert response.status_code == 200
        dra.validate(response.content)

        return response.content.decode()

    def test_the_month_owes_the_skladka_zdrowotna_alone(self) -> None:
        june = self._month(6)

        assert june.dra_total == LOWER_AMOUNT
        page = self._month_page(6)
        self.assertContains(page, "None owed while insured elsewhere")
        self.assertNotContains(page, "Podstawa <span")

        self._record(6, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 7, 15))

        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (0, 0, LOWER_AMOUNT)

    def test_a_year_at_two_rates_splits_the_skladka_zdrowotna_alone(self) -> None:
        """June takes half of May's 498.35, 249.18: 166.12 off 40 000 at 12% and 83.06 off 20 000 at
        8.5%, so 4 780.08 and 1 692.945. July takes the same off 40 000 at 12%. The year takes 498.35:
        398.68 off 80 000 and 99.67 off 20 000, so 9 552.12 and 1 691.50."""
        self._issued(6)
        self._entry_at_8_5(6, "20000.00")
        self._issued(7)
        for month in (5, 6):
            self._record(month, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, month + 1, 15))
        assert {(each.social, each.funds) for each in ContributionPayment.objects.all()} == {(0, 0)}

        june, july = self._month(6), self._month(7)

        assert [(each.rate, each.deducted, each.base) for each in june.by_rate] == [
            (D(12), D("166.12"), D(39834)),
            (D("8.50"), D("83.06"), D(19917)),
        ]
        assert june.deducted == D("249.18")
        assert (june.tax, july.tax) == (D(6473), D(4770))
        schedule = self._schedule()
        assert [(each.rate, each.deducted) for each in schedule.register.by_rate] == [
            (D(12), D("398.68")),
            (D("8.50"), D("99.67")),
        ]
        assert schedule.annual_tax == D(11244)
        assert self._month_page(6).status_code == self._page().status_code == 200

    def test_the_month_the_job_ends_in_owes_the_rest_of_it(self) -> None:
        self.assertContains(self._month_page(9), "pełne składki, 20 days insured")
        assert SOCIAL_TOTAL / 2 < self._social(9).total < SOCIAL_TOTAL
        assert self._social(10).total == SOCIAL_TOTAL

    def test_the_file_states_no_social_contributions_under_the_same_code(self) -> None:
        body = self._file(6)

        assert "<p1>0510</p1><p2>0</p2><p3>0</p3>" in body
        assert str(self._social(3).base) in self._file(3)
        assert str(self._social(3).base) not in body

    def test_a_pension_is_the_codes_fifth_digit(self) -> None:
        self.seller.insured_elsewhere = "emerytura"
        self.seller.save()

        assert "<p1>0510</p1><p2>1</p2><p3>0</p3>" in self._file(6)

    def test_a_month_a_pension_ends_in_has_no_file(self) -> None:
        self.seller.insured_elsewhere = "emerytura"
        self.seller.save()

        page = self._month_page(9)
        self.assertContains(page, "changes during the month. Fill in the ")
        self.assertNotContains(page, "Download KEDU file")

    def test_both_changes_are_due_on_their_forms(self) -> None:
        """ZUS ZZA registers for the składka zdrowotna alone."""
        started, ended = obligations.schedule(self.seller, YEAR, set()).registrations

        assert started.what == f"ZUS ZWUA (05 10 00) and ZUS ZZA (05 10 00), both dated 1 April {YEAR}"
        assert f"Only the składka zdrowotna is due from 1 April {YEAR}." in started.note
        assert "chorobowe" not in started.note
        assert ended.what == f"ZUS ZWUA (05 10 00) and ZUS ZUA (05 10 00), both dated 11 September {YEAR}"
        assert f"Pełne składki start on 11 September {YEAR}." in ended.note

    def test_each_change_is_recorded_apart(self) -> None:
        """Two in one year, so each has a field of its own for a refused date to come back to."""
        url = reverse("registration_record", kwargs={"pk": self.seller.pk, "year": YEAR})
        ended = {
            "effective_on": f"{YEAR}-09-11",
            "leaves": "health",
            "joins": "full",
            "leaves_code": "05 10 00",
            "joins_code": "05 10 00",
        }

        response = self.client.post(url, {**ended, "filed_on": f"{YEAR}-09-01"})

        field = f"registration_filed_on-{YEAR}-09-11"
        assert refused(response, to=self._year_url(), field=field) == f"Enter a date from 11 September {YEAR} to today."
        page = self._page()
        self.assertContains(page, f'id="{field}"', count=1)
        self.assertContains(page, f'id="registration_filed_on-{YEAR}-04-01"', count=1)
        self.assertContains(page, f'id="{field}-error"', count=1)

        self.client.post(url, {**ended, "filed_on": f"{YEAR}-09-12"})

        first, second = obligations.schedule(self.seller, YEAR, set()).registrations
        assert (first.is_settled, second.is_settled) == (False, True)

    def test_forms_filed_under_another_code_do_not_settle_the_change(self) -> None:
        """The job corrected to an emerytura from the same day: still to the składka zdrowotna
        alone, but under a kod tytułu the ZUS ZZA recorded did not name."""
        started, _ = obligations.schedule(self.seller, YEAR, set()).registrations
        change = {"effective_on": f"{YEAR}-04-01", "leaves": "full", "joins": "health"}
        codes = {"leaves_code": started.leaves_code, "joins_code": started.joins_code}
        self.client.post(
            reverse("registration_record", kwargs={"pk": self.seller.pk, "year": YEAR}),
            {**change, **codes, "filed_on": f"{YEAR}-04-03"},
        )
        assert obligations.schedule(self.seller, YEAR, set()).registrations[0].is_settled

        self.seller.insured_elsewhere = "emerytura"
        self.seller.save()

        started, _ = obligations.schedule(self.seller, YEAR, set()).registrations
        assert (started.joins_code, started.is_settled) == ("05 10 10", False)

    def test_what_was_paid_and_filed_before_the_job_was_entered_stays(self) -> None:
        """Składki społeczne paid for months a job entered later covers are deducted as they were,
        the year's figures being those of its payments, and the months stay filed and paid."""
        with_job = (self.seller.insured_elsewhere_from, self.seller.insured_elsewhere_until)
        self.seller.insured_elsewhere = ""
        self.seller.insured_elsewhere_from = self.seller.insured_elsewhere_until = None
        self.seller.save()
        self.client.post(
            reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}),
            {"filed_on": f"{YEAR}-07-10", "health": str(LOWER_AMOUNT)},
        )
        self._record(6, obligations.Kind.SKLADKI, paid_on=datetime.date(YEAR, 7, 15))
        before = obligations.schedule(self.seller, YEAR, set())

        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from, self.seller.insured_elsewhere_until = with_job
        self.seller.save()

        after = obligations.schedule(self.seller, YEAR, set())
        assert ContributionPayment.objects.get().social > 0
        assert after.tax == before.tax
        assert after.deadlines == before.deadlines
        june = self._month(6)
        assert june.is_declared
        assert all(due.is_settled for due in june.obligations if due.kind is obligations.Kind.SKLADKI)

    def test_wakacje_granted_before_the_job_was_entered_can_be_taken_off(self) -> None:
        """Else the year stays used up, with nowhere to free it."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 6, 1))

        self.assertContains(self._month_page(6), "Mark as not granted")

    def test_wakacje_skladkowe_need_skladki_spoleczne(self) -> None:
        """Art. 17a ust. 1 pkt 4: owed in the month before the application, so in September for
        November."""
        claimable = [
            number for number in range(1, 13) if obligations.is_claimable(self.seller, datetime.date(YEAR, number, 1))
        ]

        assert claimable == [1, 2, 3, 11, 12]
        self.assertNotContains(self._month_page(6), "<h2>Wakacje składkowe</h2>")


class DeclarationFileTests(PageTestCase):
    """The month's DRA as a KEDU file for ePłatnik's Import KEDU, and where it is offered.

    The taxpayer started this January with both reliefs and carries what blok II names, so
    every month of the year is over and owes a DRA the file can state, April and a wakacje
    month aside.
    """

    def setUp(self) -> None:
        super().setUp()

        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.pesel = "85031401237"
        self.seller.regon = "123456785"
        self.seller.short_name = "Sarniecki Software"
        self.seller.save()

    def _file(self, month: int):  # noqa: ANN202
        return self.client.get(self._file_url(month))

    def test_a_refused_element_is_named_in_a_default_namespace(self) -> None:
        """The DRA is written in a default namespace, whose paths libxml2 writes in wildcards
        (`/*/*[3]/*[7]`): the element is still named, without what it held."""
        document = etree.fromstring(self._file(8).content)
        surname = document.find(".//{*}p7")
        assert surname is not None
        surname.text = "B" * 40

        with pytest.raises(SchemaValidationError) as refusal:
            dra.validate(etree.tostring(document))

        assert refusal.value.elements == ("p7",)

    def test_a_month_owing_no_dra_goes_back_to_its_month(self) -> None:
        """Where a refused file goes back to, as every month's does."""
        self.seller.business_started_on = datetime.date(2021, 1, 1)
        self.seller.save()

        response = self.client.get(reverse("declaration_file", kwargs={"pk": self.seller.pk, "year": 2021, "month": 3}))

        assert refused(response, to=self._month_url(3, year=2021)).startswith("Not produced: ")

    def test_a_year_no_calendar_has_is_not_found(self) -> None:
        assert (
            self.client.post(
                reverse("payments_remove", kwargs={"pk": self.seller.pk, "year": 10000, "month": 3, "kind": "ryczalt"})
            ).status_code
            == 404
        )

    def _file_url(self, month: int) -> str:
        return reverse("declaration_file", kwargs={"pk": self.seller.pk, "year": YEAR, "month": month})

    def test_the_file_is_the_months_dra_dated_today(self) -> None:
        """Named for the payer and the month, and checked against ZUS's schema on the way out."""
        response = self._file(8)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"
        assert f'filename="ZUS_DRA-5206611611-{YEAR}-08.xml"' in response["Content-Disposition"]

        dra.validate(response.content)
        body = response.content.decode()
        assert f"<p2>{YEAR}-08</p2>" in body
        assert "<p1>0570</p1>" in body
        assert f"<XIII><p1>{today_in_poland().isoformat()}</p1></XIII>" in body
        assert "<p6>SARNIECKI SOFTWARE</p6>" in body

    def test_full_contributions_have_a_file_too(self) -> None:
        self.seller.ulga_na_start = False
        self.seller.preferential_contributions = False
        self.seller.save()

        response = self._file(3)

        assert response.status_code == 200
        assert "<p1>0510</p1>" in response.content.decode()

    def test_the_month_page_offers_it_in_the_dra_step(self) -> None:
        """The DRA is offered as this file alone; how it is imported is in the guide."""
        response = self._month_page(8)

        self.assertContains(
            response, f'<a href="{self._file_url(8)}" class="btn btn-secondary self-start">Download KEDU file</a>'
        )
        self.assertContains(response, "/guide/taxes/#dra")

    def test_a_seller_missing_part_of_blok_ii_is_told_what(self) -> None:
        self.seller.pesel = ""
        self.seller.save()

        response = self._file(8)

        assert refused(response, to=self._month_url(8)) == "Not produced: enter the seller's PESEL."
        self.assertContains(self._month_page(8), "Enter the seller&#x27;s PESEL.")
        self.assertNotContains(self._month_page(8), self._file_url(8))

    def test_april_settling_a_year_with_nothing_recorded_has_none(self) -> None:
        """Its DRA carries the annual health settlement, which the file cannot state without the
        year's przychód: it is filled in by hand."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        self._declared_before()

        assert obligations.schedule(self.seller, YEAR - 1, set()).health_provision is not None
        assert self._settlement() == dra.UNSETTLED
        assert refused(self._file(4), to=self._month_url(4)).startswith("Not produced: ")
        self.assertContains(self._month_page(4), "April&#x27;s DRA includes the rozliczenie składki zdrowotnej")
        self.assertNotContains(self._month_page(4), self._file_url(4))

    def test_april_settling_a_year_without_its_bases_has_none(self) -> None:
        """No band for the year before, its bases not entered, so no settlement to state, however
        much it billed. Only staff enter the bases, so the DRA is filled in by hand meanwhile."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._issued_before(3)
        HealthContributionYear.objects.filter(year=YEAR - 1).delete()

        assert self._settlement() == (
            f"No contribution bases for {YEAR - 1} yet. Fill in April's DRA with ePłatnik's wizard."
        )
        assert refused(self._file(4), to=self._month_url(4)).startswith("Not produced: ")
        self.assertContains(self._month_page(4), f"No contribution bases for {YEAR - 1} yet. Fill in April")
        self.assertNotContains(self._month_page(4), self._file_url(4))

    def test_april_settling_a_year_with_an_invoice_short_of_its_pln_figure_has_none(self) -> None:
        """The year's przychód would leave the invoice out, and could put it in a lower band."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        self._issued_before(3)
        short = self._issued_before(9)
        Invoice.objects.filter(pk=short.pk).update(revenue_pln=None)
        self._declared_before()

        reason = f"The rozliczenie składki zdrowotnej for {YEAR - 1} needs a PLN figure for {short.number}."
        assert self._settlement() == reason
        self.assertContains(self._month_page(4), reason)
        self.assertNotContains(self._month_page(4), self._file_url(4))

    def test_april_settling_a_year_with_no_invoice_converted_names_them(self) -> None:
        """A register left empty by invoices short of their PLN figure is a year to convert, not one
        to fill in by hand."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        first, second = self._issued_before(3), self._issued_before(9)
        Invoice.objects.filter(pk__in=[first.pk, second.pk]).update(revenue_pln=None)

        assert obligations.schedule(self.seller, YEAR - 1, set()).register.entries == ()
        assert self._settlement() == (
            f"The rozliczenie składki zdrowotnej for {YEAR - 1} needs a PLN figure for "
            f"{first.number} and {second.number}."
        )

    def test_april_settling_a_year_with_a_dra_figure_worked_out_has_none(self) -> None:
        """A figure Joining mid-year or a payment worked out for a month handled elsewhere is no
        DRA's, so it waits for the DRA's own."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        self._issued_before(3)
        self._declared_before()
        ContributionDeclaration.objects.filter(month=datetime.date(YEAR - 1, 2, 1)).update(worked_out=True)

        assert self._settlement() == (
            f"The rozliczenie składki zdrowotnej for {YEAR - 1} needs the składka zdrowotna from the DRA "
            "for February. Record it on each month's page."
        )

    def test_april_settling_a_year_with_a_dra_unrecorded_has_none(self) -> None:
        """Art. 81 ust. 2j takes off what the monthly DRAs declared, which a month whose DRA is not
        recorded can only guess at: the page names the months to record."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        self._issued_before(3)
        self._declared_before(skip=(3, 7))

        assert self._settlement() == (
            f"The rozliczenie składki zdrowotnej for {YEAR - 1} needs the składka zdrowotna from the DRAs "
            "for March and July. Record it on each month's page."
        )
        self.assertContains(self._month_page(4), "from the DRAs for March and July.")
        self.assertNotContains(self._month_page(4), self._file_url(4))

    def test_april_carries_the_settlement_of_the_year_before(self) -> None:
        """Blok XII states the year before as its Overview works it out, taking off what its DRAs
        declared, and what is to pay on it is added to April's total, which the import reads back
        as April's own once taken off."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._bases_before()
        # 80 000 PLN, which ends the year in the 100% band after eight months paid at 60%. January's
        # DRA declared more than is worked out for it now, which is what is taken off.
        for number in (3, 9):
            self._issued_before(number)
        self._declared_before(health={1: D("600.00")})

        year_before = obligations.schedule(self.seller, YEAR - 1, set())
        declared = D("600.00") + 7 * LOWER_AMOUNT + 4 * MIDDLE_AMOUNT
        assert year_before.health_monthly == declared
        assert year_before.health_provision == MIDDLE_YEAR - declared

        response = self._file(4)

        assert response.status_code == 200
        dra.validate(response.content)
        (read,) = dra_import._read(response.content)
        assert read.settlement == MIDDLE_YEAR - declared
        assert read.own_total == self._month(4).dra_total

        document = etree.fromstring(response.content)
        stated = {
            "p1": str(YEAR - 1),
            "p22": "80000.00",
            "p23": f"{year_before.health_year_base:.2f}",
            "p24": f"{MIDDLE_YEAR:.2f}",
            "p25": f"{declared:.2f}",
        }
        for name, value in stated.items():
            with self.subTest(field=name):
                assert document.findtext(f"{{*}}ZUSDRA/{{*}}XII/{{*}}{name}") == value

        page = self._month_page(4)
        self.assertContains(page, self._file_url(4))
        self.assertContains(page, f"rozliczenie składki zdrowotnej for {YEAR - 1}</a>")
        self.assertContains(page, self._year_url(YEAR - 1))
        self.assertNotContains(page, "Fill it in with ePłatnik")

    def test_a_joiner_settles_once_the_year_is_brought_over(self) -> None:
        """A business that joined in July of the year before: its earlier revenue first, then the
        składka zdrowotna of the DRAs filed elsewhere, both of which the settlement counts."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.first_month = datetime.date(YEAR - 1, 7, 1)
        self.seller.save()
        self._bases_before()
        self._issued_before(9)
        self._declared_before(skip=(1, 2, 3, 4, 5, 6))

        needs = f"The rozliczenie składki zdrowotnej for {YEAR - 1} needs"
        assert self._settlement() == f"{needs} your earlier revenue. Finish Earlier revenue in Joining mid-year."

        self.seller.joining_revenue_checked = joining.revenue_revision(self.seller)
        self.seller.save()

        assert self._settlement() == (
            f"{needs} the składka zdrowotna from the DRAs for January, February, March, April, May and June. "
            "Record it on each month's page."
        )
        self.assertNotContains(self._month_page(4), self._file_url(4))

        self._declared_before(skip=(7, 8, 9, 10, 11, 12))

        assert isinstance(self._settlement(), dra.Settlement)
        self.assertContains(self._month_page(4), self._file_url(4))

    def test_a_figure_worked_out_for_a_month_handled_elsewhere_asks_for_the_dras(self) -> None:
        """Paid to ZUS works out February's figure; April waits for the DRA's, and February's page
        says so and offers the form to enter it, which replaces the estimate and releases April."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.first_month = datetime.date(YEAR - 1, 7, 1)
        self.seller.save()
        self.seller.joining_revenue_checked = joining.revenue_revision(self.seller)
        self.seller.save()
        self._bases_before()
        self._issued_before(9)
        self._declared_before()
        ContributionDeclaration.objects.filter(month=datetime.date(YEAR - 1, 2, 1)).update(worked_out=True)

        assert "from the DRA for February." in str(self._settlement())
        self.publisher.add_country_year("PL", YEAR - 1)
        february = self._month_page(2, year=YEAR - 1)
        self.assertContains(february, "worked out here. Enter the one from your DRA.")
        self.assertContains(
            february, reverse("declaration_health", kwargs={"pk": self.seller.pk, "year": YEAR - 1, "month": 2})
        )

        self.client.post(
            reverse("declaration_health", kwargs={"pk": self.seller.pk, "year": YEAR - 1, "month": 2}),
            {"health": str(LOWER_AMOUNT)},
        )

        assert isinstance(self._settlement(), dra.Settlement)

    def test_april_settling_a_year_kept_elsewhere_has_none_whatever_it_lacks(self) -> None:
        """The year before the first month's lists no months: nothing entered for it gets it a file,
        so an invoice of it without its PLN figure is not asked for."""
        self.seller.business_started_on = datetime.date(YEAR - 2, 1, 1)
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()
        short = self._issued_before(9)
        Invoice.objects.filter(pk=short.pk).update(revenue_pln=None)

        assert self._settlement() == dra.UNSETTLED

    def _settlement(self) -> dra.Settlement | str:
        """What April's DRA can state of the year before's settlement today."""
        return dra.settlement(self._month(4), self.seller, today=today_in_poland())

    def _bases_before(self) -> None:
        """The year before's bases, entered as the year under test's are, so what is asserted
        does not move with the calendar."""
        HealthContributionYear.objects.update_or_create(
            year=YEAR - 1,
            defaults={"lower_base": LOWER, "middle_base": MIDDLE, "upper_base": UPPER},
        )

    def _issued_before(self, number: int) -> Invoice:
        """An invoice for 40 000 PLN for a month of the year before, issued."""
        first = datetime.date(YEAR - 1, number, 1)
        self._rate(first.replace(day=calendar.monthrange(YEAR - 1, number)[1]), "4.0000")
        record = store_invoice(self.contract, month=first, lines=[("Software development services", D(10), D(1000))])
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
        record.refresh_from_db()

        return record

    def _declared_before(self, *, skip: tuple[int, ...] = (), health: dict[int, D] | None = None) -> None:
        """The year before's DRAs recorded as filed, all but the months in `skip`, each with the
        składka zdrowotna worked out for its month unless `health` gives another."""
        for each in obligations.schedule(self.seller, YEAR - 1, set()).months:
            if each.month in skip:
                continue

            ContributionDeclaration.objects.create(
                seller=self.seller,
                month=each.date,
                filed_on=each.declarable_from,
                health=(health or {}).get(each.month, each.health_worked_out),
            )

    def test_contributions_paid_before_any_revenue_declare_none(self) -> None:
        """December's social contributions paid in January take the year's running revenue below
        nothing; XI.13 takes no negative amount, so the file states nothing."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        self._settles(datetime.date(YEAR - 1, 12, 1), on=datetime.date(YEAR, 1, 20))

        assert self._month(1).cumulative < 0

        response = self._file(1)

        assert response.status_code == 200
        assert "<p13>0.00</p13>" in response.content.decode()
        dra.validate(response.content)

    def test_the_first_april_of_a_business_has_one(self) -> None:
        """Started this year, there is no year before for April's DRA to settle."""
        assert self._file(4).status_code == 200

    def test_a_wakacje_month_has_none(self) -> None:
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(YEAR, 9, 1))

        response = self._file(9)

        assert "two ZUS RCA" in refused(response, to=self._month_url(9))

    def test_a_month_recorded_as_filed_has_none(self) -> None:
        """What it needs next is a correction, and a second 01 is refused by ZUS."""
        self._declares(datetime.date(YEAR, 8, 1))

        assert refused(self._file(8), to=self._month_url(8)).startswith("Not produced: ")
        self.assertNotContains(self._month_page(8), self._file_url(8))

    def test_the_file_is_checked_with_the_network_refused(self) -> None:
        """KEDU 5.7 and the xmldsig it imports are read from their stored copies."""
        with no_network():
            response = self._file(8)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"

    def test_a_month_the_year_does_not_run_to_is_not_found(self) -> None:
        assert self._file(13).status_code == 404

    def test_another_users_taxpayer_is_not_found(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._file(8).status_code == 404


# The day the taxpayer in `RegistrationTests` moves from ulga na start to preferencyjne składki,
# and that change as the year's page shows it to the forms recording it.
CHANGE = datetime.date(YEAR, 3, 1)
SHOWN = {
    "effective_on": CHANGE.isoformat(),
    "leaves": "ulga",
    "joins": "preferential",
    "leaves_code": "05 40 00",
    "joins_code": "05 70 00",
}

# What recording forms for a change the year no longer carries says.
CHANGED = "Not recorded: the forms due have changed. Check them and record again."


class RegistrationTests(PageTestCase):
    """The ZUS ZWUA and ZUS ZUA each change of regime asks for, within 7 days of it."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.business_started_on = datetime.date(YEAR - 1, 9, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.save()

    def test_the_change_is_due_seven_days_after_it(self) -> None:
        """The day of the change itself is not counted. Monday 1 February 2027, so Monday the 8th."""
        self.seller.business_started_on = datetime.date(2026, 8, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, 2027, set()).registrations

        assert registration.on == datetime.date(2027, 2, 8)
        assert registration.what == "ZUS ZWUA (05 40 00) and ZUS ZUA (05 70 00), both dated 1 February 2027"
        assert "ZUS does not switch your insurance by itself." in registration.note
        assert (
            "If the ZUS ZWUA deregistered insured family members, register them again on ZUS ZCNA." in registration.note
        )

    def test_a_term_ending_on_a_sunday_moves_to_the_monday(self) -> None:
        """Art. 57 § 4 KPA: 1 March 2026 plus seven days is Sunday the 8th."""
        self.seller.business_started_on = datetime.date(2025, 9, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, 2026, set()).registrations

        assert registration.on == datetime.date(2026, 3, 9)

    def test_a_term_ending_on_a_day_off_work_moves_past_it(self) -> None:
        self.seller.business_started_on = datetime.date(2026, 8, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, 2027, {datetime.date(2027, 2, 8)}).registrations

        assert registration.on == datetime.date(2027, 2, 9)

    def test_a_year_with_no_change_carries_none(self) -> None:
        assert obligations.schedule(self.seller, YEAR - 1, set()).registrations == ()

    def test_a_change_on_the_first_of_january_belongs_to_the_year_before(self) -> None:
        """So the December page, and the feed while it covers that year, carry it in time. A fixed
        year, whose 8 January is a Friday."""
        self.seller.business_started_on = datetime.date(2026, 7, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, 2026, set()).registrations

        assert registration.on == datetime.date(2027, 1, 8)
        assert obligations.schedule(self.seller, 2027, set()).registrations == ()

    def test_the_year_page_states_it(self) -> None:
        response = self._page()

        self.assertContains(response, "ZUS registration")
        self.assertContains(response, "ZUS ZWUA (05 40 00) and ZUS ZUA (05 70 00)")

    def _record_filing(self, filed_on: datetime.date, **change: str):  # noqa: ANN202
        """Record the forms as filed on `filed_on`, for the change the page shows on 1 March from
        ulga na start to preferencyjne składki unless `change` names another."""
        return self.client.post(
            reverse("registration_record", kwargs={"pk": self.seller.pk, "year": YEAR}),
            {**SHOWN, **change, "filed_on": filed_on.isoformat()},
        )

    def _remove_filing(self, **change: str):  # noqa: ANN202
        return self.client.post(
            reverse("registration_remove", kwargs={"pk": self.seller.pk, "year": YEAR}), {**SHOWN, **change}
        )

    def _registration(self) -> obligations.Deadline:
        (registration,) = obligations.schedule(self.seller, YEAR, set()).registrations

        return registration

    def test_recording_the_forms_as_filed_settles_the_change(self) -> None:
        """As a month's DRA is recorded: the day they went, shown on the year's page with the press
        that takes it off again."""
        response = self._record_filing(datetime.date(YEAR, 3, 5))

        assert response["Location"] == self._year_url()
        registration = self._registration()
        assert (registration.settled_as, registration.settled_on) == ("filed", datetime.date(YEAR, 3, 5))

        page = self._page()
        self.assertContains(page, "Filed 5 Mar " + str(YEAR) + ".")
        self.assertContains(page, "Mark as not filed")
        self.assertNotContains(page, "Record filing")

    def test_a_second_press_keeps_the_day_first_recorded(self) -> None:
        self._record_filing(datetime.date(YEAR, 3, 5))
        self._record_filing(datetime.date(YEAR, 3, 6))

        assert self._registration().settled_on == datetime.date(YEAR, 3, 5)

    def test_mark_as_not_filed_takes_the_forms_off_again(self) -> None:
        self._record_filing(datetime.date(YEAR, 3, 5))

        response = self._remove_filing()

        assert response["Location"] == self._year_url()
        assert not self._registration().is_settled
        page = self._page()
        self.assertContains(page, "Not filed.")
        self.assertContains(page, "Record filing")

    def test_a_filing_day_before_the_change_is_refused(self) -> None:
        """Both forms are dated the day the change takes effect, so they cannot have gone before it."""
        response = self._record_filing(datetime.date(YEAR, 2, 28))

        message = refused(response, to=self._year_url(), field=f"registration_filed_on-{YEAR}-03-01")
        assert message == f"Enter a date from 1 March {YEAR} to today."
        assert not ZusRegistration.objects.exists()

    def test_a_filing_day_not_arrived_yet_is_refused(self) -> None:
        with today_is(datetime.date(YEAR, 3, 5)):
            response = self._record_filing(datetime.date(YEAR, 3, 6))

        assert refused(response, to=self._year_url(), field=f"registration_filed_on-{YEAR}-03-01") == (
            f"Enter a date from 1 March {YEAR} to today."
        )

    def test_a_day_the_year_carries_no_change_on_is_refused(self) -> None:
        response = self._record_filing(datetime.date(YEAR, 4, 5), effective_on=f"{YEAR}-04-01")

        assert refused(response, to=self._year_url()) == CHANGED
        assert not ZusRegistration.objects.exists()

    def test_a_page_showing_a_change_there_no_longer_is_is_refused(self) -> None:
        """Preferencyjne składki dropped in another tab: the change on 1 March is now to pełne
        składki, and the forms the page showed are not the ones due."""
        self.seller.preferential_contributions = False
        self.seller.save()

        response = self._record_filing(datetime.date(YEAR, 3, 5))

        assert refused(response, to=self._year_url()) == CHANGED
        assert not ZusRegistration.objects.exists()

    def test_mark_as_not_filed_leaves_another_changes_forms(self) -> None:
        """Forms recorded for the change to preferencyjne składki stay when the page showing the
        change to pełne składki that day takes its own off."""
        self._record_filing(datetime.date(YEAR, 3, 5))
        self.seller.preferential_contributions = False
        self.seller.save()
        self._record_filing(datetime.date(YEAR, 3, 6), joins="full", joins_code="05 10 00")

        self._remove_filing(joins="full", joins_code="05 10 00")

        assert list(ZusRegistration.objects.values_list("leaves", "joins")) == [("ulga", "preferential")]

    def test_forms_filed_for_another_regime_do_not_settle_the_change(self) -> None:
        """Preferencyjne składki dropped after the forms went: the change that day is to pełne
        składki, which takes a ZUS ZUA under another code."""
        self._record_filing(datetime.date(YEAR, 3, 5))

        self.seller.preferential_contributions = False
        self.seller.save()

        assert not self._registration().is_settled

    def test_forms_filed_off_another_regime_do_not_settle_the_change(self) -> None:
        """Pełne składki from 1 January either way: after preferencyjne składki from a start two
        years before, or after ulga na start from a start in July. The ZUS ZWUA deregisters from
        another code, so the forms recorded for the first do not stand for the second."""
        self.seller.business_started_on = datetime.date(YEAR - 2, 1, 1)
        self.seller.ulga_na_start = False
        self.seller.save()
        (registration,) = obligations.schedule(self.seller, YEAR - 1, set()).registrations
        assert (registration.leaves, registration.joins) == (
            contributions.Regime.PREFERENTIAL,
            contributions.Regime.FULL,
        )
        ZusRegistration.objects.create(
            seller=self.seller,
            effective_on=datetime.date(YEAR, 1, 1),
            leaves="preferential",
            joins="full",
            leaves_code="05 70 00",
            joins_code="05 10 00",
            filed_on=datetime.date(YEAR, 1, 5),
        )
        assert obligations.schedule(self.seller, YEAR - 1, set()).registrations[0].is_settled

        self.seller.business_started_on = datetime.date(YEAR - 1, 7, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = False
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, YEAR - 1, set()).registrations
        assert (registration.leaves, registration.joins, registration.is_settled) == (
            contributions.Regime.ULGA,
            contributions.Regime.FULL,
            False,
        )

    def test_a_change_on_the_first_of_january_of_the_first_month_belongs_to_its_year(self) -> None:
        """The December before the first month is not kept here and has no page, so the change on
        the first January is the first year's, due 8 January. A fixed year, whose 8 January is a
        Friday."""
        self.seller.business_started_on = datetime.date(2026, 7, 1)
        self.seller.first_month = datetime.date(2027, 1, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, 2027, set()).registrations

        assert (registration.opens_on, registration.on) == (datetime.date(2027, 1, 1), datetime.date(2027, 1, 8))
        assert obligations.schedule(self.seller, 2026, set()).registrations == ()

    def test_the_forms_can_be_recorded_from_the_day_of_the_change(self) -> None:
        with today_is(CHANGE - datetime.timedelta(days=1)):
            self.assertNotContains(self._page(), "Record filing")

        with today_is(CHANGE):
            page = self._page()

        self.assertContains(page, "Not filed.")
        self.assertContains(page, "Record filing")


class SettlementRecordTests(PageTestCase):
    """The annual health settlement, recorded against the year rather than any of its months.

    It recomputes every insured month of the year at the band the year ended in, so no one
    month settles it and no month's page states it.
    """

    def _record_settlement(self, year: int = YEAR, paid_on: str = ""):  # noqa: ANN202
        """Record it paid on the day given, today when none is."""
        return self.client.post(
            reverse("settlement_record", kwargs={"pk": self.seller.pk, "year": year}),
            {"settled_on": paid_on or today_in_poland().isoformat()},
        )

    def _remove_settlement(self, year: int = YEAR):  # noqa: ANN202
        """Take off the payment recorded last."""
        last = ContributionPayment.objects.filter(settles_year=year).order_by("-created_at").first()

        return self.client.post(
            reverse("settlement_remove", kwargs={"pk": self.seller.pk, "year": year}),
            {"payment": last.pk if last else ""},
        )

    def _payable_year(self) -> None:
        """A year whose band rises part way through, which is what the settlement charges for."""
        self._issued(1)
        self._issued(2)

    def test_the_provision_goes_in_as_health_against_the_year(self) -> None:
        self._payable_year()

        response = self._record_settlement()

        recorded = ContributionPayment.objects.get(settles_year=YEAR)
        self.assertRedirects(response, reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR}))
        assert recorded.health == MIDDLE_YEAR - LOWER_AMOUNT - 11 * MIDDLE_AMOUNT
        assert recorded.social == 0
        assert recorded.covers is None

    def test_it_is_deducted_by_the_day_it_was_paid(self) -> None:
        """Art. 11 ust. 1a is cash-basis, so a settlement paid in May deducts from that year:
        the day entered is the day kept."""
        self._payable_year()
        paid_on = datetime.date(YEAR + 1, 1, 1)

        self._record_settlement(paid_on=paid_on.isoformat())

        assert ContributionPayment.objects.get(settles_year=YEAR).paid_on == paid_on

    def test_a_day_before_the_year_is_over_is_refused(self) -> None:
        """No settlement of a year can be paid before the year has ended."""
        self._payable_year()

        response = self._record_settlement(paid_on=f"{YEAR}-12-31")

        assert refused(response, to=self._year_url(), field="settled_on") == (
            f"Enter a date from 1 January {YEAR + 1} to today."
        )
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_a_day_that_has_not_arrived_is_refused(self) -> None:
        self._payable_year()

        response = self._record_settlement(paid_on=(today_in_poland() + datetime.timedelta(days=1)).isoformat())

        assert refused(response, to=self._year_url(), field="settled_on").startswith("Enter a date from")
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_something_that_is_not_a_date_is_refused(self) -> None:
        self._payable_year()

        response = self._record_settlement(paid_on="in May")

        assert refused(response, to=self._year_url(), field="settled_on") == "Enter a valid date."
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_it_settles_no_month(self) -> None:
        self._payable_year()

        self._record_settlement()

        assert not any(month.is_settled for month in self._schedule().months)

    def test_recording_it_twice_is_refused(self) -> None:
        self._payable_year()
        self._record_settlement()

        assert refused(self._record_settlement(), to=self._year_url()) == (
            f"Not recorded: {YEAR}'s rozliczenie składki zdrowotnej is already paid."
        )
        assert ContributionPayment.objects.filter(settles_year=YEAR).count() == 1

    def test_a_year_that_has_not_ended_cannot_be_settled(self) -> None:
        """The band the year settles at follows revenue to December, so a provision recorded
        inside the year is a figure that can still move - and it would go in against a DRA for
        an April that has not arrived, with half of it deducted from the wrong year."""
        self._payable_year()

        with today_is(datetime.date(YEAR, 9, 11)):
            response = self._record_settlement()

        assert refused(response, to=self._year_url()) == (
            f"Not recorded: no rozliczenie składki zdrowotnej is due for {YEAR}."
        )
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_a_settlement_that_comes_out_a_refund_has_nothing_to_record(self) -> None:
        self._issued(1)
        self._paid_zus(datetime.date(YEAR, 2, 10), social="200000.00")

        assert refused(self._record_settlement(), to=self._year_url()).startswith("Not recorded: ")
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_a_year_with_no_band_has_nothing_to_record(self) -> None:
        HealthContributionYear.objects.all().delete()
        self._issued(3)

        assert refused(self._record_settlement(), to=self._year_url()).startswith("Not recorded: ")

    def test_it_can_be_taken_off_again(self) -> None:
        self._payable_year()
        self._record_settlement()

        response = self._remove_settlement()

        self.assertRedirects(response, reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR}))
        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()

    def test_removing_it_leaves_the_months_own_payments_alone(self) -> None:
        self._payable_year()
        self._record_settlement()
        self._settles(datetime.date(YEAR, 1, 1))

        self._remove_settlement()

        assert ContributionPayment.objects.filter(covers=datetime.date(YEAR, 1, 1)).exists()

    def test_another_users_taxpayer_cannot_be_settled_for(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._record_settlement().status_code == 404
        assert self._remove_settlement().status_code == 404

    def test_the_page_offers_the_press_and_then_the_way_back(self) -> None:
        """Record payment opens a dialog asking the day; once recorded, Mark as unpaid takes it off."""
        self._payable_year()
        remove = reverse("settlement_remove", kwargs={"pk": self.seller.pk, "year": YEAR})

        response = self._page()
        self.assertContains(response, 'data-opens="settlement-dialog">Record payment</button>')
        self.assertContains(response, reverse("settlement_record", kwargs={"pk": self.seller.pk, "year": YEAR}))

        self._record_settlement()

        response = self._page()
        self.assertNotContains(response, ">Record payment</button>")
        self.assertContains(response, f"on {today_in_poland():%-d %b %Y}.")
        self.assertContains(response, f'action="{remove}"')
        self.assertContains(response, ">Mark as unpaid</button>")

    def _settlement(self) -> obligations.Deadline:
        deadlines = self._schedule().deadlines

        return next(each for each in deadlines if each.kind is obligations.DeadlineKind.SETTLEMENT)

    def test_one_that_rose_after_it_was_paid_is_due_for_the_rest(self) -> None:
        """Paid short of what it comes to now, as an invoice added since leaves it: what is left is
        due, and recording it records that and settles the year."""
        self._payable_year()
        self._record_settlement()
        provision = self._schedule().health_provision
        assert provision is not None
        ContributionPayment.objects.filter(settles_year=YEAR).update(health=provision - 100)

        assert not self._settlement().is_settled
        assert self._settlement().amount == D(100)
        response = self._page()
        self.assertContains(response, f'<span class="money">{money(D(100))}</span> left to pay.')
        self.assertContains(response, f'<span class="money">{money(D(100))}</span> for {YEAR}.')
        self.assertContains(response, 'data-opens="settlement-dialog">Record payment</button>')
        self.assertContains(response, ">Mark as unpaid</button>")

        self._record_settlement()

        paid = ContributionPayment.objects.filter(settles_year=YEAR).values_list("health", flat=True)
        assert sorted(paid) == sorted([D(100), provision - 100])
        assert self._settlement().is_settled
        assert self._settlement().amount == provision

    def test_one_paid_in_two_parts_is_taken_off_a_part_at_a_time(self) -> None:
        """The other keeps its day and its amount, which decide what the year it was paid in deducts."""
        self._payable_year()
        self._record_settlement()
        provision = self._schedule().health_provision
        assert provision is not None
        ContributionPayment.objects.filter(settles_year=YEAR).update(health=provision - 100)
        self._record_settlement(paid_on=f"{YEAR + 1}-01-01")
        page = self._page()
        self.assertContains(page, f'Paid <span class="money">{money(provision - 100)}</span>')
        self.assertContains(page, f'Paid <span class="money">{money(D(100))}</span> on 1 Jan {YEAR + 1}.')

        self._remove_settlement()

        left = ContributionPayment.objects.get(settles_year=YEAR)
        assert (left.paid_on, left.health) == (today_in_poland(), provision - 100)
        assert not self._settlement().is_settled
        assert self._settlement().amount == D(100)

        self._remove_settlement()

        assert not ContributionPayment.objects.filter(settles_year=YEAR).exists()
        assert self._settlement().amount == provision

    def test_one_that_fell_after_it_was_paid_states_what_was_paid_and_overpaid(self) -> None:
        self._payable_year()
        self._record_settlement()
        provision = self._schedule().health_provision
        assert provision is not None
        ContributionPayment.objects.filter(settles_year=YEAR).update(health=provision + 100)

        assert self._settlement().is_settled
        assert self._settlement().amount == provision + 100
        page = self._page()
        self.assertContains(page, f'<span class="money">{money(D(100))}</span> overpaid.')
        self.assertContains(page, f'Paid <span class="money">{money(provision + 100)}</span>')

    def test_a_year_still_running_greys_the_press_saying_from_when(self) -> None:
        self._payable_year()

        with today_is(datetime.date(YEAR, 9, 11)):
            response = self._page()

        self.assertContains(response, 'data-opens="settlement-dialog" disabled>Record payment</button>')
        self.assertContains(response, f'<span class="reason">From 1 January {YEAR + 1}.</span>')

    def test_a_refund_is_never_offered_a_press(self) -> None:
        self._issued(1)
        self._paid_zus(datetime.date(YEAR, 2, 10), social="200000.00")

        response = self._page()

        self.assertNotContains(response, ">Record payment</button>")
        self.assertContains(response, "In April's DRA.")


class ReturnPaymentTests(PageTestCase):
    """What a filed PIT-28 leaves to pay (art. 21 ust. 2), recorded as paid against the year, as a
    month's ryczałt is against the month: due by the return's date until a payment is recorded."""

    # What the filed return states, which is not what the year works out to (4 800 for March's
    # invoice), so the figure can be told from the one worked out here.
    STATED = D("1885.00")

    def _filed(
        self, balance: decimal.Decimal | None = STATED, filed_on: datetime.date = datetime.date(YEAR + 1, 2, 15)
    ) -> None:
        """The year's return filed, stating `balance`, which a return recorded by hand leaves empty,
        for a year with March's invoice in it."""
        if not Invoice.objects.exists():
            self._issued(3)
        TaxReturn.objects.create(
            seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on, balance=balance
        )

    def _payment(self) -> obligations.Deadline | None:
        deadlines = self._schedule().deadlines

        return next((each for each in deadlines if each.kind is obligations.DeadlineKind.RETURN_PAYMENT), None)

    def _record_payment(self, paid_on: str = "", amount: str | None = None):  # noqa: ANN202
        """Record it paid on the day given, today when none is, and the amount where one is given."""
        sent = {"paid_on": paid_on or today_in_poland().isoformat()}
        if amount is not None:
            sent["amount"] = amount

        return self.client.post(reverse("return_payment_record", kwargs={"pk": self.seller.pk, "year": YEAR}), sent)

    def _remove_payment(self):  # noqa: ANN202
        return self.client.post(reverse("return_payment_remove", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_a_filed_return_leaves_its_balance_due_by_its_date(self) -> None:
        """The return's own date stays settled by the filing; the payment stands open beside it,
        at the figure the return stated."""
        self._filed()

        payment = self._payment()

        assert payment is not None
        assert payment.what == f"PIT-28 payment for {YEAR}"
        assert payment.amount == self.STATED
        assert payment.on == self._schedule().deadlines[0].on
        assert self._schedule().deadlines[0].is_settled
        assert not payment.is_settled

    def test_nothing_is_due_before_the_return_is_filed(self) -> None:
        """Until then the return's own date, which states the balance, stands for the payment."""
        self._issued(3)

        assert self._payment() is None

    def test_a_return_recorded_by_hand_takes_the_balance_worked_out(self) -> None:
        self._filed(balance=None)

        payment = self._payment()

        assert payment is not None
        assert payment.amount == D(4800)

    def test_a_return_claiming_a_refund_leaves_nothing_to_pay(self) -> None:
        self._filed(balance=D("-120.00"))

        assert self._payment() is None

    def test_recording_it_settles_it_at_the_figure_stated(self) -> None:
        self._filed()
        paid_on = datetime.date(YEAR + 1, 4, 20)

        with today_is(datetime.date(YEAR + 1, 5, 1)):
            response = self._record_payment(paid_on.isoformat())

        self.assertRedirects(response, self._year_url())
        recorded = TaxPayment.objects.get(settles_year=YEAR)
        assert recorded.amount == self.STATED
        assert recorded.paid_on == paid_on
        assert recorded.covers is None
        payment = self._payment()
        assert payment is not None
        assert payment.settled_on == paid_on

    def test_it_is_no_months_ryczalt(self) -> None:
        """The return takes off the ryczałt paid for the months, which this is not part of."""
        self._filed()
        before = self._schedule()

        self._record_payment()

        after = self._schedule()
        assert after.paid == before.paid
        assert after.balance == before.balance
        assert not any(month.obligations[0].is_settled for month in after.months)

    def test_a_year_whose_return_is_not_filed_has_nothing_to_record(self) -> None:
        self._issued(3)

        assert (
            refused(self._record_payment(), to=self._year_url())
            == f"Not recorded: no PIT-28 payment is due for {YEAR}."
        )
        assert not TaxPayment.objects.exists()

    def test_recording_it_twice_is_refused(self) -> None:
        self._filed()
        self._record_payment()

        assert refused(self._record_payment(), to=self._year_url()) == f"Not recorded: PIT-28 for {YEAR} already paid."
        assert TaxPayment.objects.filter(settles_year=YEAR).count() == 1

    def test_a_day_before_the_year_is_over_is_refused(self) -> None:
        self._filed()

        response = self._record_payment(f"{YEAR}-12-31")

        assert refused(response, to=self._year_url(), field="return_paid_on") == (
            f"Enter a date from 1 January {YEAR + 1} to today."
        )
        assert not TaxPayment.objects.exists()

    def test_something_that_is_not_a_date_is_refused(self) -> None:
        self._filed()

        assert (
            refused(self._record_payment("in April"), to=self._year_url(), field="return_paid_on")
            == "Enter a valid date."
        )

    def test_it_can_be_taken_off_again_leaving_the_months_alone(self) -> None:
        self._filed()
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800")
        self._record_payment()

        response = self._remove_payment()

        self.assertRedirects(response, self._year_url())
        assert not TaxPayment.objects.filter(settles_year=YEAR).exists()
        assert TaxPayment.objects.filter(covers=datetime.date(YEAR, 3, 1)).exists()

    def test_another_users_taxpayer_cannot_be_paid_for(self) -> None:
        self._filed()
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._record_payment().status_code == 404
        assert self._remove_payment().status_code == 404
        assert not TaxPayment.objects.exists()

    def test_the_page_offers_the_press_and_then_the_way_back(self) -> None:
        """Under After the year: what is left to pay and Record payment, then the day it was paid
        and Mark as unpaid."""
        self._filed()
        record = reverse("return_payment_record", kwargs={"pk": self.seller.pk, "year": YEAR})
        remove = reverse("return_payment_remove", kwargs={"pk": self.seller.pk, "year": YEAR})

        response = self._page()
        self.assertContains(
            response, f'Filed 15 Feb {YEAR + 1}. <span class="money">{money(self.STATED)}</span> to pay.'
        )
        self.assertContains(response, f'action="{record}"')
        self.assertContains(response, ">Record payment</button>")

        self._record_payment()

        response = self._page()
        self.assertContains(response, f"Filed 15 Feb {YEAR + 1}. Paid on {today_in_poland():%-d %b %Y}.")
        self.assertNotContains(response, f'action="{record}"')
        self.assertContains(response, f'action="{remove}"')
        self.assertContains(response, ">Mark as unpaid</button>")

    def test_a_correction_stating_more_leaves_the_rest_to_pay(self) -> None:
        """Paid at the first return's figure, then a correction raises it by 500: the rest is due,
        and recording it records the 500, which settles it."""
        self._filed()
        self._record_payment()
        self._filed(balance=self.STATED + 500, filed_on=datetime.date(YEAR + 1, 3, 1))

        payment = self._payment()

        assert payment is not None
        assert not payment.is_settled
        assert payment.amount == D(500)
        response = self._page()
        self.assertContains(response, f'<span class="money">{money(D(500))}</span> left to pay.')
        self.assertContains(response, ">Record payment</button>")
        self.assertContains(response, ">Mark as unpaid</button>")

        self._record_payment(amount="500")

        assert sorted(TaxPayment.objects.filter(settles_year=YEAR).values_list("amount", flat=True)) == [
            D(500),
            self.STATED,
        ]
        payment = self._payment()
        assert payment is not None
        assert payment.is_settled

    def test_a_payment_recorded_after_a_correction_is_taken_at_what_was_paid(self) -> None:
        """Made before the correction, it paid what the return stated then, and what the correction
        added is still to pay."""
        self._filed()
        self._filed(balance=self.STATED + 300, filed_on=datetime.date(YEAR + 1, 3, 1))
        self.assertContains(self._page(), f'value="{self.STATED + 300}"')
        assert refused(self._record_payment(amount="0"), to=self._year_url(), field="return_amount") == (
            tax_payments.AMOUNT_REFUSED
        )

        self._record_payment(paid_on=f"{YEAR + 1}-02-20", amount=str(self.STATED))

        payment = self._payment()
        assert payment is not None
        assert (payment.amount, payment.is_settled) == (D(300), False)

        self._record_payment(amount="300")

        assert refused(self._record_payment(amount="300"), to=self._year_url()) == (
            f"Not recorded: PIT-28 for {YEAR} already paid."
        )

    def test_a_months_ryczalt_paid_after_the_filing_counts_towards_what_the_return_stated(self) -> None:
        """One recorded on its month before the filing was recorded, or before such a day was
        refused, and one made the day the return was filed. One the return had already taken off, or
        one made before the filing, does not."""
        self._filed(balance=D(4800), filed_on=datetime.date(YEAR + 1, 2, 15))
        march = datetime.date(YEAR, 3, 1)
        for paid_on, before, due in (
            (datetime.date(YEAR + 1, 2, 16), False, False),
            (datetime.date(YEAR + 1, 2, 16), True, True),
            (datetime.date(YEAR + 1, 2, 15), False, False),
            (datetime.date(YEAR + 1, 2, 15), True, True),
            (datetime.date(YEAR + 1, 2, 14), False, True),
        ):
            with self.subTest(paid_on=paid_on, before=before):
                TaxPayment.objects.all().delete()
                paid = TaxPayment.objects.create(seller=self.seller, covers=march, paid_on=paid_on, amount=D(4800))
                if before:
                    TaxPayment.objects.filter(pk=paid.pk).update(
                        created_at=TaxReturn.objects.get().created_at - datetime.timedelta(hours=1)
                    )

                payment = self._payment()

                assert payment is not None
                assert (payment.is_settled, payment.amount) == (not due, D(4800))

    def test_of_two_returns_filed_on_one_day_the_later_made_stands(self) -> None:
        """A correction filed the day the return was: its figure is the one to pay."""
        self._filed(balance=D("-120.00"))
        self._filed()

        payment = self._payment()

        assert payment is not None
        assert payment.amount == self.STATED

        self._filed(balance=D("-120.00"))

        assert self._payment() is None

    def test_a_return_recorded_by_hand_takes_the_amount_typed(self) -> None:
        """It states no figure, so the amount paid is typed, starting at the one worked out, and
        may be nothing."""
        self._filed(balance=None)

        self.assertContains(self._page(), 'name="amount" inputmode="decimal" placeholder="0.00" autocomplete="off"')
        self.assertContains(self._page(), 'value="4800.00"')

        self._record_payment(amount="0")

        assert TaxPayment.objects.get(settles_year=YEAR).amount == 0
        payment = self._payment()
        assert payment is not None
        assert payment.is_settled

    def test_a_correction_recorded_by_hand_after_a_payment_takes_a_further_one(self) -> None:
        """1000 paid on a return filed elsewhere, then a correction filed elsewhere: nothing here
        knows whether it asks for more, so the payment stays settled, nothing is due, and the
        Overview offers to record a further amount, which adds to it."""
        self._filed(balance=None)
        self._record_payment(amount="1000")
        self._filed(balance=None, filed_on=datetime.date(YEAR + 1, 3, 1))

        payment = self._payment()

        assert payment is not None
        assert payment.is_settled
        response = self._page()
        self.assertContains(response, ">Record payment</button>")
        self.assertContains(response, 'name="amount" inputmode="decimal" placeholder="0.00" autocomplete="off"\n')
        self.assertContains(response, ">Mark as unpaid</button>")

        self._record_payment(amount="500")

        payment = self._payment()
        assert payment is not None
        assert payment.is_settled
        assert payment.amount == D(1500)
        self.assertNotContains(self._page(), ">Record payment</button>")

    def test_a_late_ryczalt_counts_towards_a_return_at_two_rates_recorded_by_hand(self) -> None:
        """Paid after the filing and recorded on its month before the filing was: the balance worked
        out here takes it off, so only the rest is due, and nothing once the months cover the year."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)
        late = datetime.date(YEAR + 1, 3, 20)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4800", on=late)
        self._filed(balance=None)

        payment = self._payment()

        assert payment is not None
        assert (payment.is_settled, payment.amount) == (False, D(3400))
        self.assertContains(self._page(), 'value="3400.00"')

        self._paid_ryczalt(datetime.date(YEAR, 4, 1), "3400", on=late)

        assert self._payment() is None
        self.assertNotContains(self._page(), 'id="return_paid_on"')

    def test_a_return_recorded_by_hand_claiming_a_refund_says_so(self) -> None:
        """More ryczałt paid for the months than the year works out to: the refund is the one
        worked out, and nothing is offered to record."""
        self._filed(balance=None)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "5000")

        response = self._page()

        assert self._payment() is None
        self.assertContains(response, f'Filed 15 Feb {YEAR + 1}. <span class="money">{money(D(200))}</span> overpaid.')
        self.assertNotContains(response, ">Record payment</button>")

    def test_a_return_recorded_by_hand_needs_the_amount(self) -> None:
        self._filed(balance=None)

        response = self._record_payment(amount="")

        assert refused(response, to=self._year_url(), field="return_amount") == tax_payments.AMOUNT_REFUSED
        assert not TaxPayment.objects.exists()

    def test_an_amount_for_a_return_that_states_its_figure_is_refused(self) -> None:
        self._filed()

        response = self._record_payment(amount="1000")

        assert refused(response, to=self._year_url(), field="return_amount") == tax_payments.AMOUNT_UNASKED
        assert not TaxPayment.objects.exists()

    def test_a_refund_stays_said_while_a_correction_waits(self) -> None:
        self._filed(balance=D("-120.00"))
        TaxReturn.objects.create(seller=self.seller, year=YEAR, xml=b"<Deklaracja/>", produced_at=timezone.now())

        self.assertContains(self._page(), f'<span class="money">{money(D("120.00"))}</span> overpaid.')

    def test_a_refund_says_so_and_offers_no_press(self) -> None:
        self._filed(balance=D("-120.00"))

        response = self._page()

        self.assertContains(
            response, f'Filed 15 Feb {YEAR + 1}. <span class="money">{money(D("120.00"))}</span> overpaid.'
        )
        self.assertNotContains(response, reverse("return_payment_record", kwargs={"pk": self.seller.pk, "year": YEAR}))
