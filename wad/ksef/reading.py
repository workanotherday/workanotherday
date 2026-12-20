"""The seller's own sales invoices, read back from KSeF, whichever software issued them.

A taxpayer who joins mid-year issued the invoices of the months before the first month in Work
Another Day elsewhere, and from April 2026 KSeF holds nearly all of them (February and March only
where the seller chose to use it). They are read as KSeF hands a taxpayer's invoices over in bulk:
an export of every invoice in which the seller is Podmiot1, for a range of issue dates. KSeF takes
a range of at most 100 days, counted in UTC, so a year is four exports (`WINDOW`).

Reading needs a token with the permission to read invoices ("Przeglądanie faktur", InvoiceRead).
One generated with only the permission to issue them is refused with a 403, and the seller is told
to replace the stored token with one holding both; sending goes on with the old one until then.
A token saved in Joining mid-year is asked about at once, with the smallest read KSeF has
(`can_read`).

The whole read happens while the seller waits for the page, as a rehearsal does: KSeF prepares an
export of a year's invoices in seconds, and the token is unsealed only for a request the owner
makes (`wad.keys`). An export still not ready after `WAIT` is given up on, and the seller is told
to try again.

`sales` reads each invoice into what the register needs of it (`Sale`); what it is entered as is
for `wad.entries` to decide.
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
from typing import TYPE_CHECKING

from django.conf import settings
from ksef2 import (
    Client,
    Environment,
    KSeFAuthError,
    KSeFException,
    KSeFExportTimeoutError,
    KSeFPermissionDeniedError,
    KSeFRateLimitError,
    KSeFTransportError,
)
from ksef2.models import InvoiceMetadataParams, InvoicesFilter
from lxml import etree

from wad import schema, turns
from wad.calendar_utils import POLAND_TZ
from wad.countries import COUNTRY_NAMES, VAT_PREFIXES
from wad.ksef import sending

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from ksef2.clients import ExportJob
    from ksef2.models import InvoicePackage

    from wad.models import Seller

logger = logging.getLogger(__name__)

# The issue dates one export covers. A day short of KSeF's 100, so a range crossing the end of
# summer time, which is an hour longer in UTC than in dates, stays inside it. KSeF's production takes 20
# exports an hour for a taxpayer, so about five imports of a whole year.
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

# How KSeF details a 403 for a token without the permission an operation needs, the permission to
# read invoices it lacks, and the permission to issue them, which such a token may still hold.
MISSING_PERMISSIONS = "missing-permissions"
INVOICE_READ = "InvoiceRead"
INVOICE_WRITE = "InvoiceWrite"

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


def sales(seller: Seller, ksef_token: str, *, issued_from: datetime.date, issued_to: datetime.date) -> list[Sale]:
    """Every invoice the seller issued from `issued_from` to `issued_to`, as KSeF holds them, each
    once, in the order they were issued.

    Raises ReadError for anything that kept them from being read: ForbiddenError for a token
    without the permission to read them, TokenRefusedError for one KSeF refuses, UnavailableError
    where KSeF could not be asked.
    """
    with _read_errors(seller), _client(seller, ksef_token) as client:
        authenticated = client.authentication.with_token(ksef_token=ksef_token, nip=seller.nip)
        exports = [
            authenticated.invoices.export(_filters(start, end)) for start, end in windows(issued_from, issued_to)
        ]
        deadline = time.monotonic() + WAIT
        found = {}
        for export in exports:
            _ready(seller, export, deadline)
            # `wait()` looks at the status once more and downloads the package that look names. That
            # package is checked again here, after the download.
            exported = export.wait(timeout=max(deadline - time.monotonic(), 0), poll_interval=POLL_INTERVAL)
            _whole(seller, exported.package)
            found.update(_sales(exported.invoices()))

    return sorted(found.values(), key=lambda sale: (sale.issued_on or datetime.date.min, sale.number, sale.ksef_number))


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
            authenticated.invoices.search(_filters(today, today), InvoiceMetadataParams()).first_response()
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
        if _sends_only(error):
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


def _sends_only(error: KSeFPermissionDeniedError) -> bool:
    """Whether KSeF refused a read for the token lacking the permission to read invoices while
    holding the one to issue them, as its answer details (ForbiddenProblemDetails), naming both:
    a token that still sends."""
    if getattr(error.response, "reasonCode", "") != MISSING_PERMISSIONS:
        return False

    security = getattr(error.response, "security", None) or {}

    return INVOICE_READ in security.get("requiredAnyOfPermissions", ()) and INVOICE_WRITE in security.get(
        "presentPermissions", ()
    )


def windows(first: datetime.date, last: datetime.date) -> list[tuple[datetime.date, datetime.date]]:
    """The issue dates from `first` to `last`, in ranges one export takes."""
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


def _filters(start: datetime.date, end: datetime.date) -> InvoicesFilter:
    """The seller's own invoices issued from `start` to `end`, days in Poland."""
    return InvoicesFilter(
        role="seller",
        date_type="issue_date",
        date_from=datetime.datetime.combine(start, datetime.time(), tzinfo=POLAND_TZ),
        date_to=datetime.datetime.combine(end, datetime.time.max, tzinfo=POLAND_TZ),
        amount_type="netto",
    )


