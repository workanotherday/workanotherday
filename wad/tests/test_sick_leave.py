"""Days on zasiłek chorobowy (`SickLeave`), against figures worked out by hand from art. 18 ust. 9 and 10
ustawy o systemie ubezpieczeń społecznych (Dz.U. 2026 poz. 1474)."""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING, Any

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad import contributions, dra, ewidencja, obligations
from wad.contributions import Regime
from wad.models import (
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    HealthContributionYear,
    Seller,
    SocialContributionYear,
)
from wad.templatetags.money import money
from wad.tests.clock import today_is

if TYPE_CHECKING:
    from wad.contributions import Social

D = decimal.Decimal

NOVEMBER = datetime.date(2026, 11, 1)
PAID_ON = datetime.date(2026, 12, 18)


class SickLeaveTestCase(TestCase):
    """A sole trader on pełne składki with chorobowe since 2020, in December 2026."""

    def setUp(self) -> None:
        self.enterContext(today_is(datetime.date(2026, 12, 21)))
        self.owner = User.objects.create_user("owner@example.com", "owner@example.com", "x")
        self.client.force_login(self.owner)
        self.seller = Seller.objects.create(
            user=self.owner,
            name="Jan Kowalski",
            nip="5260250274",
            taxes_enabled=True,
            business_started_on=datetime.date(2020, 1, 1),
            first_month=datetime.date(2026, 1, 1),
            reliefs_chosen=True,
            chorobowe=True,
        )
        SocialContributionYear.objects.update_or_create(
            year=2026, defaults={"minimum_wage": D(4806), "forecast_average_wage": D(9420)}
        )
        HealthContributionYear.objects.update_or_create(
            year=2026, defaults={"lower_base": D("5537.18"), "middle_base": D("9228.64"), "upper_base": D("16611.55")}
        )

    def _social(self, days: int, month: datetime.date = NOVEMBER, **changes: object) -> Social:
        for name, value in changes.items():
            setattr(self.seller, name, value)
        self.seller.save()
        self.seller.sick_leaves.create(month=month, days=days)
        owed = contributions.social(self.seller, month.year, month.month)
        assert owed is not None

        return owed

    def _month(self, number: int = 11) -> obligations.Month:
        built = obligations.schedule(self.seller, 2026, set())

        return next(month for month in built.months if month.month == number)

    def _save(self, days: str, month: int = 11) -> Any:  # noqa: ANN401
        url = reverse("sick_leave_save", args=[self.seller.pk, 2026, month])

        return self.client.post(url, {"days": days}, follow=True)

    def _paid_in_full(self) -> ContributionPayment:
        """November paid at the składki owed without zasiłek: 1788.29 insurances and 138.47 FP and FS."""
        return ContributionPayment.objects.create(
            seller=self.seller,
            covers=NOVEMBER,
            paid_on=PAID_ON,
            social=D("1788.29"),
            funds=D("138.47"),
            health=self._month().health,
        )


class ReducedBaseTests(SickLeaveTestCase):
    def test_ten_days_of_november_on_full_contributions(self) -> None:
        """5652.00 / 30 x 20 = 3768.00, and each rate of it: 1284.52 in place of 1926.76. FP and FS
        are owed though 3768.00 is under the minimum wage of 4806, the whole month's base being over it."""
        owed = self._social(10)

        assert (owed.regime, owed.base, owed.sick_days) == (Regime.FULL, D("3768.00"), 10)
        assert (owed.pension, owed.disability, owed.accident) == (D("735.51"), D("301.44"), D("62.93"))
        assert (owed.sickness, owed.funds) == (D("92.32"), D("92.32"))
        assert (owed.insurances, owed.total) == (D("1192.20"), D("1284.52"))

    def test_the_preferential_base_falls_as_well(self) -> None:
        """30% of 4806 is 1441.80: / 30 x 20 = 961.20, without FP and FS."""
        owed = self._social(10, business_started_on=datetime.date(2026, 1, 1), preferential_contributions=True)

        assert (owed.regime, owed.base, owed.funds) == (Regime.PREFERENTIAL, D("961.20"), D(0))

    def test_zus_own_example(self) -> None:
        """Example 31 of ZUS's guide for sole traders (2026): 780 zł, zasiłek from 26 to 31 January
        2020, 780 / 31 x 25 = 629.03."""
        SocialContributionYear.objects.create(year=2020, minimum_wage=D(2600), forecast_average_wage=D(5227))
        owed = self._social(6, datetime.date(2020, 1, 1), preferential_contributions=True)

        assert owed.base == D("629.03")

    def test_a_month_the_business_started_in(self) -> None:
        """Started 11 November: 20 days insured, 10 of them on zasiłek. 5652.00 / 30 x 10 = 1884.00."""
        owed = self._social(10, business_started_on=datetime.date(2026, 11, 11))

        assert (owed.base, owed.insured_days, owed.sick_days) == (D("1884.00"), 20, 10)

    def test_a_whole_month_owes_no_social_contributions(self) -> None:
        """No day is left to charge. The regime stands, so wakacje składkowe can still be claimed two
        months later, and the health contribution is owed in full."""
        whole = self._month().health
        owed = self._social(30)

        assert (owed.regime, owed.base, owed.total) == (Regime.FULL, D("0.00"), D(0))
        assert owed.not_charged == "None owed for a whole month on zasiłek"
        assert self._month().health == whole
        assert self._month().dra_total == whole

    def test_wakacje_skladkowe_keep_the_whole_base(self) -> None:
        """Art. 18d: ust. 9 and 10 don't apply to a month the state pays."""
        ContributionHoliday.objects.create(seller=self.seller, month=NOVEMBER)
        owed = self._social(10)

        assert (owed.base, owed.sick_days, owed.total) == (D("5652.00"), 0, D(0))


