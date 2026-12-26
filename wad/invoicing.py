from __future__ import annotations

import decimal
import logging
import re
from typing import TYPE_CHECKING, NamedTuple

from django.db import transaction
from django.db.models import prefetch_related_objects

from wad import addons, nbp
from wad.calendar_utils import today_in_poland
from wad.countries import EU_COUNTRY_CODES
from wad.ksef import fa3
from wad.ksef.invoice import (
    CONSTRUCTION_REFUSAL,
    PRIVATE_BUYER_REFUSAL,
    UNKNOWN_VAT_REFUSAL,
    Buyer,
    Correction,
    Invoice,
    InvoiceLine,
    Payment,
    Seller,
    UnsupportedSaleError,
    VatTreatment,
    tax_treatment,
)
from wad.models import POLAND, RegisterEntry
from wad.models import Buyer as BuyerRecord
from wad.models import Invoice as InvoiceRecord
from wad.models import InvoiceLine as LineRecord
from wad.models import Seller as SellerRecord

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable, Iterable, Sequence

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from wad.models import Contract

logger = logging.getLogger(__name__)

SERIES = "{year}{month:02d}"
NUMBER = "{series}-{sequence}"
# A correction says so in its number. Nothing requires that - art. 106e asks only that the
# number identify the invoice - but the number is what both parties refer to the document by,
# and one that reads like an ordinary invoice for the month is a document neither of them can
# tell apart from the one it corrects.
CORRECTION_NUMBER = "{series}-KOR-{sequence}"
SEQUENCE_PATTERN = re.compile(r"-(\d+)$")
NUMBERING_ATTEMPTS = 5

# ISO 13616: a country code, two check digits, then the account number in that country's own
# format. The shortest IBAN in use is 15 characters and the longest 34.
IBAN_PATTERN = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}")
ALPHANUMERIC_BASE = 36
IBAN_MODULUS = 97
IBAN_REMAINDER = 1
# Written in fours from the country code on, the print form ISO 13616 gives an IBAN and the
# one a bank statement shows it in.
IBAN_GROUP = 4


class InvoiceInputError(Exception):
    """Raised when submitted invoice details cannot become a valid structured invoice."""


class NumberTakenError(InvoiceInputError):
    """Raised when a draft is saved under a number another invoice of its owner has."""


class PaymentDateError(InvoiceInputError):
    """Raised for a day an invoice cannot have been paid on: what to enter instead."""


def next_number(user: User, period: datetime.date, *, correction: bool = False) -> str:
    """Work out the next invoice number for a user, in the series for a month.

    The series runs across all of one user's contracts, because art. 106e requires the
    number to identify the invoice unambiguously for whoever issued it. A per-contract
    series lets two contracts mint the same number.

    Numbers already taken are read rather than counted, so deleting a draft does not hand
    its number to the next invoice and leave two invoices numbered alike. The numbers of the
    register's entries kept elsewhere are taken too, being invoices the seller issued before
    (`number_taken`).

    A correction takes the next number in the same series rather than one of its own, so the
    two counters cannot hand out the same number and a month's documents sort together. Its
    month is the month of the invoice it corrects, not the month it is issued in.
    """
    series = SERIES.format(year=period.year, month=period.month)
    taken = [
        *InvoiceRecord.objects.filter(user=user, number__startswith=f"{series}-").values_list("number", flat=True),
        *RegisterEntry.objects.filter(seller__user=user, document__startswith=f"{series}-").values_list(
            "document", flat=True
        ),
    ]

    used = {int(match.group(1)) for number in taken if (match := SEQUENCE_PATTERN.search(number))}
    template = CORRECTION_NUMBER if correction else NUMBER

    return template.format(series=series, sequence=max(used, default=0) + 1)


def number_taken(user: User, number: str, *, invoice: InvoiceRecord | None = None) -> bool:
    """Whether an invoice of the user's other than `invoice`, or an entry of its register kept
    elsewhere, already carries this number.

    Art. 106e ust. 1 pkt 2 of the VAT act wants a number identifying the invoice for whoever
    issued it, and KSeF refuses one it holds already (error 440). An invoice issued in another
    tool before the first month in Work Another Day may be in KSeF too, so its register entry's
    number is as taken as an invoice's.
    """
    invoices = InvoiceRecord.objects.filter(user=user, number=number)
    if invoice is not None:
        invoices = invoices.exclude(pk=invoice.pk)

    return invoices.exists() or RegisterEntry.objects.filter(seller__user=user, document=number).exists()


def sale_refusal(sale: Contract | InvoiceRecord) -> str:
    """Why no invoice of this contract, or this one, can be issued here whatever is added to it.
    Empty when it can be.

    An invoice is refused for its construction too, which a contract has only in the months its seller
    charges VAT (`Contract.has_taxed_construction`). A correction isn't: it belongs with the invoice issued
    here."""
    if sale.to_private_person:
        return PRIVATE_BUYER_REFUSAL

    construction = isinstance(sale, InvoiceRecord) and not sale.is_correction and sale.has_taxed_construction

    return CONSTRUCTION_REFUSAL if construction else ""


def party_snapshot(seller: SellerRecord, buyer: BuyerRecord) -> dict[str, object]:
    """Copy the parties onto the invoice as they stand right now."""
    return _seller_snapshot(seller) | _buyer_snapshot(buyer)


