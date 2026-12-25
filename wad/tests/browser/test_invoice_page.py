"""An invoice's page on a phone: the document inside its card."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Invoice
from wad.tests.factories import make_buyer, make_contract, make_seller, store_invoice

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser


def test_on_a_phone_an_invoice_with_vat_and_the_longest_iban_stays_on_the_screen(logged_in: Page, user: User) -> None:
    """Its lines scroll sideways in the document, and the IBAN breaks between its groups of four."""
    seller, buyer = make_seller(user, "PL"), make_buyer(user, "PL")
    seller.vat_registered_from = datetime.date(2025, 1, 1)
    seller.save()
    contract = make_contract(
        user,
        seller=seller,
        buyer=buyer,
        start_date=datetime.date(2025, 1, 1),
        end_date=datetime.date(2025, 12, 31),
        max_working_days=200,
    )
    invoice = store_invoice(contract, month=datetime.date(2025, 12, 1), currency="PLN")
    Invoice.objects.filter(pk=invoice.pk).update(iban="MT84" + "MALT0110" * 3 + "012345")
    logged_in.set_viewport_size({"width": 390, "height": 844})

    logged_in.goto(reverse("invoice_detail", kwargs={"pk": invoice.pk}))

    iban = logged_in.get_by_text("MT84 MALT 0110")
    expect(iban).to_be_visible()
    card, box = logged_in.locator(".invoice-page").bounding_box(), iban.bounding_box()
    assert card is not None
    assert box is not None
    assert box["x"] + box["width"] <= card["x"] + card["width"]
    assert logged_in.evaluate("document.documentElement.scrollWidth") == 390
