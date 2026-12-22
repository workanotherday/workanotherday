"""A document with KSeF or the Ministry, asked after by its page until it is settled
(static/js/invoice.js, filing.js): the page asks on its own clock, which the tests move on
(`next_asked`), and is drawn again once the stand-in has an answer."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.urls import reverse
from ksef2 import ExceptionCode, KSeFApiError
from playwright.sync_api import expect

from wad import keys
from wad.fakes.gateway import Outcome as GatewayOutcome
from wad.fakes.ksef import Ksef
from wad.fakes.ksef import Outcome as KsefOutcome
from wad.ksef.sending import resolve, send
from wad.models import RYCZALT_RATE, Buyer, Filing, Invoice, Seller
from wad.tests import gateway, ksef
from wad.tests.browser.conftest import TODAY, next_asked
from wad.tests.factories import make_contract, seal_token, store_invoice

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from playwright.sync_api import BrowserContext, Page

    from wad.fakes.gateway import Gateway
    from wad.tests.browser.conftest import PageErrors
    from wad.tests.http import Publisher

pytestmark = pytest.mark.browser

TOKEN = "test-token"
# The year whose JPK_EWP is filed: the one before the tests' day.
YEAR = 2025
# What the taxpayer's PIT return two years back said, which the Ministry takes as the signature.
AUTHORISING_REVENUE = "480000.00"


@pytest.fixture
def seller(user: User, data_key: bytes) -> Seller:
    """A Polish sole trader keeping its taxes here, its KSeF token sealed under the key the browser's
    session holds."""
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
        business_started_on=datetime.date(YEAR - 1, 1, 1),
        taxes_enabled=True,
    )
    seal_token(seller, TOKEN, data_key)
    buyer = Buyer.objects.create(
        user=user, name="Example AG", address="Bahnhofstrasse 1, 8001 Zurich", country="CH", tax_id="CHE-123.456.789"
    )
    make_contract(
        user,
        seller=seller,
        buyer=buyer,
        max_working_days=216,
        ryczalt_rate=RYCZALT_RATE,
        start_date=datetime.date(YEAR, 1, 1),
        end_date=datetime.date(YEAR + 1, 12, 31),
    )

    return seller


@pytest.fixture
def clocked(logged_in: Page) -> Page:
    """The page on Playwright's clock, standing still at noon on the tests' day: only `next_asked`
    moves it on. Installed an hour before, as it runs until it is paused, and is not paused at a
    time it has passed."""
    noon = datetime.datetime.combine(TODAY, datetime.time(12), tzinfo=datetime.UTC)
    logged_in.clock.install(time=noon - datetime.timedelta(hours=1))
    logged_in.clock.pause_at(noon)

    return logged_in


@pytest.fixture
def fake_ksef() -> Iterator[Ksef]:
    with ksef.talking_to() as fake:
        yield fake


@pytest.fixture
def in_flight(seller: Seller, fake_ksef: Ksef, publisher: Publisher) -> Invoice:
    """December's invoice, its rate published by NBP, sent and kept processing by KSeF."""
    publisher.add_rate("CHF", datetime.date(YEAR, 12, 30), "4.0000")
    record = store_invoice(seller.contracts.get(), month=datetime.date(YEAR, 12, 1))
    fake_ksef.answer_next(KsefOutcome.PROCESS)
    send(record, TOKEN)
    record.refresh_from_db()
    assert record.state == Invoice.State.SENDING

    return record


def test_an_invoice_with_ksef_is_asked_after_until_ksef_settles_it(
    clocked: Page, in_flight: Invoice, fake_ksef: Ksef
) -> None:
    """Asked again while KSeF is still processing it, then drawn again once KSeF has accepted it."""
    status = reverse("invoice_status", kwargs={"pk": in_flight.pk})
    clocked.goto(reverse("invoice_detail", kwargs={"pk": in_flight.pk}))

    assert next_asked(clocked, status).json()["state"] == "sending"
    expect(clocked.get_by_text("Waiting for KSeF.")).to_be_visible()

    fake_ksef.settle(in_flight.invoice_reference, accepted=True)
    with clocked.expect_navigation():
        next_asked(clocked, status)

    expect(clocked.locator(".steps").get_by_text("KSeF number", exact=True)).to_be_visible()
    expect(clocked.locator("[data-polls]")).to_have_count(0)


