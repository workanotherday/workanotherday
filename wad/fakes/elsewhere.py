"""Businesses run elsewhere before they join Work Another Day: the histories the joining mid-year
wizard brings over, for the seeded accounts to try it with.

Each persona is a sole trader on ryczałt who ran a business elsewhere this year, or last, and
wants Work Another Day to take over: who they are, as a user knows it (`Taxpayer`), the invoices
they issued elsewhere (`Sale`), and how they paid ZUS and the tax office, with the deviations each
plants named in its definition. Every date is set from the day the seed ran (the business clock's
today then): Y is its year and F its month, the first month in Work Another Day for every persona
but Ola, whose first month is January Y+1.

`work_out` turns a definition into its history, the records a user would hold of it: the register
the previous program kept, the DRAs filed and the składki paid, the ryczałt paid and what the tax
office booked, the bank transfers. Its figures come from this module's own month-by-month working,
as the user's accountant would do it: the per-year wages and bases are
read from Work Another Day's contribution tables, which are data, and none of the application's
own working (`wad.obligations`, `wad.contributions`) is called, so a test holding the two against
each other finds where either is wrong. Amounts in another currency are converted at NBP's rate for
the working day before, as the law says and as the application converts them, the rates asked of
NBP when the seed runs.

The seed keeps, per account, which persona it is, the seed's day, the rates and the KSeF numbers
the fake KSeF gave the invoices it was sent (`Elsewhere`); the history is worked out from them
whenever it is asked for, the same every time. What it holds is shown as of the business clock's
today (`History.as_of`): a record dated later is not there yet, so a payment made "next week"
appears once the clock passes it. /fake/ shows it on the account's card, Your business elsewhere,
with the three documents a user would download: the previous program's JPK_EWP(4), the DRAs as
ePłatnik exports them (KEDU 5.7) and the tax account as e-Urząd Skarbowy exports it (XLSX).

The fake CEIDG answers a persona's NIP with its register entry (`Elsewhere.registered`), once the
persona is seeded.
"""

from __future__ import annotations

import calendar
import contextlib
import dataclasses
import datetime
import decimal
import functools
import json
from typing import TYPE_CHECKING, Final

from django.conf import settings

from wad import ewidencja, jpk, nrb
from wad.calendar_utils import is_weekend, now_in_poland
from wad.contributions import DISABILITY_RATE, FUNDS_RATE, PENSION_RATE, SICKNESS_RATE
from wad.fakes import eplatnik, fa3, ppe, store
from wad.fakes.ksef import ACCEPTED
from wad.models import ACCIDENT_RATE, HealthContributionYear, Seller, SocialContributionYear
from wad.tax_offices import TAX_OFFICES

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Generator, Iterable, Mapping
    from pathlib import Path

    from django.contrib.auth.models import User

    from wad.fakes.ksef import Ksef

D = decimal.Decimal
ZERO: Final = D(0)
GROSZ: Final = D("0.01")
ZLOTY: Final = D(1)

# KSeF holds the invoices a tool sends it from 1 April 2026, when it became mandatory for a
# business invoicing more than 10 000 zł a month; one under that limit may issue outside it until
# the end of 2026, as Kasia and Ola do.
KSEF_FROM: Final = datetime.date(2026, 4, 1)

# The health contribution: 9 percent of a base set by the przychód so far less the social
# contributions paid, which steps up past each threshold (art. 81 ust. 2f of the health act).
HEALTH_RATE: Final = D(9)
THRESHOLDS: Final = (D(60_000), D(300_000))
LOWER, MIDDLE, UPPER = 0, 1, 2
# What percent of the average wage each band's base is.
HEALTH_SHARES: Final = (D(60), D(100), D(180))

# The social contributions' bases: 30 percent of the minimum wage for preferencyjne składki, 60
# percent of the forecast average wage for pełne (art. 18a ust. 1 and art. 18 ust. 8 of the social
# insurance act); ulga na start runs for 6 months, plus a month begun part way, and preferencyjne
# for the 24 after it, or without ulga for 24, plus a month begun part way.
PREFERENTIAL_SHARE: Final = D("0.30")
FULL_SHARE: Final = D("0.60")
ULGA_MONTHS: Final = 6
PREFERENTIAL_MONTHS: Final = 24
JULY: Final = 7
APRIL: Final = 4

ULGA_CODE: Final = "05 40 00"
PREFERENTIAL_CODE: Final = "05 70 00"
FULL_CODE: Final = "05 10 00"

# The ryczałt rates the personas bill at.
IT_SERVICES: Final = D(12)
OTHER_SERVICES: Final = D("8.5")

# A month's ryczałt and a DRA's składki are due on the 20th of the next month.
DUE_DAY: Final = 20

# How many working days the tax office takes to book a payment, during which e-Urząd Skarbowy
# lists it as Oczekująca.
BOOKING_DAYS: Final = 3
PENDING: Final = "Oczekująca"
# The Ryczałt row of a month not yet paid in full. Check e-Urząd Skarbowy
# judges no Ryczałt row's status, so nothing depends on the word.
UNSETTLED: Final = "Nierozliczona"

ZUS: Final = "ZUS"
TAX_OFFICE: Final = "Urząd Skarbowy"

# What the planted short payment leaves unpaid.
SHORT_BY: Final = D("100.00")

# The first of a payment split in two, the rest following a week later.
FIRST_PART: Final = D(1000)


class UnavailableError(Exception):
    """Raised when a history cannot be worked out: a year's wages or bases not entered."""


# What a user knows of their own business.


@dataclasses.dataclass(frozen=True)
class Address:
    """An address as the register and the setup wizard hold one."""

    street: str
    building: str
    unit: str
    postcode: str
    town: str

    def __str__(self) -> str:
        number = f"{self.building}/{self.unit}" if self.unit else self.building
        return f"{self.street} {number}, {self.postcode} {self.town}"


@dataclasses.dataclass(frozen=True)
class Taxpayer:
    """The sole trader: the details the setup wizard asks for, and how they answered ZUS's questions.

    `excluded` is the answer to "Does either of these apply to you?" (another business in the 60
    months before the start, or work for a former employer), which rules out both reliefs.
    `home` is the home address by the seller's residence fields. `iban` and `bic` are the business
    account invoices are paid into.
    """

    first_name: str
    last_name: str
    business_name: str
    short_name: str
    nip: str
    regon: str
    pesel: str
    born: datetime.date
    started: datetime.date
    address: Address
    home: Mapping[str, str]
    tax_office: str
    zus_id: str
    iban: str
    bic: str
    excluded: bool
    ulga: bool
    preferential: bool
    chorobowe: bool
    accident_rate: decimal.Decimal = ACCIDENT_RATE
    # The periods the business was suspended for: the first and the last day of each.
    suspended: tuple[tuple[datetime.date, datetime.date], ...] = ()

    def active_days(self, month: datetime.date) -> int:
        """How many days of a month the business ran."""
        days = (month + datetime.timedelta(days=number) for number in range(_end(month).day))
        return sum(day >= self.started and not self.is_suspended(day) for day in days)

    def is_suspended(self, day: datetime.date) -> bool:
        return any(first <= day <= last for first, last in self.suspended)

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def tax_office_name(self) -> str:
        return next(office.name for office in TAX_OFFICES if office.code == self.tax_office)

    @property
    def home_address(self) -> str:
        home = self.home
        number = "/".join(part for part in (home["residence_building"], home["residence_unit"]) if part)
        return f"ul. {home['residence_street']} {number}, {home['residence_postcode']} {home['residence_town']}"

    @property
    def bank_account(self) -> str:
        """The IBAN as a bank writes it out."""
        return f"PL{nrb.formatted(self.iban)}"

    @property
    def zus_account(self) -> str:
        """The numer rachunku składkowego ZUS gave the payer: ZUS's prefix, 001 and the NIP."""
        body = f"{nrb.ZUS_PREFIX}001{self.nip}"
        return nrb.check_digits(body) + body


@dataclasses.dataclass(frozen=True)
class Client:
    """A buyer the persona invoiced: a Polish business by its NIP, or one in another EU state by its
    VAT number without the prefix."""

    name: str
    country: str
    tax_id: str
    address: str
    currency: str

    @property
    def tax_number(self) -> str:
        """The number an invoice names the buyer by: the NIP, or the VAT number with its prefix."""
        return self.tax_id if self.country == "PL" else f"{self.country}{self.tax_id}"


