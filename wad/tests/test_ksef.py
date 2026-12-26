import dataclasses
import datetime
import decimal
import pathlib
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import pytest
from lxml import etree

from wad import schema
from wad.ksef import fa3
from wad.ksef.invoice import (
    Buyer,
    Correction,
    Invoice,
    InvoiceLine,
    Payment,
    Seller,
    UnsupportedSaleError,
    VatTreatment,
    tax_treatment,
)
from wad.ksef.validation import validate
from wad.schema import SchemaValidationError
from wad.tests.http import Publisher, no_network

NS = {"fa": fa3.NAMESPACE}
CREATED_AT = datetime.datetime(2026, 8, 12, 9, 30, tzinfo=datetime.UTC)

SELLER = Seller(nip="5206611611", name="Sarniecki Software", address="ul. Przykladowa 1, 00-001 Warszawa")
SWISS_BUYER = Buyer(name="Example AG", country="CH", address="Bahnhofstrasse 1, 8001 Zurich", tax_id="CHE-123.456.789")
POLISH_BUYER = Buyer(
    name="Przyklad sp. z o.o.", country="PL", address="ul. Dluga 5, 00-238 Warszawa", tax_id="5261040828"
)
GERMAN_BUYER = Buyer(name="Beispiel GmbH", country="DE", address="Hauptstrasse 1, 10115 Berlin", tax_id="123456789")


DEFAULT_LINES = (
    InvoiceLine(
        description="Software development services",
        quantity=decimal.Decimal(18),
        unit="day",
        unit_net_price=decimal.Decimal("800.00"),
    ),
)


PAYMENT = Payment(
    due_date=datetime.date(2026, 9, 16),
    account_number="PL61109010140000071219812874",
    bic="BREXPLPW",
)
EXEMPTION = "art. 113 ust. 1 ustawy o VAT"
NOTE = "Reverse charge under art. 28b of the Polish VAT Act."


def _invoice(
    buyer: Buyer = SWISS_BUYER,
    lines: tuple[InvoiceLine, ...] = DEFAULT_LINES,
    payment: Payment | None = PAYMENT,
    note: str = NOTE,
) -> Invoice:
    """An invoice as the application draws one up, terms and all.

    The terms are here rather than in the tests that check them, so every render in this
    module carries them, the schema checks included.
    """
    return Invoice(
        number="2026-08-001",
        issue_date=datetime.date(2026, 8, 12),
        seller=SELLER,
        buyer=buyer,
        lines=lines,
        currency="CHF",
        vat_treatment=tax_treatment(buyer.country) if buyer.country != "PL" else VatTreatment.EXEMPT,
        exemption_basis=EXEMPTION if buyer.country == "PL" else "",
        service_period=(datetime.date(2026, 7, 1), datetime.date(2026, 7, 31)),
        payment=payment,
        note=note,
    )


# A KSeF number of the shape TNumerKSeF demands. A shorter placeholder validates nowhere.
KSEF_NUMBER = "5206611611-20260812-0100AA-BBCCDD-EF"
REASON = "Day count corrected to the days worked"

CORRECTION = Correction(
    reason=REASON,
    number="2026-08-001",
    issue_date=datetime.date(2026, 8, 12),
    ksef_number=KSEF_NUMBER,
    before=DEFAULT_LINES,
)


def _days(quantity: int) -> tuple[InvoiceLine, ...]:
    """The invoice's own line, billed for a different number of days."""
    return (dataclasses.replace(DEFAULT_LINES[0], quantity=decimal.Decimal(quantity)),)


def _correction(
    correction: Correction = CORRECTION,
    lines: tuple[InvoiceLine, ...] = _days(16),
) -> Invoice:
    """A correction of the invoice above, as the application draws one up.

    Its lines are the state after the correction. What it corrects comes along as the state
    before, so the difference is in the document rather than being a figure somebody entered.
    """
    return dataclasses.replace(_invoice(), number="2026-08-002", lines=lines, correction=correction)


def _find(xml: bytes, path: str) -> etree._Element | None:
    return etree.fromstring(xml).find(path, NS)


def _text(xml: bytes, path: str) -> str | None:
    found = _find(xml, path)
    return None if found is None else found.text


class TaxTreatmentTests(TestCase):
    def test_non_eu_buyer_is_designated_np_i(self) -> None:
        """A sale outside the EU is not reported in the VAT-UE summary, so it takes np I."""
        assert tax_treatment("CH") is VatTreatment.OUTSIDE_EU
        assert VatTreatment.OUTSIDE_EU.value == "np I"

    def test_eu_buyer_is_designated_np_ii(self) -> None:
        """A sale to another member state feeds the VAT-UE summary, so it takes np II."""
        assert tax_treatment("DE") is VatTreatment.EU_SERVICES
        assert VatTreatment.EU_SERVICES.value == "np II"

    def test_polish_buyer_is_rejected(self) -> None:
        """A sale in Poland is taxed there, as its seller's VAT registration decides."""
        with pytest.raises(UnsupportedSaleError, match="not taxed abroad"):
            tax_treatment("PL")


