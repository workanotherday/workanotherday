"""/fake/: the day the instance runs on, what the fakes received, and what they answer next.

A test harness, served only with WAD_FAKE_SUBMISSIONS on and never on the demo, where an explorer of the instance
moves the business clock forward, reads what was submitted and steers what comes back. An
account sees what it submitted itself, as a taxpayer sees only their own records at KSeF and the
Ministry: the fakes file each submission under the account that made it. The clock and the next
answers belong to the instance, so every account sets them for all. An account seeded with a
business run elsewhere (`elsewhere.py`) sees its records there too, and downloads its documents.
"""

from __future__ import annotations

import datetime
import functools
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.models import User
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from wad import feedback
from wad.calendar_utils import today_in_poland
from wad.fakes import ceidg, clock, edeklaracje, elsewhere, gateway
from wad.fakes.ksef import DEFAULT_REASON, Ksef, Outcome

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest

# How much of a refusal's reason is kept.
REASON_LENGTH = 500

# What an XLSX file is served as.
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _with_fakes[**P](view: Callable[P, HttpResponse]) -> Callable[P, HttpResponse]:
    """Answer only with the fakes on, and as a page that does not exist otherwise.

    Never on the demo, whose visitors share one instance: one of them moving the clock or choosing
    the next answer would do it to everyone.
    """

    @functools.wraps(view)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> HttpResponse:
        if not settings.FAKE_SUBMISSIONS or settings.DEMO:
            raise Http404

        return view(*args, **kwargs)

    return guarded


def _ceidg() -> ceidg.Ceidg:
    return ceidg.Ceidg(settings.FAKES_DB_PATH)


def _ksef() -> Ksef:
    return Ksef(settings.FAKES_DB_PATH)


def _gateway() -> gateway.Gateway:
    return gateway.Gateway(settings.FAKES_DB_PATH)


def _edeklaracje() -> edeklaracje.Edeklaracje:
    return edeklaracje.Edeklaracje(settings.FAKES_DB_PATH)


@require_GET
@_with_fakes
def fakes(request: HttpRequest) -> HttpResponse:
    """The page: the business clock's card, and each fake's, with what it received and what it answers next."""
    ksef = _ksef()
    fake_gateway = _gateway()
    fake_edeklaracje = _edeklaracje()
    today = today_in_poland()
    history = _history(request)

    return render(
        request,
        "wad/fakes.html",
        {
            "today": today,
            "tomorrow": today + datetime.timedelta(days=1),
            "furthest": clock.furthest(),
            "ceidg_next": _ceidg().next(),
            "ceidg_outcomes": list(ceidg.Outcome),
            "ksef_next": ksef.next(),
            "ksef_outcomes": list(Outcome),
            "ksef_default_reason": DEFAULT_REASON,
            "ksef_invoices": ksef.invoices(request.user.pk),
            "gateway_next": fake_gateway.next(),
            "gateway_outcomes": list(gateway.Outcome),
            "gateway_documents": fake_gateway.documents(request.user.pk),
            "edeklaracje_next": fake_edeklaracje.next(),
            "edeklaracje_outcomes": list(edeklaracje.Outcome),
            "edeklaracje_returns": fake_edeklaracje.returns(request.user.pk),
            "records": history.as_of(today) if history is not None else None,
        },
    )


@require_GET
@_with_fakes
def elsewhere_register(request: HttpRequest) -> HttpResponse:
    """The previous program's register of the account's business elsewhere, as JPK_EWP(4)."""
    records = _records(request)

    return _download(records.register_file(), records.register_filename(), "application/xml")


@require_GET
@_with_fakes
def elsewhere_dras(request: HttpRequest) -> HttpResponse:
    """The DRAs of the account's business elsewhere, as ePłatnik exports them."""
    records = _records(request)

    return _download(records.dras_file(), records.dras_filename(), "application/xml")


@require_GET
@_with_fakes
def elsewhere_payments(request: HttpRequest) -> HttpResponse:
    """The tax account of the account's business elsewhere, as e-Urząd Skarbowy exports it."""
    records = _records(request)

    return _download(records.payments_file(), records.payments_filename(), XLSX)


def _history(request: HttpRequest) -> elsewhere.History | None:
    """The logged-in account's business elsewhere, or nothing where it has none."""
    user = request.user
    if not isinstance(user, User):
        return None

    return elsewhere.kept().history(user)


def _records(request: HttpRequest) -> elsewhere.Records:
    """The account's records elsewhere as of today, or 404 where it has none."""
    history = _history(request)
    if history is None:
        raise Http404

    return history.as_of(today_in_poland())


def _download(content: bytes | None, filename: str, content_type: str) -> HttpResponse:
    """A document as an attachment, or 404 where there is nothing in it yet."""
    if content is None:
        raise Http404

    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    return response


@require_POST
@_with_fakes
def clock_advance(request: HttpRequest) -> HttpResponse:
    """Move the business clock forward to the day chosen."""
    try:
        day = datetime.date.fromisoformat(request.POST.get("day", ""))
    except ValueError:
        return feedback.refuse(request, "Not advanced: choose a day.", "fakes")

    if day > clock.furthest():
        return feedback.refuse(request, f"Not advanced: choose a day up to {clock.furthest():%-d %b %Y}.", "fakes")

    if not clock.advance_to(day):
        return feedback.refuse(request, "Not advanced: choose a day after today.", "fakes")

    feedback.toast(request, f"Today is {day:%-d %b %Y}.")

    return redirect("fakes")


