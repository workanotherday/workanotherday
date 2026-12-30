"""A new contract's form filled in from the contract's PDF, as an add-on reads it
(static/js/contract-pdf.js, contract-fill.js), in a browser."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad import addons, contract_reading
from wad.contract_reading import Contract as Stated
from wad.contract_reading import Found
from wad.models import Buyer, Contract, Seller
from wad.tests.browser.conftest import HeldRequests, choose, dropdown, leave_and_come_back
from wad.tests.browser.contract_upload import FILLED, Upload
from wad.tests.contract_pdfs import BY_THE_HOUR, CONTRACT, PRIVATE, ReadsContracts, contract
from wad.tests.factories import PARTY_ADDRESS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

    from wad.tests.browser.conftest import PageErrors

pytestmark = pytest.mark.browser


class Form(Upload):
    """The new contract's form, and the add-on that reads what is chosen on it."""

    def __init__(self, page: Page, addon: ReadsContracts) -> None:
        super().__init__(page, addon)
        # The words of the PDF that its fields were read from.
        self.words = page.locator("#contract-form .field-note", has_text='"')

    def field(self, name: str) -> Locator:
        return self.page.locator(f"#contract-form [name={name}]")

    def holds(self, **values: str) -> None:
        for name, value in values.items():
            expect(self.field(name)).to_have_value(value)

    def adding_a_buyer(self) -> Locator:
        """The dialog Add buyer opens."""
        dropdown(self.page, "buyer").click()
        self.page.locator("[data-actions]").get_by_role("button", name="Add buyer").click()
        expect(self.dialog).to_be_visible()

        return self.dialog

    @property
    def dialog(self) -> Locator:
        return self.page.locator("#new-buyer-dialog")

    def dialog_holds(self, **values: str) -> None:
        """Its fields by name, the type as the one its buttons show too."""
        for name, value in values.items():
            expect(self.dialog.locator(f"[name={name}]")).to_have_value(value)
        if "type" in values:
            shown = {"business": "Business", "private": "Private person"}[values["type"]]
            expect(self.dialog.locator("#new-buyer-type [aria-current=true]")).to_have_text(shown)

    def cancel(self) -> None:
        self.dialog.get_by_role("button", name="Cancel").click()
        expect(self.dialog).to_be_hidden()

    def add(self) -> None:
        self.dialog.get_by_role("button", name="Add buyer").click()

    def pressed(self, unit: str) -> None:
        """`unit` is the one the buttons show, and the one sent."""
        self.holds(unit={"Days": "day", "Hours": "hour", "Not tracked": "none"}[unit])
        expect(self.page.locator("#unit [aria-current=true]")).to_have_text(unit)


@pytest.fixture
def seller(user: User) -> Seller:
    return Seller.objects.create(
        user=user, name="Modrzewiak IT", address=PARTY_ADDRESS, country="PL", nip="5206611611", invoicing_enabled=True
    )


def _buyer(user: User, name: str = "Muster GmbH", country: str = "DE", tax_id: str = "811111111") -> Buyer:
    return Buyer.objects.create(user=user, name=name, address=PARTY_ADDRESS, country=country, tax_id=tax_id)


@pytest.fixture
def form(logged_in: Page, user: User, seller: Seller) -> Iterator[Form]:  # noqa: ARG001 - for the account's seller
    """Of an account with the contract's seller, and a Swiss buyer, which is not the contract's."""
    _buyer(user, "Alderpine Systems", "CH", "")
    addon = ReadsContracts(Found(CONTRACT))
    with mock.patch.object(addons, "installed", return_value=[addon]):
        logged_in.goto(reverse("contract_create"))
        yield Form(logged_in, addon)


def test_a_contract_with_parties_the_account_has_fills_in_the_form(form: Form, user: User, seller: Seller) -> None:
    """Both are chosen, so the rest of the form shows, filled in, and is saved."""
    buyer = _buyer(user)
    form.page.reload()
    expect(form.page.locator("#file")).to_have_accessible_name(f"Fill in from a contract {ReadsContracts.NOTE}")
    expect(form.page.get_by_role("heading", name="Time")).to_be_hidden()

    form.read(CONTRACT)

    expect(form.notice).to_have_text(FILLED)
    expect(dropdown(form.page, "seller")).to_contain_text("Modrzewiak IT")
    expect(dropdown(form.page, "buyer")).to_contain_text("Muster GmbH")
    expect(dropdown(form.page, "currency")).to_contain_text("EUR")
    expect(form.page.get_by_role("heading", name="Time")).to_be_visible()
    form.pressed("Days")
    form.holds(
        name="Muster GmbH",
        start_date="2027-01-01",
        end_date="2027-12-31",
        max_working_days="220",
        working_hours_per_day="7",
        rate="750.50",
    )
    expect(form.page.locator("#cap-left")).to_have_text("leaves 41 days off a year")

    form.page.get_by_role("button", name="Create contract").click()
    expect(form.page.get_by_text("Contract created.")).to_be_visible()

    saved = Contract.objects.get()
    assert (saved.seller, saved.buyer, saved.unit, saved.max_working_days) == (seller, buyer, "day", 220)
    assert (saved.rate, saved.currency, saved.working_hours_per_day) == (decimal.Decimal("750.50"), "EUR", 7)
    assert (saved.start_date, saved.end_date) == (datetime.date(2027, 1, 1), datetime.date(2027, 12, 31))


