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
    """November paid in full on 18 December, before its 10 days are entered on 21 December: 642.24 too
    much, 1788.29 - 1192.20 = 596.09 of it insurances and 138.47 - 92.32 = 46.15 FP and FS. December
    owes 1788.29 of insurances, 138.47 of FP and FS and 498.35 of health: 2425.11."""

    def setUp(self) -> None:
        super().setUp()
        SocialContributionYear.objects.update_or_create(
            year=2027, defaults={"minimum_wage": D(4806), "forecast_average_wage": D(9420)}
        )
        HealthContributionYear.objects.update_or_create(
            year=2027, defaults={"lower_base": D("5537.18"), "middle_base": D("9228.64"), "upper_base": D("16611.55")}
        )
        self.november = self._paid_in_full()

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

    def _record(self, paid_on: str, year: int = 2026, month: int = 12) -> ContributionPayment:
        url = reverse("payments_record", args=[self.seller.pk, year, month, "skladki"])
        self.client.post(url, {"paid_on": paid_on})

        return self.seller.contribution_payments.get(covers=datetime.date(year, month, 1))

    def _unpaid(self, month: int) -> None:
        self.client.post(reverse("payments_remove", args=[self.seller.pk, 2026, month, "skladki"]))

    def _parts(self, year: int = 2026, month: int = 12) -> tuple[D, ...]:
        """What the month's payment is stored with: the insurances, FP and FS and health transferred, then
        what the overpayment covered of the first two."""
        payment = self.seller.contribution_payments.get(covers=datetime.date(year, month, 1))

        return payment.social, payment.funds, payment.health, payment.credited_social, payment.credited_funds

    def test_the_month_paid_keeps_its_deduction(self) -> None:
        """What was paid comes off in the month it was paid (art. 26 ust. 1 pkt 2 lit. a of the PIT
        act), so entering the days changes nothing already deducted: 1788.29 and half of 498.35."""
        assert self._month(12).deductible == D("2037.47")

        self._save("10")

        assert self._parts(month=11)[0] == D("1788.29")
        assert self._month(12).deductible == D("2037.47")
        assert ewidencja.register(self.seller, 2026).social_paid == D("1788.29")
        skladki = self._month().obligations[1]
        assert (skladki.overpayment, skladki.is_payable) == (D("642.24"), False)

    def test_saving_the_days_says_to_transfer_less(self) -> None:
        said = f"You overpaid {money(D('642.24'))}. It comes off the next składki you pay."
        assert said in self._save("10").content.decode()
        assert "You overpaid" not in self._save("0").content.decode()

    def test_december_says_what_to_transfer_and_deducts_it(self) -> None:
        """The page and the transfer details state 2425.11 - 642.24 = 1782.87 and where it comes from, the
        DRA's total standing. The payment is stored with 1788.29 - 596.09 = 1192.20 of insurances, which
        it deducts, and 138.47 - 46.15 = 92.32 of FP and FS. January's is whole again."""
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

        assert self._parts() == (D("1192.20"), D("92.32"), D("498.35"), D("596.09"), D("46.15"))
        page = self._page()
        assert f"1 782.87 Paid on 15 Jan. {less}" in page
        assert "New total" not in page
        after = self._transfer(2026, 12)
        assert (after.paid, after.to_transfer, after.is_payable) == (D("1782.87"), D("1782.87"), False)
        assert ewidencja.register(self.seller, 2027).social_paid == D("1192.20")
        assert self._transfer(2027, 1).credited == D(0)

    def test_the_dashboard_and_the_calendar_state_the_transfer(self) -> None:
        self._save("10")
        self._in_january()

        assert money(D("1782.87")) in self.client.get(reverse("index")).content.decode()
        assert f"składki {ical.money(D('1782.87'))}" in ical.month_note(self._month(12))

        self._record("2027-01-15")
        assert f"Paid: składki {ical.money(D('1782.87'))}" in ical.month_note(self._month(12))

    def test_the_overview_and_the_health_band_count_what_was_transferred(self) -> None:
        """The year's ZUS payments come to 1192.20 of insurances and 92.32 of FP and FS. Art. 81 ust. 2g of
        the health act takes the insurances paid off January's przychód so far, which is nothing."""
        self._save("10")
        self._in_january()
        self._record("2027-01-15")

        page = self.client.get(reverse("obligations", args=[self.seller.pk, 2027])).content.decode()
        payments = page[page.index("ZUS payments") :]
        assert (payments.count(money(D("1192.20"))), payments.count(money(D("92.32")))) == (2, 2)
        built = obligations.schedule(self.seller, 2027, set())
        assert (built.register.social_paid, built.funds_paid) == (D("1192.20"), D("92.32"))
        assert built.months[0].cumulative == -D("1192.20")

    def test_a_payment_marked_unpaid_gives_its_part_back(self) -> None:
        """December is to transfer 1782.87 again, and is stored as before once it is recorded again."""
        self._save("10")
        self._in_january()
        self._record("2027-01-15")
        stored = self._parts()

        self._unpaid(12)

        assert self._transfer(2026, 12).to_transfer == D("1782.87")
        assert contributions.overpaid(self.seller)[NOVEMBER].total == D("642.24")
        self._record("2027-01-15")
        assert self._parts() == stored

    def test_a_payment_made_before_the_days_were_entered_was_whole(self) -> None:
        """December paid on 20 December and recorded after the days are entered on the 21st: 2425.11 was
        transferred, and January's transfer is less instead."""
        self._save("10")
        self._in_january()
        self._record("2026-12-20")

        assert self._transfer(2026, 12).paid == D("2425.11")
        assert self._transfer(2027, 1).credited == D("642.24")

    def test_days_entered_later_change_no_payment_recorded(self) -> None:
        """December is recorded, whole, before November's days are entered, so January's is less."""
        self._in_january()
        self._record("2027-01-15")
        self._save("10")

        assert self._parts() == (D("1788.29"), D("138.47"), D("498.35"), D(0), D(0))
        assert self._transfer(2027, 1).credited == D("642.24")

    def test_a_payment_made_before_an_earlier_months_days_were_entered_was_whole(self) -> None:
        """December's payment used November's overpayment. October's days are entered on 20 January, after
        January was paid, on the 18th, with nothing left to take off: February's transfer is less by
        October's 621.54."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(2026, 10, 1),
            paid_on=datetime.date(2026, 11, 20),
            social=D("1788.29"),
            funds=D("138.47"),
        )
        self._save("10")
        self._in_january()
        self._record("2027-01-15")
        self.enterContext(today_is(datetime.date(2027, 1, 20)))
        self._save("10", 10)
        self._record("2027-01-18", 2027, 1)

        assert self._parts(2027, 1) == (D("1788.29"), D("138.47"), D("498.35"), D(0), D(0))
        assert self._transfer(2027, 2).credited == D("621.54")

    def test_a_month_without_health_bases_states_no_overpayment(self) -> None:
        """January's składki have no figure until 2027's health bases are entered, so there is nothing to
        take the 642.24 off yet."""
        self._save("10")
        self._in_january()
        self._record("2026-12-20")
        HealthContributionYear.objects.filter(year=2027).delete()

        page = self.client.get(reverse("month", args=[self.seller.pk, 2027, 1])).content.decode()

        assert "No contribution bases for 2027 yet." in page
        assert "overpaid for zasiłek" not in page

    def test_days_changed_after_a_payment_leave_it_as_it_was(self) -> None:
        """5 days leave 4710.00 of the base, 1490.25 of insurances and 115.40 of FP and FS, so 298.04 and
        23.07 come off December's payment. With 10 days, the other 298.05 and 23.08 of the 642.24, 321.13,
        come off January's. Taking the days off after it changes neither."""
        self._save("5")
        self._in_january()
        self._record("2027-01-15")
        december = (D("1490.25"), D("115.40"), D("498.35"), D("298.04"), D("23.07"))
        assert self._parts() == december

        assert f"You overpaid {money(D('321.13'))}." in self._save("10").content.decode()
        self.enterContext(today_is(datetime.date(2027, 2, 20)))
        self._record("2027-02-20", 2027, 1)
        january = (D("1490.24"), D("115.39"), D("498.35"), D("298.05"), D("23.08"))

        for days in ("10", "0"):
            with self.subTest(days=days):
                self._save(days)
                assert (self._parts(), self._parts(2027, 1)) == (december, january)

    def test_fewer_days_than_a_payment_used_leave_nothing(self) -> None:
        """9 days overpay 578.00, less than the 642.24 December's payment used."""
        self._save("10")
        self._in_january()
        self._record("2027-01-15")

        assert "You overpaid" not in self._save("9").content.decode()
        assert self._transfer(2027, 1).credited == D(0)

    def test_the_overpaid_month_recorded_again_leaves_the_later_payment(self) -> None:
        """November is marked unpaid and recorded again, at the 1192.20 it owes with its days, and then in
        full with the days entered after it. December's payment keeps the 642.24 either way, and none of
        it is left for January's."""
        self._save("10")
        self._in_january()
        self._record("2027-01-15")
        stored = self._parts()

        self._unpaid(11)
        assert self._parts() == stored
        self._record("2026-12-18", month=11)
        assert self._parts(month=11)[0] == D("1192.20")
        assert (self._parts(), self._transfer(2027, 1).credited) == (stored, D(0))

        self._save("0")
        self._unpaid(11)
        self._record("2026-12-18", month=11)
        self._save("10")
        assert self._parts(month=11)[0] == D("1788.29")
        assert (self._parts(), self._transfer(2027, 1).credited) == (stored, D(0))

    def test_health_raised_later_leaves_the_later_payment(self) -> None:
        """November's corrected DRA declares 332.23 more health once December's payment used the 642.24."""
        self._save("10")
        self._in_january()
        self._record("2027-01-15")
        stored = self._parts()

        ContributionDeclaration.objects.create(seller=self.seller, month=NOVEMBER, filed_on=PAID_ON, health=D("830.58"))

        assert self._parts() == stored
        assert self._transfer(2026, 12).to_transfer == D("1782.87")
        assert self._transfer(2027, 1).credited == D(0)

    def test_health_still_owed_comes_out_of_the_overpayment(self) -> None:
        """The corrected DRA declares 332.23 more health than was paid: 830.58. November is then overpaid by
        642.24 - 332.23 = 310.01, so December's transfer is 2425.11 - 310.01 = 2115.10. All 596.09 comes off
        its insurances, 1192.20, so that the two months deduct the 1192.20 + 1788.29 = 2980.49 they owe, and
        the 332.23 is counted as health, deducted by half: 498.35 + 332.23 = 830.58."""
        ContributionDeclaration.objects.create(seller=self.seller, month=NOVEMBER, filed_on=PAID_ON, health=D("830.58"))
        self._save("10")
        assert self._month().obligations[1].overpayment == D("310.01")

        self._in_january()
        assert self._transfer(2026, 12).to_transfer == D("2115.10")
        payment = self._record("2027-01-15")

        assert self._parts() == (D("1192.20"), D("92.32"), D("830.58"), D("596.09"), D("46.15"))
        assert (payment.credited_health, payment.total) == (D("332.23"), D("2115.10"))
        assert self.november.social + payment.social == D("2980.49")
        assert obligations.schedule(self.seller, 2027, set()).months[0].deductible == D("1607.49")
        assert not self._transfer(2026, 12).is_payable
        assert self._transfer(2027, 1).credited == D(0)

    def test_an_overpayment_larger_than_a_month_goes_on_to_the_next(self) -> None:
        """October and November, wholly on zasiłek, are overpaid by 1926.76 each: December's transfer is
        its 498.35 of health, and so is January's, December's recorded or not."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(2026, 10, 1),
            paid_on=datetime.date(2026, 11, 20),
            social=D("1788.29"),
            funds=D("138.47"),
        )
        self._save("31", 10)
        self._save("30")
        self._in_january()

        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                if recorded:
                    self._record("2027-01-15")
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

        assert self._transfer(2027, 1).paid == D("2425.11")
        assert self._transfer(2026, 12).to_transfer == D("1782.87")

    def test_a_month_paid_at_its_reduced_contributions_overpays_nothing(self) -> None:
        """Paid after its days were entered, at 1192.20 and 92.32. Chorobowe turned off since lowers its
        insurances to 1099.88, but not for the zasiłek."""
        self._save("10")
        self._unpaid(11)
        self._record("2026-12-21", month=11)
        assert self._parts(month=11)[:2] == (D("1192.20"), D("92.32"))

        Seller.objects.filter(pk=self.seller.pk).update(chorobowe=False)
        self.seller.refresh_from_db()

        assert self._month(12).credited == D(0)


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
