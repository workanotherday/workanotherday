"""Making an account again from its export: `manage.py import_account`, given the zip on its input.

The export is of the stranger of test_isolation's two accounts, which holds one of every record. The account is deleted,
as its records keep their ids, and made again in an empty one. The owner's stays beside it throughout.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import override_settings

from wad import account_import, disk, export, joining, obligations, purchases, submission, vatue
from wad.management.commands import import_account
from wad.models import (
    Buyer,
    CalendarToken,
    Contract,
    EmailReminders,
    Invoice,
    Purchase,
    PurchaseFile,
    RecordableDocument,
    RegisterEntry,
    Seller,
    TaxPayment,
    TaxReturn,
    VatReturn,
    VatUeReturn,
)
from wad.tests.clock import today_is
from wad.tests.factories import make_contract
from wad.tests.taxpayer import YEAR
from wad.tests.taxpayer import month as month_of
from wad.tests.test_export import INVOICE_UPO, LEFT_OUT, LEFT_OUT_MODELS, STORED_XML, _changed, _filled, _set
from wad.tests.test_isolation import OWNED_BY, IsolationTestCase, _snapshot
from wad.tests.test_joining import JoiningTestCase
from wad.tests.test_pit28 import AFTER_IT, FORM_YEAR
from wad.tests.test_tax_returns import TabTestCase
from wad.tests.test_vat import GERMAN, NOVEMBER, VatTestCase

if TYPE_CHECKING:
    from django.db.models import Model

ADDRESS = "moved@example.com"

# The records of a kind the import makes. The calendar address is created anew.
IMPORTED_MODELS = OWNED_BY.keys() - LEFT_OUT_MODELS.keys() - {CalendarToken}

# What a row filled in holds where another value of the column's kind would not do.
FILLED: dict[str, object] = {
    "state": "rejected",
    "country": "PL",
    "xml": STORED_XML,
    "xml_sha256": hashlib.sha256(STORED_XML).hexdigest(),
    "tax_form": "ryczalt",
    "pkd_codes": ["6210B"],
    "former_vat_registrations": ["2025-02-01"],
    "joining_set_aside": [
        {"business_started_on": "2026-01-05", "first_month": "2026-04-01", "answers": {"joining_zus_answer": True}}
    ],
    "addon_kinds_off": ["a-kind"],
}


def exported(user: User) -> bytes:
    """The account's export, without printing its invoices, which an import doesn't read."""
    with mock.patch.object(export, "invoice_pdf", return_value=b""), export.archive(user) as archive:
        return archive.read()


def contents(zipped: bytes) -> dict[str, Any]:
    """The files of an export, `records.json` read."""
    with zipfile.ZipFile(io.BytesIO(zipped)) as archive:
        files: dict[str, Any] = {name: archive.read(name) for name in archive.namelist()}

    return {**files, "records.json": json.loads(files["records.json"])}


def zipped(files: dict[str, Any]) -> bytes:
    """The files as an export's zip."""
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, json.dumps(content) if name == "records.json" else content)

    return file.getvalue()


def run_import(sent: bytes, email: str = ADDRESS) -> str:
    """What the command prints, given these bytes on its input, which can't seek."""

    class Input(io.RawIOBase):
        def __init__(self) -> None:
            self._rest = io.BytesIO(sent)

        def readable(self) -> bool:
            return True

        def readinto(self, buffer: Any) -> int:  # noqa: ANN401
            return self._rest.readinto(buffer)

    out = io.StringIO()
    with mock.patch("sys.stdin", io.TextIOWrapper(io.BufferedReader(Input()))):
        call_command("import_account", email, stdout=out)

    return out.getvalue()


def delete_account(user: User) -> None:
    """Delete an account with its records, its invoices first, which hold on to the rest."""
    Invoice.objects.filter(user=user, corrects__isnull=False).delete()
    Invoice.objects.filter(user=user).delete()
    Contract.objects.filter(user=user).delete()
    user.delete()


def moved(user: User) -> User:
    """The account exported, deleted and made again in an empty one."""
    sent = exported(user)
    delete_account(user)
    target = User.objects.create_user(username="moved", email=ADDRESS)
    run_import(sent)

    return target


