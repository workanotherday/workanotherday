"""What a field or a card means, behind the mark beside its name (static/js/hint.js): opened by a
press on the mark, one at a time, closed by the next press anywhere or Escape, and kept on the
screen."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import scrolled_to

if TYPE_CHECKING:
    from playwright.sync_api import FloatRect, Locator, Page

pytestmark = pytest.mark.browser


def _first_gap(page: Page, block: str = "nearest") -> Locator:
    """The first Gap in /design/'s table of differences, which opens a hint, scrolled to (`block`)."""
    return scrolled_to(page.get_by_role("button", name="Gap").first, block)


def test_a_press_on_the_mark_opens_it_and_the_next_closes_it(design: Page) -> None:
    mark = design.get_by_role("button", name="About the email address")
    hint = design.get_by_text("Replies to invoices come to this address.")

    mark.click()

    expect(hint).to_be_visible()
    expect(mark).to_have_attribute("aria-expanded", "true")

    mark.click()

    expect(hint).to_be_hidden()
    expect(mark).to_have_attribute("aria-expanded", "false")


def test_a_press_elsewhere_or_escape_closes_it(design: Page) -> None:
    mark = design.get_by_role("button", name="About the email address")
    hint = design.get_by_text("Replies to invoices come to this address.")

    mark.click()
    design.get_by_role("heading", name="Fields", exact=True).click()

    expect(hint).to_be_hidden()

    mark.click()
    design.keyboard.press("Escape")

    expect(hint).to_be_hidden()


def test_one_is_open_at_a_time(design: Page) -> None:
    """The Gap in a table of differences opens a hint too."""
    design.get_by_role("button", name="About the email address").click()
    gap = _first_gap(design)
    gap.click()

    expect(design.get_by_text("Replies to invoices come to this address.")).to_be_hidden()
    expect(gap).to_have_attribute("aria-expanded", "true")


@pytest.mark.parametrize("block", ["center", "end"])
def test_in_a_table_scrolling_sideways_it_is_shown_whole_until_the_page_scrolls(design: Page, block: str) -> None:
    """Placed over the page against its mark, as the table would cut it off: under it, or over it at
    the foot of the window. Closed as the page scrolls, which would leave it behind."""
    gap = _first_gap(design, block)
    gap.click()
    hint = design.locator(f"#{gap.get_attribute('aria-controls')}")

    expect(hint).to_be_in_viewport(ratio=1)

    design.mouse.wheel(0, 100)

    expect(hint).to_be_hidden()


def test_in_a_table_scrolling_sideways_it_opens_on_the_roomier_side_where_neither_fits(design: Page) -> None:
    """In a window too short for the hint above its mark or below it, the side with more room: above,
    the mark standing 70 pixels down a window 150 high, under the header."""
    design.set_viewport_size({"width": 1280, "height": 150})
    gap = design.get_by_role("button", name="Gap").first
    gap.evaluate("gap => { gap.scrollIntoView({block: 'start'}); scrollBy(0, -70); }")
    scrolled_to(gap)
    gap.click()
    hint = design.locator(f"#{gap.get_attribute('aria-controls')}")

    expect(hint).to_be_visible()
    assert _box(hint)["y"] + _box(hint)["height"] <= _box(gap)["y"]


def test_in_a_table_scrolling_sideways_it_closes_as_the_table_scrolls(design: Page) -> None:
    """On a phone, where the table is wider than its card: scrolled under the hint, it would leave
    the hint standing apart from its mark."""
    design.set_viewport_size({"width": 390, "height": 844})
    gap = _first_gap(design, "center")
    gap.click()
    hint = design.locator(f"#{gap.get_attribute('aria-controls')}")

    expect(hint).to_be_visible()

    gap.locator("xpath=ancestor::*[@data-clips]").evaluate("table => table.scrollBy(-50, 0)")

    expect(hint).to_be_hidden()


def test_on_a_phone_it_is_moved_left_to_stay_on_the_screen(logged_in: Page) -> None:
    """The tax office's mark, past the middle of a phone's screen, with a hint as wide as most of it."""
    logged_in.set_viewport_size({"width": 390, "height": 844})
    logged_in.goto(reverse("seller_create"))
    logged_in.get_by_label("Enable taxes").check()

    logged_in.get_by_role("button", name="About the tax office").click()

    expect(logged_in.get_by_text("The office for your home address.")).to_be_in_viewport(ratio=1)


def _box(element: Locator) -> FloatRect:
    box = element.bounding_box()
    assert box is not None

    return box
