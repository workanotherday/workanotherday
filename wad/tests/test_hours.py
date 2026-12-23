"""A contract tracked in hours: its hours logged per day, its unit, its calendar and its invoices."""

from __future__ import annotations

import datetime
import decimal
import json
import re
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad.documents import records_html
from wad.models import Contract, Holiday, Invoice, InvoiceLine, LoggedHours, TimeOff, TimeUnit
from wad.templatetags.wad_filters import short_date
from wad.tests.clock import today_is
from wad.tests.factories import chosen_parties, make_contract, store_invoice
from wad.tests.http import HOLIDAY_API, holiday_entry

if TYPE_CHECKING:
    from wad.tests.http import Publisher

D = decimal.Decimal
YEAR = 2026

# A Monday in a month every test here can reach, and the Saturday of its week.
MONDAY = datetime.date(YEAR, 3, 9)
SATURDAY = datetime.date(YEAR, 3, 14)


class HoursTestCase(TestCase):
    """An account with one contract in hours and one in days, over the same year."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

        # Every year the contracts run through, and the one after, is known to the holiday API, which these tests
        # give holidays of their own.
        for country in ("PL", "NL", "CH"):
            for year in (YEAR, YEAR + 1):
                self.publisher.add_country_year(country, year)

        self.hourly = make_contract(
            self.user,
            name="Hourly",
            seller_country="PL",
            unit=TimeUnit.HOUR,
            max_hours_per_month=40,
            working_hours_per_day=8,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
            rate=D("95.00"),
            currency="CHF",
        )
        self.daily = make_contract(
            self.user,
            name="Daily",
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
        )

    def _log(self, day: datetime.date, hours: str, contract: Contract | None = None):  # noqa: ANN202
        url = reverse("log_hours", kwargs={"pk": (contract or self.hourly).pk, "date": day.isoformat()})
        return self.client.post(url, {"hours": hours})

    def _logged(self) -> dict[datetime.date, decimal.Decimal]:
        return dict(LoggedHours.objects.filter(contract=self.hourly).values_list("date", "hours"))


class LogHoursTests(HoursTestCase):
    def test_a_days_hours_are_kept_in_half_hours(self) -> None:
        response = self._log(MONDAY, "7.3")

        assert response.status_code == 200
        assert self._logged() == {MONDAY: D("7.5")}
        answered = json.loads(response.content)
        assert (answered["date"], answered["hours"]) == (MONDAY.isoformat(), "7.5")
        assert (answered["month"]["hours"], answered["month"]["hours_over_or_under"]) == ("7.5", "32.5")

    def test_a_days_hours_are_replaced(self) -> None:
        self._log(MONDAY, "8")
        self._log(MONDAY, "6,5")

        assert self._logged() == {MONDAY: D("6.5")}

    def test_a_weekend_is_logged_like_any_other_day(self) -> None:
        assert self._log(SATURDAY, "3").status_code == 200
        assert self._logged() == {SATURDAY: D("3")}

    def test_empty_or_zero_clears_the_day(self) -> None:
        for cleared in ("", "0"):
            with self.subTest(cleared=cleared):
                self._log(MONDAY, "8")

                response = self._log(MONDAY, cleared)

                assert response.status_code == 200
                assert json.loads(response.content)["hours"] is None
                assert self._logged() == {}

    def test_what_cannot_be_a_days_hours_is_refused_and_leaves_the_day_as_it_was(self) -> None:
        self._log(MONDAY, "8")

        for typed in ("eight", "-2", "24.5"):
            with self.subTest(typed=typed):
                response = self._log(MONDAY, typed)

                assert response.status_code == 400
                assert "error" in json.loads(response.content)
                assert self._logged() == {MONDAY: D("8")}

    def test_a_day_outside_the_term_is_refused(self) -> None:
        """The refusal names the day, as it is shown in a toast rather than beside it."""
        outside = datetime.date(YEAR + 1, 1, 4)

        response = self._log(outside, "8")

        assert response.status_code == 400
        assert json.loads(response.content)["error"] == f"{short_date(outside)}: Outside the contract's term."
        assert not LoggedHours.objects.exists()

    def test_hours_are_not_logged_on_a_contract_in_days(self) -> None:
        response = self._log(MONDAY, "8", contract=self.daily)

        assert response.status_code == 409
        assert not LoggedHours.objects.exists()

    def test_another_users_contract_is_not_found(self) -> None:
        self.client.force_login(User.objects.create_user(username="other"))

        assert self._log(MONDAY, "8").status_code == 404
        assert not LoggedHours.objects.exists()


class FillAndClearTests(HoursTestCase):
    def _fill(self, contract: Contract | None = None, month: int = 3):  # noqa: ANN202
        url = reverse("fill_hours", kwargs={"pk": (contract or self.hourly).pk, "year": YEAR, "month": month})
        return self.client.post(url)

    def _clear(self, contract: Contract | None = None, month: int = 3):  # noqa: ANN202
        url = reverse("clear_hours", kwargs={"pk": (contract or self.hourly).pk, "year": YEAR, "month": month})
        return self.client.post(url)

    def test_fill_logs_a_working_day_on_each_empty_weekday_up_to_today(self) -> None:
        """Past today, on a weekend, on either country's holiday or on a day already logged, nothing."""
        self.publisher.add_holiday("PL", datetime.date(YEAR, 3, 3))
        self.publisher.add_holiday("CH", datetime.date(YEAR, 3, 4))
        self._log(datetime.date(YEAR, 3, 5), "2")

        with today_is(datetime.date(YEAR, 3, 10)):
            response = self._fill()

        assert response.status_code == 200
        assert self._logged() == {
            datetime.date(YEAR, 3, 2): D("8"),
            datetime.date(YEAR, 3, 5): D("2"),
            datetime.date(YEAR, 3, 6): D("8"),
            datetime.date(YEAR, 3, 9): D("8"),
            datetime.date(YEAR, 3, 10): D("8"),
        }
        assert json.loads(response.content)["month"]["hours"] == "34.0"

    def test_fill_logs_a_regional_holiday_and_a_day_that_is_not_public(self) -> None:
        regional, observed, nationwide = (datetime.date(YEAR, 3, day) for day in (3, 4, 5))
        self.publisher.add_holiday("CH", regional, "Josefstag", ("CH-LU", "CH-UR"))
        self.publisher.add_holiday("CH", datetime.date(YEAR, 9, 10), "Genfer Bettag", ("CH-GE",))
        self.publisher.add_holiday("CH", observed, "Gedenktag", types=("Observance",))
        self.publisher.add_holiday("CH", nationwide, "Feiertag")

        with today_is(nationwide):
            page = self.client.get(reverse("calendar", kwargs={"pk": self.hourly.pk}), {"year": YEAR, "month": 3})
            assert self._fill().status_code == 200

        self.assertContains(page, 'data-client="Josefstag (regional)"')
        assert {regional, observed} <= self._logged().keys()
        assert nationwide not in self._logged()

    def _runs_on_with_a_holiday_in_the_next_year_s_list(self) -> datetime.date:
        """The contract's next year too, whose Swiss list holds a holiday on 31 December of this one."""
        self.hourly.end_date = datetime.date(YEAR + 1, 12, 31)
        self.hourly.save()
        observed = datetime.date(YEAR, 12, 31)
        self.publisher.add_country_year("PL", YEAR + 1)
        self.publisher.answers_with("CH", YEAR + 1, [holiday_entry(observed, "Neujahr")])

        return observed

    def test_fill_passes_over_a_holiday_in_the_next_year_s_list(self) -> None:
        observed = self._runs_on_with_a_holiday_in_the_next_year_s_list()

        with today_is(observed):
            assert self._fill(month=12).status_code == 200

        assert datetime.date(YEAR, 12, 30) in self._logged()
        assert observed not in self._logged()

    def test_fill_is_refused_without_the_year_s_own_list(self) -> None:
        """A holiday the next year's list holds does not stand for it."""
        observed = self._runs_on_with_a_holiday_in_the_next_year_s_list()
        self.publisher.answers_with("CH", YEAR, {"not": "a list"})

        with today_is(observed), self.assertLogs("wad.services", "WARNING"):
            assert self._fill(month=12).status_code == 503

        assert not LoggedHours.objects.exists()

    def test_december_is_not_filled_without_the_next_year_s_list(self) -> None:
        """It can hold a day of December, and only of December: the months before it are filled."""
        observed = self._runs_on_with_a_holiday_in_the_next_year_s_list()
        self.publisher.answers_with("CH", YEAR + 1, {"not": "a list"})

        with today_is(observed), self.assertLogs("wad.services", "WARNING"):
            december = self._fill(month=12)
            november = self._fill(month=11)

        assert december.status_code == 503
        error = f"Holidays for Switzerland {YEAR + 1} are unavailable. Try again later."
        assert json.loads(december.content)["error"] == error
        assert november.status_code == 200
        assert {day.month for day in self._logged()} == {11}

    def test_clear_takes_every_hour_of_the_month_and_none_of_another(self) -> None:
        self._log(MONDAY, "8")
        self._log(SATURDAY, "2")
        self._log(datetime.date(YEAR, 4, 1), "8")

        response = self._clear()

        assert response.status_code == 200
        assert self._logged() == {datetime.date(YEAR, 4, 1): D("8")}
        assert json.loads(response.content)["month"]["hours"] == "0"

    def test_clear_keeps_the_hours_a_shortened_term_left_outside_it(self) -> None:
        """The month doesn't show them, and extending the contract again brings them back."""
        self._log(MONDAY, "8")
        self._log(SATURDAY, "2")
        Contract.objects.filter(pk=self.hourly.pk).update(end_date=MONDAY)

        assert self._clear().status_code == 200

        assert self._logged() == {SATURDAY: D("2")}

    def test_a_month_outside_the_term_is_not_found(self) -> None:
        assert self._fill(month=13).status_code == 404
        self.hourly.end_date = datetime.date(YEAR, 2, 28)
        self.hourly.save()

        assert self._fill().status_code == 404
        assert self._clear().status_code == 404

    def test_a_year_or_a_month_no_date_has_is_not_found(self) -> None:
        for year, month in ((0, 1), (10000, 1), (YEAR, 2**31)):
            with self.subTest(year=year, month=month):
                url = reverse("fill_hours", kwargs={"pk": self.hourly.pk, "year": year, "month": month})

                assert self.client.post(url).status_code == 404

    def test_nothing_is_filled_while_a_countrys_holidays_cannot_be_had(self) -> None:
        """Filled without them, a holiday would be logged as worked and stay so once they are back."""
        self.publisher.unreachable(HOLIDAY_API)
        Holiday.objects.all().delete()

        with today_is(datetime.date(YEAR, 3, 10)), self.assertLogs("wad.services", "WARNING") as logged:
            response = self._fill()

        assert response.status_code == 503
        assert json.loads(response.content)["error"] == "Holidays for Poland 2026 are unavailable. Try again later."
        assert "Could not refresh holidays for PL 2026" in logged.output[0]
        assert not LoggedHours.objects.exists()

    def test_neither_is_done_to_a_contract_in_days(self) -> None:
        assert self._fill(contract=self.daily).status_code == 409
        assert self._clear(contract=self.daily).status_code == 409


