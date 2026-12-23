"""A year of history for an account, stored through the helpers the pages store with.

The demo (`WAD_DEMO`) seeds every account it creates with one, at sign-up, when the password
and so the data key are at hand (`seed_account`): a Polish taxpayer on ryczałt billing a Swiss
client by the day, invoiced from January last year to the month before last. Last month is left
uninvoiced, so the visitor can invoice it at once; this month and last year's JPK_EWP are left to
them too, and last year's PIT-28 until its deadline, a correction of it after. Since July last year
the taxpayer also bills a German business by the hour, to last month, which makes it a VAT-UE
filer: each month's VAT-UE is recorded as filed but last month's, left to the visitor until its
25th. seed_dev builds its development account's history from the same parts, and the same taxpayer.

What is seeded is data the application could have produced. Each month is drawn up as Create
invoice draws it up, sent to KSeF as Send sends it, and paid as Record payment records it; ZUS
and the ryczałt are paid as the schedule states them. Only the dates are the seed's own: each
step is dated when a taxpayer would have taken it, which is what makes it a history.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import secrets
from typing import TYPE_CHECKING

from wad import keys, nbp, nrb, obligations, vatue

# Seeding through what the pages store with is what keeps seeded documents indistinguishable
# from documents somebody drew up: Create invoice's own drawing up, and the draft it starts from.
from wad.drafting import drafted, draw_up, month_end
from wad.invoicing import record_payment
from wad.ksef import sending as ksef
from wad.models import (
    RYCZALT_RATE,
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Invoice,
    LoggedHours,
    Seller,
    TaxPayment,
    TaxReturn,
    TimeOff,
    TimeUnit,
    VatUeReturn,
)
from wad.nip import valid_nip

if TYPE_CHECKING:
    from django.contrib.auth.models import User


# The taxpayer, fictional but shaped as the documents need it. JPK_EWP asks who the taxpayer is
# as a person, and 0225 is a real code from the tax office enumeration its structure imports,
# where a made-up one would fail validation. A DRA asks who it is to ZUS: the PESEL opens with
# the date of birth, as a real one does, and its check digit holds, as the REGON's and the
# NIP's do. seed_dev's taxpayer has this NIP; each demo account's has one of its own
# (`random_nip`).
SELLER_NAME = "Sarniecki Software"
SELLER_NIP = "5206611611"
SELLER_KOD_URZEDU = "0225"
TAXPAYER = {
    "address": "ul. Krucza 149 lok. 7\n00-522 Warszawa",
    "country": "PL",
    "first_name": "Tomasz",
    "last_name": "Sarniecki",
    "date_of_birth": datetime.date(1985, 3, 14),
    "kod_urzedu": SELLER_KOD_URZEDU,
    # Where the taxpayer lives, which PIT-28 states: in Wrocław's Krzyki, which the tax
    # office above serves, away from the Warsaw address the invoices print. Each part as the home
    # address's lists offer it (wad/teryt.py).
    "residence_voivodeship": "dolnośląskie",
    "residence_county": "Wrocław",
    "residence_commune": "Wrocław",
    "residence_street": "Krzycka",
    "residence_building": "912",
    "residence_unit": "4",
    "residence_town": "Wrocław",
    "residence_postcode": "53-020",
    "pesel": "85031405712",
    "regon": "946102739",
    "short_name": "SARNIECKI SOFTWARE",
}

# The three digits between ZUS's constant and the NIP in a numer rachunku składkowego. ZUS
# allocates them and publishes no rule for them; every number seen carries 001, the specimen in
# ZUS's own template included.
ZUS_ALLOCATION = "001"

# The token the seller is given where KSeF is the fake, which takes any token.
FAKE_KSEF_TOKEN = "fake-ksef-token"  # noqa: S105

# The client: a Polish seller billing a Swiss one in CHF, which is what makes the register
# interesting, every payment landing at a rate of its own. For a third-country buyer FA(3) takes
# the identifier the buyer's own country issues, which for Switzerland is the UID.
CHF_CONTRACT_NAME = "Fennwerk"
CHF_BUYER_NAME = "Fennwerk AG"
CHF_BUYER_ADDRESS = "Förrlibuckstrasse 30\n8005 Zürich"
CHF_BUYER_COUNTRY = "CH"
CHF_BUYER_TAX_ID = "CHE-481.630.276"
CURRENCY = "CHF"
DAY_RATE = decimal.Decimal("400.00")
MAX_WORKING_DAYS = 216

# The second client: a business in another member state, billed in EUR by the hour for part of the
# history, which makes the seller one who files a VAT-UE for every month it bills it. Fictional, with
# a VAT number built as Germany's are, which the fake VIES answers valid. Its address is the
# account's login address, as the first client's is.
EU_CONTRACT_NAME = "Lindqvist"
EU_BUYER_NAME = "Lindqvist Datenwerk GmbH"
EU_BUYER_ADDRESS = "Oranienstraße 183\n10999 Berlin"
EU_BUYER_COUNTRY = "DE"
EU_BUYER_TAX_ID = "287463915"
EU_CURRENCY = "EUR"
HOUR_RATE = decimal.Decimal("90.00")
# The month of last year it started in, and the hours logged on each Tuesday since.
EU_STARTED = 7
EU_HOURS = decimal.Decimal(6)
TUESDAY = 1

VAT_NOTE = "Reverse charge - VAT not applicable in Poland."
IBAN = "PL53114020040000310256718493"
BIC = "BREXPLPW"

# How many days after its issue date an invoice is due, and how many days before that the money
# lands.
PAYMENT_DAYS = 30
PAID_BEFORE_DUE = 3

# How long after the month it bills an invoice is issued.
ISSUED_AFTER = datetime.timedelta(days=2)

# The weeks taken off each year, each named by a day in it and taken Monday to Friday. Ten,
# no two in a month, so a year of 261 weekdays stays inside the contract's cap, at it with this
# month's week left for the visitor to book.
WEEKS_OFF = ((1, 15), (2, 12), (4, 15), (5, 20), (6, 10), (7, 22), (8, 12), (9, 16), (10, 14), (12, 24))
WORKDAY_HOURS = 8
WORKDAYS = 5


@dataclasses.dataclass(frozen=True)
class Billed:
    """One month of the history: the day its invoice was issued, and the day it was paid, if that has come."""

    month: datetime.date
    issued_on: datetime.date
    paid_on: datetime.date | None


def settled_months(today: datetime.date) -> list[datetime.date]:
    """Every month of a history seeded today, oldest first: last year's, and this year's that are over."""
    return [
        *(datetime.date(today.year - 1, month, 1) for month in range(1, 13)),
        *(datetime.date(today.year, month, 1) for month in range(1, today.month)),
    ]


def twentieth_after(month: datetime.date) -> datetime.date:
    """The 20th of the month after this one, which is when both ZUS and the ryczałt fall due."""
    following = month.replace(day=1) + datetime.timedelta(days=32)

    return following.replace(day=20)


def paid_on(due: datetime.date) -> datetime.date:
    """The day the money landed for an invoice due on `due`: a few days inside its terms."""
    return due - datetime.timedelta(days=PAID_BEFORE_DUE)


def zus_account(nip: str) -> str:
    """A numer rachunku składkowego for a NIP, shaped the way ZUS issues them.

    ZUS's own constant, the three digits it allocates, and the payer's NIP, with the check
    digits computed over the lot - so the number passes the three checks the seller form
    makes of one. Nobody allocated this one: it is a seed, and ZUS is not asked.
    """
    body = nrb.ZUS_PREFIX + ZUS_ALLOCATION + nip

    return nrb.check_digits(body) + body


def random_nip() -> str:
    """A NIP of a demo account's own: random, and one the seller form takes.

    KSeF's test environment shows whoever logs in with a NIP everything filed under it, and
    refuses an invoice number already used under it, so no two demo accounts share one.
    """
    while True:
        nip = str(1_000_000_000 + secrets.randbelow(9_000_000_000))
        if valid_nip(nip):
            return nip


def history(today: datetime.date) -> list[Billed]:
    """The months a demo account is seeded with today, each issued two days after it ends and paid
    a few days inside its terms, where those days have come.

    Every month that is over but the latest. A month can be invoiced only from its last working
    day, so the latest month over is the only one a visitor can invoice for most of this one, and it
    is left for them. In January that is December, of last year.
    """
    billed = []
    for month in settled_months(today)[:-1]:
        issued_on = month_end(month.year, month.month) + ISSUED_AFTER
        paid = paid_on(issued_on + datetime.timedelta(days=PAYMENT_DAYS))
        billed.append(Billed(month=month, issued_on=issued_on, paid_on=paid if paid <= today else None))

    return billed


def eu_billed(today: datetime.date) -> list[Billed]:
    """The months the second client is billed for in a demo account seeded today: from July last
    year to the latest month over, last month included. Each is issued two days after it ends, but
    not after today, and paid a few days inside its terms, where that day has come."""
    started = datetime.date(today.year - 1, EU_STARTED, 1)
    billed = []
    for month in settled_months(today):
        if month < started:
            continue
        issued_on = min(month_end(month.year, month.month) + ISSUED_AFTER, today)
        paid = paid_on(issued_on + datetime.timedelta(days=PAYMENT_DAYS))
        billed.append(Billed(month=month, issued_on=issued_on, paid_on=paid if paid <= today else None))

    return billed


def keep_rates(today: datetime.date) -> bool:
    """Ask NBP for every rate a demo account seeded today converts at, so the demo keeps them,
    and for the rate the visitor's first invoice, last month's, converts at.

    An invoice's revenue converts at the rate before the last day of the month it bills, and a
    payment at the rate before the day it landed (`wad.invoicing`). On the demo `nbp.rate_before`
    keeps what it is answered (`NbpRate`), so the accounts seeded after this ask NBP nothing.

    Last month's rate is asked for last and may go unanswered: the seed does not need it, and an
    invoice issued without it gets its PLN figure once NBP answers. Returns whether it was kept.

    Raises nbp.RateUnavailableError at the first rate of the history NBP does not answer for, the
    rest being likely to fail alike.
    """
    for currency, months in ((CURRENCY, history(today)), (EU_CURRENCY, eu_billed(today))):
        for billed in months:
            nbp.rate_before(currency, month_end(billed.month.year, billed.month.month))
            if billed.paid_on is not None:
                nbp.rate_before(currency, billed.paid_on)

    last_month = settled_months(today)[-1]
    try:
        nbp.rate_before(CURRENCY, month_end(last_month.year, last_month.month))
    except nbp.RateUnavailableError:
        return False

    return True


class SeedError(Exception):
    """Raised when KSeF does not accept an invoice of the seeded history."""


def seed_account(user: User, data_key: bytes, today: datetime.date) -> None:
    """Give a demo account a year of history, which it starts with.

    The invoices run to the month before last (`history`), and whatever fell due on a 20th that
    has come is paid: ZUS for every month, last month's included, and the ryczałt on the revenue
    invoiced. Last month, not invoiced to the first client, owes ryczałt on the second's invoice
    alone. Last year's JPK_EWP is the visitor's to file, after invoicing December in January, and so
    is its PIT-28 until 30 April (`return_left_open`); after that, a correction of the return
    recorded as filed. Each month's VAT-UE for the second client is recorded as filed, but last
    month's until its 25th (`vat_ue_left_open`). This month is left open. The buyers' email is the
    account's own login address, the only one the demo mails, and the seller's KSeF token is the
    fake's, so both sending and emailing work at once.

    The rates are the caller's to have kept first (`keep_rates`), so an NBP that does not answer
    stops a sign-up before the account is made. Both are given the same `today`, so a sign-up that
    runs past midnight at the end of a month seeds the months whose rates were kept. The seed
    cannot run in one transaction, as sending to KSeF commits each step it takes, so a failure
    part way leaves what was written for the caller to delete with the account.

    Raises SeedError, or whatever sending raises.
    """
    seller = _seller(user, data_key, today)
    contract = _contract(user, seller, today)
    _weeks_off(contract, today)

    eu_contract = _eu_contract(user, seller, today)
    _hours(eu_contract, today)

    for each, months in ((contract, history(today)), (eu_contract, eu_billed(today))):
        for billed in months:
            record = _sent(each, billed)
            if billed.paid_on is not None:
                record_payment(record, billed.paid_on)

    pay_contributions(seller, today)
    # Before the ryczałt: half of what it pays is deducted from the month it was paid in.
    _settle_health(seller, today)
    pay_tax(seller, today)
    _file_return(seller, today)
    _file_vat_ue(seller, today)


def _seller(user: User, data_key: bytes, today: datetime.date) -> Seller:
    """The taxpayer, under a NIP of its own, in business from the start of last year on full
    contributions, registered for VAT-UE before the second client, with the fake's KSeF token."""
    nip = random_nip()
    seller = Seller.objects.create(
        user=user,
        name=SELLER_NAME,
        nip=nip,
        email=user.email,
        business_started_on=datetime.date(today.year - 1, 1, 1),
        # Every month from the start is kept here, the seeded history being made here.
        first_month=datetime.date(today.year - 1, 1, 1),
        taxes_enabled=True,
        vat_ue_registered_from=datetime.date(today.year - 1, EU_STARTED, 1),
        zus_account=zus_account(nip),
        **TAXPAYER,
    )
    keys.seal(seller, FAKE_KSEF_TOKEN, data_key)
    seller.save(update_fields=["ksef_token_sealed"])

    return seller


