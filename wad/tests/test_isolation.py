"""Isolation between accounts: nothing of one user's is reachable by another.

Two users keep a full set of records each. Every URL the application serves is walked: each
one naming a record by id is requested by the stranger with the owner's id, by GET and by
POST, and each page showing the caller's own records is read by the stranger for anything of
the owner's. A URL added later is in none of the lists below until somebody decides which one
it belongs to, and the walk fails until they do.

The same walk, made by a visitor who is not logged in, is sent to log in everywhere but the
few URLs that are public.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import json
import uuid
from typing import TYPE_CHECKING
from unittest import mock

from allauth.idp.oidc.models import Client as Assistant
from allauth.idp.oidc.models import Token
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import resolve_url
from django.test import TestCase, override_settings
from django.urls import URLPattern, reverse
from django.utils import timezone

from wad import obligations, purchases
from wad.mcp import tools
from wad.models import (
    RYCZALT_RATE,
    ApiToken,
    Buyer,
    CalendarToken,
    Contract,
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    Delivery,
    EmailReminders,
    Filing,
    Invoice,
    InvoiceLine,
    LoggedHours,
    MailLimit,
    NotificationState,
    PaymentReminder,
    Purchase,
    PurchaseFile,
    RegisterEntry,
    Seller,
    SickLeave,
    TaxPayment,
    TaxReturn,
    TimeOff,
    TimeUnit,
    VatPayment,
    VatReturn,
    VatUeReturn,
    ZusRegistration,
    generate_calendar_token,
    hash_token,
)
from wad.tests.factories import issue_outside_ksef, make_contract, store_invoice
from wad.tests.served import served_patterns
from wad.tests.taxpayer import YEAR, last_day, month
from wad.tests.test_mcp import INSTANCE, TOKEN, CallerMixin

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Model
    from django.test import Client
    from django.test.client import _MonkeyPatchedWSGIResponse as Response

    from wad.tests.http import Publisher

D = decimal.Decimal

# The month each account invoiced, and the working day in it each booked off: its first Monday.
INVOICED = month(3)
DAY_OFF = INVOICED + datetime.timedelta(days=-INVOICED.weekday() % 7)
# In a month the taxpayer is kept for and a JPK_V7M is produced for.
PURCHASED = max(INVOICED, purchases.FIRST_PERIOD)
PAID_ON = datetime.date(YEAR, 4, 10)

PRINTED = b"%PDF- an invoice"

PRODUCED_RETURN = (
    b'<Deklaracja xmlns="http://crd.gov.pl/wzor/2026/09/14/14369/"><Naglowek><CelZlozenia>1</CelZlozenia>'
    b"</Naglowek></Deklaracja>"
)

# A VAT-UE produced, which says what it was produced as by its namespace.
PRODUCED_VAT_UE = b'<Deklaracja xmlns="http://crd.gov.pl/wzor/2021/01/12/10293/"/>'
PRODUCED_JPK_V7M = b'<JPK xmlns="http://crd.gov.pl/wzor/2025/12/19/14090/"/>'

# Patterns naming one record by id. Each is requested by the stranger with the owner's record.
REACHED_BY_ID = {
    "api_token_delete",
    "assistant_disconnect",
    "bulk_book",
    "buyer_delete",
    "buyer_edit",
    "calendar",
    "clear_hours",
    "clear_time_off",
    "contract_delete",
    "contract_settings",
    "contract_records",
    "contribution_holiday_record",
    "contribution_holiday_remove",
    "sick_leave_save",
    "correction_edit",
    "december_record",
    "december_remove",
    "declaration_file",
    "declarations_import",
    "declaration_health",
    "declaration_record",
    "declaration_remove",
    "ewidencja",
    "export_calendar",
    "fill_hours",
    "filing_create",
    "filing_delete",
    "filing_download",
    "filing_list",
    "filing_record",
    "filing_send",
    "filing_status",
    "holiday_comparison",
    "invoice_correct",
    "invoice_create",
    "invoice_delete",
    "invoice_deliver",
    "invoice_detail",
    "invoice_document",
    "invoice_edit",
    "invoice_list",
    "invoice_mark_issued",
    "invoice_payment",
    "invoice_rehearse_stored",
    "invoice_remind",
    "invoice_send_stored",
    "invoice_status",
    "joining",
    "joining_done",
    "joining_dras",
    "joining_entry",
    "joining_first_month",
    "joining_import",
    "joining_revenue",
    "joining_revenue_check",
    "joining_revenue_entries",
    "joining_ryczalt",
    "joining_tax_office",
    "joining_token",
    "joining_upload",
    "joining_year_before",
    "joining_zus",
    "joining_zus_month",
    "log_hours",
    "month",
    "monthly_summary",
    "obligations",
    "payments_record",
    "payments_remove",
    "register_entries_import",
    "register_entries_upload",
    "purchase_create",
    "purchase_delete",
    "purchase_edit",
    "purchase_list",
    "purchase_pdf",
    "purchase_read",
    "purchases_answer",
    "purchases_import",
    "register_entry_create",
    "register_entry_delete",
    "register_entry_edit",
    "register_entry_payment",
    "registration_record",
    "registration_remove",
    "return_payment_record",
    "return_payment_remove",
    "seller_delete",
    "seller_edit",
    "settlement_record",
    "settlement_remove",
    "tax_return_create",
    "tax_return_delete",
    "tax_return_download",
    "tax_return_list",
    "tax_return_record",
    "tax_return_send",
    "tax_return_status",
    "toggle_day",
    "toggle_day_portion",
    "vat_carry",
    "vat_create",
    "vat_list",
    "vat_month",
    "vat_payment_record",
    "vat_payment_remove",
    "vat_record",
    "vat_return_delete",
    "vat_return_download",
    "vat_return_send",
    "vat_return_status",
    "vat_ue_create",
    "vat_ue_delete",
    "vat_ue_download",
    "vat_ue_list",
    "vat_ue_month",
    "vat_ue_record",
    "vat_ue_send",
    "vat_ue_status",
}

# Patterns naming no record, which show the caller's own. Each is read by the stranger for
# anything of the owner's.
OWN_PAGES = frozenset(
    {
        "buyer_create",
        "buyer_list",
        "contract_create",
        "contract_list",
        "index",
        "invoices",
        "notifications",
        "seller_create",
        "seller_list",
        "settings",
        "setup",
        "taxes",
    }
)

# Patterns holding nothing of any account's, or reached with a credential of their own, which
# the tests further down hold to the same rule.
EXEMPT = {
    "address_options": "places from the TERYT register, nobody's record; test_teryt",
    "address_place": "places from the TERYT register, nobody's record; test_teryt",
    "admin": "leads to Accounts, for staff alone; test_admin",
    "admin_account_delete": "deletes another account, for staff alone, and shows nothing of it; test_admin",
    "admin_account_mail_limit": "sets an account's daily email limit, for staff alone, and shows nothing; test_admin",
    "admin_accounts": "every account's address and logins, for staff alone, and no records; test_admin",
    "admin_mail_default": "sets the default daily email limit, nobody's own, for staff alone; test_admin",
    "admin_invitation_delete": "revokes an invitation, nobody's own, for staff alone; test_admin",
    "admin_invitation_resend": "replaces an invitation, nobody's own, for staff alone; test_admin",
    "admin_invite": "invites an address, for staff alone, and names no record; test_admin",
    "account_delete": "deletes the caller's own account, named by no id; test_account_deletion",
    "account_export": "the caller's own records as a zip, read for another's in test_export",
    "api_token_create": "makes an API token of the caller's own, named by no id",
    "bases": "the announced national figures, nobody's own",
    "buyer_quick_add": "makes a buyer of the caller's own, named by no id, and answers with it alone",
    "calendar_feed": "its token is the credential; the feed is tested below",
    "contract_read": "reads a PDF the caller posts, and finds only the caller's parties; test_contract_reading",
    "contribution_bases": "the announced national figures, nobody's own",
    "create_calendar_token": "acts on the caller's own calendar token, named by no id",
    "design": "the components drawn with made-up values, holding no records, served only in development; test_design",
    "export_format": "what the files of an export hold, the same for everyone",
    "fake_clock_advance": "the business clock, the instance's own, served only with the fakes on; test_business_clock",
    "fake_ceidg_next": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_edeklaracje_next": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_edeklaracje_settle": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_edeklaracje_xml": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_elsewhere_dras": "the caller's own records elsewhere, served only with the fakes on; test_elsewhere",
    "fake_elsewhere_payments": "the caller's own records elsewhere, served only with the fakes on; test_elsewhere",
    "fake_elsewhere_register": "the caller's own records elsewhere, served only with the fakes on; test_elsewhere",
    "fake_gateway_next": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_gateway_settle": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_gateway_xml": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_ksef_next": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_ksef_settle": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fake_ksef_xml": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "fakes": "the fakes' state, the instance's own, served only with them on; test_fakes",
    "glossary": "the glossary, the same for everyone",
    "guide": "the user guide, the same for everyone",
    "guide_chapter": "the user guide, the same for everyone",
    "health": "reports on the service and holds no records",
    "health_bases_record": "the announced national figures, nobody's own",
    "health_bases_remove": "the announced national figures, nobody's own",
    "mcp": "its bearer token is the credential; every tool is tested below",
    "notifications_seen": "marks the caller's own notifications seen, named by no id; test_notifications",
    "remove_calendar_token": "acts on the caller's own calendar token, named by no id",
    "reset_calendar_token": "acts on the caller's own calendar token, named by no id",
    "robots_txt": "what a search engine may read, the same for everyone",
    "save_calendar_contents": "acts on the caller's own calendar token, named by no id",
    "save_email_reminders": "acts on the caller's own reminder choices, named by no id; test_reminders",
    "seller_quick_add": "makes a seller of the caller's own, named by no id, and answers with it alone",
    "seller_lookup": "what CEIDG holds under the NIP posted, nobody's record; test_ceidg",
    "setup_reliefs": "the months of the reliefs from the date sent, nobody's record; test_setup",
    "sitemap_xml": "the guide's addresses, the same for everyone",
    "social_bases_record": "the announced national figures, nobody's own",
    "social_bases_remove": "the announced national figures, nobody's own",
}

# Patterns a visitor who is not logged in is served, each marked @login_not_required. Every
# other pattern sends them to log in. An add-on's suite adds its own.
PUBLIC = {
    "calendar_feed",
    "export_format",
    "glossary",
    "guide",
    "guide_chapter",
    "health",
    "mcp",
    "robots_txt",
    "sitemap_xml",
}

# The public pages served only in development, as pages that do not exist otherwise. An add-on's suite
# adds its own.
DESIGN_PAGES = {"design"}

# Which of an account's records a route's `pk` names, by the route's first segment.
RECORD_BY_SEGMENT = {
    "api-tokens": "api_token",
    "buyers": "buyer",
    "contracts": "contract",
    "corrections": "correction",
    "filings": "filing",
    "invoices": "invoice",
    "register-entries": "register_entry",
    "purchases": "purchase",
    "returns": "tax_return",
    "sellers": "seller",
    "vat-returns": "vat_return",
    "vat-ue": "vat_ue_return",
}

# The routes whose `pk` names the account's contract in hours, which only it answers for.
HOURS_ROUTES = frozenset({"clear_hours", "fill_hours", "log_hours"})

# What a route's other parameters are given: the period every account has records in.
PARAMETERS = {
    "date": DAY_OFF.isoformat(),
    "field": "residence_county",
    "kind": obligations.Kind.RYCZALT.value,
    "month": INVOICED.month,
    "portion": "half",
    "reference": "20260101-EE-0000000000-0000000000-00",
    "year": YEAR,
}

# What every POST is sent with: the one field without which a URL answers 404 for its owner
# too, a bulk booking's mode, so that the owner's request and the stranger's differ only in who
# sends them.
POSTED = {"mode": "union"}

# What makes the records an add-on keeps of a seller or its account, which the add-on's suite fills in.
# Each answers with those a route of the add-on names by its `pk`, by the route's first segment.
MADE_BY_ADDONS: list[Callable[[Seller], dict[str, Model]]] = []

# What those records show of the account beside their ids (`Account.traces`), and what each test needs
# set for their owner to reach them, which the add-on's suite fills in too.
TRACED_BY_ADDONS: list[Callable[[User], list[str]]] = []
SET_UP_BY_ADDONS: list[Callable[[TestCase], object]] = []

# Every kind of record an account owns, and how each reaches the user.
OWNED_BY: dict[type[Model], str] = {
    ApiToken: "user",
    Buyer: "user",
    CalendarToken: "user",
    Contract: "user",
    ContributionDeclaration: "seller__user",
    ContributionHoliday: "seller__user",
    SickLeave: "seller__user",
    ContributionPayment: "seller__user",
    Delivery: "invoice__user",
    EmailReminders: "user",
    MailLimit: "user",
    Filing: "seller__user",
    Invoice: "user",
    InvoiceLine: "invoice__user",
    LoggedHours: "contract__user",
    NotificationState: "user",
    PaymentReminder: "invoice__user",
    Purchase: "seller__user",
    PurchaseFile: "purchase__seller__user",
    RegisterEntry: "seller__user",
    Seller: "user",
    TaxPayment: "seller__user",
    TaxReturn: "seller__user",
    TimeOff: "contract__user",
    Token: "user",
    VatPayment: "seller__user",
    VatReturn: "seller__user",
    VatUeReturn: "seller__user",
    ZusRegistration: "seller__user",
}


@dataclasses.dataclass
class Account:
    """One user and a record of every kind the application keeps for one."""

    user: User
    seller: Seller
    buyer: Buyer
    contract: Contract
    hourly: Contract
    invoice: Invoice
    correction: Invoice
    register_entry: RegisterEntry
    filing: Filing
    tax_return: TaxReturn
    vat_ue_return: VatUeReturn
    vat_return: VatReturn
    purchase: Purchase
    polish_purchase: Purchase
    # The calendar URL's token, of which only the hash is stored.
    calendar_token: str
    api_token: ApiToken
    # The assistant connected by logging in, by the refresh token it holds.
    assistant: Token
    # The add-ons' records, by the first segment of the routes that name them.
    of_addons: dict[str, Model]

    @property
    def traces(self) -> list[str]:
        """What of this account's a page or a result would show if it showed any of it."""
        records = (
            self.seller,
            self.buyer,
            self.contract,
            self.hourly,
            self.invoice,
            self.correction,
            self.register_entry,
            self.filing,
            self.tax_return,
            self.vat_ue_return,
            self.vat_return,
            self.purchase,
            self.polish_purchase,
            *self.of_addons.values(),
        )

        return [
            self.seller.name,
            self.buyer.name,
            self.contract.name,
            self.hourly.name,
            self.invoice.number,
            self.calendar_token,
            self.api_token.name,
            str(self.assistant.get_grant_id()),
            *(trace for traced in TRACED_BY_ADDONS for trace in traced(self.user)),
            *(str(record.pk) for record in records),
        ]


