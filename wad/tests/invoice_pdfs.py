"""Made-up invoices as Factur-X puts them in a PDF: a Cross Industry Invoice attached under the
standard's name. Also the same invoice as an add-on reads it, and a stand-in for that add-on."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import io
from typing import TYPE_CHECKING, Any

import pypdf

from wad import factur_x
from wad.addons import Addon, PdfReader

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from wad.models import Seller
    from wad.purchase_reading import Found

EN_16931 = "urn:cen.eu:en16931:2017"
MINIMUM = "urn:factur-x.eu:1p0:minimum"


def _day(day: str) -> str:
    return f'<udt:DateTimeString format="102">{day}</udt:DateTimeString>'


def _period(ends: str) -> str:
    if not ends:
        return ""

    return f"""<ram:BillingSpecifiedPeriod>
        <ram:StartDateTime>{_day("20261101")}</ram:StartDateTime><ram:EndDateTime>{_day(ends)}</ram:EndDateTime>
    </ram:BillingSpecifiedPeriod>"""


def _vat_number(number: str) -> str:
    if not number:
        return ""

    return f'<ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{number}</ram:ID></ram:SpecifiedTaxRegistration>'


def line(name: str, *, ends: str = "") -> str:
    """A line billing `name`, up to the day `ends` (YYYYMMDD) where one is given."""
    return f"""<ram:IncludedSupplyChainTradeLineItem>
        <ram:SpecifiedTradeProduct><ram:Name>{name}</ram:Name></ram:SpecifiedTradeProduct>
        <ram:SpecifiedLineTradeSettlement>{_period(ends)}</ram:SpecifiedLineTradeSettlement>
    </ram:IncludedSupplyChainTradeLineItem>"""


def vat(rate: str, amount: str) -> str:
    """A row of the VAT breakdown."""
    return f"""<ram:ApplicableTradeTax>
        <ram:CalculatedAmount>{amount}</ram:CalculatedAmount><ram:TypeCode>VAT</ram:TypeCode>
        <ram:RateApplicablePercent>{rate}</ram:RateApplicablePercent>
    </ram:ApplicableTradeTax>"""


def cii(  # noqa: PLR0913
    *,
    profile: str = EN_16931,
    type_code: str = "380",
    number: str = "R-200",
    issued: str = "20261201",
    supplier: str = "Hosting GmbH",
    country: str = "DE",
    supplier_vat_number: str = "DE811111111",
    buyer_vat_number: str = "PL5206611611",
    lines: Sequence[str] = (line("Server", ends="20261130"),),
    ends: str = "20261130",
    taxes: str = vat("0.00", "0.00"),
    tax_total: str = "0.00",
    tax_total_pln: str = "",
    total: str = "100.10",
    currency: str = "EUR",
) -> bytes:
    """An invoice's XML: by default a German supplier's, for November 2026, to the NIP the tests'
    taxpayer has, without VAT. Its VAT is stated in PLN too where `tax_total_pln` is given."""
    in_pln = f'<ram:TaxTotalAmount currencyID="PLN">{tax_total_pln}</ram:TaxTotalAmount>' if tax_total_pln else ""

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
    xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
    xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">
  <rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter>
    <ram:ID>{profile}</ram:ID>
  </ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext>
  <rsm:ExchangedDocument>
    <ram:ID>{number}</ram:ID><ram:TypeCode>{type_code}</ram:TypeCode>
    <ram:IssueDateTime>{_day(issued)}</ram:IssueDateTime>
  </rsm:ExchangedDocument>
  <rsm:SupplyChainTradeTransaction>
    {"".join(lines)}
    <ram:ApplicableHeaderTradeAgreement>
      <ram:SellerTradeParty>
        <ram:Name>{supplier}</ram:Name>
        <ram:PostalTradeAddress><ram:CountryID>{country}</ram:CountryID></ram:PostalTradeAddress>
        <ram:SpecifiedTaxRegistration><ram:ID schemeID="FC">201/123/45678</ram:ID></ram:SpecifiedTaxRegistration>
        {_vat_number(supplier_vat_number)}
      </ram:SellerTradeParty>
      <ram:BuyerTradeParty><ram:Name>Me</ram:Name>{_vat_number(buyer_vat_number)}</ram:BuyerTradeParty>
    </ram:ApplicableHeaderTradeAgreement>
    <ram:ApplicableHeaderTradeSettlement>
      <ram:InvoiceCurrencyCode>{currency}</ram:InvoiceCurrencyCode>
      {taxes}
      {_period(ends)}
      <ram:SpecifiedTradePaymentTerms>
        <ram:DueDateDateTime>{_day("20261215")}</ram:DueDateDateTime>
      </ram:SpecifiedTradePaymentTerms>
      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
        <ram:TaxTotalAmount currencyID="{currency}">{tax_total}</ram:TaxTotalAmount>
        {in_pln}
        <ram:GrandTotalAmount>{total}</ram:GrandTotalAmount>
      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
    </ram:ApplicableHeaderTradeSettlement>
  </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>""".encode()


# What `cii` states by default, as an add-on reads it.
INVOICE = factur_x.Invoice(
    credit_note=False,
    number="R-200",
    issued_on=datetime.date(2026, 12, 1),
    supplier_name="Hosting GmbH",
    supplier_country="DE",
    supplier_vat_number="DE811111111",
    buyer_tax_numbers=("PL5206611611",),
    total=decimal.Decimal("100.10"),
    currency="EUR",
    vat_rates=frozenset(),
    period_end=datetime.date(2026, 11, 30),
    several_periods=False,
    items=("Server",),
)


def invoice(**stated: Any) -> factur_x.Invoice:  # noqa: ANN401
    """INVOICE, but for what is given."""
    return dataclasses.replace(INVOICE, **stated)


class FindsTheSame[Answer](Addon):
    """What the stand-ins for an add-on that reads PDFs share: each finds the same in every PDF, or, given
    None, reads none. It keeps the PDFs it is given."""

    NOTE = "Other PDFs are read too."

    def __init__(self, found: Answer | None) -> None:
        self.name = "reads"
        self.found = found
        self.given: list[bytes] = []
        self.while_reading: Callable[[], object] = lambda: None

    def _reader(self) -> PdfReader[Answer] | None:
        found = self.found
        if found is None:
            return None

        def read(content: bytes) -> Answer:
            self.given.append(content)
            self.while_reading()
            return found

        return PdfReader(self.NOTE, read)


class Reads(FindsTheSame["Found"]):
    """A stand-in for an add-on that reads the PDFs of purchases."""

    def purchase_reader(self, seller: Seller) -> PdfReader[Found] | None:  # noqa: ARG002
        return self._reader()


def pdf(xml: bytes | None = None, *, name: str = "factur-x.xml") -> bytes:
    """A PDF of one empty page, with an XML attached where one is given."""
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=100, height=100)
    if xml is not None:
        writer.add_attachment(name, xml)
    written = io.BytesIO()
    writer.write(written)

    return written.getvalue()
