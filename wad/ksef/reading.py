"""The seller's invoices, read from KSeF: the sales it issued, whichever software issued them, and the
invoices its suppliers issued to it.

A taxpayer who joins mid-year issued the invoices of the months before the first month in Work
Another Day elsewhere, and from April 2026 KSeF holds nearly all of them (February and March only
where the seller chose to use it). They are read as KSeF hands a taxpayer's invoices over in bulk:
an export of every invoice in which the seller is Podmiot1, for a range of issue dates (`SALES`).
Suppliers' invoices are those in which it is Podmiot2, for a range of the days KSeF took them
(`PURCHASES`). KSeF takes a range of at most 100 days, counted in UTC, so a year is four exports
(`WINDOW`).

Reading needs a token with the permission to read invoices ("Przeglądanie faktur", InvoiceRead).
One generated with only the permission to issue them is refused with a 403, and the seller is told
to replace the stored token with one holding both; sending goes on with the old one until then.
A token saved in Joining mid-year is asked about at once, with the smallest read KSeF has
(`can_read`).

The whole read happens while the seller waits for the page, as a rehearsal does: KSeF prepares an
export of a year's invoices in seconds, and the token is unsealed only for a request the owner
makes (`wad.keys`). An export still not ready after `WAIT` is given up on, and the seller is told
to try again.

`sales` reads each invoice into what the register needs of it (`Sale`), and `purchases` into what a
purchase does (`SupplierInvoice`); what either is entered as is for `wad.entries` and
`wad.purchase_import` to decide. The invoices are other people's data, so nothing they say is logged.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import decimal
import logging
import math
import re
import tarfile
import time
import zipfile
from typing import TYPE_CHECKING, Literal

from django.conf import settings
from ksef2 import (
    Client,
    Environment,
    KSeFAuthError,
    KSeFException,
    KSeFExportTimeoutError,
    KSeFPermissionDeniedError,
    KSeFRateLimitError,
    KSeFResponseValidationError,
    KSeFTransportError,
)
from ksef2.models import InvoiceMetadataParams, InvoicesFilter
from lxml import etree

from wad import nbp, schema, turns
from wad.calendar_utils import LAST_YEAR, POLAND_TZ
from wad.countries import COUNTRY_NAMES, VAT_PREFIXES
from wad.ksef import sending

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from ksef2.clients import ExportedInvoices, ExportJob
    from ksef2.models import InvoicePackage

    from wad.models import Seller

logger = logging.getLogger(__name__)

# The days one export covers. A day short of KSeF's 100, so a range crossing the end of
# summer time, which is an hour longer in UTC than in dates, stays inside it. KSeF's production takes 20
# exports an hour for a taxpayer, so four imports of a whole year and the days before it
# (`entries.IN_ADVANCE`), or of suppliers' (`purchase_import.IN_ADVANCE`).
WINDOW = datetime.timedelta(days=99)

# The largest package taken, in bytes: it is downloaded and unpacked in memory. One holds its invoices
# zipped, at 2 or 3 KB each, so this is thousands of them.
LARGEST_PACKAGE = 20 * 1024 * 1024

# How long the exports are waited for in all, and how long between two looks at one. A look is a
# request KSeF counts, at most 60 a minute
# (https://github.com/CIRFMF/ksef-api/blob/main/limity/limity-api.md), so they are a second apart or
# more.
WAIT = 60
POLL_INTERVAL = 2

# What KSeF reports an export with: still being prepared, and ready.
EXPORTING = 100
EXPORTED = 200

# What KSeF failing to prepare or hand over an export says: the seller can only try again.
NOT_PROVIDED = "KSeF could not provide your invoices. Try again later."

# The invoices FA(3) and FA(2) call these are sales the register enters at their date and net
# amount: a VAT invoice and a simplified one. A correction is entered when art. 14 ust. 1m says,
# which turns on why it was issued, and an advance invoice when the money came, neither of which
# the invoice says, so they are left to the seller to enter.
ENTERED_KINDS = frozenset({"VAT", "UPR"})

# The net amounts of FA's summary, one per rate or kind of sale (P_13_1 to P_13_11, and P_13_6_1
# to P_13_6_3), in the invoice's currency. Their sum is the przychód before conversion: the price
# less the VAT on it.
NET_AMOUNT = re.compile(r"P_13_\d+(?:_\d+)?")

# An invoice for an advance, and a correction of one.
ADVANCES = frozenset({"ZAL", "KOR_ZAL"})

# The rates of FA's summary at which a supplier charges Polish VAT a buyer can deduct: 23%, 8%, 5% and
# the taxi drivers' flat rate, each with its net (P_13_n), its VAT (P_14_n) and, on an invoice in
# another currency, that VAT in PLN (P_14_nW). P_14_5 is another member state's VAT.
RATES = (1, 2, 3, 4)

# Why an invoice from a supplier is left to the user, where its VAT isn't one deducted here as charged,
# and what to do about it.
MARGIN_SCHEME = "Margin scheme (procedura marży). Add it yourself only if it also states VAT."
# The buyer states its VAT (art. 106e ust. 1 pkt 18 of the VAT act), so a month without it would be wrong.
REVERSE_CHARGE = "Reverse charge (odwrotne obciążenie). File JPK_V7M elsewhere for the month its VAT is due in."
# Its VAT falls due, and is deducted, only once it is paid (art. 19a ust. 5 pkt 1, art. 21 ust. 1 and
# art. 86 ust. 10 of the VAT act), and its row states MK, neither of which is kept here.
CASH_ACCOUNTING = (
    "Cash accounting (metoda kasowa). To deduct its VAT, file JPK_V7M elsewhere for the month you pay it in."
)
NO_VAT_IN_PLN = "It doesn't state its VAT in PLN. Ask the supplier for it, then add the purchase yourself."
# An invoice settling advances states its net and VAT less theirs (art. 106f ust. 3 of the VAT act). One whose
# net and VAT come to more than was left to pay states them in full, and the advances' VAT would be deducted twice.
ADVANCES_NOT_TAKEN_OFF = (
    "Its VAT includes that on its advance invoices (faktury zaliczkowe). Ask the supplier for the VAT without it, "
    "then add the purchase yourself."
)

# How far a supplier's net and VAT may be over the total, each being rounded on its own.
ROUNDING = decimal.Decimal(1)

# The most a purchase's amount holds, and the highest rate its PLN amounts have room for at any amount.
# Anyone can issue an invoice to the seller, stating what they like.
LARGEST_AMOUNT = decimal.Decimal("999999999999.99")
LARGEST_RATE = 9999

# A member state's code in FA as VIES has it, back to the country's.
EU_COUNTRIES = {prefix: country for country, prefix in VAT_PREFIXES.items()}


class ReadError(Exception):
    """Raised when the seller's invoices could not be read from KSeF, saying why and what to do."""


