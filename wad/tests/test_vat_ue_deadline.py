"""A month's VAT-UE as a date: on the month itself (`obligations.Month.deadlines`), and wherever a
month's dates are shown - the dashboard, the bell and the reminder emails, the calendar feed and
the MCP tools.

The month is November of the year under test, billed to a German business. Its VAT-UE is due on 25
December, moved off the holidays and the weekend after it.
"""

from __future__ import annotations

import datetime
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from wad import dashboard, ical, notifications, obligations, vatue
from wad.mcp import tools
from wad.models import EmailReminders, VatUeReturn
from wad.tests.clock import today_is
from wad.tests.taxpayer import YEAR
from wad.tests.test_vatue import AUSTRIAN, GERMAN, NOVEMBER, VatUeTestCase

# 25 December is a holiday, as is the 26th, so the date moves to the next working day.
CHRISTMAS = {datetime.date(YEAR, 12, 25), datetime.date(YEAR, 12, 26)}
DUE = obligations.working_day(datetime.date(YEAR, 12, 25), CHRISTMAS)
# And its date by the holidays kept, none in a test, which the bell, its emails and the feed read:
# the 25th itself unless it falls on a weekend.
DUE_WITHOUT_HOLIDAYS = obligations.working_day(datetime.date(YEAR, 12, 25), set())

FILED_ON = datetime.date(YEAR, 12, 20)


class DeadlineTestCase(VatUeTestCase):
    def setUp(self) -> None:
        super().setUp()

        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

    def _november(self, today: datetime.date, holidays: set[datetime.date] = CHRISTMAS) -> obligations.Month:
        schedule = obligations.schedule(self.seller, YEAR, holidays, today=today)

        return next(month for month in schedule.months if month.month == NOVEMBER)

    def _file(self) -> VatUeReturn:
        """Record November as filed elsewhere, with the rows it has now."""
        return VatUeReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            month=NOVEMBER,
            state=VatUeReturn.State.FILED,
            filed_on=FILED_ON,
            rows=vatue.stored(vatue.month(self.seller, YEAR, NOVEMBER).rows),
        )


class MonthTests(DeadlineTestCase):
    def test_a_month_with_services_to_eu_businesses_files_a_vat_ue_on_the_25th(self) -> None:
        (deadline,) = self._november(datetime.date(YEAR, 12, 1)).deadlines

        assert deadline.kind is obligations.DeadlineKind.VAT_UE
        assert deadline.what == f"VAT-UE for November {YEAR}"
        assert deadline.on == DUE
        assert not deadline.is_settled
        assert not deadline.correction

    def test_a_month_without_them_files_none(self) -> None:
        schedule = obligations.schedule(self.seller, YEAR, CHRISTMAS, today=datetime.date(YEAR, 12, 1))

        assert all(not month.deadlines for month in schedule.months if month.month != NOVEMBER)

    def test_the_filed_return_settles_it(self) -> None:
        self._file()

        (deadline,) = self._november(datetime.date(YEAR, 12, 21)).deadlines

        assert deadline.settled_on == FILED_ON
        assert deadline.settled_as == "filed"

    def test_a_month_changed_since_it_was_filed_needs_its_vat_uek(self) -> None:
        self._file()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        (deadline,) = self._november(datetime.date(YEAR, 12, 21)).deadlines

        assert deadline.correction
        assert deadline.what == f"VAT-UEK for November {YEAR}"
        assert not deadline.is_settled

    def test_it_leaves_the_months_transfers_and_dra_alone(self) -> None:
        """A month's transfers are a pair, read by position, and what is open is theirs and the DRA's."""
        month = self._november(datetime.date(YEAR, 12, 1))

        assert len(month.obligations) == 2
        assert month.is_open == (month.is_payable or (month.owes_declaration and not month.is_declared))