@require_POST
@_with_fakes
def ceidg_next(request: HttpRequest) -> HttpResponse:
    """Choose what the fake CEIDG answers the next lookup."""
    try:
        outcome = ceidg.Outcome(request.POST.get("outcome", ""))
    except ValueError:
        return HttpResponseBadRequest("Unknown outcome.")

    _ceidg().answer_next(outcome)
    feedback.toast(request, f"Next CEIDG answer: {outcome.label}.")

    return redirect("fakes")


@require_POST
@_with_fakes
def ksef_next(request: HttpRequest) -> HttpResponse:
    """Choose what the fake KSeF answers next."""
    try:
        outcome = Outcome(request.POST.get("outcome", ""))
    except ValueError:
        return HttpResponseBadRequest("Unknown outcome.")

    _ksef().answer_next(outcome, _reason(request))
    feedback.toast(request, f"Next KSeF answer: {outcome.label}.")

    return redirect("fakes")


@require_POST
@_with_fakes
def ksef_settle(request: HttpRequest, reference: str) -> HttpResponse:
    """Accept or refuse an invoice the fake KSeF kept processing."""
    chosen = request.POST.get("outcome", "")
    if chosen not in {Outcome.ACCEPT, Outcome.REFUSE}:
        return HttpResponseBadRequest("Unknown outcome.")

    if _ksef().received(reference, owner=request.user.pk) is None:
        raise Http404

    accepted = chosen == Outcome.ACCEPT
    if not _ksef().settle(reference, accepted=accepted, reason=_reason(request), owner=request.user.pk):
        return feedback.refuse(request, "Not settled: the invoice is not processing.", "fakes")

    feedback.toast(request, "Invoice settled.")

    return redirect("fakes")


@require_GET
@_with_fakes
def ksef_xml(request: HttpRequest, reference: str) -> HttpResponse:
    """An invoice as the fake KSeF received it."""
    xml = _ksef().xml(reference, request.user.pk)
    if xml is None:
        raise Http404

    return HttpResponse(xml, content_type="application/xml")


@require_POST
@_with_fakes
def gateway_next(request: HttpRequest) -> HttpResponse:
    """Choose what the fake gateway answers for the next document."""
    try:
        outcome = gateway.Outcome(request.POST.get("outcome", ""))
    except ValueError:
        return HttpResponseBadRequest("Unknown outcome.")

    _gateway().answer_next(outcome)
    feedback.toast(request, f"Next gateway answer: {outcome.label}.")

    return redirect("fakes")


@require_POST
@_with_fakes
def gateway_settle(request: HttpRequest, reference: str) -> HttpResponse:
    """Accept a document the fake gateway kept processing, or refuse its authorising data."""
    chosen = request.POST.get("outcome", "")
    if chosen not in {gateway.Outcome.ACCEPT, gateway.Outcome.REFUSE}:
        return HttpResponseBadRequest("Unknown outcome.")

    if _gateway().received(reference, owner=request.user.pk) is None:
        raise Http404

    if not _gateway().settle(reference, accepted=chosen == gateway.Outcome.ACCEPT, owner=request.user.pk):
        return feedback.refuse(request, "Not settled: the document is not processing.", "fakes")

    feedback.toast(request, "Document settled.")

    return redirect("fakes")


@require_GET
@_with_fakes
def gateway_xml(request: HttpRequest, reference: str) -> HttpResponse:
    """A document as the fake gateway opened it."""
    xml = _gateway().xml(reference, request.user.pk)
    if xml is None:
        raise Http404

    return HttpResponse(xml, content_type="application/xml")


@require_POST
@_with_fakes
def edeklaracje_next(request: HttpRequest) -> HttpResponse:
    """Choose what the fake e-Deklaracje answers for the next return."""
    try:
        outcome = edeklaracje.Outcome(request.POST.get("outcome", ""))
    except ValueError:
        return HttpResponseBadRequest("Unknown outcome.")

    _edeklaracje().answer_next(outcome)
    feedback.toast(request, f"Next e-Deklaracje answer: {outcome.label}.")

    return redirect("fakes")


@require_POST
@_with_fakes
def edeklaracje_settle(request: HttpRequest, reference: str) -> HttpResponse:
    """Accept a return the fake e-Deklaracje kept processing, or refuse its authorising data."""
    chosen = request.POST.get("outcome", "")
    if chosen not in {edeklaracje.Outcome.ACCEPT, edeklaracje.Outcome.REFUSE}:
        return HttpResponseBadRequest("Unknown outcome.")

    if _edeklaracje().received(reference, owner=request.user.pk) is None:
        raise Http404

    if not _edeklaracje().settle(reference, accepted=chosen == edeklaracje.Outcome.ACCEPT, owner=request.user.pk):
        return feedback.refuse(request, "Not settled: the return is not processing.", "fakes")

    feedback.toast(request, "Return settled.")

    return redirect("fakes")


@require_GET
@_with_fakes
def edeklaracje_xml(request: HttpRequest, reference: str) -> HttpResponse:
    """A return as the fake e-Deklaracje kept it, without its authorisation."""
    xml = _edeklaracje().xml(reference, request.user.pk)
    if xml is None:
        raise Http404

    return HttpResponse(xml, content_type="application/xml")


def _reason(request: HttpRequest) -> str:
    return request.POST.get("reason", "").strip()[:REASON_LENGTH]