class ForbiddenError(ReadError):
    """Raised for a token KSeF takes for sending invoices and not for reading them: a 403 for the
    missing permission to read, the permission to issue held."""


class TokenRefusedError(ReadError):
    """Raised for a token KSeF refuses outright (a 401)."""


class AccessDeniedError(ReadError):
    """Raised for a 403 other than a token that can only send: blocked by KSeF's security, or asked
    from another address, say."""


class UnavailableError(ReadError):
    """Raised where KSeF could not be asked, unreachable or limiting requests, or its answer not read
    in time, the site being busy."""


@dataclasses.dataclass(frozen=True)
class Sale:
    """An invoice the seller issued, as KSeF holds it, with what the register needs of it.

    Only the KSeF number where the invoice could not be read: its kind is then empty.
    """

    ksef_number: str
    number: str = ""
    # FA's RodzajFaktury: VAT, KOR, ZAL, ROZ, UPR, KOR_ZAL or KOR_ROZ.
    kind: str = ""
    issued_on: datetime.date | None = None
    # The last day of the period it bills, or the day the service was done where that is earlier
    # than the issue date (art. 14 ust. 1c and 1e PIT), as for an invoice issued here. Nothing
    # where its lines were done on different days, each a revenue of its own day.
    revenue_date: datetime.date | None = None
    currency: str = ""
    # Nothing where the invoice states no net amount.
    net: decimal.Decimal | None = None
    buyer_country: str = ""
    buyer_tax_id: str = ""
    services: tuple[str, ...] = ()

    @property
    def entered(self) -> bool:
        """Whether the register can enter it as it stands: a sale of a kind it dates by itself,
        stating its net amount and one day its revenue arose."""
        return self.kind in ENTERED_KINDS and self.net is not None and self.revenue_date is not None


