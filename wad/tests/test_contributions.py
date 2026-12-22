"""Which regime a month falls in, and what its social contributions come to.

The sequence is the part nobody types in: it follows the day the business started and the two
reliefs elected, so these tests walk the boundaries month by month on both sides. The figures
are the ones ZUS and biznes.gov.pl publish for 2026, which this application did not work out
and therefore cannot agree with by accident.
"""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.test import TestCase

from wad import contributions
from wad.contributions import Regime
from wad.models import ContributionHoliday, Seller, SocialContributionYear

D = decimal.Decimal

# The 2026 wages, entered per test rather than relied on from the migration so what these
# assert does not move with the calendar.
MINIMUM_WAGE = D("4806.00")
FORECAST_WAGE = D("9420.00")

# The bases they set: 30 percent of the first and 60 percent of the second.
PREFERENTIAL_BASE = D("1441.80")
FULL_BASE = D("5652.00")

STARTED = datetime.date(2026, 8, 1)

# Made up: a woman born on 14 March 1971, a man on 1 March 1966, and a man on 14 March 1971.
WOMAN = "71031400024"
MAN = "66030100013"
MAN_OF_55 = "71031400017"


def month(year: int, number: int) -> datetime.date:
    """The first of a month, which is how a month is named to `regime_on`."""
    return datetime.date(year, number, 1)


def component(owed: contributions.Social, label: str) -> contributions.Component:
    """One line of a month by its label, a page reading them in order rather than by name."""
    return next(part for part in owed.components if part.label == label)


class ContributionTestCase(TestCase):
    """A Polish sole trader whose reliefs and start date each test states for itself."""

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1, 00-001 Warszawa",
            country="PL",
            business_started_on=STARTED,
        )

    def _elects(self, **fields: object) -> Seller:
        """Set the elections and the start date this test is about."""
        for field, value in fields.items():
            setattr(self.seller, field, value)
        self.seller.save()

        return self.seller

    def _wages(self, year: int = 2026, minimum_wage: D = MINIMUM_WAGE, from_july: D | None = None) -> None:
        SocialContributionYear.objects.update_or_create(
            year=year,
            defaults={
                "minimum_wage": minimum_wage,
                "minimum_wage_from_july": from_july,
                "forecast_average_wage": FORECAST_WAGE,
            },
        )

    def _social(self, year: int, number: int) -> contributions.Social | None:
        return contributions.social(self.seller, year, number)


