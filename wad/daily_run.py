"""The daily runs of an instance that is neither local nor the demo, each a thread in the gunicorn
worker (`DailyRun`) that runs at its hour in Poland every day:

- The reminders (`reminder_run`) at 08:00, so the emails arrive at the start of the working day:
  the reminder emails (`notifications.send_reminders`), which first have the add-ons do the work
  their emails depend on (`addons.Addon.before_reminders`), and after the emails a disk filling up
  reported (`check_disk`), and the accounts left unconfirmed too long deleted
  (`accounts.delete_unconfirmed_accounts`), with the invitations not taken up
  (`accounts.delete_stale_invitations`), the sessions and the AI assistants' tokens long enough past
  their expiry.
  Started after the day's 08:00, by a restart that crossed the hour, it runs a minute
  after starting, so the day's emails still go. What was emailed already is not emailed again.
- The add-ons' night (`night_run`) at 01:00, where one has work for it (`addons.Addon.runs_at_night`).
  At 01:00, as it is no hour summer time skips or repeats. Started after 01:00, it waits for the
  next night.

gunicorn.conf.py starts them once the worker has loaded the application, and stops them as the
worker exits. The process has to be running at their hours, so a machine that is stopped or
suspended misses them. There is one worker, so one thread of each; a moment's overlap while
gunicorn replaces a worker is kept apart by each run's lock.

The reminders check in to a Sentry cron monitor (`CheckIn`): in progress once their run holds its
lock, then ok, or error where it stopped short, failed or skipped an account. The monitor's schedule
is sent with each check-in, so it is defined here, and a run that does not happen at all, the
machine down at its hour or the thread dead, raises Sentry's missed check-in. Sentry expects the
next check-in a step of the schedule after the last ok one, so a run off the schedule, as the one
after a deploy is, raises no false alert, and one inside the margin after a missed hour resolves it.
The reminders' run in turn has each add-on report a night it did not finish
(`addons.Addon.check_night`).
"""

from __future__ import annotations

import datetime
import logging
import threading
import time
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from sentry_sdk.crons import capture_checkin
from sentry_sdk.crons.consts import MonitorStatus

from wad import accounts, addons, disk, notifications, oauth, sessions
from wad.calendar_utils import POLAND_TZ, now_in_poland

if TYPE_CHECKING:
    from collections.abc import Callable

    from sentry_sdk._types import MonitorConfig

logger = logging.getLogger(__name__)

# When in Poland each day's runs go: the reminders, and the add-ons' night.
REMIND_AT = datetime.time(8)
NIGHT_AT = datetime.time(1)

DAY = datetime.timedelta(days=1)

# How long after a start past the day's REMIND_AT that day's reminders go.
CATCH_UP = datetime.timedelta(minutes=1)

# How long the waiting goes between looks at the clock.
SLICE = datetime.timedelta(minutes=1)

# How long the worker's exit waits for a run to stop: for the reminders, after the account in hand,
# two of the mail server's 30-second timeouts (config/settings.py), which one message can take.
STOP_WAIT = datetime.timedelta(seconds=60)

# Minutes, in the monitor: how late a check-in can be before it counts as missed, and how long a
# run can be in progress before it counts as failed.
REMINDERS_MONITOR = "send-reminders"
REMINDERS_MONITOR_CONFIG: MonitorConfig = {
    "schedule": {"type": "crontab", "value": "0 8 * * *"},
    "timezone": "Europe/Warsaw",
    # A run takes seconds.
    "checkin_margin": 60,
    "max_runtime": 10,
}


def next_run(now: datetime.datetime, at: datetime.time) -> datetime.datetime:
    """The first `at` in Poland after `now`."""
    local = now.astimezone(POLAND_TZ)
    today = datetime.datetime.combine(local.date(), at, tzinfo=POLAND_TZ)

    return today if local < today else datetime.datetime.combine(local.date() + DAY, at, tzinfo=POLAND_TZ)


def runs() -> list[DailyRun]:
    """The daily runs of this instance: the reminders, and the night where an add-on has work for it."""
    nightly = any(addon.runs_at_night for addon in addons.installed())

    return [reminder_run(), *([night_run()] if nightly else [])]