def _patterns() -> dict[str, URLPattern]:
    """Every named URL the application and its add-ons serve."""
    found = {}
    for pattern in served_patterns():
        assert pattern.name, pattern
        found[pattern.name] = pattern

    return found


def _url(pattern: URLPattern, account: Account) -> str:
    """The pattern filled in with this account's record and the period it has records in."""
    route = str(pattern.pattern)
    arguments: dict[str, object] = {}
    for name in pattern.pattern.converters:
        if name == "pk" and pattern.name in EXEMPT:
            # An exempt route's id names nothing an account keeps, such as an invitation, so any
            # id serves the walks that reach it: the logged-out one.
            arguments[name] = 1
        elif name == "pk" and pattern.name in HOURS_ROUTES:
            arguments[name] = account.hourly.pk
        elif name == "pk":
            segment = route.split("/", 1)[0]
            record = account.of_addons.get(segment) or getattr(account, RECORD_BY_SEGMENT[segment])
            arguments[name] = record.pk
        elif name == "grant":
            arguments[name] = account.assistant.get_grant_id()
        else:
            arguments[name] = PARAMETERS[name]

    return reverse(str(pattern.name), kwargs=arguments)


def _snapshot(user: User) -> dict[str, list[dict]]:
    """Every row this user owns, as it stands."""
    return {
        model.__name__: list(model.objects.filter(**{path: user}).order_by("pk").values())
        for model, path in OWNED_BY.items()
    }