class RegimeSequenceTests(ContributionTestCase):
    """The dates the application works out rather than being told."""

    def test_both_reliefs_run_one_after_the_other(self) -> None:
        """A business started 1 August 2026 electing both: ulga na start through January
        2027, preferential through January 2029, full contributions from February 2029."""
        self._elects(ulga_na_start=True, preferential_contributions=True)

        assert contributions.regime_on(self.seller, month(2026, 8)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2027, 1)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2027, 2)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2029, 1)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2029, 2)) is Regime.FULL

    def test_every_month_of_the_sequence_falls_somewhere(self) -> None:
        """Walked month by month rather than at the boundaries alone: six ulga months, then
        twenty-four preferential ones, then full contributions for good."""
        self._elects(ulga_na_start=True, preferential_contributions=True)

        walked = [
            contributions.regime_on(self.seller, month(2026 + (7 + step) // 12, (7 + step) % 12 + 1))
            for step in range(36)
        ]

        assert walked[:6] == [Regime.ULGA] * 6
        assert walked[6:30] == [Regime.PREFERENTIAL] * 24
        assert walked[30:] == [Regime.FULL] * 6

    def test_a_mid_month_start_does_not_count_towards_the_six(self) -> None:
        """Art. 18 ust. 2: the month a business started part way through is free of social
        contributions but is not one of the six, so ulga runs to March 2027 instead."""
        self._elects(
            business_started_on=datetime.date(2026, 9, 15), ulga_na_start=True, preferential_contributions=True
        )

        assert contributions.regime_on(self.seller, month(2026, 9)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2027, 3)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2027, 4)) is Regime.PREFERENTIAL

    def test_without_ulga_the_preferential_period_starts_at_the_business(self) -> None:
        """Art. 18aa runs the 24 months from the end of ulga na start, and there is no ulga
        period here to run them from, so they start where the business does."""
        self._elects(preferential_contributions=True)

        assert contributions.regime_on(self.seller, month(2026, 8)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2028, 7)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2028, 8)) is Regime.FULL

    def test_without_ulga_a_mid_month_start_does_not_count_towards_the_24(self) -> None:
        """ZUS's own example 43 (Zasady podlegania ubezpieczeniom społecznym, 2026): started on 25
        January 2024, preferential to 31 January 2026."""
        self._elects(business_started_on=datetime.date(2024, 1, 25), preferential_contributions=True)

        assert contributions.regime_on(self.seller, month(2024, 1)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2026, 1)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2026, 2)) is Regime.FULL
        assert [stretch.last for stretch in contributions.stretches(self.seller)] == [month(2026, 1), None]
        assert [change.on for change in contributions.changes(self.seller)] == [month(2026, 2)]

    def test_after_ulga_the_24_are_whole_months(self) -> None:
        """Ulga na start takes the month started in part, so the preferential period starts on a 1st."""
        self._elects(
            business_started_on=datetime.date(2024, 1, 25), ulga_na_start=True, preferential_contributions=True
        )

        assert [change.on for change in contributions.changes(self.seller)] == [month(2024, 8), month(2026, 8)]

    def test_ulga_alone_is_followed_by_full_contributions(self) -> None:
        self._elects(ulga_na_start=True)

        assert contributions.regime_on(self.seller, month(2027, 1)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2027, 2)) is Regime.FULL

    def test_electing_neither_relief_is_full_contributions_from_the_start(self) -> None:
        assert contributions.regime_on(self.seller, month(2026, 8)) is Regime.FULL

    def test_a_month_before_the_business_started_is_in_no_regime(self) -> None:
        assert contributions.regime_on(self.seller, month(2026, 7)) is None

    def test_a_taxpayer_with_no_start_date_is_in_no_regime(self) -> None:
        """Every date in the sequence is counted from it, so without it there is no sequence."""
        self._elects(business_started_on=None, ulga_na_start=True)

        assert contributions.regime_on(self.seller, month(2026, 9)) is None

    def test_reliefs_not_chosen_yet_are_in_no_regime(self) -> None:
        """Left unticked by the setup wizard's ZUS step set up later, which is no answer: the
        months are on none of the regimes until there is one, rather than on full contributions."""
        self._elects(reliefs_chosen=False)

        assert contributions.regime_on(self.seller, month(2026, 9)) is None
        assert contributions.stretches(self.seller) == ()
        assert contributions.changes(self.seller) == ()
        assert contributions.sequence(self.seller) == ""

    def test_clearing_ulga_moves_its_months_to_the_preferential_period(self) -> None:
        """What a month is assessed at is derived, so an election that turns out not to have
        applied is one checkbox rather than a history to rewrite by hand."""
        self._elects(ulga_na_start=True, preferential_contributions=True)
        assert contributions.regime_on(self.seller, month(2026, 9)) is Regime.ULGA

        self._elects(ulga_na_start=False)

        assert contributions.regime_on(self.seller, month(2026, 9)) is Regime.PREFERENTIAL
        assert contributions.regime_on(self.seller, month(2028, 8)) is Regime.FULL


class SequenceLineTests(ContributionTestCase):
    """What the seller form states the elections produce, which is where a reader checks them."""

    def test_both_reliefs_are_stated_with_the_month_each_runs_to(self) -> None:
        self._elects(ulga_na_start=True, preferential_contributions=True)

        assert contributions.sequence(self.seller) == (
            "ulga na start to January 2027, preferencyjne składki to January 2029, pełne składki from February 2029"
        )

    def test_a_relief_not_taken_is_not_stated(self) -> None:
        self._elects(preferential_contributions=True)

        assert contributions.sequence(self.seller) == (
            "preferencyjne składki to July 2028, pełne składki from August 2028"
        )

    def test_electing_neither_is_full_contributions_from_the_start(self) -> None:
        assert contributions.sequence(self.seller) == "pełne składki from August 2026"

    def test_a_mid_month_start_carries_the_extra_ulga_month(self) -> None:
        """Art. 18 ust. 2 again, which is exactly the sort of thing this line exists to show."""
        self._elects(business_started_on=datetime.date(2026, 9, 15), ulga_na_start=True)

        assert contributions.sequence(self.seller).startswith("ulga na start to March 2027")

    def test_a_taxpayer_with_no_start_date_states_nothing(self) -> None:
        self._elects(business_started_on=None, ulga_na_start=True)

        assert contributions.sequence(self.seller) == ""


