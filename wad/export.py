"""Everything an account holds, as one zip to take away.

What a person leaves with, and keeps: Polish invoices have to be kept for five years, and
deleting the account takes every copy held here with it. The zip holds

- `invoices/<number>.pdf`, every invoice rendered as its own page hands it over;
- `invoices/<number>.xml`, the FA(3) XML of every invoice that has it stored, as it was sent;
- `filings/<name>.xml`, every JPK_EWP as it was produced;
- `tax_returns/<name>.xml`, every PIT-28 produced here, as it was produced;
- `vat_ue/<name>.xml`, every VAT-UE and VAT-UEK produced here, as it was produced;
- `jpk_v7m/<name>.xml`, every JPK_V7M produced here, as it was produced;
- `purchases/<supplier> <number>.pdf`, the PDF of every purchase that has one;
- `invoices/UPO/`, `filings/UPO/`, `tax_returns/UPO/`, `vat_ue/UPO/` and `jpk_v7m/UPO/`, the UPO of
  every invoice, JPK_EWP, PIT-28, VAT-UE and JPK_V7M that has one, named as its document is;
- `records.json`, the number of its format (`FORMAT`), the Ministry's environments the instance sends
  to, the account's addresses, its reminder email and calendar feed choices, its sellers
  with their payments, purchases, filings, contribution records, register entries kept elsewhere and
  what the add-ons keep of them (`addons.Addon.export_seller`), its buyers, its contracts with their
  time off and their invoices, each record naming its files, and what the add-ons keep
  of the account (`addons.Addon.export_user`).

The export format page (`wad/templates/wad/export_format.html`) describes this, and changes with it.

The records are stated by the functions the MCP tools state them with, so an assistant and the
export describe a record the same way, and what those leave out is added beside it: the export
holds everything the account entered, and what else making the account again from it takes. A value
is stated as it is stored, a time to the microsecond, as some are compared with each other. Buyers,
filed DRAs and addresses, which no tool lists, are stated here. No KSeF token goes in, sealed or
not, and no session's keys.
"""

from __future__ import annotations

import datetime
import json
import re
import tempfile
import threading
import zipfile
from collections import defaultdict
from typing import TYPE_CHECKING

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from wad import addons, jpk, jpk_v7m, pit28, purchases, vatue
from wad.calendar_utils import POLAND_TZ, now_in_poland
from wad.documents import invoice_pdf

# Private to the MCP tools in the sense that they are the tools' own wording, and shared with
# this module so that the two cannot come to describe one record differently.
from wad.mcp.tools import (
    _contract,
    _day_logged,
    _day_off,
    _delivery,
    _invoice_detail,
    _purchase,
    _seller,
    filings_of,
    payments_of,
)
from wad.models import (
    Buyer,
    CalendarToken,
    Contract,
    ContributionDeclaration,
    EmailReminders,
    Filing,
    Invoice,
    PurchaseFile,
    RecordableDocument,
    RegisterEntry,
    Seller,
    TaxReturn,
    VatReturn,
    VatUeReturn,
)

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping
    from typing import IO

    from django.contrib.auth.models import User
    from django.db.models import Model, QuerySet

# The number of the format `records.json` is in. It goes up whenever a stored value is added to it,
# renamed or removed, as an import reads its own format only.
FORMAT = 1

# What a zip would read as a folder, or a file system cannot hold in a name (Windows refusing the
# most), and an invoice number may carry: it is free text.
UNSAFE = re.compile(r'[/\\:*?"<>|\x00-\x1f]')

# The accounts an export is being made for. One at a time per account: nothing on the page moves
# while one is made, so it is easily asked for again, and each holds one of the worker's threads
# until it is done, so a few clicks would hold all of them. Kept in the process, which with one
# worker is the whole instance, and kept here rather than in the cache, which evicts when full.
_exporting: set[int] = set()
_exporting_lock = threading.Lock()


class InProgressError(Exception):
    """Raised for an export asked for while another of the same account is being made."""


class FullTimeEncoder(DjangoJSONEncoder):
    """Writes a time to the microsecond, which `DjangoJSONEncoder` cuts to the millisecond."""

    def default(self, o: object) -> object:
        if isinstance(o, datetime.datetime):
            return o.isoformat().replace("+00:00", "Z")

        return super().default(o)


