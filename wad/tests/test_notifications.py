"""The bell's list (wad/notifications.py): what an account has to do next, worked out from its records.

Every test names its day, and the dates are the real ones: November 2026's transfers and DRA fall
due on 21 December 2026, the 20th being a Sunday, so its line is listed from 16 December.
"""

from __future__ import annotations

import datetime
import decimal
import importlib
import re
from typing import TYPE_CHECKING
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from wad import dashboard, ewidencja, notifications, obligations, tax_payments
from wad.models import (
    NOTIFICATION_KEY_LENGTH,
    POLAND,
    RYCZALT_RATE,
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Filing,
    HealthContributionYear,
    Holiday,
    Invoice,
    NotificationState,
    Seller,
    SocialContributionYear,
    TaxPayment,
    TaxReturn,
    ZusRegistration,
)
from wad.tests.clock import today_is
from wad.tests.factories import enter_revenue, make_contract, store_invoice

if TYPE_CHECKING:
    from wad.tests.http import Publisher

D = decimal.Decimal

OCTOBER = datetime.date(2026, 10, 1)
NOVEMBER = datetime.date(2026, 11, 1)
DECEMBER = datetime.date(2026, 12, 1)

# Another seller's NIP, a seller's being unique to the account.
OTHER_NIP = "7010012345"

# November 2026's due date, the 20th being a Sunday, and the first day its line is listed.
NOVEMBER_DUE = datetime.date(2026, 12, 21)
NOVEMBER_LISTED = datetime.date(2026, 12, 16)


class NotificationsTestCase(TestCase):
    """A Polish taxpayer on ryczałt, in business from November 2026, billing a Swiss client."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner")
        self.seller = self._seller("Sarniecki Software", started=NOVEMBER)
        self.buyer = Buyer.objects.create(
            user=self.user, name="Example AG", address="Bahnhofstrasse 1, 8001 Zurich", country="CH"
        )
        self.contract = make_contract(
            self.user,
            name="FENNWERK",
            seller=self.seller,
            buyer=self.buyer,
            max_working_days=216,
            start_date=datetime.date(2025, 1, 1),
            end_date=datetime.date(2028, 12, 31),
            rate=D("1000.00"),
            currency="CHF",
            ryczalt_rate=RYCZALT_RATE,
        )

    def _seller(
        self, name: str, *, started: datetime.date | None, user: User | None = None, **fields: object
    ) -> Seller:
        """A Polish seller keeping its taxes here, unless `fields` say otherwise."""
        details = {
            "address": "ul. Przykladowa 1, 00-001 Warszawa",
            "country": POLAND,
            "nip": "5206611611",
            "taxes_enabled": True,
        }

        return Seller.objects.create(
            user=user or self.user, name=name, business_started_on=started, **(details | fields)
        )

    def _current(self, today: datetime.date) -> list[notifications.Notification]:
        return notifications.current(self.user, today)

    def _keys(self, today: datetime.date) -> list[str]:
        return [each.key for each in self._current(today)]

    def _line(self, today: datetime.date, key: str) -> notifications.Notification:
        (found,) = [each for each in self._current(today) if each.key == key]

        return found

    def _month_key(self, month: datetime.date, stage: str, seller: Seller | None = None) -> str:
        return f"month:{(seller or self.seller).pk}:{month:%Y-%m}:{stage}"

    def _issued(self, month: datetime.date, *, contract: Contract | None = None, **fields: object) -> Invoice:
        """The month's invoice, drawn up the day after it and issued, its PLN revenue established
        at 4.0000 from the rate of each of the five days before its last."""
        contract = contract or self.contract
        following = (month + datetime.timedelta(days=32)).replace(day=1)
        for back in range(1, 6):
            self.publisher.add_rate("CHF", following - datetime.timedelta(days=back), "4.0000")

        with today_is(following):
            record = store_invoice(contract, month=month, lines=[("Software development", D(20), D("1000.00"))])
        Invoice.objects.filter(pk=record.pk).update(**({"state": Invoice.State.ISSUED} | fields))
        record.refresh_from_db()

        return record

    def _declared(self, month: datetime.date, seller: Seller | None = None) -> None:
        ContributionDeclaration.objects.create(seller=seller or self.seller, month=month, filed_on=month)

    def _due(self, month: datetime.date, seller: Seller | None) -> obligations.Month:
        due = tax_payments.month_of(seller or self.seller, month.year, month.month)
        assert due is not None

        return due

    def _contributed(self, month: datetime.date, seller: Seller | None = None) -> None:
        """The month's składki paid at the figure it states, or at 2.00 where it states none."""
        due = self._due(month, seller)
        parts = {"social": D(1), "health": D(1)}
        if due.social is not None and due.health is not None:
            parts = {"social": due.social.insurances, "funds": due.social.funds, "health": due.health}
        ContributionPayment.objects.create(seller=seller or self.seller, covers=month, paid_on=month, **parts)

    def _taxed(self, month: datetime.date, seller: Seller | None = None) -> None:
        """The month's ryczałt paid at the figure it states, or at 1.00 where it states none."""
        tax = self._due(month, seller).tax
        TaxPayment.objects.create(
            seller=seller or self.seller, covers=month, paid_on=month, amount=D(1) if tax is None else tax
        )

    def _settle(self, month: datetime.date, seller: Seller | None = None) -> None:
        """Record the month's DRA and both transfers."""
        self._declared(month, seller)
        self._contributed(month, seller)
        self._taxed(month, seller)

    def _settle_year(self, year: int, seller: Seller | None = None) -> None:
        """Record every month of a year, and its PIT-28 as filed."""
        for number in range(1, 13):
            self._settle(datetime.date(year, number, 1), seller)
        TaxReturn.objects.create(
            seller=seller or self.seller,
            year=year,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(year + 1, 3, 1),
        )