class RegimeChangeTests(ContributionTestCase):
    """The days the elections move the insurance from one regime to the next, each of which
    asks for a ZUS ZWUA and a ZUS ZUA."""

    def test_both_reliefs_change_twice(self) -> None:
        self._elects(ulga_na_start=True, preferential_contributions=True)

        assert contributions.changes(self.seller) == (
            contributions.Change(
                on=datetime.date(2027, 2, 1),
                leaves=contributions.Regime.ULGA,
                joins=contributions.Regime.PREFERENTIAL,
                leaves_code="05 40 00",
                joins_code="05 70 00",
            ),
            contributions.Change(
                on=datetime.date(2029, 2, 1),
                leaves=contributions.Regime.PREFERENTIAL,
                joins=contributions.Regime.FULL,
                leaves_code="05 70 00",
                joins_code="05 10 00",
            ),
        )

    def test_ulga_alone_goes_straight_to_full_contributions(self) -> None:
        self._elects(ulga_na_start=True)

        assert contributions.changes(self.seller) == (
            contributions.Change(
                on=datetime.date(2027, 2, 1),
                leaves=contributions.Regime.ULGA,
                joins=contributions.Regime.FULL,
                leaves_code="05 40 00",
                joins_code="05 10 00",
            ),
        )

    def test_preferential_alone_changes_once_after_24_months(self) -> None:
        self._elects(preferential_contributions=True)

        assert [change.on for change in contributions.changes(self.seller)] == [datetime.date(2028, 8, 1)]

    def test_a_mid_month_start_changes_a_month_later(self) -> None:
        """Art. 18 ust. 2 keeps the month the business started in out of the six."""
        self._elects(business_started_on=datetime.date(2026, 9, 15), ulga_na_start=True)

        assert [change.on for change in contributions.changes(self.seller)] == [datetime.date(2027, 4, 1)]

    def test_electing_neither_never_changes(self) -> None:
        assert contributions.changes(self.seller) == ()

    def test_a_taxpayer_with_no_start_date_has_no_changes(self) -> None:
        self._elects(business_started_on=None, ulga_na_start=True)

        assert contributions.changes(self.seller) == ()


class InsuredElsewhereTests(ContributionTestCase):
    """A job or a pension beside the business, which then owes ZUS the health contribution alone."""

    def _insured(self, first: datetime.date, last: datetime.date | None = None, by: str = "job") -> None:
        self._elects(insured_elsewhere=by, insured_elsewhere_from=first, insured_elsewhere_until=last)

    def _changes(self) -> list[tuple[datetime.date, str, str, str]]:
        return [
            (change.on, change.leaves_code, change.joins.form, change.joins_code)
            for change in contributions.changes(self.seller)
        ]

    def test_a_month_covered_whole_owes_no_social_contributions(self) -> None:
        self._insured(datetime.date(2025, 1, 1))

        for by, code in (("job", "05 10 00"), ("emerytura", "05 10 10"), ("renta", "05 10 20")):
            with self.subTest(by=by):
                self._elects(insured_elsewhere=by)
                owed = self._social(2026, 9)

                assert owed is not None
                assert (owed.regime, owed.total, owed.base, owed.code) == (Regime.HEALTH, 0, 0, code)
                assert owed.not_charged == "None owed while insured elsewhere"

    def test_the_wages_are_not_needed(self) -> None:
        self._insured(datetime.date(2025, 1, 1))

        assert self._social(2026, 9) is not None

    def test_a_job_ending_in_a_month_leaves_the_rest_of_it_insured_here(self) -> None:
        """Art. 18 ust. 9: 5652.00 for 20 of September's 30 days is 3768.00. FP and FS are measured on
        the whole month's base, and the code stays the same."""
        self._wages()
        self._insured(datetime.date(2025, 1, 1), datetime.date(2026, 9, 10))
        owed = self._social(2026, 9)

        assert owed is not None
        assert (owed.regime, owed.base, owed.insured_days, owed.code) == (Regime.FULL, D("3768.00"), 20, "05 10 00")
        assert owed.funds == D("92.32")
        assert contributions.regime_on(self.seller, month(2026, 10)) is Regime.FULL

    def test_a_job_within_a_month_takes_its_days_off(self) -> None:
        self._wages()
        self._insured(datetime.date(2026, 9, 11), datetime.date(2026, 9, 20))

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.insured_days == 20

    def test_a_job_to_the_end_of_a_month_covers_it_whole(self) -> None:
        self._wages()
        self._insured(datetime.date(2026, 9, 1), datetime.date(2026, 9, 30))

        assert contributions.regime_on(self.seller, month(2026, 8)) is Regime.FULL
        assert contributions.regime_on(self.seller, month(2026, 9)) is Regime.HEALTH
        assert contributions.regime_on(self.seller, month(2026, 10)) is Regime.FULL

    def test_a_pension_starting_in_a_month_leaves_it_no_one_code(self) -> None:
        self._wages()
        self._insured(datetime.date(2026, 9, 11), by="emerytura")
        owed = self._social(2026, 9)

        assert owed is not None
        assert (owed.insured_days, owed.code) == (10, "")

    def test_the_reliefs_run_on_meanwhile(self) -> None:
        """Example 94 of ZUS's guide: started 30 April 2020 on ulga na start beside a job to 31
        December. The 24 months run from 1 November 2020 to 31 October 2022 all the same, and the code
        goes from 05 40 to 05 70 while only the health contribution is owed."""
        self._elects(
            business_started_on=datetime.date(2020, 4, 30), ulga_na_start=True, preferential_contributions=True
        )
        self._insured(datetime.date(2018, 3, 1), datetime.date(2020, 12, 31))

        assert contributions.regime_on(self.seller, month(2020, 10)) is Regime.ULGA
        assert contributions.regime_on(self.seller, month(2020, 11)) is Regime.HEALTH
        assert contributions.regime_on(self.seller, month(2021, 1)) is Regime.PREFERENTIAL
        assert self._changes() == [
            (datetime.date(2020, 11, 1), "05 40 00", "ZUS ZZA", "05 70 00"),
            (datetime.date(2021, 1, 1), "05 70 00", "ZUS ZUA", "05 70 00"),
            (datetime.date(2022, 11, 1), "05 70 00", "ZUS ZUA", "05 10 00"),
        ]

    def test_a_job_changes_the_registration_as_it_starts_and_after_it_ends(self) -> None:
        self._insured(datetime.date(2026, 9, 11), datetime.date(2027, 3, 14))

        assert self._changes() == [
            (datetime.date(2026, 9, 11), "05 10 00", "ZUS ZZA", "05 10 00"),
            (datetime.date(2027, 3, 15), "05 10 00", "ZUS ZUA", "05 10 00"),
        ]

    def test_a_job_under_ulga_changes_nothing_but_a_pension_the_code(self) -> None:
        self._elects(ulga_na_start=True)
        self._insured(datetime.date(2026, 9, 11), datetime.date(2026, 10, 10))
        assert [change[0] for change in self._changes()] == [datetime.date(2027, 2, 1)]

        self._elects(insured_elsewhere="renta")
        assert self._changes()[0] == (datetime.date(2026, 9, 11), "05 40 00", "ZUS ZZA", "05 40 20")

    def test_the_sequence_names_it_after_the_reliefs(self) -> None:
        self._insured(datetime.date(2026, 9, 11), datetime.date(2027, 3, 14))

        assert contributions.sequence(self.seller) == (
            "pełne składki from August 2026; insured elsewhere from 11 September 2026 to 14 March 2027, "
            "składka zdrowotna only"
        )