class DraTests(SickLeaveTestCase):
    def _refusal(self, days: int) -> str:
        self._social(days)

        return dra.refusal(self._month(), self.seller, today=datetime.date(2026, 12, 21))

    def test_a_month_in_part_is_refused_only_for_the_seller_details(self) -> None:
        """The DRA has no field for zasiłek: only the seller's own details are missing here."""
        assert self._refusal(10).startswith("Enter the seller's")

    def test_a_whole_month_is_filled_in_by_hand(self) -> None:
        assert self._refusal(30) == dra.WHOLE_MONTH_SICK


class MonthPageTests(SickLeaveTestCase):
    def test_days_are_saved_changed_and_taken_off(self) -> None:
        page = self._save("10").content.decode()
        assert "10 days on zasiłek" in page
        assert money(D("3768.00")) in page

        self._save("5")
        assert self.seller.sick_leaves.get().days == 5

        self._save("0")
        assert not self.seller.sick_leaves.exists()

    def test_more_days_than_insured_are_refused(self) -> None:
        for typed in ("31", "-1", "2.5", "", "x"):
            with self.subTest(typed=typed):
                assert "Enter a number of days from 0 to 30." in self._save(typed).content.decode()
        assert not self.seller.sick_leaves.exists()

    def test_a_month_on_ulga_na_start_takes_none(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(
            business_started_on=datetime.date(2026, 10, 1), ulga_na_start=True
        )

        assert "Not saved: no składki społeczne for November." in self._save("10").content.decode()
        assert not self.seller.sick_leaves.exists()

    def test_a_filed_month_asks_for_a_corrected_dra(self) -> None:
        ContributionDeclaration.objects.create(
            seller=self.seller, month=NOVEMBER, filed_on=PAID_ON, health=self._month().health
        )

        assert "Correct November&#x27;s DRA in ePłatnik" in self._save("10").content.decode()


class PaidInFullTests(SickLeaveTestCase):
    def test_the_deduction_counts_what_the_month_owes(self) -> None:
        """Paid in full before the days are entered. The payment keeps what was transferred, 642.24 of
        it overpaid, and December deducts the 1192.20 of insurances owed and half the health
        contribution, as the year's return does."""
        payment = self._paid_in_full()
        assert self._month(12).deductible == D("1788.29") + (payment.health / 2).quantize(D("0.01"))

        self._save("10")
        payment.refresh_from_db()

        assert payment.social == D("1788.29")
        assert self._month(12).deductible == D("1192.20") + (payment.health / 2).quantize(D("0.01"))
        assert ewidencja.register(self.seller, 2026).social_paid == D("1192.20")
        skladki = self._month().obligations[1]
        assert (skladki.overpayment, skladki.is_payable) == (D("642.24"), False)

    def test_the_days_taken_off_count_it_whole_again(self) -> None:
        self._paid_in_full()
        self._save("10")
        self._save("0")

        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29")


class HandledElsewhereTests(SickLeaveTestCase):
    def test_a_payment_of_the_reduced_dra_is_divided_again(self) -> None:
        """A month before the first one here, paid at its reduced DRA: 1284.52 and 830.58 of health.
        Once its days are entered, the payment is those exact parts."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 12, 1))
        self.seller.refresh_from_db()
        ContributionDeclaration.objects.create(seller=self.seller, month=NOVEMBER, health=D("830.58"))
        owed = self._month().social
        assert owed is not None
        social, funds, health = obligations.split_paid(D("2115.10"), owed, D("830.58"))
        payment = ContributionPayment.objects.create(
            seller=self.seller, covers=NOVEMBER, paid_on=PAID_ON, social=social, funds=funds, health=health
        )

        self._save("10")
        payment.refresh_from_db()

        assert (payment.social, payment.funds, payment.health) == (D("1192.20"), D("92.32"), D("830.58"))
