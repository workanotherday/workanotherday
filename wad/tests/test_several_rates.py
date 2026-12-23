"""The ryczalt of a year with several rates, in figures worked out by hand from the ryczalt act:
the deductions split between the rates (art. 11 ust. 3), and the 12.5% on what the services of
art. 12 ust. 1 pkt 4 earn over 100 000 zl a year, from the choice on a contract or an entry on."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import json
import zipfile

from django.test import override_settings
from django.urls import reverse

from wad import entries, ewidencja, export, joining, jpk, obligations
from wad.mcp import tools
from wad.models import RISING_RATE, RYCZALT_RATE, Invoice, RegisterEntry, RyczaltRate, Seller
from wad.tests.clock import today_is
from wad.tests.factories import store_correction, store_invoice
from wad.tests.taxpayer import YEAR, TaxpayerTestCase, last_day, month
from wad.tests.test_register_entries import EntriesTestCase

D = decimal.Decimal

RYCZALT_12 = D("12.00")
RYCZALT_12_5 = D("12.50")
RYCZALT_8_5 = D("8.50")


def entry(amount: str, rate: decimal.Decimal, *, month: int = 1, rises: bool = False) -> ewidencja.Entry:
    day = datetime.date(YEAR, month, 10)
    return ewidencja.Entry(
        position=0,
        entered_on=day,
        revenue_date=day,
        document=f"{month}/{YEAR}",
        amount=D(amount),
        rate=rate,
        rate_rises=rises,
        kind=ewidencja.EntryKind.INVOICE,
    )


def year(*entries: ewidencja.Entry, social: str = "0", health: str = "0") -> ewidencja.Year:
    return ewidencja.Year(seller=Seller(), year=YEAR, entries=entries, social_paid=D(social), health_paid=D(health))


def split(*entries: ewidencja.Entry) -> list[tuple[decimal.Decimal, decimal.Decimal]]:
    return [(each.rate, each.amount) for each in ewidencja.over_limit(entries)]


class TestApportioned:
    def test_the_parts_come_to_the_whole(self) -> None:
        """A third of 100.00 is 33.33, and the grosz left goes to one of them."""
        parts = ewidencja.apportioned(D("100.00"), [D(1), D(1), D(1)])

        assert parts == [D("33.34"), D("33.33"), D("33.33")]

    def test_what_rounding_leaves_goes_to_the_part_it_took_the_most_from(self) -> None:
        """10.00 by 1:2:4 is 1.428..., 2.857... and 5.714...: the second lost the most."""
        parts = ewidencja.apportioned(D("10.00"), [D(1), D(2), D(4)])

        assert parts == [D("1.43"), D("2.86"), D("5.71")]

    def test_nothing_to_go_by_takes_nothing(self) -> None:
        assert ewidencja.apportioned(D("10.00"), [D(0), D(0)]) == [D(0), D(0)]


class TestYear:
    def test_the_deductions_are_split_by_revenue(self) -> None:
        """120 000 at 12% and 60 000 at 8.5% are 66.67% and 33.33% of the year, in the two places
        PIT-28 states. Social of 19 000 splits into 12 667.30 and 6 332.70, and half the health
        contribution, 5 000, by the revenue itself into 3 333.33 and 1 666.67. That leaves
        103 999.37 and 52 000.63, so bases of 103 999 and 52 001, and 12 479.88 + 4 420.09."""
        built = year(
            entry("120000.00", RYCZALT_12), entry("60000.00", RYCZALT_8_5), social="19000.00", health="10000.00"
        )

        twelve, eight = built.by_rate

        assert (twelve.rate, twelve.revenue, twelve.deducted, twelve.base) == (
            RYCZALT_12,
            D("120000.00"),
            D("16000.63"),
            D(103999),
        )
        assert (eight.rate, eight.revenue, eight.deducted, eight.base) == (
            RYCZALT_8_5,
            D("60000.00"),
            D("7999.37"),
            D(52001),
        )
        assert (built.taxable, built.base, built.tax) == (D("156000.00"), D(156000), D(16900))

    def test_research_pays_12_5_over_100_000(self) -> None:
        """240 000 zl: 8 500 on the first 100 000, and 17 500 on the other 140 000."""
        built = year(*ewidencja.over_limit([entry("240000.00", RYCZALT_8_5, rises=True)]))

        assert built.tax == D(26000)

    def test_the_limit_is_on_revenue_before_the_deductions(self) -> None:
        """130 000 of research and 50 000 at 12%, with 12 000 of social and 6 000 of health paid.
        30 000 is over the limit, though the deductions would bring the research under 130 000. The
        shares are 16.67% (12.5%), 27.78% (12%) and 55.55% (8.5%), the hundredth left going to those
        that lost the most by rounding: 2 000.40, 3 333.60 and 6 666.00 of social, 500.00, 833.33
        and 1 666.67 of health. Bases of 27 500, 45 833 and 91 667: 3 437.50, 5 499.96, 7 791.70."""
        built = year(
            *ewidencja.over_limit([entry("130000.00", RYCZALT_8_5, rises=True), entry("50000.00", RYCZALT_12)]),
            social="12000.00",
            health="6000.00",
        )

        assert [(share.rate, share.base) for share in built.by_rate] == [
            (RYCZALT_12_5, D(27500)),
            (RYCZALT_12, D(45833)),
            (RYCZALT_8_5, D(91667)),
        ]
        assert built.tax == D(16729)

    def test_a_deduction_larger_than_the_revenue_leaves_nothing_to_tax(self) -> None:
        built = year(entry("300.00", RYCZALT_12), entry("100.00", RYCZALT_8_5), social="5000.00", health="900.00")

        assert (built.taxable, built.tax) == (D(0), D(0))

    def test_a_rate_with_less_than_nothing_takes_no_deduction(self) -> None:
        """A correction follows the rate of its invoice, so it takes nothing off the other rate."""
        built = year(entry("50000.00", RYCZALT_12), entry("-4000.00", RYCZALT_8_5), social="2000.00")

        assert [(share.rate, share.deducted) for share in built.by_rate] == [(RYCZALT_12, D("2000.00"))]
        assert built.tax == D(5760)


class TestOverLimit:
    def test_the_entry_that_crosses_the_limit_becomes_two(self) -> None:
        """80 000 is under the limit. 20 000 of the next 50 000 fills it, and 30 000 is over."""
        assert split(
            entry("80000.00", RYCZALT_8_5, month=1, rises=True),
            entry("50000.00", RYCZALT_8_5, month=2, rises=True),
            entry("10000.00", RYCZALT_8_5, month=3, rises=True),
        ) == [
            (RYCZALT_8_5, D("80000.00")),
            (RYCZALT_8_5, D("20000.00")),
            (RYCZALT_12_5, D("30000.00")),
            (RYCZALT_12_5, D("10000.00")),
        ]

    def test_exactly_the_limit_stays_at_the_lower_rate(self) -> None:
        assert split(entry("100000.00", RYCZALT_8_5, rises=True)) == [(RYCZALT_8_5, D("100000.00"))]

    def test_only_the_services_of_that_point_count(self) -> None:
        """Other services at 8.5% stay there and don't use the limit up."""
        assert split(
            entry("150000.00", RYCZALT_8_5),
            entry("90000.00", RYCZALT_8_5, rises=True),
            entry("70000.00", RYCZALT_12),
        ) == [
            (RYCZALT_8_5, D("150000.00")),
            (RYCZALT_8_5, D("90000.00")),
            (RYCZALT_12, D("70000.00")),
        ]

    def test_a_correction_is_taken_off_the_part_over_the_limit_first(self) -> None:
        """130 000 less 45 000 is 85 000 for the year, all of it under the limit."""
        assert split(
            entry("130000.00", RYCZALT_8_5, month=1, rises=True),
            entry("-45000.00", RYCZALT_8_5, month=2, rises=True),
        ) == [
            (RYCZALT_8_5, D("100000.00")),
            (RYCZALT_12_5, D("30000.00")),
            (RYCZALT_8_5, D("-15000.00")),
            (RYCZALT_12_5, D("-30000.00")),
        ]

    def test_a_correction_is_taken_off_what_another_register_entered_over_the_limit(self) -> None:
        """Another register split its 130 000 already. The 45 000 taken off are 30 000 of the part it
        entered at 12.5% and 15 000 of the rest."""
        assert split(
            entry("100000.00", RYCZALT_8_5, month=1, rises=True),
            entry("30000.00", RYCZALT_12_5, month=1),
            entry("-45000.00", RYCZALT_8_5, month=2, rises=True),
        )[2:] == [(RYCZALT_8_5, D("-15000.00")), (RYCZALT_12_5, D("-30000.00"))]

    def test_an_invoice_another_register_split_keeps_its_two_rows(self) -> None:
        """Whichever of the two comes first, the 20 000 that fill the limit stay under it."""
        assert split(
            entry("80000.00", RYCZALT_8_5, month=1, rises=True),
            entry("30000.00", RYCZALT_12_5, month=2),
            entry("20000.00", RYCZALT_8_5, month=2, rises=True),
            entry("10000.00", RYCZALT_8_5, month=3, rises=True),
        )[1:] == [
            (RYCZALT_12_5, D("30000.00")),
            (RYCZALT_8_5, D("20000.00")),
            (RYCZALT_12_5, D("10000.00")),
        ]

    def test_an_entry_of_nothing_stays_one_row(self) -> None:
        """A correction of the description alone is still a document in the register."""
        assert split(entry("0.00", RYCZALT_8_5, rises=True)) == [(RYCZALT_8_5, D("0.00"))]