def archive(user: User) -> IO[bytes]:
    """The account's records as a zip in a temporary file, every invoice rendered on the way. The
    file goes when the caller closes it.

    Everything is read first, in one transaction, and the invoices are printed from what was
    read: printing takes a while, and records changed meanwhile would otherwise leave the JSON
    describing documents the zip does not hold. What a document is printed from beyond that read
    is the chain of documents it corrects, which issuing a correction fixes for good.

    Raises RenderError where an invoice could not be printed: a zip short of a document reads
    as complete, and the export is what is kept once the account is gone. Raises
    InProgressError while another export of the account is being made.
    """
    with _exporting_lock:
        if user.pk in _exporting:
            raise InProgressError
        _exporting.add(user.pk)

    try:
        return _archive(user)
    finally:
        with _exporting_lock:
            _exporting.discard(user.pk)


def _archive(user: User) -> IO[bytes]:
    file = tempfile.TemporaryFile()  # noqa: SIM115
    try:
        with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as zipped:
            _write(user, zipped)
    except BaseException:
        file.close()
        raise

    file.seek(0)

    return file


def _write(user: User, zipped: zipfile.ZipFile) -> None:
    """Write everything into the zip. The documents kept go in as they are read, so that they are
    never all in memory, and the invoices' PDFs once the transaction is over."""
    with transaction.atomic():
        invoices = list(
            Invoice.objects.filter(user=user)
            .select_related("corrects")
            .prefetch_related("lines", "corrects__lines", "deliveries", "reminders")
            .order_by("issue_date", "created_at")
        )
        names = _file_names({invoice.pk: invoice.number for invoice in invoices})
        records = json.dumps(_records(user, invoices, names, zipped), cls=FullTimeEncoder, indent=2, ensure_ascii=False)

    zipped.writestr("records.json", records)
    for invoice in invoices:
        zipped.writestr(f"invoices/{names[invoice.pk]}.pdf", invoice_pdf(invoice))


# The most bytes taken of the name wanted for a purchase's PDF, whose supplier and invoice number may
# come to more than a file name can be: 255 bytes on most file systems, with the extension and the id
# a name already given takes.
LONGEST_FILE_NAME = 150


def _file_names(wanted: dict[uuid.UUID, str]) -> dict[uuid.UUID, str]:
    """What each record's files are called in its folder of the zip, from the name wanted for it.

    An invoice is called by its number, which is what a person looks for, and that is free
    text. A character no file name can carry becomes `_`, and a trailing dot or space, which
    Windows drops, goes. A name that then comes out like one already given, compared as a
    case-insensitive file system would, takes the record's id, as often as it takes: another
    record may be named like a name with an id on it.
    """
    names: dict[uuid.UUID, str] = {}
    taken: set[str] = set()
    for pk, asked in wanted.items():
        name = UNSAFE.sub("_", asked).rstrip(". ") or str(pk)
        while name.casefold() in taken:
            name = f"{name}_{pk}"

        taken.add(name.casefold())
        names[pk] = name

    return names


def _store(zipped: zipfile.ZipFile, path: str, content: bytes | memoryview | str | None) -> str | None:
    """Put a document kept for a record into the zip at this path, where there is one, and say where."""
    if not content:
        return None

    zipped.writestr(path, content if isinstance(content, str) else bytes(content))

    return path


def _records(user: User, invoices: list[Invoice], names: dict[uuid.UUID, str], zipped: zipfile.ZipFile) -> dict:
    """What `records.json` holds: one object for the whole account."""
    by_contract: defaultdict[uuid.UUID, list[dict]] = defaultdict(list)
    for invoice in invoices:
        by_contract[invoice.contract_id].append(_invoice(invoice, names[invoice.pk], zipped))

    files = {
        **_filing_files(user, zipped),
        **_return_files(user, zipped),
        **_vat_ue_files(user, zipped),
        **_vat_return_files(user, zipped),
        **_purchase_files(user, zipped),
    }
    contracts = Contract.objects.filter(user=user).select_related("seller", "buyer").order_by("name")

    records = {
        "format": FORMAT,
        "environments": environments(),
        "email": user.email,
        "email_addresses": [
            {"email": address.email, "primary": address.primary, "verified": address.verified}
            for address in EmailAddress.objects.filter(user=user).order_by("email")
        ],
        "email_reminders": _email_reminders(user),
        "calendar_feed": _calendar_feed(user),
        "exported_at": now_in_poland().astimezone(datetime.UTC),
        "sellers": [_seller_records(seller, files) for seller in Seller.objects.filter(user=user).order_by("name")],
        "buyers": [_buyer(buyer) for buyer in Buyer.objects.filter(user=user)],
        "contracts": [
            {
                **_contract(contract),
                "rate_rises": contract.rate_rises,
                "gtu_12": contract.gtu_12,
                "related_party": contract.related_party,
                "invoice_email_subject": contract.invoice_email_subject,
                "invoice_email_body": contract.invoice_email_body,
                "reminder_email_subject": contract.reminder_email_subject,
                "reminder_email_body": contract.reminder_email_body,
                # All that is stored, where list_time_off and list_logged_hours leave out what is
                # outside the term.
                "time_off": [
                    _day_off(entry, contract.working_hours_per_day or 8) for entry in contract.time_off.order_by("date")
                ],
                "logged_hours": [_day_logged(entry) for entry in contract.logged_hours.order_by("date")],
                "invoices": by_contract[contract.pk],
            }
            for contract in contracts
        ],
    }

    return addons.joined(records, (addon.export_user(user) for addon in addons.installed()))