@dataclasses.dataclass(frozen=True)
class Sale:
    """An invoice issued elsewhere, net of VAT: billing `period` where it bills one, otherwise a
    service done on the day it was issued. A correction names the invoice it `corrects` and states
    by how much it changes it (`amount`, negative for less), the reason for it in `service`."""

    number: str
    client: Client
    issued: datetime.date
    period: tuple[datetime.date, datetime.date] | None
    amount: decimal.Decimal
    rate: decimal.Decimal
    service: str
    paid_on: datetime.date | None = None
    corrects: str = ""

    @property
    def currency(self) -> str:
        return self.client.currency

    @property
    def revenue_on(self) -> datetime.date:
        """The day its revenue arose: the last day of the period it bills, or the day it was issued
        (art. 14 ust. 1c and 1e PIT). A correction of a mistake takes the day of the invoice it
        corrects, which its period is."""
        return self.period[1] if self.period is not None else self.issued


@dataclasses.dataclass(frozen=True)
class Business:
    """A persona's business elsewhere: the taxpayer, their sales, how they paid, and what is planted.

    Habits are days of the month after the one paid for: `files_on` the DRA, `zus_on` the składki,
    `tax_on` the ryczałt. `december_paid_on` is when the year before's December składki were paid,
    and `last_zus_paid_on` and `last_tax_paid_on` replace the habit for the last month kept elsewhere.

    The year before, where the business ran in it, is told by its health contribution's bands, one
    per month (LOWER, MIDDLE or UPPER), the band it ended in and its przychód, which the April DRA's
    annual settlement is worked out from. Where it did not run, `employment_revenue` is the
    przychód in that year's PIT-37, which a return sent in the year after next is authorised with.

    The plants, each a month or nothing: `zus_split` paid in two transfers, `zus_short` paid
    SHORT_BY short, `tax_split` ryczałt paid in two transfers, `tax_unpaid` ryczałt never paid. With
    `corrected_dra`, the first month whose health band rose was filed at the band before and
    corrected by a second DRA (02). With `pending_tax`, the last month's ryczałt is paid the day
    before the seed and stays Oczekująca for BOOKING_DAYS working days.
    """

    persona: str
    seeded_on: datetime.date
    taxpayer: Taxpayer
    first_month: datetime.date
    sales: tuple[Sale, ...]
    # Whether the previous program kept a register it can export as JPK_EWP(4), and whether it put
    # an invoice issued in January for the December before into this year's.
    keeps_register: bool
    december_in_register: bool
    # Whether the tool sends its invoices to KSeF (from KSEF_FROM).
    sends_to_ksef: bool
    files_on: int
    zus_on: int
    tax_on: int
    december_paid_on: datetime.date | None = None
    settlement_paid_on: datetime.date | None = None
    last_zus_paid_on: datetime.date | None = None
    last_tax_paid_on: datetime.date | None = None
    year_before_bands: tuple[int, ...] = (LOWER,) * 12
    year_before_band: int = LOWER
    year_before_revenue: decimal.Decimal = ZERO
    employment_revenue: decimal.Decimal = ZERO
    zus_split: datetime.date | None = None
    zus_short: datetime.date | None = None
    tax_split: datetime.date | None = None
    tax_unpaid: datetime.date | None = None
    corrected_dra: bool = False
    pending_tax: bool = False

    @property
    def year(self) -> int:
        """The year the history is kept for: the first month's, or the year before it for a first
        month in January."""
        return self.first_month.year if self.first_month.month > 1 else self.first_month.year - 1

    @property
    def months(self) -> list[datetime.date]:
        """The months of `year` kept elsewhere: from the business's start, or January, to the one
        before the first month."""
        start = max(_first(self.taxpayer.started), datetime.date(self.year, 1, 1))

        return _months_between(start, self.first_month)

    @property
    def returned_year(self) -> int:
        return self.year - 1

    @property
    def returned_revenue(self) -> decimal.Decimal:
        """The przychód in the PIT return for `returned_year`: the business's, or else the employment's."""
        return self.year_before_revenue or self.employment_revenue

    def in_ksef(self, sale: Sale) -> bool:
        return self.sends_to_ksef and sale.issued >= KSEF_FROM


# What the history holds.


@dataclasses.dataclass(frozen=True)
class Row:
    """A row of the register the persona's accounts hold, in PLN: an invoice, a correction, or an
    FX difference on an invoice paid in a foreign currency, dated the day the money arrived."""

    entered_on: datetime.date
    revenue_on: datetime.date
    document: str
    amount: decimal.Decimal
    rate: decimal.Decimal
    kind: ewidencja.EntryKind
    note: str
    ksef_number: str = ""
    country: str = ""
    tax_id: str = ""


@dataclasses.dataclass(frozen=True)
class Transfer:
    """A bank transfer to ZUS or the tax office, for the month `covers`. `settles` is the year an
    annual settlement of the health contribution is for. A transfer to ZUS is divided as ZUS divides
    it: `insurances`, `funds` (FP and FS) and `health`."""

    day: datetime.date
    payee: str
    title: str
    amount: decimal.Decimal
    covers: datetime.date
    insurances: decimal.Decimal = ZERO
    funds: decimal.Decimal = ZERO
    health: decimal.Decimal = ZERO
    settles: int | None = None


@dataclasses.dataclass(frozen=True)
class Booked:
    """A row of the tax account e-Urząd Skarbowy shows: a month's ryczałt due, or a payment of it.
    It is there from `booked_on`, and settled (Rozliczona) from `settled_on`, or never."""

    transaction: ppe.Transaction
    booked_on: datetime.date
    settled_on: datetime.date | None


@dataclasses.dataclass(frozen=True)
class History:
    """Everything a persona's accounts hold, every record dated."""

    business: Business
    rows: tuple[Row, ...]
    dras: tuple[eplatnik.Declared, ...]
    transfers: tuple[Transfer, ...]
    booked: tuple[Booked, ...]
    ksef_numbers: Mapping[str, str]

    def as_of(self, today: datetime.date) -> Records:
        """What there is to see on `today`: each record dated up to it, each tax row's status as it
        stands that day."""
        business = self.business
        taxes = [
            dataclasses.replace(
                each.transaction,
                status=ppe.SETTLED if each.settled_on is not None and each.settled_on <= today else _unsettled(each),
            )
            for each in self.booked
            if each.booked_on <= today
        ]

        return Records(
            business=business,
            today=today,
            sales=tuple(
                Issued(
                    sale=sale,
                    in_ksef=business.in_ksef(sale),
                    ksef_number=self.ksef_numbers.get(sale.number, ""),
                    paid_on=sale.paid_on if sale.paid_on is not None and sale.paid_on <= today else None,
                )
                for sale in business.sales
                if sale.issued <= today
            ),
            register=tuple(row for row in self.rows if row.entered_on <= today),
            transfers=tuple(each for each in self.transfers if each.day <= today),
            dras=tuple(each for each in self.dras if each.filed_on <= today),
            taxes=tuple(_latest_first(taxes)),
        )


@dataclasses.dataclass(frozen=True)
class Issued:
    """An invoice as the card lists it: where it is in KSeF, and paid when, if it is yet."""

    sale: Sale
    in_ksef: bool
    ksef_number: str
    paid_on: datetime.date | None


