"""The daily runs (wad.daily_run): the reminder emails at 08:00 in Poland every day, a
minute after starting where the day's 08:00 has passed, checked in to a Sentry cron monitor, and the
add-ons' night at 01:00, reported by the reminders' run where it did not finish; both started
and stopped by gunicorn's hooks on production alone.

The run's waiting is played through at once: its clock and its stop event are one object whose
time moves on only as the run waits on it, by as long as it waits. So a test names the moment the
run starts and reads off when each run happened, without sleeping.
"""

from __future__ import annotations

import datetime
import fcntl
import os
import runpy
import threading
import types
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import pytest
import sentry_sdk
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Token
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connections
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from wad import accounts, addons, daily_run, disk, error_reports, notifications, oauth
from wad.addons import Addon
from wad.calendar_utils import POLAND_TZ
from wad.models import Invite
from wad.sessions import SessionStore
from wad.tests.test_error_reports import DSN, KeptTransport
from wad.tests.test_notifications import NOVEMBER_LISTED
from wad.tests.test_reminders import RemindersTestCase

if TYPE_CHECKING:
    from collections.abc import Callable


UTC = datetime.UTC

# The two changes of clock in 2027: to summer time on 28 March, back on 31 October.
SPRING = datetime.date(2027, 3, 28)
AUTUMN = datetime.date(2027, 10, 31)

GUNICORN_CONF = Path(settings.BASE_DIR) / "gunicorn.conf.py"


def _in_poland(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=POLAND_TZ)


class PassingTime(threading.Event):
    """A daily run's clock and stop event at once: the time in Poland moves on only while the run
    waits on the event, by as long as it waits. Kept in UTC, so moving it on is moving the
    instant, as a real clock does across a change of summer time."""

    def __init__(self, now: datetime.datetime) -> None:
        super().__init__()
        self._now = now.astimezone(UTC)

    def __call__(self) -> datetime.datetime:
        return self._now.astimezone(POLAND_TZ)

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        assert timeout > 0
        self._now += datetime.timedelta(seconds=timeout)

        return self.is_set()


