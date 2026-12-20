import datetime
import decimal
from types import SimpleNamespace
from unittest import TestCase

import pytest

from wad.calendar_utils import (
    HoursError,
    WorkedDay,
    compute_monthly_hours,
    compute_monthly_summary,
    compute_stats,
    days_in,
    get_month_calendar,
    get_weekdays_in_range,
    is_weekend,
    logged_days,
    month_hours,
    months_covered,
    parse_hours,
    worked_days,
    year_stats,
)

D = decimal.Decimal


class IsWeekendTests(TestCase):
    def test_saturday(self) -> None:
        assert is_weekend(datetime.date(2026, 4, 4))  # Saturday

    def test_sunday(self) -> None:
        assert is_weekend(datetime.date(2026, 4, 5))  # Sunday

    def test_monday(self) -> None:
        assert not is_weekend(datetime.date(2026, 4, 6))  # Monday

    def test_friday(self) -> None:
        assert not is_weekend(datetime.date(2026, 4, 3))  # Friday


class GetWeekdaysInRangeTests(TestCase):
    def test_full_week(self) -> None:
        # Mon Apr 6 to Fri Apr 10 = 5 weekdays
        assert get_weekdays_in_range(datetime.date(2026, 4, 6), datetime.date(2026, 4, 10)) == 5

    def test_includes_weekend(self) -> None:
        # Mon Apr 6 to Sun Apr 12 = 5 weekdays
        assert get_weekdays_in_range(datetime.date(2026, 4, 6), datetime.date(2026, 4, 12)) == 5

    def test_single_weekday(self) -> None:
        assert get_weekdays_in_range(datetime.date(2026, 4, 6), datetime.date(2026, 4, 6)) == 1

    def test_single_weekend_day(self) -> None:
        assert get_weekdays_in_range(datetime.date(2026, 4, 4), datetime.date(2026, 4, 4)) == 0

    def test_full_year_2026(self) -> None:
        # 2026: 365 days, 261 weekdays
        result = get_weekdays_in_range(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31))
        assert result == 261


class GetMonthCalendarTests(TestCase):
    def test_april_2026(self) -> None:
        weeks = get_month_calendar(2026, 4)
        # April 2026 starts on Wednesday (weekday 2)
        assert weeks[0][0] is None  # Monday slot is empty
        assert weeks[0][1] is None  # Tuesday slot is empty
        assert weeks[0][2] == datetime.date(2026, 4, 1)  # Wednesday = Apr 1

    def test_all_entries_are_date_or_none(self) -> None:
        weeks = get_month_calendar(2026, 1)
        for week in weeks:
            assert len(week) == 7
            for entry in week:
                assert entry is None or isinstance(entry, datetime.date)

    def test_no_dates_from_other_months(self) -> None:
        weeks = get_month_calendar(2026, 4)
        for week in weeks:
            for entry in week:
                if entry is not None:
                    assert entry.month == 4

    def test_month_starting_on_monday(self) -> None:
        # June 2026 starts on Monday
        weeks = get_month_calendar(2026, 6)
        assert weeks[0][0] == datetime.date(2026, 6, 1)


