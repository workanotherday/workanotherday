"""Checking a document against the XSD its publisher defines it by.

Six of the documents this application produces are defined by a schema published elsewhere
rather than by one kept here: FA(3) for an invoice, JPK_EWP for a year's revenue register,
PIT-28 for a year's return, VAT-UE for a month's EU services and JPK_V7M for an active VAT
payer's month, from the Ministry of Finance, and KEDU for a month's DRA, from ZUS. A JPK_EWP
and a KEDU uploaded from another tool are read against the same schemas, KEDU in its earlier
versions 5.5 and 5.6 too.
Each is checked against a copy of its schema kept under `wad/schemas/`, together with every
document that schema imports.

Copies rather than the published documents because the Ministry's hosts, crd.gov.pl and
www.gov.pl, drop every connection from outside Poland, where an instance may run.
What a copy cannot do is notice that its original was republished, so `manage.py
check_schemas` compares every copy with what is published, from an address in Poland.
"""

from __future__ import annotations

import pathlib
import re
from typing import TYPE_CHECKING, Any, Final

from lxml import etree

if TYPE_CHECKING:
    from collections.abc import Iterable

STORED: Final = pathlib.Path(__file__).parent / "schemas"

# A character XML 1.0 has no form for, most of them control characters, which come in with pasted
# text and which a page does not show.
UNWRITABLE: Final = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def writable(text: str) -> str:
    """A text as a document can state it, without the characters XML has no form for."""
    return UNWRITABLE.sub("", text)


