"""A joining step's differences (static/js/kept-differences.js), kept in the tab: what an import
drew is shown again when the step is opened again, in that tab alone."""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.fakes.ppe import payment, ryczalt
from wad.models import Invoice, Seller
from wad.tests.factories import make_contract, store_invoice
from wad.tests.test_ppe_import import xlsx

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import BrowserContext, Locator, Page

    from wad.tests.http import Publisher

pytestmark = pytest.mark.browser

YEAR = 2025


@pytest.fixture
def seller(user: User, publisher: Publisher) -> Seller:
    """A sole trader on ryczałt since 2024 who joined in July 2025, with March's invoice issued
    before."""
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. Przykladowa 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
        business_started_on=datetime.date(YEAR - 1, 1, 1),
        first_month=datetime.date(YEAR, 7, 1),
        taxes_enabled=True,
    )
    contract = make_contract(
        user,
        seller=seller,
        buyer_country="CH",
        max_working_days=220,
        ryczalt_rate=decimal.Decimal(12),
        start_date=datetime.date(YEAR, 1, 1),
        end_date=datetime.date(YEAR, 12, 31),
    )
    publisher.add_rate("CHF", datetime.date(YEAR, 3, 30), "4.0000")
    issued = store_invoice(contract, month=datetime.date(YEAR, 3, 1))
    Invoice.objects.filter(pk=issued.pk).update(state=Invoice.State.ISSUED)

    return seller


def _step(seller: Seller) -> str:
    return reverse("joining_tax_office", kwargs={"pk": seller.pk})


def _differences(page: Page) -> Locator:
    return page.get_by_role("table", name="Differences")


def test_the_differences_an_import_drew_are_shown_again_in_the_tab(
    logged_in: Page, context: BrowserContext, seller: Seller
) -> None:
    logged_in.goto(_step(seller))
    logged_in.locator("#ppe-file").set_input_files(
        files=[
            {
                "name": "ppe.xlsx",
                "mimeType": "application/octet-stream",
                "buffer": xlsx(ryczalt(3, YEAR, "4800"), payment(3, YEAR, "4800")),
            }
        ]
    )
    with logged_in.expect_navigation():
        logged_in.get_by_role("button", name="Import").click()
    expect(_differences(logged_in)).to_contain_text("March 2025")

    logged_in.goto(reverse("joining", kwargs={"pk": seller.pk}))
    logged_in.goto(_step(seller))

    expect(_differences(logged_in)).to_contain_text("March 2025")

    other = context.new_page()
    other.goto(_step(seller))

    expect(other.locator("[data-keeps]")).to_be_empty()
