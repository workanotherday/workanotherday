"""Invoices of suppliers in Poland in FA(3), of any kind and with any amounts, for the tests of their import.

What `wad.fakes.fa3` issues bills one service at 23%. These state their summary as they are told to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from wad.fakes import fa3
from wad.ksef import fa3 as schema
from wad.ksef.validation import validate
from wad.tests.clock import today_is

if TYPE_CHECKING:
    import datetime
    from collections.abc import Mapping, Sequence

    from wad.fakes.ksef import Ksef

SUPPLIER = "1234563218"

NO_MARGIN = "<PMarzy><P_PMarzyN>1</P_PMarzyN></PMarzy>"
USED_GOODS_MARGIN = "<PMarzy><P_PMarzy>1</P_PMarzy><P_PMarzy_3_1>1</P_PMarzy_3_1></PMarzy>"


def supplier_invoice(  # noqa: PLR0913
    number: str,
    summary: Mapping[str, str],
    *,
    issued: datetime.date,
    buyer_nip: str,
    kind: str = "VAT",
    currency: str = "PLN",
    dated: str = "",
    advance_rate: str = "",
    cash: bool = False,
    reverse_charge: bool = False,
    margin: str = NO_MARGIN,
    corrects: Sequence[tuple[str, str]] = (),
    corrected_on: datetime.date | None = None,
    parts: str = "",
    payment: str = "",
    lines: Sequence[str] = ("<P_7>Phone</P_7>",),
) -> bytes:
    """An invoice of `kind` with the amounts of `summary`, by the names of their fields. `dated` is its P_6
    or OkresFa, `corrects` the numbers and KSeF numbers of the invoices it corrects, issued on
    `corrected_on` or else the day it is, `parts` its ZaliczkaCzesciowa, `payment` what its
    Platnosc states, and `lines` what each line does."""
    corrected = "".join(
        f"<DaneFaKorygowanej><DataWystFaKorygowanej>{corrected_on or issued}</DataWystFaKorygowanej>"
        f"<NrFaKorygowanej>{named}</NrFaKorygowanej>"
        + (
            f"<NrKSeF>1</NrKSeF><NrKSeFFaKorygowanej>{ksef_number}</NrKSeFFaKorygowanej>"
            if ksef_number
            else "<NrKSeFN>1</NrKSeFN>"
        )
        + "</DaneFaKorygowanej>"
        for named, ksef_number in corrects
    )
    rows = "".join(
        f"<FaWiersz><NrWierszaFa>{position}</NrWierszaFa>{line}</FaWiersz>" for position, line in enumerate(lines, 1)
    )
    amounts = "".join(f"<{field}>{amount}</{field}>" for field, amount in summary.items())
    xml = (
        f'<Faktura xmlns="{schema.NAMESPACE}">'
        '<Naglowek><KodFormularza kodSystemowy="FA (3)" wersjaSchemy="1-0E">FA</KodFormularza>'
        "<WariantFormularza>3</WariantFormularza><DataWytworzeniaFa>2026-12-01T10:00:00Z</DataWytworzeniaFa></Naglowek>"
        f"<Podmiot1><DaneIdentyfikacyjne><NIP>{SUPPLIER}</NIP><Nazwa>Sklep Sp. z o.o.</Nazwa></DaneIdentyfikacyjne>"
        "<Adres><KodKraju>PL</KodKraju><AdresL1>ul. A 1</AdresL1></Adres></Podmiot1>"
        f"<Podmiot2><DaneIdentyfikacyjne><NIP>{buyer_nip}</NIP><Nazwa>Me</Nazwa></DaneIdentyfikacyjne>"
        "<JST>2</JST><GV>2</GV></Podmiot2>"
        f"<Fa><KodWaluty>{currency}</KodWaluty><P_1>{issued}</P_1><P_2>{number}</P_2>{dated}{amounts}"
        + (f"<KursWalutyZ>{advance_rate}</KursWalutyZ>" if advance_rate else "")
        + f"<Adnotacje><P_16>{1 if cash else 2}</P_16><P_17>2</P_17><P_18>{1 if reverse_charge else 2}</P_18>"
        "<P_18A>2</P_18A><Zwolnienie><P_19N>1</P_19N></Zwolnienie>"
        "<NoweSrodkiTransportu><P_22N>1</P_22N></NoweSrodkiTransportu>"
        f"<P_23>2</P_23>{margin}</Adnotacje><RodzajFaktury>{kind}</RodzajFaktury>{corrected}{parts}{rows}"
        + (f"<Platnosc>{payment}</Platnosc>" if payment else "")
        + "</Fa></Faktura>"
    ).encode()
    validate(xml)

    return xml


def taken(ksef: Ksef, owner: int, xml: bytes, on: datetime.date, *, nip: str = SUPPLIER) -> str:
    """Have the fake KSeF take a supplier's invoice on a day, in the account `owner`, and give its KSeF
    number."""
    with today_is(on):
        return fa3.issued_elsewhere(ksef, owner, xml, nip=nip)
