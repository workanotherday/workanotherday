"""The DRAs of a KEDU file exported from ePłatnik, recorded for the months before the first month
in Work Another Day and compared with what is worked out here (the joining mid-year wizard's Check
DRAs).

A month handled elsewhere filed its DRA elsewhere, and what is kept of it is the składka zdrowotna
it declared (`ContributionDeclaration.health`), which the annual settlement takes off (art. 81
ust. 2j ustawy o świadczeniach) and the month's składki payment is divided by. The month's page
takes it by hand, a month at a time. ePłatnik's Dokumenty w ZUS holds ZUS's own copy of each DRA
filed, from any software, and exports a group of them to one KEDU file, which this reads.

KEDU 5.5, 5.6 and 5.7 are read, each checked against the schema ZUS published for it. ePłatnik
exports a document in the version it was made in or a later one, and its help page lists 5.5 as
the latest it writes. The blocks read here, I, II, IX, XI and XIII, are the same in all three: 5.6
changed ZUS RPA alone, and 5.7 blok XII, the annual settlement, whose fields are read by version.

What is read of each DRA:

- the month and the declaration's number (blok I, p2): 01 for the first, a higher one for each
  correction, which replaces the DRA before it whole, so the highest number of a month stands;
- the payer's NIP (blok II), which has to be the seller's where it is given;
- the total to transfer (blok IX, p2);
- the ryczałt składka zdrowotna (blok XI, p17), on a DRA declaring ryczałt (p12);
- on such a DRA, the przychód its band was read off (p13): the sum from 1 January to the end of the
  month, as ZUS's guide to the DRA says of the field, less the social contributions paid by then
  (art. 81 ust. 2g ustawy o świadczeniach). It is not read where the payer chose the year before's
  przychód instead (ust. 2h, p14), which p15 states and the guide leaves p13 empty beside;
- on April's DRA, the year before's settlement (blok XII): its year (p1) and the total to pay on it
  (p26 in 5.5 and 5.6, p28 in 5.7, after 5.7 added a field to each form of taxation), which ZUS's
  guide to the DRA says is added to blok IX too;
- the day ZUS received it (blok I, p3, which ZUS fills in), or else the day the form was filled
  in (blok XIII), the only date a DRA states of itself.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import re
from typing import Final

from django.db import transaction
from django.db.models import F
from lxml import etree

from wad import contributions, dra, joining, obligations, schema, turns
from wad.calendar_utils import today_in_poland
from wad.models import ContributionDeclaration, ContributionPayment, Seller

# Each KEDU version read, by its namespace: the stored copy of its schema, and its name.
SCHEMAS: Final = {
    "http://www.zus.pl/2022/KEDU_5_5": ("kedu_5_5.xsd", "KEDU 5.5"),
    "http://www.zus.pl/2024/KEDU_5_6": ("kedu_5_6.xsd", "KEDU 5.6"),
    dra.NAMESPACE: (dra.SCHEMA, dra.WHAT),
}

# The field of blok XII stating what is to be paid on the settlement, in all, by version: 5.7 added
# a field to each form of taxation before it.
SETTLEMENT_DUE: Final = {
    "http://www.zus.pl/2022/KEDU_5_5": "p26",
    "http://www.zus.pl/2024/KEDU_5_6": "p26",
    dra.NAMESPACE: "p28",
}

ZERO: Final = decimal.Decimal(0)

# Why a file is not read at all: not a KEDU, or one older than 5.5, whose DRA has other blocks.
CHOOSE: Final = "Choose a KEDU file exported from ePłatnik."
OLDER: Final = "Export the DRAs as KEDU 5.5 or later."


class ImportRefusedError(Exception):
    """Raised when a file cannot be imported, saying why. Nothing is recorded."""


@dataclasses.dataclass(frozen=True)
class Filed:
    """One DRA of the file, as far as it is read."""

    month: datetime.date
    number: int
    nip: str
    # The ryczałt składka zdrowotna, or nothing on a DRA declaring another form of taxation or
    # leaving the figure out.
    health: decimal.Decimal | None
    # The przychód since 1 January the DRA states for its band, or nothing where it states none or
    # the band is set by the year before's.
    revenue: decimal.Decimal | None
    dated: datetime.date | None
    # What the payer is to transfer, or nothing where the DRA leaves it out.
    total: decimal.Decimal | None
    # On a DRA settling the year before its own, April's, what is to be paid on the settlement:
    # nothing to pay, where it ended in a refund or level, is zero. Nothing on any other DRA.
    settlement: decimal.Decimal | None

    @property
    def own_total(self) -> decimal.Decimal | None:
        """What the DRA states its own month's składki come to: the total to transfer, less what
        April's adds to it for the settlement, as ZUS's guide to the DRA says."""
        if self.total is None:
            return None

        return self.total - (self.settlement or ZERO)


@dataclasses.dataclass(frozen=True)
class Imported:
    """What an import recorded, and what of the file it left."""

    # The year of the months it filled: the first month's year as the import read it.
    year: int
    # DRAs whose składka zdrowotna was taken: kept for a month handled elsewhere, or dividing
    # December of the year before's składki.
    recorded: int
    # DRAs replaced by a correction in the file, and those of months neither handled elsewhere
    # nor December of the year before: kept here, before the business started, or in another year.
    left_out: int
    # Months handled elsewhere whose DRA states no ryczałt składka zdrowotna.
    no_health: tuple[datetime.date, ...]
    # Months handled elsewhere whose DRA's figure is not kept: it differs from the one kept, the
    # month's składki are recorded, split by that one, and its social contributions to split them
    # again with can't be worked out.
    unsplit: tuple[datetime.date, ...]
    # December of the year before, where its DRA is read but nothing is taken from it: no
    # składki recorded for it, or no ryczałt figure or social contributions to divide them by.
    december_unrecorded: datetime.date | None
    # The latest DRA of each month read, in the order of the months: what Check DRAs compares.
    read: tuple[Filed, ...]
    # The seller as the import read it, under the write lock: its first month is the one the
    # months read were taken for.
    seller: Seller


def import_dras(seller: Seller, xml: bytes) -> Imported:
    """Record the DRAs of a KEDU file for the months handled elsewhere: the składka zdrowotna each
    declared, and the day ZUS received it where the month has none.

    A figure already entered is replaced by the file's, which is ZUS's copy, and where it differs
    the month's składki recorded are divided again by it, each payment keeping its total
    (`obligations.resplit`). December of the year before, whose składki its Overview records and
    which keeps no figure, has its payment divided again the same way. A month whose składki are
    recorded but whose social contributions can't be worked out keeps its figure, there being
    nothing to divide them again with, and is named. A month kept here records and
    corrects its DRA on its page, and is left out. Only the first month's year has months handled
    elsewhere. Earlier revenue's check is taken back where a DRA declared another przychód than its
    entries come to, which the check passed did not show.

    Raises ImportRefusedError saying what is wrong with the file, recording nothing.
    """
    try:
        read = turns.read(_read, xml)
    except turns.BusyError as error:
        raise ImportRefusedError(str(error)) from error

    recorded = 0
    no_health = []
    unsplit = []
    taken = []
    december_unrecorded = None
    year = 0
    # Read and written in one transaction, which takes the write lock as it begins, as the month
    # page's DRA step does, so a payment recorded or a first month moved meanwhile is seen.
    with transaction.atomic():
        # Raises Seller.DoesNotExist for a seller deleted meanwhile.
        seller = Seller.objects.get(pk=seller.pk)
        _check_payer(seller, read)
        year = seller.taxes_from.year if seller.taxes_from else 0

        checked = bool(seller.joining_revenue_checked)
        gaps = joining.revenue_gaps(seller) if checked else set()
        months = _elsewhere(seller)
        december = _december_before(seller)
        for each in _latest(read):
            month = months.get(each.month)
            if each.month == december:
                taken.append(each)
                if each.health is not None and _resplit_december(seller, each.month, each.health):
                    recorded += 1
                else:
                    december_unrecorded = each.month
            elif month is not None:
                taken.append(each)
                if each.health is None:
                    no_health.append(each.month)
                    _keep_revenue(seller, each)
                elif month.social is None and month.health_declared != each.health and month.contributions_paid_on:
                    unsplit.append(each.month)
                    _keep_revenue(seller, each)
                else:
                    _record(seller, month, each, each.health)
                    recorded += 1

        if checked and joining.revenue_gaps(seller) - gaps:
            joining.check_revenue(seller, "")

    if not taken:
        message = "No DRA in the file is for a month before your first month in Work Another Day."
        raise ImportRefusedError(message)

    return Imported(
        year=year,
        recorded=recorded,
        left_out=len(read) - len(taken),
        no_health=tuple(no_health),
        unsplit=tuple(unsplit),
        december_unrecorded=december_unrecorded,
        read=tuple(taken),
        seller=seller,
    )


def _read(xml: bytes) -> list[Filed]:
    """Every DRA of the file, once the file is known to be a KEDU its version's schema takes.

    Read without comments and processing instructions, which can part an element's text without
    changing the value the schema checks, and refusing a document type, which could declare
    entities to the same effect. A DRA is read where the schema puts one: at the top, or in a
    zestaw, a set of documents.
    """
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True, remove_pis=True
    )
    try:
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as error:
        raise ImportRefusedError(CHOOSE) from error

    name = etree.QName(root)
    if name.localname != "KEDU" or root.getroottree().docinfo.doctype:
        raise ImportRefusedError(CHOOSE)

    if name.namespace not in SCHEMAS:
        raise ImportRefusedError(OLDER)

    stored, what = SCHEMAS[name.namespace]
    if not schema.conforms(xml, name=stored):
        message = f"The file is not a valid {what} file."
        raise ImportRefusedError(message)

    # Only where the schema declares a DRA: a signature's Object may hold any element at all.
    within = {"k": name.namespace}
    found = [*root.iterfind("k:ZUSDRA", within), *root.iterfind("k:zestaw/k:ZUSDRA", within)]
    read = [_filed(document, name.namespace) for document in found]
    if not read:
        message = "The file has no DRA."
        raise ImportRefusedError(message)

    return read


def _filed(document: etree._Element, namespace: str) -> Filed:
    """A ZUSDRA as far as it is read. The schema has checked every field's form already, and
    requires blok I and its identifier."""

    def text(path: str) -> str:
        return (document.findtext(path, default="", namespaces={"k": namespace}) or "").strip()

    ryczalt = text("k:XI/k:p12") in ("true", "1")
    by_year_before = text("k:XI/k:p14") in ("true", "1")
    revenue = text("k:XI/k:p13")
    health = text("k:XI/k:p17")
    total = text("k:IX/k:p2")
    month = _month(text("k:I/k:p2/k:p2"))

    return Filed(
        month=month,
        number=int(text("k:I/k:p2/k:p1")),
        nip=text("k:II/k:p1"),
        health=decimal.Decimal(health) if ryczalt and health else None,
        revenue=decimal.Decimal(revenue) if ryczalt and revenue and not by_year_before else None,
        # The day ZUS received it where it states one, whether or not that can be kept.
        dated=_day(text("k:I/k:p3") or text("k:XIII/k:p1")),
        total=decimal.Decimal(total) if total else None,
        settlement=_settlement(text("k:XII/k:p1"), text(f"k:XII/k:{SETTLEMENT_DUE[namespace]}"), month),
    )


def _settlement(settles: str, due: str, month: datetime.date) -> decimal.Decimal | None:
    """What April's DRA's blok XII says is to be paid on the settlement of the year before the DRA's
    own, zero where it states nothing to pay, or nothing where the block settles no such year or
    the DRA is another month's, which carries no settlement (`dra.settles`)."""
    found = YEAR.fullmatch(settles)
    if month.month != obligations.APRIL or found is None or int(found[1]) != month.year - 1:
        return None

    return decimal.Decimal(due) if due else ZERO


