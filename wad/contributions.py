"""What a sole trader's own social contributions come to, month by month.

The rates are here and the wages they are applied to are in the database: art. 22 ust. 1
ustawy o systemie ubezpieczeń społecznych states these four and they have not moved in
decades, while the bases follow figures announced every year (`SocialContributionYear`).

Which base a month is charged on is not recorded anywhere either. It follows the day the
business started, the two reliefs the taxpayer elected and what else insures them, which is what
`regime_on` works out, so nothing has to be kept in step with a date somebody typed twice.
"""

from __future__ import annotations

import calendar
import dataclasses
import datetime
import decimal
import enum
from typing import TYPE_CHECKING, Final

from wad import parties
from wad.calendar_utils import POLAND_TZ
from wad.models import ACCIDENT_RATE, GROSZ, InsuredElsewhere, Seller, SocialContributionYear

if TYPE_CHECKING:
    import uuid
    from collections.abc import Iterable

    from wad.models import ContributionPayment, SickLeave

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
DAY: Final = datetime.timedelta(days=1)

# Art. 18 ust. 1 Prawo przedsiębiorców, and art. 18a ust. 1 ustawy o sus counted per art. 18aa.
ULGA_MONTHS: Final = 6
PREFERENTIAL_MONTHS: Final = 24
# How many months of pełne składki the reliefs' bar shows at least: they go on for good, so a year of them.
FULL_MONTHS_SHOWN: Final = 12


class Regime(enum.StrEnum):
    """Which of the sets of rules a month's social contributions are worked out under."""

    ULGA = "ulga"
    PREFERENTIAL = "preferential"
    FULL = "full"
    # A month after ulga na start in which a job or a pension leaves the business owing the health
    # contribution alone (`InsuredElsewhere`).
    HEALTH = "health"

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
            Regime.HEALTH: "składka zdrowotna only",
        }[self]

    @property
    def owes_social(self) -> bool:
        """Whether a month under this owes the social contributions, which a granted wakacje
        składkowe month does too, the state paying them."""
        return self in {Regime.PREFERENTIAL, Regime.FULL}

    @property
    def form(self) -> str:
        """The form a sole trader registers on for this: for the social insurances and health
        together, or for health alone, there being no duty to be insured for the rest."""
        return "ZUS ZUA" if self.owes_social else "ZUS ZZA"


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

    `month` is the first of it. A month insured elsewhere from its first day to its last owes the
    health contribution alone. One insured elsewhere in part is under its relief's regime, on a base
    reduced to the other days (`_insured_days`).
    """
    relief = _relief_on(seller, month)
    if relief is not None and relief.owes_social and _insured_days(seller, month) == 0:
        return Regime.HEALTH

    return relief


def _relief_on(seller: Seller, month: datetime.date) -> Regime | None:
    """Which regime the start date and the reliefs put a month under, whatever else insures the
    seller, or nothing where `regime_on` has nothing. The reliefs run on while the seller is insured
    elsewhere (example 94 of the guide `_preferential_months` cites).

    The whole sequence follows from the day the business started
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


def insured_elsewhere(seller: Seller, day: datetime.date) -> bool:
    """Whether a job or a pension insures the seller on a day, its first and last among them."""
    first, last = seller.insured_elsewhere_from, seller.insured_elsewhere_until

    return bool(seller.insured_elsewhere) and first is not None and first <= day and (last is None or day <= last)


# The first four digits of the kod tytułu ubezpieczenia a sole trader is registered under. A month
# owing the health contribution alone keeps its relief's (example 94 of the guide
# `_preferential_months` cites, where ulga na start ends beside a job: from 05 40 to 05 70).
TITLES: Final = {Regime.ULGA: "05 40", Regime.PREFERENTIAL: "05 70", Regime.FULL: "05 10"}