def vat_treatment(record: InvoiceRecord) -> str:
    """How this invoice is treated for VAT, one of `VatTreatment`, from its own copy of the parties and
    its seller's VAT registration as stored now. Empty for a seller outside Poland and for a private
    person.

    A sale in Poland is taxed from the day the seller is registered on, and exempt before it (art. 113
    of the VAT act), by the day its period ends, when its VAT falls due (art. 19a ust. 3). A correction
    is not asked about: it takes the treatment of the document it corrects, whatever the seller is now.
    """
    if record.seller_country != POLAND or record.to_private_person:
        return ""
    if not record.domestic:
        return tax_treatment(record.buyer_country)

    taxed = SellerRecord.objects.get(pk=record.seller_id).charges_vat_on(record.period_end)

    return VatTreatment.STANDARD if taxed else VatTreatment.EXEMPT


def exemption_basis(record: InvoiceRecord) -> str:
    """The provision this invoice's sale is exempt from VAT under, which it states (art. 106e ust. 1
    pkt 19 of the VAT act). Empty where it is not exempt, and while the day the business started, which
    it follows from, is not known.

    Art. 113 ust. 9 for a sale in the year the business started, unless that was on 1 January: it is
    for a taxpayer starting during the year. Ust. 1 otherwise. A correction restates the provision of the
    document it corrects, as it does its treatment, whatever day the seller names now.
    """
    if record.vat_treatment != VatTreatment.EXEMPT:
        return ""

    if record.corrects is not None:
        corrected = record.corrects
        return fa3.exemption_basis(bytes(corrected.xml)) if corrected.xml else exemption_basis(corrected)

    started = record.seller.business_started_on if record.seller else None
    if started is None:
        return ""

    first_year = started.year == record.period_end.year and (started.month, started.day) != (1, 1)

    return f"art. 113 ust. {9 if first_year else 1} ustawy o VAT"


def states_old_basis(record: InvoiceRecord) -> bool:
    """Whether an exempt invoice's frozen XML states another provision than it is exempt under now, the
    seller's start date having changed since."""
    return (
        record.vat_treatment == VatTreatment.EXEMPT
        and bool(record.xml)
        and fa3.exemption_basis(bytes(record.xml)) != exemption_basis(record)
    )


class Missing(NamedTuple):
    """A detail an invoice lacks before it can be issued: one of a party's, or one of its own."""

    # "seller", "buyer", or "invoice" for what its own form holds.
    party: str
    detail: str

    def __str__(self) -> str:
        return f"the {self.party}'s {self.detail}"


# Whether the buyer is a business or a private person: chosen rather than added, and named in full,
# as "type" says nothing away from the buyer's form.
BUYER_TYPE = Missing("buyer", "type")


def missing_sentence(missing: Sequence[Missing], unfinished: str = "") -> str:
    """What is missing, a sentence for each that lacks something: "The seller has no NIP or KSeF token."

    Then the buyer's type, where it was never chosen, and what a draft's lines lack, as
    `unfinished_lines` says it.
    """
    sentences = []
    for party in ("seller", "buyer", "invoice"):
        details = [each.detail for each in missing if each.party == party and each != BUYER_TYPE]
        if details:
            sentences.append(f"The {party} has no {_either(details)}.")
    if BUYER_TYPE in missing:
        sentences.append("Choose whether the buyer is a business or a private person.")

    return " ".join([*sentences, unfinished] if unfinished else sentences)


def _either(details: Sequence[str]) -> str:
    """Details named in a sentence saying there is none of them: "NIP or KSeF token"."""
    return f"{', '.join(details[:-1])} or {details[-1]}" if len(details) > 1 else details[0]


def missing_for_issue(
    parties: dict[str, object], token: bytes, *, correction: bool = False, start_date_missing: bool = False
) -> list[Missing]:
    """What an invoice still needs before it can be issued. Empty when it needs nothing.

    Asked of the parties as `party_snapshot` copies them onto an invoice. An invoice states both
    parties' addresses, and a Polish seller's NIP. A Polish seller's goes to KSeF with the seller's
    token, unless its buyer is a private person, so a buyer abroad without a tax number has to be
    said to be one or a business. The token waits for that answer, as an invoice to a private person
    needs none. A business in Poland is identified by its NIP, one elsewhere in the EU by its VAT
    number, and one outside it may have none. Each is named, being something its owner can go and add.

    `start_date_missing` is whether an exempt sale lacks the day the business started, which the
    provision it states follows from (`exemption_basis`), and its limit (`vat_exemption.year`).

    A correction is not held to the VAT number: it restates the buyer of the invoice it corrects,
    which may have been issued without one.
    """
    polish = parties["seller_country"] == POLAND
    business = parties["buyer_is_business"]
    domestic = polish and parties["buyer_country"] == POLAND
    unidentified = polish and not domestic and not parties["buyer_tax_id"]
    in_eu = parties["buyer_country"] in EU_COUNTRY_CODES
    to_ksef = polish and (bool(parties["buyer_tax_id"]) or business is True)
    needed = (
        (Missing("seller", "address"), not parties["seller_address"]),
        (Missing("buyer", "address"), not parties["buyer_address"]),
        (Missing("seller", "NIP"), polish and not parties["seller_nip"]),
        (Missing("seller", "business start date"), start_date_missing),
        (Missing("seller", "KSeF token"), to_ksef and not token),
        (Missing("buyer", "NIP"), domestic and business is not False and not parties["buyer_tax_id"]),
        (BUYER_TYPE, unidentified and business is None),
        (Missing("buyer", "VAT number"), unidentified and business is True and in_eu and not correction),
    )

    return [detail for detail, missing in needed if missing]