class ComputeStatsTests(TestCase):
    def _make_contract(self, **kwargs: datetime.date | int | None) -> SimpleNamespace:
        defaults = {
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 12, 31),
            "max_working_days": 216,
            "working_hours_per_day": 8,
        }
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def _make_time_off(self, date: datetime.date, hours: int) -> SimpleNamespace:
        return SimpleNamespace(date=date, hours=hours)

    def _make_holiday(self, date: datetime.date) -> SimpleNamespace:
        return SimpleNamespace(date=date)

    def test_no_time_off(self) -> None:
        contract = self._make_contract()
        (stats,) = compute_stats(contract, [], [], [])
        assert stats["year"] == 2026
        assert stats["is_full_year"]
        assert stats["max_working_days"] == 216
        assert stats["total_weekdays"] == 261
        assert stats["time_off_days"] == 0
        assert stats["effective_working_days"] == 261
        assert stats["budget"] == 261 - 216  # 45
        assert stats["budget_remaining"] == 45

    def test_full_day_off(self) -> None:
        contract = self._make_contract()
        time_off = [self._make_time_off(datetime.date(2026, 3, 16), 8)]  # Monday
        (stats,) = compute_stats(contract, time_off, [], [])
        assert stats["time_off_days"] == 1.0
        assert stats["effective_working_days"] == 260
        assert stats["budget_used"] == 1.0
        assert stats["budget_remaining"] == 44

    def test_half_day_off(self) -> None:
        contract = self._make_contract()
        time_off = [self._make_time_off(datetime.date(2026, 3, 16), 4)]
        (stats,) = compute_stats(contract, time_off, [], [])
        assert stats["time_off_days"] == 0.5
        assert stats["effective_working_days"] == 260.5

    def test_days_over_or_under_counts_up_below_the_cap(self) -> None:
        """The difference is positive with days to spare and negative once the cap is passed."""
        (at_cap,) = compute_stats(
            self._make_contract(max_working_days=260),
            [self._make_time_off(datetime.date(2026, 3, 16), 8)],
            [],
            [],
        )
        assert at_cap["effective_working_days"] == 260
        assert at_cap["days_over_or_under"] == 0

        (over,) = compute_stats(self._make_contract(max_working_days=250), [], [], [])
        assert over["days_over_or_under"] == -11

    def test_one_year_reads_as_it_does_among_them_all(self) -> None:
        """A page that needs one year of the term counts it as the whole term's stats do."""
        contract = self._make_contract(start_date=datetime.date(2025, 6, 15), end_date=datetime.date(2027, 6, 30))
        time_off = [self._make_time_off(datetime.date(2026, 3, 16), 8)]

        every = compute_stats(contract, time_off, [], [])

        for each in every:
            assert year_stats(contract, each["year"], time_off, [], []) == each

    def test_a_term_running_to_the_last_day_there_is_is_counted(self) -> None:
        """December 9999 is the last month a date can name, so counting stops at it."""
        contract = self._make_contract(start_date=datetime.date(9999, 1, 1), end_date=datetime.date(9999, 12, 31))

        stats = year_stats(contract, 9999, [], [], [])

        assert stats["max_working_days"] == 216
        assert months_covered(datetime.date(9999, 7, 1), datetime.date(9999, 12, 31)) == 6

    def test_partial_year_prorates_the_cap(self) -> None:
        """A term covering part of a year is measured against that part of the annual cap."""
        contract = self._make_contract(
            start_date=datetime.date(2026, 2, 1),
            end_date=datetime.date(2026, 6, 30),
        )
        (stats,) = compute_stats(contract, [], [], [])
        assert not stats["is_full_year"]
        assert stats["total_weekdays"] == 107
        # Feb 1 to Jun 30 is 5 of 12 months: 216 * 5 // 12
        assert stats["max_working_days"] == 90
        assert stats["budget"] == 107 - 90

    def test_two_year_contract_is_counted_per_year(self) -> None:
        """Each calendar year carries its own pro-rated cap, weekdays and days off."""
        contract = self._make_contract(
            start_date=datetime.date(2026, 10, 1),
            end_date=datetime.date(2027, 6, 30),
        )
        time_off = [
            self._make_time_off(datetime.date(2026, 10, 1), 8),
            self._make_time_off(datetime.date(2027, 1, 4), 8),
            self._make_time_off(datetime.date(2027, 1, 5), 4),
        ]

        first, second = compute_stats(contract, time_off, [], [])

        assert (first["year"], second["year"]) == (2026, 2027)
        assert (first["period_start"], first["period_end"]) == (datetime.date(2026, 10, 1), datetime.date(2026, 12, 31))
        assert (second["period_start"], second["period_end"]) == (datetime.date(2027, 1, 1), datetime.date(2027, 6, 30))
        # 3 of 12 months, then 6 of 12
        assert (first["max_working_days"], second["max_working_days"]) == (54, 108)
        assert (first["total_weekdays"], second["total_weekdays"]) == (66, 129)
        assert (first["time_off_days"], second["time_off_days"]) == (1.0, 1.5)

    def test_month_shares_reconstruct_the_annual_cap(self) -> None:
        """A year broken on month boundaries loses nothing to the split.

        Counting months is what buys this: 216 over twelve of them divides exactly, so the
        shares of a term straddling a year boundary, and of two contracts splitting one year,
        both add back up to the annual figure.
        """
        straddling = self._make_contract(
            start_date=datetime.date(2026, 2, 1),
            end_date=datetime.date(2027, 1, 31),
        )
        first, second = compute_stats(straddling, [], [], [])
        caps = [first["max_working_days"], second["max_working_days"]]
        assert caps == [198, 18]
        assert sum(cap or 0 for cap in caps) == 216

        handover = [
            self._make_contract(start_date=datetime.date(2026, 2, 1), end_date=datetime.date(2026, 6, 30)),
            self._make_contract(start_date=datetime.date(2026, 7, 1), end_date=datetime.date(2026, 12, 31)),
        ]
        caps = [compute_stats(c, [], [], [])[0]["max_working_days"] for c in handover]
        assert caps == [90, 108]
        assert sum(cap or 0 for cap in caps) == 198  # February to December, the same share the straddling term gets

    def test_leap_year_does_not_change_the_share(self) -> None:
        """Months are counted, so February's length does not move the cap."""
        leap = self._make_contract(
            start_date=datetime.date(2028, 1, 1),
            end_date=datetime.date(2028, 6, 30),
        )
        common = self._make_contract(
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 6, 30),
        )
        # Six of twelve months either way: 216 * 6 // 12
        assert compute_stats(leap, [], [], [])[0]["max_working_days"] == 108
        assert compute_stats(common, [], [], [])[0]["max_working_days"] == 108

    def test_partial_month_counts_as_its_own_fraction(self) -> None:
        """A term starting mid-month is not rounded up to the whole of that month."""
        contract = self._make_contract(
            start_date=datetime.date(2026, 4, 15),
            end_date=datetime.date(2026, 9, 30),
        )
        (stats,) = compute_stats(contract, [], [], [])
        # 16 of April's 30 days, then five whole months: 216 * (83/15) // 12
        assert stats["max_working_days"] == 99

    def test_full_calendar_years_keep_the_whole_cap(self) -> None:
        contract = self._make_contract(
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2027, 12, 31),
        )
        first, second = compute_stats(contract, [], [], [])
        assert first["is_full_year"]
        assert second["is_full_year"]
        assert (first["max_working_days"], second["max_working_days"]) == (216, 216)

    def test_holidays_are_counted_in_the_year_they_fall_in(self) -> None:
        contract = self._make_contract(
            start_date=datetime.date(2026, 10, 1),
            end_date=datetime.date(2027, 6, 30),
        )
        home = [
            self._make_holiday(datetime.date(2026, 11, 11)),  # Wednesday
            self._make_holiday(datetime.date(2027, 1, 1)),  # Friday
        ]

        first, second = compute_stats(contract, [], home, [])

        assert first["home_holidays_on_weekdays"] == 1
        assert second["home_holidays_on_weekdays"] == 1

    def test_holidays_on_weekdays(self) -> None:
        contract = self._make_contract()
        home = [
            self._make_holiday(datetime.date(2026, 4, 27)),  # Monday (King's Day)
            self._make_holiday(datetime.date(2026, 4, 5)),  # Sunday (Easter)
        ]
        client = [
            self._make_holiday(datetime.date(2026, 4, 27)),  # Same day (overlapping)
            self._make_holiday(datetime.date(2026, 8, 1)),  # Saturday (Swiss National Day)
        ]
        (stats,) = compute_stats(contract, [], home, client)
        assert stats["home_holidays_on_weekdays"] == 1  # Only Mon counts
        assert stats["client_holidays_on_weekdays"] == 1  # Only Mon counts
        assert stats["overlapping_holidays_on_weekdays"] == 1

    def test_no_cap_counts_the_days_and_leaves_what_a_cap_measures_empty(self) -> None:
        """A contract with no cap has its days counted as any other, and no limit or budget at all.

        Each figure that only means something against a cap is None rather than zero, which would
        read as a cap reached.
        """
        contract = self._make_contract(max_working_days=None, start_date=datetime.date(2026, 4, 1))
        time_off = [self._make_time_off(datetime.date(2026, 4, 6), 8)]

        (stats,) = compute_stats(contract, time_off, [], [])

        assert stats["total_weekdays"] == 197
        assert stats["time_off_days"] == 1.0
        assert stats["budget_used"] == 1.0
        assert stats["effective_working_days"] == 196
        assert stats["max_working_days"] is None
        assert stats["days_over_or_under"] is None
        assert stats["budget"] is None
        assert stats["budget_remaining"] is None

    def test_custom_working_hours(self) -> None:
        contract = self._make_contract(working_hours_per_day=6)
        time_off = [self._make_time_off(datetime.date(2026, 3, 16), 3)]  # half day on 6h contract
        (stats,) = compute_stats(contract, time_off, [], [])
        assert stats["time_off_days"] == 0.5


