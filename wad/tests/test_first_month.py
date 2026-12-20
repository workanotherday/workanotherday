"""The first month in Work Another Day (`Seller.first_month`).

A taxpayer who joins mid-year filed and paid the months before it elsewhere, so none of them is
listed as owing anything: not on the schedule, the dashboard, the bell, the reminder emails, the
calendar feed or the MCP tools. Neither is a return, a file or a settlement for a year before it.
The months of its own year before it still count towards the year's figures.

The taxpayer has been in business since January of the year before the year under test, and joins
in July of the year under test.
"""

from __future__ import annotations

import datetime
import re

from django.urls import reverse

from wad import dashboard, notifications, obligations, vatue
from wad.calendar_utils import today_in_poland
from wad.ical import export_user_calendar
from wad.models import ContributionPayment, Invoice, Seller, VatUeReturn
from wad.tests.clock import today_is
from wad.tests.factories import store_invoice
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR, D
from wad.tests.test_mcp import CallerMixin
from wad.tests.test_obligations import LOWER_AMOUNT, LOWER_YEAR, PageTestCase
from wad.tests.test_parties import SellerFormTestCase
from wad.tests.test_vatue import GERMAN, VatUeTestCase

JOINED = datetime.date(YEAR, 7, 1)

# What each transfer of a month before it says on the month's page.
HANDLED_ELSEWHERE = "Before your first month in Work Another Day."

# Read in February after the year under test: the year's months are all over, and its return not
# yet due.
FEBRUARY_AFTER = datetime.date(YEAR + 1, 2, 10)


