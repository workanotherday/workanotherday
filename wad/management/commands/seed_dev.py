"""Development data: accounts of every kind, one with two years behind it, so every page has something on it.

The point of seeding more than a login is that most of what this application does only appears
once there is a history to show. A register needs issued invoices with PLN figures on them, the
schedule of what falls due needs contributions and payments recorded against months, and the
annual pages need a year that is over. All of that is created here rather than clicked in.

**Documents are stored through the same helpers the endpoints use**, so what is seeded is data
the application could have produced: numbering, the period a month bills, the copied parties and
the NBP conversion are not reimplemented here. The same reason `wad/tests/factories.py` does it.

Two things are written afterwards rather than through a form. Issue dates, because the form
requires an invoice to be dated the day it is sent, and a seeded history has to be dated when it
happened; and the state, because issuing is either a KSeF verdict or the owner's own act, and
neither is available to a command.

With KSeF and the JPK gateway behind the fakes (WAD_FAKE_SUBMISSIONS), documents are also
sent to them as Send sends one, so the states only a service's answer puts a document in are
there too: an invoice and a JPK_EWP each refused, and each still being processed, and a VAT-UE
filed. The fakes hold
them as they hold anything they are sent, so the ones in flight are settled from /fake/. Every
date is read off the business clock (wad/fakes/clock.py), so an instance started on
WAD_FAKE_TODAY has its history dated around that day.

Beside that account are the others a page can be looked at from: a second user, whose records
the first must never see, established outside Poland so it is offered none of the tax pages; an
account with nothing in it yet; one that logs in with a second factor; an invitation not yet
taken up, to sign up with; and one that expired. Every account logs in with the same password.

The add-ons add their own to the dev user (`addons.Addon.seed`).

And five accounts with no seller yet, each a business run elsewhere that joins Work Another Day
mid-year (wad/fakes/elsewhere.py). With the fakes on, each gets its
history, dated around the seed's day, which /fake/ shows it, and the invoices its other tool sent
to KSeF are sent into the fake KSeF under it.
"""

from __future__ import annotations

import calendar
import contextlib
import datetime
import decimal
import hashlib
import time
from typing import TYPE_CHECKING

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.utils import encrypt
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.http import QueryDict

from wad import (
    addons,
    ewidencja,
    jpk,
    keys,
    nbp,
    obligations,
    purchase_import,
    purchases,
    seeding,
    vat,
    vat_payments,
    vatue,
)
from wad.accounts import delete_fakes
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.documents import printable
from wad.drafting import DOMESTIC_CURRENCY, DraftLine, drafted, draw_up
from wad.edeklaracje import sending as edeklaracje
from wad.fakes import clock as fake_clock
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.fakes import elsewhere as fake_elsewhere
from wad.fakes import fa3 as fake_fa3
from wad.fakes import gateway as fake_gateway
from wad.fakes import ksef as fake_ksef
from wad.invoicing import InvoiceInputError, fill_gaps, record_payment
from wad.jpk_gateway import sending as gateway
from wad.ksef import sending as ksef
from wad.management.commands.invite import invite_locally
from wad.models import (
    INVITE_LIFETIME,
    POLAND,
    RYCZALT_RATE,
    ApiToken,
    Buyer,
    CalendarToken,
    Contract,
    Delivery,
    Filing,
    Invite,
    Invoice,
    LineUnit,
    LoggedHours,
    Purchase,
    Seller,
    TaxReturn,
    TimeOff,
    TimeUnit,
    VatReturn,
    VatUeReturn,
    generate_calendar_token,
    hash_token,
)
from wad.seeding import (
    BIC,
    CHF_BUYER_ADDRESS,
    CHF_BUYER_COUNTRY,
    CHF_BUYER_NAME,
    CHF_BUYER_TAX_ID,
    CHF_CONTRACT_NAME,
    CURRENCY,
    DAY_RATE,
    FAKE_KSEF_TOKEN,
    IBAN,
    MAX_WORKING_DAYS,
    PAYMENT_DAYS,
    SELLER_KOD_URZEDU,
    SELLER_NAME,
    TAXPAYER,
    VAT_NOTE,
)

# Seeding through what the pages store with is what keeps seeded documents indistinguishable
# from documents somebody drew up. The correction's is private, belonging to its form's endpoint.
from wad.views import _store_correction, _store_vat_ue

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

D = decimal.Decimal

USERNAME = "dev"
EMAIL = "dev@example.com"
# Dev-only credentials, public knowledge: the command refuses to run outside a local instance. The same
# string is every account's password and the dev user's MCP token.
PASSWORD = "dev"  # noqa: S105
MCP_TOKEN = PASSWORD
# What the seeded API tokens are listed as on Settings.
SEEDED_TOKEN_NAME = "Development"  # noqa: S105
CONTRACT_NAME = "Glarnis Logistik"
CONTRACT_DAY_RATE = D("700.00")
CONTRACT_CURRENCY = "EUR"

# The parties of that first contract, which is kept for its calendar: worked from
# Denmark for a client in Switzerland, so the two countries' holidays differ.
CALENDAR_SELLER_NAME = "Egemarsk Consulting"
CALENDAR_SELLER_ADDRESS = "Vesterbrogade 932\n1620 København V"
CALENDAR_BUYER_ADDRESS = "Hohlstrasse 216\n8004 Zürich"

# A second contract routed through KSeF, under the taxpayer of wad/seeding.py. The seller is
# established in Poland and the buyer in another member state, so its sales are on the VAT-UE.
KSEF_CONTRACT_NAME = "Kernfeld Systeme"
BUYER_NAME = "Kernfeld Systeme GmbH"
BUYER_ADDRESS = "Ritterstraße 12\n10969 Berlin"
BUYER_COUNTRY = "DE"
BUYER_TAX_ID = "253821484"

SELLER_EMAIL = "billing@example.com"

CHF_BUYER_EMAIL = "invoices@example.net"

# A fourth contract, with the same client, tracked and billed in hours.
HOURLY_CONTRACT_NAME = "Fennwerk support"
HOURLY_RATE = D("95.00")
HOURLY_CAP = 120
# The hours logged on each day of the week, Monday first, and on the first Saturday of a month.
HOURS_BY_WEEKDAY = (D(8), D(8), D("7.5"), D(8), D(6), D(0), D(0))
SATURDAY = 5
FIRST_SATURDAY_HOURS = D(3)

# The contract whose time is not tracked, billed the same fees each month.
UNTRACKED_CONTRACT_NAME = "Fennwerk hosting"
UNTRACKED_FEE = D("1200.00")
UNTRACKED_BACKUP_FEE = D("45.00")

# What the KSeF contract bills at, which is the one whose invoice is left a draft.
KSEF_CURRENCY = "EUR"
KSEF_DAY_RATE = D("800.00")
DESCRIPTION = "Software development services"

# Days billed per calendar month, written down rather than derived: what a month bills is what
# was worked, and a seed that computed it from the working-day calendar would only be able to
# produce full months.
BILLED_DAYS = (20, 19, 21, 18, 20, 21, 12, 22, 20, 21, 20, 15)

# Days off, as month-and-day pairs, so both years get the same shape and neither is empty.
# A short day among them, because the calendar takes hours rather than whole days.
TIME_OFF = ((7, 21, 8), (7, 22, 8), (7, 23, 8), (7, 24, 8), (7, 25, 8), (10, 31, 4), (12, 23, 8), (12, 24, 8))

# A second taxpayer, and the one the contribution side is worth looking at. The first is on
# full contributions from the year before last, which states one figure every month and
# exercises none of the sequence; this one started its business last month having elected both
# reliefs, so its months run through ulga na start, then the preferential base, then full
# contributions - and the first six owe the health contribution and nothing else.
RELIEF_SELLER_NAME = "Modrzewiak IT"
RELIEF_SELLER_ADDRESS = "ul. Borowska 921 lok. 4\n50-558 Wrocław"
RELIEF_SELLER_NIP = "6701216581"
RELIEF_SELLER_FIRST_NAME = "Karolina"
RELIEF_SELLER_LAST_NAME = "Modrzewiak"
RELIEF_SELLER_BORN = datetime.date(1990, 6, 2)
RELIEF_SELLER_PESEL = "90060203844"
RELIEF_SELLER_REGON = "942756384"
RELIEF_SELLER_SHORT_NAME = "MODRZEWIAK IT"
RELIEF_SELLER_EMAIL = "karolina@example.com"

# Its contract: a year from the day the business started, rather than a calendar year.
RELIEF_CONTRACT_NAME = "Alderpine Analytics"
RELIEF_CONTRACT_MONTHS = 12
RELIEF_BUYER_NAME = "Alderpine Analytics Inc."
RELIEF_BUYER_ADDRESS = "9120 Harbor Avenue\nSeattle, WA 98126"
RELIEF_BUYER_COUNTRY = "US"
RELIEF_BUYER_TAX_ID = "89-4170263"
RELIEF_BUYER_EMAIL = "ap@example.com"
RELIEF_DAY_RATE = D("620.00")
RELIEF_CURRENCY = "USD"

