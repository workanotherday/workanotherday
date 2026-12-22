"""The seller form's own script (wad/party_form.html): what it shows as its boxes are ticked."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser


def test_a_job_or_a_pension_is_asked_for_only_once_its_box_is_ticked(logged_in: Page) -> None:
    """Out of sight its fields are disabled, so they are not sent and the server takes it off."""
    logged_in.goto(reverse("seller_create"))
    logged_in.locator("#taxes_enabled").check()
    box = logged_in.get_by_label("Also insured through a job or a pension")
    first = logged_in.locator("#insured_elsewhere_from")
    expect(first).to_be_hidden()

    box.check()
    expect(first).to_be_visible()
    expect(first).to_be_enabled()

    box.uncheck()
    expect(first).to_be_hidden()
    expect(first).to_be_disabled()