@pytest.fixture(autouse=True)
def _lock_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold each test's runs to a lock file of their own, as `make test` runs the suite in several
    processes at once."""
    monkeypatch.setattr(notifications, "lock_path", lambda: tmp_path / "send_reminders.lock")


class ScheduleTests(SimpleTestCase):
    """When the runs happen. The run itself stands in for `send_reminders`, noting the day it was
    given and the time it was called at, and asks the thread to stop after `count` runs."""

    def _runs(
        self,
        start: datetime.datetime,
        count: int,
        failures: tuple[Exception, ...] = (),
    ) -> list[tuple[datetime.date, datetime.datetime]]:
        """The runs a daily run started at `start` makes, as (today, when), the first ones raising
        `failures` in turn."""
        time = PassingTime(start)
        runs: list[tuple[datetime.date, datetime.datetime]] = []

        def run(
            today: datetime.date, stop: threading.Event, started: Callable[[], object] | None = None
        ) -> notifications.Run:
            assert stop is time
            assert started is not None
            runs.append((today, time()))
            if len(runs) == count:
                stop.set()
            if len(runs) <= len(failures):
                raise failures[len(runs) - 1]

            return notifications.Run(sent=1)

        with (
            mock.patch.object(daily_run, "check_night"),
            mock.patch.object(daily_run, "check_disk") as checked,
            mock.patch.object(notifications, "send_reminders", run),
            mock.patch.object(accounts, "delete_unconfirmed_accounts", return_value=(0, 0)) as deleted,
            mock.patch.object(accounts, "delete_stale_invitations", return_value=0) as invitations_deleted,
            mock.patch.object(SessionStore, "clear_expired") as cleared,
            mock.patch.object(oauth, "delete_expired") as tokens_cleared,
        ):
            daily_run.reminder_run(clock=time, stop=time).loop()

        # After each run but one stopped during it, which the last one is.
        assert checked.call_count == count - 1
        assert deleted.call_count == count - 1
        assert invitations_deleted.call_count == count - 1
        assert cleared.call_count == count - 1
        assert tokens_cleared.call_count == count - 1

        return runs

    def test_started_before_eight_it_runs_at_eight(self) -> None:
        with self.assertLogs("wad.daily_run", "INFO") as logged:
            runs = self._runs(_in_poland(NOVEMBER_LISTED, 7, 30), 1)

        assert runs == [(NOVEMBER_LISTED, _in_poland(NOVEMBER_LISTED, 8))]
        assert logged.output == ["INFO:wad.daily_run:Reminder run done. Accounts emailed: 1. Skipped: 0."]

    def test_started_after_eight_it_runs_a_minute_later_then_at_eight_each_day(self) -> None:
        """A deploy or a restart that crossed the hour still sends the day's emails."""
        day = NOVEMBER_LISTED

        with self.assertLogs("wad.daily_run", "INFO"):
            runs = self._runs(_in_poland(day, 14), 3)

        assert runs == [
            (day, _in_poland(day, 14, 1)),
            (day + datetime.timedelta(days=1), _in_poland(day + datetime.timedelta(days=1), 8)),
            (day + datetime.timedelta(days=2), _in_poland(day + datetime.timedelta(days=2), 8)),
        ]

    def test_started_at_eight_it_runs_a_minute_later(self) -> None:
        """The day's 08:00 has come, so it is made up as after it."""
        with self.assertLogs("wad.daily_run", "INFO"):
            runs = self._runs(_in_poland(NOVEMBER_LISTED, 8), 1)

        assert runs == [(NOVEMBER_LISTED, _in_poland(NOVEMBER_LISTED, 8, 1))]

    def test_the_day_summer_time_starts_it_runs_at_eight_in_poland(self) -> None:
        """08:00 on 28 March 2027 is 06:00 UTC, a day after 08:00 at 07:00 UTC. A wait worked out
        by subtracting two times in Poland would be an hour too long."""
        with self.assertLogs("wad.daily_run", "INFO"):
            runs = self._runs(_in_poland(SPRING - datetime.timedelta(days=1), 12), 2)

        today, when = runs[1]
        assert today == SPRING
        assert when == datetime.datetime(2027, 3, 28, 6, tzinfo=UTC)

    def test_the_day_summer_time_ends_it_runs_at_eight_in_poland(self) -> None:
        """08:00 on 31 October 2027 is 07:00 UTC, a day after 08:00 at 06:00 UTC."""
        with self.assertLogs("wad.daily_run", "INFO"):
            runs = self._runs(_in_poland(AUTUMN - datetime.timedelta(days=1), 12), 2)

        today, when = runs[1]
        assert today == AUTUMN
        assert when == datetime.datetime(2027, 10, 31, 7, tzinfo=UTC)

    def test_a_run_that_fails_is_logged_and_the_next_day_still_runs(self) -> None:
        """By the error's type alone, as an address can be in an error's text."""
        with self.assertLogs("wad.daily_run", "INFO") as logged:
            runs = self._runs(
                _in_poland(NOVEMBER_LISTED, 7), 2, failures=(RuntimeError("refused for owner@example.com"),)
            )

        assert [when for _, when in runs] == [
            _in_poland(NOVEMBER_LISTED, 8),
            _in_poland(NOVEMBER_LISTED + datetime.timedelta(days=1), 8),
        ]
        assert logged.output == [
            "ERROR:wad.daily_run:Reminders failed: RuntimeError",
            "INFO:wad.daily_run:Reminder run done. Accounts emailed: 1. Skipped: 0.",
        ]

    def test_a_stop_asked_for_during_a_run_ends_the_thread_after_it(self) -> None:
        """The run is given the thread's stop event, which it checks between accounts, and the
        thread runs no more once it is set."""
        with self.assertLogs("wad.daily_run", "INFO"):
            runs = self._runs(_in_poland(NOVEMBER_LISTED, 7), 1)

        assert len(runs) == 1

    @override_settings(CANONICAL_HOST="", LOCAL=False)
    def test_no_host_to_link_to_is_logged_with_what_to_set(self) -> None:
        """The run's own refusal, which `remind` logs at ERROR, so Sentry hears of it."""
        with self.assertLogs("wad.daily_run", "INFO") as logged:
            daily_run.remind(NOVEMBER_LISTED, threading.Event())

        (line,) = logged.output
        assert line.startswith("ERROR:wad.daily_run:Reminders not sent: ")
        assert "WAD_CANONICAL_HOST" in line