class MonthTests(NotificationsTestCase):
    def test_a_month_is_listed_from_five_days_before_its_date(self) -> None:
        """Not the day before, and the line leads to the month's page."""
        key = self._month_key(NOVEMBER, "soon")

        assert key not in self._keys(NOVEMBER_LISTED - datetime.timedelta(days=1))

        line = self._line(NOVEMBER_LISTED, key)
        assert line.title == "Ryczałt, składki and DRA for November 2026"
        assert line.due == NOVEMBER_DUE
        assert line.late_days == 0
        assert line.url == reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": 11})
        assert line.seller == ""

    def test_a_month_goes_once_its_dra_and_both_transfers_are_recorded(self) -> None:
        """Each recorded on its own, and the line stays until the last of the three is."""
        self._issued(NOVEMBER)
        key = self._month_key(NOVEMBER, "soon")

        self._declared(NOVEMBER)
        assert key in self._keys(NOVEMBER_LISTED)
        self._contributed(NOVEMBER)
        assert key in self._keys(NOVEMBER_LISTED)
        self._taxed(NOVEMBER)
        assert key not in self._keys(NOVEMBER_LISTED)

    def test_a_month_past_its_date_is_late_until_done(self) -> None:
        late = self._month_key(NOVEMBER, "late")

        line = self._line(NOVEMBER_DUE + datetime.timedelta(days=3), late)

        assert line.late_days == 3
        assert self._month_key(NOVEMBER, "soon") not in self._keys(NOVEMBER_DUE + datetime.timedelta(days=3))

        self._settle(NOVEMBER)
        assert late not in self._keys(NOVEMBER_DUE + datetime.timedelta(days=3))

    def test_only_the_earliest_month_not_done_is_late(self) -> None:
        """October and November both past their dates: October alone, then November once October is done."""
        self.seller.business_started_on = OCTOBER
        self.seller.save()
        today = datetime.date(2026, 12, 22)

        assert [key for key in self._keys(today) if key.startswith("month:")] == [self._month_key(OCTOBER, "late")]

        self._settle(OCTOBER)

        assert [key for key in self._keys(today) if key.startswith("month:")] == [self._month_key(NOVEMBER, "late")]

    def test_a_month_in_its_window_is_listed_whatever_earlier_month_is_open(self) -> None:
        self.seller.business_started_on = OCTOBER
        self.seller.save()

        keys = self._keys(NOVEMBER_LISTED)

        assert self._month_key(OCTOBER, "late") in keys
        assert self._month_key(NOVEMBER, "soon") in keys

    def test_last_years_december_is_late_while_this_years_january_is_in_its_window(self) -> None:
        """December's date was 20 January 2027; January's is 22 February, the 20th a Saturday."""
        self.seller.business_started_on = DECEMBER
        self.seller.save()
        january = datetime.date(2027, 1, 1)

        assert [key for key in self._keys(datetime.date(2027, 2, 16)) if key.startswith("month:")] == [
            self._month_key(DECEMBER, "late")
        ]

        keys = self._keys(datetime.date(2027, 2, 17))
        assert [key for key in keys if key.startswith("month:")] == [
            self._month_key(DECEMBER, "late"),
            self._month_key(january, "soon"),
        ]
        assert self._line(datetime.date(2027, 2, 17), self._month_key(january, "soon")).due == datetime.date(
            2027, 2, 22
        )

    def test_a_mid_month_starts_first_month_goes_once_its_skladki_are_paid(self) -> None:
        """The składki of a month the business started part way through are owed as any other's."""
        self.seller.business_started_on = datetime.date(2026, 11, 16)
        self.seller.save()
        key = self._month_key(NOVEMBER, "soon")

        assert key in self._keys(NOVEMBER_LISTED)

        self._declared(NOVEMBER)
        assert key in self._keys(NOVEMBER_LISTED)

        self._contributed(NOVEMBER)
        assert key not in self._keys(NOVEMBER_LISTED)

    def test_a_year_without_bases_goes_once_the_dra_is_recorded_and_comes_back_with_its_figure(self) -> None:
        """Once the bases are entered the składki have a figure, and unpaid they hold the month again."""
        published = HealthContributionYear.objects.get(year=2026)
        HealthContributionYear.objects.filter(year=2026).delete()
        key = self._month_key(NOVEMBER, "soon")

        self._declared(NOVEMBER)
        assert key not in self._keys(NOVEMBER_LISTED)

        published.save()
        assert key in self._keys(NOVEMBER_LISTED)

        self._contributed(NOVEMBER)
        assert key not in self._keys(NOVEMBER_LISTED)

    def test_a_mixed_rate_year_holds_the_month_until_its_ryczalt_is_recorded(self) -> None:
        """Two rates in the year, so no month states its ryczałt, which is owed all the same and
        recorded at the amount worked out: the DRA, the składki and the ryczałt hold it."""
        self.seller.business_started_on = OCTOBER
        self.seller.save()
        self._issued(OCTOBER)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(NOVEMBER)
        key = self._month_key(OCTOBER, "late")

        self._declared(OCTOBER)
        assert key in self._keys(NOVEMBER_LISTED)

        self._contributed(OCTOBER)
        assert key in self._keys(NOVEMBER_LISTED)

        self._taxed(OCTOBER)
        assert key not in self._keys(NOVEMBER_LISTED)

    def test_a_due_date_moved_by_a_holiday_kept_in_the_database(self) -> None:
        """A holiday on 21 December moves November's date to the 22nd, and its line a day later."""
        Holiday.objects.create(
            country_code=POLAND, year=2026, date=NOVEMBER_DUE, name="Example holiday", fetched_at=timezone.now()
        )
        key = self._month_key(NOVEMBER, "soon")

        assert key not in self._keys(NOVEMBER_LISTED)
        assert self._line(NOVEMBER_LISTED + datetime.timedelta(days=1), key).due == datetime.date(2026, 12, 22)


