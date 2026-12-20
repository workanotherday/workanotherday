"""The tax offices a seller chooses from, read from PIT-28's list of them."""

from unittest import TestCase

from lxml import etree

from wad import schema
from wad.tax_offices import CODES, TAX_OFFICES, XSD, TaxOffice


class TaxOfficeTests(TestCase):
    def test_every_office_with_a_territory_is_listed(self) -> None:
        """The 379 of the list, none of the specialised offices among them."""
        assert len(TAX_OFFICES) == len(CODES) == 379
        assert "0271" not in CODES  # Dolnośląski Urząd Skarbowy
        assert "1436" not in CODES  # Drugi Urząd Skarbowy Warszawa-Śródmieście

    def test_an_office_is_named_as_a_sentence_writes_it(self) -> None:
        offices = {office.code: office for office in TAX_OFFICES}

        assert offices["0225"] == TaxOffice("0225", "Urząd Skarbowy Wrocław-Krzyki", "dolnośląskie")
        assert offices["1604"].name == "Urząd Skarbowy w Kędzierzynie-Koźlu"
        assert offices["0412"].name == "Urząd Skarbowy w Nakle nad Notecią"
        assert offices["0229"].name == "Pierwszy Urząd Skarbowy we Wrocławiu"

    def test_every_office_is_one_jpk_ewp_accepts_too(self) -> None:
        """A sole trader's JPK_EWP goes to the office its PIT-28 does, so one choice serves both."""
        tree = etree.parse(schema.STORED / "KodyUrzedowSkarbowych_v8-0E.xsd")
        jpk_ewp = {enumeration.get("value") for enumeration in tree.iterfind(f".//{{{XSD}}}enumeration")}

        assert jpk_ewp >= CODES
