"""The switches on Settings saved as they change (data-saves-as-changed, static/js/feedback.js):
what the page shows as each save is answered, refused, or never arrives."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import ANY

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad.models import CalendarToken, EmailReminders, generate_calendar_token, hash_token

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import User
    from playwright.sync_api import Locator, Page

    from wad.tests.browser.conftest import HeldRequests, PageErrors

pytestmark = pytest.mark.browser

SAVE_REMINDERS = reverse("save_email_reminders")
SAVE_CALENDAR = reverse("save_calendar_contents")
NOT_SAVED = "Not saved. Try again."


def _toast(page: Page, kind: str) -> Locator:
    return page.locator(f"#toasts .toast-{kind}")


def _calendar_address(user: User) -> None:
    """A calendar subscription carrying both kinds of date, which Settings shows a switch for each of."""
    CalendarToken.objects.create(user=user, token_hash=hash_token(generate_calendar_token()))


def test_a_switch_is_saved_as_it_changes(logged_in: Page, user: User) -> None:
    """Saved with nothing else to show for it: the page drawn again has it as it was left."""
    logged_in.goto(reverse("settings"))

    with logged_in.expect_response(f"**{SAVE_REMINDERS}"):
        logged_in.locator("#tax_dates").uncheck()
    logged_in.reload()

    expect(logged_in.locator("#tax_dates")).not_to_be_checked()
    expect(logged_in.locator("#overdue_invoices")).to_be_checked()
    assert not EmailReminders.objects.get(user=user).tax_dates


def test_a_save_that_never_arrives_puts_the_switch_back(
    logged_in: Page, hold: Callable[[str], HeldRequests], page_errors: PageErrors
) -> None:
    held = hold(SAVE_REMINDERS)
    page_errors.expect_failure(SAVE_REMINDERS)
    logged_in.goto(reverse("settings"))

    logged_in.locator("#tax_dates").uncheck()
    held.fail()

    expect(_toast(logged_in, "error")).to_have_text(NOT_SAVED)
    expect(logged_in.locator("#tax_dates")).to_be_checked()


def test_a_change_made_while_saving_waits_for_the_save_and_outlives_its_failure(
    logged_in: Page, user: User, hold: Callable[[str], HeldRequests], page_errors: PageErrors
) -> None:
    """The switch changed again before the first save is answered: the saves after it wait for that
    answer and send the switch as it then stands, so a failed first save leaves the newer choice
    on the page and on the server.

    Turned off, on and off again, from the keyboard: a form being saved takes no pointer. Sent at
    once, the second save would say on.
    """
    held = hold(SAVE_REMINDERS)
    page_errors.expect_failure(SAVE_REMINDERS)
    logged_in.goto(reverse("settings"))
    switch = logged_in.locator("#tax_dates")

    for _ in range(3):
        switch.press("Space")
    held.fail()

    expect(_toast(logged_in, "error")).to_have_text(NOT_SAVED)
    expect(switch).not_to_be_checked()

    answers = [held.release() for _ in range(2)]

    assert [answer.request.post_data_json for answer in answers] == [
        {"csrfmiddlewaretoken": ANY, "kind": "tax_dates"}
    ] * 2
    assert all(answer.ok for answer in answers)
    assert not EmailReminders.objects.get(user=user).tax_dates


def test_the_calendar_s_switches_put_back_the_line_under_them(logged_in: Page, user: User) -> None:
    """Each answer is the line saying the calendar carries nothing, drawn as both switches stand."""
    _calendar_address(user)
    logged_in.goto(reverse("settings"))
    empty = logged_in.locator("#feed-empty")

    with logged_in.expect_response(f"**{SAVE_CALENDAR}"):
        logged_in.locator("#time_off").uncheck()
    expect(empty).to_be_empty()
    with logged_in.expect_response(f"**{SAVE_CALENDAR}"):
        logged_in.locator("#deadlines").uncheck()

    expect(empty).to_have_text("Nothing selected: the calendar will be empty.")


def test_a_refused_save_says_why_puts_the_switch_back_and_leaves_the_page(
    logged_in: Page, user: User, page_errors: PageErrors
) -> None:
    """Refused (`feedback.refused_change`): the calendar's address was removed from another tab, so
    the switch has nothing to be saved on. The server's words in a red toast, and nothing swapped."""
    _calendar_address(user)
    page_errors.expect_refusal(SAVE_CALENDAR, 409)
    logged_in.goto(reverse("settings"))
    CalendarToken.objects.filter(user=user).delete()

    # Clicked rather than unchecked: the switch may be back before Playwright looks at it again.
    logged_in.locator("#time_off").click()

    expect(_toast(logged_in, "error")).to_have_text("Not saved: the calendar address was removed.")
    expect(logged_in.locator("#time_off")).to_be_checked()
    expect(logged_in.locator("#feed-empty")).to_be_empty()