def test_a_buyer_the_account_does_not_have(form: Form) -> None:
    """The rest shows, filled in, once the user chooses one in place of adding it, whose currency doesn't
    replace the PDF's. One chosen before the PDF is not asked for again."""
    form.read(CONTRACT)
    form.cancel()

    expect(form.notice).to_have_text(FILLED)
    expect(dropdown(form.page, "seller")).to_contain_text("Modrzewiak IT")
    form.holds(buyer="")
    expect(form.page.get_by_role("heading", name="Time")).to_be_hidden()

    choose(form.page, "buyer", "Alderpine Systems")

    expect(form.page.get_by_role("heading", name="Time")).to_be_visible()
    form.holds(currency="EUR", rate="750.50", max_working_days="220", working_hours_per_day="7")

    form.read(CONTRACT)
    expect(form.notice).to_have_text(FILLED)
    expect(dropdown(form.page, "buyer")).to_contain_text("Alderpine Systems")
    expect(form.dialog).to_be_hidden()
    form.adding_a_buyer()
    form.dialog_holds(name="", country="", type="business")


def test_a_buyer_the_account_does_not_have_is_added_from_the_dialog(form: Form, user: User) -> None:
    """Which opens filled in, each field with the words it was read from. Opened again, it is empty."""
    form.read(
        CONTRACT,
        {
            "buyer_name": "zwischen der Muster GmbH",
            "buyer_country": "Deutschland",
            "buyer_business": "GmbH",
            "buyer_address": "Musterstr. 1, 10115 Berlin",
            "buyer_tax_id": "USt-IdNr. DE 811 111 111",
            "buyer_email": "Rechnungen an billing@example.com",
        },
    )

    expect(form.dialog).to_be_visible()
    form.dialog_holds(
        name="Muster GmbH",
        country="DE",
        type="business",
        address="Musterstr. 1\n10115 Berlin",
        tax_id="811111111",
        email="billing@example.com",
    )
    under = {
        "#new-buyer-name": "zwischen der Muster GmbH",
        "[data-dropdown-drawn]:has(#new-buyer-country)": "Deutschland",
        "[data-fields-row]:has(#new-buyer-type)": "GmbH",
        "#new-buyer-address": "Musterstr. 1, 10115 Berlin",
        "#new-buyer-tax_id": "USt-IdNr. DE 811 111 111",
        "#new-buyer-email": "Rechnungen an billing@example.com",
    }
    for field, words in under.items():
        expect(form.dialog.locator(f"{field} + .field-note")).to_have_text(f'"{words}"')
    assert not Buyer.objects.filter(user=user, name="Muster GmbH").exists()

    form.add()

    expect(form.dialog).to_be_hidden()
    expect(dropdown(form.page, "buyer")).to_contain_text("Muster GmbH")
    expect(form.page.get_by_role("heading", name="Time")).to_be_visible()
    form.pressed("Days")
    form.holds(currency="EUR", rate="750.50", max_working_days="220", working_hours_per_day="7")
    buyer = Buyer.objects.get(user=user, name="Muster GmbH")
    assert buyer.address.splitlines() == ["Musterstr. 1", "10115 Berlin"]
    assert (buyer.country, buyer.is_business) == ("DE", True)
    assert (buyer.tax_id, buyer.email) == ("811111111", "billing@example.com")

    form.adding_a_buyer()
    form.dialog_holds(name="", country="", type="business", address="", tax_id="", email="")
    expect(dropdown(form.page, "new-buyer-country")).to_have_text("Choose a country")
    expect(form.dialog.locator("#new-buyer-address")).to_be_hidden()
    expect(form.dialog.locator(".field-note")).to_have_count(0)


def test_a_private_person_is_added_as_one(form: Form, user: User) -> None:
    form.read(PRIVATE)
    form.dialog_holds(name="Jan Muster", type="private")
    expect(form.dialog.get_by_label("Tax number", exact=True)).to_be_hidden()

    form.add()

    expect(dropdown(form.page, "buyer")).to_contain_text("Jan Muster")
    assert Buyer.objects.get(user=user, name="Jan Muster").is_business is False
    form.adding_a_buyer()
    form.dialog_holds(name="", type="business")