class FirstMonthTestCase(PageTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.publisher.add_country_year("PL", YEAR - 1)
        self.publisher.add_country_year("PL", YEAR + 2)
        self.seller.first_month = JOINED
        self.seller.save()


class ScheduleTests(FirstMonthTestCase):
    def test_a_month_before_it_owes_nothing_here(self) -> None:
        march = self._month(3)

        assert march.handled_elsewhere
        assert not march.owes_declaration
        assert not march.is_open
        assert not any(each.owed or each.is_payable for each in march.obligations)
        assert march.obligations[1].amount == march.dra_total

    def test_it_and_the_months_after_it_owe_as_before(self) -> None:
        schedule = self._schedule()

        july = self._month(7)
        assert not july.handled_elsewhere
        assert july.owes_declaration
        assert july.is_open
        assert schedule.next_due == july

    def test_a_month_before_it_still_counts_towards_the_year(self) -> None:
        """Its revenue moves the health band, and it is an insured month the settlement counts."""
        self._issued(3)

        schedule = self._schedule()

        assert self._month(3).tax == 4800
        assert self._month(7).cumulative == 40000
        january = self._month(1).bracket
        assert january is not None
        assert january.amount == LOWER_AMOUNT
        assert schedule.bracket is not None
        assert schedule.health_settled == LOWER_YEAR

    def test_a_year_before_it_has_no_months_and_no_dates(self) -> None:
        schedule = obligations.schedule(self.seller, YEAR - 1, set())

        assert schedule.months == ()
        assert schedule.deadlines == ()
        assert not schedule.settlement_payable

    def test_its_own_year_still_owes_the_return_the_file_and_the_settlement(self) -> None:
        kinds = {deadline.kind for deadline in self._schedule().deadlines}

        assert {obligations.DeadlineKind.RETURN, obligations.DeadlineKind.SETTLEMENT} <= kinds

    def test_without_one_asked_the_months_run_from_the_start(self) -> None:
        self.seller.first_month = None
        self.seller.save()

        assert self.seller.taxes_from == datetime.date(YEAR - 1, 1, 1)
        assert not any(month.handled_elsewhere for month in self._schedule().months)
        assert obligations.schedule(self.seller, YEAR - 1, set()).months

    def test_a_registration_before_it_was_filed_elsewhere(self) -> None:
        """Ulga na start from September runs to February, so preferencyjne składki start on 1 March."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 9, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.save()

        assert obligations.schedule(self.seller, YEAR, set()).registrations == ()

        self.seller.first_month = datetime.date(YEAR, 3, 1)
        self.seller.save()

        (registration,) = obligations.schedule(self.seller, YEAR, set()).registrations
        assert registration.opens_on == datetime.date(YEAR, 3, 1)

    def test_no_wakacje_skladkowe_are_offered_for_a_month_before_it(self) -> None:
        """Read in January, every month from February could be claimed but for the first month."""
        application = self._schedule(today=datetime.date(YEAR, 1, 1)).holiday_application

        assert application is not None
        assert application.on == datetime.date(YEAR, 6, 30)


class PageTests(FirstMonthTestCase):
    def test_a_month_before_it_says_it_was_handled_elsewhere(self) -> None:
        response = self._month_page(3)

        self.assertContains(response, "Handled elsewhere")
        self.assertContains(response, HANDLED_ELSEWHERE)
        self.assertNotContains(response, "Download KEDU file")
        self.assertNotContains(response, "Record filing")
        self.assertNotContains(response, 'data-opens="zus-dialog"')
        self.assertNotContains(response, "&middot; due")

    def test_a_month_before_it_with_no_figure_says_so_too(self) -> None:
        """A business started mid-month has no składki figure for that month, which would otherwise
        say to fill in its DRA by hand."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 15)
        self.seller.save()

        response = self._month_page(3)

        assert self._month(3).obligations[1].amount is None
        self.assertContains(response, HANDLED_ELSEWHERE, count=2)
        self.assertNotContains(response, obligations.PART_MONTH)
        # Neither: the ryczałt goes in Ryczałt paid, and the składki have no figure to divide a
        # payment by.
        self.assertNotContains(response, "Record payment")
        self.assertNotContains(response, 'id="skladki_amount"')

    def test_the_overview_offers_the_first_month_next(self) -> None:
        response = self._page()

        self.assertContains(response, "Handled elsewhere", count=6)
        assert response.context["schedule"].next_due.month == 7

    def test_the_overview_of_a_year_before_it_says_so(self) -> None:
        response = self._page(YEAR - 1)

        self.assertContains(response, f"Your first month in Work Another Day is July {YEAR}.")

    def test_a_payment_for_a_month_before_it_can_still_be_recorded(self) -> None:
        """June's składki, paid on 20 July, are deducted from July's revenue."""
        self.client.post(
            reverse("declaration_health", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}),
            {"health": str(LOWER_AMOUNT)},
        )
        self.assertContains(self._month_page(6), "Record payment")
        self.client.post(
            reverse("payments_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6, "kind": "skladki"}),
            {"paid_on": datetime.date(YEAR, 7, 20).isoformat(), "amount": "1000.00"},
        )

        assert ContributionPayment.objects.filter(seller=self.seller, covers=datetime.date(YEAR, 6, 1)).exists()
        assert self._month(7).deductible > 0
        assert not self._month(6).is_open

    def test_the_pit28_tab_of_a_year_before_it_still_opens(self) -> None:
        response = self.client.get(reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": YEAR - 1}))

        assert response.status_code == 200

    def test_the_tax_tabs_of_a_year_before_it_say_why_they_hold_nothing(self) -> None:
        """The business ran that year, so neither that it did not run nor 0.00 figures
        for it, but what the Overview says."""
        listed = f"Your first month in Work Another Day is July {YEAR}."

        for tab in ("tax_return_list", "filing_list", "vat_ue_list"):
            with self.subTest(tab=tab):
                response = self.client.get(reverse(tab, kwargs={"pk": self.seller.pk, "year": YEAR - 1}))

                self.assertContains(response, listed)
                self.assertNotContains(response, "Przychód")
                self.assertNotContains(response, "did not run")
                self.assertNotContains(response, "No services to EU businesses")

    def test_the_pit28_and_jpk_ewp_of_a_year_before_it_are_filed_as_before(self) -> None:
        for tab, document in (("tax_return_list", "PIT-28"), ("filing_list", "JPK_EWP")):
            with self.subTest(tab=tab):
                response = self.client.get(reverse(tab, kwargs={"pk": self.seller.pk, "year": YEAR - 1}))

                assert response.context["produce_reason"] == f"File {document} for {YEAR - 1} as you did before."

    def test_the_jpk_ewp_of_a_year_before_it_is_not_produced_from_the_invoices_issued_here(self) -> None:
        """They are not all of a register kept elsewhere: one issued here in that year is refused
        all the same."""
        self._issued_the_year_before(converted=True)

        response = self._produce_jpk_ewp_the_year_before()

        assert response == f"Not produced: file JPK_EWP for {YEAR - 1} as you did before."
        assert not self.seller.filings.exists()

    def test_the_pit28_of_a_year_before_it_asks_for_no_pln_figure(self) -> None:
        """An invoice issued here in that year with no PLN figure is no reason to wait: the return
        is filed as before all the same."""
        self._issued_the_year_before(converted=False)

        response = self.client.get(reverse("tax_return_list", kwargs={"pk": self.seller.pk, "year": YEAR - 1}))

        assert response.context["produce_reason"] == f"File PIT-28 for {YEAR - 1} as you did before."

    def test_the_jpk_ewp_of_a_year_before_the_business_offers_no_file(self) -> None:
        """The card says nothing is due for the year, and producing a file from the invoices issued
        in it is refused as the PIT-28 is."""
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.save()
        self._issued_the_year_before(converted=True)

        page = self.client.get(reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR - 1}))
        response = self._produce_jpk_ewp_the_year_before()

        self.assertContains(page, f"Nothing is due for {YEAR - 1}: the business started 1 January {YEAR}.")
        self.assertNotContains(page, "Przychód")
        assert response == (
            f"Not produced: the business did not run in {YEAR - 1}. Check the business start date on the seller's page."
        )
        assert not self.seller.filings.exists()

    def test_a_year_still_running_before_the_business_says_it_did_not_run(self) -> None:
        """Not that it can be produced from 1 January: a business starting next year has no return
        or file for this one, ever."""
        this_year = today_in_poland().year
        self.seller.business_started_on = datetime.date(this_year + 1, 1, 1)
        self.seller.first_month = None
        self.seller.save()

        for tab in ("tax_return_list", "filing_list"):
            with self.subTest(tab=tab):
                response = self.client.get(reverse(tab, kwargs={"pk": self.seller.pk, "year": this_year}))

                assert response.context["produce_reason"] == (
                    f"The business did not run in {this_year}. Check the business start date on the seller's page."
                )

    def test_a_seller_without_a_start_date_is_asked_for_it(self) -> None:
        """Not told that the business did not run: the date is what is missing."""
        self.seller.business_started_on = None
        self.seller.first_month = None
        self.seller.save()

        for tab in ("tax_return_list", "filing_list"):
            with self.subTest(tab=tab):
                response = self.client.get(reverse(tab, kwargs={"pk": self.seller.pk, "year": YEAR}))

                assert response.context["produce_reason"] == "Enter the seller's business start date."
                self.assertContains(response, "Enter the business start date on")

    def _issued_the_year_before(self, *, converted: bool) -> None:
        """An invoice for March of the year before the year under test, issued here, with its PLN
        figure where `converted`."""
        if converted:
            self._rate(datetime.date(YEAR - 1, 3, 31), "4.0000")
        march = datetime.date(YEAR - 1, 3, 1)
        record = store_invoice(self.contract, month=march, lines=[("Software development services", D(10), D(1000))])
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

    def _produce_jpk_ewp_the_year_before(self) -> str:
        """What producing the year before's JPK_EWP was refused with."""
        response = self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR - 1}))

        return refused(response, to=reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR - 1}))


