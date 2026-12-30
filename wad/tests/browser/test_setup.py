"""The setup wizard (static/js/setup.js, seller-lookup.js, taxpayer.js): its pages opened one at a
time as each is checked, Find my business filling Business from CEIDG's stand-in, the tax offices
offered for the home address's województwo, and a contract's PDF filling in the rest (setup-pdf.js)."""

from __future__ import annotations

import datetime
import decimal
import re
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad import addons, contract_reading
from wad.contract_reading import Contract as Stated
from wad.contract_reading import Found
from wad.models import Buyer, Contract, Seller
from wad.tests.browser.conftest import choose, dropdown, leave_and_come_back, option
from wad.tests.browser.contract_upload import FILLED, Upload
from wad.tests.contract_pdfs import BY_THE_HOUR, PRIVATE, ReadsContracts, contract
from wad.tests.factories import PARTY_ADDRESS
from wad.tests.test_ceidg import CORRESPONDENCE_ADDRESS, KEY, NIP, OTHER_NIP, business_entry

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from django.contrib.auth.models import User
    from playwright.sync_api import Dialog, Locator, Page
    from pytest_django.fixtures import Settings

    from wad.tests.browser.conftest import HeldRequests, PageErrors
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


@pytest.mark.usefixtures("lookup")
def test_a_repeated_lookup_moves_the_first_month_after_the_start_date(setup: Page) -> None:
    """Also where it finds the same start date again."""
    _find_my_business(setup, NIP)
    year = setup.locator("#business_started_on").input_value()[:4]
    setup.locator("#first_month_year").evaluate("(field, year) => { field.value = year - 1; }", int(year))

    _press(setup, "Find my business")

    expect(setup.locator("#first_month_year")).to_have_value(year)


# A contract of the business under NIP, with no hours of its own in a working day.
STATED = contract(seller_nip=NIP, hours_per_day=8)
HOURS_NOTE = "The contract counts 7 hours in a working day. Change it under the contract's Settings after setup."


class Wizard(Upload):
    """The wizard where an add-on reads contracts."""

    def field(self, name: str) -> Locator:
        return self.page.locator(f"#setup [name={name}]")

    def holds(self, **values: str) -> None:
        """Fields by name, the client's after `buyer_`, the unit and the client's type as their buttons show too."""
        for given, value in values.items():
            name = given.replace("buyer_", "buyer-", 1)
            expect(self.field(name)).to_have_value(value)
            if name in {"unit", "buyer-type"}:
                expect(self.page.locator(f"#{name} [aria-current=true]")).to_have_attribute("data-value", value)

    def find_my_business(self) -> None:
        """Look up the NIP there, which the PDF filled in."""
        _press(self.page, "Find my business")
        expect(self.page.locator("#ceidg-notice")).to_have_text("Found your business.")

    def to_client(self) -> None:
        """From Business, its details there, to Client, the taxes not kept here."""
        _press(self.page, "Continue")
        self.page.locator("#email").fill("tomasz@example.com")
        _press(self.page, "Continue")
        self.page.locator("[data-answers=taxes_enabled]").get_by_role("button", name="No", exact=True).click()
        _press(self.page, "Continue")
        expect(_heading(self.page, "Your client")).to_be_focused()

    def to_check(self) -> None:
        """From Client, through Contract."""
        _press(self.page, "Continue")
        expect(_heading(self.page, "Contract")).to_be_focused()
        _press(self.page, "Continue")
        expect(_heading(self.page, "Check and create")).to_be_focused()

    def shows(self, **rows: str) -> None:
        """Check's rows, the client's named after `buyer_`."""
        for name, text in rows.items():
            expect(self.page.locator(f"[data-shows={name.replace('buyer_', 'buyer-', 1)}]")).to_have_text(text)


@pytest.fixture
def wizard(logged_in: Page, lookup: Publisher) -> Iterator[Wizard]:  # noqa: ARG001 - Find my business is offered
    addon = ReadsContracts(Found(STATED))
    with mock.patch.object(addons, "installed", return_value=[addon]):
        logged_in.goto(reverse("setup"))
        yield Wizard(logged_in, addon)