def test_the_dialog_cancelled_keeps_what_the_contract_filled_in(form: Form, user: User) -> None:
    """The type too, whichever was pressed before the cancel, and another PDF replaces it all."""
    form.read(PRIVATE, {"buyer_business": "a private person"})
    form.cancel()
    assert Buyer.objects.filter(user=user).count() == 1

    form.adding_a_buyer()
    form.dialog_holds(name="Jan Muster", country="DE", type="private", email="jan@example.com")
    form.dialog.get_by_role("button", name="Business").click()
    form.dialog_holds(type="business")
    form.cancel()
    form.adding_a_buyer()
    form.dialog_holds(type="private")
    expect(form.dialog.locator("[data-fields-row] + .field-note")).to_have_text('"a private person"')
    form.cancel()

    form.read(contract(buyer_country="AT", buyer_email=""))
    form.dialog_holds(name="Muster GmbH", country="AT", type="business", address="Musterstr. 1\n10115 Berlin", email="")
    form.cancel()

    form.read(PRIVATE)
    form.dialog_holds(name="Jan Muster", country="DE", type="private", address="", tax_id="")
    form.cancel()

    form.clear()
    form.adding_a_buyer()
    form.dialog_holds(name="", country="", type="business", address="", tax_id="", email="")
    expect(form.dialog.locator("#new-buyer-email")).to_be_hidden()


def test_a_type_pressed_in_a_try_cancelled_is_not_kept_from_the_contract(form: Form) -> None:
    form.adding_a_buyer().get_by_role("button", name="Private person").click()
    form.cancel()

    form.read(CONTRACT)

    form.dialog_holds(type="business")
    form.cancel()
    form.read(PRIVATE)
    form.dialog_holds(type="private")


def test_what_was_typed_in_the_dialog_stays(form: Form, user: User) -> None:
    """Where another PDF comes, and out of sight never: a detail typed keeps the three shown."""
    form.read(CONTRACT)
    form.dialog.get_by_label("Email for invoices").fill("ap@example.com")
    form.cancel()

    form.read(contract(buyer_name="Birch Ltd", buyer_address="", buyer_tax_id="", buyer_email=""))

    form.dialog_holds(name="Birch Ltd", address="", tax_id="", email="ap@example.com")
    expect(form.dialog.locator("#new-buyer-email")).to_be_visible()
    form.add()
    expect(dropdown(form.page, "buyer")).to_contain_text("Birch Ltd")
    assert Buyer.objects.get(user=user, name="Birch Ltd").email == "ap@example.com"


def test_a_tax_number_typed_in_the_dialog_keeps_the_buyer_a_business(form: Form, user: User) -> None:
    """A private person has none, so it would be dropped without a word."""
    form.read(CONTRACT)
    form.dialog.get_by_label("Tax number", exact=True).fill("136695976")
    form.cancel()

    form.read(PRIVATE)

    form.dialog_holds(name="Jan Muster", type="business", tax_id="136695976")
    form.cancel()
    form.adding_a_buyer()
    form.dialog_holds(type="business", tax_id="136695976")
    form.add()
    expect(dropdown(form.page, "buyer")).to_contain_text("Jan Muster")
    assert Buyer.objects.get(user=user, name="Jan Muster").tax_id == "136695976"


def test_a_tax_number_typed_in_a_try_cancelled_keeps_the_buyer_a_business(form: Form) -> None:
    form.read(PRIVATE)
    form.dialog.get_by_role("button", name="Business").click()
    form.dialog.get_by_label("Tax number", exact=True).fill("136695976")
    form.cancel()

    form.adding_a_buyer()

    form.dialog_holds(name="Jan Muster", type="business", tax_id="136695976")


def test_no_tax_number_goes_beside_another_country_in_the_dialog(form: Form) -> None:
    form.adding_a_buyer()
    choose(form.page, "new-buyer-country", "Switzerland")
    form.cancel()

    form.read(CONTRACT)

    form.dialog_holds(name="Muster GmbH", country="CH", tax_id="")
    form.cancel()

    form.read(contract(buyer_country=""))

    form.dialog_holds(name="Muster GmbH", country="CH", tax_id="")


def test_a_contract_with_only_the_buyer_s_name_shows_no_details(form: Form) -> None:
    form.read(Stated(buyer_name="Birch Ltd"))

    form.dialog_holds(name="Birch Ltd", country="", type="business")
    expect(form.dialog.locator("#new-buyer-address")).to_be_hidden()


def test_the_notice_says_so_of_a_contract_that_filled_in_the_dialog_alone(form: Form) -> None:
    form.read(Stated(buyer_country="DE"))

    form.dialog_holds(name="", country="DE", type="business")
    form.cancel()
    expect(form.notice).to_have_text(FILLED)
    form.holds(seller="", buyer="", name="")