class FullContributionTests(ContributionTestCase):
    """The 2026 figures ZUS published for a payer on full contributions."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()

    def test_the_components_are_the_ones_zus_published(self) -> None:
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.regime is Regime.FULL
        assert owed.base == FULL_BASE
        assert (owed.pension, owed.disability, owed.accident) == (D("1103.27"), D("452.16"), D("94.39"))
        assert owed.funds == D("138.47")

    def test_without_chorobowe_the_month_comes_to_1788_29(self) -> None:
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.sickness == D("0")
        assert owed.total == D("1788.29")

    def test_with_chorobowe_the_month_comes_to_1926_76(self) -> None:
        self._elects(chorobowe=True)

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.sickness == D("138.47")
        assert owed.total == D("1926.76")

    def test_the_accident_rate_is_that_of_a_payer_insuring_at_most_nine(self) -> None:
        """Art. 28 ust. 1: half the highest group rate, 1.67%, whatever the activity."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.accident_rate == D("1.67")
        assert owed.accident == contributions.contribution(owed.base, D("1.67"))


class PreferentialContributionTests(ContributionTestCase):
    """The 2026 figures biznes.gov.pl publishes component by component."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()
        self._elects(preferential_contributions=True)

    def test_the_components_are_thirty_percent_of_the_minimum_wage(self) -> None:
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.regime is Regime.PREFERENTIAL
        assert owed.base == PREFERENTIAL_BASE
        assert (owed.pension, owed.disability, owed.accident) == (D("281.44"), D("115.34"), D("24.08"))

    def test_the_funds_are_not_owed_below_the_minimum_wage(self) -> None:
        """The base is 30 percent of it by definition, so they never arise in this regime."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.funds == D("0")
        assert owed.total == D("420.86")

    def test_with_chorobowe_the_month_comes_to_456_18(self) -> None:
        self._elects(chorobowe=True)

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.sickness == D("35.32")
        assert owed.total == D("456.18")

    def test_a_minimum_wage_that_steps_in_july_steps_the_base_with_it(self) -> None:
        """2023's pair of figures, in a year of this test's own: the base follows the wage in
        force in the month rather than the one the year opened with."""
        self._elects(business_started_on=datetime.date(2026, 1, 1))
        self._wages(minimum_wage=D("3490.00"), from_july=D("3600.00"))

        june, july = self._social(2026, 6), self._social(2026, 7)

        assert june is not None
        assert july is not None
        assert (june.base, july.base) == (D("1047.00"), D("1080.00"))