def contract_missing(contract: Contract, ends: datetime.date) -> list[Missing]:
    """What an invoice for this contract's period ending on `ends` would lack, its parties standing as
    they are now."""
    exempt = contract.domestic and not contract.seller.charges_vat_on(ends)

    return missing_for_issue(
        party_snapshot(contract.seller, contract.buyer),
        bytes(contract.seller.ksef_token_sealed),
        start_date_missing=exempt and contract.seller.business_started_on is None,
    )


def invoice_missing(record: InvoiceRecord) -> list[Missing]:
    """What this stored draft lacks before it can be issued.

    Asked of the invoice's own copy of the parties, which is what it states and what its XML is
    rendered from, and of its own seller's token, which a send authenticates with. Saving a party
    copies it onto its drafts (`refresh_drafts`), so a detail added to one reaches them as it is
    saved.
    """
    copied = (
        "seller_address",
        "buyer_address",
        "seller_country",
        "seller_nip",
        "buyer_country",
        "buyer_tax_id",
        "buyer_is_business",
    )

    return missing_for_issue(
        {field: getattr(record, field) for field in copied},
        bytes(record.seller.ksef_token_sealed) if record.seller else b"",
        correction=record.is_correction,
        start_date_missing=record.vat_treatment == VatTreatment.EXEMPT and not exemption_basis(record),
    )


def draft_missing(record: InvoiceRecord) -> list[Missing]:
    """What a draft lacks before it can be issued: its parties' details, then its own."""
    return invoice_missing(record) + payment_missing(record)


def payment_missing(record: InvoiceRecord) -> list[Missing]:
    """What this draft's own payment details lack before it can be issued. Empty when nothing.

    A draft is drawn up from the contract's last invoice, and the first one has none to take the
    account from, so it can stand without one until its form is filled in. Issued without one, it
    names nowhere to pay.

    A correction is held to nothing here: it states the account of the invoice it corrects, which
    its form cannot change, so one corrected without an account is corrected as it was issued.
    """
    if record.is_correction:
        return []

    needed = (
        (Missing("invoice", "account holder"), not record.account_holder),
        (Missing("invoice", "IBAN"), not record.iban),
    )

    return [detail for detail, missing in needed if missing]


def unfinished_lines(record: InvoiceRecord) -> str:
    """Name this draft's lines without a description, or with a price or a quantity of 0, which hold
    it back from being issued. Empty when none is.

    A contract's first invoice starts with a line without a description. A line carried over from the
    contract's last invoice starts at a price of 0 when the currency changed since, and the month's
    own line does when the contract has no rate. The month's own line starts at a quantity of 0 when
    nothing was worked in it. Issued, the 0 is charged, and a send to KSeF cannot be taken back, so
    the draft waits until each is filled in or removed. An FA(3) invoice cannot state a quantity of 0
    at all.

    A correction is held to nothing here: bringing a line down to 0 is one of the things a
    correction is for, and its lines start from the corrected invoice's figures, never from 0.
    """
    if record.is_correction:
        return ""

    lines = record.lines.all()
    described = [line for line in lines if line.description]
    sentences = (
        *(_undescribed(line) for line in lines if not line.description),
        _named_at_zero([line.description for line in described if not line.unit_net_price], "price"),
        _named_at_zero([line.description for line in described if not line.quantity], "quantity"),
    )

    return " ".join(sentence for sentence in sentences if sentence)


def _undescribed(line: LineRecord) -> str:
    """The sentence saying what a line without a description lacks, by its number, a figure of 0 with it."""
    figures = (("quantity", line.quantity), ("price", line.unit_net_price))

    return f"Line {line.position} has no {_either(['description', *(name for name, value in figures if not value)])}."


def _named_at_zero(descriptions: list[str], figure: str) -> str:
    """The sentence naming the lines whose price or quantity is 0. Empty when there are none."""
    named = [f'"{description}"' for description in descriptions]
    if not named:
        return ""

    if len(named) == 1:
        return f"The line {named[0]} has a {figure} of 0."

    return f"The lines {', '.join(named[:-1])} and {named[-1]} have a {figure} of 0."


def _seller_snapshot(seller: SellerRecord) -> dict[str, object]:
    return {
        "seller_name": seller.name,
        "seller_address": seller.address,
        "seller_nip": seller.nip,
        "seller_country": seller.country,
        "seller_tax_ids": seller.tax_ids,
    }


def _buyer_snapshot(buyer: BuyerRecord) -> dict[str, object]:
    return {
        "buyer_name": buyer.name,
        "buyer_address": buyer.address,
        "buyer_country": buyer.country,
        "buyer_tax_id": buyer.tax_id,
        "buyer_tax_ids": buyer.tax_ids,
        "buyer_is_business": buyer.business,
    }


def restated_business(corrected: InvoiceRecord) -> bool | None:
    """Whether a correction of `corrected` bills a business: what that invoice says, or what its
    buyer says now where the invoice was issued without a tax number before that was asked."""
    if corrected.buyer_tax_id or corrected.buyer_is_business is not None or corrected.buyer is None:
        return corrected.buyer_is_business

    return corrected.buyer.business