def test_a_dialog_the_server_refused_says_so_under_its_fields(form: Form) -> None:
    """Until another value takes its place, which a PDF's does not do to one typed."""
    form.read(CONTRACT, {"buyer_email": "billing@example.com"})
    form.dialog.get_by_label("Email for invoices").fill("billing")
    form.dialog.get_by_label("Address").fill("x" * 5000)

    form.add()

    error = form.dialog.locator("#new-buyer-email + .field-error")
    expect(error).to_have_text("Enter a valid email address.")
    expect(form.dialog.locator("#new-buyer-address + .field-error")).to_be_visible()

    form.cancel()
    form.read(CONTRACT)
    expect(error).to_be_visible()

    form.dialog.get_by_label("Email for invoices").fill("")
    form.cancel()
    form.read(CONTRACT)
    form.dialog_holds(email="billing@example.com")
    expect(error).to_have_count(0)


def test_a_tax_number_refused_for_one_country_is_not_said_to_be_wrong_for_another(form: Form) -> None:
    form.read(CONTRACT)
    form.dialog.get_by_label("Tax number", exact=True).fill("12-345678")
    form.add()
    error = form.dialog.locator("#new-buyer-tax_id + .field-error")
    expect(error).to_be_visible()
    form.cancel()

    form.read(contract(buyer_country="US"))

    form.dialog_holds(country="US", tax_id="12-345678")
    expect(error).to_have_count(0)


def test_the_dialog_says_that_a_buyer_of_that_name_is_there(form: Form, user: User) -> None:
    """With its own number, as it may be another one. Not of another name, once one is added, nor without a PDF."""
    Buyer.objects.create(user=user, name="Caf\u00e9 Muster", address=PARTY_ADDRESS, country="DE", tax_id="136695976")
    Buyer.objects.create(user=user, name="CAF\u00c9 Muster", address=PARTY_ADDRESS, country="DE")
    form.page.reload()
    already = form.dialog.locator("[data-already]")

    form.read(contract(buyer_name="CAFE\u0301  Muster"))
    expect(already).to_have_text(
        "If you already have this buyer, cancel and choose it: CAF\u00c9 Muster, Caf\u00e9 Muster \u00b7 DE 136695976"
    )
    form.dialog.get_by_label("Name *").fill("Birch Ltd")
    expect(already).to_be_hidden()
    form.dialog.get_by_label("Name *").fill("Caf\u00e9 Muster")
    expect(already).to_be_visible()
    form.dialog.get_by_label("Name *").fill("")
    form.cancel()

    form.read(PRIVATE)
    expect(form.dialog).to_be_visible()
    expect(already).to_be_hidden()
    form.cancel()

    form.read(contract(buyer_name="Caf\u00e9 Muster", buyer_tax_id=""))
    expect(already).to_be_visible()
    form.add()
    expect(form.dialog).to_be_hidden()
    form.adding_a_buyer().get_by_label("Name *").fill("Caf\u00e9 Muster")
    expect(already).to_be_hidden()


def test_the_dialog_waits_for_another_one_open(form: Form, hold: Callable[[str], HeldRequests]) -> None:
    """Opened while the PDF was read: what is typed there goes on."""
    held = hold("/contracts/read/")
    form.choose_pdf()
    dropdown(form.page, "seller").click()
    form.page.locator("[data-actions]").get_by_role("button", name="Add seller").click()
    adding_a_seller = form.page.locator("#new-seller-dialog")
    expect(adding_a_seller).to_be_visible()
    held.release()

    expect(form.notice).to_have_text(FILLED)
    expect(form.dialog).to_be_hidden()
    adding_a_seller.get_by_role("button", name="Cancel").click()

    expect(form.dialog).to_be_visible()
    form.dialog_holds(name="Muster GmbH")


def test_an_answer_while_add_buyer_is_open_fills_it_in(form: Form, hold: Callable[[str], HeldRequests]) -> None:
    """But for what was typed and pressed there."""
    held = hold("/contracts/read/")
    form.choose_pdf()
    form.adding_a_buyer().get_by_label("Name *").fill("Mine")
    form.dialog.get_by_role("button", name="Private person").click()
    held.release()

    form.dialog_holds(name="Mine", country="DE", type="private")
    form.cancel()
    form.adding_a_buyer()
    form.dialog_holds(name="Mine", type="business")


def test_the_dialog_come_back_to_is_empty(form: Form) -> None:
    """The browser would put back the name, and not the type."""
    form.read(PRIVATE)
    form.cancel()

    leave_and_come_back(form.page)

    form.adding_a_buyer()
    form.dialog_holds(name="", country="", type="business", address="", tax_id="", email="")
    expect(form.dialog.locator("#new-buyer-email")).to_be_hidden()


def test_what_is_typed_as_the_dialog_opens_changes_nothing_in_it(form: Form, user: User) -> None:
    form.read(CONTRACT)
    expect(form.dialog).to_be_visible()

    form.page.keyboard.type("Mine")
    form.page.keyboard.press("Enter")

    expect(form.dialog).to_be_visible()
    form.dialog_holds(name="Muster GmbH")
    assert Buyer.objects.filter(user=user).count() == 1