def reminder_run(clock: Callable[[], datetime.datetime] | None = None, stop: threading.Event | None = None) -> DailyRun:
    """The reminders' thread (`run_reminders`), at each REMIND_AT, and a CATCH_UP after starting
    where the day's has passed."""
    return DailyRun("daily-run", REMIND_AT, run_reminders, catch_up=True, clock=clock, stop=stop)


def night_run(clock: Callable[[], datetime.datetime] | None = None, stop: threading.Event | None = None) -> DailyRun:
    """The add-ons' thread (`run_night`), at each NIGHT_AT alone."""
    return DailyRun(
        "night-run", NIGHT_AT, lambda _today, event: run_night(event), catch_up=False, clock=clock, stop=stop
    )


class DailyRun:
    """A thread that does `work` at `at` in Poland every day until it is stopped, given the day in
    Poland and its stop event. Where `catch_up` is set and the day's `at` has passed when it starts,
    the first goes a CATCH_UP after starting.

    `clock` gives the time in Poland, and the waiting is done on `stop`, which `stop()` sets: both
    are given by the tests, which play the waiting through without sleeping.
    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        at: datetime.time,
        work: Callable[[datetime.date, threading.Event], object],
        *,
        catch_up: bool,
        clock: Callable[[], datetime.datetime] | None = None,
        stop: threading.Event | None = None,
    ) -> None:
        self._at = at
        self._work = work
        self._catch_up = catch_up
        self._clock = clock or now_in_poland
        self._stop = stop or threading.Event()
        self._thread = threading.Thread(target=self.loop, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to stop, and wait up to STOP_WAIT for it: the reminders stop after the
        account in hand, an add-on's work where it looks at the event. The thread is a daemon, so
        one that has not stopped by then ends with the process, and the message it was sending, or
        the item it was reading, goes again at the next run."""
        self._stop.set()
        self._thread.join(STOP_WAIT.total_seconds())

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def loop(self) -> None:
        """Run at each `at` until stopped, first a CATCH_UP after starting where the day's `at`
        has passed and the run catches up."""
        now = self._clock()
        passed = now.astimezone(POLAND_TZ).time() >= self._at
        due = now.astimezone(datetime.UTC) + CATCH_UP if passed and self._catch_up else next_run(now, self._at)

        while self._waited(due):
            self._work(self._clock().astimezone(POLAND_TZ).date(), self._stop)
            due = next_run(self._clock(), self._at)

    def _waited(self, due: datetime.datetime) -> bool:
        """Wait until `due`, looking at the clock every SLICE, and say whether it came before a
        stop was asked for.

        The clock is compared with `due` rather than slept towards: two times in Poland
        subtracted give the difference of their wall clocks, which is an hour off across a change
        to or from summer time. What is left is worked out in UTC.
        """
        while (now := self._clock()) < due:
            left = due.astimezone(datetime.UTC) - now.astimezone(datetime.UTC)
            if self._stop.wait(min(left, SLICE).total_seconds()):
                return False

        return not self._stop.is_set()


def run_reminders(today: datetime.date, stop: threading.Event) -> None:
    """An add-on's night that did not finish reported (`check_night`), the reminders for `today`
    (`remind`), then, unless asked to stop, a disk filling up reported (`check_disk`), and the accounts
    left unconfirmed too long, the invitations not taken up, the sessions and the AI assistants' tokens
    past their time, deleted."""
    check_night(now_in_poland())
    remind(today, stop)
    if not stop.is_set():
        check_disk()
        delete_unconfirmed()
        delete_invitations()
        clear_expired_sessions()
        clear_expired_tokens()


def check_night(now: datetime.datetime) -> None:
    """Have each add-on report its work of the last NIGHT_AT before `now` where it was not finished.
    One that fails is logged at ERROR, and the others and the reminders go on."""
    night = next_run(now, NIGHT_AT) - DAY
    for addon in addons.installed():
        try:
            addon.check_night(night)
        except Exception:
            logger.exception("Add-on %s could not check its night", addon.name)


def run_night(stop: threading.Event) -> None:
    """The night's work of each add-on in turn, until asked to stop. One that fails is logged at
    ERROR, and the others go on."""
    for addon in addons.installed():
        if stop.is_set():
            return

        try:
            addon.run_night(stop)
        except Exception:
            logger.exception("Add-on %s failed at night", addon.name)


