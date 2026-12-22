from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.core.cache import caches

import wad.accounts
from wad.management.commands import seed_dev
from wad.tests import clock
from wad.tests.http import Publisher, serving

if TYPE_CHECKING:
    from collections.abc import Iterator


def pytest_configure() -> None:
    """Refuse to run with an add-on, whose suite has fixtures of this file, not this hook, and set the
    suite up."""
    from django.conf import settings

    if settings.ADDONS:
        message = "These tests run without an add-on: WAD_ADDONS= uv run pytest wad/tests"
        raise pytest.UsageError(message)

    set_up()


def set_up_with(addon: str) -> None:
    """Set up the suite of an add-on, which refuses to run without it."""
    from django.conf import settings

    if addon not in settings.ADDONS:
        message = f"These tests run with the add-on: WAD_ADDONS={addon} uv run pytest {addon}/tests"
        raise pytest.UsageError(message)

    set_up()


def set_up() -> None:
    """Hold the run on the day it started, read pages as they say, and hash test passwords and wrap
    their keys cheaply.

    Passwords are hashed, and the key every account's tokens are sealed under is wrapped under
    the password, with Argon2id at a cost of 19 MiB and two passes (wad/keys.py): 20ms each
    time, twice for every account made or logged in. Here the cost is the least Argon2id takes,
    which both read when they run. The cost is stored with each hash and wrapped key, so one made
    here checks and opens at the cost it states. Only the test run is affected; what a
    deployment hashes with is untouched.
    """
    from wad import keys
    from wad.tests import pages

    clock.hold_the_day()

    pages.read_unmarked()

    keys.ARGON2_COST.update({"argon2_memory_kib": 8, "argon2_iterations": 1, "argon2_lanes": 1})


@pytest.fixture(autouse=True)
def _empty_cache() -> None:
    """Start every test with no request counted against any limit, and the holiday service answering.

    The caches hold what the rate limits have counted (allauth's for logging in and signing
    up, and wad/throttle.py's), and outlive the transaction a test is rolled back in. Left
    alone, the logins of every earlier test in the same minute count against the next, so
    whether a test is refused would depend on how many ran before it and how fast. They hold too
    that the holiday service did not answer, or refused a year, for an earlier test (wad/services.py).
    """
    for name in caches:
        caches[name].clear()


@pytest.fixture(autouse=True)
def no_pause_between_rate_passes() -> Iterator[None]:
    """Seed without waiting between the passes that ask NBP again for a missing PLN figure.

    The stand-in for NBP answers at once or not at all, so waiting would only slow every test
    that seeds without rates. The test of the wait itself puts the pause back.
    """
    with mock.patch.object(seed_dev, "RATE_PAUSE_SECONDS", 0):
        yield


@pytest.fixture(autouse=True)
def nothing_waits_for_the_answer() -> Iterator[None]:
    """Do what a request leaves for after its answer within the request, so a test reads the email it
    sent, and the thread that would send it opens no database connection of its own. The test of the
    thread itself puts it back."""
    with mock.patch.object(wad.accounts, "after_answering", lambda work: work()):
        yield


@pytest.fixture(autouse=True)
def publisher(request: pytest.FixtureRequest) -> Iterator[Publisher | None]:
    """Stand in for every server the application talks to, in every test.

    Applied to all tests rather than mixed into the ones that need it. A mixin is skipped
    by any subclass that writes its own setUp without chaining, and a skipped stand-in does
    not fail: the test passes until the request leaves the machine.
    """
    yield from standing_in(request, Publisher())


def standing_in(request: pytest.FixtureRequest, publisher: Publisher) -> Iterator[Publisher | None]:
    """Put `publisher` in place of every server for the test, as the `publisher` fixture of a suite does.

    A test that means to reach the real thing says so with `@pytest.mark.live`.
    """
    if request.node.get_closest_marker("live") is not None:
        if request.instance is not None:
            request.instance.publisher = None

        with clock.real_time():
            yield None
        return

    with serving(publisher):
        # Set on the instance as well, because tests that use Django's assertion helpers
        # are classes and cannot take a fixture as an argument.
        if request.instance is not None:
            request.instance.publisher = publisher

        yield publisher