@dataclasses.dataclass(frozen=True)
class Records:
    """A history as of `today`, and the documents a user would download of it."""

    business: Business
    today: datetime.date
    sales: tuple[Issued, ...]
    register: tuple[Row, ...]
    transfers: tuple[Transfer, ...]
    dras: tuple[eplatnik.Declared, ...]
    taxes: tuple[ppe.Transaction, ...]

    @property
    def taxpayer(self) -> Taxpayer:
        return self.business.taxpayer

    @property
    def filed_rows(self) -> tuple[Row, ...]:
        """The rows the previous program's register holds: those entered before the first month,
        when the persona stopped using it."""
        if not self.business.keeps_register:
            return ()

        return tuple(row for row in self.register if row.entered_on < self.business.first_month)

    @property
    def register_rows(self) -> tuple[Row, ...]:
        """The rows of the previous program's JPK_EWP(4) for the year: its rows of the year, and
        where it puts an invoice by its entry date, the year's rows by that."""
        return tuple(
            row
            for row in self.filed_rows
            if row.revenue_on.year == self.business.year
            or (self.business.december_in_register and row.entered_on.year == self.business.year)
        )

    def register_file(self) -> bytes | None:
        """The previous program's JPK_EWP(4) for the year, or nothing where it keeps no register or
        holds no row yet."""
        rows = self.register_rows
        if not rows:
            return None

        taxpayer = self.taxpayer
        seller = Seller(
            nip=taxpayer.nip,
            first_name=taxpayer.first_name,
            last_name=taxpayer.last_name,
            date_of_birth=taxpayer.born,
            kod_urzedu=taxpayer.tax_office,
        )
        entries = tuple(
            ewidencja.Entry(
                position=position,
                entered_on=row.entered_on,
                revenue_date=row.revenue_on,
                document=row.document,
                amount=row.amount,
                rate=row.rate,
                kind=row.kind,
                ksef_number=row.ksef_number,
                counterparty_country=row.country,
                counterparty_tax_id=row.tax_id,
                note=row.note,
            )
            for position, row in enumerate(rows, start=1)
        )
        year = ewidencja.Year(
            seller=seller, year=self.business.year, entries=entries, social_paid=ZERO, health_paid=ZERO
        )

        return jpk.render(year, produced_at=now_in_poland())

    def register_filename(self) -> str:
        return f"JPK_EWP_{self.business.year}_{self.taxpayer.nip}.xml"

    def dras_file(self) -> bytes | None:
        """The DRAs filed so far as ePłatnik exports them, or nothing where none is."""
        if not self.dras:
            return None

        return eplatnik.exported(_payer(self.taxpayer), *self.dras)

    def dras_filename(self) -> str:
        return f"KEDU_{self.taxpayer.nip}_{self.today:%Y%m%d}.xml"

    def payments_file(self) -> bytes | None:
        """The tax account as e-Urząd Skarbowy exports it, or nothing where it holds no row yet."""
        if not self.taxes:
            return None

        taxpayer = self.taxpayer

        return ppe.export(
            list(self.taxes), name=taxpayer.name, pesel=taxpayer.pesel, nip=taxpayer.nip, generated_at=now_in_poland()
        )

    def payments_filename(self) -> str:
        return f"Szczegoly_transakcji_PPE_{self.today:%d-%m-%Y}.xlsx"


# Working the history out.


def work_out(
    business: Business, rates: Mapping[tuple[str, datetime.date], decimal.Decimal], ksef_numbers: Mapping[str, str]
) -> History:
    """The history of `business`, its foreign amounts converted at `rates` (by currency and the day
    a rate is asked for, as `rates_needed` names them), its invoices in KSeF under `ksef_numbers`.

    Raises UnavailableError where a year's wages or bases are not entered.
    """
    rows = _register(business, rates, ksef_numbers)
    dras, zus = _contributions(business, rows, _Tables())
    booked, tax = _ryczalt(business, rows, zus)

    return History(
        business=business,
        rows=rows,
        dras=dras,
        transfers=tuple(sorted((*zus, *tax), key=lambda each: each.day)),
        booked=booked,
        ksef_numbers=ksef_numbers,
    )


def rates_needed(business: Business) -> set[tuple[str, datetime.date]]:
    """The NBP rates the history converts at, by currency and the day before which the rate is
    taken: each foreign invoice's revenue day, and the day each was paid."""
    needed = set()
    for sale in business.sales:
        if sale.currency == "PLN":
            continue
        needed.add((sale.currency, _original(business, sale).revenue_on))
        if sale.paid_on is not None and not sale.corrects:
            needed.add((sale.currency, sale.paid_on))

    return needed


def _register(
    business: Business, rates: Mapping[tuple[str, datetime.date], decimal.Decimal], ksef_numbers: Mapping[str, str]
) -> tuple[Row, ...]:
    """Every row of the persona's register, in the order entered: each invoice and correction at
    the rate of the invoice's revenue day, and each foreign invoice's FX difference once paid: what
    arrived, the invoice as corrected at the rate of the day before, less what was entered for it."""

    def pln(sale: Sale) -> decimal.Decimal:
        rate = ZLOTY if sale.currency == "PLN" else rates[sale.currency, _original(business, sale).revenue_on]
        return _grosz(sale.amount * rate)

    rows = []
    for sale in business.sales:
        original = _original(business, sale)
        note = f"Korekta faktury {original.number}" if sale.corrects else sale.service
        rows.append(
            Row(
                entered_on=sale.issued,
                revenue_on=original.revenue_on,
                document=sale.number,
                amount=pln(sale),
                rate=sale.rate,
                kind=ewidencja.EntryKind.CORRECTION if sale.corrects else ewidencja.EntryKind.EARLIER,
                note=note,
                ksef_number=ksef_numbers.get(sale.number, ""),
                country=sale.client.country,
                tax_id=sale.client.tax_id,
            )
        )

        if sale.currency == "PLN" or sale.paid_on is None or sale.corrects:
            continue

        corrections = [each for each in business.sales if each.corrects == sale.number]
        owed = sale.amount + sum((each.amount for each in corrections), ZERO)
        entered = pln(sale) + sum((pln(each) for each in corrections), ZERO)
        difference = _grosz(owed * rates[sale.currency, sale.paid_on]) - entered
        if difference:
            rows.append(
                Row(
                    entered_on=sale.paid_on,
                    revenue_on=sale.paid_on,
                    document=sale.number,
                    amount=difference,
                    rate=sale.rate,
                    kind=ewidencja.EntryKind.DIFFERENCE,
                    note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
                )
            )

    return tuple(sorted(rows, key=lambda row: (row.entered_on, row.document)))


def _original(business: Business, sale: Sale) -> Sale:
    """The invoice a correction corrects, or the invoice itself."""
    if not sale.corrects:
        return sale

    return next(each for each in business.sales if each.number == sale.corrects)


@dataclasses.dataclass(frozen=True)
class _Social:
    """A month's social contributions: the insurance title, the base, and each contribution."""

    code: str
    base: decimal.Decimal
    pension: decimal.Decimal = ZERO
    disability: decimal.Decimal = ZERO
    sickness: decimal.Decimal = ZERO
    accident: decimal.Decimal = ZERO
    funds: decimal.Decimal = ZERO

    @property
    def insurances(self) -> decimal.Decimal:
        return self.pension + self.disability + self.sickness + self.accident


class _Tables:
    """The contribution tables' rows a history reads: the wages and the health bases of each year,
    each read once."""

    def __init__(self) -> None:
        self._wages: dict[int, SocialContributionYear] = {}
        self._bases: dict[int, HealthContributionYear] = {}

    def wages(self, year: int) -> SocialContributionYear:
        if year not in self._wages:
            wages = SocialContributionYear.objects.filter(year=year).first()
            if wages is None:
                message = f"The social contribution wages for {year} are not entered."
                raise UnavailableError(message)
            self._wages[year] = wages

        return self._wages[year]

    def _health_bases(self, year: int) -> HealthContributionYear:
        if year not in self._bases:
            bases = HealthContributionYear.objects.filter(year=year).first()
            if bases is None:
                message = f"The health contribution bases for {year} are not entered."
                raise UnavailableError(message)
            self._bases[year] = bases

        return self._bases[year]

    def health_base(self, year: int, band: int) -> decimal.Decimal:
        bases = self._health_bases(year)
        return (bases.lower_base, bases.middle_base, bases.upper_base)[band]

    def year_health_base(self, year: int, band: int, months: int) -> decimal.Decimal:
        """A year's base at a band (art. 81 ust. 2e): the months times the band's share of the
        wage, which the middle base is all of, rounded once. ZUS's guide to the DRA (May 2026,
        p. 34) gives 2025's lowest as 61 554,10, where twelve monthly bases, rounded each, would
        come to 61 554,12."""
        wage = self._health_bases(year).middle_base
        return _grosz(wage * HEALTH_SHARES[band] / 100 * months)

    def health(self, year: int, band: int) -> decimal.Decimal:
        return _percent(self.health_base(year, band), HEALTH_RATE)