# The forms of xs:gYear, xs:gYearMonth and xs:date read: a four-digit year, and no more than a
# time zone after them, which says nothing of the day. A year of five digits, which the schema
# takes, is no DRA's.
YEAR: Final = re.compile(r"(\d{4})(?:Z|[+-]\d{2}:\d{2})?")
MONTH: Final = re.compile(r"(\d{4})-(\d{2})(?:Z|[+-]\d{2}:\d{2})?")
DAY: Final = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:Z|[+-]\d{2}:\d{2})?")


def _month(written: str) -> datetime.date:
    """The first of the month a DRA declares, refusing a year of more than four digits."""
    found = MONTH.fullmatch(written)
    if found is None:
        raise ImportRefusedError(CHOOSE)

    return datetime.date(int(found[1]), int(found[2]), 1)


def _day(written: str) -> datetime.date | None:
    """A date a DRA states, or nothing where it states none or one of more than four digits."""
    found = DAY.fullmatch(written)

    return datetime.date(int(found[1]), int(found[2]), int(found[3])) if found else None


def _check_payer(seller: Seller, read: list[Filed]) -> None:
    """Refuse a file with a DRA naming another NIP. One naming none is read: ePłatnik exports only
    the documents of the account it runs in, and the PESEL is not read, being kept for the DRA
    file alone."""
    for each in read:
        if each.nip and each.nip != seller.nip:
            message = f"The file is for NIP {each.nip}, not yours ({seller.nip})."
            raise ImportRefusedError(message)


