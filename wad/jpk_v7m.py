"""JPK_V7M(3), an active VAT payer's monthly records and declaration in one file, as the Ministry of
Finance wants it filed, for every month from February 2026.

It has two parts. The records (Ewidencja) list every sale and purchase of the month in grosze, and
the declaration (Deklaracja) states the month's totals in whole złote. A first filing has both. A
correction, a file of its own with CelZlozenia 2, has the parts that changed, each restated whole.

What the month states is worked out by `wad.vat`. The taxpayer's identity is in the type definitions'
namespace and everything else, the email beside it included, in the form's own.
"""

from __future__ import annotations

import decimal
import re
from typing import TYPE_CHECKING, Final

from lxml import etree

from wad import schema
from wad.feedback import listed

if TYPE_CHECKING:
    import datetime

    from wad.models import Seller, VatReturn
    from wad.vat import Month, PurchaseRow, SalesRow

SCHEMA: Final = "JPK_V7M(3)_v1-0E.xsd"

NAMESPACE: Final = "http://crd.gov.pl/wzor/2025/12/19/14090/"
ETD: Final = "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/09/13/eD/DefinicjeTypy/"

# The form's code in the gateway's metadata and in the document. The month it is filed for is in the
# system code's "M", a quarterly filer's form being JPK_V7K.
FORM_CODE: Final = "JPK_VAT"
SYSTEM_CODE: Final = "JPK_V7M (3)"
SCHEMA_VERSION: Final = "1-0E"
VARIANT: Final = "3"

DECLARATION_CODE: Final = "VAT-7"
DECLARATION_ATTRIBUTES: Final = {
    "kodSystemowy": "VAT-7 (23)",
    "kodPodatku": "VAT",
    "rodzajZobowiazania": "Z",
    "wersjaSchemy": "1-0E",
}
DECLARATION_VARIANT: Final = "23"
POUCZENIA: Final = "1"

PRODUCED_BY: Final = "Work Another Day"

# What the form states for a business with no tax number.
NO_NUMBER: Final = "BRAK"

# The United Kingdom and Northern Ireland, whose codes British VAT numbers are written with.
BRITISH_CODES: Final = ("GB", "XI")

# The first month the form takes.
FIRST_MONTH: Final = (2026, 2)


class Purpose:
    """What a file is being submitted for, per the schema's CelZlozenia."""

    FIRST = "1"
    CORRECTION = "2"


class UnfilableError(Exception):
    """Raised when a month cannot be expressed as a JPK_V7M at all."""


def render(  # noqa: PLR0913
    seller: Seller,
    month: Month,
    *,
    produced_at: datetime.datetime,
    purpose: str = Purpose.FIRST,
    records: bool = True,
    declaration: bool = True,
) -> bytes:
    """Render a month as JPK_V7M XML, with the parts asked for.

    `produced_at` is passed in rather than read from the clock, so the same month renders to the same
    bytes twice.

    Raises UnfilableError for a month before the form, or a seller it cannot name.
    """
    reason = unfilable(seller, month)
    if reason:
        raise UnfilableError(reason)

    root = etree.Element(f"{{{NAMESPACE}}}JPK", nsmap={None: NAMESPACE, "etd": ETD})
    _header(root, seller, month, produced_at=produced_at, purpose=purpose)
    _taxpayer(root, seller)
    if declaration:
        _declaration(root, month)
    if records:
        _records(root, month)

    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, pretty_print=True)


def unfilable(seller: Seller, month: Month) -> str:
    """Why no file for the month can be rendered, or nothing."""
    if (month.year, month.month) < FIRST_MONTH:
        return f"JPK_V7M for {month.name} can't be produced here."

    missing = missing_for(seller)

    return f"Enter the seller's {listed(missing)}." if missing else ""


def validate(xml: bytes) -> None:
    """Check JPK_V7M XML against the schema the Ministry of Finance publishes.

    Raises SchemaValidationError describing every violation found.
    """
    schema.validate(xml, name=SCHEMA, what=SYSTEM_CODE)


def purpose_of(xml: bytes) -> str:
    """The CelZlozenia a file states, which is what it was produced as."""
    root = etree.fromstring(xml, schema.parser())

    return root.findtext(f"{{{NAMESPACE}}}Naglowek/{{{NAMESPACE}}}CelZlozenia") or ""


def filename(nip: str, year: int, month: int, correction: int = 0) -> str:
    """What the file is called, both on the way to a browser and on the way to the gateway, the
    month's nth correction ending in `-K{n}`."""
    suffix = f"-K{correction}" if correction else ""

    return f"JPK_V7M-{nip}-{year}-{month:02}{suffix}.xml"


def filename_of(document: VatReturn) -> str:
    """What a produced file is called. Every file of the month after its first corrects it."""
    earlier = type(document).objects.filter(
        seller=document.seller, created_at__lt=document.created_at, **document.period
    )

    return filename(document.seller.nip, document.year, document.month, earlier.exclude(xml=b"").count())


def missing_for(seller: Seller) -> list[str]:
    """What this seller still needs before a file can name it."""
    return seller.missing_for_jpk_v7m


def _element(parent: etree._Element, name: str, text: str, *, namespace: str = NAMESPACE, **attributes: str) -> None:
    child = etree.SubElement(parent, f"{{{namespace}}}{name}", attributes)
    child.text = schema.writable(text)


def _group(parent: etree._Element, name: str, **attributes: str) -> etree._Element:
    return etree.SubElement(parent, f"{{{NAMESPACE}}}{name}", attributes)