# Every schema document a check here reads, by the name of its copy, and the address it is
# published at. An import is listed under the address the importing schema names it by, plain
# HTTP included, because that is the address it is looked up by while the schema compiles.
PUBLISHED: Final = {
    # FA(3), and the three documents it is made of beside it. The form template's date and
    # number are part of the path, so a new template is published at a new address rather than
    # replacing what is served at this one.
    "schemat.xsd": "https://crd.gov.pl/wzor/2025/06/25/13775/schemat.xsd",
    "StrukturyDanych_v10-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/StrukturyDanych_v10-0E.xsd"
    ),
    "ElementarneTypyDanych_v10-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/ElementarneTypyDanych_v10-0E.xsd"
    ),
    "KodyKrajow_v10-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/KodyKrajow_v10-0E.xsd"
    ),
    # JPK_EWP(4), published under an attachment id that says nothing about its version, so it
    # could be republished in place. It imports the same type definitions as FA(3), and the tax
    # office codes.
    "Schemat_JPK_EWP(4)_v1-0.xsd": "https://www.gov.pl/attachment/67b55c59-e05c-42f0-be4c-28afcca460b6",
    "KodyUrzedowSkarbowych_v8-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/KodyUrzedowSkarbowych/"
        "KodyUrzedowSkarbowych_v8-0E.xsd"
    ),
    # JPK_V7M(3), whose imports are listed with the forms that brought them in.
    "JPK_V7M(3)_v1-0E.xsd": "http://crd.gov.pl/wzor/2025/12/19/14090/schemat.xsd",
    # KEDU 5.7, published on ZUS's BIP under a document id, and the W3C's xmldsig it imports.
    "kedu_5_7.xsd": (
        "https://bip.zus.pl/documents/493361/13983870/"
        "Wersja+elektroniczna+schematu+KEDU+dla+specyfikacji+w+wersji+2.27+Plik+do+pobrania+w+wersji+XSD"
        "+%5B92+KB%5D+-+wa%C5%BCny+od+25.04..2026+r..xsd/197b27e0-9975-11a4-f0dc-0eca51672eb2"
    ),
    # KEDU 5.5 and 5.6, which a DRA exported from ePłatnik may be written in, read with 5.7 by
    # wad/dra_import.py: 5.5 at the address it was published at for version 2.21 of the
    # specification, 5.6 at the one ZUS's BIP still serves it from.
    "kedu_5_5.xsd": (
        "https://bip.zus.pl/documents/493361/10595973/"
        "Wersja+elektroniczna+schematu+KEDU+dla+specyfikacji+w+wersji+2.21+Plik+do+pobrania+w+wersji+XSD"
        "+%5B92+KB%5D+-+wa%C5%BCny+od+29.04.2023+r..xsd/02bfcb47-5a33-8731-b041-e29385d84003"
    ),
    "kedu_5_6.xsd": "https://bip.zus.pl/documents/493361/11959946/kedu_5_6.xsd",
    "xmldsig-core-schema.xsd": "http://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd",
    # PIT-28(28), the return for tax year 2026, at wersjaSchemy 1-1E, and the nine documents it
    # imports: the type definitions in a later version than FA(3)'s, the tax office codes without
    # the specialised offices (a PIT is filed with an ordinary one), the country and currency
    # codes, and the attachments the return can carry. Seven of the imports are served from ePUAP,
    # which crd.gov.pl redirects to, and which answers only from Poland.
    "PIT-28(28)_v1-1E.xsd": "http://crd.gov.pl/wzor/2026/09/14/14369/schemat.xsd",
    "StrukturyDanych_v12-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/09/13/eD/DefinicjeTypy/StrukturyDanych_v12-0E.xsd"
    ),
    "KodyUrzedowSkarbowychExWUS_v8-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2021/12/23/eD/KodyUrzedowSkarbowychExWUS/"
        "KodyUrzedowSkarbowychExWUS_v8-0E.xsd"
    ),
    "KodyKrajow_v14-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/11/eD/KodyKrajow/KodyKrajow_v14-0E.xsd"
    ),
    "KodyWalut_v2-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2025/01/04/eD/KodyWalut/KodyWalut_v2-0E.xsd",
    "PIT_O(31)_Z28_v1-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/24/eD/PITO28/PIT_O(31)_Z28_v1-0E.xsd"
    ),
    "PIT_D(31)_Z_v2-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/27/eD/PITD/PIT_D(31)_Z_v2-0E.xsd",
    "PIT-2K(9)_Z_v3-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/27/eD/PIT2K/PIT-2K(9)_Z_v3-0E.xsd"
    ),
    "PIT-28_B(20)_Z_v2-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/27/eD/PIT28B/PIT-28_B(20)_Z_v2-0E.xsd"
    ),
    "ORD-ZU(3)_v12-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2026/08/28/eD/ORDZU/ORD-ZU(3)_v12-0E.xsd",
    # PIT-28(27), the return for tax year 2025, at wersjaSchemy 1-1E, and what it imports beyond
    # the type definitions, the tax office codes and the currency codes it shares with PIT-28(28):
    # the earlier country codes and the earlier versions of the attachments. The attachments are
    # served from ePUAP too.
    "PIT-28(27)_v1-1E.xsd": "http://crd.gov.pl/wzor/2025/10/10/13916/schemat.xsd",
    "KodyKrajow_v13-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2023/09/06/eD/KodyKrajow/KodyKrajow_v13-0E.xsd"
    ),
    "PIT_O(30)_Z28_v1-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2025/08/27/eD/PITO28/PIT_O(30)_Z28_v1-0E.xsd"
    ),
    "PIT_D(31)_Z_v1-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2023/10/23/eD/PITD/PIT_D(31)_Z_v1-0E.xsd",
    "PIT-2K(9)_Z_v2-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2023/10/23/eD/PIT2K/PIT-2K(9)_Z_v2-0E.xsd"
    ),
    "PIT-28_B(20)_Z_v1-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2023/10/27/eD/PIT28B/PIT-28_B(20)_Z_v1-0E.xsd"
    ),
    "ORD-ZU(3)_v10-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/09/13/eD/ORDZU/ORD-ZU(3)_v10-0E.xsd",
    # VAT-UE(5) at wersjaSchemy 2-0E and VAT-UEK(5) at 2-1E, the month's return and its
    # correction for every month from January 2021 to December 2030, and the five documents they
    # import: earlier type definitions, tax office codes and country codes than the PIT-28's, and
    # the member states' codes. All are served from crd.gov.pl itself.
    "VAT-UE(5)_v2-0E.xsd": "http://crd.gov.pl/wzor/2021/01/12/10293/schemat.xsd",
    "VAT-UEK(5)_v2-1E.xsd": "http://crd.gov.pl/wzor/2021/01/26/10316/schemat.xsd",
    "StrukturyDanych_v6-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2020/03/11/eD/DefinicjeTypy/StrukturyDanych_v6-0E.xsd"
    ),
    "ElementarneTypyDanych_v6-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2020/03/11/eD/DefinicjeTypy/ElementarneTypyDanych_v6-0E.xsd"
    ),
    "KodyUrzedowSkarbowych_v6-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2020/03/11/eD/DefinicjeTypy/KodyUrzedowSkarbowych_v6-0E.xsd"
    ),
    "KodyKrajow_v6-0E.xsd": (
        "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2020/03/11/eD/DefinicjeTypy/KodyKrajow_v6-0E.xsd"
    ),
    "KodyKrajowUE_v3-0E.xsd": "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2021/01/04/eD/KodyUE/KodyKrajowUE_v3-0E.xsd",
}


# The same copies, by the address a schema names them by while it compiles.
_BY_ADDRESS: Final = {url: STORED / name for name, url in PUBLISHED.items()}


