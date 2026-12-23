"""The business clock an instance with the fakes on runs on, its controls, and the fake NBP for the
days it reaches before the real clock does.

The tests' own today_is and now_is set the same clock (wad/tests/clock.py), so every test that
names a day exercises it too. What is here is what only an instance has: the switch it honours,
the day WAD_FAKE_TODAY starts it on, the form on /fake/ that moves it, and a run of the whole
application on a day years from the real one, whose every date has to be that day's.
"""

from __future__ import annotations

import datetime
import pathlib
import tempfile
from decimal import Decimal
from io import StringIO
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import models
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import nbp
from wad.accounts import invite
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.currencies import CURRENCY_CODES
from wad.fakes import clock
from wad.fakes import ksef as fake_ksef
from wad.fakes import nbp as fake_nbp
from wad.management.commands.seed_dev import EMAIL, KSEF_CONTRACT_NAME, PASSWORD
from wad.models import (
    INVITE_LIFETIME,
    Clock,
    HealthContributionYear,
    Holiday,
    Invoice,
    Seller,
    SocialContributionYear,
)
from wad.tests.clock import now_is, today_is

if TYPE_CHECKING:
    from wad.tests.http import Publisher

REAL_TODAY = clock.real_today()


@override_settings(FAKE_CLOCK=True)
class ClockTests(TestCase):
    """The offset every read of the business clock adds, and how it is set."""

    def test_a_database_never_set_runs_on_the_real_clock(self) -> None:
        assert today_in_poland() == REAL_TODAY
        assert not Clock.objects.exists()

    def test_the_offset_is_honoured_only_with_the_clock_on(self) -> None:
        """Production has the table and never the switch, so a row there changes nothing."""
        Clock.objects.create(offset=datetime.timedelta(days=30))
        # Thirty days of elapsed time, which is not always thirty dates on: a winter evening 30
        # days on is an hour later on the wall clock in summer.
        moved = (datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(days=30)).astimezone(POLAND_TZ).date()

        with override_settings(FAKE_CLOCK=False):
            assert today_in_poland() == REAL_TODAY

        assert today_in_poland() == moved

    def test_the_offset_moves_the_time_as_well_as_the_date(self) -> None:
        Clock.objects.create(offset=datetime.timedelta(days=30))

        moved = now_in_poland().astimezone(datetime.UTC) - datetime.datetime.now(tz=datetime.UTC)

        assert datetime.timedelta(days=30) - datetime.timedelta(seconds=1) < moved <= datetime.timedelta(days=30)

    def test_the_clock_reads_the_moment_it_was_set_to_in_either_season(self) -> None:
        """Whatever the season of the real clock, one of these is in the other, and an hour of
        difference between them shows as an hour off the moment. The second 02:30 of the night
        the clocks go back is the later one, an hour after the first."""
        for moment in (
            datetime.datetime(2027, 12, 31, 23, 59, tzinfo=POLAND_TZ),
            datetime.datetime(2027, 7, 31, 23, 59, tzinfo=POLAND_TZ),
            datetime.datetime(2027, 10, 31, 2, 30, fold=1, tzinfo=POLAND_TZ),
            datetime.datetime(2027, 3, 28, 1, 59, 50, tzinfo=POLAND_TZ),
        ):
            with self.subTest(moment=moment), now_is(moment):
                read = now_in_poland()

                assert datetime.timedelta() <= read - moment.astimezone(datetime.UTC) < datetime.timedelta(seconds=5)
                assert read.utcoffset() == moment.utcoffset()

    def test_the_clock_runs_on_through_the_change_to_summer_time(self) -> None:
        """A second after 01:59:59 on the night the clocks go forward is 03:00:00, not an hour back."""
        with now_is(datetime.datetime(2027, 3, 28, 1, 59, 59, tzinfo=POLAND_TZ)):
            Clock.objects.update(offset=Clock.objects.get().offset + datetime.timedelta(seconds=1))
            read = now_in_poland()

        assert (read.hour, read.utcoffset()) == (3, datetime.timedelta(hours=2))

    def test_a_database_never_set_starts_on_the_fake_today_and_keeps_it(self) -> None:
        """Kept in the database, so a restart, or a seed run the next real day, finds the day it left."""
        started = REAL_TODAY + datetime.timedelta(days=40)

        with override_settings(FAKE_TODAY=started):
            assert today_in_poland() == started

        with override_settings(FAKE_TODAY=started + datetime.timedelta(days=5)):
            assert today_in_poland() == started

        assert today_in_poland() == started

    def test_the_real_today_is_a_fake_today(self) -> None:
        with override_settings(FAKE_TODAY=REAL_TODAY):
            assert today_in_poland() == REAL_TODAY

    def test_a_first_read_at_midnight_never_starts_the_clock_behind_the_real_one(self) -> None:
        """Started on today a moment before midnight, the clock is not measured from the moment
        after it, which would put it a day behind for good."""
        before = datetime.datetime(2027, 1, 15, 23, 59, 59, 999999, tzinfo=POLAND_TZ)
        after = datetime.datetime(2027, 1, 16, 0, 0, 0, 1, tzinfo=POLAND_TZ)

        with (
            override_settings(FAKE_TODAY=before.date()),
            mock.patch("wad.fakes.clock._real_now", side_effect=[before, after]),
        ):
            clock.offset()

        assert Clock.objects.get().offset == datetime.timedelta()

    def test_a_fake_today_that_has_passed_is_refused(self) -> None:
        """The clock runs forward only, and a database may hold what was written on the real one."""
        with (
            override_settings(FAKE_TODAY=REAL_TODAY - datetime.timedelta(days=1)),
            pytest.raises(ImproperlyConfigured, match=r"WAD_FAKE_TODAY is .*, which has passed"),
        ):
            today_in_poland()

        assert not Clock.objects.exists()

    def test_a_fake_today_past_the_furthest_day_is_refused(self) -> None:
        with (
            override_settings(FAKE_TODAY=datetime.date(9999, 12, 31)),
            pytest.raises(ImproperlyConfigured, match=r"Choose a day up to "),
        ):
            today_in_poland()

        assert not Clock.objects.exists()

    def test_advancing_keeps_the_real_time_of_day(self) -> None:
        """So what is stamped meanwhile reads as a normal day."""
        assert clock.advance_to(REAL_TODAY + datetime.timedelta(days=3))
        assert today_in_poland() == REAL_TODAY + datetime.timedelta(days=3)

        assert clock.advance_to(REAL_TODAY + datetime.timedelta(days=10))
        real, business = datetime.datetime.now(tz=POLAND_TZ), now_in_poland()
        assert business.date() == REAL_TODAY + datetime.timedelta(days=10)
        assert abs(_seconds_into_the_day(business) - _seconds_into_the_day(real)) < 5

    def test_advancing_across_a_change_of_summer_time_lands_on_the_day(self) -> None:
        """A day in the other season is an hour nearer or further than whole days from now."""
        for day in (datetime.date(REAL_TODAY.year + 1, month, 15) for month in (1, 7)):
            with self.subTest(day=day):
                assert clock.advance_to(day)
                assert today_in_poland() == day

    def test_the_clock_does_not_go_back_or_stand_still(self) -> None:
        clock.advance_to(REAL_TODAY + datetime.timedelta(days=3))

        moved = [clock.advance_to(REAL_TODAY + datetime.timedelta(days=days)) for days in (3, 2, -1)]

        assert moved == [False, False, False]
        assert today_in_poland() == REAL_TODAY + datetime.timedelta(days=3)

    def test_an_advance_never_takes_back_one_made_meanwhile(self) -> None:
        """Two requests advancing at once each read today first. The one that read it before the
        other moved it still asks for a day the clock has passed, and the UPDATE refuses it."""
        clock.advance_to(REAL_TODAY + datetime.timedelta(days=3))
        Clock.objects.update(offset=datetime.timedelta(days=20))

        # Today as the slower request read it, before the other's advance.
        with mock.patch("wad.fakes.clock.today_in_poland", return_value=REAL_TODAY + datetime.timedelta(days=3)):
            assert not clock.advance_to(REAL_TODAY + datetime.timedelta(days=10))

        assert Clock.objects.get().offset == datetime.timedelta(days=20)

    def test_advancing_into_a_later_year_carries_the_latest_contribution_bases(self) -> None:
        """Every year after the real one up to the clock's gets them, the minimum wage the last year
        ended on included."""
        last = SocialContributionYear.objects.latest("year")
        last.minimum_wage_from_july = Decimal("5000.00")
        last.save()
        health = HealthContributionYear.objects.latest("year")
        target = datetime.date(max(last.year, health.year, REAL_TODAY.year) + 2, 1, 15)

        assert clock.advance_to(target)

        for year in range(max(last.year, REAL_TODAY.year) + 1, target.year + 1):
            social = SocialContributionYear.objects.get(year=year)
            assert (social.minimum_wage, social.minimum_wage_from_july, social.forecast_average_wage) == (
                Decimal("5000.00"),
                None,
                last.forecast_average_wage,
            )
        for year in range(max(health.year, REAL_TODAY.year) + 1, target.year + 1):
            bases = HealthContributionYear.objects.get(year=year)
            assert (bases.lower_base, bases.middle_base, bases.upper_base) == (
                health.lower_base,
                health.middle_base,
                health.upper_base,
            )

    def test_a_year_entered_keeps_its_bases_and_the_years_before_it_are_carried(self) -> None:
        last = SocialContributionYear.objects.latest("year")
        entered = max(last.year, REAL_TODAY.year) + 2
        SocialContributionYear.objects.create(
            year=entered, minimum_wage=Decimal("5100.00"), forecast_average_wage=Decimal("10000.00")
        )

        assert clock.advance_to(datetime.date(entered, 6, 1))

        assert SocialContributionYear.objects.get(year=entered).minimum_wage == Decimal("5100.00")
        assert SocialContributionYear.objects.get(year=entered - 1).forecast_average_wage == last.forecast_average_wage

    def test_a_year_cleared_up_to_the_real_one_stays_cleared(self) -> None:
        """Staff clearing a year's bases means its contributions stay unworked until they enter them again."""
        HealthContributionYear.objects.update_or_create(
            year=REAL_TODAY.year - 1, defaults={"lower_base": 1, "middle_base": 2, "upper_base": 3}
        )
        HealthContributionYear.objects.filter(year__gte=REAL_TODAY.year).delete()

        assert clock.advance_to(datetime.date(REAL_TODAY.year + 1, 1, 15))

        assert not HealthContributionYear.objects.filter(year=REAL_TODAY.year).exists()
        assert HealthContributionYear.objects.get(year=REAL_TODAY.year + 1).upper_base == 3


