"""What a suspension entered, changed or taken off on the seller form does to what is recorded already.

The taxpayer of the earlier payments' tests: in business since January of the year before the year
under test, joining in July of the year under test, so January to June are handled elsewhere.
"""

from __future__ import annotations

import datetime
import decimal
import html
import re

from django.urls import reverse

from wad import joining, obligations, suspensions
from wad.models import (
    ContributionDeclaration,
    ContributionPayment,
    RegisterEntry,
    Seller,
    TaxReturn,
    ZusRegistration,
)
from wad.tests.taxpayer import YEAR, month
from wad.tests.test_earlier_payments import EarlierTestCase

D = decimal.Decimal


class StoreTestCase(EarlierTestCase):
    def _store(self, *periods: tuple[datetime.date, datetime.date | None]) -> list[str]:
        """Store the suspensions as the form does, and what it says, its pages checked to be there."""
        said = suspensions.store(self.seller, periods)
        for text in said:
            for url in re.findall(r'href="([^"]+)"', text):
                assert self.client.get(url).status_code == 200, url

        return [html.unescape(re.sub(r"<[^>]+>", "", text)) for text in said]

    def _declare_zero(self, number: int, filed_on: datetime.date | None) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=month(number), filed_on=filed_on, health=0)


class RecordedTests(StoreTestCase):
    def test_nothing_recorded_says_nothing(self) -> None:
        assert self._store((month(8), month(10))) == []
        assert self.seller.suspensions.count() == 1

    def test_the_same_suspensions_change_nothing(self) -> None:
        self._store((month(2), month(4)))
        self.seller.joining_zus_answer = True
        self.seller.save()

        assert self._store((month(2), month(4))) == []
        assert Seller.objects.get().joining_zus_answer is True

    def test_months_with_a_payment_or_a_dra_whose_days_changed_are_named(self) -> None:
        for number in (7, 8, 10):
            ContributionPayment.objects.create(seller=self.seller, covers=month(number), paid_on=month(12), health=D(1))
        ContributionDeclaration.objects.create(
            seller=self.seller, month=month(9), filed_on=month(10), health=D("400.00")
        )

        said = self._store((datetime.date(YEAR, 8, 10), month(10)))

        [text] = said
        assert text == (
            f"Check August {YEAR} and September {YEAR}. The suspended days changed after you recorded składki, a DRA "
            "or wakacje."
        )
        assert ContributionPayment.objects.count() == 3
        assert ContributionDeclaration.objects.get().health == D("400.00")

    def test_a_dra_recorded_at_nothing_loses_it_once_its_month_is_no_longer_suspended(self) -> None:
        self._store((month(8), month(10)))
        for number in (8, 9):
            self._declare_zero(number, month(number + 1))

        said = self._store((month(8), month(9)))

        [text] = said
        assert text == (
            f"Check September {YEAR}. You recorded a DRA with no składka zdrowotna for a suspended month, which it no "
            "longer is."
        )
        assert ContributionDeclaration.objects.get(month=month(8)).health == 0
        september = ContributionDeclaration.objects.get(month=month(9))
        assert (september.health, september.filed_on) == (None, month(10))

    def test_a_filed_pit_28_is_named_where_the_revenue_while_suspended_changed(self) -> None:
        for year in (YEAR - 1, YEAR):
            TaxReturn.objects.create(
                seller=self.seller, year=year, state=TaxReturn.State.FILED, filed_on=datetime.date(year + 1, 4, 1)
            )
        self._enter(month(3))

        said = self._store((month(2), month(4)))

        assert f"Check your PIT-28 for {YEAR}. Your przychód while suspended changed." in said
        assert TaxReturn.objects.count() == 2

    def _enter(self, day: datetime.date) -> None:
        RegisterEntry.objects.create(
            seller=self.seller,
            revenue_date=day,
            entered_on=day,
            document="1",
            amount=D("1000.00"),
            rate=D(12),
        )

    def test_forms_recorded_for_a_change_that_moved_are_named_and_kept(self) -> None:
        """Preferencyjne składki end while the business is suspended, so it registers itself on resuming."""
        self.seller.business_started_on = datetime.date(YEAR - 2, 9, 1)
        self.seller.preferential_contributions = True
        self.seller.save()
        self._store((month(8), month(10)))
        [change] = [each for each in obligations.contributions.changes(self.seller) if each.on == month(10)]
        ZusRegistration.objects.create(
            seller=self.seller,
            effective_on=change.on,
            leaves=change.leaves.value,
            joins=change.joins.value,
            leaves_code=change.leaves_code,
            joins_code=change.joins_code,
            filed_on=month(10),
        )

        said = self._store((month(8), month(11)))

        assert said == [f"Check ZUS registration for {YEAR}. The change you filed forms for is no longer the same."]
        assert ZusRegistration.objects.count() == 1