@pytest.mark.parametrize("dropped", [keys.COOKIE_NAME, "sessionid"], ids=["key-gone", "logged-out"])
def test_an_invoice_asked_after_without_the_key_goes_to_log_in(
    clocked: Page, context: BrowserContext, in_flight: Invoice, page_errors: PageErrors, dropped: str
) -> None:
    """Asking KSeF needs the token, which only a session logged in with the password can open: one
    that cannot, or none at all, is sent to log in, to come back to the invoice."""
    status = reverse("invoice_status", kwargs={"pk": in_flight.pk})
    detail = reverse("invoice_detail", kwargs={"pk": in_flight.pk})
    page_errors.expect_refusal(status, 401)
    clocked.goto(detail)
    context.clear_cookies(name=dropped)

    with clocked.expect_navigation():
        next_asked(clocked, status)

    expect(clocked.get_by_role("heading", name="Log in")).to_be_visible()
    address = urlsplit(clocked.url)
    assert address.path == reverse("account_login")
    assert parse_qs(address.query)["next"] == [detail]


def test_an_accepted_invoice_without_its_upo_asks_for_it_on_a_visit(
    logged_in: Page, in_flight: Invoice, fake_ksef: Ksef
) -> None:
    """The page asks by itself, once. A later visit, the UPO there, asks no more."""
    fake_ksef.settle(in_flight.invoice_reference, accepted=True)
    missing = KSeFApiError(400, ExceptionCode.UPO_NOT_FOUND, "No UPO yet.")
    with mock.patch.object(Ksef, "upo", side_effect=missing):
        assert resolve(in_flight, TOKEN)
    assert not in_flight.upo
    status = reverse("invoice_status", kwargs={"pk": in_flight.pk})

    with logged_in.expect_response(lambda response: response.url.endswith(status)) as asked:
        logged_in.goto(reverse("invoice_detail", kwargs={"pk": in_flight.pk}))

    assert asked.value.json()["state"] == "accepted"
    in_flight.refresh_from_db()
    assert in_flight.ksef_number in in_flight.upo

    logged_in.reload()
    expect(logged_in.locator("[data-awaits-upo]")).to_have_count(0)


@pytest.fixture
def fake_gateway() -> Iterator[Gateway]:
    with gateway.talking_to() as fake:
        yield fake


@pytest.fixture
def produced(seller: Seller, user: User, publisher: Publisher) -> Filing:
    """The year's JPK_EWP, produced from March's invoice, issued and its rate published by NBP."""
    publisher.add_rate("CHF", datetime.date(YEAR, 3, 30), "4.0000")
    record = store_invoice(seller.contracts.get(), month=datetime.date(YEAR, 3, 1))
    Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
    client = Client()
    client.force_login(user)
    client.post(reverse("filing_create", kwargs={"pk": seller.pk, "year": YEAR}))

    return Filing.objects.get()


def test_a_file_sent_is_asked_after_until_the_ministry_settles_it(
    clocked: Page, seller: Seller, produced: Filing, fake_gateway: Gateway
) -> None:
    """Sent from its tab, which is drawn again waiting for the UPO; asked again while the gateway is
    still processing it, then drawn again once it has accepted it."""
    status = reverse("filing_status", kwargs={"pk": produced.pk})
    fake_gateway.answer_next(GatewayOutcome.PROCESS)
    clocked.goto(reverse("filing_list", kwargs={"pk": seller.pk, "year": YEAR}))

    clocked.locator("#revenue").fill(AUTHORISING_REVENUE)
    with clocked.expect_navigation():
        clocked.get_by_role("button", name="Send", exact=True).click()

    expect(clocked.get_by_text("Sent. Waiting for the UPO.")).to_be_visible()
    assert next_asked(clocked, status).json()["in_flight"]

    produced.refresh_from_db()
    fake_gateway.settle(produced.reference_number, accepted=True)
    with clocked.expect_navigation():
        next_asked(clocked, status)

    expect(clocked.get_by_role("button", name="Show UPO")).to_be_visible()


def test_a_file_asked_after_logged_out_goes_to_log_in(
    clocked: Page, context: BrowserContext, seller: Seller, produced: Filing, fake_gateway: Gateway
) -> None:
    """A session logged out since is sent to log in, to come back to the tab. The asking is redirected
    to the login page, which allauth answers in JSON of its own, saying no file is in flight: so the
    tab is drawn again, and logging in comes first."""
    status = reverse("filing_status", kwargs={"pk": produced.pk})
    tab = reverse("filing_list", kwargs={"pk": seller.pk, "year": YEAR})
    fake_gateway.answer_next(GatewayOutcome.PROCESS)
    clocked.goto(tab)
    clocked.locator("#revenue").fill(AUTHORISING_REVENUE)
    with clocked.expect_navigation():
        clocked.get_by_role("button", name="Send", exact=True).click()
    context.clear_cookies(name="sessionid")

    with clocked.expect_navigation():
        next_asked(clocked, status)

    expect(clocked.get_by_role("heading", name="Log in")).to_be_visible()
    address = urlsplit(clocked.url)
    assert address.path == reverse("account_login")
    assert parse_qs(address.query)["next"] == [tab]