class FundsThresholdTests(ContributionTestCase):
    """Fundusz Pracy and Fundusz Solidarnościowy, owed from the minimum wage up."""

    def test_a_base_below_the_minimum_wage_owes_nothing(self) -> None:
        """The year's full base is above its minimum wage, so the test raises that wage to 9000."""
        self._wages(minimum_wage=D("9000.00"))

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.base == FULL_BASE
        assert owed.funds == D("0")

    def test_a_base_that_reaches_the_minimum_wage_owes_them(self) -> None:
        """At least the minimum wage, rather than above it."""
        self._wages(minimum_wage=FULL_BASE)

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.funds == D("138.47")

    def test_the_threshold_follows_a_july_step(self) -> None:
        """The full base holds all year, so a step in July can take the funds off it."""
        self._elects(business_started_on=datetime.date(2026, 1, 1))
        self._wages(minimum_wage=D("5000.00"), from_july=D("6000.00"))

        june, july = self._social(2026, 6), self._social(2026, 7)

        assert june is not None
        assert july is not None
        assert (june.funds, july.funds) == (D("138.47"), D("0"))


class ComponentTests(ContributionTestCase):
    """The month written out line by line, each against the rate that charged it."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()

    def _owed(self) -> contributions.Social:
        owed = self._social(2026, 9)

        assert owed is not None

        return owed

    def test_every_line_states_the_percentage_it_was_struck_at(self) -> None:
        """The rate is what makes the amount checkable: the five differ by rate alone, all of
        them percentages of the one base."""
        self._elects(chorobowe=True)

        owed = self._owed()

        assert [(part.label, part.rate) for part in owed.components] == [
            ("Emerytalne", D("19.52")),
            ("Rentowe", D("8.00")),
            ("Wypadkowe", D("1.67")),
            ("Chorobowe", D("2.45")),
            ("FP + FS", D("2.45")),
        ]

    def test_every_line_is_its_rate_applied_to_the_base(self) -> None:
        """Which is the sum a reader does to check one, so the two have to agree."""
        self._elects(chorobowe=True)

        owed = self._owed()

        assert all(
            part.rate is not None and part.amount == contributions.contribution(owed.base, part.rate)
            for part in owed.components
        )

    def test_wypadkowe_carries_its_rate(self) -> None:
        owed = self._owed()
        part = component(owed, "Wypadkowe")

        assert (part.rate, part.amount) == (D("1.67"), contributions.contribution(owed.base, D("1.67")))

    def test_chorobowe_not_elected_states_the_rule_rather_than_a_rate(self) -> None:
        """A zero against 2.45 percent reads as a base of nothing, which is not why it is zero."""
        part = component(self._owed(), "Chorobowe")

        assert (part.rate, part.amount) == (None, D("0"))
        assert "not elected" in part.note

    def test_the_funds_below_the_minimum_wage_state_the_rule(self) -> None:
        """The preferential base is 30 percent of that wage, so it never reaches them."""
        self._elects(preferential_contributions=True)

        part = component(self._owed(), "FP + FS")

        assert (part.rate, part.amount) == (None, D("0"))
        assert "minimum wage" in part.note

    def test_a_month_that_charges_them_states_no_reason_not_to(self) -> None:
        assert self._owed().not_charged == ""


class UlgaTests(ContributionTestCase):
    """The six months that owe no social contributions at all."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()
        self._elects(ulga_na_start=True, chorobowe=True)

    def test_every_component_is_zero(self) -> None:
        """Including chorobowe, there being no social insurance for it to attach to."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.regime is Regime.ULGA
        assert (owed.base, owed.total) == (D("0"), D("0"))
        assert not owed.exempt

    def test_the_month_states_why_it_charges_nothing(self) -> None:
        """There is no base here for a line of components to be percentages of, so the reason
        stands in their place."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert "ulga na start" in owed.not_charged

    def test_a_year_whose_wages_nobody_entered_is_still_zero(self) -> None:
        """The relief needs no base, so there is nothing about the year left to know."""
        SocialContributionYear.objects.all().delete()

        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.total == D("0")


