"""The setup wizard (static/js/setup.js, seller-lookup.js, taxpayer.js): its pages opened one at a
time as each is checked, Find my business filling Business from CEIDG's stand-in, and the tax
offices offered for the home address's województwo."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import choose, dropdown, leave_and_come_back, option
from wad.tests.test_ceidg import CORRESPONDENCE_ADDRESS, KEY, NIP, OTHER_NIP, business_entry

if TYPE_CHECKING:
    from playwright.sync_api import Dialog, Locator, Page
    from pytest_django.fixtures import Settings

    from wad.tests.http import Publisher

pytestmark = pytest.mark.browser

# The register's details of the business under NIP, as Find my business puts them in.
ADDRESS = "ul. Krucza 149/7\n00-522 Warszawa"
WARSAW_OFFICE = "Pierwszy Urząd Skarbowy Warszawa-Śródmieście"
OPOLE_OFFICE = "Urząd Skarbowy w Kędzierzynie-Koźlu"


@pytest.fixture
def setup(logged_in: Page) -> Page:
    """The wizard, which an account with no seller yet is sent to."""
    logged_in.goto(reverse("setup"))

    return logged_in


@pytest.fixture
def lookup(settings: Settings, publisher: Publisher) -> Publisher:
    """Find my business offered, CEIDG's stand-in holding a sole trader under NIP, and under OTHER_NIP
    another, in Wrocław, whose entry gives no REGON."""
    settings.CEIDG_API_KEY = KEY
    publisher.add_business(NIP, business_entry())
    publisher.add_business(
        OTHER_NIP,
        business_entry(
            nazwa="Anna Jesionczyk Consulting",
            adresDzialalnosci=CORRESPONDENCE_ADDRESS,
            wlasciciel={"imie": "Anna", "nazwisko": "Jesionczyk", "nip": OTHER_NIP},
        ),
    )

    return publisher


def _heading(page: Page, name: str) -> Locator:
    return page.get_by_role("heading", name=name, exact=True)


def _press(page: Page, name: str) -> None:
    page.get_by_role("button", name=name, exact=True).click()


def _find_my_business(page: Page, nip: str) -> None:
    """Type `nip` and look it up, until the lookup has filled the form and said it found the business.

    Typing the NIP, and the press, take away what an earlier lookup said."""
    page.locator("#nip").fill(nip)
    _press(page, "Find my business")
    expect(page.locator("#ceidg-notice")).to_have_text("Found your business.")


def test_continue_checks_the_page_before_moving_on_and_back_goes_back(setup: Page) -> None:
    """A field left empty is drawn as refused and the page stays; filled in, Continue opens the next
    page with its title focused, and the list of steps follows."""
    _press(setup, "No")
    _press(setup, "Continue")

    expect(setup.locator("#nip")).to_have_attribute("aria-invalid", "true")
    expect(setup.locator("#nip-error")).to_be_visible()
    expect(_heading(setup, "Invoicing")).to_be_hidden()

    setup.locator("#nip").fill(NIP)
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill(ADDRESS)
    _press(setup, "Continue")

    expect(_heading(setup, "Invoicing")).to_be_focused()
    expect(setup.locator("#nip-error")).to_have_count(0)
    expect(setup.locator(".steps [aria-current=step]")).to_contain_text("Invoicing")
    expect(setup.locator(".steps [data-step=business]")).to_have_class(re.compile(r"\bstep-done\b"))

    _press(setup, "Back")

    expect(_heading(setup, "Your business")).to_be_focused()
    expect(_heading(setup, "Invoicing")).to_be_hidden()
    expect(setup.locator("#name")).to_have_value("Modrzewiak IT")


@pytest.mark.usefixtures("lookup")
def test_find_my_business_fills_the_empty_fields_and_leaves_those_typed(setup: Page) -> None:
    """Continue without the lookup shows the details to be typed; the lookup then fills the rest,
    shown as the register's text, and answers the JDG question."""
    setup.locator("#nip").fill(NIP)
    _press(setup, "Continue")
    setup.locator("#name").fill("Modrzewiak IT")

    _find_my_business(setup, NIP)

    expect(setup.locator("#name")).to_have_value("Modrzewiak IT")
    expect(setup.locator("#name")).to_be_visible()
    expect(setup.locator("#address")).to_have_value(ADDRESS)
    expect(setup.locator("#regon")).to_have_value("946102739")
    expect(setup.locator("#business_started_on")).to_have_value("2021-03-01")
    expect(setup.get_by_text("Tomasz", exact=True)).to_be_visible()
    expect(setup.locator("[data-jdg-question]")).to_be_hidden()


