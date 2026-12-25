"""A draft's form (static/js/invoice-form.js): its lines and their total, the due date following
the issue date and the terms, and the IBAN written in fours."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import choose, dropdown
from wad.tests.factories import make_buyer, make_contract, make_seller, store_invoice

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

pytestmark = pytest.mark.browser

# What the server writes money with between the thousands, a thin space: as an escape, since the
# character itself is hard to tell from a space.
GAP = "\u2009"


@pytest.fixture
def form(logged_in: Page, user: User) -> Page:
    """The form of December 2025's draft, holding one line of 18 days at CHF 800.00."""
    contract = make_contract(
        user, start_date=datetime.date(2025, 1, 1), end_date=datetime.date(2025, 12, 31), max_working_days=200
    )
    invoice = store_invoice(contract, month=datetime.date(2025, 12, 1))
    logged_in.goto(reverse("invoice_edit", kwargs={"pk": invoice.pk}))

    return logged_in


def _lines(page: Page) -> Locator:
    return page.locator("[data-line]")


def _total(page: Page) -> Locator:
    return page.locator("[data-total]")


def test_lines_added_and_removed_and_the_total_following_them(form: Page) -> None:
    """The total is worked out exactly: 1.5 at 33.33 is 49.995, rounded half up, where a float would
    make it 49.99. The bin is greyed on the line left last."""
    bins = form.get_by_role("button", name="Remove line")
    expect(_total(form)).to_have_text(f"CHF 14{GAP}400.00")
    expect(bins).to_be_disabled()

    form.get_by_role("button", name="Add line").click()
    added = _lines(form).nth(1)

    expect(added.get_by_label("Description")).to_be_focused()
    expect(bins.first).to_be_enabled()
    added.get_by_label("Quantity").fill("1.5")
    added.get_by_label("Price").fill("33.33")
    expect(_total(form)).to_have_text(f"CHF 14{GAP}450.00")

    bins.first.click()

    expect(_lines(form)).to_have_count(1)
    expect(_total(form)).to_have_text("CHF 50.00")
    expect(bins).to_be_disabled()

    choose(form, "currency", "EUR")

    expect(_total(form)).to_have_text("EUR 50.00")


def test_the_vat_follows_the_lines_of_a_taxed_draft(logged_in: Page, user: User) -> None:
    """Rounded half up on each line, as the server stores it: 23% of 0.50 is 0.115, so 0.12, and twice
    that is 0.24, where 23% of both together would be 0.23."""
    seller, buyer = make_seller(user, "PL"), make_buyer(user, "PL")
    seller.vat_registered_from = datetime.date(2025, 1, 1)
    seller.save()
    contract = make_contract(
        user,
        seller=seller,
        buyer=buyer,
        start_date=datetime.date(2025, 1, 1),
        end_date=datetime.date(2025, 12, 31),
        max_working_days=200,
    )
    invoice = store_invoice(contract, month=datetime.date(2025, 12, 1), currency="PLN")
    logged_in.goto(reverse("invoice_edit", kwargs={"pk": invoice.pk}))
    net, vat = logged_in.locator("[data-net]"), logged_in.locator("[data-vat]")

    expect(net).to_have_text(f"PLN 14{GAP}400.00")
    expect(vat).to_have_text(f"PLN 3{GAP}312.00")
    expect(_total(logged_in)).to_have_text(f"PLN 17{GAP}712.00")

    logged_in.get_by_role("button", name="Add line").click()
    _lines(logged_in).nth(1).get_by_label("Description").fill("Travel")
    for position in (0, 1):
        _lines(logged_in).nth(position).get_by_label("Quantity").fill("1")
        _lines(logged_in).nth(position).get_by_label("Price").fill("0.50")

    expect(net).to_have_text("PLN 1.00")
    expect(vat).to_have_text("PLN 0.24")
    expect(_total(logged_in)).to_have_text("PLN 1.24")

    logged_in.get_by_role("button", name="Save").click()
    expect(logged_in.get_by_role("row").filter(has_text="Total due")).to_contain_text("PLN 1.24")


def test_an_added_line_starts_as_an_item_and_is_saved_in_the_unit_chosen(form: Page) -> None:
    """Its unit is chosen from the list drawn over the select, as the first line's is."""
    expect(dropdown(form, "line-1-unit")).to_have_text("Day")

    for _ in range(2):
        form.get_by_role("button", name="Add line").click()
    expect(dropdown(form, "line-2-unit")).to_have_text("Item")

    choose(form, "line-3-unit", "Month")
    for position, description in ((1, "Travel"), (2, "Support")):
        added = _lines(form).nth(position)
        added.get_by_label("Description").fill(description)
        added.get_by_label("Quantity").fill("2")
        added.get_by_label("Price").fill("50")
    form.get_by_role("button", name="Save").click()

    rows = form.get_by_role("row")
    expect(rows.filter(has_text="Software development services")).to_contain_text("18\u00a0days")
    expect(rows.filter(has_text="Travel")).to_contain_text("2\u00a0items")
    expect(rows.filter(has_text="Support")).to_contain_text("2\u00a0months")


def test_the_due_date_follows_the_issue_date_and_the_terms(form: Page) -> None:
    """Each change to either works it out again, over a due date typed in; terms that are no whole
    number of days leave it."""
    due = form.get_by_label("Due date")

    form.get_by_label("Payment terms").fill("14")
    expect(due).to_have_value("2026-01-19")

    due.fill("2026-03-01")
    form.get_by_role("textbox", name="Issue date").fill("2026-01-20")
    expect(due).to_have_value("2026-02-03")

    form.get_by_label("Payment terms").fill("two weeks")
    expect(due).to_have_value("2026-02-03")


def test_the_iban_is_written_in_fours_once_left(form: Page) -> None:
    """Anything not shaped as an IBAN is left as typed, for the server to refuse."""
    iban = form.get_by_label("IBAN")

    iban.fill("pl61109010140000071219812874")
    iban.press("Tab")
    expect(iban).to_have_value("PL61 1090 1014 0000 0712 1981 2874")

    iban.fill("12 3456")
    iban.press("Tab")
    expect(iban).to_have_value("12 3456")
