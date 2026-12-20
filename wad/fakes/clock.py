"""The business clock: the day an instance with the fakes on runs on.

Every date and time the application reads comes from `now_in_poland` and `today_in_poland`
(`wad/calendar_utils.py`), and with the fakes on both add the offset kept here. It is kept in the
application's database, so the seed and the server read the same day and a restart keeps it.
It moves forward only, each time to the real time of day on the day chosen, and runs on from there
as the real clock does:

- `WAD_FAKE_TODAY` is the day a database whose clock was never set starts on, which the seed
  then dates its history around;
- /fake/ advances it to a later day, so a month becomes invoiceable, a deadline passes and an
  invitation expires.

A year the clock reaches has no contribution bases until somebody enters that year's announced
figures, which no one does for a year that has not come yet. So each year after the real one that it
reaches gets the latest entered year's before it (`carry_contribution_bases`), as the fake NBP answers for days NBP
has not reached. A carried year reads as an entered one, and the bases page replaces it when staff
enter that year's figures.

The libraries keep the real clock: sessions, allauth's rate limits and links, and TOTP codes,
which an authenticator app outside the instance reads off its own clock. So does anything that
measures a real service rather than the business: the holiday cache's age and the validity of a
certificate. NBP has published nothing for a day past the real today, so the fake NBP
(`nbp.py`) answers for those days.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from wad.calendar_utils import POLAND_TZ, today_in_poland
from wad.models import Clock, HealthContributionYear, SocialContributionYear

if TYPE_CHECKING:
    from collections.abc import Mapping

# How far past the real today the clock goes: a century, far enough for anything a tester tries, and
# far short of the last date Python has, which the pages' dates a year or more ahead would pass.
FURTHEST = datetime.timedelta(days=36525)


def real_today() -> datetime.date:
    """Today in Poland by the real clock, whatever the business clock says."""
    return _real_now().date()


def furthest() -> datetime.date:
    """The last day the clock can be set to."""
    return real_today() + FURTHEST


def offset() -> datetime.timedelta:
    """How far the business clock runs ahead of the real one, as elapsed time.

    A database whose clock was never set starts it on WAD_FAKE_TODAY, kept from then on, so a
    restart, or a seed run the next real day, finds it where it was left. Without the setting the
    clock is the real one until /fake/ first advances it.

    Raises ImproperlyConfigured for a WAD_FAKE_TODAY that has passed, as the clock runs forward
    only and nothing the database already holds may be dated after it, or that is past `furthest`.
    """
    kept = Clock.objects.filter(pk=Clock.ONLY).values_list("offset", flat=True).first()
    if kept is not None:
        return kept

    if settings.FAKE_TODAY is None:
        return datetime.timedelta()

    # Read once, so a first read either side of midnight cannot check one day and measure from the next.
    now = _real_now()
    if now.date() > settings.FAKE_TODAY:
        message = f"WAD_FAKE_TODAY is {settings.FAKE_TODAY}, which has passed. Choose today or a later day."
        raise ImproperlyConfigured(message)

    if now.date() + FURTHEST < settings.FAKE_TODAY:
        message = f"WAD_FAKE_TODAY is {settings.FAKE_TODAY}. Choose a day up to {now.date() + FURTHEST}."
        raise ImproperlyConfigured(message)

    ahead = _ahead_to(settings.FAKE_TODAY, now)
    clock, _ = Clock.objects.get_or_create(pk=Clock.ONLY, defaults={"offset": ahead})

    return clock.offset


def advance_to(day: datetime.date) -> bool:
    """Move the business clock on to `day`, at the real time of day, and say whether it moved.

    It does not move for a day that is not after today, nor when another request moved it as
    far meanwhile: the UPDATE moves the offset only forward, so two requests cannot take it back.
    The caller keeps `day` up to `furthest`.
    """
    if day <= today_in_poland():
        return False

    ahead = _ahead_to(day, _real_now())

    # One transaction, so no request sees the new day without its year's bases, and an advance that
    # fails leaves the day to be chosen again.
    with transaction.atomic():
        Clock.objects.get_or_create(pk=Clock.ONLY, defaults={"offset": datetime.timedelta()})
        moved = bool(Clock.objects.filter(pk=Clock.ONLY, offset__lt=ahead).update(offset=ahead))
        carry_contribution_bases()

    return moved


def carry_contribution_bases() -> None:
    """Give each year after the real one, up to the business clock's, that has no contribution bases
    the latest year's before it: the minimum wage it ended on, the forecast wage and the health bases,
    unchanged.

    Without them, the first month of a year the real clock has not reached cannot be worked out,
    which is right in production and stops a test there. The real year and those before it are left
    as staff keep them, a year they cleared included.
    """
    # Read once, so the social and the health bases stop at the same year across midnight.
    real = real_today().year
    through = today_in_poland().year

    social = {row.year: row for row in SocialContributionYear.objects.filter(year__lte=through)}
    SocialContributionYear.objects.bulk_create(
        [
            SocialContributionYear(
                year=year,
                minimum_wage=before.minimum_wage_from_july or before.minimum_wage,
                forecast_average_wage=before.forecast_average_wage,
            )
            for year, before in _gaps(social, real, through)
        ],
        ignore_conflicts=True,
    )

    health = {row.year: row for row in HealthContributionYear.objects.filter(year__lte=through)}
    HealthContributionYear.objects.bulk_create(
        [
            HealthContributionYear(
                year=year,
                lower_base=before.lower_base,
                middle_base=before.middle_base,
                upper_base=before.upper_base,
            )
            for year, before in _gaps(health, real, through)
        ],
        ignore_conflicts=True,
    )


def _gaps[Entered](entered: Mapping[int, Entered], after: int, through: int) -> list[tuple[int, Entered]]:
    """Each year after `after`, up to `through`, that has no entry, with the latest entry before it."""
    gaps = []
    for year in range(after + 1, through + 1):
        earlier = [each for each in entered if each < year]
        if year not in entered and earlier:
            gaps.append((year, entered[max(earlier)]))

    return gaps


def _real_now() -> datetime.datetime:
    """The real time in Poland, whatever the business clock says."""
    return datetime.datetime.now(tz=POLAND_TZ)


def _ahead_to(day: datetime.date, now: datetime.datetime) -> datetime.timedelta:
    """The offset that puts the business clock, at the real moment `now`, at its time of day on `day`.

    Measured between instants, as `now_in_poland` adds it, so a day on the other side of a change
    to or from summer time still reads as `day`.
    """
    then = datetime.datetime.combine(day, now.time(), tzinfo=POLAND_TZ)

    return then.astimezone(datetime.UTC) - now.astimezone(datetime.UTC)