class ThreadTests(SimpleTestCase):
    def test_stopping_ends_a_thread_waiting_for_its_run(self) -> None:
        """At once, without a run: the wait is on the stop event."""
        noon = _in_poland(NOVEMBER_LISTED, 12)
        run = daily_run.reminder_run(clock=lambda: noon)

        with mock.patch.object(notifications, "send_reminders") as send:
            run.start()
            assert run.is_alive()
            run.stop()

        assert not run.is_alive()
        send.assert_not_called()


class GunicornHookTests(SimpleTestCase):
    """gunicorn.conf.py's hooks, called as gunicorn calls them in the worker."""

    def setUp(self) -> None:
        self.hooks = runpy.run_path(str(GUNICORN_CONF))
        self.worker = types.SimpleNamespace()

    @override_settings(LOCAL=False, DEMO=False)
    def test_production_starts_the_daily_runs_and_the_worker_s_exit_stops_them(self) -> None:
        """The reminders' alone without an add-on, in a thread of its own."""
        with mock.patch.object(daily_run, "now_in_poland", return_value=_in_poland(NOVEMBER_LISTED, 12)):
            self.hooks["post_worker_init"](self.worker)

        assert all(run.is_alive() for run in self.worker.daily_runs)
        assert "daily-run" in {thread.name for thread in threading.enumerate()}

        self.hooks["worker_exit"](None, self.worker)

        assert not any(run.is_alive() for run in self.worker.daily_runs)

    @override_settings(LOCAL=True, DEMO=False)
    def test_a_local_instance_starts_nothing(self) -> None:
        self.hooks["post_worker_init"](self.worker)
        self.hooks["worker_exit"](None, self.worker)

        assert not hasattr(self.worker, "daily_runs")

    @override_settings(LOCAL=False, DEMO=True)
    def test_the_demo_starts_nothing(self) -> None:
        self.hooks["post_worker_init"](self.worker)

        assert not hasattr(self.worker, "daily_runs")


def _kept_sentry(test: SimpleTestCase) -> KeptTransport:
    """Sentry started as a deployment starts it, until the test ends, with what it would send kept
    by the transport returned."""
    transport = KeptTransport()
    init = sentry_sdk.init
    with (
        mock.patch.dict(os.environ, {"SENTRY_AGENT_HINTS": "0"}),
        mock.patch.object(sentry_sdk, "init", lambda **options: init(**options, transport=transport)),
    ):
        error_reports.start(DSN, environment="production")

    test.addCleanup(_stop_sentry)

    return transport


def _stop_sentry() -> None:
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def _check_ins(transport: KeptTransport) -> list[dict]:
    sentry_sdk.flush()

    return [
        item.payload.json
        for envelope in transport.envelopes
        for item in envelope.items
        if item.type == "check_in" and item.payload.json is not None
    ]


def _assert_checked_in(transport: KeptTransport, monitor: str, config: dict, status: str) -> None:
    """In progress, then `status`, under one id, each with the monitor's schedule."""
    begun, ended = _check_ins(transport)

    assert (begun["monitor_slug"], begun["status"]) == (monitor, "in_progress")
    assert (ended["monitor_slug"], ended["status"]) == (monitor, status)
    assert ended["check_in_id"] == begun["check_in_id"]
    assert ended["duration"] >= 0
    assert begun["environment"] == "production"
    for check_in in (begun, ended):
        assert check_in["monitor_config"] == config


