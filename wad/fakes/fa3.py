"""FA(3) invoices as another invoicing tool issues them, and their sending to the fake KSeF as that
tool sends them, so an account's KSeF holds invoices it did not issue in Work Another Day.

An invoice bills one service, to a Polish business at 23% VAT or to a business in another EU
state outside Polish VAT, under reverse charge. A correction (KOR) of one states the invoice it
corrects, why, and its one line before and after.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING

from django.conf import settings
from ksef2 import FormSchema
from ksef2.fa3 import InvoiceBuilder, SaleCategory

from wad.countries import eu_vat_number
from wad.fakes.ksef import ACCEPTED

if TYPE_CHECKING:
    from wad.fakes.ksef import Ksef

# The token the other tool sends with, which the fake takes as it takes any.
TOKEN = "other-tools-token"  # noqa: S105


@dataclasses.dataclass(frozen=True)
class Corrected:
    """The invoice a correction corrects: its number, issue date and KSeF number (empty for one
    issued outside KSeF), the net price of its line before the correction, and why it is corrected."""

    number: str
    issued: datetime.date
    ksef_number: str
    price: str
    reason: str


@dataclasses.dataclass(frozen=True)
class Business:
    """A seller or a buyer: its name, country, tax number without the country's prefix, and address."""

    name: str
    country: str
    tax_id: str
    address: str


def invoice(  # noqa: PLR0913
    number: str,
    *,
    issued: datetime.date,
    period: tuple[datetime.date, datetime.date] | None,
    seller: Business,
    buyer: Business,
    currency: str,
    price: str,
    service: str,
    corrects: Corrected | None = None,
) -> bytes:
    """An invoice `seller` issued on `issued` to `buyer` for one `service` at the net `price` in
    `currency`, billing `period` where given; or, where it `corrects` one, the correction bringing
    that invoice's line to `price`."""
    domestic = buyer.country == "PL"
    builder = (
        InvoiceBuilder()
        .header(generation_timestamp=datetime.datetime.now(tz=datetime.UTC), system_info="Other tool")
        .seller(name=seller.name, country_code=seller.country, tax_id=seller.tax_id, address_line_1=seller.address)
    )
    if domestic:
        builder = builder.buyer(
            name=buyer.name, country_code=buyer.country, tax_id=buyer.tax_id, address_line_1=buyer.address
        )
    else:
        builder = builder.buyer(
            name=buyer.name,
            country_code=buyer.country,
            eu_vat_id=eu_vat_number(buyer.country, buyer.tax_id),
            address_line_1=buyer.address,
        )
    kind = (
        builder.correction()
        .correction()
        .reason(corrects.reason)
        .add_corrected_invoice(
            issue_date=corrects.issued,
            invoice_number=corrects.number,
            ksef_id=corrects.ksef_number or None,
            outside_ksef=not corrects.ksef_number,
        )
        .done()
        if corrects is not None
        else builder.standard()
    )
    body = kind.currency(currency).invoice_number(number).issue_date(issued)
    if period is not None:
        body = body.billing_period(period_start=period[0], period_end=period[1])
    if not domestic:
        body = body.annotations().reverse_charge_annotation(enabled=True).done()
    category = SaleCategory.RATE_23 if domestic else SaleCategory.OUT_OF_SCOPE_ARTICLE_100
    rows = body.rows()
    if corrects is not None:
        rows = rows.add_line(
            name=service,
            quantity=decimal.Decimal(1),
            unit_price_net=decimal.Decimal(corrects.price),
            unit_of_measure="szt",
            sale_category=category,
            before_correction=True,
        )
    rows = rows.add_line(
        name=service,
        quantity=decimal.Decimal(1),
        unit_price_net=decimal.Decimal(price),
        unit_of_measure="szt",
        sale_category=category,
    )

    return rows.done().done().to_xml(pretty_print=False).encode()


def issued_elsewhere(ksef: Ksef, owner: int, xml: bytes, *, nip: str) -> str:
    """Put an invoice into the fake KSeF for the account `owner` as another tool sends it for the
    seller `nip`, and give its KSeF number. Raises RuntimeError if the fake did not accept it: a
    refusal or a delay chosen on /fake/ for the next invoice, or a duplicate of one it holds."""
    session = (
        ksef.client(settings.KSEF_ENVIRONMENT, owner)
        .authentication.with_token(ksef_token=TOKEN, nip=nip)
        .online_session(form_code=FormSchema.FA3)
    )
    reference = session.send_invoice(invoice_xml=xml).reference_number
    session.close()

    received = ksef.received(reference, owner=owner)
    if received is None or received.code != ACCEPTED:
        status = "not received" if received is None else f"{received.status} {received.reason}".strip()
        message = f"The fake KSeF did not accept the invoice: {status}."
        raise RuntimeError(message)

    return received.ksef_number
