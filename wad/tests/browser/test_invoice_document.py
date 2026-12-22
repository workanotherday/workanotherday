"""The invoice document on its own page where there is little room for it: a phone, and a small
screen beside the sidebar."""

from __future__ import annotations

import datetime
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse

from wad.models import Invoice
from wad.tests.factories import make_contract, store_correction, store_invoice

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser

LINES = [
    ("Software development services", Decimal(18), Decimal("800.00")),
    (
        "Development and maintenance of the warehouse management integration, on-call support included",
        Decimal("17.5"),
        Decimal("999999.99"),
    ),
    ("https://example.com/a-description-with-no-space-to-break-at/0123456789", Decimal(1), Decimal("350.00")),
]


@pytest.fixture
def correction(user: User) -> Invoice:
    """A correction of an invoice in EUR to a business in Germany, its amounts and descriptions as wide
    as they come and one line by the hour: it shows every line twice, before and after."""
    contract = make_contract(
        user, start_date=datetime.date(2025, 1, 1), end_date=datetime.date(2025, 12, 31), max_working_days=200
    )
    invoice = store_invoice(contract, month=datetime.date(2025, 12, 1), currency="EUR", lines=LINES)
    # A Maltese IBAN, among the longest.
    invoice.iban = "MT84MALT011000012345MTLCAST001S"
    invoice.seller_country, invoice.seller_nip = "PL", "5206611611"
    invoice.buyer_country, invoice.buyer_tax_id = "DE", "123456789"
    invoice.state = Invoice.State.ISSUED
    invoice.save()
    invoice.lines.filter(description=LINES[1][0]).update(unit="hour")
    correction = store_correction(
        invoice, "0.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(2026, 1, 5)
    )
    for line in invoice.lines.all():
        line.id = uuid.uuid4()
        line._state.adding = True
        line.invoice = correction
        line.save()

    # KSeF took it, so its document states the seller's number with PL.
    correction.state = Invoice.State.ACCEPTED
    correction.save()

    return correction


@pytest.mark.parametrize("width", [360, 390, 768, 1024])
def test_a_narrow_invoice_fits_its_card_with_every_amount_in_view(
    logged_in: Page, correction: Invoice, width: int
) -> None:
    """The page doesn't scroll sideways, and nothing in the document reaches past its padding, so
    no amount is cut off or lies over the card beside it."""
    logged_in.set_viewport_size({"width": width, "height": 844})
    logged_in.goto(reverse("invoice_detail", kwargs={"pk": correction.pk}))

    assert logged_in.evaluate("document.scrollingElement.scrollWidth") == width

    document = logged_in.locator("article.invoice-page")
    amounts = document.locator("[data-part=lines] td:nth-child(4)")
    assert amounts.count() == 2 * len(LINES)
    past_the_edge = document.evaluate(
        """article => {
            const style = getComputedStyle(article)
            const box = article.getBoundingClientRect()
            const left = box.left + parseFloat(style.paddingLeft) - 1
            const right = box.right - parseFloat(style.paddingRight) + 1
            return [...article.querySelectorAll("*")]
                .filter(element => element.getClientRects().length)
                .filter(element => {
                    const { left: from, right: to } = element.getBoundingClientRect()
                    return from < left || to > right
                })
                .map(element => element.textContent.trim())
        }"""
    )
    assert past_the_edge == []
    assert document.get_by_text("VAT ID PL5206611611", exact=True).is_visible()
    hours = amounts.nth(1).locator("xpath=..").locator("td:nth-child(2)")
    assert hours.inner_text().replace("\xa0", " ") == "17.50 hours"