def _contract(user: User, seller: Seller, today: datetime.date) -> Contract:
    """The client and its contract, running from the start of last year to the end of this one."""
    buyer = Buyer.objects.create(
        user=user,
        name=CHF_BUYER_NAME,
        address=CHF_BUYER_ADDRESS,
        country=CHF_BUYER_COUNTRY,
        tax_id=CHF_BUYER_TAX_ID,
        email=user.email,
    )

    return Contract.objects.create(
        user=user,
        name=CHF_CONTRACT_NAME,
        seller=seller,
        buyer=buyer,
        max_working_days=MAX_WORKING_DAYS,
        working_hours_per_day=WORKDAY_HOURS,
        start_date=datetime.date(today.year - 1, 1, 1),
        end_date=datetime.date(today.year, 12, 31),
        rate=DAY_RATE,
        currency=CURRENCY,
        ryczalt_rate=RYCZALT_RATE,
    )


def _eu_contract(user: User, seller: Seller, today: datetime.date) -> Contract:
    """The second client and its contract, billed by the hour from July last year to the end of
    this one, with no cap."""
    buyer = Buyer.objects.create(
        user=user,
        name=EU_BUYER_NAME,
        address=EU_BUYER_ADDRESS,
        country=EU_BUYER_COUNTRY,
        tax_id=EU_BUYER_TAX_ID,
        email=user.email,
    )

    return Contract.objects.create(
        user=user,
        name=EU_CONTRACT_NAME,
        seller=seller,
        buyer=buyer,
        unit=TimeUnit.HOUR,
        max_working_days=None,
        working_hours_per_day=WORKDAY_HOURS,
        start_date=datetime.date(today.year - 1, EU_STARTED, 1),
        end_date=datetime.date(today.year, 12, 31),
        rate=HOUR_RATE,
        currency=EU_CURRENCY,
        ryczalt_rate=RYCZALT_RATE,
    )