# Its fifth digit, for a right to an emerytura or a renta: 0 without one. ZUS's "Ogólne zasady
# wypełniania i korygowania dokumentów ubezpieczeniowych", chapter VII.
PENSION_DIGITS: Final = {InsuredElsewhere.EMERYTURA: "1", InsuredElsewhere.RENTA: "2"}


@dataclasses.dataclass(frozen=True)
class Title:
    """What a seller is registered with ZUS under: the regime, and the kod tytułu ubezpieczenia."""

    regime: Regime
    code: str


def title_on(seller: Seller, day: datetime.date) -> Title | None:
    """What the seller is registered with ZUS under on a day the business runs, or nothing where
    `regime_on` has nothing. The last digit, for a degree of disability, is always 0: none is asked."""
    relief = _relief_on(seller, day.replace(day=1))
    if relief is None:
        return None

    elsewhere = insured_elsewhere(seller, day)
    pension = PENSION_DIGITS.get(InsuredElsewhere(seller.insured_elsewhere), "0") if elsewhere else "0"

    return Title(
        regime=Regime.HEALTH if elsewhere and relief.owes_social else relief,
        code=f"{TITLES[relief]} {pension}0",
    )


@dataclasses.dataclass(frozen=True)
class Stretch:
    """The months one regime covers, from `first` to the end of `last`. Full contributions go on
    for good, so their stretch has no last month."""

    regime: Regime
    first: datetime.date
    last: datetime.date | None