class NoDaysOffInHoursTests(HoursTestCase):
    """Every way of booking a day off refuses a contract in hours, which has none."""

    def test_booking_a_day_off_is_refused(self) -> None:
        for url in (
            reverse("toggle_day", kwargs={"pk": self.hourly.pk, "date": MONDAY.isoformat()}),
            reverse("toggle_day_portion", kwargs={"pk": self.hourly.pk, "date": MONDAY.isoformat(), "portion": "full"}),
            reverse("bulk_book", kwargs={"pk": self.hourly.pk}),
            reverse("clear_time_off", kwargs={"pk": self.hourly.pk}),
        ):
            with self.subTest(url=url):
                assert self.client.post(url, {"mode": "union"}).status_code == 409

        assert not TimeOff.objects.exists()


class UnitTests(HoursTestCase):
    """The unit is chosen on the contract's forms, and fixed once anything is recorded on it."""

    def _form(self, **fields: str) -> dict[str, str]:
        return {
            "name": "New",
            **chosen_parties(self.user, "NL", "CH"),
            "start_date": f"{YEAR}-01-01",
            "end_date": f"{YEAR}-12-31",
            "working_hours_per_day": "8",
            **fields,
        }

    def _edit(self, contract: Contract, **fields: str):  # noqa: ANN202
        return self.client.post(
            reverse("contract_settings", kwargs={"pk": contract.pk}), self._form(name=contract.name, **fields)
        )

    def test_a_contract_in_hours_keeps_only_the_cap_in_hours(self) -> None:
        self.client.post(
            reverse("contract_create"),
            self._form(unit="hour", max_working_days="200", max_hours_per_month="120"),
        )

        contract = Contract.objects.get(name="New")
        assert contract.unit == TimeUnit.HOUR
        assert (contract.max_working_days, contract.max_hours_per_month) == (None, 120)

    def test_a_contract_in_days_keeps_only_the_cap_in_days(self) -> None:
        self.client.post(reverse("contract_create"), self._form(max_working_days="200", max_hours_per_month="120"))

        contract = Contract.objects.get(name="New")
        assert contract.unit == TimeUnit.DAY
        assert (contract.max_working_days, contract.max_hours_per_month) == (200, None)

    def test_a_cap_in_hours_that_a_month_cannot_hold_is_refused(self) -> None:
        for given, error in (
            ("0", "Hours a month must be a whole number above 0."),
            ("745", "Hours a month must be at most 744."),
            ("many", "Hours a month must be a whole number above 0."),
        ):
            with self.subTest(given=given):
                response = self.client.post(
                    reverse("contract_create"), self._form(unit="hour", max_hours_per_month=given)
                )

                self.assertContains(response, error)
                assert not Contract.objects.filter(name="New").exists()

    def test_an_unknown_unit_is_refused(self) -> None:
        response = self.client.post(reverse("contract_create"), self._form(unit="week"))

        self.assertContains(response, "Choose days, hours or not tracked.")
        assert not Contract.objects.filter(name="New").exists()

    def test_the_rate_is_named_by_the_unit(self) -> None:
        response = self.client.post(
            reverse("contract_create"), self._form(unit="hour", invoicing_enabled="1", rate="0", currency="EUR")
        )

        self.assertContains(response, "Hourly rate must be a number above 0.")

    def test_a_rate_in_scientific_notation_is_refused(self) -> None:
        response = self.client.post(
            reverse("contract_create"), self._form(unit="hour", invoicing_enabled="1", rate="1e2", currency="EUR")
        )

        self.assertContains(response, "Hourly rate must be a number above 0.")

    def test_the_unit_changes_while_nothing_is_recorded(self) -> None:
        response = self._edit(self.daily, unit="hour")

        assert response.status_code == 302
        self.daily.refresh_from_db()
        assert self.daily.unit == TimeUnit.HOUR

    def test_the_unit_is_fixed_once_a_day_off_is_booked_or_an_hour_logged(self) -> None:
        TimeOff.objects.create(contract=self.daily, date=MONDAY, hours=8)
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("8"))

        for contract, other in ((self.daily, "hour"), (self.hourly, "day")):
            with self.subTest(contract=contract.name):
                response = self._edit(contract, unit=other)

                self.assertContains(
                    response, "You can&#x27;t switch between days and hours once time or invoices are recorded."
                )
                unit = contract.unit
                contract.refresh_from_db()
                assert contract.unit == unit

    def test_a_unit_that_cannot_change_is_checked_as_the_unit_kept(self) -> None:
        """A form sent from before anything was recorded comes back in the unit kept, so only that
        unit's fields are asked for: a contract in hours shows no cap in days."""
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("8"))

        response = self._edit(self.hourly, unit="day", max_working_days="-1")

        assert response.context["errors"] == {
            "unit": "You can't switch between days and hours once time or invoices are recorded."
        }

    def test_the_unit_is_fixed_once_an_invoice_is_drawn_up(self) -> None:
        """Its lines count days, which the months would read as hours after a change, or the reverse."""
        self.publisher.add_rate("CHF", datetime.date(YEAR, 3, 30), "4.0000")
        store_invoice(self.daily, month=datetime.date(YEAR, 3, 1))

        response = self._edit(self.daily, unit="hour")

        self.assertContains(
            response, "You can&#x27;t switch between days and hours once time or invoices are recorded."
        )
        self.daily.refresh_from_db()
        assert self.daily.unit == TimeUnit.DAY

    def test_a_form_refused_for_another_unit_shows_the_stored_one(self) -> None:
        """The choice is greyed, and sends nothing when saved again, so it shows what is kept."""
        TimeOff.objects.create(contract=self.daily, date=MONDAY, hours=8)

        response = self._edit(self.daily, unit="hour")

        page = response.content.decode()
        assert '<input type="hidden" id="unit-value" name="unit" value="day" disabled>' in page
        assert '<button type="button" data-value="day" aria-current="true">Days</button>' in page
        assert (
            '<button type="button" data-value="hour" aria-current="false" disabled aria-disabled="true">Hours</button>'
            in page
        )

    def test_a_form_with_the_unit_greyed_keeps_the_contracts(self) -> None:
        """A disabled select sends nothing, which is no change of unit."""
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("8"))

        response = self.client.get(reverse("contract_settings", kwargs={"pk": self.hourly.pk}))
        self.assertContains(response, '<input type="hidden" id="unit-value" name="unit" value="hour" disabled>')
        self.assertContains(response, "Hours are logged on this contract.")
        self.assertContains(response, '<span data-unit="hour">Hourly rate</span>')

        assert self._edit(self.hourly, max_hours_per_month="60").status_code == 302
        self.hourly.refresh_from_db()
        assert (self.hourly.unit, self.hourly.max_hours_per_month) == (TimeUnit.HOUR, 60)

    def test_the_hours_in_a_working_day_are_fixed_once_a_day_off_is_booked(self) -> None:
        """A day off is stored in hours, so another length of day would change how long it counts."""
        TimeOff.objects.create(contract=self.daily, date=MONDAY, hours=8)

        response = self._edit(self.daily, working_hours_per_day="4")

        assert response.context["errors"] == {
            "working_hours_per_day": "You can't change this once a day off is booked."
        }
        field = re.search(r'<input type="number" id="working_hours_per_day"[^>]*>', response.content.decode())
        assert field is not None
        assert 'value="8"' in field.group()
        assert " disabled" in field.group()
        self.daily.refresh_from_db()
        assert self.daily.working_hours_per_day == 8

    def test_a_form_with_the_hours_in_a_working_day_greyed_keeps_the_contracts(self) -> None:
        Contract.objects.filter(pk=self.daily.pk).update(working_hours_per_day=6)
        TimeOff.objects.create(contract=self.daily, date=MONDAY, hours=6)
        fields = self._form(name="Renamed")
        del fields["working_hours_per_day"]

        response = self.client.post(reverse("contract_settings", kwargs={"pk": self.daily.pk}), fields)

        assert response.status_code == 302
        self.daily.refresh_from_db()
        assert (self.daily.name, self.daily.working_hours_per_day) == ("Renamed", 6)

    def test_the_hours_in_a_working_day_change_while_no_day_off_is_booked(self) -> None:
        """On a contract in hours always: what is logged is the hours themselves."""
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("8"))

        for contract in (self.daily, self.hourly):
            with self.subTest(contract=contract.name):
                assert self._edit(contract, working_hours_per_day="6").status_code == 302
                contract.refresh_from_db()
                assert contract.working_hours_per_day == 6

        assert LoggedHours.objects.get().hours == 8

    JANUARY_ENDS = datetime.date(YEAR, 1, 31)

    def _record_after_the_end(self) -> None:
        """A day and a half off, and nine and a half hours, left after a term shortened to January."""
        for day, off, worked in ((MONDAY, 8, "8"), (SATURDAY, 4, "1.5")):
            TimeOff.objects.update_or_create(contract=self.daily, date=day, defaults={"hours": off})
            LoggedHours.objects.update_or_create(contract=self.hourly, date=day, defaults={"hours": D(worked)})
        Contract.objects.filter(pk__in=(self.daily.pk, self.hourly.pk)).update(
            end_date=self.JANUARY_ENDS, working_hours_per_day=8
        )

    def test_a_change_deletes_what_is_outside_the_term_only_once_the_form_has_named_it(self) -> None:
        """Extending the term again would bring it back in the wrong unit or length of day, so it
        goes. A form that named nothing, opened before the term was shortened, is turned back."""
        between = f"outside the contract's dates, between {short_date(MONDAY)} and {short_date(SATURDAY)}."
        days, hours = f"This change deletes 1.5 days off {between}", f"This change deletes 9.5 hours logged {between}"

        for contract, field, value, named in (
            (self.daily, "working_hours_per_day", "4", days),
            (self.daily, "unit", "hour", days),
            (self.hourly, "unit", "day", hours),
        ):
            with self.subTest(contract=contract.name, field=field):
                self._record_after_the_end()
                records = contract.logged_hours if contract == self.hourly else contract.time_off
                change = {"end_date": self.JANUARY_ENDS.isoformat(), field: value}

                refused = self._edit(contract, **change)

                assert refused.context["errors"] == {field: f"{named} Save again to confirm."}
                assert refused.context["deletes"] == named
                assert records.count() == 2

                assert self._edit(contract, **change, deletes=named).status_code == 302
                assert not records.exists()

    def test_any_other_change_keeps_what_is_outside_the_term(self) -> None:
        """The hours in a working day too, on a contract in hours: what is logged is the hours themselves."""
        self._record_after_the_end()

        for contract, change in (
            (self.daily, {"max_working_days": "200"}),
            (self.hourly, {"working_hours_per_day": "6"}),
        ):
            unit = contract.unit
            assert self._edit(contract, end_date=f"{YEAR}-02-01", unit=unit, **change).status_code == 302

        assert (self.daily.time_off.count(), self.hourly.logged_hours.count()) == (2, 2)