class HolidayTests(ContributionTestCase):
    """Wakacje składkowe, art. 17a: the month is owed and the state pays it."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()
        self._elects(chorobowe=True)
        ContributionHoliday.objects.create(seller=self.seller, month=datetime.date(2026, 9, 1))

    def test_the_four_contributions_the_state_pays_fall_away(self) -> None:
        owed = self._social(2026, 9)

        assert owed is not None
        assert (owed.pension, owed.disability, owed.accident, owed.sickness) == (D("0"), D("0"), D("0"), D("0"))
        assert owed.exempt

    def test_the_base_is_not_pro_rated_and_the_regime_is_the_one_it_would_have_been(self) -> None:
        """The month is exempt rather than uninsured, which is what tells it from a ulga one."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.regime is Regime.FULL
        assert owed.base == FULL_BASE

    def test_the_funds_fall_away_with_them(self) -> None:
        """Art. 17a ust. 1 frees the month of FP and FS alongside the four insurances, so the
        social half of a granted month comes to nothing and only the health one is transferred."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert owed.funds == D("0")
        assert owed.total == D("0")

    def test_the_month_states_who_pays_them_instead(self) -> None:
        """The base stands and charges nothing, so a line of components at zero against their
        rates would read as arithmetic that does not work out."""
        owed = self._social(2026, 9)

        assert owed is not None
        assert "wakacje składkowe" in owed.not_charged

    def test_another_month_is_unaffected(self) -> None:
        owed = self._social(2026, 10)

        assert owed is not None
        assert not owed.exempt
        assert owed.total == D("1926.76")


class NoFigureTests(ContributionTestCase):
    """The months this application refuses to state a figure for."""

    def test_a_year_whose_wages_nobody_entered_states_nothing(self) -> None:
        """Nothing rather than zero, and never last year's wage. The migration enters the
        years already announced, so this is a year with them taken off again."""
        SocialContributionYear.objects.all().delete()

        assert self._social(2026, 9) is None

    def test_a_month_before_the_business_started_states_nothing(self) -> None:
        self._wages()

        assert self._social(2026, 7) is None

    def test_a_taxpayer_with_no_start_date_states_nothing(self) -> None:
        self._wages()
        self._elects(business_started_on=None)

        assert self._social(2026, 9) is None

    def test_a_taxpayer_whose_reliefs_are_not_chosen_states_nothing(self) -> None:
        """Every month is worked out from the reliefs, so none is worked out without them."""
        self._wages()
        self._elects(reliefs_chosen=False)

        assert self._social(2026, 9) is None
        assert self._social(2026, 12) is None


class PartMonthTests(ContributionTestCase):
    """The month a business started in after the 1st, charged on the base of the days insured.

    The two bases are ZUS's own examples for 2018, "Jak obliczyć podstawę wymiaru składek za część
    miesiąca" on zus.pl.
    """

    def setUp(self) -> None:
        super().setUp()

        SocialContributionYear.objects.create(year=2018, minimum_wage=D(2100), forecast_average_wage=D(4443))

    def test_preferential_from_16_may(self) -> None:
        """630 / 31 x 16."""
        self._elects(business_started_on=datetime.date(2018, 5, 16), preferential_contributions=True)

        owed = self._social(2018, 5)

        assert owed is not None
        assert (owed.base, owed.insured_days) == (D("325.16"), 16)
        assert (owed.pension, owed.disability, owed.funds) == (D("63.47"), D("26.01"), D(0))

    def test_full_for_24_days_of_march(self) -> None:
        """2 665.80 / 31 x 24. FP and FS are owed although the reduced base is below the minimum
        wage: the whole month's is above it."""
        self._elects(business_started_on=datetime.date(2018, 3, 8), chorobowe=True)

        owed = self._social(2018, 3)

        assert owed is not None
        assert (owed.base, owed.insured_days) == (D("2063.85"), 24)
        assert (owed.sickness, owed.funds) == (D("50.56"), D("50.56"))

    def test_the_accident_contribution_is_on_the_reduced_base(self) -> None:
        """1.67% of 2 063.85."""
        self._elects(business_started_on=datetime.date(2018, 3, 8))

        owed = self._social(2018, 3)

        assert owed is not None
        assert (owed.accident_rate, owed.accident) == (D("1.67"), D("34.47"))

    def test_the_days_insured_from_the_first_to_the_last_day(self) -> None:
        """2 665.80 by the days insured of the month's own length, whole from the 1st."""
        for started, days, base in (
            (datetime.date(2018, 3, 1), None, "2665.80"),
            (datetime.date(2018, 3, 2), 30, "2579.81"),
            (datetime.date(2018, 3, 31), 1, "85.99"),
            (datetime.date(2018, 2, 2), 27, "2570.59"),
            (datetime.date(2018, 2, 28), 1, "95.21"),
        ):
            with self.subTest(started=started):
                self._elects(business_started_on=started)

                owed = self._social(started.year, started.month)

                assert owed is not None
                assert (owed.insured_days, owed.base) == (days, D(base))
                assert owed.funds == contributions.contribution(owed.base, contributions.FUNDS_RATE)

    def test_a_leap_february(self) -> None:
        """2 665.80 / 29 x 15."""
        SocialContributionYear.objects.create(year=2020, minimum_wage=D(2100), forecast_average_wage=D(4443))
        self._elects(business_started_on=datetime.date(2020, 2, 15))

        owed = self._social(2020, 2)

        assert owed is not None
        assert (owed.insured_days, owed.base) == (15, D("1378.86"))

    def test_the_month_after_is_charged_whole(self) -> None:
        self._elects(business_started_on=datetime.date(2018, 3, 8))

        owed = self._social(2018, 4)

        assert owed is not None
        assert (owed.base, owed.insured_days) == (D("2665.80"), None)

    def test_ulga_covers_the_month_whole(self) -> None:
        self._elects(business_started_on=datetime.date(2018, 3, 8), ulga_na_start=True)

        owed = self._social(2018, 3)

        assert owed is not None
        assert (owed.regime, owed.total) == (Regime.ULGA, 0)