class DashboardTests(DeadlineTestCase):
    def _dates(self, today: datetime.date) -> list[dashboard.DateDue]:
        taxes = dashboard.taxes_due(self.user, today)
        assert taxes is not None

        return [date for date in taxes.dates if "VAT-UE" in date.what]

    def test_it_is_listed_once_the_month_is_over_and_late_after_its_date(self) -> None:
        assert self._dates(datetime.date(YEAR, NOVEMBER, 30)) == []

        (soon,) = self._dates(datetime.date(YEAR, 12, 1))
        assert soon.what == f"VAT-UE for November {YEAR}"
        assert not soon.late_days

        (late,) = self._dates(datetime.date(YEAR + 1, 1, 10))
        assert late.late_days > 0

    def test_a_filed_one_is_not_listed_and_its_vat_uek_is_due_at_once(self) -> None:
        self._file()
        today = datetime.date(YEAR + 1, 2, 10)

        assert [date for date in self._dates(today) if not date.what.startswith("VAT-UEK")] == []

        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        (correction,) = self._dates(today)
        assert correction.what == f"VAT-UEK for November {YEAR}"
        assert correction.on == today
        assert correction.due_now
        assert not correction.late_days

    def test_a_vat_uek_is_due_now_on_the_dashboard(self) -> None:
        """Dated today only for the order: the line says now, not a date that moves on each day."""
        self._file()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        today = datetime.date(YEAR + 1, 2, 10)

        with today_is(today):
            page = " ".join(self.client.get(reverse("index")).content.decode().split())

        assert f'VAT-UEK for November {YEAR}</span> <span class="text-subtle shrink-0">due now</span>' in page
        assert f"{today:%-d %b %Y}" not in page

    def test_a_year_with_a_vat_ue_left_stays_open(self) -> None:
        """Otherwise a year whose return is filed, that owes no file and whose months are recorded is
        not read again, and a correction needed in it would vanish."""
        today = datetime.date(YEAR + 1, 6, 1)
        with (
            mock.patch.object(dashboard, "_months_recorded", return_value=True),
            mock.patch.object(obligations, "owes_jpk_ewp", return_value=False),
        ):
            assert YEAR in dashboard._open_years(self.seller, today, frozenset({YEAR}))

            self._file()

            assert YEAR not in dashboard._open_years(self.seller, today, frozenset({YEAR}))


class NotificationTests(DeadlineTestCase):
    def _lines(self, today: datetime.date) -> list[notifications.Notification]:
        return [each for each in notifications.current(self.user, today) if each.kind is notifications.Kind.VAT_UE]

    def test_it_is_a_line_from_five_days_before_its_date_and_late_after_it(self) -> None:
        due = DUE_WITHOUT_HOLIDAYS
        assert self._lines(due - datetime.timedelta(days=6)) == []

        (soon,) = self._lines(due - datetime.timedelta(days=5))
        assert soon.key == f"vat-ue:{self.seller.pk}:{YEAR}-11:soon"
        assert soon.title == f"VAT-UE for November {YEAR}"
        assert soon.due == due
        assert soon.url == f"/sellers/{self.seller.pk}/taxes/{YEAR}/vat-ue/11/"

        (late,) = self._lines(due + datetime.timedelta(days=3))
        assert late.key == f"vat-ue:{self.seller.pk}:{YEAR}-11:late"
        assert late.late_days == 3

    def test_a_filed_one_is_no_line_and_its_vat_uek_is_one_at_once(self) -> None:
        filed = self._file()
        today = datetime.date(YEAR + 1, 2, 10)

        assert self._lines(today) == []

        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        (correction,) = self._lines(today)
        assert correction.key == f"vat-ue:{self.seller.pk}:{YEAR}-11:correction-{filed.pk}"
        assert correction.title == f"VAT-UEK for November {YEAR}"
        assert correction.due == today
        assert not correction.late_days

    def test_a_vat_uek_is_due_now_on_the_bell_and_in_the_email(self) -> None:
        """Due at once, it has no date of its own: the line is listed on the day it is read, which
        the bell and the email say as now rather than as that day, a date that would move on with
        every day it stays unfiled."""
        self._file()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        today = datetime.date(YEAR + 1, 2, 10)
        self.client.force_login(self.user)

        with today_is(today):
            bell = " ".join(self.client.get(reverse("notifications")).content.decode().split())
        choice = EmailReminders(user=self.user, tax_dates=True, overdue_invoices=False)
        found = notifications.reminders(self.user, today, choice, "https://example.com")

        assert f"VAT-UEK for November {YEAR}</span>" in bell
        assert '<span class="block mt-0.5 text-xs text-subtle">Due now</span>' in bell
        (line,) = [each for each in dict(found.sections)["Taxes"] if "VAT-UEK" in each.headline]
        assert line.headline == f"VAT-UEK for November {YEAR} due now"
        assert line.subject == line.headline

    def test_a_second_vat_uek_is_a_line_of_its_own(self) -> None:
        """Once the first VAT-UEK is filed and the month changes again, the line is new, not the
        first one seen and emailed already."""
        self._file()
        today = datetime.date(YEAR + 1, 2, 10)
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        (first,) = self._lines(today)
        notifications.mark_seen(self.user, notifications.keys_of([first]), datetime.datetime.now(tz=datetime.UTC))

        self._file()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "50.00")

        (second,) = self._lines(today)
        assert second.key != first.key
        assert second.key in notifications.unread(self.user, [second])

    def test_the_reminder_email_lists_it_before_its_date(self) -> None:
        choice = EmailReminders(user=self.user, tax_dates=True, overdue_invoices=False)

        found = notifications.reminders(self.user, datetime.date(YEAR, 12, 22), choice, "https://example.com")

        (line,) = [each for each in dict(found.sections)["Taxes"] if "VAT-UE" in each.headline]
        assert line.headline == f"VAT-UE for November {YEAR} due {DUE_WITHOUT_HOLIDAYS:%-d %B %Y}"
        assert line.details == "Produce and file it from the month's VAT-UE page."
        assert line.url == f"https://example.com/sellers/{self.seller.pk}/taxes/{YEAR}/vat-ue/11/"


