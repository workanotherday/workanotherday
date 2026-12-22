"""What a sole trader's own social contributions come to, month by month.

The rates are here and the wages they are applied to are in the database: art. 22 ust. 1
ustawy o systemie ubezpieczeń społecznych states these four and they have not moved in
decades, while the bases follow figures announced every year (`SocialContributionYear`).

Which base a month is charged on is not recorded anywhere either. It follows the day the
business started and the two reliefs the taxpayer elected, which is what `regime_on` works
out, so nothing has to be kept in step with a date somebody typed twice.
"""

from __future__ import annotations

import calendar
import dataclasses
import datetime
import decimal
import enum
import itertools
from typing import Final

from wad import parties
from wad.models import ACCIDENT_RATE, GROSZ, Seller, SocialContributionYear

# Art. 22 ust. 1 pkt 1 and 2: emerytalne and rentowe, as percentages of the base. Both are
# split between payer and insured for an employee, and borne whole by a sole trader insuring
# themselves.
PENSION_RATE: Final = decimal.Decimal("19.52")
DISABILITY_RATE: Final = decimal.Decimal("8.00")

# Art. 22 ust. 1 pkt 3. Voluntary for a sole trader, art. 11 ust. 2, and owed only where they
# elected it.
SICKNESS_RATE: Final = decimal.Decimal("2.45")

# Fundusz Pracy at 1.00 percent and Fundusz Solidarnościowy at 1.45, declared and paid as one
# figure. Owed only where the base reaches the minimum wage in force that month, which is why
# the preferential base never carries them, and only until the ages below (`_past_funds_age`).
FUNDS_RATE: Final = decimal.Decimal("2.45")

# Art. 261 ustawy o rynku pracy i służbach zatrudnienia, and art. 4 ust. 1 ustawy o Funduszu
# Solidarnościowym, which applies it to FS.
FUNDS_AGE_WOMAN: Final = 55
FUNDS_AGE_MAN: Final = 60

# What a figure is called that covers the social insurances and the funds together.
SOCIAL_AND_FUNDS: Final = "Społeczne + FP + FS"

ZERO: Final = decimal.Decimal(0)

# Art. 18 ust. 1 Prawo przedsiębiorców, and art. 18a ust. 1 ustawy o sus counted per art. 18aa.
ULGA_MONTHS: Final = 6
PREFERENTIAL_MONTHS: Final = 24
# How many months of pełne składki the reliefs' bar shows at least: they go on for good, so a year of them.
FULL_MONTHS_SHOWN: Final = 12


class Regime(enum.StrEnum):
    """Which of the three sets of rules a month's social contributions are worked out under."""

    ULGA = "ulga"
    PREFERENTIAL = "preferential"
    FULL = "full"

    @property
    def label(self) -> str:
        """What the page calls this, in the terms the reliefs are applied for under.

        Worth stating beside the figure: a month at 420.86 and a month at 1 788.29 differ by a
        rule and by nothing else the page shows.
        """
        return {
            Regime.ULGA: "ulga na start",
            Regime.PREFERENTIAL: "preferencyjne składki",
            Regime.FULL: "pełne składki",
        }[self]

    @property
    def insurance_code(self) -> str:
        """The kod tytułu ubezpieczenia ZUS registers a sole trader under for this regime.

        Ulga na start is registered for health insurance alone, on a ZUS ZZA; the other two on
        a ZUS ZUA for the social insurances and health together.
        """
        return {
            Regime.ULGA: "05 40 00",
            Regime.PREFERENTIAL: "05 70 00",
            Regime.FULL: "05 10 00",
        }[self]


def contribution(base: decimal.Decimal, rate: decimal.Decimal) -> decimal.Decimal:
    """One component of a month's contributions: a percentage of the base, to the grosz."""
    return (base * rate / 100).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


# Which rule leaves a component off, for the two a base can charge nothing on.
NOT_ELECTED: Final = "not elected"
BELOW_MINIMUM_WAGE: Final = "not owed below the minimum wage"
PAST_FUNDS_AGE: Final = "not owed from age {age}"