def _social(tables: _Tables, taxpayer: Taxpayer, month: datetime.date) -> _Social:
    """What a month's social contributions come to: nothing on ulga na start; otherwise each
    percentage of the base, which is cut in proportion to the days insured in a month the business
    started in, or was suspended, part way (art. 18 ust. 9 of the social insurance act). FP and FS only where the
    whole month's base is at least the minimum wage."""
    started = taxpayer.started
    elapsed = (month.year - started.year) * 12 + month.month - started.month
    ulga = (ULGA_MONTHS + (started.day != 1)) if taxpayer.ulga else 0
    if elapsed < ulga:
        return _Social(ULGA_CODE, ZERO)

    wages = tables.wages(month.year)
    minimum = (
        wages.minimum_wage_from_july
        if wages.minimum_wage_from_july is not None and month.month >= JULY
        else wages.minimum_wage
    )
    reliefs = ulga + PREFERENTIAL_MONTHS + (not taxpayer.ulga and started.day != 1)
    preferential = taxpayer.preferential and elapsed < reliefs
    base = _grosz((minimum * PREFERENTIAL_SHARE) if preferential else (wages.forecast_average_wage * FULL_SHARE))
    funded = base >= minimum
    days = calendar.monthrange(month.year, month.month)[1]
    if taxpayer.active_days(month) < days:
        base = _grosz(base * taxpayer.active_days(month) / days)

    return _Social(
        code=PREFERENTIAL_CODE if preferential else FULL_CODE,
        base=base,
        pension=_percent(base, PENSION_RATE),
        disability=_percent(base, DISABILITY_RATE),
        sickness=_percent(base, SICKNESS_RATE) if taxpayer.chorobowe else ZERO,
        accident=_percent(base, taxpayer.accident_rate),
        funds=_percent(base, FUNDS_RATE) if funded else ZERO,
    )


def _band(revenue: decimal.Decimal, reached: int) -> int:
    """The band a running przychód less social contributions puts the health contribution in, once
    above a threshold; never back down within the year."""
    return max(reached, sum(revenue > threshold for threshold in THRESHOLDS))


def _declared(  # noqa: PLR0913
    tables: _Tables,
    taxpayer: Taxpayer,
    month: datetime.date,
    social: _Social,
    band: int,
    *,
    revenue: decimal.Decimal,
    number: str,
    filed_on: datetime.date,
    settles: str = "",
    settled: decimal.Decimal = ZERO,
) -> eplatnik.Declared:
    """A month's DRA at the health band given, with the year before's settlement where it carries one."""
    health = tables.health(month.year, band)
    ulga = social.code == ULGA_CODE

    return eplatnik.Declared(
        month=month,
        number=number,
        filed_on=filed_on,
        code=social.code,
        accident_rate=None if ulga else taxpayer.accident_rate,
        base=social.base,
        sickness_base=social.base if social.sickness else ZERO,
        pension=social.pension,
        disability=social.disability,
        sickness=social.sickness,
        accident=social.accident,
        funds=social.funds,
        health=health,
        health_base=tables.health_base(month.year, band),
        revenue=max(revenue, ZERO),
        total=social.insurances + social.funds + health + settled,
        settles=settles,
    )


def _contributions(
    business: Business, rows: tuple[Row, ...], tables: _Tables
) -> tuple[tuple[eplatnik.Declared, ...], list[Transfer]]:
    """The DRAs filed and the składki paid: the year before's December and settlement where the
    business ran in it, then each month kept elsewhere.

    A month's health band is read off its przychód so far less the social contributions paid so far,
    the month's own included; a month's składki are paid the month after, and those of the last
    month the day the persona pays it. ZUS divides each transfer in proportion to what the month's
    latest DRA declares.

    A month suspended whole has no DRA and no składki, and the przychód of a suspended day counts
    towards no band. No history is made here of one suspended the year before or in April.
    """
    taxpayer = business.taxpayer
    year = business.year
    dras: list[eplatnik.Declared] = []
    paid: list[Transfer] = []

    settles, settlement = "", ZERO
    if taxpayer.started.year < year:
        settles, settlement = _year_before(business, tables, dras, paid)

    revenue = ZERO
    band = LOWER
    for month in business.months:
        social = _social(tables, taxpayer, month)
        last = month == business.months[-1]
        paid_on = (
            business.last_zus_paid_on if last and business.last_zus_paid_on else _on(_next(month), business.zus_on)
        )

        revenue += sum(
            (
                row.amount
                for row in rows
                if _first(row.revenue_on) == month and not taxpayer.is_suspended(row.revenue_on)
            ),
            ZERO,
        )
        revenue -= sum((each.insurances for each in paid if _first(each.day) == month), ZERO)
        if not taxpayer.active_days(month):
            continue

        # Paid in the month it is for: its whole DRA, so its insurances are what it declares.
        revenue -= social.insurances if _first(paid_on) == month else ZERO
        before, band = band, _band(revenue, band)

        april = month.month == APRIL and bool(settles)
        filed_on = _on(_next(month), business.files_on)

        declared = functools.partial(
            _declared,
            tables,
            taxpayer,
            month,
            social,
            revenue=revenue,
            settles=settles if april else "",
            settled=settlement if april else ZERO,
        )
        if business.corrected_dra and before < band and not any(each.number == "02" for each in dras):
            # Filed at the band before, and corrected three days later.
            dras.append(declared(before, number="01", filed_on=filed_on))
            dras.append(declared(band, number="02", filed_on=filed_on + datetime.timedelta(days=3)))
        else:
            dras.append(declared(band, number="01", filed_on=filed_on))

        latest = dras[-1]
        own = latest.total - (settlement if april else ZERO)
        paid.extend(_zus_transfers(business, month, latest, own, paid_on))

    return tuple(dras), paid


def _year_before(
    business: Business, tables: _Tables, dras: list[eplatnik.Declared], paid: list[Transfer]
) -> tuple[str, decimal.Decimal]:
    """The year before's December DRA and its składki paid in January, and its settlement (art. 81
    ust. 2j of the health act, as ZUS's guide to the rozliczenie roczne works it for ryczałt): the
    year's base, the months insured times the share of the wage of the band the year ended in, and
    9 percent of it once, against the contributions declared at each month's own band. Gives blok XII for April's
    DRA and what it adds to it to pay (nothing on a refund)."""
    taxpayer = business.taxpayer
    year = business.year - 1
    december = datetime.date(year, 12, 1)
    social = _social(tables, taxpayer, december)
    band = business.year_before_bands[-1]
    declared = _declared(
        tables,
        taxpayer,
        december,
        social,
        band,
        revenue=business.year_before_revenue,
        number="01",
        filed_on=_on(datetime.date(year + 1, 1, 1), business.files_on),
    )
    dras.append(declared)
    paid_on = business.december_paid_on or _on(datetime.date(year + 1, 1, 1), business.zus_on)
    paid.extend(_zus_transfers(business, december, declared, declared.total, paid_on))

    insured = _months_between(max(_first(taxpayer.started), datetime.date(year, 1, 1)), datetime.date(year + 1, 1, 1))
    ended = business.year_before_band
    base = tables.year_health_base(year, ended, len(insured))
    owed = _percent(base, HEALTH_RATE)
    declared_in_year = sum(
        (tables.health(year, business.year_before_bands[month.month - 1]) for month in insured), ZERO
    )
    balance = owed - declared_in_year
    settlement = functools.partial(
        eplatnik.settlement,
        year=year,
        revenue=f"{business.year_before_revenue:.2f}",
        base=f"{base:.2f}",
        contribution=f"{owed:.2f}",
        declared=f"{declared_in_year:.2f}",
    )
    if balance > 0:
        settled_on = business.settlement_paid_on or _on(datetime.date(year + 1, 5, 1), DUE_DAY - 2)
        paid.append(
            Transfer(
                day=settled_on,
                payee=ZUS,
                title=f"Rozliczenie roczne składki zdrowotnej {year}",
                amount=balance,
                covers=datetime.date(year + 1, 4, 1),
                health=balance,
                settles=year,
            )
        )
        return settlement(f"{balance:.2f}"), balance

    refund = f"{-balance:.2f}" if balance else ""
    return settlement(refund=refund), ZERO


def _zus_transfers(
    business: Business, month: datetime.date, declared: eplatnik.Declared, own: decimal.Decimal, day: datetime.date
) -> list[Transfer]:
    """A month's składki as the persona transferred them: the DRA's own total; or where planted
    SHORT_BY short, or in two transfers a week apart, the social contributions with FP and FS, then
    the health contribution rounded down to whole złoty, so the two come to a little less than the
    DRA."""
    if month == business.zus_short:
        amounts = [(day, own - SHORT_BY)]
    elif month == business.zus_split:
        health = declared.health.quantize(ZLOTY, rounding=decimal.ROUND_DOWN)
        amounts = [(day, declared.insurances + declared.funds), (day + datetime.timedelta(days=7), health)]
    else:
        amounts = [(day, own)]

    whole = declared.insurances + declared.funds + declared.health
    transfers = []
    for paid_on, amount in amounts:
        insurances = _grosz(amount * declared.insurances / whole) if whole else ZERO
        funds = _grosz(amount * declared.funds / whole) if whole else ZERO
        transfers.append(
            Transfer(
                day=paid_on,
                payee=ZUS,
                title=f"Składki ZUS {month:%m/%Y}",
                amount=amount,
                covers=month,
                insurances=insurances,
                funds=funds,
                health=amount - insurances - funds,
            )
        )

    return transfers


