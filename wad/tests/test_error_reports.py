"""What an error sends to Sentry: enough to act on, and nothing of the account's or the visitor's.

Each test starts reporting as a deployment does, with the SDK handing what it would send to a
transport that keeps it, and stops it again afterwards. Every secret is made as the test runs:
an event carries the source lines around each frame, so a value written into this file would be
sent as part of its source.
"""

from __future__ import annotations

import datetime
import io
import logging
import os
import secrets
import smtplib
import threading
import uuid
from typing import TYPE_CHECKING
from unittest import mock

import sentry_sdk
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.core.signals import request_finished, request_started
from django.db import close_old_connections
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import Resolver404, resolve, reverse
from django.utils.log import log_response
from sentry_sdk.transport import Transport

from config.wsgi import application
from wad import error_reports
from wad.accounts import after_answering
from wad.models import CalendarToken, TimeUnit, hash_token
from wad.services import YearHolidays
from wad.tests.factories import make_contract

if TYPE_CHECKING:
    from collections.abc import Callable

    from sentry_sdk._types import Event
    from sentry_sdk.envelope import Envelope

DSN = "https://public@o1.ingest.de.sentry.io/1"


class KeptTransport(Transport):
    """Keeps every envelope the SDK would send."""

    def __init__(self) -> None:
        super().__init__()
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)