def environments() -> dict[str, str]:
    """Where the instance sends each kind of document."""
    return {
        "ksef": settings.KSEF_ENVIRONMENT,
        "jpk": settings.JPK_GATEWAY_ENVIRONMENT,
        "edeklaracje": settings.EDEKLARACJE_ENVIRONMENT,
    }


def _email_reminders(user: User) -> dict:
    """Which reminder emails the account gets: every kind, until it chooses."""
    choice = EmailReminders.objects.filter(user=user).first() or EmailReminders(user=user)

    return {
        "tax_dates": choice.tax_dates,
        "overdue_invoices": choice.overdue_invoices,
        "others_turned_off": choice.addon_kinds_off,
    }


def _calendar_feed(user: User) -> dict | None:
    """What the account's calendar feed carries, without its address. None where it has no feed."""
    feed = CalendarToken.objects.filter(user=user).first()

    if feed is None:
        return None

    return {"time_off": feed.includes_time_off, "tax_dates": feed.includes_deadlines}


def _invoice(invoice: Invoice, name: str, zipped: zipfile.ZipFile) -> dict:
    """One invoice as get_invoice states it, with what that leaves out, and where its files are."""
    detail = _invoice_detail(invoice)

    return {
        **detail,
        "seller_id": invoice.seller_id,
        "buyer_id": invoice.buyer_id,
        "buyer_is_business": invoice.buyer_is_business,
        "created_at": invoice.created_at,
        "frozen_at": invoice.frozen_at,
        "sent_at": invoice.sent_at,
        "settled_at": invoice.settled_at,
        "conversion": {**detail["conversion"], "rate_rises": invoice.rate_rises},
        "deliveries": [
            {**_delivery(delivery), "message_id": delivery.message_id, "pdf_sha256": delivery.pdf_sha256}
            for delivery in invoice.deliveries.all()
        ],
        "reminders": [
            {**_delivery(reminder), "message_id": reminder.message_id, "pdf_sha256": reminder.pdf_sha256}
            for reminder in invoice.reminders.all()
        ],
        "ksef": {**detail["ksef"], "invoice_reference": invoice.invoice_reference},
        "files": {
            "pdf": f"invoices/{name}.pdf",
            "xml": _store(zipped, f"invoices/{name}.xml", invoice.xml),
            "upo": _store(zipped, f"invoices/UPO/{name}.xml", invoice.upo),
        },
    }


def _filing_files(user: User, zipped: zipfile.ZipFile) -> dict[uuid.UUID, dict]:
    """Where each of the account's JPK_EWPs and their UPOs went, by filing."""
    filings = Filing.objects.filter(seller__user=user).select_related("seller")
    called = {each: jpk.filename(each.seller.nip, each.year) for each in filings}

    return _document_files("filings", called, zipped)


def _return_files(user: User, zipped: zipfile.ZipFile) -> dict[uuid.UUID, dict]:
    """Where each of the account's PIT-28s and their UPOs went, by return."""
    returns = TaxReturn.objects.filter(seller__user=user).select_related("seller")
    called = {each: pit28.filename(each.seller.nip, each.year) for each in returns}

    return _document_files("tax_returns", called, zipped)


def _vat_ue_files(user: User, zipped: zipfile.ZipFile) -> dict[uuid.UUID, dict]:
    """Where each of the account's VAT-UE and VAT-UEK returns and their UPOs went, by return. One
    recorded by hand is named as a VAT-UE."""
    returns = VatUeReturn.objects.filter(seller__user=user).select_related("seller")
    called = {
        each: vatue.filename(
            each.seller.nip,
            each.year,
            each.month,
            vatue.purpose_of(bytes(each.xml)) if each.xml else vatue.Purpose.FIRST,
        )
        for each in returns
    }

    return _document_files("vat_ue", called, zipped)


