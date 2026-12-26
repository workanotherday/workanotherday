"""Dane autoryzujące, which sign a document a natural person sends the Ministry of Finance without a
qualified signature.

Art. 3b § 2 Ordynacji podatkowej leaves the authorising set to a regulation, and it is the
e-Deklaracje one (§ 12 ust. 2 of the regulation on sending returns electronically): the taxpayer's
identifier, name, date of birth and the revenue stated in their PIT return for the year two years
before the one the document is sent in. It is a DaneAutoryzujace element of the SIG-2008 schema,
which the JPK gateway takes sealed inside a JPK_EWP's metadata (`wad.jpk_gateway.metadata`) and
e-Deklaracje as the last element of a PIT-28 (`wad.edeklaracje.sending`).

Only the revenue figure is not already on the seller, and it is kept nowhere: it authorises one
submission and nothing else.
"""

from __future__ import annotations

import decimal
from typing import TYPE_CHECKING, Final

from lxml import etree

from wad import schema

if TYPE_CHECKING:
    from wad.models import Seller

NAMESPACE: Final = "http://e-deklaracje.mf.gov.pl/Repozytorium/Definicje/Podpis/"

GROSZ: Final = decimal.Decimal("0.01")

# Who an authorisation names, in its order, under the names a PIT-28's Podmiot1 gives the same
# details: the gateway refuses an authorisation (412) where the two differ.
PERSON: Final = ("NIP", "ImiePierwsze", "Nazwisko", "DataUrodzenia")


def element(seller: Seller, revenue: decimal.Decimal) -> etree._Element:
    """Who is filing, by NIP, and the figure that stands in for their signature."""
    root = etree.Element(f"{{{NAMESPACE}}}DaneAutoryzujace", nsmap={None: NAMESPACE})

    # The date is there because a seller with no date of birth has nothing to authorise in the
    # first place, which each sender checks before anything is built.
    for name, detail in zip(PERSON, named(seller), strict=True):
        _child(root, name, detail)
    _child(root, "Kwota", f"{revenue.quantize(GROSZ):f}")

    return root


def named(seller: Seller) -> tuple[str, str, str, str]:
    """Who an authorisation of the seller names, as `PERSON`, written as a return writes it."""
    return (
        seller.nip,
        schema.writable(seller.first_name),
        schema.writable(seller.last_name),
        seller.date_of_birth.isoformat() if seller.date_of_birth else "",
    )


def _child(parent: etree._Element, name: str, text: str) -> None:
    etree.SubElement(parent, f"{{{NAMESPACE}}}{name}").text = text


def person(element: etree._Element | None) -> tuple[str, str, str, str]:
    """Who an element names, as `PERSON`: a DaneAutoryzujace, or a return's taxpayer
    (`taxpayer`). Empty details where there is no element."""
    return tuple((element.findtext(f"{{*}}{name}") or "") if element is not None else "" for name in PERSON)  # ty: ignore[invalid-explicit-return]


def taxpayer(document: etree._Element) -> tuple[str, str, str, str]:
    """Who a PIT-28 names in Podmiot1, as `person` reads an authorisation."""
    return person(document.find("{*}Podmiot1/{*}OsobaFizyczna"))


def taxpayer_nip(document: etree._Element) -> str:
    """The NIP of whoever a document's Podmiot1 names, or nothing where it names none. Read in any
    namespace, as each form takes the element from its own version of the type definitions."""
    return document.findtext("{*}Podmiot1//{*}NIP") or ""
