"""The shell around every page once logged in (static/js/shell.js): the menus popping up from the
header, the lists folding away in the sidebar, and the sidebar as a drawer on a phone."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from playwright.sync_api import Page, ViewportSize

pytestmark = pytest.mark.browser

PHONE: ViewportSize = {"width": 390, "height": 844}


@pytest.fixture
def settings_page(logged_in: Page, user: User) -> Page:
    """Settings, for an account with a contract running, which the sidebar lists under Contracts."""
    make_contract(user, name="FENNWERK", start_date=datetime.date(2025, 1, 1), end_date=datetime.date(2026, 12, 31))
    logged_in.goto(reverse("settings"))

    return logged_in


def test_a_menu_opens_on_a_press_and_closes_on_a_press_outside(settings_page: Page) -> None:
    account = settings_page.get_by_role("button", name="owner@example.com")
    account.click()

    expect(settings_page.get_by_role("menuitem", name="Settings")).to_be_visible()
    expect(account).to_have_attribute("aria-expanded", "true")

    settings_page.get_by_role("heading", level=1).click()

    expect(settings_page.get_by_role("menuitem", name="Settings")).to_be_hidden()
    expect(account).to_have_attribute("aria-expanded", "false")


def test_one_menu_is_open_at_a_time(settings_page: Page) -> None:
    """The bell's opening closes the account menu."""
    settings_page.get_by_role("button", name="owner@example.com").click()
    settings_page.get_by_role("button", name="Notifications").click()

    expect(settings_page.get_by_role("menuitem", name="Settings")).to_be_hidden()
    expect(settings_page.locator("#notifications-menu")).to_be_visible()


def test_escape_closes_a_menu_with_the_focus_back_on_its_button(settings_page: Page) -> None:
    account = settings_page.get_by_role("button", name="owner@example.com")
    account.click()
    settings_page.keyboard.press("Tab")

    expect(settings_page.get_by_role("menuitem", name="Settings")).to_be_focused()

    settings_page.keyboard.press("Escape")

    expect(settings_page.get_by_role("menuitem", name="Settings")).to_be_hidden()
    expect(account).to_be_focused()


def test_a_folding_list_opens_and_stays_as_left(settings_page: Page) -> None:
    """Folded until asked for, and drawn as it was last left on the next page."""
    toggle = settings_page.get_by_role("button", name="Show active contracts")
    contract = settings_page.get_by_role("link", name="FENNWERK")

    expect(contract).to_be_hidden()

    toggle.click()

    expect(contract).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")

    settings_page.reload()

    expect(contract).to_be_visible()

    toggle.click()
    settings_page.reload()

    expect(contract).to_be_hidden()


@pytest.fixture
def phone(logged_in: Page) -> Page:
    """Settings on a phone, where the sidebar is a drawer opened from the header."""
    logged_in.set_viewport_size(PHONE)
    logged_in.goto(reverse("settings"))

    return logged_in


def test_on_a_phone_the_sidebar_is_a_drawer(phone: Page) -> None:
    """Off the screen until opened, and then all there is to reach, the focus in it; Escape puts it
    away with the focus back on the button that opened it."""
    sidebar, header = phone.locator("#sidebar"), phone.locator("header")
    content = phone.locator("[data-under-drawer]").filter(has=phone.locator("main"))
    opener = phone.get_by_role("button", name="Open menu")

    expect(sidebar).not_to_be_in_viewport()
    expect(sidebar).to_have_js_property("inert", value=True)

    opener.click()

    expect(sidebar).to_be_in_viewport(ratio=1)
    expect(phone.get_by_role("button", name="Close menu")).to_be_focused()
    expect(header).to_have_js_property("inert", value=True)
    expect(content).to_have_js_property("inert", value=True)

    phone.keyboard.press("Escape")

    expect(sidebar).not_to_be_in_viewport()
    expect(opener).to_be_focused()
    expect(header).to_have_js_property("inert", value=False)
    expect(content).to_have_js_property("inert", value=False)


def test_the_drawer_closes_on_its_button_or_beside_it(phone: Page) -> None:
    """A press on the backdrop beside the drawer, to its right."""
    sidebar = phone.locator("#sidebar")
    phone.get_by_role("button", name="Open menu").click()
    phone.get_by_role("button", name="Close menu").click()

    expect(sidebar).not_to_be_in_viewport()

    phone.get_by_role("button", name="Open menu").click()
    phone.locator("#drawer-backdrop").click(position={"x": PHONE["width"] - 20, "y": PHONE["height"] // 2})

    expect(sidebar).not_to_be_in_viewport()


def test_a_window_widened_past_a_phone_puts_the_sidebar_beside_the_page(phone: Page) -> None:
    """The open drawer is closed, and the page and the sidebar are both in reach."""
    phone.get_by_role("button", name="Open menu").click()
    phone.set_viewport_size({"width": 1280, "height": 720})

    expect(phone.locator("#drawer-backdrop")).to_be_hidden()
    expect(phone.locator("header")).to_have_js_property("inert", value=False)
    expect(phone.locator("#sidebar")).to_have_js_property("inert", value=False)
    expect(phone.locator("#sidebar")).to_be_in_viewport()