class DashboardTests(FirstMonthTestCase):
    """A business started long before shows what is due from the first month, not years of
    overdue DRAs and returns."""

    def test_the_first_month_is_the_earliest_offered(self) -> None:
        taxes = dashboard.taxes_due(self.user, FEBRUARY_AFTER)

        assert taxes is not None
        assert [(due.month.year, due.month.month) for due in taxes.months] == [(YEAR, 7)]

    def test_no_return_is_listed_for_a_year_before_it(self) -> None:
        taxes = dashboard.taxes_due(self.user, datetime.date(YEAR + 1, 6, 1))

        assert taxes is not None
        whats = [each.what for each in taxes.dates]
        assert not any(str(YEAR - 1) in what for what in whats), whats
        assert any(f"for {YEAR}" in what for what in whats), whats

    def test_the_years_read_start_with_its_year(self) -> None:
        (taxed,) = dashboard.taxed_sellers(self.user, FEBRUARY_AFTER)

        assert taxed.years == (YEAR, YEAR + 1)

    def test_the_bell_lists_nothing_before_it(self) -> None:
        found = notifications.current(self.user, FEBRUARY_AFTER)

        titles = [each.title for each in found]
        assert any(f"July {YEAR}" in title for title in titles), titles
        assert not any(f"March {YEAR}" in title or str(YEAR - 1) in title for title in titles), titles


class CalendarFeedTests(FirstMonthTestCase):
    def _exported(self, today: datetime.date) -> str:
        with today_is(today):
            return export_user_calendar(self.user, "https://example.test", time_off=False, deadlines=True).replace(
                "\r\n ", ""
            )

    def test_a_month_before_it_is_not_an_event(self) -> None:
        exported = self._exported(datetime.date(YEAR + 1, 5, 15))

        assert f"for March {YEAR}" not in exported
        assert f"for July {YEAR}" in exported

    def test_a_year_before_it_carries_no_return(self) -> None:
        self.seller.first_month = datetime.date(YEAR + 1, 1, 1)
        self.seller.save()

        exported = self._exported(datetime.date(YEAR + 1, 5, 15))

        assert f"PIT-28 for {YEAR}" not in exported
        assert f"PIT-28 for {YEAR + 1}" in exported