class ImportTestCase(IsolationTestCase):
    def setUp(self) -> None:
        super().setUp()

        # The invoice as sending it would have left it, and each document produced with its own digest.
        digest = hashlib.sha256(STORED_XML).hexdigest()
        Invoice.objects.filter(pk=self.stranger.invoice.pk).update(xml=STORED_XML, xml_sha256=digest, upo=INVOICE_UPO)
        for model in (TaxReturn, VatUeReturn, VatReturn):
            for document in model.objects.filter(seller=self.stranger.seller).exclude(xml=b""):
                model.objects.filter(pk=document.pk).update(xml_sha256=hashlib.sha256(document.xml).hexdigest())

        self.target = User.objects.create_user(username="moved", email=ADDRESS)

    def _deleted(self) -> None:
        delete_account(self.stranger.user)


class RoundTripTests(ImportTestCase):
    def test_an_import_exported_again_is_the_same_export(self) -> None:
        """Every record and document, but the account's own address and calendar feed."""
        sent = exported(self.stranger.user)
        self._deleted()

        run_import(sent)

        before, after = contents(sent), contents(exported(self.target))
        for files in (before, after):
            for key in ("email", "email_addresses", "calendar_feed", "exported_at"):
                del files["records.json"][key]
        assert after == before

    def _rows(self, model: type[Model], user: User) -> list[dict]:
        """The account's rows without the ids nothing refers to, and as an import is to make them."""
        skipped = account_import.NOT_STATED.get(model, frozenset())
        rows = [
            {name: value for name, value in row.items() if name not in skipped}
            for row in model.objects.filter(**{OWNED_BY[model]: user}).values()
        ]

        return sorted(({**row, "user_id": 0} if "user_id" in row else row for row in rows), key=str)

    def _fill(self, model: type[Model]) -> None:
        """Give a row a value other than the default in every column that the import could leave at it."""
        rows = model.objects.filter(**{OWNED_BY[model]: self.stranger.user})
        if model is Invoice:
            rows = rows.filter(corrects__isnull=False)
        elif issubclass(model, RecordableDocument):
            rows = rows.exclude(xml=b"")
        row = rows.order_by("pk")[0]

        changes = {}
        for column in model._meta.concrete_fields:
            value = getattr(row, column.attname)
            if (
                column.primary_key
                or column.is_relation
                or column.name in account_import.NOT_STATED.get(model, ())
                or (_set(value) and (not column.has_default() or value != column.get_default()))
            ):
                continue
            if column.name in FILLED:
                changes[column.name] = FILLED[column.name]
            else:
                changes[column.name] = _changed(column, value) if _set(value) else _filled(column)

        model.objects.filter(pk=row.pk).update(**changes)

    def test_every_field_comes_back(self) -> None:
        """Each column of each row equals the original, but those NOT_STATED leaves at their default and the account it
        is in. A field added to a model later fails here until the import reads it."""
        for based in (self.stranger.vat_ue_return, self.stranger.vat_return):
            correction = type(based).objects.get(pk=based.pk)
            correction._state.adding = True
            correction.id = type(based)._meta.pk.get_default()
            correction.based_on = based
            correction.save()
        for model in IMPORTED_MODELS:
            self._fill(model)

        sent = exported(self.stranger.user)
        before = {model: self._rows(model, self.stranger.user) for model in IMPORTED_MODELS}
        self._deleted()
        run_import(sent)

        for model in IMPORTED_MODELS:
            with self.subTest(model=model.__name__):
                assert before[model]
                assert self._rows(model, self.target) == before[model]

    def test_a_column_not_stated_is_one_the_export_leaves_out(self) -> None:
        """What the walk above skips, each with its reason in test_export. The digest of an XML is left out too, and
        worked out from it."""
        left_out = {model: LEFT_OUT.get(model, {}).keys() - {"xml_sha256"} for model in IMPORTED_MODELS}

        assert {model: names for model, names in left_out.items() if names} == account_import.NOT_STATED

    def test_records_a_page_cannot_tell_apart_keep_their_order(self) -> None:
        """Contracts of one name, and payments and purchases of one day, are listed in the order they were added."""
        user, seller = self.stranger.user, self.stranger.seller
        day = datetime.date(2026, 3, 20)
        for number in range(6):
            make_contract(user, name="Same", seller=seller, buyer=self.stranger.buyer, start_date=day, end_date=day)
            TaxPayment.objects.create(seller=seller, covers=day.replace(day=1), paid_on=day, amount=number + 1)
            Purchase.objects.create(
                seller=seller,
                supplier_name="Same",
                supplier_country="PL",
                invoice_number="1",
                invoice_date=day,
                service_end=day,
                amount=number + 1,
                currency="PLN",
            )

        def listed(owner: User) -> list[list]:
            return [
                list(Contract.objects.filter(user=owner, name="Same").values_list("pk", flat=True)),
                list(TaxPayment.objects.filter(seller__user=owner).values_list("pk", flat=True)),
                list(Purchase.objects.filter(seller__user=owner).values_list("pk", flat=True)),
            ]

        before = listed(user)
        sent = exported(user)
        self._deleted()
        run_import(sent)

        assert listed(self.target) == before

    def test_a_text_stored_empty_comes_back(self) -> None:
        """A form asks for each of these, and a record can be stored without: a draft's buyer without an address, or a
        supplier whose name in KSeF is blank."""
        Invoice.objects.filter(pk=self.stranger.correction.pk).update(buyer_address="", seller_address="")
        self.stranger.invoice.lines.update(description="")
        Purchase.objects.filter(pk=self.stranger.purchase.pk).update(supplier_name="", invoice_number="")
        sent = exported(self.stranger.user)
        self._deleted()

        run_import(sent)

        purchase = Purchase.objects.get(pk=self.stranger.purchase.pk)
        assert (purchase.supplier_name, purchase.invoice_number) == ("", "")
        assert Invoice.objects.get(pk=self.stranger.correction.pk).buyer_address == ""

    def test_the_accounts_reminder_choices_are_replaced(self) -> None:
        EmailReminders.objects.create(user=self.target, tax_dates=False)
        sent = exported(self.stranger.user)
        self._deleted()

        run_import(sent)

        choice = EmailReminders.objects.get(user=self.target)
        assert (choice.tax_dates, choice.overdue_invoices) == (True, False)

    def test_an_export_without_add_ons_or_a_ksef_token_names_none(self) -> None:
        sent = exported(self.stranger.user)
        self._deleted()

        printed = run_import(sent)

        assert "add-ons" not in printed
        assert "KSeF tokens" not in printed

    def test_what_is_left_out_is_said(self) -> None:
        """The KSeF tokens, the calendar address, and the keys of add-ons that hold something, of the account and of a
        seller, each named once."""
        files = contents(exported(self.stranger.user))
        files["records.json"] |= {"bank_connections": [{"id": 1}], "spare": []}
        files["records.json"]["sellers"][0] |= {
            "law_change_answers": [{}],
            "nothing": None,
            "can_reach_ksef": True,
        }
        self._deleted()

        assert run_import(zipped(files)) == (
            f"Imported into {ADDRESS}. Sellers: 1, buyers: 1, contracts: 2, invoices: 2.\n"
            "Not imported:\n"
            "- KSeF tokens. Enter them again on each seller's page.\n"
            "- The calendar address. Create a new one in Settings, and choose again which dates it carries.\n"
            "- Records of add-ons: bank_connections, law_change_answers.\n"
        )


