"""The tax offices a sole trader can be under, by the four-digit code JPK_EWP and PIT-28 name it by.

The list is PIT-28's own, `KodyUrzedowSkarbowychExWUS` as `wad/schemas/` keeps it: every office
with a territory, and none of the specialised ones, which take no PIT. JPK_EWP takes those and
these alike, and goes to the same office as the PIT-28, so a code from this list is right for both.
"""

from __future__ import annotations

from typing import Final, NamedTuple

from lxml import etree

from wad import schema

XSD: Final = "http://www.w3.org/2001/XMLSchema"

# A code's first two digits are its voivodeship's TERYT code.
VOIVODESHIPS: Final = {
    "02": "dolnośląskie",
    "04": "kujawsko-pomorskie",
    "06": "lubelskie",
    "08": "lubuskie",
    "10": "łódzkie",
    "12": "małopolskie",
    "14": "mazowieckie",
    "16": "opolskie",
    "18": "podkarpackie",
    "20": "podlaskie",
    "22": "pomorskie",
    "24": "śląskie",
    "26": "świętokrzyskie",
    "28": "warmińsko-mazurskie",
    "30": "wielkopolskie",
    "32": "zachodniopomorskie",
}

# The words of an office's name written in lower case, as Polish writes them inside a name.
LOWER_CASE_WORDS: Final = frozenset({"W", "WE", "NAD"})


class TaxOffice(NamedTuple):
    code: str
    name: str
    voivodeship: str


def _named(listed: str) -> str:
    """An office's name as written in a sentence, from the capitals the list gives it in:
    "URZĄD SKARBOWY W KĘDZIERZYNIE-KOŹLU" is "Urząd Skarbowy w Kędzierzynie-Koźlu"."""
    return " ".join(
        word.lower() if word in LOWER_CASE_WORDS else "-".join(part.capitalize() for part in word.split("-"))
        for word in listed.split()
    )


def _read() -> tuple[TaxOffice, ...]:
    """Every office in the list, in its order, which is by code and so by voivodeship."""
    tree = etree.parse(schema.STORED / "KodyUrzedowSkarbowychExWUS_v8-0E.xsd")
    offices = []
    for enumeration in tree.iterfind(f".//{{{XSD}}}enumeration"):
        code = enumeration.get("value", "")
        listed = enumeration.findtext(f".//{{{XSD}}}documentation", "")
        offices.append(TaxOffice(code, _named(listed), VOIVODESHIPS[code[:2]]))
    return tuple(offices)


TAX_OFFICES: Final = _read()
CODES: Final = frozenset(office.code for office in TAX_OFFICES)