class IsolationTestCase(TestCase):
    """An owner and a stranger, each with a full set of records."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        # One rate for the day revenue arises and one for the day the money landed, which both
        # accounts are valued at.
        self.publisher.add_rate("CHF", last_day(INVOICED.month) - datetime.timedelta(days=1), "4.0000")
        self.publisher.add_rate("CHF", PAID_ON - datetime.timedelta(days=1), "4.1000")

        # The invoice each account emails goes with a stand-in for its PDF: what is checked here
        # is who reaches the delivery, and printing one takes a quarter of a second
        # (test_documents.py and test_mail.py print the real one).
        self.enterContext(mock.patch("wad.mail.invoice_pdf", return_value=PRINTED))

        for set_up in SET_UP_BY_ADDONS:
            set_up(self)

        self.owner = self._account("owner", "Alpha")
        self.stranger = self._account("stranger", "Bravo")
        self.client.force_login(self.stranger.user)

    @staticmethod
    def _paid_transfers(seller: Seller) -> None:
        """A month's transfers recorded as paid, one of each kind."""
        ContributionPayment.objects.create(
            seller=seller, paid_on=PAID_ON, covers=INVOICED, social=D("1000.00"), health=D("400.00")
        )
        TaxPayment.objects.create(seller=seller, covers=INVOICED, paid_on=PAID_ON, amount=D("380.00"))
        VatPayment.objects.create(seller=seller, covers=INVOICED, paid_on=PAID_ON, amount=D("230.00"))

    def _account(self, username: str, name: str) -> Account:
        """A user with one of everything, made the way the application makes each."""
        user = User.objects.create_user(username=username, is_staff=True)
        seller = Seller.objects.create(
            user=user,
            name=f"{name} Software",
            address="ul. Przykladowa 1, 00-001 Warszawa",
            country="PL",
            nip="5206611611",
            first_name=name,
            last_name="Kowalski",
            date_of_birth=datetime.date(1985, 3, 14),
            kod_urzedu="0225",
            business_started_on=datetime.date(YEAR - 1, 1, 1),
            # Joined in February, so January's entry was kept elsewhere.
            first_month=month(2),
            email=f"{username}@seller.example.com",
            vat_registered_from=month(2),
            taxes_enabled=True,
        )
        # No tax number, as a buyer invoiced outside KSeF before it was asked about has.
        buyer = Buyer.objects.create(
            user=user,
            name=f"{name} Client AG",
            address="Bahnhofstrasse 1, 8001 Zurich",
            country="CH",
            email=f"{username}@client.example.com",
        )
        contract = make_contract(
            user,
            name=f"{name} contract",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=216,
            start_date=datetime.date(YEAR - 1, 1, 1),
            end_date=datetime.date(YEAR + 1, 12, 31),
            seller=seller,
            buyer=buyer,
            ryczalt_rate=RYCZALT_RATE,
        )
        TimeOff.objects.create(contract=contract, date=DAY_OFF, hours=contract.working_hours_per_day)
        hourly = make_contract(
            user,
            name=f"{name} hourly contract",
            unit=TimeUnit.HOUR,
            max_hours_per_month=120,
            start_date=datetime.date(YEAR - 1, 1, 1),
            end_date=datetime.date(YEAR + 1, 12, 31),
            seller=seller,
            buyer=buyer,
            ryczalt_rate=RYCZALT_RATE,
        )
        LoggedHours.objects.create(contract=hourly, date=DAY_OFF, hours=D("7.5"))

        self.client.force_login(user)

        invoice = store_invoice(contract, month=INVOICED, number=f"{name.upper()}/1/{YEAR}")
        issue_outside_ksef(invoice)
        self._step(reverse("invoice_payment", kwargs={"pk": invoice.pk}), {"paid_on": PAID_ON.isoformat()})
        self._step(
            reverse("invoice_correct", kwargs={"pk": invoice.pk}),
            {
                "reason": "Day count corrected",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["17"],
                "rate": ["800.00"],
            },
        )
        self._step(
            reverse("register_entry_create", kwargs={"pk": seller.pk}),
            {
                "revenue_date": month(1).isoformat(),
                "document": f"{name.upper()}/0/{YEAR}",
                "amount": "100.00",
                "rate": "12",
            },
        )
        self._step(reverse("filing_create", kwargs={"pk": seller.pk, "year": YEAR}))
        self._step(reverse("invoice_deliver", kwargs={"pk": invoice.pk}))
        # Stored as a reminder sent before the payment was recorded is: a paid invoice is never
        # reminded.
        PaymentReminder.objects.create(invoice=invoice, recipient=buyer.email)

        self._paid_transfers(seller)
        ContributionDeclaration.objects.create(seller=seller, month=INVOICED, filed_on=PAID_ON)
        ContributionHoliday.objects.create(seller=seller, month=month(6))
        SickLeave.objects.create(seller=seller, month=month(5), days=3)
        ZusRegistration.objects.create(
            seller=seller,
            effective_on=month(7),
            leaves="ulga",
            joins="preferential",
            leaves_code="05 40 00",
            joins_code="05 70 00",
            filed_on=datetime.date(YEAR, 7, 3),
        )
        of_addons: dict[str, Model] = {}
        for make in MADE_BY_ADDONS:
            of_addons |= make(seller)
        TaxReturn.objects.create(
            seller=seller, year=YEAR - 1, state=TaxReturn.State.FILED, filed_on=datetime.date(YEAR, 4, 20)
        )
        # A return produced, which is what its download and deletion name. Its bytes need only say
        # what it was produced as.
        tax_return = TaxReturn.objects.create(
            seller=seller, year=YEAR, xml=PRODUCED_RETURN, xml_sha256="0" * 64, produced_at=timezone.now()
        )
        vat_ue_return = VatUeReturn.objects.create(
            seller=seller,
            year=YEAR,
            month=INVOICED.month,
            xml=PRODUCED_VAT_UE,
            xml_sha256="0" * 64,
            produced_at=timezone.now(),
        )
        vat_return = VatReturn.objects.create(
            seller=seller,
            year=YEAR,
            month=INVOICED.month,
            xml=PRODUCED_JPK_V7M,
            xml_sha256="0" * 64,
            produced_at=timezone.now(),
            output_vat=97,
            input_vat=97,
            to_pay=0,
            carried_over=0,
            carried_in=0,
        )
        # With every field filled in, and the PDF its download names.
        purchase = Purchase.objects.create(
            seller=seller,
            supplier_name=f"{name} supplier",
            supplier_country="DE",
            supplier_vat_number="811111111",
            description="Servers",
            invoice_number=f"{name} purchase",
            invoice_date=PURCHASED,
            received_on=PURCHASED,
            service_end=PURCHASED,
            paid_on=PURCHASED,
            amount=100,
            currency="EUR",
            deduct=True,
            amount_pln=420,
            rate="4.2",
            rate_table="1/A/NBP/2026",
            rate_date=PURCHASED - datetime.timedelta(days=2),
        )
        PurchaseFile.objects.create(purchase=purchase, name=f"{name}.pdf", content=b"%PDF-1.7")
        polish_purchase = Purchase.objects.create(
            seller=seller,
            supplier_name=f"{name} Polish supplier",
            supplier_country="PL",
            supplier_vat_number="5261040828",
            description="Fuel",
            invoice_number=f"{name} Polish purchase",
            invoice_date=PURCHASED,
            received_on=PURCHASED,
            service_end=PURCHASED,
            paid_on=PURCHASED,
            ksef_number=f"5261040828-{PURCHASED:%Y%m%d}-{uuid.uuid4().hex[:12].upper()}-26",
            amount="123.00",
            net="100.00",
            vat_charged="23.00",
            currency="PLN",
            deduct=True,
            car=True,
            fixed_asset=True,
            deducted_in=PURCHASED.replace(day=1),
            amount_pln="123.00",
            net_pln="100.00",
            vat_charged_pln="23.00",
            corrects=purchase,
        )
        calendar_token = generate_calendar_token()
        CalendarToken.objects.create(user=user, token_hash=hash_token(calendar_token))
        api_token = ApiToken.objects.create(user=user, name=f"{name} assistant", token_hash=hash_token(username))
        assistant = Token(
            type=Token.Type.REFRESH_TOKEN,
            hash=hash_token(f"{username}-assistant"),
            client=Assistant.objects.get_or_create(id="https://chatgpt.com/oauth/client.json", name="ChatGPT")[0],
            user=user,
        )
        assistant.set_grant_id(f"{username}-grant")
        assistant.save()
        NotificationState.objects.create(user=user, key=f"rejected:{invoice.pk}", seen_at=timezone.now())
        EmailReminders.objects.create(user=user, overdue_invoices=False)
        MailLimit.objects.create(user=user, per_day=20)
        self.client.logout()

        return Account(
            user=user,
            seller=seller,
            buyer=buyer,
            contract=contract,
            hourly=hourly,
            invoice=Invoice.objects.get(pk=invoice.pk),
            correction=Invoice.objects.get(corrects=invoice),
            register_entry=RegisterEntry.objects.get(seller=seller),
            filing=Filing.objects.get(seller=seller),
            tax_return=tax_return,
            vat_ue_return=vat_ue_return,
            vat_return=vat_return,
            purchase=purchase,
            polish_purchase=polish_purchase,
            calendar_token=calendar_token,
            api_token=api_token,
            assistant=assistant,
            of_addons=of_addons,
        )

    def _step(self, url: str, data: dict[str, object] | None = None) -> None:
        """Take a step of making an account's records, as its page's form does, and insist it worked."""
        response = self.client.post(url, data or {})

        assert response.status_code < 400, response.content

    def _without_owners_traces(self, text: str) -> None:
        """Insist that nothing identifying the owner's records appears in what was answered."""
        for trace in self.owner.traces:
            assert trace not in text, trace


