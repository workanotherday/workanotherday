"""A contract's form (static/js/contract-form.js, tracking.js): what the unit, the cap and the
email's wording each bring with them as they are chosen and typed."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Buyer, Seller, TimeOff
from wad.tests.browser.conftest import choose, dropdown, leave_and_come_back
from wad.tests.factories import PARTY_ADDRESS, make_contract

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Dialog, Page

pytestmark = pytest.mark.browser


@pytest.fixture
def form(logged_in: Page, user: User) -> Page:
    """The form, its seller and buyer chosen: until both are, it shows nothing past them."""
    Seller.objects.create(user=user, name="Modrzewiak IT", address=PARTY_ADDRESS, country="NL")
    Buyer.objects.create(
        user=user, name="Alderpine Systems", address=PARTY_ADDRESS, country="CH", email="ap@alderpine.example"
    )
    logged_in.goto(reverse("contract_create"))
    time = logged_in.get_by_role("heading", name="Time")
    expect(time).to_be_hidden()

    choose(logged_in, "seller", "Modrzewiak IT")
    choose(logged_in, "buyer", "Alderpine Systems")

    expect(time).to_be_visible()
    return logged_in


def test_the_unit_decides_the_cap_and_the_rate_asked_for(form: Page) -> None:
    days, hours = form.get_by_label("Max working days a year"), form.get_by_label("Max hours a month")
    expect(days).to_be_visible()
    expect(hours).to_be_hidden()
    expect(form.get_by_text("Day rate")).to_be_visible()

    form.get_by_role("button", name="Hours", exact=True).click()

    expect(days).to_be_hidden()
    expect(hours).to_be_visible()
    expect(form.get_by_text("Hourly rate")).to_be_visible()
    expect(form.locator("#unit-value")).to_have_value("hour")


def test_not_tracked_asks_for_no_limit_hours_or_rate(form: Page) -> None:
    """Only the currency is left of the rate, under a label of its own."""
    hidden = (
        form.get_by_label("Max working days a year"),
        form.get_by_label("Max hours a month"),
        form.get_by_label("Hours in a working day"),
        form.locator("#rate"),
        form.get_by_text("Day rate"),
        form.get_by_text("Hourly rate"),
    )
    label = form.locator("label[for=currency]")
    expect(label).to_be_hidden()

    form.get_by_role("button", name="Not tracked", exact=True).click()

    for each in hidden:
        expect(each).to_be_hidden()
    expect(label).to_be_visible()
    expect(dropdown(form, "currency")).to_be_visible()
    expect(form.locator("#unit-value")).to_have_value("none")

    form.get_by_role("button", name="Days", exact=True).click()

    expect(form.locator("#rate")).to_be_visible()
    expect(label).to_be_hidden()


def test_each_85_rate_says_which_services_rise_to_125(form: Page) -> None:
    """Only beside those rates: it is no concern of a contract at another."""
    Seller.objects.update(country="PL", taxes_enabled=True)
    form.reload()
    choose(form, "seller", "Modrzewiak IT")
    choose(form, "buyer", "Alderpine Systems")
    plain, rising = form.get_by_text("choose 8.5% / 12.5%"), form.get_by_text("not programming")
    expect(form.get_by_role("heading", name="Taxes")).to_be_visible()
    expect(plain).to_be_hidden()
    expect(rising).to_be_hidden()

    choose(form, "ryczalt_rate", "8.5% · Other services")
    expect(plain).to_be_visible()
    expect(rising).to_be_hidden()

    # By a part of its name: `option` matches by a pattern, which Playwright cannot read a slash in.
    dropdown(form, "ryczalt_rate").click()
    form.get_by_role("option", name="Scientific R&D").click()
    expect(plain).to_be_hidden()
    expect(rising).to_be_visible()


def test_the_choices_made_before_leaving_are_the_ones_shown_after_back(form: Page) -> None:
    """The browser loads the page again and puts back what its fields held."""
    choose(form, "currency", "EUR")

    leave_and_come_back(form)

    for field, chosen in (("seller", "Modrzewiak IT"), ("buyer", "Alderpine Systems"), ("currency", "EUR")):
        expect(dropdown(form, field)).to_contain_text(chosen)
    expect(form.get_by_role("heading", name="Time")).to_be_visible()


def test_the_cap_says_the_days_off_it_leaves(form: Page) -> None:
    """Against 2026's 261 weekdays; none typed is no limit, and says nothing."""
    cap, left = form.get_by_label("Max working days a year"), form.locator("#cap-left")

    cap.fill("220")
    expect(left).to_have_text("leaves 41 days off a year")

    cap.fill("300")
    expect(left).to_have_text("leaves 0 days off a year")

    cap.fill("")
    expect(left).to_be_hidden()


def test_the_email_previews_follow_the_wording(form: Page) -> None:
    """The placeholders filled in as the latest invoice would have them, the parties' names from the
    choice made, and a doubled brace written as one. Wording left empty previews the application's
    own."""
    expect(form.locator("#preview-to")).to_have_text("ap@alderpine.example")
    expect(form.locator("#preview-subject")).to_have_text("Invoice 202512-1 from Modrzewiak IT")

    form.locator("#invoice_email_subject").fill("{seller_name} bills {buyer_name} for {period}")
    form.locator("#reminder_email_body").fill("Dear {buyer_name},\n{{nothing}} is filled in here.")

    expect(form.locator("#preview-subject")).to_have_text("Modrzewiak IT bills Alderpine Systems for December 2025")
    expect(form.locator("#preview-reminder-body")).to_have_text("Dear Alderpine Systems,\n{nothing} is filled in here.")

    form.get_by_label("Email invoices").uncheck()

    expect(form.get_by_role("heading", name="Invoice email")).to_be_hidden()


def test_a_change_that_deletes_days_off_asks_first(logged_in: Page, user: User) -> None:
    """Days off outside the contract's dates go when the hours in a working day change. Dismissed,
    nothing is sent, and with the hours put back nothing is asked."""
    contract = make_contract(
        user, name="Alderpine", start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 6, 30)
    )
    TimeOff.objects.create(contract=contract, date=datetime.date(2026, 9, 3), hours=8)
    logged_in.goto(reverse("contract_settings", kwargs={"pk": contract.pk}))
    hours, save = logged_in.get_by_label("Hours in a working day"), logged_in.get_by_role("button", name="Save")
    asked: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    logged_in.on("dialog", dismiss)
    hours.fill("6")
    save.click()
    assert asked == ["This change deletes 1 day off outside the contract's dates, on 3 Sep. Save it?"]
    assert contract.time_off.exists()

    hours.fill("8")
    save.click()
    expect(logged_in.get_by_text("Contract saved.")).to_be_visible()
    assert len(asked) == 1
    assert contract.time_off.exists()

    logged_in.remove_listener("dialog", dismiss)
    logged_in.goto(reverse("contract_settings", kwargs={"pk": contract.pk}))
    hours.fill("6")
    logged_in.once("dialog", lambda dialog: dialog.accept())
    save.click()
    expect(logged_in.get_by_text("Contract saved.")).to_be_visible()
    assert not contract.time_off.exists()