def stretches(seller: Seller) -> tuple[Stretch, ...]:
    """The regimes the elections produce, oldest first, or nothing without a start date or
    before the reliefs are chosen, as `_relief_on` reads them, whatever else insures the seller."""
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
    składki from March 2029". What else insures the seller follows, the reliefs running on beside it.
    """
    reliefs = ", ".join(
        f"{stretch.regime.label} from {_named(stretch.first)}"
        if stretch.last is None
        else f"{stretch.regime.label} to {_named(stretch.last)}"
        for stretch in stretches(seller)
    )
    first, last = seller.insured_elsewhere_from, seller.insured_elsewhere_until
    if not reliefs or not seller.insured_elsewhere or first is None:
        return reliefs

    until = f" to {last:%-d %B %Y}" if last is not None else ""

    return f"{reliefs}; insured elsewhere from {first:%-d %B %Y}{until}, {Regime.HEALTH.label}"


@dataclasses.dataclass(frozen=True)
class Change:
    """A day the seller has to be registered with ZUS anew from: the first under another regime, or
    under another kod tytułu ubezpieczenia."""

    on: datetime.date
    leaves: Regime
    joins: Regime
    leaves_code: str
    joins_code: str

    @property
    def named(self) -> tuple[str, ...]:
        """What tells it from any other change, as its forms are recorded and posted."""
        return (self.on.isoformat(), str(self.leaves), str(self.joins), self.leaves_code, self.joins_code)


def changes(seller: Seller) -> tuple[Change, ...]:
    """Every day the elections, a job or a pension move the taxpayer from one title to the next,
    oldest first.

    Read off `title_on` either side of each day one could change on, so the two cannot disagree.
    Nothing without a start date or before the reliefs are chosen, and nothing for a taxpayer who
    elected neither relief and is insured by the business alone, who is on full contributions from
    the start and for good.
    """
    started = seller.business_started_on
    if started is None:
        return ()

    days = {stretch.first for stretch in stretches(seller)}
    if seller.insured_elsewhere_from is not None:
        days.add(seller.insured_elsewhere_from)
    if seller.insured_elsewhere_until is not None:
        days.add(seller.insured_elsewhere_until + DAY)

    found = []
    for day in sorted(day for day in days if day > started):
        before, after = title_on(seller, day - DAY), title_on(seller, day)
        if before is not None and after is not None and before != after:
            found.append(
                Change(
                    on=day,
                    leaves=before.regime,
                    joins=after.regime,
                    leaves_code=before.code,
                    joins_code=after.code,
                )
            )

    return tuple(found)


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
    # The days on zasiłek chorobowy, which the base is reduced by as well (`SickLeave`).
    sick_days: int = 0
    # The rule that leaves FP and FS off, where one does.
    no_funds: str = BELOW_MINIMUM_WAGE
    # What FP and FS would come to where the payer's age alone leaves them off: a DRA may still
    # have declared them. Zero in any other month.
    funds_past_age: decimal.Decimal = ZERO
    # The kod tytułu ubezpieczenia the month's DRA states, or nothing where it changes during the
    # month, as it does the day a pension starts.
    code: str = ""

    @property
    def total(self) -> decimal.Decimal:
        """What the social half of the month's DRA comes to."""
        return self.insurances + self.funds

    @property
    def insurances(self) -> decimal.Decimal:
        """The four insurance contributions, which a DRA sums in blok IV apart from the funds."""
        return self.pension + self.disability + self.accident + self.sickness

    @property
    def not_charged(self) -> str:
        """Why the month charges nothing on a base, or empty where it charges the components.

        Four rules leave a month owing none of them: ulga na start and a job or a pension, under
        which there is no base to charge at all, a granted wakacje składkowe month, where the
        base stands and the state pays what it charges, and zasiłek chorobowy on every day insured,
        which leaves none of the base.
        """
        # Art. 18 ust. 1 Prawa przedsiębiorców, and art. 9 and 17a ustawy o sus.
        if self.regime is Regime.ULGA:
            return "None owed under ulga na start"

        if self.regime is Regime.HEALTH:
            return "None owed while insured elsewhere"

        if self.exempt:
            return "Paid by the state for wakacje składkowe"

        if self.sick_days and not self.base:
            return "None owed for a whole month on zasiłek"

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
    """The year-wide facts every month of a year is worked out from.

    Read once and handed to `social`, because a caller working out a whole year works out
    twelve months and none of these moves between them: the wages are one row, and the granted
    months and those on zasiłek a handful at most.
    """

    # The wages the year's bases follow, or nothing where nobody has entered them.
    announced: SocialContributionYear | None
    # The first of every month ZUS granted wakacje składkowe for, one a year being the limit.
    granted: frozenset[datetime.date]
    # The days on zasiłek chorobowy (`SickLeave`), by the first of their month.
    sick_days: dict[datetime.date, int]

    @classmethod
    def read(cls, seller: Seller, year: int) -> Year:
        """Read a year as it bears on one taxpayer's months."""
        return cls(
            announced=SocialContributionYear.objects.filter(year=year).first(),
            granted=frozenset(seller.contribution_holidays.filter(month__year=year).values_list("month", flat=True)),
            sick_days=sick_days(seller),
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
    code = _code_in(seller, first)
    if regime is Regime.ULGA:
        return dataclasses.replace(NONE_OWED, code=code)

    # Art. 9 ust. 1 and 5 ustawy o sus: the same beside a job or a pension.
    if regime is Regime.HEALTH:
        return dataclasses.replace(NONE_OWED, regime=regime, code=code)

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
        sick_days=published.sick_days.get(first, 0),
        past_funds_age=_past_funds_age(seller, first),
        code=code,
    )