def _hours(contract: Contract, today: datetime.date) -> None:
    """The hours logged on the second client: every Tuesday of the months it is billed for, but in
    a week booked off the first. None this month, which is the visitor's to log."""
    off = set(TimeOff.objects.filter(contract__seller=contract.seller).values_list("date", flat=True))
    day = contract.start_date + datetime.timedelta(days=(TUESDAY - contract.start_date.weekday()) % 7)
    logged = []
    while day < today.replace(day=1):
        if day not in off:
            logged.append(LoggedHours(contract=contract, date=day, hours=EU_HOURS))
        day += datetime.timedelta(days=7)

    LoggedHours.objects.bulk_create(logged)


def _weeks_off(contract: Contract, today: datetime.date) -> None:
    """The weeks off of both years, but none in this month, which is the visitor's to book."""
    for year in (today.year - 1, today.year):
        for month, day in WEEKS_OFF:
            if (year, month) == (today.year, today.month):
                continue

            named = datetime.date(year, month, day)
            monday = named - datetime.timedelta(days=named.weekday())
            TimeOff.objects.bulk_create(
                TimeOff(contract=contract, date=monday + datetime.timedelta(days=n), hours=WORKDAY_HOURS)
                for n in range(WORKDAYS)
            )


# What the seeded contracts' invoices bill, beside the month.
DESCRIPTION = "Software development services"


