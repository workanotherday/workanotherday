"""What a ryczałt taxpayer owes month by month, and the day each of it falls due.

Two payments repeat every month and land on the same date: the ryczałt on the month's
revenue, by the 20th of the month after it under art. 21 ust. 1 of the ryczałt act, and the
ZUS contributions together with the DRA that declares them, by the 20th under art. 47 ust. 1
pkt 4 of the ZUS act. Three more fall once a year, in the spring after it.

The figure here worth more than the rest is the health contribution. Its base follows revenue
accumulated from the start of the year, so revenue this application already holds decides
which of three bands applies. And because the annual settlement recomputes every month of the
year at the band the year's total lands in, a threshold crossed mid-year produces a lump sum
the following May covering the months already paid at the lower one. That sum is knowable from
the day of the crossing rather than from the settlement.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import itertools
from typing import TYPE_CHECKING

from django.db.models import Min

from wad import contributions, ewidencja, vatue
from wad.calendar_utils import POLAND_TZ, is_weekend, today_in_poland
from wad.ewidencja import GROSZ, PERCENT
from wad.feedback import listed
from wad.models import (
    ContributionDeclaration,
    ContributionPayment,
    HealthContributionYear,
    Seller,
    TaxPayment,
    TaxReturn,
)

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping, Sequence

ZERO = decimal.Decimal(0)

# The 20th, which both payments fall due on: art. 21 ust. 1 of the ryczałt act for the tax,
# including December, which since the provision was amended no longer follows the annual
# return; and art. 47 ust. 1 pkt 4 of the ZUS act for the contributions.
PAYMENT_DAY = 20

# Art. 79 ust. 1: the health contribution is 9% of its base.
HEALTH_RATE = decimal.Decimal(9)

# Art. 81 ust. 2e and 2f: the two revenue figures that move the base from 60% of the average wage to
# 100% and then to 180%. In the act rather than announced annually, unlike the bases.
FIRST_THRESHOLD = decimal.Decimal(60_000)
SECOND_THRESHOLD = decimal.Decimal(300_000)

# Art. 21 ust. 2 of the ryczałt act: PIT-28 for a year is filed from 15 February to 30 April
# of the year after it, and JPK_EWP goes with it.
RETURN_OPENS = (2, 15)
RETURN_DUE = (4, 30)

# Art. 81 ust. 2y: the last day ZUS takes a changed health contribution for a month of the year before,
# moved off a day off work as ZUS did in 2024, to 1 July.
CORRECTION_DUE = (6, 30)

# The last year whose overpaid health contribution has to be claimed. Dz.U. 2026 poz. 1713 art. 1
# pkt 25, in force from September 2027, has ZUS refund it unasked where the DRA was on time, ZUS has
# an active bank account to send it to, the seller has no arrears with ZUS, and it is over ten times
# the 16 zł a reminder costs (art. 81 ust. 2m-2qa; Dz.U. 2021 poz. 67).
LAST_CLAIMED_YEAR = 2026

# ZUS's help on taking the insured off, which a ZUS ZWUA does: family members taken off with them are
# registered again (https://www.zus.pl/portal/pomoc/wyrejestrowanie2.html).
FAMILY_AGAIN = "If the ZUS ZWUA deregistered insured family members, register them again on ZUS ZCNA."

# The annual health settlement rides in the DRA for April, so it falls due on 20 May.
SETTLEMENT_DUE = (5, PAYMENT_DAY)

# The first tax year everyone on ryczałt files a JPK_EWP for, and the one only an active VAT payer
# did (`owes_jpk_ewp`), from art. 66 ust. 1 of the act of 29 October 2021 changing the PIT act, as
# amended by Dz. U. 2023 poz. 1059.
JPK_EWP_FROM = 2027
JPK_EWP_FROM_FOR_VAT = 2026

DECEMBER = 12
DAY = datetime.timedelta(days=1)

# The month whose DRA carries the annual health settlement, which ePłatnik's wizard asks for on
# a step of its own.
APRIL = 4

# Art. 36 ust. 4 ustawy o sus: a change of insurance title is registered within 7 days of it.
REGISTRATION_TERM = datetime.timedelta(days=7)

# The first month every insured month owes a DRA. Before it, art. 47 ust. 2a let a payer insuring
# only themselves skip the DRA for a month declaring what the one before it had.
DRA_REQUIRED_FROM = datetime.date(2022, 1, 1)

# The first year whose health contributions were settled annually, in April 2023's DRA.
FIRST_SETTLED_YEAR = 2022

# Why a month states no figure, in the words the page and the dialog print. Each names what
# is missing, because each is something its owner can go and put right.
NO_START_DATE = "Enter the business start date on the seller's page."
# Reliefs the setup wizard left for later (`Seller.reliefs_chosen`), which every month's składki
# społeczne follow from.
NO_RELIEFS = "Choose your ZUS reliefs on the seller's page."
# Missing wages and missing health bases alike: both are entered on the year's contribution
# bases page.
NO_BASES = "No contribution bases for {year} yet."
# A month before the first month in Work Another Day, whose DRA was filed elsewhere: the health
# contribution is the one that DRA declared, which only its owner can enter.
UNDECLARED = "Enter the składka zdrowotna from the month's DRA."
UNDECLARED_MONTHS = "Enter the składka zdrowotna from the {dras} for {months}."


def working_day(day: datetime.date, holidays: Container[datetime.date]) -> datetime.date:
    """The day a term whose last day is `day` actually ends.

    Art. 12 § 5 Ordynacji podatkowej: where the last day of a term falls on a Saturday or a
    day off work, the term ends on the next day that is neither. Saturday is named separately
    in the provision because it is not itself a public holiday.
    """
    while is_weekend(day) or day in holidays:
        day += datetime.timedelta(days=1)

    return day


def health_contribution(base: decimal.Decimal) -> decimal.Decimal:
    """The health contribution on a base, a month's or a year's: 9% of it, to the grosz."""
    return (base * HEALTH_RATE / PERCENT).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


@dataclasses.dataclass(frozen=True)
class Bracket:
    """One of the three bands the health contribution is charged in."""

    # What percent of the average wage the base is: 60, 100 or 180.
    share: int
    # The revenue above which this band applies. Nothing for the first, which applies from
    # the first złoty.
    threshold: decimal.Decimal | None
    # The announced average wage the base is `share` percent of.
    wage: decimal.Decimal

    @property
    def base(self) -> decimal.Decimal:
        """The monthly base, as `HealthContributionYear` stores it."""
        return HealthContributionYear.base(self.wage, self.share)

    @property
    def amount(self) -> decimal.Decimal:
        """The monthly contribution: 9% of the base, to the grosz."""
        return health_contribution(self.base)

    def year_base(self, months: int) -> decimal.Decimal:
        """The base of a year insured for `months` months that ended in this band.

        Art. 81 ust. 2e sets it at the months times the amount equal to `share` percent of the
        wage, and nothing rounds that amount first: ZUS's guide to the DRA (May 2026, p. 34) gives
        2025's lowest as 61 554,10, 12 x 60% of 8549,18, where 12 x 5129,51, the monthly base,
        would be 61 554,12. Rounded to the grosz once, as blok XII states it.
        """
        return (self.wage * self.share * months / PERCENT).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


class DeadlineKind(enum.StrEnum):
    """Which of the year's or the month's obligations a date belongs to.

    Each is discharged differently and recorded in a different place, so a page showing what
    became of one has to know which it is holding. The VAT-UE, the JPK_V7M and the VAT to pay are a
    month's (`Month.deadlines`).
    The PIT-28 is filed, and what the filed return leaves to pay is paid (`RETURN_PAYMENT`).
    """

    RETURN = "return"
    RETURN_PAYMENT = "return_payment"
    FILING = "filing"
    SETTLEMENT = "settlement"
    VAT_UE = "vat_ue"
    JPK_V7M = "jpk_v7m"
    VAT = "vat"


@dataclasses.dataclass(frozen=True)
class Deadline:
    """One dated obligation, on the day it actually falls due.

    `amount` is stated where this application can work out what the payment is: the balance a
    return settles, and the annual health settlement. Nothing where the figure the second is taken
    from is missing, in a year whose published bases nobody entered.

    Positive is money going out and negative is money that stays: an overpaid year the return
    claims back, a settlement that comes out a refund, and the wakacje application, which is
    not a payment at all but a month's contributions not made.

    `settled_as` and `settled_on` say what became of it: the word the obligation itself uses -
    a return and a file are filed, the settlement is paid - and the day it happened. Both are
    empty while it stands open, and on the wakacje application, which is nothing this records.

    `opens_on` is the first day it can be done, on a re-registration: the day the change of
    regime takes effect, which its term runs from. `leaves` is the regime it ends and `joins` the
    one it starts, `leaves_code` and `joins_code` the kod tytułu ubezpieczenia of each.
    """

    on: datetime.date
    what: str
    note: str
    amount: decimal.Decimal | None = None
    kind: DeadlineKind | None = None
    settled_as: str = ""
    settled_on: datetime.date | None = None
    opens_on: datetime.date | None = None
    leaves: contributions.Regime | None = None
    joins: contributions.Regime | None = None
    leaves_code: str = ""
    joins_code: str = ""
    # A month's VAT-UE or JPK_V7M filed, the month having changed since: the id of the filed document
    # its correction corrects, which is due at once (art. 101 of the VAT act sets no date for a
    # VAT-UEK, art. 109 ust. 3e 14 days for a JPK_V7M's records), whatever `on` says. The same of a
    # filed PIT-28 the year no longer comes to, whose `amount` is then how much higher its correction's
    # balance is, or, negative, lower (`_return_correction`). Empty where none is owed.
    corrects: str = ""
    # Whether neither a filed PIT-28 nor its correction leaves anything to pay, so that `amount`
    # changes what comes back (`change`).
    refunds: bool = False
    # Whether `settled_on` stands for the month it was paid in alone, its day not known: the
    # settlement paid as Joining mid-year brings it over (`ContributionPayment.month_only`).
    month_only: bool = False
    # Whether recording it as paid takes the amount paid: the PIT-28 payment of a return recorded
    # by hand, which states no figure, or of one corrected since (`_return_payment`).
    asks_amount: bool = False
    # What is recorded as paid towards `amount`, of a month's VAT: less than it where the month is
    # paid in part, as a correction leaves it.
    paid: decimal.Decimal = ZERO

    @property
    def is_settled(self) -> bool:
        """Whether this no longer stands open."""
        return self.settled_on is not None

    @property
    def correction(self) -> bool:
        """Whether this is a correction owed at once."""
        return bool(self.corrects)

    @property
    def change(self) -> str:
        """What a PIT-28 correction does to the balance, said after how much (`amount`)."""
        if not self.amount:
            return ""

        if self.refunds:
            return "less to get back" if self.amount > 0 else "more to get back"

        return "more to pay" if self.amount > 0 else "less to pay"

    @property
    def left(self) -> decimal.Decimal | None:
        """What is left to pay of `amount`, or None while that is not known."""
        return None if self.amount is None else max(self.amount - self.paid, ZERO)


class Kind(enum.StrEnum):
    """Which obligation a transfer settles, which is also which payee it goes to."""

    RYCZALT = "ryczalt"
    SKLADKI = "skladki"

    @property
    def label(self) -> str:
        """What the page calls this, which is what the taxpayer's own bank statement will."""
        return "ryczałt" if self is Kind.RYCZALT else "składki"