def charged(  # noqa: PLR0913
    regime: Regime,
    announced: SocialContributionYear,
    month: datetime.date,
    *,
    chorobowe: bool,
    exempt: bool = False,
    insured_days: int | None = None,
    sick_days: int = 0,
    past_funds_age: int | None = None,
    code: str = "",
) -> Social:
    """What a month under preferencyjne or pełne składki is charged, from the year's wages alone.

    `chorobowe` is whether sickness insurance was elected, `exempt` whether the month is a granted
    wakacje składkowe month, `insured_days` how many days of it were insured where not all were,
    `sick_days` how many of those were on zasiłek chorobowy, and `past_funds_age` the age FP and FS
    are no longer owed from where the payer is past it. `code` is what the month's DRA states
    (`Social.code`).
    """
    whole = announced.preferential_base_in(month) if regime is Regime.PREFERENTIAL else announced.full_base
    if exempt:
        # Art. 18d: the base of a month under wakacje składkowe is reduced for neither.
        insured_days, sick_days = None, 0

    base = whole
    if insured_days is not None or sick_days:
        insured = calendar.monthrange(month.year, month.month)[1] if insured_days is None else insured_days
        base = _reduced(whole, month, max(insured - sick_days, 0))

    pension = contribution(base, PENSION_RATE)
    disability = contribution(base, DISABILITY_RATE)
    accident = contribution(base, ACCIDENT_RATE)
    sickness = contribution(base, SICKNESS_RATE) if chorobowe else ZERO
    funds = contribution(base, FUNDS_RATE)
    funds_past_age = ZERO
    no_funds = ""

    # Art. 259 ust. 1 ustawy o rynku pracy i służbach zatrudnienia measures the base against the
    # minimum wage "w przeliczeniu na okres miesiąca", so a reduced one is measured whole.
    if whole < announced.minimum_wage_in(month):
        funds = ZERO
        no_funds = BELOW_MINIMUM_WAGE
    elif past_funds_age is not None:
        funds, funds_past_age = ZERO, funds
        no_funds = PAST_FUNDS_AGE.format(age=past_funds_age)

    # Art. 17a ust. 1 frees the month of the four insurances and of FP and FS alike, the state
    # paying all of them; only the health contribution is left for the payer to transfer.
    if exempt:
        pension = disability = accident = sickness = funds = funds_past_age = ZERO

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
        sick_days=sick_days,
        no_funds=no_funds,
        funds_past_age=funds_past_age,
        code=code,
    )


def _reduced(base: decimal.Decimal, month: datetime.date, insured_days: int) -> decimal.Decimal:
    """The base of a month charged for `insured_days` only: divided by the days of the month and
    multiplied by the days insured (art. 18 ust. 9 ustawy o sus), those on zasiłek chorobowy left out
    (ust. 10), rounded to the grosz once, at the end, as ZUS's examples are (example 31 of the guide
    `_preferential_months` cites, for zasiłek).

    Ust. 10 names an incapacity lasting part of a month. One lasting all of it leaves no day to
    charge, so the same division comes to nothing."""
    days = calendar.monthrange(month.year, month.month)[1]

    return (base * insured_days / days).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def insured_days(seller: Seller, month: datetime.date) -> int:
    """How many days of the month, whose first is `month`, the business insures the seller: the most
    that can be on zasiłek from it."""
    days = _insured_days(seller, month)

    return calendar.monthrange(month.year, month.month)[1] if days is None else days


def sick_days(seller: Seller) -> dict[datetime.date, int]:
    """The days on zasiłek chorobowy by the first of their month, as entered last (`SickLeave`), for the
    months that have any."""
    entered = seller.sick_leaves.order_by("created_at").values_list("month", "days")

    return {month: days for month, days in dict(entered).items() if days}


@dataclasses.dataclass(frozen=True)
class Parts:
    """The two parts of a month's składki that fall with zasiłek chorobowy: the social insurances, and FP
    and FS."""

    social: decimal.Decimal = ZERO
    funds: decimal.Decimal = ZERO

    @property
    def total(self) -> decimal.Decimal:
        """Both parts together."""
        return self.social + self.funds

    def __add__(self, other: Parts) -> Parts:
        return Parts(self.social + other.social, self.funds + other.funds)

    def __sub__(self, other: Parts) -> Parts:
        return Parts(self.social - other.social, self.funds - other.funds)

    def capped(self, most: Parts) -> Parts:
        """Each part up to that of `most`, and never less than nothing."""
        return Parts(max(min(self.social, most.social), ZERO), max(min(self.funds, most.funds), ZERO))


NOTHING: Final = Parts()


