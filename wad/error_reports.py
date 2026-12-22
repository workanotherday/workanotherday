"""What an error sends to Sentry, which config/wsgi.py starts when WAD_SENTRY_DSN names a project: the
web process reports, and a command or a script run by hand does not.

Errors only: an exception a request raised, and a log record at ERROR or above, which
includes Django's of a response answered with a 5xx. No traces, logs or profiles. An event carries
the error, its stack trace with the source around each line, and the request's method and URL. The
SDK collects more than that by default, so each of the following is turned off here by name:

- local variables, which in the login and KSeF code hold passwords, KSeF tokens and the data key;
- the request's body, cookies, headers and query string, and who is logged in;
- breadcrumbs of log records, which can name an address, and of outgoing HTTP requests, whose URL
  can be a credential, as the signed one a JPK file is uploaded to is, or name a business by its NIP;
- the parameters of database queries, which hold passwords' hashes, sessions and tokens;
- the process's arguments;
- a log record's own attributes, which for Django's hold the request's raw path and query string;
- the token in a path, which is masked as the access log masks it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.argv import ArgvIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.logging import (
    LoggingIntegration,
    ignore_logger_for_events,
    unignore_logger_for_events,
)
from sentry_sdk.integrations.stdlib import StdlibIntegration

from wad.access_log import logged_path

if TYPE_CHECKING:
    from sentry_sdk._types import Event, Hint


def start(dsn: str, environment: str) -> None:
    """Report errors to the Sentry project `dsn` names, under `environment`."""
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "stack_frame_variables": False,
            "database_query_data": False,
        },
        # Named one by one: the SDK would otherwise import every package it has an integration for, which
        # can take tens of megabytes in the web process and in every command.
        auto_enabling_integrations=False,
        integrations=[
            DjangoIntegration(),
            LoggingIntegration(level=None, breadcrumb_level=None, event_level=logging.ERROR),
        ],
        disabled_integrations=[ArgvIntegration(), HttpxIntegration(), StdlibIntegration()],
        before_send=scrubbed,
        # A trace that a caller's own Sentry started is not continued, so the headers that carry it
        # add nothing of the caller's to an event.
        strict_trace_continuation=True,
        # Or else a SENTRY_SPOTLIGHT in the environment, which the SDK reads itself, has every event sent there too.
        spotlight=False,
    )
    # A request naming a host the instance does not serve, which crawlers send all day. It is
    # still written to stderr.
    ignore_logger_for_events("django.security.DisallowedHost")
    # Django's record of a response it answered with a 5xx, which the Django integration leaves
    # out. A view that answers a failure it caught, as one does when KSeF or the gateway does not
    # answer, has no exception for the integration to report, so this record is the only report of
    # it. A response to an exception is recorded with that exception, already reported, which
    # the SDK sends once.
    unignore_logger_for_events("django.request")


def scrubbed(event: Event, hint: Hint) -> Event:
    """The event with the request's path as the access log shows it, a token's route as its pattern.

    Django names the path in its record of a 5xx response too, and gives each of its records the
    request itself, which the SDK sends among the record's own attributes as its repr, raw path
    and query string included. Those attributes are left out, and the path in the record is masked
    as the request's is.

    Such a record has no stack trace, so Sentry would group every one under its message, which
    is the same for all of them. Each is grouped by its status and the route Django matched
    instead, so a view that starts failing opens an issue of its own.
    """
    request = event.get("request") or {}
    url = request.get("url")
    if isinstance(url, str):
        parts = urlsplit(url)
        request["url"] = urlunsplit(parts._replace(path=logged_path(parts.path)))

    event.pop("extra", None)

    response = _logged_response(hint.get("log_record"))
    if response:
        reason, path, status, route = response
        masked = logged_path(path)
        cast("dict[str, Any]", event["logentry"]).update(params=[reason, masked], formatted=f"{reason}: {masked}")
        event["fingerprint"] = ["django.request", str(status), route]

    return event


def _logged_response(record: object) -> tuple[str, str, int, str] | None:
    """The reason, path, status and matched route of Django's record of a response it answered.

    That is `django.utils.log.log_response`'s record, by its template and the status code and
    request it attaches. Any other record is None, and is sent as it was logged.
    """
    if not isinstance(record, logging.LogRecord) or record.name != "django.request" or record.msg != "%s: %s":
        return None

    status = getattr(record, "status_code", None)
    request = getattr(record, "request", None)
    if not isinstance(status, int) or request is None or not isinstance(record.args, tuple) or len(record.args) != 2:
        return None

    reason, path = (str(arg) for arg in record.args)
    match = getattr(request, "resolver_match", None)

    return reason, path, status, f"/{match.route}" if match else "unmatched"