@dataclasses.dataclass(frozen=True)
class Component:
    """One line of what a base charges: what charges it, and what it comes to."""

    label: str
    amount: decimal.Decimal
    # The percentage of the base this was charged at, or nothing where the base does not
    # charge it at all - `note` says which rule leaves it off.
    rate: decimal.Decimal | None
    note: str
    # Whether the payer elects this one rather than owing it, which chorobowe alone is. A page
    # stating what a base charges anybody has to strike its column both with and without it.
    voluntary: bool = False


def _component(
    label: str,
    amount: decimal.Decimal | None,
    rate: decimal.Decimal,
    left_off: str = "",
    *,
    voluntary: bool = False,
) -> Component:
    """One line of a base, either charged at `rate` or left off by the rule `left_off` states.

    A base charges nothing for a component only where a rule leaves it off, which is why the two
    that carry a rule are the only two this can turn into anything but a percentage of the base:
    a base is above zero wherever these are read, so a percentage of one cannot be nothing.
    `AnnouncedBase` writes a component it does not charge as nothing and `Social` as a zero, and
    both mean the rule applied.
    """
    if amount:
        return Component(label=label, amount=amount, rate=rate, note="", voluntary=voluntary)

    return Component(label=label, amount=ZERO, rate=None, note=left_off, voluntary=voluntary)


def _components(charged: AnnouncedBase | Social, no_funds: str = BELOW_MINIMUM_WAGE) -> tuple[Component, ...]:
    """What a base charges, line by line, each against the rate that charged it.

    In the order a DRA states them.

    Only two of them can be left off - chorobowe unless the payer elected it, and FP and FS by the
    rule `no_funds` states - and only those two carry the rule that would leave them off.
    """
    return (
        _component("Emerytalne", charged.pension, PENSION_RATE),
        _component("Rentowe", charged.disability, DISABILITY_RATE),
        _component("Wypadkowe", charged.accident, charged.accident_rate),
        _component("Chorobowe", charged.sickness, SICKNESS_RATE, NOT_ELECTED, voluntary=True),
        _component("FP + FS", charged.funds, FUNDS_RATE, no_funds),
    )


@dataclasses.dataclass(frozen=True)
class AnnouncedBase:
    """One base a year's announced wages set, and what it comes to component by component.

    Chorobowe is stated whether or not any given payer elected it, and the funds only where the
    base reaches the minimum wage they are owed from - so this is what the base itself charges
    rather than what any one taxpayer owes.
    """

    # What the base is set under, and the stretch of the year it holds for - empty unless a
    # mid-year rise in the minimum wage gives the preferential period two.
    regime: Regime
    stretch: str
    base: decimal.Decimal
    # The rate wypadkowe is stated at, the one for a payer reporting at most nine insured
    # (`ACCIDENT_RATE`).
    accident_rate: decimal.Decimal
    pension: decimal.Decimal
    disability: decimal.Decimal
    accident: decimal.Decimal
    sickness: decimal.Decimal
    # FP + FS, or nothing where the base falls below the minimum wage they are owed from.
    funds: decimal.Decimal | None

    @property
    def components(self) -> tuple[Component, ...]:
        """What this base charges, line by line, each against the rate that charged it."""
        return _components(self)

    @property
    def owed(self) -> tuple[Component, ...]:
        """The components everybody on the base owes, which are the ones `without_sickness` strikes."""
        return tuple(part for part in self.components if not part.voluntary)

    @property
    def elected(self) -> tuple[Component, ...]:
        """The components a payer elects rather than owes, struck onto the subtotal that leaves them out."""
        return tuple(part for part in self.components if part.voluntary)

    @property
    def total(self) -> decimal.Decimal:
        """What the base charges in full, chorobowe included."""
        return self.without_sickness + self.sickness

    @property
    def without_sickness(self) -> decimal.Decimal:
        """The same without chorobowe, which a sole trader elects rather than owes.

        Both figures are published - biznes.gov.pl states the preferential base each way and ZUS
        the full one - so both are stated here, a payer checking whichever they elected.
        """
        return self.pension + self.disability + self.accident + (self.funds or ZERO)