@pytest.mark.usefixtures("lookup")
def test_a_later_lookup_replaces_only_what_the_earlier_one_filled(setup: Page) -> None:
    """Another NIP makes the register's details fields again; one typed into then is kept, and the
    rest are the second business's, a detail it has none of emptied."""
    _find_my_business(setup, NIP)
    setup.locator("#nip").fill(OTHER_NIP)
    setup.locator("#first_name").fill("Ania")

    _find_my_business(setup, OTHER_NIP)

    expect(setup.locator("#first_name")).to_have_value("Ania")
    expect(setup.locator("#name")).to_have_value("Anna Jesionczyk Consulting")
    expect(setup.locator("#last_name")).to_have_value("Jesionczyk")
    expect(setup.locator("#address")).to_have_value("ul. Krzycka 912\n53-020 Wrocław")
    expect(setup.locator("#regon")).to_have_value("")
    expect(setup.locator("#regon")).to_be_visible()


def test_the_pkd_codes_are_the_last_lookup_s_and_go_with_another_nip(lookup: Publisher, setup: Page) -> None:
    """Hidden, the register's alone: each lookup that finds the business sets them, whatever they
    held, and another NIP typed empties them, as they are the last NIP's."""
    lookup.add_business(OTHER_NIP, business_entry(rokPkd="2025", pkd=[{"kod": "6210B"}, {"kod": "7022Z"}]))
    codes, version = setup.locator("#pkd_codes"), setup.locator("#pkd_version")

    _find_my_business(setup, NIP)

    expect(codes).to_have_value("6201Z")
    expect(version).to_have_value("2007")

    setup.locator("#nip").fill(OTHER_NIP)

    expect(codes).to_have_value("")
    expect(version).to_have_value("")

    _find_my_business(setup, OTHER_NIP)

    expect(codes).to_have_value("6210B 7022Z")
    expect(version).to_have_value("2025")


@pytest.mark.usefixtures("lookup")
def test_the_tax_offices_are_those_of_the_home_address_s_wojewodztwo(setup: Page) -> None:
    """Through Business, Invoicing and Taxes to About you, where the home address is typed in: once
    it names its województwo, only that one's offices are offered, and another clears the office
    chosen."""
    _find_my_business(setup, NIP)
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    _press(setup, "Continue")
    expect(_heading(setup, "About you")).to_be_focused()
    setup.get_by_label("Same as my business address").uncheck()

    choose(setup, "residence_voivodeship", "mazowieckie")
    choose(setup, "kod_urzedu", WARSAW_OFFICE)

    expect(setup.locator("#kod_urzedu")).to_have_value("1435")

    choose(setup, "residence_voivodeship", "opolskie")

    expect(setup.locator("#kod_urzedu")).to_have_value("")
    dropdown(setup, "kod_urzedu").click()
    expect(option(setup, OPOLE_OFFICE)).to_be_visible()
    expect(option(setup, WARSAW_OFFICE)).to_have_count(0)


def test_a_private_client_is_asked_no_tax_number(setup: Page) -> None:
    """Choosing Private person hides the number, typed or not, and Check says the type without it."""
    setup.locator("#nip").fill(NIP)
    _press(setup, "No")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill(ADDRESS)
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    expect(_heading(setup, "Your client")).to_be_focused()
    setup.locator("#buyer-name").fill("Jane Roe")
    choose(setup, "buyer-country", "Canada")
    number = setup.locator("#buyer-tax_id")
    number.fill("12-3456789")

    _press(setup, "Private person")

    expect(number).to_be_hidden()

    _press(setup, "Continue")
    _press(setup, "Set up later")
    client = setup.locator("[data-summary=client]")

    expect(client.locator("[data-shows=buyer-type]")).to_have_text("Private person")
    expect(client.locator("[data-shows=buyer-tax_id]")).to_be_hidden()

    client.get_by_role("button", name="Edit").click()
    _press(setup, "Business")

    expect(number).to_have_value("12-3456789")
    expect(number).to_be_visible()


