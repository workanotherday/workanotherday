"""XLSX exports of "Szczegóły transakcji PPE", as e-Urząd Skarbowy's Rozliczenia exports a
taxpayer's tax account, which Check e-Urząd Skarbowy reads.

The layout: header rows naming the taxpayer (name, PESEL, NIP), then a
table with the columns Typ transkacji (so spelt), Okres (MM.YYYY), Kwota, Status, Data (an Excel
date number), Szczegóły daty and Dodatkowe informacje. `xlsx` keeps text in the shared strings, as
Excel keeps it, for the reader's tests; `export` writes a file as
e-Urząd Skarbowy lays one out (below), for the harness. Amounts and dates are number cells in both.

Its layout: every text cell an inline string, and no row or cell carrying its reference; the
rows "e-Urząd Skarbowy", an empty one, "Szczegóły transakcji PPE", the taxpayer's name in capitals,
"PESEL: ..." and "NIP: ..." (label and value in one cell), an empty one, the headings with "Kwota
(PLN)", then the transactions, the latest month first and each month's Ryczałt row before its
Wpłata, and after two empty rows the day and time it was generated, an empty row and a
disclaimer. A Ryczałt row states the month's ryczałt due as a negative amount in whole złoty, dated
with its Termin płatności; a Wpłata row the amount paid, positive, dated with its Data wpłaty.
"""

from __future__ import annotations

import datetime
import io
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from xml.sax.saxutils import escape

if TYPE_CHECKING:
    import decimal

MAIN: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

HEADINGS: Final = (
    "Typ transkacji",
    "Okres",
    "Kwota",
    "Status",
    "Data",
    "Szczegóły daty",
    "Dodatkowe informacje",
)


@dataclass(frozen=True)
class Row:
    """A transaction of the table: its type, Okres as written, Kwota as a number cell holds it, and
    its Status."""

    kind: str
    period: str
    amount: str
    status: str = "Zaksięgowana"


def payment(month: int, year: int, amount: str) -> Row:
    """A Wpłata for a month."""
    return Row("Wpłata", f"{month:02d}.{year}", amount)


def ryczalt(month: int, year: int, amount: str) -> Row:
    """A Ryczałt row, what was due for a month."""
    return Row("Ryczałt", f"{month:02d}.{year}", amount)


def header(*, name: str, pesel: str, nip: str) -> list[list[str]]:
    """The rows naming the taxpayer above the table, each a label and its value."""
    return [["Imię i nazwisko", name], ["PESEL", pesel], ["NIP", nip]]


def xlsx(  # noqa: PLR0913
    *rows: Row,
    name: str,
    pesel: str,
    nip: str,
    headings: tuple[str, ...] = HEADINGS,
    above: list[list[str]] | None = None,
    sheet: str | None = None,
) -> bytes:
    """An export holding these transactions, under the header rows naming the taxpayer `name`,
    `pesel` and `nip` (or those given, `above`) and the table's headings. `sheet` replaces the
    worksheet's XML whole."""
    strings: list[str] = []

    def shared(text: str) -> str:
        if text not in strings:
            strings.append(text)
        return f'<c t="s"><v>{strings.index(text)}</v></c>'

    def number(value: str) -> str:
        return f"<c><v>{value}</v></c>"

    lines = [
        [shared(text) for text in line]
        for line in (header(name=name, pesel=pesel, nip=nip) if above is None else above)
    ]
    lines.append([])
    lines.append([shared(text) for text in headings])
    for index, row in enumerate(rows):
        date = str(46000 + index)
        lines.append(
            [
                shared(row.kind),
                shared(row.period),
                number(row.amount),
                shared(row.status),
                number(date),
                shared("Data wpływu"),
                shared(""),
            ]
        )

    worksheet = sheet or (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{MAIN}"><sheetData>'
        + "".join(f'<row r="{number}">{"".join(cells)}</row>' for number, cells in enumerate(lines, start=1))
        + "</sheetData></worksheet>"
    )

    return archive(
        {
            "xl/worksheets/sheet1.xml": worksheet,
            "xl/sharedStrings.xml": (
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><sst xmlns="{MAIN}">'
                + "".join(f"<si><t>{escape(text)}</t></si>" for text in strings)
                + "</sst>"
            ),
        }
    )


def archive(parts: dict[str, str]) -> bytes:
    """A zip of the workbook's other parts beside these, as Excel packs an XLSX file."""
    everything = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/></Types>'
        ),
        "xl/workbook.xml": (
            f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{MAIN}"><sheets>'
            '<sheet name="Transakcje" sheetId="1"/></sheets></workbook>'
        ),
        **parts,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, text in everything.items():
            zipped.writestr(name, text)

    return buffer.getvalue()


# The export's headings, the amount's naming its currency.
EXPORT_HEADINGS: Final = (
    "Typ transkacji",
    "Okres",
    "Kwota (PLN)",
    "Status",
    "Data",
    "Szczegóły daty",
    "Dodatkowe informacje",
)