@dataclasses.dataclass(frozen=True)
class Corrected:
    """An invoice a correction names: its issue date, its number, and its KSeF number, empty for one issued
    outside KSeF."""

    issued_on: datetime.date
    number: str
    ksef_number: str


@dataclasses.dataclass(frozen=True)
class SupplierInvoice:
    """An invoice a supplier issued to the seller, as KSeF holds it, with what a purchase needs of it.

    Every kind is read at its own amounts: an advance invoice states the advance, the one settling it
    what remained, and a correction the difference (the documentation of P_13_1, P_14_1 and P_15 in
    FA(3)). Only the KSeF number where the invoice could not be read: `issued_on` is then empty.
    """

    ksef_number: str
    number: str = ""
    supplier_name: str = ""
    supplier_nip: str = ""
    issued_on: datetime.date | None = None
    # The day KSeF gave it its number, in Poland, where the export says.
    received_on: datetime.date | None = None
    # The last day of the period it bills, or the last day of a delivery or a service on it, or the last
    # payment an advance invoice is for.
    service_end: datetime.date | None = None
    # The day it states it was paid in full by.
    paid_on: datetime.date | None = None
    currency: str = ""
    # Of its lines with VAT alone, in the invoice's currency, and that VAT in PLN.
    net: decimal.Decimal = decimal.Decimal(0)
    vat: decimal.Decimal = decimal.Decimal(0)
    vat_pln: decimal.Decimal = decimal.Decimal(0)
    # All there is to pay, with any line without VAT.
    total: decimal.Decimal = decimal.Decimal(0)
    # The PLN rate the supplier converted its VAT at, or nothing where it states none, or several.
    rate: decimal.Decimal | None = None
    # What was bought, one name after another.
    items: str = ""
    corrects: tuple[Corrected, ...] = ()
    # Why its VAT can't be deducted here as charged, or nothing.
    not_covered: str = ""


@dataclasses.dataclass(frozen=True)
class _Wanted[T]:
    """Which of the seller's invoices an export holds, and what is read of its package, by KSeF number:
    its role on them, the date their range goes by, and what the user is told where there are too many."""

    role: Literal["seller", "buyer"]
    date_type: Literal["issue_date", "permanent_storage"]
    read: Callable[[ExportedInvoices], dict[str, T]]
    too_many: str


def sales(seller: Seller, ksef_token: str, *, issued_from: datetime.date, issued_to: datetime.date) -> list[Sale]:
    """Every invoice the seller issued from `issued_from` to `issued_to`, as KSeF holds them, each
    once, in the order they were issued.

    Raises ReadError as `_exported` does.
    """
    found = _exported(seller, ksef_token, SALES, issued_from, issued_to)

    return sorted(found, key=lambda sale: (sale.issued_on or datetime.date.min, sale.number, sale.ksef_number))


def purchases(
    seller: Seller, ksef_token: str, *, taken_from: datetime.date, taken_to: datetime.date
) -> list[SupplierInvoice]:
    """Every invoice suppliers issued to the seller that KSeF took from `taken_from` to `taken_to`, each
    once, in the order KSeF took them, by the day in the KSeF number, a day's corrections last.

    Raises ReadError as `_exported` does.
    """
    found = _exported(seller, ksef_token, PURCHASES, taken_from, taken_to)

    return sorted(found, key=lambda each: (each.ksef_number[11:19], bool(each.corrects), each.ksef_number))


def _exported[T](
    seller: Seller, ksef_token: str, wanted: _Wanted[T], first: datetime.date, last: datetime.date
) -> list[T]:
    """The invoices `wanted` of the days from `first` to `last`, each once.

    Raises ReadError for anything that kept them from being read: ForbiddenError for a token
    without the permission to read them, TokenRefusedError for one KSeF refuses, UnavailableError
    where KSeF could not be asked.
    """
    with _read_errors(seller), _client(seller, ksef_token) as client:
        authenticated = client.authentication.with_token(ksef_token=ksef_token, nip=seller.nip)
        exports = [authenticated.invoices.export(_filters(wanted, start, end)) for start, end in windows(first, last)]
        deadline = time.monotonic() + WAIT
        found = {}
        for export in exports:
            _ready(seller, export, deadline, wanted.too_many)
            # `wait()` looks at the status once more and downloads the package that look names. That
            # package is checked again here, after the download.
            exported = export.wait(timeout=max(deadline - time.monotonic(), 0), poll_interval=POLL_INTERVAL)
            _whole(seller, exported.package, wanted.too_many)
            found.update(wanted.read(exported))

    return list(found.values())