class CheckInTests(RemindersTestCase):
    """What a run of the reminders sends Sentry's cron monitor. The owner's November is in its
    window on the day run."""

    def setUp(self) -> None:
        super().setUp()

        self.transport = _kept_sentry(self)

    def _remind(self, stop: threading.Event | None = None) -> None:
        daily_run.remind(NOVEMBER_LISTED, stop or threading.Event())

    def _assert_checked_in(self, status: str) -> None:
        _assert_checked_in(
            self.transport,
            "send-reminders",
            {
                "schedule": {"type": "crontab", "value": "0 8 * * *"},
                "timezone": "Europe/Warsaw",
                "checkin_margin": 60,
                "max_runtime": 10,
            },
            status,
        )

    def test_a_run_checks_in_in_progress_then_ok(self) -> None:
        with self.assertLogs("wad.daily_run", "INFO"):
            self._remind()

        assert len(self._sent().to) == 1
        self._assert_checked_in("ok")

    def test_a_skipped_account_checks_in_an_error(self) -> None:
        with (
            self.assertLogs("wad", "INFO") as logged,
            mock.patch.object(notifications, "reminders", side_effect=ValueError),
        ):
            self._remind()

        assert logged.output == [
            f"ERROR:wad.notifications:Reminders for account {self.user.pk} not worked out: ValueError",
            "INFO:wad.daily_run:Reminder run done. Accounts emailed: 0. Skipped: 1.",
        ]
        self._assert_checked_in("error")

    def test_a_run_stopped_short_checks_in_an_error(self) -> None:
        stop = threading.Event()
        stop.set()

        with self.assertLogs("wad", "INFO"):
            self._remind(stop)

        self._assert_checked_in("error")

    def test_a_run_that_fails_checks_in_an_error_and_closes_its_connections(self) -> None:
        with (
            self.assertLogs("wad", "INFO") as logged,
            mock.patch.object(notifications, "_send", side_effect=RuntimeError),
            mock.patch.object(connections, "close_all") as close_all,
        ):
            self._remind()

        assert logged.output == ["ERROR:wad.daily_run:Reminders failed: RuntimeError"]
        close_all.assert_called_once_with()
        self._assert_checked_in("error")

    def test_a_run_that_finds_the_lock_held_checks_in_nothing(self) -> None:
        """The run holding it reports."""
        descriptor = os.open(notifications.lock_path(), os.O_RDONLY | os.O_CREAT, 0o644)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with self.assertLogs("wad", "INFO"):
            self._remind()

        assert _check_ins(self.transport) == []

    @override_settings(MAIL_CONFIGURED=False)
    def test_a_run_refused_without_mail_checks_in_nothing(self) -> None:
        """Where mail went before, the missed check-in raises the monitor's alert."""
        with self.assertLogs("wad", "INFO") as logged:
            self._remind()

        assert [record.levelname for record in logged.records] == ["INFO", "INFO"]
        assert _check_ins(self.transport) == []


class NightScheduleTests(SimpleTestCase):
    """When the add-ons' nights happen. An add-on stands in, noting the time its night was called at,
    and asks the thread to stop after `count` runs."""

    def _runs(self, start: datetime.datetime, count: int) -> list[datetime.datetime]:
        time = PassingTime(start)
        runs: list[datetime.datetime] = []

        def work(stop: threading.Event) -> None:
            assert stop is time
            runs.append(time())
            if len(runs) == count:
                stop.set()

        addon = mock.Mock(spec=Addon, run_night=work)
        with mock.patch.object(addons, "installed", return_value=[addon]):
            daily_run.night_run(clock=time, stop=time).loop()

        return runs

    def test_started_before_one_it_runs_at_one(self) -> None:
        runs = self._runs(_in_poland(NOVEMBER_LISTED, 0, 30), 1)

        assert runs == [_in_poland(NOVEMBER_LISTED, 1)]

    def test_started_after_one_it_waits_for_the_next_night(self) -> None:
        """A deploy in the day starts no night's work."""
        day = NOVEMBER_LISTED

        runs = self._runs(_in_poland(day, 14), 2)

        assert runs == [
            _in_poland(day + datetime.timedelta(days=1), 1),
            _in_poland(day + datetime.timedelta(days=2), 1),
        ]

    def test_it_runs_at_one_in_poland_across_a_change_of_summer_time(self) -> None:
        """01:00 on 28 March 2027 is still winter time, 00:00 UTC; on 29 March it is summer time,
        23:00 UTC the day before."""
        runs = self._runs(_in_poland(SPRING - datetime.timedelta(days=1), 12), 2)

        assert runs == [
            datetime.datetime(2027, 3, 28, 0, tzinfo=UTC),
            datetime.datetime(2027, 3, 28, 23, tzinfo=UTC),
        ]