class UrlWalkTests(IsolationTestCase):
    def test_every_url_is_covered_or_exempt(self) -> None:
        """A URL added later fails here until it is put in one of the three lists."""
        names = set(_patterns())

        assert not REACHED_BY_ID & OWN_PAGES
        assert not REACHED_BY_ID & EXEMPT.keys()
        assert not OWN_PAGES & EXEMPT.keys()
        assert names - (REACHED_BY_ID | OWN_PAGES | EXEMPT.keys()) == set()
        assert (REACHED_BY_ID | OWN_PAGES | EXEMPT.keys()) - names == set()

    def test_every_url_reached_by_id_names_a_record(self) -> None:
        """And every page of the caller's own names none, so neither list hides the other."""
        patterns = _patterns()

        for name in REACHED_BY_ID:
            assert {"pk", "grant"} & patterns[name].pattern.converters.keys(), name
        for name in OWN_PAGES:
            assert not patterns[name].pattern.converters, name

    def test_the_owner_reaches_every_one_of_them(self) -> None:
        """What makes the stranger's 404 mean something: the same URL finds the owner's record.

        Each request runs in a transaction rolled back afterwards, so what one does to the
        records does not decide what the next one finds.
        """
        self.client.force_login(self.owner.user)

        for name, pattern in sorted(_patterns().items()):
            if name not in REACHED_BY_ID:
                continue

            url = _url(pattern, self.owner)
            for method, data in ((self.client.get, {}), (self.client.post, POSTED)):
                with self.subTest(name=name, method=method.__name__), transaction.atomic():
                    assert method(url, data).status_code != 404, url
                    transaction.set_rollback(True)

    def test_the_owners_records_are_not_found_by_another_user(self) -> None:
        self._assert_unreachable(self.client)

    def _assert_unreachable(self, client: Client) -> None:
        """Every URL naming one of the owner's records finds nothing, and changes nothing.

        Never a 200 and never a redirect, which would be the record or somewhere it led to: a
        404, or a 405 where the method is one the URL does not take at all.

        Each request runs in a transaction rolled back afterwards, so a request that did delete
        something cannot hide what the next one would have found.
        """
        before = _snapshot(self.owner.user)

        for name, pattern in sorted(_patterns().items()):
            if name not in REACHED_BY_ID:
                continue

            url = _url(pattern, self.owner)
            for method, data in ((client.get, {}), (client.post, POSTED)):
                with self.subTest(name=name, method=method.__name__), transaction.atomic():
                    assert method(url, data).status_code in {404, 405}, url
                    assert _snapshot(self.owner.user) == before
                    transaction.set_rollback(True)

    def test_the_strangers_own_pages_show_nothing_of_the_owners(self) -> None:
        patterns = _patterns()

        for name in sorted(OWN_PAGES):
            with self.subTest(name=name):
                response = self.client.get(reverse(str(patterns[name].name)), follow=True)

                assert response.status_code == 200
                self._without_owners_traces(response.content.decode())

    def test_the_strangers_calendar_feed_holds_nothing_of_the_owners(self) -> None:
        response = self.client.get(reverse("calendar_feed", kwargs={"token": self.stranger.calendar_token}))

        assert response.status_code == 200
        assert self.stranger.contract.name in response.content.decode()
        self._without_owners_traces(response.content.decode())