class JoiningTests(StoreTestCase):
    """The months handled elsewhere, which Joining mid-year asks about."""

    def _zus(self) -> joining.Step | None:
        self.seller.refresh_from_db()

        return next((each for each in joining.progress(self.seller).steps if each.name == "Paid to ZUS"), None)

    def _answered(self, *periods: tuple[datetime.date, datetime.date | None]) -> None:
        self._store(*periods)
        self.seller.joining_zus_answer = False
        for number in range(1, 7):
            self._declare(number)
        self.seller.save()

    def test_paid_to_zus_is_asked_again_where_a_month_it_asks_about_changed(self) -> None:
        self._answered((month(2), month(4)))
        step = self._zus()
        assert step is not None
        assert step.done

        said = self._store()

        assert said[-1] == "Your earlier months changed. Check Paid to ZUS in Joining mid-year."
        assert Seller.objects.get().joining_zus_answer is None

    def test_it_stays_answered_where_only_a_later_month_changed(self) -> None:
        self._answered()

        assert self._store((month(8), month(10))) == []
        assert Seller.objects.get().joining_zus_answer is False

    def test_an_answer_set_aside_for_other_dates_is_asked_again_too(self) -> None:
        answers = {**joining.ANSWERS, "joining_zus_answer": True, "joining_first_month_confirmed": True}
        self.seller.joining_set_aside = [
            {"business_started_on": f"{YEAR - 1}-01-01", "first_month": f"{YEAR}-05-01", "answers": answers}
        ]
        self.seller.save()

        self._store((month(8), month(10)))

        [aside] = Seller.objects.get().joining_set_aside
        assert aside["answers"] == {**answers, "joining_zus_answer": None}

    def test_a_zero_recorded_for_a_dra_with_no_day_goes(self) -> None:
        self._store((month(2), month(4)))
        self._declare_zero(3, None)

        self._store((month(2), month(3)))

        assert not ContributionDeclaration.objects.exists()

    def test_december_of_the_year_before_no_longer_suspended_is_asked_about(self) -> None:
        self._store((datetime.date(YEAR - 1, 12, 1), month(1)))
        self.seller.joining_year_before_saved = True
        self.seller.save()

        assert self._store() == [f"Your earlier months changed. Check Paid for {YEAR - 1} in Joining mid-year."]

    def test_a_payment_for_december_of_the_year_before_leads_to_a_page_that_is_there(self) -> None:
        december = datetime.date(YEAR - 1, 12, 1)
        ContributionPayment.objects.create(seller=self.seller, covers=december, paid_on=month(1), health=D(1))

        [said] = self._store((december, month(1)))

        assert said.startswith(f"Check December {YEAR - 1}.")


class FormTests(StoreTestCase):
    def test_what_to_check_is_said_once_saved(self) -> None:
        ContributionPayment.objects.create(seller=self.seller, covers=month(8), paid_on=month(9), health=D(1))
        page = reverse("seller_edit", args=[self.seller.pk])

        response = self.client.post(
            page,
            {
                "name": "S",
                "address": "ul. X 1",
                "country": "PL",
                "nip": self.seller.nip,
                "invoicing_enabled": "1",
                "taxes_enabled": "1",
                "business_started_on": f"{YEAR - 1}-01-01",
                "first_month_month": "7",
                "first_month_year": str(YEAR),
                "suspended_on": [f"{YEAR}-08-01"],
                "resumed_on": [f"{YEAR}-10-01"],
            },
            follow=True,
        )

        month_page = reverse("month", args=[self.seller.pk, YEAR, 8])
        self.assertContains(response, f'Check <a href="{month_page}" class="link">August {YEAR}</a>.')