def _vat_return_files(user: User, zipped: zipfile.ZipFile) -> dict[uuid.UUID, dict]:
    """Where each of the account's JPK_V7Ms and their UPOs went, by file."""
    returns = VatReturn.objects.filter(seller__user=user).select_related("seller")
    called = {each: jpk_v7m.filename_of(each) for each in returns}

    return _document_files("jpk_v7m", called, zipped)


def _document_files[T: Filing | RecordableDocument](
    folder: str, called: Mapping[T, str], zipped: zipfile.ZipFile
) -> dict[uuid.UUID, dict]:
    """Where each document filed with the Ministry and its UPO went in the folder, by document.

    Named as the document downloads (`called`), with when it was produced, in Poland, a period being
    allowed several; one recorded by hand, which has no file, with when it was recorded.
    """
    names = _file_names(
        {
            each.pk: f"{name.removesuffix('.xml')}-{_made_at(each).astimezone(POLAND_TZ):%Y%m%d-%H%M%S}"
            for each, name in called.items()
        }
    )

    return {
        each.pk: {
            "xml": _store(zipped, f"{folder}/{names[each.pk]}.xml", each.xml),
            "upo": _store(zipped, f"{folder}/UPO/{names[each.pk]}.xml", each.upo),
        }
        for each in called
    }


def _made_at(document: Filing | RecordableDocument) -> datetime.datetime:
    """When a document was produced, or recorded where it was filed elsewhere."""
    if isinstance(document, RecordableDocument):
        return document.produced_at or document.created_at

    return document.produced_at


def _purchase_files(user: User, zipped: zipfile.ZipFile) -> dict[uuid.UUID, dict]:
    """Where the PDF of each of the account's purchases that has one went, by purchase.

    Each is read on its own, as it may take 5 MB, and goes in as it is: a PDF is compressed inside,
    and compressing it again would lengthen the transaction.
    """
    kept = PurchaseFile.objects.filter(purchase__seller__user=user)
    names = _file_names(
        {
            pk: f"{supplier} {number}".encode()[:LONGEST_FILE_NAME].decode(errors="ignore")
            for pk, supplier, number in kept.values_list("pk", "purchase__supplier_name", "purchase__invoice_number")
        }
    )

    files = {}
    for pk, name in names.items():
        path = f"purchases/{name}.pdf"
        content = kept.values_list("content", flat=True).get(pk=pk)
        zipped.writestr(path, bytes(content), zipfile.ZIP_STORED)
        files[pk] = {"file": path}

    return files


def _with_stored(stated: list[dict], records: QuerySet[Model], *fields: str) -> list[dict]:
    """Each record as the tools state it, with these stored fields, which they leave out, beside it."""
    stored = {each["id"]: each for each in records.values("id", *fields)}

    return [{**each, **stored[each["id"]]} for each in stated]