def _ready(seller: Seller, export: ExportJob, deadline: float) -> None:
    """Wait for KSeF to prepare an export, asking for its status directly, so a refusal or a lost
    connection reaches `_read_errors` as it is, and a package that is not whole (`_whole`) is refused
    before it is downloaded.

    Raises ReadError where KSeF could not prepare it, prepared one that is not whole, or had not
    prepared it by `deadline`.
    """
    while True:
        status = export.get_status()
        if status.status.code == EXPORTED:
            _whole(seller, status.package)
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


def _whole(seller: Seller, package: InvoicePackage | None) -> None:
    """Refuse a ready export's package unless it holds every invoice in its range: a missing one
    would read as invoices no longer in KSeF.

    Raises ReadError for an export ready without a package, or with one KSeF cut short or too large
    to hold in memory.
    """
    if package is None:
        logger.warning("KSeF reported an export for seller %s ready without a package", seller.pk)
        raise ReadError(NOT_PROVIDED)

    # A package stops at 10,000 invoices, which no sole trader issues in 99 days. Nor does one pass
    # LARGEST_PACKAGE.
    if package.is_truncated or package.size > LARGEST_PACKAGE:
        message = "KSeF holds too many invoices to import. Upload a JPK_EWP instead."
        raise ReadError(message)


def _sales(invoices: Iterable[tuple[str, bytes]]) -> dict[str, Sale]:
    """The invoices of a package, each read as it comes out of it, under its KSeF number.

    Each invoice's XML is let go once read: KSeF takes one of up to 3 MB with its attachments,
    which a year's would add up past. All are read in one turn, waited for as long as the exports
    are: without it the exports would have to be made again.
    """

    def every() -> dict[str, Sale]:
        return {ksef_number: read(ksef_number, xml) for ksef_number, xml in invoices}

    return turns.read(every, wait=WAIT)


def read(ksef_number: str, xml: bytes) -> Sale:
    """An invoice of FA(3), or of FA(2) issued in KSeF 1.0, as a `Sale`.

    Read by the elements' names in whichever of the two namespaces the invoice is in, which name
    alike everything read here. Anything else, an invoice in KSeF's other schemas (PEF) say, is a
    sale known only by its KSeF number.
    """
    try:
        root = etree.fromstring(xml, schema.parser())
    except etree.XMLSyntaxError:
        return Sale(ksef_number=ksef_number)

    namespace = etree.QName(root).namespace or ""
    fa = root.find(f"{{{namespace}}}Fa")
    if etree.QName(root).localname != "Faktura" or fa is None:
        return Sale(ksef_number=ksef_number)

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
        # A line states its own day only where it differs from the issue date.
        lines = {_text(row, namespace, "P_6A") for row in fa.iterfind(f"{{{namespace}}}FaWiersz")}
        if lines - {""}:
            done = {line or issued_on.isoformat() for line in lines}
    if len(done) > 1:
        return None

    return min(datetime.date.fromisoformat(done.pop()), issued_on) if done else issued_on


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