def can_read(seller: Seller, ksef_token: str) -> bool:
    """Whether KSeF lets the token read the seller's invoices: asked with the smallest read there is,
    one page of the metadata of the invoices issued today, before a token is saved for importing.

    Raises TokenRefusedError for a token KSeF refuses outright, UnavailableError where KSeF could
    not be asked, and ReadError where it refused the read for another reason.
    """
    today = datetime.datetime.now(POLAND_TZ).date()
    try:
        with _read_errors(seller), _client(seller, ksef_token) as client:
            authenticated = client.authentication.with_token(ksef_token=ksef_token, nip=seller.nip)
            authenticated.invoices.search(_filters(SALES, today, today), InvoiceMetadataParams()).first_response()
    except ForbiddenError:
        return False

    return True


@contextlib.contextmanager
def _read_errors(seller: Seller) -> Generator[None]:
    """Turn what kept KSeF from answering a read of the seller's invoices into a ReadError saying
    why and what to do."""
    try:
        yield
    except KSeFRateLimitError as error:
        minutes = math.ceil((error.retry_after or 60) / 60)
        message = f"KSeF is limiting requests. Try again in {minutes} {'minute' if minutes == 1 else 'minutes'}."
        raise UnavailableError(message) from error
    except KSeFPermissionDeniedError as error:
        if sending.sends_only(error):
            message = (
                "Your KSeF token can only send invoices. Generate one with Przeglądanie faktur too "
                "and enter it on the seller's page."
            )
            raise ForbiddenError(message) from error
        # Said by KSeF, which names no credential in it: blocked, or from another address, say.
        reason = getattr(error.response, "reasonCode", "")
        logger.warning("KSeF refused a read of the invoices of seller %s: %s", seller.pk, reason)
        message = "KSeF refused the request. Try again later, or generate a new token."
        raise AccessDeniedError(message) from error
    except KSeFAuthError as error:
        message = "KSeF refused your token. Generate a new one and enter it on the seller's page."
        raise TokenRefusedError(message) from error
    except KSeFTransportError as error:
        message = "KSeF could not be reached. Try again later."
        raise UnavailableError(message) from error
    except turns.BusyError as error:
        raise UnavailableError(str(error)) from error
    except KSeFExportTimeoutError as error:
        message = "KSeF is still preparing your invoices. Try again in a few minutes."
        raise ReadError(message) from error
    except (KSeFException, zipfile.BadZipFile, tarfile.TarError, ValueError) as error:
        # Said by KSeF, which names no credential in it, or a package the library could not open:
        # a malformed archive, or one holding a link (ValueError).
        logger.warning("KSeF refused a read of the invoices of seller %s", seller.pk, exc_info=True)
        raise ReadError(NOT_PROVIDED) from error


def windows(first: datetime.date, last: datetime.date) -> list[tuple[datetime.date, datetime.date]]:
    """The days from `first` to `last`, in ranges one export takes."""
    ranges = []
    start = first
    while start <= last:
        end = min(start + WINDOW - datetime.timedelta(days=1), last)
        ranges.append((start, end))
        start = end + datetime.timedelta(days=1)

    return ranges


def _client(seller: Seller, ksef_token: str) -> Client:
    """A client against the KSeF the seller's invoices are sent to: on the demo, KSeF's test
    environment for a token KSeF generated, as a send goes there, and the fake otherwise."""
    if settings.DEMO and sending.KSEF_TOKEN.match(ksef_token):
        return Client(environment=Environment[settings.KSEF_ENVIRONMENT])

    return sending.open_client(settings.KSEF_ENVIRONMENT, seller.user.pk)


def _filters[T](wanted: _Wanted[T], start: datetime.date, end: datetime.date) -> InvoicesFilter:
    """The invoices `wanted` of the days from `start` to `end`, in Poland."""
    return InvoicesFilter(
        role=wanted.role,
        date_type=wanted.date_type,
        date_from=datetime.datetime.combine(start, datetime.time(), tzinfo=POLAND_TZ),
        date_to=datetime.datetime.combine(end, datetime.time.max, tzinfo=POLAND_TZ),
        amount_type="netto",
    )


