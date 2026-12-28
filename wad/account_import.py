"""Making an account's records again from its export (`wad/export.py`), on this instance.

The zip comes from outside, so nothing in it is trusted: only the files its records name are read, each up to a
limit and never extracted, and every value is checked before anything is written. What can't be imported is refused
whole (`RefusedError`), with what to do about it.

A field is read by its own name, or by the key `KEYS` gives it. A key or a file that is missing refuses the import, so
that no field falls back to its default without a word, and a field added to a model is read from the day the export
states it.

The records keep their ids, which the checks of Joining mid-year are digests of (`joining.CHECKED_COLUMNS`), and are
inserted in the order of the export, which lists what a page can't tell apart by date in the order it was added.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import re
import struct
import uuid
import zipfile
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any, NoReturn, cast

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from lxml import etree

from wad import disk, export, joining, purchases, schema, submission, uploads
from wad.ksef.invoice import VatTreatment
from wad.models import (
    Buyer,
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
    PaymentReminder,
    Purchase,
    PurchaseFile,
    RegisterEntry,
    Seller,
    SickLeave,
    TaxDocument,
    TaxPayment,
    TaxReturn,
    TimeOff,
    VatPayment,
    VatReturn,
    VatUeReturn,
    ZusRegistration,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

# Where the steps are, and which release reads which format.
STEPS = "https://github.com/workanotherday/workanotherday/blob/main/docs/configuration.md#moving-an-account-here"

# The most taken of each part of an export. An account keeps up to `purchases.KEPT_PDFS` of purchases' PDFs, and the
# rest of the zip is the printed invoices and the documents. 50 MB of records are about 50,000 invoices or register
# entries.
MEGABYTE = 1024 * 1024
LARGEST_ZIP = 500 * MEGABYTE
LARGEST_RECORDS = 50 * MEGABYTE
LARGEST_DOCUMENT = 10 * MEGABYTE
# Of the XML and UPOs together, which are held in memory until they are written. The PDFs are read one at a time.
LARGEST_DOCUMENTS = 100 * MEGABYTE

# What the export writes. The other methods are decompressed without a limit on what comes out.
COMPRESSIONS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})

# What reading a zip that is not one, or a damaged one, raises: encrypted files a RuntimeError, what zipfile doesn't
# read a NotImplementedError, and a name in no encoding a ValueError.
DAMAGE = (zipfile.BadZipFile, zlib.error, struct.error, EOFError, RuntimeError, ValueError)

# The most of a text from the export a message quotes.
QUOTED = 100

FIGURE = re.compile(r"-?[0-9]+(\.[0-9]+)?")

# The variable that sets each of the environments an export names (`export.environments`).
ENVIRONMENT_VARIABLES = {
    "ksef": "WAD_KSEF_ENVIRONMENT",
    "jpk": "WAD_JPK_GATEWAY_ENVIRONMENT",
    "edeklaracje": "WAD_EDEKLARACJE_ENVIRONMENT",
}

# The key the export states a field under where that is not the field's own name, by its column. A dot leads into the
# object under the key.
KEYS: dict[type[models.Model], dict[str, str]] = {
    EmailReminders: {"addon_kinds_off": "others_turned_off"},
    Contract: {"seller_id": "seller.id", "buyer_id": "buyer.id"},
    Invoice: {
        **{f"seller_{name}": f"seller.{name}" for name in ("name", "address", "nip", "country", "tax_ids")},
        **{f"buyer_{name}": f"buyer.{name}" for name in ("name", "address", "country", "tax_id", "tax_ids")},
        **{name: f"payment.{name}" for name in ("iban", "bic", "account_holder")},
        "payment_reference": "payment.reference",
        "corrects_id": "correction.corrects_id",
        "correction_reason": "correction.reason",
        "correction_cause": "correction.cause",
        **{
            name: f"conversion.{name}"
            for name in (
                "ryczalt_rate",
                "rate_rises",
                "revenue_pln",
                "revenue_rate",
                "revenue_rate_table",
                "revenue_rate_date",
                "payment_pln",
                "payment_rate",
                "payment_rate_table",
                "payment_rate_date",
            )
        },
        "ksef_number": "ksef.number",
        **{name: f"ksef.{name}" for name in ("session_reference", "invoice_reference", "error")},
    },
    PurchaseFile: {"name": "pdf"},
}

# The columns the export states no value of, which keep the model's default: a KSeF token, what resumes a send and what
# counts them, and the ids nothing refers to. Every other column is read or given by the reader.
NOT_STATED: dict[type[models.Model], frozenset[str]] = {
    EmailReminders: frozenset({"id"}),
    Seller: frozenset({"ksef_token_sealed"}),
    Invoice: frozenset({"session_state", "demo_real_ksef"}),
    TaxReturn: frozenset({"sends"}),
    VatUeReturn: frozenset({"sends"}),
    **{
        model: frozenset({"id"})
        for model in (
            ContributionDeclaration,
            ContributionHoliday,
            Delivery,
            InvoiceLine,
            LoggedHours,
            PaymentReminder,
            SickLeave,
            TimeOff,
            ZusRegistration,
        )
    },
}

# The lists of a seller, by their keys: those of plain records, and those of the documents filed with the Ministry.
SELLER_LISTS: dict[str, type[models.Model]] = {
    "contributions": ContributionPayment,
    "ryczalt": TaxPayment,
    "vat": VatPayment,
    "contribution_holidays": ContributionHoliday,
    "sick_leaves": SickLeave,
    "contribution_declarations": ContributionDeclaration,
    "zus_registrations": ZusRegistration,
    "register_entries": RegisterEntry,
}
FILED_LISTS: dict[str, type[TaxDocument]] = {
    "filings": Filing,
    "tax_returns": TaxReturn,
    "vat_ue_returns": VatUeReturn,
    "vat_returns": VatReturn,
}

# The keys of the application's own that nothing is read from, so that any other is an add-on's
# (`addons.Addon.export_user`, `export_seller`): the addresses, which the account here has its own of, and what is
# worked out.
ACCOUNT_KEYS = frozenset(
    {
        "format",
        "environments",
        "email",
        "email_addresses",
        "email_reminders",
        "calendar_feed",
        "exported_at",
        "sellers",
        "buyers",
        "contracts",
    }
)
WORKED_OUT_OF_A_SELLER = frozenset(
    {
        "contribution_sequence",
        "mikrorachunek",
        "can_reach_ksef",
        "missing_for_jpk",
        "missing_for_dra",
        "missing_for_contributions",
    }
)


class RefusedError(Exception):
    """An export that is not imported, saying why and what to do about it. Nothing was written."""


@dataclass(frozen=True)
class Imported:
    """What an import made and what it left out."""

    sellers: int
    buyers: int
    contracts: int
    invoices: int
    # Whether a seller had a KSeF token to send with, and whether the account had a calendar address.
    ksef_tokens: bool
    calendar_address: bool
    # The keys of the export that hold something the application doesn't know.
    unknown: tuple[str, ...]


@dataclass
class _Read:
    """The records read from an export and not written yet, by model, each kind in the order of the export."""

    records: defaultdict[type[models.Model], list[models.Model]] = field(default_factory=lambda: defaultdict(list))
    ids: defaultdict[type[models.Model], dict[uuid.UUID, models.Model]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    # The purchases' PDFs, without their contents, each with its path in the zip.
    pdfs: list[tuple[PurchaseFile, str]] = field(default_factory=list)

    def add(self, record: models.Model, place: str) -> None:
        held = self.ids[type(record)]
        if record.pk in held:
            _refuse_damaged(f"{place} has the id of another record")

        held[record.pk] = record
        self.records[type(record)].append(record)

    def of[T: models.Model](self, model: type[T]) -> list[T]:
        return cast("list[T]", self.records[model])


def _refuse(why: str) -> NoReturn:
    raise RefusedError(why)


def _refuse_damaged(why: str) -> NoReturn:
    _refuse(f"The export is damaged: {why}. Download it again.")


def _shown(text: str) -> str:
    """A text from the export as a message quotes it: on one line, with nothing a terminal would act on."""
    printable = "".join(character if character.isprintable() else "?" for character in text)

    return printable if len(printable) <= QUOTED else f"{printable[:QUOTED]}..."


class _Archive:
    """The zip, of which a file is read by the path a record names it by, up to a limit."""

    def __init__(self, file: IO[bytes]) -> None:
        self._in_memory = 0
        # The bytes read out of it so far.
        self.taken = 0
        try:
            self._zip = zipfile.ZipFile(file)
        except DAMAGE:
            _refuse("That is not an export, or it is damaged. Import the zip as you downloaded it from Settings.")

    def read(self, path: str, most: int) -> bytes:
        """A file of the zip. `most + 1` bytes are asked for, as its size is only what the zip says it is."""
        try:
            entry = self._zip.getinfo(path)
        except KeyError:
            _refuse_damaged(f"{_shown(path)} is missing from the zip")

        if entry.file_size > most:
            _refuse(f"{_shown(path)} is over {most // MEGABYTE} MB, the most an import takes of it.")
        if entry.compress_type not in COMPRESSIONS:
            _refuse_damaged(f"{_shown(path)} can't be read")

        try:
            with self._zip.open(entry) as opened:
                content = opened.read(most + 1)
        except DAMAGE:
            _refuse_damaged(f"{_shown(path)} can't be read")

        self.taken += len(content)

        return content

    def read_document(self, path: str) -> bytes:
        """An XML or a UPO, which stays in memory until it is written."""
        content = self.read(path, LARGEST_DOCUMENT)
        self._in_memory += len(content)
        if self._in_memory > LARGEST_DOCUMENTS:
            _refuse(f"The XML and UPO files are over {LARGEST_DOCUMENTS // MEGABYTE} MB together.")

        return content


def ensure_empty(user: User) -> None:
    """Refuse an account that has records: nothing is merged."""
    if any(model.objects.filter(user=user).exists() for model in (Seller, Buyer, Contract)):
        _refuse(f"{user.email} already has records. Import into an account without sellers, buyers and contracts.")


def import_account(user: User, file: IO[bytes]) -> Imported:
    """Write the records of an export, a seekable zip, into an account that has none.

    Everything is read and checked before the transaction, as writing holds up everyone else on the instance.

    Raises RefusedError, with nothing written, for an export or an account it can't be imported from or into.
    """
    ensure_empty(user)

    archive = _Archive(file)
    records = _records(archive)
    _check_format(records)

    read = _Read()
    reminders = _record(EmailReminders, records["email_reminders"], "email_reminders", user_id=user.pk)
    _read_sellers(read, archive, user, _list(records, "sellers", ""))
    for place, buyer in _list(records, "buyers", ""):
        read.add(_record(Buyer, buyer, place, user_id=user.pk), place)
    _read_contracts(read, archive, user, _list(records, "contracts", ""))

    _check_references(read)
    _refuse_unsettled(read)
    _check_pdfs(read, archive)

    _write(user, read, reminders, archive)

    return Imported(
        sellers=len(read.of(Seller)),
        buyers=len(read.of(Buyer)),
        contracts=len(read.of(Contract)),
        invoices=len(read.of(Invoice)),
        ksef_tokens=any(seller.get("can_reach_ksef") for seller in records["sellers"]),
        calendar_address=records["calendar_feed"] is not None,
        unknown=_unknown_keys(records),
    )


def _records(archive: _Archive) -> dict[str, Any]:
    """What `records.json` holds, with the keys of the account's own in it."""
    try:
        records = json.loads(archive.read("records.json", LARGEST_RECORDS))
    # A ValueError for what is not JSON, not UTF-8, or a number too long to be one.
    except ValueError, RecursionError:
        _refuse_damaged("records.json can't be read")

    return _object(records, "records.json")