def _sent(contract: Contract, billed: Billed) -> Invoice:
    """A month drawn up as Create invoice draws it up, dated the day it was issued, and accepted by KSeF.

    Sent as Send sends it, then asked about as its page asks once it is back from sending.
    """
    fields, (first, *rest) = drafted(contract, billed.month)
    record = draw_up(
        contract,
        billed.month,
        {
            **fields,
            "issue_date": billed.issued_on,
            "due_date": billed.issued_on + datetime.timedelta(days=PAYMENT_DAYS),
            "account_holder": SELLER_NAME,
            "iban": IBAN,
            "bic": BIC,
            "vat_note": VAT_NOTE,
        },
        [first._replace(description=f"{DESCRIPTION} - {billed.month:%B %Y}"), *rest],
    )

    ksef.send(record, FAKE_KSEF_TOKEN)
    ksef.resolve(record, FAKE_KSEF_TOKEN)
    if record.state != Invoice.State.ACCEPTED:
        message = f"KSeF did not accept invoice {record.number}: {record.error or record.state}"
        raise SeedError(message)

    return record


def pay_contributions(seller: Seller, today: datetime.date) -> None:
    """ZUS for every month of last year and this one whose 20th has come: the DRA filed and the
    contributions paid that day, as the schedule states them.

    The date is the whole of what matters: art. 11 ust. 1 and ust. 1a are cash-basis, so
    December's payment lands in January and deducts in the year it was paid.

    Written in two passes because the health contribution, which the DRA declares and the payment
    carries, depends on what is already recorded.
    Art. 81 ust. 2f reads the band off revenue accumulated less social contributions paid, so
    the social half goes in first and the schedule is asked what band that leaves - which is how
    a taxpayer arrives at the figure too.

    A month whose total cannot be worked out, its year's wages or health bases not entered, is
    left as a taxpayer would leave it: neither declared nor paid.
    """
    years = (today.year - 1, today.year)
    declared = {}
    paid = {}
    for year in years:
        for month in obligations.schedule(seller, year, holidays=frozenset()).months:
            day = twentieth_after(month.date)
            if day > today or month.social is None or month.health is None:
                continue

            declared[month.date] = ContributionDeclaration.objects.create(seller=seller, month=month.date, filed_on=day)
            paid[month.date] = ContributionPayment.objects.create(
                seller=seller,
                covers=month.date,
                paid_on=day,
                social=month.social.insurances,
                funds=month.social.funds,
            )

    for year in years:
        for month in obligations.schedule(seller, year, holidays=frozenset()).months:
            recorded = paid.get(month.date)
            if recorded is None or month.health is None:
                continue

            recorded.health = month.health
            recorded.save(update_fields=["health"])
            declared[month.date].health = month.health
            declared[month.date].save(update_fields=["health"])