def _ready(seller: Seller, export: ExportJob, deadline: float, too_many: str) -> None:
    """Wait for KSeF to prepare an export, asking for its status directly, so a refusal or a lost
    connection reaches `_read_errors` as it is, and a package that is not whole (`_whole`) is refused
    before it is downloaded.

    Raises ReadError where KSeF could not prepare it, prepared one that is not whole, or had not
    prepared it by `deadline`.
    """
    while True:
        status = export.get_status()
        if status.status.code == EXPORTED:
            _whole(seller, status.package, too_many)
            return

        if status.status.code != EXPORTING:
            # A status such as 415 (the key not decrypted) or 420 (the range refused) is ours to fix.
            logger.warning(
                "KSeF could not prepare an export for seller %s: %s %s",
                seller.pk,
                status.status.code,
                status.status.description,
            )
            raise ReadError(NOT_PROVIDED)

        if time.monotonic() + POLL_INTERVAL > deadline:
            message = "KSeF is still preparing your invoices. Try again in a few minutes."
            raise ReadError(message)

        time.sleep(POLL_INTERVAL)


def _whole(seller: Seller, package: InvoicePackage | None, too_many: str) -> None:
    """Refuse a ready export's package unless it holds every invoice in its range: a missing one
    would read as invoices no longer in KSeF.

    Raises ReadError for an export ready without a package, or, saying `too_many`, with one KSeF cut
    short or too large to hold in memory.
    """
    if package is None:
        logger.warning("KSeF reported an export for seller %s ready without a package", seller.pk)
        raise ReadError(NOT_PROVIDED)

    # A package stops at 10,000 invoices, which no sole trader issues or gets in 99 days. Nor does one pass
    # LARGEST_PACKAGE.
    if package.is_truncated or package.size > LARGEST_PACKAGE:
        raise ReadError(too_many)


def _read_all[T](read_one: Callable[[str, bytes], T], invoices: Iterable[tuple[str, bytes]]) -> dict[str, T]:
    """The invoices of a package, each read as it comes out of it, under its KSeF number.

    Each invoice's XML is let go once read: KSeF takes one of up to 3 MB with its attachments,
    which a year's would add up past. All are read in one turn, waited for as long as the exports
    are: without it the exports would have to be made again.
    """

    def every() -> dict[str, T]:
        return {ksef_number: read_one(ksef_number, xml) for ksef_number, xml in invoices}

    return turns.read(every, wait=WAIT)


def _read_purchases(exported: ExportedInvoices) -> dict[str, SupplierInvoice]:
    """Suppliers' invoices in a package, each with the day it was received on (`_received`)."""
    received = _received(exported)
    invoices = _read_all(read_purchase, exported.invoices())
    if undated := len(invoices.keys() - received.keys()):
        logger.warning("An export from KSeF doesn't say when %s of its %s invoices came", undated, len(invoices))

    return {
        ksef_number: dataclasses.replace(invoice, received_on=received.get(ksef_number))
        for ksef_number, invoice in invoices.items()
    }


def _received(exported: ExportedInvoices) -> dict[str, datetime.date]:
    """The day in Poland KSeF gave each invoice of a package its number on, by that number, which is when the
    buyer received it (art. 106na ust. 3 of the VAT act). The day in the number is the one KSeF took the
    invoice in on, which is the day before for one sent just before midnight
    (https://github.com/CIRFMF/ksef-docs/blob/main/faktury/numer-ksef.md).

    Nothing where the package's metadata can't be read, as the invoices can be without it."""
    try:
        metadata = exported.metadata or []
    except KSeFResponseValidationError:
        # Not logged, as it quotes what it could not read, which is other people's data.
        return {}

    return {each.ksef_number: each.acquisition_date.astimezone(POLAND_TZ).date() for each in metadata}