class TestMonth:
    def test_a_rate_with_no_revenue_in_the_month_has_no_share(self) -> None:
        shares = ewidencja.month_by_rate({RYCZALT_12_5: D(0), RYCZALT_8_5: D("20000.00")}, D("700.00"))

        assert [(share.rate, share.base) for share in shares] == [(RYCZALT_8_5, D(19300))]

    def test_a_month_splits_its_deduction_by_its_own_revenue(self) -> None:
        """30 000 at 17% and 20 000 at 8.5% take 3/5 and 2/5 of 1 750: 1 050 and 700. 17% of
        28 950 is 4 921.50 and 8.5% of 19 300 is 1 640.50, together 6 562."""
        shares = ewidencja.month_by_rate({D(17): D("30000.00"), RYCZALT_8_5: D("20000.00")}, D("1750.00"))

        assert [(share.deducted, share.base) for share in shares] == [(D("1050.00"), D(28950)), (D("700.00"), D(19300))]
        assert ewidencja.month_tax(shares) == D(6562)


RISES = "8.50-rising"


class ChoiceTests(TaxpayerTestCase):
    """The 8.5% that rises chosen on a contract, and what its invoices then are in the register."""

    def _save_contract(self, rate: str):  # noqa: ANN202
        return self.client.post(
            reverse("contract_settings", kwargs={"pk": self.contract.pk}),
            {
                "name": "FENNWERK",
                "start_date": self.contract.start_date.isoformat(),
                "end_date": self.contract.end_date.isoformat(),
                "seller": str(self.seller.pk),
                "buyer": str(self.buyer.pk),
                "invoicing_enabled": "1",
                "rate": "1000",
                "currency": "CHF",
                "ryczalt_rate": rate,
            },
        )

    def _choose(self) -> None:
        self.contract.ryczalt_rate, self.contract.rate_rises = RISING_RATE
        self.contract.save()

    def _rows(self, year: int = YEAR) -> list[tuple[str, decimal.Decimal, decimal.Decimal]]:
        return [(row.document, row.rate, row.amount) for row in ewidencja.register(self.seller, year).entries]

    def _month(self, number: int) -> obligations.Month:
        return next(
            each for each in obligations.schedule(self.seller, YEAR, holidays=set()).months if each.month == number
        )

    def test_the_contract_form_saves_the_choice_and_shows_it_chosen(self) -> None:
        assert self._save_contract(RISES).status_code == 302

        self.contract.refresh_from_db()
        assert (self.contract.ryczalt_rate, self.contract.rate_rises) == (RYCZALT_8_5, True)
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        assert page.context["selected_ryczalt_rate"] == RISES

    def test_plain_8_5_stays_plain(self) -> None:
        """It clears the choice, and is what a contract that never made it is shown at."""
        self._choose()
        self._save_contract("8.50")

        self.contract.refresh_from_db()
        assert (self.contract.ryczalt_rate, self.contract.rate_rises) == (RYCZALT_8_5, False)
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        assert page.context["selected_ryczalt_rate"] == "8.50"

    def test_no_other_rate_rises_and_a_contract_is_not_at_12_5(self) -> None:
        for sent in ("12.00-rising", "12.50", "8.50-", "8.50+"):
            with self.subTest(sent):
                self.assertContains(self._save_contract(sent), "Choose a ryczałt rate.")

    def test_choosing_it_reaches_the_drafts_and_nothing_issued(self) -> None:
        self.contract.ryczalt_rate = RYCZALT_8_5
        self.contract.save()
        issued = self._issued(3)
        self._rate(last_day(4), "4.0000")
        draft = store_invoice(self.contract, month=month(4), lines=[("Research", D(10), D("1000.00"))])

        self._save_contract(RISES)

        for record, rises in ((draft, True), (issued, False)):
            record.refresh_from_db()
            assert (record.ryczalt_rate, record.rate_rises) == (RYCZALT_8_5, rises)

    def test_the_form_says_that_this_years_invoices_at_plain_8_5_are_left_out_of_the_limit(self) -> None:
        """They keep the rate they were issued at, so the figures can come out too low."""
        said = f"Invoices for {YEAR} at plain 8.5% don't count towards the 100 000 zł"
        url = reverse("contract_settings", kwargs={"pk": self.contract.pk})
        record = self._issued(3)

        for rate, rises, issued_at_plain in (
            (RYCZALT_8_5, False, True),
            (RYCZALT_8_5, True, False),
            (RYCZALT_12, False, False),
        ):
            with self.subTest(rate=rate, rises=rises):
                Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=rate, rate_rises=rises)
                with today_is(datetime.date(YEAR, 6, 1)):
                    page = self.client.get(url).content.decode()
                assert (said in page) == issued_at_plain

    def test_an_assistant_is_not_told_to_produce_the_pit_28_of_a_year_at_several_rates(self) -> None:
        self._choose()
        self._issued(3, days="10")
        arguments = {"seller_id": str(self.seller.pk), "year": YEAR}

        def note() -> str:
            dates = tools.list_deadlines(self.user, arguments)["deadlines"]
            return next(each["note"] for each in dates if each["what"] == f"PIT-28 for {YEAR}")

        assert "Produce it on the year's PIT-28 tab" in note()

        self._issued(4, days="20")

        assert "Produce it" not in note()
        assert "File it in e-Urząd Skarbowy" in note()

    @override_settings(CANONICAL_HOST="wad.example.com")
    def test_a_draft_an_assistant_creates_follows_the_contract(self) -> None:
        self._choose()
        self._rate(last_day(5), "4.0000")

        answer = tools.create_invoice_draft(
            self.user,
            {
                "contract_id": str(self.contract.pk),
                "year": YEAR,
                "month": 5,
            },
        )

        assert Invoice.objects.get(pk=answer["id"]).rate_rises
        assert "rate_rises" not in json.dumps(answer, default=str)

    def test_an_invoice_stored_without_a_rate_takes_both_from_its_contract(self) -> None:
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=None)
        self._choose()

        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        record.refresh_from_db()
        assert (record.ryczalt_rate, record.rate_rises) == (RYCZALT_8_5, True)

    def test_a_correction_and_an_fx_difference_follow_the_invoice(self) -> None:
        """120 000 in March, corrected to 108 000, and paid in May for 2 000 more. The correction takes
        12 000 off the 20 000 over the limit, whatever the contract is at when it is drawn up."""
        self._choose()
        record = self._issued(3, days="30")
        self._save_contract("12.00")
        self.client.post(
            reverse("invoice_correct", kwargs={"pk": record.pk}),
            {
                "reason": "Wrong number of days",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Research"],
                "days": ["27"],
                "rate": ["1000.00"],
            },
        )
        correction = record.corrections.get()
        assert (correction.ryczalt_rate, correction.rate_rises) == (RYCZALT_8_5, True)
        Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.ISSUED)
        self._paid(record, datetime.date(YEAR, 5, 5), "4.1000")

        assert self._rows() == [
            (record.number, RYCZALT_8_5, D("100000.00")),
            (record.number, RYCZALT_12_5, D("20000.00")),
            (correction.number, RYCZALT_12_5, D("-12000.00")),
            (record.number, RYCZALT_12_5, D("2700.00")),
        ]

    def test_a_price_cut_larger_than_its_month_comes_off_the_next_at_each_rate(self) -> None:
        """120 000 in January, 40 000 of it cut in February, and 60 000 in March: 140 000 for the year.
        February's cut takes the 20 000 over the limit and 20 000 of the rest. March fills the limit
        again with 20 000, and earns 40 000 over it, so it owes 12.5% of 20 000 and nothing at 8.5%."""
        self._choose()
        january = self._issued(1, days="30")
        store_correction(
            january, "-40000.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, 2, 10)
        )
        self._issued(3, days="15")

        assert [self._month(number).tax for number in (1, 2, 3)] == [D(11000), D(0), D(2500)]
        schedule = obligations.schedule(self.seller, YEAR, holidays=set())
        assert schedule.annual_tax == D(13500)
        assert schedule.annual_tax == sum(each.tax for each in schedule.months)

    def test_a_month_tells_a_cut_it_takes_from_one_it_leaves_at_another_rate(self) -> None:
        """April cuts 10 000 off January's 12%, with nothing else billed. May bills 10 000 at 12%,
        which takes it, and cuts 8 000 off March's 8.5%, which waits for June."""
        january = self._issued(1)
        march = self._issued(3)
        Invoice.objects.filter(pk=march.pk).update(ryczalt_rate=RYCZALT_8_5)
        march.refresh_from_db()
        for record, amount, on in ((january, "-10000.00", (4, 10)), (march, "-8000.00", (5, 10))):
            store_correction(
                record, amount, cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, *on)
            )
        self._issued(5, days="2.5")

        assert self._month(5).cut_sources == ((None, "from April"), (D("8000.00"), "moves to June"))

    def test_a_month_before_the_limit_is_crossed_has_one_line(self) -> None:
        """March's line is the first of the sum: under a rule, and with no plus."""
        self._choose()
        self._issued(3)
        self._issued(4, days="20")

        page = self.client.get(reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        sums = page.content.decode().split("Przychód</td>")[1].split("Ryczałt</td>")[0]
        assert "8.50% of" in sums
        assert "12.50% of" not in sums
        assert ">+<" not in sums

    def test_the_lines_of_a_month_come_to_its_ryczalt(self) -> None:
        """8.5% of 10 017 is 851.445 and 5.5% of 10 019 is 551.045: 1 402.49, so 1 402. To the grosz
        each, they would seem to come to 1 402.50."""
        for number, rate, amount in ((3, RYCZALT_8_5, "10017.00"), (4, D("5.50"), "10019.00")):
            record = self._issued(number)
            Invoice.objects.filter(pk=record.pk).update(
                ryczalt_rate=rate, revenue_pln=D(amount), period_end=last_day(3), issue_date=last_day(3)
            )

        page = self.client.get(reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}))

        assert self._month(3).tax == D(1402)
        self.assertContains(page, "851.445")
        self.assertContains(page, "551.045")

    def test_the_jpk_ewp_states_an_invoice_that_crosses_the_limit_in_two_rows(self) -> None:
        self._choose()
        record = self._issued(3, days="30")
        Invoice.objects.filter(pk=record.pk).update(ksef_number="5206611611-20260331-0100A0ABCDEF-12")

        xml = jpk.render(ewidencja.register(self.seller, YEAR), produced_at=datetime.datetime.now(datetime.UTC))

        jpk.validate(xml)
        _, rows = entries._file_rows(xml)
        assert [(row["document"], row["amount"], row["rate"]) for row in rows] == [
            (record.number, D("100000.00"), RYCZALT_8_5),
            (record.number, D("20000.00"), RYCZALT_12_5),
        ]
        assert len({(row["revenue_date"], row["ksef_number"]) for row in rows}) == 1

    def test_only_the_amount_and_the_rate_tell_the_rows_of_one_invoice_apart(self) -> None:
        """They repeat K_1 to K_7 and K_10, as the Ministry's answer 144 has it, and the next invoice
        takes the next Lp."""
        self._choose()
        self._issued(3, days="30")
        self._issued(4)

        register = ewidencja.register(self.seller, YEAR)
        first, second, _ = (dict(jpk._fields(each)) for each in register.entries)

        assert [each.position for each in register.entries] == [1, 1, 2]
        assert {name for name in first if first[name] != second[name]} == {"K_8", "K_9"}

    def test_the_register_and_the_month_list_both_rows(self) -> None:
        self._choose()
        self._issued(3, days="30")

        for url in (
            reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}),
            reverse("month", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 3}),
        ):
            page = self.client.get(url)
            self.assertContains(page, "20\u2009000.00")

    def test_the_export_says_which_rate_rises(self) -> None:
        self._choose()
        self._issued(3)

        with export.archive(self.user) as made, zipfile.ZipFile(made) as zipped:
            records = json.loads(zipped.read("records.json"))

        contract = records["contracts"][0]
        assert contract["rate_rises"] is True
        assert contract["invoices"][0]["conversion"]["rate_rises"] is True


