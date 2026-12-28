"""The account's export: every invoice's PDF, every document stored for the account, and records.json.

Made by the stranger of test_isolation's two accounts, each holding one of every record, so what
the zip holds is checked against the full set and against the other account's.
"""

from __future__ import annotations

import datetime
import decimal
import functools
import io
import itertools
import json
import string
import uuid
import zipfile
from typing import TYPE_CHECKING
from unittest import mock

from allauth.account.models import EmailAddress, EmailConfirmation
from allauth.idp.oidc.models import Client as Assistant
from allauth.idp.oidc.models import Token
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.db import models, transaction
from django.db.models import Q
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from wad import documents, export, jpk_v7m, keys, vatue
from wad.calendar_utils import POLAND_TZ
from wad.mcp import tools
from wad.models import (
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
    Invite,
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
    UserKey,
    VatPayment,
    VatReturn,
    VatUeReturn,
    WrongCodes,
    ZusRegistration,
)
from wad.tests.factories import seal_token
from wad.tests.pages import refused
from wad.tests.test_account_deletion import reaching_the_user
from wad.tests.test_documents import without_stylesheet
from wad.tests.test_isolation import OWNED_BY, IsolationTestCase

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Model

# The FA(3) XML the stranger's invoice is given, as sending would have frozen it, and the UPOs
# KSeF, the gateway and e-Urzad Skarbowy would have answered with.
STORED_XML = b'<?xml version="1.0" encoding="UTF-8"?><Faktura>BRAVO</Faktura>'
INVOICE_UPO = '<?xml version="1.0" encoding="UTF-8"?><Potwierdzenie>KSeF BRAVO</Potwierdzenie>'
FILING_UPO = '<?xml version="1.0" encoding="UTF-8"?><Potwierdzenie>JPK_EWP BRAVO</Potwierdzenie>'
RETURN_UPO = '<?xml version="1.0" encoding="UTF-8"?><Potwierdzenie>PIT-28 BRAVO</Potwierdzenie>'
JPK_V7M_UPO = '<?xml version="1.0" encoding="UTF-8"?><Potwierdzenie>JPK_V7M BRAVO</Potwierdzenie>'
VAT_UE_UPO = '<?xml version="1.0" encoding="UTF-8"?><Potwierdzenie>VAT-UE BRAVO</Potwierdzenie>'

TOKEN = "20261115-EC-0123456789-ABCDEF0123-45|nip-5206611611|0123456789abcdef"


def _invoices(records: dict) -> list[dict]:
    return [invoice for contract in records["contracts"] for invoice in contract["invoices"]]


def _sellers_lists(records: dict, key: str) -> list[dict]:
    return [entry for seller in records["sellers"] for entry in seller[key]]


def _filing_name(filing: Filing) -> str:
    """A JPK_EWP's name in the zip: the name it downloads under, and when it was produced in Poland."""
    return f"JPK_EWP-{filing.seller.nip}-{filing.year}-{filing.produced_at.astimezone(POLAND_TZ):%Y%m%d-%H%M%S}"


def _return_name(tax_return: TaxReturn) -> str:
    """A PIT-28's name in the zip: the name it downloads under, and when it was produced in Poland, or
    when it was recorded for one filed elsewhere."""
    moment = tax_return.produced_at or tax_return.created_at
    return f"PIT-28-{tax_return.seller.nip}-{tax_return.year}-{moment.astimezone(POLAND_TZ):%Y%m%d-%H%M%S}"


def _vat_ue_name(document: VatUeReturn) -> str:
    """A VAT-UE's name in the zip, as a PIT-28's is named: what it downloads under, and when it was
    produced, or recorded for one filed elsewhere, which is named as a VAT-UE."""
    form = vatue.FORMS[vatue.purpose_of(bytes(document.xml)) if document.xml else vatue.Purpose.FIRST].code
    moment = document.produced_at or document.created_at
    return (
        f"{form}-{document.seller.nip}-{document.year}-{document.month:02}-{moment.astimezone(POLAND_TZ):%Y%m%d-%H%M%S}"
    )


def _vat_return_name(document: VatReturn, correction: int = 0) -> str:
    """A JPK_V7M's name in the zip, as a PIT-28's is named, the month's nth correction numbered."""
    moment = document.produced_at or document.created_at
    called = jpk_v7m.filename(document.seller.nip, document.year, document.month, correction).removesuffix(".xml")

    return f"{called}-{moment.astimezone(POLAND_TZ):%Y%m%d-%H%M%S}"


def _assert_states(exported: object, answered: object) -> None:
    """Insist that the export holds everything answered, stated alike, with anything else beside it."""
    if isinstance(answered, dict):
        assert isinstance(exported, dict)
        for key, value in answered.items():
            assert key in exported, key
            _assert_states(exported[key], value)
    elif isinstance(answered, list):
        assert isinstance(exported, list)
        assert len(exported) == len(answered)
        for each, stated in zip(exported, answered, strict=True):
            _assert_states(each, stated)
    else:
        assert exported == answered


# How many of each kind of record records.json states, read off it. Every kind an account owns
# but those in LEFT_OUT_MODELS.
STATED: dict[type[Model], Callable[[dict], int]] = {
    Buyer: lambda records: len(records["buyers"]),
    CalendarToken: lambda records: int(records["calendar_feed"] is not None),
    EmailReminders: lambda records: int(records["email_reminders"] is not None),
    Contract: lambda records: len(records["contracts"]),
    ContributionDeclaration: lambda records: len(_sellers_lists(records, "contribution_declarations")),
    ContributionHoliday: lambda records: len(_sellers_lists(records, "contribution_holidays")),
    SickLeave: lambda records: len(_sellers_lists(records, "sick_leaves")),
    ContributionPayment: lambda records: len(_sellers_lists(records, "contributions")),
    Delivery: lambda records: sum(len(invoice["deliveries"]) for invoice in _invoices(records)),
    PaymentReminder: lambda records: sum(len(invoice["reminders"]) for invoice in _invoices(records)),
    Filing: lambda records: len(_sellers_lists(records, "filings")),
    Invoice: lambda records: len(_invoices(records)),
    InvoiceLine: lambda records: sum(len(invoice["lines"]) for invoice in _invoices(records)),
    LoggedHours: lambda records: sum(len(contract["logged_hours"]) for contract in records["contracts"]),
    Purchase: lambda records: len(_sellers_lists(records, "purchases")),
    PurchaseFile: lambda records: sum(each["file"] is not None for each in _sellers_lists(records, "purchases")),
    RegisterEntry: lambda records: len(_sellers_lists(records, "register_entries")),
    Seller: lambda records: len(records["sellers"]),
    TaxPayment: lambda records: len(_sellers_lists(records, "ryczalt")),
    TaxReturn: lambda records: len(_sellers_lists(records, "tax_returns")),
    TimeOff: lambda records: sum(len(contract["time_off"]) for contract in records["contracts"]),
    VatPayment: lambda records: len(_sellers_lists(records, "vat")),
    VatReturn: lambda records: len(_sellers_lists(records, "vat_returns")),
    VatUeReturn: lambda records: len(_sellers_lists(records, "vat_ue_returns")),
    ZusRegistration: lambda records: len(_sellers_lists(records, "zus_registrations")),
}