@dataclasses.dataclass(frozen=True)
class Obligation:
    """One transfer a month owes: what it comes to, and whether it has been recorded as made.

    Two of them, falling due on the same day and going to two payees. They are a sequence
    rather than two pairs of fields because everything downstream treats them alike: one column
    lists them, one page states each one's transfer in full and records each one as paid.
    """

    kind: Kind
    # Nothing where the składki cannot be worked out - a missing wage, start date or choice of
    # reliefs - and `reason` says which.
    amount: decimal.Decimal | None
    reason: str

    paid: decimal.Decimal
    paid_on: datetime.date | None

    # Whether it is owed here: not for a month handled elsewhere (`Month.handled_elsewhere`), which
    # was paid elsewhere. Its payment can still be recorded, being deducted from the month it was
    # made in: June's składki, paid in July, come off July's revenue.
    owed: bool = True

    # Whether `paid_on` stands for the month it was paid in alone, its day not known: the first of
    # that month (`ContributionPayment.month_only`).
    month_only: bool = False

    # Whether the year's PIT-28 is filed, which settles what is left to pay of this ryczałt: the
    # return's balance is the year's tax less what was paid. Not before the ryczałt's own date has
    # passed (`Month.returned`).
    returned: bool = False

    # Whether this ryczałt is not what that return states for the month, which its correction puts
    # right (`Deadline.corrects`). Never for a return recorded by hand, which states nothing.
    restated: bool = False

    # What ZUS counts towards it from months overpaid for zasiłek chorobowy, which is not transferred
    # (`contributions.credited`). `amount` and `paid` count it.
    credited: decimal.Decimal = ZERO

    @property
    def is_settled(self) -> bool:
        """Whether a payment has been recorded against this."""
        return self.paid_on is not None

    @property
    def is_payable(self) -> bool:
        """Whether it is owed here with a transfer left to make: a figure with nothing recorded
        against it yet, or the rest of one that has risen past what was recorded (`shortfall`),
        unless the year's filed PIT-28 settles it (`returned`), whose own payment covers it.

        A month owing nothing is not payable: there is no transfer to make, so there is
        nothing for a press to record. The składki waiting only on the reliefs being chosen are
        payable all the same, with no figure: the month owes them whatever the reliefs are, the
        składka zdrowotna at least, so the month stays due until the reliefs give them one.
        """
        if not self.owed or self.returned:
            return False

        if self.is_settled:
            return bool(self.shortfall)

        return bool(self.amount) or self.reason == NO_RELIEFS

    @property
    def settled_in_return(self) -> bool:
        """Whether it was never recorded as paid and the year's filed PIT-28 settles it instead."""
        return self.returned and self.owed and not self.is_settled and bool(self.amount)

    @property
    def awaits_correction(self) -> bool:
        """Whether it is owed here and not what the year's filed PIT-28 states, paid or not, so that it
        goes into a correction rather than being settled by that return."""
        return self.restated and self.owed

    @property
    def to_transfer(self) -> decimal.Decimal | None:
        """What the transfer still to make comes to: the figure less what is counted towards it, or,
        once one is recorded, the rest. Nothing where there is no figure."""
        if self.amount is None:
            return None

        return self.rest if self.is_settled else self.amount - self.credited

    @property
    def transferred(self) -> decimal.Decimal:
        """What the transfers recorded came to."""
        return self.paid - self.credited if self.is_settled else self.paid

    @property
    def shortfall(self) -> decimal.Decimal:
        """How much more the figure now comes to than was recorded as paid. Zero where it comes to
        no more, or where there is no figure."""
        return max(self.amount - self.paid, ZERO) if self.amount is not None else ZERO

    @property
    def rest(self) -> decimal.Decimal:
        """What is left to pay of a transfer recorded as paid whose figure has since risen, where
        it is owed here and the year's filed PIT-28 did not settle it. Zero otherwise."""
        return self.shortfall if self.is_settled and self.is_payable else ZERO

    @property
    def overpayment(self) -> decimal.Decimal:
        """How much less the figure now comes to than was recorded as paid. Zero where it comes to
        no less, or where there is no figure."""
        return max(self.paid - self.amount, ZERO) if self.amount is not None else ZERO


@dataclasses.dataclass(frozen=True)
class Month:
    """One month's revenue, what it owes on it, and the day both payments fall due."""

    year: int
    month: int

    revenue: decimal.Decimal
    # The register's entries `revenue` adds up.
    revenue_entries: tuple[ewidencja.Entry, ...]
    # Price cuts the month before left, what of them is taken off this month's revenue, and what this
    # month leaves for the ones after it, its own included (`_price_cuts`): each over all the rates.
    cut_in: decimal.Decimal
    cut: decimal.Decimal
    cut_left: decimal.Decimal
    # Contributions taken off this month's revenue, and what is left to be taxed. Never more
    # than the revenue: a month cannot deduct into a loss, ryczałt being a tax on revenue.
    deducted: decimal.Decimal
    # Where `deducted` comes from: what art. 11 deducts of the contributions paid in this
    # month, and what earlier months had paid but could not deduct.
    deductible: decimal.Decimal
    carried_in: decimal.Decimal
    # Whether this is the schedule's first month, which carries in what was paid before any
    # month it lists rather than what the month before it left.
    opens_schedule: bool
    taxable: decimal.Decimal
    # What each of the year's rates taxes of it, highest rate first, and the ryczałt they come to.
    by_rate: tuple[ewidencja.RateShare, ...]
    tax: decimal.Decimal
    # What has been recorded as paid for this month, and the day it was. No base depends on
    # either, a tax payment being no deduction; they are here so a month can be seen to have
    # been settled, and taken off again where it was marked settled by mistake.
    paid: decimal.Decimal
    paid_on: datetime.date | None

    # The same for the contributions, read from the payments naming this month as the one
    # their DRA settles. A payment recorded against no month settles none. The day stands
    # for its month alone where the last payment was recorded by month (`month_only`).
    contributions_paid: decimal.Decimal
    contributions_paid_on: datetime.date | None
    contributions_month_only: bool

    # Revenue from the start of the year through this month, less social contributions paid,
    # which is the figure art. 81 ust. 2f reads the band off.
    cumulative: decimal.Decimal
    bracket: Bracket | None

    # What the month's social contributions come to, or nothing where they cannot be worked
    # out. This is what is owed, and it moves no deduction: what art. 11 takes off is what was
    # paid, which is `deducted` and comes from the payments recorded.
    social: contributions.Social | None
    # Why there is no contribution figure, where there is none. Empty otherwise.
    dra_reason: str
    # The day the month's DRA was recorded as filed. Every month the business is insured in
    # owes one, whether or not this application can state the figures it declares.
    dra_filed_on: datetime.date | None

    due_on: datetime.date

    # What the month files apart from its transfers and its DRA, each on its own date: the VAT-UE,
    # where the month has services to EU businesses or a return kept for it, and an active VAT
    # payer's JPK_V7M and VAT to pay. Not obligations, which are the transfers due on the 20th, nor
    # part of `is_open`, which is the transfers' and the DRA's.
    deadlines: tuple[Deadline, ...] = ()

    # Whether the month comes before the seller's first month in Work Another Day, and was filed
    # and paid elsewhere: it owes nothing here, though its figures still count towards the year's,
    # the health band and the settlement among them, and its payments can still be recorded.
    handled_elsewhere: bool = False

    # The health contribution the month's DRA declared: entered for a month handled elsewhere,
    # whose DRA declared what the other tool worked out, or recorded with the filing of a month
    # kept here. Nothing for a month kept here whose DRA is not recorded as filed.
    health_declared: decimal.Decimal | None = None
    # Whether `health_declared` was worked out here for a month handled elsewhere paid without its
    # DRA's figure (`ContributionDeclaration.worked_out`), rather than taken from the DRA.
    health_estimated: bool = False

    # Whether the month is handled elsewhere and the joining mid-year wizard's Paid to ZUS left it
    # unpaid: the step answered, and no payment recorded for the month. Its DRA isn't taken as
    # filed, so until its figure is entered it takes the health contribution worked out here.
    left_unpaid: bool = False

    # Whether the year's PIT-28 is filed, which settled the year's ryczałt, and the month's own date
    # has passed: December's is due by 20 January (art. 21 ust. 1 of the ryczałt act) even where the
    # return was sent before then, unless what that return left to pay, December's with it, is paid.
    returned: bool = False
    # Whether that return states another ryczałt for the month (`Obligation.restated`).
    restated: bool = False

    # The last day ZUS takes another health contribution for the month in a corrected DRA
    # (`CORRECTION_DUE`), or None once it has passed.
    correct_by: datetime.date | None = None

    # What ZUS counts towards the month's składki from other months overpaid for zasiłek chorobowy.
    credited: contributions.Parts = contributions.NOTHING

    @property
    def base(self) -> decimal.Decimal:
        """The podstawa this month's ryczałt is worked out from: `taxable` to whole złote.

        Art. 63 § 1 Ordynacji podatkowej rounds the podstawa opodatkowania for every period one
        is computed for, the month included, so this rather than `taxable` is what the month
        declares and what the ryczałt beside it was taken from.
        """
        return sum((share.base for share in self.by_rate), ZERO)

    @property
    def declared_revenue(self) -> decimal.Decimal:
        """What the month's DRA states in XI.13: `cumulative`, never below nothing.

        A year's running revenue less social contributions paid falls below nothing in a month
        that paid contributions before billing anything, December's paid in January say. The
        DRA's amounts are unsigned, and a band read off a negative revenue is the lowest one
        either way, so the form takes nothing where the running figure is below it.
        """
        return max(self.cumulative, ZERO)

    @property
    def health(self) -> decimal.Decimal | None:
        """The health contribution for this month: the one its DRA declared, which is what ZUS
        charged and what the annual settlement takes off (art. 81 ust. 2j), once one is recorded.

        Until then, for a month kept here or one handled elsewhere and left unpaid, the one worked
        out here, or nothing where the year's bases are unknown; for any other month handled
        elsewhere, nothing.
        """
        if self.health_declared is not None:
            return self.health_declared

        if self.handled_elsewhere and not self.left_unpaid:
            return None

        return self.health_worked_out

    @property
    def health_worked_out(self) -> decimal.Decimal | None:
        """The health contribution this application works out for the month, from the band its
        revenue reaches, or nothing where the year's bases are unknown."""
        return self.bracket.amount if self.bracket else None

    @property
    def health_differs(self) -> bool:
        """Whether a month kept here declared another health contribution on its DRA than the one
        worked out now, as an earlier payment recorded late or a corrected invoice moves the band:
        a corrected DRA may be due, until ZUS stops taking one. A month handled elsewhere declared
        another tool's figure."""
        worked_out = self.health_worked_out

        return (
            self.correct_by is not None
            and not self.handled_elsewhere
            and self.health_declared is not None
            and worked_out is not None
            and self.health_declared != worked_out
        )

    @property
    def undeclared(self) -> bool:
        """Whether the month is handled elsewhere and its DRA's health contribution not entered,
        other than one left unpaid, which takes the one worked out here."""
        return self.handled_elsewhere and self.health_declared is None and not self.left_unpaid

    @property
    def dra_total(self) -> decimal.Decimal | None:
        """The whole of the month's contributions: the social components and the health one.

        One transfer covers all of it, so this is the figure to pay. Nothing where either half
        is unknown: a total with a hole in it is not a smaller total.
        """
        health = self.health
        if self.social is None or health is None:
            return None

        return self.social.total + health

    @property
    def obligations(self) -> tuple[Obligation, ...]:
        """Every transfer this month owes, in the order the dialog states them. Neither is owed
        here for a month handled elsewhere."""
        return (
            Obligation(
                kind=Kind.RYCZALT,
                amount=self.tax,
                reason="",
                paid=self.paid,
                paid_on=self.paid_on,
                owed=not self.handled_elsewhere,
                returned=self.returned,
                restated=self.restated,
            ),
            Obligation(
                kind=Kind.SKLADKI,
                amount=self.dra_total,
                reason=self.dra_reason,
                paid=self.contributions_paid,
                paid_on=self.contributions_paid_on,
                owed=not self.handled_elsewhere,
                month_only=self.contributions_month_only,
                credited=self.credited.total,
            ),
        )

    @property
    def is_settled(self) -> bool:
        """Whether every transfer this month states a figure for has been recorded as paid, in full.

        A month with nothing to pay is not settled: there was nothing to settle, and saying
        otherwise would put a date beside a month nobody transferred anything for. Neither is
        an obligation whose figure could not be worked out counted against it - there is
        nothing here for a press to record, and the column it belongs to states a dash and the
        reason rather than an amount - unless it is still payable without one, as składki
        waiting on the reliefs are: those leave the month unsettled until they have a figure. A
        transfer whose figure rose past what was paid leaves it unsettled until the rest is paid.
        A ryczałt the year's filed PIT-28 settles counts as settled.
        """
        if any(obligation.is_payable for obligation in self.obligations):
            return False

        owed = [obligation for obligation in self.obligations if obligation.amount]

        return bool(owed) and all(obligation.is_settled or obligation.settled_in_return for obligation in owed)

    @property
    def is_payable(self) -> bool:
        """Whether this month still has a transfer to make that this application can state, or
        składki that wait only on the reliefs for their figure (`Obligation.is_payable`)."""
        return any(obligation.is_payable for obligation in self.obligations)

    @property
    def awaits_correction(self) -> bool:
        """Whether the month's ryczałt goes into a correction of the PIT-28 (`Obligation.awaits_correction`)."""
        return any(obligation.awaits_correction for obligation in self.obligations)

    @property
    def owes_declaration(self) -> bool:
        """Whether the month owes a DRA of its own here, which every insured month has since 2022
        but one handled elsewhere."""
        return not self.handled_elsewhere and self.date >= DRA_REQUIRED_FROM

    @property
    def is_declared(self) -> bool:
        """Whether the month's DRA has been recorded as filed."""
        return self.dra_filed_on is not None

    @property
    def declarable_from(self) -> datetime.date:
        """The first day the month's DRA can be filed: the day after the month ends."""
        return _payment_date(self.year, self.month).replace(day=1)

    @property
    def is_open(self) -> bool:
        """Whether anything is left to do for this month: a transfer to make or the DRA to file."""
        return self.is_payable or (self.owes_declaration and not self.is_declared)

    @property
    def settled_on(self) -> datetime.date | None:
        """The day the month was settled, which is the last of its transfers to be recorded."""
        days = [obligation.paid_on for obligation in self.obligations if obligation.paid_on is not None]

        return max(days) if days else None

    @property
    def date(self) -> datetime.date:
        """The first of the month, for a template that wants to print its name."""
        return datetime.date(self.year, self.month, 1)

    @property
    def what(self) -> str:
        """What the month owes, named with the month."""
        return f"{self.owed} for {self.date:%B %Y}"

    @property
    def owed(self) -> str:
        """What the month owes: the DRA and both transfers, or before 2022, when a month owed no
        DRA of its own, the two transfers alone."""
        return "Ryczałt, składki and DRA" if self.owes_declaration else "Ryczałt and składki"

    @property
    def carried_out(self) -> decimal.Decimal:
        """What was available to deduct and the month's revenue could not take, which the next
        month deducts."""
        return self.carried_in + self.deductible - self.deducted

    @property
    def deduction_sources(self) -> tuple[tuple[decimal.Decimal | None, str], ...]:
        """What `deducted` was taken from and what is left of it, each an amount and what it is.

        The month page states this under the deduction because a month deducts the
        contributions paid in it, usually the previous month's, and not the ones its Składki
        card shows. A single source goes without its amount: with what moves on beside it, the
        deduction says the rest. The deductible part of a payment is named as coming from it,
        half the health contribution being less than what was paid. What December cannot take
        is left for the PIT-28, which deducts the year's składki from the whole year's przychód.
        """
        sources: list[tuple[decimal.Decimal | None, str]] = []
        if self.carried_in and self.opens_schedule:
            sources.append((self.carried_in, f"from payments before {self.date:%B}"))
        elif self.carried_in:
            sources.append((self.carried_in, f"from {self.previous_name}"))

        if self.deductible:
            sources.append((self.deductible, f"from payments in {self.date:%B}"))

        if len(sources) == 1:
            sources = [(None, sources[0][1])]

        if self.carried_out:
            sources.append((self.carried_out, self._moves_to))

        return tuple(sources)

    @property
    def cut_sources(self) -> tuple[tuple[decimal.Decimal | None, str], ...]:
        """Where `cut` comes from and what is left of the price cuts, as `deduction_sources` says it.
        At several rates, one can take a cut of the month before while another leaves one of its own."""
        sources: list[tuple[decimal.Decimal | None, str]] = []
        if self.cut:
            sources.append((self.cut_in if self.cut_in != self.cut else None, f"from {self.previous_name}"))
        if self.cut_left:
            sources.append((self.cut_left, self._moves_to))

        return tuple(sources)

    @property
    def previous_name(self) -> str:
        """The name of the month before."""
        return f"{self.date - datetime.timedelta(days=1):%B}"

    @property
    def _moves_to(self) -> str:
        """Where what the month's revenue could not take goes."""
        if self.month == DECEMBER:
            return "left for the PIT-28"

        return f"moves to {datetime.date(self.year, self.month + 1, 1):%B}"