def read(ksef_number: str, xml: bytes) -> Sale:
    """An invoice of FA(3), or of FA(2) issued in KSeF 1.0, as a `Sale`.

    Read by the elements' names in whichever of the two namespaces the invoice is in, which name
    alike everything read here. Anything else, an invoice in KSeF's other schemas (PEF) say, is a
    sale known only by its KSeF number.
    """
    parsed = _parsed(xml)
    if parsed is None:
        return Sale(ksef_number=ksef_number)

    root, namespace, fa = parsed
    number = _text(fa, namespace, "P_2")
    try:
        issued_on = datetime.date.fromisoformat(_text(fa, namespace, "P_1"))
        revenue_date = _revenue_date(fa, namespace, issued_on)
        amounts = [
            decimal.Decimal(element.text or "")
            for element in fa
            if isinstance(element.tag, str) and NET_AMOUNT.fullmatch(etree.QName(element).localname)
        ]
    except ValueError, decimal.InvalidOperation:
        return Sale(ksef_number=ksef_number, number=number)

    country, tax_id = _buyer(root.find(f"{{{namespace}}}Podmiot2/{{{namespace}}}DaneIdentyfikacyjne"), namespace)
    services = (_text(row, namespace, "P_7") for row in fa.iterfind(f"{{{namespace}}}FaWiersz"))

    return Sale(
        ksef_number=ksef_number,
        number=number,
        kind=_text(fa, namespace, "RodzajFaktury"),
        issued_on=issued_on,
        revenue_date=revenue_date,
        currency=_text(fa, namespace, "KodWaluty"),
        net=sum(amounts, decimal.Decimal(0)) if amounts else None,
        buyer_country=country,
        buyer_tax_id=tax_id,
        services=tuple(dict.fromkeys(service for service in services if service)),
    )


def read_purchase(ksef_number: str, xml: bytes) -> SupplierInvoice:
    """An invoice of FA(3) or FA(2) as a `SupplierInvoice`, read as `read` reads a sale. A farmer's
    (VAT RR), which KSeF keeps in a schema of its own, is known only by its KSeF number."""
    parsed = _parsed(xml)
    if parsed is None:
        return SupplierInvoice(ksef_number=ksef_number)

    root, namespace, fa = parsed
    number = _text(fa, namespace, "P_2")
    unread = SupplierInvoice(ksef_number=ksef_number, number=number)
    supplier = root.find(f"{{{namespace}}}Podmiot1/{{{namespace}}}DaneIdentyfikacyjne")
    if supplier is None:
        return unread

    currency = _text(fa, namespace, "KodWaluty")
    try:
        issued_on = datetime.date.fromisoformat(_text(fa, namespace, "P_1"))
        service_end = _service_end(fa, namespace, issued_on)
        paid_on = _paid_on(fa, namespace)
        net, vat, vat_pln = (
            sum((_amount(fa, namespace, f"P_{column}") for column in columns), decimal.Decimal(0))
            for columns in (
                [f"13_{rate}" for rate in RATES],
                [f"14_{rate}" for rate in RATES],
                [f"14_{rate}W" for rate in RATES],
            )
        )
        total = _amount(fa, namespace, "P_15")
        rate = None if currency == nbp.PLN else _stated_rate(fa, namespace)
        not_covered = _not_covered(fa, namespace, currency)
        corrects = tuple(
            Corrected(
                datetime.date.fromisoformat(_text(each, namespace, "DataWystFaKorygowanej")),
                _text(each, namespace, "NrFaKorygowanej"),
                _text(each, namespace, "NrKSeFFaKorygowanej"),
            )
            for each in fa.iterfind(f"{{{namespace}}}DaneFaKorygowanej")
        )
    except ValueError, decimal.InvalidOperation:
        return unread

    if not not_covered and _text(fa, namespace, "RodzajFaktury") == "ROZ" and net + vat > total + ROUNDING:
        not_covered = ADVANCES_NOT_TAKEN_OFF

    if max(map(abs, (net, vat, vat_pln, total))) > LARGEST_AMOUNT or service_end.year > LAST_YEAR:
        return unread

    items = (_text(row, namespace, "P_7") for row in fa.iterfind(f"{{{namespace}}}FaWiersz"))

    return SupplierInvoice(
        ksef_number=ksef_number,
        number=number,
        supplier_name=_text(supplier, namespace, "Nazwa"),
        supplier_nip=_text(supplier, namespace, "NIP"),
        issued_on=issued_on,
        service_end=service_end,
        paid_on=paid_on,
        currency=currency,
        net=net,
        vat=vat,
        vat_pln=vat if currency == nbp.PLN else vat_pln,
        total=total,
        rate=rate,
        items=", ".join(dict.fromkeys(item for item in items if item)),
        corrects=corrects,
        not_covered=not_covered,
    )


