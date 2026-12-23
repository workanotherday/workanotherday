"""A contract's page: its head and tabs, the Invoices tab, and the figures."""

import datetime
import decimal
import json
import re
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from wad.contract_page import figure
from wad.models import Contract, Holiday, Invoice, TimeOff, TimeUnit
from wad.templatetags.money import GAP
from wad.tests.clock import today_is
from wad.tests.factories import make_contract, make_seller, store_invoice
from wad.tests.http import HOLIDAY_API, holiday_entry

if TYPE_CHECKING:
    from wad.tests.http import Publisher

TODAY = datetime.date(2026, 11, 19)
D = decimal.Decimal


class FigureTests(SimpleTestCase):
    def test_a_count_is_grouped_as_amounts_are_and_has_a_decimal_only_where_it_has_one(self) -> None:
        assert figure(D("1612.5")) == f"1{GAP}612.5"
        assert figure(220) == "220"
        assert figure(0.5) == "0.5"
        assert figure(D("100.00")) == "100"
        assert figure(0) == "0"
        assert figure(-3.5) == "-3.5"
        assert figure(-0.5) == "-0.5"
        assert figure(-1234) == f"-1{GAP}234"


class HeadTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Muster AG",
            seller_country="PL",
            buyer_country="CH",
            rate=D(400),
            currency="CHF",
            start_date=datetime.date(2025, 3, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_the_head_names_the_terms_and_the_tab_shown(self) -> None:
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert "Poland to Switzerland" in page
        assert '<span class="money">CHF 400.00</span> a day' in page
        assert "1 Mar 2025 to 31 Dec 2026" in page
        assert re.search(r'class="tab" aria-current="page">Settings</a>', page)
        assert re.search(r'class="tab">Calendar</a>', page)

    def test_a_contract_not_invoiced_here_has_no_invoices_tab_nor_rate(self) -> None:
        self.contract.invoicing_enabled = False
        self.contract.save()

        page = self.client.get(reverse("calendar", kwargs={"pk": self.contract.pk})).content.decode()

        assert ">Invoices</a>" not in page
        assert "a day" not in page

    def test_one_that_was_invoiced_here_once_keeps_the_tab(self) -> None:
        store_invoice(self.contract, month=datetime.date(2026, 3, 1))
        self.contract.invoicing_enabled = False
        self.contract.save()

        page = self.client.get(reverse("calendar", kwargs={"pk": self.contract.pk})).content.decode()

        assert ">Invoices</a>" in page


class InvoicesTabTests(TestCase):
    """The contract's invoices by year, with every month over that has none yet."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Muster AG",
            seller=make_seller(self.user, "PL"),
            buyer_country="CH",
            rate=D(800),
            currency="CHF",
            start_date=datetime.date(2025, 12, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.december = self._issued(datetime.date(2025, 12, 1), paid_on=datetime.date(2026, 1, 20))
        self.september = self._issued(datetime.date(2026, 9, 1), paid_on=datetime.date(2026, 10, 28))
        self.october = self._issued(datetime.date(2026, 10, 1), due_date=datetime.date(2026, 12, 2))

    def _issued(
        self, month: datetime.date, *, paid_on: datetime.date | None = None, due_date: datetime.date | None = None
    ) -> Invoice:
        record = store_invoice(self.contract, month=month)
        Invoice.objects.filter(pk=record.pk).update(
            state=Invoice.State.ISSUED,
            issue_date=(month + datetime.timedelta(days=32)).replace(day=2),
            due_date=due_date,
            paid_on=paid_on,
        )
        record.refresh_from_db()

        return record

    def _get(self) -> tuple[str, list]:
        with today_is(TODAY):
            response = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk}))

        return response.content.decode(), response.context["years"]

    def test_the_years_come_latest_first_the_latest_open(self) -> None:
        page, years = self._get()

        assert [year.year for year in years] == [2026, 2025]
        assert '<div class="card"><div class="card-head"><h2>2026</h2>' in page
        assert re.search(
            r'<details class="card fold-card overflow-hidden"><summary class="card-head">.*?<h2>2025</h2>', page
        )

    def test_an_invoice_says_where_it_stands(self) -> None:
        _, years = self._get()
        rows = {row.invoice.number: row for row in years[0].rows if row.invoice}

        october = rows[self.october.number]
        assert (october.chip, october.issued, october.paid) == ("Issued", "2 Nov", "due 2 Dec, in 13 days")
        september = rows[self.september.number]
        assert (september.chip, september.paid) == ("Paid", "paid 28 Oct")
        # December's invoice was issued in the next year, which is said.
        (december,) = years[1].rows
        assert (december.issued, december.paid) == ("2 Jan 2026", "paid 20 Jan 2026")

    def test_an_invoice_past_its_due_date_is_late(self) -> None:
        Invoice.objects.filter(pk=self.october.pk).update(due_date=datetime.date(2026, 11, 9))

        _, years = self._get()
        row = next(row for row in years[0].rows if row.invoice == self.october)

        assert (row.chip, row.chip_class, row.paid) == ("10 days late", "chip-overdue", "was due 9 Nov")

    def test_each_month_over_and_not_invoiced_is_a_row_to_create_one_from(self) -> None:
        """Its work and what it would come to; November can't be invoiced yet."""
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2026, 8, 3), hours=8)

        page, years = self._get()
        to_invoice = [row for row in years[0].rows if row.invoice is None]

        assert [row.month.month for row in to_invoice] == [8, 7, 6, 5, 4, 3, 2, 1]
        august = to_invoice[0]
        assert (august.worked, august.total, august.chip) == ("20 days", D("16000.00"), "Not invoiced")
        url = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 8})
        assert f'<form method="post" action="{url}" novalidate>' in page
        assert '<button type="submit" class="btn btn-primary btn-row">Create invoice</button>' in page

    def test_a_month_is_offered_from_its_last_working_day(self) -> None:
        """30 November is booked off, so November can be invoiced from Friday the 27th, in the list
        and in New invoice's months, and not the day before."""
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2026, 11, 30), hours=8)
        november = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 11})

        for day, offered in ((26, False), (27, True)):
            with self.subTest(day=day), today_is(datetime.date(2026, 11, day)):
                tab = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).content.decode()
                index = self.client.get(reverse("invoices")).content.decode()
                months = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk})).content.decode()

                assert [f'action="{november}"' in page for page in (tab, index, months)] == [offered] * 3

    def test_months_before_the_first_month_are_not_offered(self) -> None:
        """A seller who joined in August invoiced January to July elsewhere: only August is a row."""
        seller = self.contract.seller
        seller.taxes_enabled = True
        seller.business_started_on = datetime.date(2025, 6, 2)
        seller.first_month = datetime.date(2026, 8, 1)
        seller.save()

        page, years = self._get()
        to_invoice = [row.month for year in years for row in year.rows if row.invoice is None]

        assert to_invoice == [datetime.date(2026, 8, 1)]
        july = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 7})
        assert july not in page

    def test_the_months_dialog_offers_no_month_before_the_first_month(self) -> None:
        """New invoice's list of months: August can be invoiced, July can't."""
        seller = self.contract.seller
        seller.taxes_enabled = True
        seller.business_started_on = datetime.date(2025, 6, 2)
        seller.first_month = datetime.date(2026, 8, 1)
        seller.save()

        with today_is(TODAY):
            page = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk})).content.decode()

        july = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 7})
        august = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 8})
        assert f'action="{july}"' not in page
        assert f'action="{august}"' in page

    def test_a_first_month_that_is_the_business_start_offers_every_month(self) -> None:
        """Business and Work Another Day both from August: nothing was handled elsewhere, so the
        months of a contract that started earlier are still offered, in the list and the dialog."""
        seller = self.contract.seller
        seller.taxes_enabled = True
        seller.business_started_on = datetime.date(2026, 8, 3)
        seller.first_month = datetime.date(2026, 8, 1)
        seller.save()

        _, years = self._get()
        with today_is(TODAY):
            dialog = self.client.get(reverse("monthly_summary", kwargs={"pk": self.contract.pk})).content.decode()

        assert [row.month.month for row in years[0].rows if row.invoice is None] == [8, 7, 6, 5, 4, 3, 2, 1]
        july = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": 2026, "month": 7})
        assert f'action="{july}"' in dialog

    def test_a_first_month_kept_while_taxes_are_off_offers_every_month(self) -> None:
        """The first month counts only while taxes are kept here."""
        seller = self.contract.seller
        seller.first_month = datetime.date(2026, 8, 1)
        seller.save()

        _, years = self._get()
        to_invoice = [row.month.month for row in years[0].rows if row.invoice is None]

        assert to_invoice == [8, 7, 6, 5, 4, 3, 2, 1]

    def test_a_contract_not_invoiced_here_has_no_months_to_invoice(self) -> None:
        self.contract.invoicing_enabled = False
        self.contract.save()

        page, years = self._get()

        assert all(row.invoice for year in years for row in year.rows)
        assert "New invoice" not in page

    def test_each_year_adds_up_what_it_invoiced_and_what_is_owed(self) -> None:
        _, years = self._get()

        assert years[0].invoiced == (("CHF", D("28800.00")),)
        assert years[0].outstanding == (("CHF", D("14400.00")),)
        assert years[1].outstanding == ()

    def test_a_correction_sits_above_what_it_corrects_and_counts_its_difference(self) -> None:
        correction = Invoice.objects.create(
            contract=self.contract,
            user=self.user,
            number="202610-KOR-1",
            issue_date=TODAY,
            currency="CHF",
            period_start=self.october.period_start,
            period_end=self.october.period_end,
            state=Invoice.State.ISSUED,
            corrects=self.october,
        )
        correction.lines.create(description="Work", quantity=D(15), unit_net_price=D(800), position=0)

        _, years = self._get()
        rows = [row for row in years[0].rows if row.invoice]

        assert [row.invoice for row in rows[:2]] == [correction, self.october]
        assert (rows[0].tag, rows[0].total) == ("Correction", D("-2400.00"))
        assert rows[1].tag == "Corrected"
        assert years[0].invoiced == (("CHF", D("26400.00")),)
        assert years[0].outstanding == (("CHF", D("12000.00")),)

    def _correction(self, invoice: Invoice, number: str) -> Invoice:
        correction = Invoice.objects.create(
            contract=self.contract,
            user=self.user,
            number=number,
            issue_date=TODAY,
            currency="CHF",
            period_start=invoice.period_start,
            period_end=invoice.period_end,
            state=Invoice.State.ISSUED,
            corrects=invoice,
        )
        correction.lines.create(description="Work", quantity=D(15), unit_net_price=D(800), position=0)

        return correction

    def test_each_invoice_of_a_month_has_its_corrections_above_it(self) -> None:
        """A month can hold two invoices: each correction sits over the one it corrects, not the other."""
        second = self._issued(datetime.date(2026, 10, 1), due_date=datetime.date(2026, 12, 2))
        correction = self._correction(self.october, "202610-KOR-1")
        of_correction = self._correction(correction, "202610-KOR-2")

        _, years = self._get()
        october = [row.invoice for row in years[0].rows if row.invoice and row.month.month == 10]

        assert october == [second, of_correction, correction, self.october]

    def test_a_seller_abroad_s_unpaid_invoices_are_said_to_be_untracked(self) -> None:
        """Its payments are not recorded, so what it is owed is not known, which the foot says."""
        Invoice.objects.filter(pk=self.october.pk).update(seller_country="NL")

        page, years = self._get()

        assert (years[0].outstanding, years[0].untracked) == ((), True)
        assert (years[1].outstanding, years[1].untracked) == ((), False)
        assert '<span class="text-subtle">not tracked</span>' in page

    def test_the_page_costs_no_query_per_invoice(self) -> None:
        """Read off rows already loaded: a year of invoices must not be asked about one by one."""
        with CaptureQueriesContext(connection) as three:
            self._get()

        for month in range(1, 8):
            self._issued(datetime.date(2026, month, 1), due_date=datetime.date(2026, 12, 2))

        with CaptureQueriesContext(connection) as ten:
            self._get()

        assert len(ten) == len(three)