# A third taxpayer, an active VAT payer since the month before last. It pays a supplier in the EU,
# whose VAT it deducts, and one in the US, whose VAT it does not, at the start of every month, and
# bills a client in Poland. Its first month's JPK_V7M is filed and its VAT paid, and last month's is open.
VAT_SELLER_NAME = "Lipowa Software"
VAT_SELLER = {
    "address": "al. Lipowa 208 lok. 3\n53-124 Wrocław",
    "country": "PL",
    "nip": "6771925897",
    "email": "lipowa@example.com",
    "first_name": "Tomasz",
    "last_name": "Lipowy",
    "date_of_birth": datetime.date(1988, 3, 14),
    "kod_urzedu": SELLER_KOD_URZEDU,
    "pesel": "88031462039",
    "regon": "983641976",
    "short_name": "LIPOWA SOFTWARE",
    "zus_account": seeding.zus_account("6771925897"),
    "taxes_enabled": True,
    "ulga_na_start": True,
}
VAT_PURCHASES = (
    {
        "supplier_name": "Fennmark Hosting GmbH",
        "supplier_country": "DE",
        "supplier_vat_number": "298471563",
        "description": "Server",
        "amount": "49.00",
        "currency": "EUR",
        "deduct": "yes",
    },
    {
        "supplier_name": "Cloudalder Inc.",
        "supplier_country": "US",
        "description": "Photo storage",
        "amount": "24.00",
        "currency": "USD",
        "deduct": "no",
    },
)
# What it bought in Poland last month, outside KSeF: rent deducted in full, fuel for a car it also uses privately,
# and a laptop. Each with the day of the month it was invoiced on.
VAT_POLISH_PURCHASES = (
    (
        5,
        {
            "supplier_name": "Biuro Jesionowe sp. z o.o.",
            "supplier_vat_number": "8804178410",
            "description": "Office rent",
            "net": "800.00",
            "vat_charged": "184.00",
            "amount": "984.00",
        },
    ),
    (
        12,
        {
            "supplier_name": "Stacja Wierzbowa sp. z o.o.",
            "supplier_vat_number": "9308073504",
            "description": "Fuel",
            "net": "250.00",
            "vat_charged": "57.50",
            "amount": "307.50",
            "deduct": "half",
        },
    ),
    (
        18,
        {
            "supplier_name": "Komputery Dębowe sp. z o.o.",
            "supplier_vat_number": "6701216581",
            "description": "Laptop",
            "net": "6000.00",
            "vat_charged": "1380.00",
            "amount": "7380.00",
            "fixed_asset": "1",
        },
    ),
)
# With the fakes on, the supplier whose invoice is imported from the fake KSeF and still to be answered.
VAT_KSEF_SUPPLIER = fake_fa3.Business(
    "Telefony Bukowe sp. z o.o.", POLAND, "1234563218", "ul. Bukowa 517, 53-120 Wrocław"
)
# The day of the month both suppliers abroad invoice and are paid on.
VAT_PURCHASES_DAY = 3

# The client in Poland each of those two bills a monthly fee: the one with the reliefs exempt from VAT, the
# active VAT payer with 23% on top. The fee keeps a business started in December, whose limit is the
# lowest (art. 113 ust. 9 of the VAT act), under it.
RELIEF_DOMESTIC_BUYER = {
    "name": "Jaworzyn Logistyka sp. z o.o.",
    "address": "ul. Jaworowa 614\n53-122 Wrocław",
    "tax_id": "8804178410",
}
VAT_DOMESTIC_BUYER = {
    "name": "Klonowiec Studio sp. z o.o.",
    "address": "ul. Klonowa 731\n50-300 Wrocław",
    "tax_id": "9308073504",
}
DOMESTIC_FEE = D("15000.00")

# How long before the seed's day the VAT payer's latest purchase is invoiced.
LATEST_INVOICED_AGO = datetime.timedelta(days=3)

# A KSeF token is issued for one NIP in one KSeF, so both come from the environment: a
# hardcoded pair would authenticate as nobody. Generate them in the sandbox the seeded seller
# issues in and export them together.
SELLER_NIP = settings.KSEF_DEV_NIP or seeding.SELLER_NIP
SELLER_KSEF_TOKEN = settings.KSEF_DEV_TOKEN

# Stood in for rather than fetched: a UPO is a signed document the tax office produces, and
# nothing here is filing anything with anybody.
SEEDED_UPO = "<Potwierdzenie>Seeded development receipt, not a UPO.</Potwierdzenie>"
SEEDED_REFERENCE = "5eeded00000000000000b0dedeadbe0f"

# A second account, an ordinary user rather than staff. Its taxpayer is established in the
# Netherlands, which is the account the tax pages are not for: no PLN figures, no register, no
# Taxes in the sidebar. Its MCP token is its own, so what MCP answers can be compared between
# the two.
ABROAD_USERNAME = "nl"
ABROAD_EMAIL = "nl@example.com"
ABROAD_MCP_TOKEN = "nl"  # noqa: S105
ABROAD_SELLER_NAME = "Veldhoorn Consulting"
ABROAD_SELLER_ADDRESS = "Keizersgracht 100\n1015 AA Amsterdam"
ABROAD_SELLER_TAX_IDS = "VAT NL856124734B01"
ABROAD_SELLER_EMAIL = "invoices@example.org"
ABROAD_IBAN = "NL16ABNA0583914276"
ABROAD_BIC = "ABNANL2A"
ABROAD_VAT_NOTE = "Reverse charge: VAT to be accounted for by the recipient, art. 196 Directive 2006/112/EC."
ABROAD_CURRENCY = "EUR"
ABROAD_DAY_RATE = D("650.00")

# Its contracts: one that ran for part of last year and is over, and one running now whose
# latest month is drawn up and not yet issued. Their VAT numbers are kept without the country
# prefix, as the buyer's form asks, the document writing it in front.
ENDED_CONTRACT_NAME = "Meersloot NV"
ENDED_BUYER_ADDRESS = "Meir 1\n2000 Antwerpen"
ENDED_BUYER_COUNTRY = "BE"
ENDED_BUYER_TAX_ID = "0123456749"
RUNNING_CONTRACT_NAME = "Heidefenn GmbH"
RUNNING_BUYER_ADDRESS = "Hafenstrasse 5\n20457 Hamburg"
RUNNING_BUYER_COUNTRY = "DE"
RUNNING_BUYER_TAX_ID = "276391546"

# An account just signed up, with nothing in it: every list as a first visit finds it.
EMPTY_USERNAME = "new"
EMPTY_EMAIL = "new@example.com"

# An address invited and not yet signed up. A fresh link is made on every run, the token
# behind the last one being kept nowhere.
INVITED_EMAIL = "invited@example.com"

# An account that logs in with a second factor. The authenticator app's secret is fixed, so
# `oathtool --totp -b` gives the code the app would, and so is what its recovery codes are
# made from, so they are the same on every run.
TWO_FACTOR_USERNAME = "twofactor"
TWO_FACTOR_EMAIL = "twofactor@example.com"
TOTP_SECRET = "WADSEEDTWOFACTORWADSEEDTWOFACTOR"  # noqa: S105
RECOVERY_CODES_SEED = "seed_dev recovery codes"

# An invitation that ran out before it was taken up. Its token is fixed, so its link is the
# same on every instance.
EXPIRED_INVITE_EMAIL = "expired@example.com"
EXPIRED_INVITE_TOKEN = "seeded-expired-invitation"  # noqa: S105

# How many months before the KSeF contract's draft the invoices sent to the fake KSeF bill,
# and what it answers each with: one still being processed, and one refused.
SENT_TO_KSEF = ((1, fake_ksef.Outcome.PROCESS), (2, fake_ksef.Outcome.REFUSE))

# How many months before the KSeF contract's draft the invoice issued outside KSeF bills, the month
# whose VAT-UE is filed: the one before those sent to KSeF.
VAT_UE_MONTHS_BEFORE = 3

# How many passes in a row may fill no PLN figure before NBP is taken to be out of reach: one
# failed request ends a pass, and NBP fails one now and then while it is up. Each pass that fills
# nothing waits this many seconds longer before the next, so the three do not fall within one
# short outage.
RATE_PASSES_IN_VAIN = 3
RATE_PAUSE_SECONDS = 2

# The months a joining account's history is made for: a seed day in them leaves enough months before
# it, April's DRA with its annual settlement included.
JOINING_MONTHS = range(6, 13)