def correction_refusal(corrected: InvoiceRecord) -> str:
    """Why no correction of `corrected`, issued by a seller in Poland, can be issued here: it bills
    the same buyer. Empty when one can be."""
    if restated_business(corrected) is False:
        return PRIVATE_BUYER_REFUSAL

    return UNKNOWN_VAT_REFUSAL if corrected.domestic and not corrected.vat_treatment else ""


def refresh_drafts(party: SellerRecord | BuyerRecord) -> list[InvoiceRecord]:
    """Copy a party, as just saved, onto the drafts that name it.

    A draft states its parties as they are now, so a detail added to one reaches it without the
    draft being saved again. Everything that reads the parties of a stored invoice - its page, its
    PDF, its FA(3) XML, whether it goes to KSeF, the refusals to issue it - reads the copy, so
    refreshing the copy is all it takes.

    A draft whose FA(3) bytes are frozen keeps its copy, as does everything past a draft. Its
    bytes were rendered from that copy, and a send or a rehearsal goes out with them; saving the
    draft again is what discards them and copies the parties afresh. A buyer said to be a private
    person does the same, as the bytes name the business it was, and nothing can be issued to it here.
    So does a change of its VAT treatment, or of the provision it is exempt under, which the bytes state
    (`_refresh_treatments`).
    A correction keeps the parties of the document it corrects, which is what it restates.

    Whether a buyer without a tax number is a business reaches all of these drafts, as it decides
    whether one can be sent and its bytes don't state it: only a correction of a document that says
    it already keeps its own (`restated_business`).

    The copy is written by one UPDATE conditional on there being no bytes, so a freeze cannot
    store bytes for a copy this has replaced: landing first, it leaves the freeze rendering to
    other bytes, which it refuses; landing after, it finds the bytes and leaves the draft alone.

    Each draft's VAT treatment then follows, a frozen one's included, as the seller's VAT registration is
    in no copy.

    Gives back the drafts whose seller moved country or whose VAT came or went, whose revenue is to
    be converted again once the caller's transaction is over, that asking NBP.
    """
    waiting = InvoiceRecord.objects.filter(state=InvoiceRecord.State.DRAFT)
    drafts = waiting.filter(corrects__isnull=True, xml_sha256="")

    if isinstance(party, BuyerRecord):
        drafts.filter(buyer=party).update(**_buyer_snapshot(party))
        if party.business is False:
            waiting.filter(buyer=party, corrects__isnull=True).exclude(buyer_tax_id="").update(
                **_buyer_snapshot(party), xml=None, xml_sha256="", frozen_at=None
            )
        waiting.filter(buyer=party, buyer_tax_id="", corrects__buyer_is_business__isnull=True).update(
            buyer_is_business=party.business
        )
        return _refresh_treatments(waiting.filter(buyer=party, corrects__isnull=True))

    drafts = drafts.filter(seller=party)
    moved = list(drafts.exclude(seller_country=party.country).values_list("pk", flat=True))
    drafts.update(**_seller_snapshot(party))
    taxed = _refresh_treatments(waiting.filter(seller=party, corrects__isnull=True))

    return list(InvoiceRecord.objects.filter(pk__in=[*moved, *(record.pk for record in taxed)]))


def _refresh_treatments(drafts: QuerySet[InvoiceRecord]) -> list[InvoiceRecord]:
    """Work out these drafts' VAT treatment again, and discard the frozen bytes of each it changes on,
    as they state the old one, and of each whose provision the seller's start date changed. The copies of
    the parties it kept for them are taken afresh, as saving it does.

    Gives back those whose VAT came or went, or whose seller is abroad by that fresh copy. Their PLN
    figures are cleared, so that one NBP can't be asked for now is converted when its page is opened, as
    any draft without them is.
    """
    taxed = []
    for record in drafts.select_related("seller", "buyer"):
        before = record.vat_treatment
        if vat_treatment(record) == before and not states_old_basis(record):
            continue

        parties = party_snapshot(record.seller, record.buyer)  # ty: ignore[invalid-argument-type]
        for name, value in parties.items():
            setattr(record, name, value)
        treatment = vat_treatment(record)

        fields = {**parties, "vat_treatment": treatment, "xml": None, "xml_sha256": "", "frozen_at": None}
        if VatTreatment.STANDARD in (treatment, before) or not record.converts_to_pln:
            fields |= {name: "" if name == "revenue_rate_table" else None for name in REVENUE_FIELDS}
            taxed.append(record)
        InvoiceRecord.objects.filter(pk=record.pk).update(**fields)
        record.refresh_from_db()

    return taxed


def refresh_draft_rates(contract: Contract) -> None:
    """Set a contract's ryczałt rate, as just saved, on its drafts, so none is issued at the old one.

    Not on a correction, which takes the rate of the document it corrects, nor on a draft that
    still names another seller than the contract does now, whose revenue the rate is not about.
    """
    InvoiceRecord.objects.filter(
        contract=contract, seller=contract.seller, state=InvoiceRecord.State.DRAFT, corrects__isnull=True
    ).update(**contract.rate_fields)


REVENUE_FIELDS = ("revenue_pln", "revenue_rate", "revenue_rate_table", "revenue_rate_date", "vat_pln")
PAYMENT_FIELDS = ("paid_on", "payment_pln", "payment_rate", "payment_rate_table", "payment_rate_date")