class ExportTests(IsolationTestCase):
    def setUp(self) -> None:
        super().setUp()

        # The stranger's invoice as sending it would have left it, its correction as never sent.
        Invoice.objects.filter(pk=self.stranger.invoice.pk).update(xml=STORED_XML, upo=INVOICE_UPO)

        # The year's JPK_EWP with the UPO it was filed with, and the same year produced again a
        # day later and not sent.
        Filing.objects.filter(pk=self.stranger.filing.pk).update(upo=FILING_UPO)
        self._step(reverse("filing_create", kwargs={"pk": self.stranger.seller.pk, "year": self.stranger.filing.year}))
        self.produced_again = Filing.objects.exclude(pk=self.stranger.filing.pk).get(seller=self.stranger.seller)
        self.produced_again.produced_at = self.stranger.filing.produced_at + datetime.timedelta(days=1)
        self.produced_again.save()

        # A PIT-28 recorded with its UPO, the year before's without, and a later year's produced
        # here and not filed.
        self.tax_return = TaxReturn.objects.get(seller=self.stranger.seller, state=TaxReturn.State.FILED)
        TaxReturn.objects.filter(pk=self.tax_return.pk).update(upo=RETURN_UPO)
        self.earlier_return = TaxReturn.objects.create(
            seller=self.stranger.seller,
            year=self.tax_return.year - 1,
            state=TaxReturn.State.FILED,
            filed_on=datetime.date(self.tax_return.year, 4, 20),
        )
        self.produced_return = self.stranger.tax_return

        # A month's VAT-UE produced here and not filed, and another month's filed elsewhere with
        # its UPO.
        self.produced_vat_ue = self.stranger.vat_ue_return
        self.recorded_vat_ue = VatUeReturn.objects.create(
            seller=self.stranger.seller,
            year=self.produced_vat_ue.year,
            month=self.produced_vat_ue.month - 1,
            state=VatUeReturn.State.FILED,
            filed_on=datetime.date(self.produced_vat_ue.year, self.produced_vat_ue.month, 20),
            upo=VAT_UE_UPO,
            rows=[["DE", "253821484", 100]],
        )

        # A month's JPK_V7M filed, its correction not, and the month before's filed elsewhere, each
        # filed one with its UPO.
        self.filed_vat = self.stranger.vat_return
        self.filed_vat.state, self.filed_vat.upo = VatReturn.State.FILED, JPK_V7M_UPO
        self.filed_vat.filed_on = datetime.date(self.filed_vat.year, self.filed_vat.month + 1, 20)
        self.filed_vat.save()
        self.corrected_vat = self._vat_return(
            self.filed_vat.month,
            based_on=self.filed_vat,
            xml=bytes(self.filed_vat.xml),
            produced_at=timezone.now() + datetime.timedelta(days=1),
        )
        self.recorded_vat = self._vat_return(
            self.filed_vat.month - 1,
            refund=1840,
            state=VatReturn.State.FILED,
            filed_on=self.filed_vat.filed_on,
            upo=JPK_V7M_UPO,
        )

    def _vat_return(self, month: int, **fields: object) -> VatReturn:
        return VatReturn.objects.create(
            seller=self.stranger.seller,
            year=self.filed_vat.year,
            month=month,
            to_pay=0,
            carried_over=0,
            carried_in=0,
            **fields,
        )

    def _export(self) -> zipfile.ZipFile:
        response = self.client.get(reverse("account_export"))

        assert response.status_code == 200, response.content
        assert response["Content-Type"] == "application/zip"
        assert "attachment" in response["Content-Disposition"]

        return zipfile.ZipFile(io.BytesIO(response.getvalue()))

    def _records(self) -> dict:
        return json.loads(self._export().read("records.json"))

    def _documents(self) -> dict[str, str]:
        """What each document's files are called: its invoice number, or its filing's name."""
        filed = Filing.objects.get(pk=self.stranger.filing.pk)

        return {
            "invoice": self.stranger.invoice.number.replace("/", "_"),
            "correction": self.stranger.correction.number,
            "filed": _filing_name(filed),
            "produced_again": _filing_name(self.produced_again),
            "tax_return": _return_name(self.tax_return),
            "produced_return": _return_name(self.produced_return),
            "produced_vat_ue": _vat_ue_name(self.produced_vat_ue),
            "recorded_vat_ue": _vat_ue_name(self.recorded_vat_ue),
            "filed_vat": _vat_return_name(self.filed_vat),
            "corrected_vat": _vat_return_name(self.corrected_vat, correction=1),
            "recorded_vat": _vat_return_name(self.recorded_vat),
        }

    def test_time_recorded_outside_a_contracts_dates_is_included(self) -> None:
        """The export holds every record, where the tools leave out what a shortened contract left behind."""
        for contract in Contract.objects.filter(user=self.stranger.user):
            days = [contract.end_date + datetime.timedelta(days=after) for after in (1, 2)]
            TimeOff.objects.create(contract=contract, date=days[0], hours=contract.working_hours_per_day)
            LoggedHours.objects.create(contract=contract, date=days[1], hours=2)

        for contract in self._records()["contracts"]:
            stored = Contract.objects.get(pk=contract["id"])
            for key, records in (("time_off", stored.time_off), ("logged_hours", stored.logged_hours)):
                dates = [day.isoformat() for day in records.order_by("date").values_list("date", flat=True)]
                assert [entry["date"] for entry in contract[key]] == dates

    def test_it_holds_every_document_exactly_where_the_account_has_one(self) -> None:
        """A PDF for every invoice, and each XML and UPO stored for one: no more, no fewer.

        The correction was never sent, so it has a PDF alone; the JPK_EWP produced again has no
        UPO, the earlier PIT-28 none either, and the PIT-28 produced here and not filed its XML
        alone. A slash in a number is not a folder.
        """
        named = self._documents()

        zipped = self._export()

        assert set(zipped.namelist()) == {
            f"invoices/{named['invoice']}.pdf",
            f"invoices/{named['invoice']}.xml",
            f"invoices/UPO/{named['invoice']}.xml",
            f"invoices/{named['correction']}.pdf",
            f"filings/{named['filed']}.xml",
            f"filings/UPO/{named['filed']}.xml",
            f"filings/{named['produced_again']}.xml",
            f"tax_returns/UPO/{named['tax_return']}.xml",
            f"tax_returns/{named['produced_return']}.xml",
            f"vat_ue/{named['produced_vat_ue']}.xml",
            "purchases/Bravo supplier Bravo purchase.pdf",
            f"vat_ue/UPO/{named['recorded_vat_ue']}.xml",
            f"jpk_v7m/{named['filed_vat']}.xml",
            f"jpk_v7m/UPO/{named['filed_vat']}.xml",
            f"jpk_v7m/{named['corrected_vat']}.xml",
            f"jpk_v7m/UPO/{named['recorded_vat']}.xml",
            "records.json",
        }
        assert zipped.read(f"invoices/{named['invoice']}.pdf").startswith(b"%PDF-")
        assert zipped.read(f"invoices/{named['correction']}.pdf").startswith(b"%PDF-")
        assert zipped.read(f"invoices/{named['invoice']}.xml") == STORED_XML
        assert zipped.read(f"invoices/UPO/{named['invoice']}.xml") == INVOICE_UPO.encode()
        assert zipped.read(f"filings/{named['filed']}.xml") == bytes(self.stranger.filing.xml)
        assert zipped.read(f"filings/UPO/{named['filed']}.xml") == FILING_UPO.encode()
        assert zipped.read(f"filings/{named['produced_again']}.xml") == bytes(self.produced_again.xml)
        assert zipped.read(f"tax_returns/UPO/{named['tax_return']}.xml") == RETURN_UPO.encode()
        assert zipped.read(f"tax_returns/{named['produced_return']}.xml") == bytes(self.produced_return.xml)
        assert zipped.read(f"vat_ue/{named['produced_vat_ue']}.xml") == bytes(self.produced_vat_ue.xml)
        assert zipped.read("purchases/Bravo supplier Bravo purchase.pdf") == bytes(self.stranger.purchase.file.content)
        assert zipped.read(f"vat_ue/UPO/{named['recorded_vat_ue']}.xml") == VAT_UE_UPO.encode()
        assert zipped.read(f"jpk_v7m/{named['filed_vat']}.xml") == bytes(self.filed_vat.xml)
        assert zipped.read(f"jpk_v7m/UPO/{named['filed_vat']}.xml") == JPK_V7M_UPO.encode()

    def test_records_name_the_files_of_each_record(self) -> None:
        records = self._records()
        named = self._documents()

        files = {invoice["number"]: invoice["files"] for invoice in _invoices(records)}
        assert files == {
            self.stranger.invoice.number: {
                "pdf": f"invoices/{named['invoice']}.pdf",
                "xml": f"invoices/{named['invoice']}.xml",
                "upo": f"invoices/UPO/{named['invoice']}.xml",
            },
            self.stranger.correction.number: {"pdf": f"invoices/{named['correction']}.pdf", "xml": None, "upo": None},
        }

        files = {filing["id"]: filing["files"] for filing in _sellers_lists(records, "filings")}
        assert files == {
            str(self.stranger.filing.pk): {
                "xml": f"filings/{named['filed']}.xml",
                "upo": f"filings/UPO/{named['filed']}.xml",
            },
            str(self.produced_again.pk): {"xml": f"filings/{named['produced_again']}.xml", "upo": None},
        }

        files = {each["id"]: each["files"] for each in _sellers_lists(records, "tax_returns")}
        assert files == {
            str(self.tax_return.pk): {"xml": None, "upo": f"tax_returns/UPO/{named['tax_return']}.xml"},
            str(self.earlier_return.pk): {"xml": None, "upo": None},
            str(self.produced_return.pk): {"xml": f"tax_returns/{named['produced_return']}.xml", "upo": None},
        }

        files = {each["id"]: each["files"] for each in _sellers_lists(records, "vat_ue_returns")}
        assert files == {
            str(self.produced_vat_ue.pk): {"xml": f"vat_ue/{named['produced_vat_ue']}.xml", "upo": None},
            str(self.recorded_vat_ue.pk): {"xml": None, "upo": f"vat_ue/UPO/{named['recorded_vat_ue']}.xml"},
        }

        files = {each["id"]: each["files"] for each in _sellers_lists(records, "vat_returns")}
        assert files == {
            str(self.filed_vat.pk): {
                "xml": f"jpk_v7m/{named['filed_vat']}.xml",
                "upo": f"jpk_v7m/UPO/{named['filed_vat']}.xml",
            },
            str(self.corrected_vat.pk): {"xml": f"jpk_v7m/{named['corrected_vat']}.xml", "upo": None},
            str(self.recorded_vat.pk): {"xml": None, "upo": f"jpk_v7m/UPO/{named['recorded_vat']}.xml"},
        }

    def test_records_state_what_the_mcp_tools_leave_out(self) -> None:
        """A sample of each kind: a seller's personal details, a contract's mail wording, an address.

        The field walk below checks every field; this one reads what a few of them say.
        """
        Seller.objects.filter(pk=self.stranger.seller.pk).update(pesel="85031412345", regon="123456785")
        Contract.objects.filter(pk=self.stranger.contract.pk).update(
            invoice_email_subject="Invoice for March", invoice_email_body="Attached."
        )
        EmailAddress.objects.create(user=self.stranger.user, email="bravo@example.com", primary=True, verified=True)

        records = self._records()

        (seller,) = records["sellers"]
        refunds = {each["id"]: each["refund"] for each in seller["vat_returns"]}
        assert (refunds[str(self.filed_vat.pk)], refunds[str(self.recorded_vat.pk)]) == (0, 1840)
        assert seller["address"] == self.stranger.seller.address
        assert seller["email"] == self.stranger.seller.email
        assert seller["date_of_birth"] == self.stranger.seller.date_of_birth.isoformat()  # ty: ignore[missing-union-attribute]
        assert (seller["pesel"], seller["regon"]) == ("85031412345", "123456785")
        contract = next(each for each in records["contracts"] if each["id"] == str(self.stranger.contract.pk))
        assert (contract["invoice_email_subject"], contract["invoice_email_body"]) == ("Invoice for March", "Attached.")
        assert records["email_addresses"] == [{"email": "bravo@example.com", "primary": True, "verified": True}]
        invoice = next(each for each in _invoices(records) if each["id"] == str(self.stranger.invoice.pk))
        assert (invoice["seller_id"], invoice["buyer_id"]) == (
            str(self.stranger.seller.pk),
            str(self.stranger.buyer.pk),
        )

    def test_records_state_every_kind_of_record_the_account_holds(self) -> None:
        """Each in full: as many as the account has, and the account has at least one of each."""
        assert STATED.keys() == OWNED_BY.keys() - LEFT_OUT_MODELS.keys()

        records = self._records()

        for model, stated in STATED.items():
            with self.subTest(model=model.__name__):
                held = model.objects.filter(**{OWNED_BY[model]: self.stranger.user}).count()

                assert held > 0
                assert stated(records) == held

    def test_the_export_format_page_names_every_field_of_the_records(self) -> None:
        """It describes records.json field by field (Data Act article 26(b)), so a field added to the
        export without it fails here."""
        page = self.client.get(reverse("export_format")).content.decode()

        def keys(stated: object) -> set[str]:
            if isinstance(stated, dict):
                return {*stated, *(key for value in stated.values() for key in keys(value))}
            if isinstance(stated, list):
                return {key for value in stated for key in keys(value)}
            return set()

        unnamed = sorted(key for key in keys(self._records()) if f"<code>{key}</code>" not in page)

        assert unnamed == [], " ".join(unnamed)

    def test_a_purchase_from_poland_is_stated_as_it_was_entered(self) -> None:
        (seller,) = self._records()["sellers"]
        (stated,) = [each for each in seller["purchases"] if each["supplier_country"] == "PL"]

        expected = {
            "ksef_number": self.stranger.polish_purchase.ksef_number,
            "net": "100.00",
            "vat_charged": "23.00",
            "net_pln": "100.00",
            "vat_charged_pln": "23.00",
            "vat": None,
            "deduct": True,
            "car": True,
            "fixed_asset": True,
            "deducted_in": stated["vat_month"],
        }
        assert {name: stated[name] for name in expected} == expected

    def test_records_describe_a_record_as_the_mcp_tools_do(self) -> None:
        """The export is built from the tools' own functions, so the two cannot drift apart.

        Everything a tool answers is in the export as the tool states it, down to each entry of
        each list, but for the times, which only the export states in full. The export says more
        than the tools beside it.
        """
        records = self._records()
        user = self.stranger.user

        def answered(name: str, **arguments: str) -> dict:
            tool = tools.find(name)
            assert tool is not None, name
            return json.loads(json.dumps(tool.answer(user, arguments), cls=export.FullTimeEncoder))

        for invoice in _invoices(records):
            _assert_states(invoice, answered("get_invoice", invoice_id=invoice["id"]))

        listed = answered("list_contracts")["contracts"]
        assert len(listed) == len(records["contracts"]) == 2
        for contract, stated in zip(records["contracts"], listed, strict=True):
            _assert_states(contract, stated)
            _assert_states(contract["logged_hours"], answered("list_logged_hours", contract_id=contract["id"])["days"])

        (seller,) = records["sellers"]
        (listed,) = answered("list_sellers")["sellers"]
        _assert_states(seller, listed)
        for name in ("list_filings", "list_payments"):
            stated = answered(name, seller_id=seller["id"])
            del stated["seller_id"]
            _assert_states(seller, stated)

    def test_times_are_stated_to_the_microsecond(self) -> None:
        """Each reads back as what is stored, where the tools cut one to the millisecond. A time on a
        whole second is written without a fraction."""
        in_full = datetime.datetime(2026, 11, 20, 8, 15, 30, 123456, tzinfo=datetime.UTC)
        whole = datetime.datetime(2026, 11, 20, 8, 15, 31, tzinfo=datetime.UTC)
        seller = self.stranger.seller
        TaxPayment.objects.filter(seller=seller).update(created_at=in_full)
        SickLeave.objects.filter(seller=seller).update(entered_at=in_full)
        RegisterEntry.objects.filter(seller=seller).update(created_at=whole, vat_months_changed_at=in_full)
        Filing.objects.filter(pk=self.stranger.filing.pk).update(produced_at=in_full)
        Invoice.objects.filter(pk=self.stranger.invoice.pk).update(created_at=in_full, sent_at=whole)

        records = self._records()

        (stated,) = records["sellers"]
        assert {each["created_at"] for each in stated["ryczalt"]} == {"2026-11-20T08:15:30.123456Z"}
        assert {each["entered_at"] for each in stated["sick_leaves"]} == {"2026-11-20T08:15:30.123456Z"}
        for entry in stated["register_entries"]:
            assert datetime.datetime.fromisoformat(entry["vat_months_changed_at"]) == in_full
            assert entry["created_at"] == "2026-11-20T08:15:31Z"
        filing = next(each for each in stated["filings"] if each["id"] == str(self.stranger.filing.pk))
        assert datetime.datetime.fromisoformat(filing["produced_at"]) == in_full
        invoice = next(each for each in _invoices(records) if each["id"] == str(self.stranger.invoice.pk))
        assert datetime.datetime.fromisoformat(invoice["created_at"]) == in_full
        assert datetime.datetime.fromisoformat(invoice["sent_at"]) == whole
        assert json.loads(tools.serialised({"at": in_full})) == {"at": "2026-11-20T08:15:30.123Z"}

    def test_every_record_states_when_it_was_written(self) -> None:
        """Each kind that keeps it, by the list it is in, beside the record it belongs to."""
        records = self._records()
        (seller,) = records["sellers"]

        def stated(entries: list[dict], key: str = "created_at") -> list[datetime.datetime]:
            return sorted(datetime.datetime.fromisoformat(each[key]) for each in entries)

        def stored(model: type[Model], key: str = "created_at") -> list[datetime.datetime]:
            return sorted(model.objects.filter(**{OWNED_BY[model]: self.stranger.user}).values_list(key, flat=True))

        assert stated(records["sellers"]) == stored(Seller)
        assert stated(records["buyers"]) == stored(Buyer)
        assert stated(_invoices(records)) == stored(Invoice)
        for key, model in (
            ("contributions", ContributionPayment),
            ("ryczalt", TaxPayment),
            ("vat", VatPayment),
            ("contribution_holidays", ContributionHoliday),
            ("contribution_declarations", ContributionDeclaration),
            ("zus_registrations", ZusRegistration),
            ("tax_returns", TaxReturn),
            ("vat_ue_returns", VatUeReturn),
            ("vat_returns", VatReturn),
            ("purchases", Purchase),
            ("register_entries", RegisterEntry),
        ):
            with self.subTest(key=key):
                assert stated(seller[key]) == stored(model)

        assert stated(seller["sick_leaves"], "entered_at") == stored(SickLeave, "entered_at")

    def test_a_jpk_v7m_states_what_it_corrects_and_its_digests(self) -> None:
        """What says whether a correction can still be sent, and whether the month has changed since."""
        VatReturn.objects.filter(pk=self.corrected_vat.pk).update(records="a" * 64, declaration="b" * 64)

        stated = {each["id"]: each for each in _sellers_lists(self._records(), "vat_returns")}

        correction = stated[str(self.corrected_vat.pk)]
        assert correction["based_on_id"] == str(self.filed_vat.pk)
        assert (correction["records"], correction["declaration"]) == ("a" * 64, "b" * 64)
        recorded = stated[str(self.recorded_vat.pk)]
        assert (recorded["based_on_id"], recorded["records"], recorded["declaration"]) == (None, "", "")

    def test_a_vat_ue_states_what_it_corrects(self) -> None:
        VatUeReturn.objects.filter(pk=self.produced_vat_ue.pk).update(based_on=self.recorded_vat_ue)

        stated = {each["id"]: each["based_on_id"] for each in _sellers_lists(self._records(), "vat_ue_returns")}

        assert stated == {
            str(self.produced_vat_ue.pk): str(self.recorded_vat_ue.pk),
            str(self.recorded_vat_ue.pk): None,
        }

    def test_a_first_month_never_chosen_is_stated_as_none(self) -> None:
        """The tools state the month the business started for it, which nobody chose."""
        started = datetime.date(2026, 2, 10)
        Seller.objects.filter(pk=self.stranger.seller.pk).update(business_started_on=started, first_month=None)

        (seller,) = self._records()["sellers"]
        assert (seller["business_started_on"], seller["first_month"]) == ("2026-02-10", None)

        # One chosen is stated without a start date too.
        Seller.objects.filter(pk=self.stranger.seller.pk).update(
            business_started_on=None, first_month=datetime.date(2026, 4, 1)
        )

        (seller,) = self._records()["sellers"]
        assert (seller["business_started_on"], seller["first_month"]) == (None, "2026-04-01")

    def test_a_dras_figure_worked_out_here_is_told_from_one_it_declared(self) -> None:
        declarations = ContributionDeclaration.objects.filter(seller=self.stranger.seller)
        for worked_out in (True, False):
            declarations.update(worked_out=worked_out)

            stated = _sellers_lists(self._records(), "contribution_declarations")

            assert {each["worked_out"] for each in stated} == {worked_out}

    @override_settings(KSEF_ENVIRONMENT="DEMO", JPK_GATEWAY_ENVIRONMENT="TEST", EDEKLARACJE_ENVIRONMENT="PRODUCTION")
    def test_records_name_their_format_and_where_documents_were_sent(self) -> None:
        records = self._records()

        assert records["format"] == 1
        assert records["environments"] == {"ksef": "DEMO", "jpk": "TEST", "edeklaracje": "PRODUCTION"}

    def test_it_holds_nothing_of_another_users(self) -> None:
        zipped = self._export()

        for name in zipped.namelist():
            for trace in self.owner.traces:
                assert trace.replace("/", "_") not in name, (name, trace)

        self._without_owners_traces(zipped.read("records.json").decode())

    def test_it_holds_no_ksef_token_and_nothing_of_the_data_key(self) -> None:
        """Neither the token nor what it is sealed as, nor the wrapped key or its salt."""
        data_key = keys.create(self.stranger.user, "a long password nobody guesses")
        seal_token(self.stranger.seller, TOKEN, data_key)
        sealed = bytes(Seller.objects.get(pk=self.stranger.seller.pk).ksef_token_sealed)
        stored_key = UserKey.objects.get(user=self.stranger.user)

        zipped = self._export()

        for name in zipped.namelist():
            content = zipped.read(name)
            for secret in (TOKEN.encode(), sealed, bytes(stored_key.wrapped), bytes(stored_key.salt)):
                assert secret not in content, name
        assert "ksef_token" not in zipped.read("records.json").decode()

    def test_it_holds_nothing_of_a_ksef_sessions_state(self) -> None:
        """What resumes an interrupted send carries the session's encryption key."""
        state = '{"reference_number": "20261116-SO-BRAVO", "aes_key": "c2Vzc2lvbiBrZXkgQlJBVk8="}'
        Invoice.objects.filter(pk=self.stranger.invoice.pk).update(session_state=state)

        zipped = self._export()

        for name in zipped.namelist():
            assert b"c2Vzc2lvbiBrZXkgQlJBVk8=" not in zipped.read(name), name

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_an_invoice_that_cannot_be_printed_is_said_so_rather_than_left_out(self) -> None:
        """A zip short of a document would read as complete. The failure is logged with the account."""
        with without_stylesheet(), self.assertLogs("wad.views", level="ERROR") as logs:
            response = self.client.get(reverse("account_export"))

        assert (
            refused(response, to=reverse("settings"))
            == "Not exported because of an error on our side. Write to help@example.com."
        )
        (record,) = logs.records
        assert record.getMessage() == f"No export could be produced for user {self.stranger.user.pk}"

    def test_records_changed_while_it_is_printed_are_not_in_it(self) -> None:
        """Everything is read before printing begins, so the JSON describes the documents in the zip.

        The first invoice printed changes the account's records on its way, as another request
        could while an export of many invoices is printed.
        """
        buyer = Buyer.objects.get(pk=self.stranger.buyer.pk)
        named = buyer.name
        paid = ContributionPayment.objects.filter(seller=self.stranger.seller).count()

        def printed_meanwhile(invoice: Invoice) -> bytes:
            Buyer.objects.filter(pk=buyer.pk).update(name="Renamed meanwhile")
            ContributionPayment.objects.get_or_create(
                seller=self.stranger.seller,
                paid_on=self.stranger.invoice.issue_date,
                social=decimal.Decimal("1.00"),
            )
            return documents.invoice_pdf(invoice)

        with mock.patch.object(export, "invoice_pdf", side_effect=printed_meanwhile):
            records = self._records()

        (stated,) = records["buyers"]
        assert stated["name"] == named
        assert len(_sellers_lists(records, "contributions")) == paid

    def test_a_long_supplier_name_makes_a_file_name_a_file_system_can_hold(self) -> None:
        """Three bytes a character here, and a file name holds 255 bytes on most file systems."""
        Purchase.objects.filter(pk=self.stranger.purchase.pk).update(supplier_name="\u6771" * 200)

        zipped = self._export()

        (name,) = (each for each in zipped.namelist() if each.startswith("purchases/"))
        assert name == "purchases/" + "\u6771" * 50 + ".pdf"
        assert zipped.read(name) == bytes(self.stranger.purchase.file.content)

    def test_one_export_at_a_time_per_account(self) -> None:
        """Another asked for while one is being made is refused at once, rather than holding a thread too.

        Asked for from inside the first one's first render, as a second click would arrive. Another
        account's export is not held up by it.
        """
        answered = {}

        def asked_again_meanwhile(invoice: Invoice) -> bytes:
            if not answered:
                answered["same account"] = self.client.get(reverse("account_export"))
                other = Client()
                other.force_login(self.owner.user)
                answered["another account"] = other.get(reverse("account_export"))
            return documents.invoice_pdf(invoice)

        with mock.patch.object(export, "invoice_pdf", side_effect=asked_again_meanwhile):
            self._export()

        assert "already being made" in refused(answered["same account"], to=reverse("settings"))
        assert answered["another account"].status_code == 200

    def test_a_finished_export_lets_the_next_one_be_made(self) -> None:
        """The mark goes with the request, the one that failed included."""
        with without_stylesheet(), self.assertLogs("wad.views", level="ERROR"):
            assert refused(self.client.get(reverse("account_export")), to=reverse("settings"))

        self._export()
        self._export()