def test_a_contract_s_pdf_fills_in_the_wizard(wizard: Wizard) -> None:
    """The NIP, which the user looks up as one typed, the client and the contract, each with the words it
    was read from. The business's name stays the register's."""
    page = wizard.page
    wizard.read(
        STATED,
        {
            "seller_nip": "NIP of the contractor",
            "buyer_name": "between Muster GmbH",
            "buyer_business": "a company",
            "start_date": "from 1 January 2027",
            "unit": "for each day worked",
            "max_working_days": "at most 220 days",
            "rate": "EUR 750.50 a day",
            "currency": "EUR 750.50 a day",
        },
    )

    expect(wizard.notice).to_have_text(FILLED)
    wizard.holds(nip=NIP, name="", ceidg_found="")
    expect(page.locator("#nip + .field-note")).to_have_text('"NIP of the contractor"')
    expect(page.locator("#ceidg-notice")).to_be_hidden()

    wizard.find_my_business()
    expect(page.locator("#name")).not_to_have_value("")
    name = page.locator("#name").input_value()
    assert name != "Muster GmbH"

    wizard.to_client()
    wizard.holds(
        buyer_name="Muster GmbH",
        buyer_country="DE",
        buyer_address="Musterstr. 1\n10115 Berlin",
        buyer_type="business",
        buyer_tax_id="811111111",
        buyer_email="billing@example.com",
    )
    expect(page.locator("#buyer-name + .field-note")).to_have_text('"between Muster GmbH"')
    expect(page.locator("[data-fields-row]:has(#buyer-type) + .field-note")).to_have_text('"a company"')
    _press(page, "Continue")
    wizard.holds(
        start_date="2027-01-01",
        end_date="2027-12-31",
        unit="day",
        max_working_days="220",
        rate="750.50",
        currency="EUR",
    )
    under = {
        "#start_date": "from 1 January 2027",
        "[data-fields-row]:has(#unit)": "for each day worked",
        "div:has(> #max_working_days)": "at most 220 days",
        "[data-fields-row]:has(#rate)": "EUR 750.50 a day",
    }
    for field, words in under.items():
        expect(page.locator(f"{field} + .field-note")).to_have_text(f'"{words}"')
    _press(page, "Continue")
    wizard.shows(name=name, buyer_name="Muster GmbH", cap="220 days a year", rate="EUR 750.50 a day")
    expect(page.locator("#contract-note")).to_be_hidden()
    assert not Seller.objects.exists()

    _press(page, "Create")

    expect(page.get_by_text("Contract created.")).to_be_visible()
    seller, buyer, saved = Seller.objects.get(), Buyer.objects.get(), Contract.objects.get()
    assert (seller.nip, seller.name) == (NIP, name)
    assert (buyer.name, buyer.country, buyer.tax_id, buyer.email) == (
        "Muster GmbH",
        "DE",
        "811111111",
        "billing@example.com",
    )
    assert (saved.seller, saved.buyer, saved.unit, saved.max_working_days) == (seller, buyer, "day", 220)
    assert (saved.rate, saved.currency) == (decimal.Decimal("750.50"), "EUR")
    assert (saved.start_date, saved.end_date) == (datetime.date(2027, 1, 1), datetime.date(2027, 12, 31))


@pytest.mark.parametrize("looked_up_first", [True, False])
def test_a_lookup_leaves_the_unit_and_the_client_s_type_to_the_pdf(wizard: Wizard, looked_up_first: bool) -> None:  # noqa: FBT001
    """Whichever comes first, and another PDF replaces them after either."""
    by_the_hour = contract(
        seller_nip=NIP,
        buyer_business=False,
        buyer_tax_id="",
        unit="hour",
        max_working_days=None,
        max_hours_per_month=160,
        rate=decimal.Decimal(95),
    )
    if looked_up_first:
        _find_my_business(wizard.page, NIP)
        wizard.read(by_the_hour)
    else:
        wizard.read(by_the_hour)
        wizard.find_my_business()

    wizard.holds(unit="hour", buyer_type="private", max_hours_per_month="160", rate="95", currency="EUR")

    wizard.read(STATED)
    wizard.holds(unit="day", buyer_type="business", max_hours_per_month="", max_working_days="220", rate="750.50")
    wizard.read(by_the_hour)
    wizard.holds(unit="hour", buyer_type="private")


