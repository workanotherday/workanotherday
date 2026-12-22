"""The browser tests: the scripts in static/js run in Chromium against the application.

The pages come from a live server with the real settings, the Content-Security-Policy included,
and the static files from the manifest `make test` collects, as production serves them.
Outside services stay behind the stand-in every test has (wad/tests/http.py).
"""

from __future__ import annotations

import datetime
import os
import re
import time
import warnings
from typing import TYPE_CHECKING, NamedTuple

import pytest
from allauth.account.models import EmailAddress
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Error, expect
from pytest_django.live_server_helper import LiveServer

from wad import keys
from wad.tests.clock import today_is
from wad.tests.factories import log_in

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        ConsoleMessage,
        Locator,
        Page,
        Playwright,
        Request,
        Response,
        Route,
    )
    from pytest_django.fixtures import Settings

PASSWORD = "correct horse battery staple"
TODAY = datetime.date(2026, 1, 5)

# How long a test waits for the page to send a request it holds (`HeldRequests`): as long as
# Playwright's `expect` waits by default.
WAIT_SECONDS = 5


@pytest.fixture(scope="session")
def django_db_modify_db_settings(tmp_path_factory: pytest.TempPathFactory) -> None:
    """The test database in a file, where pytest-django would keep it in memory.

    The live server shares a database in memory among the threads it answers on, as one connection,
    which two requests at once use together and can deadlock on: the bell's list and a status the
    page asks after, say. In a file, each thread has a connection of its own, as in production.
    """
    settings.DATABASES["default"]["TEST"]["NAME"] = str(tmp_path_factory.mktemp("database") / "test.sqlite3")


@pytest.fixture(scope="session")
def live_server(request: pytest.FixtureRequest) -> Iterator[LiveServer]:
    """pytest-django's live server, its static files served by WhiteNoise from the collected
    manifest, as in production.

    pytest-django's own serves them through staticfiles' finders, which know the files by the
    names they have in static/, not by the hashed names the pages ask for.
    """
    address = request.config.getvalue("liveserver") or os.getenv("DJANGO_LIVE_TEST_SERVER_ADDRESS") or "localhost"
    server = LiveServer(address, start=False)
    server.thread.static_handler = lambda application: application  # ty: ignore[invalid-assignment]
    server.start()

    yield server

    server.stop()


@pytest.fixture(scope="session")
def base_url(live_server: LiveServer) -> str:
    """Where the pages are opened: a test goes to a path, such as "/settings/"."""
    return live_server.url


@pytest.fixture(scope="session")
def playwright(playwright: Playwright) -> Iterator[Playwright]:
    """Playwright, with Django's guard against the ORM inside an event loop off while it runs.

    Playwright's sync API runs its event loop in this thread and leaves it marked as running
    between calls, so Django takes every query in the tests, and in every test after them in this
    process, as one made from async code. Nothing in the tests is: they wait on each call.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        yield playwright


@pytest.fixture(scope="session")
def browser(launch_browser: Callable[[], Browser]) -> Iterator[Browser]:
    """Chromium, or the way to install it where it is missing."""
    try:
        browser = launch_browser()
    except Error as error:
        if "Executable doesn't exist" not in error.message:
            raise
        browser = None

    # Outside the except clause, so Playwright's own advice is not printed above it.
    if browser is None:
        pytest.fail("Chromium is not installed. Run `make setup`.", pytrace=False)

    yield browser

    browser.close()


class PageErrors:
    """What the page reported going wrong: an uncaught error, or an error on the console, a request
    the server refused and a breach of the Content-Security-Policy among them.

    A test that makes a request go wrong on purpose names what it expects reported of it
    (`expect_refusal`, `expect_failure`), each line once; anything else fails it, an uncaught error
    always.
    """

    class Line(NamedTuple):
        """A line on the console: its text, and the address it names, which is the request's for
        the browser's own line about one."""

        text: str
        address: str

    class Expected(NamedTuple):
        """A line a test expects: a part of its text, and the end of its address, None where any
        will do."""

        text: str
        address: str | None

    def __init__(self) -> None:
        self.uncaught: list[str] = []
        self.console: list[PageErrors.Line] = []
        self.expected: list[PageErrors.Expected] = []

    def on_console(self, message: ConsoleMessage) -> None:
        if message.type == "error":
            self.console.append(self.Line(message.text, message.location["url"]))

    def on_uncaught(self, error: Error) -> None:
        self.uncaught.append(error.message)

    def expect_refusal(self, address: str, status: int) -> None:
        """Expect what is reported of a request to `address` the server answered with `status`: the
        browser's line, and htmx's."""
        self.expected += [
            self.Expected(f"status of {status}", address),
            self.Expected(f"Response Status Error Code {status} from {address}", None),
        ]

    def expect_failure(self, address: str) -> None:
        """Expect what is reported of a request to `address` that never got an answer: the browser's
        line, and htmx's, which name no address."""
        self.expected += [
            self.Expected("net::ERR_FAILED", address),
            self.Expected("htmx:sendError", None),
            self.Expected("htmx:afterRequest", None),
        ]

    @staticmethod
    def _matches(line: PageErrors.Line, wanted: PageErrors.Expected) -> bool:
        return wanted.text in line.text and (wanted.address is None or line.address.endswith(wanted.address))

    def unexpected(self) -> list[str]:
        expected = list(self.expected)
        found = [f"Uncaught: {error}" for error in self.uncaught]
        for line in self.console:
            match = next((each for each in expected if self._matches(line, each)), None)
            if match is None:
                found.append(line.text)
            else:
                expected.remove(match)

        return found