class RefusalTests(ImportTestCase):
    """What is not imported, each time with nothing written."""

    def setUp(self) -> None:
        super().setUp()
        self.files = contents(exported(self.stranger.user))
        self.records = self.files["records.json"]
        self.seller = self.records["sellers"][0]
        self.contract = next(each for each in self.records["contracts"] if each["invoices"])

    def _refused(self, sent: bytes | None = None, email: str = ADDRESS) -> str:
        """Why the export is refused, the instance left as it was."""
        if User.objects.filter(pk=self.stranger.user.pk).exists():
            self._deleted()
        owners = _snapshot(self.owner.user)

        with pytest.raises(CommandError) as refused:
            run_import(zipped(self.files) if sent is None else sent, email)

        assert _snapshot(self.owner.user) == owners
        assert not any(_snapshot(self.target).values())

        return str(refused.value)

    def test_an_address_without_an_account(self) -> None:
        assert self._refused(email="nobody@example.com").startswith("No account logs in with nobody@example.com.")

    def test_an_account_whose_address_is_not_confirmed(self) -> None:
        """It is deleted some days after it signed up, and its records with it."""
        EmailAddress.objects.create(user=self.target, email=ADDRESS, primary=True, verified=False)

        assert f"{ADDRESS} is not confirmed yet." in self._refused()

    def test_an_account_with_records(self) -> None:
        day = datetime.date(2026, 3, 1)
        for make in (
            lambda: Seller.objects.create(user=self.target, name="Kept", country="PL"),
            lambda: Buyer.objects.create(user=self.target, name="Kept", country="PL"),
            lambda: make_contract(
                self.target, seller=self.owner.seller, buyer=self.owner.buyer, start_date=day, end_date=day
            ),
        ):
            record = make()
            with self.subTest(model=type(record).__name__):
                with pytest.raises(CommandError, match="already has records"):
                    run_import(zipped(self.files))
                record.delete()

    def test_a_second_import_of_the_same_export(self) -> None:
        with pytest.raises(CommandError, match="already has these records"):
            run_import(zipped(self.files))
        assert not any(_snapshot(self.target).values())

    def test_an_id_of_another_accounts_record_never_replaces_it(self) -> None:
        self.contract["invoices"][0]["id"] = str(self.owner.invoice.pk)
        self.contract["invoices"][1]["correction"]["corrects_id"] = str(self.owner.invoice.pk)

        assert "already on this instance" in self._refused()

    def test_a_reference_to_another_accounts_record(self) -> None:
        self.contract["buyer"]["id"] = str(self.owner.buyer.pk)

        assert f"refers to {self.owner.buyer.pk}" in self._refused()

    def test_a_reference_to_another_accounts_record_with_none_of_its_kind_in_the_export(self) -> None:
        self.contract["buyer"]["id"] = str(self.owner.buyer.pk)
        self.contract["invoices"] = []
        self.records["contracts"] = [self.contract]
        self.records["buyers"] = []

        assert f"refers to {self.owner.buyer.pk}" in self._refused()

    def test_another_format_or_none(self) -> None:
        for stated, said in (
            (2, "in format 2. This release reads format 1."),
            (None, "no format"),
            (True, "no format"),
        ):
            with self.subTest(stated=stated):
                self.records["format"] = stated
                assert said in self._refused()

    @override_settings(KSEF_ENVIRONMENT="PRODUCTION")
    def test_other_environments(self) -> None:
        assert "with WAD_KSEF_ENVIRONMENT=TEST. Set the same" in self._refused()

    def test_what_is_being_sent(self) -> None:
        number = self.contract["invoices"][0]["number"]
        self.contract["invoices"][0]["state"] = "sending"
        self.seller["vat_returns"][0]["state"] = "sending"

        refused = self._refused()

        assert f"invoice {number}, JPK_V7M for" in refused
        assert "until it has an answer" in refused

    def test_an_accepted_invoice_without_its_upo(self) -> None:
        invoice = next(each for each in self.contract["invoices"] if each["files"]["upo"])
        invoice["state"], invoice["files"]["upo"] = "accepted", None
        invoice["ksef"]["invoice_reference"] = "20260401-EE-0123456789"

        assert f"No UPO yet for invoice {invoice['number']}." in self._refused()

    def test_a_circle_of_corrections(self) -> None:
        first, second = self.contract["invoices"]
        first["correction"] = {"corrects_id": second["id"], "reason": "", "cause": ""}
        second["correction"] = {"corrects_id": first["id"], "reason": "", "cause": ""}

        assert "refers back to itself" in self._refused()

    def test_a_file_that_is_missing_or_damaged(self) -> None:
        path = self.seller["filings"][0]["files"]["xml"]
        pdf = next(each["file"] for each in self.seller["purchases"] if each["file"])
        whole = dict(self.files)

        for broken, content, said in (
            (path, None, "is missing from the zip"),
            (path, b"<open", "is not XML"),
            (path, b"<a/>" + b" " * account_import.LARGEST_DOCUMENT, "is over 10 MB"),
            (pdf, b"<html>", "is not a PDF"),
            ("records.json", None, "records.json is missing"),
        ):
            with self.subTest(broken=broken, said=said):
                self.files = {name: each for name, each in whole.items() if name != broken or content is not None}
                if content is not None:
                    self.files[broken] = content
                assert said in self._refused()

    def test_a_zip_that_is_not_one(self) -> None:
        sent = zipped(self.files)
        flipped = bytearray(sent)
        flipped[60] ^= 0xFF

        assert "received nothing" in self._refused(b"")
        assert "not an export" in self._refused(b"not a zip")
        assert "not an export" in self._refused(sent[: len(sent) // 2])
        assert "can't be read" in self._refused(bytes(flipped))

    def test_a_zip_the_export_does_not_write(self) -> None:
        """One compressed otherwise, and an encrypted one, as its flag says."""
        file = io.BytesIO()
        with zipfile.ZipFile(file, "w", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("records.json", json.dumps(self.records))
        assert "records.json can't be read" in self._refused(file.getvalue())

        encrypted = bytearray(zipped({"records.json": self.records}))
        encrypted[encrypted.rindex(b"PK\x01\x02") + 8] |= 1
        assert "records.json can't be read" in self._refused(bytes(encrypted))

    def test_more_than_an_import_takes(self) -> None:
        sent = zipped(self.files)

        for module, limit, most, said in (
            (import_account, "LARGEST_ZIP", len(sent) - 1, "The export is over"),
            (account_import, "LARGEST_RECORDS", 10, "records.json is over"),
            (account_import, "LARGEST_DOCUMENTS", 100, "The XML and UPO files are over"),
            (purchases, "KEPT_PDFS", 1, "The purchases' PDFs are over"),
        ):
            with self.subTest(limit=limit), mock.patch.object(module, limit, most):
                assert said in self._refused(sent)

    def test_a_disk_without_room(self) -> None:
        """Neither in all, nor for SQLite's log, which the database's empty pages are no room for."""
        for left in ("room", "free"):
            with (
                self.subTest(left=left),
                mock.patch.object(disk, "room", return_value=disk.RESERVED * 10),
                mock.patch.object(disk, "free", return_value=disk.RESERVED * 10),
                mock.patch.object(disk, left, return_value=disk.RESERVED),
            ):
                assert "disk is too full" in self._refused()

    def test_a_terminal_on_the_input(self) -> None:
        """The command says how to send the export, and doesn't wait for it to be typed."""
        with (
            mock.patch("sys.stdin.buffer.isatty", return_value=True, create=True),
            pytest.raises(CommandError, match="Send the export to the command"),
        ):
            call_command("import_account", ADDRESS)

    def test_a_value_its_field_does_not_hold(self) -> None:
        """Each wrong value is refused under the key it stands at, and none reaches the terminal as it is."""
        purchase = self.seller["purchases"][0]
        invoice = self.contract["invoices"][0]
        dates = {"business_started_on": None, "first_month": None}
        wrong: list[tuple[dict, str, object]] = [
            (self.seller, "name", None),
            (self.seller, "name", 5),
            (self.seller, "name", "\ud800"),
            (self.seller, "nip", "1" * 11),
            (self.seller, "taxes_enabled", "1"),
            (self.seller, "created_at", "2026-11-29T08:15:30"),
            (self.seller, "created_at", "0001-01-01T00:00:00+23:00"),
            (self.seller, "tax_form", ""),
            (self.seller, "tax_form", "\x1b[2J"),
            (self.seller, "pkd_codes", {"a": 1}),
            (self.seller, "former_vat_registrations", ["x"]),
            (self.seller, "joining_set_aside", [{}]),
            (self.seller, "joining_set_aside", [{**dates, "answers": {"joining_zus_answer": "yes"}}]),
            (self.seller, "vat_carried_in", 1.5),
            (self.seller, "id", "1"),
            (self.seller, "purchases", None),
            (purchase, "amount", "NaN"),
            (purchase, "amount", "1e9"),
            (purchase, "invoice_date", "2026-02-31"),
            (self.seller["vat_returns"][0], "month", 13),
            (invoice, "vat_treatment", "x"),
            (invoice, "lines", ["line"]),
            (invoice, "payment", None),
            (invoice["files"], "xml", 1),
        ]
        for holder, key, value in wrong:
            with self.subTest(key=key, value=value):
                kept, holder[key] = holder[key], value
                refused = self._refused()
                holder[key] = kept

                assert refused.startswith("Nothing was imported. The export is damaged: ")
                assert key in refused or key == "month"
                assert refused.isprintable()

    def test_a_key_that_is_missing(self) -> None:
        del self.seller["joining_zus_answer"]

        assert "sellers[0] has no joining_zus_answer" in self._refused()

    def test_a_failure_halfway_leaves_nothing(self) -> None:
        self._deleted()

        with (
            mock.patch.object(PurchaseFile, "save", side_effect=RuntimeError("halfway")),
            pytest.raises(RuntimeError, match="halfway"),
        ):
            run_import(zipped(self.files))

        assert not any(_snapshot(self.target).values())


class MovedVatTests(VatTestCase):
    def test_a_filed_month_does_not_read_as_changed(self) -> None:
        self._sale(GERMAN, "1000.00")
        self._polish_purchase("100.00")
        self._filed()
        assert self._status() is vatue.Status.FILED

        self._move()

        assert self._status() is vatue.Status.FILED

        # The digests that came with it are still compared.
        self._purchase("100.00")
        assert self._status() is vatue.Status.CORRECTION

    def test_a_correction_of_a_jpk_v7m_can_still_be_sent(self) -> None:
        self._filed()
        self._purchase("100.00")
        correction = self._produced()

        self._move()

        submission.claim_for_sending(VatReturn.objects.get(pk=correction.pk))

    def test_a_correction_of_a_vat_ue_can_still_be_sent(self) -> None:
        def document(xml: bytes, **fields: object) -> VatUeReturn:
            return VatUeReturn.objects.create(
                seller=self.seller,
                year=2026,
                month=NOVEMBER,
                xml=xml,
                produced_at=datetime.datetime(2027, 1, 12, 9, tzinfo=datetime.UTC),
                **fields,
            )

        reported, changed = [vatue.Row(*GERMAN, 1000)], [vatue.Row(*GERMAN, 1200)]
        filed = document(
            vatue.render(self.seller, 2026, NOVEMBER, reported),
            state=VatUeReturn.State.FILED,
            filed_on=datetime.date(2027, 1, 12),
            rows=reported,
        )
        correction = document(
            vatue.render_correction(self.seller, 2026, NOVEMBER, reported, changed), based_on=filed, rows=changed
        )

        self._move()

        submission.claim_for_sending(VatUeReturn.objects.get(pk=correction.pk))

    def _move(self) -> None:
        self.user = moved(self.user)
        self.seller = Seller.objects.get(user=self.user)


class MovedReturnTests(TabTestCase):
    def test_a_pit_28_paid_on_its_months_stays_paid(self) -> None:
        """A payment recorded on a month after the return was made pays what the return left, as when each was written
        says."""
        self._issued_in(3)
        self._paid_ryczalt(3, "4000.00")
        self._produce()
        produced = TaxReturn.objects.get()
        self._record({"tax_return": str(produced.pk), "filed_on": AFTER_IT.isoformat()})
        since = AFTER_IT + datetime.timedelta(days=1)
        with today_is(since):
            TaxPayment.objects.create(
                seller=self.seller,
                covers=datetime.date(FORM_YEAR, 3, 1),
                paid_on=since,
                amount=decimal.Decimal(800),
            )
        before = self._paid_of(produced)
        assert before.settled

        self.seller = Seller.objects.get(user=moved(self.user))

        assert self._paid_of(produced) == before
        assert not obligations.needs_correction(self.seller, FORM_YEAR)

    def _paid_of(self, tax_return: TaxReturn) -> obligations.ReturnPaid:
        return obligations.return_paid(self.seller, FORM_YEAR, TaxReturn.objects.get(pk=tax_return.pk))


class MovedJoiningTests(JoiningTestCase):
    def test_the_steps_of_joining_mid_year_stay_done(self) -> None:
        """Earlier revenue's check is a digest with the ids of the entries in it."""
        self._finish()
        for number in (2, 3):
            RegisterEntry.objects.create(
                seller=self.seller,
                entered_on=month_of(number),
                revenue_date=datetime.date(YEAR, number, 28),
                document=f"FV/{number}",
                amount=decimal.Decimal(1000),
                rate=decimal.Decimal(12),
            )
        self.seller.joining_register_kept = "typed"
        self.seller.save()
        joining.check_revenue(self.seller, joining.revenue_revision(self.seller))
        before = joining.progress(self.seller)
        assert "Earlier revenue" in {step.name for step in before.steps if step.done}

        self.seller = Seller.objects.get(user=moved(self.user))

        assert joining.progress(self.seller) == before
