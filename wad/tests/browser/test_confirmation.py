"""Settings' buttons and the consent page that ask again for the password, pressed in a browser: the
page asking for it, then what was pressed goes through (`accounts.confirmation_required`)."""

from __future__ import annotations

import json
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import User as Account
from django.urls import reverse
from playwright.sync_api import expect

from wad import keys
from wad.models import ApiToken
from wad.tests.browser.conftest import PASSWORD
from wad.tests.test_oauth import CHALLENGE, CLAUDE_CODE

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from playwright.sync_api import Page

    from wad.tests.http import Publisher

pytestmark = pytest.mark.browser


def _give_password(page: Page) -> None:
    expect(page.get_by_role("heading", name="Confirm your password")).to_be_visible()
    page.locator("#id_password").fill(PASSWORD)
    page.get_by_role("button", name="Continue").click()


def test_a_token_is_shown_and_the_page_is_settings_again(logged_in: Page) -> None:
    logged_in.goto(reverse("settings"))
    logged_in.get_by_role("button", name="New token").click()
    dialog = logged_in.locator("#new-token-dialog")
    dialog.get_by_label("Name").fill("Claude")
    dialog.get_by_role("button", name="Read and change").click()
    dialog.get_by_role("button", name="Create").click()

    _give_password(logged_in)

    expect(logged_in.locator("#created-token-dialog")).to_be_visible()
    assert ApiToken.objects.get().can_write
    logged_in.reload()
    expect(logged_in).to_have_url(re.compile(rf"{reverse('settings')}$"))
    assert ApiToken.objects.count() == 1


def test_a_calendar_address_is_created_and_reset(logged_in: Page) -> None:
    logged_in.goto(reverse("settings"))
    logged_in.get_by_role("button", name="Create address").click()
    _give_password(logged_in)
    expect(logged_in.locator("#created-calendar-dialog")).to_be_visible()

    logged_in.reload()
    logged_in.get_by_role("button", name="Reset address").click()
    logged_in.locator("#reset-calendar-dialog").get_by_role("button", name="Reset", exact=True).click()

    expect(logged_in.locator("#created-calendar-dialog")).to_be_visible()


def test_the_account_is_deleted(logged_in: Page, user: User) -> None:
    logged_in.goto(reverse("settings"))
    logged_in.get_by_role("button", name="Delete account").click()
    dialog = logged_in.locator("#delete-dialog")
    dialog.get_by_role("textbox").fill(user.email)
    dialog.get_by_role("button", name="Delete account").click()

    _give_password(logged_in)

    expect(logged_in.get_by_text("Account deleted.")).to_be_visible()
    assert not Account.objects.exists()


class _Back(BaseHTTPRequestHandler):
    """The assistant on the user's computer, where the consent page sends them back to."""

    def do_GET(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<link rel=icon href='data:,'>Back at the assistant")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


@pytest.fixture
def assistant() -> Iterator[str]:
    """The address Claude Code listens at, on another origin than the site's."""
    server = HTTPServer(("127.0.0.1", 0), _Back)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    yield f"http://127.0.0.1:{server.server_port}/callback"

    server.shutdown()
    server.server_close()


def test_an_assistant_is_connected(
    logged_in: Page, user: User, base_url: str, publisher: Publisher, assistant: str
) -> None:
    """Asked before the page is shown, so the way back is from the consent page, whose
    Content-Security-Policy lets it through, and not from the one asking for the password."""
    publisher.publish(str(CLAUDE_CODE["client_id"]), json.dumps(CLAUDE_CODE).encode())
    keys.create(user, PASSWORD)
    asked = {
        "response_type": "code",
        "client_id": CLAUDE_CODE["client_id"],
        "redirect_uri": assistant,
        "scope": "read write",
        "state": "a-state",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "resource": f"{base_url}{reverse('mcp')}",
    }
    logged_in.goto(f"{reverse('idp:oidc:authorization')}?{urlencode(asked)}")

    _give_password(logged_in)
    logged_in.get_by_role("button", name="Connect").click()

    expect(logged_in.get_by_text("Back at the assistant")).to_be_visible()
    assert "state=a-state" in logged_in.url
    assert "code=" in logged_in.url
