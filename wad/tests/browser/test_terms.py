"""The glossary's terms marked in the text (static/js/terms.js): opened by a press and left alone by
the pointer, closed by another press, a press elsewhere or Escape, and in a dialog or a table
scrolling sideways placed against the window so neither cuts it off.
"""

from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Seller, TaxReturn
from wad.tests.browser.conftest import scrolled_to
from wad.tests.test_pit28 import RESIDENCE

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

    from wad.tests.http import Publisher

pytestmark = pytest.mark.browser


@pytest.fixture
def guide(page: Page) -> Page:
    """The guide's chapter on invoices, its first term VAT."""
    page.goto(reverse("guide_chapter", args=["invoices"]))

    return page


def _term(page: Page, name: str) -> Locator:
    return page.get_by_role("button", name=name, exact=True).first


def _panel(term: Locator) -> Locator:
    """What the term opens, beside it."""
    return term.locator("xpath=..").locator(".term-panel")


def test_a_press_opens_a_term_and_another_closes_it(guide: Page) -> None:
    """The pointer alone does not open it, nor close it as it leaves."""
    vat = _term(guide, "VAT")
    vat.hover()

    expect(_panel(vat)).to_be_hidden()

    vat.click()

    expect(_panel(vat)).to_be_visible()
    expect(_panel(vat)).to_contain_text("Value added tax")
    expect(vat).to_have_attribute("aria-expanded", "true")

    guide.mouse.move(0, 0)

    expect(_panel(vat)).to_be_visible()

    vat.click()

    expect(_panel(vat)).to_be_hidden()
    expect(vat).to_have_attribute("aria-expanded", "false")


def test_another_term_pressed_closes_the_one_open(guide: Page) -> None:
    vat, nbp = _term(guide, "VAT"), _term(guide, "NBP")
    vat.click()

    nbp.click()

    expect(_panel(vat)).to_be_hidden()
    expect(_panel(nbp)).to_be_visible()


def test_a_press_elsewhere_or_escape_closes_it_and_a_press_in_it_does_not(guide: Page) -> None:
    vat = _term(guide, "VAT")
    vat.click()
    _panel(vat).click()

    expect(_panel(vat)).to_be_visible()

    guide.get_by_role("heading", level=1).click()

    expect(_panel(vat)).to_be_hidden()

    vat.click()
    guide.keyboard.press("Escape")

    expect(_panel(vat)).to_be_hidden()


def test_a_term_is_pressed_from_the_keyboard(guide: Page) -> None:
    vat = _term(guide, "VAT")

    vat.press("Enter")

    expect(_panel(vat)).to_be_visible()

    vat.press("Space")

    expect(_panel(vat)).to_be_hidden()


@pytest.fixture
def seller(user: User, publisher: Publisher) -> Seller:
    """One whose PIT-28 for 2025 is filed."""
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. Przykladowa 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
        first_name="Tomasz",
        last_name="Sarniecki",
        date_of_birth=datetime.date(1985, 3, 14),
        kod_urzedu="0225",
        business_started_on=datetime.date(2024, 1, 1),
        taxes_enabled=True,
        **RESIDENCE,
    )
    TaxReturn.objects.create(
        seller=seller, year=2025, state=TaxReturn.State.FILED, filed_on=datetime.date(2025, 12, 30), upo="<UPO/>"
    )
    for year in (2025, 2026):
        publisher.add_country_year("PL", year)

    return seller


@pytest.fixture
def correction(logged_in: Page, seller: Seller) -> Page:
    """The PIT-28 tab of 2025, which offers to produce a correction in a dialog, the pouczenia it accepts
    a term at the foot of the dialog's form."""
    logged_in.goto(reverse("tax_return_list", kwargs={"pk": seller.pk, "year": 2025}))
    logged_in.get_by_role("button", name="Produce a correction").click()

    return logged_in


def test_in_a_dialog_it_is_shown_whole(correction: Page) -> None:
    """Placed against the window: hanging below the dialog's foot, it would be cut off."""
    pouczenia = _term(correction, "pouczenia")
    pouczenia.click()

    expect(_panel(pouczenia)).to_be_in_viewport(ratio=1)