class ComputeMonthlySummaryTests(TestCase):
    def _make_contract(self, **kwargs: datetime.date | int) -> SimpleNamespace:
        defaults = {
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 12, 31),
            "max_working_days": 216,
            "working_hours_per_day": 8,
        }
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def _make_time_off(self, date: datetime.date, hours: int) -> SimpleNamespace:
        return SimpleNamespace(date=date, hours=hours)

    def test_full_year(self) -> None:
        contract = self._make_contract()
        summary = compute_monthly_summary(contract, [])
        assert len(summary) == 12
        assert summary[0]["year"] == 2026
        assert summary[0]["month"] == 1
        # Jan 2026: 22 weekdays
        assert summary[0]["weekdays"] == 22
        assert summary[0]["net_working_days"] == 22
        total = sum(m["weekdays"] for m in summary)
        assert total == 261

    def test_partial_year_contract(self) -> None:
        contract = self._make_contract(
            start_date=datetime.date(2026, 10, 1),
            end_date=datetime.date(2027, 3, 31),
        )
        summary = compute_monthly_summary(contract, [])
        assert len(summary) == 6
        assert summary[0]["year"] == 2026
        assert summary[0]["month"] == 10
        assert summary[-1]["year"] == 2027
        assert summary[-1]["month"] == 3

    def test_mid_month_start(self) -> None:
        contract = self._make_contract(
            start_date=datetime.date(2026, 1, 15),  # Thursday
            end_date=datetime.date(2026, 1, 31),
        )
        summary = compute_monthly_summary(contract, [])
        assert len(summary) == 1
        # Jan 15-31, 2026: 12 weekdays (Thu-Fri, then 2 full weeks)
        assert summary[0]["weekdays"] == 12

    def test_with_time_off(self) -> None:
        contract = self._make_contract(
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 31),
        )
        time_off = [
            self._make_time_off(datetime.date(2026, 1, 5), 8),  # full day
            self._make_time_off(datetime.date(2026, 1, 6), 4),  # half day
        ]
        summary = compute_monthly_summary(contract, time_off)
        assert summary[0]["time_off_days"] == 1.5
        assert summary[0]["net_working_days"] == 22 - 1.5

    def test_time_off_outside_the_term_is_not_counted(self) -> None:
        """A month reports the days the year reports, so the two cannot disagree.

        Narrowing a contract's dates leaves its existing time off behind. Grouping by month
        alone would let a day the yearly stats no longer count still show against its month.
        """
        contract = self._make_contract(
            start_date=datetime.date(2026, 1, 15),
            end_date=datetime.date(2026, 1, 31),
        )
        time_off = [
            self._make_time_off(datetime.date(2026, 1, 5), 8),  # before the term
            self._make_time_off(datetime.date(2026, 1, 20), 8),  # inside it
        ]

        summary = compute_monthly_summary(contract, time_off)

        assert len(summary) == 1
        assert summary[0]["time_off_days"] == 1.0
        assert summary[0]["net_working_days"] == 12 - 1.0


