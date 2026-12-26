"""The JPK_V7M as the form takes it (wad/jpk_v7m.py): the months of the three sample files in
wad/tests/documents, which validate against the published schema, rendered from the records they
describe, and what the samples do not show."""

from __future__ import annotations

import datetime
import pathlib

import pytest
from lxml import etree

from wad import jpk_v7m, vat
from wad.calendar_utils import POLAND_TZ
from wad.countries import COUNTRY_NAMES
from wad.models import Invoice, Purchase
from wad.schema import SchemaValidationError
from wad.tests.factories import store_correction
from wad.tests.test_vat import AMERICAN, DECEMBER, NOVEMBER, VatTestCase

SAMPLES = pathlib.Path(__file__).parent / "documents"

PRODUCED_AT = datetime.datetime(2026, 12, 10, 12, tzinfo=POLAND_TZ)

# The sides of the records, whose rows have no order of their own.
ROWS = {f"{{{jpk_v7m.NAMESPACE}}}{name}" for name in ("SprzedazWiersz", "ZakupWiersz")}
POSITIONS = {f"{{{jpk_v7m.NAMESPACE}}}{name}" for name in ("LpSprzedazy", "LpZakupu")}
REASON = f"{{{jpk_v7m.NAMESPACE}}}P_ORDZU"


def content(xml: bytes) -> tuple[list[object], list[object]]:
    """Everything a file states: its elements in order, and its rows, sorted and without their
    positions. Without the reason for a correction, which is optional and is not given here."""
    elements: list[object] = []
    rows: list[object] = []

    def collect(parent: etree._Element) -> None:
        for element in parent.iterchildren(etree.Element):
            if element.tag in ROWS:
                rows.append([stated(each) for each in element if each.tag not in POSITIONS])
            elif element.tag != REASON:
                elements.append(stated(element))
                collect(element)

    collect(etree.fromstring(xml))

    return elements, sorted(rows, key=str)


def stated(element: etree._Element) -> tuple[str, str, dict[str, str]]:
    return str(element.tag), (element.text or "").strip(), dict(element.attrib)


class SampleTests(VatTestCase):
    """November 2026 as its sample has it, its correction, and an empty December."""

    def setUp(self) -> None:
        super().setUp()

        self._seller(
            nip="1234563218",
            first_name="Jan",
            last_name="Przykładowy",
            date_of_birth=datetime.date(1980, 1, 1),
            kod_urzedu="1438",
            email="jan.przykladowy@example.com",
        )

    def _november(self) -> Purchase:
        """The sample's two sales and two purchases. Returns the Irish one."""
        issued_on = datetime.date(2026, NOVEMBER, 30)
        self._sale(
            ("US", "123456789"),
            "20000.00",
            name="Example Software Inc.",
            number="FV/2026/11/01",
            issue_date=issued_on,
            state=Invoice.State.ACCEPTED,
            ksef_number="1234563218-20261130-010080DD2B5E-26",
        )
        self._sale(
            ("DE", "123456789"),
            "30000.00",
            name="Beispiel GmbH",
            contract={"end_date": datetime.date(2026, NOVEMBER, 28)},
            number="FV/2026/11/02",
            issue_date=issued_on,
            state=Invoice.State.ACCEPTED,
            ksef_number="1234563218-20261130-020080EE3C6F-4B",
        )
        self._purchase(
            "500.00",
            supplier_name="Example Tools LLC",
            supplier_country="US",
            supplier_vat_number="",
            invoice_number="INV-55821",
            invoice_date=datetime.date(2026, NOVEMBER, 15),
            service_end=datetime.date(2026, NOVEMBER, 15),
            deduct=False,
        )

        return self._purchase(
            "1000.00",
            invoice_number="IE-INV-2026-118833",
            invoice_date=datetime.date(2026, NOVEMBER, 1),
            received_on=datetime.date(2026, NOVEMBER, 2),
            paid_on=datetime.date(2026, DECEMBER, 1),
        )

    def _assert_renders(self, sample: str, number: int, produced_at: datetime.datetime, purpose: str) -> None:
        """The month's file is the sample, but for its comments, the order of its rows and the
        correction's reason."""
        expected = (SAMPLES / sample).read_bytes()
        xml = jpk_v7m.render(self.seller, self._month(number), produced_at=produced_at, purpose=purpose)

        jpk_v7m.validate(expected)
        jpk_v7m.validate(xml)
        assert content(xml) == content(expected)

    def test_a_month(self) -> None:
        self._november()

        self._assert_renders(
            "jpk-v7m-sample.xml",
            NOVEMBER,
            datetime.datetime(2026, 12, 10, 9, 30, tzinfo=POLAND_TZ),
            jpk_v7m.Purpose.FIRST,
        )

    def test_its_correction(self) -> None:
        """The Irish invoice comes to 1200.00 rather than 1000.00."""
        irish = self._november()
        self._filed()
        Purchase.objects.filter(pk=irish.pk).update(amount_pln="1200.00")

        self._assert_renders(
            "jpk-v7m-correction-sample.xml",
            NOVEMBER,
            datetime.datetime(2026, 12, 14, 16, 5, tzinfo=POLAND_TZ),
            jpk_v7m.Purpose.CORRECTION,
        )

        correction = self._produced()

        assert jpk_v7m.purpose_of(bytes(correction.xml)) == jpk_v7m.Purpose.CORRECTION
        assert content(bytes(correction.xml))[1] == content((SAMPLES / "jpk-v7m-correction-sample.xml").read_bytes())[1]

    def test_a_zero_month(self) -> None:
        self._november()
        self._filed()

        self._assert_renders(
            "jpk-v7m-zero-sample.xml",
            DECEMBER,
            datetime.datetime(2027, 1, 12, 9, 30, tzinfo=POLAND_TZ),
            jpk_v7m.Purpose.FIRST,
        )


