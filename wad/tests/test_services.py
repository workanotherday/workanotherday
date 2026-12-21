import datetime

import httpx
import pytest
import time_machine
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from wad.calendar_utils import today_in_poland
from wad.models import Holiday
from wad.services import (
    HOLIDAY_COUNTRIES,
    NOT_ANSWERING_SECONDS,
    REFUSED_YEAR_SECONDS,
    contract_holidays,
    get_holidays_for_years,
    get_overlapping_holidays,
    holiday_year_refused,
)
from wad.tests.factories import make_contract
from wad.tests.http import HOLIDAY_API, Publisher

NL_2026 = [
    (datetime.date(2026, 1, 1), "Nieuwjaarsdag"),
    (datetime.date(2026, 4, 27), "Koningsdag"),
]


def _register_nl_2026(publisher: Publisher) -> None:
    for date, name in NL_2026:
        publisher.add_holiday("NL", date, name)


class GetHolidaysTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def test_fetches_from_api(self) -> None:
        _register_nl_2026(self.publisher)

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert not is_stale
        assert len(holidays) == len(NL_2026)
        for h in holidays:
            assert h.country_code == "NL"
            assert h.year == 2026
            assert h.date.year == 2026

    def test_caches_in_database(self) -> None:
        _register_nl_2026(self.publisher)

        get_holidays_for_years("NL", [2026])

        assert Holiday.objects.filter(country_code="NL", year=2026).count() == len(NL_2026)

    def test_returns_cached_on_second_call(self) -> None:
        _register_nl_2026(self.publisher)

        first, _ = get_holidays_for_years("NL", [2026])
        second, is_stale = get_holidays_for_years("NL", [2026])

        assert not is_stale
        assert len(first) == len(second)
        assert len(self.publisher.requests) == 1

    def test_stale_cache_refetches(self) -> None:
        _register_nl_2026(self.publisher)
        Holiday.objects.create(
            country_code="NL",
            year=2026,
            date=datetime.date(2026, 1, 1),
            name="Stale",
            fetched_at=timezone.now() - datetime.timedelta(days=60),
        )

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert not is_stale
        assert len(self.publisher.requests) == 1
        assert [h.name for h in holidays] == [name for _, name in NL_2026]

    def test_keeps_the_stale_cache_when_the_api_is_down(self) -> None:
        """A cached year outlives an outage, and says so, rather than emptying the calendar."""
        Holiday.objects.create(
            country_code="NL",
            year=2026,
            date=datetime.date(2026, 1, 1),
            name="Nieuwjaarsdag",
            fetched_at=timezone.now() - datetime.timedelta(days=60),
        )
        self.publisher.unreachable(HOLIDAY_API)

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert is_stale
        assert [h.name for h in holidays] == ["Nieuwjaarsdag"]

    def test_an_unreachable_api_with_no_cache_reports_staleness(self) -> None:
        """Nothing to show and nothing to fall back on still has to read as "could not load"."""
        self.publisher.unreachable(HOLIDAY_API)

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert holidays == []
        assert is_stale

    def test_a_year_with_no_holidays_is_empty_and_current(self) -> None:
        self.publisher.add_country_year("NL", 2026)

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert not is_stale
        assert len(holidays) == 0

    def test_northern_ireland_has_the_united_kingdom_s_holidays(self) -> None:
        """Coded apart as XI, it is published under GB, and both share what is cached."""
        self.publisher.add_holiday("GB", datetime.date(2026, 3, 17), "Saint Patrick's Day")

        holidays, is_stale = get_holidays_for_years("XI", [2026])
        span, _ = get_holidays_for_years("GB", [2026])

        assert not is_stale
        assert [(h.country_code, h.date) for h in holidays] == [("GB", datetime.date(2026, 3, 17))]
        assert span == holidays
        assert len(self.publisher.requests) == 1

    def test_a_country_with_no_holidays_published_is_not_asked(self) -> None:
        """The API answers it with nothing, which is not an outage, so it is not stale either."""
        holidays, is_stale = get_holidays_for_years("IN", [2026])
        span, span_stale = get_holidays_for_years("IN", [2026, 2027])

        assert (holidays, is_stale, span, span_stale) == ([], False, [], False)
        assert self.publisher.requests == []

    def test_a_malformed_payload_leaves_the_cache_alone(self) -> None:
        """A third party's bad answer must not take the year we already had with it."""
        Holiday.objects.create(
            country_code="NL",
            year=2026,
            date=datetime.date(2026, 1, 1),
            name="Nieuwjaarsdag",
            fetched_at=timezone.now() - datetime.timedelta(days=60),
        )
        self.publisher.answers_with("NL", 2026, [{"date": "2026-01-01"}])

        holidays, is_stale = get_holidays_for_years("NL", [2026])

        assert is_stale
        assert [h.name for h in holidays] == ["Nieuwjaarsdag"]
        assert Holiday.objects.filter(country_code="NL", year=2026).count() == 1