class EntryChoiceTests(EntriesTestCase):
    """The same choice on an entry kept elsewhere: typed, or read off another tool's JPK_EWP."""

    def _contract_at(self, rate: RyczaltRate) -> None:
        self.contract.ryczalt_rate, self.contract.rate_rises = rate
        self.contract.save()

    def _held(self) -> list[tuple[str, bool]]:
        return [(each.document, each.rate_rises) for each in RegisterEntry.objects.order_by("document", "rate")]

    def test_a_typed_entry_uses_the_limit_up(self) -> None:
        """90 000 typed in for March leave July's 40 000 only 10 000 at 8.5%."""
        self._contract_at(RISING_RATE)
        self._post(amount="90000.00", rate=RISES)
        self._issued(7)

        register = ewidencja.register(self.seller, YEAR)

        assert RegisterEntry.objects.get().rate_rises
        assert (register.revenue_at(RYCZALT_8_5), register.revenue_at(RYCZALT_12_5)) == (D("100000.00"), D("30000.00"))

    def _twice(self) -> list[tuple[str, decimal.Decimal]]:
        found = ewidencja.counted_twice(ewidencja.register(self.seller, YEAR).entries)

        return [(each.entry.document, each.amount) for each in found]

    def test_the_rows_of_one_entry_are_not_revenue_counted_twice(self) -> None:
        """100 000 at each rate, under one number and named as a month's total is."""
        self._entry(document=f"March {YEAR}", amount=D("200000.00"), rate=RYCZALT_8_5, rate_rises=True)

        assert len(ewidencja.register(self.seller, YEAR).entries) == 2
        assert self._twice() == []

    def test_the_rows_of_an_invoice_issued_here_are_not_revenue_counted_twice(self) -> None:
        self._contract_at(RISING_RATE)
        self._issued(7, days="50")

        assert len(ewidencja.register(self.seller, YEAR).entries) == 2
        assert self._twice() == []

    def test_an_invoice_in_two_rows_entered_again_is_revenue_counted_twice(self) -> None:
        """Compared whole: the first is in two rows, and the second all over the limit."""
        for number in ("FV/3/2026", "FV 03/2026"):
            self._entry(document=number, amount=D("130000.00"), rate=RYCZALT_8_5, rate_rises=True)

        assert self._twice() == [("FV 03/2026", D("130000.00"))]

    def test_an_entry_is_changed_to_it_and_back(self) -> None:
        held = self._entry(rate=RYCZALT_8_5)
        url = reverse("register_entry_edit", kwargs={"pk": held.pk})
        data = {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "70000.00"}

        for sent, rises in ((RISES, True), ("8.50", False)):
            assert self.client.post(url, {**data, "rate": sent}).status_code == 302
            held.refresh_from_db()
            assert (held.rate, held.rate_rises) == (RYCZALT_8_5, rises)
            assert self.client.get(url).context["selected_rate"] == sent

    def test_a_file_with_12_5_tells_its_8_5_apart(self) -> None:
        response = self._upload(
            self._file(entry("100000.00", RYCZALT_8_5, month=2), entry("5000.00", RYCZALT_12_5, month=3))
        )

        self.assertContains(response, "Entries at 8.5% are taxed at 12.5% over 100")
        assert self._held() == [(f"2/{YEAR}", True), (f"3/{YEAR}", False)]

    def test_an_invoice_another_tool_entered_at_two_rates_keeps_one_number(self) -> None:
        """Two rows at one rate are two entries, though alike in all the rest."""
        crossing = entry("9000.00", RYCZALT_8_5, month=2)
        over = dataclasses.replace(crossing, amount=D("5000.00"), rate=RYCZALT_12_5)
        self._upload(self._file(crossing, over, dataclasses.replace(over, amount=D("700.00"))))

        numbered = [(each.position, each.rate) for each in ewidencja.register(self.seller, YEAR).entries]

        assert len(numbered) == 3
        assert {position for position, _ in numbered} == {1, 2}
        assert len(set(numbered)) == 3

    def test_a_file_follows_the_contract(self) -> None:
        self._contract_at(RISING_RATE)

        self._upload(self._file(entry("9000.00", RYCZALT_8_5, month=2), entry("5000.00", RYCZALT_12, month=3)))

        assert self._held() == [(f"2/{YEAR}", True), (f"3/{YEAR}", False)]

    def test_a_file_with_nothing_to_tell_it_by_stays_plain(self) -> None:
        for rate in (RyczaltRate(RYCZALT_RATE), RyczaltRate(RYCZALT_8_5)):
            with self.subTest(rate):
                self._contract_at(rate)
                response = self._upload(self._file(entry("9000.00", RYCZALT_8_5, month=2)))

                self.assertNotContains(response, "are taxed at 12.5%")
                assert self._held() == [(f"2/{YEAR}", False)]
                RegisterEntry.objects.all().delete()

    def test_the_file_uploaded_again_follows_the_contract_as_it_now_is(self) -> None:
        self._contract_at(RyczaltRate(RYCZALT_8_5))
        xml = self._file(entry("9000.00", RYCZALT_8_5, month=2))
        self._upload(xml)
        self._contract_at(RISING_RATE)

        self._upload(xml)

        assert self._held() == [(f"2/{YEAR}", True)]

    def test_the_file_uploaded_again_replaces_a_rate_changed_on_an_entry_and_says_so(self) -> None:
        """As it replaces any other change to an uploaded entry."""
        rises = "Entries at 8.5% are taxed at 12.5% over 100"
        stays = "Entries at 8.5% stay at 8.5% over 100"
        plain = RyczaltRate(RYCZALT_8_5)
        xml = self._file(entry("9000.00", RYCZALT_8_5, month=2))

        for contract, chosen, said, unsaid in ((RISING_RATE, "8.50", rises, stays), (plain, RISES, stays, rises)):
            with self.subTest(chosen):
                self._contract_at(contract)
                self._upload(xml)
                held = RegisterEntry.objects.get()
                sent = {"revenue_date": held.revenue_date.isoformat(), "document": held.document, "amount": "9000.00"}
                self.client.post(
                    reverse("register_entry_edit", kwargs={"pk": held.pk}), {**sent, "note": "R&D", "rate": chosen}
                )
                assert self._held() == [(f"2/{YEAR}", not contract.rises)]

                response = self._upload(xml)

                self.assertContains(response, said)
                self.assertNotContains(response, unsaid)
                assert self._held() == [(f"2/{YEAR}", contract.rises)]
                RegisterEntry.objects.all().delete()

    def test_a_file_in_place_of_imported_entries_whose_rate_rises_says_that_its_own_does_not(self) -> None:
        self._contract_at(RyczaltRate(RYCZALT_8_5))
        self._entry(
            document=f"2/{YEAR}",
            revenue_date=last_day(2),
            source=RegisterEntry.Source.KSEF,
            rate=RYCZALT_8_5,
            rate_rises=True,
        )

        response = self._upload(self._file(entry("9000.00", RYCZALT_8_5, month=2)))

        self.assertContains(response, "Entries at 8.5% stay at 8.5% over 100")
        assert self._held() == [(f"2/{YEAR}", False)]

    def test_a_file_follows_the_entries_only_of_the_months_it_covers(self) -> None:
        """One of an invoice issued elsewhere since the first month says nothing of them."""
        self._entry(revenue_date=self.seller.taxes_from, rate=RYCZALT_8_5, rate_rises=True, issued_elsewhere=True)

        self._upload(self._file(entry("9000.00", RYCZALT_8_5, month=2)))

        assert (f"2/{YEAR}", False) in self._held()

    def test_entries_at_plain_8_5_beside_a_contract_whose_rate_rises_are_noticed(self) -> None:
        """Up to 100 000 zl it is one rate, whose PIT-28 is produced, so the notice doesn't say it
        isn't."""
        self._contract_at(RISING_RATE)
        self._entry(rate=RYCZALT_8_5)

        response = self.client.get(reverse("joining_revenue_check", kwargs={"pk": self.seller.pk}))

        self.assertContains(
            response,
            f"Your entries for March {YEAR} are at 8.5%. Your contract is at 8.5% / 12.5%.",
        )
        self.assertContains(response, "If one of them is wrong, change it.")
        self.assertNotContains(response, "two rates")

    def test_the_part_over_the_limit_is_no_other_rate(self) -> None:
        self._contract_at(RISING_RATE)
        self._entry(rate=RYCZALT_8_5, rate_rises=True)
        self._entry(rate=RYCZALT_12_5)

        assert joining.rate_mismatch(self.seller) is None
        assert joining.entries_rate(self.seller) == RISING_RATE

    def test_the_check_of_earlier_revenue_is_of_the_choice_too(self) -> None:
        held = self._entry(rate=RYCZALT_8_5)
        before = joining.revenue_revision(self.seller)

        RegisterEntry.objects.filter(pk=held.pk).update(rate_rises=True)

        assert joining.revenue_revision(self.seller) != before