def _latest(read: list[Filed]) -> list[Filed]:
    """Each month's DRA with the highest number, in the order of the months: a correction
    replaces the DRA before it whole."""
    latest: dict[datetime.date, Filed] = {}
    for each in read:
        if each.month not in latest or each.number > latest[each.month].number:
            latest[each.month] = each

    return sorted(latest.values(), key=lambda each: each.month)


def _elsewhere(seller: Seller) -> dict[datetime.date, obligations.Month]:
    """The months handled elsewhere, by their first day: those of the first month's year before
    it, the only year that has any."""
    kept_from = seller.taxes_from
    if kept_from is None:
        return {}

    schedule = obligations.schedule(seller, kept_from.year, set())

    return {month.date: month for month in schedule.months if month.handled_elsewhere}


def _december_before(seller: Seller) -> datetime.date | None:
    """December of the year before the first month's year, where the business ran in that year:
    its składki are paid in the first month's year and recorded on that year's Overview."""
    kept_from = seller.taxes_from
    if kept_from is None or not obligations.is_year_before(seller, kept_from.year - 1):
        return None

    return datetime.date(kept_from.year - 1, obligations.DECEMBER, 1)


def _record(seller: Seller, month: obligations.Month, filed: Filed, health: decimal.Decimal) -> None:
    """Keep a DRA's figure for its month, and the day ZUS received it where the month has none and
    the day is one a DRA for it could have been filed on. A figure other than the one kept divides
    the month's składki recorded again; the same figure leaves them as they were divided, so a
    setting changed since moves no deduction."""
    declaration, _ = ContributionDeclaration.objects.get_or_create(seller=seller, month=month.date)
    declaration.health = health
    declaration.worked_out = False
    declaration.revenue = filed.revenue
    if declaration.filed_on is None and filed.dated and month.declarable_from <= filed.dated <= today_in_poland():
        declaration.filed_on = filed.dated

    declaration.save(update_fields=["health", "worked_out", "revenue", "filed_on"])

    if month.social is not None and month.health_declared != health:
        obligations.resplit(seller, month.date, month.social, health)