def test_another_pdf_takes_away_the_lookup_and_what_the_first_filled_in(wizard: Wizard) -> None:
    page = wizard.page
    wizard.read(STATED)
    wizard.find_my_business()
    expect(page.locator("#pkd_codes")).to_have_value("6201Z")
    expect(page.locator("[data-jdg-question]")).to_be_hidden()

    wizard.read(
        contract(
            seller_nip=OTHER_NIP,
            buyer_name="Cloud Inc.",
            buyer_country="US",
            buyer_tax_id="",
            currency="USD",
            end_date=None,
        )
    )

    wizard.holds(nip=OTHER_NIP, ceidg_found="", ceidg_status="", pkd_codes="")
    expect(page.locator("#ceidg-notice")).to_be_hidden()
    expect(page.locator("[data-jdg-question]")).to_be_visible()
    wizard.holds(buyer_name="Cloud Inc.", buyer_country="US", buyer_tax_id="", currency="USD", end_date="")

    _press(page, "Find my business")
    expect(page.locator("#name")).to_have_value("Anna Jesionczyk Consulting")

    wizard.clear()
    wizard.holds(nip="", ceidg_found="", buyer_name="", buyer_country="", currency="", rate="", unit="day")


def test_a_nip_typed_stays_with_its_lookup(wizard: Wizard) -> None:
    _find_my_business(wizard.page, NIP)

    wizard.read(contract(seller_nip=OTHER_NIP))

    wizard.holds(nip=NIP, ceidg_found="1", buyer_name="Muster GmbH")
    expect(wizard.page.locator("#ceidg-notice")).to_have_text("Found your business.")


def test_no_figure_goes_beside_a_unit_or_a_currency_the_user_chose(wizard: Wizard) -> None:
    page = wizard.page
    _find_my_business(page, NIP)
    wizard.to_client()
    page.locator("#buyer-name").fill("Alderpine Systems")
    choose(page, "buyer-country", "Switzerland")
    _press(page, "Continue")
    _press(page, "Hours")
    choose(page, "currency", "USD")
    for _ in range(4):
        _press(page, "Back")

    wizard.read(STATED)

    wizard.holds(buyer_name="Alderpine Systems", buyer_country="CH", unit="hour", currency="USD")
    wizard.holds(rate="", max_working_days="", max_hours_per_month="", start_date="2027-01-01")

    wizard.read(contract(seller_nip=NIP, unit="hour", max_working_days=None, max_hours_per_month=160))
    wizard.holds(max_hours_per_month="160", rate="", currency="USD")


def test_a_rate_typed_keeps_its_currency_when_the_client_s_country_changes(wizard: Wizard) -> None:
    """Until it is erased, and the currency is the country's again."""
    page = wizard.page
    _find_my_business(page, NIP)
    wizard.to_client()
    page.locator("#buyer-name").fill("Alderpine Systems")
    choose(page, "buyer-country", "Switzerland")
    _press(page, "Continue")
    page.locator("#rate").fill("800")
    for _ in range(4):
        _press(page, "Back")

    wizard.read(STATED)
    wizard.holds(rate="800", currency="CHF", unit="day")

    wizard.to_client()
    choose(page, "buyer-country", "Germany")
    wizard.holds(rate="800", currency="CHF")
    _press(page, "Continue")
    page.locator("#rate").fill("")
    page.locator("#rate").blur()
    wizard.holds(currency="EUR")


def test_a_private_person_and_a_contract_by_the_hour(wizard: Wizard) -> None:
    page = wizard.page
    wizard.read(
        contract(seller_nip=NIP, buyer_name="Jan Muster", buyer_business=False, buyer_tax_id="", hours_per_day=8)
    )
    wizard.find_my_business()
    wizard.to_client()
    wizard.holds(buyer_name="Jan Muster", buyer_type="private")
    expect(page.locator("#buyer-tax_id")).to_be_hidden()
    for _ in range(3):
        _press(page, "Back")

    wizard.read(BY_THE_HOUR)
    wizard.holds(buyer_type="business", unit="hour")
    wizard.read(PRIVATE)
    wizard.holds(buyer_type="private", unit="day")


