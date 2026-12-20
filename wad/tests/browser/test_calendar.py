"""A contract's calendar in days: Book off and Clear days off, and a day pressed, each redrawing what
it changed in place (views._days_changed) while the page stays as it was."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from wad.models import Contract, Holiday
from wad.tests.browser.conftest import settled
from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

    from wad.tests.browser.conftest import HeldRequests

pytestmark = pytest.mark.browser

# A Tuesday that is a holiday in both of the contract's countries.
HOLIDAY = datetime.date(2026, 5, 5)


@pytest.fixture
def contract(user: User) -> Contract:
    """A contract of 2026 in days, between the Netherlands and Switzerland."""
    contract = make_contract(
        user,
        seller_country="NL",
        buyer_country="CH",
        max_working_days=200,
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 12, 31),
    )
    for country in ("NL", "CH"):
        Holiday.objects.create(country_code=country, year=2026, date=HOLIDAY, name="Holiday", fetched_at=timezone.now())

    return contract


@pytest.fixture
def calendar(logged_in: Page, contract: Contract) -> Page:
    logged_in.goto(reverse("calendar", kwargs={"pk": contract.pk}))

    return logged_in


def _booked_off(page: Page) -> Locator:
    """The year's count of days booked off, in the card above the calendar."""
    return page.locator("#summary [data-sum='1']")


def test_book_off_and_clear_days_off_redraw_the_days_the_month_and_the_year(calendar: Page) -> None:
    """Clear days off asks first, in the browser's own question."""
    day, month = calendar.locator(f"#day-{HOLIDAY}"), calendar.locator("#off-2026-05")

    calendar.get_by_role("button", name="Book off").click()

    expect(day).to_have_attribute("data-booked", "Booked off")
    expect(month).to_have_text("1 off")
    expect(_booked_off(calendar)).to_have_text("1")

    calendar.once("dialog", lambda dialog: dialog.accept())
    with calendar.expect_event("dialog") as asked:
        calendar.get_by_role("button", name="Clear days off").click()

    assert asked.value.message == "Clear the days off booked on these holidays? Invoiced months are not changed."
    expect(day).not_to_have_attribute("data-booked", "Booked off")
    expect(month).to_be_empty()
    expect(_booked_off(calendar)).to_have_text("0")


def test_a_button_shows_a_spinner_while_the_server_answers(
    calendar: Page, contract: Contract, hold: Callable[[str], HeldRequests]
) -> None:
    held = hold(reverse("bulk_book", kwargs={"pk": contract.pk}))
    button = calendar.get_by_role("button", name="Book off")

    button.click()

    expect(button).to_have_attribute("aria-busy", "true")
    expect(button.locator("svg.animate-spin")).to_be_visible()

    held.release()

    expect(button).not_to_have_attribute("aria-busy", "true")
    expect(button.locator("svg.animate-spin")).to_have_count(0)
    expect(button).to_have_text("Book off")


def test_a_day_pressed_is_drawn_again_and_says_what_it_has_become(calendar: Page) -> None:
    """The day is replaced by the one the server draws, which takes the focus and shows its tip once
    the swap has settled. Pressed from the keyboard, so no pointer over it shows the tip instead."""
    day = calendar.locator("#day-2026-03-02")

    for booked in ("Booked off", "Half day off"):
        day.press("Enter")
        expect(day).to_have_attribute("data-booked", booked)
        settled(day)

        expect(day).to_be_focused()
        expect(calendar.get_by_role("tooltip")).to_have_text(booked)
