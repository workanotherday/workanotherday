"""A month's JPK_V7M and VAT to pay as dates: on the month itself (`obligations.Month.deadlines`), and
wherever a month's dates are shown - the dashboard, the bell and the reminder emails, the calendar
feed and the MCP tools.

The month is November 2026, the first of an active VAT payer's, with one purchase not deducted:
1 000.00 PLN, so 230 to pay. Both are due on 28 December, moved off the holidays and the weekend.
"""

from __future__ import annotations

import datetime
import decimal
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from wad import dashboard, ical, notifications, obligations, vat_payments
from wad.mcp import tools
from wad.models import EmailReminders
from wad.tests.clock import today_is
from wad.tests.test_vat import NOVEMBER, VatTestCase

D = decimal.Decimal
JPK_V7M = obligations.DeadlineKind.JPK_V7M
VAT = obligations.DeadlineKind.VAT

CHRISTMAS = {datetime.date(2026, 12, 25), datetime.date(2026, 12, 26)}
DUE = datetime.date(2026, 12, 28)
PAID_ON = datetime.date(2026, 12, 18)

# In December, before the dates; and the next month, after them.
SOON = datetime.date(2026, 12, 22)
LATE = datetime.date(2027, 1, 12)


class VatDeadlineTestCase(VatTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._purchase("1000.00", deduct=False)

    def _pays(self, amount: str | None = None) -> None:
        owing = vat_payments.year_owed(self.seller, 2026, set(), LATE)[NOVEMBER]
        vat_payments.record(self.seller, owing, PAID_ON.isoformat(), amount)

    def _corrected(self, pln: str = "100.00") -> None:
        """A purchase found once the month is filed."""
        self._purchase(pln, deduct=False)


class MonthTests(VatDeadlineTestCase):
    def _months(self, today: datetime.date = LATE, year: int = 2026) -> dict[int, obligations.Month]:
        schedule = obligations.schedule(self.seller, year, CHRISTMAS, today=today)

        return {month.month: month for month in schedule.months}

    def _november(self, today: datetime.date = LATE) -> dict[obligations.DeadlineKind | None, obligations.Deadline]:
        return {each.kind: each for each in self._months(today)[NOVEMBER].deadlines}

    def test_a_month_has_both_dates_on_the_25th_moved_off_the_holidays(self) -> None:
        found = self._november()

        assert [each.what for each in found.values()] == ["JPK_V7M for November 2026", "VAT for November 2026"]
        assert {each.on for each in found.values()} == {DUE}
        assert not any(each.is_settled or each.correction for each in found.values())
        assert (found[VAT].amount, found[VAT].paid, found[VAT].left) == (D(230), D(0), D(230))

    def test_they_leave_the_months_transfers_and_dra_alone(self) -> None:
        month = self._months()[NOVEMBER]

        assert len(month.obligations) == 2
        assert month.is_open == (month.is_payable or (month.owes_declaration and not month.is_declared))

    def test_filing_settles_the_one_and_paying_the_other(self) -> None:
        filed = self._filed()
        found = self._november()

        assert (found[JPK_V7M].settled_as, found[JPK_V7M].settled_on) == ("filed", filed.filed_on)
        assert not found[VAT].is_settled

        self._pays()
        found = self._november()

        assert (found[VAT].settled_as, found[VAT].settled_on, found[VAT].left) == ("paid", PAID_ON, D(0))

    def test_a_month_changed_since_it_was_filed_needs_its_correction(self) -> None:
        filed = self._filed()
        self._pays()
        self._corrected()

        found = self._november()

        assert found[JPK_V7M].what == "JPK_V7M correction for November 2026"
        assert found[JPK_V7M].corrects == str(filed.pk)
        assert not found[JPK_V7M].is_settled
        # Until the correction is filed, the month owes what its filed file states.
        assert found[VAT].is_settled

    def test_vat_paid_in_part_is_open_at_the_rest(self) -> None:
        self._pays("200.00")
        found = self._november()

        assert not found[VAT].is_settled
        assert (found[VAT].amount, found[VAT].paid, found[VAT].left) == (D(230), D(200), D(30))

    def test_a_month_owing_0_has_no_vat_date_unless_something_was_paid(self) -> None:
        self._pays()
        self.seller.purchases.all().delete()

        assert self._november()[VAT].is_settled

        self.seller.vat_payments.all().delete()

        assert list(self._november()) == [JPK_V7M]

    def test_an_amount_not_known_yet_is_left_out(self) -> None:
        self._purchase(None, deduct=False)
        found = self._november()

        assert not found[VAT].is_settled
        assert (found[VAT].amount, found[VAT].left) == (None, None)

    def test_only_an_active_vat_payers_months_from_the_registration_have_them(self) -> None:
        months = self._months(SOON)

        assert [number for number, month in months.items() if month.deadlines] == [11, 12]

        self._filed()
        self._seller(vat_registered_from=None)

        assert not any(month.deadlines for month in self._months(SOON).values())
        assert not vat_payments.owes(self.seller, 2026, LATE)

    def test_a_month_more_costs_no_query_more(self) -> None:
        def queries(today: datetime.date) -> int:
            with CaptureQueriesContext(connection) as captured:
                obligations.schedule(self.seller, 2027, CHRISTMAS, today=today)
            return len(captured)

        assert queries(datetime.date(2027, 1, 12)) == queries(datetime.date(2027, 11, 12))


class DashboardTests(VatDeadlineTestCase):
    def _dates(self, today: datetime.date) -> list[dashboard.DateDue]:
        taxes = dashboard.taxes_due(self.user, today)
        assert taxes is not None

        return [date for date in taxes.dates if date.what.startswith(("JPK_V7M", "VAT")) and "November" in date.what]

    def test_both_are_listed_once_the_month_is_over_and_late_after_their_date(self) -> None:
        assert self._dates(datetime.date(2026, 11, 30)) == []

        soon = self._dates(datetime.date(2026, 12, 1))
        assert [date.what for date in soon] == ["JPK_V7M for November 2026", "VAT for November 2026"]
        assert not any(date.late_days for date in soon)

        assert all(date.late_days for date in self._dates(LATE))

    def test_one_filed_or_paid_is_not_listed_and_a_correction_is_due_now(self) -> None:
        self._filed()
        assert [date.what for date in self._dates(LATE)] == ["VAT for November 2026"]

        self._pays()
        assert self._dates(LATE) == []

        self._corrected()
        (correction,) = self._dates(LATE)
        assert (correction.on, correction.due_now, correction.late_days) == (LATE, True, 0)

        page = " ".join(self.client.get(reverse("index")).content.decode().split())
        assert 'JPK_V7M correction for November 2026</span> <span class="text-subtle shrink-0">due now</span>' in page

    def test_a_year_with_either_left_stays_open(self) -> None:
        """Otherwise a year whose return is filed and months recorded is not read again, and they
        would vanish. The day after December's ryczałt is due, until when the year is open anyway."""
        today = datetime.date(2027, 1, 21)
        self._seller(vat_registered_from=datetime.date(2026, 12, 1))
        self.seller.purchases.all().delete()
        self._purchase("1000.00", 12, deduct=False)

        def is_open() -> bool:
            with mock.patch.object(dashboard, "_months_recorded", return_value=True):
                return 2026 in dashboard._open_years(self.seller, today, frozenset({2026}))

        with mock.patch.object(obligations, "owes_jpk_ewp", return_value=False):
            assert is_open()

            self._filed(12)
            assert is_open()

            owing = vat_payments.year_owed(self.seller, 2026, set(), today)[12]
            with today_is(today):
                vat_payments.record(self.seller, owing, today.isoformat())
            assert not is_open()


class NotificationTests(VatDeadlineTestCase):
    def _lines(self, today: datetime.date) -> list[notifications.Notification]:
        kinds = {notifications.Kind.JPK_V7M, notifications.Kind.VAT}

        return [
            each for each in notifications.current(self.user, today) if each.kind in kinds and "November" in each.title
        ]

    def test_each_is_a_line_from_five_days_before_its_date_and_late_after_it(self) -> None:
        """The bell reads the holidays kept, none in a test, so the date is the 25th itself."""
        due = datetime.date(2026, 12, 25)
        assert self._lines(due - datetime.timedelta(days=6)) == []

        month = f"{self.seller.pk}:2026-11"
        soon = self._lines(due - datetime.timedelta(days=5))
        assert [each.key for each in soon] == [f"jpk-v7m:{month}:soon", f"vat:{month}:soon"]
        assert {each.url for each in soon} == {f"/sellers/{self.seller.pk}/taxes/2026/vat/11/"}

        late = self._lines(due + datetime.timedelta(days=3))
        assert [each.key for each in late] == [f"jpk-v7m:{month}:late", f"vat:{month}:late"]
        assert {each.late_days for each in late} == {3}

    def test_one_filed_or_paid_is_no_line_and_a_correction_is_one_at_once(self) -> None:
        filed = self._filed()
        self._pays()
        assert self._lines(LATE) == []

        self._corrected()

        (correction,) = self._lines(LATE)
        assert correction.key == f"jpk-v7m:{self.seller.pk}:2026-11:correction-{filed.pk}"
        assert correction.due_now
        assert not correction.late_days

    def test_no_line_for_a_seller_no_longer_a_vat_payer(self) -> None:
        self._seller(vat_registered_from=None)

        assert self._lines(LATE) == []

    def test_the_reminder_email_lists_both_with_the_amount(self) -> None:
        choice = EmailReminders(user=self.user, tax_dates=True, overdue_invoices=False)

        found = notifications.reminders(self.user, SOON, choice, "https://example.com")

        lines = [each for each in dict(found.sections)["Taxes"] if "November 2026 due 25 December" in each.headline]
        assert [(each.headline, each.details) for each in lines] == [
            ("JPK_V7M for November 2026 due 25 December 2026", "Produce and file it from the month's VAT page."),
            ("VAT for November 2026 due 25 December 2026", "To pay: 230.00 PLN."),
        ]


class CalendarTests(VatDeadlineTestCase):
    @override_settings(CANONICAL_HOST="app.example.com")
    def _event(self, which: str, today: datetime.date = LATE) -> str:
        lines = ical._deadline_events(self.user, "https://example.com/", today)
        start = lines.index(f"UID:{self.seller.pk}-2026-11-{which}@app.example.com") - 1

        return "\n".join(lines[start : lines.index("END:VEVENT", start) + 1])

    def test_each_is_an_event_on_its_date_leading_to_the_months_vat_page(self) -> None:
        for which, title, note in (
            ("jpk-v7m", "JPK_V7M", "Produce and file it from the month's VAT page."),
            ("vat", "VAT", "To pay: 230.00 PLN."),
        ):
            event = self._event(which, SOON)

            assert "DTSTART;VALUE=DATE:20261225" in event
            assert f"SUMMARY:{self.seller.name} - {title} for November 2026" in event
            assert f"DESCRIPTION:{note}" in event
            assert f"URL:https://example.com/sellers/{self.seller.pk}/taxes/2026/vat/11/" in event

    def test_the_same_event_says_what_became_of_it(self) -> None:
        filed = self._filed()
        self._pays("200.00")

        assert f"DESCRIPTION:Filed {filed.filed_on:%-d %B %Y}." in self._event("jpk-v7m")
        assert "DESCRIPTION:Paid: 200.00 PLN. Still to pay: 30.00 PLN." in self._event("vat")

        self._pays()
        self._corrected()

        correction = self._event("jpk-v7m")
        assert "JPK_V7M correction for November 2026" in correction
        assert "DESCRIPTION:The month changed after it was filed. File a correction now." in correction
        assert "DESCRIPTION:Paid: 230.00 PLN." in self._event("vat")

    def test_an_amount_not_known_yet_says_so(self) -> None:
        self._pays("200.00")
        self._purchase(None, deduct=False)

        assert "DESCRIPTION:Paid: 200.00 PLN. What is left to pay is not known yet." in self._event("vat")

        self.seller.vat_payments.all().delete()

        assert "DESCRIPTION:The amount is not known yet." in self._event("vat")


class McpTests(VatDeadlineTestCase):
    def _stated(self, number: int = NOVEMBER) -> dict:
        """The month's fields, the same in both tools."""
        arguments = {"seller_id": str(self.seller.pk), "year": 2026}
        with today_is(LATE):
            monthly = {each["month"]: each for each in tools.list_deadlines(self.user, arguments)["monthly"]}
            month = tools.get_month(self.user, {**arguments, "month": number})

        fields = {name: value for name, value in month.items() if name.startswith(("jpk_v7m_", "vat_"))}
        fields = {name: value for name, value in fields.items() if not name.startswith("vat_ue_")}
        assert fields.items() <= monthly[number].items()

        return fields

    def _amounts(self) -> tuple[object, ...]:
        stated = self._stated()

        return tuple(stated[f"vat_{name}"] for name in ("to_pay", "paid", "left_to_pay", "paid_on"))

    def test_a_month_states_both(self) -> None:
        assert self._amounts() == (D(230), D(0), D(230), None)
        assert self._stated()["vat_due_on"] == self._stated()["jpk_v7m_due_on"] is not None

        filed = self._filed()
        self._pays("200.00")
        assert self._stated()["jpk_v7m_filed_on"] == filed.filed_on
        assert self._amounts() == (D(230), D(200), D(30), None)

        self._pays()
        self._corrected()
        assert self._amounts() == (D(230), D(230), D(0), PAID_ON)
        assert self._stated()["jpk_v7m_needs_correction"] is True

    def test_a_month_owing_0_and_one_not_known_yet_are_told_apart(self) -> None:
        self._purchase(None, deduct=False)
        stated = self._stated()
        assert (stated["vat_to_pay"], stated["vat_left_to_pay"]) == (None, None)
        assert stated["vat_due_on"] is not None

        self.seller.purchases.all().delete()
        stated = self._stated()
        assert (stated["vat_to_pay"], stated["vat_due_on"]) == (D(0), None)

    def test_a_month_corrected_to_0_once_paid_states_the_payment_and_no_date(self) -> None:
        self._pays()
        self.seller.purchases.all().delete()

        assert self._amounts() == (D(0), D(230), D(0), PAID_ON)
        assert self._stated()["vat_due_on"] is None

    def test_a_month_before_the_registration_states_neither(self) -> None:
        assert not any(self._stated(10).values())


class SaleInPolandTests(VatTestCase):
    """The same 230 to pay, of an invoice with VAT in place of the purchase."""

    def setUp(self) -> None:
        super().setUp()
        self._sale(("PL", "5261040828"), "1000.00")

    def test_its_vat_is_to_be_paid_wherever_a_month_is_shown(self) -> None:
        months = obligations.schedule(self.seller, 2026, CHRISTMAS, today=LATE).months
        [vat] = [each for each in months[NOVEMBER - 1].deadlines if each.kind is VAT]
        assert (vat.on, vat.left) == (DUE, D(230))

        taxes = dashboard.taxes_due(self.user, SOON)
        assert taxes is not None
        assert "VAT for November 2026" in [each.what for each in taxes.dates]

        assert notifications.Kind.VAT in {each.kind for each in notifications.current(self.user, SOON)}

        choice = EmailReminders(user=self.user, tax_dates=True, overdue_invoices=False)
        emailed = dict(notifications.reminders(self.user, SOON, choice, "https://example.com").sections)["Taxes"]
        assert ("VAT for November 2026 due 25 December 2026", "To pay: 230.00 PLN.") in [
            (each.headline, each.details) for each in emailed
        ]

        feed = "\n".join(ical._deadline_events(self.user, "https://example.com/", SOON))
        assert "VAT for November 2026\nDESCRIPTION:To pay: 230.00 PLN." in feed

        page = self.client.get(reverse("vat_month", kwargs={"pk": self.seller.pk, "year": 2026, "month": NOVEMBER}))
        assert 'data-copies="230.00"' in page.content.decode().split('id="vat-transfer-dialog"')[1]

        stated = tools.get_month(self.user, {"seller_id": str(self.seller.pk), "year": 2026, "month": NOVEMBER})
        assert stated["vat_left_to_pay"] == D(230)
