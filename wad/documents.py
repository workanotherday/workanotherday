from __future__ import annotations

import calendar
import dataclasses
import datetime
import itertools
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from weasyprint import HTML
from weasyprint.urls import URLFetcher

from wad import invoicing
from wad.calendar_utils import WorkedDay, compute_monthly_summary, days_in, logged_days, worked_days
from wad.countries import EU_COUNTRY_CODES, VAT_FORMATTING, country_name, eu_vat_number, vat_prefix
from wad.ksef import fa3, verification
from wad.ksef.invoice import VatTreatment
from wad.models import POLAND, Contract, Invoice

if TYPE_CHECKING:
    import decimal

    from wad.models import LoggedHours, TimeOff

# The built stylesheet, read out of the source tree rather than through the static manifest
# so that a document renders whether or not collectstatic has run.
STYLESHEET = "css/output.css"

# One render at a time per process. A year of records takes the process from about 150 MB to
# 240, and overlapping renders add up - four at once, one on each gunicorn thread, reach 475 -
# where running out of memory kills every request in the worker. Nothing is lost by
# waiting: renders are Python holding the interpreter, so overlapping ones only take turns, and
# four in a row finish sooner than four at once.
_RENDERING = threading.Lock()

# What ends one identifier in a party's tax IDs: a space or a line break, or the colon, comma or
# semicolon between a label and a number or between two numbers.
IDENTIFIER_BREAK = re.compile(r"[\s:,;]+")


class RenderError(Exception):
    """Raised when no document could be produced."""


def reverse_charge(record: Invoice) -> bool:
    """Whether a stored invoice bears the reverse-charge annotation.

    Read from the invoice's own VAT treatment, the same value the frozen XML was rendered from.
    Asking the contract would let editing it afterwards redraw a document that has already been
    issued - dropping the annotation art. 106e requires, on a record whose party snapshots and
    XML have not changed at all.
    """
    return bool(record.vat_treatment) and VatTreatment(record.vat_treatment).reverse_charged


def exemption_basis(record: Invoice) -> str:
    """The provision the invoice says its sale is exempt from VAT under (`invoicing.exemption_basis`).

    An invoice sent states what its file does, as with the seller's prefix (`_seller_prefixed`):
    the provision worked out follows the seller's details, which can change afterwards.
    """
    if record.vat_treatment == VatTreatment.EXEMPT and record.xml and record.keeps_file:
        return fa3.exemption_basis(bytes(record.xml))

    return invoicing.exemption_basis(record)


def verification_url(record: Invoice) -> str:
    """The link art. 106gb ust. 5 requires on an invoice handed over outside KSeF.

    Taken over the bytes that were sent, so the link resolves to the invoice KSeF actually
    holds. Empty without a digest: sending freezes one first, so an accepted invoice normally
    has one, and guarding anyway keeps a half-recorded invoice from turning its own page into
    a server error. Empty on the demo for an invoice the fake KSeF took: the Ministry's site
    would not find it.
    """
    if not record.xml_sha256 or (settings.DEMO and not record.demo_real_ksef):
        return ""

    return verification.verification_url(
        record.seller_nip,
        record.issue_date,
        record.xml_sha256,
        verification.BASE_URLS[settings.KSEF_ENVIRONMENT],
    )


def seller_tax_number(record: Invoice) -> str:
    """The seller's NIP as the document prints it, which art. 106e ust. 1 pkt 4 requires, with PL
    before it for a business in another member state (pkt 24 lit. a).

    Empty for a seller without one, and where the seller's tax IDs on the invoice already
    state it, so the number is not printed twice.
    """
    nip = record.seller_nip
    if not nip:
        return ""

    full = f"{POLAND}{nip}"
    if _seller_prefixed(record):
        return "" if _states(record.seller_tax_ids, full, prefix=POLAND) else f"VAT ID {full}"

    return "" if _states(record.seller_tax_ids, nip, full, prefix=POLAND) else f"NIP {nip}"


def _seller_prefixed(record: Invoice) -> bool:
    """Whether the seller's NIP is stated with PL before it.

    An invoice sent states what its file does, one sent before the file stated the prefix
    included, and so does a rejected one to be sent again with the same file. Any other draft
    states what its file will.
    """
    if record.xml and record.keeps_file:
        return fa3.states_seller_prefix(bytes(record.xml))

    return record.goes_to_ksef and record.vat_treatment == VatTreatment.EU_SERVICES