@dataclasses.dataclass(frozen=True)
class Schedule:
    """A taxpayer's year: what each month owes, and the dates the year itself carries."""

    seller: Seller
    year: int
    # The day the year is being read on, which is what decides the two things here that run
    # out rather than standing: the wakacje application still worth stating, and whether the
    # year is over enough for its health settlement to be a payment.
    today: datetime.date
    months: tuple[Month, ...]
    # Empty where nobody has entered the year's published bases, in which case no health
    # figure is stated anywhere rather than one being invented.
    brackets: tuple[Bracket, ...]
    # The single ryczałt rate the year's revenue is taxed at, or nothing where it holds several -
    # and nothing, too, for a year that billed at no rate at all, which `mixed_rates` tells apart.
    rate: decimal.Decimal | None
    mixed_rates: bool
    # The year's register, which is where the return's figures come from: the revenue, the
    # contributions deducted against it, and the tax on what is left.
    register: ewidencja.Year
    # Every contribution payment the year deducts, which is every one made during it: the ones
    # settling a month, the one settling the year before's health settlement, and any other.
    # Ordered as the model orders them, newest first.
    contributions_paid: tuple[ContributionPayment, ...]
    # What ZUS counted towards those payments from a month overpaid for zasiłek chorobowy, which they
    # are recorded with and did not transfer (`contributions.credited`).
    credited: contributions.Parts
    # Every ryczałt payment recorded against a month of this year, whether or not the month
    # is one this schedule lists, and, in the first month's year, the total Ryczałt paid stores
    # for the months handled elsewhere (`Seller.earlier_ryczalt_paid`).
    paid: decimal.Decimal
    deadlines: tuple[Deadline, ...]
    # The RWS for wakacje składkowe, which is the one date this year carries that falls inside
    # it. Nothing where none of the months left can be claimed. A year that already holds a granted month
    # offers the January after it.
    holiday_application: Deadline | None
    # The ZUS ZWUA and ZUS ZUA moving the insurance from one regime to the next, for each
    # change whose old regime ends in this year. ZUS makes neither move by itself.
    registrations: tuple[Deadline, ...]

    @property
    def revenue(self) -> decimal.Decimal:
        """The year's revenue, exchange differences included."""
        return sum((month.revenue for month in self.months), ZERO)

    @property
    def funds_paid(self) -> decimal.Decimal:
        """FP and FS of the year's contribution payments, which nothing deducts, but which the
        transfers are made of too."""
        return sum((payment.funds for payment in self.contributions_paid), -self.credited.funds)

    @property
    def next_due(self) -> Month | None:
        """The earliest month still open, which is the one to file and pay next.

        Earliest rather than nearest to today, so a month left behind is what the year offers
        until it is settled: an overdue December is more urgent than the March that followed
        it. A month whose transfers are recorded and whose DRA is not is still offered, and so
        is one with no figure stated, whose DRA is owed all the same. Nothing where every month is done.
        """
        return next((month for month in self.months if month.is_open), None)

    @property
    def awaits_correction(self) -> bool:
        """Whether a month's ryczałt goes into a correction of the PIT-28 (`Month.awaits_correction`)."""
        return any(month.awaits_correction for month in self.months)

    @property
    def tax(self) -> decimal.Decimal:
        """The ryczałt the twelve monthly payments come to.

        Not the same figure as the annual return's, and legitimately so: a month whose
        negative exchange differences outrun its revenue cannot carry the excess into the next
        month, nor December its price cuts and deductions, and the return takes them over the whole
        year instead.
        """
        return sum((month.tax for month in self.months), ZERO)

    @property
    def annual_tax(self) -> decimal.Decimal:
        """The return's own tax for the year, taken over the whole of it rather than month by
        month, which is the figure the balance below is settled against."""
        return self.register.tax

    @property
    def balance(self) -> decimal.Decimal:
        """What the return settles: the year's tax less the ryczałt already paid for it.

        Negative where more was paid than the year came to, which the return claims back.

        The payments counted are the ones covering a month of this year rather than the ones
        made during it: December's falls in the following January and belongs to the year it
        settles, which is how PIT-28 takes them.
        """
        return self.annual_tax - self.paid

    @property
    def bracket(self) -> Bracket | None:
        """The band the year's months have ended up in, which never steps back down (`bracket_at`)."""
        return self.months[-1].bracket if self.months else None

    @property
    def settled_bracket(self) -> Bracket | None:
        """The band the settlement recomputes the year at: the one the year's przychód as a whole
        falls in (art. 81 ust. 2e). Read off the year's final figure, so a negative exchange
        difference that took it back under a threshold crossed during the year settles it at the
        band below, whatever its months were charged at."""
        if not self.months:
            return None

        return bracket_at(self.brackets, self.bracket_revenue, reached=None)

    @property
    def bracket_revenue(self) -> decimal.Decimal:
        """The accumulated figure the band is read off: the year's revenue less social paid."""
        return self.months[-1].cumulative if self.months else ZERO

    @property
    def next_bracket(self) -> Bracket | None:
        """The band above the current one, or nothing once the top one is reached."""
        current = self.bracket
        if current is None:
            return None

        return next((band for band in self.brackets if band.share > current.share), None)

    @property
    def to_next_threshold(self) -> decimal.Decimal | None:
        """What more revenue the year needs to step the contribution up.

        Read from the same accumulated figure the band is, so it is what remains of the
        threshold rather than what remains of the invoices.
        """
        above = self.next_bracket
        if above is None or above.threshold is None:
            return None

        return above.threshold - self.bracket_revenue

    @property
    def undeclared(self) -> tuple[Month, ...]:
        """The months handled elsewhere whose DRA's health contribution is not entered, without
        which the year's monthly health contributions are not known (`Month.undeclared`)."""
        return tuple(month for month in self.months if month.undeclared)

    @property
    def health_reason(self) -> str:
        """Why the year states no monthly health total, and so no settlement: a month handled
        elsewhere missing its DRA's figure, or the year's bases not entered. Empty otherwise."""
        if self.undeclared:
            dras = "DRA" if len(self.undeclared) == 1 else "DRAs"
            return UNDECLARED_MONTHS.format(dras=dras, months=listed([f"{month.date:%B}" for month in self.undeclared]))

        if self.months and not self.brackets:
            return NO_BASES.format(year=self.year)

        return ""

    @property
    def health_monthly(self) -> decimal.Decimal | None:
        """What the year's health contributions came to month by month, as they fell due: a month
        whose DRA is recorded at what it declared. Nothing while any month has no figure, which
        would otherwise read as a month that charged nothing."""
        charged = [month.health for month in self.months]
        if any(health is None for health in charged):
            return None

        return sum((health or ZERO for health in charged), ZERO)

    @property
    def social_monthly(self) -> decimal.Decimal | None:
        """What the year's social contributions come to, the months that state a figure added up.

        A month stating none contributes nothing rather than making the year state none: what
        the column totals is what the year is known to owe so far. Nothing, though, for a seller
        whose reliefs are not chosen, none of whose months states a figure: a total of nothing
        would read as a year that owes none.
        """
        if not self.seller.reliefs_chosen:
            return None

        return sum((month.social.total if month.social else ZERO for month in self.months), ZERO)

    @property
    def health_year_base(self) -> decimal.Decimal:
        """The year's base at the band it settles at, for every month it holds (`Bracket.year_base`,
        `settled_bracket`).

        The months counted are the ones this schedule holds, which `_first_month` decides.
        """
        band = self.settled_bracket
        if band is None:
            return ZERO

        return band.year_base(len(self.months))

    @property
    def health_settled(self) -> decimal.Decimal:
        """What the year settles at: 9% of the year's base, rounded once.

        Not the months' contributions at that band added up, each rounded: ZUS's guide to the DRA
        (May 2026, examples 13 and 14) takes 9% of 10 259,02 as 923,31 against 923,32 paid month
        by month, and 9% of 102 590,16 as 9233,11 where 12 x 769,43 is 9233,16.
        """
        return health_contribution(self.health_year_base)

    @property
    def health_provision(self) -> decimal.Decimal | None:
        """What 20 May takes, or gives back where it comes out negative.

        The annual settlement charges the difference between the year at one band and the
        months paid at whichever band applied at the time: art. 81 ust. 2j takes off what the
        monthly DRAs declared. A refund has to be claimed by 1 June, up to the year 2026's
        (`refund_claimed`).

        Nothing for a year nobody could place in a band, or one with a month handled elsewhere
        whose DRA's figure is not entered (`health_reason`).
        """
        monthly = self.health_monthly
        if self.bracket is None or monthly is None:
            return None

        return self.health_settled - monthly

    @property
    def refund_claimed(self) -> bool:
        """Whether an overpaid health contribution of the year has to be claimed (`LAST_CLAIMED_YEAR`)."""
        return self.year <= LAST_CLAIMED_YEAR

    @property
    def settlement_due(self) -> bool:
        """Whether the annual health settlement may be a payment: one this application can state
        (`settlement_payable`), or one it cannot until a DRA filed elsewhere has its figure entered,
        which is due all the same, as is one whose year's bases are not entered. Not for a year with
        no months, which settles nothing here."""
        if self.year >= self.today.year or not self.months:
            return False

        provision = self.health_provision

        return provision is None or provision > ZERO

    @property
    def settlement_payable(self) -> bool:
        """Whether the annual health settlement is a payment this application can state.

        Not before the year has ended. The band the year settles at follows revenue right
        through December, so a provision worked out inside the year is a figure that can still
        move, and the DRA it is declared in is the one for the following April.

        A year with no figure states none. A settlement coming out negative or nil is not a
        payment either: a refund is money claimed back, in eZUS, rather than sent.
        """
        return self.settlement_due and self.health_provision is not None


