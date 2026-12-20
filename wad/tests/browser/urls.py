"""The application's addresses, and answers to htmx that no page of the application asks for yet,
which the scripts are ready for: what was done, said in toasts, and markup holding a select or
being one."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import HttpResponse
from django.urls import path

from config import urls
from wad import feedback

if TYPE_CHECKING:
    from django.http import HttpRequest


def said(request: HttpRequest) -> HttpResponse:
    """Something done and something refused, which ride back as toasts (`HtmxMessagesMiddleware`)."""
    feedback.toast(request, "Seller saved.")
    messages.error(request, "Invoice not sent.")

    return HttpResponse(status=204)


# A select for static/js/dropdown.js to draw.
YEAR = '<select data-dropdown aria-label="Year"><option>2026</option><option>2027</option></select>'


def choice(_request: HttpRequest) -> HttpResponse:
    """A field holding a select, as a dialog's contents would."""
    return HttpResponse(f"<div>{YEAR}</div>")


def bare_choice(_request: HttpRequest) -> HttpResponse:
    """A select alone, the whole of what is swapped in, as into the field that holds it."""
    return HttpResponse(YEAR)


urlpatterns = [
    *urls.urlpatterns,
    path("browser-tests/said/", said, name="browser_tests_said"),
    path("browser-tests/choice/", choice, name="browser_tests_choice"),
    path("browser-tests/bare-choice/", bare_choice, name="browser_tests_bare_choice"),
]