class ClosedYearTests(NotificationsTestCase):
    """A past year whose PIT-28 is filed is done once its DRAs and składki are recorded: the return
    settles the year's ryczałt."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.business_started_on = datetime.date(2025, 1, 1)
        self.seller.save()

    def _file_2025(self) -> None:
        """Every month of 2025 with its DRA and składki, none with a ryczałt payment, and the return filed."""
        for number in range(1, 13):
            month = datetime.date(2025, number, 1)
            self._declared(month)
            self._contributed(month)
        TaxReturn.objects.create(
            seller=self.seller, year=2025, state=TaxReturn.State.FILED, filed_on=datetime.date(2026, 3, 1)
        )

    def test_a_zero_ryczalt_month_no_longer_keeps_a_filed_year_open(self) -> None:
        self._file_2025()

        assert sorted(dashboard.taxed_sellers(self.user, datetime.date(2026, 6, 1))[0].open_years) == [2026]
        assert not [key for key in self._keys(datetime.date(2026, 6, 1)) if ":2025-" in key]

    def test_a_done_year_that_changed_since_is_open_again(self) -> None:
        """Two years on, when a done year is no longer read: revenue added since asks for a correction."""
        self._file_2025()
        TaxReturn.objects.update(xml=b"<Deklaracja/>", revenue=0, ryczalt=0, balance=0)
        today = datetime.date(2027, 6, 1)

        assert 2025 not in dashboard.taxed_sellers(self.user, today)[0].open_years

        self._issued(datetime.date(2025, 3, 1))

        assert 2025 in dashboard.taxed_sellers(self.user, today)[0].open_years

    def test_a_done_years_file_is_compared_by_its_totals(self) -> None:
        """Its bytes are not read, as that would be done for every closed year on every visit."""
        self.seller.vat_registered_from = datetime.date(2025, 1, 1)
        self.seller.save()
        filed = Filing.objects.create(
            seller=self.seller,
            year=2026,
            xml=b"<JPK/>",
            xml_sha256="0" * 64,
            produced_at=timezone.now(),
            revenue=0,
            entry_count=0,
            state=Filing.State.FILED,
            filed_on=datetime.date(2027, 3, 1),
        )
        assert not obligations.needs_correction(self.seller, 2026)

        self._issued(datetime.date(2026, 3, 1))
        assert obligations.needs_correction(self.seller, 2026)

        register = ewidencja.register(self.seller, 2026)
        Filing.objects.filter(pk=filed.pk).update(revenue=register.revenue, entry_count=len(register.entries))
        assert not obligations.needs_correction(self.seller, 2026)

    def test_unpaid_advances_in_a_filed_year_are_no_longer_offered(self) -> None:
        """March owed ryczałt and none was recorded, which the filed return settled: the month is
        no longer offered, and what the return leaves to pay is, late, until it is recorded as
        paid, which closes the year."""
        for year in (2025, 2026, 2027):
            self.publisher.add_country_year(POLAND, year)
        self._issued(datetime.date(2025, 3, 1))
        self._file_2025()
        today = datetime.date(2026, 6, 1)

        taxes = dashboard.taxes_due(self.user, today)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2025, 2026]
        assert taxes is not None
        assert [(due.month.year, due.month.month) for due in taxes.months] == [(2026, 1)]
        assert not [key for key in self._keys(today) if ":2025-" in key]
        assert f"{notifications.Kind.RETURN_PAYMENT}:{self.seller.pk}:2025:late" in self._keys(today)

        TaxPayment.objects.create(seller=self.seller, settles_year=2025, paid_on=datetime.date(2026, 4, 30), amount=1)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2026]
        assert not [key for key in self._keys(today) if key.startswith(notifications.Kind.RETURN_PAYMENT)]

    def test_a_dra_missing_keeps_it_open_and_is_what_is_late(self) -> None:
        """March's DRA is what is left, not its ryczałt, which the filed return settled."""
        for year in (2025, 2026, 2027):
            self.publisher.add_country_year(POLAND, year)
        march = datetime.date(2025, 3, 1)
        self._issued(march)
        self._file_2025()
        ContributionDeclaration.objects.filter(seller=self.seller, month=march).delete()
        today = datetime.date(2026, 6, 1)

        taxes = dashboard.taxes_due(self.user, today)

        assert sorted(dashboard.taxed_sellers(self.user, today)[0].open_years) == [2025, 2026]
        assert taxes is not None
        assert [(due.month.year, due.month.month, due.only_dra) for due in taxes.months] == [(2025, 3, True)]
        assert [key for key in self._keys(today) if key.startswith("month:")] == [self._month_key(march, "late")]

        self.client.force_login(self.user)
        with today_is(today):
            body = " ".join(self.client.get(reverse("index")).content.decode().split())
        assert "&middot; DRA to file" in body
        assert '<div class="label">Ryczałt</div> <div class="text-sm mt-1 text-subtle">settled in PIT-28</div>' in body


