"""Logging in through the form, which every other browser test skips by putting the session in."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import PASSWORD

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser


def test_logging_in_returns_to_the_page_asked_for_saying_so(page: Page, user: User) -> None:
    """A page opened logged out asks to log in first, and comes back once logged in, with the toast
    the server left for it."""
    page.goto(reverse("settings"))

    page.get_by_label("Email").fill(user.email)
    page.get_by_label("Password", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="Log in").click()

    expect(page).to_have_url(reverse("settings"))
    expect(page.locator("#toasts")).to_contain_text("Logged in.")