class ErrorReportTests(TestCase):
    def setUp(self) -> None:
        self.transport = KeptTransport()
        self._start()
        self.addCleanup(self._stop)

    def _start(self, **environ: str) -> None:
        """Start reporting as a deployment with `environ` among its variables does."""
        init = sentry_sdk.init
        # The SDK writes advice to stderr when it finds itself run by a coding agent.
        with (
            mock.patch.dict(os.environ, {"SENTRY_AGENT_HINTS": "0", **environ}),
            mock.patch.object(sentry_sdk, "init", lambda **options: init(**options, transport=self.transport)),
        ):
            error_reports.start(DSN, environment="production")

    def _stop(self) -> None:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)

    def _sent(self) -> tuple[list[Event], str]:
        """The events sent, and everything sent as one text to search."""
        sentry_sdk.flush()
        events = [event for envelope in self.transport.envelopes if (event := envelope.get_event()) is not None]
        text = b"".join(envelope.serialize() for envelope in self.transport.envelopes).decode()

        return events, text

    def _served(self, environ: dict) -> int:
        """The status the application answers `environ` with, served as gunicorn serves it.

        The test client stands in for the WSGI handler, which is where Sentry takes the request's
        method and URL from, so the handler is called itself. The database connection is kept
        open across the request, as the test client keeps it, since it holds the test's
        transaction.
        """
        statuses = []

        def start_response(status: str, _headers: list, _exc_info: object = None) -> Callable[[bytes], object]:
            statuses.append(status)

            return io.BytesIO().write

        request_started.disconnect(close_old_connections)
        request_finished.disconnect(close_old_connections)
        try:
            response = application(environ, start_response)
            b"".join(response)
            response.close()
        finally:
            request_started.connect(close_old_connections)
            request_finished.connect(close_old_connections)

        return int(statuses[0].split()[0])

    def _failing_feed(self, token: str, **environ: str) -> None:
        """Serve the calendar feed under `token`, failing, to a request with `environ` among its own."""
        request: dict[str, object] = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": reverse("calendar_feed", kwargs={"token": token}),
            "SERVER_NAME": "testserver",
            "SERVER_PORT": "80",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_HOST": "testserver",
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(),
            "wsgi.errors": io.StringIO(),
            **environ,
        }

        with (
            mock.patch("wad.views.export_user_calendar", side_effect=RuntimeError("calendar broke")),
            self.assertLogs("django.request", level="ERROR") as logs,
        ):
            status = self._served(request)

        assert status == 500
        assert logs.records[0].getMessage().startswith("Internal Server Error: /calendar/")

    def test_the_sdk_s_own_variables_do_not_change_where_errors_go(self) -> None:
        """It reads a project, an environment and the address of a Spotlight, to which it would send
        every event too, from the process's variables."""
        self._stop()
        self._start(
            SENTRY_DSN="https://other@o2.ingest.de.sentry.io/2",
            SENTRY_ENVIRONMENT="other",
            SENTRY_SPOTLIGHT="http://127.0.0.1:9/stream",
        )

        client = sentry_sdk.get_client()
        assert client.options["dsn"] == DSN
        assert client.options["environment"] == "production"
        assert client.spotlight is None

    def test_a_request_s_error_sends_the_error_and_the_route(self) -> None:
        """A calendar feed that fails for a logged-in visitor, asked for with a query string and
        the header a proxy adds. One event names the error, the method and the route, Django's record
        of the 500 going with the exception already reported, and nothing sent holds the token,
        the session, the account, the query, the address or the browser, in the request or in the
        database queries made before the error."""
        token = secrets.token_hex(10)
        address = f"owner-{secrets.token_hex(4)}@example.com"
        query = secrets.token_hex(4)
        user = User.objects.create_user(username="owner", email=address, password=secrets.token_hex(8))
        CalendarToken.objects.create(user=user, token_hash=hash_token(token))
        self.client.force_login(user)
        session = self.client.cookies["sessionid"].value

        self._failing_feed(
            token,
            QUERY_STRING=f"period={query}",
            REMOTE_ADDR="203.0.113.7",
            HTTP_COOKIE=f"sessionid={session}",
            HTTP_USER_AGENT="Calendar-Importer",
            HTTP_FLY_CLIENT_IP="198.51.100.23",
        )

        events, text = self._sent()
        (event,) = events
        assert event["environment"] == "production"
        assert event["exception"]["values"][-1]["value"] == "calendar broke"
        assert event["request"]["method"] == "GET"
        assert event["request"]["url"] == "http://testserver/calendar/<str:token>.ics"
        assert "user" not in event
        for secret in (token, session, address, query, "203.0.113.7", "198.51.100.23", "Calendar-Importer"):
            assert secret not in text

    def test_a_caller_s_trace_is_not_continued(self) -> None:
        """A request carrying a trace that another organization's Sentry started: the event sent
        holds neither its trace id nor what its baggage says."""
        token = secrets.token_hex(10)
        trace = secrets.token_hex(16)
        baggage = secrets.token_hex(4)
        CalendarToken.objects.create(user=User.objects.create_user(username="owner"), token_hash=hash_token(token))

        self._failing_feed(
            token,
            HTTP_SENTRY_TRACE=f"{trace}-{secrets.token_hex(8)}-1",
            HTTP_BAGGAGE=f"sentry-trace_id={trace},sentry-org_id=42,sentry-release={baggage}",
        )

        events, text = self._sent()
        (event,) = events
        assert event["contexts"]["trace"]["trace_id"] != trace
        assert trace not in text
        assert baggage not in text

    def test_a_5xx_a_view_answers_is_sent_without_the_request_s_query(self) -> None:
        """Filling a month while a country's holidays cannot be had answers 503 without raising.
        Django's record of it is the event, and it carries neither the request's query string
        nor the request Django attached to the record."""
        user = User.objects.create_user(username="owner")
        contract = make_contract(
            user,
            unit=TimeUnit.HOUR,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.client.force_login(user)
        query = secrets.token_hex(4)
        path = reverse("fill_hours", kwargs={"pk": contract.pk, "year": 2026, "month": 3})

        with (
            mock.patch("wad.views.holidays_in_year", return_value=YearHolidays([], stale=True, missing={2026})),
            self.assertLogs("django.request", level="ERROR"),
        ):
            response = self.client.post(f"{path}?period={query}")

        assert response.status_code == 503
        events, text = self._sent()
        (event,) = events
        assert event["logger"] == "django.request"
        assert event["logentry"]["formatted"] == f"Service Unavailable: {path}"
        assert event["fingerprint"] == [
            "django.request",
            "503",
            "/contracts/<uuid:pk>/hours/<year:year>/<int:month>/fill/",
        ]
        assert "extra" not in event
        assert query not in text

    def _log_response(self, path: str, status: int) -> None:
        """Log a request for `path` answered with `status` as Django's handler logs it, with the
        route the request matched, if any."""
        request = RequestFactory().get(path)
        try:
            request.resolver_match = resolve(path)
        except Resolver404:
            request.resolver_match = None
        response = HttpResponse(status=status)

        log_response("%s: %s", response.reason_phrase, request.path, response=response, request=request)

    def test_a_token_in_django_s_record_is_masked(self) -> None:
        """Django names the path in its record of a 5xx, and a token's route is shown as its pattern
        there too."""
        token = secrets.token_hex(10)

        with self.assertLogs("django.request", level="ERROR"):
            self._log_response(reverse("calendar_feed", kwargs={"token": token}), 502)

        events, text = self._sent()
        (event,) = events
        assert event["logentry"]["formatted"] == "Bad Gateway: /calendar/<str:token>.ics"
        assert token not in text

    def test_each_view_s_5xx_is_an_issue_of_its_own(self) -> None:
        """Django's records of a 5xx differ only in their parameters, so they are grouped by status and
        the route matched: the same view failing for two invoices is one issue, the same view
        failing another way is another, and so is a request no route matched."""
        first, second = (reverse("invoice_status", kwargs={"pk": uuid.uuid4()}) for _ in range(2))

        with self.assertLogs("django.request", level="ERROR"):
            self._log_response(first, 502)
            self._log_response(second, 502)
            self._log_response(first, 503)
            self._log_response("/nowhere/", 500)

        events, _ = self._sent()
        assert [event["fingerprint"] for event in events] == [
            ["django.request", "502", "/invoices/<uuid:pk>/status/"],
            ["django.request", "502", "/invoices/<uuid:pk>/status/"],
            ["django.request", "503", "/invoices/<uuid:pk>/status/"],
            ["django.request", "500", "unmatched"],
        ]

    def test_another_django_request_record_is_sent_as_it_was_logged(self) -> None:
        """Only Django's record of a response is rewritten and regrouped. Another record on the same
        logger keeps its message and its grouping: one with as many arguments, even carrying a status
        and a request as Django's does, and one with fewer."""
        logger = logging.getLogger("django.request")
        attached = {"status_code": 502, "request": RequestFactory().get("/")}

        with self.assertLogs(logger, level="ERROR"):
            logger.error("Retry %s of %s", 2, 5, extra=attached)
            logger.error("Handler gave up after %s attempts", 3)

        events, _ = self._sent()
        assert [event["logentry"]["formatted"] for event in events] == [
            "Retry 2 of 5",
            "Handler gave up after 3 attempts",
        ]
        assert all("fingerprint" not in event for event in events)

    def test_no_local_variable_is_sent(self) -> None:
        """An exception raised where a password is an argument: its frame goes without it."""
        password = secrets.token_hex(8)

        def log_in(password: str) -> None:
            raise RuntimeError(len(password))

        try:
            log_in(password)
        except RuntimeError:
            sentry_sdk.capture_exception()

        events, text = self._sent()
        (event,) = events
        frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
        assert frames[-1]["function"] == "log_in"
        assert all("vars" not in frame for frame in frames)
        assert password not in text

    def test_an_error_logged_is_sent_without_the_records_before_it(self) -> None:
        """A record at ERROR is an event of its own, and the INFO record before it, which names an
        address, goes nowhere."""
        address = f"buyer-{secrets.token_hex(4)}@example.com"
        logger = logging.getLogger("wad.mail")

        with self.assertLogs(logger, level="INFO"):
            logger.info("Sent an invoice to %s", address)
            logger.error("Delivery failed")

        events, text = self._sent()
        (event,) = events
        assert event["logentry"]["message"] == "Delivery failed"
        assert address not in text

    def test_an_email_the_mail_server_refuses_is_sent_without_its_address(self) -> None:
        """The server's answer names the address, so only the kind of error is raised."""
        address = f"owner-{secrets.token_hex(4)}@example.com"
        password = secrets.token_hex(8)
        user = User.objects.create_user(username="owner", email=address, password=password)
        EmailAddress.objects.create(user=user, email=address, primary=True, verified=False)
        refused = smtplib.SMTPRecipientsRefused({address: (550, b"No such user")})
        self.client.raise_request_exception = False

        with mock.patch.object(EmailMessage, "send", side_effect=refused):
            response = self.client.post(reverse("account_login"), {"login": address, "password": password})

        assert response.status_code == 500
        events, text = self._sent()
        (event,) = events
        assert [error["type"] for error in event["exception"]["values"]] == ["MailNotSentError"]
        assert event["exception"]["values"][0]["value"] == "SMTPRecipientsRefused"
        assert address not in text

    def test_a_failure_after_the_answer_is_sent_without_the_address(self) -> None:
        """In the thread the reset link is mailed from, where no request is left to fail."""
        address = f"owner-{secrets.token_hex(4)}@example.com"
        user = User.objects.create_user(username="owner", email=address, password=secrets.token_hex(8))
        EmailAddress.objects.create(user=user, email=address, primary=True, verified=True)
        done = threading.Event()

        with (
            mock.patch("wad.accounts.after_answering", after_answering),
            mock.patch("wad.accounts.ANSWERED_AFTER", 0),
            mock.patch("wad.accounts.ResetPasswordForm._mail_link", side_effect=RuntimeError("link broke")),
            mock.patch("threading.excepthook", side_effect=lambda _: done.set()),
        ):
            response = self.client.post(reverse("account_reset_password"), {"email": address})
            assert done.wait(10)

        assert response.status_code == 302
        events, text = self._sent()
        (event,) = events
        assert event["exception"]["values"][0]["value"] == "link broke"
        assert address not in text

    def test_a_host_the_instance_does_not_serve_is_not_sent(self) -> None:
        """A crawler naming another host is refused and logged, and sends nothing."""
        with self.assertLogs("django.security.DisallowedHost", level="ERROR"):
            response = self.client.get("/", HTTP_HOST="crawler.example")

        assert response.status_code == 400
        events, _ = self._sent()
        assert events == []
