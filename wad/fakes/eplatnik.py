"""KEDU files as ePłatnik's Dokumenty w ZUS exports them, holding ZUS's copies of a payer's DRAs.

Each DRA is a sole trader's on ryczałt or another form of taxation, insuring only themselves, with
the blocks Check DRAs and Import DRAs read: the month and the DRA's number among that month's,
the payer, the total to transfer (blok IX), the składka zdrowotna (blok XI) and April's annual
settlement (blok XII). A file is in KEDU 5.5, 5.6 or 5.7, each in its own namespace.

`exported` writes a file as ePłatnik lays one out: several DRAs in one
file, the latest month first, each with every block written out, the attributes ePłatnik gives a
document it verified and the payer's number in ZUS, and no day ZUS received it.
"""

from __future__ import annotations

import dataclasses
import decimal
from typing import TYPE_CHECKING, Final
from xml.sax.saxutils import escape

if TYPE_CHECKING:
    import datetime

NAMESPACES: Final = {
    "5.5": "http://www.zus.pl/2022/KEDU_5_5",
    "5.6": "http://www.zus.pl/2024/KEDU_5_6",
    "5.7": "http://www.zus.pl/2026/KEDU_5_7",
}

# Blok XII's fields for ryczałt, by version: whether the payer was on it, then the year's revenue,
# base, contribution, the monthly contributions declared, the extra to pay and the refund, then the
# totals to pay and to refund over every form of taxation. 5.7 added a field to each form before it.
SETTLEMENT_FIELDS: Final = {"5.5": (19, 26), "5.6": (19, 26), "5.7": (21, 28)}

ZERO: Final = decimal.Decimal(0)
GROSZ: Final = decimal.Decimal("0.01")


def dra(  # noqa: PLR0913
    month: int,
    *,
    year: int,
    nip: str,
    pesel: str,
    short_name: str,
    health: str,
    revenue: str = "",
    year_before: str = "",
    number: str = "01",
    ryczalt: bool = True,
    filled_on: str = "",
    received_on: str = "",
    total: str = "",
    settles: str = "",
) -> str:
    """One ZUSDRA of the payer `nip` and `pesel` for a month of `year`, as ePłatnik exports one for
    a sole trader on ryczałt, its ryczałt block alone, with the przychód its band was read off, the
    year's so far (`revenue`) or the year before's (`year_before`), where given, or on another form
    of taxation, with its total to transfer (blok IX) and an annual settlement (blok XII,
    `settlement`) where given. The payer's `short_name` is the one registered with ZUS, which KEDU
    caps at 31 characters; a longer one is written as given, so a test can build a file the schema
    refuses. An empty `health` is left out, which the schema allows. `number` 01 is the month's
    first DRA, a later one a correction. It was filled in on `filled_on`, the 28th of the month
    unless given, and ZUS received it on `received_on`."""
    received = f"<p3>{received_on}</p3>" if received_on else ""
    due = f"<IX><p1>0.00</p1><p2>{total}</p2></IX>" if total else ""
    read_off = f"<p13>{revenue}</p13>" if revenue else ""
    read_off += f"<p14>true</p14><p15>{year_before}</p15>" if year_before else ""
    declared = f"<p17>{health}</p17>" if health else ""
    taxation = (
        f"<XI><p12>true</p12>{read_off}<p16>5537.18</p16>{declared}</XI>"
        if ryczalt
        else "<XI><p1>true</p1><p2>9000.00</p2><p3>9000.00</p3><p4>810.00</p4></XI>"
    )
    statement = f"<XIII><p1>{filled_on or f'{year}-{month:02d}-28'}</p1></XIII>"

    return (
        f'<ZUSDRA id_dokumentu="{month}{number}">'
        f"<I><p1>6</p1><p2><p1>{number}</p1><p2>{year}-{month:02d}</p2></p2>{received}</I>"
        f"<II><p1>{nip}</p1><p3>{pesel}</p3><p6>{escape(short_name)}</p6></II>"
        f"{due}{taxation}{settles}{statement}"
        "</ZUSDRA>"
    )


