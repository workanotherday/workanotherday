"""The dropdowns static/js/dropdown.js draws over a select: chosen with the pointer and from the
keyboard, searched, narrowed by a script hiding options, put back by a form's reset, and the action
under the list that makes what it does not hold yet.

On /design/, Country holds four countries, the Netherlands chosen, and Add country under them.
"""

from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import dropdown
from wad.tests.factories import make_seller

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

pytestmark = pytest.mark.browser


def _options(page: Page, name: str) -> Locator:
    return page.get_by_role("listbox", name=name)


def test_chosen_with_the_pointer(design: Page) -> None:
    """The list opens with the choice ticked; a press on another chooses it and closes the list,
    and the select under the button holds it."""
    design.get_by_role("button", name="Country Netherlands").click()
    options = _options(design, "Country")

    expect(options.get_by_role("option", name="Netherlands")).to_have_attribute("aria-selected", "true")

    options.get_by_role("option", name="Germany").click()

    expect(options).to_be_hidden()
    expect(design.get_by_role("button", name="Country Germany")).to_be_focused()
    expect(design.locator("#specimen-country")).to_have_value("DE")


def test_a_press_elsewhere_closes_the_list(design: Page) -> None:
    """On the page, or on another dropdown, which opens its own instead: one list is open at a time."""
    design.get_by_role("button", name="Country Netherlands").click()
    design.get_by_role("heading", name="Fields", exact=True).click()

    expect(_options(design, "Country")).to_be_hidden()

    design.get_by_role("button", name="Country Netherlands").click()
    design.get_by_role("button", name="Invoice Choose an invoice").click()

    expect(_options(design, "Country")).to_be_hidden()
    expect(_options(design, "Invoice")).to_be_visible()
    expect(design.get_by_role("button", name="Country Netherlands")).to_be_visible()


def test_chosen_from_the_keyboard(design: Page) -> None:
    """As the browser's own select: Down opens the list at the choice, the arrows, Home and End move
    through it, the action last, a letter goes to the next option starting with it, and Enter
    chooses, the focus back on the button."""
    country = design.get_by_role("button", name="Country Netherlands")
    options = _options(design, "Country")

    country.press("ArrowDown")
    expect(options.get_by_role("option", name="Netherlands")).to_be_focused()

    design.keyboard.press("ArrowDown")
    expect(options.get_by_role("option", name="Germany")).to_be_focused()

    design.keyboard.press("End")
    expect(design.get_by_role("button", name="Add country")).to_be_focused()

    design.keyboard.press("Home")
    expect(options.get_by_role("option", name="Poland")).to_be_focused()

    design.keyboard.press("s")
    expect(options.get_by_role("option", name="Switzerland")).to_be_focused()

    design.keyboard.press("Enter")
    expect(options).to_be_hidden()
    expect(design.get_by_role("button", name="Country Switzerland")).to_be_focused()
    expect(design.locator("#specimen-country")).to_have_value("CH")


def test_escape_closes_the_list_and_leaves_the_choice(design: Page) -> None:
    country = design.get_by_role("button", name="Country Netherlands")
    country.press("ArrowDown")
    design.keyboard.press("ArrowDown")

    design.keyboard.press("Escape")

    expect(_options(design, "Country")).to_be_hidden()
    expect(country).to_be_focused()
    expect(design.locator("#specimen-country")).to_have_value("NL")


@pytest.fixture
def seller_form(logged_in: Page) -> Page:
    """A new seller's form with taxes enabled, which asks for the tax office, and the home address's
    województwo the offices are narrowed to (static/js/taxpayer.js)."""
    logged_in.goto(reverse("seller_create"))
    logged_in.get_by_label("Enable taxes").check()

    return logged_in


def test_a_long_list_is_searched_as_it_is_typed(seller_form: Page) -> None:
    """A letter typed on the button opens the list and goes into its search, which finds a name
    with every word in it, written with or without its accents, and Enter chooses the first found."""
    seller_form.get_by_role("button", name="Tax office", exact=True).press("l")
    search = seller_form.get_by_role("searchbox", name="Search")

    expect(search).to_be_focused()
    expect(search).to_have_value("l")

    search.press_sequentially("odz gorna")
    options = _options(seller_form, "Tax office").get_by_role("option")

    expect(options).to_have_text(
        ["Pierwszy Urząd Skarbowy Łódź-Górna łódzkie", "Drugi Urząd Skarbowy Łódź-Górna łódzkie"], use_inner_text=True
    )

    search.press("Enter")

    expect(seller_form.get_by_role("button", name="Tax office Pierwszy Urząd Skarbowy Łódź-Górna")).to_be_focused()