class LoggedOutTests(IsolationTestCase):
    """A visitor who is not logged in, walking every URL the application serves."""

    def setUp(self) -> None:
        super().setUp()
        self.client.logout()

    def test_every_url_but_the_public_ones_sends_them_to_log_in(self) -> None:
        """By GET and by POST, and having changed nothing of anybody's on the way.

        A GET is a page, which logging in returns to. A POST is an action, which it does not.

        Each request runs in a transaction rolled back afterwards, so a request that did write
        something cannot hide what the next one would have done.
        """
        login = resolve_url(settings.LOGIN_URL)
        owners = _snapshot(self.owner.user)
        strangers = _snapshot(self.stranger.user)
        users = User.objects.count()

        for name, pattern in sorted(_patterns().items()):
            if name in PUBLIC | DESIGN_PAGES:
                continue

            url = _url(pattern, self.owner)
            for method, data, sent_to in (
                (self.client.get, {}, f"{login}?next={url}"),
                (self.client.post, POSTED, login),
            ):
                with self.subTest(name=name, method=method.__name__), transaction.atomic():
                    response = method(url, data)

                    assert response.status_code == 302, url
                    assert response["Location"] == sent_to
                    assert _snapshot(self.owner.user) == owners
                    assert _snapshot(self.stranger.user) == strangers
                    assert User.objects.count() == users
                    transaction.set_rollback(True)

    def _public(self) -> dict[str, Response]:
        """What each public URL answers the visitor."""
        with self.settings(DEBUG=True):
            designs = {name: self.client.get(reverse(name)) for name in DESIGN_PAGES}

        answers = {
            "calendar_feed": self.client.get(reverse("calendar_feed", kwargs={"token": self.stranger.calendar_token})),
            "guide_chapter": self.client.get(reverse("guide_chapter", kwargs={"name": "taxes"})),
            # Answered by the endpoint itself, which asks for its bearer token.
            "mcp": self.client.post(reverse("mcp"), "{}", content_type="application/json"),
        }
        # The rest are pages at an address of their own.
        answers |= {name: self.client.get(reverse(name)) for name in PUBLIC - answers.keys()}

        return designs | answers

    def test_the_public_urls_answer_them(self) -> None:
        """Each of them, which the walk above passes over, serves the visitor rather than redirecting."""
        answers = self._public()

        assert answers.keys() == PUBLIC | DESIGN_PAGES
        for name, response in answers.items():
            with self.subTest(name=name):
                assert response.status_code == (401 if name == "mcp" else 200)