def settlement(  # noqa: PLR0913
    due: str = "",
    *,
    refund: str = "",
    year: int,
    version: str = "5.7",
    revenue: str = "150000.00",
    base: str = "",
    contribution: str = "",
    declared: str = "",
) -> str:
    """Blok XII of an April DRA settling `year` on ryczałt, whose revenue was `revenue`, to pay `due`
    or refund `refund`; with the year's base, the contribution on it and the monthly contributions
    declared, where given."""
    ryczalt, total = SETTLEMENT_FIELDS[version]
    figures = "".join(
        f"<p{ryczalt + offset}>{value}</p{ryczalt + offset}>"
        for offset, value in ((2, base), (3, contribution), (4, declared))
        if value
    )
    to_pay = f"<p{ryczalt + 5}>{due}</p{ryczalt + 5}>" if due else ""
    to_refund = f"<p{ryczalt + 6}>{refund}</p{ryczalt + 6}>" if refund else ""
    total_to_pay = f"<p{total}>{due}</p{total}>" if due else ""
    total_to_refund = f"<p{total + 1}>{refund}</p{total + 1}>" if refund else ""

    return (
        f"<XII><p1>{year}</p1><p{ryczalt}>true</p{ryczalt}><p{ryczalt + 1}>{revenue}</p{ryczalt + 1}>"
        f"{figures}{to_pay}{to_refund}{total_to_pay}{total_to_refund}</XII>"
    )