def record_revenue(record: InvoiceRecord, convert: Callable[..., nbp.Conversion | None] | None = None) -> None:
    """Freeze what this invoice's revenue, and its VAT, are worth in PLN.

    Art. 11a ust. 1 PIT converts it at the rate for the last working day before the revenue
    date, and the figure is frozen rather than recomputed on demand for the same reason the
    XML is: one invoice has one revenue, and deriving it twice is two chances to derive it
    differently.

    The five fields are the whole conversion or none of it, so an NBP that could not be
    reached leaves the invoice stored and the figure missing rather than half stated. Nothing
    is lost by that, because the conversion is a pure function of the net total, the VAT, the
    currency and the revenue date: a later attempt reaches the same answer.

    A seller established outside Poland has no PLN revenue for any provision to count, so a
    draft repointed at one loses the figure rather than keeping one that no longer describes
    it.

    NBP is asked outside any transaction, so another request may edit the invoice meanwhile.
    The figure is written only where the invoice still converts from what it was worked out
    from. Where it does not, the edit that moved it converts the new figures itself, and a
    figure written now would put this one's amount beside that one's lines.

    `convert` stands in for `converted` where many are converted at once (`fill_gaps`).
    """
    prefetch_related_objects([record], "lines")
    basis = _revenue_basis(record)
    conversion = _revenue_conversion(record, convert or converted) if record.converts_to_pln else None
    vat_pln = _vat_in_pln(record, conversion) if conversion else None

    with transaction.atomic():
        if _revenue_basis(InvoiceRecord.objects.get(pk=record.pk)) != basis:
            return

        record.revenue_pln = conversion.amount if conversion else None
        record.revenue_rate = conversion.rate if conversion else None
        record.revenue_rate_table = conversion.table if conversion else ""
        record.revenue_rate_date = conversion.effective_date if conversion else None
        record.vat_pln = vat_pln
        record.save(update_fields=REVENUE_FIELDS)


def _revenue_basis(record: InvoiceRecord) -> tuple[object, ...]:
    """What the PLN figures are worked out from: whether there are any, how much, in what, as of when."""
    return (
        record.converts_to_pln,
        record.net_total,
        record.vat_treatment,
        record.vat_total,
        record.currency,
        record.revenue_date,
    )


def _revenue_conversion(record: InvoiceRecord, convert: Callable[..., nbp.Conversion | None]) -> nbp.Conversion | None:
    """What this document's revenue comes to in PLN, or nothing where it cannot be established."""
    if record.is_correction:
        return _correction_conversion(record)

    return convert(record.net_total, record.currency, before=record.revenue_date)


def _correction_conversion(record: InvoiceRecord) -> nbp.Conversion | None:
    """A correction's difference in PLN, at the rate the document it corrects was converted at: what
    the invoice comes to after it, less what is already booked for the invoice.

    Not the difference converted on its own. Each rounded alone, an invoice cancelled in two
    corrections could leave 0.01 PLN of revenue behind.

    Not at a rate of its own, and not at the rate of the day the korekta was issued. What a
    correction states is a difference between two states of one invoice, so the two have to be
    converted alike for the difference to be the amount it says it is. A korekta unwinding an
    invoice in full is the case that shows it - the register has to come back to exactly where
    it would have been had neither document existed, and at any other rate a remainder in złote
    survives both of them. That holds whichever month art. 14 ust. 1m puts the figure in: the
    month it lands in is a question about the date, not about what the difference comes to.

    Nothing where a document it follows has no figure of its own, there being nothing for a
    difference to be a difference from.
    """
    corrected = record.corrects
    booked = _booked(record, "revenue_pln")
    if booked is None:
        return None

    if corrected is None or corrected.revenue_rate is None:
        # The corrected invoice was issued in PLN, so it was converted at no rate and neither
        # is the difference.
        return nbp.Conversion(amount=record.net_total - booked, rate=None, table="", effective_date=None)

    rate = nbp.Rate(corrected.revenue_rate, corrected.revenue_rate_table, corrected.revenue_rate_date)
    after = nbp.at_rate(record.net_total, rate)

    # One that moves no amount books none, though corrections converted each on its own may have
    # left what is booked a grosz off.
    return after._replace(amount=after.amount - booked if record.difference else decimal.Decimal(0))


def _vat_in_pln(record: InvoiceRecord, conversion: nbp.Conversion) -> decimal.Decimal | None:
    """The VAT of this document in PLN, at the rate its revenue was converted at: NBP's of the last
    working day before the VAT fell due (art. 31a ust. 1 of the VAT act), the day the revenue arose. A
    correction's is the VAT after it less what is booked, as its revenue is. Nothing where none is
    charged."""
    if record.vat_treatment != VatTreatment.STANDARD:
        return None

    booked = _booked(record, "vat_pln")
    if booked is None:
        return None

    vat = record.vat_total
    if conversion.rate is not None and conversion.effective_date is not None:
        vat = nbp.at_rate(vat, nbp.Rate(conversion.rate, conversion.table, conversion.effective_date)).amount

    return vat - booked


