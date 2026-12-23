from __future__ import annotations

import datetime
import decimal
import re
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.models import User
from django.shortcuts import resolve_url
from django.test import TestCase, override_settings

from wad import ical, obligations
from wad.calendar_utils import today_in_poland
from wad.ical import (
    export_time_off,
    export_user_calendar,
)
from wad.models import (
    CalendarToken,
    Contract,
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    Seller,
    SocialContributionYear,
    TaxPayment,
    TaxReturn,
    TimeOff,
    generate_calendar_token,
    hash_token,
)
from wad.obligations import working_day
from wad.tests.clock import now_is, today_is
from wad.tests.factories import confirm_who_is_there, enter_revenue, make_contract
from wad.tests.taxpayer import YEAR
from wad.tests.test_obligations import ScheduleTestCase, enter_bases

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as Response

D = decimal.Decimal

# Where the feed says the application answers, which the dates in it are linked back to.
BASE_URL = "https://app.example.com/"


def _subscribed(user: User, **choices: bool) -> str:
    """Subscribe the account to its calendar as Settings does, and give the URL's token."""
    token = generate_calendar_token()
    CalendarToken.objects.create(user=user, token_hash=hash_token(token), **choices)

    return token


def _shown_token(response: Response) -> str:
    """The token of the calendar URL the page shows in the dialog it opens on."""
    body = response.content.decode()
    dialog = re.search(r'<dialog id="created-calendar-dialog".*?</dialog>', body, re.DOTALL)
    assert dialog is not None
    shown = re.search(r'data-copies="http://testserver/calendar/([a-z0-9]+)\.ics"', dialog.group())
    assert shown is not None

    return shown.group(1)


def _tag(body: str, marker: str) -> str:
    """The opening tag holding `marker`, so an attribute on it can be read."""
    start = body.rindex("<", 0, body.index(marker))

    return body[start : body.index(">", start)]


class ExportTimeOffTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_export_empty(self) -> None:
        result = export_time_off(self.contract, [])
        assert "BEGIN:VCALENDAR" in result
        assert "END:VCALENDAR" in result
        assert "BEGIN:VEVENT" not in result

    def test_export_full_day(self) -> None:
        entry = TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        result = export_time_off(self.contract, [entry])
        assert "DTSTART;VALUE=DATE:20260305" in result
        assert "X-WAD-HOURS:8" in result
        assert "SUMMARY:Time Off (8h)" in result

    def test_export_half_day(self) -> None:
        entry = TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=4)
        result = export_time_off(self.contract, [entry])
        assert "X-WAD-HOURS:4" in result
        assert "SUMMARY:Time Off (4h)" in result

    def test_export_multiple_sorted(self) -> None:
        e2 = TimeOff.objects.create(contract=self.contract, date="2026-06-01", hours=8)
        e1 = TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=4)
        result = export_time_off(self.contract, [e2, e1])
        # March should come before June
        pos_march = result.index("20260305")
        pos_june = result.index("20260601")
        assert pos_march < pos_june

    def test_export_has_calendar_name(self) -> None:
        result = export_time_off(self.contract, [])
        assert "X-WR-CALNAME:Acme 2026" in result

    def test_export_uses_crlf(self) -> None:
        result = export_time_off(self.contract, [])
        assert "\r\n" in result


class ExportViewTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_export_returns_ics_file(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        response = self.client.get(f"/contracts/{self.contract.pk}/export/")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/calendar; charset=utf-8"
        assert "attachment" in response["Content-Disposition"]
        assert ".ics" in response["Content-Disposition"]
        content = response.content.decode()
        assert "BEGIN:VCALENDAR" in content
        assert "X-WAD-HOURS:8" in content

    def test_a_day_off_after_a_shortened_end_is_left_out(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        TimeOff.objects.create(contract=self.contract, date="2026-09-03", hours=8)
        Contract.objects.filter(pk=self.contract.pk).update(end_date=datetime.date(2026, 6, 30))

        content = self.client.get(f"/contracts/{self.contract.pk}/export/").content.decode()

        assert re.findall(r"DTSTART;VALUE=DATE:(\d+)", content) == ["20260305"]

    def test_export_empty_contract(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/export/")
        assert response.status_code == 200
        content = response.content.decode()
        assert "BEGIN:VEVENT" not in content

    def test_other_user_cannot_export(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.get(f"/contracts/{self.contract.pk}/export/")
        assert response.status_code == 404


class ExportUserTimeOffTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.contract1 = make_contract(
            self.user,
            name="Acme",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.contract2 = make_contract(
            self.user,
            name="Beta Corp",
            seller_country="DE",
            buyer_country="US",
            max_working_days=180,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_includes_entries_from_all_contracts(self) -> None:
        TimeOff.objects.create(contract=self.contract1, date="2026-03-05", hours=8)
        TimeOff.objects.create(contract=self.contract2, date="2026-06-01", hours=4)
        result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=True)
        assert "Acme - Time Off (8h)" in result
        assert "Beta Corp - Time Off (4h)" in result

    def test_a_day_off_outside_its_contracts_term_is_left_out(self) -> None:
        for contract in (self.contract1, self.contract2):
            for day in ("2026-03-05", "2026-09-03"):
                TimeOff.objects.create(contract=contract, date=day, hours=8)
        Contract.objects.filter(pk=self.contract1.pk).update(end_date=datetime.date(2026, 6, 30))
        Contract.objects.filter(pk=self.contract2.pk).update(start_date=datetime.date(2026, 6, 1))

        result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=False)

        assert re.findall(r"DTSTART;VALUE=DATE:(\d+)", result) == ["20260305", "20260903"]

    def test_every_event_says_when_it_was_written(self) -> None:
        """RFC 5545 3.6.1 and 3.8.7.2: each event has one DTSTAMP, in UTC."""
        for day in ("2026-03-05", "2026-06-01"):
            TimeOff.objects.create(contract=self.contract1, date=day, hours=8)

        with now_is(datetime.datetime(2026, 7, 1, 10, 0, 30, tzinfo=datetime.UTC)):
            result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=False)

        assert len(re.findall(r"BEGIN:VEVENT\r\nDTSTAMP:20260701T1000\d\dZ\r\nUID:", result)) == 2

    def test_empty_when_no_time_off(self) -> None:
        result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=True)
        assert "BEGIN:VEVENT" not in result

    def test_days_off_left_out_when_not_asked_for(self) -> None:
        """A reader who wants only the tax dates gets a calendar with none of the days off in
        it, however many are booked."""
        TimeOff.objects.create(contract=self.contract1, date="2026-03-05", hours=8)

        result = export_user_calendar(self.user, BASE_URL, time_off=False, deadlines=True)

        assert "Acme" not in result

    def test_excludes_other_users(self) -> None:
        other = User.objects.create_user(username="other")
        other_contract = make_contract(
            other,
            name="Secret",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        TimeOff.objects.create(contract=other_contract, date="2026-03-05", hours=8)
        TimeOff.objects.create(contract=self.contract1, date="2026-06-01", hours=8)
        result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=True)
        assert "Secret" not in result
        assert "Acme" in result


class ExportDeadlineTests(TestCase):
    """The dates a year carries, in the feed: what a page states has to be gone and looked at,
    and these are the ones that come round once a year.

    Read on a named day. Which years the feed covers and which wakacje application is still
    open both follow the clock, and a test reading the same clock the code does would say
    something different every month.
    """

    def setUp(self) -> None:
        self.today = datetime.date(today_in_poland().year, 5, 15)
        self.user = User.objects.create_user(username="taxpayer")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1",
            country="PL",
            nip="5206611611",
            business_started_on=datetime.date(today_in_poland().year - 3, 1, 1),
            taxes_enabled=True,
        )
        enter_bases(self.today.year)

    def _exported(self) -> str:
        """The feed, unfolded: the format splits a long line and a reader puts it back."""
        with today_is(self.today):
            return export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=True).replace("\r\n ", "")

    def _block(self, exported: str, summary: str) -> str:
        """The one event of a feed whose summary carries `summary`, so its lines can be read."""
        blocks = [block for block in exported.split("BEGIN:VEVENT")[1:] if summary in block]
        assert len(blocks) == 1, f"expected one event for {summary!r}, found {len(blocks)}"

        return blocks[0]

    def _event(self, summary: str) -> str:
        """The same, of the feed as it goes out with nothing asked for beyond the dates."""
        return self._block(self._exported(), summary)

    def _month(self, number: int) -> str:
        """What the event for one month of the year under test is called."""
        return f"Ryczałt\\, składki and DRA for {datetime.date(self.today.year, number, 1):%B %Y}"

    def _contract(self) -> Contract:
        """Something to book a day off against, this taxpayer being described without one."""
        return make_contract(
            self.user,
            name="Acme",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=216,
            start_date=datetime.date(self.today.year, 1, 1),
            end_date=datetime.date(self.today.year, 12, 31),
        )

    def test_the_years_own_dates_are_events(self) -> None:
        """The return and the health settlement, each named for the taxpayer whose they are."""
        last_year = self.today.year - 1

        result = self._exported()

        assert f"Sarniecki Software - PIT-28 for {last_year}" in result
        assert "Rozliczenie składki zdrowotnej" in result

    def test_the_file_is_an_event_from_the_2027_year(self) -> None:
        """Read in 2027, the feed covers 2026 and 2027, and only 2027 carries a JPK_EWP."""
        self.today = datetime.date(obligations.JPK_EWP_FROM, 5, 15)

        result = self._exported()

        assert f"Sarniecki Software - JPK_EWP for {obligations.JPK_EWP_FROM}" in result
        assert f"JPK_EWP for {obligations.JPK_EWP_FROM - 1}" not in result

    def test_a_change_of_regime_is_an_event_on_the_last_day_to_register_it(self) -> None:
        """Seven days after the change, moved off a weekend, the forms and the day they carry in
        the title."""
        year = self.today.year
        self.seller.business_started_on = datetime.date(year - 1, 9, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.save()

        block = self._event(f"ZUS ZWUA (05 40 00) and ZUS ZUA (05 70 00)\\, both dated 1 March {year}")

        # 8 March is no Polish holiday, so only a weekend can move it, and that depends on the year.
        assert f"DTSTART;VALUE=DATE:{working_day(datetime.date(year, 3, 8), set()):%Y%m%d}" in block

    def test_every_month_is_an_event_on_the_day_it_falls_due(self) -> None:
        """The pair that falls due every month, which is what the feed is read for eleven months
        out of twelve. January's lands in February, the 20th of the month after being the day
        art. 21 ust. 1 sets."""
        year = self.today.year

        block = self._event(f"Sarniecki Software - Ryczałt\\, składki and DRA for January {year}")

        assert f"DTSTART;VALUE=DATE:{year}02" in block

    def test_december_falls_due_in_the_january_after_it(self) -> None:
        """December is the 20th of January like every other month, the provision putting it
        with the annual return having been repealed."""
        year = self.today.year

        block = self._event(f"Sarniecki Software - Ryczałt\\, składki and DRA for December {year}")

        assert f"DTSTART;VALUE=DATE:{year + 1}01" in block

    def test_a_month_states_each_transfer_on_its_own(self) -> None:
        """Two transfers to two offices, so each is named and no total is stated: a figure
        covering both is one nobody sends. The DRA comes first, being filed before the
        składki are paid. No revenue in March, so no ryczałt, which is said in words after what
        there is to pay rather than as 0.00 PLN."""
        block = self._event(f"Ryczałt\\, składki and DRA for March {self.today.year}")

        assert "DESCRIPTION:DRA to file in eZUS. To pay: składki 2286.64 PLN. No ryczałt to pay.\r\n" in block
        assert "0.00" not in block

    def test_a_month_says_when_its_dra_was_filed(self) -> None:
        year = self.today.year
        ContributionDeclaration.objects.create(
            seller=self.seller, month=datetime.date(year, 3, 1), filed_on=datetime.date(year, 4, 3)
        )

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert f"DESCRIPTION:DRA filed 3 April {year}. To pay: składki 2286.64 PLN. No ryczałt to pay.\r\n" in block

    def test_a_month_says_which_transfers_are_paid(self) -> None:
        """A transfer recorded as paid is no longer to pay, and says so, with what it came to."""
        year = self.today.year
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(year, 3, 1),
            paid_on=datetime.date(year, 4, 15),
            social=decimal.Decimal("1600.00"),
            health=decimal.Decimal("686.64"),
        )

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert "DESCRIPTION:DRA to file in eZUS. Paid: składki 2286.64 PLN. No ryczałt to pay.\r\n" in block

    def test_a_transfer_paid_short_says_what_was_paid_and_what_is_left(self) -> None:
        """Składki recorded at 1500.00 PLN against a figure of 2286.64 PLN, as when it grows after
        the payment: the description says what was paid and then the 786.64 PLN still to transfer,
        as the month's page does."""
        year = self.today.year
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(year, 3, 1),
            paid_on=datetime.date(year, 4, 15),
            social=decimal.Decimal("1000.00"),
            health=decimal.Decimal("500.00"),
        )

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert (
            "DESCRIPTION:DRA to file in eZUS. Paid: składki 1500.00 PLN. Still to pay: składki 786.64 PLN. "
            "No ryczałt to pay.\r\n"
        ) in block

    def test_a_month_links_to_the_page_its_transfers_are_made_from(self) -> None:
        """The figures in the body and the page as the event's own link, which is where the
        account numbers, the okres each transfer carries and the press that records them are."""
        year = self.today.year
        page = f"{BASE_URL}sellers/{self.seller.pk}/taxes/{year}/months/3/"

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert "DESCRIPTION:DRA to file in eZUS. To pay: składki 2286.64 PLN. No ryczałt to pay.\r\n" in block
        assert f"URL:{page}" in block

    def test_a_date_the_year_carries_links_to_the_years_page(self) -> None:
        """What the return settles and then where to file it. Everything else about the
        deadline is on that page, stated against figures current when it is read."""
        last_year = self.today.year - 1
        page = f"{BASE_URL}sellers/{self.seller.pk}/taxes/{last_year}/"

        block = self._event(f"PIT-28 for {last_year}")

        assert "DESCRIPTION:Nothing to pay.\r\n" in block
        assert f"URL:{page}" in block

    def test_the_wakacje_application_links_to_the_year_it_is_filed_during(self) -> None:
        """The RWS is the one date a year carries that falls inside it, and it is offered from
        that year's own page rather than from the page of the year the month claimed falls in."""
        year = self.today.year

        block = self._event(f"Wakacje składkowe application for June {year}")

        assert f"URL:{BASE_URL}sellers/{self.seller.pk}/taxes/{year}/" in block

    def test_the_link_is_carried_once(self) -> None:
        """As the event's URL and nowhere else. A client that renders both the URL and the body
        would print the address twice over if it were in each of them."""
        exported = self._exported()

        bodies = [
            line
            for block in exported.split("BEGIN:VEVENT")[1:]
            if "URL:" in block
            for line in block.split("\r\n")
            if line.startswith("DESCRIPTION:")
        ]

        assert bodies
        for body in bodies:
            assert "http" not in body, body

    def test_a_deadline_with_no_figure_goes_out_with_no_body(self) -> None:
        """JPK_EWP states no amount and never did, and the link is the event's URL rather than
        something written in its body, so there is nothing left for a body to hold."""
        self.today = datetime.date(obligations.JPK_EWP_FROM + 1, 5, 15)
        enter_revenue(self.seller, datetime.date(obligations.JPK_EWP_FROM, 3, 31))

        block = self._event(f"JPK_EWP for {obligations.JPK_EWP_FROM}")

        assert "DESCRIPTION:" not in block
        assert "URL:" in block

    def test_an_amount_the_other_way_round_says_so_rather_than_carrying_a_minus(self) -> None:
        """The wakacje figure is a month of contributions the state pays, so it is not a transfer
        to make. A leading minus is easy to read past in a calendar client, and the amount is the
        one thing the event still states in its own right."""
        block = self._event(f"Wakacje składkowe application for June {self.today.year}")

        assert "DESCRIPTION:Saves 1788.29 PLN in składki.\r\n" in block
        assert "-1788.29" not in block

    def test_an_overpaid_year_s_return_is_a_refund(self) -> None:
        """More ryczałt paid for last year than it came to: the PIT-28 gives the rest back."""
        last_year = self.today.year - 1
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(last_year, 3, 1),
            paid_on=datetime.date(last_year, 4, 20),
            amount=decimal.Decimal("310.00"),
        )

        block = self._event(f"PIT-28 for {last_year}")

        assert "DESCRIPTION:Refund of 310.00 PLN.\r\n" in block

    def test_an_overpaid_health_settlement_is_not_called_a_refund(self) -> None:
        """ZUS puts a small overpayment towards later contributions instead (art. 81 ust. 2qa)."""
        settlement = obligations.Deadline(
            on=datetime.date(2028, 5, 22),
            what="Rozliczenie składki zdrowotnej for 2027",
            note="",
            amount=decimal.Decimal("-0.04"),
            kind=obligations.DeadlineKind.SETTLEMENT,
        )

        assert ical.stated(settlement) == "Overpaid by 0.04 PLN."

    def test_a_filed_return_says_when_and_its_payment_states_the_amount(self) -> None:
        """Once filed, the return's event states no figure of its own: what it leaves to pay is
        the figure it stated, on the PIT-28 payment's event, so the two never disagree."""
        last_year = self.today.year - 1
        TaxReturn.objects.create(
            seller=self.seller,
            year=last_year,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(self.today.year, 2, 15),
            balance=decimal.Decimal("1885.00"),
        )

        assert f"DESCRIPTION:Filed 15 February {self.today.year}.\r\n" in self._event(f"PIT-28 for {last_year}")
        assert "DESCRIPTION:1885.00 PLN.\r\n" in self._event(f"PIT-28 payment for {last_year}")

    def test_a_filed_return_claiming_a_refund_says_so(self) -> None:
        last_year = self.today.year - 1
        TaxReturn.objects.create(
            seller=self.seller,
            year=last_year,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(self.today.year, 2, 15),
            balance=decimal.Decimal("-120.00"),
        )

        block = self._event(f"PIT-28 for {last_year}")

        assert f"DESCRIPTION:Filed 15 February {self.today.year}. Refund of 120.00 PLN.\r\n" in block

    def test_a_transfer_that_cannot_be_worked_out_says_so(self) -> None:
        """Nobody has entered the wages the year's contribution bases are worked out from, which
        staff enter, so the description says the składki are not added yet rather than a nil.

        The row is taken away here rather than left out, the migration entering the years
        already announced and which of them is the year under test moving with the calendar.
        """
        year = self.today.year
        SocialContributionYear.objects.filter(year=year).delete()

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert f"DESCRIPTION:DRA to file in eZUS. No ryczałt to pay. Składki for {year} not added yet.\r\n" in block

    def test_the_feed_carries_no_alarm(self) -> None:
        """A calendar app mostly ignores the alarms of a calendar it subscribes to, so the feed
        carries none and the reader sets their own there."""
        TimeOff.objects.create(contract=self._contract(), date=datetime.date(self.today.year, 7, 3), hours=8)

        assert "BEGIN:VALARM" not in self._exported()

    @override_settings(CANONICAL_HOST="app.example.com")
    def test_a_month_keeps_one_identity(self) -> None:
        """Identified by the month it settles, so a figure that moves as invoices are entered
        updates the event in place instead of arriving beside it."""
        year = self.today.year

        block = self._event(f"Ryczałt\\, składki and DRA for March {year}")

        assert f"UID:{self.seller.pk}-{year}-03@app.example.com" in block

    def test_the_dates_are_left_out_when_not_asked_for(self) -> None:
        """A reader who wants only the days off gets a calendar carrying none of them."""
        with today_is(self.today):
            result = export_user_calendar(self.user, BASE_URL, time_off=True, deadlines=False)

        assert "PIT-28" not in result
        assert "JPK_EWP" not in result
        assert "Rozliczenie składki zdrowotnej" not in result
        assert "Wakacje składkowe application" not in result
        assert "Ryczałt\\, składki and DRA" not in result

    def test_the_wakacje_application_is_an_event(self) -> None:
        """The one date that has to be met inside the year rather than after it: filed during
        one particular month and not considered at any other time, so the month named is the
        earliest still open on the day the feed is read."""
        result = self._exported()

        assert f"Wakacje składkowe application for June {self.today.year}" in result

    def test_a_year_already_over_carries_no_application(self) -> None:
        """Last year's months cannot be applied for now, and a date already past is not one
        to put in anybody's calendar."""
        assert f"application for February {self.today.year - 1}" not in self._exported()

    def test_a_granted_month_leaves_only_the_january_after_it(self) -> None:
        """One a calendar year, so none of this year's own months is left to apply for. What
        remains is the January on the other side of it, applied for during December."""
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(self.today.year, 3, 1))

        result = self._exported()

        assert f"application for June {self.today.year}" not in result
        assert f"Wakacje składkowe application for January {self.today.year + 1}" in result

    @override_settings(CANONICAL_HOST="app.example.com")
    def test_each_date_keeps_one_identity(self) -> None:
        """A deadline is computed rather than stored, so the same date exported again has to
        be the same event: a UID built from the taxpayer and what the date is for."""
        unfolded = self._exported()

        assert f"UID:{self.seller.pk}-pit-28-for-{self.today.year - 1}@app.example.com" in unfolded
        assert unfolded.count("BEGIN:VEVENT") == len(set(re.findall(r"UID:(\S+)", unfolded)))

    def test_another_users_taxpayer_is_not_in_it(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        Seller.objects.create(
            user=stranger,
            name="Secret Software",
            address="ul. Tajna 2",
            country="PL",
            business_started_on=datetime.date(today_in_poland().year - 1, 1, 1),
            taxes_enabled=True,
        )

        assert "Secret Software" not in self._exported()

    def test_a_taxpayer_with_no_start_date_carries_no_dates(self) -> None:
        """No month falls in a regime, so the year holds none, and a year the business is not
        known to have existed in has no return to file and no settlement to pay."""
        self.seller.business_started_on = None
        self.seller.save()

        result = self._exported()

        assert "Wakacje składkowe application" not in result
        assert "PIT-28" not in result
        assert "JPK_EWP" not in result
        assert "Rozliczenie składki zdrowotnej" not in result

    def test_a_taxpayer_established_elsewhere_carries_no_polish_dates(self) -> None:
        """PIT-28, JPK_EWP and the health settlement are a Polish ryczałt year's. A seller
        established elsewhere keeps no ewidencja and is offered no Taxes section either, so a
        feed reminding them to file one would be the only place the application said otherwise."""
        Seller.objects.create(
            user=self.user,
            name="Sarniecki Software BV",
            address="Keizersgracht 1, Amsterdam",
            country="NL",
        )

        assert "Sarniecki Software BV" not in self._exported()


class CalendarFeedTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.token = _subscribed(self.user)
        self.contract = make_contract(
            self.user,
            name="Acme",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_valid_token_returns_ics(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        response = self.client.get(f"/calendar/{self.token}.ics")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/calendar; charset=utf-8"
        content = response.content.decode()
        assert "Acme - Time Off (8h)" in content

    def test_the_stored_row_does_not_hold_the_token(self) -> None:
        """Only its hash is kept, so a copy of the database opens no feed: the hash is no URL."""
        stored = CalendarToken.objects.filter(user=self.user).values().get()

        assert self.token not in str(stored)
        assert self.client.get(f"/calendar/{hash_token(self.token)}.ics").status_code == 404

    def test_invalid_token_returns_404(self) -> None:
        response = self.client.get("/calendar/bogustoken12345678.ics")
        assert response.status_code == 404

    def test_no_authentication_required(self) -> None:
        self.client.logout()
        response = self.client.get(f"/calendar/{self.token}.ics")
        assert response.status_code == 200

    def test_serves_what_the_subscription_asks_for(self) -> None:
        """The choice is read off the subscription, so a client already pointed at this URL
        reads the change on its next poll rather than needing a new one."""
        TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        CalendarToken.objects.filter(user=self.user).update(includes_time_off=False)

        response = self.client.get(f"/calendar/{self.token}.ics")

        assert "Acme" not in response.content.decode()

    def test_the_links_point_back_at_the_host_the_feed_came_from(self) -> None:
        """A link is followed from somebody's calendar client, so it has to carry the host as
        well as the path. It is taken from the request the feed was fetched over, which is the
        one place this application knows what it is reached at."""
        year = today_in_poland().year
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1",
            country="PL",
            nip="5206611611",
            business_started_on=datetime.date(year - 3, 1, 1),
            taxes_enabled=True,
        )

        with today_is(datetime.date(year, 5, 15)):
            content = self.client.get(f"/calendar/{self.token}.ics").content.decode().replace("\r\n ", "")

        assert f"URL:http://testserver/sellers/{seller.pk}/taxes/{year}/months/3/" in content

    def test_asking_for_neither_serves_an_empty_calendar(self) -> None:
        """A working URL with nothing in it, which silences a subscription without replacing
        it: the calendar object is still well formed and carries no events."""
        TimeOff.objects.create(contract=self.contract, date="2026-03-05", hours=8)
        CalendarToken.objects.filter(user=self.user).update(includes_time_off=False, includes_deadlines=False)

        response = self.client.get(f"/calendar/{self.token}.ics")

        content = response.content.decode()
        assert response.status_code == 200
        assert "BEGIN:VCALENDAR" in content
        assert "BEGIN:VEVENT" not in content


class CreateCalendarTokenTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        confirm_who_is_there(self.client, self.user)

    def test_the_url_is_shown_once_and_serves_the_feed(self) -> None:
        """The page answering the post shows the URL in a dialog, which a reload of Settings does
        not: only the token's hash is kept."""
        response = self.client.post("/calendar/create-token/")

        token = _shown_token(response)
        assert response.status_code == 200
        assert CalendarToken.objects.get(user=self.user).token_hash == hash_token(token)
        assert self.client.get(f"/calendar/{token}.ics").status_code == 200
        self.assertNotContains(self.client.get("/settings/"), token)

    def test_the_page_showing_the_url_is_not_cached(self) -> None:
        response = self.client.post("/calendar/create-token/")

        assert "no-store" in response["Cache-Control"]

    def test_idempotent(self) -> None:
        """A second post, from a page opened before the first, creates nothing and shows nothing."""
        first = _shown_token(self.client.post("/calendar/create-token/"))

        response = self.client.post("/calendar/create-token/")

        self.assertRedirects(response, "/settings/")
        assert CalendarToken.objects.filter(user=self.user).count() == 1
        assert self.client.get(f"/calendar/{first}.ics").status_code == 200

    def test_get_not_allowed(self) -> None:
        response = self.client.get("/calendar/create-token/")
        assert response.status_code == 405


class SaveCalendarContentsTests(TestCase):
    """Whether the one URL carries each of the two kinds of date, one switch at a time."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        _subscribed(self.user)
        self.token = CalendarToken.objects.get(user=self.user)

    def _saved(self) -> CalendarToken:
        self.token.refresh_from_db()
        return self.token

    def _switch(self, kind: str, *, carried: bool, htmx: bool = True):  # noqa: ANN202
        """Post one switch as Settings does when it changes."""
        data = {"kind": kind, **({"carried": "1"} if carried else {})}
        headers = {"HX-Request": "true"} if htmx else {}

        return self.client.post("/calendar/contents/", data, headers=headers)

    def test_a_switch_turned_off_leaves_its_kind_out(self) -> None:
        """An unticked checkbox is not submitted at all, so a kind posted without it is left out."""
        self._switch("time_off", carried=False)

        assert not self._saved().includes_time_off
        assert self._saved().includes_deadlines

    def test_a_switch_turned_on_carries_its_kind(self) -> None:
        CalendarToken.objects.filter(pk=self.token.pk).update(includes_deadlines=False)

        self._switch("deadlines", carried=True)

        assert self._saved().includes_deadlines

    def test_one_switch_leaves_the_other_as_saved(self) -> None:
        """Two changes made in quick succession, or one from another tab left open, both stand:
        each post names only the switch that changed."""
        self._switch("time_off", carried=False)
        self._switch("deadlines", carried=False)

        assert not self._saved().includes_time_off
        assert not self._saved().includes_deadlines

    def test_it_answers_with_the_line_under_the_switches(self) -> None:
        """Settings puts back the line saying the calendar will be empty, worked out from both
        switches as saved: nothing while either is on."""
        response = self._switch("time_off", carried=False)

        assert response.status_code == 200
        assert 'id="feed-empty"' in response.content.decode()
        assert "the calendar will be empty" not in response.content.decode()

    def test_switched_off_entirely_it_says_the_calendar_will_be_empty(self) -> None:
        """A feed carrying nothing is a state the page states out loud rather than refuses."""
        self._switch("time_off", carried=False)

        response = self._switch("deadlines", carried=False)

        self.assertContains(response, "Nothing selected: the calendar will be empty.")

    def test_a_form_sent_without_htmx_goes_back_to_settings(self) -> None:
        response = self._switch("time_off", carried=False, htmx=False)

        self.assertRedirects(response, "/settings/")
        assert not self._saved().includes_time_off

    def test_a_kind_it_does_not_carry_is_refused(self) -> None:
        """Answered as plain text, which Settings shows in a red toast while the switch goes back."""
        response = self._switch("reminders", carried=False)

        assert response.status_code == 400
        assert response["Content-Type"].startswith("text/plain")
        assert self._saved().includes_time_off
        assert self._saved().includes_deadlines

    def test_a_switch_from_a_page_left_open_after_the_address_was_removed_is_refused(self) -> None:
        """There is nothing to save it on, so the switch goes back with a red toast rather than
        looking saved."""
        CalendarToken.objects.filter(user=self.user).delete()

        response = self._switch("time_off", carried=False)

        assert response.status_code == 409
        assert response.content.decode() == "Not saved: the calendar address was removed."

    def test_get_not_allowed(self) -> None:
        response = self.client.get("/calendar/contents/")
        assert response.status_code == 405

    def test_another_user_cannot_save(self) -> None:
        """The choice is found by who is asking, so a stranger's post reaches nobody's."""
        stranger = User.objects.create_user(username="stranger")
        self.client.force_login(stranger)

        self._switch("time_off", carried=False)

        assert self._saved().includes_time_off


class ResetCalendarTokenTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        confirm_who_is_there(self.client, self.user)
        self.original_token = _subscribed(self.user)

    def test_reset_shows_the_new_url_once(self) -> None:
        """As creating does: in a dialog on the page answering the post, never after."""
        response = self.client.post("/calendar/reset-token/")

        new_token = _shown_token(response)
        assert new_token != self.original_token
        assert CalendarToken.objects.get(user=self.user).token_hash == hash_token(new_token)
        assert "no-store" in response["Cache-Control"]
        self.assertNotContains(self.client.get("/settings/"), new_token)

    def test_old_token_stops_working(self) -> None:
        self.client.post("/calendar/reset-token/")
        response = self.client.get(f"/calendar/{self.original_token}.ics")
        assert response.status_code == 404

    def test_new_token_works(self) -> None:
        new_token = _shown_token(self.client.post("/calendar/reset-token/"))
        response = self.client.get(f"/calendar/{new_token}.ics")
        assert response.status_code == 200

    def test_reset_keeps_what_the_feed_carries(self) -> None:
        """A new URL is a new credential, not a new choice: what the old one carried is what
        the new one carries."""
        CalendarToken.objects.filter(user=self.user).update(includes_time_off=False)

        self.client.post("/calendar/reset-token/")

        assert not CalendarToken.objects.get(user=self.user).includes_time_off

    def test_get_not_allowed(self) -> None:
        response = self.client.get("/calendar/reset-token/")
        assert response.status_code == 405


class RemoveCalendarTokenTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        confirm_who_is_there(self.client, self.user)
        self.token = _subscribed(self.user, includes_time_off=False)

    def test_removes_the_callers_token(self) -> None:
        response = self.client.post("/calendar/remove-token/")

        self.assertRedirects(response, "/settings/")
        assert not CalendarToken.objects.filter(user=self.user).exists()

    def test_the_feed_is_gone(self) -> None:
        self.client.post("/calendar/remove-token/")

        assert self.client.get(f"/calendar/{self.token}.ics").status_code == 404

    def test_another_users_token_is_untouched(self) -> None:
        """The token is found by who is asking, so removing one's own leaves a stranger's feed
        answering."""
        stranger = User.objects.create_user(username="stranger")
        stranger_token = _subscribed(stranger)

        self.client.post("/calendar/remove-token/")

        assert CalendarToken.objects.filter(user=stranger).exists()
        assert self.client.get(f"/calendar/{stranger_token}.ics").status_code == 200

    def test_without_a_token_it_changes_nothing(self) -> None:
        """A second removal, from a page opened before the first, finds nothing to remove."""
        self.client.post("/calendar/remove-token/")

        response = self.client.post("/calendar/remove-token/")

        self.assertRedirects(response, "/settings/")

    def test_creating_again_gives_a_new_token_with_the_default_choices(self) -> None:
        """What the feed carried went with the token, so the one created afterwards is a new URL
        carrying both kinds of date."""
        self.client.post("/calendar/remove-token/")

        token = _shown_token(self.client.post("/calendar/create-token/"))

        created = CalendarToken.objects.get(user=self.user)
        assert token != self.token
        assert created.includes_time_off
        assert created.includes_deadlines
        assert self.client.get(f"/calendar/{token}.ics").status_code == 200

    def test_a_reset_after_removal_creates_nothing(self) -> None:
        """A Settings page opened before the removal still carries Reset URL; posting it finds
        no subscription to give a new URL to, and creating one is left to its own button."""
        self.client.post("/calendar/remove-token/")

        response = self.client.post("/calendar/reset-token/")

        self.assertRedirects(response, "/settings/")
        assert not CalendarToken.objects.filter(user=self.user).exists()

    def test_settings_offers_to_create_one_again(self) -> None:
        """After removal the page shows no address, only the button that creates one."""
        self.client.post("/calendar/remove-token/")

        response = self.client.get("/settings/")

        self.assertNotContains(response, f"/calendar/{self.token}.ics")
        self.assertNotContains(response, "/calendar/remove-token/")
        self.assertContains(response, "/calendar/create-token/")

    def test_removal_asks_first(self) -> None:
        """Remove address opens a dialog, and the form that removes it is in that dialog."""
        body = self.client.get("/settings/").content.decode()

        assert 'data-opens="remove-calendar-dialog"' in body
        dialog = body[body.index('<dialog id="remove-calendar-dialog"') :]
        assert 'action="/calendar/remove-token/"' in dialog[: dialog.index("</dialog>")]

    def test_get_not_allowed(self) -> None:
        response = self.client.get("/calendar/remove-token/")

        assert response.status_code == 405
        assert CalendarToken.objects.filter(user=self.user).exists()


class CalendarSyncPageTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def test_an_existing_subscription_offers_reset_and_remove_without_its_url(self) -> None:
        """The URL was shown when it was created and cannot be built again from its hash."""
        token = _subscribed(self.user)

        response = self.client.get("/settings/")

        self.assertNotContains(response, token)
        self.assertNotContains(response, 'id="created-calendar-dialog"')
        self.assertContains(response, 'data-opens="reset-calendar-dialog"')
        self.assertContains(response, 'data-opens="remove-calendar-dialog"')

    def test_shows_generate_button_when_no_token(self) -> None:
        response = self.client.get("/settings/")
        self.assertContains(response, "Create address")

    def test_boxes_are_ticked_for_what_the_feed_carries(self) -> None:
        """The form opens on the choice as it stands, so saving it unchanged changes nothing."""
        _subscribed(self.user, includes_deadlines=False)

        body = self.client.get("/settings/").content.decode()

        assert "checked" in _tag(body, 'id="time_off"')
        assert "checked" not in _tag(body, 'id="deadlines"')

    def test_says_when_the_feed_carries_nothing(self) -> None:
        """An app subscribed to an empty feed looks broken, so the page says why it is."""
        _subscribed(self.user, includes_time_off=False, includes_deadlines=False)

        response = self.client.get("/settings/")

        self.assertContains(response, "Nothing selected: the calendar will be empty.")

    def test_anonymous_is_sent_to_log_in(self) -> None:
        self.client.logout()
        response = self.client.get("/settings/")

        self.assertRedirects(
            response, f"{resolve_url(settings.LOGIN_URL)}?next=/settings/", fetch_redirect_response=False
        )

    def test_the_contract_list_does_not_show_the_subscription_url(self) -> None:
        """It is shown once, in Settings, when it is created."""
        token = _subscribed(self.user)
        response = self.client.get("/contracts/")
        self.assertNotContains(response, f"/calendar/{token}.ics")


class MonthNoteTests(ScheduleTestCase):
    """What the calendar feed and the reminder emails say of a month under its title
    (`ical.month_note`), on the register's taxpayer, in business since the year before."""

    def _note(self, number: int, today: datetime.date | None = None) -> str:
        return ical.month_note(self._month(number, today))

    def test_both_transfers_to_pay_are_named_apart(self) -> None:
        self._issued(3)

        assert self._note(3) == "DRA to file in eZUS. To pay: ryczałt 4800.00 PLN, składki 2286.64 PLN."

    def test_what_was_paid_comes_before_what_is_still_to_pay(self) -> None:
        """The składki recorded as paid, so the ryczałt is what is left of the month."""
        self._issued(3)
        self._settles(datetime.date(YEAR, 3, 1))

        assert self._note(3) == "DRA to file in eZUS. Paid: składki 2286.64 PLN. Still to pay: ryczałt 4800.00 PLN."

    def test_a_ryczalt_risen_after_it_was_paid_has_the_rest_still_to_pay(self) -> None:
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4700")
        self._settles(datetime.date(YEAR, 3, 1))

        assert self._note(3) == (
            "DRA to file in eZUS. Paid: ryczałt 4700.00 PLN, składki 2286.64 PLN. Still to pay: ryczałt 100.00 PLN."
        )

    def test_a_ryczalt_risen_in_a_year_whose_pit_28_is_filed_has_nothing_still_to_pay(self) -> None:
        """The return's balance took in the rest."""
        self._issued(3)
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "4700")
        self._settles(datetime.date(YEAR, 3, 1))
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        assert self._note(3, filed_on) == "DRA to file in eZUS. Paid: ryczałt 4700.00 PLN, składki 2286.64 PLN."

    def test_a_ryczalt_unpaid_when_the_pit_28_was_filed_is_settled_in_it(self) -> None:
        self._issued(3)
        self._settles(datetime.date(YEAR, 3, 1))
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)

        assert self._note(3, filed_on) == "DRA to file in eZUS. Paid: składki 2286.64 PLN. Ryczałt settled in PIT-28."

    def test_a_year_at_two_ryczalt_rates_says_the_ryczalt_is_not_calculated(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        assert self._note(3) == (
            f"DRA to file in eZUS. To pay: składki 2286.64 PLN. "
            f"Ryczałt: not calculated, because {YEAR} has more than one rate."
        )

    def test_a_ryczalt_typed_in_at_two_rates_is_listed_as_paid(self) -> None:
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)
        TaxPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(YEAR, 3, 1),
            paid_on=datetime.date(YEAR, 4, 20),
            amount=D("3400.50"),
        )

        assert self._note(3) == "DRA to file in eZUS. Paid: ryczałt 3400.50 PLN. Still to pay: składki 2286.64 PLN."

    def test_a_ryczalt_of_nothing_recorded_as_paid_is_nothing_to_pay(self) -> None:
        """No revenue in March, and the month settled with a ryczałt of 0.00 PLN recorded: said
        in words, as an unpaid zero is."""
        self._paid_ryczalt(datetime.date(YEAR, 3, 1), "0")
        self._settles(datetime.date(YEAR, 3, 1))

        assert self._note(3) == "DRA to file in eZUS. Paid: składki 2286.64 PLN. No ryczałt to pay."