class BookingRedrawTests(TestCase):
    """Book off and Clear days off act on the year shown, outside invoiced months, and redraw what they changed."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2027, 12, 31),
        )
        for day in (datetime.date(2026, 5, 5), datetime.date(2027, 5, 5)):
            for country in ("NL", "CH"):
                Holiday.objects.create(
                    country_code=country, year=day.year, date=day, name="Holiday", fetched_at=timezone.now()
                )

    def _book(self, year: int, path: str = "bulk_book") -> str:
        with today_is(datetime.date(2026, 1, 1)):
            response = self.client.post(
                reverse(path, kwargs={"pk": self.contract.pk}),
                {"mode": "overlap", "year": str(year)},
                HTTP_HX_REQUEST="true",
            )

        return response.content.decode()

    def test_only_the_year_shown_is_booked(self) -> None:
        """From 2027's page, 2027's holidays: the note beside the button counts that year's."""
        self._book(2027)

        assert list(TimeOff.objects.filter(contract=self.contract).values_list("date", flat=True)) == [
            datetime.date(2027, 5, 5)
        ]

    def test_clearing_leaves_the_other_years_alone(self) -> None:
        self._book(2026)
        self._book(2027)

        self._book(2026, "clear_time_off")

        assert list(TimeOff.objects.filter(contract=self.contract).values_list("date", flat=True)) == [
            datetime.date(2027, 5, 5)
        ]

    def test_days_gone_by_are_booked_and_counted(self) -> None:
        """Days off taken before the user started here count against the cap: the past is booked too."""
        with today_is(datetime.date(2026, 6, 1)):
            choices = self.client.get(f"/contracts/{self.contract.pk}/?year=2026").context["holiday_choices"]
            self.client.post(reverse("bulk_book", kwargs={"pk": self.contract.pk}), {"mode": "overlap", "year": "2026"})

        assert choices[2] == ("overlap", "Nationwide holidays in both", "1 weekday in 2026")
        assert list(TimeOff.objects.values_list("date", flat=True)) == [datetime.date(2026, 5, 5)]

    def test_a_month_invoiced_is_left_and_not_counted(self) -> None:
        """An issued invoice has billed its month: booking or clearing holidays leaves it, and the note says so."""
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2026, 5, 5), hours=8)
        with today_is(datetime.date(2026, 6, 1)):
            invoice = store_invoice(self.contract, month=datetime.date(2026, 5, 1))
            invoice.state = Invoice.State.ISSUED
            invoice.save()
            choices = self.client.get(f"/contracts/{self.contract.pk}/?year=2026").context["holiday_choices"]
            later = self.client.get(f"/contracts/{self.contract.pk}/?year=2027").context["holiday_choices"]
            self._book(2026, "clear_time_off")

        assert choices[2] == ("overlap", "Nationwide holidays in both", "0 weekdays in 2026 outside invoiced months")
        assert later[2] == ("overlap", "Nationwide holidays in both", "1 weekday in 2027")
        assert list(TimeOff.objects.values_list("date", flat=True)) == [datetime.date(2026, 5, 5)]

    def test_a_month_whose_invoice_is_in_flight_is_left(self) -> None:
        """An invoice sent to KSeF may yet be accepted, binding as it stands: its month is not rebooked meanwhile."""
        with today_is(datetime.date(2026, 6, 1)):
            invoice = store_invoice(self.contract, month=datetime.date(2026, 5, 1))
            invoice.state = Invoice.State.SENDING
            invoice.save()
        self._book(2026)

        assert not TimeOff.objects.exists()

    def test_a_draft_leaves_its_month_open(self) -> None:
        """Only an issued invoice settles a month: a draft is drawn up again from the calendar."""
        with today_is(datetime.date(2026, 6, 1)):
            store_invoice(self.contract, month=datetime.date(2026, 5, 1))
        self._book(2026)

        assert list(TimeOff.objects.values_list("date", flat=True)) == [datetime.date(2026, 5, 5)]

    def test_only_the_year_shown_is_drawn_again(self) -> None:
        page = self._book(2026)

        assert TimeOff.objects.filter(contract=self.contract).count() == 1
        assert re.search(r'id="day-2026-05-05"[^>]*day-off day-marked[^>]* hx-swap-oob="true"', page)
        assert "day-2027-05-05" not in page
        assert '<span id="off-2026-05" class="flex gap-1.5" hx-swap-oob="true">' in page
        assert "of 61 days off left in 2026" in page


