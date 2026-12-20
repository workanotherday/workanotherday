"""What the scripts do with an htmx answer whatever asked for it (wad/tests/browser/urls.py): the
toasts it carries, and the selects in markup it brings, or that are it."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.browser


@pytest.fixture
def page_asking(logged_in: Page, settings: Settings) -> Page:
    """A page of the application, served with the answers no page asks for."""
    settings.ROOT_URLCONF = "wad.tests.browser.urls"
    logged_in.goto(reverse("settings"))

    return logged_in


def test_what_an_answer_says_is_shown_in_toasts(page_asking: Page) -> None:
    """Something done in green, gone after a while, and something refused in red, kept until closed.
    Sent as a POST, which goes through only with the CSRF token every page gives htmx.

    Closed from the keyboard: the pointer left over a toast would keep it from fading."""
    page_asking.evaluate("url => htmx.ajax('POST', url, {target: 'main', swap: 'none'})", reverse("browser_tests_said"))

    done, refused = page_asking.locator("#toasts .toast-done"), page_asking.locator("#toasts .toast-error")
    expect(done).to_have_text("Seller saved.")
    expect(refused).to_have_text("Invoice not sent.")

    refused.get_by_role("button", name="Close").press("Enter")

    expect(refused).to_have_count(0)
    expect(done).to_have_count(0, timeout=10_000)


@pytest.mark.parametrize("answer", ["browser_tests_choice", "browser_tests_bare_choice"])
def test_a_select_in_markup_swapped_in_is_drawn_as_a_dropdown(page_asking: Page, answer: str) -> None:
    """Held in the markup, or the whole of it."""
    page_asking.evaluate("url => htmx.ajax('GET', url, {target: 'main', swap: 'beforeend'})", reverse(answer))

    choice = page_asking.get_by_role("button", name="Year 2026")
    expect(choice).to_be_visible()

    choice.click()
    page_asking.get_by_role("option", name="2027").click()

    expect(page_asking.get_by_role("button", name="Year 2027")).to_be_visible()
