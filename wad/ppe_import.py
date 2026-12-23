"""The transactions of a taxpayer's PPE account, from the XLSX file e-Urząd Skarbowy exports, read for
the joining mid-year wizard's Check e-Urząd Skarbowy.

e-Urząd Skarbowy's Rozliczenia lists what the tax office booked on the taxpayer's personal account
(PPE), a sole trader's included, and exports it as "Szczegóły transakcji PPE": a few header rows
naming the taxpayer (name, PESEL, NIP), then a table with the columns Typ transkacji (so spelt),
Okres, Kwota, Status, Data, Szczegóły daty and Dodatkowe informacje. A Wpłata row is a payment
received, a Ryczałt row what was due, each for the month in Okres (MM.YYYY), the amount in Kwota.

Only what the comparison needs is read: the NIP, and each Wpłata and Ryczałt row's month, amount
and status. The day (Data) is not read, the month being all a ryczałt payment is counted by. A
Ryczałt row's Kwota is negative and a Wpłata row's positive, and an amount is read as its magnitude,
so both kinds are read alike. A payment counted is one whose Status says the tax office booked or
settled it (Zaksięgowana, Rozliczona, `Transaction.booked`), since counting one it has not credited
would put ryczałt never paid into the PIT-28. Its caller refuses one it would count with any other
status (`check_booked`), naming the status.

An XLSX file is a zip of XML parts. Only the worksheets and the shared strings are opened, each
stored or deflated, and held to a size and to a ratio of what it unpacks to against what it is packed
in, so a file made to unpack to far more than it holds is refused before it is; the parts are parsed
without resolving entities, and one declaring a document type is refused.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import io
import itertools
import re
import zipfile
import zlib
from typing import Final

from lxml import etree

from wad import turns

# Why a file is not read at all.
CHOOSE: Final = "Choose an XLSX file exported from e-Urząd Skarbowy."
NO_TABLE: Final = "The file has no table of PPE transactions."
NO_NIP: Final = "The file doesn't name a NIP."

# How much of a zip is taken: its members, what one part opened unpacks to, all of them together,
# and how many times what it is packed in. An export of a year's transactions is a few dozen kB.
MAX_MEMBERS: Final = 100
MAX_PART: Final = 1024 * 1024
MAX_OPENED: Final = 2 * 1024 * 1024
MAX_RATIO: Final = 200

# How the parts opened may be packed: an XLSX file's are stored or deflated.
COMPRESSIONS: Final = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})

# The parts opened: each worksheet, and the strings the cells share.
WORKSHEET: Final = re.compile(r"xl/worksheets/sheet(\d+)\.xml")
SHARED_STRINGS: Final = "xl/sharedStrings.xml"

# The columns read, as their headings are written, compared without case or extra spaces. The type's
# heading is misspelt in the export; the correct spelling is taken too.
TYPE_HEADINGS: Final = ("typ transkacji", "typ transakcji")
PERIOD_HEADING: Final = "okres"
AMOUNT_HEADING: Final = "kwota"
STATUS_HEADING: Final = "status"

# How a status saying the tax office booked or settled a row begins, compared without case: a
# Zaksięgowana or Rozliczona row, whatever its word's ending.
BOOKED: Final = ("zaksięgowan", "rozliczon")

PERIOD: Final = re.compile(r"(\d{1,2})\.(\d{4})")
AMOUNT: Final = re.compile(r"-?\d{1,13}(?:\.\d+)?")
NIP: Final = re.compile(r"\bNIP\b\W*([\d -]+)")
CENT: Final = decimal.Decimal("0.01")


class ImportRefusedError(Exception):
    """Raised when a file cannot be read, or is not the seller's, saying why."""


class Kind(enum.StrEnum):
    """The rows read, by their Typ transkacji."""

    PAYMENT = "wpłata"
    RYCZALT = "ryczałt"


@dataclasses.dataclass(frozen=True)
class Transaction:
    """A Wpłata or Ryczałt row: the first of the month it is for, its amount, its Status as written,
    and its row in the sheet."""

    kind: Kind
    month: datetime.date
    amount: decimal.Decimal
    status: str
    row: int

    @property
    def booked(self) -> bool:
        """Whether its Status says the tax office booked or settled it."""
        return _heading(self.status).startswith(BOOKED)


@dataclasses.dataclass(frozen=True)
class Statement:
    """What a file says: whose account it is (its NIP) and its Wpłata and Ryczałt rows, in order."""

    nip: str
    transactions: tuple[Transaction, ...]