def kedu(*documents: str, version: str = "5.7") -> bytes:
    """A KEDU file holding these documents, in the version's namespace."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<KEDU xmlns="{NAMESPACES[version]}" wersja_schematu="1">'
        "<naglowek.KEDU><program><producent>Asseco Poland S.A.</producent><symbol>ePłatnik</symbol>"
        "<wersja>1002002</wersja></program></naglowek.KEDU>"
        f"{''.join(documents)}"
        "</KEDU>"
    ).encode()


@dataclasses.dataclass(frozen=True)
class Payer:
    """A sole trader as blok II names them and ePłatnik identifies them: `zus_id` is the payer's
    number in ZUS's register, which the export writes into each document's identification."""

    nip: str
    regon: str
    pesel: str
    short_name: str
    last_name: str
    first_name: str
    born: datetime.date
    zus_id: str


@dataclasses.dataclass(frozen=True)
class Declared:
    """What a sole trader's DRA for a month states, insuring only themselves on ryczałt: the
    insurance title (`code`, such as 05 10 00) and its bases, each social contribution, FP and FS,
    the składka zdrowotna with the base and revenue it was read off, and what is to be transferred.
    On ulga na start the social figures are nothing and `accident_rate` is None. April's DRA
    carries the year before's annual settlement in `settles`, as `settlement` writes it, and its
    due in `total`."""

    month: datetime.date
    number: str
    filed_on: datetime.date
    code: str
    accident_rate: decimal.Decimal | None
    base: decimal.Decimal
    sickness_base: decimal.Decimal
    pension: decimal.Decimal
    disability: decimal.Decimal
    sickness: decimal.Decimal
    accident: decimal.Decimal
    funds: decimal.Decimal
    health: decimal.Decimal
    health_base: decimal.Decimal
    revenue: decimal.Decimal
    total: decimal.Decimal
    settles: str = ""

    @property
    def insurances(self) -> decimal.Decimal:
        """The four social insurances together."""
        return self.pension + self.disability + self.sickness + self.accident


def exported(payer: Payer, *declared: Declared) -> bytes:
    """A KEDU 5.7 file as Dokumenty w ZUS exports these DRAs, the latest month first and a month's
    corrections before the DRA they correct: each document numbered in the file's order, verified
    (`status_weryfikacji` P) and identified by the payer's number in ZUS, every block written out
    with its zeros, and no day ZUS received it (blok I p3)."""
    ordered = sorted(declared, key=lambda each: (each.month, each.number), reverse=True)

    return kedu(*(_exported_dra(position, payer, each) for position, each in enumerate(ordered, start=1)))


def _exported_dra(position: int, payer: Payer, declared: Declared) -> str:
    """One ZUSDRA of `exported`, its blocks as `wad/dra.py` writes them, which follows ePłatnik's
    layout field for field."""
    social = {
        1: declared.pension,
        2: declared.disability,
        3: declared.pension + declared.disability,
        4: declared.pension,
        5: declared.disability,
        6: declared.pension + declared.disability,
        19: declared.sickness,
        20: declared.accident,
        21: declared.sickness + declared.accident,
        22: declared.sickness,
        23: declared.accident,
        24: declared.sickness + declared.accident,
        37: declared.insurances,
    }
    # The four-digit title, then the digit for a right to a pension and the one for a disability.
    digits = declared.code.replace(" ", "")
    title, pension_right, disability_degree = digits[:4], digits[4], digits[5]
    accident = "" if declared.accident_rate is None else f"<p3>{_amount(declared.accident_rate)}</p3>"
    health = _amount(declared.health)
    funds = _amount(declared.funds)
    # Blok IV: all 37 amounts, those a payer insuring only themselves leaves at nothing included.
    block_iv = "".join(f"<p{number}>{_amount(social.get(number, ZERO))}</p{number}>" for number in range(1, 38))

    return (
        f'<ZUSDRA id_dokumentu="{position}" status_weryfikacji="P" status_kontroli="0">'
        f"<identyfikacja.PL><id_PL_ZUS>{payer.zus_id}</id_PL_ZUS></identyfikacja.PL>"
        f"<I><p1>6</p1><p2><p1>{declared.number}</p1><p2>{declared.month:%Y-%m}</p2></p2></I>"
        f"<II><p1>{payer.nip}</p1><p2>{payer.regon}</p2><p3>{payer.pesel}</p3>"
        f"<p6>{escape(payer.short_name)}</p6><p7>{escape(payer.last_name.upper())}</p7>"
        f"<p8>{escape(payer.first_name.upper())}</p8><p9>{payer.born.isoformat()}</p9></II>"
        f"<III><p1>1</p1>{accident}</III>"
        f"<IV>{block_iv}</IV>"
        "<V><p1>0.00</p1><p3>0.00</p3><p4>0.00</p4><p5>0.00</p5></V>"
        f"<VI><p1>0.00</p1><p2>{health}</p2><p3>0.00</p3><p4>0.00</p4><p5>{health}</p5><p6>0.00</p6>"
        f"<p7>{health}</p7></VI>"
        f"<VII><p1>{funds}</p1><p2>0.00</p2><p3>{funds}</p3></VII>"
        "<VIII><p1>0</p1><p2>0</p2><p3>0.00</p3></VIII>"
        f"<IX><p1>0.00</p1><p2>{_amount(declared.total)}</p2></IX>"
        f"<X><p1><p1>{title}</p1><p2>{pension_right}</p2><p3>{disability_degree}</p3></p1>"
        f"<p2>{_amount(declared.base)}</p2><p3>{_amount(declared.sickness_base)}</p3>"
        f"<p4>{_amount(declared.base)}</p4><p5>{_amount(declared.health_base)}</p5></X>"
        f"<XI><p12>true</p12><p13>{_amount(declared.revenue)}</p13><p16>{_amount(declared.health_base)}</p16>"
        f"<p17>{health}</p17></XI>"
        f"{declared.settles}"
        f"<XIII><p1>{declared.filed_on.isoformat()}</p1></XIII>"
        "</ZUSDRA>"
    )


def _amount(value: decimal.Decimal) -> str:
    """An amount as KEDU writes one: to the grosz, a dot before it, no grouping."""
    return f"{value.quantize(GROSZ):f}"