class ClockPageTests(TestCase):
    """The clock's card on /fake/: today, and the form that moves it forward."""

    def setUp(self) -> None:
        super().setUp()

        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKE_CLOCK=True, FAKES_DB_PATH=path))
        self.client.force_login(User.objects.create_user(username="owner"))

    def _advance(self, day: object):  # noqa: ANN202
        return self.client.post(reverse("fake_clock_advance"), {"day": str(day)}, follow=True)

    def test_the_page_says_what_day_it_is(self) -> None:
        page = self.client.get(reverse("fakes")).content.decode()

        assert f"Today is {REAL_TODAY:%-d %b %Y}." in page
        assert f'min="{REAL_TODAY + datetime.timedelta(days=1)}"' in page
        assert f'max="{clock.furthest()}"' in page

    def test_advancing_moves_every_page_on(self) -> None:
        later = REAL_TODAY + datetime.timedelta(days=45)

        response = self._advance(later)

        assert today_in_poland() == later
        self.assertContains(response, f"Today is {later:%-d %b %Y}.")

    def test_a_day_not_after_today_is_refused(self) -> None:
        for day in (REAL_TODAY, REAL_TODAY - datetime.timedelta(days=1)):
            with self.subTest(day=day):
                response = self._advance(day)

                self.assertContains(response, "Not advanced: choose a day after today.")
                assert today_in_poland() == REAL_TODAY

    def test_a_day_past_the_furthest_is_refused(self) -> None:
        """The last day Python has would overflow the pages' dates a year ahead, and the clock
        cannot be moved back."""
        for day in (clock.furthest() + datetime.timedelta(days=1), datetime.date(9999, 12, 31)):
            with self.subTest(day=day):
                response = self._advance(day)

                self.assertContains(response, f"Not advanced: choose a day up to {clock.furthest():%-d %b %Y}.")
                assert today_in_poland() == REAL_TODAY

    def test_the_furthest_day_is_taken_and_the_page_offers_no_further(self) -> None:
        furthest = clock.furthest()

        response = self._advance(furthest)

        assert today_in_poland() == furthest
        self.assertContains(response, f"Today is {furthest:%-d %b %Y}.")
        self.assertContains(response, "Furthest day reached.")
        self.assertNotContains(response, reverse("fake_clock_advance"))

    def test_something_that_is_not_a_day_is_refused(self) -> None:
        for typed in ("", "tomorrow", "2027-02-30"):
            with self.subTest(typed=typed):
                response = self._advance(typed)

                self.assertContains(response, "Not advanced: choose a day.")
                assert today_in_poland() == REAL_TODAY

    def test_without_the_switch_the_clock_cannot_be_moved(self) -> None:
        with override_settings(FAKE_SUBMISSIONS=False):
            response = self._advance(REAL_TODAY + datetime.timedelta(days=1))

        assert response.status_code == 404
        assert not Clock.objects.exists()