def pay_tax(seller: Seller, today: datetime.date) -> None:
    """The ryczałt each month of last year and this one owed, paid on its 20th where that has come.

    Taken from the schedule rather than from a figure of the seed's own, so what is recorded as
    paid is what the page says was due. A month with no revenue invoiced owes nothing, and so
    has nothing paid for it.
    """
    for year in (today.year - 1, today.year):
        for month in obligations.schedule(seller, year, holidays=frozenset()).months:
            day = twentieth_after(month.date)
            if not month.tax or day > today:
                continue

            TaxPayment.objects.create(seller=seller, covers=month.date, paid_on=day, amount=month.tax)


def _settle_health(seller: Seller, today: datetime.date) -> None:
    """Last year's rozliczenie składki zdrowotnej, paid on the day it falls due where that has come."""
    year = today.year - 1
    due = datetime.date(today.year, *obligations.SETTLEMENT_DUE)
    schedule = obligations.schedule(seller, year, holidays=frozenset(), today=today)
    if due > today or not schedule.settlement_payable:
        return

    ContributionPayment.objects.create(seller=seller, settles_year=year, paid_on=due, health=schedule.health_provision)


def return_left_open(today: datetime.date) -> bool:
    """Whether last year's PIT-28 is left for the visitor to produce and send: until its deadline.

    After it, a return left unfiled would be late on every page, so it is recorded as filed elsewhere
    (`_file_return`), and what the visitor can produce and send is a correction of it.
    """
    return today <= datetime.date(today.year, *obligations.RETURN_DUE)


