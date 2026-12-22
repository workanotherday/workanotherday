"""The seller form come back to through the browser's history, which loads it again and puts back what
its fields held (wad/party_form.html)."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Seller
from wad.tests.browser.conftest import dropdown, leave_and_come_back
from wad.tests.factories import make_seller

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page

pytestmark = pytest.mark.browser


@pytest.fixture
def seller(user: User) -> Seller:
    seller = make_seller(user, "PL")
    seller.nip = "5206611611"
    seller.business_started_on = datetime.date(2025, 1, 1)
    seller.first_month = datetime.date(2025, 7, 1)
    seller.taxes_enabled = True
    seller.save()

    return seller


@pytest.fixture
def form(logged_in: Page, seller: Seller) -> Page:
    logged_in.goto(reverse("seller_edit", kwargs={"pk": seller.pk}))

    return logged_in


def test_the_dates_shown_after_back_are_the_ones_stored_now(form: Page, seller: Seller) -> None:
    """The browser would put back the dates the form was left with, and saving it undo ones changed since."""
    started, first_month = datetime.date(2025, 3, 1), datetime.date(2026, 1, 1)
    Seller.objects.filter(pk=seller.pk).update(business_started_on=started, first_month=first_month)

    leave_and_come_back(form)

    expect(dropdown(form, "first_month_month")).to_contain_text("January")
    expect(form.locator("#first_month_year")).to_have_value("2026")
    expect(form.locator("#business_started_on")).to_have_value("2025-03-01")


def test_the_taxes_fields_follow_the_box_put_back(form: Page) -> None:
    form.get_by_label("Enable taxes").uncheck()

    leave_and_come_back(form)

    expect(form.get_by_label("Enable taxes")).not_to_be_checked()
    expect(form.locator("#business_started_on")).to_be_hidden()
    expect(form.locator("#business_started_on")).to_be_disabled()


def test_the_vat_answer_shown_is_the_one_put_back(form: Page) -> None:
    """Some browsers put a hidden field back too, which Chromium does not: the field is set here."""
    form.evaluate("""() => {
        document.getElementById('vat_registered').value = '1';
        window.dispatchEvent(new Event('pageshow'));
    }""")

    expect(form.get_by_role("button", name="Active VAT payer")).to_have_attribute("aria-current", "true")
    expect(form.get_by_role("button", name="Not registered")).to_have_attribute("aria-current", "false")
    expect(form.locator("#vat_registered_from")).to_be_visible()