def schedule(
    seller: Seller,
    year: int,
    holidays: Container[datetime.date],
    *,
    today: datetime.date | None = None,
) -> Schedule:
    """Build a taxpayer's year of obligations.

    `today` decides the two things here that turn on the day rather than on the year: which
    wakacje składkowe application is still worth stating, that being the one date here that can
    run out during the year, and whether the year is over enough for its health settlement to
    be a payment. It is a parameter so a caller can name the day, the pages doing so through
    their own clock.

    Revenue comes from the register, so the two agree by construction: an invoice enters both
    on its revenue date and an exchange difference on the day it arises (`Invoice.difference_date`).

    The months run to December, because what the page is for is the payments still to come.
    Where they start is `_first_month`, and it is what the health settlement counts months
    from.
    """
    day = today or today_in_poland()

    register = ewidencja.register(seller, year)
    rates = register.rates

    revenue = _grouped((entry.revenue_date.month, entry.amount) for entry in register.entries)
    contributions_paid, credited, social, deductible = _contributions(seller, year)
    settled, settled_on = _tax_paid(seller, year)
    contributed, contributed_on, contributed_by_month = _contributions_settled(seller, year)
    declared, health_declared, estimated = _declared(seller, year)
    brackets = brackets_for(year)

    # Read once for the whole loop below: neither the year's wages nor the months ZUS granted
    # move between its months, and asking per month is a query a month for one row and one
    # small table - which the calendar feed then pays for a schedule at a time.
    published = contributions.Year.read(seller, year)

    first = _first_month(seller, year)
    kept_from = seller.taxes_from

    rate = rates[0] if len(rates) == 1 else None

    # What was paid before the first month listed is deducted from the months that follow it,
    # art. 11 taking off what was paid during the tax year: it opens the year as carried in.
    carried = ZERO
    if first is not None:
        social = _available_from(social, first)
        carried = sum((amount for month, amount in deductible.items() if month < first), ZERO)

    vat_ue = _vat_ue_deadlines(seller, year, holidays, day)
    vat = _vat_deadlines(seller, year, holidays, day)
    tax_return = filed_return(seller, year)
    stated = _stated_months(tax_return)
    correct_by = working_day(datetime.date(year + 1, *CORRECTION_DUE), holidays)

    months = []
    cumulative = ZERO
    band = brackets[0] if brackets else None

    span = () if first is None else range(first, DECEMBER + 1)
    left_at, cuts_at = _after_price_cuts(register, span)

    for month in span:
        earned = revenue.get(month, ZERO)

        left = sum(left_at[month].values(), ZERO)

        # Contributions paid but not yet used stay available: what art. 11 deducts is what was
        # paid during the tax year, so a payment made in a thin month is not spent by it.
        carried_in = carried
        carried += deductible.get(month, ZERO)
        deducted = min(carried, left)
        carried -= deducted

        taxable = left - deducted
        by_rate = ewidencja.month_by_rate(left_at[month], deducted)
        tax = ewidencja.month_tax(by_rate)

        cumulative += earned - social.get(month, ZERO)
        band = bracket_at(brackets, cumulative, reached=band)

        owed = contributions.social(seller, year, month, published)
        elsewhere = kept_from is not None and datetime.date(year, month, 1) < kept_from
        # What the month's DRA declared counts once the DRA is recorded: entered for a month
        # handled elsewhere, or filed for one kept here. A figure entered while the month was
        # handled elsewhere waits, once it is kept here, for its filing to be recorded.
        health_entered = health_declared.get(month) if elsewhere or month in declared else None
        left_unpaid = elsewhere and seller.joining_zus_answer is not None and month not in contributed
        from_dra = elsewhere and not left_unpaid

        # A month handled elsewhere takes its health contribution from its DRA rather than from
        # the year's bases, and states no figure until that is entered, unless it was left unpaid,
        # its DRA not filed yet. A month whose DRA's figure is recorded needs no bases either.
        reason = dra_reason(
            seller,
            datetime.date(year, month, 1),
            owed=owed,
            bases=bool(brackets) or from_dra or health_entered is not None,
            wages=published.announced is not None,
        )
        if from_dra and owed is not None and health_entered is None:
            reason = UNDECLARED

        due_on = working_day(_payment_date(year, month), holidays)

        months.append(
            Month(
                year=year,
                month=month,
                revenue=earned,
                revenue_entries=tuple(entry for entry in register.entries if entry.revenue_date.month == month),
                cut_in=sum((cuts[month][0] for cuts in cuts_at.values()), ZERO),
                cut=sum((cuts[month][1] for cuts in cuts_at.values()), ZERO),
                cut_left=sum((cuts[month][2] for cuts in cuts_at.values()), ZERO),
                deducted=deducted,
                deductible=deductible.get(month, ZERO),
                carried_in=carried_in,
                opens_schedule=month == first,
                taxable=taxable,
                by_rate=by_rate,
                tax=tax,
                paid=settled.get(month, ZERO),
                paid_on=settled_on.get(month),
                contributions_paid=contributed.get(month, ZERO),
                contributions_paid_on=contributed_on.get(month),
                contributions_month_only=month in contributed_by_month,
                cumulative=cumulative,
                bracket=band,
                social=owed,
                dra_reason=reason,
                dra_filed_on=declared.get(month),
                due_on=due_on,
                deadlines=(*vat_ue.get(month, ()), *vat.get(month, ())),
                handled_elsewhere=elsewhere,
                health_declared=health_entered,
                health_estimated=health_entered is not None and month in estimated,
                left_unpaid=left_unpaid,
                returned=tax_return is not None and (day > due_on or _return_paid_up(seller, year, tax_return)),
                restated=stated is not None and tax != stated.get(month, ZERO),
                correct_by=correct_by if day <= correct_by else None,
                credited=credited.by_month.get(datetime.date(year, month, 1), contributions.NOTHING),
            )
        )

    # The dates come last because two of them carry figures the schedule works out: the
    # settlement is the difference between the year at one band and the months paid at
    # another, and the return settles the year's tax less what was paid towards it.
    built = Schedule(
        seller=seller,
        year=year,
        today=day,
        months=tuple(months),
        brackets=brackets,
        rate=rate,
        mixed_rates=len(rates) > 1,
        register=register,
        contributions_paid=tuple(contributions_paid),
        credited=credited.of(contributions_paid),
        paid=sum(settled.values(), _earlier_paid(seller, year)),
        deadlines=(),
        holiday_application=None,
        registrations=_registrations(seller, year, holidays),
    )

    return dataclasses.replace(
        built,
        deadlines=_deadlines(built, holidays, tax_return),
        holiday_application=_holiday_application(seller, built, published),
    )


def _vat_ue_deadlines(
    seller: Seller, year: int, holidays: Container[datetime.date], today: datetime.date
) -> dict[int, tuple[Deadline, ...]]:
    """Each month's VAT-UE, by month, where the month has one to file (`vatue.standings`): due on
    the 25th of the month after, settled by the latest filed return while the month is what it
    states, and a VAT-UEK due at once once the month has changed since."""
    found = {}
    for number, (month, standing) in vatue.standings(seller, year, holidays, today).items():
        if standing.status is vatue.Status.NOTHING:
            continue

        correction = standing.status is vatue.Status.CORRECTION
        filed = standing.filed if standing.status is vatue.Status.FILED else None
        corrected = standing.filed if correction else None
        found[number] = (
            Deadline(
                kind=DeadlineKind.VAT_UE,
                on=standing.due_on,
                what=f"{'VAT-UEK' if correction else 'VAT-UE'} for {month.name}",
                # What it says is where it stands, which the feed and the emails word (`ical.monthly_note`).
                note="",
                settled_as="filed" if filed else "",
                settled_on=filed.filed_on if filed else None,
                corrects=str(corrected.pk) if corrected else "",
            ),
        )

    return found


def _vat_deadlines(
    seller: Seller, year: int, holidays: Container[datetime.date], today: datetime.date
) -> dict[int, tuple[Deadline, ...]]:
    """Each month's JPK_V7M and VAT to pay, by month, of an active VAT payer (`vat_payments.year_owed`),
    both due on the 25th of the month after. The JPK_V7M is settled as a VAT-UE is, and a correction
    due at once. The VAT is settled once nothing is left to pay, and there is none for a month that
    owes 0 with nothing paid."""
    from wad import vat_payments  # a payment is recorded beside the month's other transfers, read here

    found = {}
    for number, owing in vat_payments.year_owed(seller, year, holidays, today).items():
        standing = owing.standing
        correction = standing.status is vatue.Status.CORRECTION
        filed = standing.filed if standing.is_settled else None
        deadlines = [
            Deadline(
                kind=DeadlineKind.JPK_V7M,
                on=owing.due_on,
                what=f"JPK_V7M {'correction ' if correction else ''}for {owing.month:%B %Y}",
                # Worded by the feed and the emails, as the VAT-UE's is (`ical.monthly_note`).
                note="",
                settled_as="filed" if filed else "",
                settled_on=filed.filed_on if filed else None,
                corrects=str(standing.filed.pk) if correction and standing.filed else "",
            )
        ]
        if owing.to_pay != 0 or owing.payments:
            deadlines.append(
                Deadline(
                    kind=DeadlineKind.VAT,
                    on=owing.due_on,
                    what=f"VAT for {owing.month:%B %Y}",
                    note="",
                    amount=None if owing.to_pay is None else decimal.Decimal(owing.to_pay),
                    paid=owing.paid,
                    settled_as="paid" if owing.is_settled else "",
                    settled_on=owing.paid_on if owing.is_settled else None,
                )
            )
        found[number] = tuple(deadlines)

    return found


