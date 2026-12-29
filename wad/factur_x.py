"""An invoice as the XML inside its PDF states it: Factur-X, also called ZUGFeRD, which puts the EU's
invoice standard (EN 16931) in a PDF as a Cross Industry Invoice of UN/CEFACT (CII).

Both the PDF and the XML are untrusted. The XML is taken out of the PDF by a process of its own,
held to its limits (`wad/pdf_attachment.py`), and read without entities or the network. Nothing is
checked against a schema: what is missing or not built as the standard says is left out, and what is
read is checked as if it were typed (`wad/purchase_reading.py`). Neither the content nor what pypdf
says of it is logged.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import logging
import re
import subprocess
import sys
import threading
from pathlib import Path

from lxml import etree

from wad import figures, schema, turns

logger = logging.getLogger(__name__)

ATTACHMENT_READER = Path(__file__).with_name("pdf_attachment.py")

# One PDF's process at a time: each can take as much memory as it is held to, and SECONDS. An ordinary
# invoice is read in a fraction of a second.
_ATTACHING = threading.Lock()

# The process's exit code for a PDF that holds no file (NO_FILES in pdf_attachment.py, which is not imported here
# for the memory pypdf takes).
NO_FILES = 3

# How long the PDF's process may take in all. It stops itself after less of the processor's time.
SECONDS = 10

INVOICE = "{urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100}CrossIndustryInvoice"
NAMESPACES = {
    "rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
}

# Where each part is, from the root.
DOCUMENT = "rsm:ExchangedDocument"
PROFILE = "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"
TRANSACTION = "rsm:SupplyChainTradeTransaction"
LINES = f"{TRANSACTION}/ram:IncludedSupplyChainTradeLineItem"
SUPPLIER = f"{TRANSACTION}/ram:ApplicableHeaderTradeAgreement/ram:SellerTradeParty"
BUYER = f"{TRANSACTION}/ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty"
SETTLEMENT = f"{TRANSACTION}/ram:ApplicableHeaderTradeSettlement"
SUMS = f"{SETTLEMENT}/ram:SpecifiedTradeSettlementHeaderMonetarySummation"
PERIOD_END = "ram:BillingSpecifiedPeriod/ram:EndDateTime/udt:DateTimeString"

# The codes of a credit note among EN 16931's document types (UNTDID 1001).
CREDIT_NOTES = {"81", "83", "261", "262", "296", "308", "381", "396", "420", "458", "532"}

# A day as CII writes one: format 102, CCYYMMDD.
DAY = re.compile(r"[0-9]{8}")


@dataclasses.dataclass(frozen=True)
class Invoice:
    """What the XML says, each field empty or None where it doesn't say it."""

    credit_note: bool
    number: str
    issued_on: datetime.date | None

    supplier_name: str
    supplier_country: str
    supplier_vat_number: str

    # The buyer's tax numbers, or None where the XML's profile has no place for them.
    buyer_tax_numbers: tuple[str, ...] | None

    # With any VAT charged.
    total: decimal.Decimal | None
    currency: str
    # The rates VAT is charged at, None among them where one isn't known. Empty without VAT.
    vat_rates: frozenset[decimal.Decimal | None]

    # The last day billed, and whether the lines are billed to different ones, which leaves none.
    period_end: datetime.date | None
    several_periods: bool
    # What each line bills.
    items: tuple[str, ...]


class NoFiles:
    """The answer for a PDF that was opened and holds no file at all, so no invoice under any name."""


def read(pdf: bytes) -> Invoice | NoFiles | None:
    """The invoice a PDF carries as XML, NoFiles where it holds no file, or nothing where what it holds
    can't be read as an invoice, or the PDF can't be read.

    Raises turns.BusyError where its turn doesn't come.
    """
    with turns.turn(_ATTACHING):
        xml = _attached(pdf)

    if isinstance(xml, NoFiles):
        return xml

    return turns.read(_read, xml) if xml else None


def _read(xml: bytes) -> Invoice | None:
    """The invoice the XML states, or nothing where it is no CII."""
    try:
        root = etree.fromstring(xml, schema.parser())
    except etree.XMLSyntaxError:
        return None

    # A document type could declare entities, and no CII has one.
    if root.tag != INVOICE or root.getroottree().docinfo.doctype:
        return None

    return _invoice(root)