def _file_return(seller: Seller, today: datetime.date) -> None:
    """Last year's PIT-28, recorded as filed elsewhere on the day filing opened, once its deadline
    has passed, and what it leaves to pay paid the same day (`pay_return`)."""
    if not return_left_open(today):
        opens = datetime.date(today.year, *obligations.RETURN_OPENS)
        TaxReturn.objects.create(seller=seller, year=today.year - 1, state=TaxReturn.State.FILED, filed_on=opens)
        pay_return(seller, today.year - 1, opens)


def pay_return(seller: Seller, year: int, paid_on: datetime.date) -> None:
    """What the year's filed PIT-28 leaves to pay, paid on `paid_on`, where it leaves anything:
    otherwise it would be late on every page once the deadline has passed."""
    deadlines = obligations.schedule(seller, year, holidays=frozenset()).deadlines
    due = next((each for each in deadlines if each.kind is obligations.DeadlineKind.RETURN_PAYMENT), None)
    if due is not None and due.amount is not None:
        TaxPayment.objects.create(seller=seller, settles_year=year, paid_on=paid_on, amount=due.amount)


def vat_ue_left_open(today: datetime.date) -> bool:
    """Whether last month's VAT-UE is left for the visitor to produce and send: until its 25th.

    After it, a return left unfiled would be late on every page, so it is recorded as filed elsewhere
    on the 20th (`_file_vat_ue`), as every earlier month's is.
    """
    return today.day <= vatue.DUE_DAY


def _file_vat_ue(seller: Seller, today: datetime.date) -> None:
    """Each month's VAT-UE for the second client, recorded as filed elsewhere on the 20th of the
    month after, with the rows the month comes to; last month's only once its 25th has passed."""
    months = eu_billed(today)
    if months and vat_ue_left_open(today):
        months = months[:-1]

    for billed in months:
        month = billed.month
        VatUeReturn.objects.create(
            seller=seller,
            year=month.year,
            month=month.month,
            state=VatUeReturn.State.FILED,
            filed_on=twentieth_after(month),
            rows=vatue.stored(vatue.month(seller, month.year, month.month).rows),
        )