def read(content: bytes) -> Statement:
    """The statement of an XLSX file, from the first worksheet holding the table.

    Raises ImportRefusedError where the file is no XLSX, too large unpacked, has no table, names no
    NIP, or holds a Wpłata or Ryczałt row whose month or amount can't be read.
    """
    try:
        return turns.read(_opened, content)
    except turns.BusyError as error:
        raise ImportRefusedError(str(error)) from error
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as error:
        # Not a zip, a damaged one, or a member packed in a way this can't unpack or encrypted.
        raise ImportRefusedError(CHOOSE) from error


def _opened(content: bytes) -> Statement:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return _statement(_Parts(archive))


def check_booked(transaction: Transaction) -> None:
    """Refuse a row the tax office has not booked or settled, naming its status."""
    if not transaction.booked:
        said = f"'s status is {transaction.status}" if transaction.status else " has no status"
        message = f"Row {transaction.row}{said}. Import again once the tax office has booked it."
        raise ImportRefusedError(message)


def check_payer(statement: Statement, nip: str) -> None:
    """Refuse a statement of another taxpayer's account."""
    if statement.nip != nip:
        message = f"The file is for NIP {statement.nip}, not yours ({nip})."
        raise ImportRefusedError(message)


class _Parts:
    """The parts of an XLSX file read, each opened at most once and held to the limits."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS:
            raise ImportRefusedError(CHOOSE)

        self.archive = archive
        self.members = {member.filename: member for member in members}
        self.opened = 0
        self.text = 0

    def worksheets(self) -> list[str]:
        """The names of the worksheets, in their order."""
        found = [(int(match[1]), name) for name in self.members if (match := WORKSHEET.fullmatch(name))]

        return [name for _, name in sorted(found)]

    def parsed(self, name: str) -> etree._Element | None:
        """A part's XML, or nothing where the file has no such part."""
        member = self.members.get(name)
        if member is None:
            return None

        if member.compress_type not in COMPRESSIONS:
            raise ImportRefusedError(CHOOSE)

        packed = max(member.compress_size, 1)
        if member.file_size > MAX_PART or member.file_size / packed > MAX_RATIO:
            raise ImportRefusedError(CHOOSE)

        # Read no further than the limit, whatever the member's header says it holds.
        with self.archive.open(member) as part:
            xml = part.read(MAX_PART + 1)

        self.opened += len(xml)
        if len(xml) > MAX_PART or self.opened > MAX_OPENED:
            raise ImportRefusedError(CHOOSE)

        return _xml(xml)


def _xml(xml: bytes) -> etree._Element:
    """A part's root, read without resolving entities or reaching the network, refusing a part that
    declares a document type, which could declare entities; no part of an XLSX declares one."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as error:
        raise ImportRefusedError(CHOOSE) from error

    if root.getroottree().docinfo.doctype:
        raise ImportRefusedError(CHOOSE)

    return root


def _statement(parts: _Parts) -> Statement:
    """The statement of the first worksheet whose rows hold the table: the NIP from the rows above
    its headings, and each Wpłata and Ryczałt row under them."""
    strings = _shared_strings(parts.parsed(SHARED_STRINGS))
    for name in parts.worksheets():
        sheet = parts.parsed(name)
        rows = _rows(sheet, strings, parts) if sheet is not None else []
        for index, (_, cells) in enumerate(rows):
            columns = _columns(cells)
            if columns is not None:
                return Statement(nip=_nip(rows[:index]), transactions=_transactions(rows[index + 1 :], *columns))

    raise ImportRefusedError(NO_TABLE)


def _shared_strings(root: etree._Element | None) -> list[str]:
    """The strings the cells share, by their index, without the spaces around them: taken off here,
    so the cells naming one string hold one copy of it."""
    if root is None:
        return []

    return [_joined(item).strip() for item in root.iterfind("{*}si")]


def _joined(item: etree._Element) -> str:
    """The text of a string item: its runs' joined where it is formatted in parts. Its phonetic
    reading (rPh), if any, is no part of it."""
    return "".join(each.text or "" for each in item.iter("{*}t") if etree.QName(each.getparent()).localname != "rPh")  # ty: ignore[invalid-argument-type]


def _rows(sheet: etree._Element, strings: list[str], parts: _Parts) -> list[tuple[int, dict[int, str]]]:
    """Each row of a worksheet with its number, and its cells' text by column, from 0. A cell
    omitted, as an empty one is, is not in it. Refused where the text of the file's cells comes to
    more than MAX_OPENED: any number of cells can name one shared string, and each is read in full."""
    rows = []
    for position, row in enumerate(sheet.iterfind("{*}sheetData/{*}row"), start=1):
        written = row.get("r") or ""
        number = _index(written) or position
        cells = {}
        for column, cell in enumerate(row.iterfind("{*}c")):
            reference = cell.get("r")
            text = _text(cell, strings)
            parts.text += len(text)
            if parts.text > MAX_OPENED:
                raise ImportRefusedError(CHOOSE)

            cells[_column(reference) if reference else column] = text
        rows.append((number, cells))

    return rows


def _column(reference: str) -> int:
    """The column of a cell reference, from 0: B7 is 1. A worksheet's last is XFD, so no more than
    three letters are read."""
    index = 0
    for letter in itertools.takewhile(lambda each: "A" <= each <= "Z", reference[:3].upper()):
        index = index * 26 + ord(letter) - ord("A") + 1

    return index - 1


def _text(cell: etree._Element, strings: list[str]) -> str:
    """A cell's value as text: a shared string looked up, an inline one's text, or the value as
    written (a number, say). Nothing for a shared string the file doesn't hold."""
    kind = cell.get("t")
    inline = cell.find("{*}is")
    if kind == "inlineStr":
        return _joined(inline).strip() if inline is not None else ""

    value = (cell.findtext("{*}v") or "").strip()
    if kind == "s":
        index = _index(value)
        return strings[index] if index is not None and index < len(strings) else ""

    return value