def test_a_contract_without_a_buyer_opens_no_dialog(form: Form) -> None:
    form.read(Stated(seller_nip="5206611611", start_date=datetime.date(2027, 1, 1)))

    expect(form.notice).to_have_text(FILLED)
    expect(form.dialog).to_be_hidden()


def test_two_buyers_with_the_contract_s_tax_number(form: Form, user: User) -> None:
    for name in ("Muster GmbH", "Muster again"):
        _buyer(user, name)
    form.page.reload()

    form.read(CONTRACT)

    expect(form.notice.locator("p")).to_have_text([FILLED, contract_reading.SEVERAL_BUYERS])
    form.holds(buyer="", name="Muster GmbH")
    expect(form.dialog).to_be_hidden()


def test_a_contract_by_the_hour_redraws_the_unit(form: Form, user: User) -> None:
    _buyer(user)
    form.page.reload()

    form.read(BY_THE_HOUR)

    form.pressed("Hours")
    expect(form.page.get_by_label("Max hours a month")).to_be_visible()
    expect(form.page.get_by_label("Max working days a year")).to_be_hidden()
    expect(form.page.get_by_text("Hourly rate")).to_be_visible()
    form.holds(max_hours_per_month="160", max_working_days="", rate="95")

    form.clear()

    form.pressed("Days")
    form.holds(max_hours_per_month="", rate="", working_hours_per_day="8")


def test_nothing_typed_or_chosen_is_replaced(form: Form, user: User) -> None:
    _buyer(user)
    form.page.reload()
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("name").fill("Mine")
    form.field("start_date").fill("2027-02-01")
    form.field("working_hours_per_day").fill("6")

    form.read(CONTRACT)

    expect(form.notice).to_have_text(FILLED)
    expect(dropdown(form.page, "buyer")).to_contain_text("Alderpine Systems")
    form.holds(name="Mine", start_date="2027-02-01", end_date="2027-12-31", working_hours_per_day="6")

    form.clear()
    form.holds(name="Mine", start_date="2027-02-01", end_date="", working_hours_per_day="6")


def test_no_figure_goes_beside_a_unit_the_user_chose(form: Form) -> None:
    """Unless it is the contract's too."""
    form.page.locator("#unit [data-value=hour]").dispatch_event("click")

    form.read(CONTRACT)
    form.pressed("Hours")
    form.holds(rate="", max_working_days="", max_hours_per_month="", currency="EUR", end_date="2027-12-31")

    form.read(BY_THE_HOUR)
    form.holds(rate="95", max_hours_per_month="160")

    form.page.locator("#unit [data-value=day]").dispatch_event("click")
    form.read(BY_THE_HOUR)
    form.pressed("Days")
    form.holds(rate="", max_hours_per_month="", max_working_days="")


def test_the_unit_shown_already_is_a_choice_once_pressed(form: Form) -> None:
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.page.get_by_role("button", name="Days", exact=True).click()

    form.read(BY_THE_HOUR)

    form.pressed("Days")
    form.holds(rate="", max_hours_per_month="")


def test_a_rate_typed_keeps_the_currency_its_buyer_set(form: Form, user: User) -> None:
    """Also where that buyer came from a PDF, and goes with it."""
    _buyer(user)
    form.page.reload()
    form.read(contract(currency="", unit=""))
    form.holds(currency="EUR")
    form.field("rate").fill("800")

    form.read(contract(buyer_tax_id="", currency="USD"))
    form.cancel()

    form.holds(buyer="", rate="800", currency="EUR")
    choose(form.page, "buyer", "Alderpine Systems")
    form.holds(rate="800", currency="EUR")

    # Emptied only to type another.
    form.field("rate").fill("")
    form.field("rate").fill("900")
    choose(form.page, "buyer", "Muster GmbH")
    choose(form.page, "buyer", "Alderpine Systems")
    form.holds(rate="900", currency="EUR")

    # Also on a form the server refused, for its missing end date.
    form.field("end_date").fill("")
    form.page.get_by_role("button", name="Create contract").click()
    expect(form.page.locator("[data-error-summary]")).to_be_visible()
    form.holds(rate="900", currency="EUR")
    form.field("rate").fill("")
    form.field("rate").blur()
    form.holds(currency="CHF")


def test_another_buyer_leaves_the_currency_of_the_pdf_s_rate(form: Form, user: User) -> None:
    """Also where the first buyer had set the same one, which it does again as the PDF goes."""
    _buyer(user)
    form.page.reload()
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.read(contract(currency="CHF"))
    form.holds(currency="CHF", rate="750.50")

    choose(form.page, "buyer", "Muster GmbH")
    form.holds(currency="CHF", rate="750.50")

    form.clear()
    form.holds(currency="EUR", rate="")
    form.read(contract(currency="USD"))
    form.holds(currency="USD", rate="750.50")