def test_other_hours_in_a_working_day_are_said(wizard: Wizard) -> None:
    """In the notice, and on Check while the contract is set up now and tracked."""
    page, note = wizard.page, wizard.page.locator("#contract-note")
    wizard.read(contract(seller_nip=NIP, hours_per_day=7))
    expect(wizard.notice.locator("p")).to_have_text([FILLED, HOURS_NOTE])
    wizard.find_my_business()
    wizard.to_client()
    wizard.to_check()
    expect(note).to_have_text(HOURS_NOTE)
    expect(note).to_be_visible()

    page.locator("[data-summary=contract] [data-edits]").click()
    _press(page, "Not tracked")
    _press(page, "Continue")
    expect(note).to_be_hidden()

    page.locator("[data-summary=contract] [data-edits]").click()
    _press(page, "Set up later")
    expect(page.locator("[data-summary=contract] [data-later-note]")).to_be_visible()
    expect(note).to_be_hidden()

    page.locator("[data-summary=business] [data-edits]").click()
    wizard.read(STATED)
    expect(wizard.notice).to_have_text(FILLED)


def test_the_next_page_waits_for_the_pdf(wizard: Wizard, hold: Callable[[str], HeldRequests]) -> None:
    """Continue stays on Business until the answer, so that the notice is seen and Check shows all there is."""
    page = wizard.page
    _find_my_business(page, NIP)
    reading = hold(reverse("contract_read"))
    wizard.addon.found = Found(STATED, {}, ["Page 3 can't be read."])
    going_on = page.locator("[data-continue]")

    wizard.choose_pdf()
    going_on.click()
    expect(going_on).to_have_attribute("aria-busy", "true")
    expect(wizard.notice).to_have_text("Reading the PDF.")
    reading.release()

    expect(wizard.notice.locator("p")).to_have_text([FILLED, "Page 3 can't be read."])
    expect(wizard.notice).to_be_visible()
    expect(going_on).not_to_have_attribute("aria-busy", "true")
    going_on.click()
    expect(_heading(page, "Invoicing")).to_be_focused()


def test_set_up_later_waits_for_the_pdf_too(wizard: Wizard, hold: Callable[[str], HeldRequests]) -> None:
    """On a form the server refused, the box at its head opens Client while the PDF is read."""
    page = wizard.page
    wizard.read(STATED)
    wizard.find_my_business()
    wizard.to_client()
    page.locator("#buyer-tax_id").fill("123")
    wizard.to_check()
    _press(page, "Create")
    expect(page.locator("[data-error-summary]")).to_be_visible()
    for _ in range(3):
        _press(page, "Back")
    reading = hold(reverse("contract_read"))
    wizard.choose_pdf()
    page.locator("[data-error-summary] [data-focuses]").first.click()
    expect(page.locator("#buyer-tax_id")).to_be_focused()
    later = page.get_by_role("button", name="Set up later", exact=True)

    later.click()

    expect(later).to_have_attribute("aria-busy", "true")
    expect(page.locator("#buyer-tax_id")).to_be_visible()
    reading.release()
    expect(later).not_to_have_attribute("aria-busy", "true")
    later.click()
    expect(_heading(page, "Check and create")).to_be_focused()


def test_the_words_of_the_rate_go_with_it(wizard: Wizard) -> None:
    """Not tracked leaves the currency alone, and only its own words under it."""
    page = wizard.page
    _find_my_business(page, NIP)
    wizard.to_client()
    for _ in range(3):
        _press(page, "Back")
    wizard.read(STATED, {"rate": "750.50 a day", "currency": "in euro"})
    for _ in range(4):
        _press(page, "Continue")
    expect(_heading(page, "Contract")).to_be_focused()
    rate, currency = page.get_by_text('"750.50 a day"'), page.get_by_text('"in euro"')
    expect(rate).to_be_visible()

    _press(page, "Not tracked")

    expect(rate).to_be_hidden()
    expect(currency).to_be_visible()
    choose(page, "currency", "USD")
    expect(currency).to_have_count(0)
    expect(rate).to_be_hidden()
    _press(page, "Days")
    expect(rate).to_be_visible()