def _payment_date(year: int, month: int) -> datetime.date:
    """The 20th of the month after `month`, before any shift for a weekend or a holiday.

    December is the 20th of January, like every other month. The biznes.gov.pl help text
    still puts it with the annual return, which reflects a repealed version of art. 21 ust. 1.
    """
    if month == DECEMBER:
        return datetime.date(year + 1, 1, PAYMENT_DAY)

    return datetime.date(year, month + 1, PAYMENT_DAY)


def december_due(year: int, holidays: Container[datetime.date]) -> datetime.date:
    """The day a year's last month is due, 20 January, however early its PIT-28 is filed (`Month.returned`)."""
    return working_day(_payment_date(year, DECEMBER), holidays)


def return_due(year: int, holidays: Container[datetime.date]) -> datetime.date:
    """The day a year's PIT-28, and its JPK_EWP with it, falls due."""
    return working_day(datetime.date(year + 1, *RETURN_DUE), holidays)


def owes_jpk_ewp(seller: Seller, year: int) -> bool:
    """Whether a year the seller keeps here owes a JPK_EWP: every one from `JPK_EWP_FROM`, and 2026
    for a seller who was an active VAT payer the day its 2026 books were opened, 1 January or the
    day a business started during the year. One registered later in 2026 owes none for it, as the
    duty is settled the day the books are opened. Nor does one who settles VAT every quarter
    (JPK_V7K), who starts with 2027 (https://eureka.mf.gov.pl/informacje/podglad/668277): nothing
    here records that, so it is counted as owing one, and the guide tells it so."""
    if year != JPK_EWP_FROM_FOR_VAT:
        return year >= JPK_EWP_FROM

    opened = datetime.date(year, 1, 1)
    if seller.business_started_on is not None:
        opened = max(opened, seller.business_started_on)

    return seller.vat_registered_from is not None and seller.vat_registered_from <= opened


def lists_jpk_ewp(seller: Seller, year: int, today: datetime.date, *, register: ewidencja.Year | None = None) -> bool:
    """Whether a year lists the JPK_EWP it owes (`owes_jpk_ewp`) among its dates: not once it is over
    with nothing in its register. The file takes at least one entry, so none could be produced, sent or
    recorded as filed, and the date would stay open for good; whether such a year owes one is not
    settled. A file already filed for the year keeps its date, and an invoice still without its PLN
    figure is one the register is short, not nothing. `register` is the year's where it is already built."""
    if not owes_jpk_ewp(seller, year):
        return False

    return (
        today.year <= year
        or seller.filings.filter(year=year, filed_on__isnull=False).exists()
        or bool((register or ewidencja.register(seller, year)).entries)
        or bool(ewidencja.unconverted(ewidencja.incomplete(seller), year))
    )


def _deadlines(
    built: Schedule, holidays: Container[datetime.date], tax_return: TaxReturn | None
) -> tuple[Deadline, ...]:
    """The three dates the year itself carries, all of them in the spring after it, the JPK_EWP
    only for a year that lists one (`lists_jpk_ewp`), and the payment the filed PIT-28 leaves to make
    (`_return_payment`). None for a year with no months: one the business did not run in, or
    one before the seller's first month in Work Another Day, whose return and settlement went
    elsewhere.

    Each carries what became of it, so the list is the year's own checklist rather than three
    dates that stay open however much has been done about them. Two of the three are recorded
    elsewhere already - the return by its date and UPO, the file by the state the gateway left
    it in - and are read back here rather than kept twice. `tax_return` is the year's last
    return filed.
    """
    if not built.months:
        return ()

    seller = built.seller
    year = built.year
    opens = datetime.date(year + 1, *RETURN_OPENS)
    due = return_due(year, holidays)

    # The last file to have gone, a year being allowed several: a correction is itself a thing
    # that was filed, so what stands for the year is the most recent of them.
    filings = seller.filings.filter(year=year, filed_on__isnull=False)
    filed = filings.order_by("-filed_on").first()

    filing = Deadline(
        kind=DeadlineKind.FILING,
        settled_as="filed" if filed else "",
        settled_on=filed.filed_on if filed else None,
        on=due,
        what=f"JPK_EWP for {year}",
        note="Due by the PIT-28 deadline, filed separately.",
    )

    return (
        _return_correction(built, due, tax_return)
        or Deadline(
            kind=DeadlineKind.RETURN,
            settled_as="filed" if tax_return else "",
            settled_on=tax_return.filed_on if tax_return else None,
            on=due,
            what=f"PIT-28 for {year}",
            note=(
                f"Filed from {opens:%-d %B %Y}. {'' if tax_return else _how_to_file(built) + ' '}"
                "The amount due is the year's ryczałt less the ryczałt recorded as paid for its months."
            ),
            amount=_return_balance(built, tax_return),
        ),
        *_return_payment(built, due, tax_return),
        *((filing,) if lists_jpk_ewp(seller, year, built.today, register=built.register) else ()),
        _settlement(built, holidays),
    )


def _settlement(built: Schedule, holidays: Container[datetime.date]) -> Deadline:
    """The year's health settlement, paid once the payments recorded against the year cover it.

    An invoice or a DRA recorded after it was paid can move it: one that rose is due again for what
    is left, as a month's transfer that rose is, and one paid states what was paid. With no figure to
    cover, any payment settles it.
    """
    payments = list(built.seller.contribution_payments.filter(settles_year=built.year))
    paid = sum((payment.total for payment in payments), ZERO)
    provision = built.health_provision
    last = payments[0] if payments and (provision is None or paid >= provision) else None
    left = None if provision is None else provision - paid

    return Deadline(
        kind=DeadlineKind.SETTLEMENT,
        settled_as="paid" if last else "",
        settled_on=last.paid_on if last else None,
        month_only=bool(last and last.month_only),
        on=working_day(datetime.date(built.year + 1, *SETTLEMENT_DUE), holidays),
        what=f"Rozliczenie składki zdrowotnej for {built.year}",
        note="Filed in the DRA for April. Any amount owed is due the same day. "
        + ("A refund must be claimed by 1 June." if built.refund_claimed else "An overpayment needs no claim."),
        amount=paid if last else left,
    )


def _how_to_file(built: Schedule, *, correction: bool = False) -> str:
    """Where the year's PIT-28, or a correction of it, is filed, as its deadline's note says it."""
    if return_unsettled(built.seller, built.year):
        return "One sent from Work Another Day may be filed already: check the year's PIT-28 tab before filing another."

    # The tab produces none until then (`views._return_reason`), and the amount can change what is filed.
    if built.today.year > built.year and _unconverted(built):
        return "Don't file it yet: an invoice has no PLN amount. The year's PIT-28 tab names it."

    if files_elsewhere(built):
        what = "a correction" if correction else "your PIT-28"
        how = f"File {what} in e-Urząd Skarbowy and record it on the year's PIT-28 tab"
        # Another recorded against one produced before would be taken to state its figures (`views._outdated`).
        newest = built.seller.tax_returns.filter(year=built.year).first()
        if newest is not None and not newest.is_filed:
            how = (
                "If you filed the return produced on the year's PIT-28 tab, record that there. If not, delete it, file "
                f"{what} in e-Urząd Skarbowy and record it there"
            )
        return f"{how}: Work Another Day doesn't produce it for a year with przychód below zero at one rate."

    if correction:
        return (
            "Produce a correction on the year's PIT-28 tab and send it from there, or file it in e-Urząd Skarbowy and "
            "record it there."
        )

    return (
        "Produce it on the year's PIT-28 tab and send it from there, or file it in Twój e-PIT, where the przychód "
        "from the business is entered by hand."
    )


def files_elsewhere(built: Schedule) -> bool:
    """Whether the year's next PIT-28, a correction included, is one to file in e-Urząd Skarbowy, as the
    form can't state a rate below nothing (`pit28.ElsewhereError`).

    Not while that can still change: before the year is over, or with an invoice short of its PLN
    figure, either of which can make up for the loss. Nor while a return sent from here may be filed.
    """
    return (
        built.today.year > built.year
        and built.register.rate_below_nothing is not None
        and not _unconverted(built)
        and not return_unsettled(built.seller, built.year)
    )


def _unconverted(built: Schedule) -> bool:
    """Whether an invoice of the year is short of its PLN figure."""
    return bool(ewidencja.unconverted(ewidencja.incomplete(built.seller), built.year))


def return_unsettled(seller: Seller, year: int) -> bool:
    """Whether a PIT-28 sent from here may be the one filed for the year, though not recorded as filed:
    one the Ministry still has, one whose answer was lost, and one refused because a return for the
    year is filed. No other is to be filed before that is known."""
    from wad.edeklaracje.sending import refused_as_filed  # which produces from the year read here

    return any(
        each.is_in_flight or each.may_have_arrived or refused_as_filed(each)
        for each in seller.tax_returns.filter(year=year).exclude(state=TaxReturn.State.FILED)
    )


def filed_return(seller: Seller, year: int) -> TaxReturn | None:
    """The year's return that stands: the last to have gone, a correction being a return of its
    own, as a file is, and of two filed on one day the later made."""
    returns = seller.tax_returns.filter(year=year, state=TaxReturn.State.FILED)

    return returns.order_by("-filed_on", "-created_at").first()


def _corrected(seller: Seller, year: int) -> bool:
    """Whether the year's PIT-28 was filed more than once: a correction is a return of its own."""
    return seller.tax_returns.filter(year=year, state=TaxReturn.State.FILED).count() > 1


def return_filed_on(seller: Seller, year: int) -> datetime.date | None:
    """The day the year's PIT-28 was first filed, or nothing until it is."""
    returns = seller.tax_returns.filter(year=year, state=TaxReturn.State.FILED)

    return returns.aggregate(first=Min("filed_on"))["first"]


def _stated_months(tax_return: TaxReturn | None) -> dict[int, decimal.Decimal] | None:
    """The ryczałt the year's filed return states for each month, or nothing where none is filed or
    it was recorded by hand."""
    from wad import pit28  # the return is rendered from the schedule built here

    return None if tax_return is None or tax_return.is_recorded_by_hand else pit28.months_of(bytes(tax_return.xml))


def _return_correction(built: Schedule, due: datetime.date, tax_return: TaxReturn | None) -> Deadline | None:
    """The correction a filed PIT-28 needs once the year no longer comes to what it states, or nothing
    while it does.

    What the return states is compared, the ryczałt paid before it was filed included (P_236): a payment
    recorded or taken off since makes its balance wrong. One made after the filing paid that balance
    (`_months_paid_since`), so it corrects nothing. A return recorded by hand states nothing to compare.

    Until the correction is filed, the filed return's balance stays what is to pay (`_return_payment`).
    """
    if tax_return is None or tax_return.is_recorded_by_hand or tax_return.balance is None:
        return None

    from wad import pit28  # the return is rendered from the schedule built here

    now = dataclasses.replace(built, paid=built.paid - _paid_since(built.seller, built.year, tax_return))
    if not pit28.changed_since(now, bytes(tax_return.xml)):
        return None

    balance = pit28.figures_of(now).balance
    return Deadline(
        kind=DeadlineKind.RETURN,
        on=due,
        what=f"PIT-28 correction for {built.year}",
        note=(
            f"The year changed after its PIT-28 was filed on {tax_return.filed_on:%-d %B %Y}. "
            f"{_how_to_file(built, correction=True)} "
            "The amount is how much higher the correction's balance is, or, negative, how much lower. A refund is a "
            "negative balance."
        ),
        amount=balance - tax_return.balance,
        corrects=str(tax_return.pk),
        refunds=balance <= 0 and tax_return.balance <= 0,
    )