def test_a_vat_number_refused_does_not_hold_up_a_private_client(setup: Page) -> None:
    """The form comes back with the number refused, which Private person hides along with it."""
    setup.locator("#nip").fill(NIP)
    _press(setup, "No")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill(ADDRESS)
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    setup.locator("#buyer-name").fill("Jane Roe")
    choose(setup, "buyer-country", "Germany")
    setup.locator("#buyer-tax_id").fill("123")
    _press(setup, "Continue")
    _press(setup, "Set up later")
    _press(setup, "Create")
    expect(setup.locator("#buyer-tax_id")).to_have_attribute("aria-invalid", "true")

    _press(setup, "Private person")
    _press(setup, "Continue")

    expect(_heading(setup, "Your client")).to_be_hidden()
    expect(setup.locator("[data-error-summary]")).to_be_hidden()


def test_a_private_client_leaves_the_sellers_other_tax_numbers(setup: Page) -> None:
    """The seller's field has the same name as a buyer's, which Private person hides."""
    choose(setup, "country", "Germany")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill("Hauptstrasse 1\n10115 Berlin")
    numbers = setup.locator("#tax_ids")
    numbers.fill("USt-IdNr: DE123456789")
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    expect(_heading(setup, "Your client")).to_be_focused()

    _press(setup, "Private person")
    _press(setup, "Back")
    _press(setup, "Back")

    expect(numbers).to_be_visible()


def test_a_contract_not_tracked_is_asked_only_its_currency(setup: Page) -> None:
    """Its limit and rate hidden, what was typed in them included, Check says it is not tracked."""
    choose(setup, "country", "Germany")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill("Hauptstrasse 1\n10115 Berlin")
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    setup.locator("#buyer-name").fill("Alderpine Systems")
    choose(setup, "buyer-country", "Switzerland")
    _press(setup, "Business")
    _press(setup, "Continue")
    expect(_heading(setup, "Contract")).to_be_focused()
    setup.locator("#start_date").fill("2026-01-01")
    setup.locator("#end_date").fill("2026-12-31")
    cap, rate = setup.locator("#max_working_days"), setup.locator("#rate")
    cap.fill("220")
    rate.fill("700")

    _press(setup, "Not tracked")

    expect(cap).to_be_hidden()
    expect(rate).to_be_hidden()
    choose(setup, "currency", "CHF")
    _press(setup, "Continue")
    contract = setup.locator("[data-summary=contract]")

    expect(contract.locator("[data-shows=untracked]")).to_have_text("Not tracked")
    expect(contract.locator("[data-shows=untracked_currency]")).to_have_text("CHF")
    expect(contract.locator("[data-shows=cap]")).to_be_hidden()
    expect(contract.locator("[data-shows=rate]")).to_be_hidden()


def test_a_currency_refused_does_not_hold_up_a_contract_not_tracked(setup: Page) -> None:
    """The form comes back with the currency missing beside a rate, which Hours needs too and Not tracked hides."""
    choose(setup, "country", "Germany")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill("Hauptstrasse 1\n10115 Berlin")
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    setup.locator("#buyer-name").fill("Alderpine Systems")
    choose(setup, "buyer-country", "Switzerland")
    _press(setup, "Business")
    _press(setup, "Continue")
    setup.locator("#start_date").fill("2026-01-01")
    setup.locator("#end_date").fill("2026-12-31")
    setup.locator("#rate").fill("700")
    choose(setup, "currency", "None")
    _press(setup, "Continue")
    _press(setup, "Create")
    expect(setup.locator("#currency")).to_have_attribute("aria-invalid", "true")

    _press(setup, "Hours")
    _press(setup, "Continue")

    expect(_heading(setup, "Check and create")).to_be_hidden()

    _press(setup, "Not tracked")
    _press(setup, "Continue")

    expect(_heading(setup, "Check and create")).to_be_focused()
    expect(setup.locator("[data-error-summary]")).to_be_hidden()


