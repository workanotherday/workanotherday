"""Joining mid-year's Earlier revenue (static/js/joining-revenue.js): the rate folded under the
contracts' own, and Add entry's Type deciding the fields asked for."""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import RegisterEntry, Seller
from wad.tests.browser.conftest import choose, dropdown, leave_and_come_back
from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser


@pytest.fixture
def seller(user: User) -> Seller:
    """A sole trader on ryczałt since 2024 who joined in July 2025, its contract at 12%."""
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. Przykladowa 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
        business_started_on=datetime.date(2024, 1, 1),
        first_month=datetime.date(2025, 7, 1),
        taxes_enabled=True,
    )
    make_contract(
        user,
        seller=seller,
        buyer_country="CH",
        max_working_days=220,
        ryczalt_rate=decimal.Decimal(12),
        start_date=datetime.date(2025, 1, 1),
        end_date=datetime.date(2025, 12, 31),
    )

    return seller


def _way_in(page: Page, seller: Seller, way: str) -> Page:
    page.goto(f"{reverse('joining_revenue_entries', kwargs={'pk': seller.pk})}?from={way}")

    return page


def test_closing_the_other_rate_puts_the_contracts_rate_back(logged_in: Page, seller: Seller) -> None:
    """The fold sends the rate it holds, so closed it holds the contracts' own again."""
    page = _way_in(logged_in, seller, "ksef")
    fold = page.locator("[data-rate-fold] > summary")

    fold.click()
    choose(page, "rate", "8.5%")
    expect(page.locator("#rate")).to_have_value("8.50")

    fold.click()

    expect(page.locator("#rate")).to_have_value("12.00")
    fold.click()
    expect(dropdown(page, "rate")).to_contain_text("12% · IT services")


def test_add_entry_s_type_decides_the_fields_asked_for(logged_in: Page, seller: Seller) -> None:
    """An invoice asks for its currency, PLN to start with, and when it was paid where that is not
    PLN; an FX difference is in PLN, dated the day it was paid. A field put away sends nothing."""
    page = _way_in(logged_in, seller, "typed")
    page.get_by_role("button", name="Add entry").click()
    dialog = page.get_by_role("dialog")
    paid_on = dialog.locator("#paid_on")

    expect(dialog.get_by_text("Net amount")).to_be_visible()
    expect(paid_on).to_be_hidden()

    choose(page, "currency", "EUR")

    expect(paid_on).to_be_visible()
    expect(paid_on).to_be_enabled()

    choose(page, "currency", "PLN")

    expect(paid_on).to_be_hidden()
    expect(paid_on).to_be_disabled()

    choose(page, "currency", "EUR")
    dialog.get_by_role("button", name="FX difference").click()

    expect(dialog.get_by_text("Net amount")).to_be_hidden()
    expect(dialog.get_by_text("Amount", exact=True)).to_be_visible()
    expect(dialog.locator("#currency")).to_be_disabled()
    expect(paid_on).to_be_hidden()
    expect(paid_on).to_be_disabled()
    expect(dialog.locator("#revenue_date")).to_have_accessible_name("Paid on")


def test_a_rate_chosen_before_leaving_is_the_one_shown_after_back(logged_in: Page, seller: Seller) -> None:
    """The browser puts the rate back, which the fold, closed as the page opens, would hide."""
    page = _way_in(logged_in, seller, "ksef")
    page.locator("[data-rate-fold] > summary").click()
    choose(page, "rate", "8.5%")

    leave_and_come_back(page)

    expect(page.locator("#rate")).to_have_value("8.50")
    expect(dropdown(page, "rate")).to_be_visible()
    expect(dropdown(page, "rate")).to_contain_text("8.5%")


def test_add_entry_asks_for_the_currency_s_fields_after_back(logged_in: Page, seller: Seller) -> None:
    page = _way_in(logged_in, seller, "typed")
    page.get_by_role("button", name="Add entry").click()
    choose(page, "currency", "EUR")

    leave_and_come_back(page)
    page.get_by_role("button", name="Add entry").click()

    expect(page.locator("#currency")).to_have_value("EUR")
    expect(dropdown(page, "currency")).to_contain_text("EUR")
    expect(page.get_by_role("dialog").locator("#paid_on")).to_be_enabled()


def test_the_hub_says_why_a_step_is_not_needed(logged_in: Page, seller: Seller) -> None:
    """Under the name of each step two ryczałt rates rule out, the terms marked where the card first has them."""
    for month, rate in ((1, "12"), (2, "8.5")):
        RegisterEntry.objects.create(
            seller=seller,
            entered_on=datetime.date(2025, month, 28),
            revenue_date=datetime.date(2025, month, 28),
            document=f"FV/{month}",
            amount=decimal.Decimal(1000),
            rate=decimal.Decimal(rate),
        )

    logged_in.goto(reverse("joining", kwargs={"pk": seller.pk}))

    reasons = logged_in.locator(".card .reason")
    expect(reasons).to_have_count(2)
    for reason in reasons.all():
        expect(reason).to_be_visible()
    expect(reasons.first.locator(".term-button").first).to_be_visible()