class SchemaValidationError(Exception):
    """Raised when a document does not conform to the schema it is checked against.

    `elements` names the elements the schema refused, without what they held, for saying which
    stored detail to look at where the message itself, which quotes the values, cannot go.
    `within` holds, for each violation, the refused element's name and the names of every element
    containing it, which is what says which part of the document it belongs to where its own name
    is used in several. A violation whose element cannot be found holds no names at all.
    """

    def __init__(self, message: str, elements: tuple[str, ...] = (), within: tuple[tuple[str, ...], ...] = ()) -> None:
        super().__init__(message)
        self.elements = elements
        self.within = within


class _StoredResolver(etree.Resolver):
    """Supplies the documents a schema imports from the copies kept of them.

    These schemas name their imports by absolute URL. An address with no copy is refused here:
    a resolver that answers nothing hands the address on to libxml2's own loader, which reads
    files and, depending on how libxml2 was built, the network. lxml reports the refusal as the
    schema failing to compile, naming the document it could not load.
    """

    # lxml passes the parser context to resolvers; the bundled stubs omit that parameter.
    def resolve(self, system_url: str, public_id: str | None, context: Any) -> Any:  # ty: ignore[incompatible-method-override]  # noqa: ANN401
        del public_id

        stored = _BY_ADDRESS.get(system_url)
        if stored is None:
            message = f"No stored copy of {system_url}."
            raise LookupError(message)

        return self.resolve_string(stored.read_bytes(), context, base_url=None)


def parser() -> etree.XMLParser:
    """A parser that reads documents and nothing else.

    Entity expansion and network lookups are how XML parsing turns into file reads and
    outbound requests. Besides the documents this application makes, it reads XML from anyone, such
    as that inside an uploaded PDF (`wad/factur_x.py`), so it refuses both, and huge trees.
    """
    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


# How much of a document is checked before asking what the schema refused so far.
STEP: Final = 16 * 1024


def conforms(xml: bytes, *, name: str) -> bool:
    """Whether a document conforms to the stored schema of that name, for a caller that says no more than
    that and so need not find what the schema refused. One with a document type, which could declare
    entities, does not. The caller has parsed it already: one cut short can pass here.

    Checked as it is parsed, a STEP at a time, up to the first that holds something refused: lxml finds
    the place of each thing a schema refuses in a tree, which takes minutes for a document refused
    throughout.
    """
    checking = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, schema=_compile(name))
    try:
        for start in range(0, len(xml), STEP):
            checking.feed(xml[start : start + STEP])
            if checking.feed_error_log.filter_from_errors():
                break
        # Raises for a document refused, and lets go of what was parsed, which lxml keeps otherwise.
        root = checking.close()
    except etree.XMLSyntaxError:
        return False

    return not root.getroottree().docinfo.doctype


def validate(xml: bytes, *, name: str, what: str) -> None:
    """Check a document against the stored schema of that name.

    `what` names the schema in whatever goes wrong, because these messages are read by
    somebody deciding what to do about a document that will not go out.

    Raises SchemaValidationError describing every violation found.
    """
    document = etree.fromstring(xml, parser())

    compiled = _compile(name)
    if compiled.validate(document):
        return

    violations = "; ".join(f"line {error.line}: {error.message}" for error in compiled.error_log)
    message = f"Document does not conform to {what}: {violations}"
    refused = _refused(document, compiled.error_log)
    raise SchemaValidationError(
        message,
        elements=_names([element for element in refused if element is not None]),
        within=tuple(() if element is None else _names([element, *element.iterancestors()]) for element in refused),
    )


def _refused(document: etree._Element, errors: Iterable[etree._LogEntry]) -> list[etree._Element | None]:
    """The element each error of a validation refused, in the order of the errors, or None where
    the error's element cannot be found.

    Found by each error's path, which names the element without the value it held. In a default
    namespace the path is written in wildcards (`/*/*[3]/*[7]`), so the element is looked up in
    the document rather than read off the path.
    """
    prefixes = {prefix: uri for prefix, uri in document.nsmap.items() if prefix}
    refused = []
    for error in errors:
        try:
            found = document.xpath(error.path, namespaces=prefixes) if error.path else []
        except etree.XPathError:
            found = []
        elements = [each for each in found if isinstance(each, etree._Element)] if isinstance(found, list) else []  # noqa: SLF001
        refused.append(elements[0] if elements else None)

    return refused


def _names(elements: list[etree._Element]) -> tuple[str, ...]:
    """The local names of these elements, in order, each once."""
    return tuple(dict.fromkeys(etree.QName(each).localname for each in elements))


def _compile(name: str) -> etree.XMLSchema:
    """Compile a stored schema together with the stored documents it imports."""
    schema_parser = parser()
    schema_parser.resolvers.add(_StoredResolver())

    return etree.XMLSchema(etree.fromstring((STORED / name).read_bytes(), schema_parser))