class WorkedDaysTests(TestCase):
    def _make_contract(self, **kwargs: datetime.date | int) -> SimpleNamespace:
        defaults = {
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 12, 31),
            "max_working_days": 216,
            "working_hours_per_day": 8,
        }
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def test_every_weekday_is_a_full_day_when_nothing_is_booked(self) -> None:
        days = worked_days(self._make_contract(), [], 2026, 4)

        # April 2026: 22 weekdays, from Wednesday the 1st
        assert len(days) == 22
        assert days[0] == WorkedDay(date=datetime.date(2026, 4, 1), hours=8)
        assert all(not is_weekend(day.date) and day.hours == 8 for day in days)

    def test_time_off_takes_its_hours_and_a_full_day_off_leaves_the_day_out(self) -> None:
        time_off = [
            SimpleNamespace(date=datetime.date(2026, 4, 6), hours=8),
            SimpleNamespace(date=datetime.date(2026, 4, 7), hours=4),
        ]

        days = {day.date: day.hours for day in worked_days(self._make_contract(), time_off, 2026, 4)}

        assert datetime.date(2026, 4, 6) not in days
        assert days[datetime.date(2026, 4, 7)] == 4

    def test_only_the_days_inside_the_term_count(self) -> None:
        contract = self._make_contract(start_date=datetime.date(2026, 4, 15), end_date=datetime.date(2026, 4, 21))

        days = worked_days(contract, [], 2026, 4)

        assert [day.date.day for day in days] == [15, 16, 17, 20, 21]

    def test_the_days_add_up_to_the_month_s_net_working_days(self) -> None:
        contract = self._make_contract()
        time_off = [
            SimpleNamespace(date=datetime.date(2026, 4, 6), hours=8),
            SimpleNamespace(date=datetime.date(2026, 4, 7), hours=4),
        ]

        days = worked_days(contract, time_off, 2026, 4)
        april = compute_monthly_summary(contract, time_off)[3]

        assert sum(day.hours for day in days) / 8 == april["net_working_days"]

    def test_the_days_come_to_their_hours_in_full_days(self) -> None:
        contract = self._make_contract(working_hours_per_day=6)
        days = [WorkedDay(date=datetime.date(2026, 4, 1), hours=6), WorkedDay(date=datetime.date(2026, 4, 2), hours=3)]

        assert days_in(contract, days) == 1.5