class NightCheckTests(SimpleTestCase):
    TODAY = datetime.date(2026, 12, 11)

    def test_the_reminders_run_looks_before_it_sends(self) -> None:
        calls = mock.Mock()
        stop = threading.Event()
        stop.set()

        with (
            mock.patch.object(daily_run, "check_night", calls.check),
            mock.patch.object(daily_run, "remind", calls.remind),
        ):
            daily_run.run_reminders(self.TODAY, stop)

        assert calls.mock_calls == [mock.call.check(mock.ANY), mock.call.remind(self.TODAY, stop)]


class DiskTests(TestCase):
    """After the day's reminders, a disk filling up is reported, with the thread's connections closed."""

    def _check(self, room: int) -> None:
        with (
            mock.patch.object(disk, "room", return_value=room),
            mock.patch.object(connections, "close_all") as close_all,
        ):
            daily_run.check_disk()

        close_all.assert_called_once()

    def test_little_room_left_is_logged_as_an_error(self) -> None:
        with self.assertLogs("wad.daily_run", "ERROR") as logged:
            self._check(disk.LOW - 1)

        assert logged.output == ["ERROR:wad.daily_run:The disk is filling up: 299 MB left"]

    def test_enough_room_logs_nothing(self) -> None:
        with self.assertNoLogs("wad.daily_run"):
            self._check(disk.LOW)

    def test_a_failure_is_logged_and_the_run_goes_on(self) -> None:
        with (
            mock.patch.object(disk, "room", side_effect=OSError),
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.daily_run", "ERROR") as logged,
        ):
            daily_run.check_disk()

        close_all.assert_called_once()
        assert logged.output == ["ERROR:wad.daily_run:The room left on the disk could not be read: OSError"]


class UnconfirmedAccountsTests(TestCase):
    """After the day's reminders, the accounts left unconfirmed too long are deleted
    (`accounts.delete_unconfirmed_accounts`, test_accounts), with the thread's connections closed."""

    def _stale(self) -> User:
        user = User.objects.create_user(username="stale", email="stale@example.com")
        User.objects.filter(pk=user.pk).update(
            date_joined=timezone.now() - accounts.UNCONFIRMED_ACCOUNT_KEPT - datetime.timedelta(minutes=1)
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=False, primary=True)

        return user

    def test_they_are_deleted_and_how_many_is_logged(self) -> None:
        self._stale()

        with (
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.daily_run", "INFO") as logged,
        ):
            daily_run.delete_unconfirmed()

        assert not User.objects.exists()
        assert logged.output == ["INFO:wad.daily_run:Unconfirmed accounts deleted: 1."]
        close_all.assert_called_once()

    def test_none_to_delete_logs_nothing(self) -> None:
        with self.assertNoLogs("wad.daily_run"):
            daily_run.delete_unconfirmed()

    def test_a_failure_is_logged_by_its_type_alone(self) -> None:
        """At ERROR, so Sentry hears of it, and the connections are still closed."""
        with (
            mock.patch.object(accounts, "delete_unconfirmed_accounts", side_effect=RuntimeError("stale@example.com")),
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.daily_run", "ERROR") as logged,
        ):
            daily_run.delete_unconfirmed()

        assert logged.output == ["ERROR:wad.daily_run:Unconfirmed accounts not deleted: RuntimeError"]
        close_all.assert_called_once()