def announced_bases(published: SocialContributionYear, accident_rate: decimal.Decimal) -> tuple[AnnouncedBase, ...]:
    """Every base a year's two announced wages set.

    The preferential base follows the minimum wage and so steps with it: one stretch where the
    wage holds all year, two where it rises in July. The full base follows the forecast wage,
    which is announced once and does not step, so it holds the year through - only the
    threshold the funds join at can move under it, which is why it is measured against the
    highest minimum wage the year carries.

    What these are for is checking a typed wage against what ZUS and biznes.gov.pl published:
    a figure from the wrong announcement reproduces neither.
    """
    january = datetime.date(published.year, 1, 1)
    december = datetime.date(published.year, 12, 1)

    stretches = [("", january)]
    if published.minimum_wage_from_july is not None:
        stretches = [(" to June", january), (" from July", datetime.date(published.year, published.JULY, 1))]

    bases = [
        (Regime.PREFERENTIAL, stretch, published.preferential_base_in(month), published.minimum_wage_in(month))
        for stretch, month in stretches
    ]
    bases.append((Regime.FULL, "", published.full_base, published.minimum_wage_in(december)))

    return tuple(
        AnnouncedBase(
            regime=regime,
            stretch=stretch,
            base=base,
            accident_rate=accident_rate,
            pension=contribution(base, PENSION_RATE),
            disability=contribution(base, DISABILITY_RATE),
            accident=contribution(base, accident_rate),
            sickness=contribution(base, SICKNESS_RATE),
            funds=contribution(base, FUNDS_RATE) if base >= minimum_wage else None,
        )
        for regime, stretch, base, minimum_wage in bases
    )


def regime_on(seller: Seller, month: datetime.date) -> Regime | None:
    """Which regime covers a month, or nothing where the business had not started by it or its
    reliefs are not chosen yet (`Seller.reliefs_chosen`).

    `month` is the first of it. The whole sequence follows from the day the business started
    and the two reliefs elected: art. 18 ust. 2 keeps the month a mid-month start fell in out
    of the six, and art. 18aa runs the 24 preferential months from the end of the ulga period
    rather than from the start of the business, so the two are consecutive. Without ulga the 24
    are counted as the six are (`_preferential_months`).

    Full contributions from the month after those, and for good. A taxpayer who elected
    neither relief is on them from the month the business started. One who has not said yet is
    on none of them here: reading the reliefs left unticked as not taken would state full
    contributions for months a new business may owe none of.
    """
    started = seller.business_started_on
    if started is None or not seller.reliefs_chosen or (month.year, month.month) < (started.year, started.month):
        return None

    elapsed = (month.year - started.year) * 12 + month.month - started.month

    ulga = _ulga_months(seller)
    if elapsed < ulga:
        return Regime.ULGA

    if elapsed < ulga + _preferential_months(seller):
        return Regime.PREFERENTIAL

    return Regime.FULL


def _ulga_months(seller: Seller) -> int:
    """How many months from the start of the business the ulga na start period covers.

    Six, plus the month the business started in where it did not start on the first of one:
    art. 18 ust. 2 excludes that month from the six, and it is free of social contributions
    regardless, so the relief runs a month longer in wall-clock terms.
    """
    if not seller.ulga_na_start:
        return 0

    return ULGA_MONTHS + 1 if _started_mid_month(seller) else ULGA_MONTHS


def _preferential_months(seller: Seller) -> int:
    """How many months the preferential period covers: 24, plus the month the business started in
    where it did not start on the first of one and ulga na start did not cover that month.

    Art. 18a ust. 1 ustawy o sus gives the first 24 calendar months from the day the business
    started, and a month started in part is not one of them: a business started on 25 January 2024
    pays from the preferential base to 31 January 2026 (example 43 of ZUS's "Zasady podlegania
    ubezpieczeniom społecznym i ubezpieczeniu zdrowotnemu", 2026). After ulga na start the period
    opens on the first of a month, so it holds 24.
    """
    if not seller.preferential_contributions:
        return 0

    partial = _started_mid_month(seller) and not seller.ulga_na_start

    return PREFERENTIAL_MONTHS + 1 if partial else PREFERENTIAL_MONTHS