def test_a_pdf_not_read_lets_the_wizard_go_on(
    wizard: Wizard, hold: Callable[[str], HeldRequests], page_errors: PageErrors
) -> None:
    """What the PDF before filled in is gone, its NIP too."""
    page = wizard.page
    wizard.read(STATED)
    wizard.find_my_business()
    reading = hold(reverse("contract_read"))

    wizard.choose_pdf()
    wizard.holds(nip=NIP, ceidg_found="1", buyer_name="")
    page.locator("[data-continue]").click()
    page_errors.expect_failure(reverse("contract_read"))
    reading.fail()

    expect(wizard.notice).to_contain_text("Not read.")
    wizard.holds(nip="", ceidg_found="")
    _find_my_business(page, OTHER_NIP)
    _press(page, "Continue")
    expect(_heading(page, "Invoicing")).to_be_focused()


def test_another_pdf_with_the_same_nip_keeps_the_lookup(wizard: Wizard) -> None:
    wizard.read(STATED)
    wizard.find_my_business()

    wizard.read(contract(seller_nip=NIP, buyer_name="Birch Ltd"), {"seller_nip": "NIP of the contractor"})

    wizard.holds(nip=NIP, ceidg_found="1", ceidg_status="active", pkd_codes="6201Z", buyer_name="Birch Ltd")
    expect(wizard.page.locator("#ceidg-notice")).to_have_text("Found your business.")
    expect(wizard.page.locator("#nip + .field-note")).to_have_text('"NIP of the contractor"')


def test_a_tax_number_typed_keeps_the_client_a_business(wizard: Wizard) -> None:
    """A private person has none, so the number would be dropped."""
    page = wizard.page
    _find_my_business(page, NIP)
    wizard.to_client()
    page.locator("#buyer-tax_id").fill("811111111")
    for _ in range(3):
        _press(page, "Back")

    wizard.read(PRIVATE)

    wizard.holds(buyer_name="Jan Muster", buyer_type="business", buyer_tax_id="811111111")


def test_no_tax_number_goes_beside_another_country(wizard: Wizard) -> None:
    page = wizard.page
    _find_my_business(page, NIP)
    wizard.to_client()
    choose(page, "buyer-country", "Switzerland")
    for _ in range(3):
        _press(page, "Back")

    wizard.read(STATED)

    wizard.holds(buyer_name="Muster GmbH", buyer_country="CH", buyer_tax_id="")

    # Nor one whose country was not read.
    wizard.read(contract(seller_nip=NIP, buyer_country=""))

    wizard.holds(buyer_name="Muster GmbH", buyer_country="CH", buyer_tax_id="")


def test_two_buyers_with_the_contract_s_tax_number_leave_the_client_empty(wizard: Wizard, user: User) -> None:
    for name in ("Muster GmbH", "Muster Berlin"):
        Buyer.objects.create(user=user, name=name, address=PARTY_ADDRESS, country="DE", tax_id="811111111")

    wizard.read(STATED)

    expect(wizard.notice.locator("p")).to_have_text([FILLED, contract_reading.SEVERAL_BUYERS])
    wizard.holds(nip=NIP, buyer_name="", buyer_country="", buyer_tax_id="", buyer_type="business", rate="750.50")


def test_a_client_set_up_later_saves_nothing_of_the_pdf_but_the_seller(wizard: Wizard) -> None:
    page = wizard.page
    wizard.read(STATED)
    wizard.find_my_business()
    wizard.to_client()
    _press(page, "Set up later")
    expect(_heading(page, "Check and create")).to_be_focused()

    _press(page, "Create")

    page.wait_for_url(lambda url: not url.endswith(reverse("setup")))
    assert Seller.objects.get().nip == NIP
    assert not Buyer.objects.exists()
    assert not Contract.objects.exists()