class McpTests(CallerMixin, FirstMonthTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_the_seller_states_it(self) -> None:
        found = self.found("list_sellers")

        assert found["sellers"][0]["first_month"] == JOINED.isoformat()

    def test_a_month_before_it_owes_nothing(self) -> None:
        found = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert found["handled_elsewhere"] is True
        assert found["dra_owed"] is False
        assert [each["is_settled"] for each in found["obligations"]] == [False, False]
        assert [each["owed"] for each in found["obligations"]] == [False, False]

    def test_a_year_before_it_lists_no_dates(self) -> None:
        found = self.found("list_deadlines", {"seller_id": str(self.seller.id), "year": YEAR - 1})

        assert found["deadlines"] == []
        assert found["monthly"] == []

    def test_its_own_year_lists_its_months_as_handled_elsewhere(self) -> None:
        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert [month["handled_elsewhere"] for month in found["months"]] == [True] * 6 + [False] * 6
        assert found["next_due_month"] == 7


class VatUeTests(VatUeTestCase):
    """A month's VAT-UE before the first month was filed elsewhere, unless a return for it is kept
    here."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.first_month = JOINED
        self.seller.save()
        self._sale(self._contract(*GERMAN), 3, "4000.00")

    def test_a_month_before_it_is_not_listed(self) -> None:
        assert vatue.standings(self.seller, YEAR, set(), FEBRUARY_AFTER) == {}
        assert not vatue.owes(self.seller, YEAR, FEBRUARY_AFTER)

    def test_one_with_a_return_kept_here_is(self) -> None:
        VatUeReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            month=3,
            state=VatUeReturn.State.FILED,
            filed_on=datetime.date(YEAR, 4, 10),
            rows=vatue.stored(vatue.month(self.seller, YEAR, 3).rows),
        )

        assert list(vatue.standings(self.seller, YEAR, set(), FEBRUARY_AFTER)) == [3]


class SellerFormTests(SellerFormTestCase):
    def _form(self, seller: Seller | None = None) -> str:
        url = reverse("seller_edit", kwargs={"pk": seller.pk}) if seller else reverse("seller_create")

        return self.client.get(url).content.decode()

    def test_a_new_seller_is_offered_this_month(self) -> None:
        this_month = today_in_poland()
        page = self._form()

        assert f'<option value="{this_month.month}" selected>{this_month:%B}</option>' in page
        assert re.search(rf'id="first_month_year"[^>]*value="{this_month.year}"', page)

    def test_a_business_starting_later_is_offered_its_start_month(self) -> None:
        later = today_in_poland().replace(day=1) + datetime.timedelta(days=62)
        seller = Seller.objects.create(user=self.user, name="Later", country="PL", business_started_on=later)

        page = self._form(seller)

        assert f'<option value="{later.month}" selected>{later:%B}</option>' in page
        assert re.search(rf'id="first_month_year"[^>]*value="{later.year}"', page)

    def test_the_month_is_stored_as_its_first_day(self) -> None:
        self._post(reverse("seller_create"), first_month_month="7", first_month_year="2026")

        assert Seller.objects.get().first_month == datetime.date(2026, 7, 1)

    def test_a_month_before_the_start_is_refused(self) -> None:
        response = self._post(
            reverse("seller_create"),
            business_started_on="2020-03-15",
            first_month_month="1",
            first_month_year="2020",
        )

        self.assertContains(response, "Enter March 2020 or later.")
        assert not Seller.objects.exists()

    def test_a_month_in_a_year_no_page_is_for_is_refused(self) -> None:
        response = self._post(
            reverse("seller_create"),
            business_started_on="1985-03-15",
            first_month_month="12",
            first_month_year="1990",
        )

        self.assertContains(response, "Enter January 1991 or later.")
        assert not Seller.objects.exists()

    def test_a_month_without_a_year_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), first_month_year="")

        self.assertContains(response, "Enter the year.")
        assert not Seller.objects.exists()

    def test_a_year_that_is_not_one_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), first_month_year="20x6")

        self.assertContains(response, "Enter a valid year.")

    def test_a_month_after_this_one_is_refused(self) -> None:
        """A year typed into the future would leave nothing listed as due."""
        next_month = (today_in_poland().replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
        this_month = today_in_poland().replace(day=1)

        response = self._post(
            reverse("seller_create"),
            first_month_month=str(next_month.month),
            first_month_year=str(next_month.year),
        )

        self.assertContains(response, f"Enter {this_month:%B %Y} or earlier.")
        assert not Seller.objects.exists()

    def test_a_business_starting_later_may_start_with_its_start_month(self) -> None:
        later = (today_in_poland().replace(day=1) + datetime.timedelta(days=62)).replace(day=1)

        self._post(
            reverse("seller_create"),
            business_started_on=later.isoformat(),
            first_month_month=str(later.month),
            first_month_year=str(later.year),
        )

        assert Seller.objects.get().first_month == later

    def test_a_seller_abroad_has_none(self) -> None:
        self._post(reverse("seller_create"))
        seller = Seller.objects.get()

        self.client.post(reverse("seller_edit", kwargs={"pk": seller.pk}), {"name": seller.name, "country": "NL"})

        seller.refresh_from_db()
        assert seller.first_month is None