class RenderTests(VatTestCase):
    def _row(self, month: vat.Month) -> dict[str, str]:
        """The month's one sale as its row states it."""
        xml = jpk_v7m.render(self.seller, month, produced_at=PRODUCED_AT)
        jpk_v7m.validate(xml)
        (row,) = etree.fromstring(xml).iter(f"{{{jpk_v7m.NAMESPACE}}}SprzedazWiersz")

        return {etree.QName(each).localname: each.text or "" for each in row}

    def test_an_invoice_outside_ksef_is_marked_so(self) -> None:
        self._sale(AMERICAN, "100.00")

        row = self._row(self._month())

        assert row["BFK"] == "1"
        assert not {"NrKSeF", "GTU_12", "DataSprzedazy"} & row.keys()

    def test_a_consulting_contracts_invoice_carries_gtu_12(self) -> None:
        self._sale(AMERICAN, "100.00", contract={"gtu_12": True})

        assert self._row(self._month())["GTU_12"] == "1"

    def test_an_invoice_to_a_related_party_is_marked_tp(self) -> None:
        self._sale(AMERICAN, "100.00", contract={"gtu_12": True, "related_party": True})

        row = self._row(self._month())

        assert (row["GTU_12"], row["TP"]) == ("1", "1")

    def test_a_correction_in_its_own_month_states_the_day_the_service_was_done(self) -> None:
        """One dated by its issue, and one that corrects it later."""
        invoice = self._sale(AMERICAN, "100.00")
        ended = invoice.period_end.isoformat()
        event, mistake = Invoice.CorrectionCause.LATER_EVENT, Invoice.CorrectionCause.MISTAKE
        first = store_correction(invoice, "-10.00", cause=event, issued_on=datetime.date(2026, DECEMBER, 5))

        assert self._row(self._month(DECEMBER))["DataSprzedazy"] == ended

        Invoice.objects.filter(pk=first.pk).update(revenue_pln=0)
        store_correction(first, "-5.00", cause=mistake, issued_on=datetime.date(2026, DECEMBER, 8))

        assert self._row(self._month(DECEMBER))["DataSprzedazy"] == ended

    def test_the_form_takes_every_country_a_supplier_can_be_in(self) -> None:
        """Greece as EL, and each with the number its kind has. Not Poland, whose suppliers charge the VAT."""
        abroad = {*COUNTRY_NAMES} - {"PL"}
        for code in abroad:
            self._purchase("1.00", supplier_country=code, supplier_vat_number="123")

        month = self._month()
        xml = jpk_v7m.render(self.seller, month, produced_at=PRODUCED_AT)

        jpk_v7m.validate(xml)
        assert {row.country for row in month.sales_rows} == abroad - {"GR"} | {"EL"}

    def test_a_purchase_from_poland(self) -> None:
        """Its KSeF number, or the mark of an invoice issued outside KSeF, and the VAT deducted for fixed
        assets and the rest added up."""
        ksef_number = "5261040828-20261130-010080DD2B5E-26"
        self._polish_purchase("2000.00", invoice_number="A-1", fixed_asset=True, ksef_number=ksef_number)
        self._polish_purchase("100.00", invoice_number="B-2")

        xml = jpk_v7m.render(self.seller, self._month(), produced_at=PRODUCED_AT)
        jpk_v7m.validate(xml)
        document = etree.fromstring(xml)
        rows = [
            {etree.QName(each).localname: each.text for each in row}
            for row in document.iterfind(f".//{{{jpk_v7m.NAMESPACE}}}ZakupWiersz")
        ]
        stated_of_both = {
            "KodKrajuNadaniaTIN": "PL",
            "NrDostawcy": "5261040828",
            "NazwaDostawcy": "Biuro Lipowa sp. z o.o.",
            "DataZakupu": "2026-11-30",
        }

        assert rows == [
            {
                "LpZakupu": "1",
                **stated_of_both,
                "DowodZakupu": "A-1",
                "NrKSeF": ksef_number,
                "K_40": "2000.00",
                "K_41": "460.00",
            },
            {
                "LpZakupu": "2",
                **stated_of_both,
                "DowodZakupu": "B-2",
                "BFK": "1",
                "K_42": "100.00",
                "K_43": "23.00",
            },
        ]
        assert document.findtext(f".//{{{jpk_v7m.NAMESPACE}}}PodatekNaliczony") == "483.00"

    def _parties(self, document: etree._Element, side: str, number: str) -> set[tuple[str | None, str | None]]:
        """The country and the tax number of each row of a side, the number in the field `number`."""
        name = f"{{{jpk_v7m.NAMESPACE}}}"
        rows = document.iter(f"{name}{side}")

        return {(row.findtext(f"{name}KodKrajuNadaniaTIN"), row.findtext(f"{name}{number}")) for row in rows}

    def test_a_number_is_written_without_its_country_and_none_without_one(self) -> None:
        """A British one without its prefix, Northern Ireland's among them, whose own code is for
        goods. The rows keep what was typed, so a month filed with it asks for no correction."""
        for country, number in (
            AMERICAN,
            ("CH", "CHE-123.456.789"),
            ("US", ""),
            ("GB", "GB 123 4567 89"),
            ("GB", "987654321"),
            ("GB", "GB"),
            ("XI", "XI111222333"),
        ):
            self._purchase("1.00", supplier_country=country, supplier_vat_number=number)
        self._sale(("GB", "GB 555 6667 77"), "100.00")
        month = self._month()

        xml = jpk_v7m.render(self.seller, month, produced_at=PRODUCED_AT)

        jpk_v7m.validate(xml)
        document = etree.fromstring(xml)
        suppliers = {
            ("US", "123456789"),
            ("CH", "CHE123456789"),
            (None, "BRAK"),
            ("GB", "123456789"),
            ("GB", "987654321"),
            ("GB", "111222333"),
        }
        assert self._parties(document, "ZakupWiersz", "NrDostawcy") == suppliers
        assert self._parties(document, "SprzedazWiersz", "NrKontrahenta") == suppliers | {("GB", "555666777")}
        assert ("GB", "GB123456789") in {(row.country, row.number) for row in month.sales_rows}
        assert ("US", "BRAK") in {(row.country, row.number) for row in month.sales_rows}

    def test_a_hidden_character_holds_up_no_file(self) -> None:
        """XML has no form for one. A supplier's name can have been saved with it, and so can a buyer's."""
        self._purchase("1.00", supplier_name="Cloud\x02 Inc.", invoice_number="INV\x0b-1")
        self._sale(AMERICAN, "100.00", name="Example\x02 Inc.")

        xml = jpk_v7m.render(self.seller, self._month(), produced_at=PRODUCED_AT)

        jpk_v7m.validate(xml)
        document = etree.fromstring(xml)
        name = f"{{{jpk_v7m.NAMESPACE}}}"
        assert {each.text for each in document.iter(f"{name}NazwaDostawcy")} == {"Cloud Inc."}
        assert document.findtext(f".//{name}DowodZakupu") == "INV-1"
        assert "Example Inc." in {each.text for each in document.iter(f"{name}NazwaKontrahenta")}

    def test_a_month_before_the_form_is_refused(self) -> None:
        self._seller(vat_registered_from=datetime.date(2025, 1, 1))

        with pytest.raises(jpk_v7m.UnfilableError, match="JPK_V7M for January 2026"):
            jpk_v7m.render(
                self.seller, vat.Month(2026, 1), produced_at=datetime.datetime(2026, 2, 10, tzinfo=POLAND_TZ)
            )

    def test_a_file_that_breaks_the_schema_is_refused(self) -> None:
        self._seller(kod_urzedu="9999")
        xml = jpk_v7m.render(self.seller, vat.Month(2026, NOVEMBER), produced_at=PRODUCED_AT)

        with pytest.raises(SchemaValidationError) as refused:
            jpk_v7m.validate(xml)

        assert refused.value.elements == ("KodUrzedu",)