class ParseHoursTests(TestCase):
    def test_hours_are_kept_in_half_hours(self) -> None:
        """Rounded to the nearest half hour, a quarter going up, and raised to half an hour at least."""
        for typed, kept in (
            ("8", D("8")),
            ("7.5", D("7.5")),
            ("7.2", D("7")),
            ("7.3", D("7.5")),
            ("7.25", D("7.5")),
            ("7.75", D("8")),
            ("0.1", D("0.5")),
            ("0.24", D("0.5")),
            ("24", D("24")),
            (" 6 ", D("6")),
        ):
            with self.subTest(typed=typed):
                assert parse_hours(typed) == kept

    def test_a_comma_is_a_decimal_point(self) -> None:
        assert parse_hours("7,5") == D("7.5")

    def test_empty_or_zero_is_no_hours(self) -> None:
        for typed in ("", "   ", "0", "0.0", "-0"):
            with self.subTest(typed=typed):
                assert parse_hours(typed) is None

    def test_what_cannot_be_a_days_hours_is_refused(self) -> None:
        """Text, a negative and more than a day holds are typos, not figures to round into some other."""
        for typed in ("eight", "-1", "-0.1", "24.1", "25", "NaN", "Infinity", "1e400", "1e1", "7.5h"):
            with self.subTest(typed=typed), pytest.raises(HoursError):
                parse_hours(typed)