def _header(
    root: etree._Element, seller: Seller, month: Month, *, produced_at: datetime.datetime, purpose: str
) -> None:
    header = _group(root, "Naglowek")
    _element(header, "KodFormularza", FORM_CODE, kodSystemowy=SYSTEM_CODE, wersjaSchemy=SCHEMA_VERSION)
    _element(header, "WariantFormularza", VARIANT)
    _element(header, "DataWytworzeniaJPK", produced_at.replace(microsecond=0).isoformat())
    _element(header, "NazwaSystemu", PRODUCED_BY)
    _element(header, "CelZlozenia", purpose, poz="P_7")
    _element(header, "KodUrzedu", seller.kod_urzedu)
    _element(header, "Rok", str(month.year))
    _element(header, "Miesiac", str(month.month))


def _taxpayer(root: etree._Element, seller: Seller) -> None:
    person = _group(_group(root, "Podmiot1", rola="Podatnik"), "OsobaFizyczna")
    _element(person, "NIP", seller.nip, namespace=ETD)
    _element(person, "ImiePierwsze", seller.first_name, namespace=ETD)
    _element(person, "Nazwisko", seller.last_name, namespace=ETD)
    _element(person, "DataUrodzenia", seller.date_of_birth.isoformat(), namespace=ETD)  # ty: ignore[missing-union-attribute]
    _element(person, "Email", seller.email)


def _declaration(root: etree._Element, month: Month) -> None:
    part = _group(root, "Deklaracja")
    header = _group(part, "Naglowek")
    _element(header, "KodFormularzaDekl", DECLARATION_CODE, **DECLARATION_ATTRIBUTES)
    _element(header, "WariantFormularzaDekl", DECLARATION_VARIANT)

    positions = _group(part, "PozycjeSzczegolowe")
    for name, amount in month.declaration.items():
        _element(positions, name, str(amount))

    _element(part, "Pouczenia", POUCZENIA)


def _records(root: etree._Element, month: Month) -> None:
    """The records, each side closed by its row count and its VAT, which a month with no rows states
    too."""
    columns = month.columns
    part = _group(root, "Ewidencja")
    for position, row in enumerate(month.sales_rows, start=1):
        _sale(part, position, row)
    control = _group(part, "SprzedazCtrl")
    _element(control, "LiczbaWierszySprzedazy", str(len(month.sales_rows)))
    _element(control, "PodatekNalezny", _amount(columns["K_20"] + columns["K_28"] + columns["K_30"]))

    for position, row in enumerate(month.purchase_rows, start=1):
        _purchase(part, position, row)
    control = _group(part, "ZakupCtrl")
    _element(control, "LiczbaWierszyZakupow", str(len(month.purchase_rows)))
    _element(control, "PodatekNaliczony", _amount(columns["K_41"] + columns["K_43"]))


def _sale(part: etree._Element, position: int, row: SalesRow) -> None:
    element = _group(part, "SprzedazWiersz")
    _element(element, "LpSprzedazy", str(position))
    _identity(element, "NrKontrahenta", row)
    _element(element, "NazwaKontrahenta", row.name)
    _element(element, "DowodSprzedazy", row.document)
    _element(element, "DataWystawienia", row.issued_on.isoformat())
    # The day the service was done, for a correction too (par. 10 ust. 2 pkt 1 lit. e of the JPK_VAT
    # regulation, Dz.U. 2019 poz. 1988).
    sold_on = row.service_end or row.taxed_on
    if sold_on != row.issued_on:
        _element(element, "DataSprzedazy", sold_on.isoformat())
    _ksef(element, row)
    if row.gtu_12:
        _element(element, "GTU_12", "1")
    if row.related_party:
        _element(element, "TP", "1")
    for name, amount in row.amounts:
        _element(element, name, _amount(amount))


def _purchase(part: etree._Element, position: int, row: PurchaseRow) -> None:
    element = _group(part, "ZakupWiersz")
    _element(element, "LpZakupu", str(position))
    _identity(element, "NrDostawcy", row)
    _element(element, "NazwaDostawcy", row.name)
    _element(element, "DowodZakupu", row.document)
    _element(element, "DataZakupu", row.issued_on.isoformat())
    if row.received_on != row.issued_on:
        _element(element, "DataWplywu", row.received_on.isoformat())
    _ksef(element, row)
    for name, amount in row.amounts:
        _element(element, name, _amount(amount))


def _ksef(element: etree._Element, row: SalesRow | PurchaseRow) -> None:
    """The number KSeF gave a row's document, or the mark of one issued outside it."""
    if row.ksef_number:
        _element(element, "NrKSeF", row.ksef_number)
    else:
        _element(element, "BFK", "1")


def _identity(element: etree._Element, name: str, row: SalesRow | PurchaseRow) -> None:
    """The country and the tax number of a row's business, the number in the field `name`.

    The number goes without the country's code, and the country is left out where there is no number
    (the Ministry's JPK_V7M(3) brochure, KodKrajuNadaniaTIN, NrKontrahenta and NrDostawcy). Northern
    Ireland's code is for goods, and only services are kept here, so a number there is a British one.
    A Swiss number's CHE is part of it.

    Done here and not in the rows, whose change asks for a correction: a month filed before with GB
    twice, or with a country beside BRAK, which the Ministry's answers on JPK_VAT allow (question 36),
    names the same business.
    """
    country, number = row.country, row.number
    if country in BRITISH_CODES:
        country = "GB"
        number = re.sub(rf"^({'|'.join(BRITISH_CODES)})", "", number) or NO_NUMBER

    if number != NO_NUMBER:
        _element(element, "KodKrajuNadaniaTIN", country)
    _element(element, name, number)


def _amount(value: decimal.Decimal) -> str:
    """An amount as the schema's TKwotowy: two decimal places, and a minus where there is one."""
    return f"{value.quantize(decimal.Decimal('0.01')):f}"