class HolidayRequestsTests(TestCase):
    """How often the holiday API is asked, over a contract of several years in two countries."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.contract = make_contract(
            User.objects.create_user(username="test"),
            seller_country="NL",
            buyer_country="CH",
            start_date=datetime.date(2075, 1, 1),
            end_date=datetime.date(2078, 12, 31),
        )

    def _asked(self) -> list[str]:
        """The years and countries asked for since the last call, as the API's addresses end."""
        asked = [request.url.path.removeprefix("/api/v3/PublicHolidays/") for request in self.publisher.requests]
        self.publisher.requests.clear()

        return asked

    def _covers_up_to_2076(self) -> None:
        for year in (2075, 2076):
            for country in ("NL", "CH"):
                self.publisher.add_holiday(country, datetime.date(year, 1, 1), "New Year")
        self.publisher.refuses_years(2077, 2078)

    def test_an_outage_is_met_once_for_every_year_and_both_countries(self) -> None:
        """The first year unanswered stands for the rest, which come from what is kept, and are stale."""
        Holiday.objects.create(
            country_code="CH",
            year=2077,
            date=datetime.date(2077, 1, 1),
            name="Neujahr",
            fetched_at=timezone.now() - datetime.timedelta(days=60),
        )
        self.publisher.unreachable(HOLIDAY_API)

        with self.assertLogs("wad.services", "WARNING") as logged:
            holidays = contract_holidays(self.contract)

        assert self._asked() == ["2075/NL"]
        assert len(logged.output) == 1
        assert holidays.stale
        assert holidays.home == []
        assert [holiday.name for holiday in holidays.client] == ["Neujahr"]

    def test_a_server_error_counts_as_an_outage(self) -> None:
        self.publisher.fails(HOLIDAY_API, times=8)

        with self.assertLogs("wad.services", "WARNING"):
            assert contract_holidays(self.contract).stale

        assert self._asked() == ["2075/NL"]

    def test_the_api_is_asked_again_a_minute_after_an_outage(self) -> None:
        self.publisher.fails(HOLIDAY_API, times=1)
        self.publisher.add_holiday("NL", datetime.date(2075, 1, 1))

        with self.assertLogs("wad.services", "WARNING"):
            get_holidays_for_years("NL", [2075])
        _, stale_at_once = get_holidays_for_years("NL", [2075])

        assert stale_at_once
        assert self._asked() == ["2075/NL"]

        with time_machine.travel(timezone.now() + datetime.timedelta(seconds=NOT_ANSWERING_SECONDS + 1)):
            holidays, stale = get_holidays_for_years("NL", [2075])

        assert not stale
        assert len(holidays) == 1
        assert self._asked() == ["2075/NL"]

    def test_a_year_refused_is_asked_for_once_beside_years_that_answer(self) -> None:
        """Refused whatever the country, so once for both, and the years the API covers are had in full."""
        self._covers_up_to_2076()

        with self.assertLogs("wad.services", "WARNING"):
            first = contract_holidays(self.contract)

        assert self._asked() == ["2075/NL", "2076/NL", "2077/NL", "2078/NL", "2075/CH", "2076/CH"]

        second = contract_holidays(self.contract)

        assert self._asked() == []
        for holidays in (first, second):
            assert holidays.stale
            assert [holiday.date.year for holiday in holidays.home] == [2075, 2076]
            assert [holiday.date.year for holiday in holidays.client] == [2075, 2076]

    def test_a_400_that_does_not_name_the_year_is_of_its_country_alone(self) -> None:
        self.publisher.answers_bad_request("NL", 2075)
        self.publisher.add_holiday("CH", datetime.date(2075, 1, 1), "Neujahr")

        with self.assertLogs("wad.services", "WARNING"):
            _, stale = get_holidays_for_years("NL", [2075])
        holidays, client_stale = get_holidays_for_years("CH", [2075])

        assert stale
        assert not client_stale
        assert [holiday.name for holiday in holidays] == ["Neujahr"]
        assert not holiday_year_refused(2075)

    def test_one_year_has_the_holidays_the_lists_beside_it_hold_for_it(self) -> None:
        """As the United States' New Year's Day of 2028 is observed on 31 December 2027, in the list for 2028."""
        observed = {"date": "2076-12-31", "localName": "New Year's Day"}
        for country in ("NL", "CH"):
            for year in (2075, 2076, 2077, 2078):
                self.publisher.add_country_year(country, year)
        self.publisher.answers_with("CH", 2077, [observed, {"date": "2077-07-05", "localName": "Independence Day"}])

        in_2076 = contract_holidays(self.contract, 2076)
        assert self._asked() == ["2076/NL", "2075/NL", "2077/NL", "2076/CH", "2075/CH", "2077/CH"]
        in_2077 = contract_holidays(self.contract, 2077)

        assert [holiday.name for holiday in in_2076.client] == ["New Year's Day"]
        assert [holiday.name for holiday in in_2077.client] == ["Independence Day"]

    def test_a_year_is_not_stale_for_one_beside_it_that_is_refused(self) -> None:
        self._covers_up_to_2076()

        with self.assertLogs("wad.services", "WARNING"):
            first = contract_holidays(self.contract, 2076)
        second = contract_holidays(self.contract, 2076)

        for holidays in (first, second):
            assert not holidays.stale
            assert len(holidays.home) == len(holidays.client) == 1

    def test_a_year_is_stale_for_one_beside_it_that_was_not_had(self) -> None:
        self._covers_up_to_2076()
        contract_holidays(self.contract, 2076)
        Holiday.objects.filter(year=2075).delete()
        self.publisher.unreachable(HOLIDAY_API)

        with self.assertLogs("wad.services", "WARNING"):
            holidays = contract_holidays(self.contract, 2076)

        assert holidays.stale
        assert len(holidays.home) == len(holidays.client) == 1

    def test_a_refused_year_is_asked_for_again_a_day_later(self) -> None:
        """The API moves its last year on, and the year it then covers is had."""
        self.publisher.refuses_years(2077)
        with self.assertLogs("wad.services", "WARNING"):
            get_holidays_for_years("NL", [2077])

        self.publisher.refuses_years()
        self.publisher.add_holiday("NL", datetime.date(2077, 1, 1), "Nieuwjaarsdag")

        with time_machine.travel(timezone.now() + datetime.timedelta(seconds=REFUSED_YEAR_SECONDS + 1)):
            holidays, stale = get_holidays_for_years("NL", [2077])

        assert not stale
        assert [holiday.name for holiday in holidays] == ["Nieuwjaarsdag"]