@dataclasses.dataclass(frozen=True)
class Credits:
    """What ZUS counts towards a taxpayer's składki from months overpaid for zasiłek chorobowy
    (`credited`)."""

    # What each payment recorded did not transfer, for those anything was counted towards.
    by_payment: dict[uuid.UUID, Parts] = dataclasses.field(default_factory=dict)
    # The same by the month whose składki it is: of the payments recorded for it, or, for a month not
    # paid yet, what its transfer is less by.
    by_month: dict[datetime.date, Parts] = dataclasses.field(default_factory=dict)
    # What no payment recorded has used yet.
    left: Parts = NOTHING

    def of(self, payments: Iterable[ContributionPayment]) -> Parts:
        """What was counted towards `payments`, together."""
        return sum((self.by_payment.get(payment.pk, NOTHING) for payment in payments), NOTHING)


def credited(seller: Seller, year: int) -> Credits:
    """What ZUS counts towards each month's składki, to the end of `year` or to the last month paid where
    that is later. The transfers, the ryczałt's deduction and the health band leave it out.

    A month on zasiłek chorobowy paid before its days were entered was paid in full, as ZUS asks until
    it grants the zasiłek. That month counts all it paid, in the month it was paid: the deduction is of
    the składki paid in the year (art. 26 ust. 1 pkt 2 lit. a of the PIT act, art. 81 ust. 2g of the
    health act for the band), and one given back later is added in the year it comes back, not taken out
    of the year it was paid (art. 21 ust. 2a of the ryczałt act). ZUS counts what is over the reduced
    składki towards later ones (art. 24 ust. 6a ustawy o sus), so less is transferred for those. They are
    recorded in full, so it comes off here.

    It goes to the months after the one overpaid, in their order, paid or not, and what a month's składki
    can't take goes on to the next. An earlier month not recorded as paid takes none: ZUS would have
    settled it from the payment of the month overpaid, as a payment goes to the oldest debt first (§ 12
    ust. 2, 4 and 5 of the settlement regulation, Dz.U. 2022 poz. 1771). A payment takes what was
    overpaid by the days entered, and the month's payments recorded, when it was made, so entering
    others later changes no payment already recorded.

    A payment for a month handled elsewhere is recorded at what was transferred, so nothing comes off
    it, nor off any other for its zasiłek.
    """
    first = seller.taxes_from
    entered: dict[datetime.date, list[SickLeave]] = {}
    if first is not None:
        for leave in seller.sick_leaves.filter(month__gte=first).order_by("month", "created_at"):
            entered.setdefault(leave.month, []).append(leave)
    if first is None or not entered:
        return Credits()

    made: dict[datetime.date, list[ContributionPayment]] = {}
    for payment in seller.contribution_payments.filter(covers__gte=first).order_by("paid_on", "created_at"):
        made.setdefault(payment.covers, []).append(payment)  # ty: ignore[no-matching-overload]

    overpaid = _Overpaid(seller, entered, made)
    used = dict.fromkeys(entered, NOTHING)
    by_payment: dict[uuid.UUID, Parts] = {}
    by_month: dict[datetime.date, Parts] = {}
    left = NOTHING

    month = min(entered)
    while month <= max([datetime.date(year, 12, 1), *made]):
        for payment in made.get(month, [None]):
            room = overpaid.owed(month) if payment is None else Parts(payment.social, payment.funds)
            taken = NOTHING
            for source in entered:
                if source < month:
                    counted = (overpaid.when(source, payment) - used[source]).capped(room - taken)
                    used[source] += counted
                    taken += counted

            by_month[month] = by_month.get(month, NOTHING) + taken
            if payment is None:
                left += taken
            else:
                by_payment[payment.pk] = taken

        month = _shifted(month, 1)

    for source in entered:
        over = overpaid.when(source)
        left += (over - used[source]).capped(over)

    return Credits(by_payment, by_month, left)