def test_no_currency_chosen_stays_none(form: Form) -> None:
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    choose(form.page, "currency", "None")

    form.read(CONTRACT)

    form.holds(currency="", rate="", max_working_days="220")


def test_a_date_half_typed_stays(form: Form) -> None:
    form.field("start_date").press("1")

    form.read(CONTRACT)

    form.holds(start_date="", end_date="2027-12-31")


def test_a_figure_typed_keeps_its_unit_and_currency(form: Form, user: User) -> None:
    """Typed beside those of the PDF before, or as a day's, which a contract by the hour would make an
    hour's."""
    _buyer(user)
    form.page.reload()
    form.read(CONTRACT)
    form.field("rate").fill("800")

    form.read(dataclasses.replace(BY_THE_HOUR, currency="USD"))

    form.pressed("Days")
    form.holds(rate="800", currency="EUR", max_hours_per_month="", max_working_days="")

    form.page.reload()
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("max_working_days").fill("200")
    form.read(BY_THE_HOUR)
    form.pressed("Days")
    form.holds(max_working_days="200", rate="")


def test_a_figure_erased_no_longer_keeps_its_unit_and_currency(form: Form, user: User) -> None:
    _buyer(user)
    form.page.reload()
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("max_working_days").fill("200")
    form.read(BY_THE_HOUR)
    form.pressed("Days")

    form.field("max_working_days").fill("")
    form.read(BY_THE_HOUR)
    form.pressed("Hours")
    form.holds(max_hours_per_month="160")

    form.page.reload()
    form.read(CONTRACT)
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("rate").fill("800")
    form.read(contract(currency="USD"))
    form.holds(currency="EUR", rate="800")

    form.field("rate").fill("")
    form.read(contract(currency="USD"))
    form.holds(currency="USD", rate="750.50")

    form.field("rate").fill("800")
    form.clear()
    choose(form.page, "seller", "Modrzewiak IT")
    form.field("rate").fill("")
    choose(form.page, "buyer", "Muster GmbH")
    form.holds(currency="EUR")


def test_a_rate_erased_after_another_pdf_follows_the_buyer_s_currency(form: Form, user: User) -> None:
    """And not that of the PDF before, which another PDF still replaces."""
    _buyer(user)
    form.page.reload()
    form.read(CONTRACT)
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("rate").fill("800")
    form.read(contract(currency="USD"))
    form.holds(currency="EUR", rate="800")

    form.field("rate").fill("")
    form.field("rate").blur()
    form.holds(currency="CHF")

    form.read(contract(currency="USD"))
    form.holds(currency="USD", rate="750.50")


def test_a_rate_erased_on_a_form_refused_follows_the_buyer_s_currency(form: Form, user: User) -> None:
    """Not that of a PDF replaced before Create, as on the page that was sent."""
    _buyer(user)
    form.page.reload()
    form.read(CONTRACT)
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("rate").fill("800")
    form.read(contract(currency="USD"))
    form.field("end_date").fill("")
    form.page.get_by_role("button", name="Create contract").click()
    expect(form.page.locator("[data-error-summary]")).to_be_visible()
    form.holds(currency="EUR", rate="800")

    form.field("rate").fill("")
    form.field("rate").blur()

    form.holds(currency="CHF")


def test_a_cap_half_typed_keeps_its_unit(form: Form) -> None:
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.field("max_working_days").press("-")

    form.read(BY_THE_HOUR)

    form.pressed("Days")
    form.holds(max_hours_per_month="")


def test_a_rate_typed_with_no_currency_gets_none(form: Form, user: User) -> None:
    """Of a buyer whose currency is not on the list, nor from a buyer the PDF chooses."""
    _buyer(user)
    form.page.reload()
    choose(form.page, "seller", "Modrzewiak IT")
    form.field("rate").evaluate("rate => rate.value = '800'")

    form.read(contract(currency="USD"))

    expect(dropdown(form.page, "buyer")).to_contain_text("Muster GmbH")
    form.holds(currency="", rate="800")

    choose(form.page, "buyer", "Alderpine Systems")
    form.holds(currency="CHF", rate="800")


def test_a_seller_that_does_not_invoice_leaves_the_next_one_invoiced(form: Form, user: User) -> None:
    Seller.objects.create(
        user=user, name="Birch IT", address=PARTY_ADDRESS, country="PL", nip="5260001246", invoicing_enabled=False
    )
    _buyer(user)
    form.page.reload()

    form.read(contract(seller_nip="5260001246"))
    expect(form.field("invoicing_enabled")).not_to_be_checked()

    form.read(CONTRACT)
    expect(form.field("invoicing_enabled")).to_be_checked()
    expect(form.page.get_by_label("Day rate")).to_be_visible()

    form.field("invoicing_enabled").uncheck()
    form.read(CONTRACT)
    expect(form.field("invoicing_enabled")).not_to_be_checked()