class GetOverlappingHolidaysTests(TestCase):
    def test_overlapping(self) -> None:
        now = timezone.now()
        home = [
            Holiday(
                date=datetime.date(2026, 1, 1),
                name="NY",
                country_code="NL",
                year=2026,
                fetched_at=now,
            ),
            Holiday(
                date=datetime.date(2026, 4, 27),
                name="KD",
                country_code="NL",
                year=2026,
                fetched_at=now,
            ),
        ]
        client = [
            Holiday(
                date=datetime.date(2026, 1, 1),
                name="NY",
                country_code="CH",
                year=2026,
                fetched_at=now,
            ),
            Holiday(
                date=datetime.date(2026, 8, 1),
                name="ND",
                country_code="CH",
                year=2026,
                fetched_at=now,
            ),
        ]
        overlap = get_overlapping_holidays(home, client)
        assert overlap == {datetime.date(2026, 1, 1)}

    def test_no_overlap(self) -> None:
        now = timezone.now()
        home = [
            Holiday(
                date=datetime.date(2026, 4, 27),
                name="KD",
                country_code="NL",
                year=2026,
                fetched_at=now,
            ),
        ]
        client = [
            Holiday(
                date=datetime.date(2026, 8, 1),
                name="ND",
                country_code="CH",
                year=2026,
                fetched_at=now,
            ),
        ]
        overlap = get_overlapping_holidays(home, client)
        assert overlap == set()


@pytest.mark.live
class PublishedHolidaysTests(TestCase):
    """The tests here that ask the holiday API itself.

    Every other test answers from the stand-in, which cannot notice that the feed changed
    shape, moved, or stopped carrying a day. A missing day is the failure that hides: the
    calendar still renders, the day cap still adds up, and a day nobody may bill silently
    becomes a working day.

    Christmas Eve is what it asserts, because it is the day most recently made a public
    holiday - Dz.U. 2024 poz. 1965, in force from 2025 - and so the one a stale feed is
    likeliest to be missing.
    """

    # None here, because the autouse fixture stands aside for a test marked live.
    publisher: Publisher | None

    def test_the_countries_with_holidays_published_are_the_ones_listed(self) -> None:
        """A country the feed starts publishing would otherwise go on reading as having none."""
        response = httpx.get("https://date.nager.at/api/v3/AvailableCountries", timeout=10)
        response.raise_for_status()

        assert {country["countryCode"] for country in response.json()} == HOLIDAY_COUNTRIES

    def test_the_published_feed_still_carries_the_polish_holidays(self) -> None:
        assert self.publisher is None, "Nothing was fetched, so this proves nothing."

        # The year being looked at, not a settled one. A past year is served from history and is
        # the least likely thing to change; the day that goes missing goes missing in the year the
        # calendar is rendering. Read here, on the real clock, rather than as the module loads on
        # the clock the run is held on, which a run started before New Year's midnight leaves
        # in the year before. Every assertion below holds for any year from 2025 on, which is
        # when Dz.U. 2024 poz. 1965 made Christmas Eve a public holiday.
        year = today_in_poland().year

        holidays, stale = get_holidays_for_years("PL", [year])
        dates = {holiday.date for holiday in holidays}

        assert not stale, "The feed could not be read, so what came back is the cache."
        assert datetime.date(year, 1, 1) in dates
        assert datetime.date(year, 12, 24) in dates, "Christmas Eve has been a holiday since 2025."
        assert datetime.date(year, 12, 25) in dates