def needs_correction(seller: Seller, year: int) -> bool:
    """Whether a year's filed PIT-28 needs a correction, read off the year's totals alone, as building
    the schedule of every closed year on every visit would cost too much. Revenue moved between months,
    or anything else that changes no total, shows on the year's own pages only (`_return_correction`).
    """
    tax_return = filed_return(seller, year)
    if tax_return is None or tax_return.is_recorded_by_hand or tax_return.ryczalt is None or tax_return.balance is None:
        return False

    register = ewidencja.register(seller, year)
    paid = _paid_for_months(seller, year) - _paid_since(seller, year, tax_return)

    return (register.revenue, register.tax, ewidencja.whole_zlote(paid)) != (
        tax_return.revenue,
        tax_return.ryczalt,
        tax_return.ryczalt - tax_return.balance,
    )


def ryczalt_until(seller: Seller, due: Month) -> datetime.date | None:
    """The last day a transfer pays a month's ryczałt, once the year's PIT-28 is filed: the day it
    was first filed, or the month's own date where that is later, as December's is for a return sent
    before 20 January. A later one pays what the return left (`DeadlineKind.RETURN_PAYMENT`)."""
    filed_on = return_filed_on(seller, due.year)

    return None if filed_on is None else max(filed_on, due.due_on)


def _return_balance(built: Schedule, tax_return: TaxReturn | None) -> decimal.Decimal:
    """What the year's PIT-28 leaves to pay, negative for a refund: the balance the filed return
    stated, which is what the tax office collects, or before then, or for a return recorded by hand,
    which states none, the one worked out here."""
    if tax_return is not None and tax_return.balance is not None:
        return tax_return.balance

    return built.balance


@dataclasses.dataclass(frozen=True)
class ReturnPaid:
    """What is recorded as paid of a year's PIT-28 balance (`TaxPayment.settles_year`), against the
    return that stands, with a month's ryczałt that paid it too (`_months_paid_since`)."""

    amount: decimal.Decimal
    # The day it last was, nothing where none is recorded.
    paid_on: datetime.date | None
    # Whether the payments settle the return: cover the balance it states, a refund included, or
    # for a return recorded by hand, which states none, are any at all, the amount paid being the
    # taxpayer's.
    settled: bool
    # Whether the return was recorded by hand after the last payment was: a correction filed
    # elsewhere, which may ask for more. Nothing here knows how much, so the year stays settled and
    # the Overview offers to record a further payment (`views.return_payment_record`).
    corrected: bool


def return_paid(seller: Seller, year: int, tax_return: TaxReturn) -> ReturnPaid:
    """What is recorded as paid of what the year's filed return, `tax_return`, leaves to pay."""
    payments = list(seller.tax_payments.filter(settles_year=year))
    by_hand = tax_return.balance is None
    # A return recorded by hand is owed what is worked out here, which takes these off already.
    if not by_hand:
        payments += _months_paid_since(seller, year, tax_return)
    amount = sum((payment.amount for payment in payments), ZERO)

    return ReturnPaid(
        amount=amount,
        paid_on=max((payment.paid_on for payment in payments), default=None),
        settled=bool(payments) if by_hand else amount >= tax_return.balance,
        corrected=by_hand
        and bool(payments)
        and all(payment.created_at < tax_return.created_at for payment in payments),
    )


def _return_paid_up(seller: Seller, year: int, tax_return: TaxReturn) -> bool:
    """Whether what the year's filed return left to pay is recorded as paid in full. Not where it
    left nothing: a refund claimed before 20 January is no payment of December's ryczałt."""
    paid = return_paid(seller, year, tax_return)

    return paid.settled and paid.paid_on is not None


def _months_paid_since(seller: Seller, year: int, tax_return: TaxReturn) -> list[TaxPayment]:
    """The payments recorded against the year's months that paid what the return states: made on the
    day the PIT-28 was first filed or after it, and recorded after `tax_return` was produced, whose
    balance would otherwise have taken them off. One made that day is taken to have paid the balance,
    as the day does not say which came first and a return is often paid the day it is filed. Once the
    filing is recorded, the month's page records only December's made later, by its own date
    (`ryczalt_until`), but one recorded before then can turn out to be one.

    Not those the return took off already, removed and recorded again since: the ones made by the day it
    was produced that, with the rest, come to exactly what it states as paid.
    """
    filed_on = return_filed_on(seller, year)
    since = list(
        seller.tax_payments.filter(covers__year=year, paid_on__gte=filed_on, created_at__gt=tax_return.created_at)
    )
    produced_on = tax_return.created_at.astimezone(POLAND_TZ).date()
    # A year's months at most, as every combination is tried.
    again = [payment for payment in since if payment.paid_on <= produced_on][:DECEMBER]
    if not again or tax_return.ryczalt is None or tax_return.balance is None:
        return since

    stated = tax_return.ryczalt - tax_return.balance
    rest = _paid_for_months(seller, year) - sum(payment.amount for payment in since)
    taken_off = next(
        (
            chosen
            for count in range(len(again) + 1)
            for chosen in itertools.combinations(again, count)
            if ewidencja.whole_zlote(rest + sum(payment.amount for payment in chosen)) == stated
        ),
        (),
    )

    return [payment for payment in since if payment not in taken_off]


def _paid_since(seller: Seller, year: int, tax_return: TaxReturn) -> decimal.Decimal:
    """What the payments of `_months_paid_since` come to."""
    return sum((payment.amount for payment in _months_paid_since(seller, year, tax_return)), ZERO)


def _return_payment(built: Schedule, due: datetime.date, tax_return: TaxReturn | None) -> tuple[Deadline, ...]:
    """What the year's filed PIT-28 leaves to pay, due on the day the return is (art. 21 ust. 2 of
    the ryczałt act), and paid once the payments recorded against the year settle it (`ReturnPaid`).

    What is left is the return's balance (`_return_balance`) less what was paid: a correction
    stating more than was paid leaves the rest to pay, as a month's ryczałt that rose after it was
    paid does. A return recorded by hand states none, so the amount paid is typed when it is
    recorded (`asks_amount`), starting at the balance worked out here; once any is recorded it is
    paid (`ReturnPaid`). So is the amount of one corrected since it was first filed: a payment made
    before the correction paid what the return stated then, and only the taxpayer knows which one it
    was. None at all before the return is filed, whose own date stands for the payment until then,
    nor where nothing is left to pay, a refund included, and nothing was paid.
    """
    if tax_return is None:
        return ()

    paid = return_paid(built.seller, built.year, tax_return)
    left = _return_balance(built, tax_return) - paid.amount

    if not paid.settled and left > 0:
        amount, settled_on = left, None
    elif paid.paid_on is None:
        return ()
    else:
        amount, settled_on = paid.amount, paid.paid_on

    return (
        Deadline(
            kind=DeadlineKind.RETURN_PAYMENT,
            settled_as="paid" if settled_on else "",
            settled_on=settled_on,
            on=due,
            what=f"PIT-28 payment for {built.year}",
            note="Paid to the mikrorachunek podatkowy, and recorded on the year's Overview.",
            amount=amount,
            asks_amount=tax_return.balance is None or _corrected(built.seller, built.year),
        ),
    )


def _registrations(seller: Seller, year: int, holidays: Container[datetime.date]) -> tuple[Deadline, ...]:
    """The re-registration each change of regime `year` carries (`registration_changes`), filed
    once its ZUS ZWUA and ZUS ZUA are recorded as filed for that change (`ZusRegistration`).

    Art. 36 ust. 4 ustawy o sus gives 7 days from the day the new title arises, and the day of
    the change itself is not counted.

    Moved off a Saturday or a day off work like every other date here: art. 57 § 4 KPA, which
    art. 123 ustawy o sus applies to ZUS, does so however the forms are sent.
    """
    changes = registration_changes(seller, year)
    filed = filed_registrations(seller, changes)

    return tuple(
        Deadline(
            on=working_day(change.on + REGISTRATION_TERM, holidays),
            opens_on=change.on,
            leaves=change.leaves,
            joins=change.joins,
            leaves_code=change.leaves_code,
            joins_code=change.joins_code,
            settled_as="filed" if change in filed else "",
            settled_on=filed.get(change),
            what=(
                f"ZUS ZWUA ({change.leaves_code}) and {change.joins.form} ({change.joins_code}), "
                f"both dated {change.on.day} {change.on:%B %Y}"
            ),
            note=(
                f"{_change_stated(change)} ZUS does not "
                "switch your insurance by itself. In ePłatnik in eZUS, file ZUS ZWUA for kod "
                f"{change.leaves_code} first, then {change.joins.form} for kod {change.joins_code}. "
                "Date both the day the change takes effect, so no day goes uninsured."
                f"{' To elect chorobowe, tick it on the ZUA.' if change.joins.owes_social else ''} {FAMILY_AGAIN}"
            ),
        )
        for change in changes
    )


def _change_stated(change: contributions.Change) -> str:
    """What changes on a change's day, in a sentence: which składki start, or only the kod tytułu
    ubezpieczenia, where the health contribution alone is owed before it and after."""
    day = f"{change.on.day} {change.on:%B %Y}"
    if change.joins.owes_social:
        return f"{change.joins.label.capitalize()} start on {day}."

    if change.leaves.owes_social:
        return f"Only the składka zdrowotna is due from {day}."

    return f"Your kod tytułu ubezpieczenia changes on {day}."


def registration_changes(seller: Seller, year: int) -> tuple[contributions.Change, ...]:
    """The changes of regime whose re-registration `year` carries: those whose old regime ends in
    it, from the seller's first month in Work Another Day on, one before it having been filed
    elsewhere.

    Belonging to the year the old regime ends in puts a change on the first of January on the
    page, and in the feed, of the December before it. Where that December is before the first
    month, its year has no page, and the change is the first month's year's.
    """
    kept_from = seller.taxes_from
    if kept_from is None:
        return ()

    return tuple(
        change
        for change in contributions.changes(seller)
        if change.on >= kept_from and max((change.on - DAY).year, kept_from.year) == year
    )


def filed_registrations(
    seller: Seller, changes: Iterable[contributions.Change]
) -> dict[contributions.Change, datetime.date]:
    """The day each of `changes` was recorded as filed, for those that were: forms recorded for the
    same day between other regimes, or under another kod tytułu, are another change's."""
    wanted = {change.named: change for change in changes}
    if not wanted:
        return {}

    recorded = seller.zus_registrations.filter(effective_on__in={change.on for change in wanted.values()}).values_list(
        "effective_on", "leaves", "joins", "leaves_code", "joins_code", "filed_on"
    )

    return {
        wanted[(on.isoformat(), *titles)]: filed_on
        for on, *titles, filed_on in recorded
        if (on.isoformat(), *titles) in wanted
    }


