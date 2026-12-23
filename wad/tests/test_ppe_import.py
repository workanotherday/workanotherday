"""Reading the XLSX file of "Szczegóły transakcji PPE" that e-Urząd Skarbowy exports, for the
joining mid-year wizard's Check e-Urząd Skarbowy.

The files are made up in memory (wad/fakes/ppe.py), in the layout e-Urząd Skarbowy exports.
"""

from __future__ import annotations

import datetime
import decimal
import functools
import io
import zipfile

from django.test import SimpleTestCase

from wad import ppe_import
from wad.fakes import ppe
from wad.fakes.ppe import HEADINGS, MAIN, Row, archive, payment, ryczalt

D = decimal.Decimal

PAYMENT = ppe_import.Kind.PAYMENT
RYCZALT = ppe_import.Kind.RYCZALT

NIP = "5206611611"

# The taxpayer's exports.
xlsx = functools.partial(ppe.xlsx, name="Jan Kowalski", pesel="80010112345", nip=NIP)


def sheet(*rows: str) -> str:
    """A worksheet of these rows' XML, cells written out in full."""
    return f'<worksheet xmlns="{MAIN}"><sheetData>{"".join(rows)}</sheetData></worksheet>'


def inline(reference: str, text: str) -> str:
    """A cell holding its text itself, at `reference`."""
    return f'<c r="{reference}" t="inlineStr"><is><t>{text}</t></is></c>'


class ReadTests(SimpleTestCase):
    def test_a_made_up_export_is_read(self) -> None:
        """The NIP from the header rows, and each Wpłata and Ryczałt row's month, amount, status and
        row in the sheet, in the file's order."""
        statement = ppe_import.read(
            xlsx(ryczalt(9, 2026, "1200"), payment(9, 2026, "1200"), payment(10, 2026, "1350.5"))
        )

        assert statement.nip == NIP
        assert statement.transactions == (
            ppe_import.Transaction(RYCZALT, datetime.date(2026, 9, 1), D("1200.00"), "Zaksięgowana", 6),
            ppe_import.Transaction(PAYMENT, datetime.date(2026, 9, 1), D("1200.00"), "Zaksięgowana", 7),
            ppe_import.Transaction(PAYMENT, datetime.date(2026, 10, 1), D("1350.50"), "Zaksięgowana", 8),
        )

    def test_the_type_column_is_found_by_either_spelling(self) -> None:
        """The export misspells it "Typ transkacji"; the correct spelling is read too, as is an
        amount heading naming its currency."""
        for headings in (HEADINGS, ("Typ transakcji", "Okres", "Kwota (PLN)", "Status")):
            with self.subTest(headings=headings):
                statement = ppe_import.read(xlsx(payment(9, 2026, "1200"), headings=headings))

                assert [each.amount for each in statement.transactions] == [D("1200.00")]

    def test_the_table_is_found_by_its_headings_wherever_it_starts(self) -> None:
        """Under more header rows than the export has, its columns in another order and away from
        the first column."""
        found = sheet(
            '<row r="1">' + inline("A1", "NIP") + inline("B1", NIP) + "</row>",
            '<row r="4">'
            + inline("C4", "Kwota")
            + inline("D4", "Status")
            + inline("E4", "Okres")
            + inline("F4", "Typ transkacji")
            + "</row>",
            '<row r="5">'
            '<c r="C5"><v>-310.4</v></c>'
            + inline("D5", "Rozliczona")
            + inline("E5", "03.2026")
            + inline("F5", "Wpłata")
            + "</row>",
        )

        statement = ppe_import.read(xlsx(sheet=found))

        assert statement.transactions == (
            ppe_import.Transaction(PAYMENT, datetime.date(2026, 3, 1), D("310.40"), "Rozliczona", 5),
        )

    def test_other_rows_are_passed_over(self) -> None:
        """Other types of transaction, and rows with no type, such as a blank row or a footer."""
        statement = ppe_import.read(
            xlsx(
                payment(9, 2026, "1200"),
                Row("Odsetki", "09.2026", "12"),
                Row("", "", ""),
                ryczalt(9, 2026, "1200"),
            )
        )

        assert [each.kind for each in statement.transactions] == [PAYMENT, RYCZALT]

    def test_a_shared_string_the_file_does_not_hold_reads_as_empty(self) -> None:
        """An index past the shared strings, or too long to be one, makes a row of no type."""
        for index in ("999", "9" * 5000):
            with self.subTest(index=index[:10]):
                found = sheet(
                    '<row r="1">' + inline("A1", "NIP") + inline("B1", NIP) + "</row>",
                    '<row r="2">'
                    + inline("A2", "Typ transkacji")
                    + inline("B2", "Okres")
                    + inline("C2", "Kwota")
                    + inline("D2", "Status")
                    + "</row>",
                    f'<row r="{index}"><c r="A3" t="s"><v>{index}</v></c>' + inline("B3", "03.2026") + "</row>",
                )

                assert ppe_import.read(xlsx(sheet=found)).transactions == ()

    def test_an_amount_written_as_text_is_read(self) -> None:
        """With a space between the thousands, a non-breaking one as Excel writes, and a decimal
        comma; read without its sign. The NIP is read after its label in the same cell."""
        found = sheet(
            '<row r="1">' + inline("A1", "NIP: 520-661-16-11") + "</row>",
            '<row r="2">'
            + inline("A2", "Typ transkacji")
            + inline("B2", "Okres")
            + inline("C2", "Kwota")
            + inline("D2", "Status")
            + "</row>",
            '<row r="3">'
            + inline("A3", "Ryczałt")
            + inline("B3", "3.2026")
            + inline("C3", "-1\u00a0234,5")
            + inline("D3", "zaksięgowany")
            + "</row>",
        )

        statement = ppe_import.read(xlsx(sheet=found))

        assert statement.nip == NIP
        assert statement.transactions == (
            ppe_import.Transaction(RYCZALT, datetime.date(2026, 3, 1), D("1234.50"), "zaksięgowany", 3),
        )