def test_options_hidden_by_a_script_are_left_out(seller_form: Page) -> None:
    """With dolnośląskie chosen as the województwo, the tax offices are its own: the others are not
    in the list, and not found by its search."""
    dropdown(seller_form, "residence_voivodeship").click()
    seller_form.get_by_role("searchbox", name="Search").fill("dolnoslaskie")
    seller_form.keyboard.press("Enter")
    seller_form.get_by_role("button", name="Tax office", exact=True).click()
    offices = _options(seller_form, "Tax office").get_by_role("option").filter(has_text="Urząd Skarbowy")

    expect(offices).to_have_count(33)
    expect(offices.filter(has_not_text="dolnośląskie")).to_have_count(0)

    seller_form.get_by_role("searchbox", name="Search").fill("lublin")

    offered = seller_form.locator(".dropdown-list", has=_options(seller_form, "Tax office"))
    expect(offered.get_by_text("No matches")).to_be_visible()
    expect(offices.filter(visible=True)).to_have_count(0)


@pytest.fixture
def contract_form(logged_in: Page, user: User) -> Page:
    """A new contract's form, its Seller offering the account's one seller and Add seller, which
    opens a dialog with a Country of its own (wad/_contract_party_dialogs.html)."""
    make_seller(user)
    logged_in.goto(reverse("contract_create"))

    return logged_in


def _add_seller(page: Page) -> Locator:
    """The dialog Add seller, chosen under the Seller's list, opens."""
    page.get_by_role("button", name="Seller Choose a seller").click()
    page.get_by_role("button", name="Add seller").click()

    return page.get_by_role("dialog", name="New seller")


def test_the_action_under_the_list_makes_what_it_does_not_hold(contract_form: Page) -> None:
    """Add seller opens its dialog and leaves the choice as it was. The seller made is chosen, and
    the dialog's form, put back by its reset, shows Poland again the next time it opens."""
    dialog = _add_seller(contract_form)

    expect(dialog).to_be_visible()
    expect(contract_form.get_by_role("button", name="Seller Choose a seller")).to_be_visible()

    dialog.get_by_label("Name").fill("Muster GmbH")
    dialog.get_by_role("button", name="Country Poland").click()
    dialog.get_by_role("searchbox", name="Search").fill("germany")
    contract_form.keyboard.press("Enter")
    dialog.get_by_label("Address").fill("Musterstrasse 1\n10115 Berlin")
    dialog.get_by_role("button", name="Add seller").click()

    expect(dialog).to_be_hidden()
    expect(contract_form.get_by_role("button", name="Seller Muster GmbH")).to_be_visible()

    contract_form.get_by_role("button", name="Seller Muster GmbH").click()
    contract_form.get_by_role("button", name="Add seller").click()

    expect(dialog.get_by_role("button", name="Country Poland")).to_be_visible()


def test_a_list_in_a_dialog_is_shown_whole_and_escape_closes_only_it(contract_form: Page) -> None:
    """Placed over the page against its button, as the dialog would cut it off; Escape closes the
    list, not the dialog, and the focus goes back to the button."""
    dialog = _add_seller(contract_form)
    country = dialog.get_by_role("button", name="Country Poland")
    country.click()
    shown = contract_form.locator(f"#{country.get_attribute('aria-controls')}")

    expect(shown).to_be_in_viewport(ratio=1)

    contract_form.keyboard.press("Escape")

    expect(shown).to_be_hidden()
    expect(dialog).to_be_visible()
    expect(country).to_be_focused()


def test_a_year_left_for_another_shows_its_own_after_back(logged_in: Page, user: User) -> None:
    """The browser puts back the year chosen, which is the page left for, not this one."""
    seller = make_seller(user, "PL")
    seller.business_started_on = seller.first_month = datetime.date(2025, 1, 1)
    seller.taxes_enabled = True
    seller.save()
    address = reverse("obligations", kwargs={"pk": seller.pk, "year": 2025})
    logged_in.goto(address)

    logged_in.get_by_role("button", name="Year 2025").click()
    _options(logged_in, "Year").get_by_role("option", name="2026").click()
    expect(logged_in.get_by_role("button", name="Year 2026")).to_be_visible()
    logged_in.go_back()

    expect(logged_in).to_have_url(re.compile(re.escape(address)))
    expect(logged_in.get_by_role("button", name="Year 2025")).to_be_visible()
    expect(logged_in.get_by_label("Year", exact=True).locator("option:checked")).to_have_text("2025")
