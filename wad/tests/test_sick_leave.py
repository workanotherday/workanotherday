"""Days on zasiłek chorobowy (`SickLeave`), against figures worked out by hand from art. 18 ust. 9 and 10
ustawy o systemie ubezpieczeń społecznych (Dz.U. 2026 poz. 1474)."""

from __future__ import annotations

import datetime
import decimal
import re
from typing import TYPE_CHECKING, Any

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad import contributions, dra, ewidencja, ical, obligations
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
        assert contributions.sick_days(self.seller) == {NOVEMBER: 5}

        self._save("0")
        assert contributions.sick_days(self.seller) == {}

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

        page = self._save("10").content.decode()

        assert "If November&#x27;s DRA was filed with other składki, correct it in ePłatnik." in page
        assert "You overpaid" not in page


class PaidInFullTests(SickLeaveTestCase):
    """November paid in full on 18 December, before its 10 days are entered on 21 December: 1788.29 of
    insurances for the 1192.20 owed, 596.09 too much."""

    def _paid_later(self, paid_on: datetime.date, covers: datetime.date = datetime.date(2026, 12, 1)) -> None:
        """A later month's składki, recorded in full: 1788.29 of insurances and 138.47 of FP and FS."""
        ContributionPayment.objects.create(
            seller=self.seller, covers=covers, paid_on=paid_on, social=D("1788.29"), funds=D("138.47"), health=D(0)
        )

    def test_the_month_paid_keeps_its_deduction(self) -> None:
        """What was paid comes off in the month it was paid (art. 26 ust. 1 pkt 2 lit. a of the PIT
        act), so entering the days changes nothing already deducted. November shows 642.24 overpaid:
        596.09 of insurances and 46.15 of FP and FS."""
        payment = self._paid_in_full()
        paid = D("1788.29") + (payment.health / 2).quantize(D("0.01"))
        assert self._month(12).deductible == paid

        self._save("10")
        payment.refresh_from_db()

        assert payment.social == D("1788.29")
        assert self._month(12).deductible == paid
        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29")
        skladki = self._month().obligations[1]
        assert (skladki.overpayment, skladki.is_payable) == (D("642.24"), False)

    def test_saving_the_days_says_to_transfer_less(self) -> None:
        self._paid_in_full()

        said = f"You overpaid {money(D('642.24'))}. It comes off the next składki you pay."
        assert said in self._save("10").content.decode()
        assert "You overpaid" not in self._save("0").content.decode()

    def test_the_overpayment_comes_off_the_next_payment(self) -> None:
        """December's składki, paid on 20 January 2027 less the overpayment (art. 24 ust. 6a ustawy o
        sus): 1788.29 - 596.09 = 1192.20 deducted of them, and all of January's a month later."""
        self._paid_in_full()
        self._save("10")
        self._paid_later(datetime.date(2027, 1, 20))
        assert ewidencja.register(self.seller, 2027).social_paid == D("1192.20")

        self._paid_later(datetime.date(2027, 2, 20), datetime.date(2027, 1, 1))
        assert ewidencja.register(self.seller, 2027).social_paid == D("1192.20") + D("1788.29")
        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29")

    def test_an_overpayment_larger_than_a_payment_goes_on_to_the_next(self) -> None:
        """A whole month on zasiłek overpays all 1788.29. The next payment, of 1000.00, is used up, and
        788.29 comes off the one after it: 1000.00."""
        self._paid_in_full()
        self._save("30")
        self._paid_later(datetime.date(2027, 1, 20))
        self.seller.contribution_payments.filter(paid_on__year=2027).update(social=D("1000.00"))
        self._paid_later(datetime.date(2027, 2, 20), datetime.date(2027, 1, 1))

        assert ewidencja.register(self.seller, 2027).social_paid == D("1000.00")

    def test_a_payment_made_before_the_days_were_entered_keeps_its_deduction(self) -> None:
        self._paid_in_full()
        self._paid_later(datetime.date(2026, 12, 20), datetime.date(2026, 10, 1))
        self._save("10")

        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29") * 2

    def test_the_days_taken_off_count_the_next_payment_whole(self) -> None:
        self._paid_in_full()
        self._save("10")
        self._save("0")
        self._paid_later(datetime.date(2027, 1, 20))

        assert ewidencja.register(self.seller, 2027).social_paid == D("1788.29")

    def test_days_changed_after_a_payment_leave_what_it_was_made_at(self) -> None:
        """5 days leave 4710.00 of the base and 1490.25 of insurances, so 298.04 was overpaid, and comes
        off December's payment: 1490.25. With 10 days, the other 298.05 of the 596.09 comes off January's,
        1490.24, and December's stays. Taking the days off after it changes neither."""
        self._paid_in_full()
        self._save("5")
        self._paid_later(datetime.date(2027, 1, 20))
        self.enterContext(today_is(datetime.date(2027, 1, 25)))
        self._save("10")
        assert ewidencja.register(self.seller, 2027).social_paid == D("1490.25")

        self._paid_later(datetime.date(2027, 2, 20), datetime.date(2027, 1, 1))
        assert ewidencja.register(self.seller, 2027).social_paid == D("1490.25") + D("1490.24")

        self.enterContext(today_is(datetime.date(2027, 2, 25)))
        self._save("0")
        assert ewidencja.register(self.seller, 2027).social_paid == D("1490.25") + D("1490.24")

    def test_the_notice_states_only_what_is_left(self) -> None:
        """Of the 642.24 overpaid with 10 days, 321.11 came off December's payment while 5 were entered.
        With 9 days, 578.00 is overpaid, less than the 642.24 used by then, so nothing is left."""
        self._paid_in_full()
        self._save("5")
        self._paid_later(datetime.date(2026, 12, 21))
        assert f"You overpaid {money(D('321.13'))}." in self._save("10").content.decode()

        self._paid_later(datetime.date(2026, 12, 21), datetime.date(2027, 1, 1))
        assert "You overpaid" not in self._save("9").content.decode()

    def test_a_setting_changed_later_overpays_nothing(self) -> None:
        """November paid at its reduced składki, then chorobowe turned off: its insurances fall to 1099.88,
        but not for the zasiłek, so nothing comes off December's payment."""
        self._save("10")
        ContributionPayment.objects.create(
            seller=self.seller, covers=NOVEMBER, paid_on=PAID_ON, social=D("1192.20"), funds=D("92.32")
        )
        Seller.objects.filter(pk=self.seller.pk).update(chorobowe=False)
        self.seller.refresh_from_db()
        self._paid_later(datetime.date(2026, 12, 21))

        assert ewidencja.register(self.seller, 2026).social_paid == D("1192.20") + D("1788.29")

    def test_a_full_payment_recorded_after_the_days(self) -> None:
        """Set to 0, November's payment is recorded in full, and the days entered again overpay it."""
        self._save("10")
        self._save("0")
        self._paid_in_full()
        self._save("10")

        assert self._month().obligations[1].overpayment == D("642.24")
        assert self._month(12).credited.total == D("642.24")

    def test_a_payment_made_before_the_full_one_was_recorded_was_whole(self) -> None:
        """December is paid while November has no payment here, so in full. November's, recorded after it
        and overpaid by the days entered again, is all left to come off a later month's."""
        self._save("10")
        self._paid_later(datetime.date(2026, 12, 21))
        self._save("0")
        self._paid_in_full()
        self._save("10")

        assert self._month(12).credited.total == D(0)
        assert contributions.credited(self.seller, 2026).left.total == D("642.24")

    def test_health_still_owed_comes_out_of_the_overpayment(self) -> None:
        """The corrected DRA declares 332.23 more health than was paid. November is then overpaid by
        642.24 - 332.23 = 310.01, 263.86 of it insurances."""
        paid = self._paid_in_full()
        ContributionDeclaration.objects.create(
            seller=self.seller, month=NOVEMBER, filed_on=PAID_ON, health=paid.health + D("332.23")
        )
        self._save("10")

        assert self._month().obligations[1].overpayment == D("310.01")
        assert self._month(12).credited == contributions.Parts(D("263.86"), D("46.15"))

    def test_the_health_band_counts_what_was_transferred(self) -> None:
        """Art. 81 ust. 2g of the health act takes off the składki paid: January 2027 has 1192.20 of
        them, which its przychód so far of nothing is less by."""
        self._paid_in_full()
        self._save("10")
        self._paid_later(datetime.date(2027, 1, 20))

        assert obligations.schedule(self.seller, 2027, set()).months[0].cumulative == -D("1192.20")

    def test_the_overview_states_what_came_off(self) -> None:
        """The year's ZUS payments list December's in full, then the overpayment of 596.09 insurances and
        46.15 FP and FS, which the totals are less by: 1192.20 and 92.32."""
        self._paid_in_full()
        self._save("10")
        self._paid_later(datetime.date(2027, 1, 20))
        self.enterContext(today_is(datetime.date(2027, 2, 1)))

        page = self.client.get(reverse("obligations", args=[self.seller.pk, 2027])).content.decode()

        assert "From an overpayment for zasiłek" in page
        assert f"-{money(D('596.09'))}" in page
        assert f"-{money(D('46.15'))}" in page
        built = obligations.schedule(self.seller, 2027, set())
        assert (built.register.social_paid, built.funds_paid) == (D("1192.20"), D("92.32"))

    def test_what_a_month_paid_at_its_reduced_contributions_deducts(self) -> None:
        """Days entered before the payment: 1192.20 is paid, and nothing is overpaid."""
        self._save("10")
        ContributionPayment.objects.create(
            seller=self.seller, covers=NOVEMBER, paid_on=PAID_ON, social=D("1192.20"), funds=D("92.32")
        )
        self._paid_later(datetime.date(2026, 12, 21))

        assert ewidencja.register(self.seller, 2026).social_paid == D("1192.20") + D("1788.29")