class YearDateTests(NotificationsTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.seller.business_started_on = datetime.date(2025, 1, 1)
        self.seller.save()

    def _year_keys(self, today: datetime.date) -> list[str]:
        return [key for key in self._keys(today) if not key.startswith("month:")]

    def test_the_pit_28_is_listed_from_five_days_before_30_april_until_filed(self) -> None:
        key = f"return:{self.seller.pk}:2025:soon"

        assert key not in self._keys(datetime.date(2026, 4, 24))

        line = self._line(datetime.date(2026, 4, 25), key)
        assert line.title == "PIT-28 for 2025"
        assert line.due == datetime.date(2026, 4, 30)
        assert line.url == reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2025})

        assert self._line(datetime.date(2026, 5, 4), f"return:{self.seller.pk}:2025:late").late_days == 4

        TaxReturn.objects.create(
            seller=self.seller, year=2025, state=TaxReturn.State.FILED, filed_on=datetime.date(2026, 5, 4)
        )
        assert not [key for key in self._year_keys(datetime.date(2026, 5, 4)) if key.startswith("return:")]

    def test_no_jpk_ewp_before_the_2027_year(self) -> None:
        """2025's and 2026's returns are listed, and neither year's file."""
        keys = self._keys(datetime.date(2027, 4, 28))

        assert f"return:{self.seller.pk}:2026:soon" in keys
        assert not [key for key in keys if key.startswith("filing:")]

    def test_the_2027_jpk_ewp_is_listed_until_filed(self) -> None:
        """Due on 2 May 2028: 30 April is a Sunday, and 1 May a holiday."""
        self._settle_year(2025)
        self._settle_year(2026)
        enter_revenue(self.seller, datetime.date(2027, 3, 31))
        for day, name in ((datetime.date(2028, 5, 1), "Labour Day"), (datetime.date(2028, 5, 3), "Constitution Day")):
            Holiday.objects.create(country_code=POLAND, year=2028, date=day, name=name, fetched_at=timezone.now())
        today = datetime.date(2028, 4, 27)
        key = f"filing:{self.seller.pk}:2027:soon"

        assert key not in self._keys(datetime.date(2028, 4, 26))

        line = self._line(today, key)
        assert (line.title, line.due) == ("JPK_EWP for 2027", datetime.date(2028, 5, 2))

        Filing.objects.create(
            seller=self.seller,
            year=2027,
            xml=b"<JPK_EWP/>",
            xml_sha256="0" * 64,
            produced_at=timezone.now(),
            revenue=D(0),
            entry_count=0,
            state=Filing.State.FILED,
            filed_on=today,
        )
        assert key not in self._keys(today)
        assert f"return:{self.seller.pk}:2027:soon" in self._keys(today)

    def _crossed_the_threshold(self) -> None:
        """2025's June bills 80 000 PLN, which takes the year from the lowest band to the middle
        one, so the settlement is a payment."""
        self._issued(datetime.date(2025, 6, 1))

    def test_last_years_settlement_is_listed_from_five_days_before_20_may_until_paid(self) -> None:
        self._crossed_the_threshold()
        key = f"settlement:{self.seller.pk}:2025:soon"

        assert key not in self._keys(datetime.date(2026, 5, 14))

        line = self._line(datetime.date(2026, 5, 15), key)
        assert (line.title, line.due) == ("Rozliczenie składki zdrowotnej for 2025", datetime.date(2026, 5, 20))

        ContributionPayment.objects.create(
            seller=self.seller, settles_year=2025, paid_on=datetime.date(2026, 5, 15), health=D(10000)
        )
        assert key not in self._keys(datetime.date(2026, 5, 15))

    def test_the_settlement_stays_late_to_the_end_of_the_year_and_goes_on_1_january(self) -> None:
        self._crossed_the_threshold()
        key = f"settlement:{self.seller.pk}:2025:late"

        assert key in self._keys(datetime.date(2026, 12, 31))
        assert not [key for key in self._keys(datetime.date(2027, 1, 1)) if key.startswith("settlement:")]

    def test_a_settlement_that_is_not_a_payment_is_not_listed(self) -> None:
        """No revenue in 2025: every month at the lowest band, nothing to settle."""
        assert not [key for key in self._keys(datetime.date(2026, 5, 15)) if key.startswith("settlement:")]

    def test_the_re_registration_is_listed_from_the_change_until_recorded_as_filed(self) -> None:
        """Ulga na start from January 2026: full contributions from 1 July, ZWUA and ZUA due 8 July.
        Listed late from 9 July, under a key of its own, and gone once recorded as filed."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        key = f"registration:{self.seller.pk}:2026-07-01-ulga-full-054000-051000:soon"
        late = f"registration:{self.seller.pk}:2026-07-01-ulga-full-054000-051000:late"

        assert key not in self._keys(datetime.date(2026, 6, 30))

        line = self._line(datetime.date(2026, 7, 1), key)
        assert (line.title, line.due, line.late_days) == ("ZUS ZWUA and ZUS ZUA", datetime.date(2026, 7, 8), 0)
        assert line.url == reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026})
        assert key in self._keys(datetime.date(2026, 7, 8))

        line = self._line(datetime.date(2026, 9, 30), late)
        assert (line.due, line.late_days) == (datetime.date(2026, 7, 8), 84)

        ZusRegistration.objects.create(
            seller=self.seller,
            effective_on=datetime.date(2026, 7, 1),
            leaves="ulga",
            joins="full",
            leaves_code="05 40 00",
            joins_code="05 10 00",
            filed_on=datetime.date(2026, 9, 30),
        )
        assert not [key for key in self._keys(datetime.date(2026, 9, 30)) if key.startswith("registration:")]

    def test_the_migration_names_the_codes_of_the_forms_recorded_and_the_lines_seen(self) -> None:
        """Those stored before the codes were kept, when each regime had one, so that the forms
        still count as filed and a line seen or emailed is not new."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        today = datetime.date(2026, 7, 2)
        seen = f"registration:{self.seller.pk}:2026-07-01-ulga-full:soon"
        state = NotificationState.objects.create(user=self.user, key=seen)
        filed = ZusRegistration.objects.create(
            seller=self.seller, effective_on=datetime.date(2026, 7, 1), leaves="ulga", joins="full", filed_on=today
        )

        importlib.import_module("wad.migrations.0008_seller_insured_elsewhere").name_the_codes(apps, None)

        filed.refresh_from_db()
        assert (filed.leaves_code, filed.joins_code) == ("05 40 00", "05 10 00")
        assert not [key for key in self._keys(today) if key.startswith("registration:")]
        filed.delete()
        state.refresh_from_db()
        assert state.key in self._keys(today)

    def test_the_longest_change_s_key_can_be_stored(self) -> None:
        """Off preferencyjne składki to a job and back are the longest names of regimes."""
        self.seller.business_started_on = datetime.date(2025, 12, 1)
        self.seller.preferential_contributions = True
        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = datetime.date(2026, 6, 15)
        self.seller.save()

        (key,) = [key for key in self._keys(datetime.date(2026, 7, 2)) if key.startswith("registration:")]

        assert "-preferential-health-057000-057000:" in key
        assert len(key) <= NOTIFICATION_KEY_LENGTH

    def test_a_change_to_another_regime_on_the_same_day_is_a_new_line(self) -> None:
        """Preferencyjne składki elected after the line was seen: the change on 1 July now takes a
        ZUS ZUA under 05 70 00, so its line is not the one already seen or emailed."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        assert f"registration:{self.seller.pk}:2026-07-01-ulga-full-054000-051000:soon" in self._keys(
            datetime.date(2026, 7, 2)
        )

        self.seller.preferential_contributions = True
        self.seller.save()

        registrations = [key for key in self._keys(datetime.date(2026, 7, 2)) if key.startswith("registration:")]
        assert registrations == [f"registration:{self.seller.pk}:2026-07-01-ulga-preferential-054000-057000:soon"]


class InvoiceTests(NotificationsTestCase):
    """The invoice lines. The seller keeps no taxes here, so the list holds nothing else."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.taxes_enabled = False
        self.seller.save()

    def _overdue(self, number: int, due: datetime.date, **fields: object) -> Invoice:
        """An October invoice of a contract of its own, unpaid and due on `due`."""
        contract = make_contract(
            self.user,
            name=f"Contract {number}",
            seller=self.seller,
            buyer=self.buyer,
            max_working_days=216,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 10, 31),
            rate=D("1000.00"),
            currency="CHF",
        )

        return self._issued(OCTOBER, contract=contract, **({"due_date": due, "number": f"202610-{number}"} | fields))

    def test_an_invoice_is_overdue_from_the_day_after_its_due_date_until_paid(self) -> None:
        record = self._overdue(1, datetime.date(2026, 12, 1))
        key = f"invoice:{record.pk}:late"

        assert key not in self._keys(datetime.date(2026, 12, 1))

        line = self._line(datetime.date(2026, 12, 2), key)
        assert line.title == "Invoice 202610-1 overdue"
        assert (line.due, line.late_days, line.about, line.seller) == (datetime.date(2026, 12, 1), 1, "Example AG", "")
        assert line.url == reverse("invoice_detail", kwargs={"pk": record.pk})

        Invoice.objects.filter(pk=record.pk).update(paid_on=datetime.date(2026, 12, 2))
        assert key not in self._keys(datetime.date(2026, 12, 2))

    def test_no_line_for_an_invoice_with_no_due_date_or_from_a_seller_abroad(self) -> None:
        self._overdue(1, datetime.date(2026, 11, 1), due_date=None)
        self._overdue(2, datetime.date(2026, 11, 1), seller_country="DE")

        assert not [key for key in self._keys(datetime.date(2026, 12, 2)) if key.startswith("invoice")]

    def test_no_line_for_an_invoice_corrected_to_nothing_or_for_the_correction(self) -> None:
        """The correction's own lines are what is owed now: nothing."""
        record = self._overdue(1, datetime.date(2026, 11, 1))
        correction = Invoice.objects.get(pk=record.pk)
        correction.pk = None  # ty: ignore[invalid-assignment]
        correction.id = None  # ty: ignore[invalid-assignment]
        correction.number = "202610-1-KOR"
        correction.corrects = record
        correction.save()

        assert not [key for key in self._keys(datetime.date(2026, 12, 2)) if key.startswith("invoice")]

    def test_more_than_three_overdue_are_one_line_below_a_coming_tax_date(self) -> None:
        """Four overdue: one line, named for the one due last, whichever was issued last, leading
        to the dashboard's list."""
        self.seller.taxes_enabled = True
        self.seller.save()
        records = [self._overdue(number, datetime.date(2026, 12, number)) for number in range(1, 5)]
        Invoice.objects.filter(pk=records[2].pk).update(issue_date=datetime.date(2026, 11, 20))
        today = NOVEMBER_LISTED

        lines = [line for line in self._current(today) if not line.key.startswith("unissued:")]

        assert [line.key for line in lines] == [
            self._month_key(NOVEMBER, "soon"),
            f"invoices:{records[3].pk}:late",
        ]
        assert lines[1].title == "4 invoices overdue"
        assert lines[1].url == f"{reverse('index')}#waiting-for-payment"
        assert (lines[1].due, lines[1].late_days) == (None, 0)

    def test_an_invoice_newly_overdue_makes_the_line_for_several_new(self) -> None:
        """Four overdue and seen; a fifth, issued before them but due after them, turns overdue, and
        the line is new again."""
        for number in range(1, 5):
            self._overdue(number, datetime.date(2026, 12, number))
        fifth = self._overdue(5, datetime.date(2026, 12, 10))
        Invoice.objects.filter(pk=fifth.pk).update(issue_date=datetime.date(2026, 10, 31))
        seen_on = datetime.date(2026, 12, 8)
        notifications.mark_seen(self.user, notifications.keys_of(self._current(seen_on)), timezone.now())

        later = self._current(datetime.date(2026, 12, 11))

        assert not notifications.unread(self.user, self._current(seen_on))
        assert notifications.unread(self.user, later) == {f"invoices:{fifth.pk}:late"}

    def test_the_invoices_of_the_line_for_several_are_not_new_once_it_splits(self) -> None:
        """Four overdue, seen as one line; one paid, the other three are a line each, none new."""
        records = [self._overdue(number, datetime.date(2026, 12, number)) for number in range(1, 5)]
        today = datetime.date(2026, 12, 8)
        notifications.mark_seen(self.user, notifications.keys_of(self._current(today)), timezone.now())

        Invoice.objects.filter(pk=records[0].pk).update(paid_on=today)
        lines = self._current(today)

        assert [line.key for line in lines if line.kind == notifications.Kind.INVOICE] == [
            f"invoice:{record.pk}:late" for record in records[1:]
        ]
        assert not notifications.unread(self.user, lines)

    def test_three_overdue_are_a_line_each_the_longest_late_first(self) -> None:
        records = [self._overdue(number, datetime.date(2026, 12, 4 - number)) for number in range(1, 4)]

        keys = [key for key in self._keys(datetime.date(2026, 12, 10)) if key.startswith("invoice")]

        assert keys == [f"invoice:{each.pk}:late" for each in reversed(records)]

    def test_the_month_not_issued_is_listed_from_the_day_after_it_until_issued(self) -> None:
        """November worked and not invoiced: from 1 December, leading to the calendar, then to the draft."""
        key = f"unissued:{self.contract.pk}:2026-11"

        assert key not in self._keys(datetime.date(2026, 11, 30))

        line = self._line(DECEMBER, key)
        assert (line.title, line.about) == ("Invoice for November 2026 not issued", "FENNWERK")
        assert line.url == f"{reverse('calendar', kwargs={'pk': self.contract.pk})}?year=2026&month=11"

        record = self._issued(NOVEMBER, state=Invoice.State.DRAFT)
        assert self._line(DECEMBER, key).url == reverse("invoice_detail", kwargs={"pk": record.pk})

        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ACCEPTED)
        assert key not in self._keys(DECEMBER)

    def test_a_month_before_the_first_month_is_not_listed(self) -> None:
        """Joined in December, keeping taxes here: November was invoiced elsewhere."""
        key = f"unissued:{self.contract.pk}:2026-11"
        self.seller.taxes_enabled = True
        self.seller.business_started_on = datetime.date(2025, 6, 2)
        self.seller.save()
        assert key in self._keys(DECEMBER)

        self.seller.first_month = DECEMBER
        self.seller.save()

        assert key not in self._keys(DECEMBER)

    def test_an_ended_contracts_last_month_is_listed_until_issued(self) -> None:
        """Its card stays about that month, so the line does too, months after it."""
        Contract.objects.filter(pk=self.contract.pk).update(end_date=datetime.date(2026, 10, 31))
        key = f"unissued:{self.contract.pk}:2026-10"

        assert key in self._keys(datetime.date(2027, 2, 1))

        self._issued(OCTOBER)
        assert key not in self._keys(datetime.date(2027, 2, 1))

    def test_an_invoice_rejected_by_ksef_is_listed_until_sent_again(self) -> None:
        record = self._issued(OCTOBER, state=Invoice.State.REJECTED)
        key = f"rejected:{record.pk}"

        line = self._line(NOVEMBER_LISTED, key)
        assert (line.title, line.about, line.due) == (f"Invoice {record.number} rejected by KSeF", "Example AG", None)
        assert line.url == reverse("invoice_detail", kwargs={"pk": record.pk})

        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.SENDING)
        assert key not in self._keys(NOVEMBER_LISTED)