def _holiday_application(seller: Seller, built: Schedule, published: contributions.Year) -> Deadline | None:
    """The last day an RWS filed during this year can go in, and the month it claims.

    Art. 17a: one calendar month a year is free of the payer's own pension, disability,
    accident and sickness contributions and of FP and FS, the state paying all of them, on an
    application ZUS grants. It is filed **during the month before the month claimed** and at
    no other time, and ust. 1 pkt 4 asks that the month before the application was one those
    insurances were owed for - which no month under ulga na start, or insured elsewhere from its
    first day to its last, is. So without a job or a pension the earliest month a year
    can claim is the third one after its first insured month, and this is the last day to ask
    for it.

    The months on offer are the ones whose application falls inside this year, which is
    February to January of the year after: January's own application went in last December and
    belongs to the year before's page, and next January's goes in this December and belongs to
    this one. The month named is the earliest of them that can **still** be applied for,
    because an application month already over is not a deadline: a year being read in September
    offers October, and a year whose application months have all gone offers nothing at all. A
    later month than the earliest is claimed the same way, by applying during the month before
    it, which the note says.

    Nothing, too, for a month whose own calendar year already holds a granted one, one a year
    being the limit.

    Ust. 1 pkt 3 rules out who works for a former employer, which nothing here records, so the note
    says it.
    """
    granted = {
        month.year
        for month in seller.contribution_holidays.filter(month__year__in=(built.year, built.year + 1)).values_list(
            "month", flat=True
        )
    }

    claimed = next(
        (
            month
            for month in _application_months(built)
            if month.year not in granted and is_claimable(seller, month) and month - DAY >= built.today
        ),
        None,
    )
    started = seller.business_started_on
    if claimed is None or started is None:
        return None

    # The year already read, where the month claimed falls in it. The January after it is the
    # one case that has to go and look, its wages and its granted months being a year further on.
    owed = contributions.social(
        seller,
        claimed.year,
        claimed.month,
        published if claimed.year == built.year else None,
    )

    applied = _application_month(claimed)

    return Deadline(
        # The last day of the month before it, and not moved off a weekend: the RWS goes in
        # through eZUS, which is not an office with opening hours.
        on=claimed - DAY,
        what=f"Wakacje składkowe application for {claimed:%B %Y}",
        note=(
            "One calendar month a year. The state pays the pension, disability, accident and sickness "
            "contributions and FP and FS for it. The health contribution is not covered, and the base is "
            f"not reduced. Apply with RWS in eZUS during {applied:%B %Y}, not before or "
            "after. To claim a later month, apply during the month before it. You can't apply if since "
            f"1 January {applied.year - 1} your business has worked for a client that employed you to do "
            f"the same work in {started.year - 1} or {started.year}. The amount is what the "
            "relief saves that month, so it is negative. Record the month once ZUS grants it."
        ),
        # Negative: the month's social contributions are what stops going out, not what does.
        amount=-owed.total if owed else None,
    )


def _application_months(built: Schedule) -> tuple[datetime.date, ...]:
    """The months an RWS filed during this year can claim, earliest first.

    The year's own months from February, and January of the year after: a month is claimed by
    applying during the month before it, so those are the claims whose application month falls
    inside this year. A month before the seller's first month in Work Another Day is not among
    them, being handled elsewhere.
    """
    kept_from = built.seller.taxes_from
    months = (*(month.date for month in built.months if month.month > 1), datetime.date(built.year + 1, 1, 1))

    return tuple(month for month in months if kept_from is None or month >= kept_from)


def is_claimable(seller: Seller, claimed: datetime.date) -> bool:
    """Whether a month can be the one wakacje składkowe is claimed for.

    Two months have to be insured for it: the month itself, a granted month being one that
    would otherwise owe the contributions, and the month before the application, which is
    what art. 17a ust. 1 pkt 4 tests. That second one is two months before this.

    Read off the regime rather than off the figures, because the date does not wait on them:
    a year whose wages nobody has entered yet still has a month it can apply for, and the
    deadline states no amount rather than no date.
    """
    regimes = (
        contributions.regime_on(seller, claimed),
        contributions.regime_on(seller, _shifted(claimed, -2)),
    )

    return all(regime is not None and regime.owes_social for regime in regimes)


def _application_month(claimed: datetime.date) -> datetime.date:
    """The month the RWS for a claimed month is filed in, which is the one before it."""
    return _shifted(claimed, -1)


def _shifted(first: datetime.date, months: int) -> datetime.date:
    """The first of the month `months` after the one given, counting back where it is negative."""
    total = first.month - 1 + months

    return datetime.date(first.year + total // 12, total % 12 + 1, 1)


def _grouped(pairs: Iterable[tuple[int, decimal.Decimal]]) -> dict[int, decimal.Decimal]:
    """Sum amounts by the month they belong to."""
    totals: dict[int, decimal.Decimal] = {}
    for month, amount in pairs:
        totals[month] = totals.get(month, ZERO) + amount

    return totals


# The price cuts at one rate, by month: what the months before it left, what of them it takes off its
# revenue, and what it leaves for the ones after.
type PriceCuts = dict[int, tuple[decimal.Decimal, decimal.Decimal, decimal.Decimal]]


def _after_price_cuts(
    register: ewidencja.Year, months: Iterable[int]
) -> tuple[dict[int, dict[decimal.Decimal, decimal.Decimal]], dict[decimal.Decimal, PriceCuts]]:
    """Each month's revenue at each of the year's rates less the price cuts taken off it, and each
    rate's price cuts. One follows the rate of the invoice it corrects, and so comes off that rate's
    revenue."""
    left_at: dict[int, dict[decimal.Decimal, decimal.Decimal]] = {month: {} for month in months}
    cuts_at = {}
    for rate in register.rates:
        entries = [entry for entry in register.entries if entry.rate == rate]
        revenue = _grouped((entry.revenue_date.month, entry.amount) for entry in entries)
        cuts_at[rate] = _price_cuts(entries, months)
        for month, (_, taken, _) in cuts_at[rate].items():
            left_at[month][rate] = max(revenue.get(month, ZERO) - taken, ZERO)

    return left_at, cuts_at


def _price_cuts(entries: Iterable[ewidencja.Entry], months: Iterable[int]) -> PriceCuts:
    """Each month's price cuts among the entries of one rate.

    A price cut, a correction for a later event (art. 14 ust. 1m PIT), larger than the revenue of
    its month is taken off the months after it (art. 6 ust. 1e of the ryczałt act). It is compared
    with the revenue before exchange losses, which ust. 1c gives no such carry. What the year's
    last month leaves is not carried into the next year: the PIT-28 takes it off the whole year.
    """
    revenue = _grouped(
        (entry.revenue_date.month, entry.amount)
        for entry in entries
        if entry.kind is not ewidencja.EntryKind.DIFFERENCE or entry.amount > 0
    )

    found = {}
    left = ZERO
    for month in months:
        earned = revenue.get(month, ZERO)
        brought = left
        taken = min(brought, max(earned, ZERO))
        left += max(-earned, ZERO) - taken
        found[month] = (brought, taken, left)

    return found


def _available_from(totals: dict[int, decimal.Decimal], first: int) -> dict[int, decimal.Decimal]:
    """Move anything paid before the year's obligations start into the month they start in.

    A contribution paid in a month this year does not list is not lost: what art. 11 deducts is
    what was paid during the tax year, so it is available from the first month there is
    anything to deduct it from.
    """
    return _grouped((max(month, first), amount) for month, amount in totals.items())


def is_published(year: int) -> bool:
    """Whether the bases ZUS publishes for a year have been entered.

    Asked of the current year from any year's page, because the year whose contribution is
    being paid month by month is not usually the year being looked at: a taxpayer reading
    the page in February is reading last year, for the return.
    """
    return HealthContributionYear.objects.filter(year=year).exists()


def brackets_for(year: int) -> tuple[Bracket, ...]:
    """The three bands for a year, or nothing where its published bases were never entered."""
    published = HealthContributionYear.objects.filter(year=year).first()
    if published is None:
        return ()

    # The middle base is the wage itself, 100 percent of it: an announced wage is in whole grosze.
    wage = published.middle_base

    return (
        Bracket(share=60, threshold=None, wage=wage),
        Bracket(share=100, threshold=FIRST_THRESHOLD, wage=wage),
        Bracket(share=180, threshold=SECOND_THRESHOLD, wage=wage),
    )


def bracket_at(brackets: tuple[Bracket, ...], revenue: decimal.Decimal, *, reached: Bracket | None) -> Bracket | None:
    """The band an accumulated revenue figure puts the contribution in, never stepping back down.

    Art. 81 ust. 2f reads the band off revenue accumulated from the start of the year, and a
    threshold crossed in a month is paid at the higher amount from that month on. A negative
    exchange difference can take the running total back under a threshold already crossed;
    the band does not follow it back down.
    """
    if not brackets:
        return None

    candidates = [band for band in brackets if band.threshold is None or revenue > band.threshold]
    if reached is not None:
        candidates.append(reached)

    return max(candidates, key=lambda band: band.share)


def _contributions(
    seller: Seller,
    year: int,
) -> tuple[list[ContributionPayment], contributions.Credits, dict[int, decimal.Decimal], dict[int, decimal.Decimal]]:
    """A year's contribution payments, what ZUS counts towards them, and what they come to by the month they
    were paid in.

    The first grouping is the social contributions alone, which art. 81 ust. 2g takes off the
    revenue the health band is read from. The second is what art. 11 deducts from revenue
    before the ryczałt is applied: social contributions in full, and half the health
    contribution under ust. 1a. Neither counts FP and FS, which art. 26 ust. 1 pkt 2 lit. a of
    the PIT act, the provision both point to, leaves out.

    Both count what was transferred, less than recorded where ZUS counted an overpayment towards
    it (`contributions.credited`).

    The payments themselves come back too, being what those figures are read off: a year that
    deducts a surprising amount is answered by the transfers it is made of.
    """
    payments = list(ContributionPayment.objects.filter(seller=seller, paid_on__year=year))

    credited = contributions.credited(seller, year)
    paid = {payment.pk: payment.social - credited.of([payment]).social for payment in payments}
    social = _grouped((payment.paid_on.month, paid[payment.pk]) for payment in payments)
    deductible = _grouped(
        (
            payment.paid_on.month,
            paid[payment.pk] + (payment.health / 2).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP),
        )
        for payment in payments
    )

    return payments, credited, social, deductible


def dra_reason(
    seller: Seller,
    first: datetime.date,
    *,
    owed: contributions.Social | None,
    bases: bool,
    wages: bool,
) -> str:
    """Why a month states no contribution figure, or nothing where it states one.

    Each answer names something somebody can go and put right, which is what the page and the
    dialog print in place of the amount.
    """
    if owed is not None:
        return "" if bases else NO_BASES.format(year=first.year)

    if seller.business_started_on is None:
        return NO_START_DATE

    if not seller.reliefs_chosen:
        return NO_RELIEFS

    return "" if wages else NO_BASES.format(year=first.year)


def _contributions_settled(
    seller: Seller, year: int
) -> tuple[dict[int, decimal.Decimal], dict[int, datetime.date], set[int]]:
    """A year's contribution payments by the month whose DRA they settle, and the months whose
    last payment may have been made on any day of the month of the latest: one recorded in that
    month by the month alone (`ContributionPayment.month_only`), dated its 1st. Such a month's
    last day is that 1st.

    By the month covered rather than the day of the transfer, which is the other of the two
    things a contribution payment's dates are for: `paid_on` decides which year deducts it
    under art. 11, and this decides which month the page can show as settled. A payment
    recorded against no particular month settles none.
    """
    payments = list(ContributionPayment.objects.filter(seller=seller, covers__year=year))
    totals, made_on = _settled((payment.covers, payment.paid_on, payment.total) for payment in payments)  # ty: ignore[invalid-argument-type]
    by_month = {
        payment.covers.month  # ty: ignore[missing-union-attribute]
        for payment in payments
        if payment.month_only and payment.paid_on == made_on[payment.covers.month].replace(day=1)  # ty: ignore[missing-union-attribute]
    }

    last = {month: day.replace(day=1) if month in by_month else day for month, day in made_on.items()}

    return totals, last, by_month


def _declared(seller: Seller, year: int) -> tuple[dict[int, datetime.date], dict[int, decimal.Decimal], set[int]]:
    """The day each of a year's DRAs was recorded as filed, the health contribution each declared,
    by the month it declares, and the months whose figure was worked out here rather than taken
    from the DRA (`ContributionDeclaration.worked_out`), all from one read. A DRA entered for its
    figure alone has no day, and is no record of the month having been filed."""
    declarations = list(ContributionDeclaration.objects.filter(seller=seller, month__year=year))

    return (
        {each.month.month: each.filed_on for each in declarations if each.filed_on is not None},
        {each.month.month: each.health for each in declarations if each.health is not None},
        {each.month.month for each in declarations if each.worked_out},
    )