class NextTransferTests(SickLeaveTestCase):
    """What the first month paid after an overpayment says to transfer, and that its payment deducts the
    same. December owes 1788.29 of insurances, 138.47 of FP and FS and 498.35 of health: 2425.11.
    November, paid in full before its 10 days are entered, is overpaid by 642.24, 596.09 of it
    insurances, so 1782.87 is left to transfer."""

    def setUp(self) -> None:
        super().setUp()
        SocialContributionYear.objects.update_or_create(
            year=2027, defaults={"minimum_wage": D(4806), "forecast_average_wage": D(9420)}
        )
        HealthContributionYear.objects.update_or_create(
            year=2027, defaults={"lower_base": D("5537.18"), "middle_base": D("9228.64"), "upper_base": D("16611.55")}
        )
        self._paid_in_full()

    def _in_january(self) -> None:
        """15 January 2027, with December's DRA filed."""
        self.enterContext(today_is(datetime.date(2027, 1, 15)))
        ContributionDeclaration.objects.create(
            seller=self.seller,
            month=datetime.date(2026, 12, 1),
            filed_on=datetime.date(2027, 1, 15),
            health=D("498.35"),
        )

    def _page(self) -> str:
        """December's page as text, each run of white space, the amounts' own included, as one space."""
        page = self.client.get(reverse("month", args=[self.seller.pk, 2026, 12])).content.decode()

        return " ".join(re.sub(r"<[^>]+>", " ", page).split())

    def _transfer(self, year: int, month: int) -> obligations.Obligation:
        built = obligations.schedule(self.seller, year, set())

        return next(each for each in built.months if each.month == month).obligations[1]

    def _record(self, paid_on: str, year: int = 2026, month: int = 12) -> None:
        url = reverse("payments_record", args=[self.seller.pk, year, month, "skladki"])
        self.client.post(url, {"paid_on": paid_on})

    def test_december_says_what_to_transfer_and_deducts_it(self) -> None:
        """The page and the transfer details state 1782.87 and where it comes from, the DRA's total
        standing. Recorded, the payment deducts 1788.29 - 596.09 = 1192.20."""
        self._save("10")
        self._in_january()
        before = self._transfer(2026, 12)
        assert (before.amount, before.credited, before.to_transfer) == (D("2425.11"), D("642.24"), D("1782.87"))

        page = self._page()
        less = "2 425.11 less 642.24 overpaid for zasiłek"
        assert page.count(less) == 2
        assert "Kwota 1782.87 PLN" in page
        assert "Składki = 2 425.11" in page

        self._record("2027-01-15")

        assert "Paid 1 782.87 on 15 Jan: 2 425.11 less 642.24 overpaid for zasiłek." in self._page()
        after = self._transfer(2026, 12)
        assert (after.transferred, after.to_transfer, after.is_payable) == (D("1782.87"), D(0), False)
        assert ewidencja.register(self.seller, 2027).social_paid == D("1192.20")

    def test_the_dashboard_and_the_calendar_state_the_transfer(self) -> None:
        self._save("10")
        self._in_january()

        assert money(D("1782.87")) in self.client.get(reverse("index")).content.decode()
        month = self._month(12)
        assert f"składki {ical.money(D('1782.87'))}" in ical.month_note(month)

        self._record("2027-01-15")
        assert f"Paid: składki {ical.money(D('1782.87'))}" in ical.month_note(self._month(12))

    def test_a_payment_made_before_the_days_were_entered_was_whole(self) -> None:
        """December paid on 20 December and recorded after the days are entered on the 21st: 2425.11 was
        transferred, and January's transfer is less instead."""
        self._save("10")
        self._in_january()
        self._record("2026-12-20")

        assert self._transfer(2026, 12).transferred == D("2425.11")
        assert self._transfer(2027, 1).credited == D("642.24")

    def test_an_overpayment_larger_than_a_month_goes_on_to_the_next(self) -> None:
        """October and November, wholly on zasiłek, are overpaid by 1926.76 each: December's transfer is
        its 498.35 of health, and so is January's."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(2026, 10, 1),
            paid_on=datetime.date(2026, 11, 20),
            social=D("1788.29"),
            funds=D("138.47"),
        )
        self._save("31", 10)
        self._save("30")

        for year, month in ((2026, 12), (2027, 1)):
            transfer = self._transfer(year, month)
            assert (transfer.credited, transfer.to_transfer) == (D("1926.76"), D("498.35"))
        assert self._transfer(2027, 2).credited == D(0)

    def test_a_later_month_paid_first_is_paid_whole(self) -> None:
        """December's page keeps stating the lower transfer while January, whose page states all of it, is
        paid before it."""
        self._save("10")
        self.enterContext(today_is(datetime.date(2027, 2, 1)))
        self._record("2027-02-01", 2027, 1)

        assert self._transfer(2027, 1).transferred == D("2425.11")
        assert self._transfer(2026, 12).to_transfer == D("1782.87")
        assert ewidencja.register(self.seller, 2027).social_paid == D("1788.29")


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

    def test_a_payment_of_the_full_dra_stays_whatever_days_are_entered(self) -> None:
        """2757.34, the DRA without zasiłek, is divided as that DRA declared it however often the days
        change."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 12, 1))
        self.seller.refresh_from_db()
        ContributionDeclaration.objects.create(seller=self.seller, month=NOVEMBER, health=D("830.58"))
        payment = ContributionPayment.objects.create(
            seller=self.seller,
            covers=NOVEMBER,
            paid_on=PAID_ON,
            social=D("1788.29"),
            funds=D("138.47"),
            health=D("830.58"),
        )

        for days in ("10", "8"):
            with self.subTest(days=days):
                self._save(days)
                payment.refresh_from_db()

                assert (payment.social, payment.funds, payment.health) == (D("1788.29"), D("138.47"), D("830.58"))

    def test_its_overpayment_comes_off_no_other_payment(self) -> None:
        """Payments of months handled elsewhere are typed at what was transferred, so what ZUS counted
        towards them shows already."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(2026, 12, 1))
        self.seller.refresh_from_db()
        ContributionPayment.objects.create(
            seller=self.seller, covers=NOVEMBER, paid_on=PAID_ON, social=D("1788.29"), funds=D("138.47")
        )
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(2026, 12, 1),
            paid_on=datetime.date(2026, 12, 21),
            social=D("1788.29"),
        )
        self.seller.sick_leaves.create(month=NOVEMBER, days=10)

        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29") * 2