# The words of the export's rows: the two kinds of transaction read, the status of one the tax
# office booked and settled, and what each kind's day is.
RYCZALT: Final = "Ryczałt"
PAYMENT: Final = "Wpłata"
SETTLED: Final = "Rozliczona"
DUE_DAY: Final = "Termin płatności"
PAID_DAY: Final = "Data wpłaty"

DISCLAIMER: Final = (
    "Raport ma charakter informacyjny i może nie uwzględniać wszystkich danych, "
    "które posiada Krajowa Administracja Skarbowa."
)

# The day Excel's dates count from, as its 1900 system counts them past its 29 February 1900.
EXCEL_EPOCH: Final = datetime.date(1899, 12, 30)


@dataclass(frozen=True)
class Transaction:
    """A row of the export: its type, the month it is for, Kwota with its sign, its Status, and
    its day with what the day is (Szczegóły daty)."""

    kind: str
    month: datetime.date
    amount: decimal.Decimal
    status: str
    day: datetime.date
    details: str


def export(
    transactions: list[Transaction], *, name: str, pesel: str, nip: str, generated_at: datetime.datetime
) -> bytes:
    """An XLSX file as e-Urząd Skarbowy exports Szczegóły transakcji PPE, holding these transactions
    in the order given, for the taxpayer `name`, `pesel` and `nip`, generated at `generated_at`."""

    def text(value: str) -> str:
        return f'<c t="inlineStr"><is><t>{escape(value)}</t></is></c>'

    def row(*cells: str) -> str:
        return f"<row>{''.join(cells)}</row>"

    rows = [
        row(text("e-Urząd Skarbowy")),
        row(),
        row(text("Szczegóły transakcji\u00a0PPE")),
        row(text(name.upper())),
        row(text(f"PESEL: {pesel}")),
        row(text(f"NIP: {nip}")),
        row(),
        row(*(text(heading) for heading in EXPORT_HEADINGS)),
        *(
            row(
                text(each.kind),
                text(f"{each.month:%m.%Y}"),
                f"<c><v>{each.amount:f}</v></c>",
                text(each.status),
                f'<c s="1"><v>{(each.day - EXCEL_EPOCH).days}</v></c>',
                text(each.details),
                text(""),
            )
            for each in transactions
        ),
        row(),
        row(),
        row(text(f"Wygenerowano: {generated_at:%d.%m.%Y, %H:%M:%S}")),
        row(),
        row(text(DISCLAIMER)),
    ]
    worksheet = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{MAIN}"><sheetData>'
        f"{''.join(rows)}</sheetData></worksheet>"
    )

    return _package(worksheet, created_at=generated_at)


def _package(worksheet: str, *, created_at: datetime.datetime) -> bytes:
    """The export's parts around its one worksheet: the package's content types and
    relationships, the workbook, the styles its date cells take (style 1, a date) and the
    document's properties."""
    relationships = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    office = "application/vnd.openxmlformats-officedocument"
    header = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    created = created_at.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    parts = {
        "[Content_Types].xml": (
            f'{header}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{office}.spreadsheetml.sheet.main+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{office}.spreadsheetml.worksheet+xml"/>'
            f'<Override PartName="/xl/styles.xml" ContentType="{office}.spreadsheetml.styles+xml"/>'
            '<Override PartName="/docProps/core.xml" '
            'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            f'<Override PartName="/docProps/app.xml" ContentType="{office}.extended-properties+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'{header}<Relationships xmlns="{package}">'
            f'<Relationship Id="rId1" Type="{relationships}/officeDocument" Target="xl/workbook.xml"/>'
            f'<Relationship Id="rId2" Type="{package}/metadata/core-properties" Target="docProps/core.xml"/>'
            f'<Relationship Id="rId3" Type="{relationships}/extended-properties" Target="docProps/app.xml"/>'
            "</Relationships>"
        ),
        "docProps/app.xml": (
            f'{header}<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
            "<Application>e-Urząd Skarbowy</Application></Properties>"
        ),
        "docProps/core.xml": (
            f"{header}<cp:coreProperties "
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created></cp:coreProperties>'
        ),
        "xl/workbook.xml": (
            f'{header}<workbook xmlns="{MAIN}" xmlns:r="{relationships}">'
            '<sheets><sheet name="Transakcje" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'{header}<Relationships xmlns="{package}">'
            f'<Relationship Id="rId1" Type="{relationships}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{relationships}/styles" Target="styles.xml"/>'
            "</Relationships>"
        ),
        "xl/styles.xml": (
            f'{header}<styleSheet xmlns="{MAIN}">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
            "</styleSheet>"
        ),
        "xl/worksheets/sheet1.xml": worksheet,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zipped:
        for part, content in parts.items():
            zipped.writestr(part, content)

    return buffer.getvalue()