def _attached(pdf: bytes) -> bytes | NoFiles:
    """The invoice's XML taken out of a PDF, NoFiles where it holds no file, and empty where none of its
    files is one to read or the PDF can't be read.

    The process is started with no environment, which holds this application's secrets, and outside
    this package (-I), whose modules are not its own.
    """
    try:
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-I", str(ATTACHMENT_READER)],
            input=pdf,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            timeout=SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("An invoice's PDF took too long to read")
        return b""

    if done.returncode == NO_FILES:
        return NoFiles()
    if done.returncode:
        logger.warning("An invoice's PDF could not be read: exit code %s", done.returncode)
        return b""

    return done.stdout


def _invoice(root: etree._Element) -> Invoice:
    line_ends = {end for line in root.iterfind(LINES, NAMESPACES) if (end := _period_end(line))}
    several_periods = len(line_ends) > 1
    if several_periods:
        period_end = None
    else:
        period_end = _day(_text(root, f"{SETTLEMENT}/{PERIOD_END}")) or next(iter(line_ends), None)

    # The smallest profile states no tax number of the buyer's.
    states_buyer = not _text(root, PROFILE).lower().endswith(":minimum")

    return Invoice(
        credit_note=_text(root, f"{DOCUMENT}/ram:TypeCode") in CREDIT_NOTES,
        number=_text(root, f"{DOCUMENT}/ram:ID"),
        issued_on=_day(_text(root, f"{DOCUMENT}/ram:IssueDateTime/udt:DateTimeString")),
        supplier_name=_text(root, f"{SUPPLIER}/ram:Name"),
        supplier_country=_text(root, f"{SUPPLIER}/ram:PostalTradeAddress/ram:CountryID").upper(),
        supplier_vat_number=_text(root, f"{SUPPLIER}/ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']"),
        buyer_tax_numbers=_texts(root, f"{BUYER}/ram:SpecifiedTaxRegistration/ram:ID") if states_buyer else None,
        total=figures.read(_text(root, f"{SUMS}/ram:GrandTotalAmount")),
        currency=_text(root, f"{SETTLEMENT}/ram:InvoiceCurrencyCode").upper(),
        vat_rates=_vat_rates(root),
        period_end=period_end,
        several_periods=several_periods,
        items=_texts(root, f"{LINES}/ram:SpecifiedTradeProduct/ram:Name"),
    )


def _vat_rates(root: etree._Element) -> frozenset[decimal.Decimal | None]:
    """The rates VAT is charged at: those of the breakdown's rows that come to any, with None among
    them where the rows don't add up to the invoice's VAT.

    The invoice can state its VAT twice, the second time in the currency the supplier accounts for it
    in, which the rows are not in. That one says only whether there is any.
    """
    rates = set()
    explained = decimal.Decimal(0)
    for row in root.iterfind(f"{SETTLEMENT}/ram:ApplicableTradeTax", NAMESPACES):
        if tax := figures.read(_text(row, "ram:CalculatedAmount")):
            rates.add(figures.read(_text(row, "ram:RateApplicablePercent")))
            explained += tax

    billed_in = _text(root, f"{SETTLEMENT}/ram:InvoiceCurrencyCode")
    stated = [
        (total.get("currencyID", billed_in), figures.read(total.text or ""))
        for total in root.iterfind(f"{SUMS}/ram:TaxTotalAmount", NAMESPACES)
    ]
    if any(total not in {None, explained} for currency, total in stated if currency == billed_in):
        rates.add(None)
    if not rates and any(total for _, total in stated):
        rates.add(None)

    return frozenset(rates)


def _period_end(line: etree._Element) -> datetime.date | None:
    return _day(_text(line, f"ram:SpecifiedLineTradeSettlement/{PERIOD_END}"))


def _text(element: etree._Element, path: str) -> str:
    """The text of the first element at a path, its spaces single, or nothing where there is none."""
    return " ".join((element.findtext(path, namespaces=NAMESPACES) or "").split())


def _texts(element: etree._Element, path: str) -> tuple[str, ...]:
    """The text of every element at a path that has any."""
    return tuple(text for each in element.iterfind(path, NAMESPACES) if (text := " ".join((each.text or "").split())))


def _day(written: str) -> datetime.date | None:
    """A day as CII writes it, or nothing where there is none such."""
    if not DAY.fullmatch(written):
        return None

    try:
        return datetime.date(int(written[:4]), int(written[4:6]), int(written[6:]))
    except ValueError:
        return None