class ComputeMonthlyHoursTests(TestCase):
    def _contract(self, **fields: object) -> SimpleNamespace:
        defaults: dict[str, object] = {
            "start_date": datetime.date(2026, 3, 16),
            "end_date": datetime.date(2026, 5, 15),
            "max_hours_per_month": 120,
        }
        return SimpleNamespace(**(defaults | fields))

    def test_each_month_of_the_term_sums_its_hours_against_the_cap(self) -> None:
        logged = [
            SimpleNamespace(date=datetime.date(2026, 3, 16), hours=D("8")),
            SimpleNamespace(date=datetime.date(2026, 3, 21), hours=D("2.5")),  # a Saturday
            SimpleNamespace(date=datetime.date(2026, 4, 1), hours=D("125")),
        ]

        march, april, may = compute_monthly_hours(self._contract(), logged)

        assert (march["year"], march["month"], march["hours"]) == (2026, 3, D("10.5"))
        assert march["hours_over_or_under"] == D("109.5")
        assert april["hours"] == D("125")
        assert april["hours_over_or_under"] == D("-5")
        assert (may["month"], may["hours"], may["max_hours_per_month"]) == (5, D("0"), 120)

    def test_hours_outside_the_term_are_not_counted(self) -> None:
        logged = [
            SimpleNamespace(date=datetime.date(2026, 3, 13), hours=D("8")),
            SimpleNamespace(date=datetime.date(2026, 5, 18), hours=D("8")),
        ]

        assert [month["hours"] for month in compute_monthly_hours(self._contract(), logged)] == [D(0)] * 3

    def test_one_month_is_counted_as_the_whole_term_counts_it(self) -> None:
        logged = [
            SimpleNamespace(date=datetime.date(2026, 3, 13), hours=D("8")),  # before the term
            SimpleNamespace(date=datetime.date(2026, 3, 16), hours=D("8")),
            SimpleNamespace(date=datetime.date(2026, 3, 21), hours=D("2.5")),
            SimpleNamespace(date=datetime.date(2026, 4, 1), hours=D("8")),
        ]
        contract = self._contract()

        march = month_hours(contract, logged, 2026, 3)

        assert march == compute_monthly_hours(contract, logged)[0]
        assert march["hours"] == D("10.5")

    def test_no_cap_has_nothing_over_or_under(self) -> None:
        month, *_ = compute_monthly_hours(self._contract(max_hours_per_month=None), [])

        assert month["max_hours_per_month"] is None
        assert month["hours_over_or_under"] is None


class LoggedDaysTests(TestCase):
    def test_the_days_with_hours_in_the_month_and_the_term_weekends_included(self) -> None:
        contract = SimpleNamespace(start_date=datetime.date(2026, 4, 2), end_date=datetime.date(2026, 12, 31))
        logged = [
            SimpleNamespace(date=datetime.date(2026, 4, 4), hours=D("3")),  # a Saturday
            SimpleNamespace(date=datetime.date(2026, 4, 1), hours=D("8")),  # before the term
            SimpleNamespace(date=datetime.date(2026, 4, 2), hours=D("7.5")),
            SimpleNamespace(date=datetime.date(2026, 5, 4), hours=D("8")),  # another month
        ]

        days = logged_days(contract, logged, 2026, 4)

        assert days == [
            WorkedDay(date=datetime.date(2026, 4, 2), hours=D("7.5")),
            WorkedDay(date=datetime.date(2026, 4, 4), hours=D("3")),
        ]