# Every model holding rows of an account that the export leaves out whole, and why.
LEFT_OUT_MODELS: dict[type[Model], str] = {
    Assistant: "What an AI assistant's maker publishes about it, the same for every account.",
    ApiToken: "The API tokens' hashes and names: credentials, and the tokens end with the account.",
    Authenticator: (
        "The authenticator app's secret, the security keys and the recovery codes: credentials, ending with the "
        "account."
    ),
    EmailConfirmation: "The key a confirmation mail carries: a credential, and it lapses.",
    MailLimit: "How many emails the account can send its buyers in a day: set by staff, the site's own limit.",
    Invite: "The invitation the account signed up by: the site's record of letting it in.",
    NotificationState: "Which of the bell's notifications were seen and emailed: the site's bookkeeping.",
    Token: "The tokens' hashes of the AI assistants connected by logging in: credentials, ending with the account.",
    WrongCodes: "How many wrong two-factor codes the account was given today: the site's own limit.",
    UserKey: "The data key KSeF tokens are sealed under, wrapped under the password: a credential.",
}

ACCESS = "What the site lets the account do, which ends with the account."
DIGEST = "The SHA-256 of the stored XML, which is in the zip."
INTERNAL_KEY = "A key nothing refers to: the record is stated under what it belongs to."
SENDS = "How many times the return was sent, which tells a page opened before the last send: the site's bookkeeping."
# For the models of add-ons, whose suites read it from here.
WRITTEN = "When the row was written, which is the site's bookkeeping: the record's own dates are stated."