def test_a_form_refused_under_a_seller_that_greys_invoicing_leaves_the_next_one_as_it_was(
    form: Form, user: User
) -> None:
    Seller.objects.create(
        user=user, name="Birch IT", address=PARTY_ADDRESS, country="PL", nip="5260001246", invoicing_enabled=False
    )
    form.page.reload()
    choose(form.page, "seller", "Birch IT")
    choose(form.page, "buyer", "Alderpine Systems")

    form.page.get_by_role("button", name="Create contract").click()

    expect(form.page.locator("[data-error-summary]")).to_be_visible()
    expect(form.field("invoicing_enabled")).not_to_be_checked()
    choose(form.page, "seller", "Modrzewiak IT")
    expect(form.field("invoicing_enabled")).to_be_checked()


def test_enable_invoicing_put_back_by_the_browser_stays(form: Form) -> None:
    """Going back, Chromium puts back the box and not the hidden field: both are set here."""
    choose(form.page, "seller", "Modrzewiak IT")
    form.page.evaluate("""() => {
        document.getElementById('invoicing_enabled').checked = false;
        document.getElementById('invoicing_wanted').value = '1';
        window.dispatchEvent(new Event('pageshow'));
    }""")

    expect(form.field("invoicing_enabled")).not_to_be_checked()


def test_parties_added_since_the_page_was_opened(form: Form, user: User) -> None:
    """The page has neither to choose, and adding the buyer would make it twice."""
    _buyer(user)
    Seller.objects.create(user=user, name="Birch IT", address=PARTY_ADDRESS, country="PL", nip="5260001246")

    form.read(contract(seller_nip="5260001246"))

    missing = "The contract's {} is missing from this page. Reload it and choose the PDF again."
    expect(form.notice.locator("p")).to_have_text([FILLED, missing.format("seller"), missing.format("buyer")])
    form.holds(seller="", buyer="")
    expect(form.dialog).to_be_hidden()


def test_no_rate_goes_beside_a_currency_that_is_not_the_contract_s(form: Form) -> None:
    """Chosen by the user, or set by a buyer chosen before the PDF."""
    choose(form.page, "seller", "Modrzewiak IT")
    choose(form.page, "buyer", "Alderpine Systems")
    form.holds(currency="CHF")

    form.read(CONTRACT)
    form.holds(currency="CHF", rate="", max_working_days="220")

    choose(form.page, "currency", "USD")
    form.read(CONTRACT)
    form.holds(currency="USD", rate="", max_working_days="220")

    form.read(contract(currency="USD"))
    form.holds(currency="USD", rate="750.50")


def test_the_words_each_field_was_read_from(form: Form, user: User) -> None:
    """Under the field, or the buttons, once where the rate and its currency share them. They go as the
    field changes, or the PDF."""
    _buyer(user)
    form.page.reload()
    form.read(
        CONTRACT,
        {
            "seller_nip": "NIP 520-661-16-11",
            "buyer_tax_id": "USt-IdNr. DE 811 111 111",
            "buyer_name": "Muster GmbH",
            "start_date": "from <b>1 January</b> 2027",
            "unit": "for each day worked",
            "max_working_days": "at most 220 days",
            "hours_per_day": "7 hours a day",
            "rate": "EUR 750.50 a day",
            "currency": "EUR 750.50 a day",
        },
    )

    under = {
        "[data-dropdown-drawn]:has(#seller)": "NIP 520-661-16-11",
        "[data-dropdown-drawn]:has(#buyer)": "USt-IdNr. DE 811 111 111",
        "#name": "Muster GmbH",
        "#start_date": "from <b>1 January</b> 2027",
        "[data-fields-row]:has(#unit)": "for each day worked",
        "div:has(> #max_working_days)": "at most 220 days",
        "#working_hours_per_day": "7 hours a day",
        "[data-fields-row]:has(#rate)": "EUR 750.50 a day",
    }
    for field, words in under.items():
        expect(form.page.locator(f"{field} + .field-note")).to_have_text(f'"{words}"')
    expect(form.words).to_have_count(len(under))

    # Add buyer, cancelled, changes nothing.
    form.adding_a_buyer().get_by_role("button", name="Cancel").click()
    expect(form.words).to_have_count(len(under))

    form.field("name").fill("Mine")
    form.page.get_by_role("button", name="Hours", exact=True).click()
    choose(form.page, "buyer", "Alderpine Systems")
    expect(form.words).to_have_count(len(under) - 3)

    form.clear()
    expect(form.words).to_have_count(0)


