"""A fake NBP, for the days the business clock (`clock.py`) has reached and the real one has not.

NBP publishes table A once on each working day, around noon, so it holds nothing for a day past
the real today, and today's table may not be out yet. With the fakes on, the fake answers for
today and every later day, and NBP itself for the days before (`wad.nbp._published`), so a seeded
history keeps the rates NBP actually published.

Its rates are the same on every run: one per currency, round figures of the size NBP quotes. It
publishes a table on every weekday, holidays included, and none at weekends, and numbers it by
the weekdays of its year, as NBP numbers its tables by the working days.
"""

from __future__ import annotations

import datetime
import decimal

from wad import nbp
from wad.calendar_utils import is_weekend
from wad.fakes.clock import real_today

RATES = {
    "CHF": decimal.Decimal("4.7700"),
    "CZK": decimal.Decimal("0.1735"),
    "DKK": decimal.Decimal("0.5690"),
    "EUR": decimal.Decimal("4.2500"),
    "GBP": decimal.Decimal("4.8200"),
    "HUF": decimal.Decimal("0.010950"),
    "ISK": decimal.Decimal("0.029500"),
    "NOK": decimal.Decimal("0.3610"),
    "RON": decimal.Decimal("0.8340"),
    "SEK": decimal.Decimal("0.3870"),
    "TRY": decimal.Decimal("0.0870"),
    "UAH": decimal.Decimal("0.0875"),
    "USD": decimal.Decimal("3.6600"),
}


def answers_for(day: datetime.date) -> bool:
    """Whether the fake answers for `day`: today by the real clock, or later."""
    return day >= real_today()


def published(currency: str, day: datetime.date) -> nbp.Rate | None:
    """The rate the fake's table A carries for `day`, or nothing at a weekend.

    Raises LookupError for a currency it quotes no rate for, as reading NBP's answer for one does.
    """
    if is_weekend(day):
        return None

    mid = RATES[currency]
    january_first = datetime.date(day.year, 1, 1)
    days_so_far = (day - january_first).days + 1
    number = sum(not is_weekend(january_first + datetime.timedelta(days=n)) for n in range(days_so_far))

    return nbp.Rate(mid=mid, table=f"{number:03d}/A/NBP/{day.year}", effective_date=day)