@pytest.mark.usefixtures("lookup")
def test_a_job_beside_the_business_is_asked_for_once_its_box_is_ticked(setup: Page) -> None:
    """Its kind and first day are then required, and Check names it; unticked, it is left out."""
    _find_my_business(setup, NIP)
    _press(setup, "Continue")
    setup.locator("#email").fill("tomasz@example.com")
    _press(setup, "Continue")
    _press(setup, "Continue")
    _press(setup, "Set up later")
    expect(_heading(setup, "ZUS")).to_be_focused()
    setup.locator("[data-answers=reliefs_excluded] [data-value=yes]").click()
    box = setup.get_by_label("Also insured through a job or a pension")
    first = setup.locator("#insured_elsewhere_from")
    expect(first).to_be_hidden()

    box.check()
    _press(setup, "Continue")

    expect(setup.locator("#insured_elsewhere-error")).to_be_visible()
    expect(first).to_have_attribute("aria-invalid", "true")

    choose(setup, "insured_elsewhere", "A job (umowa o pracę) paying at least the minimum wage")
    first.fill("2025-03-01")
    _press(setup, "Continue")
    _press(setup, "Set up later")

    shown = setup.locator("[data-shows=insured_elsewhere]")
    expect(shown).to_have_text("A job (umowa o pracę) paying at least the minimum wage\nFrom 1 Mar 2025")

    setup.locator("[data-summary=zus] [data-edits]").click()
    box.uncheck()
    expect(first).to_be_disabled()
    _press(setup, "Continue")

    expect(shown).to_be_hidden()


def test_a_page_come_back_to_asks_what_the_country_put_back_decides(setup: Page) -> None:
    """The browser puts the country back once the page has opened as Poland's: a business abroad is
    asked no NIP, and goes on to Invoicing."""
    setup.on("dialog", lambda dialog: dialog.accept())
    choose(setup, "country", "Germany")
    setup.locator("#name").fill("Modrzewiak IT")
    setup.locator("#address").fill("Hauptstrasse 1")

    leave_and_come_back(setup)

    expect(dropdown(setup, "country")).to_contain_text("Germany")
    expect(setup.locator("#nip")).to_be_hidden()
    expect(setup.locator("#name")).to_have_value("Modrzewiak IT")
    expect(setup.locator(".steps [data-step=taxes]")).to_be_hidden()

    _press(setup, "Continue")

    expect(_heading(setup, "Invoicing")).to_be_focused()


def test_a_page_come_back_to_asks_before_it_is_left_again(setup: Page) -> None:
    """What the browser puts back is still entered nowhere else. A page opened afresh is left at once."""
    asked = []

    def accept(dialog: Dialog) -> None:
        asked.append(dialog.type)
        dialog.accept()

    setup.on("dialog", accept)
    leave_and_come_back(setup)
    assert asked == []

    setup.locator("#name").fill("Modrzewiak IT")
    leave_and_come_back(setup)
    expect(setup.locator("#name")).to_have_value("Modrzewiak IT")
    assert asked == ["beforeunload"]

    setup.goto(reverse("guide"))

    assert asked == ["beforeunload", "beforeunload"]


def test_a_wojewodztwo_chosen_is_kept_after_coming_back_while_the_business_address_is_the_same(setup: Page) -> None:
    """The register of addresses settles no województwo for a town it does not know, so it is
    chosen. Opening About you again leaves it, but for a business address changed before leaving."""
    setup.on("dialog", lambda dialog: dialog.accept())

    def to_about_you() -> None:
        setup.locator("[data-jdg-question]").get_by_role("button", name="Yes", exact=True).click()
        for _ in range(3):
            _press(setup, "Continue")
        expect(_heading(setup, "About you")).to_be_focused()

    for field, value in {
        "nip": NIP,
        "name": "Modrzewiak IT",
        "first_name": "Tomasz",
        "last_name": "Modrzewiak",
        "address": "ul. Nieznana 5\n00-522 Nieznane",
        "business_started_on": "2021-03-01",
    }.items():
        setup.locator(f"#{field}").fill(value)
    to_about_you()
    choose(setup, "residence_voivodeship", "mazowieckie")

    leave_and_come_back(setup)
    to_about_you()

    expect(setup.locator("#residence_voivodeship")).to_have_value("mazowieckie")

    for _ in range(3):
        _press(setup, "Back")
    setup.locator("#address").fill("ul. Nieznana 5\n45-000 Inne Nieznane")
    leave_and_come_back(setup)
    to_about_you()

    expect(setup.locator("#residence_voivodeship")).to_have_value("")
