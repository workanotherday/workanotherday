from __future__ import annotations

import decimal
import re
from typing import TYPE_CHECKING

from ksef2.fa3 import InvoiceBuilder, InvoiceSummaryOverrides, SaleCategory
from lxml import etree

from wad import schema
from wad.countries import eu_vat_number
from wad.ksef.invoice import VatTreatment

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterable

    # Private to ksef2, which may move them in any release, but naming the types is what lets the
    # checker see that the payment block is handed back to the same builder the rest of the body
    # is built on. Imported for the checker alone, so a move fails `ty check` and nothing at run
    # time. Either body builder can be that one: an invoice and the correction of an invoice
    # differ in what FA(3) calls the body, and in nothing this module does to it afterwards.
    from ksef2._infra.schema.fa3.models.schemat import Faktura
    from ksef2._services.builders.fa3.body.correction import CorrectionBodyBuilder
    from ksef2._services.builders.fa3.body.standard import StandardBodyBuilder
    from ksef2._services.builders.fa3.sub.rows import RowsBuilder

    from wad.ksef.invoice import Correction, Invoice, InvoiceLine, Payment, Seller

    CorrectionBody = CorrectionBodyBuilder[InvoiceBuilder]
    Body = StandardBodyBuilder[InvoiceBuilder] | CorrectionBody
    Rows = RowsBuilder[Body]

NAMESPACE = "http://crd.gov.pl/wzor/2025/06/25/13775/"

# The software an invoice was made with, which the invoice names (SystemInfo).
PRODUCER = "Work Another Day"

# An account to pay into is an account to transfer to, and FA(3) keeps the form of payment
# alongside the account rather than leaving it to be inferred.
BANK_TRANSFER = "bank_transfer"