class _Overpaid:
    """What each month on zasiłek chorobowy was paid over its reduced składki, by the days `entered` for
    it, oldest first, and the payments `made` for each month (`credited`)."""

    def __init__(
        self,
        seller: Seller,
        entered: dict[datetime.date, list[SickLeave]],
        made: dict[datetime.date, list[ContributionPayment]],
    ) -> None:
        self.seller = seller
        self.entered = entered
        self.made = made
        self.years: dict[int, Year] = {}
        # The health contribution each DRA recorded declared, by the first of its month.
        self.declared = dict(
            seller.contribution_declarations.filter(month__in=entered, health__isnull=False).values_list(
                "month", "health"
            )
        )

    def owed(self, month: datetime.date, days: int | None = None) -> Parts:
        """What the month owes with `days` on zasiłek, those entered last where none are given. Nothing
        where it cannot be worked out."""
        if month.year not in self.years:
            self.years[month.year] = Year.read(self.seller, month.year)

        published = self.years[month.year]
        if days is not None:
            published = dataclasses.replace(published, sick_days={month: days})

        owed = social(self.seller, month.year, month.month, published)

        return NOTHING if owed is None else Parts(owed.insurances, owed.funds)

    def when(self, month: datetime.date, payment: ContributionPayment | None = None) -> Parts:
        """How much `month` was overpaid by the days entered when `payment` was made, or by those entered
        last where it is one still to make. Nothing where the month's own payment was recorded only after
        `payment`, which was then made in full.

        Only what the days took off after the month was paid: składki that differ for another reason, such
        as chorobowe turned off since, were not overpaid. Health the month's DRA declares over what was
        paid is settled from it first (§ 14 and 18 of the settlement regulation, `credited`)."""
        paid = self.made.get(month)
        if paid is None or (payment is not None and payment.created_at < paid[-1].created_at):
            return NOTHING

        leaves = self.entered[month]
        stated = [leave.days for leave in leaves if leave.created_at < paid[-1].created_at]
        known = [leave.days for leave in leaves if payment is None or _entered_by(leave, payment)]
        owed = self.owed(month, known[-1] if known else 0)
        paid_over = sum((Parts(each.social, each.funds) for each in paid), NOTHING) - owed

        over = (self.owed(month, stated[-1] if stated else 0) - owed).capped(paid_over)

        health = max(self.declared.get(month, ZERO) - sum((each.health for each in paid), ZERO), ZERO)
        from_social = min(health, over.social)

        return (over - Parts(from_social, health - from_social)).capped(over)


def _entered_by(leave: SickLeave, payment: ContributionPayment) -> bool:
    """Whether the days were entered when the payment was made, so that it was made at the amount they
    leave: by the day it was made, and before it was recorded."""
    return leave.created_at.astimezone(POLAND_TZ).date() <= payment.paid_on and leave.created_at < payment.created_at


def _insured_days(seller: Seller, month: datetime.date) -> int | None:
    """How many days of the month the business insured the seller, or nothing where all of them.

    `month` is the first of it. The month a business started in counts from the day it started, and
    the days a job or a pension insures them count in no month (`insured_elsewhere`). It matters
    only without ulga na start, which covers whole months.
    """
    insured = sum(not insured_elsewhere(seller, day) for day in _days_run(seller, month))

    return None if insured == calendar.monthrange(month.year, month.month)[1] else insured


def _days_run(seller: Seller, month: datetime.date) -> list[datetime.date]:
    """The days of the month the business ran, which is all of them but in the month it started.
    `month` is the first of it."""
    days = [month + DAY * number for number in range(calendar.monthrange(month.year, month.month)[1])]

    return [day for day in days if seller.business_started_on is None or day >= seller.business_started_on]


def _code_in(seller: Seller, month: datetime.date) -> str:
    """The kod tytułu ubezpieczenia the seller is registered under throughout the month, whose first
    day `month` is, or nothing where it changes during it."""
    codes = {title.code for day in _days_run(seller, month) if (title := title_on(seller, day)) is not None}

    return codes.pop() if len(codes) == 1 else ""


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