def _tax_paid(seller: Seller, year: int) -> tuple[dict[int, decimal.Decimal], dict[int, datetime.date]]:
    """A year's ryczałt payments by the month they were made for: what was paid, and when.

    By the month covered rather than the day of the transfer, which is the opposite of a
    contribution: what art. 11 deducts is what was paid during the year, whereas what a
    return settles is the tax for the year's own months, December's of which is paid in
    January. The day is carried all the same, being what says a month was settled late.

    Where a month took more than one transfer the day is the last of them, the figure their
    total.
    """
    payments = TaxPayment.objects.filter(seller=seller, covers__year=year)

    return _settled((payment.covers, payment.paid_on, payment.amount) for payment in payments)  # ty: ignore[invalid-argument-type]


def _earlier_paid(seller: Seller, year: int) -> decimal.Decimal:
    """The ryczałt paid for the months handled elsewhere that the joining mid-year wizard stores
    as one total, which counts towards the first month's year: nothing for any other year, or
    before it is saved."""
    kept_from = seller.taxes_from
    if kept_from is None or kept_from.year != year or seller.earlier_ryczalt_paid is None:
        return ZERO

    return seller.earlier_ryczalt_paid


def _paid_for_months(seller: Seller, year: int) -> decimal.Decimal:
    """The ryczałt paid for a year's months, which its PIT-28 takes off the year's (`Schedule.paid`)."""
    settled, _ = _tax_paid(seller, year)

    return sum(settled.values(), _earlier_paid(seller, year))


def _settled(
    payments: Iterable[tuple[datetime.date, datetime.date, decimal.Decimal]],
) -> tuple[dict[int, decimal.Decimal], dict[int, datetime.date]]:
    """Payments by the month they settle: what each month was paid, and the day it last was."""
    totals: dict[int, decimal.Decimal] = {}
    made_on: dict[int, datetime.date] = {}

    for covers, paid_on, amount in payments:
        totals[covers.month] = totals.get(covers.month, ZERO) + amount
        made_on[covers.month] = max(made_on.get(covers.month, datetime.date.min), paid_on)

    return totals, made_on


def take_off_worked_out(seller: Seller, covers: datetime.date) -> None:
    """Take off the health contribution worked out here for a month's payment
    (`ContributionDeclaration.worked_out`) once the month holds no payment: it was what the payment
    was divided by, and no DRA declared it. The day its DRA was recorded as filed stays, and so does
    the przychód an imported one stated."""
    if ContributionPayment.objects.filter(seller=seller, covers=covers).exists():
        return

    declaration = ContributionDeclaration.objects.filter(seller=seller, month=covers, worked_out=True).first()
    if declaration is None:
        return

    if declaration.filed_on is None and declaration.revenue is None:
        declaration.delete()
    else:
        declaration.health = None
        declaration.worked_out = False
        declaration.save(update_fields=["health", "worked_out"])


def health_paid_for(seller: Seller, due: Month) -> decimal.Decimal | None:
    """The health contribution a month handled elsewhere takes for the składki recorded for it
    while its DRA's figure isn't entered (`health_paid`): what they total less the social ones,
    where that is one of the year's bands, or else the band worked out with the month's own
    payments taken off, as the payments were divided when recorded. Nothing where the month holds
    no payment, or its social contributions or its band can't be worked out."""
    payments = list(ContributionPayment.objects.filter(seller=seller, covers=due.date))
    if not payments or due.social is None:
        return None

    built = schedule(seller, due.year, set())
    taken_off: dict[datetime.date, decimal.Decimal] = {}
    for payment in payments:
        paid_in = payment.paid_on.replace(day=1)
        taken_off[paid_in] = taken_off.get(paid_in, ZERO) - payment.social

    worked_out = health_counting(built, taken_off)[due.date]
    if worked_out is None:
        return None

    return health_paid(sum((payment.total for payment in payments), ZERO), due.social, built.brackets, worked_out)


def resplit(seller: Seller, covers: datetime.date, owed: contributions.Social, health: decimal.Decimal) -> None:
    """Divide the składki recorded for a month handled elsewhere again (`split_paid`), by the health
    contribution its DRA declared, each payment keeping its total, which is what the bank
    transferred. A DRA figure entered or imported after the payment was recorded does this, as ZUS
    divides a payment by the last DRA it holds for the month."""
    payments = list(ContributionPayment.objects.filter(seller=seller, covers=covers))
    declared = declared_social(payments, owed, health)
    for payment in payments:
        payment.social, payment.funds, payment.health = split_paid(payment.total, declared, health)
        payment.save(update_fields=["social", "funds", "health"])


def declared_social(
    payments: Sequence[ContributionPayment], owed: contributions.Social, health: decimal.Decimal
) -> contributions.Social:
    """A month's social contributions as its DRA declared them, read off the payments recorded for
    the month.

    A DRA may have declared FP and FS a payer past their age did not owe
    (`contributions.Social.funds_past_age`): left out, their share of a payment would be deducted.
    It is taken to have where the month was paid the whole DRA with them, or a payment was recorded
    with a share of them and the month was not paid the whole DRA without them.
    """
    paid = sum((payment.total for payment in payments), ZERO)
    whole = owed.total + health
    recorded = any(payment.funds for payment in payments)
    if paid == whole + owed.funds_past_age or (recorded and paid != whole):
        return _with_funds_past_age(owed)

    return owed


def _with_funds_past_age(owed: contributions.Social) -> contributions.Social:
    """The month's social contributions with the FP and FS its payer's age leaves off."""
    return dataclasses.replace(owed, funds=owed.funds + owed.funds_past_age, funds_past_age=ZERO)


def split_paid(
    paid: decimal.Decimal, owed: contributions.Social, health: decimal.Decimal
) -> tuple[decimal.Decimal, decimal.Decimal, decimal.Decimal]:
    """A składki transfer typed in for a month handled elsewhere, as its social insurances, FP and
    FS, and health contribution, which art. 11 deducts differently.

    ZUS divides a payment between the funds in proportion to what the month's DRA declared of
    each (rozporządzenie of 21 September 2017, Dz.U. 2022 poz. 1771), so a transfer of the whole
    DRA comes out as its three figures, and one of less or more in the same proportions. The
    health part takes what rounding leaves, so the three add up to what was paid.

    A transfer of the whole DRA with FP and FS their payer's age leaves off is divided with them,
    its DRA having declared them. For payments already recorded, `declared_social` says so.
    """
    if paid == owed.total + owed.funds_past_age + health:
        owed = _with_funds_past_age(owed)

    whole = owed.total + health
    if not whole:
        return ZERO, ZERO, paid

    insurances = (paid * owed.insurances / whole).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)
    funds = (paid * owed.funds / whole).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)

    return insurances, funds, paid - insurances - funds


def split_whole_dra(
    paid: decimal.Decimal, owed: contributions.Social
) -> tuple[decimal.Decimal, decimal.Decimal, decimal.Decimal] | None:
    """A składki transfer typed in as the whole of a month's DRA, whose health figure is not
    known here, as its social insurances, FP and FS, and health contribution: the social ones as
    worked out here, and the health contribution what is left of the transfer, all of it under
    ulga na start, which owes no social ones. Nothing where the transfer is less than the social
    ones, which it then could not have paid whole.

    The joining mid-year wizard takes December's składki of the year before this way, that year
    having no revenue here to read a band off.
    """
    if paid < owed.total:
        return None

    return owed.insurances, owed.funds, paid - owed.total


def health_paid(
    paid: decimal.Decimal,
    owed: contributions.Social,
    brackets: tuple[Bracket, ...],
    worked_out: decimal.Decimal,
) -> decimal.Decimal:
    """The health contribution a payment for a month handled elsewhere is divided by where its
    DRA's figure isn't entered: what was paid less the social ones worked out here, where that is
    one of the year's bands, the payment then being the whole DRA at that band; otherwise the one
    worked out here (`worked_out`), the payment then divided in proportion (`split_paid`).

    A DRA declares a band's amount, and only a payment of the whole DRA tells which one, so a
    month paid in full before all of its przychód is entered still takes the band it declared,
    and a payment short or over takes none of its own making. The DRA may also have declared the FP
    and FS its payer's age leaves off (`declared_social`).
    """
    amounts = {band.amount for band in brackets}
    rest = paid - owed.total
    for health in (rest, rest - owed.funds_past_age):
        if health in amounts:
            return health

    return worked_out


def health_counting(
    built: Schedule, social_paid: Mapping[datetime.date, decimal.Decimal]
) -> dict[datetime.date, decimal.Decimal | None]:
    """The health contribution worked out for each month of a year (`Month.health_worked_out`),
    counting as well the social insurances of payments not recorded, by the first of the month
    they are paid in, a payment about to be taken off counting as its insurances taken away.

    Art. 81 ust. 2g takes the social contributions paid off the przychód the band is read from, so
    a payment recorded for one month can move the band of every month after the one it was paid
    in. The joining mid-year wizard works out the months handled elsewhere this way before it
    records their payments, so each month's figure is the one its DRA declared with the months
    before it paid.
    """
    worked_out: dict[datetime.date, decimal.Decimal | None] = {}
    band = built.brackets[0] if built.brackets else None
    counted = ZERO
    for month in built.months:
        counted += social_paid.get(month.date, ZERO)
        band = bracket_at(built.brackets, month.cumulative - counted, reached=band)
        worked_out[month.date] = band.amount if band else None

    return worked_out


def is_year_before(seller: Seller, year: int) -> bool:
    """Whether `year` is the one before the year of the seller's first month in Work Another Day,
    with the business running in it.

    That year was handled elsewhere and lists nothing here, but two of its payments are made in
    the year after it, which deducts them under art. 11: December's składki, paid in January, and
    the year's health settlement, paid by 20 May. Both are entered on its page at what was paid.
    """
    kept_from = seller.taxes_from

    return kept_from is not None and year == kept_from.year - 1 and ran_elsewhere(seller, year)


def ran_elsewhere(seller: Seller, year: int) -> bool:
    """Whether the business ran in `year` and the year comes before the year of the seller's first
    month in Work Another Day: it lists nothing here, and its PIT-28 and JPK_EWP are filed as they
    were before."""
    started = seller.business_started_on
    kept_from = seller.taxes_from

    return started is not None and kept_from is not None and started.year <= year < kept_from.year


def lists(seller: Seller, year: int) -> bool:
    """Whether `year` lists any months here (`_first_month`): not where the business started after
    it, has no start date, or ran in it before the seller's first month in Work Another Day."""
    return _first_month(seller, year) is not None


def unlisted(seller: Seller, year: int, form: str) -> str:
    """Why the year's `form`, its PIT-28 or JPK_EWP, is not produced here where the year lists
    nothing (`lists`), or nothing where it lists months."""
    if lists(seller, year):
        return ""

    if seller.business_started_on is None:
        return "Enter the seller's business start date."

    if ran_elsewhere(seller, year):
        return f"File {form} for {year} as you did before."

    return f"The business did not run in {year}. Check the business start date on the seller's page."


def _first_month(seller: Seller, year: int) -> int | None:
    """The month the year's obligations start in, or nothing where there are none to start.

    A month is insured because the activity was carried on in it rather than because it billed
    anything, so the day the business started is the whole of it: the month it started, for the
    year it started in, and January for every year after. A month without revenue still owes the
    health contribution, there being no relief for one. A year before it started has no
    obligations at all, and neither has a year before the seller's first month in Work Another
    Day, which was handled elsewhere.

    The months of that first month's year before it are still listed, as handled elsewhere: they
    are insured months all the same, which the health band and the settlement count.

    Nothing is inferred from the revenue in its absence. A year's first invoice can fall months
    after the business opened, and reading the months off it would understate the health
    settlement by a whole band for each month missed, with nothing on the page looking wrong.
    The date is required of a Polish seller for that reason, and a row still without one gets
    no schedule rather than a plausible one.

    Every month from the first is counted. A suspended business owes nothing for a full month
    of suspension, and nothing here records one, so a taxpayer who has suspended is counted
    months they did not owe.
    """
    started = seller.business_started_on
    kept_from = seller.taxes_from
    if started is None or kept_from is None or started.year > year or kept_from.year > year:
        return None

    return started.month if started.year == year else 1