@pytest.fixture
def table(logged_in: Page, seller: Seller) -> Locator:
    """The months on the Overview of 2025, in a table that scrolls sideways, each with terms in its status."""
    logged_in.goto(reverse("obligations", kwargs={"pk": seller.pk, "year": 2025}))

    return logged_in.locator(".overflow-x-auto", has=logged_in.locator("tr[data-opens-url]"))


@pytest.mark.parametrize("block", ["center", "end"])
def test_in_a_table_scrolling_sideways_it_is_shown_whole_until_the_page_scrolls(
    table: Locator, page: Page, block: str
) -> None:
    """Placed against the window too: under the term, or over it at the foot of the window. Closed as
    the page scrolls, which would leave it behind. The window is low, for its foot to be in reach."""
    page.set_viewport_size({"width": 1280, "height": 480})
    term = scrolled_to(table.locator(".term-button").first, block)
    term.click()
    panel = _panel(term)

    expect(panel).to_be_in_viewport(ratio=1)

    page.mouse.wheel(0, 100)

    expect(panel).to_be_hidden()


def test_a_press_in_the_panel_of_a_term_in_a_table_taking_the_focus_leaves_it_open(table: Locator) -> None:
    """As a table scrolled from the keyboard does, which none of the application's is."""
    table.evaluate("element => element.tabIndex = 0")
    term = scrolled_to(table.locator(".term-button").first, "center")
    term.click()

    _panel(term).click()

    expect(table).to_be_focused()
    expect(_panel(term)).to_be_visible()


def test_a_press_in_a_panel_does_not_follow_the_link_of_the_row_it_is_in(table: Locator, page: Page) -> None:
    """DRA in a month's status on the Overview, whose row opens the month."""
    overview = page.url
    row = table.locator("tr[data-opens-url]").first
    term = row.locator("td").last.locator(".term-button").first
    term.click()

    _panel(term).click()

    expect(_panel(term)).to_be_visible()
    expect(page).to_have_url(overview)


def test_escape_closes_a_term_before_the_dialog_it_is_in(correction: Page) -> None:
    pouczenia = _term(correction, "pouczenia")
    pouczenia.click()

    correction.keyboard.press("Escape")

    expect(_panel(pouczenia)).to_be_hidden()
    expect(correction.get_by_role("dialog")).to_be_visible()

    correction.keyboard.press("Escape")

    expect(correction.get_by_role("dialog")).to_be_hidden()


@pytest.fixture
def seller_form(logged_in: Page) -> Page:
    """New seller with its taxes enabled, whose Województwo label names a dropdown and Chorobowe's
    holds a checkbox."""
    logged_in.goto(reverse("seller_create"))
    logged_in.locator("#taxes_enabled").check()

    return logged_in


def test_a_term_in_a_dropdowns_label_opens_without_the_focus_leaving_it(seller_form: Page) -> None:
    """Pressing the rest of the label moves the focus to the dropdown."""
    term = _term(seller_form, "Województwo")

    term.press("Enter")

    expect(_panel(term)).to_be_visible()
    expect(term).to_be_focused()


def test_a_term_in_a_checkboxs_label_leaves_the_box_as_it_is(seller_form: Page) -> None:
    term = _term(seller_form, "Chorobowe")

    term.click()

    expect(_panel(term)).to_be_visible()
    expect(seller_form.locator("#chorobowe")).not_to_be_checked()


def test_a_press_in_a_terms_panel_leaves_the_field_of_its_label(seller_form: Page) -> None:
    """A checkbox not ticked and a dropdown not focused, the panel kept open."""
    for name in ("Chorobowe", "Województwo"):
        term = _term(seller_form, name)
        term.click()

        _panel(term).click()

        expect(_panel(term)).to_be_visible()

    expect(seller_form.locator("#chorobowe")).not_to_be_checked()
    expect(seller_form.locator("#residence_voivodeship")).not_to_be_focused()


def test_moving_on_to_a_field_closes_the_term_in_its_label(seller_form: Page) -> None:
    """Left open, its entry would be read out as part of the field's name."""
    term = _term(seller_form, "NIP")
    term.click()

    seller_form.locator("#nip").focus()

    expect(_panel(term)).to_be_hidden()
    expect(seller_form.locator("#nip")).to_have_accessible_name(re.compile(r"^NIP\b.{0,3}$"))