def _keep_revenue(seller: Seller, filed: Filed) -> None:
    """Keep the przychód a DRA stated where its składka zdrowotna is not taken: the DRA read is the
    one that stands. One stating none only clears an earlier one's, and the record with it where it
    held nothing else."""
    declarations = ContributionDeclaration.objects
    if filed.revenue is None:
        kept = declarations.filter(seller=seller, month=filed.month)
        kept.update(revenue=None)
        kept.filter(health=None, filed_on=None).delete()
    else:
        declarations.update_or_create(seller=seller, month=filed.month, defaults={"revenue": filed.revenue})


def _resplit_december(seller: Seller, december: datetime.date, health: decimal.Decimal) -> bool:
    """Divide December of the year before's składki again by its DRA's figure, as its Overview
    divided them by the figure typed there, saying whether there were any to divide. December under
    wakacje składkowe, which its Overview records with the payment, owed no social contributions,
    so its payment is all health, whether or not the year's bases are known. One whose
    health part is that figure already, as of a whole DRA imported again, is left as it was."""
    paid = ContributionPayment.objects.filter(seller=seller, covers=december)
    if not paid.exists():
        return False

    if seller.contribution_holidays.filter(month=december).exists():
        paid.update(social=ZERO, funds=ZERO, health=F("social") + F("funds") + F("health"))
        return True

    owed = contributions.social(seller, december.year, december.month)
    if owed is None:
        return False

    if sum(payment.health for payment in paid) == health:
        return True

    obligations.resplit(seller, december, owed, health)

    return True