def _index(written: str) -> int | None:
    """A row's number or a shared string's index as written, or nothing where it is none: no more
    digits than a worksheet's rows run to."""
    return int(written) if re.fullmatch(r"[0-9]{1,9}", written) else None


def _heading(text: str) -> str:
    return " ".join(text.split()).casefold()


def _columns(cells: dict[int, str]) -> tuple[int, int, int, int] | None:
    """The columns of the type, the period, the amount and the status where a row holds the table's
    headings, or nothing where it doesn't. The amount's heading may name the currency: Kwota
    (PLN)."""
    headings = {_heading(text): column for column, text in cells.items()}
    kind = next((headings[name] for name in TYPE_HEADINGS if name in headings), None)
    period = headings.get(PERIOD_HEADING)
    amount = next((column for heading, column in headings.items() if heading.startswith(AMOUNT_HEADING)), None)
    status = headings.get(STATUS_HEADING)
    if kind is None or period is None or amount is None or status is None:
        return None

    return kind, period, amount, status


def _nip(rows: list[tuple[int, dict[int, str]]]) -> str:
    """The NIP the header rows name: in a cell of its own after one saying NIP, or after NIP in the
    same cell."""
    for _, cells in rows:
        texts = [cells[column] for column in sorted(cells) if cells[column]]
        for index, text in enumerate(texts):
            found = NIP.search(text)
            if found is not None and len(digits := re.sub(r"\D", "", found[1])) == 10:
                return digits

            if _heading(text).rstrip(":").strip() == "nip" and index + 1 < len(texts):
                digits = re.sub(r"[ -]", "", texts[index + 1])
                if re.fullmatch(r"\d{10}", digits):
                    return digits

    raise ImportRefusedError(NO_NIP)


def _transactions(
    rows: list[tuple[int, dict[int, str]]], kind: int, period: int, amount: int, status: int
) -> tuple[Transaction, ...]:
    """The Wpłata and Ryczałt rows under the headings. Any other row, an empty one or another type
    of transaction, is passed over."""
    read = []
    for number, cells in rows:
        found = next((each for each in Kind if _heading(cells.get(kind, "")) == each.value), None)
        if found is None:
            continue

        month = _month(cells.get(period, ""))
        value = _amount(cells.get(amount, ""))
        if month is None or value is None:
            message = f"Can't read row {number} of the file."
            raise ImportRefusedError(message)

        read.append(Transaction(found, month, value, cells.get(status, ""), number))

    return tuple(read)


def _month(written: str) -> datetime.date | None:
    """The first of the month an Okres of MM.YYYY names, or nothing for another value."""
    found = PERIOD.fullmatch(written.strip())
    if found is None or not 1 <= int(found[1]) <= 12:
        return None

    return datetime.date(int(found[2]), int(found[1]), 1)


def _amount(written: str) -> decimal.Decimal | None:
    """An amount to the grosz, without its sign, as a number cell holds it or as text written with
    spaces between the thousands and a decimal comma; nothing for another value."""
    normal = re.sub(r"\s", "", written).replace(",", ".")
    if AMOUNT.fullmatch(normal) is None:
        return None

    return abs(decimal.Decimal(normal)).quantize(CENT, rounding=decimal.ROUND_HALF_UP)