def buyer_tax_number(record: Invoice) -> str:
    """The buyer's tax number as the document prints it, which art. 106e ust. 1 pkt 5 requires.

    A Polish business is identified by its NIP; one in another member state by its VAT number,
    written in full with its prefix as KSeF holds it; one elsewhere by the number its own
    country issues. Empty for a buyer without one, and where the buyer's tax IDs on the
    invoice already state it.
    """
    country, number = record.buyer_country, record.buyer_tax_id
    if not number:
        return ""

    if country == POLAND:
        stated = _states(record.buyer_tax_ids, number, f"{POLAND}{number}", prefix=POLAND)
        return "" if stated else f"NIP {number}"

    if country in EU_COUNTRY_CODES:
        full = eu_vat_number(country, number)
        return "" if _states(record.buyer_tax_ids, full, prefix=vat_prefix(country)) else f"VAT ID {full}"

    return "" if _states(record.buyer_tax_ids, number) else f"Tax ID {number}"


def _states(tax_ids: str, *numbers: str, prefix: str = "") -> bool:
    """Whether an identifier in a party's tax IDs is one of these numbers, punctuation aside.

    Compared whole, the prefix given taken together with the identifier written after it, so a
    number written with spaces inside it, inside a longer identifier or under another
    country's prefix is not stated, and is printed from its field as well: the number appearing
    twice being the lesser fault than its going missing.
    """
    wanted = {_compact(number) for number in numbers}
    identifiers = [_compact(identifier) for identifier in IDENTIFIER_BREAK.split(tax_ids)]
    prefixed = [
        identifier + following
        for identifier, following in itertools.pairwise(identifiers)
        if prefix and identifier == prefix
    ]

    return any(identifier in wanted for identifier in identifiers + prefixed)


def _compact(text: str) -> str:
    """A tax number as it is compared: without its spacing and punctuation, in capitals."""
    return VAT_FORMATTING.sub("", text).upper()


def service_period(start: datetime.date, end: datetime.date) -> str:
    """The period billed, as the document prints it: June 2026, or for part of the month its first
    and last day (10 to 30 June 2026).

    Its end is the day the service was completed, which art. 106e ust. 1 pkt 6 requires. An
    invoice bills one month at most, so the month is named once.
    """
    if start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]:
        return f"{end:%B %Y}"

    first = "" if start == end else f"{start.day} to "
    return f"{first}{end.day} {end:%B %Y}"


def document_context(record: Invoice) -> dict[str, object]:
    """Values for the printable invoice, named as the document template expects them."""
    lines = list(record.lines.all())

    return {
        "invoice": record,
        "lines": lines,
        # The state a correction found, which the document has to show beside the state it
        # leaves for the difference between them to be readable. Empty for an invoice.
        "before_lines": list(record.corrects.lines.all()) if record.corrects else [],
        "reverse_charge": reverse_charge(record),
        "vat_rate": record.vat_rate,
        "exempt": record.vat_treatment == VatTreatment.EXEMPT,
        "exemption_basis": exemption_basis(record),
        # The country each party is established in, which the address fields do not carry:
        # it is stored beside them as a code, sent to KSeF as structured data, and decides
        # whether the sale is reverse-charged. Read from the invoice's own snapshots, so it
        # is the country the document was drawn up against.
        "seller_country_name": country_name(record.seller_country),
        "buyer_country_name": country_name(record.buyer_country),
        "seller_tax_number": seller_tax_number(record),
        "buyer_tax_number": buyer_tax_number(record),
        "service_period": service_period(record.period_start, record.period_end),
        "net_total": record.net_total,
        "vat_total": record.vat_total,
        "gross_total": record.gross_total,
        "vat_difference": record.vat_total - record.corrects.vat_total if record.corrects else None,
        "verification": (
            {"verification_url": verification_url(record)} if record.state == Invoice.State.ACCEPTED else None
        ),
        "unissued": not record.is_issued,
        # Read here rather than from a request's context, as a document is also drawn without one.
        "demo": settings.DEMO,
    }


def stylesheet() -> str:
    """The whole built stylesheet, to be carried inside the document.

    The renderer is handed the page as a string and may fetch nothing, so a document that
    linked its styles would come out unstyled.
    """
    path = finders.find(STYLESHEET)
    if path is None:
        message = f"{STYLESHEET} is not among the static files, so no document can be styled."
        raise RenderError(message)

    return Path(str(path)).read_text(encoding="utf-8")


def invoice_html(record: Invoice) -> str:
    """The invoice as a page of its own, carrying everything it needs to be rendered."""
    return render_to_string(
        "wad/invoice_page.html",
        {**document_context(record), "stylesheet": stylesheet()},
    )


@dataclasses.dataclass(frozen=True)
class RecordedMonth:
    """A month of a contract's records: the days worked in it, none where its time is not tracked, and
    the invoices that bill it."""

    start: datetime.date
    days: list[WorkedDay]
    # In full working days for a contract in days; for one in hours, the days hours are logged on.
    days_worked: float
    # Each invoice already drawn, by the partial a stored invoice's own page draws it with.
    invoices: list[str]

    @property
    def hours_worked(self) -> int | decimal.Decimal:
        return sum((day.hours for day in self.days), start=0)