class CalendarTests(DeadlineTestCase):
    @override_settings(CANONICAL_HOST="app.example.com")
    def _event(self, today: datetime.date) -> str:
        lines = ical._deadline_events(self.user, "https://example.com/", today)
        uid = f"UID:{self.seller.pk}-{YEAR}-11-vat-ue@app.example.com"
        start = lines.index(uid) - 1

        return "\n".join(lines[start : lines.index("END:VEVENT", start) + 1])

    def test_it_is_an_event_on_its_date_leading_to_the_months_page(self) -> None:
        event = self._event(datetime.date(YEAR, 12, 1))

        assert f"DTSTART;VALUE=DATE:{DUE_WITHOUT_HOLIDAYS:%Y%m%d}" in event
        assert f"SUMMARY:Sarniecki Software - VAT-UE for November {YEAR}" in event
        assert "DESCRIPTION:Produce and file it from the month's VAT-UE page." in event
        assert f"URL:https://example.com/sellers/{self.seller.pk}/taxes/{YEAR}/vat-ue/11/" in event

    def test_the_same_event_says_it_was_filed_and_then_that_its_vat_uek_is_due(self) -> None:
        self._file()
        today = datetime.date(YEAR + 1, 2, 10)

        assert f"DESCRIPTION:Filed 20 December {YEAR}." in self._event(today)

        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        event = self._event(today)

        assert f"SUMMARY:Sarniecki Software - VAT-UEK for November {YEAR}" in event
        assert "DESCRIPTION:The month changed after it was filed. File the VAT-UEK now." in event


class McpTests(DeadlineTestCase):
    def test_the_months_state_their_vat_ue(self) -> None:
        self._file()
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")
        arguments = {"seller_id": str(self.seller.pk), "year": YEAR}

        monthly = {each["month"]: each for each in tools.list_deadlines(self.user, arguments)["monthly"]}
        month = tools.get_month(self.user, {**arguments, "month": NOVEMBER})

        for stated in (monthly[NOVEMBER], month):
            assert stated["vat_ue_due_on"] is not None
            assert stated["vat_ue_filed_on"] is None
            assert stated["vat_ue_needs_correction"] is True
        assert monthly[10]["vat_ue_due_on"] is None
        assert monthly[10]["vat_ue_needs_correction"] is False
