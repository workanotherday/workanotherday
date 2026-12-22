"""The ryczalt of a year with several rates, in figures worked out by hand from the ryczalt act:
the deductions split between the rates (art. 11 ust. 3), and the 12.5% on what the services of
art. 12 ust. 1 pkt 4 earn over 100 000 zl a year."""

from __future__ import annotations

import datetime
import decimal

from wad import ewidencja
from wad.models import Seller
from wad.tests.taxpayer import YEAR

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

        assert [share.deducted for share in built.by_rate] == [D("2000.00"), D(0)]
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

    def test_an_entry_of_nothing_stays_one_row(self) -> None:
        """A correction of the description alone is still a document in the register."""
        assert split(entry("0.00", RYCZALT_8_5, rises=True)) == [(RYCZALT_8_5, D("0.00"))]


class TestMonth:
    def test_a_month_splits_its_deduction_by_its_own_revenue(self) -> None:
        """30 000 at 17% and 20 000 at 8.5% take 3/5 and 2/5 of 1 750: 1 050 and 700. 17% of
        28 950 is 4 921.50 and 8.5% of 19 300 is 1 640.50, together 6 562."""
        shares = ewidencja.month_by_rate({D(17): D("30000.00"), RYCZALT_8_5: D("20000.00")}, D("1750.00"))

        assert [(share.deducted, share.base) for share in shares] == [(D("1050.00"), D(28950)), (D("700.00"), D(19300))]
        assert ewidencja.month_tax(shares) == D(6562)
