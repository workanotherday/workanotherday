"""How a stored country code reads on the face of a document.

The code is the structured value: it decides whether a sale is reverse-charged and it is
what goes to KSeF. The name is only how it prints, and the two are kept in step here.
"""

import re
from pathlib import Path
from unittest import TestCase

from wad.countries import COUNTRIES, EU_COUNTRY_CODES, bare_vat_number, country_name, eu_vat_number


class CountryNameTests(TestCase):
    def test_a_code_becomes_the_country_it_stands_for(self) -> None:
        assert country_name("PL") == "Poland"
        assert country_name("CH") == "Switzerland"

    def test_a_lowercase_code_is_still_a_code(self) -> None:
        assert country_name("pl") == "Poland"

    def test_nothing_named_prints_nothing(self) -> None:
        assert country_name("") == ""

    def test_a_code_nobody_lists_comes_back_as_itself(self) -> None:
        """It is still what the invoice asserts, and saying so beats saying nothing."""
        assert country_name("XU") == "XU"

    def test_a_form_lists_poland_first_and_the_rest_by_name(self) -> None:
        """A list in code order reads "Andorra, Albania, Armenia" to someone looking for a name."""
        names = [name for _, name in COUNTRIES]

        assert names[0] == "Poland"
        assert names[1:] == sorted(names[1:], key=str.casefold)

    def test_every_member_state_can_be_named(self) -> None:
        """The two lists are used together, so a code in one and not the other is a hole."""
        listed = {code for code, _ in COUNTRIES}

        assert listed >= EU_COUNTRY_CODES

    def test_every_code_jpk_ewp_and_fa3_take_is_listed(self) -> None:
        """A buyer anywhere can be added, and an entry copied from another register states its
        buyer's country, as no code the files take is missing from a form."""
        schema = (Path(__file__).parents[1] / "schemas" / "KodyKrajow_v10-0E.xsd").read_text(encoding="utf-8")
        start = schema.index('name="TKodKraju"')
        taken = set(re.findall(r'value="([A-Z]{2})"', schema[start : schema.index("</xsd:simpleType>", start)]))

        assert {code for code, _ in COUNTRIES} == taken


class VatNumberTests(TestCase):
    """A member state's VAT number, stored with its prefix or without, written in full and bare."""

    def test_the_prefix_is_written_in_front_of_a_bare_number(self) -> None:
        assert eu_vat_number("DE", "123456789") == "DE123456789"

    def test_a_number_stored_with_its_prefix_keeps_one(self) -> None:
        assert eu_vat_number("DE", "DE123456789") == "DE123456789"
        assert eu_vat_number("DE", "de 123456789") == "DE123456789"
        assert bare_vat_number("DE", "DE123456789") == "123456789"

    def test_a_french_key_of_fr_is_not_taken_for_the_prefix(self) -> None:
        """The two characters before the SIREN may be letters, so FR123456789 is a bare number."""
        assert eu_vat_number("FR", "FR123456789") == "FRFR123456789"
        assert eu_vat_number("FR", "FRFR123456789") == "FRFR123456789"
        assert eu_vat_number("FR", "FR12345678901") == "FR12345678901"
        assert eu_vat_number("FR", "12345678901") == "FR12345678901"

    def test_spacing_and_punctuation_are_taken_out(self) -> None:
        """No VAT number has any, and FA(3) refuses one that does; the prefix is found past them."""
        assert eu_vat_number("FR", "FR\u00a012345678901") == "FR12345678901"
        assert eu_vat_number("FR", "FR-12345678901") == "FR12345678901"
        assert eu_vat_number("FR", "FR 12.345.678.901") == "FR12345678901"
        assert eu_vat_number("DE", "123 456 789") == "DE123456789"

    def test_the_symbols_a_vat_number_may_hold_are_kept(self) -> None:
        """FA(3) allows + and * in one, as an Irish number can have."""
        assert eu_vat_number("IE", "8*12345A") == "IE8*12345A"
        assert eu_vat_number("IE", "IE8+12345A") == "IE8+12345A"

    def test_greece_is_written_el_whether_stored_with_el_gr_or_neither(self) -> None:
        for stored in ("123456789", "EL123456789", "GR123456789"):
            assert eu_vat_number("GR", stored) == "EL123456789", stored