def _booked(record: InvoiceRecord, field: str) -> decimal.Decimal | None:
    """What the documents a correction follows come to in a PLN figure of theirs: 0 for an invoice, and
    nothing where one of them has no figure."""
    booked = decimal.Decimal(0)
    document = record.corrects
    while document is not None:
        figure = getattr(document, field)
        if figure is None:
            return None
        booked += figure
        document = document.corrects

    return booked


def record_ryczalt_rate(record: InvoiceRecord) -> None:
    """Give an invoice that states no ryczałt rate the one its contract carries.

    An invoice keeps the rate it was issued under, so a rate already on the row is never
    touched. A row with none is a gap rather than a decision: an invoice stored before its
    contract said anything about ryczałt has no rate, and without one it is absent from the
    register whatever its revenue says - and unlike a missing PLN figure, nothing reports it.

    Filled from the contract for the same reason the PLN figure is: the invoice is where both
    have to be, no screen can put them there, and an invoice already issued cannot be saved
    again to pick them up.

    A correction takes the rate of the document it corrects rather than the contract's. The
    rate follows the activity the revenue came from, and what a correction restates is the
    corrected invoice's activity whichever month art. 14 ust. 1m puts the figure in - so a
    contract moved onto another rate since must not restate it at the new one.
    """
    if record.ryczalt_rate is not None:
        return

    corrected = record.corrects
    if corrected is None:
        rate, rises = record.contract.taxed_at, record.contract.rate_rises
    else:
        rate, rises = corrected.ryczalt_rate, corrected.rate_rises
    if rate is None:
        return

    record.ryczalt_rate = rate
    record.rate_rises = rises
    record.save(update_fields=["ryczalt_rate", "rate_rises"])


def fill_gaps(records: Iterable[InvoiceRecord], year: int, *, payments: bool = True) -> None:
    """Give these invoices whatever the register needs of them and they can still be given.

    Called where the register is read rather than leaving it to somebody to open each invoice in
    turn. Nothing here needs a decision: the rate comes off the contract, and the figures, the
    revenue's and the payment's, come off a rate NBP published on a day that has already been.

    The rate costs nothing to fill and every year's is filled, because which years a taxpayer has
    is read off the rates: a year whose invoices carry none is a year no page can be opened at.

    A figure costs a request, so it is asked for where the answer can exist and the page asking
    needs it - the year being read, whose revenue dates have arrived. A year needs the revenue that
    arose in it, the payments whose exchange difference arises in it, and the revenue those are
    measured against. A VAT return states no payment, and leaves them out with `payments` off. NBP
    being out of reach stops the rest: unreachable for one invoice is unreachable for the next, and
    walking a whole history into the same timeout is how one page load holds the process for
    minutes. A currency and day it has no rate for is asked about once, and holds up only what needs
    that rate. What is left keeps its gap until the page is opened again.
    """
    today = today_in_poland()
    reachable = True
    unpublished: set[tuple[str, datetime.date]] = set()

    def convert(amount: decimal.Decimal, currency: str, *, before: datetime.date) -> nbp.Conversion | None:
        if (currency, before) in unpublished:
            return None

        try:
            return nbp.convert(amount, currency, before=before)
        except nbp.NoTablePublishedError:
            logger.warning("No NBP rate for %s before %s", currency, before, exc_info=True)
            unpublished.add((currency, before))
            return None

    # As they were stored: a correction takes its rate and its figure from the document it corrects,
    # which its number need not come after.
    for record in sorted(records, key=lambda record: record.created_at):
        if record.is_correction:
            # It takes no payment of its own (`unsettleable_reason`).
            if record.ryczalt_rate is not None and record.revenue_pln is not None:
                continue

            # Read again, that document having been filled since it was read (`ewidencja.gaps`).
            record.refresh_from_db(fields=["corrects"])

        record_ryczalt_rate(record)

        if not reachable or not record.converts_to_pln:
            continue

        difference_date = record.original.difference_date if payments else None
        difference_in_year = difference_date is not None and difference_date.year == year

        needed = difference_in_year or record.revenue_date.year == year
        try:
            if needed and record.revenue_pln is None:
                _fill_revenue(record, today, convert)

            if difference_in_year and not record.is_correction and record.payment_pln is None:
                convert_payment(record, convert)
        except nbp.RateUnavailableError:
            logger.warning("NBP could not be asked for the rates of invoice %s", record.pk, exc_info=True)
            reachable = False


def _fill_revenue(record: InvoiceRecord, today: datetime.date, convert: Callable[..., nbp.Conversion | None]) -> None:
    """Convert this document's revenue, after that of the documents it corrects, whichever year
    theirs arose in.

    Nothing is asked for revenue still to arise, which has no rate yet.
    """
    if record.original.revenue_date > today or record.revenue_date > today:
        return

    if record.corrects is not None and record.corrects.revenue_pln is None:
        _fill_revenue(record.corrects, today, convert)

    record_revenue(record, convert)


def unsettleable_reason(record: InvoiceRecord) -> str:
    """Why no payment can be recorded against this document. Empty when one can.

    Kept for issued invoices only. An invoice still open to change has not been sent to anybody,
    so there is nothing for a payment to be settling.

    A correction is not settled on its own: what is paid is the invoice as corrected, and the
    day the money lands is recorded against that invoice, whose amount the correction moved.
    """
    if not record.converts_to_pln:
        return "This invoice's revenue is not counted in PLN, so no rate applies to it."
    if not record.is_issued:
        return f"Invoice {record.number} {record.state_phrase}."
    if record.is_correction:
        return f"{record.number} corrects {record.original.number}, so record the payment against that invoice."

    return ""