def test_another_pdf_replaces_what_the_last_one_filled_in(form: Form, user: User) -> None:
    """The buyer too, also once Add buyer was opened and cancelled, and the unit. What the second
    doesn't state is emptied."""
    _buyer(user)
    _buyer(user, "Cloud Inc.", "US", "12-3456789")
    form.page.reload()
    form.read(CONTRACT)
    expect(dropdown(form.page, "buyer")).to_contain_text("Muster GmbH")
    form.adding_a_buyer().get_by_role("button", name="Cancel").click()

    form.read(
        dataclasses.replace(
            BY_THE_HOUR,
            buyer_name="Cloud Inc.",
            buyer_country="US",
            buyer_tax_id="123456789",
            currency="USD",
            end_date=None,
            hours_per_day=None,
        )
    )

    expect(dropdown(form.page, "buyer")).to_contain_text("Cloud Inc.")
    form.pressed("Hours")
    form.holds(
        name="Cloud Inc.", end_date="", currency="USD", rate="95", max_working_days="", working_hours_per_day="8"
    )


def test_a_buyer_added_is_the_user_s(form: Form, user: User) -> None:
    """In place of the PDF's, whose words go, and another PDF leaves it."""
    _buyer(user)
    form.page.reload()
    form.read(CONTRACT, {"buyer_tax_id": "DE 811 111 111"})
    expect(form.words).to_have_count(1)
    dialog = form.adding_a_buyer()
    dialog.get_by_label("Name *").fill("Birch Ltd")
    choose(form.page, "new-buyer-country", "Canada")
    dialog.get_by_role("button", name="Add buyer").click()

    expect(dropdown(form.page, "buyer")).to_contain_text("Birch Ltd")
    expect(form.words).to_have_count(0)
    form.read(CONTRACT)
    expect(dropdown(form.page, "buyer")).to_contain_text("Birch Ltd")


def test_no_pdf_chosen_empties_the_form_and_the_currency_follows_the_buyer_again(form: Form) -> None:
    form.read(CONTRACT)
    form.holds(currency="EUR", currency_chosen="1")
    form.cancel()

    form.clear()

    form.holds(seller="", name="", start_date="", currency="", rate="", max_working_days="", working_hours_per_day="8")
    choose(form.page, "buyer", "Alderpine Systems")
    form.holds(currency="CHF")


def test_the_currency_of_a_buyer_the_pdf_chose_goes_with_it(form: Form, user: User) -> None:
    """A contract that states none is offered in its buyer's, which another's doesn't keep."""
    _buyer(user)
    form.page.reload()
    form.read(contract(currency=""))
    form.holds(currency="EUR", rate="")

    form.read(contract(buyer_tax_id="", currency="USD"))

    form.holds(buyer="", currency="USD", rate="750.50")


def test_a_form_the_server_refused_keeps_what_was_filled_in(form: Form, user: User) -> None:
    """And still knows it from what was typed, so another PDF replaces it."""
    _buyer(user)
    form.page.reload()
    form.read(BY_THE_HOUR)
    form.field("end_date").fill("")
    form.field("name").fill("Mine")

    form.page.get_by_role("button", name="Create contract").click()

    expect(form.page.locator("[data-error-summary]")).to_be_visible()
    expect(dropdown(form.page, "buyer")).to_contain_text("Muster GmbH")
    form.pressed("Hours")
    form.holds(rate="95", currency="EUR", max_hours_per_month="160", working_hours_per_day="7", end_date="")

    form.read(contract(currency="USD", hours_per_day=None))

    form.pressed("Days")
    form.holds(name="Mine", rate="750.50", currency="USD", max_hours_per_month="", max_working_days="220")
    form.holds(working_hours_per_day="8", end_date="2027-12-31")


def test_a_contract_nothing_was_read_from(form: Form, page_errors: PageErrors) -> None:
    form.read(None)
    expect(form.notice).to_have_text(contract_reading.UNREADABLE)

    form.read(Stated())
    expect(form.notice).to_have_text("Nothing filled in.")

    form.read(Stated(), notes=("The contract is not signed.",))
    expect(form.notice).to_have_text("The contract is not signed.")

    form.page.route("**/contracts/read/", lambda route: route.abort())
    page_errors.expect_failure("/contracts/read/")
    form.read(CONTRACT)
    expect(form.notice).to_have_text("Not read. Choose the PDF again, or enter the details below.")
    # Let go of, or the browser would say nothing of the same file chosen again.
    expect(form.page.locator("#file")).to_have_value("")


def test_a_file_refused_is_let_go_of(form: Form) -> None:
    """Or the browser would say nothing of the same file chosen again, once it is put right."""
    form.page.locator("#file").set_input_files({"name": "contract.pdf", "mimeType": "application/pdf", "buffer": b"no"})

    expect(form.page.get_by_text("Choose a PDF file.")).to_be_visible()
    expect(form.page.locator("#file")).to_have_value("")
