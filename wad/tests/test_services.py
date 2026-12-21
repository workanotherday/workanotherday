import datetime

import httpx
import pytest
from django.test import TestCase
from django.utils import timezone

from wad.calendar_utils import today_in_poland
from wad.models import Holiday
from wad.services import (
    HOLIDAY_COUNTRIES,
    get_holidays_for_years,
    get_overlapping_holidays,
)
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