class FormTests(IsolationTestCase):
    """A form that takes another record's id resolves it among the caller's records only."""

    def _contract_form(self, name: str) -> dict[str, str]:
        return {
            "name": name,
            "max_working_days": "200",
            "working_hours_per_day": "8",
            "start_date": f"{YEAR}-01-01",
            "end_date": f"{YEAR}-12-31",
            "seller": str(self.owner.seller.pk),
            "buyer": str(self.owner.buyer.pk),
        }

    def _assert_owners_parties_unlinked(self) -> None:
        assert not Contract.objects.filter(seller=self.owner.seller).exclude(user=self.owner.user).exists()
        assert not Contract.objects.filter(buyer=self.owner.buyer).exclude(user=self.owner.user).exists()

    def test_a_new_contract_naming_the_owners_parties_is_not_linked_to_them(self) -> None:
        self.client.post(reverse("contract_create"), self._contract_form("Borrowed parties"))

        self._assert_owners_parties_unlinked()
        assert not Contract.objects.filter(user=self.stranger.user, name="Borrowed parties").exists()

    def test_an_edited_contract_naming_the_owners_parties_is_not_linked_to_them(self) -> None:
        seller, buyer = self.stranger.contract.seller, self.stranger.contract.buyer

        self.client.post(
            reverse("contract_settings", kwargs={"pk": self.stranger.contract.pk}),
            self._contract_form(self.stranger.contract.name),
        )

        self._assert_owners_parties_unlinked()
        self.stranger.contract.refresh_from_db()
        assert (self.stranger.contract.seller, self.stranger.contract.buyer) == (seller, buyer)