class CalendarTests(HoursTestCase):
    def test_the_calendar_of_a_contract_in_hours_shows_each_months_hours_and_books_nothing(self) -> None:
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("7.5"))
        for day in (1, 2, 3):
            LoggedHours.objects.create(contract=self.hourly, date=datetime.date(YEAR, 4, day), hours=D("15"))

        march = self.client.get(reverse("calendar", kwargs={"pk": self.hourly.pk}) + f"?year={YEAR}&month=3")
        april = self.client.get(reverse("calendar", kwargs={"pk": self.hourly.pk}) + f"?year={YEAR}&month=4")

        assert march.status_code == 200
        self.assertContains(march, "At most 40 hours a month")
        self.assertContains(march, "of 40 hours left in March")
        self.assertContains(april, "hours over the limit in April")
        self.assertContains(march, 'value="7.5"')
        for absent in ("bulk-book", "/toggle/", "Booked off"):
            self.assertNotContains(march, absent)

    def test_the_months_list_their_hours(self) -> None:
        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("7.5"))

        response = self.client.get(reverse("monthly_summary", kwargs={"pk": self.hourly.pk}))

        assert response.status_code == 200
        self.assertContains(response, "Hours: 7.5")
        self.assertNotContains(response, "Weekdays")


class InvoiceTests(HoursTestCase):
    """A month of a contract in hours is billed as its hours at the rate."""

    def setUp(self) -> None:
        super().setUp()

        # What NBP gives for the day before March's last, which the invoice's revenue is valued at.
        self.publisher.add_rate("CHF", datetime.date(YEAR, 3, 30), "4.0000")

        LoggedHours.objects.create(contract=self.hourly, date=MONDAY, hours=D("7.5"))
        LoggedHours.objects.create(contract=self.hourly, date=SATURDAY, hours=D("2"))

    def test_the_months_first_line_starts_from_its_hours_at_the_rate(self) -> None:
        """Create invoice draws up the month's draft, its first line the hours logged."""
        self.client.post(reverse("invoice_create", kwargs={"pk": self.hourly.pk, "year": YEAR, "month": 3}))

        (line,) = InvoiceLine.objects.filter(invoice__contract=self.hourly)
        assert (line.quantity, line.unit_net_price, line.unit) == (D("9.5"), D("95.00"), "hour")

    def test_its_lines_are_stored_in_hours(self) -> None:
        record = store_invoice(self.hourly, month=datetime.date(YEAR, 3, 1), lines=[("Consulting", D("9.5"), D("95"))])

        assert [line.unit for line in record.lines.all()] == ["hour"]

    def test_a_correction_keeps_the_unit_of_the_line_it_restates(self) -> None:
        """Read from the line corrected, which is the unit its quantity was counted in."""
        record = store_invoice(self.hourly, month=datetime.date(YEAR, 3, 1), lines=[("Consulting", D("9.5"), D("95"))])
        InvoiceLine.objects.filter(invoice=record).update(unit="day")
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        response = self.client.post(
            reverse("invoice_correct", kwargs={"pk": record.pk}),
            {
                "reason": "Hours corrected",
                "cause": "mistake",
                "position": ["1"],
                "description": ["Consulting"],
                "days": ["8"],
                "rate": ["95.00"],
            },
        )

        assert response.status_code == 302
        correction = record.corrections.get()
        assert [line.unit for line in correction.lines.all()] == ["day"]

    def test_the_work_record_lists_the_days_hours_are_logged_on(self) -> None:
        html = records_html(self.hourly, datetime.date(YEAR, 3, 1), datetime.date(YEAR, 3, 1))

        assert re.search(r"9 March 2026.*?7\.5", html, re.DOTALL)
        assert re.search(r"14 March 2026.*?Saturday.*?2", html, re.DOTALL)
        assert "2 days worked" in html
        assert "9.5" in html
