"""The seller form's own script (wad/party_form.html): what it shows as its boxes are ticked, and as it
is come back to through the browser's history, which loads it again and puts back what its fields held."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Seller
from wad.tests.browser.conftest import choose, dropdown, leave_and_come_back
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


def test_the_job_or_pension_chosen_stays_within_a_phone_s_width(logged_in: Page) -> None:
    """The longest choice is wider than a phone, and is cut rather than widening the fields."""
    logged_in.set_viewport_size({"width": 390, "height": 844})
    logged_in.goto(reverse("seller_create"))
    logged_in.locator("#taxes_enabled").check()
    logged_in.get_by_label("Also insured through a job or a pension").check()
    choose(logged_in, "insured_elsewhere", "A renta, except z tytułu niezdolności do pracy or socjalna")

    for field in (dropdown(logged_in, "insured_elsewhere"), logged_in.locator("#insured_elsewhere_from")):
        box = field.bounding_box()
        assert box is not None
        assert box["x"] + box["width"] <= 390


def test_suspensions_are_added_removed_and_saved(form: Page, seller: Seller) -> None:
    """A row each, whose fields keep apart from those of every row before, and the last bin takes all off."""
    box = form.get_by_label("Suspended in CEIDG")
    first, resumed = form.get_by_label("Suspended from"), form.get_by_label("Resumed on")
    add, bins = form.get_by_role("button", name="Add suspension"), form.get_by_role("button", name="Remove suspension")
    save = form.get_by_role("button", name="Save")
    expect(first).to_be_hidden()

    box.check()
    first.fill("2025-08-10")
    resumed.fill("2025-08-20")
    add.click()
    expect(first).to_have_count(2)
    expect(first.nth(1)).to_be_focused()
    first.nth(1).fill("2025-11-01")
    save.click()

    refused = form.locator("#resumed_on-1")
    expect(refused).to_have_accessible_description(
        "Enter 9 September 2025 or later: a suspension lasts at least 30 days."
    )
    refused.fill("2025-09-20")
    bins.nth(1).click()
    add.click()
    expect(first.nth(1)).to_have_id("suspended_on-3")
    first.nth(1).fill("2025-12-01")
    save.click()

    expect(form.get_by_text("Seller saved.")).to_be_visible()
    days = seller.suspensions.values_list("suspended_on", "resumed_on")
    assert list(days) == [
        (datetime.date(2025, 8, 10), datetime.date(2025, 9, 20)),
        (datetime.date(2025, 12, 1), None),
    ]

    bins.nth(1).click()
    bins.click()
    expect(box).not_to_be_checked()
    expect(first).to_be_hidden()
    save.click()

    expect(form.get_by_text("Seller saved.")).to_be_visible()
    assert not seller.suspensions.exists()


def test_a_suspension_taken_off_takes_its_refusal_with_it(form: Page) -> None:
    form.get_by_label("Suspended in CEIDG").check()
    form.get_by_role("button", name="Save").click()
    refusal = form.locator("[data-suspensions]").get_by_text("Enter the first suspended day.")
    expect(refusal).to_be_visible()

    form.get_by_role("button", name="Remove suspension").click()
    form.get_by_label("Suspended in CEIDG").check()

    expect(form.get_by_label("Suspended from")).to_be_visible()
    expect(refusal).to_have_count(0)


def test_a_suspension_stays_within_a_phone_s_width(form: Page) -> None:
    """The days stand one over the other, the bin beside the first."""
    form.set_viewport_size({"width": 390, "height": 844})
    form.get_by_label("Suspended in CEIDG").check()

    first, resumed = form.get_by_label("Suspended from").bounding_box(), form.get_by_label("Resumed on").bounding_box()
    removes = form.get_by_role("button", name="Remove suspension").bounding_box()
    assert first is not None
    assert resumed is not None
    assert removes is not None
    assert resumed["x"] == first["x"]
    assert resumed["y"] > first["y"]
    assert first["x"] + first["width"] < removes["x"]
    assert removes["x"] + removes["width"] <= 390