class StaleInvitationsTests(TestCase):
    """After the day's reminders, the invitations not taken up too long are deleted
    (`accounts.delete_stale_invitations`, test_stale_invitations), with the thread's connections closed."""

    def test_they_are_deleted(self) -> None:
        for email, expired in (("old@example.com", 31), ("recent@example.com", 29)):
            accounts.invite(email)
            Invite.objects.filter(email=email).update(expires_at=timezone.now() - datetime.timedelta(days=expired))

        with mock.patch.object(connections, "close_all") as close_all:
            daily_run.delete_invitations()

        assert list(Invite.objects.values_list("email", flat=True)) == ["recent@example.com"]
        close_all.assert_called_once()

    def test_a_failure_is_logged_by_its_type_alone(self) -> None:
        """At ERROR, so Sentry hears of it, and the connections are still closed."""
        with (
            mock.patch.object(accounts, "delete_stale_invitations", side_effect=RuntimeError("old@example.com")),
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.daily_run", "ERROR") as logged,
        ):
            daily_run.delete_invitations()

        assert logged.output == ["ERROR:wad.daily_run:Stale invitations not deleted: RuntimeError"]
        close_all.assert_called_once()


class ExpiredSessionsTests(TestCase):
    """After the day's reminders, the sessions past their expiry are deleted, with the thread's
    connections closed."""

    @staticmethod
    def _session(expires_in: datetime.timedelta) -> str:
        session = SessionStore()
        session.set_expiry(expires_in)
        session.create()

        assert session.session_key is not None

        return session.session_key

    def test_expired_ones_are_deleted_and_live_ones_kept(self) -> None:
        self._session(datetime.timedelta(seconds=-1))
        live = self._session(datetime.timedelta(days=1))

        with mock.patch.object(connections, "close_all") as close_all:
            daily_run.clear_expired_sessions()

        assert Session.objects.count() == 1
        assert SessionStore().exists(live)
        close_all.assert_called_once()

    def test_a_failure_is_logged_by_its_type_alone(self) -> None:
        """At ERROR, so Sentry hears of it, and the connections are still closed."""
        with (
            mock.patch.object(SessionStore, "clear_expired", side_effect=RuntimeError("boom")),
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.sessions", "ERROR") as logged,
        ):
            daily_run.clear_expired_sessions()

        assert logged.output == ["ERROR:wad.sessions:Expired sessions not deleted: RuntimeError"]
        close_all.assert_called_once()


class ExpiredTokenTests(TestCase):
    """The AI assistants' tokens past their expiry, deleted after the reminders."""

    def _token(self, expires_in: datetime.timedelta) -> Token:
        return Token.objects.create(
            type=Token.Type.ACCESS_TOKEN, hash=str(expires_in), expires_at=timezone.now() + expires_in
        )

    def test_expired_ones_are_deleted_and_live_ones_kept(self) -> None:
        self._token(datetime.timedelta(seconds=-1))
        live = self._token(datetime.timedelta(hours=1))

        with mock.patch.object(connections, "close_all") as close_all:
            daily_run.clear_expired_tokens()

        assert list(Token.objects.all()) == [live]
        close_all.assert_called_once()

    def test_a_failure_is_logged_by_its_type_alone(self) -> None:
        """At ERROR, so Sentry hears of it, and the connections are still closed."""
        with (
            mock.patch.object(oauth, "delete_expired", side_effect=RuntimeError("boom")),
            mock.patch.object(connections, "close_all") as close_all,
            self.assertLogs("wad.daily_run", "ERROR") as logged,
        ):
            daily_run.clear_expired_tokens()

        assert logged.output == ["ERROR:wad.daily_run:Expired assistant tokens not deleted: RuntimeError"]
        close_all.assert_called_once()