def _ryczalt(
    business: Business, rows: tuple[Row, ...], zus: list[Transfer]
) -> tuple[tuple[Booked, ...], list[Transfer]]:
    """Each month's ryczałt, what was transferred for it and what the tax office booked.

    A month's przychód less what art. 11 deducts: the social insurances paid that month and half
    its health contribution, FP and FS never; what the przychód can't take moves to the next month.
    The podstawa and the tax are each rounded to whole złoty. In a month holding two rates the
    deduction is shared between them by their przychód (art. 11 ust. 3), and each taxed at its own.
    """
    carried = ZERO
    booked: list[Booked] = []
    transfers: list[Transfer] = []
    for month in business.months:
        carried += sum((each.insurances + _grosz(each.health / 2) for each in zus if _first(each.day) == month), ZERO)
        by_rate: dict[decimal.Decimal, decimal.Decimal] = {}
        for row in rows:
            if _first(row.revenue_on) == month:
                by_rate[row.rate] = by_rate.get(row.rate, ZERO) + row.amount
        revenue = sum(by_rate.values(), ZERO)
        deducted = min(carried, max(revenue, ZERO))
        carried -= deducted

        tax = ZERO
        for rate, earned in by_rate.items():
            share = _grosz(deducted * earned / revenue) if revenue > 0 else ZERO
            tax += _zloty(max(earned - share, ZERO)) * rate / 100
        tax = _zloty(tax)
        if tax <= 0:
            continue

        paid = _tax_transfers(business, month, tax)
        transfers.extend(paid)
        booked.extend(_booked(business, month, tax, paid))

    return tuple(booked), transfers


def _tax_transfers(business: Business, month: datetime.date, tax: decimal.Decimal) -> list[Transfer]:
    """A month's ryczałt as transferred: on the persona's day, the last month's on its own day, in
    two transfers a week apart where planted, or not at all."""
    if month == business.tax_unpaid:
        return []

    last = month == business.months[-1]
    day = business.last_tax_paid_on if last and business.last_tax_paid_on else _on(_next(month), business.tax_on)
    amounts = (
        [(day, FIRST_PART), (day + datetime.timedelta(days=7), tax - FIRST_PART)]
        if month == business.tax_split and tax > FIRST_PART
        else [(day, tax)]
    )

    return [
        Transfer(day=paid_on, payee=TAX_OFFICE, title=f"PPE {month:%y}M{month:%m}", amount=amount, covers=month)
        for paid_on, amount in amounts
    ]


def _booked(business: Business, month: datetime.date, tax: decimal.Decimal, paid: list[Transfer]) -> list[Booked]:
    """What the tax account shows of a month: its ryczałt due, there from the first payment or the
    due day, and each payment, settled the day it arrived, or BOOKING_DAYS working days later where
    planted. The ryczałt is settled once every payment is and they come to it."""
    due = _on(_next(month), DUE_DAY)
    pending = business.pending_tax and month == business.months[-1]
    payments = [
        Booked(
            ppe.Transaction(ppe.PAYMENT, month, each.amount, ppe.SETTLED, each.day, ppe.PAID_DAY),
            booked_on=each.day,
            settled_on=_working_days_after(each.day, BOOKING_DAYS) if pending else each.day,
        )
        for each in paid
    ]
    settled = (
        max((each.settled_on for each in payments if each.settled_on is not None), default=None)
        if sum((each.amount for each in paid), ZERO) >= tax
        else None
    )
    ryczalt = Booked(
        ppe.Transaction(ppe.RYCZALT, month, -tax, ppe.SETTLED, due, ppe.DUE_DAY),
        booked_on=min([due, *(each.day for each in paid)]),
        settled_on=settled,
    )

    return [ryczalt, *payments]


def _unsettled(booked: Booked) -> str:
    return PENDING if booked.transaction.kind == ppe.PAYMENT else UNSETTLED


def _latest_first(taxes: Iterable[ppe.Transaction]) -> list[ppe.Transaction]:
    """The tax account's rows as the export lists them: the latest month first, each month's ryczałt
    before its payments, the payments by day."""
    return sorted(taxes, key=lambda each: (-each.month.toordinal(), each.kind != ppe.RYCZALT, each.day.toordinal()))


def _payer(taxpayer: Taxpayer) -> eplatnik.Payer:
    return eplatnik.Payer(
        nip=taxpayer.nip,
        regon=taxpayer.regon,
        pesel=taxpayer.pesel,
        short_name=taxpayer.short_name,
        last_name=taxpayer.last_name,
        first_name=taxpayer.first_name,
        born=taxpayer.born,
        zus_id=taxpayer.zus_id,
    )


# Dates and amounts.


def _grosz(amount: decimal.Decimal) -> decimal.Decimal:
    return amount.quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def _zloty(amount: decimal.Decimal) -> decimal.Decimal:
    return amount.quantize(ZLOTY, rounding=decimal.ROUND_HALF_UP)


def _percent(base: decimal.Decimal, rate: decimal.Decimal) -> decimal.Decimal:
    return _grosz(base * rate / 100)


def _first(day: datetime.date) -> datetime.date:
    return day.replace(day=1)