class SellerTests(NotificationsTestCase):
    def test_the_seller_is_named_on_tax_lines_where_several_keep_taxes(self) -> None:
        other = self._seller("Lipowa Software", started=NOVEMBER, nip=OTHER_NIP, invoicing_enabled=False)

        lines = {line.key: line for line in self._current(NOVEMBER_LISTED)}

        assert lines[self._month_key(NOVEMBER, "soon")].seller == "Sarniecki Software"
        assert lines[self._month_key(NOVEMBER, "soon", other)].seller == "Lipowa Software"

    def test_the_seller_is_named_on_invoice_lines_where_several_invoice(self) -> None:
        """Counted apart from the tax lines: the second seller invoices, and keeps no taxes. An
        overdue line and a rejected one alike name the buyer, then the seller."""
        self._seller("Lipowa Software", started=None, nip=OTHER_NIP, taxes_enabled=False)
        record = self._issued(OCTOBER, due_date=datetime.date(2026, 11, 1))
        rejected = self._issued(NOVEMBER, state=Invoice.State.REJECTED)

        lines = {line.key: line for line in self._current(NOVEMBER_LISTED)}

        assert lines[f"invoice:{record.pk}:late"].seller == "Sarniecki Software"
        assert lines[f"invoice:{record.pk}:late"].names == ("Example AG", "Sarniecki Software")
        assert lines[f"rejected:{rejected.pk}"].names == ("Example AG", "Sarniecki Software")
        assert lines[self._month_key(NOVEMBER, "soon")].seller == ""

    def test_a_seller_with_no_start_date_or_with_taxes_off_has_no_tax_lines(self) -> None:
        self.seller.business_started_on = None
        self.seller.save()
        self._seller("Lipowa Software", started=NOVEMBER, nip=OTHER_NIP, taxes_enabled=False)

        assert dashboard.taxed_sellers(self.user, NOVEMBER_LISTED)[0].years == ()
        invoices = {notifications.Kind.INVOICE, notifications.Kind.UNISSUED, notifications.Kind.REJECTED}
        assert {line.kind for line in self._current(NOVEMBER_LISTED)} <= invoices

    def test_a_seller_starting_this_year_has_no_last_year_read(self) -> None:
        (taxed,) = dashboard.taxed_sellers(self.user, NOVEMBER_LISTED)

        assert (taxed.years, taxed.open_years) == ((2026,), frozenset({2026}))

    def test_a_seller_started_earlier_has_last_year_read_whether_open_or_not(self) -> None:
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.save()
        self._settle_year(2024)
        self._settle_year(2025)

        (taxed,) = dashboard.taxed_sellers(self.user, NOVEMBER_LISTED)

        assert (taxed.years, taxed.open_years) == ((2025, 2026), frozenset({2026}))


