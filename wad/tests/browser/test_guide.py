"""The guide's chapters list (static/js/guide.js): the section being read marked as the page scrolls,
and at the foot of the page, where the last sections cannot reach the top, the one a link led to."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

pytestmark = pytest.mark.browser


@pytest.fixture
def guide(page: Page) -> Page:
    """The chapter on invoices, its sections listed beside it."""
    page.goto(reverse("guide_chapter", args=["invoices"]))

    return page


def _sections(page: Page) -> Locator:
    return page.get_by_role("navigation", name="Guide").locator(".guide-toc-sections")


def _marked(page: Page) -> Locator:
    return _sections(page).locator('[aria-current="location"]')


def _at_foot(page: Page) -> bool:
    return page.evaluate("() => innerHeight + scrollY >= document.documentElement.scrollHeight - 2")


def test_the_section_scrolled_to_is_marked(guide: Page) -> None:
    """None above the first section's heading, which leaves the chapter marked; then the one whose
    heading was last scrolled past the header."""
    expect(_marked(guide)).to_have_count(0)
    expect(guide.get_by_role("link", name="Invoices", exact=True)).to_have_attribute("aria-current", "page")

    guide.get_by_role("heading", name="Issuing").evaluate("heading => heading.scrollIntoView()")

    expect(_marked(guide)).to_have_text("Issuing")

    guide.evaluate("() => scrollTo(0, 0)")

    expect(_marked(guide)).to_have_count(0)


def test_at_the_foot_the_last_section_is_marked(guide: Page) -> None:
    """Payment reminders and Corrections are too near the foot to reach the top."""
    guide.evaluate("() => scrollTo(0, document.documentElement.scrollHeight)")

    expect(_marked(guide)).to_have_text("Corrections")


def test_at_the_foot_the_section_a_link_led_to_is_marked(guide: Page) -> None:
    # Tall enough that the section can't reach the top.
    guide.set_viewport_size({"width": 1280, "height": 1200})
    _sections(guide).get_by_role("link", name="Payment reminders").click()

    expect(_marked(guide)).to_have_text("Payment reminders")
    assert _at_foot(guide)