def _next(month: datetime.date, months: int = 1) -> datetime.date:
    """The first of the month `months` after `month`'s."""
    total = month.year * 12 + month.month - 1 + months
    return datetime.date(total // 12, total % 12 + 1, 1)


def _months_between(start: datetime.date, end: datetime.date) -> list[datetime.date]:
    """The firsts of the months from `start`'s to the one before `end`'s."""
    months = []
    month = _first(start)
    while month < _first(end):
        months.append(month)
        month = _next(month)

    return months


def _end(month: datetime.date) -> datetime.date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def _on(month: datetime.date, day: int) -> datetime.date:
    """`day` of `month`, or the next working day where it falls on a weekend or a public holiday."""
    date = month.replace(day=min(day, calendar.monthrange(month.year, month.month)[1]))
    while not _working(date):
        date += datetime.timedelta(days=1)

    return date


def _last_weekday(month: datetime.date) -> datetime.date:
    """The last working day of `month`."""
    date = _end(month)
    while not _working(date):
        date -= datetime.timedelta(days=1)

    return date


def _working_days_after(day: datetime.date, count: int) -> datetime.date:
    """The `count`th working day after `day`."""
    date = day
    while count:
        date += datetime.timedelta(days=1)
        count -= _working(date)

    return date


def _working(date: datetime.date) -> bool:
    return not is_weekend(date) and date not in _holidays(date.year)


@functools.cache
def _holidays(year: int) -> frozenset[datetime.date]:
    """Poland's public holidays in `year` (art. 1 of the ustawa o dniach wolnych od pracy), Wigilia
    among them from 2025: the fixed ones, and Easter Monday and Corpus Christi, which follow Easter
    Sunday (the Gregorian computus, Meeus's algorithm)."""
    golden = year % 19
    century, of_century = divmod(year, 100)
    leap_centuries, century_left = divmod(century, 4)
    correction = (century - (century + 8) // 25 + 1) // 3
    epact = (19 * golden + century - leap_centuries - correction + 15) % 30
    leap_years, year_left = divmod(of_century, 4)
    weekday = (32 + 2 * century_left + 2 * leap_years - epact - year_left) % 7
    shift = (golden + 11 * epact + 22 * weekday) // 451
    month, day = divmod(epact + weekday - 7 * shift + 114, 31)
    easter = datetime.date(year, month, day + 1)

    fixed = [(1, 1), (1, 6), (5, 1), (5, 3), (8, 15), (11, 1), (11, 11), (12, 25), (12, 26)]
    if year >= 2025:
        fixed.append((12, 24))

    return frozenset(
        [
            *(datetime.date(year, month, day) for month, day in fixed),
            easter,
            easter + datetime.timedelta(days=1),
            easter + datetime.timedelta(days=49),
            easter + datetime.timedelta(days=60),
        ]
    )


# The personas.


@dataclasses.dataclass(frozen=True)
class Persona:
    """A seeded account and the business it plays: its address, what the seed says it is for, and the
    definition of its business, built from the day of the seed."""

    key: str
    username: str
    purpose: str
    nip: str
    build: Callable[[datetime.date], Business]

    @property
    def email(self) -> str:
        return f"{self.username}@example.com"


# Days billed in each month of a year, January first.
BILLED_DAYS: Final = (20, 19, 21, 20, 18, 21, 17, 21, 20, 21, 19, 15)


def _monthly(  # noqa: PLR0913
    client: Client,
    months: Iterable[datetime.date],
    *,
    number: Callable[[datetime.date], str],
    amount: Callable[[datetime.date], decimal.Decimal],
    rate: decimal.Decimal,
    service: str,
    paid: Callable[[datetime.date], datetime.date],
) -> list[Sale]:
    """An invoice for each month, issued on its last weekday for the whole month."""
    return [
        Sale(
            number=number(month),
            client=client,
            issued=_last_weekday(month),
            period=(month, _end(month)),
            amount=amount(month),
            rate=rate,
            service=service,
            paid_on=paid(month),
        )
        for month in months
    ]


def _agnieszka(seeded: datetime.date) -> Business:
    """Agnieszka: started 10 March Y-1 on ulga na start, then preferencyjne, chorobowe on. Bills a
    German client monthly in EUR from another tool, which sends to KSeF from April 2026; one invoice
    corrected (KOR), December Y-1's issued on 2 January, and one invoice to a Polish client in PLN.
    Pays everything on the 2nd of the next month. Planted: one month's ryczałt in two transfers."""
    year = seeded.year
    first = _first(seeded)
    january = datetime.date(year, 1, 1)
    client = Client("Lindqvist Datentechnik GmbH", "DE", "284719356", "Torstraße 140, 10119 Berlin", "EUR")
    agency = Client(
        "Bursztynowa Agencja Reklamowa sp. z o.o.", "PL", "5842736514", "ul. Długie Pobrzeże 5, 80-888 Gdańsk", "PLN"
    )
    service = "Software development"
    day_rate = D(210)
    december = datetime.date(year - 1, 12, 1)

    def paid(month: datetime.date) -> datetime.date:
        """The client pays on the 3rd of the next month, the last invoice by the seed's day."""
        return min(_on(_next(month), 3), seeded)

    sales = [
        Sale(
            number=f"FV/{december:%Y/%m}/1",
            client=client,
            issued=_on(january.replace(day=2), 2),
            period=(december, _end(december)),
            amount=BILLED_DAYS[11] * day_rate,
            rate=IT_SERVICES,
            service=service,
            paid_on=_on(january, 9),
        ),
        *_monthly(
            client,
            _months_between(january, first),
            number=lambda month: f"FV/{month:%Y/%m}/1",
            amount=lambda month: BILLED_DAYS[month.month - 1] * day_rate,
            rate=IT_SERVICES,
            service=service,
            paid=paid,
        ),
    ]

    # Three months before the first, a day billed by mistake: corrected on the 1st of the next
    # month, and the invoice paid as corrected on the 10th.
    corrected = _next(first, -3)
    if corrected >= january:
        number = f"FV/{corrected:%Y/%m}/1"
        sales = [
            dataclasses.replace(each, paid_on=_on(_next(corrected), 10)) if each.number == number else each
            for each in sales
        ]
        sales.append(
            Sale(
                number=f"FV/{_next(corrected):%Y/%m}/K1",
                client=client,
                issued=_on(_next(corrected), 1),
                period=(corrected, _end(corrected)),
                amount=-day_rate,
                rate=IT_SERVICES,
                service="Jeden dzień zafakturowany omyłkowo",
                corrects=number,
            )
        )

    # Four months before the first, a one-off job for a Polish agency, paid in 14 days.
    consulting = _next(first, -4)
    if consulting >= january:
        issued = _on(consulting, 14)
        sales.append(
            Sale(
                number=f"FV/{consulting:%Y/%m}/2",
                client=agency,
                issued=issued,
                period=None,
                amount=D(2400),
                rate=IT_SERVICES,
                service="Konsultacje techniczne",
                paid_on=issued + datetime.timedelta(days=14),
            )
        )

    split = _next(first, -5)
    return Business(
        persona="joiner-ksef",
        seeded_on=seeded,
        taxpayer=Taxpayer(
            first_name="Agnieszka",
            last_name="Wiśnianecka",
            business_name="Agnieszka Wiśnianecka Software",
            short_name="WISNIANECKA SOFTWARE",
            nip="9473162596",
            regon="981526403",
            pesel="91041751242",
            born=datetime.date(1991, 4, 17),
            started=datetime.date(year - 1, 3, 10),
            address=Address("ul. Grunwaldzka", "212", "5", "80-266", "Gdańsk"),
            home=_home("pomorskie", "Gdańsk", street="Grunwaldzka", building="212", unit="5", postcode="80-266"),
            tax_office="2206",
            zus_id="208734561",
            iban="PL10109010140000071219824753",
            bic="WBKPPLPP",
            excluded=False,
            ulga=True,
            preferential=True,
            chorobowe=True,
        ),
        first_month=first,
        sales=tuple(sorted(sales, key=lambda sale: (sale.issued, sale.number))),
        keeps_register=True,
        december_in_register=False,
        sends_to_ksef=True,
        files_on=2,
        zus_on=2,
        tax_on=2,
        december_paid_on=datetime.date(year, 1, 12),
        settlement_paid_on=datetime.date(year, 5, 18),
        # Lower from March to June of the year before, middle from July, as its revenue went.
        year_before_bands=(LOWER,) * 6 + (MIDDLE,) * 6,
        year_before_band=MIDDLE,
        year_before_revenue=D("172480.00"),
        tax_split=split if split >= january else None,
    )


def _tomasz(seeded: datetime.date) -> Business:
    """Tomasz: in business since 1 February Y-3 and had one before, so pełne składki, chorobowe on.
    Bills a German client in EUR and a Polish one in PLN monthly from a program that keeps his
    register and sends to KSeF from April 2026; it put December Y-1's invoice, issued on 2 January,
    in this year's register. The year before ended in a refund of the health contribution.

    Planted, each paid or filed by May, so a seed day from June on shows every one: January's
    składki paid 100.00 short, March's in two transfers that come to less than the DRA, the DRA of
    the month his health band rose (April) corrected by a korekta, February's ryczałt never paid,
    and the last month's paid the day before the seed, still Oczekująca."""
    year = seeded.year
    first = _first(seeded)
    january = datetime.date(year, 1, 1)
    client = Client("Brenner Analytik GmbH", "DE", "193847562", "Leopoldstraße 31, 80802 München", "EUR")
    local = Client("Wielkopolskie Systemy sp. z o.o.", "PL", "7783142084", "ul. Półwiejska 32, 61-888 Poznań", "PLN")
    # Enough that the health band rises in April, at any EUR rate NBP has quoted lately.
    day_rate = D(170)
    december = datetime.date(year - 1, 12, 1)
    months = _months_between(january, first)

    sales = [
        Sale(
            number=f"1/12/{year - 1}",
            client=client,
            issued=_on(january.replace(day=2), 2),
            period=(december, _end(december)),
            amount=BILLED_DAYS[11] * day_rate,
            rate=IT_SERVICES,
            service="Data engineering",
            paid_on=_on(january, 14),
        ),
        *_monthly(
            client,
            months,
            number=lambda month: f"1/{month:%m/%Y}",
            amount=lambda month: BILLED_DAYS[month.month - 1] * day_rate,
            rate=IT_SERVICES,
            service="Data engineering",
            # On the 12th of the next month; the last month's on the 5th, by the seed's day.
            paid=lambda month: min(_on(_next(month), 5 if _next(month) == first else 12), seeded),
        ),
        *_monthly(
            local,
            months,
            number=lambda month: f"2/{month:%m/%Y}",
            amount=lambda _: D(4000),
            rate=IT_SERVICES,
            service="Utrzymanie systemu raportowego",
            paid=lambda month: _last_weekday(month) + datetime.timedelta(days=14),
        ),
    ]

    def earlier(month: int) -> datetime.date | None:
        """The month of this year, if it is kept elsewhere."""
        day = datetime.date(year, month, 1)
        return day if day < first else None

    return Business(
        persona="joiner-jpk",
        seeded_on=seeded,
        taxpayer=Taxpayer(
            first_name="Tomasz",
            last_name="Jesionczyk",
            business_name="Jesionczyk Data Consulting",
            short_name="JESIONCZYK DATA CONSULTING",
            nip="8372159646",
            regon="964057189",
            pesel="84090327171",
            born=datetime.date(1984, 9, 3),
            started=datetime.date(year - 3, 2, 1),
            address=Address("ul. Głogowska", "108", "12", "60-243", "Poznań"),
            home=_home("wielkopolskie", "Poznań", street="Głogowska", building="108", unit="12", postcode="60-243"),
            tax_office="3020",
            zus_id="317245098",
            iban="PL46114020040000310256183470",
            bic="BREXPLPW",
            excluded=True,
            ulga=False,
            preferential=False,
            chorobowe=True,
        ),
        first_month=first,
        sales=tuple(sorted(sales, key=lambda sale: (sale.issued, sale.number))),
        keeps_register=True,
        december_in_register=True,
        sends_to_ksef=True,
        files_on=5,
        zus_on=10,
        tax_on=18,
        december_paid_on=datetime.date(year, 1, 9),
        last_tax_paid_on=seeded - datetime.timedelta(days=1),
        # Into the middle band in November of the year before, but a correction of November's
        # invoice took the year back under the threshold.
        year_before_bands=(LOWER,) * 10 + (MIDDLE,) * 2,
        year_before_band=LOWER,
        year_before_revenue=D("59240.00"),
        zus_split=earlier(3),
        zus_short=earlier(1),
        tax_unpaid=earlier(2),
        corrected_dra=True,
        pending_tax=True,
    )


def _kasia(seeded: datetime.date) -> Business:
    """Kasia: started 17 February Y with preferencyjne składki and no ulga, chorobowe off, so
    February is insured in part. Invoices from a Word template, outside KSeF, being VAT-exempt and
    under 10 000 zł a month, the workshop's month included: monthly programming for one client at
    12%, and one workshop for another at 8.5%."""
    year = seeded.year
    first = _first(seeded)
    started = datetime.date(year, 2, 17)
    odra = Client("Odra Software sp. z o.o.", "PL", "8974523165", "ul. Strzegomska 36, 53-611 Wrocław", "PLN")
    foundation = Client("Fundacja Kod Przyszłości", "PL", "8974523171", "ul. Ruska 46, 50-079 Wrocław", "PLN")

    def paid(month: datetime.date) -> datetime.date:
        return _last_weekday(month) + datetime.timedelta(days=10)

    sales = []
    february = _first(started)
    if february < first:
        sales.append(
            Sale(
                number=f"1/{february:%m/%Y}",
                client=odra,
                issued=_last_weekday(february),
                period=(started, _end(february)),
                amount=D(3000),
                rate=IT_SERVICES,
                service="Usługi programistyczne",
                paid_on=paid(february),
            )
        )
    sales.extend(
        _monthly(
            odra,
            _months_between(_next(february), first),
            number=lambda month: f"1/{month:%m/%Y}",
            amount=lambda _: D(6500),
            rate=IT_SERVICES,
            service="Usługi programistyczne",
            paid=paid,
        )
    )
    workshop = _next(first, -3)
    if workshop > february:
        issued = _on(workshop, 16)
        sales.append(
            Sale(
                number=f"2/{workshop:%m/%Y}",
                client=foundation,
                issued=issued,
                period=None,
                amount=D(3200),
                rate=OTHER_SERVICES,
                service="Warsztaty z projektowania aplikacji",
                paid_on=issued + datetime.timedelta(days=7),
            )
        )

    return Business(
        persona="joiner-typed",
        seeded_on=seeded,
        taxpayer=Taxpayer(
            first_name="Katarzyna",
            last_name="Zając",
            business_name="Katarzyna Zając Apps",
            short_name="ZAJAC APPS",
            nip="7294185361",
            regon="962835145",
            pesel="96112583625",
            born=datetime.date(1996, 11, 25),
            started=started,
            address=Address("ul. Legnicka", "57", "3", "54-203", "Wrocław"),
            home=_home("dolnośląskie", "Wrocław", street="Legnicka", building="57", unit="3", postcode="54-203"),
            tax_office="0224",
            zus_id="426190873",
            iban="PL13102055260000281573046912",
            bic="BPKOPLPW",
            excluded=False,
            ulga=False,
            preferential=True,
            chorobowe=False,
        ),
        first_month=first,
        sales=tuple(sorted(sales, key=lambda sale: (sale.issued, sale.number))),
        keeps_register=False,
        december_in_register=False,
        sends_to_ksef=False,
        files_on=8,
        zus_on=15,
        tax_on=20,
        employment_revenue=D("78600.00"),
    )


def _pawel(seeded: datetime.date) -> Business:
    """Paweł: started on the 1st two months before the seed's, on ulga na start, chorobowe off, and
    has invoiced nothing yet: his DRAs state the health contribution alone."""
    first = _first(seeded)

    return Business(
        persona="joiner-none",
        seeded_on=seeded,
        taxpayer=Taxpayer(
            first_name="Paweł",
            last_name="Dębniecki",
            business_name="Paweł Dębniecki Software",
            short_name="DEBNIECKI SOFTWARE",
            nip="6582031756",
            regon="967318058",
            pesel="93020844952",
            born=datetime.date(1993, 2, 8),
            started=_next(first, -2),
            address=Address("ul. Zgierska", "73", "41", "91-463", "Łódź"),
            home=_home("łódzkie", "Łódź", street="Zgierska", building="73", unit="41", postcode="91-463"),
            tax_office="1008",
            zus_id="530781264",
            iban="PL87105010000000912038461523",
            bic="INGBPLPW",
            excluded=False,
            ulga=True,
            preferential=True,
            chorobowe=False,
        ),
        first_month=first,
        sales=(),
        keeps_register=False,
        december_in_register=False,
        sends_to_ksef=False,
        files_on=6,
        zus_on=12,
        tax_on=18,
        employment_revenue=D("112800.00"),
    )


def _ola(seeded: datetime.date) -> Business:
    """Ola: started 3 August Y on ulga na start, chorobowe off, and joins in January Y+1. Bills one
    Polish client monthly outside KSeF. Planted: December's składki paid on 28 December itself."""
    year = seeded.year
    started = datetime.date(year, 8, 3)
    client = Client(
        "Lubelskie Centrum Danych sp. z o.o.", "PL", "7128645317", "ul. Krakowskie Przedmieście 6, 20-002 Lublin", "PLN"
    )
    first = datetime.date(year + 1, 1, 1)
    august = _first(started)

    return Business(
        persona="joiner-january",
        seeded_on=seeded,
        taxpayer=Taxpayer(
            first_name="Aleksandra",
            last_name="Kalinarska",
            business_name="Aleksandra Kalinarska Data",
            short_name="KALINARSKA DATA",
            nip="7765120936",
            regon="948370622",
            pesel="99063010864",
            born=datetime.date(1999, 6, 30),
            started=started,
            address=Address("ul. Narutowicza", "21", "8", "20-016", "Lublin"),
            home=_home(
                "lubelskie", "Lublin", street="Gabriela Narutowicza", building="21", unit="8", postcode="20-016"
            ),
            tax_office="0610",
            zus_id="641907352",
            iban="PL22249000050000400037521864",
            bic="ALBPPLPW",
            excluded=False,
            ulga=True,
            preferential=True,
            chorobowe=False,
        ),
        first_month=first,
        sales=tuple(
            _monthly(
                client,
                _months_between(august, first),
                number=lambda month: f"{month:%m}/{month:%Y}",
                amount=lambda month: D(5100) if month == august else D(6800),
                rate=IT_SERVICES,
                service="Analiza danych",
                paid=lambda month: _last_weekday(month) + datetime.timedelta(days=14),
            )
        ),
        keeps_register=False,
        december_in_register=False,
        sends_to_ksef=False,
        files_on=5,
        zus_on=10,
        tax_on=18,
        last_zus_paid_on=datetime.date(year, 12, 28),
        employment_revenue=D("64200.00"),
    )


def _home(  # noqa: PLR0913
    voivodeship: str, town: str, *, street: str, building: str, unit: str, postcode: str
) -> dict[str, str]:
    """A home address in a city with powiat rights, which is its own powiat and gmina."""
    return {
        "residence_voivodeship": voivodeship,
        "residence_county": town,
        "residence_commune": town,
        "residence_town": town,
        "residence_street": street,
        "residence_building": building,
        "residence_unit": unit,
        "residence_postcode": postcode,
    }


PERSONAS: Final = (
    Persona(
        "joiner-ksef",
        "agnieszka",
        "joins mid-year: earlier invoices in KSeF and typed in, every figure matching",
        "9473162596",
        _agnieszka,
    ),
    Persona(
        "joiner-jpk",
        "tomasz",
        "joins mid-year: register uploaded as JPK_EWP, every difference planted, a payment pending",
        "8372159646",
        _tomasz,
    ),
    Persona(
        "joiner-typed",
        "kasia",
        "joins mid-year: entries typed in at two ryczałt rates, started part way through a month",
        "7294185361",
        _kasia,
    ),
    Persona(
        "joiner-none",
        "pawel",
        "joins mid-year: no earlier revenue, setup steps left for later",
        "6582031756",
        _pawel,
    ),
    Persona(
        "joiner-january",
        "ola",
        "joins in January: December's składki paid in December",
        "7765120936",
        _ola,
    ),
)


def persona(key: str) -> Persona:
    return next(each for each in PERSONAS if each.key == key)


# Seeding and keeping.


def ksef_invoices(business: Business, held: Mapping[str, str]) -> Iterable[tuple[str, bytes]]:
    """The invoices of `business` its tool sent to KSeF by the seed's day and KSeF does not hold
    (`held`, KSeF numbers by invoice number), in the order issued, each as its FA(3). A correction is
    built once the invoice it corrects is held, naming its KSeF number: so the caller adds each
    number to `held` as it sends it."""
    taxpayer = business.taxpayer
    seller = fa3.Business(taxpayer.business_name, "PL", taxpayer.nip, str(taxpayer.address))
    for sale in business.sales:
        if not business.in_ksef(sale) or sale.issued > business.seeded_on or sale.number in held:
            continue

        original = _original(business, sale)
        corrects = (
            fa3.Corrected(
                number=original.number,
                issued=original.issued,
                ksef_number=held.get(original.number, ""),
                price=f"{original.amount}",
                reason=sale.service,
            )
            if sale.corrects
            else None
        )
        yield (
            sale.number,
            fa3.invoice(
                sale.number,
                issued=sale.issued,
                period=sale.period,
                seller=seller,
                buyer=fa3.Business(sale.client.name, sale.client.country, sale.client.tax_id, sale.client.address),
                currency=sale.currency,
                price=f"{original.amount + sale.amount}" if sale.corrects else f"{sale.amount}",
                service=original.service,
                corrects=corrects,
            ),
        )


def send_to_ksef(ksef: Ksef, owner: int, business: Business) -> dict[str, str]:
    """Send the invoices of `business` its tool sent to KSeF into the fake KSeF under the account
    `owner`, as that tool sends them, and give the KSeF numbers of all it holds of them, by invoice
    number. Those it holds already are not sent again, so a seed cut short can be run again.

    Raises RuntimeError where the fake did not accept one (`fa3.issued_elsewhere`).
    """
    nip = business.taxpayer.nip
    held = {
        each.number: each.ksef_number
        for each in ksef.invoices(owner)
        if each.nip == nip and each.code == ACCEPTED and each.ksef_number
    }
    for number, xml in ksef_invoices(business, held):
        held[number] = fa3.issued_elsewhere(ksef, owner, xml, nip=nip)

    return held


SCHEMA: Final = (
    # Per account, which account it is (`account`), the persona it plays, the seed's day, and what
    # the seed kept for its history: NBP's rates, as {"EUR 2026-03-31": "4.2512"}, and the KSeF
    # numbers by invoice number; and whether the seed finished it (`complete`), sending its
    # invoices to the fake KSeF.
    """
    CREATE TABLE IF NOT EXISTS elsewhere (
        owner INTEGER PRIMARY KEY,
        account TEXT NOT NULL,
        persona TEXT NOT NULL,
        seeded_on TEXT NOT NULL,
        rates TEXT NOT NULL,
        ksef_numbers TEXT NOT NULL,
        complete INTEGER NOT NULL
    )
    """,
)


def account(user: User) -> str:
    """Which account a history is kept for: its username and the moment it was made. The fakes'
    database outlives the application's, so an id alone may name an account made since."""
    return f"{user.username} {user.date_joined.isoformat()}"


@dataclasses.dataclass(frozen=True)
class Kept:
    """What the seed kept of an account's history: its business, the rates, the KSeF numbers, and
    whether the seed finished it."""

    business: Business
    rates: Mapping[tuple[str, datetime.date], decimal.Decimal]
    ksef_numbers: Mapping[str, str]
    complete: bool

    def history(self) -> History:
        return work_out(self.business, self.rates, self.ksef_numbers)


class Elsewhere:
    """The histories, kept in the fakes' database at `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def keep(
        self,
        user: User,
        business: Business,
        rates: Mapping[tuple[str, datetime.date], decimal.Decimal],
        ksef_numbers: Mapping[str, str],
        *,
        complete: bool,
    ) -> None:
        """Keep the account `user`'s history, in place of any kept under its id; `complete` once its
        invoices are all in the fake KSeF."""
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO elsewhere (owner, account, persona, seeded_on, rates, ksef_numbers, complete) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (owner) DO UPDATE SET account = excluded.account, persona = excluded.persona, "
                "seeded_on = excluded.seeded_on, rates = excluded.rates, ksef_numbers = excluded.ksef_numbers, "
                "complete = excluded.complete",
                (
                    user.pk,
                    account(user),
                    business.persona,
                    business.seeded_on.isoformat(),
                    json.dumps({f"{currency} {day.isoformat()}": str(rate) for (currency, day), rate in rates.items()}),
                    json.dumps(dict(ksef_numbers)),
                    complete,
                ),
            )

    def kept(self, user: User) -> Kept | None:
        """What is kept of the account `user`'s history, or nothing where it has none. One kept
        under its id for another account is none of its."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM elsewhere WHERE owner = ? AND account = ?", (user.pk, account(user))
            ).fetchone()

        if row is None:
            return None

        rates = {}
        for key, rate in json.loads(row["rates"]).items():
            currency, day = key.split()
            rates[currency, datetime.date.fromisoformat(day)] = D(rate)

        return Kept(
            business=persona(row["persona"]).build(datetime.date.fromisoformat(row["seeded_on"])),
            rates=rates,
            ksef_numbers=json.loads(row["ksef_numbers"]),
            complete=bool(row["complete"]),
        )

    def history(self, user: User) -> History | None:
        """The account `user`'s history, or nothing where it has none or the seed has not finished
        it: until its invoices are in the fake KSeF, the card would say they are."""
        found = self.kept(user)

        return found.history() if found is not None and found.complete else None

    def registered(self, nip: str) -> dict | None:
        """CEIDG's entry for a persona's NIP, without its status, once the persona is seeded; nothing
        for any other NIP."""
        found = next((each for each in PERSONAS if each.nip == nip), None)
        if found is None:
            return None

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT seeded_on FROM elsewhere WHERE persona = ? ORDER BY owner LIMIT 1", (found.key,)
            ).fetchone()

        if row is None:
            return None

        taxpayer = found.build(datetime.date.fromisoformat(row["seeded_on"])).taxpayer
        address = taxpayer.address

        return {
            "nazwa": taxpayer.business_name,
            "wlasciciel": {
                "imie": taxpayer.first_name,
                "nazwisko": taxpayer.last_name,
                "nip": taxpayer.nip,
                "regon": taxpayer.regon,
            },
            "adresDzialalnosci": {
                "ulica": address.street,
                "budynek": address.building,
                "lokal": address.unit,
                "kod": address.postcode,
                "miasto": address.town,
                "kraj": "PL",
            },
            "adresKorespondencyjny": {},
            "dataRozpoczecia": taxpayer.started.isoformat(),
        }

    @contextlib.contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with store.transaction(self.path, SCHEMA) as connection:
            yield connection


def delete_account(connection: sqlite3.Connection, owner: int) -> None:
    """Delete the account `owner`'s history, in the transaction `connection` holds, which
    `wad.accounts` shares with the other fakes'."""
    connection.execute("DELETE FROM elsewhere WHERE owner = ?", (owner,))


def kept() -> Elsewhere:
    """The histories of this instance's fakes."""
    return Elsewhere(settings.FAKES_DB_PATH)