@override_settings(FAKE_SUBMISSIONS=True)
class FakeNbpTests(TestCase):
    """NBP for the days past the real today, which the real NBP has published nothing for."""

    publisher: Publisher

    def test_a_day_past_the_real_today_is_answered_with_the_same_rate_every_time(self) -> None:
        """The fake answers for the last weekday before the day, as NBP would."""
        friday = REAL_TODAY + datetime.timedelta(days=7 + (4 - REAL_TODAY.weekday()) % 7)
        monday = friday + datetime.timedelta(days=3)

        with today_is(monday + datetime.timedelta(days=1)):
            rates = [nbp.rate_before("EUR", monday), nbp.rate_before("EUR", monday)]

        assert rates[0] == rates[1]
        assert rates[0].mid == Decimal("4.2500")
        assert rates[0].effective_date == friday
        assert rates[0].table.endswith(f"/A/NBP/{friday.year}")
        assert not self.publisher.requests

    def test_tables_are_numbered_by_the_weekdays_of_their_year(self) -> None:
        tables = [fake_nbp.published("USD", datetime.date(2027, 1, day)) for day in (1, 4, 5)]

        assert [rate.table if rate else None for rate in tables] == [
            "001/A/NBP/2027",
            "002/A/NBP/2027",
            "003/A/NBP/2027",
        ]
        assert fake_nbp.published("USD", datetime.date(2027, 1, 2)) is None

    def test_the_real_today_is_the_fakes_too(self) -> None:
        """NBP publishes around noon, so the real NBP may not have today's table yet."""
        assert fake_nbp.answers_for(REAL_TODAY)
        assert not fake_nbp.answers_for(REAL_TODAY - datetime.timedelta(days=1))

    def test_a_day_before_the_real_today_is_asked_of_nbp(self) -> None:
        """A history the business clock reached on the real one keeps the rates NBP published."""
        published = REAL_TODAY - datetime.timedelta(days=30)
        self.publisher.add_rate("EUR", published, "4.3012", table="200/A/NBP/2026")

        rate = nbp.rate_before("EUR", published + datetime.timedelta(days=1))

        assert rate == nbp.Rate(mid=Decimal("4.3012"), table="200/A/NBP/2026", effective_date=published)

    def test_every_currency_an_invoice_takes_has_a_rate(self) -> None:
        assert set(fake_nbp.RATES) == CURRENCY_CODES - {nbp.PLN}

    def test_without_the_fakes_nbp_answers_for_every_day(self) -> None:
        with (
            override_settings(FAKE_SUBMISSIONS=False),
            today_is(REAL_TODAY + datetime.timedelta(days=30)),
            pytest.raises(nbp.NoTablePublishedError),
        ):
            nbp.rate_before("EUR", REAL_TODAY + datetime.timedelta(days=20))

        assert self.publisher.requests

    @override_settings(DEMO=True)
    def test_on_the_demo_nbp_answers_for_every_day(self) -> None:
        """The demo runs on the real clock, so a rate it is given is one NBP published."""
        with (
            today_is(REAL_TODAY + datetime.timedelta(days=30)),
            pytest.raises(nbp.NoTablePublishedError),
        ):
            nbp.rate_before("EUR", REAL_TODAY + datetime.timedelta(days=20))

        assert self.publisher.requests


