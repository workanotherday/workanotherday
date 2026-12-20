"""A contract's calendar in hours (static/js/calendar.js): the hours typed into a day saved as its box
is left, and the week's, the month's and the year's sums following each key pressed."""

from __future__ import annotations

import datetime
import decimal
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Contract, LoggedHours, TimeUnit
from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

    from wad.tests.browser.conftest import PageErrors

pytestmark = pytest.mark.browser

MONDAY = datetime.date(2026, 1, 5)
TUESDAY = datetime.date(2026, 1, 6)


@pytest.fixture
def contract(user: User) -> Contract:
    """A contract of 2026 in hours, at most 10 a month, with 12 logged in March already: a month over."""
    contract = make_contract(
        user,
        unit=TimeUnit.HOUR,
        max_hours_per_month=10,
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 12, 31),
    )
    LoggedHours.objects.create(contract=contract, date=datetime.date(2026, 3, 2), hours=decimal.Decimal(12))

    return contract


@pytest.fixture
def calendar(logged_in: Page, contract: Contract) -> Page:
    """January, the month today is in."""
    logged_in.goto(reverse("calendar", kwargs={"pk": contract.pk}))

    return logged_in


def _box(page: Page, day: datetime.date) -> Locator:
    return page.get_by_label(f"Hours on {day.day} January")


def _sum(page: Page, index: int) -> Locator:
    """One of the figures beside the summary: the month's hours, the year's, and the months over."""
    return page.locator(f"#summary [data-sum='{index}']")


def _log(page: Page, contract: Contract, day: datetime.date, typed: str) -> None:
    """Type `typed` into the day's box and leave it, until the server has answered the save."""
    _box(page, day).fill(typed)
    with page.expect_response(f"**{reverse('log_hours', kwargs={'pk': contract.pk, 'date': day.isoformat()})}"):
        _box(page, day).press("Tab")


def test_the_sums_follow_the_hours_as_they_are_typed(calendar: Page) -> None:
    """Rounded to the half hour as the server logs them, before anything is saved; past the cap, the
    month is said to be over it and counts as a month over."""
    _box(calendar, MONDAY).fill("7.5")

    expect(calendar.locator("[data-week-total='1']")).to_have_text("7.5 h")
    expect(calendar.locator("#month-total")).to_have_text("7.5 of 10 hours")
    expect(calendar.locator("#summary [data-figure]")).to_have_text("2.5")
    expect(calendar.locator("#summary [data-of]")).to_have_text("of 10 hours left in January")
    expect(_sum(calendar, 1)).to_have_text("19.5")
    expect(calendar.locator("[data-strip='1'] [data-strip-hours]")).to_have_text("7.5")

    _box(calendar, TUESDAY).fill("3.3")

    expect(calendar.locator("[data-week-total='1']")).to_have_text("11 h")
    expect(calendar.locator("#summary [data-figure]")).to_have_text("1")
    expect(calendar.locator("#summary [data-of]")).to_have_text("hour over the limit in January")
    expect(_sum(calendar, 0)).to_have_text("11")
    expect(_sum(calendar, 1)).to_have_text("23")
    expect(_sum(calendar, 2)).to_have_text("2")


def test_hours_typed_are_saved_as_the_box_is_left(calendar: Page, contract: Contract) -> None:
    """Written back as logged, and there again once the page is drawn anew."""
    _log(calendar, contract, TUESDAY, "3.3")

    expect(_box(calendar, TUESDAY)).to_have_value("3.5")
    assert LoggedHours.objects.get(contract=contract, date=TUESDAY).hours == decimal.Decimal("3.5")

    calendar.reload()

    expect(_box(calendar, TUESDAY)).to_have_value("3.5")
    expect(calendar.locator("#month-total")).to_have_text("3.5 of 10 hours")


def test_hours_refused_say_why_and_leave_the_day_as_it_was(
    calendar: Page, contract: Contract, page_errors: PageErrors
) -> None:
    """More than a day holds is refused by the server, in its words, and the box goes back to what was
    logged."""
    address = reverse("log_hours", kwargs={"pk": contract.pk, "date": MONDAY.isoformat()})
    page_errors.expect_refusal(address, 400)
    _log(calendar, contract, MONDAY, "6")

    _log(calendar, contract, MONDAY, "25")

    expect(calendar.locator("#toasts .toast-error")).to_have_text("5 Jan: Enter hours from 0.5 to 24.")
    expect(_box(calendar, MONDAY)).to_have_value("6")
    expect(calendar.locator("#month-total")).to_have_text("6 of 10 hours")
    assert LoggedHours.objects.get(contract=contract, date=MONDAY).hours == 6