class BasesTests(NotificationsTestCase):
    """Staff told of a year's contribution bases not entered. 2025's and 2026's are entered, as the
    migrations enter them; 2027's are not."""

    def setUp(self) -> None:
        super().setUp()

        self.user.is_staff = True
        self.user.save()

    def _bases(self, today: datetime.date) -> list[str]:
        return [each.key for each in self._current(today) if each.kind is notifications.Kind.BASES]

    def _enter_social(self, year: int) -> None:
        SocialContributionYear.objects.create(year=year, minimum_wage=D("4950.00"), forecast_average_wage=D("10033.00"))

    def test_next_years_social_bases_are_listed_from_1_december_until_entered(self) -> None:
        assert self._bases(datetime.date(2026, 11, 30)) == []
        assert self._bases(DECEMBER) == ["bases:social:2027"]

        line = self._line(DECEMBER, "bases:social:2027")
        assert line.title == "2027 składki społeczne bases not entered"
        assert line.url == reverse("contribution_bases", kwargs={"year": 2027})
        assert line.due is None

        self._enter_social(2027)
        assert self._bases(DECEMBER) == []

    def test_this_years_health_bases_are_listed_from_22_january_until_entered(self) -> None:
        """The day GUS has announced the wage on in the latest years."""
        self._enter_social(2027)

        assert self._bases(datetime.date(2027, 1, 21)) == []
        assert self._bases(datetime.date(2027, 1, 22)) == ["bases:health:2027"]
        assert self._line(datetime.date(2027, 1, 22), "bases:health:2027").title == (
            "2027 składka zdrowotna bases not entered"
        )

        HealthContributionYear.objects.create(
            year=2027, lower_base=D("6000.00"), middle_base=D("10000.00"), upper_base=D("18000.00")
        )
        assert self._bases(datetime.date(2027, 1, 22)) == []

    def test_a_year_still_missing_stays_listed_into_it(self) -> None:
        assert self._bases(datetime.date(2027, 3, 1)) == ["bases:social:2027", "bases:health:2027"]

    def test_last_years_still_missing_stay_listed_into_the_next_year(self) -> None:
        """December's składki and the health settlement are still worked out from them."""
        assert self._bases(datetime.date(2028, 1, 5)) == [
            "bases:social:2027",
            "bases:health:2027",
            "bases:social:2028",
        ]

        self._enter_social(2027)
        HealthContributionYear.objects.create(
            year=2027, lower_base=D("6000.00"), middle_base=D("10000.00"), upper_base=D("18000.00")
        )
        assert self._bases(datetime.date(2028, 1, 5)) == ["bases:social:2028"]

    def test_they_come_after_the_accounts_own_lines(self) -> None:
        keys = self._keys(NOVEMBER_LISTED)

        assert keys[-1] == "bases:social:2027"
        assert self._month_key(NOVEMBER, "soon") in keys

    def test_an_account_not_staff_is_not_told(self) -> None:
        self.user.is_staff = False
        self.user.save()

        assert self._bases(datetime.date(2027, 3, 1)) == []


class IsolationTests(NotificationsTestCase):
    def test_nothing_of_another_accounts_is_listed(self) -> None:
        """Another account with a month due, a late invoice, a draft and a rejection of its own."""
        stranger = User.objects.create_user(username="stranger")
        seller = self._seller("Bravo Software", started=NOVEMBER, user=stranger)
        self._issued(OCTOBER, state=Invoice.State.REJECTED)
        self._issued(NOVEMBER, due_date=datetime.date(2026, 12, 1))

        owners = {line.kind for line in self._current(NOVEMBER_LISTED)}
        strangers = notifications.current(stranger, NOVEMBER_LISTED)

        assert owners == {notifications.Kind.MONTH, notifications.Kind.INVOICE, notifications.Kind.REJECTED}
        assert [line.key for line in strangers] == [self._month_key(NOVEMBER, "soon", seller)]