class BookingFetchTests(TestCase):
    """A booking asks for holidays only of the countries its choice names, in the year shown and those beside it."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            seller_country="NL",
            buyer_country="CH",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2030, 12, 31),
        )
        self.publisher.add_holiday("NL", datetime.date(2027, 4, 27), "Koningsdag")
        for country in ("NL", "CH"):
            for year in (2026, 2027, 2028):
                self.publisher.add_country_year(country, year)
        # A region with a holiday of its own, so that no test's regional day is one of every region listed.
        self.publisher.add_holiday("CH", datetime.date(2027, 3, 1), "Jahrestag der Republik", ("CH-NE",))

    def _asked(self, mode: str, today: datetime.date = datetime.date(2027, 1, 4)) -> list[str]:
        self.publisher.requests.clear()
        with today_is(today):
            self.client.post(reverse("bulk_book", kwargs={"pk": self.contract.pk}), {"mode": mode, "year": "2027"})

        return [
            request.url.path.removeprefix("/api/v3/PublicHolidays/")
            for request in self.publisher.requests
            if request.url.host == HOLIDAY_API
        ]

    def test_one_country_s_holidays_are_fetched_for_the_year_shown_and_those_beside_it(self) -> None:
        assert self._asked("home") == ["2027/NL", "2026/NL", "2028/NL"]
        assert list(TimeOff.objects.values_list("date", flat=True)) == [datetime.date(2027, 4, 27)]

    def test_both_countries_are_fetched_for_holidays_in_both(self) -> None:
        assert self._asked("overlap") == ["2027/NL", "2026/NL", "2028/NL", "2027/CH", "2026/CH", "2028/CH"]

    def test_a_year_gone_by_is_fetched_and_booked(self) -> None:
        assert self._asked("home", today=datetime.date(2028, 1, 4)) == ["2027/NL", "2026/NL", "2028/NL"]

        assert list(TimeOff.objects.values_list("date", flat=True)) == [datetime.date(2027, 4, 27)]

    def test_a_holiday_of_the_year_in_the_next_one_s_list_is_counted_booked_and_cleared(self) -> None:
        """As the United States' New Year's Day of 2028 is observed on Friday 31 December 2027."""
        observed = datetime.date(2027, 12, 31)
        self.publisher.answers_with("CH", 2028, [holiday_entry(observed, "Neujahr")])

        page = self.client.get(f"/contracts/{self.contract.pk}/", {"year": "2027"})
        self.assertContains(page, "Neujahr")
        assert ("client", "Nationwide holidays in Switzerland", "1 weekday in 2027") in page.context["holiday_choices"]

        self._asked("client")
        assert list(TimeOff.objects.values_list("date", flat=True)) == [observed]

        self.client.post(reverse("clear_time_off", kwargs={"pk": self.contract.pk}), {"mode": "client", "year": "2027"})
        assert not TimeOff.objects.exists()

    def test_only_nationwide_public_holidays_are_counted_and_booked(self) -> None:
        """A region's holiday and a day that is not public stay on the calendar, labelled."""
        nationwide, regional, observed = (datetime.date(2027, month, 27) for month in (4, 5, 7))
        self.publisher.add_holiday("CH", nationwide, "Feiertag")
        self.publisher.add_holiday("CH", regional, "Fronleichnam", ("CH-LU", "CH-UR"))
        self.publisher.add_holiday("NL", regional, "Sacramentsdag")
        self.publisher.add_holiday("CH", observed, "Gedenktag", types=("Observance",))

        page = self.client.get(f"/contracts/{self.contract.pk}/", {"year": "2027"})
        self.assertContains(page, 'data-client="Fronleichnam (regional)"')
        self.assertContains(page, 'data-client="Gedenktag (not a public holiday)"')
        assert [note for _, _, note in page.context["holiday_choices"]] == [
            "2 weekdays in 2027",
            "1 weekday in 2027",
            "1 weekday in 2027",
            "2 weekdays in 2027",
        ]

        for mode, booked in (("client", {nationwide}), ("overlap", {nationwide}), ("union", {nationwide, regional})):
            TimeOff.objects.all().delete()
            self._asked(mode)
            assert set(TimeOff.objects.values_list("date", flat=True)) == booked, mode

    def test_a_holiday_of_northern_ireland_is_booked_for_a_client_there(self) -> None:
        """Its holidays come in the United Kingdom's list, as those of one region."""
        self.contract.buyer.country = "XI"
        self.contract.buyer.save()
        boyne = datetime.date(2027, 7, 12)
        self.publisher.add_holiday("GB", boyne, "Battle of the Boyne", ("GB-NIR",))
        self.publisher.add_holiday("GB", datetime.date(2027, 11, 30), "Saint Andrew's Day", ("GB-SCT",))
        for year in (2026, 2028):
            self.publisher.add_country_year("GB", year)

        response = self.client.post(
            reverse("bulk_book", kwargs={"pk": self.contract.pk}),
            {"mode": "client", "year": "2027"},
            HTTP_HX_REQUEST="true",
        )

        assert list(TimeOff.objects.values_list("date", flat=True)) == [boyne]
        self.assertContains(response, 'data-client="Battle of the Boyne"')

    def test_a_regional_day_already_booked_stays_booked(self) -> None:
        regional = datetime.date(2027, 5, 27)
        self.publisher.add_holiday("CH", regional, "Fronleichnam", ("CH-LU", "CH-UR"))
        TimeOff.objects.create(contract=self.contract, date=regional, hours=8)

        for path in ("bulk_book", "clear_time_off"):
            self.client.post(reverse(path, kwargs={"pk": self.contract.pk}), {"mode": "client", "year": "2027"})

        assert list(TimeOff.objects.values_list("date", flat=True)) == [regional]

    def test_a_regional_day_drawn_again_keeps_its_label(self) -> None:
        self.publisher.add_holiday("CH", datetime.date(2027, 5, 27), "Fronleichnam", ("CH-LU", "CH-UR"))
        self.client.get(f"/contracts/{self.contract.pk}/", {"year": "2027"})

        response = self.client.post(
            reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "2027-05-27"}), HTTP_HX_REQUEST="true"
        )

        self.assertContains(response, 'data-client="Fronleichnam (regional)"')


class DaysCardTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _summary(self, contract: Contract):  # noqa: ANN202
        return self.client.get(f"/contracts/{contract.pk}/?year=2026").context

    def test_a_cap_above_the_year_s_weekdays_leaves_no_days_off(self) -> None:
        """Rather than fewer than none: 2026 has 261 weekdays, and a cap of 300 leaves none to book."""
        contract = make_contract(
            self.user, max_working_days=300, start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31)
        )

        summary = self._summary(contract)["summary"]
        assert (summary.figure, summary.of, summary.over) == ("0", "of 0 days off left in 2026", False)

        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 16), hours=8)
        summary = self._summary(contract)["summary"]
        assert (summary.figure, summary.of, summary.over) == ("1", "day off more than needed in 2026", True)

    def test_a_month_counts_only_the_days_off_inside_the_term(self) -> None:
        """A term edited inward leaves its days off outside it behind, which the card leaves out too."""
        contract = make_contract(
            self.user, max_working_days=200, start_date=datetime.date(2026, 3, 16), end_date=datetime.date(2026, 12, 31)
        )
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 2), hours=8)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 17), hours=8)

        months = self._summary(contract)["months"]

        assert months[2]["off"] == "1"


class SettingsFormTests(TestCase):
    """The contract's Settings: what fixes its unit, and the email preview's wording and values."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            seller=make_seller(self.user, "PL"),
            buyer_country="CH",
            rate=D(800),
            currency="CHF",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def _page(self, url_name: str = "contract_settings") -> str:
        kwargs = {"pk": self.contract.pk} if url_name == "contract_settings" else {}
        with today_is(TODAY):
            return self.client.get(reverse(url_name, kwargs=kwargs)).content.decode()

    def _values(self, page: str) -> dict:
        found = re.search(r'<script id="email-values" type="application/json">(.*?)</script>', page)
        assert found is not None
        return json.loads(found.group(1))

    def test_what_fixes_the_unit_is_said_under_it(self) -> None:
        assert self.contract.unit_lock_reason(TimeUnit.HOUR) == ""

        store_invoice(self.contract, month=datetime.date(2026, 3, 1))
        assert self.contract.unit_lock_reason(TimeUnit.HOUR) == "This contract has invoices."
        assert self.contract.unit_lock_reason(TimeUnit.NONE) == ""

        TimeOff.objects.create(contract=self.contract, date=datetime.date(2026, 3, 16), hours=8)
        assert self.contract.unit_lock_reason(TimeUnit.HOUR) == "Days off are booked on this contract."
        assert self.contract.unit_lock_reason(TimeUnit.NONE) == "Days off are booked on this contract."
        assert "Days off are booked on this contract." in self._page()

    def test_the_preview_is_of_the_latest_invoice(self) -> None:
        """Its number and dates, and the application's own wording with the due date it states."""
        store_invoice(self.contract, month=datetime.date(2026, 9, 1))
        latest = store_invoice(self.contract, month=datetime.date(2026, 10, 1))
        Invoice.objects.filter(pk=latest.pk).update(due_date=datetime.date(2026, 12, 2))

        page = self._page()
        values = self._values(page)

        assert (values["number"], values["period"], values["due_date"]) == (
            latest.number,
            "October 2026",
            "2 December 2026",
        )
        assert f'<span class="figures">{latest.number}.pdf</span>' in page
        assert 'placeholder="Invoice {number} from {seller_name}"' in page
        assert "Due: {due_date}" in page

    def test_with_no_invoice_the_preview_is_of_the_month_just_over(self) -> None:
        """Numbered as its first invoice would be, and with no due date, which leaves the line out."""
        page = self._page()
        values = self._values(page)

        assert (values["number"], values["period"], values["issue_date"], values["due_date"]) == (
            "202610-1",
            "October 2026",
            "1 November 2026",
            "",
        )
        assert "Due: {due_date}" not in page

    def test_a_new_contract_previews_the_month_just_over(self) -> None:
        assert self._values(self._page("contract_create"))["number"] == "202610-1"