def _started_mid_month(seller: Seller) -> bool:
    """Whether the business started after the first of a month."""
    started = seller.business_started_on

    return started is not None and started.day != 1


@dataclasses.dataclass(frozen=True)
class Stretch:
    """The months one regime covers, from `first` to the end of `last`. Full contributions go on
    for good, so their stretch has no last month."""

    regime: Regime
    first: datetime.date
    last: datetime.date | None


def stretches(seller: Seller) -> tuple[Stretch, ...]:
    """The regimes the elections produce, oldest first, or nothing without a start date or
    before the reliefs are chosen, as `regime_on` reads them."""
    started = seller.business_started_on
    if started is None or not seller.reliefs_chosen:
        return ()

    first = started.replace(day=1)
    ulga = _ulga_months(seller)
    preferential = _preferential_months(seller)

    found = []
    if ulga:
        found.append(Stretch(Regime.ULGA, first, _shifted(first, ulga - 1)))
    if preferential:
        found.append(Stretch(Regime.PREFERENTIAL, _shifted(first, ulga), _shifted(first, ulga + preferential - 1)))
    found.append(Stretch(Regime.FULL, _shifted(first, ulga + preferential), None))

    return tuple(found)


def sequence(seller: Seller) -> str:
    """The months the elections produce, in words, or nothing without a start date.

    The dates are the whole of what the elections mean, and they are worked out rather than
    entered, so this is where a reader checks the boxes they ticked against what follows from
    them: "ulga na start to February 2027, preferencyjne składki to February 2029, pełne
    składki from March 2029".
    """
    return ", ".join(
        f"{stretch.regime.label} from {_named(stretch.first)}"
        if stretch.last is None
        else f"{stretch.regime.label} to {_named(stretch.last)}"
        for stretch in stretches(seller)
    )


@dataclasses.dataclass(frozen=True)
class Change:
    """The first day of a month a regime ends before and the next one begins on."""

    on: datetime.date
    leaves: Regime
    joins: Regime


def changes(seller: Seller) -> tuple[Change, ...]:
    """Every day the elections move the taxpayer from one regime to the next, oldest first.

    Read off `regime_on` month by month, up to the first month after both reliefs, so the two
    cannot disagree about where a regime ends. Nothing without a start date or before the reliefs
    are chosen, and nothing for a taxpayer who elected neither relief, who is on full contributions
    from the start and for good.
    """
    started = seller.business_started_on
    if started is None:
        return ()

    first = started.replace(day=1)
    reliefs = _ulga_months(seller) + _preferential_months(seller)
    months = [_shifted(first, offset) for offset in range(reliefs + 1)]
    regimes = [(month, regime_on(seller, month)) for month in months]

    return tuple(
        Change(on=month, leaves=leaves, joins=joins)
        for (_, leaves), (month, joins) in itertools.pairwise(regimes)
        if leaves is not joins and leaves is not None and joins is not None
    )