class RefusalTests(SimpleTestCase):
    def _refused(self, content: bytes, message: str) -> None:
        with self.assertRaisesMessage(ppe_import.ImportRefusedError, message):
            ppe_import.read(content)

    def test_a_file_that_is_not_a_zip_is_refused(self) -> None:
        self._refused(b"<KEDU/>", ppe_import.CHOOSE)

    def test_a_zip_without_the_table_is_refused(self) -> None:
        """A zip with no worksheet, and a workbook whose worksheet has no such table."""
        self._refused(archive({}), ppe_import.NO_TABLE)
        self._refused(xlsx(payment(9, 2026, "1200"), headings=("Typ", "Okres", "Kwota", "Status")), ppe_import.NO_TABLE)
        self._refused(xlsx(payment(9, 2026, "1200"), headings=HEADINGS[:3]), ppe_import.NO_TABLE)

    def test_a_file_naming_no_nip_is_refused(self) -> None:
        self._refused(xlsx(payment(9, 2026, "1200"), above=[["PESEL", "80010112345"]]), ppe_import.NO_NIP)

    def test_a_row_whose_month_or_amount_cannot_be_read_is_refused(self) -> None:
        """Named by its row in the sheet: the header rows, a blank row and the headings come first."""
        for row in (payment(13, 2026, "1200"), payment(9, 2026, "abc"), Row("Wpłata", "2026-09", "1")):
            with self.subTest(row=row):
                self._refused(xlsx(payment(9, 2026, "1200"), row), "Can't read row 7 of the file.")

    def test_another_nip_is_refused(self) -> None:
        statement = ppe_import.read(xlsx(payment(9, 2026, "1200"), nip="1234563218"))

        with self.assertRaisesMessage(
            ppe_import.ImportRefusedError, f"The file is for NIP 1234563218, not yours ({NIP})."
        ):
            ppe_import.check_payer(statement, NIP)

        ppe_import.check_payer(statement, "1234563218")

    def test_a_part_declaring_entities_is_refused(self) -> None:
        """Entities are never expanded: a part with a document type is refused before it is read."""
        declaring = '<?xml version="1.0"?><!DOCTYPE worksheet [<!ENTITY nip "5206611611">]>' + sheet(
            '<row r="1">' + inline("A1", "NIP") + inline("B1", "&nip;") + "</row>"
        )

        self._refused(xlsx(sheet=declaring), ppe_import.CHOOSE)

    def test_a_part_that_is_not_xml_is_refused(self) -> None:
        self._refused(xlsx(sheet="not xml"), ppe_import.CHOOSE)

    def test_a_zip_bomb_is_refused(self) -> None:
        """A part packed far smaller than it unpacks to is refused before it is unpacked."""
        padding = " " * (ppe_import.MAX_PART // 2)

        self._refused(xlsx(sheet=sheet(padding)), ppe_import.CHOOSE)

    def test_a_part_too_large_unpacked_is_refused(self) -> None:
        """Stored unpacked, so its ratio passes, but more than a part may hold."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zipped:
            zipped.writestr("xl/worksheets/sheet1.xml", sheet(" " * (ppe_import.MAX_PART + 1)))

        self._refused(buffer.getvalue(), ppe_import.CHOOSE)

    def test_parts_too_large_together_are_refused(self) -> None:
        """Worksheets without the table, each no more than a part may hold, opened one after another."""
        spaces = " " * (ppe_import.MAX_PART - len(sheet()))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zipped:
            for number in range(1, 4):
                zipped.writestr(f"xl/worksheets/sheet{number}.xml", sheet(spaces))

        self._refused(buffer.getvalue(), ppe_import.CHOOSE)

    def test_a_long_string_many_cells_name_is_refused(self) -> None:
        """Though the parts are small enough: each cell's text is read in full."""
        strings = f'<sst xmlns="{MAIN}"><si><t>{" x" * (ppe_import.MAX_PART // 2 - 100)}</t></si></sst>'
        rows = sheet("<row>" + '<c t="s"><v>0</v></c>' * 3 + "</row>")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zipped:
            zipped.writestr("xl/sharedStrings.xml", strings)
            zipped.writestr("xl/worksheets/sheet1.xml", rows)

        self._refused(buffer.getvalue(), ppe_import.CHOOSE)

    def test_a_long_string_many_worksheets_name_is_refused(self) -> None:
        """Though no one worksheet's cells come to too much."""
        strings = f'<sst xmlns="{MAIN}"><si><t>{" x" * (ppe_import.MAX_PART // 2 - 100)}</t></si></sst>'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zipped:
            zipped.writestr("xl/sharedStrings.xml", strings)
            for number in range(1, 4):
                zipped.writestr(f"xl/worksheets/sheet{number}.xml", sheet('<row><c t="s"><v>0</v></c></row>'))

        self._refused(buffer.getvalue(), ppe_import.CHOOSE)

    def test_a_column_no_worksheet_has_is_read_no_further(self) -> None:
        """Worked out in full, the column of half a million letters would take minutes."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zipped:
            zipped.writestr("xl/worksheets/sheet1.xml", sheet("<row>" + inline("A" * 500_000, "x") + "</row>"))

        self._refused(buffer.getvalue(), ppe_import.NO_TABLE)

    def test_a_part_neither_stored_nor_deflated_is_refused(self) -> None:
        """An export stored or deflated is read, and the same export packed any other way is not."""
        with zipfile.ZipFile(io.BytesIO(xlsx(payment(9, 2026, "1200")))) as exported:
            parts = {name: exported.read(name) for name in exported.namelist()}

        def packed(method: int) -> bytes:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", method) as zipped:
                for name, content in parts.items():
                    zipped.writestr(name, content)

            return buffer.getvalue()

        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(method=method):
                assert ppe_import.read(packed(method)).nip == NIP

        for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD):
            with self.subTest(method=method):
                self._refused(packed(method), ppe_import.CHOOSE)

    def test_a_zip_of_too_many_members_is_refused(self) -> None:
        many = {f"xl/media/image{index}.xml": "<x/>" for index in range(ppe_import.MAX_MEMBERS)}

        self._refused(archive(many), ppe_import.CHOOSE)


class BookedTests(SimpleTestCase):
    """A row's Status, read as it is written and judged only where its caller counts the row:
    one neither Zaksięgowana nor Rozliczona may be a payment the tax office hasn't credited."""

    def test_a_row_of_any_status_is_read(self) -> None:
        statement = ppe_import.read(xlsx(Row("Wpłata", "09.2026", "1200", status="Nierozliczona")))

        assert [(each.status, each.booked) for each in statement.transactions] == [("Nierozliczona", False)]

    def test_a_booked_or_settled_row_passes(self) -> None:
        for status in ("Zaksięgowana", "ROZLICZONA", "zaksięgowany"):
            with self.subTest(status=status):
                ppe_import.check_booked(
                    ppe_import.read(xlsx(Row("Wpłata", "09.2026", "1", status=status))).transactions[0]
                )

    def test_any_other_status_is_refused_by_name(self) -> None:
        for status, said in (
            ("Nierozliczona", "Row 6's status is Nierozliczona."),
            ("", "Row 6 has no status."),
        ):
            with self.subTest(status=status):
                transaction = ppe_import.read(xlsx(Row("Wpłata", "09.2026", "1", status=status))).transactions[0]

                with self.assertRaisesMessage(
                    ppe_import.ImportRefusedError, f"{said} Import again once the tax office has booked it."
                ):
                    ppe_import.check_booked(transaction)