# Every field the export leaves out of the models it holds, and why.
LEFT_OUT: dict[type[Model], dict[str, str]] = {
    User: {
        "id": "The site's own number for the account, which nothing in the export refers to.",
        "password": "The password's hash: a credential.",
        "username": "Made from the address at signup, and neither shown nor logged in with.",
        "first_name": "Never asked for: signing up takes an address and a password.",
        "last_name": "Never asked for: signing up takes an address and a password.",
        "last_login": "When the account last logged in: the site's bookkeeping.",
        "date_joined": "When the account was made: the site's bookkeeping.",
        "is_active": ACCESS,
        "is_staff": ACCESS,
        "is_superuser": ACCESS,
        "groups": ACCESS,
        "user_permissions": ACCESS,
    },
    EmailAddress: {"id": INTERNAL_KEY},
    CalendarToken: {"id": INTERNAL_KEY, "token_hash": "The hash of the feed's address: a credential."},
    EmailReminders: {"id": INTERNAL_KEY},
    Seller: {"ksef_token_sealed": "The KSeF token, sealed: a credential."},
    LoggedHours: {"id": INTERNAL_KEY},
    TimeOff: {"id": INTERNAL_KEY},
    Invoice: {
        "xml_sha256": DIGEST,
        "session_state": (
            "What resumes an interrupted send to KSeF, the session's encryption key among it, which "
            "means nothing once the send is settled."
        ),
        "demo_real_ksef": (
            "Which KSeF the demo sends the invoice to and asks about it: false everywhere else, and an account "
            "of the demo is not made again elsewhere."
        ),
    },
    InvoiceLine: {"id": INTERNAL_KEY},
    Delivery: {"id": INTERNAL_KEY},
    PaymentReminder: {"id": INTERNAL_KEY},
    ContributionHoliday: {"id": INTERNAL_KEY},
    SickLeave: {"id": INTERNAL_KEY},
    ContributionDeclaration: {"id": INTERNAL_KEY},
    Filing: {"xml_sha256": DIGEST},
    TaxReturn: {"xml_sha256": DIGEST, "sends": SENDS},
    VatUeReturn: {"xml_sha256": DIGEST, "sends": SENDS},
    VatReturn: {"xml_sha256": DIGEST},
    ZusRegistration: {"id": INTERNAL_KEY},
}