@override_settings(CANONICAL_HOST=INSTANCE)
class McpTests(CallerMixin, IsolationTestCase):
    """Every tool, called with the stranger's token, answers with nothing of the owner's.

    The token reads and changes records, so the tools that write are walked too. Each account has
    a draft as well, which the tools that change a draft take. The stranger's March ryczałt is not
    recorded, so record_tax_payment has it to record; the owner's is, for remove_tax_payment to
    leave alone. Both accounts are staff's.
    """

    # The arguments naming a record, with which the owner's is asked for.
    IDS = frozenset({"contract_id", "invoice_id", "seller_id", "purchase_id"})

    def setUp(self) -> None:
        super().setUp()
        ApiToken.objects.create(user=self.stranger.user, token_hash=hash_token(TOKEN), can_write=True)
        self.client.logout()
        TaxPayment.objects.filter(seller=self.stranger.seller).delete()

        self.drafts = {}
        for account in (self.owner, self.stranger):
            self.drafts[account.user] = store_invoice(account.contract, month=INVOICED)

        for account in (self.owner, self.stranger):
            TOTP.activate(account.user, generate_totp_secret())

    def _values(self, account: Account) -> dict[str, object]:
        """What the tools' arguments are given, but for the ids of a contract, an invoice, a seller and a
        purchase."""
        return {
            # A purchase taxed in a month kept here, in PLN, which asks NBP nothing.
            **purchases.stored_form(account.purchase),
            "supplier_country": "US",
            "currency": "PLN",
            "deduct": True,
            "month": INVOICED.month,
            "year": YEAR,
            "dates": [DAY_OFF.isoformat()],
            "entries": [{"date": DAY_OFF.isoformat(), "hours": 7.5}],
            "paid_on": PAID_ON.isoformat(),
            "kind": "ryczalt",
        }

    def _calls(self, tool: tools.Tool, account: Account) -> list[dict[str, object]]:
        """The ways of calling a tool with this account's records.

        Its required arguments alone, and then with each id it takes but does not require, one
        at a time: a filter narrowing to the caller's records would otherwise hide a lookup that
        no longer narrows to them, and one filter would hide the other.
        """
        # log_hours is the one tool taking only a contract tracked in hours.
        contract = account.hourly if tool.name == "log_hours" else account.contract
        invoice = {
            "update_invoice_draft": self.drafts[account.user],
            "delete_invoice_draft": self.drafts[account.user],
        }.get(tool.name, account.invoice)
        ids = {
            "contract_id": str(contract.pk),
            "invoice_id": str(invoice.pk),
            "seller_id": str(account.seller.pk),
            "purchase_id": str(account.purchase.pk),
        }
        values = ids | self._values(account)

        required = {key: values[key] for key in tool.schema["required"]}
        optional = [key for key in ids if key in tool.schema["properties"] and key not in required]

        return [required, *({**required, key: ids[key]} for key in optional)]

    def test_every_tool_answers_the_stranger_with_the_strangers_own(self) -> None:
        """Including the ones naming no record, which list whatever the caller has."""
        for tool in tools.catalogue():
            for arguments in self._calls(tool, self.stranger):
                with self.subTest(tool=tool.name, arguments=sorted(arguments)):
                    result = self.call(tool.name, arguments)

                    assert result["isError"] is False, result["content"]
                    self._without_owners_traces(json.dumps(result))

    def test_no_tool_finds_the_owners_records_by_id(self) -> None:
        """Nor changes them: the owner's rows are as they were after every tool that writes."""
        owners = _snapshot(self.owner.user)

        for tool in tools.catalogue():
            for arguments in self._calls(tool, self.owner):
                if not self.IDS & arguments.keys():
                    continue

                with self.subTest(tool=tool.name, arguments=sorted(arguments)):
                    result = self.call(tool.name, arguments)

                    assert result["isError"] is True
                    self._without_owners_traces(json.dumps(result))

        assert _snapshot(self.owner.user) == owners

    def test_a_ksef_number_another_users_purchase_has_is_taken(self) -> None:
        """Two sellers' purchases never share one, and a refusal would say that another has it."""
        number = self.owner.polish_purchase.ksef_number
        self.stranger.polish_purchase.delete()
        arguments = {"purchase_id": str(self.stranger.purchase.pk), "ksef_number": number}
        polish = {"supplier_country": "PL", "supplier_vat_number": "5261040828", "currency": "PLN"}
        amounts = {"amount": 123, "net": 100, "vat_charged": 23, "deduct": True}

        found = self.found("update_purchase", {**arguments, **polish, **amounts})

        assert (found["ksef_number"], found["same_invoice_ids"]) == (number, [])

    def test_the_strangers_invoice_list_is_the_strangers_invoices(self) -> None:
        """Unfiltered, so only the account the token belongs to narrows it."""
        found = self.found("list_invoices")

        listed = {invoice["id"] for invoice in found["invoices"]}
        assert listed == {
            str(pk) for pk in Invoice.objects.filter(user=self.stranger.user).values_list("pk", flat=True)
        }

    def test_the_owners_records_are_there_to_be_found(self) -> None:
        """What makes the stranger's answers mean something: the owner's token finds them."""
        ApiToken.objects.filter(user=self.stranger.user).delete()
        ApiToken.objects.create(user=self.owner.user, token_hash=hash_token(TOKEN))

        found = json.dumps([self.call("list_invoices"), self.call("list_contracts"), self.call("list_sellers")])

        for trace in (self.owner.seller.name, self.owner.contract.name, self.owner.invoice.number):
            assert trace in found, trace