def _check_format(records: dict[str, Any]) -> None:
    """Refuse an export in another format, or from an instance that sends elsewhere: test invoices would pass for
    real ones, or the other way round."""
    stated = records.get("format")
    # `True` equals 1.
    if type(stated) is not int:
        _refuse(
            f"The export has no format number, so it is from a release too old to import. This release reads "
            f"format {export.FORMAT}. See {STEPS}"
        )
    if stated != export.FORMAT:
        _refuse(
            f"The export is in format {_shown(str(stated))}. This release reads format {export.FORMAT}. See {STEPS}"
        )

    missing = sorted(ACCOUNT_KEYS - records.keys())
    if missing:
        _refuse_damaged(f"records.json has no {', '.join(missing)}")

    theirs = _object(records["environments"], "environments")
    differing = [
        f"{variable}={_shown(str(theirs.get(key)))}"
        for key, variable in ENVIRONMENT_VARIABLES.items()
        if theirs.get(key) != export.environments()[key]
    ]
    if differing:
        _refuse(
            f"The export is from an instance that sends elsewhere, with {', '.join(differing)}. Set the same on this "
            "one if no other account uses it, or import into another instance. The import itself sends nothing."
        )


def _object(value: object, place: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _refuse_damaged(f"{place} is not an object")

    return cast("dict[str, Any]", value)


def _list(holder: dict[str, Any], key: str, place: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each record of a list, with where it stands, as a message names it."""
    named = f"{place}{key}"
    listed = holder.get(key)
    if not isinstance(listed, list):
        _refuse_damaged(f"{named} is not a list")

    for number, each in enumerate(listed):
        yield f"{named}[{number}]", _object(each, f"{named}[{number}]")


def _stated(holder: dict[str, Any], key: str, place: str) -> object:
    """The value under a key, whose dot leads into an object."""
    value: object = holder
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            _refuse_damaged(f"{place} has no {key}")
        value = value[part]

    return value


def _record[T: models.Model](model: type[T], stated: dict[str, Any], place: str, **given: object) -> T:
    """A record as the export states it, checked, not saved. `given` are the columns the reader knows itself."""
    stated = _object(stated, place)
    keys, skipped = KEYS.get(model, {}), NOT_STATED.get(model, frozenset())

    values = dict(given)
    for column in model._meta.concrete_fields:  # noqa: SLF001
        if column.attname not in given and column.attname not in skipped:
            key = keys.get(column.attname, column.attname)
            values[column.attname] = _value(column, _stated(stated, key, place), f"{place}.{key}")

    record = model(**values)

    # `blank` is of forms: a record can be stored without a text its form asks for, as a draft is of a buyer without an
    # address. `_value` has refused a null the column doesn't take, and the references are followed once every record is
    # read (`_check_references`).
    unchecked = {
        column.name
        for column in model._meta.concrete_fields  # noqa: SLF001
        if column.is_relation
        or (value := getattr(record, column.attname)) is None
        or (value == "" and not column.choices)
    }
    try:
        record.clean_fields(exclude=unchecked)
    except ValidationError as error:
        [(name, messages), *_] = error.message_dict.items()
        _refuse_damaged(f"{place}.{keys.get(name, name)}: {_shown(messages[0].rstrip('.'))}")

    return record


def _value(column: models.Field, stated: object, place: str) -> object:
    """A value as its column holds it. Only the type the export writes is taken: Django would read `"1"` for true and
    cut 5.9 to 5."""
    if stated is None:
        if not column.null:
            _refuse_damaged(f"{place} is empty")
        return None

    if isinstance(column, models.JSONField):
        return _json_list(column, stated, place)

    wanted = str
    if isinstance(column, models.BooleanField):
        wanted = bool
    elif isinstance(column, models.IntegerField):
        wanted = int
    if type(stated) is not wanted:
        _refuse_damaged(f"{place} is not a {'text' if wanted is str else 'number' if wanted is int else 'yes or no'}")

    try:
        return _parsed(column, stated)
    except ValueError, OverflowError, ValidationError:
        _refuse_damaged(f"{place} is not valid")


def _parsed(column: models.Field, stated: Any) -> object:  # noqa: ANN401
    """A value of the right type as its column holds it. Raises ValueError, OverflowError or ValidationError for one it
    can't hold."""
    if isinstance(column, models.DateTimeField):
        moment = datetime.datetime.fromisoformat(stated)
        if moment.tzinfo is None:
            raise ValueError(stated)
        return moment.astimezone(datetime.UTC)
    if isinstance(column, models.DateField):
        return datetime.date.fromisoformat(stated)
    if isinstance(column, models.DecimalField):
        if not FIGURE.fullmatch(stated):
            raise ValueError(stated)
        return decimal.Decimal(stated)
    if isinstance(column, (models.UUIDField, models.ForeignKey)):
        return uuid.UUID(stated)
    if isinstance(stated, str):
        # JSON can state half of a surrogate pair, which no column stores.
        stated.encode()

    return stated


def _json_list(column: models.Field, stated: object, place: str) -> list:
    if not isinstance(stated, list):
        _refuse_damaged(f"{place} is not a list")

    return [ITEMS[column.name](each, f"{place}[{number}]") for number, each in enumerate(stated)]


def _text(stated: object, place: str) -> str:
    if not isinstance(stated, str):
        _refuse_damaged(f"{place} is not a text")

    return stated


def _day(stated: object, place: str) -> str:
    """A day kept as JSON, in ISO format."""
    try:
        datetime.date.fromisoformat(_text(stated, place))
    except ValueError:
        _refuse_damaged(f"{place} is not valid")

    return cast("str", stated)


def _set_aside(stated: object, place: str) -> dict[str, Any]:
    """The answers `joining.set_aside` keeps for other dates, each of the type its column holds."""
    aside = _object(stated, place)
    for key in ("business_started_on", "first_month"):
        _stated(aside, key, place)

    answers = _object(_stated(aside, "answers", place), f"{place}.answers")
    for column in Seller._meta.concrete_fields:  # noqa: SLF001
        if column.name in joining.ANSWERS and column.name in answers:
            _value(column, answers[column.name], f"{place}.answers.{column.name}")

    return aside


def _row(stated: object, place: str) -> list:
    """A row of a VAT-UE as `VatUeReturn.rows` keeps it."""
    row = _object(stated, place)
    values = [row.get(key) for key in ("country", "vat_number", "amount")]
    if [type(value) for value in values] != [str, str, int]:
        _refuse_damaged(f"{place} is not valid")

    return values


# How each item of a list kept as JSON is read, by the list's column.
ITEMS: dict[str, Callable[[object, str], object]] = {
    "addon_kinds_off": _text,
    "former_vat_registrations": _day,
    "joining_set_aside": _set_aside,
    "pkd_codes": _text,
    "rows": _row,
}


def _documents(
    archive: _Archive, model: type[Invoice | TaxDocument], stated: dict[str, Any], place: str
) -> dict[str, object]:
    """The XML and the UPO of a record, read from the files it names."""
    path = _stated(stated, "files.xml", place)
    xml: bytes | None = None if model._meta.get_field("xml").null else b""  # noqa: SLF001
    if path is not None:
        xml = archive.read_document(_text(path, f"{place}.files.xml"))
        try:
            etree.fromstring(xml, schema.parser())
        except etree.XMLSyntaxError:
            _refuse_damaged(f"{_shown(str(path))} is not XML")

    receipt = _stated(stated, "files.upo", place)
    try:
        upo = archive.read_document(_text(receipt, f"{place}.files.upo")).decode() if receipt is not None else ""
    except UnicodeDecodeError:
        _refuse_damaged(f"{_shown(str(receipt))} can't be read")

    return {"xml": xml, "xml_sha256": hashlib.sha256(xml).hexdigest() if xml else "", "upo": upo}


def _read_sellers(read: _Read, archive: _Archive, user: User, sellers: Iterable[tuple[str, dict[str, Any]]]) -> None:
    for place, stated in sellers:
        seller = _record(Seller, stated, place, user_id=user.pk)
        read.add(seller, place)

        for key, model in SELLER_LISTS.items():
            for at, each in _list(stated, key, f"{place}."):
                read.add(_record(model, each, at, seller_id=seller.pk), at)

        for key, filed in FILED_LISTS.items():
            for at, each in _list(stated, key, f"{place}."):
                read.add(_filed(filed, archive, each, at, seller), at)

        for at, each in _list(stated, "purchases", f"{place}."):
            purchase = _record(Purchase, each, at, seller_id=seller.pk)
            read.add(purchase, at)

            path = _stated(each, "file", at)
            if path is not None:
                pdf = _record(PurchaseFile, each, at, purchase_id=purchase.pk, content=purchases.PDF_HEADER)
                read.pdfs.append((pdf, _text(path, f"{at}.file")))


def _filed(
    model: type[TaxDocument], archive: _Archive, stated: dict[str, Any], place: str, seller: Seller
) -> TaxDocument:
    """A document filed with the Ministry, whose period and form can be told."""
    record = _record(model, stated, place, seller_id=seller.pk, **_documents(archive, model, stated, place))
    try:
        _ = record.title, submission.is_correction(record)
    except ValueError, OverflowError:
        _refuse_damaged(f"{place} is not a document of its kind")

    return record


def _read_contracts(
    read: _Read, archive: _Archive, user: User, contracts: Iterable[tuple[str, dict[str, Any]]]
) -> None:
    for place, stated in contracts:
        contract = _record(Contract, stated, place, user_id=user.pk)
        read.add(contract, place)

        for key, model in (("time_off", TimeOff), ("logged_hours", LoggedHours)):
            for at, each in _list(stated, key, f"{place}."):
                read.add(_record(model, each, at, contract_id=contract.pk), at)

        for at, each in _list(stated, "invoices", f"{place}."):
            _read_invoice(read, archive, contract, each, at)


def _read_invoice(read: _Read, archive: _Archive, contract: Contract, stated: dict[str, Any], place: str) -> None:
    # Null on an invoice that corrects nothing.
    if _stated(stated, "correction", place) is None:
        stated = {**stated, "correction": {"corrects_id": None, "reason": "", "cause": ""}}

    invoice = _record(
        Invoice,
        stated,
        place,
        user_id=contract.user_id,
        contract_id=contract.pk,
        **_documents(archive, Invoice, stated, place),
    )
    if invoice.vat_treatment and invoice.vat_treatment not in VatTreatment:
        _refuse_damaged(f"{place}.vat_treatment is not valid")
    read.add(invoice, place)

    for key, model in (("lines", InvoiceLine), ("deliveries", Delivery), ("reminders", PaymentReminder)):
        for at, each in _list(stated, key, f"{place}."):
            read.add(_record(model, each, at, invoice_id=invoice.pk), at)


def _check_references(read: _Read) -> None:
    """Refuse a reference to a record the export doesn't hold, which could be another account's, and records that refer
    to one another in a circle, which following a correction to its invoice would never leave."""
    for model, records in read.records.items():
        for column in model._meta.concrete_fields:  # noqa: SLF001
            target = column.related_model
            # The account itself is given by the reader.
            if target in (None, User):
                continue

            held = read.ids[cast("type[models.Model]", target)]
            for record in records:
                referred = getattr(record, column.attname)
                if referred is not None and referred not in held:
                    _refuse_damaged(f"a record refers to {referred}, which it does not hold")

            if target is model:
                _refuse_circles(records, held, column.attname)


def _refuse_circles(records: list[models.Model], held: dict[uuid.UUID, models.Model], reference: str) -> None:
    ending: set[uuid.UUID] = set()
    for record in records:
        followed: set[uuid.UUID] = set()
        at = record.pk
        while at is not None and at not in ending:
            if at in followed:
                _refuse_damaged(f"{at} refers back to itself")
            followed.add(at)
            at = getattr(held[at], reference)

        ending |= followed


def _refuse_unsettled(read: _Read) -> None:
    """Refuse an export made while a send was not settled. Without its session an invoice would go back to a draft
    (`sending.resolve`), to be sent to KSeF a second time, and its UPO can't be fetched."""
    sending = [f"invoice {invoice.number}" for invoice in read.of(Invoice) if invoice.is_in_flight]
    for model in FILED_LISTS.values():
        sending += [document.title for document in read.of(model) if document.is_in_flight]
    if sending:
        _refuse(
            f"Still being sent when the export was made: {_shown(', '.join(sending))}. Open each one's page on "
            "the old instance until it has an answer, then export again."
        )

    waiting = [invoice.number for invoice in read.of(Invoice) if invoice.awaits_upo]
    if waiting:
        _refuse(
            f"No UPO yet for invoice {_shown(', '.join(waiting))}. Open each one's page on the old instance until it "
            "has its UPO, then export again."
        )


def _check_pdfs(read: _Read, archive: _Archive) -> None:
    """Read each purchase's PDF once, so that a damaged one refuses the import before anything is written."""
    size = 0
    for _, path in read.pdfs:
        content = archive.read(path, uploads.LARGEST)
        if purchases.pdf_refusal(content):
            _refuse_damaged(f"{_shown(path)} is not a PDF")

        size += len(content)
        if size > purchases.KEPT_PDFS:
            _refuse(
                f"The purchases' PDFs are over {purchases.KEPT_PDFS // MEGABYTE} MB together, the most an account "
                "keeps."
            )

    # Everything the import writes has been read by now. SQLite writes it to its log first, which takes free bytes of
    # the disk, then to the database, which has its empty pages for it too.
    if disk.free() - archive.taken < disk.RESERVED or disk.room() - 2 * archive.taken < disk.RESERVED:
        _refuse("The disk is too full for the export. Free some space, then import again.")


def _write(user: User, read: _Read, reminders: EmailReminders, archive: _Archive) -> None:
    """Insert everything, or nothing. An id already on the instance is refused and never overwritten."""
    try:
        with transaction.atomic():
            # Asked again under the write lock the transaction takes.
            ensure_empty(user)
            if any(
                model.objects.filter(pk__in=[record.pk for record in read.of(model)]).exists()
                for model in (Seller, Buyer, Contract)
            ):
                _refuse(
                    "Another account on this instance already has these records. Use that account, or delete it first "
                    "if nothing in it is newer than the export."
                )

            for model, records in read.records.items():
                model._base_manager.bulk_create(records)  # noqa: SLF001
            for pdf, path in read.pdfs:
                pdf.content = archive.read(path, uploads.LARGEST)
                pdf.save(force_insert=True)

            EmailReminders.objects.filter(user=user).delete()
            reminders.save(force_insert=True)
    except IntegrityError:
        _refuse_damaged("it holds records that can't be kept together, or that are already on this instance")


def _unknown_keys(records: dict[str, Any]) -> tuple[str, ...]:
    """The keys of the account and its sellers that the application doesn't know and that hold something."""
    of_a_seller = {
        *(column.name for column in Seller._meta.concrete_fields),  # noqa: SLF001
        *SELLER_LISTS,
        *FILED_LISTS,
        "purchases",
        *WORKED_OUT_OF_A_SELLER,
    }
    unknown = [
        key
        for holder, known in ((records, ACCOUNT_KEYS), *((seller, of_a_seller) for seller in records["sellers"]))
        for key, value in holder.items()
        if key not in known and value not in (None, "", [], {})
    ]

    return tuple(_shown(key) for key in dict.fromkeys(unknown))