def settle(record: InvoiceRecord, paid_on: datetime.date | None) -> None:
    """Record the day an invoice that takes a payment (`unsettleable_reason`) was paid, or clear it.

    A date entered wrongly has to be correctable, as it decides a figure that adjusts revenue, so
    one recorded can be moved or cleared. Raises PaymentDateError for a day the money cannot have
    landed on.
    """
    # A day still to come has no rate published for the working day before it, and no money
    # has landed on it either.
    if paid_on and paid_on > today_in_poland():
        message = "Enter a date up to today."
        raise PaymentDateError(message)

    # Nor before both the invoice and its revenue. An invoice issued on its month's last working day
    # can be paid before its revenue arises, and its exchange difference then waits for the revenue
    # (`Invoice.difference_date`).
    if paid_on and paid_on < record.payable_from:
        message = f"Enter a date from {record.payable_from:%-d %B %Y} to today."
        raise PaymentDateError(message)

    record_payment(record, paid_on)


def record_payment(record: InvoiceRecord, paid_on: datetime.date | None) -> None:
    """Record the day the money landed, and what the revenue was worth on it.

    Art. 24c ust. 4 PIT falls back to the NBP average from the last working day before the
    inflow. The fallback is used for every payment, which assumes the money arrives in an account in
    the invoice's currency, so no currency is bought or sold and there is no applied rate to use.

    Clearing the date clears the conversion with it, so the two can never disagree. For an
    invoice whose revenue is stated in PLN, which is the only invoice a payment date is kept
    for.

    The amount converted is what the invoice comes to after every correction issued against
    it, because that is what the buyer owes and, net of anything refunded, what they will have
    transferred. It is taken before VAT, which is no revenue and so has no exchange difference. A
    correction issued after a payment was recorded therefore moves this figure, which is why
    issuing one converts the payment again (`restate_payment`).

    Where NBP cannot be reached the date is recorded without the conversion, and the register
    names the invoice until it is filled in (`fill_gaps`).
    """
    _store_payment(record, paid_on, _payment_conversion(record, paid_on, converted))


def _payment_conversion(
    record: InvoiceRecord, paid_on: datetime.date | None, convert: Callable[..., nbp.Conversion | None]
) -> nbp.Conversion | None:
    """What the invoice, as corrected, was worth in PLN on the day it was paid; nothing for no day.

    The rate NBP gave for the day already recorded is the day's rate still, so NBP is not asked for
    it again, and being out of reach cannot lose it.
    """
    if paid_on is None:
        return None

    total = record.net_after_corrections
    if paid_on == record.paid_on and record.payment_rate is not None and record.payment_rate_date is not None:
        return nbp.at_rate(total, nbp.Rate(record.payment_rate, record.payment_rate_table, record.payment_rate_date))

    return convert(total, record.currency, before=paid_on)


def convert_payment(record: InvoiceRecord, convert: Callable[..., nbp.Conversion | None] | None = None) -> None:
    """Convert the payment recorded on this invoice again: one NBP could not be reached for when it
    was recorded, or one whose invoice a correction has moved since.

    Written only where the invoice still has the payment and the total it was worked out from, as
    `record_revenue` writes its figure, NBP being asked outside any transaction here too. Where no
    rate can be had, what is stored stays. `convert` is as `record_revenue` takes it.
    """
    basis = _payment_basis(record)
    conversion = _payment_conversion(record, record.paid_on, convert or converted)
    if conversion is None:
        return

    with transaction.atomic():
        if _payment_basis(InvoiceRecord.objects.get(pk=record.pk)) == basis:
            _store_payment(record, record.paid_on, conversion)


def _payment_basis(record: InvoiceRecord) -> tuple[object, ...]:
    """What a payment's PLN figure is worked out from: the day, and the revenue it settled."""
    return (record.paid_on, record.net_after_corrections)


def _store_payment(record: InvoiceRecord, paid_on: datetime.date | None, conversion: nbp.Conversion | None) -> None:
    """Write the payment date and its conversion onto the invoice. The add-ons are told of a payment
    cleared (`addons.Addon.payment_cleared`), and not of a date moved, as the same money still pays
    the invoice."""
    record.paid_on = paid_on
    record.payment_pln = conversion.amount if conversion else None
    record.payment_rate = conversion.rate if conversion else None
    record.payment_rate_table = conversion.table if conversion else ""
    record.payment_rate_date = conversion.effective_date if conversion else None
    record.save(update_fields=PAYMENT_FIELDS)

    if paid_on is None:
        for addon in addons.installed():
            addon.payment_cleared(record)


def restate_payment(record: InvoiceRecord) -> None:
    """Convert the payment again where issuing this correction moved what was owed.

    A payment recorded before a correction was issued was converted at the amount the invoice
    then came to. Nothing else about an issued document moves - the invoice keeps its own
    revenue and the correction carries the difference - but what arrived is a payment of the
    corrected amount, so what art. 24c measures against has to be taken again.

    Does nothing for a document that corrects none, and nothing for a corrected invoice whose
    payment was never recorded.
    """
    if not record.is_correction:
        return

    original = record.original
    if original.paid_on is not None:
        convert_payment(original)