# Years from the real today, so a date read off the real clock cannot pass for one of the run's:
# the seeded history starts on 1 January of the year before, which is still after the real today.
BUSINESS_DAY = datetime.date(REAL_TODAY.year + 3, 3, 10)

# What is dated by something other than the business clock: a birthday the seed names, and when a
# holiday was fetched, which is the age of a copy of a real service's answer.
NOT_BUSINESS_DATES = {(Seller, "date_of_birth"), (Holiday, "fetched_at")}


@override_settings(DEBUG=True, LOCAL=True)
class ApplicationOnABusinessDayTests(TestCase):
    """The whole application, seeded and used on a day years from the real one.

    A read that misses the business clock writes the real date, which shows as two clocks
    disagreeing on one page. So every date the run wrote, in every table of the application, has
    to be after the real today, and every moment it stamped no later than the business clock's now.
    """

    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        self.path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))

    def _run(self) -> datetime.datetime:
        """Seed, send the draft to KSeF and mail it, invite somebody, move the clock on a month and
        record the invoice paid, as a person would. Gives the business clock's now at the end."""
        call_command("seed_dev", stdout=StringIO())
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

        draft = Invoice.objects.get(contract__name=KSEF_CONTRACT_NAME, state=Invoice.State.DRAFT)
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": draft.pk}))
        self.client.get(reverse("invoice_status", kwargs={"pk": draft.pk}))
        self.client.post(reverse("invoice_deliver", kwargs={"pk": draft.pk}))
        invite("later@example.com")

        paid_on = BUSINESS_DAY + datetime.timedelta(days=30)
        self.client.post(reverse("fake_clock_advance"), {"day": paid_on.isoformat()})
        self.client.post(reverse("invoice_payment", kwargs={"pk": draft.pk}), {"paid_on": paid_on.isoformat()})

        draft.refresh_from_db()
        assert draft.state == Invoice.State.ACCEPTED
        assert draft.paid_on == paid_on
        assert draft.deliveries.exists()

        return now_in_poland()

    def test_every_date_the_application_writes_is_the_business_clocks(self) -> None:
        with today_is(BUSINESS_DAY):
            ended = self._run()

        real = []
        future = []
        for model in apps.get_app_config("wad").get_models():
            for field in _dates(model):
                for value in model.objects.exclude(**{field.name: None}).values_list(field.name, flat=True):
                    day = value.astimezone(POLAND_TZ).date() if isinstance(value, datetime.datetime) else value
                    if day <= REAL_TODAY:
                        real.append(f"{model.__name__}.{field.name} {value}")

                    latest = ended + INVITE_LIFETIME if field.name == "expires_at" else ended
                    if isinstance(value, datetime.datetime) and value > latest:
                        future.append(f"{model.__name__}.{field.name} {value}")

        assert not real
        assert not future

    def test_the_fakes_date_what_they_receive_by_the_business_clock(self) -> None:
        with today_is(BUSINESS_DAY):
            self._run()

        accepted = [received for received in fake_ksef.Ksef(self.path).invoices() if received.status == "accepted"]

        assert accepted
        assert all(f"-{BUSINESS_DAY:%Y%m%d}-" in received.ksef_number for received in accepted)