def _fields(model: type[Model]) -> list[models.Field]:
    return [*model._meta.concrete_fields, *model._meta.many_to_many]


def _ids(stated: object) -> set[str]:
    """Every id the records state as a record's own, under `id`: a `seller_id` refers to one."""
    if isinstance(stated, dict):
        return {
            *(str(value) for key, value in stated.items() if key == "id"),
            *(found for value in stated.values() for found in _ids(value)),
        }
    if isinstance(stated, list):
        return {found for value in stated for found in _ids(value)}

    return set()


def _set(value: object) -> bool:
    """Whether a field holds something, rather than nothing or the empty value of its kind."""
    return value is not None and value not in ("", b"", [])


def _nothing(field: models.Field) -> list[object]:
    """Each way the field may hold nothing. Any text may be empty, required or not: a draft keeps the empty
    address of its seller or buyer. Of the documents, which are bytes, a null one is the same as an empty
    one: there is none."""
    nothing: list[object] = [None] if field.null else []
    if isinstance(field, (models.CharField, models.TextField)):
        nothing.append("")
    elif field.blank and isinstance(field, models.JSONField):
        nothing.append([])
    elif field.blank and isinstance(field, models.BinaryField) and not field.null:
        nothing.append(b"")

    return nothing


def _changed(field: models.Field, value: object) -> object:  # noqa: PLR0911
    """Another value of the field, as like the one given as can be: set where it is set."""
    others = [choice for choice, _ in field.choices or () if choice not in {value, ""}]
    if others:
        return others[0]
    # A field with a single choice, `Seller.tax_form` while ryczałt is the only one built, is
    # changed as the text it is stored as below: the update writing it does not check choices.
    if isinstance(field, models.BooleanField):
        return not value
    if isinstance(field, models.JSONField):
        # A list with one more item, as `VatUeReturn.rows` holds one more row.
        assert isinstance(value, list)
        return [*value, ["DE", "253821484", 1]]
    if isinstance(field, models.DateTimeField):
        # The least the database keeps, so a time cut short on the way is found.
        return value + datetime.timedelta(microseconds=1)  # ty: ignore[unsupported-operator]
    if isinstance(field, models.DateField):
        return value + datetime.timedelta(days=1)  # ty: ignore[unsupported-operator]
    if isinstance(field, (models.DecimalField, models.IntegerField)):
        return value + 1  # ty: ignore[unsupported-operator]
    if isinstance(field, models.BinaryField):
        # A trailing newline, which leaves a document one that parses, as what is read off it needs.
        return bytes(value) + b"\n"  # ty: ignore[invalid-argument-type]
    if isinstance(field, (models.CharField, models.TextField)):
        assert isinstance(value, str)
        # A digit stays a digit, so a number stays one its field takes.
        last = value[-1]
        if last in string.digits:
            last = string.digits[(int(last) + 1) % 10]
        elif last == "Z":
            last = "Y"
        else:
            last = "Z"

        return value[:-1] + last

    msg = f"No way to change {field.model.__name__}.{field.name}, a {type(field).__name__}: teach _changed one"
    raise AssertionError(msg)