def _shifted(first: datetime.date, months: int) -> datetime.date:
    """The first of the month `months` after the one given."""
    total = first.month - 1 + months

    return datetime.date(first.year + total // 12, total % 12 + 1, 1)


def _named(month: datetime.date) -> str:
    return f"{month:%B %Y}"


@dataclasses.dataclass(frozen=True)
class Social:
    """What one month's social contributions come to, component by component."""

    regime: Regime
    base: decimal.Decimal
    # The rate wypadkowe is charged at, the one for a payer reporting at most nine insured
    # (`ACCIDENT_RATE`).
    accident_rate: decimal.Decimal
    pension: decimal.Decimal
    disability: decimal.Decimal
    accident: decimal.Decimal
    sickness: decimal.Decimal  # zero where chorobowe was not elected
    funds: decimal.Decimal  # FP + FS, zero where `no_funds` applies
    # A granted wakacje składkowe month, art. 17a: the contributions are owed and the state
    # pays them. Not the same thing as a ulga month, which owes none, and the page says so.
    exempt: bool
    # The days insured, in a month insured only in part, whose base is reduced to them; nothing
    # in any other.
    insured_days: int | None = None
    # The rule that leaves FP and FS off, where one does.
    no_funds: str = BELOW_MINIMUM_WAGE

    @property
    def total(self) -> decimal.Decimal:
        """What the social half of the month's DRA comes to."""
        return self.insurances + self.funds

    @property
    def insurances(self) -> decimal.Decimal:
        """The four insurance contributions, which a DRA sums in blok IV apart from the funds."""
        return self.pension + self.disability + self.accident + self.sickness

    @property
    def funds_past_age(self) -> decimal.Decimal:
        """FP and FS on the month's base where the payer's age alone leaves them off: a DRA may still
        have declared them. Nothing in any other month."""
        if self.funds or self.exempt or self.no_funds == BELOW_MINIMUM_WAGE:
            return ZERO

        return contribution(self.base, FUNDS_RATE)

    @property
    def not_charged(self) -> str:
        """Why the month charges nothing on a base, or empty where it charges the components.

        Two rules leave a month owing none of them: ulga na start, under which there is no base
        to charge at all, and a granted wakacje składkowe month, where the base stands and the
        state pays what it charges.
        """
        # Art. 18 ust. 1 Prawa przedsiębiorców and art. 17a ustawy o sus.
        if self.regime is Regime.ULGA:
            return "None owed under ulga na start"

        if self.exempt:
            return "Paid by the state for wakacje składkowe"

        return ""

    @property
    def components(self) -> tuple[Component, ...]:
        """The month's contributions line by line, each against the rate that charged it.

        A month charging none of them states `not_charged` instead, so every base these lines
        are read against is above zero.
        """
        return _components(self, self.no_funds)


@dataclasses.dataclass(frozen=True)
class Year:
    """The two year-wide facts every month of a year is worked out from.

    Read once and handed to `social`, because a caller working out a whole year works out
    twelve months and neither of these moves between them: the wages are one row and the
    granted months a handful at most.
    """

    # The wages the year's bases follow, or nothing where nobody has entered them.
    announced: SocialContributionYear | None
    # The first of every month ZUS granted wakacje składkowe for, one a year being the limit.
    granted: frozenset[datetime.date]

    @classmethod
    def read(cls, seller: Seller, year: int) -> Year:
        """Read a year as it bears on one taxpayer's months."""
        return cls(
            announced=SocialContributionYear.objects.filter(year=year).first(),
            granted=frozenset(seller.contribution_holidays.filter(month__year=year).values_list("month", flat=True)),
        )


# A month under ulga na start: no base, and nothing charged on one.
NONE_OWED: Final = Social(
    regime=Regime.ULGA,
    base=ZERO,
    accident_rate=ACCIDENT_RATE,
    pension=ZERO,
    disability=ZERO,
    accident=ZERO,
    sickness=ZERO,
    funds=ZERO,
    exempt=False,
)


def social(seller: Seller, year: int, month: int, published: Year | None = None) -> Social | None:
    """What the month's social contributions come to, or nothing where they cannot be worked out.

    Nothing where no regime covers the month (`regime_on`), or where nobody has entered the
    wages the year's bases come from.

    `published` is the year read once, for a caller asking about several of its months. One is
    read here where none is given.
    """
    first = datetime.date(year, month, 1)

    regime = regime_on(seller, first)
    if regime is None:
        return None

    # Art. 18 ust. 1 Prawo przedsiębiorców: no social contributions at all, so there is no base
    # to look a wage up for. The health contribution is owed throughout and is worked out
    # elsewhere.
    if regime is Regime.ULGA:
        return NONE_OWED

    if published is None:
        published = Year.read(seller, year)

    announced = published.announced
    if announced is None:
        return None

    return charged(
        regime,
        announced,
        first,
        chorobowe=seller.chorobowe,
        exempt=first in published.granted,
        insured_days=_insured_days(seller, first),
        past_funds_age=_past_funds_age(seller, first),
    )


def charged(  # noqa: PLR0913
    regime: Regime,
    announced: SocialContributionYear,
    month: datetime.date,
    *,
    chorobowe: bool,
    exempt: bool = False,
    insured_days: int | None = None,
    past_funds_age: int | None = None,
) -> Social:
    """What a month under preferencyjne or pełne składki is charged, from the year's wages alone.

    `chorobowe` is whether sickness insurance was elected, `exempt` whether the month is a granted
    wakacje składkowe month, `insured_days` how many days of it were insured where not all were, and
    `past_funds_age` the age FP and FS are no longer owed from where the payer is past it.
    """
    whole = announced.preferential_base_in(month) if regime is Regime.PREFERENTIAL else announced.full_base
    base = whole if insured_days is None else _reduced(whole, month, insured_days)

    # Art. 259 ust. 1 ustawy o rynku pracy i służbach zatrudnienia measures the base against the
    # minimum wage "w przeliczeniu na okres miesiąca", so a reduced one is measured whole.
    no_funds = ""
    if whole < announced.minimum_wage_in(month):
        no_funds = BELOW_MINIMUM_WAGE
    elif past_funds_age is not None:
        no_funds = PAST_FUNDS_AGE.format(age=past_funds_age)

    # Art. 17a ust. 1 frees the month of the four insurances and of FP and FS alike, the state
    # paying all of them; only the health contribution is left for the payer to transfer.
    if exempt:
        pension = disability = accident = sickness = funds = ZERO
    else:
        pension = contribution(base, PENSION_RATE)
        disability = contribution(base, DISABILITY_RATE)
        accident = contribution(base, ACCIDENT_RATE)
        sickness = contribution(base, SICKNESS_RATE) if chorobowe else ZERO
        funds = ZERO if no_funds else contribution(base, FUNDS_RATE)

    return Social(
        regime=regime,
        base=base,
        accident_rate=ACCIDENT_RATE,
        pension=pension,
        disability=disability,
        accident=accident,
        sickness=sickness,
        funds=funds,
        exempt=exempt,
        insured_days=insured_days,
        no_funds=no_funds,
    )


def _reduced(base: decimal.Decimal, month: datetime.date, insured_days: int) -> decimal.Decimal:
    """The base of a month insured for `insured_days` only: divided by the days of the month and
    multiplied by the days insured (art. 18 ust. 9 ustawy o sus), rounded to the grosz once, at the
    end, as ZUS's examples are."""
    days = calendar.monthrange(month.year, month.month)[1]

    return (base * insured_days / days).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def _insured_days(seller: Seller, month: datetime.date) -> int | None:
    """How many days of the month were insured, or nothing where all of them were.

    `month` is the first of it. Only the month a business started in can be insured in part, from
    the day it started, and it matters only without ulga na start: the relief covers that month
    whole, and every later boundary falls on the first.
    """
    started = seller.business_started_on
    if started is None or started.day == 1 or started.replace(day=1) != month:
        return None

    return calendar.monthrange(month.year, month.month)[1] - started.day + 1


def _past_funds_age(seller: Seller, month: datetime.date) -> int | None:
    """The age from which FP and FS are not owed, where the seller had reached it before `month`, or
    nothing where they had not or have entered no PESEL, which says whether it is 55 or 60.

    From the month after the birthday, as ZUS's guide for sole traders states it (Przewodnik dla
    rozpoczynających działalność gospodarczą, 2026). Its guide to FP frees the month of a birthday
    on the 1st for employees alone.
    """
    born = parties.pesel_born(seller.pesel) if parties.valid_pesel(seller.pesel) else None
    if born is None:
        return None

    age = FUNDS_AGE_WOMAN if parties.pesel_of_woman(seller.pesel) else FUNDS_AGE_MAN

    return age if (month.year - age, month.month) > (born.year, born.month) else None