def recorded_months(contract: Contract, first: datetime.date, last: datetime.date) -> list[RecordedMonth]:
    """Every month from `first` to `last` the contract ran in, with what it billed for each.

    An invoice belongs to the month it bills rather than the day it was issued, so one issued
    in January for December's work goes with December. A correction bills the period of the
    invoice it corrects and so follows it, in the order the two were issued. Only what has
    been issued counts: a draft or a rejected invoice was never handed to anybody, and an
    invoice still in flight is not yet known to be one.

    A month an invoice was issued for is on record whatever the contract's term says now. The
    term can be edited after the fact, and an invoice the buyer holds does not stop existing
    because of it; its work record lists no days, the calendar counting none outside the term.

    A contract whose time is not tracked has only its invoices on record, so only the months that
    have any are listed.
    """
    last_day = last.replace(day=calendar.monthrange(last.year, last.month)[1])

    invoices = (
        contract.invoices.filter(
            state__in=Invoice.ISSUED_STATES,
            period_start__range=(first, last_day),
        )
        .select_related("corrects")
        .prefetch_related("lines", "corrects__lines")
        .order_by("issue_date", "created_at")
    )
    billing: defaultdict[datetime.date, list[Invoice]] = defaultdict(list)
    for record in invoices:
        billing[record.period_start.replace(day=1)].append(record)

    time_off: list[TimeOff] = []
    logged: list[LoggedHours] = []
    term: set[datetime.date] = set()
    if contract.tracks_time:
        time_off = list(contract.time_off.all())
        logged = list(contract.logged_hours.all())
        term = {
            datetime.date(summary["year"], summary["month"], 1)
            for summary in compute_monthly_summary(contract, time_off)
        }

    months: list[RecordedMonth] = []
    for start in sorted({month for month in term if first <= month <= last} | billing.keys()):
        if contract.tracked_in_hours:
            days = logged_days(contract, logged, start.year, start.month)
            days_worked = float(len(days))
        elif not contract.tracks_time:
            days, days_worked = [], 0.0
        else:
            days = worked_days(contract, time_off, start.year, start.month)
            days_worked = days_in(contract, days)

        months.append(
            RecordedMonth(
                start=start,
                days=days,
                days_worked=days_worked,
                invoices=[
                    render_to_string("wad/_invoice_document.html", document_context(record))
                    for record in billing[start]
                ],
            )
        )

    return months


def records_html(contract: Contract, first: datetime.date, last: datetime.date) -> str:
    """A stretch of a contract's records as one page, each month's work followed by its invoices."""
    return render_to_string(
        "wad/records_page.html",
        {
            "contract": contract,
            "first": first,
            "last": last,
            "months": recorded_months(contract, first, last),
            "stylesheet": stylesheet(),
        },
    )


def records_pdf(contract: Contract, first: datetime.date, last: datetime.date) -> bytes:
    """Render a stretch of a contract's records to one A4 PDF.

    The evidence that the services an invoice bills were supplied: the invoice itself, and a
    record of the days worked for it. One file rather than one per invoice, because it is
    asked for and handed over as one.
    """
    return _printed(records_html(contract, first, last), f"the records of contract {contract.pk}")


def invoice_pdf(record: Invoice) -> bytes:
    """Render an invoice to an A4 PDF, which is the document a buyer is sent.

    WeasyPrint rather than a browser, because it renders inside the process in a few tens
    of megabytes, where a headless browser needs several times as much.
    """
    return _printed(invoice_html(record), f"invoice {record.number}")


def printable(html: str) -> HTML:
    """A page that carries everything it needs, as WeasyPrint lays it out and prints it.

    The fetcher is allowed no protocol at all: a resource the page asked for could only have
    been named by data, and a render reading a local file or calling out to a host because
    of what a party's address said is not one to make. WeasyPrint logs a refused fetch as an
    error and renders on without the resource.
    """
    return HTML(string=html, url_fetcher=URLFetcher(allowed_protocols=()))


def _printed(html: str, what: str) -> bytes:
    """Print a page that carries everything it needs to a PDF, naming `what` it is on failure.

    Whatever stops the render comes out as RenderError, because that is what the callers
    answer: a send records the attempt it could not make, and a download says it could not
    be produced. A layout WeasyPrint cannot handle, a library it cannot load and memory it
    cannot get all leave the document just as missing.
    """
    try:
        with _RENDERING:
            return printable(html).write_pdf()
    except Exception as error:
        message = f"WeasyPrint could not render {what}: {error}"
        raise RenderError(message) from error