class ViewTests(NotificationsTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.client.force_login(self.user)

    def test_a_page_draws_the_bell_without_working_out_its_list(self) -> None:
        """The list loads after the page, so a page never waits on it, and one that fails leaves it working."""
        with mock.patch.object(notifications, "current", side_effect=AssertionError("worked out")):
            response = self.client.get(reverse("settings"))

        self.assertContains(response, 'aria-label="Notifications"')
        self.assertContains(response, f'hx-get="{reverse("notifications")}" hx-trigger="load, ')
        self.assertContains(response, '<p class="px-3 py-2 text-sm text-subtle" data-pending>Loading...</p>')
        self.assertContains(
            response,
            '<p class="px-3 py-2 text-sm text-muted" data-failed hidden>Notifications not loaded. Reload the page.</p>',
        )

    def test_the_list_is_its_lines(self) -> None:
        """A line in each state: due, late with its chip, and rejected, naming its buyer without one."""
        self.seller.business_started_on = OCTOBER
        self.seller.save()
        record = self._issued(OCTOBER, state=Invoice.State.REJECTED)

        with today_is(datetime.date(2026, 12, 17)):
            response = self.client.get(reverse("notifications"))

        body = " ".join(response.content.decode().split())
        assert response.status_code == 200
        assert "<html" not in body
        assert (
            f'<a href="{reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": 10})}" role="menuitem"'
        ) in body
        assert "Ryczałt, składki and DRA for October 2026" in body
        assert "Due 20 Nov, " not in body
        assert '<span class="block mt-0.5 text-xs text-subtle">Due 20 Nov</span>' in body
        assert '<span class="chip chip-overdue shrink-0">27 days late</span>' in body
        assert '<span class="block mt-0.5 text-xs text-subtle">Due 21 Dec</span>' in body
        assert f"Invoice {record.number} rejected by KSeF" in body
        assert '<span class="block mt-0.5 text-xs text-subtle">Example AG</span>' in body
        assert "chip-rejected" not in body

    def test_a_date_in_another_year_carries_it(self) -> None:
        """An invoice due in December 2026, read in January 2027, beside one due this year."""
        self.seller.taxes_enabled = False
        self.seller.save()
        self._issued(OCTOBER, due_date=datetime.date(2026, 12, 1))

        with today_is(datetime.date(2027, 1, 5)):
            body = " ".join(self.client.get(reverse("notifications")).content.decode().split())

        assert "Due 1 Dec 2026 &middot; Example AG</span>" in body

    def test_nothing_to_do_says_so(self) -> None:
        """Taxes and invoicing both kept elsewhere."""
        self.seller.taxes_enabled = False
        self.seller.save()
        Contract.objects.filter(pk=self.contract.pk).update(invoicing_enabled=False)

        with today_is(NOVEMBER):
            response = self.client.get(reverse("notifications"))

        self.assertContains(response, "No notifications.")

    def test_the_dashboards_waiting_list_is_where_the_line_for_several_leads(self) -> None:
        self.seller.taxes_enabled = False
        self.seller.save()
        self._issued(OCTOBER, due_date=datetime.date(2026, 11, 1))

        with today_is(NOVEMBER_LISTED):
            response = self.client.get(reverse("index"))

        self.assertContains(response, 'id="waiting-for-payment"')


class UnreadTests(NotificationsTestCase):
    """The bell's badge and its new lines, and opening the bell (notifications/seen/).

    On 16 December 2026 the account has two lines: November's taxes, and November's invoice not
    issued.
    """

    def setUp(self) -> None:
        super().setUp()

        self.client.force_login(self.user)

    def _load(self, today: datetime.date) -> str:
        """The bell's list as it loads on `today`, its whitespace run together."""
        with today_is(today):
            response = self.client.get(reverse("notifications"))

        assert response.status_code == 200

        return " ".join(response.content.decode().split())

    def _open(self, today: datetime.date, drawn_on: datetime.date | None = None) -> str:
        """The bell pressed for the first time on a page on `today`, the list drawn on `drawn_on`
        (that day where not given): the form the list brought, sent, and what it is answered."""
        shown = re.findall(r'<input type="hidden" name="key" value="([^"]+)">', self._load(drawn_on or today))
        with today_is(today):
            response = self.client.post(reverse("notifications_seen"), {"key": shown})

        assert response.status_code == 200

        return " ".join(response.content.decode().split())

    def _badge(self, count: int, shown: str = "") -> str:
        """The badge as the list fills it out of band, with `count` new, or empty."""
        inside = (
            f'<span aria-hidden="true">{shown or count}</span><span class="sr-only">{count} new</span>' if count else ""
        )

        return f'<span id="notifications-badge" class="notifications-badge" hx-swap-oob="true">{inside}</span>'

    def _made_up(self, count: int) -> list[notifications.Notification]:
        return [
            notifications.Notification(
                key=f"rejected:{number}", kind=notifications.Kind.REJECTED, title=f"Line {number}", url="/"
            )
            for number in range(count)
        ]

    def test_the_badge_counts_the_lines_not_seen_and_their_titles_are_semibold(self) -> None:
        body = self._load(NOVEMBER_LISTED)

        assert self._badge(2) in body
        assert '<span class="block text-ink font-semibold">Ryczałt, składki and DRA for November 2026</span>' in body
        assert '<span class="block text-ink font-semibold">Invoice for November 2026 not issued</span>' in body

    def test_more_than_nine_show_as_9_plus(self) -> None:
        """The count read out stays exact."""
        with mock.patch.object(notifications, "current", return_value=self._made_up(9)):
            assert self._badge(9) in self._load(NOVEMBER_LISTED)
        with mock.patch.object(notifications, "current", return_value=self._made_up(10)):
            assert self._badge(10, shown="9+") in self._load(NOVEMBER_LISTED)

    def test_opening_the_bell_marks_its_lines_seen_and_the_next_load_has_no_badge(self) -> None:
        """Opened twice, as two tabs would, the second writes over the first."""
        self._open(NOVEMBER_LISTED)
        answer = self._open(NOVEMBER_LISTED)
        body = self._load(NOVEMBER_LISTED)

        assert answer == self._badge(0)
        assert set(NotificationState.objects.filter(user=self.user).values_list("key", flat=True)) == set(
            self._keys(NOVEMBER_LISTED)
        )
        assert not NotificationState.objects.filter(user=self.user, seen_at__isnull=True).exists()
        assert self._badge(0) in body
        assert "font-semibold" not in body

    def test_the_list_brings_the_press_that_replaces_only_the_badge_inside_the_button(self) -> None:
        """The page's bell posts nothing of its own, so a press before the list is drawn marks
        nothing; the list's form is sent by the bell's first press after it, and its answer
        replaces the badge alone, out of band, so the button keeps what shell.js set on it and the focus."""
        page = self.client.get(reverse("settings")).content.decode()
        body = self._load(NOVEMBER_LISTED)
        answer = self._open(NOVEMBER_LISTED)

        button = page.split('<button type="button" id="notifications-button"', 1)[1].split("</button>", 1)[0]
        assert 'aria-haspopup="menu" aria-expanded="false" aria-controls="notifications-menu"' in button
        assert 'aria-describedby="notifications-badge"' in button
        assert "hx-" not in button
        assert button.strip().endswith('<span id="notifications-badge" class="notifications-badge"></span>')
        assert (
            f'<form hidden novalidate hx-post="{reverse("notifications_seen")}"'
            ' hx-trigger="click once from:#notifications-button" hx-swap="none"'
            ' hx-indicator="#notifications-badge">'
        ) in body
        assert "<button" not in answer
        assert "aria-" not in answer

    def test_a_line_that_came_due_after_the_list_was_drawn_stays_new(self) -> None:
        """The list drawn on 21 December, November due; the bell pressed the next day, November late."""
        self._open(datetime.date(2026, 12, 22), drawn_on=NOVEMBER_DUE)

        lines = self._current(datetime.date(2026, 12, 22))

        assert notifications.unread(self.user, lines) == {self._month_key(NOVEMBER, "late")}

    def test_only_keys_of_the_accounts_own_lines_are_marked(self) -> None:
        """A key it does not have now, too long to store, or another account's, is never written."""
        stranger = User.objects.create_user(username="stranger")
        seller = self._seller("Bravo Software", started=NOVEMBER, user=stranger)
        strangers = self._month_key(NOVEMBER, "soon", seller)
        assert strangers in [line.key for line in notifications.current(stranger, NOVEMBER_LISTED)]

        with today_is(NOVEMBER_LISTED):
            response = self.client.post(
                reverse("notifications_seen"),
                {"key": ["rejected:nothing", "x" * 200, strangers, self._keys(NOVEMBER_LISTED)[0]]},
            )

        assert response.status_code == 200
        assert list(NotificationState.objects.values_list("key", flat=True)) == [self._keys(NOVEMBER_LISTED)[0]]

    def test_a_line_turning_late_is_new_again(self) -> None:
        self._open(NOVEMBER_LISTED)

        lines = self._current(datetime.date(2026, 12, 22))

        assert notifications.unread(self.user, lines) == {self._month_key(NOVEMBER, "late")}
        assert self._badge(1) in self._load(datetime.date(2026, 12, 22))

    def test_a_line_coming_back_after_it_was_settled_is_not_new(self) -> None:
        """November seen, settled, and its składki payment removed again."""
        self._open(NOVEMBER_LISTED)
        self._settle(NOVEMBER)
        assert self._month_key(NOVEMBER, "soon") not in self._keys(NOVEMBER_LISTED)

        ContributionPayment.objects.filter(seller=self.seller, covers=NOVEMBER).delete()
        lines = self._current(NOVEMBER_LISTED)

        assert self._month_key(NOVEMBER, "soon") in [line.key for line in lines]
        assert not notifications.unread(self.user, lines)

    def test_opening_is_posted_and_marks_only_the_callers(self) -> None:
        """A stranger with a month of its own opens its bell: the owner's lines stay new."""
        stranger = User.objects.create_user(username="stranger")
        seller = self._seller("Bravo Software", started=NOVEMBER, user=stranger)
        self.client.force_login(stranger)

        with today_is(NOVEMBER_LISTED):
            assert self.client.get(reverse("notifications_seen")).status_code == 405
        self._open(NOVEMBER_LISTED)

        assert list(NotificationState.objects.filter(user=stranger).values_list("key", flat=True)) == [
            self._month_key(NOVEMBER, "soon", seller)
        ]
        assert notifications.unread(self.user, self._current(NOVEMBER_LISTED)) == set(self._keys(NOVEMBER_LISTED))


class TaxesDueTests(NotificationsTestCase):
    """The dashboard's Taxes due holds every date the bell does."""

    def setUp(self) -> None:
        super().setUp()

        for year in (2025, 2026, 2027):
            self.publisher.add_country_year(POLAND, year)

    def _dates(self, today: datetime.date) -> dict[str, dashboard.DateDue]:
        taxes = dashboard.taxes_due(self.user, today)
        assert taxes is not None

        return {date.what: date for date in taxes.dates}

    def test_last_years_settlement_is_listed_until_paid(self) -> None:
        """Late once past 20 May, as the bell has it, and gone once its payment is recorded."""
        self.seller.business_started_on = datetime.date(2025, 1, 1)
        self.seller.save()
        self._issued(datetime.date(2025, 6, 1))
        what = "Rozliczenie składki zdrowotnej for 2025"

        settlement = self._dates(datetime.date(2026, 5, 25))[what]

        assert (settlement.on, settlement.late_days, settlement.sellers) == (
            datetime.date(2026, 5, 20),
            5,
            ("Sarniecki Software",),
        )

        ContributionPayment.objects.create(
            seller=self.seller, settles_year=2025, paid_on=datetime.date(2026, 5, 25), health=D(10000)
        )
        assert what not in self._dates(datetime.date(2026, 5, 25))

    def test_the_re_registration_is_listed_late_until_recorded_as_filed(self) -> None:
        """Due 8 July, late after it, and gone once its forms are recorded as filed."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        registration = self._dates(datetime.date(2026, 7, 8))["ZUS ZWUA and ZUS ZUA"]
        assert (registration.on, registration.late_days) == (datetime.date(2026, 7, 8), 0)

        registration = self._dates(datetime.date(2026, 10, 30))["ZUS ZWUA and ZUS ZUA"]
        assert (registration.on, registration.late_days) == (datetime.date(2026, 7, 8), 114)

        ZusRegistration.objects.create(
            seller=self.seller,
            effective_on=datetime.date(2026, 7, 1),
            leaves="ulga",
            joins="full",
            leaves_code="05 40 00",
            joins_code="05 10 00",
            filed_on=datetime.date(2026, 7, 6),
        )
        assert "ZUS ZWUA and ZUS ZUA" not in self._dates(datetime.date(2026, 10, 30))

    def test_a_year_stays_read_until_its_re_registration_is_recorded_as_filed(self) -> None:
        """2026 done in every other way: its PIT-28 and JPK_EWP filed, and every month's DRA and
        składki recorded. Read in 2028, when it is no longer last year, its ZWUA and ZUA still stand."""
        for year in (2028, 2029):
            self.publisher.add_country_year(POLAND, year)
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        TaxReturn.objects.create(
            seller=self.seller, year=2026, state=TaxReturn.State.FILED, filed_on=datetime.date(2027, 4, 20)
        )
        for number in range(1, 13):
            month = datetime.date(2026, number, 1)
            ContributionDeclaration.objects.create(seller=self.seller, month=month, filed_on=month)
            ContributionPayment.objects.create(seller=self.seller, covers=month, paid_on=month, health=D(100))

        registration = self._dates(datetime.date(2028, 3, 1))["ZUS ZWUA and ZUS ZUA"]
        assert registration.on == datetime.date(2026, 7, 8)

        ZusRegistration.objects.create(
            seller=self.seller,
            effective_on=datetime.date(2026, 7, 1),
            leaves="ulga",
            joins="full",
            leaves_code="05 40 00",
            joins_code="05 10 00",
            filed_on=datetime.date(2026, 7, 6),
        )
        assert "ZUS ZWUA and ZUS ZUA" not in self._dates(datetime.date(2028, 3, 1))
        assert dashboard.taxed_sellers(self.user, datetime.date(2028, 3, 1))[0].years == (2027, 2028)

    def test_a_month_late_and_the_next_in_its_days_before_its_date_are_both_listed(self) -> None:
        """As the bell lists them: October late, and November from 16 December."""
        self.seller.business_started_on = OCTOBER
        self.seller.save()

        before = dashboard.taxes_due(self.user, NOVEMBER_LISTED - datetime.timedelta(days=1))
        taxes = dashboard.taxes_due(self.user, NOVEMBER_LISTED)

        assert before is not None
        assert taxes is not None
        assert [(due.month.month, due.late_days) for due in before.months] == [(10, 25)]
        assert [(due.month.month, due.late_days) for due in taxes.months] == [(10, 26), (11, 0)]

    def test_no_jpk_ewp_before_the_2027_year(self) -> None:
        """2026's return alone, and 2027's with its file, on one line."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.save()

        dates = self._dates(datetime.date(2027, 4, 28))

        assert "PIT-28 for 2026" in dates
        assert "PIT-28 and JPK_EWP for 2027" in dates
        assert not [what for what in dates if "JPK_EWP for 2026" in what]