def settled(swapped: Locator) -> None:
    """Wait until htmx has settled what it swapped in, here `swapped`: the markup it brought is
    ready to act on, and the scripts have done what they do once it is."""
    expect(swapped).not_to_have_class(re.compile(r"\bhtmx-settling\b"))


def dropdown(page: Page, field: str) -> Locator:
    """The button static/js/dropdown.js draws over the select `field` (its id), which opens its list."""
    return page.locator(f"[data-dropdown-drawn]:has(> #{field}) [aria-haspopup=listbox]")


def option(page: Page, name: str) -> Locator:
    """An option of the list open, by its name, which the line of a note under it follows."""
    return page.get_by_role("option", name=re.compile(rf"^{re.escape(name)}( |$)"))


def choose(page: Page, field: str, name: str) -> None:
    """Choose the option `name` in the select `field` (its id) as a person does: its list opened,
    the option pressed."""
    dropdown(page, field).click()
    option(page, name).click()


def leave_and_come_back(page: Page) -> None:
    """Leave the page and come back through the browser's history. Chromium is launched without its
    cache of pages left, so it loads the page again and puts back what its fields held."""
    page.goto(reverse("guide"))
    page.go_back()


def scrolled_to(target: Locator, block: str = "nearest") -> Locator:
    """`target`, scrolled into view (`block` as `scrollIntoView` takes it: "end" for the foot of what
    scrolls), once the page has been told it scrolled.

    A panel placed over the page closes as what is under it scrolls (static/js/hint.js, terms.js),
    and the browser tells the page it scrolled only as it next draws a frame: one opened before that
    would be closed by it. Not for a page on Playwright's clock, which holds the frames back.
    """
    target.evaluate("(element, block) => element.scrollIntoView({block})", block)
    target.page.evaluate("() => new Promise(requestAnimationFrame)")

    return target


@pytest.fixture
def page_errors() -> PageErrors:
    return PageErrors()


@pytest.fixture
def page(page: Page, page_errors: PageErrors) -> Iterator[Page]:
    """A page that fails its test on anything it reports going wrong (`PageErrors`)."""
    page.on("console", page_errors.on_console)
    page.on("pageerror", page_errors.on_uncaught)

    yield page

    assert not page_errors.unexpected(), page_errors.unexpected()