# The pattern the invoice schema enforces for a SWIFT code. The field it goes in is optional,
# so anything that is not one of these is not a SWIFT code we have rather than one to send:
# the account number is what the invoice is paid against, and this only names its bank.
BIC_PATTERN = re.compile(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?")

# What the seller's own note is filed under. FA(3) keeps its additional descriptions as
# labelled entries, and this is the label a Polish invoice puts remarks under.
NOTE_LABEL = "Uwagi"

# How long one of those entries may be, from the TZnakowy the schema gives its value. Named
# here because it is a fact about FA(3), and checked where a note is submitted: a note too
# long to serialize fails validation for the whole invoice, at send time, once the number is
# spent and the bytes are frozen.
MAX_DESCRIPTION_LENGTH = 256

# And how long a correction's reason may be, which is the same TZnakowy and the same reason for
# checking it early. Kept apart from the note's because the two are different fields, and a
# schema that gave one of them more room would not be giving it to the other.
MAX_REASON_LENGTH = 256

SALE_CATEGORIES = {
    VatTreatment.OUTSIDE_EU: SaleCategory.OUT_OF_SCOPE_OUTSIDE_TERRITORY,
    VatTreatment.EU_SERVICES: SaleCategory.OUT_OF_SCOPE_ARTICLE_100,
    VatTreatment.EXEMPT: SaleCategory.EXEMPT,
    VatTreatment.STANDARD: SaleCategory.RATE_23,
}


def _address_lines(address: str) -> tuple[str, str | None]:
    """Fit an address written over several rows into the two lines FA(3) holds.

    Each FA(3) address line is a single line of text, so the first row becomes line one
    and everything after it is joined into line two rather than carrying newlines into
    the XML.
    """
    first, *rest = [line.strip() for line in address.splitlines() if line.strip()] or [""]

    return first, ", ".join(rest) if rest else None


class NetInvoiceBuilder(InvoiceBuilder):
    """The library's builder, without the gross it works out for each line and always states: FA(3) keeps
    P_11A for an invoice that states gross prices (art. 106e ust. 7 and 8 of the VAT act)."""

    def to_spec(self) -> Faktura:
        spec = super().to_spec()
        for row in spec.fa.fa_wiersz:
            row.p_11_a = None

        return spec


def render(invoice: Invoice, created_at: datetime.datetime) -> bytes:
    """Serialize an invoice to FA(3) XML.

    The returned bytes are the invoice itself: they are what gets hashed for the
    verification QR code and uploaded to KSeF. Callers must persist this exact value,
    because re-rendering can produce different bytes and so a hash that resolves to
    nothing.

    created_at is passed in rather than read from the clock so that rendering the same
    invoice twice produces the same bytes.
    """
    treatment = invoice.vat_treatment
    seller_line_1, seller_line_2 = _address_lines(invoice.seller.address)
    builder = (
        NetInvoiceBuilder()
        .header(generation_timestamp=created_at, system_info=PRODUCER)
        .seller(
            name=invoice.seller.name,
            country_code="PL",
            tax_id=invoice.seller.nip,
            # Art. 106e ust. 1 pkt 24 lit. a: PL before the NIP on an invoice for services to a
            # business in another member state (art. 97 ust. 10 pkt 3). FA(3) keeps it apart.
            vat_prefix="PL" if treatment is VatTreatment.EU_SERVICES else None,
            address_line_1=seller_line_1,
            address_line_2=seller_line_2,
        )
    )

    identified = _identify_buyer(builder, invoice)
    # A correction is a body of its own in FA(3), differing from an invoice's in what it says
    # about the document it corrects and in nothing this function does to it afterwards.
    body: Body = (
        _corrects(identified.correction(), invoice.correction, invoice.seller, treatment)
        if invoice.correction is not None
        else identified.standard()
    )
    body = body.currency(invoice.currency).invoice_number(invoice.number).issue_date(invoice.issue_date)

    if invoice.service_period is not None:
        start, end = invoice.service_period
        body = body.billing_period(period_start=start, period_end=end)

    if treatment.reverse_charged:
        # The buyer settles the tax in its own country, which art. 106e ust. 1 pkt 18
        # requires the invoice to say. The obligation covers value added tax "or a tax of a
        # similar nature", so it reaches buyers outside the EU too.
        body = body.annotations().reverse_charge_annotation(enabled=True).done()
    elif treatment is VatTreatment.EXEMPT:
        body = body.annotations().tax_exemption(legal_basis_act=invoice.exemption_basis).done()

    if invoice.states_vat_in_pln:
        body = body.summary_overrides(_totals(invoice))

    if invoice.note:
        body = body.add_description(key=NOTE_LABEL, value=invoice.note)

    body = _settled_by(body, invoice.payment)

    rows = body.rows()
    # The state before the correction first, flagged, and the state after it as further rows.
    # FA(3) reads a flagged row as a value being withdrawn, so the summary fields come out as
    # the difference between the two without either being stated twice.
    if invoice.correction is not None:
        rows = _lines(rows, invoice.correction.before, invoice, before_correction=True)

    rows = _lines(rows, invoice.lines, invoice)

    # Checked against the schema by the caller (`wad.ksef.validation`), which says which detail
    # the schema refuses without quoting what the invoice states.
    xml = rows.done().done().to_xml(pretty_print=False, validate=False)
    return xml.encode()


def states_seller_prefix(xml: bytes) -> bool:
    """Whether an invoice's FA(3) XML states PL before the seller's NIP."""
    root = etree.fromstring(xml, schema.parser())
    return root.find(f"{{{NAMESPACE}}}Podmiot1/{{{NAMESPACE}}}PrefiksPodatnika") is not None


def exemption_basis(xml: bytes) -> str:
    """The provision an invoice's FA(3) XML states the sale is exempt under. Empty where it states none."""
    root = etree.fromstring(xml, schema.parser())
    return root.findtext(f".//{{{NAMESPACE}}}P_19A") or ""


def _totals(invoice: Invoice) -> InvoiceSummaryOverrides:
    """The totals of an invoice that states its VAT in PLN too, with the PLN figure the register of
    sales has.

    The library's own would convert a correction's difference by itself, which can be 0.01 PLN off what
    the invoice and its corrections come to. The others are stated with it, as the library writes 0.00
    for each one left out.
    """
    before = invoice.correction.before if invoice.correction is not None else ()
    net = sum((line.net_value for line in invoice.lines), decimal.Decimal(0)) - sum(line.net_value for line in before)
    vat = sum((line.vat for line in invoice.lines), decimal.Decimal(0)) - sum(line.vat for line in before)

    return InvoiceSummaryOverrides(
        base_rate_net_total=net,
        base_rate_vat_total=vat,
        base_rate_vat_total_pln=invoice.vat_pln,
        total_gross=net + vat,
    )


def _lines(rows: Rows, lines: Iterable[InvoiceLine], invoice: Invoice, *, before_correction: bool = False) -> Rows:
    """Add billed items to the rows block, all designated the same way.

    A correction's own lines and the lines it corrects carry the same designation, because it
    is the same sale: what the correction changes is the amount, never whether Polish VAT
    arises on it.
    """
    taxed = invoice.vat_treatment is VatTreatment.STANDARD
    for line in lines:
        rows = rows.add_line(
            name=line.description,
            quantity=line.quantity,
            unit_price_net=line.unit_net_price,
            unit_of_measure=line.unit,
            sale_category=SALE_CATEGORIES[invoice.vat_treatment],
            # The invoice's VAT is its lines' added up, which art. 106e ust. 10 allows where each line
            # states its own.
            vat_amount=line.vat if taxed else None,
            # On the line, where the Ministry's FA(3) brochure has the rate (table 48, KursWaluty). The field for
            # the whole invoice, KursWalutyZ, is for advance payments (table 28).
            currency_exchange_rate=invoice.exchange_rate if invoice.states_vat_in_pln else None,
            before_correction=before_correction,
        )

    return rows


def _corrects(body: CorrectionBody, correction: Correction, seller: Seller, treatment: VatTreatment) -> CorrectionBody:
    """Name the invoice this document corrects, in the block FA(3) keeps for it.

    The corrected invoice is identified by its KSeF number where it has one, and otherwise by
    the flag saying it was issued outside KSeF - an invoice raised before this application was
    sending them, or one by a seller the system does not cover.

    A correction names the seller as that invoice does, so the PL before the NIP is all it can
    change. Where it adds it, the seller is also stated in full as that invoice stated it
    (Podmiot1K), which the Ministry's FA(3) handbook asks for where the seller's details changed
    even in part (2.13.8).
    """
    context = body.correction()
    if treatment is VatTreatment.EU_SERVICES and not correction.seller_prefixed:
        line_1, line_2 = _address_lines(seller.address)
        context = context.corrected_seller(
            name=seller.name,
            tax_id=seller.nip,
            country_code="PL",
            address_line_1=line_1,
            address_line_2=line_2,
        )

    return (
        context.reason(correction.reason)
        .add_corrected_invoice(
            issue_date=correction.issue_date,
            invoice_number=correction.number,
            ksef_id=correction.ksef_number or None,
            outside_ksef=not correction.ksef_number,
        )
        .done()
    )


def _settled_by(body: Body, payment: Payment | None) -> Body:
    """State the terms the invoice is to be paid on, in the fields FA(3) keeps for them.

    Returned unchanged when the invoice sets no terms, because the payment block cannot be
    opened and left empty. Terms that exist state at least one of them, which Payment is
    what guarantees, so opening the block here is always opening it onto something.
    """
    if payment is None:
        return body

    block = body.payment()

    if payment.due_date is not None:
        block = block.due_on(payment.due_date)

    if payment.account_number:
        bic = payment.bic.strip().upper()
        block = block.via(BANK_TRANSFER).bank_account(
            payment.account_number,
            bic if BIC_PATTERN.fullmatch(bic) else None,
        )

    return block.done()


def _identify_buyer(builder: InvoiceBuilder, invoice: Invoice) -> InvoiceBuilder:
    """Identify the buyer the way its country requires.

    A buyer in Poland is identified by its NIP. The EU VAT block is reserved for buyers in
    other member states; everyone else is identified by whatever number their own country
    issues. A buyer without a number is given none, and the builder then states BrakID, which
    says the invoice carries none.
    """
    line_1, line_2 = _address_lines(invoice.buyer.address)

    if not invoice.buyer.tax_id:
        return builder.buyer(
            name=invoice.buyer.name,
            country_code=invoice.buyer.country,
            address_line_1=line_1,
            address_line_2=line_2,
        )

    if invoice.vat_treatment in (VatTreatment.EXEMPT, VatTreatment.STANDARD):
        return builder.buyer(
            name=invoice.buyer.name,
            country_code=invoice.buyer.country,
            tax_id=invoice.buyer.tax_id,
            address_line_1=line_1,
            address_line_2=line_2,
        )

    if invoice.vat_treatment.identifies_buyer_by_eu_vat_number:
        # An EU VAT number is supplied with its country prefix attached, which the
        # builder splits back out into the separate fields FA(3) keeps them in.
        return builder.buyer(
            name=invoice.buyer.name,
            country_code=invoice.buyer.country,
            eu_vat_id=eu_vat_number(invoice.buyer.country, invoice.buyer.tax_id),
            address_line_1=line_1,
            address_line_2=line_2,
        )

    return builder.buyer(
        name=invoice.buyer.name,
        country_code=invoice.buyer.country,
        other_id=invoice.buyer.tax_id,
        address_line_1=line_1,
        address_line_2=line_2,
    )
