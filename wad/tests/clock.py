"""Putting the application on a chosen day.

What a month is invoiceable on, what a due date lands on, which year a page opens at: all of
it hangs off the current date, and a test that reads the same clock the code does agrees
with it only on the day it happens to run. Naming the day makes the answer the same every
day of the year.

Both set the business clock (wad/fakes/clock.py) as an instance with the fakes on keeps it: an
offset in the database, which every read of today_in_poland and now_in_poland adds. So the
whole application moves together, the times it stamps on what it writes included, and the clocks
of the libraries, Django's session expiry among them, stay real.
"""

from __future__ import annotations

import contextlib
import datetime
from typing import TYPE_CHECKING

from django.test import override_settings

from wad.calendar_utils import POLAND_TZ
from wad.models import Clock

if TYPE_CHECKING:
    from collections.abc import Generator

# Where in its day a test named by a day stands: hours from either midnight, so a test that
# takes a while still ends on the day it began.
NOON = datetime.time(12)


@contextlib.contextmanager
def today_is(day: datetime.date) -> Generator[None]:
    """Run the block with the application reading `day` as today, at noon in Poland."""
    with now_is(datetime.datetime.combine(day, NOON, tzinfo=POLAND_TZ)):
        yield


@contextlib.contextmanager
def now_is(moment: datetime.datetime) -> Generator[None]:
    """Run the block with Poland's clock reading `moment`, an aware instant, as it starts.

    The clock goes on running from there, as the business clock does, so two stamps the block
    writes are still apart. For a test that stands either side of a Polish midnight: the date is
    read off the instant in Polish time as it is in production. Restores the clock the block found.
    """
    found = Clock.objects.filter(pk=Clock.ONLY).first()

    with override_settings(FAKE_CLOCK=True):
        Clock.objects.update_or_create(
            pk=Clock.ONLY, defaults={"offset": moment - datetime.datetime.now(tz=datetime.UTC)}
        )

        try:
            yield
        finally:
            if found is None:
                Clock.objects.filter(pk=Clock.ONLY).delete()
            else:
                found.save()
