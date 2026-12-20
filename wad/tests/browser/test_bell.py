"""The bell in the header (wad/_bell.html): its list loaded into it once the page is drawn, what it
says when that fails, and its badge emptied once it is opened."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import Invoice, NotificationState
from wad.tests.browser.conftest import settled
from wad.tests.factories import make_contract, store_invoice

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import User
    from playwright.sync_api import Page

    from wad.tests.browser.conftest import HeldRequests, PageErrors

pytestmark = pytest.mark.browser


@pytest.fixture
def rejected(user: User) -> Invoice:
    """The last invoice of a contract over, which KSeF rejected: the one thing the bell lists."""
    contract = make_contract(
        user, start_date=datetime.date(2025, 1, 1), end_date=datetime.date(2025, 12, 31), max_working_days=200
    )
    invoice = store_invoice(contract, month=datetime.date(2025, 12, 1))
    Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.REJECTED)
    invoice.refresh_from_db()

    return invoice


def test_the_list_loads_and_opening_it_marks_it_seen(logged_in: Page, user: User, rejected: Invoice) -> None:
    """Loaded as the page is drawn, the list fills the badge; the first press opens it and empties
    the badge."""
    logged_in.goto(reverse("settings"))
    bell, badge = logged_in.get_by_role("button", name="Notifications"), logged_in.locator("#notifications-badge")

    expect(badge.locator(".sr-only")).to_have_text("1 new")
    # The list's form sends only once htmx has settled the list, the badge with it.
    settled(badge)

    with logged_in.expect_response(f"**{reverse('notifications_seen')}"):
        bell.click()

    expect(logged_in.get_by_role("menuitem", name=f"Invoice {rejected.number} rejected by KSeF")).to_be_visible()
    expect(badge).to_be_empty()
    assert NotificationState.objects.filter(user=user, seen_at__isnull=False).count() == 1


def test_a_list_that_fails_to_load_says_so(
    logged_in: Page, hold: Callable[[str], HeldRequests], page_errors: PageErrors
) -> None:
    held = hold(reverse("notifications"))
    page_errors.expect_failure(reverse("notifications"))
    logged_in.goto(reverse("settings"))

    held.fail()
    logged_in.get_by_role("button", name="Notifications").click()

    expect(logged_in.get_by_text("Notifications not loaded. Reload the page.")).to_be_visible()
    expect(logged_in.get_by_text("Loading...")).to_be_hidden()