def test_leaving_before_create_asks_first_and_saves_nothing(wizard: Wizard) -> None:
    asked = []

    def accept(dialog: Dialog) -> None:
        asked.append(dialog.type)
        dialog.accept()

    wizard.page.on("dialog", accept)
    wizard.read(STATED)
    # A browser asks only once the page has been clicked or typed in.
    _heading(wizard.page, "Your business").click()

    wizard.page.goto(reverse("guide"))

    assert asked == ["beforeunload"]
    assert not Seller.objects.exists()
    assert not Buyer.objects.exists()


@pytest.mark.parametrize("stated", [None, Stated(unit="day", buyer_business=True)])
def test_a_pdf_that_changes_nothing_leaves_nothing_to_lose(wizard: Wizard, stated: Stated | None) -> None:
    asked = []

    def accept(dialog: Dialog) -> None:
        asked.append(dialog.type)
        dialog.accept()

    wizard.page.on("dialog", accept)
    wizard.read(stated)
    _heading(wizard.page, "Your business").click()

    wizard.page.goto(reverse("guide"))

    assert asked == []


def test_a_wizard_the_server_refused_keeps_what_was_filled_in(wizard: Wizard) -> None:
    """And still knows it from what was typed, so another PDF replaces it."""
    page = wizard.page
    wizard.read(
        contract(seller_nip=NIP, buyer_tax_id="DE 123", buyer_name="Muster GmbH", unit="hour", max_working_days=None)
    )
    wizard.find_my_business()
    wizard.to_client()
    page.locator("#buyer-tax_id").fill("123")
    wizard.to_check()

    _press(page, "Create")

    expect(page.locator("[data-error-summary]")).to_be_visible()
    wizard.holds(nip=NIP, buyer_name="Muster GmbH", buyer_country="DE", unit="hour", currency="EUR", rate="750.50")
    for _ in range(3):
        _press(page, "Back")
    wizard.read(contract(seller_nip=OTHER_NIP, buyer_name="Birch Ltd", buyer_country="US", currency="USD"))
    wizard.holds(nip=OTHER_NIP, buyer_name="Birch Ltd", buyer_country="US", unit="day", currency="USD")
    wizard.holds(max_working_days="220", buyer_tax_id="123")


@pytest.mark.parametrize("chosen", [True, False])
def test_a_contract_set_up_later_on_a_form_refused_is_filled_in_by_another_pdf(wizard: Wizard, chosen: bool) -> None:  # noqa: FBT001
    """Its unit was not sent, and is back on days, which nobody chose, whoever chose the one before."""
    page = wizard.page
    by_the_hour = contract(seller_nip=NIP, unit="hour", max_working_days=None, max_hours_per_month=160)
    wizard.read(by_the_hour)
    wizard.find_my_business()
    wizard.to_client()
    page.locator("#buyer-tax_id").fill("123")
    _press(page, "Continue")
    if chosen:
        _press(page, "Not tracked")
        _press(page, "Hours")
    _press(page, "Set up later")
    _press(page, "Create")
    expect(page.locator("[data-error-summary]")).to_be_visible()
    wizard.holds(unit="day", rate="")
    for _ in range(3):
        _press(page, "Back")

    wizard.read(by_the_hour)

    wizard.holds(unit="hour", rate="750.50", max_hours_per_month="160", currency="EUR")


def test_invoicing_turned_off_on_a_form_refused_leaves_the_currency_to_another_pdf(wizard: Wizard) -> None:
    """The currency was not sent, and so is not None by choice."""
    page = wizard.page
    wizard.read(STATED)
    wizard.find_my_business()
    _press(page, "Continue")
    page.locator("#invoicing_enabled").uncheck()
    _press(page, "Continue")
    expect(_heading(page, "Your client")).to_be_focused()
    page.locator("#buyer-tax_id").fill("123")
    wizard.to_check()
    _press(page, "Create")
    expect(page.locator("[data-error-summary]")).to_be_visible()
    _press(page, "Back")
    page.locator("#invoicing_enabled").check()
    _press(page, "Back")

    wizard.read(STATED)

    wizard.holds(currency="EUR", rate="750.50")