def _filled(field: models.Field) -> object:  # noqa: PLR0911
    """A value of the field that is set, for one the account's rows leave empty."""
    if field.choices:
        return next(choice for choice, _ in field.choices if choice)
    if isinstance(field, models.BooleanField):
        # A null one, `Seller.joining_zus_answer` while not answered.
        return True
    if isinstance(field, models.DateTimeField):
        # Inside a millisecond, so that one more microsecond is lost where the time is cut short.
        return datetime.datetime(2020, 1, 1, 0, 0, 0, 123456, tzinfo=datetime.UTC)
    if isinstance(field, models.DateField):
        return datetime.date(2020, 1, 1)
    if isinstance(field, (models.DecimalField, models.IntegerField)):
        return 1
    if isinstance(field, models.BinaryField):
        return b"Y"
    if isinstance(field, models.JSONField):
        return [["DE", "253821484", 1]]

    return "Y"


# What gives the walk below the rows of an add-on's models for a foreign key to be pointed at
# (`FieldWalkTests.elsewhere`), and a row setting each of their own, which the add-on's suite fills in.
ELSEWHERE_OF_ADDONS: list[Callable[[FieldWalkTests], None]] = []


class FieldWalkTests(IsolationTestCase):
    """Every field of every model holding the account's rows is in the export or left out with a reason.

    A field is in the export when changing it changes the export. Changed from one set value to
    another, so what is stated only as whether it is set (`has_upo`) does not pass for the field
    being stated, and to nothing where it may hold that, so nothing is told apart from every value.
    A field added later fails here until it is exported, which `export.FORMAT` goes up with, or
    listed in LEFT_OUT.
    """

    def setUp(self) -> None:
        super().setUp()

        # Every document set, so each is changed from one stored value to another.
        Invoice.objects.filter(pk=self.stranger.invoice.pk).update(xml=STORED_XML, upo=INVOICE_UPO)
        Filing.objects.filter(pk=self.stranger.filing.pk).update(upo=FILING_UPO)
        TaxReturn.objects.filter(seller=self.stranger.seller).update(upo=RETURN_UPO)
        EmailAddress.objects.create(user=self.stranger.user, email="bravo@example.com", primary=True, verified=True)

        # What a foreign key is pointed at instead: an account of nothing, so a row moved to it
        # meets no number or month it already has, and another of the account's own sellers,
        # buyers, contracts and invoices, each named apart so the order they are listed in does
        # not depend on which was written first.
        self.elsewhere: dict[type[Model], Model] = {
            User: User.objects.create_user(username="elsewhere"),
            Seller: self.copy(self.stranger.seller, name=f"{self.stranger.seller.name} spare"),
            Buyer: self.copy(self.stranger.buyer, name=f"{self.stranger.buyer.name} spare"),
            Contract: self.copy(self.stranger.contract, name=f"{self.stranger.contract.name} spare"),
            Invoice: self.copy(self.stranger.invoice, number=f"{self.stranger.invoice.number}-spare"),
        }
        contribution = ContributionPayment.objects.get(seller=self.stranger.seller)
        ryczalt = TaxPayment.objects.get(seller=self.stranger.seller)
        vat = VatPayment.objects.get(seller=self.stranger.seller)
        bought = self.stranger.purchase
        self.elsewhere |= {
            ContributionPayment: self.copy(contribution, paid_on=contribution.paid_on + datetime.timedelta(days=1)),
            TaxPayment: self.copy(ryczalt, paid_on=ryczalt.paid_on + datetime.timedelta(days=1)),
            VatPayment: self.copy(vat, paid_on=vat.paid_on + datetime.timedelta(days=1)),
            Purchase: self.copy(bought, invoice_number=f"{bought.invoice_number}-spare"),
            VatUeReturn: self.copy(self.stranger.vat_ue_return),
            VatReturn: self.copy(self.stranger.vat_return),
        }

        # A correction of each, which names the document it was made from.
        self.copy(self.stranger.vat_ue_return, based_on=self.stranger.vat_ue_return)
        self.copy(self.stranger.vat_return, based_on=self.stranger.vat_return)

        for add in ELSEWHERE_OF_ADDONS:
            add(self)

    @staticmethod
    def copy(record: Model, **changes: object) -> Model:
        """Another row like this one, written a day after the newest of its kind, so that a time moved
        by a microsecond changes neither the order of the rows nor what is counted off it."""
        copied = type(record).objects.get(pk=record.pk)
        copied.pk = uuid.uuid4()
        copied._state.adding = True
        if hasattr(record, "created_at"):
            newest = type(record).objects.aggregate(newest=models.Max("created_at"))["newest"]
            changes = {"created_at": newest + datetime.timedelta(days=1), **changes}
        for name, value in changes.items():
            setattr(copied, name, value)
        copied.save()

        return copied

    def _exported(self) -> dict[str, object]:
        """Everything in the export but when it was made, and the PDFs, which are printed from the records.

        Printing them all for every field would take minutes, and what a PDF shows is what the
        records state.
        """
        user = User.objects.get(pk=self.stranger.user.pk)
        with mock.patch.object(export, "invoice_pdf", return_value=b""):
            zipped = zipfile.ZipFile(export.archive(user))

        contents: dict[str, object] = {name: zipped.read(name) for name in zipped.namelist()}
        records = json.loads(contents.pop("records.json"))  # ty: ignore[invalid-argument-type]
        del records["exported_at"]

        return {"records.json": records, **contents}

    def _exported_with(self, row: Model, field: models.Field, value: object) -> dict[str, object]:
        """The export with the row's field holding this value, the database left as it was."""
        with transaction.atomic():
            type(row).objects.filter(pk=row.pk).update(**{field.attname: value})
            exported = self._exported()
            transaction.set_rollback(True)

        return exported

    def _rows(self, model: type[Model]) -> list[Model]:
        """The account's own rows of the model, but those made here to point foreign keys at."""
        if model is User:
            return [self.stranger.user]

        reaching = functools.reduce(Q.__or__, (Q(**{path: self.stranger.user}) for path in reaching_the_user()[model]))
        rows = model.objects.filter(reaching).distinct().order_by("pk")
        if model in self.elsewhere:
            rows = rows.exclude(pk=self.elsewhere[model].pk)

        return list(rows)

    def _unstated(self, walked: list[type[Model]]) -> list[str]:
        """Every field of these models that is neither left out nor stated differently for each value it
        is given: the one it has, another, and nothing where it may hold that."""
        exported = self._exported()
        unstated = []
        for model in walked:
            rows = self._rows(model)
            assert rows, f"The account has no {model.__name__} to change"

            for field in _fields(model):
                if field.name in LEFT_OUT.get(model, {}):
                    continue

                # A row holding something in the field, where one does.
                row = next((row for row in rows if _set(getattr(row, field.attname))), rows[0])
                current = getattr(row, field.attname)

                if field.primary_key:
                    if str(current) not in _ids(exported["records.json"]):
                        unstated.append(f"{model.__name__}.{field.name}")
                    continue

                before = exported
                if field.is_relation:
                    assert current is not None, f"No {model.__name__} of the account's has a {field.name}"
                    other = self.elsewhere[field.related_model].pk  # ty: ignore[invalid-argument-type]
                elif _set(current):
                    other = _changed(field, current)
                else:
                    filled = _filled(field)
                    before = self._exported_with(row, field, filled)
                    other = _changed(field, filled)

                others = [other, *_nothing(field)]
                stated = [before, *(self._exported_with(row, field, value) for value in others)]
                if any(one == another for one, another in itertools.combinations(stated, 2)):
                    unstated.append(f"{model.__name__}.{field.name}")

        return unstated

    def test_the_export_is_the_same_twice(self) -> None:
        """What makes a change to it mean something: nothing moves in it but what was changed."""
        assert self._exported() == self._exported()

    def test_every_field_is_exported_or_left_out_with_a_reason(self) -> None:
        walked = [User, *(model for model in reaching_the_user() if model not in LEFT_OUT_MODELS)]

        assert self._unstated(walked) == []

    def test_a_field_neither_exported_nor_left_out_is_found(self) -> None:
        """What the walk is for: a buyer's address dropped from the export is named."""
        stated = export._buyer

        def without_address(buyer: Buyer) -> dict:
            return {key: value for key, value in stated(buyer).items() if key != "address"}

        with mock.patch.object(export, "_buyer", side_effect=without_address):
            assert self._unstated([Buyer]) == ["Buyer.address"]

    def test_a_time_cut_short_is_found(self) -> None:
        """What the walk's smallest change of a time is for: one stated to the millisecond is named."""
        # Fixed, as a microsecond more than one ending in 999 is the next millisecond.
        Buyer.objects.filter(pk=self.stranger.buyer.pk).update(
            created_at=datetime.datetime(2026, 11, 20, 8, 15, 30, 123456, tzinfo=datetime.UTC)
        )
        stated = export._buyer

        def cut(buyer: Buyer) -> dict:
            return json.loads(tools.serialised(stated(buyer)))

        with mock.patch.object(export, "_buyer", side_effect=cut):
            assert self._unstated([Buyer]) == ["Buyer.created_at"]

    def test_nothing_stated_as_a_default_is_found(self) -> None:
        """What the walk's change to nothing is for: a buyer whose type was never chosen, stated as a
        business, is named."""
        stated = export._buyer

        def defaulted(buyer: Buyer) -> dict:
            return {**stated(buyer), "is_business": buyer.is_business is not False}

        Buyer.objects.filter(pk=self.stranger.buyer.pk).update(is_business=True)
        with mock.patch.object(export, "_buyer", side_effect=defaulted):
            assert self._unstated([Buyer]) == ["Buyer.is_business"]

    def test_nothing_stated_as_the_other_value_is_found(self) -> None:
        """What comparing every two exports is for: a purchase nobody said is deducted, stated as one
        that is not, is named though the purchase walked is deducted."""
        stated = export._purchase

        def defaulted(purchase: Purchase) -> dict:
            return {**stated(purchase), "deduct": bool(purchase.deduct)}

        Purchase.objects.filter(seller=self.stranger.seller).update(deduct=True)
        with mock.patch.object(export, "_purchase", side_effect=defaulted):
            assert self._unstated([Purchase]) == ["Purchase.deduct"]

    def test_what_is_left_out_is_of_the_models_walked(self) -> None:
        """Every entry names a field there is, of a model holding the account's rows, so none goes stale."""
        reaching = {User, *reaching_the_user()}

        assert LEFT_OUT_MODELS.keys() <= reaching
        for model, fields in LEFT_OUT.items():
            assert model in reaching, model
            assert model not in LEFT_OUT_MODELS, model
            assert fields.keys() <= {field.name for field in _fields(model)}, model