# The seller's own invoices, by the day they were issued, as a sale is entered by its own dates.
SALES = _Wanted(
    role="seller",
    date_type="issue_date",
    read=lambda exported: _read_all(read, exported.invoices()),
    too_many="KSeF holds too many invoices to import. Upload a JPK_EWP instead.",
)

# Suppliers' invoices, by the day KSeF took them, as a supplier may send one long after its issue date
# (issued offline, say). KSeF has two such dates, and "PermanentStorage" (the invoice kept for good) is
# the one its documentation requires for reading invoices again and again: by "Invoicing" (taken for
# processing) one still being processed can turn up later in a range read already
# (https://github.com/CIRFMF/ksef-docs/blob/main/pobieranie-faktur/przyrostowe-pobieranie-faktur.md).
# The two are moments apart, and the day in the KSeF number is the second's. The last minutes may be
# incomplete, up to KSeF's High Water Mark (hwm.md beside it): the next import brings the rest.
PURCHASES = _Wanted(
    role="buyer",
    date_type="permanent_storage",
    read=_read_purchases,
    too_many="KSeF holds too many invoices to import. Add your purchases yourself.",
)


def _parsed(xml: bytes) -> tuple[etree._Element, str, etree._Element] | None:
    """An invoice of FA(3) or FA(2), its namespace and its Fa, or nothing for any other document."""
    try:
        root = etree.fromstring(xml, schema.parser())
    except etree.XMLSyntaxError:
        return None

    namespace = etree.QName(root).namespace or ""
    fa = root.find(f"{{{namespace}}}Fa")
    if etree.QName(root).localname != "Faktura" or fa is None:
        return None

    return root, namespace, fa


def _amount(parent: etree._Element, namespace: str, name: str) -> decimal.Decimal:
    """The amount in the child of that name, nothing where there is none.

    Raises decimal.InvalidOperation for anything but a number.
    """
    return decimal.Decimal(_text(parent, namespace, name) or 0)


def _service_end(fa: etree._Element, namespace: str, issued_on: datetime.date) -> datetime.date:
    """The last day a supplier's invoice is for, on which its VAT falls due where nothing was paid before
    (art. 19a ust. 1, 3 and 8 of the VAT act): the last payment an advance invoice is for, whatever period
    it was paid towards, the end of the period it bills, the day stated for the whole invoice (P_6, on an
    advance invoice the day it was paid), or the last day stated on a line, no line stating one that is the
    issue date. VAT due at the invoice's issue instead (rent, leases, phones: ust. 5 pkt 4) is dated later
    here, never earlier, until the user says it is (`purchases.as_invoiced`)."""
    paid = [part.text or "" for part in fa.iterfind(f"{{{namespace}}}ZaliczkaCzesciowa/{{{namespace}}}P_6Z")]
    if paid and _text(fa, namespace, "RodzajFaktury") in ADVANCES:
        return max(datetime.date.fromisoformat(day.strip()) for day in paid)

    if period_end := fa.findtext(f"{{{namespace}}}OkresFa/{{{namespace}}}P_6_Do"):
        return datetime.date.fromisoformat(period_end.strip())

    done = {_text(fa, namespace, "P_6")} - {""} or _lines_done(fa, namespace, issued_on)

    return max((datetime.date.fromisoformat(day.strip()) for day in done), default=issued_on)


def _paid_on(fa: etree._Element, namespace: str) -> datetime.date | None:
    """The day a supplier's invoice states it was paid in full: the day of the one payment, or of the last
    where several came to all of it (ZnacznikZaplatyCzesciowej 2). Nothing for one paid in part (1), or whose
    terms alone are stated. An advance invoice states here that the advance was paid."""
    payment = fa.find(f"{{{namespace}}}Platnosc")
    if payment is None:
        return None

    paid = []
    if _text(payment, namespace, "Zaplacono") == "1":
        paid = [_text(payment, namespace, "DataZaplaty")]
    elif _text(payment, namespace, "ZnacznikZaplatyCzesciowej") == "2":
        parts = payment.iterfind(f"{{{namespace}}}ZaplataCzesciowa")
        paid = [_text(part, namespace, "DataZaplatyCzesciowej") for part in parts]

    return max(map(datetime.date.fromisoformat, paid), default=None)