def converted(
    amount: decimal.Decimal,
    currency: str,
    *,
    before: datetime.date,
) -> nbp.Conversion | None:
    """This amount in PLN, or nothing where no rate could be established for the day.

    A figure nobody could look up is left missing rather than guessed at. An invoice is a
    legal record whether or not NBP was reachable when it was written, so being unable to
    convert it must not be what stops it from being stored or issued.

    A date still to come is reported at debug and without a traceback, because it is not a
    fault: an invoice can be stored for a period that has not ended, and the rate for it does
    not exist yet rather than having failed to arrive. A warning would make an ordinary
    state of affairs look like an outage in the logs. The other two are worth a warning: one
    says NBP could not be reached, and the other that it was reached and had nothing.
    """
    try:
        return nbp.convert(amount, currency, before=before)
    except nbp.DateNotArrivedError:
        logger.debug("No NBP rate for %s before %s yet: that day has not arrived", currency, before)
        return None
    except nbp.RateUnavailableError:
        logger.warning("No NBP rate for %s before %s", currency, before, exc_info=True)
        return None


def valid_iban(value: str) -> bool:
    """Whether value passes the mod-97 check ISO 13616 defines for an IBAN.

    The check digits are computed over every other character, so a single mistyped or
    transposed one fails. Lengths per country are not known here, so an account number the
    wrong length for the country it names can still pass; what this catches is the typo.

    Written how an IBAN is written, spaces and either case, because that is how one is
    copied off a bank statement.
    """
    iban = compact_iban(value)
    if not IBAN_PATTERN.fullmatch(iban):
        return False

    # The country code and check digits move to the end, and each character becomes its
    # value with the letters running on from the digits, which is base 36.
    rearranged = iban[4:] + iban[:4]
    digits = "".join(str(int(character, ALPHANUMERIC_BASE)) for character in rearranged)

    return int(digits) % IBAN_MODULUS == IBAN_REMAINDER


def formatted_iban(value: str) -> str:
    """An IBAN written out in groups of four, or as given when it is not shaped like one.

    Anything else is handed back untouched, for the same reason `nrb.formatted` does: a
    number stored before it was checked is still worth showing to whoever has to correct it.
    """
    iban = compact_iban(value)
    if not IBAN_PATTERN.fullmatch(iban):
        return value

    return " ".join(iban[at : at + IBAN_GROUP] for at in range(0, len(iban), IBAN_GROUP))


def compact_iban(value: str) -> str:
    """An IBAN as it is stored: no spaces, upper case."""
    return "".join(value.split()).upper()


def _payment(record: InvoiceRecord) -> Payment | None:
    """How this invoice is to be settled, or nothing when it does not say.

    The account holder is left out. FA(3) describes an account belonging to somebody other
    than the seller with its own factoring fields, so writing a name into the account's
    description would be saying something the schema has a proper way of saying - and where
    the holder is the seller, the XML already names them.

    The payment reference is left out too: FA(3) keeps no field for one, and the invoice
    number it defaults to is already carried as the number.
    """
    account_number = "".join(record.iban.split())
    if not (record.due_date or account_number):
        return None

    return Payment(due_date=record.due_date, account_number=account_number, bic=record.bic)


def _lines(record: InvoiceRecord) -> tuple[InvoiceLine, ...]:
    return tuple(
        InvoiceLine(
            description=line.description,
            quantity=line.quantity,
            unit=line.unit,
            unit_net_price=line.unit_net_price,
            vat=line.vat,
        )
        for line in record.lines.all()
    )


def _correction(record: InvoiceRecord) -> Correction | None:
    """What this document says about the invoice it corrects, or nothing where it corrects none.

    The invoice named is the one at the head of the chain, because that is the invoice a
    korekta corrects however many have gone before it. The lines it carries as the state before
    the correction are the corrected document's own, which for a second correction is the state
    the first one left rather than what was originally billed.
    """
    if record.corrects is None:
        return None

    original = record.original

    return Correction(
        reason=record.correction_reason,
        number=original.number,
        issue_date=original.issue_date,
        ksef_number=original.ksef_number,
        seller_prefixed=bool(original.xml) and fa3.states_seller_prefix(bytes(original.xml)),
        before=_lines(record.corrects),
    )


def to_domain(record: InvoiceRecord) -> Invoice:
    """Describe a stored invoice the way the FA(3) serializer expects it.

    Raises UnsupportedSaleError for one that can't be issued here (`sale_refusal`).
    """
    if refusal := sale_refusal(record):
        raise UnsupportedSaleError(refusal)

    treatment = VatTreatment(record.vat_treatment)
    taxed = treatment is VatTreatment.STANDARD

    return Invoice(
        number=record.number,
        issue_date=record.issue_date,
        seller=Seller(nip=record.seller_nip, name=record.seller_name, address=record.seller_address),
        buyer=Buyer(
            name=record.buyer_name,
            country=record.buyer_country,
            address=record.buyer_address,
            tax_id=record.buyer_tax_id,
        ),
        lines=_lines(record),
        currency=record.currency,
        vat_treatment=treatment,
        exemption_basis=exemption_basis(record),
        vat_pln=record.vat_pln if taxed else None,
        exchange_rate=record.revenue_rate if taxed else None,
        service_period=(record.period_start, record.period_end),
        payment=_payment(record),
        note=record.vat_note,
        correction=_correction(record),
    )