class HeldRequests:
    """The requests to an address, held on their way to the server until the test lets each go
    (`release`) or fails it (`fail`), for what the page shows while it waits for an answer."""

    def __init__(self, page: Page, address: str) -> None:
        self.page = page
        self.waiting: list[Route] = []
        page.route(f"**{address}", self.waiting.append)

    def next(self) -> Route:
        """The request held longest, once there is one.

        Playwright hands a request over in its own time, and has nothing that waits for it to be
        handed over, so the page is asked to wait in short steps until it is.
        """
        deadline = time.monotonic() + WAIT_SECONDS
        while not self.waiting:
            if time.monotonic() > deadline:
                pytest.fail(f"No request held within {WAIT_SECONDS} seconds.")
            self.page.wait_for_timeout(10)

        return self.waiting.pop(0)

    def release(self) -> Response:
        """Let the request held longest go on to the server, and wait for its answer as long as
        Playwright waits for anything."""
        route = self.next()
        with self.page.expect_response(lambda response: response.request == route.request) as answer:
            route.continue_()

        return answer.value

    def fail(self) -> None:
        """Fail the request held longest, as a dropped connection would."""
        self.next().abort()


def next_asked(page: Page, address: str) -> Response:
    """The answer to the next request the page sends to `address` on a timer of its own, its clock
    moved on a second at a time until it does.

    The page's clock is Playwright's, paused (`page.clock.pause_at`) before the page opens, so a
    page asking every few seconds asks only as this moves it on, and is not waited on for them.
    Moved on in steps, as the page sets its next timer only once its last request is answered,
    which may be after this is called.
    """
    sent: list[Request] = []

    def heard(request: Request) -> None:
        if request.url.endswith(address):
            sent.append(request)

    page.on("request", heard)
    try:
        with page.expect_response(
            lambda response: response.url.endswith(address), timeout=WAIT_SECONDS * 1000
        ) as answer:
            deadline = time.monotonic() + WAIT_SECONDS
            while not sent:
                if time.monotonic() > deadline:
                    pytest.fail(f"Nothing asked of {address} within {WAIT_SECONDS} seconds.")
                page.clock.run_for(1000)
    finally:
        page.remove_listener("request", heard)

    return answer.value


@pytest.fixture
def hold(page: Page) -> Callable[[str], HeldRequests]:
    """Hold the requests to an address (`HeldRequests`)."""
    return lambda address: HeldRequests(page, address)


@pytest.fixture(autouse=True)
def _known_day(transactional_db: None) -> Iterator[None]:  # noqa: ARG001 - for the database
    """Run every test on the same day, early in 2026, so what is due and what a calendar opens at
    are the same whenever it runs."""
    with today_is(TODAY):
        yield


@pytest.fixture
def user(transactional_db: None) -> User:  # noqa: ARG001 - for the database
    """The account the tests act as, its address confirmed so it can log in."""
    user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)

    return user


@pytest.fixture
def data_key() -> bytes:
    """The key `user`'s secrets are sealed under, which logging in holds (`factories.log_in`)."""
    return AESGCM.generate_key(bit_length=keys.KEY_LENGTH * 8)


@pytest.fixture
def logged_in(page: Page, context: BrowserContext, base_url: str, user: User, data_key: bytes) -> Page:
    """The page, logged in as `user`: the cookies logging in leaves, put into the browser."""
    client = Client()
    log_in(client, user, data_key)
    context.add_cookies(
        [{"name": name, "value": cookie.value, "url": base_url} for name, cookie in client.cookies.items()]
    )

    return page


@pytest.fixture
def design(page: Page, settings: Settings) -> Page:
    """/design/, which draws every shared component, served as in development, the only place it is."""
    settings.DEBUG = True
    page.goto(reverse("design"))

    return page


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave the browser tests out of a run that has other tests, with a warning saying so.

    Playwright's event loop stays marked as running in the process from the first browser test on
    (`playwright`), which fails every async test after it there and lets an async-unsafe query
    through. They run in a pytest of their own, `-m browser`, which `make test` starts first.
    """
    browser = [item for item in items if item.get_closest_marker("browser") is not None]
    if not browser or len(browser) == len(items):
        return

    items[:] = [item for item in items if item.get_closest_marker("browser") is None]
    config.hook.pytest_deselected(items=browser)
    warnings.warn(pytest.PytestWarning("Browser tests left out: they run on their own, with -m browser."), stacklevel=1)