# The przychód a JPK_EWP is authorised with: that of the year two before the one it is sent in,
# when the seeded business had not started, so it filed no return for it.
AUTHORISING_REVENUE = D(0)


def _months_after(day: datetime.date, months: int) -> datetime.date:
    """The same day of the month `months` later, which is where a term of that length ends."""
    total = day.month - 1 + months

    return day.replace(year=day.year + total // 12, month=total % 12 + 1)


@contextlib.contextmanager
def _accepting() -> Generator[fake_ksef.Ksef]:
    """The fake KSeF, accepting what it is sent meanwhile whatever /fake/ chose for it to answer next."""
    fake = fake_ksef.Ksef(settings.FAKES_DB_PATH)
    chosen = fake.next()
    fake.answer_next(fake_ksef.Outcome.ACCEPT)
    try:
        yield fake
    finally:
        fake.answer_next(chosen.outcome, chosen.reason)


class Command(BaseCommand):
    help = "Seed a development user, contracts, and a history of invoices, payments and filings."

    def handle(self, *args: str, **options: str | int | bool | None) -> None:  # noqa: ARG002
        if not settings.LOCAL:
            raise CommandError(
                "seed_dev only runs on a local instance (WAD_DEBUG=1 or WAD_LOCAL=1): it creates a well-known "
                "password and token."
            )

        self.today = today_in_poland()
        if settings.FAKE_CLOCK:
            fake_clock.carry_contribution_bases()
        # The last year that is over, and this one as far as it has got. One gives complete
        # annual pages, the other a year still moving.
        self.last_year = self.today.year - 1

        user = self._account(USERNAME, EMAIL, staff=True, mcp_token=MCP_TOKEN)
        # Opened as logging in opens it, so the key a token was sealed under on an earlier run
        # is the one this run seals under: the dev user's password is the same every time.
        data_key = keys.unlock(user, PASSWORD)
        # On a first run into a database, whatever the fakes hold was sent from an earlier one:
        # deleting a database leaves its fakes beside it.
        first_run = not Seller.objects.filter(user=user, name=SELLER_NAME).exists()
        seller = self._seller(user, data_key)
        relief_seller = self._relief_seller(user)
        contracts = self._contracts(user, seller)
        contracts["relief"] = self._relief_contract(user, relief_seller)

        self._time_off(contracts)
        # After the days off, which neither a contract in hours nor one not tracked has.
        contracts["hourly"] = self._hourly_contract(user, seller)
        contracts["untracked"] = self._untracked_contract(user, seller)
        invoices = self._history(contracts["chf"])
        self._drafts(contracts["ksef"])
        eu_invoice = self._eu_invoice(contracts["ksef"])
        if eu_invoice is not None:
            invoices.append(eu_invoice)
        # Until the tax records are written, invoices can still be added and the history's figures
        # filled in for them, a run cut short before then included.
        taxes_recorded = seller.contribution_payments.exists() or seller.tax_payments.exists()
        if not taxes_recorded:
            self._hourly_invoice(contracts["hourly"])
            self._untracked_invoices(contracts["untracked"])
        self._deliveries(invoices)
        unfilled = 0
        if not taxes_recorded:
            unfilled = self._fill_rates(seller)
        self._contributions(seller)
        self._tax_payments(seller)
        self._returns(seller)
        self._filing(seller)
        if settings.FAKE_SUBMISSIONS:
            self._sent_to_ksef(contracts["ksef"], data_key, first_run=first_run)
            self._sent_to_gateway(seller, first_run=first_run)
        if eu_invoice is not None:
            self._vat_ue(seller, eu_invoice.period_start, first_run=first_run)
        # After the history, whose invoices then have the first numbers of their months.
        self._relief_invoice(relief_seller, data_key)
        self._vat_seller(user, data_key)
        self._calendar_subscription(user)
        for addon in addons.installed():
            addon.seed(user, seller, self.today)

        abroad = self._account(ABROAD_USERNAME, ABROAD_EMAIL, staff=False, mcp_token=ABROAD_MCP_TOKEN)
        self._abroad(abroad)
        self._account(EMPTY_USERNAME, EMPTY_EMAIL, staff=False, mcp_token="")
        self._joining()
        self._two_factor()
        self._invite()
        self._expired_invite()

        self._warnings(seller, contracts["ksef"], unfilled=unfilled)

    def _account(self, username: str, email: str, *, staff: bool, mcp_token: str) -> User:
        """A user logging in with a confirmed address and the password, and reaching MCP with a token if given one.

        The token reads and changes records, so every tool can be tried locally.
        """
        user, _ = User.objects.get_or_create(username=username)
        user.is_staff = staff
        user.email = email
        user.set_password(PASSWORD)
        user.save()

        EmailAddress.objects.update_or_create(user=user, email=email, defaults={"primary": True, "verified": True})
        if mcp_token:
            ApiToken.objects.update_or_create(
                token_hash=hash_token(mcp_token),
                defaults={"user": user, "name": SEEDED_TOKEN_NAME, "can_write": True},
            )

        return user

    def _seller(self, user: User, data_key: bytes) -> Seller:
        """The taxpayer, with everything a JPK_EWP and an emailed invoice need of it.

        The NIP and token are updated rather than only defaulted, so exporting a token and
        seeding again is enough to point the seller at a sandbox it can reach. The token is
        sealed under the dev user's data key, as the seller form seals one.

        A token nobody exported this time is left as it was found. Seeding is run over and
        over while working, and a seed that quietly revoked the sandbox credential would cost
        a trip to KSeF to generate another. With the fakes on, a seller that has none gets the
        fake's, KSeF being the fake whatever environment is named; one it already has is kept
        for when the fakes are off again.
        """
        seller, _ = Seller.objects.update_or_create(
            user=user,
            name=SELLER_NAME,
            defaults={
                **TAXPAYER,
                "nip": SELLER_NIP,
                "email": SELLER_EMAIL,
                "zus_account": seeding.zus_account(SELLER_NIP),
                # The year before the seeded history, so every year it covers runs from January
                # and the schedule is the twelve-month one the pages are worth looking at.
                "business_started_on": datetime.date(self.last_year, 1, 1),
                "first_month": datetime.date(self.last_year, 1, 1),
                "taxes_enabled": True,
                # Before the first service to Kernfeld Systeme, whose contract starts with the year.
                "vat_ue_registered_from": datetime.date(self.today.year, 1, 1),
            },
        )

        token = SELLER_KSEF_TOKEN or (
            FAKE_KSEF_TOKEN if settings.FAKE_SUBMISSIONS and not seller.ksef_token_sealed else ""
        )
        if token:
            keys.seal(seller, token, data_key)
            seller.save(update_fields=["ksef_token_sealed"])

        return seller

    def _relief_seller(self, user: User) -> Seller:
        """A taxpayer partway through the reliefs, which is the sequence nobody types in.

        Started on the first of last month, so wherever the calendar has got to the six ulga
        months are the ones being looked at: they owe the health contribution and no social
        one at all, and the preferential base follows them, and full contributions follow
        that. Chorobowe is elected, so the voluntary contribution is charged too, and the
        wypadkowe rate is left at the one a payer reporting at most nine insured pays.

        Last month rather than this one so that one month is over and nothing records its DRA
        as filed: it is the month whose DRA the page offers as a file, whatever day the seed
        is first run on. A later run keeps the start, as the first month is invoiced.
        """
        seeded = Seller.objects.filter(user=user, name=RELIEF_SELLER_NAME).first()
        last_month = (self.today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        started = (seeded and seeded.business_started_on) or last_month

        seller, _ = Seller.objects.update_or_create(
            user=user,
            name=RELIEF_SELLER_NAME,
            defaults={
                "address": RELIEF_SELLER_ADDRESS,
                "country": "PL",
                "nip": RELIEF_SELLER_NIP,
                "email": RELIEF_SELLER_EMAIL,
                "first_name": RELIEF_SELLER_FIRST_NAME,
                "last_name": RELIEF_SELLER_LAST_NAME,
                "date_of_birth": RELIEF_SELLER_BORN,
                "kod_urzedu": SELLER_KOD_URZEDU,
                "pesel": RELIEF_SELLER_PESEL,
                "regon": RELIEF_SELLER_REGON,
                "short_name": RELIEF_SELLER_SHORT_NAME,
                "business_started_on": started,
                "first_month": started,
                "taxes_enabled": True,
                "zus_account": seeding.zus_account(RELIEF_SELLER_NIP),
                "ulga_na_start": True,
                "preferential_contributions": True,
                "chorobowe": True,
            },
        )

        return seller

    def _vat_seller(self, user: User, data_key: bytes) -> None:
        """An active VAT payer with two months of purchases and of a client in Poland: the first month's
        invoice paid, its JPK_V7M filed and its VAT paid on the 20th, and last month's invoice waiting
        to be paid and its JPK_V7M to produce, with purchases in Poland too. The latest purchase from
        abroad, billed for a month ahead, misses its payment date.

        Its ZUS and ryczałt are paid for each month whose 20th has come. All of it or nothing is kept, so a run cut
        short, or one NBP had no rate for, leaves it to the next.
        """
        if Seller.objects.filter(user=user, name=VAT_SELLER_NAME).exists():
            return

        last_month = (self.today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        registered = (last_month - datetime.timedelta(days=1)).replace(day=1)
        settled_on = seeding.twentieth_after(registered)
        with transaction.atomic():
            seller = Seller.objects.create(
                user=user,
                name=VAT_SELLER_NAME,
                **VAT_SELLER,
                business_started_on=registered,
                first_month=registered,
                vat_registered_from=registered,
            )
            self._fake_token(seller, data_key)
            contract = self._domestic_contract(seller, VAT_DOMESTIC_BUYER, registered)
            record = self._domestic_invoice(contract, registered)
            record_payment(record, self._paid_on(record))
            self._domestic_invoice(contract, last_month)
            self._contributions(seller)
            self._tax_payments(seller)
            for month in (registered, last_month):
                for sent in VAT_PURCHASES:
                    self._month_purchase(seller, month, sent)
            for day, bought in VAT_POLISH_PURCHASES:
                invoiced = last_month.replace(day=day)
                self._purchase(
                    seller,
                    {"deduct": "yes", **bought, "supplier_country": POLAND, "currency": nbp.PLN},
                    number=f"FV/{invoiced:%Y/%m/%d}",
                    invoice_date=invoiced,
                    service_end=invoiced,
                )

            refused = vat.produce(
                seller,
                registered.year,
                registered.month,
                drawn_beside="",
                complete=True,
                produced_at=datetime.datetime.combine(settled_on, datetime.time(12, 0), tzinfo=POLAND_TZ),
            )
            if refused:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING(f"  No {VAT_SELLER_NAME}: {refused}"))
                return

            seller.vat_returns.update(
                state=VatReturn.State.FILED,
                filed_on=settled_on,
                upo=SEEDED_UPO,
            )
            owed = vat_payments.year_owed(seller, registered.year, frozenset(), self.today, numbers=[registered.month])
            vat_payments.record(seller, owed[registered.month], settled_on.isoformat())

            invoiced = self.today - LATEST_INVOICED_AGO
            self._purchase(
                seller,
                VAT_PURCHASES[1],
                number=f"US-{invoiced:%Y%m%d}",
                invoice_date=invoiced,
                service_end=invoiced + datetime.timedelta(days=29),
            )

        if settings.FAKE_SUBMISSIONS:
            self._import_purchase(seller, invoiced)

    def _import_purchase(self, seller: Seller, issued: datetime.date) -> None:
        """A supplier's invoice, sent to the fake KSeF and imported, with its VAT still to be decided on. One
        the fake holds from an earlier database seeded the same day is not sent again."""
        number = f"FV/{issued:%Y/%m/%d}"
        xml = fake_fa3.invoice(
            number,
            issued=issued,
            period=None,
            seller=VAT_KSEF_SUPPLIER,
            buyer=fake_fa3.Business(seller.name, POLAND, seller.nip, seller.address),
            currency=nbp.PLN,
            price="65.00",
            service="Phone",
        )
        with _accepting() as fake:
            sent = {(held.nip, held.number) for held in fake.invoices(seller.user_id)}
            if (VAT_KSEF_SUPPLIER.tax_id, number) not in sent:
                fake_fa3.issued_elsewhere(fake, seller.user_id, xml, nip=VAT_KSEF_SUPPLIER.tax_id)
            purchase_import.import_from_ksef(seller, FAKE_KSEF_TOKEN, self.today.year)

    def _month_purchase(self, seller: Seller, month: datetime.date, sent: dict[str, str]) -> None:
        """One supplier's invoice for a month, paid in advance."""
        paid_on = month.replace(day=VAT_PURCHASES_DAY)
        self._purchase(
            seller,
            sent,
            number=f"{sent['supplier_country']}-{month:%Y%m}",
            invoice_date=paid_on,
            service_end=month.replace(day=calendar.monthrange(month.year, month.month)[1]),
            paid_on=paid_on,
        )

    def _purchase(  # noqa: PLR0913
        self,
        seller: Seller,
        sent: dict[str, str],
        *,
        number: str,
        invoice_date: datetime.date,
        service_end: datetime.date,
        paid_on: datetime.date | None = None,
    ) -> None:
        """A supplier's invoice, kept as Add purchase keeps it. The one whose VAT is deducted has its
        PDF."""
        fields, errors = purchases.submitted(
            seller,
            {
                **sent,
                "invoice_number": number,
                "invoice_date": invoice_date.isoformat(),
                "paid_on": paid_on.isoformat() if paid_on else "",
                "service_end": service_end.isoformat(),
            },
        )
        if errors:
            message = f"Purchase {number}: {errors}"
            raise CommandError(message)

        purchase = Purchase(seller=seller)
        purchases.store(purchase, fields)
        purchases.record_pln(purchase)
        if purchase.deduct:
            text = f"{purchase.supplier_name}, invoice {number}, {purchase.currency} {purchase.amount}"
            purchases.keep_pdf(purchase, f"{number}.pdf", printable(f"<p>{text}</p>").write_pdf())

    def _relief_contract(self, user: User, seller: Seller) -> Contract:
        """What that taxpayer bills abroad, from the day the business started for a year.

        No invoices on it, so there is a contract whose first invoice is still to create.
        """
        buyer, _ = Buyer.objects.update_or_create(
            user=user,
            name=RELIEF_BUYER_NAME,
            defaults={
                "address": RELIEF_BUYER_ADDRESS,
                "country": RELIEF_BUYER_COUNTRY,
                "tax_id": RELIEF_BUYER_TAX_ID,
                "email": RELIEF_BUYER_EMAIL,
            },
        )

        started = seller.business_started_on or self.today.replace(day=1)
        contract, _ = Contract.objects.update_or_create(
            user=user,
            name=RELIEF_CONTRACT_NAME,
            defaults={
                "max_working_days": MAX_WORKING_DAYS,
                "working_hours_per_day": 8,
                "start_date": started,
                "end_date": _months_after(started, RELIEF_CONTRACT_MONTHS),
                "seller": seller,
                "buyer": buyer,
                "rate": RELIEF_DAY_RATE,
                "currency": RELIEF_CURRENCY,
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        return contract

    def _relief_invoice(self, seller: Seller, data_key: bytes) -> None:
        """That taxpayer's client in Poland, billed exempt from VAT for its first month and waiting to be
        paid, so its year has sales under the exemption's limit."""
        self._fake_token(seller, data_key)
        started = seller.business_started_on or self.today.replace(day=1)
        contract = self._domestic_contract(seller, RELIEF_DOMESTIC_BUYER, started)
        if not contract.invoices.exists():
            self._domestic_invoice(contract, contract.start_date)

    @staticmethod
    def _fake_token(seller: Seller, data_key: bytes) -> None:
        """With the fakes on, the fake KSeF's token for a seller that has none."""
        if settings.FAKE_SUBMISSIONS and not seller.ksef_token_sealed:
            keys.seal(seller, FAKE_KSEF_TOKEN, data_key)
            seller.save(update_fields=["ksef_token_sealed"])

    @staticmethod
    def _domestic_contract(seller: Seller, buyer: dict[str, str], start: datetime.date) -> Contract:
        """A year's contract with a business in Poland, its time not tracked, named after it."""
        client, _ = Buyer.objects.get_or_create(
            user=seller.user, name=buyer["name"], defaults={**buyer, "country": POLAND, "email": "ap@example.com"}
        )
        contract, _ = Contract.objects.get_or_create(
            user=seller.user,
            name=buyer["name"],
            defaults={
                "unit": TimeUnit.NONE,
                "start_date": start,
                "end_date": _months_after(start, 12) - datetime.timedelta(days=1),
                "seller": seller,
                "buyer": client,
                "currency": DOMESTIC_CURRENCY,
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        return contract

    def _domestic_invoice(self, contract: Contract, month: datetime.date) -> Invoice:
        """A month of that contract, issued by hand as the history's are."""
        fields, _ = drafted(contract, month)
        details = {"account_holder": contract.seller.name, "iban": IBAN, "bic": BIC}

        lines = [DraftLine(DESCRIPTION, D(1), DOMESTIC_FEE, LineUnit.MONTH)]

        return self._issue(draw_up(contract, month, fields | details, lines))

    def _contracts(self, user: User, seller: Seller) -> dict[str, Contract]:
        """Three contracts, because the three shapes behave differently.

        One kept for its calendar, worked from Denmark under a seller that does not
        invoice here, so it has invoicing off; one going through KSeF, which is where sending is
        tried; and one carrying the history. That history is issued by hand, as `Mark as issued`
        records an invoice outside KSeF: an invoice becomes issued either by a KSeF verdict or by
        its owner saying so, and only the second is available to a command. Its buyer has a tax
        number, so a month invoiced from its page now goes to KSeF.
        """
        calendar_seller, _ = Seller.objects.update_or_create(
            user=user,
            name=CALENDAR_SELLER_NAME,
            defaults={"address": CALENDAR_SELLER_ADDRESS, "country": "DK", "invoicing_enabled": False},
        )
        calendar_buyer, _ = Buyer.objects.update_or_create(
            user=user,
            name=CONTRACT_NAME,
            defaults={"address": CALENDAR_BUYER_ADDRESS, "country": "CH"},
        )
        plain, _ = Contract.objects.update_or_create(
            user=user,
            name=CONTRACT_NAME,
            defaults={
                "seller": calendar_seller,
                "buyer": calendar_buyer,
                "invoicing_enabled": False,
                "max_working_days": 200,
                "working_hours_per_day": 8,
                "start_date": datetime.date(self.today.year, 1, 1),
                "end_date": datetime.date(self.today.year, 12, 31),
                "rate": CONTRACT_DAY_RATE,
                "currency": CONTRACT_CURRENCY,
            },
        )

        buyer, _ = Buyer.objects.update_or_create(
            user=user,
            name=BUYER_NAME,
            defaults={
                "address": BUYER_ADDRESS,
                "country": BUYER_COUNTRY,
                "tax_id": BUYER_TAX_ID,
                "email": "ap@example.org",
            },
        )
        ksef, _ = Contract.objects.update_or_create(
            user=user,
            name=KSEF_CONTRACT_NAME,
            defaults={
                # No cap, so the calendar of a contract billing whatever days are worked has a
                # contract to be looked at from.
                "max_working_days": None,
                "working_hours_per_day": 8,
                "start_date": datetime.date(self.today.year, 1, 1),
                "end_date": datetime.date(self.today.year, 12, 31),
                "seller": seller,
                "buyer": buyer,
                "rate": KSEF_DAY_RATE,
                "currency": KSEF_CURRENCY,
                # Software development services, which is what art. 12 ust. 1 pkt 2b lit. b
                # sets this rate for.
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        swiss, _ = Buyer.objects.update_or_create(
            user=user,
            name=CHF_BUYER_NAME,
            defaults={
                "address": CHF_BUYER_ADDRESS,
                "country": CHF_BUYER_COUNTRY,
                "tax_id": CHF_BUYER_TAX_ID,
                "email": CHF_BUYER_EMAIL,
            },
        )
        chf, _ = Contract.objects.update_or_create(
            user=user,
            name=CHF_CONTRACT_NAME,
            defaults={
                "max_working_days": MAX_WORKING_DAYS,
                "working_hours_per_day": 8,
                "start_date": datetime.date(self.last_year, 1, 1),
                "end_date": datetime.date(self.today.year, 12, 31),
                "seller": seller,
                "buyer": swiss,
                "rate": DAY_RATE,
                "currency": CURRENCY,
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        return {"plain": plain, "ksef": ksef, "chf": chf}

    def _time_off(self, contracts: dict[str, Contract]) -> None:
        """Days off on every contract that is running, so no calendar opens empty."""
        for contract in contracts.values():
            for year in {contract.start_date.year, contract.end_date.year, self.today.year}:
                for month, day, hours in TIME_OFF:
                    booked = datetime.date(year, month, day)
                    if contract.start_date <= booked <= contract.end_date:
                        TimeOff.objects.get_or_create(
                            contract=contract,
                            date=booked,
                            defaults={"hours": hours},
                        )

    def _hourly_contract(self, user: User, seller: Seller) -> Contract:
        """A contract tracked and billed in hours, with last month's and this month's hours logged.

        Billed to the Swiss client of the history, for support beside the development it bills by
        the day. The hours run up to yesterday, today not being logged yet: a working day on each
        weekday but a short Friday, and the first Saturday of a month, which a contract in hours
        logs like any other day. More than its cap a month, so a month past it is there to see.
        """
        buyer = Buyer.objects.get(user=user, name=CHF_BUYER_NAME)
        contract, _ = Contract.objects.update_or_create(
            user=user,
            name=HOURLY_CONTRACT_NAME,
            defaults={
                "unit": TimeUnit.HOUR,
                "max_hours_per_month": HOURLY_CAP,
                "max_working_days": None,
                "working_hours_per_day": 8,
                "start_date": datetime.date(self.last_year, 1, 1),
                "end_date": datetime.date(self.today.year, 12, 31),
                "seller": seller,
                "buyer": buyer,
                "rate": HOURLY_RATE,
                "currency": CURRENCY,
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        day = max(contract.start_date, (self.today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1))
        while day < self.today:
            hours = (
                FIRST_SATURDAY_HOURS if day.weekday() == SATURDAY and day.day <= 7 else HOURS_BY_WEEKDAY[day.weekday()]
            )
            if hours:
                LoggedHours.objects.get_or_create(contract=contract, date=day, defaults={"hours": hours})
            day += datetime.timedelta(days=1)

        return contract

    def _untracked_contract(self, user: User, seller: Seller) -> Contract:
        """A contract whose time is not tracked, hosting for a monthly fee, billed to the Swiss client
        of the history. It started three months ago, so last month is the only one left to invoice."""
        contract, _ = Contract.objects.get_or_create(
            user=user,
            name=UNTRACKED_CONTRACT_NAME,
            defaults={
                "unit": TimeUnit.NONE,
                "start_date": _months_after(self.today.replace(day=1), -3),
                "end_date": datetime.date(self.today.year, 12, 31),
                "seller": seller,
                "buyer": Buyer.objects.get(user=user, name=CHF_BUYER_NAME),
                "currency": CURRENCY,
                "ryczalt_rate": RYCZALT_RATE,
            },
        )

        return contract

    def _history(self, contract: Contract) -> list[Invoice]:
        """A year that is over and one still running, invoiced month by month.

        Each invoice is stored the way the month form stores one, then dated and issued: the
        form requires today's date, and a history dated today is not a history.

        The correction comes before the payments, because that is the order it happens in - the
        money that arrives is a payment of the invoice as corrected, and art. 24c converts what
        arrived against what was owed by then.

        Idempotent by the whole block: an instance that has invoices has been seeded, and
        producing a second year's worth on every run would only make the register wrong.
        """
        if contract.invoices.exists():
            return list(contract.invoices.all())

        issued = [
            self._issue(self._drawn_up(contract, month, iban=IBAN, bic=BIC, vat_note=VAT_NOTE))
            for month in seeding.settled_months(self.today)
        ]

        self._correction(issued[5])

        # Every month but the last is settled, so the newest invoice is one waiting to be paid
        # and the year before it is complete. Money lands about a month after the invoice.
        for record in issued[:-1]:
            record_payment(record, self._paid_on(record))

        return issued

    def _drawn_up(self, contract: Contract, month: datetime.date, *, iban: str, bic: str, vat_note: str) -> Invoice:
        """One month, billed at the contract's rate and in its currency, and left a draft.

        For a Polish seller the PLN figure is frozen on the way through by the same code Create
        invoice uses, so this reaches NBP for a rate per invoice. An NBP that cannot be reached
        leaves the figure missing rather than failing the seed, which is a state the register
        reports and the pages are worth seeing in.
        """
        return draw_up(
            contract,
            month,
            {
                "issue_date": self.today,
                "due_date": self.today + datetime.timedelta(days=PAYMENT_DAYS),
                "currency": contract.currency,
                "account_holder": contract.seller.name,
                "iban": iban,
                "bic": bic,
                "vat_note": vat_note,
            },
            [DraftLine(DESCRIPTION, D(BILLED_DAYS[month.month - 1]), contract.rate, contract.line_unit)],  # ty: ignore[invalid-argument-type]
        )

    def _issue(self, record: Invoice, *, on: datetime.date | None = None) -> Invoice:
        """Date the document when it was drawn up, and record that it left the seller's hands.

        Outside KSeF nothing else returns a verdict on an invoice, so this is the same act
        `Mark as issued` performs - written here rather than posted because a command has no
        session to post with. Dated two days after the month it bills unless told otherwise.
        """
        on = on or record.period_end + datetime.timedelta(days=2)
        Invoice.objects.filter(pk=record.pk).update(
            issue_date=on,
            due_date=on + datetime.timedelta(days=PAYMENT_DAYS),
            state=Invoice.State.ISSUED,
        )
        record.refresh_from_db()

        return record

    def _correction(self, corrected: Invoice) -> Invoice:
        """A korekta of one mid-year invoice, for two days billed that should not have been.

        Which is the case the register is built around: it restates a month that is already
        paid and filed, at the corrected invoice's own exchange rate rather than one of its
        own.
        """
        billed = corrected.lines.first()

        payload = QueryDict(mutable=True)
        payload["reason"] = "Two days billed over the agreed cap."
        payload["cause"] = Invoice.CorrectionCause.MISTAKE
        payload.setlist("position", [str(billed.position)])  # ty: ignore[missing-union-attribute]
        payload.setlist("description", [billed.description])  # ty: ignore[missing-union-attribute]
        payload.setlist("days", [str(billed.quantity - 2)])  # ty: ignore[missing-union-attribute]
        payload.setlist("rate", [str(billed.unit_net_price)])  # ty: ignore[missing-union-attribute]

        correction = _store_correction(corrected, payload)

        return self._issue(correction, on=corrected.period_end + datetime.timedelta(days=45))

    def _paid_on(self, record: Invoice) -> datetime.date:
        """The day the money landed, which is a few days inside the terms it was given."""
        return min(seeding.paid_on(record.due_date or record.issue_date), self.today)

    def _drafts(self, contract: Contract) -> None:
        """One unsent invoice on the KSeF contract, which is what sending is tried with.

        It is left a draft deliberately. Everything about issuing it belongs to KSeF, and a
        seed that marked it issued would be claiming a verdict nobody gave.

        In January the contract, which starts with the year, has only January, and a local
        instance without DEBUG invoices a month only from its last working day, as a deployment
        does. Until then the contract has no draft.
        """
        if contract.invoices.exists():
            return

        month = datetime.date(self.today.year, max(self.today.month - 1, 1), 1)
        try:
            self._drawn_up_for_ksef(contract, month, days=18)
        except InvoiceInputError as error:
            self.stdout.write(f"  No draft on {contract.name}: {error}")

    def _eu_invoice(self, contract: Contract) -> Invoice | None:
        """One month of the KSeF contract before those sent to KSeF, issued outside it, as `Mark as
        issued` records one, and paid: a month of services to an EU business, whose VAT-UE `_vat_ue`
        files.

        Nothing where that month is before the contract started, or once the month is invoiced. Made
        before the PLN figures are filled and the ryczałt paid, which count it.
        """
        draft = contract.invoices.order_by("created_at").first()
        if draft is None:
            return None

        month = _months_after(draft.period_start.replace(day=1), -VAT_UE_MONTHS_BEFORE)
        if month < contract.start_date:
            return None

        existing = contract.invoices.filter(period_start=month).first()
        if existing is not None:
            return existing

        record = self._issue(self._drawn_up_for_ksef(contract, month, days=BILLED_DAYS[month.month - 1]))
        record_payment(record, self._paid_on(record))

        return record

    def _hourly_invoice(self, contract: Contract) -> None:
        """Last month of the contract in hours, the hours logged billed as Create invoice drafts them,
        issued by hand as the history's are, and waiting to be paid beside the history's newest.

        Only into a contract with no invoice, and only before the taxes are recorded: they are
        recorded once and kept, so an invoice added after them would leave its month's ryczałt paid
        short.
        """
        if contract.invoices.exists():
            return

        month = (self.today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        fields, (first, *rest) = drafted(contract, month)
        details = {"account_holder": contract.seller.name, "iban": IBAN, "bic": BIC, "vat_note": VAT_NOTE}
        lines = [first._replace(description=DESCRIPTION), *rest]
        self._issue(draw_up(contract, month, fields | details, lines))

    def _untracked_invoices(self, contract: Contract) -> None:
        """The first two months of the contract not tracked, issued by hand and paid: the first with its
        lines typed in, the second as Create invoice drafts it from them.

        Only into a contract with no invoice, and only before the taxes are recorded, as
        `_hourly_invoice`'s.
        """
        if contract.invoices.exists():
            return

        first = contract.start_date
        details = {"account_holder": contract.seller.name, "iban": IBAN, "bic": BIC, "vat_note": VAT_NOTE}
        typed = [
            DraftLine(f"Hosting - {first:%B %Y}", D(1), UNTRACKED_FEE, LineUnit.MONTH),
            DraftLine("Backup, per server", D(3), UNTRACKED_BACKUP_FEE, LineUnit.ITEM),
        ]

        for month in (first, _months_after(first, 1)):
            fields, lines = drafted(contract, month)
            record = self._issue(draw_up(contract, month, fields | details, typed if month == first else lines))
            record_payment(record, self._paid_on(record))

    def _vat_ue(self, seller: Seller, month: datetime.date, *, first_run: bool) -> None:
        """The VAT-UE of the month `_eu_invoice` issued, filed: with the fakes on, produced and sent
        to the fake e-Deklaracje as Send sends it, and accepted; without them, recorded as filed
        elsewhere on the 20th of the month after, there being no Ministry here to send it to.

        Only into a month holding no VAT-UE, and, as `_sent_to_gateway` does, not sent again once
        the fake holds one of the month, unless this is the first run into the database. Not for a
        month that cannot be stated yet, its invoice lacking its PLN figure say, which is left owed.
        """
        if seller.vat_ue_returns.filter(year=month.year, month=month.month).exists():
            return

        read = vatue.month(seller, month.year, month.month)
        refused = vatue.refusal(seller, read)
        if refused:
            self.stdout.write(self.style.WARNING(f"  No VAT-UE for {read.name}: {refused}"))
            return

        if not settings.FAKE_SUBMISSIONS:
            VatUeReturn.objects.create(
                seller=seller,
                year=month.year,
                month=month.month,
                state=VatUeReturn.State.FILED,
                filed_on=seeding.twentieth_after(month),
                upo=SEEDED_UPO,
                rows=vatue.stored(read.rows),
            )
            return

        fake = fake_edeklaracje.Edeklaracje(settings.FAKES_DB_PATH)
        sent = (seller.nip, "VAT-UE", month.year, month.month)
        if not first_run and any((each.nip, each.form, each.year, each.month) == sent for each in fake.returns()):
            self.stdout.write(f"  Nothing sent to e-Deklaracje: {settings.FAKES_DB_PATH} already holds a VAT-UE.")
            return

        refused = _store_vat_ue(seller, month.year, month.month, drawn_beside="", complete=True)
        if refused:
            self.stdout.write(self.style.WARNING(f"  No VAT-UE for {read.name}: {refused}"))
            return

        document = seller.vat_ue_returns.get(year=month.year, month=month.month)
        chosen = fake.next()
        try:
            fake.answer_next(fake_edeklaracje.Outcome.ACCEPT)
            edeklaracje.send(document, revenue=AUTHORISING_REVENUE, refusal=lambda _: "")
            # As the month's page asks once the return is sent.
            edeklaracje.resolve(document)
        finally:
            fake.answer_next(chosen)

    def _drawn_up_for_ksef(self, contract: Contract, month: datetime.date, *, days: int) -> Invoice:
        """One month of the KSeF contract, dated today as an invoice sent today must be, and left a draft."""
        return draw_up(
            contract,
            month,
            {
                "issue_date": self.today,
                "due_date": self.today + datetime.timedelta(days=PAYMENT_DAYS),
                "currency": KSEF_CURRENCY,
                "account_holder": contract.seller.name,
                "iban": IBAN,
                "bic": BIC,
            },
            [DraftLine(DESCRIPTION, D(days), KSEF_DAY_RATE, contract.line_unit)],
        )

    def _sent_to_ksef(self, contract: Contract, data_key: bytes, *, first_run: bool) -> None:
        """The months before the draft, sent to the fake KSeF as Send sends them: one it is still
        processing, and one it refused.

        Sent rather than written, so the fake holds them as it holds any invoice: the one in
        flight is accepted or refused from /fake/, and its page settles it the next time it asks
        KSeF. Only with the fakes on, because without them the only KSeF is a real one, which would
        be asked about an invoice it was never sent.

        Seeding again sends nothing more once the fake holds an invoice of the seller's. The fake
        keeps what it was sent whatever happens to the invoices here afterwards, which somebody may
        delete or edit, so it is what tells an earlier run's sending apart. Not on the first run
        into a database, which the fake's invoices predate.

        The months are counted back from the month of the seeded draft, the first invoice made on
        the contract. A month before the contract started is left out, so early in the year there
        are fewer. A month already invoiced is left as it is.

        The answer chosen for each is the seed's own: what was chosen on /fake/ before is chosen
        again once they are sent, or once sending one fails.
        """
        fake = fake_ksef.Ksef(settings.FAKES_DB_PATH)
        if not first_run and any(received.nip == contract.seller.nip for received in fake.invoices()):
            self.stdout.write(f"  Nothing sent to KSeF: {settings.FAKES_DB_PATH} holds invoices sent before.")
            return

        draft = contract.invoices.order_by("created_at").first()
        if draft is None:
            return

        token = keys.unseal(contract.seller, data_key)
        chosen = fake.next()

        try:
            for months_before, outcome in SENT_TO_KSEF:
                month = _months_after(draft.period_start.replace(day=1), -months_before)
                if month < contract.start_date or contract.invoices.filter(period_start=month).exists():
                    continue

                record = self._drawn_up_for_ksef(contract, month, days=BILLED_DAYS[month.month - 1])
                fake.answer_next(outcome)
                ksef.send(record, token)
                # As the invoice's page asks once it is back from sending.
                ksef.resolve(record, token)
        finally:
            fake.answer_next(chosen.outcome, chosen.reason)

    def _deliveries(self, invoices: Iterable[Invoice]) -> None:
        """A few emailed invoices, one of which bounced.

        Recorded rather than sent: what a delivery record answers is whether a given month
        went, and a failure is kept because it is why an invoice is still undelivered.
        """
        if Delivery.objects.exists():
            return

        for position, record in enumerate(list(invoices)[:3]):
            failed = position == 1
            delivery = Delivery.objects.create(
                invoice=record,
                recipient=record.buyer.email if record.buyer else CHF_BUYER_EMAIL,
                message_id="" if failed else f"<{record.number.replace('/', '.')}@example.com>",
                pdf_sha256="" if failed else hashlib.sha256(record.number.encode()).hexdigest(),
                error="SMTP 550: mailbox unavailable" if failed else "",
            )
            Delivery.objects.filter(pk=delivery.pk).update(
                attempted_at=datetime.datetime.combine(
                    record.issue_date,
                    datetime.time(9, 30),
                    tzinfo=datetime.UTC,
                )
            )

    def _fill_rates(self, seller: Seller) -> int:
        """Ask NBP again for the PLN figures it did not answer for, an invoice's przychód and a
        payment's conversion, as opening the register fills them.

        The ryczałt and składki recorded next are read off the register, so a month left without
        its figures would be recorded unpaid, and show as late once they arrive. NBP fails a request
        now and then, and filling a year stops at its first failure, so a pass costs at most a
        request or two when NBP is out of reach. It is all asked again, a little later each time,
        until nothing is missing. RATE_PASSES_IN_VAIN passes in a row that fill nothing mean NBP is
        out of reach, and what is left stays missing.

        Only before the tax records are written: they stay as they were written, so figures filled
        in after them would leave the months they belong to owing. Returns how many invoices are
        left missing one.
        """
        missing = len(ewidencja.incomplete(seller))
        in_vain = 0
        while missing and in_vain < RATE_PASSES_IN_VAIN:
            for year in (self.last_year, self.today.year):
                fill_gaps(ewidencja.incomplete(seller), year)

            left = len(ewidencja.incomplete(seller))
            in_vain = in_vain + 1 if left == missing else 0
            missing = left
            if missing and 0 < in_vain < RATE_PASSES_IN_VAIN:
                time.sleep(RATE_PAUSE_SECONDS * in_vain)

        return missing

    def _contributions(self, seller: Seller) -> None:
        """ZUS, declared and paid on the 20th of the month after the one it covers, as the schedule states it."""
        if seller.contribution_payments.exists():
            return

        seeding.pay_contributions(seller, self.today)

    def _tax_payments(self, seller: Seller) -> None:
        """The ryczałt each month owed, paid against the month it covers on its 20th, where that has come.

        The month whose 20th is still to come is left unpaid, which is the state the obligations
        page is worth reading in.
        """
        if seller.tax_payments.exists():
            return

        seeding.pay_tax(seller, self.today)

    def _returns(self, seller: Seller) -> None:
        """Last year's PIT-28, left to produce and send until its deadline, as the demo leaves it
        (`seeding.return_left_open`); after it, filed on 15 February, which is a date and a
        receipt and nothing else: a return recorded by hand, which a correction is sent beside.
        What it leaves to pay is paid the same day (`seeding.pay_return`).

        Only into a year holding no return: one produced here since, or a correction beside the
        seeded one, is left as it is, a hand record not being put beside a draft.
        """
        if seeding.return_left_open(self.today):
            return

        if seller.tax_returns.filter(year=self.last_year).exists():
            return

        filed_on = datetime.date(self.today.year, *obligations.RETURN_OPENS)
        TaxReturn.objects.create(
            seller=seller, year=self.last_year, state=TaxReturn.State.FILED, filed_on=filed_on, upo=SEEDED_UPO
        )
        seeding.pay_return(seller, self.last_year, filed_on)

    def _filing(self, seller: Seller) -> None:
        """Last year's JPK_EWP, produced and recorded as filed.

        Rendered from the register the way the filings page renders it, so the bytes are a real
        JPK_EWP. It is not checked against the schema here, which the page does.

        The current year has none: its file can be generated only once it is over. Generating
        last year's again makes a correction, which is the file to send through the gateway.

        Dated 15 February, or now where that is still to come, so it is never dated after the
        corrections `_sent_to_gateway` makes of it.
        """
        if seller.filings.exists():
            return

        register = ewidencja.register(seller, self.last_year)
        produced_at = min(
            datetime.datetime.combine(datetime.date(self.today.year, 2, 15), datetime.time(11, 0), tzinfo=datetime.UTC),
            now_in_poland(),
        )

        try:
            filing = self._produced(register, purpose=jpk.Purpose.FIRST, produced_at=produced_at)
        except jpk.UnfilableError as error:
            self.stdout.write(self.style.WARNING(f"  No JPK_EWP for {self.last_year}: {error}"))
            return

        Filing.objects.filter(pk=filing.pk).update(
            state=Filing.State.FILED,
            reference_number=SEEDED_REFERENCE,
            sent_at=produced_at,
            filed_on=produced_at.date(),
            upo=SEEDED_UPO,
        )

    @staticmethod
    def _produced(register: ewidencja.Year, *, purpose: str, produced_at: datetime.datetime) -> Filing:
        """The year's JPK_EWP rendered from the register as Produce the file renders it, and kept unsent."""
        xml = jpk.render(register, produced_at=produced_at, purpose=purpose)

        return Filing.objects.create(
            seller=register.seller,
            year=register.year,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=produced_at,
            revenue=register.revenue,
            entry_count=len(register.entries),
        )

    def _sent_to_gateway(self, seller: Seller, *, first_run: bool) -> None:
        """Two corrections of last year's JPK_EWP, sent to the fake gateway as Send sends them: the
        first refused for its authorising data (code 419), the second still being processed.

        In that order because a year takes no file while another is with the gateway. Sent as the
        invoices are (`_sent_to_ksef`): rather than written, only with the fakes on, with answers
        of the seed's own, and not again once the fake holds a file of the year, unless this is the
        first run into the database. Only while the year holds nothing but the file `_filing`
        records, which is the file they correct.
        """
        fake = fake_gateway.Gateway(settings.FAKES_DB_PATH)
        name = jpk.filename(seller.nip, self.last_year)
        if not first_run and any(document.name == name for document in fake.documents()):
            self.stdout.write(f"  Nothing sent to the gateway: {settings.FAKES_DB_PATH} holds {name} sent before.")
            return

        filings = seller.filings.filter(year=self.last_year)
        if [filing.state for filing in filings] != [Filing.State.FILED]:
            return

        register = ewidencja.register(seller, self.last_year)
        chosen = fake.next()

        try:
            for outcome in (fake_gateway.Outcome.REFUSE, fake_gateway.Outcome.PROCESS):
                filing = self._produced(register, purpose=jpk.Purpose.CORRECTION, produced_at=now_in_poland())
                fake.answer_next(outcome)
                gateway.send(filing, revenue=AUTHORISING_REVENUE)
                # As the JPK_EWP tab asks once the file is sent.
                gateway.resolve(filing)
        finally:
            fake.answer_next(chosen)

    @staticmethod
    def _calendar_subscription(user: User) -> None:
        """A calendar feed subscribed to, as the Settings page leaves one."""
        CalendarToken.objects.get_or_create(user=user, defaults={"token_hash": hash_token(generate_calendar_token())})

    def _abroad(self, user: User) -> None:
        """The second account's records: a taxpayer outside Poland, a contract over and one running.

        Every month of both is issued but the running contract's latest, which is left a draft
        to edit. Nothing converts to PLN and no payment is recorded, neither being kept for a
        seller established elsewhere, so no NBP rate is asked for.

        Idempotent by the whole block, as the first account's history is.
        """
        seller, _ = Seller.objects.update_or_create(
            user=user,
            name=ABROAD_SELLER_NAME,
            defaults={
                "address": ABROAD_SELLER_ADDRESS,
                "country": "NL",
                "tax_ids": ABROAD_SELLER_TAX_IDS,
                "email": ABROAD_SELLER_EMAIL,
            },
        )

        ended = self._abroad_contract(
            seller,
            name=ENDED_CONTRACT_NAME,
            buyer={"address": ENDED_BUYER_ADDRESS, "country": ENDED_BUYER_COUNTRY, "tax_id": ENDED_BUYER_TAX_ID},
            start=datetime.date(self.last_year, 2, 1),
            end=datetime.date(self.last_year, 9, 30),
        )
        running = self._abroad_contract(
            seller,
            name=RUNNING_CONTRACT_NAME,
            buyer={"address": RUNNING_BUYER_ADDRESS, "country": RUNNING_BUYER_COUNTRY, "tax_id": RUNNING_BUYER_TAX_ID},
            start=datetime.date(self.last_year, 10, 1),
            end=datetime.date(self.today.year, 12, 31),
        )
        self._time_off({"ended": ended, "running": running})

        if Invoice.objects.filter(user=user).exists():
            return

        for contract in (ended, running):
            months = [
                month
                for month in seeding.settled_months(self.today)
                if contract.start_date <= month <= contract.end_date
            ]
            for month in months:
                record = self._drawn_up(contract, month, iban=ABROAD_IBAN, bic=ABROAD_BIC, vat_note=ABROAD_VAT_NOTE)
                if contract is ended or month != months[-1]:
                    self._issue(record)

    def _abroad_contract(
        self,
        seller: Seller,
        *,
        name: str,
        buyer: dict[str, str],
        start: datetime.date,
        end: datetime.date,
    ) -> Contract:
        """A contract worked from the Netherlands for a client of the same name, billed in EUR by the day."""
        client, _ = Buyer.objects.update_or_create(user=seller.user, name=name, defaults=buyer)
        contract, _ = Contract.objects.update_or_create(
            user=seller.user,
            name=name,
            defaults={
                "max_working_days": 210,
                "working_hours_per_day": 8,
                "start_date": start,
                "end_date": end,
                "seller": seller,
                "buyer": client,
                "rate": ABROAD_DAY_RATE,
                "currency": ABROAD_CURRENCY,
            },
        )

        return contract

    def _joining(self) -> None:
        """The accounts that join mid-year, with no seller, each the business elsewhere of a persona
        (`fake_elsewhere.PERSONAS`), and with the fakes on its history, then a line on each.

        A history is worked out from the seed's day, which must be from June to December, and kept
        in the fakes' database before its invoices are sent to the fake KSeF, so a seed cut short
        is taken up again from the same day; seeding again keeps it. One that cannot be worked out,
        NBP not answering or a year's figures not entered, is left for the next seed, which says
        why. An account made in this run takes over nothing the fakes held for its id from a
        database deleted before, whether or not they are on.
        """
        in_range = self.today.month in JOINING_MONTHS
        if not in_range:
            self.stdout.write(
                self.style.WARNING(
                    f"No new histories for the joining accounts: they are made for a day from June to December, "
                    f"not {self.today:%-d %B %Y}. Histories kept already are taken up.\n"
                    "For new ones, seed a new database with WAD_FAKE_TODAY set to such a day."
                )
            )
        if not settings.FAKE_SUBMISSIONS:
            self.stdout.write("  No histories for the joining accounts: the fakes are off (WAD_FAKE_SUBMISSIONS).")

        for persona in fake_elsewhere.PERSONAS:
            created = not User.objects.filter(username=persona.username).exists()
            user = self._account(persona.username, persona.email, staff=False, mcp_token="")
            if created and settings.FAKES_DB_PATH.exists():
                delete_fakes(user.pk)
            self.stdout.write(f"  {persona.email}: {persona.purpose}.")
            if settings.FAKE_SUBMISSIONS:
                self._elsewhere(user, persona, start=in_range)

    def _elsewhere(self, user: User, persona: fake_elsewhere.Persona, *, start: bool) -> None:
        """Keep an account's business elsewhere and send its invoices to the fake KSeF: the one kept
        already, or where `start`, one worked out from today. Those the fake holds are not sent again."""
        histories = fake_elsewhere.kept()
        kept = histories.kept(user)
        if kept is not None:
            business, rates = kept.business, kept.rates
        elif start:
            business = persona.build(self.today)
            try:
                rates = {
                    (currency, day): nbp.rate_before(currency, day).mid
                    for currency, day in sorted(fake_elsewhere.rates_needed(business))
                }
                fake_elsewhere.work_out(business, rates, {})
            except (nbp.RateUnavailableError, fake_elsewhere.UnavailableError) as error:
                self.stdout.write(
                    self.style.WARNING(f"  No history for {persona.email} yet: {error} Seed again later.")
                )
                return
            histories.keep(user, business, rates, {}, complete=False)
        else:
            return

        with _accepting() as fake:
            ksef_numbers = fake_elsewhere.send_to_ksef(fake, user.pk, business)

        histories.keep(user, business, rates, ksef_numbers, complete=True)
        if kept is None:
            self._fx_warnings(persona, fake_elsewhere.work_out(business, rates, ksef_numbers))

    def _fx_warnings(self, persona: fake_elsewhere.Persona, history: fake_elsewhere.History) -> None:
        """Say where a history billing in a foreign currency came out without the FX differences
        its user is to bring over: NBP's rate the same on the days it was taken for, as the fake
        NBP's is on every day past the real today, or as on an invoice paid the first working day
        after its revenue day."""
        business = history.business
        if all(sale.currency == "PLN" for sale in business.sales):
            return

        differences = [row for row in history.rows if row.kind == ewidencja.EntryKind.DIFFERENCE]
        if not differences:
            self.stdout.write(
                self.style.WARNING(
                    f"  {persona.email}'s history has no FX differences: NBP's rate was the same on every day "
                    "it was taken for."
                )
            )
        elif not any(row.entered_on >= business.first_month for row in differences):
            self.stdout.write(
                self.style.WARNING(
                    f"  {persona.email}'s history has no FX difference in {business.first_month:%B %Y}: NBP's rate "
                    "was the same on its last invoice's revenue day and its payment day."
                )
            )

    def _invite(self) -> None:
        """An invitation for the invited address, mailed to a local catcher (`invite_locally`),
        until it has signed up."""
        if not User.objects.filter(email=INVITED_EMAIL).exists():
            invite_locally(INVITED_EMAIL, self.stderr)

    def _expired_invite(self) -> None:
        """An invitation that ran out a day ago without being taken up.

        Made again on every run, so it is still expired however long ago the last run was.
        """
        expired_at = now_in_poland() - datetime.timedelta(days=1)
        expired, _ = Invite.objects.update_or_create(
            token_hash=hash_token(EXPIRED_INVITE_TOKEN),
            defaults={"email": EXPIRED_INVITE_EMAIL, "expires_at": expired_at, "used_at": None, "used_by": None},
        )
        Invite.objects.filter(pk=expired.pk).update(created_at=expired_at - INVITE_LIFETIME)

    def _two_factor(self) -> None:
        """An account with two-factor authentication on.

        Set up as Settings sets it up, an authenticator app and a set of recovery codes, but from
        the fixed secret and seed rather than random ones. Set up again on every run, as the
        password is, so the account always comes out of seeding with the app on and every
        recovery code unused.
        """
        user = self._account(TWO_FACTOR_USERNAME, TWO_FACTOR_EMAIL, staff=False, mcp_token="")

        Authenticator.objects.update_or_create(
            user=user,
            type=Authenticator.Type.TOTP,
            defaults={"data": {"secret": encrypt(TOTP_SECRET)}, "created_at": now_in_poland()},
        )
        Authenticator.objects.update_or_create(
            user=user,
            type=Authenticator.Type.RECOVERY_CODES,
            defaults={"data": {"seed": encrypt(RECOVERY_CODES_SEED), "used_mask": 0}, "created_at": now_in_poland()},
        )

    def _warnings(self, seller: Seller, ksef_contract: Contract, *, unfilled: int) -> None:
        """What the seed could not finish, and what to do about it. A PLN figure missing from an
        invoice after the tax records were written is not one: opening the register fills it in."""
        # The history's gaps the tax records were written without, which only a fresh seed fills.
        if unfilled:
            self.stdout.write(
                self.style.WARNING(
                    f"{unfilled} invoices of the seeded history lack a PLN figure, NBP not having answered for it.\n"
                    f"The months they belong to were settled without them, so once NBP is reachable,\n"
                    f"delete the database and seed it again."
                )
            )

        if not seller.ksef_token_sealed:
            self.stdout.write(
                self.style.WARNING(
                    f"{seller.name} has no KSeF token, so {ksef_contract.name} will not offer sending.\n"
                    f"Export WAD_KSEF_DEV_TOKEN (and WAD_KSEF_DEV_NIP if the token is for another NIP)\n"
                    f"from KSeF {settings.KSEF_ENVIRONMENT} and seed again."
                )
            )