class FileNameTests(SimpleTestCase):
    def test_numbers_that_come_out_alike_are_told_apart_by_their_id(self) -> None:
        """A slash and an underscore, and two cases a case-insensitive file system would merge."""
        invoices = [
            Invoice(id=uuid.uuid4(), number="FV/1"),
            Invoice(id=uuid.uuid4(), number="FV_1"),
            Invoice(id=uuid.uuid4(), number="fv_1"),
            Invoice(id=uuid.uuid4(), number="FV/2"),
        ]

        names = export._file_names({invoice.pk: invoice.number for invoice in invoices})

        assert names == {
            invoices[0].pk: "FV_1",
            invoices[1].pk: f"FV_1_{invoices[1].pk}",
            invoices[2].pk: f"fv_1_{invoices[2].pk}",
            invoices[3].pk: "FV_2",
        }

    def test_a_number_like_a_name_with_an_id_on_it_is_told_apart_too(self) -> None:
        """The third comes out as the first's number, so it takes its id once more."""
        third = uuid.uuid4()
        invoices = [
            Invoice(id=uuid.uuid4(), number=f"FV_1_{third}"),
            Invoice(id=uuid.uuid4(), number="FV/1"),
            Invoice(id=third, number="FV_1"),
        ]

        names = export._file_names({invoice.pk: invoice.number for invoice in invoices})

        assert len({name.casefold() for name in names.values()}) == len(invoices)
        assert names[third] == f"FV_1_{third}_{third}"

    def test_a_number_no_file_system_can_hold_as_it_is_is_made_one_that_can(self) -> None:
        """Windows refuses these characters and drops a trailing dot or space; a name of nothing is the id."""
        invoices = [
            Invoice(id=uuid.uuid4(), number='A:B*C?D"E<F>G|H\\I'),
            Invoice(id=uuid.uuid4(), number="FV 1. "),
            Invoice(id=uuid.uuid4(), number=". ."),
        ]

        names = export._file_names({invoice.pk: invoice.number for invoice in invoices})

        assert list(names.values()) == ["A_B_C_D_E_F_G_H_I", "FV 1", str(invoices[2].pk)]


class ExportedChoicesTests(TestCase):
    def test_an_account_that_chose_nothing_gets_every_reminder_and_has_no_feed(self) -> None:
        user = User.objects.create_user(username="owner", email="owner@example.com")

        with zipfile.ZipFile(export.archive(user)) as zipped:
            records = json.loads(zipped.read("records.json"))

        assert records["email_reminders"] == {"tax_dates": True, "overdue_invoices": True, "others_turned_off": []}
        assert records["calendar_feed"] is None