class InvoiceTests(TestCase):
    def test_line_net_value_is_rounded_to_the_currency(self) -> None:
        line = InvoiceLine(
            description="Consulting",
            quantity=decimal.Decimal(3),
            unit="hour",
            unit_net_price=decimal.Decimal("33.335"),
        )
        assert line.net_value == decimal.Decimal("100.01")

    def test_net_total_sums_the_lines(self) -> None:
        invoice = _invoice(
            lines=(
                InvoiceLine(
                    description="Development",
                    quantity=decimal.Decimal(10),
                    unit="day",
                    unit_net_price=decimal.Decimal("800.00"),
                ),
                InvoiceLine(
                    description="Review",
                    quantity=decimal.Decimal("2.5"),
                    unit="day",
                    unit_net_price=decimal.Decimal("640.00"),
                ),
            )
        )
        assert invoice.net_total == decimal.Decimal("9600.00")

    def test_invoice_without_lines_is_rejected(self) -> None:
        with pytest.raises(UnsupportedSaleError, match="at least one line"):
            _invoice(lines=())

    def test_a_correction_may_leave_nothing_billed(self) -> None:
        """Unwinding an invoice in full is a correction whose state after it is empty."""
        assert _correction(lines=()).net_total == decimal.Decimal(0)


class RenderSwissInvoiceTests(TestCase):
    """A Polish sole trader billing a Swiss business."""

    def setUp(self) -> None:
        super().setUp()

        self.xml = fa3.render(_invoice(), CREATED_AT)

    def test_conforms_to_the_official_schema(self) -> None:
        validate(self.xml)

    def test_each_refused_element_keeps_the_parts_it_sits_in(self) -> None:
        """A line and a date outside the lines refused together are told apart, so the refusal
        can point at the lines and at the rest of the invoice."""
        document = etree.fromstring(self.xml)
        description = document.find("fa:Fa/fa:FaWiersz/fa:P_7", NS)
        issued = document.find("fa:Fa/fa:P_1", NS)
        assert description is not None
        assert issued is not None
        description.text = "D" * 600
        issued.text = "not a date"

        with pytest.raises(SchemaValidationError) as refusal:
            validate(etree.tostring(document))

        assert ("P_7", "FaWiersz", "Fa", "Faktura") in refusal.value.within
        assert ("P_1", "Fa", "Faktura") in refusal.value.within

    def test_an_error_whose_element_cannot_be_found_is_kept_unplaced(self) -> None:
        document = etree.fromstring(self.xml)

        assert schema._refused(document, [mock.Mock(path="")]) == [None]

    def test_line_carries_the_np_i_designation(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:FaWiersz/fa:P_12") == "np I"

    def test_each_line_is_sent_in_its_own_unit(self) -> None:
        """A month of a contract billed by the hour goes as hours, one billed by the day as days, and
        an expense beside them as an item."""
        hours = InvoiceLine(
            description="Consulting",
            quantity=decimal.Decimal("37.5"),
            unit="hour",
            unit_net_price=decimal.Decimal("95.00"),
        )
        travel = InvoiceLine(
            description="Travel",
            quantity=decimal.Decimal(1),
            unit="item",
            unit_net_price=decimal.Decimal("320.00"),
        )
        xml = fa3.render(_invoice(lines=(*_days(18), hours, travel)), CREATED_AT)

        validate(xml)
        units = [row.text for row in etree.fromstring(xml).findall("fa:Fa/fa:FaWiersz/fa:P_8A", NS)]
        assert units == ["day", "hour", "item"]

    def test_net_total_goes_to_the_non_eu_summary_field(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:P_13_8") == "14400.00"
        assert _find(self.xml, "fa:Fa/fa:P_13_9") is None

    def test_amount_due_equals_the_net_total(self) -> None:
        """No Polish VAT arises, so nothing is added on top of the net total."""
        assert _text(self.xml, "fa:Fa/fa:P_15") == "14400.00"

    def test_declares_reverse_charge(self) -> None:
        """The buyer settles the tax, which art. 106e ust. 1 pkt 18 requires stating."""
        assert _text(self.xml, "fa:Fa/fa:Adnotacje/fa:P_18") == "1"

    def test_buyer_is_identified_by_local_tax_number(self) -> None:
        """The EU VAT block is reserved for EU buyers and must stay empty for a Swiss one."""
        assert _text(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:KodKraju") == "CH"
        assert _text(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrID") == "CHE-123.456.789"
        assert _find(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:KodUE") is None
        assert _find(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrVatUE") is None

    def test_the_seller_s_nip_carries_no_prefix(self) -> None:
        """Only an invoice to a business in another member state states PL before it."""
        assert _text(self.xml, "fa:Podmiot1/fa:DaneIdentyfikacyjne/fa:NIP") == SELLER.nip
        assert not fa3.states_seller_prefix(self.xml)

    def test_carries_invoice_number_dates_and_currency(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:P_2") == "2026-08-001"
        assert _text(self.xml, "fa:Fa/fa:P_1") == "2026-08-12"
        assert _text(self.xml, "fa:Fa/fa:KodWaluty") == "CHF"
        assert _text(self.xml, "fa:Fa/fa:OkresFa/fa:P_6_Od") == "2026-07-01"
        assert _text(self.xml, "fa:Fa/fa:OkresFa/fa:P_6_Do") == "2026-07-31"

    def test_declares_the_fa3_schema_version(self) -> None:
        header = _find(self.xml, "fa:Naglowek/fa:KodFormularza")
        assert header is not None
        assert header.get("kodSystemowy") == "FA (3)"
        assert header.get("wersjaSchemy") == "1-0E"


class RenderEuInvoiceTests(TestCase):
    def setUp(self) -> None:
        super().setUp()

        self.xml = fa3.render(_invoice(buyer=GERMAN_BUYER), CREATED_AT)

    def test_conforms_to_the_official_schema(self) -> None:
        validate(self.xml)

    def test_line_carries_the_np_ii_designation(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:FaWiersz/fa:P_12") == "np II"

    def test_net_total_goes_to_the_eu_summary_field(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:P_13_9") == "14400.00"
        assert _find(self.xml, "fa:Fa/fa:P_13_8") is None

    def test_the_seller_s_nip_is_preceded_by_pl(self) -> None:
        """Art. 106e ust. 1 pkt 24 lit. a, in the field FA(3) keeps the prefix in."""
        assert _text(self.xml, "fa:Podmiot1/fa:PrefiksPodatnika") == "PL"
        assert _text(self.xml, "fa:Podmiot1/fa:DaneIdentyfikacyjne/fa:NIP") == SELLER.nip
        assert fa3.states_seller_prefix(self.xml)

    def test_a_correction_states_the_prefix_too(self) -> None:
        xml = fa3.render(
            dataclasses.replace(_correction(), buyer=GERMAN_BUYER, vat_treatment=VatTreatment.EU_SERVICES), CREATED_AT
        )

        validate(xml)
        assert _text(xml, "fa:Podmiot1/fa:PrefiksPodatnika") == "PL"

    def test_a_correction_that_adds_the_prefix_states_the_seller_as_it_was(self) -> None:
        """The FA(3) handbook, 2.13.8: the seller in full as the corrected invoice stated it, where
        that changed even in part."""
        correction = dataclasses.replace(_correction(), buyer=GERMAN_BUYER, vat_treatment=VatTreatment.EU_SERVICES)
        xml = fa3.render(correction, CREATED_AT)

        validate(xml)
        before = "fa:Fa/fa:Podmiot1K"
        assert _text(xml, f"{before}/fa:DaneIdentyfikacyjne/fa:NIP") == SELLER.nip
        assert _text(xml, f"{before}/fa:DaneIdentyfikacyjne/fa:Nazwa") == SELLER.name
        assert _text(xml, f"{before}/fa:Adres/fa:KodKraju") == "PL"
        assert _text(xml, f"{before}/fa:Adres/fa:AdresL1") == SELLER.address
        assert _find(xml, f"{before}/fa:PrefiksPodatnika") is None

        prefixed = dataclasses.replace(CORRECTION, seller_prefixed=True)
        assert _find(fa3.render(dataclasses.replace(correction, correction=prefixed), CREATED_AT), before) is None
        assert _find(fa3.render(_correction(), CREATED_AT), before) is None

    def test_buyer_is_identified_by_eu_vat_number(self) -> None:
        assert _text(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:KodUE") == "DE"
        assert _text(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrVatUE") == "123456789"
        assert _find(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrID") is None

    def test_a_greek_buyer_is_identified_under_el(self) -> None:
        """Greece's VAT numbers carry EL, which is the code FA(3) lists it under; GR is refused."""
        buyer = dataclasses.replace(GERMAN_BUYER, country="GR", address="Ermou 1, 10563 Athina")

        xml = fa3.render(_invoice(buyer=buyer), CREATED_AT)

        validate(xml)
        assert _text(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:KodUE") == "EL"
        assert _text(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrVatUE") == "123456789"
        assert _text(xml, "fa:Podmiot2/fa:Adres/fa:KodKraju") == "GR"

    def test_a_vat_number_stored_with_its_prefix_is_sent_without_it(self) -> None:
        """The buyer's form takes one typed with the prefix, which FA(3) keeps in KodUE."""
        buyer = dataclasses.replace(GERMAN_BUYER, tax_id="DE123456789")

        xml = fa3.render(_invoice(buyer=buyer), CREATED_AT)

        assert _text(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:KodUE") == "DE"
        assert _text(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrVatUE") == "123456789"


class RenderBuyerWithoutANumberTests(TestCase):
    """A business outside the EU may have no tax number, and a correction restates a buyer in the EU
    invoiced without one: the invoice then says it carries none, and stays a sale to a business."""

    def test_it_is_stated_as_having_none(self) -> None:
        for buyer, designation in ((SWISS_BUYER, "np I"), (GERMAN_BUYER, "np II")):
            unnumbered = _invoice(buyer=dataclasses.replace(buyer, tax_id=""))
            correction = dataclasses.replace(unnumbered, lines=_days(16), correction=CORRECTION)
            for invoice in (unnumbered, correction):
                with self.subTest(buyer=buyer.country, correction=invoice.correction is not None):
                    xml = fa3.render(invoice, CREATED_AT)

                    validate(xml)
                    identity = _find(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne")
                    assert identity is not None
                    assert [etree.QName(child).localname for child in identity] == ["BrakID", "Nazwa"]
                    assert _text(xml, "fa:Podmiot2/fa:Adres/fa:KodKraju") == buyer.country
                    assert _text(xml, "fa:Fa/fa:FaWiersz/fa:P_12") == designation
                    assert _text(xml, "fa:Fa/fa:Adnotacje/fa:P_18") == "1"


def _taxed(*lines: tuple[str, str, str]) -> tuple[InvoiceLine, ...]:
    """Lines of so many days at a net price, each stating its VAT."""
    return tuple(
        InvoiceLine("Development", decimal.Decimal(days), "day", decimal.Decimal(price), decimal.Decimal(vat))
        for days, price, vat in lines
    )


class RenderPolishSaleTests(TestCase):
    """A sale to a business in Poland: exempt from VAT, or taxed at 23%."""

    # Net 20.20. 23% of each line is 2.323, rounded to 2.32, and of the whole 4.646, to 4.65.
    LINES = _taxed(("1", "10.10", "2.32"), ("1", "10.10", "2.32"))

    def _summary(self, xml: bytes) -> dict[str, str | None]:
        """The totals the file states, by field, with the VAT rate's own and the exempt one."""
        validate(xml)
        fields = ("P_13_1", "P_14_1", "P_14_1W", "P_13_7", "P_13_8", "P_13_9", "P_15")
        stated = {field: _text(xml, f"fa:Fa/fa:{field}") for field in fields}

        return {field: value for field, value in stated.items() if value is not None}

    def _rows(self, xml: bytes, field: str) -> list[str | None]:
        rows = etree.fromstring(xml).findall("fa:Fa/fa:FaWiersz", NS)

        return [row.findtext(f"fa:{field}", namespaces=NS) for row in rows]

    def _standard(self, currency: str = "PLN", **changes: object) -> Invoice:
        in_pln = (
            {}
            if currency == "PLN"
            else {"vat_pln": decimal.Decimal("19.71"), "exchange_rate": decimal.Decimal("4.2471")}
        )
        fields = {"vat_treatment": VatTreatment.STANDARD, "exemption_basis": "", "currency": currency, **in_pln}

        return dataclasses.replace(_invoice(buyer=POLISH_BUYER, lines=self.LINES), **{**fields, **changes})

    def test_the_buyer_is_identified_by_its_nip_and_the_seller_has_no_prefix(self) -> None:
        for invoice in (_invoice(buyer=POLISH_BUYER), self._standard()):
            with self.subTest(invoice.vat_treatment):
                xml = fa3.render(invoice, CREATED_AT)

                identity = _find(xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne")
                assert identity is not None
                assert [(etree.QName(child).localname, child.text) for child in identity] == [
                    ("NIP", POLISH_BUYER.tax_id),
                    ("Nazwa", POLISH_BUYER.name),
                ]
                assert not fa3.states_seller_prefix(xml)
                assert _text(xml, "fa:Fa/fa:Adnotacje/fa:P_18") == "2"

    def test_an_exempt_invoice_states_the_provision(self) -> None:
        xml = fa3.render(_invoice(buyer=POLISH_BUYER), CREATED_AT)

        assert self._summary(xml) == {"P_13_7": "14400.00", "P_15": "14400.00"}
        assert self._rows(xml, "P_12") == ["zw"]
        assert self._rows(xml, "P_11Vat") == [None]
        assert _text(xml, ".//fa:Zwolnienie/fa:P_19") == "1"
        assert _text(xml, ".//fa:Zwolnienie/fa:P_19A") == fa3.exemption_basis(xml) == EXEMPTION

    def test_a_correction_of_an_exempt_invoice_states_it_too(self) -> None:
        invoice = dataclasses.replace(_invoice(buyer=POLISH_BUYER, lines=_days(16)), correction=CORRECTION)
        xml = fa3.render(invoice, CREATED_AT)

        assert self._summary(xml) == {"P_13_7": "-1600.00", "P_15": "-1600.00"}
        assert fa3.exemption_basis(xml) == EXEMPTION
        assert _find(xml, "fa:Fa/fa:Podmiot1K") is None

    def test_a_taxed_invoice_states_the_vat_of_each_line_and_their_sum(self) -> None:
        xml = fa3.render(self._standard(), CREATED_AT)

        assert self._summary(xml) == {"P_13_1": "20.20", "P_14_1": "4.64", "P_15": "24.84"}
        assert self._rows(xml, "P_12") == ["23", "23"]
        assert self._rows(xml, "P_11Vat") == ["2.32", "2.32"]
        assert self._rows(xml, "KursWaluty") == [None, None]
        assert _text(xml, ".//fa:Zwolnienie/fa:P_19N") == "1"
        assert fa3.exemption_basis(xml) == ""

    def test_a_taxed_invoice_in_another_currency_states_its_vat_in_pln(self) -> None:
        """The rate is each line's: the invoice's own field for one is for advance payments."""
        xml = fa3.render(self._standard("EUR"), CREATED_AT)

        assert self._summary(xml) == {"P_13_1": "20.20", "P_14_1": "4.64", "P_14_1W": "19.71", "P_15": "24.84"}
        assert self._rows(xml, "KursWaluty") == ["4.2471", "4.2471"]
        assert _find(xml, "fa:Fa/fa:KursWalutyZ") is None

    def test_a_correction_of_a_taxed_invoice_states_the_difference(self) -> None:
        """In PLN the difference as given: 2.32 at 4.2471 would be 9.85."""
        after = self.LINES[:1]
        correction = dataclasses.replace(CORRECTION, before=self.LINES)

        in_pln = fa3.render(self._standard(lines=after, correction=correction), CREATED_AT)
        assert self._summary(in_pln) == {"P_13_1": "-10.10", "P_14_1": "-2.32", "P_15": "-12.42"}

        in_euro = self._standard("EUR", lines=after, correction=correction, vat_pln=decimal.Decimal("-9.86"))
        xml = fa3.render(in_euro, CREATED_AT)
        assert self._summary(xml) == {"P_13_1": "-10.10", "P_14_1": "-2.32", "P_14_1W": "-9.86", "P_15": "-12.42"}
        assert self._rows(xml, "KursWaluty") == ["4.2471"] * 3

        withdrawn = self._standard("EUR", lines=(), correction=correction, vat_pln=decimal.Decimal("-19.71"))
        assert self._summary(fa3.render(withdrawn, CREATED_AT)) == {
            "P_13_1": "-20.20",
            "P_14_1": "-4.64",
            "P_14_1W": "-19.71",
            "P_15": "-24.84",
        }

    def test_no_line_states_its_gross(self) -> None:
        """FA(3) keeps P_11A for an invoice that states gross prices (art. 106e ust. 7 and 8)."""
        for invoice in (
            _invoice(),
            _invoice(buyer=POLISH_BUYER),
            self._standard("EUR"),
            self._standard(lines=self.LINES[:1], correction=dataclasses.replace(CORRECTION, before=self.LINES)),
        ):
            with self.subTest(invoice.vat_treatment, corrects=invoice.correction is not None):
                xml = fa3.render(invoice, CREATED_AT)
                validate(xml)

                assert set(self._rows(xml, "P_11A")) == {None}
                assert None not in self._rows(xml, "P_11")

    def test_what_the_law_wants_on_it_cannot_be_left_out(self) -> None:
        with pytest.raises(UnsupportedSaleError, match="provision"):
            dataclasses.replace(_invoice(buyer=POLISH_BUYER), exemption_basis="")
        with pytest.raises(UnsupportedSaleError, match="in PLN"):
            self._standard("EUR", vat_pln=None)


class CorrectionTests(TestCase):
    def test_a_correction_without_a_reason_is_refused(self) -> None:
        """FA(3) leaves the reason optional; a document that does not say why does not go out."""
        with pytest.raises(UnsupportedSaleError, match="why it was issued"):
            dataclasses.replace(CORRECTION, reason="")

    def test_a_correction_without_the_state_it_corrects_is_refused(self) -> None:
        """The difference is the two states against each other, so one of them is not enough."""
        with pytest.raises(UnsupportedSaleError, match="lines it corrects"):
            dataclasses.replace(CORRECTION, before=())


class RenderCorrectionTests(TestCase):
    """A faktura korygująca: the same sale, restated, and the difference between the two."""

    def setUp(self) -> None:
        super().setUp()

        self.xml = fa3.render(_correction(), CREATED_AT)

    def test_conforms_to_the_official_schema(self) -> None:
        validate(self.xml)

    def test_is_a_correction_rather_than_an_invoice(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:RodzajFaktury") == "KOR"

    def test_carries_the_reason(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:PrzyczynaKorekty") == REASON

    def test_names_the_corrected_invoice_by_its_ksef_number(self) -> None:
        """The KSeF number is what identifies an invoice in the system that holds it."""
        corrected = "fa:Fa/fa:DaneFaKorygowanej"

        assert _text(self.xml, f"{corrected}/fa:NrFaKorygowanej") == "2026-08-001"
        assert _text(self.xml, f"{corrected}/fa:DataWystFaKorygowanej") == "2026-08-12"
        assert _text(self.xml, f"{corrected}/fa:NrKSeFFaKorygowanej") == KSEF_NUMBER
        assert _find(self.xml, f"{corrected}/fa:NrKSeFN") is None

    def test_an_invoice_issued_outside_ksef_is_named_by_the_flag_instead(self) -> None:
        """The schema keeps a flag for each case, and one of the two has to be given."""
        xml = fa3.render(_correction(dataclasses.replace(CORRECTION, ksef_number="")), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Fa/fa:DaneFaKorygowanej/fa:NrKSeFN") == "1"
        assert _find(xml, "fa:Fa/fa:DaneFaKorygowanej/fa:NrKSeFFaKorygowanej") is None

    def test_both_states_are_stated_as_separate_rows(self) -> None:
        """The state before the correction first, marked, and the state after it as its own rows."""
        rows = etree.fromstring(self.xml).findall("fa:Fa/fa:FaWiersz", NS)

        assert [row.findtext("fa:NrWierszaFa", namespaces=NS) for row in rows] == ["1", "2"]
        assert [row.findtext("fa:StanPrzed", namespaces=NS) for row in rows] == ["1", None]
        assert [row.findtext("fa:P_11", namespaces=NS) for row in rows] == ["14400.00", "12800.00"]

    def test_the_summary_carries_the_difference(self) -> None:
        """A reducing correction is a negative amount, which is what the schema asks for."""
        assert _text(self.xml, "fa:Fa/fa:P_13_8") == "-1600.00"
        assert _text(self.xml, "fa:Fa/fa:P_15") == "-1600.00"

    def test_an_increase_is_a_positive_difference(self) -> None:
        xml = fa3.render(_correction(lines=_days(22)), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Fa/fa:P_15") == "3200.00"

    def test_a_correction_that_moves_no_amount_states_a_difference_of_nothing(self) -> None:
        """An item's name put right, for a buyer in the EU and for one outside it."""
        lines = tuple(dataclasses.replace(line, description="Consulting services") for line in CORRECTION.before)

        for name, invoice, summary in (
            (
                "EU",
                dataclasses.replace(
                    _correction(lines=lines), buyer=GERMAN_BUYER, vat_treatment=VatTreatment.EU_SERVICES
                ),
                "P_13_9",
            ),
            ("outside the EU", _correction(lines=lines), "P_13_8"),
        ):
            with self.subTest(name):
                xml = fa3.render(invoice, CREATED_AT)
                validate(xml)

                assert _text(xml, f"fa:Fa/fa:{summary}") == "0.00"
                assert _text(xml, "fa:Fa/fa:P_15") == "0.00"

    def test_withdrawing_every_line_unwinds_the_invoice(self) -> None:
        """The state after a full unwind is nothing billed, and the whole invoice is withdrawn.

        The document is not empty: the lines it took off are in it as the state before, which is
        what the difference is measured from.
        """
        xml = fa3.render(_correction(lines=()), CREATED_AT)
        validate(xml)

        rows = etree.fromstring(xml).findall("fa:Fa/fa:FaWiersz", NS)
        assert [row.findtext("fa:StanPrzed", namespaces=NS) for row in rows] == ["1"]
        assert _text(xml, "fa:Fa/fa:P_15") == "-14400.00"

    def test_the_correction_keeps_the_designation_of_the_sale(self) -> None:
        """What a correction changes is the amount, never whether Polish VAT arises."""
        rows = etree.fromstring(self.xml).findall("fa:Fa/fa:FaWiersz", NS)

        assert [row.findtext("fa:P_12", namespaces=NS) for row in rows] == ["np I", "np I"]

    def test_the_period_and_the_parties_are_the_corrected_invoice_s(self) -> None:
        assert _text(self.xml, "fa:Fa/fa:OkresFa/fa:P_6_Od") == "2026-07-01"
        assert _text(self.xml, "fa:Podmiot2/fa:DaneIdentyfikacyjne/fa:NrID") == "CHE-123.456.789"


class RenderStabilityTests(TestCase):
    def test_rendering_twice_produces_identical_bytes(self) -> None:
        """The QR code hashes these bytes, so re-rendering must not shift them."""
        invoice = _invoice()
        assert fa3.render(invoice, CREATED_AT) == fa3.render(invoice, CREATED_AT)

    def test_multiple_lines_are_numbered_in_order(self) -> None:
        invoice = _invoice(
            lines=(
                InvoiceLine(
                    description="Development",
                    quantity=decimal.Decimal(10),
                    unit="day",
                    unit_net_price=decimal.Decimal("800.00"),
                ),
                InvoiceLine(
                    description="Review",
                    quantity=decimal.Decimal(2),
                    unit="day",
                    unit_net_price=decimal.Decimal("640.00"),
                ),
            )
        )
        xml = fa3.render(invoice, CREATED_AT)
        validate(xml)

        rows = etree.fromstring(xml).findall("fa:Fa/fa:FaWiersz", NS)
        assert [row.findtext("fa:NrWierszaFa", namespaces=NS) for row in rows] == ["1", "2"]


class PaymentTermsTests(TestCase):
    """What the invoice says about being paid.

    The printed copy states a due date and an account, and the copy KSeF holds is the
    invoice, so a buyer reading it there has to find the same terms and be able to pay from
    them.
    """

    def test_the_due_date_is_carried(self) -> None:
        xml = fa3.render(_invoice(), CREATED_AT)

        assert _text(xml, ".//fa:Platnosc/fa:TerminPlatnosci/fa:Termin") == "2026-09-16"

    def test_the_account_is_carried(self) -> None:
        xml = fa3.render(_invoice(), CREATED_AT)

        assert _text(xml, ".//fa:RachunekBankowy/fa:NrRB") == "PL61109010140000071219812874"
        assert _text(xml, ".//fa:RachunekBankowy/fa:SWIFT") == "BREXPLPW"

    def test_an_account_to_pay_into_is_a_transfer(self) -> None:
        """FA(3) keeps the form of payment beside the account rather than leaving it implied.

        6 is its code for a transfer.
        """
        assert _text(fa3.render(_invoice(), CREATED_AT), ".//fa:Platnosc/fa:FormaPlatnosci") == "6"

    def test_an_invoice_that_states_no_terms_opens_no_block(self) -> None:
        """FA(3) refuses an empty payment block, so an absence has to stay an absence."""
        assert _find(fa3.render(_invoice(payment=None), CREATED_AT), ".//fa:Platnosc") is None

    def test_a_due_date_on_its_own_is_enough(self) -> None:
        xml = fa3.render(_invoice(payment=Payment(due_date=datetime.date(2026, 9, 16))), CREATED_AT)

        assert _text(xml, ".//fa:TerminPlatnosci/fa:Termin") == "2026-09-16"
        assert _find(xml, ".//fa:RachunekBankowy") is None
        assert _find(xml, ".//fa:FormaPlatnosci") is None

    def test_terms_that_state_neither_are_refused_where_they_are_made(self) -> None:
        """Every field defaults, so an empty Payment is constructible and opens an empty block.

        The schema rejects that, and would do it at send time, a long way from whoever built
        it. An invoice that says nothing about paying says so by carrying no terms at all.
        """
        with pytest.raises(UnsupportedSaleError, match="due date or an account"):
            Payment()

    def test_an_account_on_its_own_is_enough(self) -> None:
        assert Payment(account_number="PL61109010140000071219812874").due_date is None

    def test_a_swift_code_is_tidied_before_it_is_sent(self) -> None:
        payment = dataclasses.replace(PAYMENT, bic=" brexplpw ")

        assert _text(fa3.render(_invoice(payment=payment), CREATED_AT), ".//fa:SWIFT") == "BREXPLPW"

    def test_something_that_is_not_a_swift_code_is_left_out(self) -> None:
        """The field is optional, and the account number is what the invoice is paid against.

        Sent as typed it would fail the schema, and the whole invoice with it, over a code
        that only names the bank the account already identifies.
        """
        xml = fa3.render(_invoice(payment=dataclasses.replace(PAYMENT, bic="ask me")), CREATED_AT)

        assert _find(xml, ".//fa:SWIFT") is None
        assert _text(xml, ".//fa:NrRB") == "PL61109010140000071219812874"


class SellerNoteTests(TestCase):
    """The seller's own note, which FA(3) keeps as a labelled additional description."""

    def test_the_note_is_carried_under_its_label(self) -> None:
        xml = fa3.render(_invoice(), CREATED_AT)

        assert _text(xml, ".//fa:DodatkowyOpis/fa:Klucz") == fa3.NOTE_LABEL
        assert _text(xml, ".//fa:DodatkowyOpis/fa:Wartosc") == NOTE

    def test_nothing_written_means_no_entry(self) -> None:
        assert _find(fa3.render(_invoice(note=""), CREATED_AT), ".//fa:DodatkowyOpis") is None

    def test_the_annotation_is_carried_apart_from_the_note(self) -> None:
        """The reverse-charge statement is a flag of its own, and does not depend on a note."""
        xml = fa3.render(_invoice(note=""), CREATED_AT)

        assert _text(xml, ".//fa:Adnotacje/fa:P_18") == "1"


class ValidationTests(TestCase):
    def test_rejects_a_malformed_tax_designation(self) -> None:
        """FA(3) has no plain "np" designation, and the schema is what catches its use."""
        xml = fa3.render(_invoice(), CREATED_AT).replace(b"<P_12>np I</P_12>", b"<P_12>np</P_12>")

        with pytest.raises(SchemaValidationError, match="P_12"):
            validate(xml)

    def test_rejects_an_invalid_seller_nip_while_building(self) -> None:
        """A malformed NIP never reaches XML. The error is a ValueError, which the send
        endpoint already reports as bad input rather than a server fault.
        """
        seller = Seller(nip="123", name="Sarniecki Software", address="ul. Przykladowa 1, 00-001 Warszawa")
        invoice = Invoice(
            number="2026-08-001",
            issue_date=datetime.date(2026, 8, 12),
            seller=seller,
            buyer=SWISS_BUYER,
            lines=DEFAULT_LINES,
            currency="CHF",
            vat_treatment=VatTreatment.OUTSIDE_EU,
        )

        with pytest.raises(ValueError, match="10 digits"):
            fa3.render(invoice, CREATED_AT)

    def test_reports_every_violation_it_finds(self) -> None:
        with pytest.raises(SchemaValidationError, match="does not conform to FA\\(3\\)"):
            validate(b'<?xml version="1.0"?><Faktura xmlns="http://crd.gov.pl/wzor/2025/06/25/13775/"/>')


class AddressLineTests(TestCase):
    """An address written over several rows has to reach FA(3) as its two single lines."""

    def test_single_line_address_fills_only_the_first_line(self) -> None:
        xml = fa3.render(_invoice(), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Podmiot1/fa:Adres/fa:AdresL1") == "ul. Przykladowa 1, 00-001 Warszawa"
        assert _find(xml, "fa:Podmiot1/fa:Adres/fa:AdresL2") is None

    def test_second_row_becomes_the_second_line(self) -> None:
        seller = dataclasses.replace(SELLER, address="ul. Przykladowa 1\n00-001 Warszawa")
        xml = fa3.render(dataclasses.replace(_invoice(), seller=seller), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Podmiot1/fa:Adres/fa:AdresL1") == "ul. Przykladowa 1"
        assert _text(xml, "fa:Podmiot1/fa:Adres/fa:AdresL2") == "00-001 Warszawa"

    def test_further_rows_are_joined_into_the_second_line(self) -> None:
        buyer = dataclasses.replace(SWISS_BUYER, address="Bahnhofstrasse 1\nPostfach 42\n8001 Zurich")
        xml = fa3.render(_invoice(buyer=buyer), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Podmiot2/fa:Adres/fa:AdresL1") == "Bahnhofstrasse 1"
        assert _text(xml, "fa:Podmiot2/fa:Adres/fa:AdresL2") == "Postfach 42, 8001 Zurich"

    def test_no_newline_ever_reaches_an_address_element(self) -> None:
        """A newline left in an address field would travel verbatim into the uploaded bytes."""
        buyer = dataclasses.replace(SWISS_BUYER, address="Bahnhofstrasse 1\n8001 Zurich")
        xml = fa3.render(_invoice(buyer=buyer), CREATED_AT)

        written = [
            element.text
            for element in etree.fromstring(xml).iter()
            if etree.QName(element).localname in {"AdresL1", "AdresL2"}
        ]

        assert written
        assert not any("\n" in (text or "") for text in written)

    def test_blank_rows_are_dropped(self) -> None:
        buyer = dataclasses.replace(SWISS_BUYER, address="Bahnhofstrasse 1\n\n  \n8001 Zurich")
        xml = fa3.render(_invoice(buyer=buyer), CREATED_AT)
        validate(xml)

        assert _text(xml, "fa:Podmiot2/fa:Adres/fa:AdresL1") == "Bahnhofstrasse 1"
        assert _text(xml, "fa:Podmiot2/fa:Adres/fa:AdresL2") == "8001 Zurich"


class SchemaRetrievalTests(TestCase):
    """Where the schema an invoice is checked against comes from: the stored copies alone."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def test_an_invoice_is_checked_with_the_network_refused(self) -> None:
        """FA(3) and the three documents it imports are all read from their stored copies."""
        xml = fa3.render(_invoice(), CREATED_AT)

        with no_network():
            validate(xml)

    def test_nothing_is_requested_to_check_an_invoice(self) -> None:
        validate(fa3.render(_invoice(), CREATED_AT))

        assert self.publisher.requests == []

    def test_an_import_with_no_stored_copy_fails_naming_it(self) -> None:
        """A missing copy is a schema that does not compile, rather than a schema compiled
        without the types the copy would have defined."""
        xml = fa3.render(_invoice(), CREATED_AT)
        countries = schema.PUBLISHED["KodyKrajow_v10-0E.xsd"]

        with mock.patch.dict(schema._BY_ADDRESS), no_network():
            del schema._BY_ADDRESS[countries]

            with pytest.raises(etree.XMLSchemaParseError, match=r"KodyKrajow_v10-0E\.xsd"):
                validate(xml)

    def test_an_import_libxml2_could_open_itself_is_refused_without_a_copy(self) -> None:
        """An address with no stored copy is refused before libxml2's own loader sees it.

        The import names a file that exists, which that loader would read; so the schema
        compiling here would mean a document came from somewhere other than the copies.
        """
        with TemporaryDirectory() as directory:
            stored = pathlib.Path(directory)
            imported = stored / "imported.xsd"
            imported.write_text(IMPORTED_SCHEMA)
            (stored / "importing.xsd").write_text(IMPORTING_SCHEMA.format(location=imported.as_uri()))

            with (
                mock.patch.object(schema, "STORED", stored),
                pytest.raises(etree.XMLSchemaParseError, match=r"imported\.xsd"),
            ):
                schema.validate(b'<e xmlns="urn:importing">x</e>', name="importing.xsd", what="A test schema")


IMPORTED_SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:imported">
  <xs:simpleType name="Text"><xs:restriction base="xs:string"/></xs:simpleType>
</xs:schema>
"""

IMPORTING_SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:i="urn:imported"
    targetNamespace="urn:importing">
  <xs:import namespace="urn:imported" schemaLocation="{location}"/>
  <xs:element name="e" type="i:Text"/>
</xs:schema>
"""
