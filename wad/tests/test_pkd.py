"""PKD codes (`wad/pkd.py`), written either way."""

from django.test import SimpleTestCase

from wad import pkd


class PkdTests(SimpleTestCase):
    def test_a_code_is_compared_as_ceidg_writes_it(self) -> None:
        assert pkd.bare("62.10.b") == "6210B"
        assert pkd.bare(" 01.49 ") == "0149"

    def test_a_division_group_class_or_subclass_is_a_code(self) -> None:
        for code in ("62", "62.0", "62.01", "62.01.Z", "6201Z"):
            assert pkd.valid(code), code
        for code in ("", "J", "6", "62.01.ZZ", "620123", "62.01.1"):
            assert not pkd.valid(code), code