def remind(today: datetime.date, stop: threading.Event) -> None:
    """One run of the reminders for `today`, stopping where `stop` is set, checked in to Sentry's
    monitor REMINDERS_MONITOR once the run holds the lock, and logged. The thread's database
    connections are closed after it, so it holds none while it waits.

    A run that fails is logged at ERROR, which reaches Sentry: by the error's type alone, as an
    address can be in an error's text, but for a missing WAD_CANONICAL_HOST, whose message says
    what to set. A run that finds the lock held checks in nothing: the run holding it reports.
    """
    check_in = CheckIn(REMINDERS_MONITOR, REMINDERS_MONITOR_CONFIG)
    run = None

    try:
        run = notifications.send_reminders(today, stop, started=check_in.begin)
    except ImproperlyConfigured as error:
        logger.error("Reminders not sent: %s", error)  # noqa: TRY400
    except Exception as error:  # noqa: BLE001
        logger.error("Reminders failed: %s", type(error).__name__)  # noqa: TRY400
    finally:
        connections.close_all()

    if run is not None:
        logger.info("Reminder run done. Accounts emailed: %s. Skipped: %s.", run.sent, run.skipped)

    check_in.end(ok=run is not None and not run.failed)


def check_disk() -> None:
    """Log at ERROR, so Sentry hears of it, that the database has less than `disk.LOW` of room left,
    or that it could not be found out, so neither ends the thread. The thread's database connections
    are closed after it."""
    try:
        room = disk.room()
    except Exception as error:  # noqa: BLE001
        logger.error("The room left on the disk could not be read: %s", type(error).__name__)  # noqa: TRY400
        return
    finally:
        connections.close_all()

    if room < disk.LOW:
        logger.error("The disk is filling up: %s MB left", room // (1024 * 1024))


def delete_unconfirmed() -> None:
    """Delete the accounts left unconfirmed too long (`accounts.delete_unconfirmed_accounts`), which
    logs one it could not delete at ERROR. A failure of the whole is logged here, at ERROR too, so
    Sentry hears of either. The thread's database connections are closed after it."""
    try:
        deleted, _ = accounts.delete_unconfirmed_accounts()
    except Exception as error:  # noqa: BLE001
        logger.error("Unconfirmed accounts not deleted: %s", type(error).__name__)  # noqa: TRY400
        return
    finally:
        connections.close_all()

    if deleted:
        logger.info("Unconfirmed accounts deleted: %s.", deleted)


def delete_invitations() -> None:
    """Delete the invitations not taken up too long after they expired
    (`accounts.delete_stale_invitations`). A failure is logged at ERROR by its type alone, so Sentry
    hears of it. The thread's database connections are closed after it."""
    try:
        accounts.delete_stale_invitations()
    except Exception as error:  # noqa: BLE001
        logger.error("Stale invitations not deleted: %s", type(error).__name__)  # noqa: TRY400
    finally:
        connections.close_all()


def clear_expired_sessions() -> None:
    """Delete the sessions past their expiry (`sessions.delete_expired`), and close the thread's
    database connections after it."""
    try:
        sessions.delete_expired()
    finally:
        connections.close_all()


def clear_expired_tokens() -> None:
    """Delete the tokens of AI assistants past their expiry (`oauth.delete_expired`), which nothing
    else deletes. A failure is logged at ERROR by its type alone, so Sentry hears of it. The thread's
    database connections are closed after it."""
    try:
        oauth.delete_expired()
    except Exception as error:  # noqa: BLE001
        logger.error("Expired assistant tokens not deleted: %s", type(error).__name__)  # noqa: TRY400
    finally:
        connections.close_all()


class CheckIn:
    """A run's check-ins to Sentry's cron monitor `monitor`: in progress once it begins, then how it
    ended, under the same id. Nothing where it never began. Nothing is sent where Sentry is not set
    up."""

    def __init__(self, monitor: str, config: MonitorConfig) -> None:
        self._monitor = monitor
        self._config = config
        self._id: str | None = None
        self._began: float | None = None

    def begin(self) -> None:
        self._began = time.monotonic()
        self._id = capture_checkin(
            monitor_slug=self._monitor, status=MonitorStatus.IN_PROGRESS, monitor_config=self._config
        )

    def end(self, *, ok: bool) -> None:
        if self._began is None:
            return

        capture_checkin(
            monitor_slug=self._monitor,
            check_in_id=self._id,
            status=MonitorStatus.OK if ok else MonitorStatus.ERROR,
            duration=time.monotonic() - self._began,
            monitor_config=self._config,
        )