def _seller_records(seller: Seller, files: dict[uuid.UUID, dict]) -> dict:
    """A seller with everything recorded against it, in every year, and where its documents are."""
    payments = payments_of(seller, {})
    filings = filings_of(seller, {})
    documents = {
        "filings": filings["filings"],
        "tax_returns": _with_stored(filings["tax_returns"], seller.tax_returns.all(), "created_at"),
        "vat_ue_returns": _with_stored(
            filings["vat_ue_returns"], seller.vat_ue_returns.all(), "created_at", "based_on_id"
        ),
        "vat_returns": _with_stored(
            filings["vat_returns"], seller.vat_returns.all(), "created_at", "based_on_id", "records", "declaration"
        ),
    }

    records = {
        **_seller(seller),
        # As stored, where the tools state the month the business started for one never asked for.
        "first_month": seller.first_month,
        "created_at": seller.created_at,
        "address": seller.address,
        "tax_ids": seller.tax_ids,
        "email": seller.email,
        "first_name": seller.first_name,
        "last_name": seller.last_name,
        "date_of_birth": seller.date_of_birth,
        "kod_urzedu": seller.kod_urzedu,
        "vat_ue_registered_from": seller.vat_ue_registered_from,
        "former_vat_registrations": seller.former_vat_registrations,
        "vat_carried_in": seller.vat_carried_in,
        "residence_voivodeship": seller.residence_voivodeship,
        "residence_county": seller.residence_county,
        "residence_commune": seller.residence_commune,
        "residence_street": seller.residence_street,
        "residence_building": seller.residence_building,
        "residence_unit": seller.residence_unit,
        "residence_town": seller.residence_town,
        "residence_postcode": seller.residence_postcode,
        "pesel": seller.pesel,
        "regon": seller.regon,
        "short_name": seller.short_name,
        "insured_elsewhere": seller.insured_elsewhere,
        "insured_elsewhere_from": seller.insured_elsewhere_from,
        "insured_elsewhere_until": seller.insured_elsewhere_until,
        "joining_first_month_confirmed": seller.joining_first_month_confirmed,
        "joining_year_before_saved": seller.joining_year_before_saved,
        "joining_no_december_payment": seller.joining_no_december_payment,
        "joining_zus_answer": seller.joining_zus_answer,
        "joining_register_kept": seller.joining_register_kept,
        "joining_revenue_checked": seller.joining_revenue_checked,
        "earlier_ryczalt_paid": seller.earlier_ryczalt_paid,
        "joining_ryczalt_checked": seller.joining_ryczalt_checked,
        "joining_dras_checked": seller.joining_dras_checked,
        "joining_tax_office_checked": seller.joining_tax_office_checked,
        "joining_set_aside": seller.joining_set_aside,
        "contributions": _with_stored(payments["contributions"], seller.contribution_payments.all(), "created_at"),
        "ryczalt": _with_stored(payments["ryczalt"], seller.tax_payments.all(), "created_at"),
        "vat": _with_stored(payments["vat"], seller.vat_payments.all(), "created_at"),
        # The MCP's payments state the month alone; the export states where the grant was recorded.
        "contribution_holidays": [
            {
                "month": holiday.month,
                "with_december_payment": holiday.with_december_payment,
                "created_at": holiday.created_at,
            }
            for holiday in seller.contribution_holidays.all()
        ],
        "sick_leaves": [
            {"month": leave.month, "days": leave.days, "entered_at": leave.entered_at}
            for leave in seller.sick_leaves.all()
        ],
        **{kind: [{**each, "files": files[each["id"]]} for each in stated] for kind, stated in documents.items()},
        "contribution_declarations": [
            {
                "month": declaration.month,
                "filed_on": declaration.filed_on,
                "health": declaration.health,
                "worked_out": declaration.worked_out,
                "revenue": declaration.revenue,
                "created_at": declaration.created_at,
            }
            for declaration in ContributionDeclaration.objects.filter(seller=seller)
        ],
        "zus_registrations": [
            {
                "effective_on": registration.effective_on,
                "leaves": registration.leaves,
                "joins": registration.joins,
                "leaves_code": registration.leaves_code,
                "joins_code": registration.joins_code,
                "filed_on": registration.filed_on,
                "created_at": registration.created_at,
            }
            for registration in seller.zus_registrations.all()
        ],
        "purchases": [
            {
                **_purchase(purchase),
                "created_at": purchase.created_at,
                "file": None,
                **files.get(purchase.pk, {}),
            }
            for purchase in purchases.with_pdf_names(seller.purchases.all())
        ],
        "register_entries": [
            {
                "id": entry.id,
                "kind": entry.kind,
                "source": entry.source,
                "changed": entry.changed,
                "issued_elsewhere": entry.issued_elsewhere,
                "entered_on": entry.entered_on,
                "revenue_date": entry.revenue_date,
                "document": entry.document,
                "ksef_number": entry.ksef_number,
                "buyer_country": entry.buyer_country,
                "buyer_tax_id": entry.buyer_tax_id,
                "amount": entry.amount,
                "rate": entry.rate,
                "rate_rises": entry.rate_rises,
                "note": entry.note,
                "currency": entry.currency,
                "currency_amount": entry.currency_amount,
                "revenue_rate": entry.revenue_rate,
                "revenue_rate_date": entry.revenue_rate_date,
                "paid_on": entry.paid_on,
                "payment_rate": entry.payment_rate,
                "payment_rate_date": entry.payment_rate_date,
                "created_at": entry.created_at,
                "vat_months_changed_at": entry.vat_months_changed_at,
            }
            for entry in RegisterEntry.objects.filter(seller=seller)
        ],
    }

    return addons.joined(records, (addon.export_seller(seller) for addon in addons.installed()))


def _buyer(buyer: Buyer) -> dict:
    """One buyer, as it stands now. An invoice keeps its own copy of the buyer it was drawn up for."""
    return {
        "id": buyer.id,
        "name": buyer.name,
        "address": buyer.address,
        "country": buyer.country,
        "tax_id": buyer.tax_id,
        "tax_ids": buyer.tax_ids,
        "is_business": buyer.is_business,
        "email": buyer.email,
        "vies_number": buyer.vies_number,
        "vies_result": buyer.vies_result,
        "vies_checked_on": buyer.vies_checked_on,
        "created_at": buyer.created_at,
    }