class FundsAgeTests(ContributionTestCase):
    """FP and FS end with the month a woman turns 55 or a man 60, read off the PESEL."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()
        self._elects(business_started_on=datetime.date(2020, 1, 1))

    def _funds(self, year: int, number: int) -> contributions.Component:
        owed = self._social(year, number)
        assert owed is not None

        return component(owed, "FP + FS")

    def test_a_woman_owes_none_from_the_month_after_she_turns_55(self) -> None:
        """Born 14 March 1971."""
        self._elects(pesel=WOMAN)

        assert self._funds(2026, 3).amount == D("138.47")
        assert (self._funds(2026, 4).amount, self._funds(2026, 4).note) == (D(0), "not owed from age 55")

    def test_a_man_owes_none_from_the_month_after_he_turns_60(self) -> None:
        """Born 1 March 1966: ZUS frees the month of a birthday on the 1st for employees alone."""
        self._elects(pesel=MAN)

        assert self._funds(2026, 3).amount == D("138.47")
        assert (self._funds(2026, 4).amount, self._funds(2026, 4).note) == (D(0), "not owed from age 60")

    def test_a_man_of_55_still_owes_them(self) -> None:
        self._elects(pesel=MAN_OF_55)

        assert self._funds(2026, 12).amount == D("138.47")

    def test_without_a_pesel_they_are_owed(self) -> None:
        self._elects(pesel="", date_of_birth=datetime.date(1950, 1, 1))

        assert self._funds(2026, 12).amount == D("138.47")

    def test_the_other_contributions_stay(self) -> None:
        self._elects(pesel=WOMAN)

        owed = self._social(2026, 4)

        assert owed is not None
        assert (owed.funds, owed.total) == (D(0), D("1649.82"))

    def test_the_preferential_base_states_the_minimum_wage(self) -> None:
        self._elects(pesel=WOMAN, business_started_on=datetime.date(2026, 1, 1), preferential_contributions=True)

        assert self._funds(2026, 4).note == contributions.BELOW_MINIMUM_WAGE


class SuspensionTests(ContributionTestCase):
    """The business suspended: what is owed on the days it did not run, and what ZUS is told."""

    def setUp(self) -> None:
        super().setUp()

        self._wages()
        self._elects(business_started_on=datetime.date(2020, 1, 1))

    def _suspend(self, suspended_on: datetime.date, resumed_on: datetime.date | None = None) -> None:
        self.seller.suspensions.create(suspended_on=suspended_on, resumed_on=resumed_on)

    def _regimes(self, year: int = 2026) -> list[Regime | None]:
        return [contributions.regime_on(self.seller, month(year, number)) for number in range(1, 13)]

    def _insured_days(self, number: int) -> int | None:
        social = self._social(2026, number)
        assert social is not None

        return social.insured_days

    def test_a_part_month_at_each_end_is_charged_by_its_days(self) -> None:
        """biznes.gov.pl's example: suspended from 20 March and resumed on 20 June pays for "19 dni w
        marcu (1-19 marca) i 11 dni w czerwcu (20-30 czerwca)", and nothing for April and May."""
        self._suspend(datetime.date(2026, 3, 20), datetime.date(2026, 6, 20))

        assert [self._insured_days(number) for number in (2, 3, 6, 7)] == [None, 19, 11, None]
        march = self._social(2026, 3)
        assert march is not None
        assert march.base == (FULL_BASE * 19 / 31).quantize(D("0.01"), rounding=decimal.ROUND_HALF_UP)
        assert march.funds > 0
        may = self._social(2026, 5)
        assert may is not None
        assert (may.regime, may.total, may.base, may.not_charged) == (
            Regime.SUSPENDED,
            0,
            0,
            "None owed while suspended",
        )

    def test_whole_months_are_suspended_from_the_first_to_the_day_before_resuming(self) -> None:
        self._suspend(datetime.date(2026, 7, 1), datetime.date(2026, 9, 1))

        assert self._regimes() == [Regime.FULL] * 6 + [Regime.SUSPENDED] * 2 + [Regime.FULL] * 4

    def test_one_day_run_insures_the_month(self) -> None:
        self._suspend(datetime.date(2026, 7, 2), datetime.date(2026, 8, 31))

        assert self._regimes() == [Regime.FULL] * 12
        assert (self._insured_days(7), self._insured_days(8)) == (1, 1)

    def test_two_in_one_month_leave_the_days_between(self) -> None:
        self._suspend(datetime.date(2026, 4, 1), datetime.date(2026, 5, 10))
        self._suspend(datetime.date(2026, 5, 20), datetime.date(2026, 7, 1))

        assert self._insured_days(5) == 10
        assert self._regimes()[3:7] == [Regime.SUSPENDED, Regime.FULL, Regime.SUSPENDED, Regime.FULL]

    def test_one_that_follows_another_the_same_day_leaves_none_between(self) -> None:
        self._suspend(datetime.date(2026, 4, 1), datetime.date(2026, 5, 10))
        self._suspend(datetime.date(2026, 5, 10), datetime.date(2026, 7, 1))

        assert self._regimes()[3:7] == [Regime.SUSPENDED] * 3 + [Regime.FULL]
        assert contributions.resumed_after(self.seller, datetime.date(2026, 4, 3)) == datetime.date(2026, 7, 1)

    def test_an_open_one_crosses_the_year_and_goes_on(self) -> None:
        self._suspend(datetime.date(2026, 11, 1))

        assert self._regimes()[9:] == [Regime.FULL, Regime.SUSPENDED, Regime.SUSPENDED]
        assert self._regimes(2027) == [Regime.SUSPENDED] * 12
        assert contributions.resumed_after(self.seller, datetime.date(2027, 5, 1)) is None

    def test_neither_wages_nor_reliefs_are_needed(self) -> None:
        self._elects(reliefs_chosen=False)
        self._suspend(datetime.date(2025, 1, 1), datetime.date(2025, 3, 1))

        social = self._social(2025, 2)
        assert social is not None
        assert social.total == 0
        assert self._social(2025, 3) is None

    def test_ulga_na_start_runs_on(self) -> None:
        """Example 2 of ZUS's "Zasady podlegania ubezpieczeniom": ulga na start from 1 June 2024,
        suspended from 1 July to 31 August, then "ulgi na start jeszcze przez 3 miesiące"."""
        self._elects(business_started_on=datetime.date(2024, 6, 1), ulga_na_start=True, preferential_contributions=True)
        self._suspend(datetime.date(2024, 7, 1), datetime.date(2024, 9, 1))

        assert self._regimes(2024)[5:] == [
            Regime.ULGA,
            Regime.SUSPENDED,
            Regime.SUSPENDED,
            Regime.ULGA,
            Regime.ULGA,
            Regime.ULGA,
            Regime.PREFERENTIAL,
        ]
        assert [(each.on, each.resumes) for each in contributions.changes(self.seller)][:1] == [
            (month(2024, 12), False)
        ]

    def test_a_job_and_a_suspension_in_one_month_each_take_their_days(self) -> None:
        """Suspended to 10 June, a job from 21 June: ten days insured here. Where the two leave none,
        the days run beside the job owe the składka zdrowotna alone."""
        self._elects(
            insured_elsewhere="job",
            insured_elsewhere_from=datetime.date(2026, 6, 21),
            insured_elsewhere_until=datetime.date(2026, 9, 30),
        )
        self._suspend(datetime.date(2026, 4, 1), datetime.date(2026, 6, 11))
        self._suspend(datetime.date(2026, 8, 1), datetime.date(2026, 9, 16))

        assert self._insured_days(6) == 10
        assert self._regimes()[6:10] == [Regime.HEALTH, Regime.SUSPENDED, Regime.HEALTH, Regime.FULL]

    def test_resuming_as_before_changes_no_registration(self) -> None:
        self._suspend(datetime.date(2026, 4, 1), datetime.date(2026, 6, 11))

        assert contributions.changes(self.seller) == ()

    def test_a_change_while_suspended_is_filed_as_the_business_resumes(self) -> None:
        """ABC płatnika składek, p. 23: where the kod tytułu changed meanwhile, "musisz samodzielnie
        zgłosić się". The 24 months end on 31 January 2026, in the suspension."""
        self._elects(business_started_on=datetime.date(2024, 2, 1), preferential_contributions=True)
        self._suspend(datetime.date(2026, 1, 10), datetime.date(2026, 3, 16))

        [change] = contributions.changes(self.seller)
        assert (change.on, change.leaves, change.joins, change.resumes) == (
            datetime.date(2026, 3, 16),
            Regime.PREFERENTIAL,
            Regime.FULL,
            True,
        )
        assert self._regimes()[:3] == [Regime.PREFERENTIAL, Regime.SUSPENDED, Regime.FULL]

    def test_a_change_while_an_open_one_runs_is_none_yet(self) -> None:
        self._elects(business_started_on=datetime.date(2024, 2, 1), preferential_contributions=True)
        self._suspend(datetime.date(2026, 1, 10))

        assert contributions.changes(self.seller) == ()

    def test_the_sequence_names_them_last(self) -> None:
        self._suspend(datetime.date(2026, 4, 1), datetime.date(2026, 6, 11))
        self._suspend(datetime.date(2026, 11, 3))

        assert contributions.sequence(self.seller) == (
            "pełne składki from January 2020; suspended from 1 April 2026 to 10 June 2026; "
            "suspended from 3 November 2026"
        )