def _stated_rate(fa: etree._Element, namespace: str) -> decimal.Decimal | None:
    """The PLN rate an invoice in another currency states, for an advance or on its lines, or nothing
    where it states none or several.

    Raises decimal.InvalidOperation for anything but a number.
    """
    stated = [
        _amount(fa, namespace, "KursWalutyZ"),
        *(_amount(part, namespace, "KursWalutyZW") for part in fa.iterfind(f"{{{namespace}}}ZaliczkaCzesciowa")),
        *(_amount(row, namespace, "KursWaluty") for row in fa.iterfind(f"{{{namespace}}}FaWiersz")),
    ]
    rates = {rate for rate in stated if 0 < rate <= LARGEST_RATE}

    return rates.pop() if len(rates) == 1 else None


def _not_covered(fa: etree._Element, namespace: str, currency: str) -> str:
    """Why the VAT on a supplier's invoice can't be deducted here as charged, or nothing.

    Raises decimal.InvalidOperation for an amount that is not a number.
    """
    notes = fa.iterfind(f"{{{namespace}}}Adnotacje//{{{namespace}}}*")
    marked = {etree.QName(note).localname for note in notes if (note.text or "").strip() == "1"}
    if "P_PMarzy" in marked or _amount(fa, namespace, "P_13_11"):
        return MARGIN_SCHEME
    if "P_18" in marked or _amount(fa, namespace, "P_13_10"):
        return REVERSE_CHARGE
    if "P_16" in marked:
        return CASH_ACCOUNTING

    # An invoice in another currency states each rate's VAT in PLN too (art. 106e ust. 11 of the VAT act).
    if currency != nbp.PLN and any(
        _amount(fa, namespace, f"P_14_{rate}") and not _text(fa, namespace, f"P_14_{rate}W") for rate in RATES
    ):
        return NO_VAT_IN_PLN

    return ""


def _revenue_date(fa: etree._Element, namespace: str, issued_on: datetime.date) -> datetime.date | None:
    """The day the invoice's revenue arose: the last day of the period it bills (art. 14 ust. 1e
    PIT), or the day the service was done, no later than the issue date (ust. 1c), stated for the
    invoice or alike on each line (P_6A), or the issue date where it states neither. Nothing where
    its lines were done on different days."""
    period = fa.find(f"{{{namespace}}}OkresFa")
    if period is not None:
        return datetime.date.fromisoformat(_text(period, namespace, "P_6_Do"))

    done = {_text(fa, namespace, "P_6")} - {""}
    if not done:
        done = _lines_done(fa, namespace, issued_on)
    if len(done) > 1:
        return None

    return min(datetime.date.fromisoformat(done.pop()), issued_on) if done else issued_on


def _lines_done(fa: etree._Element, namespace: str, issued_on: datetime.date) -> set[str]:
    """The days the lines were done on, or none where no line states its own (P_6A). One states it only
    where it differs from the issue date."""
    lines = {_text(row, namespace, "P_6A") for row in fa.iterfind(f"{{{namespace}}}FaWiersz")}

    return {line or issued_on.isoformat() for line in lines} if lines - {""} else set()


def _buyer(identity: etree._Element | None, namespace: str) -> tuple[str, str]:
    """The buyer's country and tax number as the register states them: a NIP's country is Poland,
    and an EU VAT number is kept without its prefix, as for a buyer here. A country the register's
    list does not hold is left out, and so is a buyer with no number (BrakID)."""
    if identity is None:
        return "", ""

    if nip := _text(identity, namespace, "NIP"):
        return "PL", nip

    if vat_number := _text(identity, namespace, "NrVatUE"):
        code = _text(identity, namespace, "KodUE")
        country = EU_COUNTRIES.get(code, code)
    else:
        country, vat_number = _text(identity, namespace, "KodKraju"), _text(identity, namespace, "NrID")

    return (country if country in COUNTRY_NAMES else ""), vat_number


def _text(parent: etree._Element, namespace: str, name: str) -> str:
    """The text of the child of that name, its runs of white space made one space; empty where
    there is none."""
    return " ".join((parent.findtext(f"{{{namespace}}}{name}") or "").split())
