"""What a page asking for a security key says when the browser could not use one
(static/js/security-key.js), the key one of Chromium's virtual authenticators."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.tests.browser.conftest import PASSWORD

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, CDPSession, Page

pytestmark = pytest.mark.browser

# Records in window.noticeSaid what the notice it is given says after each change to it.
WATCHED = """notice => {
    window.noticeSaid = [];
    new MutationObserver(() => window.noticeSaid.push(notice.textContent)).observe(
        notice, {childList: true, characterData: true, subtree: true},
    );
}"""


@pytest.fixture
def webauthn(logged_in: Page, context: BrowserContext) -> CDPSession:
    """The browser's virtual authenticators, none plugged in yet."""
    session = context.new_cdp_session(logged_in)
    session.send("WebAuthn.enable")

    return session


def _plug_in(webauthn: CDPSession) -> str:
    """A security key plugged in, touched as soon as it is asked for, by its id."""
    options = {
        "protocol": "ctap2",
        "transport": "usb",
        "hasResidentKey": True,
        "hasUserVerification": True,
        "isUserVerified": True,
        "automaticPresenceSimulation": True,
    }

    return webauthn.send("WebAuthn.addVirtualAuthenticator", {"options": options})["authenticatorId"]


@pytest.fixture
def adding(logged_in: Page) -> Page:
    """The page adding a security key, the password given again first, as allauth asks of a session
    that did not log in with it."""
    logged_in.goto(reverse("mfa_add_webauthn"))
    logged_in.get_by_role("textbox", name="Password").fill(PASSWORD)
    with logged_in.expect_navigation():
        logged_in.get_by_role("button", name="Continue").click()

    return logged_in


def _add(page: Page, name: str) -> None:
    page.get_by_label("Name").fill(name)
    page.get_by_role("button", name="Add", exact=True).click()


def _added(page: Page) -> None:
    """The account's first key added with the key plugged in, which takes the page on to the
    recovery codes."""
    with page.expect_navigation():
        _add(page, "Desk key")


def test_a_key_the_account_has_is_said_to_be_added_already(adding: Page, webauthn: CDPSession) -> None:
    """Refused by the browser itself, as the account's keys are those the page names to leave out.
    Said again on a second try, the notice emptied and written in again, so a screen reader says it
    again."""
    _plug_in(webauthn)
    _added(adding)
    adding.goto(reverse("mfa_add_webauthn"))
    notice = adding.locator("#security-key-error")

    _add(adding, "Desk key again")

    expect(notice).to_be_visible()
    expect(notice).to_have_text("Key already added.")

    notice.evaluate(WATCHED)
    adding.get_by_role("button", name="Add", exact=True).click()

    adding.wait_for_function("() => window.noticeSaid.at(-1) === 'Key already added.'")
    assert adding.evaluate("window.noticeSaid") == ["", "Key already added."]


def test_a_key_the_account_does_not_have_is_said_not_to_be_used(adding: Page, webauthn: CDPSession) -> None:
    """Asked for the account's key again with only another key plugged in, the browser says no key
    was used, and the page says so in its own words."""
    first = _plug_in(webauthn)
    _added(adding)
    webauthn.send("WebAuthn.removeVirtualAuthenticator", {"authenticatorId": first})
    _plug_in(webauthn)
    adding.goto(reverse("mfa_reauthenticate_webauthn"))

    adding.get_by_role("button", name="Use security key").click()

    notice = adding.locator("#security-key-error")
    expect(notice).to_be_visible()
    expect(notice).to_have_text("Security key not used. Try again.")