def _dates(model: type[models.Model]) -> list[models.Field]:
    """The model's date and datetime columns that the business clock dates."""
    return [
        field
        for field in model._meta.concrete_fields
        if isinstance(field, models.DateField) and (model, field.name) not in NOT_BUSINESS_DATES
    ]


def _seconds_into_the_day(moment: datetime.datetime) -> float:
    """How far into its Polish day a moment is, by the wall clock."""
    wall = moment.astimezone(POLAND_TZ)

    return (wall - wall.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()


@override_settings(DEBUG=False, LOCAL=True)
class LocalInstanceSeedTests(TestCase):
    """Seeding a local instance without DEBUG, which invoices a month only from its last working
    day, as a deployment does."""

    def setUp(self) -> None:
        super().setUp()

        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=path, FAKE_CLOCK=True))

    def test_in_january_the_ksef_contract_is_left_without_a_draft_and_the_seed_goes_on(self) -> None:
        """The contract starts with the year, so on 15 January it has no month to invoice yet."""
        out = StringIO()

        with today_is(datetime.date(REAL_TODAY.year + 3, 1, 15)):
            call_command("seed_dev", stdout=out)

        assert (
            f"No draft on {KSEF_CONTRACT_NAME}: January {REAL_TODAY.year + 3} can't be invoiced yet." in out.getvalue()
        )
        assert not Invoice.objects.filter(contract__name=KSEF_CONTRACT_NAME).exists()
        assert User.objects.filter(email="new@example.com").exists()
