import calendar
import dataclasses
import datetime
import decimal
import functools
import hashlib
import itertools
import json
import logging
import math
import re
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, cast

from allauth.mfa import app_settings as mfa_settings
from allauth.mfa.models import Authenticator
from cryptography.exceptions import InvalidTag
from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count, Exists, Model, OuterRef, ProtectedError, Value
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe
from ksef2 import KSeFException

from wad import (
    accounts,
    addons,
    ceidg,
    contract_page,
    contract_reading,
    contributions,
    dashboard,
    dra,
    dra_import,
    drafting,
    entries,
    ewidencja,
    export,
    feedback,
    figures,
    guide,
    joining,
    jpk,
    jpk_v7m,
    keys,
    lengths,
    notifications,
    nrb,
    oauth,
    obligations,
    parties,
    pit28,
    ppe_import,
    purchase_import,
    purchase_reading,
    purchases,
    tax_payments,
    teryt,
    throttle,
    timekeeping,
    uploads,
    vat,
    vat_exemption,
    vat_payments,
    vatue,
    vies,
)
from wad.addons import EmailKind
from wad.calendar_utils import (
    FIRST_YEAR,
    HOURS_IN_A_DAY,
    LAST_YEAR,
    POLAND_TZ,
    MonthlyHours,
    MonthlySummary,
    compute_monthly_hours,
    compute_monthly_summary,
    is_weekend,
    logged_days,
    month_hours,
    now_in_poland,
    today_in_poland,
    year_stats,
)
from wad.countries import COUNTRIES, COUNTRY_NAMES, country_name
from wad.currencies import COUNTRY_CURRENCIES, CURRENCIES, CURRENCY_CODES
from wad.documents import (
    RenderError,
    document_context,
    invoice_pdf,
    records_pdf,
    reverse_charge,
    verification_url,
)
from wad.edeklaracje import sending as edeklaracje
from wad.ical import export_time_off, export_user_calendar
from wad.invoicing import (
    NUMBER,
    SERIES,
    InvoiceInputError,
    Missing,
    NumberTakenError,
    PaymentDateError,
    convert_payment,
    correction_refusal,
    draft_missing,
    fill_gaps,
    missing_sentence,
    next_number,
    record_revenue,
    record_ryczalt_rate,
    refresh_draft_rates,
    refresh_drafts,
    restate_payment,
    restated_business,
    sale_refusal,
    settle,
    unfinished_lines,
    unsettleable_reason,
)
from wad.jpk_gateway import sending as gateway
from wad.jpk_gateway.payload import PackagingError
from wad.ksef import reading, sending, submission
from wad.ksef.fa3 import MAX_DESCRIPTION_LENGTH, MAX_REASON_LENGTH
from wad.ksef.invoice import CONSTRUCTION_REFUSAL, UnsupportedSaleError, VatTreatment
from wad.mail import (
    DEFAULT_SUBJECT,
    PLACEHOLDERS,
    REMINDER_BODY,
    REMINDER_PLACEHOLDERS,
    REMINDER_SUBJECT,
    default_body,
    default_emails_per_day,
    demo_recipient_reason,
    mail_available,
    message_template_error,
    overdue,
    placeholder_values,
    recipient,
    send_invoice,
    send_reminder,
    unconfigured_mail_reason,
    undeliverable_reason,
    unremindable_reason,
)
from wad.mcp import protocol
from wad.middleware import AuthenticatedHttpRequest, redirect_to_login_from
from wad.models import (
    ACCIDENT_RATE,
    API_TOKEN_NAME_LENGTH,
    ENTRY_RYCZALT_RATES,
    GROSZ,
    POLAND,
    RYCZALT_RATE,
    RYCZALT_RATES,
    ApiToken,
    Buyer,
    CalendarToken,
    Contract,
    ContributionDeclaration,
    ContributionHoliday,
    ContributionPayment,
    DefaultMailLimit,
    Delivery,
    EdeklaracjeDocument,
    EmailReminders,
    Filing,
    HealthContributionYear,
    Holiday,
    InsuredElsewhere,
    Invite,
    Invoice,
    InvoiceLine,
    KsefEnvironment,
    LineUnit,
    LoggedHours,
    MailLimit,
    Purchase,
    PurchaseFile,
    RecordableDocument,
    RegisterEntry,
    RyczaltRate,
    Seller,
    SickLeave,
    SocialContributionYear,
    TaxDocument,
    TaxReturn,
    TimeOff,
    TimeUnit,
    VatReturn,
    VatUeReturn,
    ZusRegistration,
    generate_api_token,
    generate_calendar_token,
    has_taxed_seller,
    hash_token,
)
from wad.nip import bare_nip, valid_nip
from wad.schema import SchemaValidationError
from wad.services import (
    ContractHolidays,
    contract_holidays,
    get_holidays_for_years,
    get_overlapping_holidays,
    holiday_feed,
    holiday_year_refused,
    holidays_as_in,
    holidays_in_year,
)
from wad.submission import (
    DOCUMENTS,
    EDEKLARACJE_DOCUMENTS,
    FilingStateError,
    is_correction,
    record_long_wait,
    release_lapsed_claims,
    reread,
    waited_long,
)
from wad.tax_offices import TAX_OFFICES, VOIVODESHIPS
from wad.templatetags.money import money
from wad.templatetags.sites import request_origin
from wad.templatetags.wad_filters import short_date

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from django.db.models import QuerySet


# Where a rehearsal goes. Demo is the one the Ministry runs for rehearsing in: real
# credentials, fictional invoices, no legal effect. Test is not offered here because its
# authentication is simulated, which makes it a place to develop against rather than a
# faithful stand-in for the send it is rehearsing. The Ministry asks that data sent there be
# fictional, and a rehearsed draft is real. A buyer with no Polish NIP has no access in KSeF. One in
# Poland can list it there, should it look in the demo.
REHEARSAL_ENVIRONMENT = KsefEnvironment.DEMO
# Why a draft dated another day is neither sent nor marked as issued.
ISSUE_DATE_NOT_TODAY = "The issue date must be today."
# What a contract's rate is stated to, which is what its column holds and what the form steps
# by.
RATE_STEP = decimal.Decimal("0.01")

# A UPO is a short XML acknowledgement, so anything approaching this is not one.
MAX_UPO_LENGTH = 8192

# What the revenue figure authorising a filing can be. The schema takes sixteen digits; a sole
# trader's year that reaches this was not filed from here.
MAX_AUTHORISING_REVENUE = decimal.Decimal(10) ** 12 - 1

logger = logging.getLogger(__name__)

DEFAULT_WORKING_HOURS = 8

# The most hours a month can hold, and the most days a year can: a cap above would never be reached.
HOURS_IN_A_MONTH = HOURS_IN_A_DAY * 31
DAYS_IN_A_YEAR = 366

# The most months one records PDF covers: a three-year contract, about 40 invoices. The
# document is rendered whole in the worker, and about 130 invoices in one need more than
# 512 MB of memory.
MAX_RECORDS_MONTHS = 36

# What a link may fill in on a new entry's form: the buyer, as the dashboard's card names the
# contract's.
ENTRY_PREFILLS = ("buyer_country", "buyer_tax_id")


class HolidayComparisonEntry(TypedDict):
    date_str: str
    date: datetime.date
    home_name: str
    home_label: str
    client_name: str
    client_label: str
    is_overlap: bool
    is_weekend: bool
    is_booked: bool


class HolidayComparisonContext(TypedDict):
    contract: Contract
    holiday_comparison: list[HolidayComparisonEntry]
    holidays_stale: bool


def index(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The dashboard. A visitor who is not logged in is sent to log in, as from any other page.

    An account with no seller yet is sent to set up (`setup`). One with a seller but no contract,
    its client or contract set up later, is welcomed and sent to make its first contract. Either
    page has a card for each seller whose joining mid-year wizard has required steps not done, and
    the taxes due of the sellers whose taxes are kept here.
    """
    if not request.user.sellers.exists():  # ty: ignore[missing-attribute]
        return redirect("setup")

    today = today_in_poland()
    joining_due = dashboard.joining_due(request.user)
    taxes = dashboard.taxes_due(request.user, today)
    if not request.user.contracts.exists():  # ty: ignore[missing-attribute]
        invoicing = request.user.sellers.filter(invoicing_enabled=True).exists()  # ty: ignore[missing-attribute]
        return render(
            request,
            "wad/welcome.html",
            {"invoicing": invoicing, "joining_due": joining_due, "today": today, "taxes": taxes},
        )

    month_over = _latest_month_over()
    waiting_links = [link for addon in addons.installed() for link in addon.waiting_links(request.user)]

    return render(
        request,
        "wad/dashboard.html",
        {
            "today": today,
            "month_over": month_over,
            "cards": dashboard.cards(request.user, today, month_over),
            "waiting": dashboard.waiting_for_payment(request.user, today),
            "waiting_links": waiting_links,
            "taxes": taxes,
            "joining_due": joining_due,
            "demo_seller": _demo_seller(request.user) if settings.DEMO else None,
        },
    )


def _demo_seller(user: User) -> Seller | None:
    """The seller a demo account's sample contract sends as now, which a token from KSeF's test
    environment is generated for. The sample contract is the one the seed invoiced, before
    anything the visitor drew up."""
    first = Invoice.objects.filter(user=user).select_related("contract__seller").order_by("created_at").first()

    return first.contract.seller if first is not None else None


@require_GET
@login_not_required
def health(request: HttpRequest) -> HttpResponse:  # noqa: ARG001
    """What a health check asks for, to know that a release has booted.

    It answers only once the database does, which no page a visitor without a session gets
    touches: a release that boots but cannot read its tables fails here.
    """
    Contract.objects.exists()

    return HttpResponse("ok", content_type="text/plain")


@require_GET
@login_not_required
def guide_view(request: HttpRequest, name: str = "") -> HttpResponse:
    """A chapter of the user guide: the first at /guide/, any other at /guide/<name>/.

    Public, so a hint's link opens it for anyone.
    """
    chapter = guide.chapter_named(name) if name else guide.CHAPTERS[0]
    if chapter is None:
        raise Http404

    page = guide.render(chapter, request_origin(request))
    chapters = [{"title": each.title, "url": each.url, "current": each == chapter} for each in guide.CHAPTERS]

    # The same page for anyone, so drawn without the sidebar even once logged in: the chapters
    # take its place down the side.
    return render(
        request,
        "wad/guide.html",
        {
            "chapter": chapter,
            "chapters": chapters,
            "html": page.html,
            "sections": page.sections,
            "nav_sections": [],
        },
    )


@require_GET
@login_not_required
def glossary_view(request: HttpRequest) -> HttpResponse:
    """The glossary, public as the guide is, so the footer leads anyone to it."""
    page = guide.render_glossary()

    return render(request, "wad/glossary.html", {"html": page.html, "sections": page.sections, "nav_sections": []})


@require_safe
@login_not_required
def export_format_view(request: HttpRequest) -> HttpResponse:
    """What an account's export holds, public as the guide is, with what each add-on says of its part."""
    installed = addons.installed()

    return render(
        request,
        "wad/export_format.html",
        {
            "addon_formats": [addon.export_format for addon in installed if addon.export_format],
            "addon_user_keys": [addon.export_user_keys for addon in installed if addon.export_user_keys],
            "addon_user_formats": [addon.export_user_format for addon in installed if addon.export_user_format],
            "nav_sections": [],
        },
    )


def _public_pages() -> list[str]:
    """The addresses of the pages for anyone beside the guide, which a search engine may read, the
    add-ons' last."""
    added = [name for addon in addons.installed() for name in addon.public_pages]

    return [reverse(name) for name in ("glossary", "export_format", *added)]


@require_GET
@login_not_required
def robots_txt(request: HttpRequest) -> HttpResponse:
    """What a search engine may read of the application: only the guide and its other pages for anyone,
    listed in its sitemap, and the static files they are drawn with. Nothing of the demo, whose guide
    is the application's."""
    if settings.DEMO:
        return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain")

    allowed = "".join(f"Allow: {path}\n" for path in ("/guide/", *_public_pages(), settings.STATIC_URL))

    return HttpResponse(
        f"User-agent: *\n{allowed}Disallow: /\nSitemap: {request_origin(request)}/sitemap.xml\n",
        content_type="text/plain",
    )


@require_GET
@login_not_required
def sitemap_xml(request: HttpRequest) -> HttpResponse:
    """The guide's chapters and the other pages for anyone at the instance's addresses. None on the
    demo."""
    if settings.DEMO:
        raise Http404

    paths = [*(chapter.url for chapter in guide.CHAPTERS), *_public_pages()]
    origin = request_origin(request)
    addresses = "".join(f"<url><loc>{origin}{path}</loc></url>" for path in paths)

    return HttpResponse(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{addresses}</urlset>\n',
        content_type="application/xml",
    )


@login_not_required
def calendar_feed(request: HttpRequest, token: str) -> HttpResponse:
    cal_token = get_object_or_404(CalendarToken, token_hash=hash_token(token))
    ics_content = export_user_calendar(
        cal_token.user,
        request.build_absolute_uri("/"),
        time_off=cal_token.includes_time_off,
        deadlines=cal_token.includes_deadlines,
    )
    return HttpResponse(ics_content, content_type="text/calendar; charset=utf-8")


@require_GET
def notifications_view(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The bell's list, which the header loads once its page is drawn (`notifications.current`), the
    lines not seen yet marked, and their count for the bell's badge."""
    found = notifications.current(request.user, today_in_poland())

    return render(
        request,
        "wad/_notifications.html",
        {
            "notifications": found,
            "unread": notifications.unread(request.user, found),
            "badge": True,
        },
    )


@require_POST
def notifications_seen(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Mark the lines the bell showed as seen, as its first press on a page does, and answer the
    bell's badge, counting what is still new.

    The list posts, for each line it was drawn with (`key`), its keys parted by spaces
    (`Notification.keys`), so a line that came due since the page loaded stays new, as does an
    invoice a line did not count yet. Only those the account has now are marked: a key is never taken
    on the caller's word alone.
    """
    shown = {key for line in request.POST.getlist("key") for key in line.split()}
    found = notifications.current(request.user, today_in_poland())
    notifications.mark_seen(request.user, shown & notifications.keys_of(found), now_in_poland())

    return render(
        request,
        "wad/_notifications_badge.html",
        {"bell": "notifications", "oob": True, "unread": notifications.unread(request.user, found)},
    )


@require_GET
def settings_view(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The account's own settings: how it logs in, the AI assistants connected to it, its API tokens,
    and its calendar subscription."""
    return _settings_page(request)


@require_POST
@never_cache
@accounts.confirmation_required
def api_token_create(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Create an API token under the name given, reading only or changing records too, and show it this once.

    Only its hash is kept, so the page this answers with is the only place the token is ever
    shown. Answered here rather than redirected to, which would mean keeping the token somewhere
    between the two requests, and marked so that no cache keeps it either.
    """
    name = request.POST.get("name", "").strip()
    if not name or len(name) > API_TOKEN_NAME_LENGTH:
        return _settings_page(
            request,
            errors={"api-token-name": f"Enter a name of up to {API_TOKEN_NAME_LENGTH} characters."},
            form_data=request.POST,
        )

    token = generate_api_token()
    ApiToken.objects.create(
        user=request.user, name=name, token_hash=hash_token(token), can_write=request.POST.get("can_write") == "1"
    )

    return _settings_page(request, api_token=token)


@require_POST
def api_token_delete(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    """Remove an API token, which stops it working at once."""
    _owned(request, ApiToken, pk).delete()

    return redirect("settings")


@require_POST
def assistant_disconnect(request: AuthenticatedHttpRequest, grant: str) -> HttpResponse:
    """Disconnect an AI assistant that was connected by logging in, which stops working at once."""
    if not oauth.disconnect(request.user, grant):
        raise Http404

    feedback.toast(request, "Assistant disconnected.")

    return redirect("settings")


@require_GET
def account_export(request: AuthenticatedHttpRequest) -> HttpResponse | FileResponse:
    """Hand over everything the account holds as one zip (wad/export.py).

    Built in the request: every invoice is rendered one after another, each taking its turn
    at the renderer with whatever else is printing, so it takes a while but no more memory
    than one render does. It is sent from the temporary file it was written to. An invoice takes
    about a sixth of a second: 120 took 20 seconds and left the worker under 200 MB.

    One at a time per account (`export._exporting` says why), which a second asked for
    meanwhile is told.
    """
    try:
        archive = export.archive(request.user)
    except export.InProgressError:
        return feedback.refuse(
            request, "Not exported: an export is already being made. It downloads when ready.", "settings"
        )
    except RenderError:
        logger.exception("No export could be produced for user %s", request.user.pk)
        return feedback.refuse(request, f"Not exported {_render_failed()}", "settings")

    return FileResponse(archive, as_attachment=True, filename=f"workanotherday_{today_in_poland():%Y-%m-%d}.zip")


@require_POST
@accounts.confirmation_required
def account_delete(request: HttpRequest) -> HttpResponse:
    """Delete the account and everything it holds, then log out, landing on the login page with
    a toast that says so.

    Asked twice. The page's question is the browser's, which a post made without it would
    skip, so the account's address has to be typed in as well, and the server checks that. The
    address is on the page, so the password or the second factor says it is the account holder.

    An HttpRequest, as logging out makes its user anonymous; the user is the one logged in until then.
    """
    user = cast("User", request.user)
    if not _typed_address_is(request, user.email):
        return feedback.refuse(
            request, "Not deleted: type the address you log in with to delete the account.", "settings"
        )

    try:
        accounts.delete_account(user)
    except accounts.InFlightError as error:
        return feedback.refuse(
            request, f"Not deleted: {error}. Open it to check its status, then try again.", "settings"
        )

    logout(request)
    feedback.toast(request, "Account deleted.")

    return redirect("account_login")


def _typed_address_is(request: HttpRequest, email: str) -> bool:
    """Whether the address typed into an account's deletion dialog is `email`.

    Compared lowercased, around spaces, as the dialog compares it: case folding would take
    "strasse" for "straße", another domain.
    """
    typed = request.POST.get("email", "").strip()

    return bool(typed) and typed.lower() == email.lower()


# The kinds of date the calendar feed carries, by what Settings posts for each: the field saying
# whether it does, and the switch's label.
CALENDAR_KINDS = {
    "time_off": ("includes_time_off", "Days off"),
    "deadlines": ("includes_deadlines", "Tax dates"),
}


# The application's own kinds of reminder email, by the field saying whether the account gets it,
# which Settings posts. The add-ons send others (`addons.email_kinds_for`).
EMAIL_REMINDER_KINDS = {
    "tax_dates": EmailKind("Tax dates", "Tax dates: 5 days before."),
    "overdue_invoices": EmailKind("Overdue invoices", "Overdue invoices: the day after the due date."),
}


def _email_kinds(request: AuthenticatedHttpRequest) -> dict[str, EmailKind]:
    """The kinds of reminder email the user chooses between, by key: the add-ons' after the
    application's own."""
    return addons.joined(EMAIL_REMINDER_KINDS, [addons.email_kinds_for(request.user)])


def _email_reminders(choice: EmailReminders, kinds: dict[str, EmailKind]) -> list[tuple[str, EmailKind, bool, str]]:
    """Settings' rows of the kinds of reminder email: each kind's key, the kind, whether the account gets
    it, and the reason it can't be chosen, under the last of the kinds in a row that share it."""
    # The reason of the kind after each, none after the last.
    following = [*(kind.reason for kind in kinds.values()), ""][1:]

    return [
        (key, kind, _gets(choice, key), "" if kind.reason == after else kind.reason)
        for (key, kind), after in zip(kinds.items(), following, strict=True)
    ]


def _gets(choice: EmailReminders, kind: str) -> bool:
    """Whether the account gets a kind of reminder email, the application's own or an add-on's."""
    return getattr(choice, kind) if kind in EMAIL_REMINDER_KINDS else choice.gets(kind)


def _reminders_offered() -> bool:
    """Whether this instance emails reminders (wad.notifications.send_reminders): not the demo,
    and not one without mail."""
    return not settings.DEMO and mail_available()


# What Settings asks before removing the account's only authenticator app or security key.
TWO_FACTOR_TURNS_OFF = "Logging in will take only your password. Your recovery codes are removed too."


def _settings_page(
    request: AuthenticatedHttpRequest,
    *,
    api_token: str = "",
    calendar_token: str = "",
    errors: dict[str, str] | None = None,
    form_data: QueryDict | None = None,
) -> HttpResponse:
    cal_token = CalendarToken.objects.filter(user=request.user).first()
    calendar_url = (
        request.build_absolute_uri(reverse("calendar_feed", kwargs={"token": calendar_token})) if calendar_token else ""
    )
    authenticators = list(Authenticator.objects.filter(user=request.user).order_by("created_at", "pk"))
    app = next((found for found in authenticators if found.type == Authenticator.Type.TOTP), None)
    security_keys = [found for found in authenticators if found.type == Authenticator.Type.WEBAUTHN]
    recovery_codes = next((found for found in authenticators if found.type == Authenticator.Type.RECOVERY_CODES), None)
    # The app or the key that is the account's only one turns two-factor authentication off as it
    # goes, and a staff account keeps it.
    last_factor = len(security_keys) + (app is not None) == 1
    reminders = (
        (EmailReminders.objects.filter(user=request.user).first() or EmailReminders()) if _reminders_offered() else None
    )
    email_kinds = _email_kinds(request) if reminders else {}

    return render(
        request,
        "wad/settings.html",
        {
            "calendar_url": calendar_url,
            "calendar_token": cal_token,
            "calendar_kinds": [
                (kind, label, getattr(cal_token, field)) for kind, (field, label) in CALENDAR_KINDS.items()
            ]
            if cal_token
            else [],
            "email_reminders": _email_reminders(reminders, email_kinds) if reminders else [],
            "email_reminders_sent": " ".join(kind.sent for kind in email_kinds.values() if kind.sent),
            "assistants": oauth.connections(request.user),
            "api_tokens": ApiToken.objects.filter(user=request.user).order_by("-created_at", "-pk"),
            "api_token": api_token,
            "errors": errors,
            "api_token_name_length": API_TOKEN_NAME_LENGTH,
            "mcp_url": request.build_absolute_uri(reverse("mcp")),
            "authenticator_app": app,
            "security_keys": security_keys,
            "removal_text": TWO_FACTOR_TURNS_OFF if last_factor else "",
            "staff_keeps_factor": accounts.STAFF_KEEPS_FACTOR if last_factor and request.user.is_staff else "",
            "recovery_codes_left": len(recovery_codes.wrap().get_unused_codes()) if recovery_codes else 0,
            "recovery_codes_total": mfa_settings.RECOVERY_CODE_COUNT,
            "today": today_in_poland(),
            "form_data": form_data,
            "addon_cards": [card for addon in addons.installed() for card in addon.settings_cards(request)],
        },
    )


@require_POST
@never_cache
@accounts.confirmation_required
def create_calendar_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Create the calendar URL and show it this once, as `api_token_create` shows an API token:
    only the token's hash is kept. With one created meanwhile, from another tab, there is nothing
    to show."""
    if CalendarToken.objects.filter(user=request.user).exists():
        return redirect("settings")

    token = generate_calendar_token()
    CalendarToken.objects.create(user=request.user, token_hash=hash_token(token))

    return _settings_page(request, calendar_token=token)


@require_POST
def save_calendar_contents(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Choose whether the subscription URL carries one of its two kinds of date, saved as its switch
    changes.

    One kind at a time, the one whose switch changed, so a change to the other made meanwhile,
    from this page or another left open, stands. An unticked checkbox is not submitted at all,
    so a kind without `carried` is one to leave out. Settings sends it through htmx and is
    answered with the line under the switches, worked out from both as saved; a form sent
    without htmx goes back to Settings. With the address removed meanwhile, from another tab,
    there is nothing to save it on, which is said rather than taken as saved.
    """
    kind = CALENDAR_KINDS.get(request.POST.get("kind", ""))
    if kind is None:
        return feedback.refused_change("Not saved. Try again.", status=400)

    field, _ = kind
    if not CalendarToken.objects.filter(user=request.user).update(**{field: "carried" in request.POST}):
        return feedback.refused_change("Not saved: the calendar address was removed.")

    if not request.headers.get("HX-Request"):
        return redirect("settings")

    return render(
        request,
        "wad/_feed_empty.html",
        {"calendar_token": CalendarToken.objects.filter(user=request.user).first()},
    )


@require_POST
def save_email_reminders(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Choose whether the account gets one kind of reminder email, saved as its checkbox changes.

    One kind at a time, as the calendar's switches are saved, in one upsert writing that kind
    alone, so the others stand whoever saved them meanwhile; an account with no choice saved yet
    gets every kind. Only the kinds offered (`_email_kinds`), and not one that can't be chosen now
    (`EmailKind.reason`), which Settings shows disabled. An unticked checkbox is not submitted, so a
    kind without `on` is one turned off. Settings sends it through htmx and needs
    nothing back; a form sent without htmx goes back to Settings. Not offered, and so not saved,
    where no reminder is emailed.
    """
    if not _reminders_offered():
        raise Http404

    kind = request.POST.get("kind", "")
    offered = _email_kinds(request).get(kind)
    if offered is None:
        return feedback.refused_change("Not saved. Try again.", status=400)

    if offered.reason:
        return feedback.refused_change(f"Not saved. {offered.reason}", status=400)

    if kind not in EMAIL_REMINDER_KINDS:
        _save_addon_kind(request.user, kind, on="on" in request.POST)
    else:
        EmailReminders.objects.bulk_create(
            [EmailReminders(user=request.user, **{kind: "on" in request.POST})],
            update_conflicts=True,
            unique_fields=["user"],
            update_fields=[kind],
        )

    if not request.headers.get("HX-Request"):
        return redirect("settings")

    return HttpResponse(status=204)


def _save_addon_kind(user: User, kind: str, *, on: bool) -> None:
    """Turn one of the add-ons' kinds of reminder email on or off, in a transaction, which takes
    SQLite's write lock as it starts, so the list read is the list changed."""
    with transaction.atomic():
        choice, _ = EmailReminders.objects.get_or_create(user=user)
        others = [each for each in choice.addon_kinds_off if each != kind]
        choice.addon_kinds_off = others if on else [*others, kind]
        choice.save(update_fields=["addon_kinds_off"])


@require_POST
@never_cache
@accounts.confirmation_required
def reset_calendar_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Issue a new URL and show it this once, as `create_calendar_token` does, leaving what it
    carries as it was: the choice is about the calendar rather than about the credential that
    reaches it. With the subscription removed meanwhile, there is nothing to give a new URL to."""
    token = generate_calendar_token()
    if not CalendarToken.objects.filter(user=request.user).update(token_hash=hash_token(token)):
        return redirect("settings")

    return _settings_page(request, calendar_token=token)


@require_POST
def remove_calendar_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """End the subscription: its URL stops answering, and what it carried goes with it, so one
    created afterwards starts from the defaults."""
    CalendarToken.objects.filter(user=request.user).delete()

    return redirect("settings")


def contract_list(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Every contract: those running now, by name as the sidebar lists them, then those starting
    later, soonest first, then the ended ones, most recent first."""
    today = today_in_poland()
    contracts = list(
        Contract.objects.filter(user=request.user).select_related("seller", "buyer").prefetch_related("time_off")
    )
    running = sorted((c for c in contracts if c.start_date <= today <= c.end_date), key=lambda c: c.name)
    later = sorted((c for c in contracts if c.start_date > today), key=lambda c: c.start_date)
    ended = sorted((c for c in contracts if c.end_date < today), key=lambda c: c.end_date, reverse=True)

    # An ended contract has no days off left to show.
    for contract in [*running, *later]:
        contract.days_off = _days_off(contract, max(today, contract.start_date).year)  # ty: ignore[missing-attribute]

    return render(
        request,
        "wad/contracts.html",
        {
            "contracts": contracts,
            "running": running,
            "later": later,
            "ended": ended,
            # One seller's name on every row says nothing, so the column is there only for more.
            "sellers_shown": len({contract.seller_id for contract in contracts}) > 1,
            # A rate is a day's but for a contract in hours, so the column says which only then.
            "hours_shown": any(contract.tracked_in_hours for contract in contracts),
        },
    )


class DaysOff(NamedTuple):
    """The days off a contract's cap leaves in a year, and how many of them are not booked yet."""

    left: float
    budget: int


def _days_off(contract: Contract, year: int) -> DaysOff | None:
    """The days off left in one year of the contract's term.

    Nothing for a contract in hours, which books no days off, or one with no cap to count them
    against. Counted from the contract's time off alone, as the calendar's bar is: what is left
    does not depend on holidays. A cap above the year's weekdays leaves no days off, not fewer
    than none.
    """
    if contract.tracked_in_hours or contract.max_working_days is None:
        return None

    stats = year_stats(contract, year, list(contract.time_off.all()), [], [])
    if stats["budget"] is None or stats["budget_remaining"] is None:
        return None

    return DaysOff(left=max(stats["budget_remaining"], 0), budget=max(stats["budget"], 0))


def contract_create(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The form that makes a contract, choosing its seller and buyer or adding them in a dialog.

    An account with no seller yet sets up first (`setup`), which makes its seller, and its first
    client and contract with it.
    """
    if not request.user.sellers.exists():  # ty: ignore[missing-attribute]
        return redirect("setup")

    if request.method != "POST":
        return render(request, "wad/contract_form.html", _contract_form_options(request, None, submitted=False))

    seller, buyer = _contract_parties(request)
    errors = _validate_contract_form(request.POST, None, seller, buyer)
    if errors:
        return render(
            request,
            "wad/contract_form.html",
            {
                "errors": errors,
                "form_data": request.POST,
                **_contract_form_options(request, None, submitted=True),
            },
        )

    contract = Contract.objects.create(
        user=request.user,
        name=request.POST["name"],
        **_contract_dates(request.POST),
        **_contract_time_fields(request, None),
        **_contract_party_fields(request, seller, buyer),
        **_contract_rate_fields(request, seller, made_for=buyer),
        **_contract_tax_fields(request, seller),
        **_contract_message_fields(request, seller),
    )

    return _created(request, contract)


# How many PDFs of contracts one account may have read in an hour (`throttle.exceeded`).
CONTRACT_READS = 20


@require_POST
def contract_read(request: AuthenticatedHttpRequest) -> JsonResponse:
    """What the contract's PDF posted fills in the forms that make a contract with, and what to say of
    it. Nothing is stored. Not found where no add-on reads contracts for the account, whose forms then
    offer no upload."""
    if contract_reading.reader(request.user) is None:
        raise Http404

    pdf, refusal = _pdf_sent(request)
    if pdf is None:
        return JsonResponse({"errors": {"file": refusal or purchases.NOT_PDF}})

    if throttle.exceeded(request, "contract_read", CONTRACT_READS, user=request.user):
        return JsonResponse(dataclasses.asdict(contract_reading.Reading({}, [TOO_MANY_READS])), status=429)

    _, content = pdf

    reading = contract_reading.read(request.user, content)
    refused = _refused_contract_fields(reading.fields)
    kept = dataclasses.replace(
        reading,
        fields={name: value for name, value in reading.fields.items() if name not in refused},
        sources={name: words for name, words in reading.sources.items() if name not in refused},
    )

    return JsonResponse(dataclasses.asdict(kept))


def _refused_contract_fields(fields: dict[str, str]) -> set[str]:
    """The fields read from a contract that the forms would refuse, by the forms' own checks. Those name
    fields the contract doesn't state too, such as a missing end date."""
    unit = fields.get("unit", "")
    post_data = QueryDict(mutable=True)
    post_data.update(fields)
    refused = {*_term_errors(post_data), *_cap_errors(post_data, unit), *_rate_errors(post_data, unit)}

    hours = fields.get("working_hours_per_day")
    if hours is not None and not 1 <= int(hours) <= HOURS_IN_A_DAY:
        refused.add("working_hours_per_day")

    buyer_errors = parties.validate(_prefixed(post_data, "buyer-"), is_seller=False)
    refused.update(f"buyer-{name}" for name in buyer_errors)

    return refused


def _contract_dates(post_data: QueryDict) -> dict[str, datetime.date]:
    """The term a contract form states. Validated before this is reached.

    Parsed rather than handed over as text, so the contract returned here holds dates like one
    read back from the database does, and code given either behaves the same.
    """
    return {
        "start_date": datetime.date.fromisoformat(str(post_data.get("start_date", "")).strip()),
        "end_date": datetime.date.fromisoformat(str(post_data.get("end_date", "")).strip()),
    }


def _created(request: AuthenticatedHttpRequest, contract: Contract) -> HttpResponse:
    """Open a contract just made on its first tab, which says what to do there first."""
    feedback.notice(request, "Contract created.")
    _warn_of_buyer(request, contract)

    return redirect("calendar", pk=contract.pk)


def _warn_of_buyer(request: AuthenticatedHttpRequest, contract: Contract) -> None:
    """Say, as a contract invoiced here is saved, what its buyer means for its invoices: before its first
    month is over, rather than when it is invoiced.

    Where they can't be issued here, as those to a private person, that. A seller whose taxes are kept
    here is told to add the invoices issued elsewhere to the register, where its taxes read them
    (`entries.typed_in`).

    Where the buyer is in Poland, what no form asks: whether the services are ones the VAT exemption leaves
    out (art. 113 ust. 13 pkt 2 of the VAT act), and whether the seller worked for the buyer as an employee,
    which can cost ryczałt (art. 8 ust. 2 of the ryczałt act) and the ZUS reliefs (art. 18 ust. 1 of the Prawo
    przedsiębiorców, art. 18a of the social insurance act)."""
    if not contract.invoicing_enabled:
        return

    seller = contract.seller
    construction = CONSTRUCTION_REFUSAL if contract.has_taxed_construction(contract.end_date) else ""
    if refusal := sale_refusal(contract) or construction:
        add = " Issue them elsewhere, then add each on the Register tab." if seller.keeps_taxes else ""
        feedback.warn(request, f"{refusal}{add}")

    if not contract.domestic or contract.to_private_person:
        return

    if seller.vat_registered_from is None:
        feedback.warn(request, _exemption_note())

    if seller.on_ryczalt:
        feedback.warn(
            request,
            format_html(
                "If you did the same work for this client as an employee this year or last, you may lose "
                "ryczałt and the ZUS reliefs. " + GUIDE_LINK,
                f"{reverse('guide_chapter', args=['starting-a-jdg'])}#ryczalt",
            ),
        )


GUIDE_LINK = '<a href="{}" class="link">More in the guide</a>'
# The ryczałt rates of legal and advisory services, beside others: 17% and 15% (`models.RYCZALT_RATES`).
ADVISORY_RATES = (decimal.Decimal(17), decimal.Decimal(15))


def _exemption_note() -> str:
    """Which services the VAT exemption leaves out (art. 113 ust. 13 pkt 2 of the VAT act)."""
    return format_html(
        "If your services are legal or advisory (doradztwo), you can't be VAT-exempt. " + GUIDE_LINK,
        f"{reverse('guide_chapter', args=['starting-a-jdg'])}#vat-exempt",
    )


def _draft_exemption_note(record: Invoice) -> str:
    """`_exemption_note` on a draft it may be true of, until the contract has an exempt invoice issued. The
    contract says it only as it is saved, not where its buyer moved to Poland since."""
    if (
        record.state != Invoice.State.DRAFT
        or record.is_correction
        or record.vat_treatment != VatTreatment.EXEMPT
        or record.ryczalt_rate not in ADVISORY_RATES
    ):
        return ""

    issued = record.contract.invoices.filter(vat_treatment=VatTreatment.EXEMPT, state__in=Invoice.ISSUED_STATES)

    return "" if issued.exists() else _exemption_note()


# The setup wizard's steps in order, by the name its pages give as their step (wad/setup.html).
# Taxes is asked of a Polish JDG that invoices, and About you and ZUS of one keeping its taxes here.
SETUP_STEPS = (
    ("business", "Business"),
    ("invoicing", "Invoicing"),
    ("taxes", "Taxes"),
    ("about-you", "About you"),
    ("zus", "ZUS"),
    ("client", "Client"),
    ("contract", "Contract"),
    ("check", "Check"),
)
# What its Check sums up of each step: the step, its title, each row as what the script fills it
# from (a field's name, or a row it works out) and its label, and for a step that can be set up
# later, what it is needed for.
SETUP_SUMMARY = (
    (
        "business",
        "Business",
        (
            ("name", "Name"),
            ("country", "Country"),
            ("nip", "NIP"),
            ("jdg", "JDG"),
            ("regon", "REGON"),
            ("owner", "Your name"),
            ("address", "Address"),
            ("started", "Started"),
            ("status", "Status"),
            ("tax_ids", "Other tax numbers"),
        ),
        "",
    ),
    ("invoicing", "Invoicing", (("invoicing", "Invoicing"), ("email", "Email"), ("ksef_token", "KSeF token")), ""),
    ("taxes", "Taxes", (("taxes", "Taxes"), ("tax_form", "Tax form"), ("first_month", "First month")), ""),
    (
        "about-you",
        "About you",
        (
            ("date_of_birth", "Date of birth"),
            ("pesel", "PESEL"),
            ("home", "Home address"),
            ("kod_urzedu", "Tax office"),
        ),
        "Needed for your DRA and tax returns.",
    ),
    (
        "zus",
        "ZUS",
        (
            ("short_name", "Nazwa skrócona"),
            ("zus_account", "ZUS account"),
            ("reliefs", "Reliefs"),
            ("chorobowe", "Chorobowe"),
            ("insured_elsewhere", "Also insured through"),
        ),
        "Needed for your składki and DRA.",
    ),
    (
        "client",
        "Client",
        (
            ("buyer-name", "Name"),
            ("buyer-country", "Country"),
            ("buyer-address", "Address"),
            ("buyer-type", "Type"),
            ("buyer-tax_id", "Tax number"),
            ("buyer-email", "Email for invoices"),
        ),
        "Needed for a contract.",
    ),
    (
        "contract",
        "Contract",
        (
            ("term", "Term"),
            ("untracked", "Time"),
            ("cap", "Limit"),
            ("rate", "Rate"),
            ("untracked_currency", "Currency"),
            ("ryczalt_rate", "Ryczałt rate"),
        ),
        "Needed for the calendar and invoices.",
    ),
)

# The seller's fields the wizard asks for, by where it asks for them: of every business, of a
# Polish one or of one abroad, of one that invoices and of a Polish one that does, of a Polish JDG
# on Business, on Taxes, and on the two steps that can be set up later while the taxes are kept
# here. Its answers of Yes or No send "1" for Yes.
SETUP_SELLER_FIELDS = ("name", "country", "address", "invoicing_enabled")
SETUP_POLISH_FIELDS = ("nip",)
SETUP_ABROAD_FIELDS = ("tax_ids",)
SETUP_INVOICING_FIELDS = ("email",)
SETUP_POLISH_INVOICING_FIELDS = ("ksef_token",)
SETUP_JDG_FIELDS = ("regon", "first_name", "last_name", "business_started_on", "pkd_codes", "pkd_version")
SETUP_TAXES_FIELDS = ("taxes_enabled", "tax_form", "first_month_month", "first_month_year")
SETUP_TAX_STEP_FIELDS = {
    "about-you": ("date_of_birth", "pesel", *parties.RESIDENCE_FIELDS, "kod_urzedu"),
    "zus": (
        "short_name",
        "zus_account",
        "ulga_na_start",
        "preferential_contributions",
        "chorobowe",
        "insured_elsewhere",
        "insured_elsewhere_from",
        "insured_elsewhere_until",
    ),
}


@never_cache
def setup(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The setup wizard (wad/setup.html): a new account's business, its first client and the
    contract with them, in one form saved once at Create. An account with a seller has set up
    already, and goes to the dashboard instead.

    Each step is checked in the browser before the next opens. The server checks everything again,
    each party as its own form checks it and the contract as the contract form does, and a form it
    refuses comes back opening the first step holding an error. The seller's fields are named as
    its own form names them, the client's after `buyer-`, and the contract's as the contract form
    names them.

    The seller is read from what the wizard asks on the path its answers took (`_setup_seller`), so
    a field sent from a step that path leaves out is not stored. Taxes are kept only where Taxes said
    Yes for a Polish JDG, and the contract then takes its ryczałt rate.

    About you, ZUS, Client and Contract can be set up later (`later`), the client taking the
    contract with it: what a skipped step held is not sent, and is asked for afterwards, the
    seller's on its own form, the client and contract on the contract form's. ZUS set up later
    leaves the reliefs not chosen (`Seller.reliefs_chosen`), so no month states składki społeczne
    until the seller form is saved. The contract takes
    the client's name, which its Settings can change, and is invoiced as the seller invoices.
    Where the business started before the first month in Work Another Day, the page after Create
    links to the joining mid-year wizard's hub, and the Taxes step to the guide's Joining mid-year.

    A form it refuses holds the KSeF token typed in, as every other answer, so no cache keeps it.
    """
    if request.user.sellers.exists():  # ty: ignore[missing-attribute]
        return redirect("index")

    later = request.POST.getlist("later")
    today = today_in_poland()
    reader = contract_reading.reader(request.user)
    context: dict[str, object] = {
        "countries": COUNTRIES,
        "currencies": CURRENCIES,
        "country_currencies": COUNTRY_CURRENCIES,
        "weekdays": contract_page.weekdays_this_year(today),
        # The year Check leaves out of a date in it, today's here rather than the browser's.
        "this_year": today.year,
        "ceidg_lookup": ceidg.available(),
        # The status the last lookup found, shown again on a form the server refused.
        "ceidg_status_label": next(
            (
                label
                for status, label in CEIDG_STATUSES.items()
                if status.name.lower() == request.POST.get("ceidg_status")
            ),
            "",
        ),
        "ksef_app_url": KSEF_APPS[settings.KSEF_ENVIRONMENT],
        # What the wizard says of who reads a contract's PDF, empty where nothing does.
        "reader_note": reader.note if reader else "",
        "steps": SETUP_STEPS,
        "summary": SETUP_SUMMARY,
        "later": later,
        # The tax steps' fields, as the seller form offers them.
        "tax_offices": TAX_OFFICES,
        "voivodeships": VOIVODESHIPS.values(),
        "insured_elsewhere_choices": InsuredElsewhere.choices,
        "month_names": MONTH_NAMES,
        "first_month": _first_month_shown(None),
        "ryczalt_rates": ryczalt_rates(),
        "selected_ryczalt_rate": request.POST.get("ryczalt_rate", str(RYCZALT_RATE)),
    }
    if request.method != "POST":
        return render(request, "wad/setup.html", context)

    seller_data = _setup_seller(request.POST, later)
    seller = Seller(user=request.user, **parties.seller_fields(seller_data))
    # ZUS set up later sends no reliefs, which are then not an answer but a question still open.
    if seller.taxes_enabled and "zus" in later:
        seller.reliefs_chosen = False
    errors = parties.validate(seller_data, is_seller=True, address_and_nip=True)

    buyer = None
    buyer_data = _prefixed(request.POST, "buyer-")
    if "client" not in later:
        buyer = Buyer(user=request.user, **parties.buyer_fields(buyer_data))
        errors |= {f"buyer-{field}": text for field, text in parties.validate(buyer_data, is_seller=False).items()}

    with_contract = buyer is not None and "contract" not in later
    if with_contract:
        contract_data = request.POST.copy()
        contract_data["name"] = buyer_data.get("name", "")
        # The contract's name is the client's, said under the client's name where it is missing.
        errors |= {
            field: text
            for field, text in _validate_contract_form(contract_data, None, seller, buyer).items()
            if field != "name"
        }

    if errors:
        return render(request, "wad/setup.html", {**context, "errors": errors, "form_data": request.POST})

    refused = _ready_to_save(request, seller, seller_data)
    if refused is not None:
        return refused

    # A buyer is never refused: whatever VIES answers is kept.
    if buyer is not None:
        _ready_to_save(request, buyer, buyer_data)

    contract = None
    with transaction.atomic():
        # Checked again in the transaction, which holds the write lock: a second tab sending the
        # wizard meanwhile has set up already, and would otherwise make a second seller.
        if request.user.sellers.exists():  # ty: ignore[missing-attribute]
            return redirect("index")

        seller.save()
        if buyer is not None:
            buyer.save()
        if buyer is not None and with_contract:
            contract = Contract.objects.create(
                user=request.user,
                # A client's name may be longer than a contract's, which the wizard has no field for.
                name=buyer.name[: lengths.longest(Contract, "name")],
                seller=seller,
                buyer=buyer,
                invoicing_enabled=_contract_invoiced(request.POST, seller),
                email_invoices=True,
                **_contract_dates(request.POST),
                **_contract_time_fields(request, None),
                **_contract_rate_fields(request, seller, made_for=buyer),
                **_contract_tax_fields(request, seller),
            )

    response = redirect("index") if contract is None else _created(request, contract)
    started = seller.business_started_on
    if started is not None and joining.applies(seller):
        feedback.warn(
            request,
            format_html(
                'Your business started in {}. <a href="{}" class="link">Bring over your earlier records</a>.',
                f"{started:%B %Y}",
                reverse(joining.HUB, kwargs={"pk": seller.pk}),
            ),
        )

    return response


def _setup_seller(post_data: QueryDict, later: list[str]) -> QueryDict:
    """The seller the setup wizard sent, as its own form would send it: only the fields the wizard
    asks for on the path its answers took, so a field from a step that path leaves out is neither
    checked nor stored, whatever was sent.

    A Polish business is asked its NIP and KSeF token, one abroad its other tax numbers. A JDG
    (the `jdg` answer, not stored) is asked on Business who it is and when it started, and on Taxes
    whether its taxes are kept here, which only a JDG that invoices is asked. Only then do Taxes,
    About you and ZUS count, the last two unless set up later. What issuing invoices needs (the
    email, a Polish business's KSeF token) counts only while it invoices. A field sent empty is left
    out, as one not sent is: a new seller has nothing stored to keep, and the wizard's answers of Yes
    or No (taxes, chorobowe) send No as nothing and Yes as "1", the only value read as Yes.
    """
    country = str(post_data.get("country", "")).strip().upper()
    polish = country == POLAND
    jdg = polish and post_data.get("jdg") == "yes"
    invoicing = bool(post_data.get("invoicing_enabled"))
    taxes = jdg and invoicing and post_data.get("taxes_enabled") == "1"

    names = [*SETUP_SELLER_FIELDS, *(SETUP_POLISH_FIELDS if polish else SETUP_ABROAD_FIELDS)]
    if invoicing:
        names += SETUP_INVOICING_FIELDS
    if invoicing and polish:
        names += SETUP_POLISH_INVOICING_FIELDS
    if jdg:
        names += SETUP_JDG_FIELDS
    if taxes:
        names += SETUP_TAXES_FIELDS
        for step, fields in SETUP_TAX_STEP_FIELDS.items():
            if step not in later:
                names += fields

    seller = QueryDict(mutable=True)
    for name in names:
        value = post_data.get(name, "")
        if value and (name != "chorobowe" or value == "1"):
            seller[name] = value

    return seller


@require_GET
def setup_reliefs(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The months the ZUS reliefs ticked come to from the start date sent, as the setup wizard's ZUS
    step lists them under its questions while they and the start date change, so the arithmetic
    is `contributions`' alone. Nothing is saved; nothing is listed without a start date the seller
    would take (`parties.started_on`)."""
    seller = Seller(
        business_started_on=parties.started_on(request.GET.get("business_started_on")),
        ulga_na_start="ulga_na_start" in request.GET,
        preferential_contributions="preferential_contributions" in request.GET,
    )

    return render(request, "wad/_reliefs.html", {"reliefs": _reliefs(seller), "alone": True})


def _reliefs(seller: Seller) -> dict[str, object] | None:
    """What a seller's elections come to, as the bar the seller form and the setup wizard draw
    (`_reliefs.html`): each period (`contributions.stretches`) as long as its months, with its
    name and months, and where today falls on it, by the day, as a percentage of its length.
    Nothing without a start date. Today is left off where the business has not started yet."""
    stretches = contributions.stretches(seller)
    if not stretches:
        return None

    today = today_in_poland()
    start = stretches[0].first
    elapsed = (today.year - start.year) * 12 + today.month - start.month
    elapsed += (today.day - 1) / calendar.monthrange(today.year, today.month)[1]

    parts = []
    lengths = []
    for stretch in stretches:
        before = (stretch.first.year - start.year) * 12 + stretch.first.month - start.month
        if stretch.last is None:
            # As far as a year, or to a little past today.
            months = max(contributions.FULL_MONTHS_SHOWN, math.ceil(elapsed - before) + 3)
            when = f"from {stretch.first:%b %Y}"
        else:
            months = (stretch.last.year - stretch.first.year) * 12 + stretch.last.month - stretch.first.month + 1
            first = f"{stretch.first:%b}" if stretch.first.year == stretch.last.year else f"{stretch.first:%b %Y}"
            when = f"{first} to {stretch.last:%b %Y}"
        parts.append({"kind": stretch.regime.value, "name": stretch.regime.label.capitalize(), "when": when})
        lengths.append(months)

    total = sum(lengths)

    return {
        "columns": " ".join(f"{months}fr" for months in lengths),
        "parts": parts,
        "today": f"{100 * elapsed / total:.2f}" if elapsed >= 0 else None,
    }


def _prefixed(post_data: QueryDict, prefix: str) -> QueryDict:
    """The fields of one party in a form that asks for two, under the names the party's own form gives them."""
    fields = QueryDict(mutable=True)
    for name in post_data:
        if name.startswith(prefix):
            fields[name.removeprefix(prefix)] = str(post_data.get(name, ""))

    return fields


def contract_settings(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """A contract's third tab: its terms, as the form that sets them."""
    contract = _owned(request, Contract, pk)
    # Any invoice holds the contract, a draft included, so Delete is greyed while it has one.
    context = {
        **_contract_tabs(contract, "settings"),
        "invoice_count": contract.invoices.count(),
    }

    if request.method == "POST":
        seller, buyer = _contract_parties(request)
        # Checked and saved under the database's write lock, taken as a transaction starts, so an
        # assistant books no day off between the two in a length of day about to change.
        with transaction.atomic():
            contract.refresh_from_db()
            errors = _validate_contract_form(request.POST, contract, seller, buyer)
            if not errors:
                _save_contract_form(request, contract, seller, buyer)
        if errors:
            return render(
                request,
                "wad/contract_form.html",
                {
                    **context,
                    "errors": errors,
                    "form_data": request.POST,
                    **_contract_form_options(request, contract, submitted=True),
                },
            )

        feedback.toast(request, "Contract saved.")
        _warn_of_buyer(request, contract)

        return redirect("calendar", pk=contract.pk)

    return render(
        request,
        "wad/contract_form.html",
        {**context, **_contract_form_options(request, contract, submitted=False)},
    )


def _save_contract_form(
    request: AuthenticatedHttpRequest, contract: Contract, seller: Seller | None, buyer: Buyer | None
) -> None:
    """Save a contract as its form was submitted, with what that deletes outside its term
    (`timekeeping.deletes_outside_term`). Validated before this is reached."""
    unit = _submitted_unit(request.POST, contract)
    if timekeeping.deletes_outside_term(contract, unit, int(_submitted_working_hours(request.POST, contract))):
        timekeeping.outside_term(contract).delete()

    contract.name = request.POST["name"]
    fields = (
        _contract_dates(request.POST)
        | _contract_time_fields(request, contract)
        | _contract_party_fields(request, seller, buyer)
        | _contract_rate_fields(request, seller, contract)
        | _contract_tax_fields(request, seller)
        | _contract_message_fields(request, seller)
    )
    for field, value in fields.items():
        setattr(contract, field, value)
    contract.save()
    refresh_draft_rates(contract)


@require_POST
def contract_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Delete the contract and its days off.

    Asked twice, as for the account: the dialog's Delete is pressed only once the contract's name
    is typed in, and the server checks the name again, a post made without the dialog skipping it.
    """
    contract = _owned(request, Contract, pk)

    typed = request.POST.get("name", "").strip()
    if not typed or typed.casefold() != contract.name.strip().casefold():
        return feedback.refuse(
            request, "Not deleted: type the contract's name to delete it.", "contract_settings", pk=contract.pk
        )

    try:
        contract.delete()
    except ProtectedError:
        # Any invoice holds the contract: an issued one is a legal record, which outlives the
        # contract it was billed against, and a draft is deleted first.
        return feedback.refuse(
            request, f"Not deleted: {contract.name} has invoices.", "contract_settings", pk=contract.pk
        )

    feedback.toast(request, f"{contract.name} deleted.")

    return redirect("contract_list")


@require_POST
def toggle_day(request: AuthenticatedHttpRequest, pk: str, date: str, portion: str | None = None) -> HttpResponse:
    # The contract is read and its time written under the database's write lock, taken as a transaction
    # starts, so its settings can't change between the two.
    with transaction.atomic():
        contract = _owned(request, Contract, pk)

        refused = _unless_tracked_in(contract, TimeUnit.DAY)
        if refused is not None:
            return refused

        try:
            target_date = datetime.date.fromisoformat(date)
        except ValueError as e:
            raise Http404 from e

        existing = TimeOff.objects.filter(contract=contract, date=target_date).first()
        try:
            timekeeping.set_day_off(contract, target_date, _toggled(contract, existing, portion))
        except timekeeping.RefusedError:
            # A weekend or a day outside the term, which the calendar does not offer to press.
            return redirect("calendar", pk=contract.pk)

    return _days_changed(request, contract, [target_date], target_date.year)


def _toggled(contract: Contract, existing: TimeOff | None, portion: str | None) -> int | None:
    """The hours a press on a day leaves it booked off for, None for a working day.

    A portion named ("half", or any other for a whole day) books that much, or makes the day a
    working one again where it is already booked so. No portion goes round the calendar's cycle:
    a day off, then half of one, then working again.
    """
    current = existing.hours if existing else None
    whole = timekeeping.day_off_hours(contract, half=False)

    if portion is None:
        if current is None:
            return whole
        return timekeeping.day_off_hours(contract, half=True) if current == whole else None

    wanted = timekeeping.day_off_hours(contract, half=portion == "half")

    return None if current == wanted else wanted


def _unless_tracked_in(contract: Contract, unit: TimeUnit) -> HttpResponse | None:
    """A refusal for what the contract does not record (`timekeeping.ensure_tracked_in`)."""
    try:
        timekeeping.ensure_tracked_in(contract, unit)
    except timekeeping.RefusedError as error:
        return feedback.refused_change(f"Not saved: {error}")

    return None


def _contract_time_fields(request: AuthenticatedHttpRequest, contract: Contract | None) -> dict[str, object]:
    """Read how a submitted contract form tracks the contract's time. Validated before this is reached.

    Only the cap in the contract's unit is kept and the other emptied, both where its time is not
    tracked, so the cap stored is the one that applies.
    """
    unit = _submitted_unit(request.POST, contract)

    return {
        "unit": unit,
        "max_working_days": _optional_count(request.POST, "max_working_days") if unit == TimeUnit.DAY else None,
        "max_hours_per_month": _optional_count(request.POST, "max_hours_per_month") if unit == TimeUnit.HOUR else None,
        "working_hours_per_day": int(_submitted_working_hours(request.POST, contract)),
    }


def _submitted_unit(post_data: QueryDict, contract: Contract | None) -> str:
    """The unit a contract form chose.

    A form that sends none, its choice greyed once time is recorded, keeps the contract's, and a
    new contract starts in days.
    """
    unit = str(post_data.get("unit", "")).strip()
    if unit:
        return unit

    return contract.unit if contract is not None else TimeUnit.DAY


def _optional_count(post_data: QueryDict, field: str) -> int | None:
    """A cap a contract form states, None where it is left empty. Validated before this is reached."""
    count = post_data.get(field, "").strip()

    return int(count) if count else None


def _submitted_working_hours(post_data: QueryDict, contract: Contract | None) -> str:
    """The hours in a working day a contract form states.

    A form that sends none, the field greyed once a day off is booked, or hides it, the time not being
    tracked, keeps the contract's, and a new contract starts at the default.
    """
    kept = contract.working_hours_per_day if contract is not None else DEFAULT_WORKING_HOURS
    if _submitted_unit(post_data, contract) == TimeUnit.NONE:
        return str(kept)

    return str(post_data.get("working_hours_per_day") or kept)


def _holiday_dates_for_mode(contract: Contract, mode: str, year: int, days: set[datetime.date]) -> set[datetime.date]:
    """The dates among these days of a year that a bulk book or clear covers: public holidays of a
    whole country, as one region's may be a working day for the client.

    Only the countries the mode names are asked for, and only for the year as the calendar reads it
    (`holidays_in_year`), a fetch where it is not cached. Raises Http404 for a mode with no meaning,
    because doing nothing and reporting success is indistinguishable from a button that quietly
    stopped working.
    """

    def dates(country: str) -> set[datetime.date]:
        if not days:
            return set()
        return {
            holiday.date
            for holiday in holidays_in_year(contract, country, year).holidays
            if holiday.is_nationwide and holiday.date in days
        }

    match mode:
        case "home":
            return dates(contract.home_country)
        case "client":
            return dates(contract.client_country)
        case "overlap":
            return dates(contract.home_country) & dates(contract.client_country)
        case "union":
            return dates(contract.home_country) | dates(contract.client_country)
        case _:
            raise Http404


@require_POST
def bulk_book(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    contract = _owned(request, Contract, pk)

    refused = _unless_tracked_in(contract, TimeUnit.DAY)
    if refused is not None:
        return refused

    # The holidays may have to be fetched, so they are had before the write lock (`toggle_day`), and
    # what the contract takes is asked again under it.
    weekday_dates, year = _bookable_holidays(request, contract)
    with transaction.atomic():
        contract.refresh_from_db()
        refused = _unless_tracked_in(contract, TimeUnit.DAY)
        if refused is not None:
            return refused

        bookable = contract_page.bookable_in(contract, year)
        weekday_dates = [day for day in weekday_dates if day in bookable]
        TimeOff.objects.bulk_create(
            [TimeOff(contract=contract, date=d, hours=contract.working_hours_per_day) for d in weekday_dates],
            ignore_conflicts=True,
        )

    return _days_changed(request, contract, weekday_dates, year)


@require_POST
def clear_time_off(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    contract = _owned(request, Contract, pk)

    refused = _unless_tracked_in(contract, TimeUnit.DAY)
    if refused is not None:
        return refused

    weekday_dates, year = _bookable_holidays(request, contract)
    contract.time_off.filter(date__in=weekday_dates).delete()

    return _days_changed(request, contract, weekday_dates, year)


def _bookable_holidays(request: AuthenticatedHttpRequest, contract: Contract) -> tuple[list[datetime.date], int]:
    """The weekday holidays Book off and Clear days off act on, and the year they are in.

    The holidays the posted mode names, in the year of the calendar the button was pressed on,
    outside the months a sent or issued invoice bills (`contract_page.bookable_in`). The year is the one
    the page counts them in.
    """
    year = _shown_year(request, contract)
    bookable = contract_page.bookable_in(contract, year)

    return sorted(_holiday_dates_for_mode(contract, request.POST.get("mode", ""), year, bookable)), year


def export_calendar(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    contract = _owned(request, Contract, pk)

    time_off_entries = list(contract.time_off_in_term)
    ics_content = export_time_off(contract, time_off_entries)

    # Quoted and encoded by Django, because a contract name may hold the very characters
    # that delimit this header, and hand-quoting one truncates the filename at the first.
    filename = f"{contract.name.replace(' ', '_')}_time_off.ics"
    return HttpResponse(
        ics_content,
        content_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": content_disposition_header(as_attachment=True, filename=filename)},
    )


@require_POST
def log_hours(request: AuthenticatedHttpRequest, pk: str, date: str) -> HttpResponse:
    """Set the hours worked on one day of a contract tracked in hours, or clear them.

    What is posted as `hours` is logged as `timekeeping.log_hours` reads it, and what it refuses
    is answered with its sentence.

    Answers with the day and its month as they then stand, for the page to redraw its sums from.
    """
    # Under the write lock, as `toggle_day`.
    with transaction.atomic():
        contract = _owned(request, Contract, pk)

        refused = _unless_tracked_in(contract, TimeUnit.HOUR)
        if refused is not None:
            return refused

        try:
            day = datetime.date.fromisoformat(date)
        except ValueError as e:
            raise Http404 from e

        try:
            hours = timekeeping.log_hours(contract, day, request.POST.get("hours", ""))
        except timekeeping.RefusedError as error:
            return JsonResponse({"error": error.described(short_date)}, status=400)

    return JsonResponse({"date": day, "hours": hours, "month": _logged_month(contract, day.year, day.month)})


@require_POST
def fill_hours(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Log a working day's hours on each weekday of a month that has none logged, up to today.

    A public holiday of the whole of either country is passed over, as a day nobody expects
    worked, and a day already logged keeps what it holds. Days still to come are left for when they are worked.

    Nothing is filled while a country's holidays for the year cannot be had at all, nor for December
    or January those of the year beside it, whose list can hold a day of the month: filled in without
    them, a holiday would be logged as worked, and filling again later would leave it so.
    """
    contract = _owned(request, Contract, pk)

    refused = _unless_tracked_in(contract, TimeUnit.HOUR)
    if refused is not None:
        return refused

    days = _term_days(contract, year, month)
    needed = {year, (days[0] - datetime.timedelta(days=1)).year, (days[-1] + datetime.timedelta(days=1)).year}

    off: set[datetime.date] = set()
    for country in (contract.home_country, contract.client_country):
        found = holidays_in_year(contract, country, year)
        missing = found.missing & needed
        if missing:
            error = f"Holidays for {country_name(country)} {min(missing)} are unavailable. Try again later."
            return JsonResponse({"error": error}, status=503)
        off |= {holiday.date for holiday in found.holidays if holiday.is_nationwide}

    today = today_in_poland()

    # Under the write lock once the holidays are had, as `bulk_book`.
    with transaction.atomic():
        contract.refresh_from_db()
        refused = _unless_tracked_in(contract, TimeUnit.HOUR)
        if refused is not None:
            return refused

        logged = set(contract.logged_hours.filter(date__in=days).values_list("date", flat=True))
        LoggedHours.objects.bulk_create(
            [
                LoggedHours(contract=contract, date=day, hours=decimal.Decimal(contract.working_hours_per_day))
                for day in days
                if contract.start_date <= day <= min(contract.end_date, today)
                and not is_weekend(day)
                and day not in off
                and day not in logged
            ],
            ignore_conflicts=True,
        )

    return JsonResponse({"month": _logged_month(contract, year, month)})


@require_POST
def clear_hours(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Clear every hour logged in a month of a contract tracked in hours."""
    contract = _owned(request, Contract, pk)

    refused = _unless_tracked_in(contract, TimeUnit.HOUR)
    if refused is not None:
        return refused

    _term_days(contract, year, month)
    contract.logged_hours_in_term.filter(date__year=year, date__month=month).delete()

    return JsonResponse({"month": _logged_month(contract, year, month)})


def _term_days(contract: Contract, year: int, month: int) -> list[datetime.date]:
    """The days of a month inside the contract's term. A month with none has no page to act on, so is not found."""
    try:
        month_start = datetime.date(year, month, 1)
    except (ValueError, OverflowError) as e:
        raise Http404 from e

    first = max(month_start, contract.start_date)
    last = min(drafting.month_end(year, month), contract.end_date)
    if first > last:
        raise Http404

    return [first + datetime.timedelta(days=offset) for offset in range((last - first).days + 1)]


def _logged_month(contract: Contract, year: int, month: int) -> dict[str, object]:
    """A month of a contract in hours as it stands: each day's hours, and the month's against its cap."""
    entries = list(contract.logged_hours.filter(date__year=year, date__month=month))

    return {
        **month_hours(contract, entries, year, month),
        "days": [{"date": day.date, "hours": day.hours} for day in logged_days(contract, entries, year, month)],
    }


def _days_changed(
    request: AuthenticatedHttpRequest, contract: Contract, dates: list[datetime.date], year: int
) -> HttpResponse:
    """What booking or clearing days redraws on the calendar: the days, their months' counts, the year's card.

    Each piece replaces the one of its id on the page, so only what changed is drawn again. Days
    of another year than the one shown are not on the page, and are left out.
    """
    if not request.headers.get("HX-Request"):
        return redirect(f"{reverse('calendar', kwargs={'pk': contract.pk})}?year={year}")

    today = today_in_poland()
    time_off = list(contract.time_off.all())
    booked = {entry.date: entry.hours for entry in time_off}
    shown = sorted(day for day in dates if day.year == year)
    home, client = _holiday_names(contract, shown)

    parts = [
        render_to_string(
            "wad/_day_cell.html",
            {
                "day": contract_page.day_cell(
                    contract, day, booked.get(day), (home.get(day, ""), client.get(day, "")), today
                ),
                "oob": True,
            },
        )
        for day in shown
    ]
    for month in sorted({day.replace(day=1) for day in shown}):
        last = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        parts.append(
            render_to_string(
                "wad/_days_month.html#month-off",
                {
                    "month": {
                        "date": month,
                        "off": contract_page.figure(contract_page.booked_off(contract, time_off, month, last)),
                    },
                    "oob": True,
                },
            )
        )
    parts.append(
        render_to_string(
            "wad/calendar.html#summary",
            {"summary": contract_page.days_summary(contract, year, time_off), "oob": True},
            request=request,
        )
    )

    return HttpResponse("".join(parts))


def _holiday_names(contract: Contract, dates: list[datetime.date]) -> tuple[dict[datetime.date, str], ...]:
    """Each country's holiday names for the given dates, looked up in one query each, under the code
    its holidays are kept by (`holiday_feed`)."""
    return tuple(
        {
            holiday.date: holiday.labelled_name
            for holiday in holidays_as_in(
                country, Holiday.objects.filter(country_code=holiday_feed(country), date__in=dates)
            )
        }
        for country in (contract.home_country, contract.client_country)
    )


def _shown_year(request: AuthenticatedHttpRequest, contract: Contract) -> int:
    """The year of the calendar a booking was made from, which is the one it redraws."""
    return contract_page.shown_year(contract, request.POST.get("year", ""), today_in_poland())


def _contract_tabs(contract: Contract, tab: str) -> dict[str, object]:
    """What the head of a contract's page needs: the tab shown, and whether it has Invoices to show.

    A contract not invoiced here has no invoices to list, unless it was once. One whose time is not
    tracked opens on Invoices whatever it has, there being no calendar.
    """
    return {
        "contract": contract,
        "tab": tab,
        "invoices_tab": not contract.tracks_time or contract.invoicing_enabled or contract.invoices.exists(),
    }


def calendar_view(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """A contract's first tab: one year of its calendar, in days or in hours as it is tracked, or its
    invoices where its time is not tracked."""
    contract = _owned(request, Contract, pk)
    if not contract.tracks_time:
        return redirect("invoice_list", pk=contract.pk)

    today = today_in_poland()
    year = contract_page.shown_year(contract, request.GET.get("year", ""), today)
    holidays = contract_holidays(contract, year)
    pair = (holidays.home, holidays.client)

    context: dict[str, object] = {
        **_contract_tabs(contract, "calendar"),
        "year": year,
        "years": contract_page.year_choices(contract, year),
        "holidays_stale": holidays.stale,
        "holiday_year_refused": holidays.stale and not any(pair) and holiday_year_refused(year),
        "holidays_unavailable": [
            country_name(country)
            for country in dict.fromkeys((contract.home_country, contract.client_country))
            if not holiday_feed(country)
        ],
        "home_country": country_name(contract.home_country),
        "client_country": country_name(contract.client_country),
    }

    if contract.tracked_in_hours:
        context |= _hours_calendar(contract, year, request.GET.get("month", ""), pair, today)
    else:
        time_off = list(contract.time_off.all())
        context |= {
            "terms": contract_page.days_terms(contract, year),
            "summary": contract_page.days_summary(contract, year, time_off),
            "months": contract_page.days_months(contract, year, time_off, pair, today),
            "holiday_choices": contract_page.holiday_choices(contract, year, pair),
        }

    return render(request, "wad/calendar.html", context)


def _hours_calendar(
    contract: Contract, year: int, requested: str, holidays: tuple[list[Holiday], list[Holiday]], today: datetime.date
) -> dict[str, object]:
    """One month of a contract in hours, and the year it is in at a glance."""
    month = contract_page.opening_month(contract, year, requested, today)
    logged = list(contract.logged_hours.all())
    totals = contract_page.hours_by_month(contract, logged, year)
    in_month = {
        entry.date: entry.hours
        for entry in logged
        if (entry.date.year, entry.date.month) == (year, month)
        and contract.start_date <= entry.date <= contract.end_date
    }
    before, after = contract_page.neighbours(contract, year, month)
    cap = contract.max_hours_per_month
    others = {each: hours for each, hours in totals.items() if each != month}

    return {
        "terms": contract_page.hours_terms(contract),
        "month": datetime.date(year, month, 1),
        "summary": contract_page.hours_summary(contract, totals, len(in_month), year, month),
        "strip": contract_page.month_strip(contract, totals, year, month),
        "weeks": contract_page.hours_weeks(contract, in_month, holidays, datetime.date(year, month, 1), today),
        "before": before,
        "after": after,
        # What the page counts the month's sums from as hours are typed: the rest of the year.
        "other_hours": sum(others.values(), decimal.Decimal(0)),
        "other_over": sum(1 for hours in others.values() if cap is not None and hours > cap),
    }


@require_POST
def invoice_create(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Draw up a month's invoice as a draft (`drafting.create`) and open it.

    Its page is where it is looked over, edited and sent. A month that already has a draft opens
    that one, pressed again from a page the browser kept or from a second tab. A month in the register is
    confirmed on the page first (`confirmed`). A refusal goes back to the page Create invoice was pressed on.
    """
    contract = _owned(request, Contract, pk)
    pressed_on = _pressed_on(request, reverse("invoice_list", kwargs={"pk": contract.pk}))

    try:
        drafting.ensure_invoiced_here(contract)
    except InvoiceInputError as error:
        return feedback.refuse(request, feedback.not_done("created", error), pressed_on)

    try:
        record = drafting.create(contract, year, month, confirmed="confirmed" in request.POST)
    except InvoiceInputError as error:
        # A reason may begin with a name, a month or the contract's, so it keeps its capital.
        return feedback.refuse(request, f"Not created: {error}", pressed_on)

    return redirect("invoice_detail", pk=record.pk)


def _pressed_on(request: AuthenticatedHttpRequest, fallback: str) -> str:
    """The page of this site a button was pressed on, which a refusal goes back to; `fallback`
    where the browser does not say."""
    page = request.headers.get("Referer", "")
    if page and url_has_allowed_host_and_scheme(
        page, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return page

    return fallback


def invoice_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """A draft's form, saving back to it: what is the invoice's own, the parties being their own pages'.

    Saved, it goes back to the invoice's page. A form with a field the server would not take
    comes back with each such field in error, holding what was typed.
    """
    record = _owned(request, Invoice, pk)
    try:
        drafting.ensure_editable(record)
    except InvoiceInputError as error:
        return feedback.refuse(request, feedback.not_done("editable", error), "invoice_detail", pk=record.pk)

    # A correction has a form of its own. It bills no month, so the page that opens a month
    # has nothing to show it in.
    if record.is_correction:
        return redirect("correction_edit", pk=record.pk)

    if request.method != "POST":
        return _invoice_form(request, record)

    fields, lines, errors = drafting.submitted(request.POST)
    if not errors:
        try:
            drafting.save(record, fields, lines)
        except NumberTakenError as error:
            errors = {"number": str(error)}
        except InvoiceInputError as error:
            return feedback.refuse(request, feedback.not_done("saved", error), "invoice_detail", pk=record.pk)
    if errors:
        return _invoice_form(request, record, errors=errors)

    feedback.toast(request, "Invoice saved.")

    return redirect("invoice_detail", pk=record.pk)


def _invoice_form(
    request: AuthenticatedHttpRequest, record: Invoice, *, errors: dict[str, str] | None = None
) -> HttpResponse:
    """Render a draft's form: as stored, or as submitted where the server would not take it.

    Its dates start as `drafting.form_dates` has them.
    """
    today, shown_terms, due_date = drafting.form_dates(record)

    if errors:
        submitted = request.POST
        # As many lines as every field was sent for; a count that differs is refused under the
        # lines (`_submitted_lines`).
        typed = zip(
            submitted.getlist("description"),
            submitted.getlist("quantity"),
            submitted.getlist("unit"),
            submitted.getlist("price"),
            strict=False,
        )
    else:
        typed = (
            (line.description, _typed(line.quantity), line.unit, str(line.unit_net_price))
            for line in record.lines.all()
        )

    # Each field named as a refusal names it (`_submitted_lines`).
    lines = [
        {
            "description": description,
            "quantity": quantity,
            "unit": unit,
            "price": price,
            "description_id": f"line-{position}-description",
            "quantity_id": f"line-{position}-quantity",
            "unit_id": f"line-{position}-unit",
            "price_id": f"line-{position}-price",
        }
        for position, (description, quantity, unit, price) in enumerate(typed, start=1)
    ]

    return render(
        request,
        "wad/invoice_form.html",
        {
            "invoice": record,
            # A draft stored with more lines than it can be saved with says so as it opens.
            "errors": errors or ({"lines": drafting.TOO_MANY_LINES} if len(lines) > drafting.MAX_LINES else {}),
            "form_data": request.POST if errors else None,
            "lines": lines,
            "line_units": LineUnit,
            "issue_date": today,
            "payment_terms": shown_terms,
            "due_date": due_date,
            "currencies": CURRENCIES,
            "max_note_length": MAX_DESCRIPTION_LENGTH,
            "reverse_charge": reverse_charge(record),
        },
    )


def _invoice_unissuable_reason(record: Invoice) -> str:
    """Why this stored draft cannot be issued now. Empty when it can."""
    if not record.contract.invoicing_enabled:
        return "Invoicing is off for this contract."

    return (
        missing_sentence(draft_missing(record), unfinished_lines(record))
        or drafting.early_refusal(record)
        or vat_exemption.refusal(record)
        or (vat_exemption.NO_RATE if record.vat_rate and record.vat_pln is None else "")
    )


def _invoice_ksef_refusal(record: Invoice) -> str:
    """Why this stored invoice cannot be sent to KSeF now. Empty when it can.

    Asked of the invoice's own seller rather than the contract's current one, because that
    is the taxpayer whose NIP the frozen XML names and whose credential the send will
    authenticate with. Re-pointing the contract afterwards does not change either.

    A draft to a private person is refused for that first, as Mark as issued refuses it.
    """
    if refusal := sale_refusal(record):
        return refusal
    if record.seller_country != POLAND:
        return "Only sellers in Poland send to KSeF."
    if record.seller is None:
        return f"Invoice {record.number} has no seller."

    unreachable = (
        "" if record.seller.can_reach_ksef else f"{record.seller.name} is missing its NIP, address or KSeF token."
    )

    return _invoice_unissuable_reason(record) or unreachable


def _optional_date(value: object) -> datetime.date | None:
    return datetime.date.fromisoformat(str(value)) if value else None


def _replace_corrected_lines(record: Invoice, lines: list[CorrectedLine]) -> None:
    """Store a correction's lines under the positions of the lines they restate.

    Numbered by what they correct rather than in the order they were written, unlike an
    invoice's own lines, so a position missing from the set is a line the correction withdrew.
    Each keeps the unit of the line it restates, which is what its quantity is a count of.
    """
    units = dict(record.corrects.lines.values_list("position", "unit"))

    record.lines.all().delete()
    InvoiceLine.objects.bulk_create(
        InvoiceLine(
            invoice=record,
            position=line.position,
            description=line.description,
            quantity=line.quantity,
            unit=units.get(line.position, record.contract.line_unit),
            unit_net_price=line.unit_net_price,
        )
        for line in lines
    )


def _invoice_state(record: Invoice) -> dict[str, str]:
    """Describe an invoice to the browser, including the link its QR code encodes."""
    state = {
        "id": str(record.pk),
        "url": reverse("invoice_detail", kwargs={"pk": record.pk}),
        "state": record.state,
        "number": record.number,
        "ksef_number": record.ksef_number,
        "error": record.error,
        "verification_url": "",
    }

    if record.state == Invoice.State.ACCEPTED:
        state["verification_url"] = verification_url(record)

    return state


class CorrectedLine(NamedTuple):
    """One line as a correction leaves it, keeping the position of the line it restates."""

    position: int
    description: str
    quantity: decimal.Decimal
    unit_net_price: decimal.Decimal


def _corrections_apply(record: Invoice) -> bool:
    """Whether a correction is the document this invoice is put right by.

    A faktura korygujaca is a creature of Polish invoicing: it restates a document both
    parties hold and that the register has already taken. An invoice issued from anywhere
    else is put right by whatever that country asks for, which this does not know - and
    unlike the reasons below, that is nothing its owner can go and settle.

    Read from the invoice's own frozen copy of the seller's country, as `converts_to_pln` is,
    so how an issued document is put right is settled by where it was issued from rather than
    by where the contract points now.
    """
    return record.seller_country == POLAND


def _elsewhere(record: Invoice) -> str:
    """Where a document that can't be issued here goes: another tool, and then the register where
    the seller's taxes are kept here and read it (`entries.typed_in`)."""
    keeps_taxes = record.seller is not None and record.seller.keeps_taxes

    return "elsewhere, then add it on the Register tab" if keeps_taxes else "elsewhere"


class NotCorrectableError(Exception):
    """Raised when an invoice can't be corrected, saying why (`_correctable`)."""


def _correctable(record: Invoice) -> str:
    """Why this document cannot be corrected. Empty when it can.

    Only an issued document can be. A draft is still its author's to rewrite, one in flight
    has an unknown fate, and a rejected one was never issued at all - none of the three is a
    document anybody else holds, so none of them needs unwinding. Asked first, because what
    a document is put right by is a question about one that has been issued: a draft has not
    frozen where it is issued from yet.

    And only the last document in a chain. A correction states the state it found and the state
    it leaves, so two drawn up against the same state would each undo the other's arithmetic
    and the second one issued would restate a figure that had already moved.

    Nor one whose correction can't be issued here (`correction_refusal`), which is said before it is
    drawn up, with what to do instead.
    """
    if not record.is_issued:
        return f"Invoice {record.number} {record.state_phrase}."
    if not _corrections_apply(record):
        return f"An invoice issued from {record.seller_country} is not corrected by a correction invoice."

    existing = record.corrections.first()
    if existing is None:
        refusal = correction_refusal(record)
        return f"{refusal} To correct this one, issue the correction {_elsewhere(record)}." if refusal else ""

    if existing.is_issued:
        return f"{record.number} is already corrected by {existing.number}. Correct that correction instead."

    if existing.is_in_flight:
        return f"Correction {existing.number} {existing.state_phrase}."

    return f"Correction {existing.number} is not issued yet. Issue or delete it first."


def _correction_fields(corrected: Invoice, reason: str, cause: str) -> dict[str, object]:
    """The columns of a correction of `corrected`, other than its lines.

    Everything identifying the sale is the corrected invoice's own rather than the parties' or
    the contract's as they now stand: a korekta names the same two parties, bills the same
    period and is settled on the same account as the document it corrects, whatever has been
    edited since. Its number belongs to that invoice's month for the same reason.

    Two things are its own. The issue date is today, because a correction is issued when it is
    drawn up and KSeF takes an earlier date as an invoice issued offline. The due date follows
    from it at the terms the corrected invoice was given, so a correction adding to an invoice
    says by when the addition is payable.
    """
    issue_date = today_in_poland()
    terms = (corrected.due_date - corrected.issue_date) if corrected.due_date else None

    return {
        "number": next_number(corrected.user, corrected.period_start, correction=True),
        "issue_date": issue_date,
        "due_date": issue_date + terms if terms is not None else None,
        "currency": corrected.currency,
        "period_start": corrected.period_start,
        "period_end": corrected.period_end,
        "seller": corrected.seller,
        "buyer": corrected.buyer,
        "seller_name": corrected.seller_name,
        "seller_address": corrected.seller_address,
        "seller_nip": corrected.seller_nip,
        "seller_country": corrected.seller_country,
        "seller_tax_ids": corrected.seller_tax_ids,
        "buyer_name": corrected.buyer_name,
        "buyer_address": corrected.buyer_address,
        "buyer_country": corrected.buyer_country,
        "buyer_tax_id": corrected.buyer_tax_id,
        "buyer_tax_ids": corrected.buyer_tax_ids,
        "vat_treatment": corrected.vat_treatment,
        "ryczalt_rate": corrected.ryczalt_rate,
        "rate_rises": corrected.rate_rises,
        "vat_note": corrected.vat_note,
        "account_holder": corrected.account_holder,
        "iban": corrected.iban,
        "bic": corrected.bic,
        "payment_reference": corrected.payment_reference,
        "corrects": corrected,
        "correction_reason": reason,
        "correction_cause": cause,
    }


def _correction_cause(payload: QueryDict) -> str:
    """Which of the two corrections art. 14 ust. 1m dates apart this one is.

    Asked rather than inferred, and refused where it was not answered. Nothing on the document
    says which it is - the reason is free text - and the answer decides which month's ryczalt
    and which year's file move, so a default would silently put a discount agreed in March into
    a January that has already been paid and filed.
    """
    cause = payload.get("cause", "").strip()
    if cause not in Invoice.CorrectionCause.values:
        message = "Choose a cause."
        raise InvoiceInputError(message)

    return cause


def _correction_reason(payload: QueryDict) -> str:
    """The reason submitted for a correction, refused where FA(3) could not carry it.

    Refused here rather than at send time, where the schema rejects the whole document and
    does it once the number has been spent.
    """
    reason = payload.get("reason", "").strip()
    if not reason:
        message = "Enter the reason."
        raise InvoiceInputError(message)

    if len(reason) > MAX_REASON_LENGTH:
        message = f"Reason must be at most {MAX_REASON_LENGTH} characters."
        raise InvoiceInputError(message)

    return reason


# The place of a corrected line on its invoice, as the form sends it back.
POSITION = re.compile(r"[0-9]{1,6}")


def _withdrawn(payload: QueryDict) -> set[int]:
    """Which of the corrected invoice's lines the correction takes off it.

    A withdrawn line leaves the state after the correction rather than staying in it at
    nothing: a quantity of zero is refused by FA(3), and a line billed at no price would be a
    line that was still supplied. What says it was withdrawn is the state before, which the
    document carries either way.
    """
    return {int(index) for index in payload.getlist("withdraw") if POSITION.fullmatch(index)}


def _corrected_lines(payload: QueryDict) -> list[CorrectedLine]:
    """Read the lines as the correction leaves them.

    Four lists read together, one entry per line of the invoice being corrected, because the
    form is that invoice's lines opened for editing. Each keeps the position of the line it
    restates, so reopening the form can put a correction back beside what it corrects and a
    withdrawn line is a position that is missing rather than one that moved.

    The position is submitted with the row rather than counted off it. Once anything has been
    withdrawn the remaining positions have gaps in them, and a correction of that correction
    is a form whose rows no longer number 1..n - so counting would restate one line's figures
    against another line's position.
    """
    positions = payload.getlist("position")
    descriptions = payload.getlist("description")
    quantities = payload.getlist("days")
    prices = payload.getlist("rate")

    if (
        not descriptions
        or not len(descriptions) == len(quantities) == len(prices) == len(positions)
        or not all(POSITION.fullmatch(position) for position in positions)
    ):
        message = "The corrected lines are not in the expected shape."
        raise InvoiceInputError(message)

    withdrawn = _withdrawn(payload)
    errors: dict[str, str] = {}
    lines = [
        CorrectedLine(
            position=int(position),
            description=description.strip(),
            quantity=drafting.submitted_amount(quantity, f"line-{position}-quantity", drafting.QUANTITY, errors),
            unit_net_price=drafting.submitted_amount(price, f"line-{position}-price", drafting.PRICE, errors),
        )
        for position, description, quantity, price in zip(positions, descriptions, quantities, prices, strict=True)
        if int(position) not in withdrawn
    ]
    if errors:
        raise InvoiceInputError(next(iter(errors.values())))

    if any(not line.description for line in lines):
        message = "Every line needs a description."
        raise InvoiceInputError(message)

    longest = lengths.longest(InvoiceLine, "description")
    if any(len(line.description) > longest for line in lines):
        message = f"Description must be at most {longest} characters."
        raise InvoiceInputError(message)

    if any(line.quantity == 0 for line in lines):
        message = "Quantity must be more than 0. To remove a line, tick Withdraw."
        raise InvoiceInputError(message)

    return lines


def _correction_form(
    request: AuthenticatedHttpRequest,
    corrected: Invoice,
    *,
    editing: Invoice | None = None,
    errors: list[str] | None = None,
) -> HttpResponse:
    """Render the form a correction is drawn up in.

    The rows are always the corrected document's, because those are the lines there are to
    correct: a withdrawn one is a row still on the form with its box ticked, which is what lets
    it be put back. A refused submission comes back as it was typed, unvalidated, because what
    it has to show is what was typed.
    """
    lines = _submitted_rows(request.POST) if errors else _correction_rows(corrected, editing)
    seller = corrected.seller
    # A correction is dated today as it is saved. The other month it may count in is the corrected document's,
    # which may have been filed before the VAT registration moved past it.
    issued_into = seller is not None and vat.covers(seller, today_in_poland())
    corrected_in = seller is not None and vat.has_page(seller, corrected.vat_date.replace(day=1))

    return render(
        request,
        "wad/correction.html",
        {
            "contract": corrected.contract,
            "corrected": corrected,
            "editing": editing,
            "errors": errors or [],
            "reason": request.POST.get("reason", "") if errors else (editing.correction_reason if editing else ""),
            "cause": request.POST.get("cause", "") if errors else (editing.correction_cause if editing else ""),
            "causes": Invoice.CorrectionCause,
            "vat_of_issue_month": issued_into,
            "vat_of_either_month": issued_into or corrected_in,
            "lines": lines,
            "max_reason_length": MAX_REASON_LENGTH,
        },
    )


def _typed(value: decimal.Decimal) -> str:
    """A stored number as a field should offer it back, written the way somebody would type it.

    A quantity is kept to six decimal places and a price to two, so both come back from the
    database carrying zeros nobody entered. Normalised rather than formatted to a fixed number
    of places, so half a day stays half a day, and then written out plainly, because
    normalising a round hundred leaves it in exponent form.
    """
    return f"{value.normalize():f}"


def _submitted_rows(payload: QueryDict) -> list[dict[str, object]]:
    """The line rows as they were submitted, for a form that has to be shown again."""
    withdrawn = _withdrawn(payload)

    return [
        {
            "position": position,
            "description": description,
            "days": days,
            "rate": rate,
            "withdrawn": bool(POSITION.fullmatch(position)) and int(position) in withdrawn,
        }
        for position, description, days, rate in zip(
            payload.getlist("position"),
            payload.getlist("description"),
            payload.getlist("days"),
            payload.getlist("rate"),
            strict=False,
        )
    ]


def _correction_rows(corrected: Invoice, editing: Invoice | None) -> list[dict[str, object]]:
    """The corrected document's lines, carrying whatever a correction already made of them.

    Matched by position, which a correction's lines keep from the lines they restate, so a
    correction reopened shows its own figures where it changed one and a ticked box where it
    took a line off.
    """
    already = {line.position: line for line in editing.lines.all()} if editing else {}

    rows: list[dict[str, object]] = []
    for line in corrected.lines.all():
        shown = already.get(line.position, line)
        rows.append(
            {
                "position": line.position,
                "description": shown.description,
                "days": _typed(shown.quantity),
                "rate": _typed(shown.unit_net_price),
                "withdrawn": bool(editing) and line.position not in already,
            }
        )

    return rows


def _store_correction(corrected: Invoice, payload: QueryDict, *, editing: Invoice | None = None) -> Invoice:
    """Record a draft correction of an issued invoice, or rewrite one already drafted.

    Rewriting reaches the same row and keeps its number, the same way resubmitting an invoice
    does, so a correction reopened and saved again is one document rather than two. The frozen
    XML goes with it where anything changed: what it holds is a document nobody has now agreed to.
    Unchanged, it is kept, as `drafting.save` keeps an invoice's.

    A change to any line is a correction, one that leaves the total as it was included: art. 106j
    ust. 1 pkt 5 of the VAT act asks for one for a mistake in any item of the invoice.

    Whether the invoice can still be corrected is asked again, and the number taken, inside the
    transaction, which takes the write lock as it begins: two submitted at once cannot both find
    the invoice uncorrected or read the same number as the next.

    Raises InvoiceInputError for anything a correction cannot mean, and NotCorrectableError where
    the invoice was corrected meanwhile, or its buyer said to be a private person.
    """
    reason, cause = _correction_reason(payload), _correction_cause(payload)
    # An invoice stored with more lines than one is saved with can still be corrected.
    if len(payload.getlist("position")) > max(drafting.MAX_LINES, corrected.lines.count()):
        raise InvoiceInputError(drafting.TOO_MANY_LINES)
    lines = _corrected_lines(payload)
    if set(lines) == {
        CorrectedLine(line.position, line.description, line.quantity, line.unit_net_price)
        for line in corrected.lines.all()
    }:
        message = "Nothing changed. Change or withdraw a line."
        raise InvoiceInputError(message)

    with transaction.atomic():
        # Read under the write lock, as `drafting.save` reads the parties: a buyer saved meanwhile
        # is copied as saved, or reaches the draft this writes (`refresh_drafts`).
        stored = Invoice.objects.select_related("buyer").get(pk=corrected.pk)
        if editing is None and (refusal := _correctable(stored)):
            raise NotCorrectableError(refusal)

        fields = _correction_fields(corrected, reason, cause) | {"buyer_is_business": restated_business(stored)}
        if editing is not None:
            # Checked again here, under the write lock the transaction takes as it begins, so
            # a send cannot claim the correction between the caller's check and this write.
            editing.refresh_from_db()
            if not editing.is_editable:
                message = f"Correction {editing.number} {editing.state_phrase}."
                raise InvoiceInputError(message)

            # Its own number stays: it may already have been quoted, and the sequence it came
            # from has moved on since.
            kept = {name: value for name, value in fields.items() if name != "number"}
            changed = any(getattr(editing, name) != value for name, value in kept.items()) or lines != [
                (line.position, line.description, line.quantity, line.unit_net_price) for line in editing.lines.all()
            ]
            Invoice.objects.filter(pk=editing.pk).update(
                **kept,
                state=Invoice.State.DRAFT,
                error="",
                session_state="",
                **({"xml": None, "xml_sha256": "", "frozen_at": None} if changed else {}),
            )
            editing.refresh_from_db()
            record = editing
        else:
            record = Invoice.objects.create(contract=corrected.contract, user=corrected.user, **fields)

        _replace_corrected_lines(record, lines)
        # After the lines, the difference being what they come to against what the corrected
        # document came to.
        record_revenue(record)

    return record


def invoice_correct(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Draw up a correction of an invoice that has been issued."""
    corrected = _owned(request, Invoice, pk)

    refusal = _correctable(corrected)
    if refusal:
        return feedback.refuse(request, feedback.not_done("corrected", refusal), "invoice_detail", pk=corrected.pk)

    if request.method != "POST":
        return _correction_form(request, corrected)

    try:
        record = _store_correction(corrected, request.POST)
    except NotCorrectableError as error:
        return feedback.refuse(request, feedback.not_done("corrected", error), "invoice_detail", pk=corrected.pk)
    except (InvoiceInputError, UnsupportedSaleError) as error:
        return _correction_form(request, corrected, errors=[str(error)])

    return redirect("invoice_detail", pk=record.pk)


def correction_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Reopen a correction that has not been issued.

    Its own page rather than the month form, which bills a month a correction does not have.
    """
    record = _owned(request, Invoice, pk)
    corrected = record.corrects
    if corrected is None:
        return redirect("invoice_edit", pk=record.pk)

    if not record.is_editable:
        return feedback.refuse(
            request, f"Not editable: invoice {record.number} {record.state_phrase}.", "invoice_detail", pk=record.pk
        )

    if request.method != "POST":
        return _correction_form(request, corrected, editing=record)

    try:
        _store_correction(corrected, request.POST, editing=record)
    except (InvoiceInputError, UnsupportedSaleError) as error:
        return _correction_form(request, corrected, editing=record, errors=[str(error)])

    feedback.toast(request, "Correction saved.")

    return redirect("invoice_detail", pk=record.pk)


def _rehearsal_token(request: AuthenticatedHttpRequest) -> str:
    """The credential a rehearsal was asked for with. Empty where none was given.

    Read off the request and never written down. The KSeF a rehearsal goes to clears its
    credentials along with its data, so a token kept here would be stale by the time it was
    wanted, and keeping it would only preserve something already revoked.
    """
    try:
        submitted = json.loads(request.body)
    except json.JSONDecodeError:
        return ""

    return str(submitted.get("ksef_token", "")).strip() if isinstance(submitted, dict) else ""


def _rehearse(record: Invoice, ksef_token: str) -> HttpResponse:
    """Rehearse an invoice and report the verdict, however it went.

    The rehearsal answers the one question the schema check cannot: whether KSeF itself
    accepts this document. It is offered for drafts alone, an issued invoice having already
    had its answer, and it leaves the draft a draft however it goes.

    The response blocks until KSeF decides, which takes seconds, because there is no record
    of a rehearsal to come back and ask about later.
    """
    reason, status = _unrehearsable(record)
    if reason:
        return JsonResponse({"error": feedback.not_done("sent to demo", reason)}, status=status)

    try:
        rehearsal = sending.rehearse(record, REHEARSAL_ENVIRONMENT, ksef_token)
    except submission.InvoiceStateError as error:
        return JsonResponse({"error": str(error)}, status=409)
    except SchemaValidationError as error:
        _log_schema_failure(record, error)
        return JsonResponse({"error": feedback.not_done("sent to demo", _invoice_schema_refusal(error))}, status=422)
    except KSeFException as error:
        return JsonResponse({"error": sending.error_message(error)}, status=502)
    except (UnsupportedSaleError, ValueError) as error:
        return JsonResponse({"error": str(error)}, status=502)

    return JsonResponse({**dataclasses.asdict(rehearsal), "url": reverse("invoice_detail", kwargs={"pk": record.pk})})


def _send(request: AuthenticatedHttpRequest, record: Invoice) -> HttpResponse:
    """Send an invoice, back to its page, which says how it went.

    Rendering and schema-checking the FA(3) happen inside the send, so their complaints are
    said in the step alongside KSeF's own. What KSeF said is kept on the invoice (`error`), and
    the step shows it from there, so a failure from KSeF needs nothing more said.

    The seller's token is unsealed with the session's data key. A session without one is
    logged out (_log_in_again), and comes back to the invoice's page once logged in.
    """
    data_key = keys.data_key(request)
    if data_key is None:
        return _log_in_again(request, "send the invoice")

    try:
        sending.send(record, _seller_token(record, data_key))
    except KSeFException:
        # Kept on the invoice by the send, and said in its step from there.
        return redirect("invoice_detail", pk=record.pk)
    except SchemaValidationError as error:
        _log_schema_failure(record, error)
        return _not_sent(request, record, _invoice_schema_refusal(error))
    except (submission.InvoiceStateError, UnsupportedSaleError, ValueError) as error:
        return _not_sent(request, record, error)

    return redirect("invoice_detail", pk=record.pk)


def _log_schema_failure(record: Invoice, error: SchemaValidationError) -> None:
    """Log which elements of an invoice the schema refused. Not the validator's message, which
    quotes what the invoice holds, the parties' details among it."""
    logger.error("Invoice %s failed its schema at %s", record.number, ", ".join(error.elements))


def _party_context(
    request: AuthenticatedHttpRequest, *, is_seller: bool, party: Seller | Buyer | None
) -> dict[str, object]:
    kind = "seller" if is_seller else "buyer"

    country = request.POST.get("country") or (party.country if party else (POLAND if is_seller else ""))

    # The NIP the form shows: what a refused save sent, where it sent one, otherwise the stored
    # one. The mikrorachunek is generated from that NIP, so the account offered to copy is the one
    # of the NIP beside it, and none where that is not a NIP the form would take.
    nip = request.POST.get("nip", "").strip() if "nip" in request.POST else getattr(party, "nip", "")

    return {
        "title": party.name if party else f"New {kind}",
        "mikrorachunek_nip": nip,
        "mikrorachunek": nrb.mikrorachunek(bare_nip(nip)) if is_seller and country == POLAND else "",
        "is_seller": is_seller,
        "party": party,
        "countries": COUNTRIES,
        "selected_country": country,
        "tax_offices": TAX_OFFICES,
        "voivodeships": VOIVODESHIPS.values(),
        "insured_elsewhere_choices": InsuredElsewhere.choices,
        "list_url": reverse(f"{kind}_list"),
        "delete_url": reverse(f"{kind}_delete", kwargs={"pk": party.pk}) if party else "",
        # What the elections come to in months, which is the whole of the derivation being
        # visible. Nothing for a seller not yet saved: there is no start date to count from.
        "reliefs": _reliefs(party) if isinstance(party, Seller) else (),
        "first_month": _first_month_shown(party),
        "month_names": MONTH_NAMES,
        "in_use": _in_use(party) if party else "",
        # Where a token is generated: the KSeF this instance sends to, the only one it opens.
        "ksef_app_url": KSEF_APPS[settings.KSEF_ENVIRONMENT],
        "ceidg_lookup": is_seller and ceidg.available(),
    }


# The months of the year as the seller form offers them for its first month in Work Another Day.
MONTH_NAMES = tuple((number, f"{datetime.date(2000, number, 1):%B}") for number in range(1, 13))


def _first_month_shown(party: Seller | Buyer | None) -> datetime.date:
    """The first month in Work Another Day the seller form shows: the one stored, or where none
    was asked, this month, or the month the business started where that is later."""
    this_month = today_in_poland().replace(day=1)
    if not isinstance(party, Seller):
        return this_month

    if party.first_month is not None:
        return party.first_month

    started = party.business_started_on

    return max(this_month, started.replace(day=1)) if started else this_month


# Aplikacja Podatnika KSeF, where a taxpayer generates a token, in each KSeF an instance can send to.
KSEF_APPS = {
    "TEST": "https://ap-test.ksef.mf.gov.pl/",
    "DEMO": "https://ap-demo.ksef.mf.gov.pl/",
    "PRODUCTION": "https://ap.ksef.mf.gov.pl/",
}


def _in_use(party: Seller | Buyer) -> str:
    """Why a party cannot be deleted, or nothing where it can.

    An identity an invoice was issued under has to outlive editing screens, and a contract with
    nobody to invoice as, or nobody to invoice, is not a contract.
    """
    invoices = party.invoices.count()
    if invoices:
        return f"In use on {invoices} invoice{pluralize(invoices)}."

    contracts = party.contracts.count()
    if contracts:
        return f"In use on {contracts} contract{pluralize(contracts)}."

    return ""


@require_GET
def seller_list(request: AuthenticatedHttpRequest) -> HttpResponse:
    """List the taxpayers this user issues invoices as, with how many contracts each bills."""
    sellers = list(request.user.sellers.annotate(contract_count=Count("contracts")).order_by("name"))  # ty: ignore[missing-attribute]

    return render(request, "wad/sellers.html", {"sellers": sellers})


class TaxYearLink(NamedTuple):
    """One year, seller or tab a tax page can be read at."""

    label: str
    url: str
    active: bool


# The tabs of a seller's tax year, by the URL name each is read at. VAT-UE only for a seller that
# files one (`vatue.applies`), VAT and Purchases only for an active VAT payer.
TAX_YEAR_TABS = (
    ("obligations", "Overview"),
    ("ewidencja", "Register"),
    ("tax_return_list", "PIT-28"),
    ("filing_list", "JPK_EWP"),
    ("vat_ue_list", "VAT-UE"),
    ("vat_list", "VAT"),
    ("purchase_list", "Purchases"),
)
VAT_PAYER_TABS = frozenset({"vat_list", "purchase_list"})


def _taxed_sellers(request: AuthenticatedHttpRequest) -> list[Seller]:
    """The account's sellers whose taxes are kept here, by name."""
    return [seller for seller in request.user.sellers.order_by("name") if seller.keeps_taxes]  # ty: ignore[missing-attribute]


def _tax_year_header(request: AuthenticatedHttpRequest, seller: Seller, year: int, current: str) -> dict[str, Any]:
    """The head every tab of a tax year shares: the seller and the year it is read at, and the tabs.

    A year earns a place by having revenue in it, by having a file or a return produced or
    recorded for it, by being the one now, by being one from the seller's first month's year to
    this one, whose months are listed whether or not anything was issued in them, or by being the
    year before the first month's year, whose payments made the year after are entered on its
    Overview - so a taxpayer that has issued nothing still has its years to stand in, and a year
    whose invoices were all deleted after its file was made can still be reached.

    Choosing another year or seller keeps the tab being read, and another tab keeps the year and
    the seller. The seller is a choice only where the account keeps more than one's taxes here, on
    VAT and Purchases among its active VAT payers.
    The VAT-UE tab is there for a seller that files VAT-UE returns, and while it is being read, and
    the VAT and Purchases tabs for an active VAT payer.
    """
    years = set(ewidencja.years(seller))
    years.update(seller.filings.values_list("year", flat=True))
    years.update(seller.tax_returns.values_list("year", flat=True))
    years.update(seller.vat_ue_returns.values_list("year", flat=True))
    years.update(seller.vat_returns.values_list("year", flat=True))
    this_year = today_in_poland().year
    if seller.keeps_vat:
        years.update(purchase.vat_month.year for purchase in seller.purchases.all())
    years.update({this_year, year})
    kept_from = seller.taxes_from
    if kept_from is not None:
        years.update(range(kept_from.year, this_year + 1))
        # The year before the first month's, whose payments made the year after are entered on it.
        if obligations.is_year_before(seller, kept_from.year - 1):
            years.add(kept_from.year - 1)

    taxed = [other for other in _taxed_sellers(request) if current not in VAT_PAYER_TABS or other.keeps_vat]
    files_vat_ue = current == "vat_ue_list" or vatue.applies(seller)

    return {
        "year": year,
        "year_links": [
            TaxYearLink(
                label=str(other),
                url=reverse(current, kwargs={"pk": seller.pk, "year": other}),
                active=other == year,
            )
            for other in sorted(years, reverse=True)
        ],
        "seller_links": [
            TaxYearLink(
                label=other.name,
                url=reverse(current, kwargs={"pk": other.pk, "year": year}),
                active=other.pk == seller.pk,
            )
            for other in taxed
        ]
        if len(taxed) > 1
        else [],
        "tab_links": [
            TaxYearLink(label=label, url=reverse(name, kwargs={"pk": seller.pk, "year": year}), active=name == current)
            for name, label in TAX_YEAR_TABS
            if (name != "vat_ue_list" or files_vat_ue) and (name not in VAT_PAYER_TABS or seller.keeps_vat)
        ],
    }


@require_GET
def taxes(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The tax year now, for a visitor who asked for taxes and named no seller.

    The first taxed seller by name, the others being a choice on the page itself. An account
    keeping no seller's taxes here has no Taxes in the sidebar; the address goes to its sellers.
    """
    taxed = _taxed_sellers(request)
    if not taxed:
        return redirect("seller_list")

    return redirect("obligations", pk=taxed[0].pk, year=today_in_poland().year)


@require_GET
def ewidencja_view(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """A taxpayer's revenue register for one year, the Register tab of the year.

    The register is the thing art. 15 requires to be kept, and from 1 January 2027 to be kept
    in software able to produce the XML. So this page is the obligation itself rather than a
    report about it, and it holds nothing else: what the year's figures come to is read on the
    year's Overview, where everything else about the year is.
    """
    seller = taxpayer(request, pk)

    # Filled in on the way rather than left for somebody to open every invoice in turn: the rate
    # comes off the contract and the figure off a rate NBP has already published, so neither is a
    # decision anyone has to make. What is left afterwards is what genuinely could not be filled,
    # which is these same rows asked again rather than a second trip to the database.
    incomplete = ewidencja.incomplete(seller)
    fill_gaps(incomplete, year)

    register = ewidencja.register(seller, year)
    # Nothing chosen where the year's contracts have several rates (`entries.YearContracts`).
    offered = entries.year_contracts(seller).rate

    return render(
        request,
        "wad/ewidencja.html",
        {
            "seller": seller,
            "register": register,
            "counted_twice": ewidencja.counted_twice(register.entries),
            "unconverted": ewidencja.unconverted(incomplete, year),
            "today": today_in_poland(),
            "adds_entries": entries.typed_in(seller, year),
            # Not where the first month is January, which leaves no month for a file's rows or an
            # invoice in KSeF.
            "uploads_entries": entries.offered_in(seller, year) and entries.takes_documents(seller),
            "rates": _entry_rates(),
            "import_rate": ryczalt_rate_value(offered),
            **_tax_year_header(request, seller, year, "ewidencja"),
        },
    )


def register_entry_create(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The form adding an entry kept elsewhere, and adding it: an invoice issued outside Work
    Another Day in a month kept here, or one of the register kept elsewhere before the first month.
    Saved, it goes to the register of the entry's year, which lists it.
    """
    seller = taxpayer(request, pk)
    if request.method != "POST":
        return _register_entry_form(request, seller, None)

    seller, entry, errors = _add_entry(request, pk, taxpayer, kept_here=True)
    if entry is None:
        return _register_entry_form(request, seller, None, errors=errors)

    return redirect("ewidencja", pk=seller.pk, year=entry.revenue_date.year)


def _add_entry(
    request: AuthenticatedHttpRequest,
    pk: str,
    found: Callable[[AuthenticatedHttpRequest, str], Seller],
    *,
    kept_here: bool,
) -> tuple[Seller, RegisterEntry | None, dict[str, str]]:
    """Add the entry kept elsewhere that the request sent, for the seller `found` gives: the seller,
    and the entry added or what to enter in each field refused. A document may be dated in a month
    kept here where `kept_here` (`entries.submitted`).

    Checked and saved under the write lock, the seller read there: a start date or first month
    saved since the form was opened is the one the dates are checked against.
    """
    # NBP asked before the write lock is taken, which holds it while it lasts.
    converted = entries.conversion(found(request, pk), request.POST, None, kept_here=kept_here)
    with transaction.atomic():
        seller = found(request, pk)
        fields, errors = entries.submitted(seller, request.POST, None, converted, kept_here=kept_here)
        if errors:
            return seller, None, errors

        entry = RegisterEntry.objects.create(seller=seller, **fields)

    return seller, entry, {}


def register_entry_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """An entry kept elsewhere, as the form that changes it. Saved, it goes to the register of the
    entry's year."""
    if request.method != "POST":
        entry = _taxpayers_entry(request, pk)
        return _register_entry_form(request, entry.seller, entry)

    # Read, checked and saved under the write lock: a start date or first month saved since the
    # form was opened is the one the dates are checked against. An update alone: an entry an upload
    # or an import replaced since it was read would otherwise be inserted again beside its
    # replacement. Gone, it is not found, as it would not be had the form been sent a moment later.
    # NBP asked before the write lock is taken, which holds it while it lasts.
    read = _taxpayers_entry(request, pk)
    converted = entries.conversion(read.seller, request.POST, read, kept_here=True)
    try:
        with transaction.atomic():
            entry = _taxpayers_entry(request, pk)
            seller = entry.seller
            fields, errors = entries.submitted(seller, request.POST, entry, converted, kept_here=True)
            # The date it has, where nothing asked yet that it be the day the invoice was issued. An
            # import from KSeF takes it from the invoice.
            imported = entry.source == RegisterEntry.Source.KSEF and not entry.changed
            unchecked = None if imported or entry.needs_issue_date else entry.entered_on
            stated_in = entry.vat_months
            if not errors:
                for name, value in fields.items():
                    setattr(entry, name, value)
                if entry.vat_months - stated_in:
                    entry.vat_months_changed_at = now_in_poland()
                # Kept by the next import from KSeF (`RegisterEntry.changed`).
                entry.changed = entry.source == RegisterEntry.Source.KSEF
                entry.save(force_update=True)
    except RegisterEntry.NotUpdated as error:
        raise Http404 from error

    if errors:
        return _register_entry_form(request, seller, entry, errors=errors)

    if entry.needs_issue_date and entry.entered_on == unchecked:
        feedback.warn(
            request,
            f"Check that invoice {entry.document} was issued on {entry.entered_on.day} {entry.entered_on:%B %Y}, the "
            "date in Entered on.",
        )

    return redirect("ewidencja", pk=seller.pk, year=entry.revenue_date.year)


@require_POST
def register_entry_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Take an entry kept elsewhere out of the register, and go back to the register of its year."""
    with transaction.atomic():
        entry = _taxpayers_entry(request, pk)
        entry.delete()

    feedback.toast(request, f"Entry {entry.document} deleted.")

    return redirect("ewidencja", pk=entry.seller.pk, year=entry.revenue_date.year)


@require_POST
def register_entry_payment(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Record the day a document in another currency was paid, from which the
    register works out its FX difference, or take the payment off again by saving it empty. Back
    on the entry's form, saying why where it was not recorded."""
    entry = _taxpayers_entry(request, pk)
    if not entry.takes_payment:
        raise Http404

    back = reverse("register_entry_edit", kwargs={"pk": entry.pk})
    typed = {"paid_on": request.POST.get("paid_on", "").strip()}
    paid_on, error = _entry_payment_date(entry, typed["paid_on"])
    if error:
        return feedback.refuse(request, error, back, field="paid_on", typed=typed)

    try:
        rate = entries.payment_rate(entry, paid_on) if paid_on else None
    except entries.PaymentRefusedError as refused:
        return feedback.refuse(request, feedback.not_done("recorded", refused), back, field="paid_on", typed=typed)

    # Checked again and saved under the write lock, NBP having been asked before it: the entry may
    # have been changed, or replaced by an import, meanwhile.
    with transaction.atomic():
        current = _taxpayers_entry(request, pk)
        if not current.takes_payment:
            raise Http404
        _, error = _entry_payment_date(current, typed["paid_on"])
        if not error and current.currency != entry.currency:
            error = "The entry's currency changed. Enter the payment date again."
        if not error:
            entries.record_payment(current, paid_on, rate)

    if error:
        return feedback.refuse(request, error, back, field="paid_on", typed=typed)

    return redirect(back)


def _unpaid(seller: Seller) -> int:
    """How many documents in another currency have no payment date and no FX difference typed in
    on them (`entries.typed_differences`)."""
    typed = RegisterEntry.objects.filter(
        seller=seller, kind=RegisterEntry.Kind.DIFFERENCE, document=OuterRef("document")
    )

    return entries.paid_here(seller).filter(paid_on__isnull=True).exclude(Exists(typed)).count()


def _entry_payment_date(entry: RegisterEntry, typed: str) -> tuple[datetime.date | None, str]:
    """The day typed as the one an entry's invoice was paid, and what to enter instead where it
    can't be recorded. Empty only clears a payment recorded: with none, it is a date left out."""
    try:
        paid_on = _optional_date(typed)
    except ValueError:
        return None, "Enter a valid date."

    if paid_on is None and entry.paid_on is None:
        return None, "Enter the payment date."

    return paid_on, entries.payment_refusal(entry, paid_on)


@require_POST
def register_entries_upload(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Add the entries of a JPK_EWP(4) from the tool kept before the first month in Work Another
    Day, in place of the last upload's, and go back to the register of the first month's year,
    saying how many were added and how many rows of the file were left out (`entries.upload`)."""
    seller = taxpayer(request, pk)
    kept_from = seller.taxes_from
    if kept_from is None or not entries.takes_documents(seller):
        raise Http404

    year = kept_from.year
    try:
        uploaded = _upload_entries(request, seller)
    except entries.UploadError as error:
        return feedback.refuse(request, feedback.not_done("uploaded", error), "ewidencja", pk=seller.pk, year=year)

    feedback.notice(request, uploaded)

    return redirect("ewidencja", pk=seller.pk, year=year)


def _upload_entries(request: AuthenticatedHttpRequest, seller: Seller) -> str:
    """Add the entries of the JPK_EWP(4) the request sent (`entries.upload`), and say how many were
    added and removed, how many rows of the file were left out, and which invoices lost their
    payment date.

    Raises entries.UploadError saying why nothing was added.
    """
    # Read first, which is when the body is: a file too large is cut off as it comes in
    # (wad/uploads.py), and arrives as none.
    chosen = request.FILES.get("file")
    refusal = uploads.refusal(request, uploads.LARGEST_RECORDS)
    if refusal:
        raise entries.UploadError(refusal)

    if chosen is None:
        message = "Choose a file."
        raise entries.UploadError(message)

    uploaded = entries.upload(seller, chosen.read())

    said = []
    if uploaded.added or not uploaded.removed:
        said.append(f"Added {uploaded.added} {'entry' if uploaded.added == 1 else 'entries'}.")
    if uploaded.removed:
        said.append(f"Removed {uploaded.removed} {'entry' if uploaded.removed == 1 else 'entries'}.")
    if uploaded.left_out:
        rows = "row" if uploaded.left_out == 1 else "rows"
        said.append(f"Left out {uploaded.left_out} {rows} from other months or already in the register.")

    if uploaded.rises:
        said.append(RISES_SAID)
    if uploaded.stopped_rising:
        said.append(STOPPED_RISING_SAID)
    if uploaded.needs_issue_dates:
        said.append(ISSUE_DATES_SAID)

    return " ".join(said) + _dropped_sentence(uploaded.payments_dropped)


# What an upload says where it took the file's 8.5% as the rate that rises (`entries.upload`).
RISES_SAID = "Entries at 8.5% are taxed at 12.5% over 100 000 zł a year. If that's wrong, change their rate."

# What it says where it took them as the other 8.5%, in place of entries at the rate that rises.
STOPPED_RISING_SAID = "Entries at 8.5% stay at 8.5% over 100 000 zł a year. If that's wrong, change their rate."

# What it says where it added invoices whose VAT may be due in the month they were issued in.
ISSUE_DATES_SAID = "For invoices with VAT at 5.5%, check that Entered on is the issue date."


def _dropped_sentence(documents: tuple[str, ...]) -> str:
    """The invoices an upload took the payment date off, as a sentence following another, or
    nothing where there are none."""
    if not documents:
        return ""
    if len(documents) == 1:
        return f" Removed the payment date of {documents[0]}. Add its FX difference yourself."
    return f" Removed the payment dates of {', '.join(documents)}. Add their FX differences yourself."


@require_POST
def register_entries_import(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Add the invoices the seller issued in KSeF before the first month in Work Another Day, at the
    rate chosen, in place of the last import's, and go back to the register of the first month's
    year, saying how many were added, how many were left out, and which to enter by hand
    (`entries.import_from_ksef`).

    The seller's token is unsealed with the session's data key, as for a send. KSeF answers in the
    request, which waits for it (`wad.ksef.reading`).
    """
    seller = taxpayer(request, pk)
    kept_from = seller.taxes_from
    if kept_from is None or not entries.takes_documents(seller):
        raise Http404

    year = kept_from.year
    data_key = keys.data_key(request)
    if data_key is None:
        return _log_in_again(request, "import from KSeF")

    try:
        imported = _import_entries(request, seller, data_key)
    except (reading.ReadError, entries.ImportRefusedError, submission.InvoiceStateError) as error:
        return feedback.refuse(request, feedback.not_done("imported", error), "ewidencja", pk=seller.pk, year=year)

    if _unpaid(seller):
        imported += " Enter the payment date on each foreign-currency invoice."
    feedback.notice(request, imported)

    return redirect("ewidencja", pk=seller.pk, year=year)


# Why nothing is imported from KSeF for a seller without a token.
KSEF_NOT_SET_UP = "Add a KSeF token on the seller's page."


def _import_entries(request: AuthenticatedHttpRequest, seller: Seller, data_key: bytes) -> str:
    """Add the invoices the seller issued in KSeF before the first month, at the rate the request
    sent (`entries.import_from_ksef`), the token unsealed with the session's data key, and say how
    many were added, how many were left out, and which to enter by hand.

    Raises entries.ImportRefusedError, reading.ReadError or submission.InvoiceStateError saying
    why nothing was added.
    """
    rate = entries.chosen_rate(request.POST.get("rate"))
    if rate is None:
        message = "Choose a rate."
        raise entries.ImportRefusedError(message)

    if not seller.ksef_token_sealed:
        raise entries.ImportRefusedError(KSEF_NOT_SET_UP)

    imported = entries.import_from_ksef(seller, _unsealed_token(seller, data_key), rate)

    added = f"Added {imported.added} {'entry' if imported.added == 1 else 'entries'}."

    return added + entries.left_out_sentence(imported.left_out) + entries.to_enter_sentence(imported.to_enter)


def _named_year(request: AuthenticatedHttpRequest) -> int | None:
    """The tax year the tab a form was opened from named (`?year=`), or nothing."""
    named = request.GET.get("year", "")

    return int(named) if re.fullmatch(r"[1-9][0-9]{3}", named) else None


def _entry_rates() -> list[tuple[str, str]]:
    """The rates an entry takes, as a choice's values and labels, highest first."""
    return [(ryczalt_rate_value(rate), rate.percent) for rate in entries.ENTRY_RATES]


def ryczalt_rates(kinds: Mapping[RyczaltRate, str] = RYCZALT_RATES) -> list[tuple[str, str]]:
    """The statutory rates `kinds` names, a contract's unless told otherwise, as a choice's values
    and labels, highest first, each label naming the kind of service the rate is for: 8.5% · Other
    services."""
    return [
        (ryczalt_rate_value(rate), f"{rate.percent} · {kind}") for rate, kind in sorted(kinds.items(), reverse=True)
    ]


def _register_entry_form(
    request: AuthenticatedHttpRequest,
    seller: Seller,
    entry: RegisterEntry | None,
    *,
    errors: dict[str, str] | None = None,
) -> HttpResponse:
    """Render an entry's form: as stored, or for a new one as its link fills it in, as the
    dashboard's card names the contract's buyer, or as submitted where the server would not take
    it. Cancel goes back to the register it was opened from: the entry's year, or
    for a new one the year its Register tab named (`?year=`, kept through a refusal), else the
    first month's."""
    kept_from = seller.taxes_from or today_in_poland()
    back_year = entry.revenue_date.year if entry else _named_year(request) or kept_from.year

    if errors:
        form_data = request.POST
    elif entry is None:
        form_data = {field: request.GET[field] for field in ENTRY_PREFILLS if field in request.GET}
    else:
        form_data = None

    return render(
        request,
        "wad/register_entry_form.html",
        {
            "seller": seller,
            "entry": entry,
            "errors": errors or {},
            "form_data": form_data,
            "is_difference": bool(request.POST.get("difference"))
            if errors
            else entry is not None and entry.kind == RegisterEntry.Kind.DIFFERENCE,
            "back": reverse("ewidencja", kwargs={"pk": seller.pk, "year": back_year}),
            "back_year": back_year,
            # An uploaded entry's country is kept where the list does not hold it.
            "countries": [*COUNTRIES, (entry.buyer_country, entry.buyer_country)]
            if entry and entry.buyer_country and entry.buyer_country not in COUNTRY_NAMES
            else COUNTRIES,
            # An imported entry's currency is kept where the list does not hold it.
            "currencies": [*CURRENCIES, (entry.currency, entry.currency)]
            if entry and entry.currency and entry.currency not in CURRENCY_CODES
            else CURRENCIES,
            "rates": _entry_rates(),
            "selected_rate": ryczalt_rate_value(entry.taxed_at if entry else RyczaltRate(RYCZALT_RATE)),
            "earliest": entries.earliest(seller),
            "kept_from": kept_from,
            # The days of the register kept elsewhere a document may be dated in, for the date's hint.
            "takes_documents": entries.takes_documents(seller),
            "kept_elsewhere_to": kept_from - datetime.timedelta(days=1),
            "today": today_in_poland(),
        },
    )


@require_GET
def filing_list(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The year's JPK_EWP, the JPK_EWP tab of the year: the file, producing it and filing it.

    The file the tab is about is the newest of the year's, a correction superseding the file it
    corrects; the earlier ones are listed under it. Before one is produced the tab states what
    the file would hold, read off the register.
    """
    seller = taxpayer(request, pk)
    today = today_in_poland()

    incomplete = ewidencja.incomplete(seller)
    fill_gaps(incomplete, year)
    register = ewidencja.register(seller, year)

    # The newest file, unless an earlier one is still with the gateway: that one is waited on
    # and asked after first, what the Ministry makes of it deciding what the next one is. A
    # send that never got a session is released first, being nothing to wait on.
    release_lapsed_claims(Filing, seller.pk, year=year)
    filings = list(seller.filings.filter(year=year))
    waiting = seller.filings.filter(year=year, state=Filing.State.SENDING).first()
    filing = waiting or (filings[0] if filings else None)

    unconverted = ewidencja.unconverted(incomplete, year)
    produce_reason = _produce_reason(seller, year, register, unconverted)
    outdated = filing is not None and _filing_outdated(filing, register, unconverted)

    # The day the return and the file fall due, moved off a weekend or a holiday as every date is.
    holidays, stale = get_holidays_for_years(POLAND, [year + 1])
    due_on = obligations.working_day(
        datetime.date(year + 1, *obligations.RETURN_DUE), {holiday.date for holiday in holidays}
    )

    return render(
        request,
        "wad/filings.html",
        {
            "seller": seller,
            "register": register,
            "filing": filing,
            "purpose": _purpose(filing) if filing else "",
            "outdated": OUTDATED_FILING if outdated else "",
            # The gateway's acceptance is the one a file cannot be taken back from here; a filing
            # recorded by hand can be, the date and the UPO being only what was typed.
            "filed_elsewhere": filing is not None and filing.is_filed and not filing.is_accepted,
            "earlier": [(each, _purpose(each)) for each in filings if each != filing],
            "upo_title": f"UPO for JPK_EWP {year}",
            # A file the gateway has held this long may be settled by hand.
            "waited_long": filing is not None and waited_long(filing),
            "produce_reason": produce_reason,
            "due_on": due_on,
            "holidays_stale": stale,
            "today": today,
            # The earliest day the form may offer, which is the day the file was produced.
            "produced_on": _produced_on(filing) if filing else today,
            # The year the authorising figure has to come from, which is two before the one
            # the file is being sent in rather than two before the year it covers.
            "authorising_year": today.year - 2,
            # A year that lists nothing states the Overview's reason in place of its figures.
            "listed": obligations.lists(seller, year),
            **_tax_year_header(request, seller, year, "filing_list"),
        },
    )


def _purpose(filing: Filing) -> str:
    """What a file was produced as, in the words the tab states it in."""
    return "Correction" if jpk.purpose_of(bytes(filing.xml)) == jpk.Purpose.CORRECTION else "First filing"


def _produce_reason(seller: Seller, year: int, register: ewidencja.Year, unconverted: list[Invoice]) -> str:
    """Why the year's file cannot be produced now, or nothing where it can.

    Said under the greyed button, which `filing_create` refuses for the same reasons.
    """
    refusal = _year_refusal(seller, year)
    if refusal:
        return refusal

    # An issued invoice, or its payment, with no PLN figure is a row the register is short, and a
    # file produced without it would state another year than the one that happened - silently,
    # since the file validates either way.
    if unconverted:
        return f"No PLN figure yet for {', '.join(invoice.number for invoice in unconverted)}."

    if not register.entries:
        return f"No invoices in the register for {year}, so there is no file to produce."

    missing = seller.missing_for_jpk
    if missing:
        return f"Enter the seller's {feedback.listed(missing)}."

    return ""


def _year_refusal(seller: Seller, year: int) -> str:
    """Why no file of the year can be produced, whatever its register holds: the year lists no
    months, is still running, or has a file in flight. Nothing otherwise."""
    # A year that lists no months has no file to produce here, ever: one handled elsewhere holds
    # only the invoices issued here, which are not all of its register.
    unlisted = obligations.unlisted(seller, year, "JPK_EWP")
    if unlisted:
        return unlisted

    if not _year_is_over(year):
        return f"From 1 January {year + 1}."

    # What the gateway makes of a file in flight decides whether the next one is a correction.
    if seller.filings.filter(year=year, state=Filing.State.SENDING).exists():
        return f"The Ministry is still processing a file for {year}."

    return ""


@require_POST
def filing_create(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Generate a year's JPK_EWP and keep it.

    Validated against the published schema before anything is stored, for the same reason an
    invoice is checked before it is sent: a file rejected at filing time is rejected after the
    deadline it was meant to meet.

    A year that has already been filed gets CelZlozenia 2 rather than 1. The first submission
    for a period can only be made once, and everything after it is a correction of it. What
    decides that is a document the Ministry accepted, not one that exists here: a file
    generated, discarded and generated again is still nobody's first submission, and a
    correction of a submission that was never made is rejected.
    """
    seller = taxpayer(request, pk)

    page: dict[str, Any] = {"pk": seller.pk, "year": year}

    release_lapsed_claims(Filing, seller.pk, year=year)
    # Asked before anything reads the year's invoices, here and again under the lock.
    refusal = _year_refusal(seller, year)
    if refusal:
        return feedback.refuse(request, feedback.not_done("produced", refusal), "filing_list", **page)

    _fill_filing_gaps(seller, year)

    # Read and written inside one transaction, which on this database takes the write lock first,
    # so a file sent or filed meanwhile is seen: it decides what this one is, and a send claims its
    # file in a single UPDATE that waits for this. The seller and the register are read in it too,
    # so a change to either saved meanwhile is seen.
    with transaction.atomic():
        seller.refresh_from_db()
        refusal = _year_refusal(seller, year)
        if not refusal:
            register = ewidencja.register(seller, year)
            unconverted = ewidencja.unconverted(ewidencja.incomplete(seller), year)
            refusal = _produce_reason(seller, year, register, unconverted)
        if refusal:
            return feedback.refuse(request, feedback.not_done("produced", refusal), "filing_list", **page)

        superseding = seller.filings.filter(year=year, state=Filing.State.FILED).exists()
        produced_at = now_in_poland().astimezone(datetime.UTC)

        try:
            xml = jpk.render(
                register,
                produced_at=produced_at,
                purpose=jpk.Purpose.CORRECTION if superseding else jpk.Purpose.FIRST,
            )
            jpk.validate(xml)
        except jpk.UnfilableError as error:
            return feedback.refuse(request, feedback.not_done("produced", error), "filing_list", **page)
        except SchemaValidationError as error:
            # The validator's message quotes what the file holds, the taxpayer's details among it,
            # so neither the log nor the page carries it: which elements it refused is what to
            # look at.
            logger.error("A JPK_EWP for seller %s failed its schema at %s", seller.pk, ", ".join(error.elements))  # noqa: TRY400
            return feedback.refuse(request, _schema_refusal(), "filing_list", **page)

        Filing.objects.create(
            seller=seller,
            year=year,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=produced_at,
            revenue=register.revenue,
            entry_count=len(register.entries),
        )

    return redirect("filing_list", **page)


def _schema_refusal(document: str = "file") -> str:
    """What a file the schema refused says. A detail it cannot take fails the same way however
    often it is tried, so it says where to look rather than to try again; which element the
    schema refused is in the log, named as the file names it, which is no name the reader knows."""
    return (
        f"Not produced: some of the seller's details are in a form the {document} does not accept. "
        "Check them on the seller's page."
    )


# The parts of an FA(3) that say where on the invoice to look. The parties' elements share their
# names, so it is the part a refused element sits in that tells them apart.
INVOICE_LINES = "FaWiersz"
INVOICE_PARTIES = {"Podmiot1": "seller's", "Podmiot2": "buyer's"}


def _invoice_schema_refusal(error: SchemaValidationError) -> str:
    """What an invoice the FA(3) schema refused says, after what was not done, for the reasons
    `_schema_refusal` gives: the parts of the invoice the refused elements sit in, the rest of it
    as well where one sits in none of those, and all of it where none was found."""
    named = {INVOICE_LINES, *INVOICE_PARTIES}
    anywhere = {part for chain in error.within for part in chain}
    parties = [party for part, party in INVOICE_PARTIES.items() if part in anywhere]

    places = ["the invoice's lines"] if INVOICE_LINES in anywhere else []
    if parties:
        places.append(f"the {' and '.join(parties)} details")
    if places and any(named.isdisjoint(chain) for chain in error.within):
        places.append("the rest of the invoice")

    check = feedback.listed(places) if places else "the invoice and the seller's and buyer's details"

    return f"a detail on this invoice is not valid for KSeF. Check {check}."


def _fill_filing_gaps(seller: Seller, year: int) -> None:
    """Fill what a file of the year would be short and can still be filled, exactly as the tab
    fills it when it is read: the rate comes off the contract and the figure off a rate NBP has
    already published, so neither decides what gets filed. Not for a year still running, which is
    refused anyway. NBP is asked here, so never under the write lock."""
    if _year_is_over(year):
        fill_gaps(ewidencja.incomplete(seller), year)


def _year_is_over(year: int) -> bool:
    """Whether a year's JPK_EWP can be generated: only once the year is over in Poland.

    A file generated earlier would be missing the rest of the year's revenue.
    """
    return today_in_poland().year > year


def _produced_on(filing: RecordableDocument | Filing) -> datetime.date:
    """The day the file was produced, which is the earliest day it can have been filed on.

    Read in Polish civil time, which is what the date on the form means. produced_at is stored
    in UTC, and a file produced late in a Polish evening still carries the previous UTC date -
    which as a floor would accept a filing date a day before the file existed.

    The bound the form offers and the bound the endpoint enforces come from here alike, so the
    browser cannot offer a day the server answers 400 to.
    """
    return filing.produced_at.astimezone(POLAND_TZ).date()  # ty: ignore[missing-union-attribute]


@require_GET
def filing_download(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The stored bytes, unchanged.

    Rendered once and handed back as many times as it is asked for. Rendering again on each
    download would be a second chance to generate something else.
    """
    filing = _taxpayers_filing(request, pk)

    response = HttpResponse(bytes(filing.xml), content_type="application/xml")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=jpk.filename(filing.seller.nip, filing.year),
    )

    return response


# A document one of the Ministry's gateways is asked to take.
type Sendable = Filing | VatReturn | EdeklaracjeDocument


def _filing_state(document: Sendable) -> dict[str, object]:
    """Describe a document to the browser, in the terms its File step shows it in."""
    return {
        "state": document.state,
        # Whether there is anything left to wait for, which is what the spinner turns on
        # and what the page polls until.
        "in_flight": document.is_in_flight,
        "reference_number": document.reference_number,
        "error": document.error,
    }


def _send_document(
    request: AuthenticatedHttpRequest, document: Sendable, hand_over: Callable[[decimal.Decimal], None]
) -> JsonResponse:
    """Send a document with `hand_over`, given the przychód typed, and answer with where it stands now.

    A przychód that is not an amount is answered as a form's field refused is: an ordinary answer
    whose `errors` the File step draws under the field.

    Claims that lapsed are released first, so the document is read as one to send: the seller's in
    every period, as a JPK_V7M waits for one of the month before too.
    """
    release_lapsed_claims(type(document), document.seller.pk)

    try:
        reread(document)
        revenue = _authorising_revenue(request.POST.get("revenue", ""))
    except FilingStateError as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=409)
    except ValueError as error:
        return JsonResponse({**_filing_state(document), "errors": {"revenue": str(error)}})

    try:
        hand_over(revenue)
    except FilingStateError as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=409)
    except PackagingError as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=500)
    except (gateway.GatewayError, edeklaracje.GatewayError) as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=502)

    return JsonResponse(_filing_state(document))


def _ask_after(document: Sendable, resolve: Callable[[], object]) -> JsonResponse:
    """Ask the gateway with `resolve` what became of a document it is holding, and answer with where
    it stands now."""
    release_lapsed_claims(type(document), document.seller.pk, **document.period)

    try:
        reread(document)
        # Nothing to ask about: a reference still to come, or a document the gateway has settled.
        if _awaiting_reference(document) or not document.is_in_flight:
            return JsonResponse(_filing_state(document))

        resolve()
    except FilingStateError as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=409)
    except (gateway.GatewayError, edeklaracje.GatewayError) as error:
        return JsonResponse({**_filing_state(document), "error": str(error)}, status=502)

    return JsonResponse(_filing_state(document))


@require_POST
def filing_send(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Hand this file to the Ministry's gateway, authorised with the taxpayer's own figures.

    The revenue figure is the whole of what is asked for here. Everything else the
    authorisation needs is already on the seller, and the figure itself is not kept: it
    authorises this submission and nothing beyond it.

    The gateway takes the document and processes it afterwards, so this ends with the file in
    flight rather than filed. What became of it is established by asking for its status.
    """
    filing = _taxpayers_filing(request, pk)

    return _send_document(
        request, filing, lambda revenue: gateway.send(filing, revenue=revenue, refusal=_filing_outdated_refusal)
    )


_YEAR_MOVED = "The year's figures changed after you produced this {noun}. Delete it and produce it again."
OUTDATED_FILING = _YEAR_MOVED.format(noun="file")
OUTDATED_RETURN = _YEAR_MOVED.format(noun="return")


def _filing_outdated(filing: Filing, register: ewidencja.Year, unconverted: list[Invoice]) -> bool:
    """Whether a file not yet filed states other entries than the register now holds, or the register
    is short one that has no PLN figure yet (`unconverted`), as `_outdated` asks of a return."""
    if not filing.is_sendable:
        return False

    return bool(unconverted) or not jpk.states(bytes(filing.xml), register)


def _filing_outdated_refusal(filing: Filing) -> str:
    """What stops a file from being sent because the register moved since it was produced, or
    nothing, read under the lock that claims the send (`gateway.send`)."""
    register = ewidencja.register(filing.seller, filing.year)
    unconverted = ewidencja.unconverted(ewidencja.incomplete(filing.seller), filing.year)

    return OUTDATED_FILING if _filing_outdated(filing, register, unconverted) else ""


@require_POST
def filing_status(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Ask the gateway what became of a file it is holding, and record the answer.

    Asking is also how an interrupted send is finished. The reference is stored before
    anything is uploaded, so a document whose fate went unrecorded is one this can settle -
    which is the alternative to submitting a second file for the same period.

    A POST because the answer is recorded: the row moves to filed or rejected and takes the
    UPO with it. A GET carries no CSRF token and is fair game for a prefetch or a scanner, and
    a tax filing is not a document to move on a request nobody meant to make.
    """
    filing = _taxpayers_filing(request, pk)

    return _ask_after(filing, lambda: gateway.resolve(filing))


def _awaiting_reference(document: Sendable) -> bool:
    """Whether a document's send is still waiting for the gateway to give it a reference, which is
    nothing to ask about yet but still something to wait for: a tab opened meanwhile, in another
    window say, goes on asking rather than stopping at an error."""
    return document.is_in_flight and not document.reference_number


AUTHORISING_REFUSED = "Enter the przychód as the return states it, such as 123456.78."
# The spaces a figure groups its thousands with: typed, or copied from a page that sets a
# non-breaking, figure, thin or narrow one. A tab or a line break is left to refuse the figure, as
# two cells pasted together.
GROUPING_SPACES = str.maketrans("", "", " \u00a0\u2007\u2009\u202f")


def _authorising_revenue(value: object) -> decimal.Decimal:
    """The figure standing in for a signature, as a taxpayer would type it off their return.

    Refused rather than rounded where it is not an amount: it is checked against what the tax
    office holds, and a figure that is out by a grosz authorises nothing.
    """
    revenue = figures.read(str(value).translate(GROUPING_SPACES).replace(",", "."))

    # A grosz is the finest figure a return states, and a figure rounded to one is another figure.
    # Signed refuses a minus zero too, which compares as no less than nothing and would be sent as
    # "-0.00".
    if (
        revenue is None
        or revenue.is_signed()
        or revenue > MAX_AUTHORISING_REVENUE
        or revenue != revenue.quantize(GROSZ)
    ):
        raise ValueError(AUTHORISING_REFUSED)

    return revenue


IN_FLIGHT_FILING = "Not recorded: the Ministry is still processing this file."
ACCEPTED_FILING = "Not recorded: the Ministry accepted this file."
DELETED_FILING = "Not recorded: this file was deleted."


@require_POST
def filing_record(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Record by hand that this file was filed, and the UPO that came back.

    The Ministry's own client can send it too, and a UPO that came back from there is the same
    proof of filing. Refused while the gateway is holding the document: what it made of that
    submission is not this to say; but one it has held for longer than `submission.LONG_WAIT` may be
    recorded as filed or as not sent, as `tax_return_record` records a PIT-28. Refused too once the
    gateway has accepted it: the date and the UPO are the Ministry's, and a file put back to unfiled
    could be sent again, or leave the next file a first filing.
    """
    filing = _taxpayers_filing(request, pk)
    page: dict[str, Any] = {"pk": filing.seller.pk, "year": filing.year}

    # The long-wait form names the send it was drawn for by its reference.
    sent = str(request.POST.get("reference", "")).strip()
    if filing.is_in_flight and not (sent and waited_long(filing)):
        return feedback.refuse(request, IN_FLIGHT_FILING, "filing_list", **page)

    if filing.is_accepted:
        return feedback.refuse(request, ACCEPTED_FILING, "filing_list", **page)

    # No date takes the filing off again, but from the long-wait form, where only Mark as not sent
    # does (`unrecord`): its Record filing with the date cleared must not.
    typed = {"filed_on": str(request.POST.get("filed_on", "")).strip()}
    filed_on = None
    if typed["filed_on"] or (sent and request.POST.get("unrecord") is None):
        filed_on, refusal = _filing_date(typed["filed_on"], _produced_on(filing))
        if refusal:
            return feedback.refuse(request, refusal, "filing_list", **page, field="filed_on", typed=typed)

    upo = str(request.POST.get("upo", "")).strip()[:MAX_UPO_LENGTH]
    refusal = _record_filing(filing, sent=sent, filed_on=filed_on, upo=upo)
    if refusal:
        return feedback.refuse(request, refusal, "filing_list", **page)

    return redirect("filing_list", **page)


def _record_filing(filing: Filing, *, sent: str, filed_on: datetime.date | None, upo: str) -> str:
    """Record a file as filed elsewhere, or as not filed after all, or say why not. One the gateway has
    held for longer than `submission.LONG_WAIT` is settled only by the form drawn for that send, which
    names it by its reference (`sent`)."""
    if sent:
        if record_long_wait(filing, sent=sent, filed_on=filed_on, upo=upo):
            return ""

        return f"Not recorded: {filing.title} has changed since you opened this page. Check it and try again."

    # Conditional on the state, so a send that claimed the file since it was read, or the gateway's
    # acceptance of it, is not overwritten: a file marked unsent while the gateway holds it could be
    # sent a second time.
    recorded = (
        Filing.objects.filter(pk=filing.pk)
        .exclude(state=Filing.State.SENDING)
        .exclude(Filing.accepted())
        .update(filed_on=filed_on, upo=upo, state=Filing.State.FILED if filed_on else Filing.State.PRODUCED)
    )
    if recorded:
        return ""

    # Sent, accepted or deleted meanwhile, from another tab.
    now = Filing.objects.filter(pk=filing.pk).first()

    return DELETED_FILING if now is None else ACCEPTED_FILING if now.is_accepted else IN_FLIGHT_FILING


@require_POST
def filing_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard a file generated by mistake.

    Refused once it has been filed: what was sent to the tax office is a thing that happened,
    and the copy here is the only record of which bytes went. Refused while the gateway is
    holding it for the same reason, one step earlier.
    """
    filing = _taxpayers_filing(request, pk)
    page = {"pk": filing.seller.pk, "year": filing.year}

    if refusal := _discard_file(filing):
        return feedback.refuse(request, refusal, "filing_list", **page)  # ty: ignore[invalid-argument-type]

    return redirect("filing_list", **page)  # ty: ignore[no-matching-overload]


def _discard_file(file: TaxDocument, noun: str = "file", **holds: object) -> str:
    """Delete a file produced by mistake, or say why not, the whole sentence: one filed or with the
    Ministry is kept. `holds` is what else must still be so of it."""
    if file.is_filed:
        return f"Not deleted: this {noun} has been filed."

    if file.is_in_flight:
        return f"Not deleted: the Ministry is still processing this {noun}."

    # Conditional on the state, so a file sent or filed since the checks above is kept.
    deleted, _ = type(file).objects.filter(pk=file.pk, state__in=file.SENDABLE_STATES, **holds).delete()

    return "" if deleted else f"Not deleted: this {noun} has been sent."


MAY_HAVE_ARRIVED = "Tick the box to confirm e-Urząd Skarbowy doesn't show this return."
SENT_AGAIN = "Not deleted: this return was sent again. Check e-Urząd Skarbowy again."


def _delete_return(
    request: AuthenticatedHttpRequest, document: EdeklaracjeDocument, to: str, page: dict[str, Any]
) -> HttpResponse:
    """Discard a return as `_discard_file` does, and go back to the page `to` and `page` name.

    One a send may have delivered (`EdeklaracjeDocument.may_have_arrived`) may be the return filed
    for its period, so it goes only once the reader confirms that it is not, on a page drawn since the
    last send (`EdeklaracjeDocument.sends`).
    """
    if document.is_sendable and document.may_have_arrived:
        if request.POST.get("confirmed") is None:
            return feedback.refuse(request, MAY_HAVE_ARRIVED, to, **page, field="confirmed")

        if request.POST.get("sends") != str(document.sends):
            return feedback.refuse(request, SENT_AGAIN, to, **page, field="confirmed")

    # Only as it was read: a send since then may have lost its answer.
    if refusal := _discard_file(document, "return", sends=document.sends):
        return feedback.refuse(request, refusal, to, **page)

    return redirect(to, **page)


@require_GET
def tax_return_list(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The year's PIT-28, the PIT-28 tab of the year: the return, producing it and filing it.

    The return the tab is about is the newest of the year's, a correction superseding the return
    it corrects; the earlier ones are listed under it. Before one is produced the tab states what
    the return would say, read off the Overview.
    """
    seller = taxpayer(request, pk)
    today = today_in_poland()

    holidays, stale = _return_holidays(year)
    schedule, unconverted = _return_year(seller, year, holidays)

    # The newest return, unless an earlier one is still with the gateway: that one is waited on,
    # what the Ministry makes of it deciding what the next one is.
    release_lapsed_claims(TaxReturn, seller.pk, year=year)
    returns = list(seller.tax_returns.filter(year=year))
    waiting = next((each for each in returns if each.is_in_flight), None)
    tax_return = waiting or (returns[0] if returns else None)

    produce_reason = _return_reason(seller, schedule, unconverted)
    outdated = _outdated(tax_return, schedule, unconverted) if tax_return is not None else ""
    figures = None if pit28.refusal(schedule) else pit28.figures_of(schedule)
    deadlines = {deadline.kind: deadline for deadline in schedule.deadlines}
    return_deadline = deadlines.get(obligations.DeadlineKind.RETURN)

    return render(
        request,
        "wad/tax_returns.html",
        {
            "seller": seller,
            "schedule": schedule,
            "tax_return": tax_return,
            # A return whose figures the year no longer has is not offered for sending, nor one
            # refused because a return for the year is filed, which can only be refused again.
            "outdated": outdated,
            # Whether the return the tab is about is filed and the year has changed since. One produced
            # to correct it takes its place.
            "return_deadline": return_deadline,
            "needs_correction": tax_return is not None
            and return_deadline is not None
            and return_deadline.corrects == str(tax_return.pk),
            "refused_as_filed": tax_return is not None and edeklaracje.refused_as_filed(tax_return),
            "purpose": _return_purpose(tax_return) if tax_return else "",
            "files_elsewhere": obligations.files_elsewhere(schedule),
            # The gateway's acceptance is the one a return cannot be taken back from here; one
            # recorded by hand can be, the date and the UPO being only what was typed.
            "filed_elsewhere": tax_return is not None and tax_return.is_filed and not tax_return.is_accepted,
            # What the dialog deleting a record made by hand sends.
            "unrecords": {"tax_return": tax_return.pk, "after": tax_return.pk, "unrecord": 1} if tax_return else {},
            "earlier": [(each, _return_purpose(each)) for each in returns if each != tax_return],
            "upo_title": f"UPO for PIT-28 {year}",
            "produce_reason": produce_reason,
            # A year that lists nothing states the Overview's reason in place of its figures.
            "listed": obligations.lists(seller, year),
            # The year's form, whose pouczenia producing the return accepts.
            "form": pit28.FORMS.get(year),
            # The most the return can give an OPP, which is nothing for a year with no tax.
            "opp_amount": pit28.opp_amount(figures.ryczalt) if figures else decimal.Decimal(0),
            # What the correction the tab offers restates of the return it corrects.
            "opp": pit28.opp_of(bytes(tax_return.xml)) if tax_return and tax_return.xml else None,
            "due_on": obligations.return_due(year, holidays),
            # A return filed before this day counts as filed on it (art. 21 ust. 2 pkt 2).
            "return_opens": datetime.date(year + 1, *obligations.RETURN_OPENS),
            # The year the authorising figure has to come from, two before the one the return is
            # sent in, as for a JPK_EWP.
            "authorising_year": today.year - 2,
            "holidays_stale": stale,
            "today": today,
            # A return is filed once the year is over, so none is recorded as filed elsewhere before.
            "year_is_over": _year_is_over(year),
            # The earliest day the form may offer: the day the return was produced, or, for one
            # filed elsewhere, the day after the year.
            "earliest_filed_on": _earliest_filed_on(
                seller, tax_return if tax_return and (tax_return.is_sendable or tax_return.is_in_flight) else None, year
            ),
            # A return the gateway has held this long may be settled by hand.
            "waited_long": tax_return is not None and waited_long(tax_return),
            **_tax_year_header(request, seller, year, "tax_return_list"),
        },
    )


def _outdated(tax_return: TaxReturn, schedule: obligations.Schedule, unconverted: list[Invoice]) -> str:
    """Why a return not yet filed should not be sent: it states other figures than the year now comes to,
    or could not be produced now, for the reason given. Nothing where it can be sent. One to
    file elsewhere is to be deleted first: the other, recorded as filed against it, would be taken to
    state its figures.

    A return can be produced on 1 January, before December's ryczałt is paid on the 20th, and an
    invoice, a payment or a contribution recorded since moves what it should say. Sent as it is,
    it would state the year as it stood on the day it was produced. Every position is compared,
    not the year's totals alone: revenue moved from one month to another changes part Q and
    no total. An invoice issued or paid since with no PLN figure (`unconverted`) is revenue the
    return cannot yet state.
    """
    if not tax_return.is_sendable or tax_return.is_recorded_by_hand:
        return ""

    # One that may already be with the Ministry goes again as it is, to get its UPO: what it
    # stated, filed, is put right by a correction. One refused because a return is filed may be that
    # return, and its refusal says what to do.
    if tax_return.may_have_arrived or edeklaracje.refused_as_filed(tax_return):
        return ""

    if unconverted:
        return OUTDATED_RETURN

    stored = bytes(tax_return.xml)
    try:
        current = pit28.render(schedule, purpose=pit28.purpose_of(stored), opp=pit28.opp_of(stored))
    except pit28.ElsewhereError as error:
        return f"Delete this return. {error}"
    except pit28.UnfilableError as error:
        return str(error)

    return OUTDATED_RETURN if pit28.positions_of(current) != pit28.positions_of(stored) else ""


def _outdated_refusal(tax_return: TaxReturn) -> str:
    """What stops a return from being sent (`_outdated`), or nothing. Read without the holidays, which
    move dates and no figure, and without asking NBP anything, as `edeklaracje.send` reads it under
    the lock that claims the send."""
    schedule, unconverted = _return_year(tax_return.seller, tax_return.year, set(), fill=False)

    return _outdated(tax_return, schedule, unconverted)


def _return_holidays(year: int) -> tuple[set[datetime.date], bool]:
    """The days off the year's dates are moved off, the year and the one after it, and whether
    they are stale. Fetched where they are missing, so never under the write lock."""
    holidays, stale = get_holidays_for_years(POLAND, [year, year + 1])

    return {holiday.date for holiday in holidays}, stale


def _return_year(
    seller: Seller, year: int, holidays: set[datetime.date], *, fill: bool = True
) -> tuple[obligations.Schedule, list[Invoice]]:
    """The year as its return would be produced from it, and the issued invoices still without a
    PLN figure for their revenue or their payment.

    Gaps that can still be filled are filled first, as `_fill_filing_gaps` fills them for a file:
    the rate comes off the contract and the figure off a rate NBP has already published, so
    neither decides what gets filed. Not for a year still running, which is refused anyway, and
    not with `fill` off, which reads the year as it stands, asking NBP nothing.
    """
    unconverted: list[Invoice] = []
    if _year_is_over(year):
        incomplete = ewidencja.incomplete(seller)
        if fill:
            fill_gaps(incomplete, year)
        unconverted = ewidencja.unconverted(incomplete, year)

    schedule = obligations.schedule(seller, year, holidays, today=today_in_poland())

    return schedule, unconverted


def _return_purpose(tax_return: TaxReturn) -> str:
    """What a return was produced as, in the words the tab states it in. One recorded by hand
    holds no document to say."""
    if tax_return.is_recorded_by_hand:
        return ""

    return "Correction" if is_correction(tax_return) else "Original"


def _return_reason(seller: Seller, schedule: obligations.Schedule, unconverted: list[Invoice]) -> str:
    """Why the year's return cannot be produced now, or nothing where it can.

    Said under the greyed button, which `tax_return_create` refuses for the same reasons.
    """
    year = schedule.year

    # A year that lists no months has no return to produce here, ever, whatever its invoices hold.
    unlisted = obligations.unlisted(seller, year, "PIT-28")
    if unlisted:
        return unlisted

    if not _year_is_over(year):
        return f"From 1 January {year + 1}."

    # What the gateway makes of a return in flight decides whether the next one is a correction.
    if seller.tax_returns.filter(year=year, state=TaxReturn.State.SENDING).exists():
        return f"The Ministry is still processing a return for {year}."

    # An issued invoice with no PLN figure is revenue the year is short, and a return produced
    # without it would state a smaller year than the one that happened.
    if unconverted:
        numbers = feedback.listed([invoice.number for invoice in unconverted])
        return f"No PLN amount yet for invoice{pluralize(unconverted)} {numbers}."

    # The year's next return corrects the one filed, here or by hand.
    filed = obligations.filed_return(seller, year)

    return pit28.refusal(schedule, purpose=pit28.Purpose.CORRECTION if filed else pit28.Purpose.FIRST)


# A KRS number is ten digits.
KRS_PATTERN = re.compile(r"\d{10}", re.ASCII)

# The longest purpose P_255 takes.
MAX_OPP_PURPOSE = 240


class ReturnFieldError(ValueError):
    """Raised for a field of the produce form that cannot go on the return, naming it."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _opp(post: QueryDict) -> pit28.Opp | None:
    """The 1.5% a return is produced asking for, or nothing where no KRS number was entered.

    Raises ReturnFieldError for a KRS number that is not one, or a purpose or a consent given
    without one.
    """
    krs = str(post.get("krs", "")).strip()
    purpose = " ".join(str(post.get("opp_purpose", "")).split())
    consent = post.get("opp_consent") is not None

    if not krs:
        if purpose or consent:
            raise ReturnFieldError("krs", "Enter the KRS number.")
        return None

    if not KRS_PATTERN.fullmatch(krs):
        raise ReturnFieldError("krs", "Enter a 10-digit KRS number.")

    if len(purpose) > MAX_OPP_PURPOSE:
        raise ReturnFieldError("opp_purpose", f"Enter at most {MAX_OPP_PURPOSE} characters.")

    return pit28.Opp(krs=krs, purpose=purpose, consent=consent)


@require_POST
def tax_return_create(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Produce a year's PIT-28 and keep it, asking for the 1.5% where an OPP was named.

    Validated against the published schema before anything is stored, as a JPK_EWP is. A year
    with a return filed, here or by hand, gets CelZlozenia 2: a first return can be filed only
    once, and everything after it corrects it.

    The return states that its pouczenia were read (Pouczenia 1), so it is produced only once they
    are accepted. The form names the return it was drawn beside (`after`, nothing for a year with
    none), so a second press or another tab gets no second draft (`_store_return`).
    """
    seller = taxpayer(request, pk)

    page: dict[str, Any] = {"pk": seller.pk, "year": year}

    release_lapsed_claims(TaxReturn, seller.pk, year=year)
    holidays, _ = _return_holidays(year)
    schedule, unconverted = _return_year(seller, year, holidays)
    refusal = _return_reason(seller, schedule, unconverted)
    if refusal:
        return feedback.refuse(request, feedback.not_done("produced", refusal), "tax_return_list", **page)

    typed = {field: str(request.POST.get(field, "")) for field in ("krs", "opp_purpose")}
    typed["opp_consent"] = "1" if request.POST.get("opp_consent") is not None else ""
    try:
        opp = _produce_request(request.POST)
    except ReturnFieldError as error:
        return feedback.refuse(request, str(error), "tax_return_list", **page, field=error.field, typed=typed)

    refusal = _store_return(seller, year, holidays, drawn_beside=str(request.POST.get("after", "")).strip(), opp=opp)
    if refusal:
        return feedback.refuse(request, refusal, "tax_return_list", **page)

    return redirect("tax_return_list", **page)


def _produce_request(post: QueryDict) -> pit28.Opp | None:
    """What the produce form asks for: the 1.5% where an OPP is named, the pouczenia accepted.

    Raises ReturnFieldError for a field that cannot go on the return.
    """
    opp = _opp(post)

    if post.get("pouczenia") is None:
        raise ReturnFieldError("pouczenia", "Accept the pouczenia to produce the return.")

    return opp


def _store_return(
    seller: Seller, year: int, holidays: set[datetime.date], *, drawn_beside: str, opp: pit28.Opp | None
) -> str:
    """Produce the year's return and keep it, or say why not, the whole sentence.

    Read again and written inside one transaction, which on this database takes the write lock
    first: an invoice issued since, or a return sent, filed or produced meanwhile, each decide what
    this one is, or whether there is one. The form names the return it was drawn beside, so a
    year whose newest return is another by now, or one not filed, gets no second draft. The days
    off are the ones read before, so nothing is fetched under the lock.
    """
    with transaction.atomic():
        # Read again, so a change to the seller saved meanwhile is seen.
        seller.refresh_from_db()
        schedule, unconverted = _return_year(seller, year, holidays, fill=False)
        refusal = _return_reason(seller, schedule, unconverted)
        if refusal:
            return feedback.not_done("produced", refusal)

        newest = seller.tax_returns.filter(year=year).first()
        if (str(newest.pk) if newest else "") != drawn_beside or (newest is not None and not newest.is_filed):
            return f"Not produced: PIT-28 for {year} has changed since you opened this page. Check it and try again."

        try:
            xml = pit28.render(
                schedule,
                purpose=pit28.Purpose.CORRECTION if newest is not None else pit28.Purpose.FIRST,
                opp=opp,
            )
            pit28.validate(xml)
        except pit28.UnfilableError as error:
            return feedback.not_done("produced", error)
        except SchemaValidationError as error:
            # The validator's message quotes what the return holds, the taxpayer's details and
            # address among it, so neither the log nor the page carries it.
            logger.error("A PIT-28 for seller %s failed its schema at %s", seller.pk, ", ".join(error.elements))  # noqa: TRY400
            return _return_schema_refusal(error)

        figures = pit28.figures_of(schedule)
        TaxReturn.objects.create(
            seller=seller,
            year=year,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=now_in_poland().astimezone(datetime.UTC),
            revenue=figures.revenue,
            ryczalt=figures.ryczalt,
            balance=figures.balance,
        )

    return ""


# The return's elements that hold one of the seller's details, by the name the seller's page gives it.
RETURN_FIELDS = {
    "NIP": "NIP",
    "ImiePierwsze": "first name",
    "Nazwisko": "last name",
    "DataUrodzenia": "date of birth",
    "Wojewodztwo": "województwo",
    "Powiat": "powiat",
    "Gmina": "gmina",
    "Ulica": "street",
    "NrDomu": "house number",
    "NrLokalu": "flat number",
    "Miejscowosc": "town",
    "KodPocztowy": "postcode",
}


def _return_schema_refusal(error: SchemaValidationError) -> str:
    """What a return the schema refused says, as `_schema_refusal` says it for a file, but naming
    the fields of the seller's page the refused elements hold where it can."""
    named = [label for element, label in RETURN_FIELDS.items() if element in error.elements]
    if named:
        return (
            f"Not produced: the return does not accept the seller's {feedback.listed(named)}. "
            f"Check {'it' if len(named) == 1 else 'them'} on the seller's page."
        )

    return _schema_refusal("return")


@require_GET
def tax_return_download(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The stored bytes of a return produced here, unchanged. One recorded by hand has none."""
    tax_return = _taxpayers_return(request, pk)
    if tax_return.is_recorded_by_hand:
        raise Http404

    response = HttpResponse(bytes(tax_return.xml), content_type="application/xml")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=pit28.filename(tax_return.seller.nip, tax_return.year),
    )

    return response


@require_POST
def tax_return_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard a return produced by mistake (`_delete_return`)."""
    tax_return = _taxpayers_return(request, pk)

    return _delete_return(request, tax_return, "tax_return_list", {"pk": tax_return.seller.pk, **tax_return.period})


@require_POST
def tax_return_send(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Send this return through e-Deklaracje, authorised with the taxpayer's own figures, as
    `filing_send` sends a file: the przychód is the whole of what is asked for, and it is not kept.

    Only the year's newest return is sent: a corrected one is not the return the year stands on.
    The gateway takes the return and processes it afterwards, so this ends with it in flight;
    what became of it is established by asking (`tax_return_status`).
    """
    tax_return = _taxpayers_return(request, pk)

    newest = TaxReturn.objects.filter(seller=tax_return.seller, year=tax_return.year).first()
    if newest is None or newest.pk != tax_return.pk:
        message = f"PIT-28 for {tax_return.year} has changed since you opened this page. Check it and try again."
        return JsonResponse({**_filing_state(tax_return), "error": message}, status=409)

    return _send_document(
        request,
        tax_return,
        lambda revenue: edeklaracje.send(tax_return, revenue=revenue, refusal=_outdated_refusal),
    )


@require_POST
def tax_return_status(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Ask e-Deklaracje what became of a return it is holding, and record the answer.

    A POST for the reason `filing_status` is one: the answer is recorded, and a return is not a
    document to move on a request nobody meant to make.
    """
    tax_return = _taxpayers_return(request, pk)

    return _ask_after(tax_return, lambda: edeklaracje.resolve(tax_return))


IN_FLIGHT_RETURN = "Not recorded: the Ministry is still processing this return."
ACCEPTED_RETURN = "Not recorded: the Ministry accepted this return."


@require_POST
def tax_return_record(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Record by hand that a year's PIT-28 was filed elsewhere, and the UPO that came back.

    Elsewhere is e-Urząd Skarbowy, where Twój e-PIT prepares the return, or the Ministry's own
    tool for sending the downloaded file. Naming the year's return (`tax_return`) records that
    return as sent, as `filing_record` records a file; naming none records a return of which
    nothing is kept but the date and the UPO: the year's first, or a correction of a return already
    filed. No date takes the record off again: a return recorded by hand goes, and one produced
    here is unfiled again.

    Refused while the gateway holds the return, and once it has accepted it, for the reasons
    `filing_record` is; but a return the gateway has held for longer than `submission.LONG_WAIT`
    may be recorded as filed, as e-Urząd Skarbowy shows it, or as not sent, to send again: the
    gateway may have lost its reference, and answers "Brak dokumentu" for it for good.
    """
    seller = taxpayer(request, pk)
    page: dict[str, Any] = {"pk": seller.pk, "year": year}

    tax_return = _named_document(seller.tax_returns.filter(year=year), request.POST.get("tax_return"))

    # The long-wait form names the send it was drawn for by its reference; no other form settles a
    # return in flight.
    sent = str(request.POST.get("reference", "")).strip()
    if tax_return is not None and (
        (tax_return.is_in_flight and not (sent and waited_long(tax_return))) or tax_return.is_accepted
    ):
        refusal = IN_FLIGHT_RETURN if tax_return.is_in_flight else ACCEPTED_RETURN
        return feedback.refuse(request, refusal, "tax_return_list", **page)

    # Mark as not filed and Mark as not sent say so (`unrecord`), and take the record off again with
    # no date. Anything else was meant to record a filing, and needs one: the long-wait form's
    # Record filing posts the reference too, and with its date cleared must not mark it not sent.
    typed = {"filed_on": str(request.POST.get("filed_on", "")).strip()}
    if request.POST.get("unrecord") is not None:
        filed_on = None
    else:
        try:
            filed_on = _optional_date(typed["filed_on"])
        except ValueError:
            filed_on = None
        if filed_on is None:
            return feedback.refuse(
                request, "Enter a valid date.", "tax_return_list", **page, field="filed_on", typed=typed
            )

    earliest = _earliest_filed_on(seller, tax_return, year)
    if filed_on and (filed_on < earliest or filed_on > today_in_poland()):
        return feedback.refuse(
            request,
            f"Enter a date from {earliest:%-d %B %Y} to today.",
            "tax_return_list",
            **page,
            field="filed_on",
            typed=typed,
        )

    upo = str(request.POST.get("upo", "")).strip()[:MAX_UPO_LENGTH]
    drawn_beside = str(request.POST.get("after", "")).strip()
    if tax_return is None:
        refusal = _record_by_hand(seller, year, drawn_beside=drawn_beside, filed_on=filed_on, upo=upo)
    else:
        refusal = _record_return(tax_return, drawn_beside=drawn_beside, sent=sent, filed_on=filed_on, upo=upo)

    if refusal:
        return feedback.refuse(request, refusal, "tax_return_list", **page)

    return redirect("tax_return_list", **page)


def _earliest_filed_on(seller: Seller, tax_return: TaxReturn | None, year: int) -> datetime.date:
    """The earliest day a return can be recorded as filed on: the day it was produced; or, for one
    filed elsewhere, 1 January after the year, a return being filed once the year is over, and for
    a correction filed elsewhere the day the return it corrects was filed, so the year's returns
    are filed in the order they were recorded and the newest is the one that stands."""
    if tax_return is not None and tax_return.produced_at:
        return _produced_on(tax_return)

    filed = seller.tax_returns.filter(year=year, state=TaxReturn.State.FILED).order_by("-filed_on").first()
    after_the_year = datetime.date(year + 1, 1, 1)

    return max(after_the_year, filed.filed_on) if filed else after_the_year  # ty: ignore[invalid-argument-type]


def _record_by_hand(seller: Seller, year: int, *, drawn_beside: str, filed_on: datetime.date | None, upo: str) -> str:
    """Record a return filed elsewhere, of which nothing is kept but the date and the UPO, or say
    why not.

    The year's first, or a correction of the year's filed return. Not beside a return produced and
    not filed, or one with the Ministry: the form names that one instead. The form names the
    return it was drawn beside (`drawn_beside`), so one produced or recorded meanwhile, from
    another tab, is caught.
    """
    if filed_on is None:
        return ""

    with transaction.atomic():
        returns = seller.tax_returns.filter(year=year)
        newest = returns.first()
        unfiled = returns.exclude(state=TaxReturn.State.FILED).exists()
        # The date was checked before the lock; the return it corrects may have been filed again
        # since, later, under the same id.
        moved = filed_on < _earliest_filed_on(seller, None, year)
        if unfiled or moved or (str(newest.pk) if newest else "") != drawn_beside:
            return f"Not recorded: PIT-28 for {year} has changed since you opened this page. Check it and try again."

        TaxReturn.objects.create(seller=seller, year=year, state=TaxReturn.State.FILED, filed_on=filed_on, upo=upo)

    return ""


def _record_return(
    tax_return: TaxReturn, *, drawn_beside: str, sent: str, filed_on: datetime.date | None, upo: str
) -> str:
    """Record a return as filed elsewhere, or as not filed after all, or say why not.

    A return the gateway has held for longer than `LONG_WAIT` is settled only by the form drawn for
    that send, which names it by its reference (`sent`): one settled or sent again since, from another
    tab, is not settled by a stale form.

    Not filed after all, one recorded by hand goes, there being nothing else of it, and one
    produced here is unfiled again. Only while it is still the year's newest, the one the form was
    drawn beside: one corrected meanwhile, from another tab, is not unfiled below its correction.
    Conditional on the state too, so a send that claimed the return since it was read, or the
    gateway's acceptance of it, is not overwritten. Both are read under the write lock.
    """
    with transaction.atomic():
        newest = TaxReturn.objects.filter(seller=tax_return.seller, year=tax_return.year).first()
        if newest is None or str(newest.pk) != drawn_beside or newest.pk != tax_return.pk:
            return (
                f"Not recorded: PIT-28 for {tax_return.year} has changed since you opened this page. "
                "Check it and try again."
            )

        if sent:
            if not record_long_wait(tax_return, sent=sent, filed_on=filed_on, upo=upo):
                return (
                    f"Not recorded: PIT-28 for {tax_return.year} has changed since you opened this page. "
                    "Check it and try again."
                )
            return ""

        standing = (
            TaxReturn.objects.filter(pk=tax_return.pk)
            .exclude(state=TaxReturn.State.SENDING)
            .exclude(TaxReturn.accepted())
        )
        if filed_on is None and tax_return.is_recorded_by_hand:
            recorded, _ = standing.delete()
        else:
            recorded = standing.update(
                filed_on=filed_on,
                upo=upo,
                state=TaxReturn.State.FILED if filed_on else TaxReturn.State.PRODUCED,
            )

    if recorded:
        return ""

    # Claimed for sending, or accepted, before the lock was taken.
    return ACCEPTED_RETURN if TaxReturn.objects.get(pk=tax_return.pk).is_accepted else IN_FLIGHT_RETURN


# What a seller registers for before the first service to an EU business, at biznes.gov.pl.
VAT_UE_REGISTRATION_URL = "https://www.biznes.gov.pl/pl/portal/ou305"

# VIES's own page, where a number it gave no answer for can be checked by hand.
VIES_URL = "https://ec.europa.eu/taxation_customs/vies/"

_MONTH_MOVED = (
    "The month changed after you produced this {noun}. If you already filed it elsewhere, record it under "
    "Filed elsewhere. Otherwise delete it and {then}."
)
OUTDATED_VAT_UE = _MONTH_MOVED.format(noun="return", then="produce it again")
OUTDATED_VAT = _MONTH_MOVED.format(noun="file", then="produce it again")
# Where the month can't be produced here any more.
OUTDATED_VAT_UE_ELSEWHERE = _MONTH_MOVED.format(noun="return", then="file the month in e-Urząd Skarbowy")
OUTDATED_VAT_ELSEWHERE = _MONTH_MOVED.format(noun="file", then="file the month elsewhere")
# Where the month waits for something that may still change it.
WAITING_VAT = "Don't file this yet. {wait} If you already filed it elsewhere, record it under Filed elsewhere."

# A chip per status, and its words. A month to file before its date is Due; after it, so many
# days late.
MONTH_CHIPS = {
    vatue.Status.NOTHING: "chip-quiet",
    vatue.Status.NOT_DUE: "chip-quiet",
    vatue.Status.DUE: "chip-due",
    vatue.Status.LATE: "chip-overdue",
    vatue.Status.FILED: "chip-paid",
    vatue.Status.CORRECTION: "chip-due",
}


def _vat_payer(request: AuthenticatedHttpRequest, pk: str) -> Seller:
    """The seller of this user's with that id, where its VAT is kept here."""
    seller = taxpayer(request, pk)
    if not seller.keeps_vat:
        raise Http404

    return seller


def vat_payers_purchase(request: AuthenticatedHttpRequest, pk: str) -> Purchase:
    """The purchase of this user's with that id, where its seller's VAT is kept here."""
    owned = purchases.with_pdf_names(Purchase.objects.filter(seller__user=request.user))
    purchase = get_object_or_404(owned.select_related("seller"), pk=pk)
    if not purchase.seller.keeps_vat:
        raise Http404

    return purchase


@require_GET
def purchase_list(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The year's purchases, the Purchases tab of the year: those each month's JPK_V7M states, newest
    month first, with their VAT. Above them, of any year, what the last import from KSeF left to do
    and the purchases whose VAT is still to be decided on."""
    seller = _vat_payer(request, pk)
    bought = purchases.in_year(seller, year)
    purchases.fill_gaps(bought)
    filed = purchases.months_filed(seller)
    months = [
        {"month": month, "purchases": list(taxed)}
        for month, taxed in itertools.groupby(bought, key=lambda each: each.vat_month)
    ]

    return render(
        request,
        "wad/purchase_list.html",
        {
            "seller": seller,
            "months": months[::-1],
            "unconverted": [purchase for purchase in bought if purchase.amount_pln is None],
            "today": today_in_poland(),
            "to_answer": [_to_answer(purchase, last, filed) for purchase, last in purchases.to_answer(seller)],
            **_left_by_import(request, seller),
            **_tax_year_header(request, seller, year, "purchase_list"),
        },
    )


def _to_answer(purchase: Purchase, last: Purchase | None, filed: set[datetime.date]) -> dict[str, Any]:
    """A purchase in the list of those to answer, with the answer of the last from its supplier, or of the
    invoice it corrects, the month it would be deducted in where that is easily missed, being filed or not its
    invoice's, and the sooner one where its VAT falls due once invoiced."""
    month = purchases.month_deducted_in(purchase)
    as_invoiced = purchases.as_invoiced(purchase)
    sooner = purchases.month_deducted_in(as_invoiced) if as_invoiced else None
    corrected = purchase.corrects

    return {
        "purchase": purchase,
        "answer": purchases.deduct_answer(last.deduct, car=last.car) if last else "",
        "fixed_asset": corrected is not None and corrected.fixed_asset,
        "month": month if month in filed or month != purchase.invoice_date.replace(day=1) else None,
        "month_filed": month in filed,
        "month_as_invoiced": sooner,
        "month_as_invoiced_filed": sooner in filed,
        # Not where the invoice it corrects was imported before the day it states was kept: that can be the same day.
        "is_as_invoiced": corrected is not None
        and (corrected.stated_service_end is not None or not corrected.from_ksef)
        and purchases.ended_as_invoiced(corrected),
    }


def _name_filed_months(request: AuthenticatedHttpRequest, seller: Seller, months: Iterable[datetime.date]) -> None:
    """Name the months a change to the seller's purchases reached whose JPK_V7M is filed
    (`vat.filed_months_changed`), on the page that comes next."""
    for month in months:
        page = reverse("vat_month", kwargs={"pk": seller.pk, "year": month.year, "month": month.month})
        name = f"{month:%B %Y}"
        feedback.warn(
            request,
            format_html(
                'JPK_V7M for <a href="{}" class="link">{}</a> is filed. It now needs a correction.', page, name
            ),
        )


@require_POST
def purchases_answer(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Save which purchases imported from KSeF have their VAT deducted, as the list on the Purchases tab
    sends them, and go back to it. One without an answer stays in the list, and one answered meanwhile
    keeps that answer."""
    with transaction.atomic():
        seller = _vat_payer(request, pk)
        filed = vat.filed_purchases(seller)
        answered = [
            (purchase, *purchases.DEDUCT[answer], f"fixed_asset-{purchase.pk}" in request.POST)
            for purchase, _ in purchases.to_answer(seller)
            if (answer := request.POST.get(f"deduct-{purchase.pk}")) in purchases.DEDUCT
        ]
        for purchase, deduct, car, fixed_asset in answered:
            ticked = deduct and f"as_invoiced-{purchase.pk}" in request.POST
            as_invoiced = purchases.as_invoiced(purchase) if ticked else None
            purchases.answer(as_invoiced or purchase, deduct=deduct, car=car, fixed_asset=fixed_asset)

    if not answered:
        return feedback.refuse(
            request, "Not saved: choose Yes, Half for a car or No.", "purchase_list", pk=seller.pk, year=year
        )

    _name_filed_months(request, seller, vat.filed_months_changed(seller, filed))

    return redirect("purchase_list", pk=seller.pk, year=year)


@require_POST
def purchases_import(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Add the invoices suppliers issued to the seller in KSeF that year (wad/purchase_import.py), and go
    back to the Purchases tab, which lists those to answer, saying how many were added and left out.

    The seller's token is unsealed with the session's data key, as for a send. KSeF answers in the
    request, which waits for it (`wad.ksef.reading`).
    """
    seller = _vat_payer(request, pk)
    data_key = keys.data_key(request)
    if data_key is None:
        return _log_in_again(request, "import from KSeF")

    if not seller.ksef_token_sealed:
        return feedback.refuse(
            request, feedback.not_done("imported", KSEF_NOT_SET_UP), "purchase_list", pk=seller.pk, year=year
        )

    try:
        imported = purchase_import.import_from_ksef(seller, _unsealed_token(seller, data_key), year)
    except (reading.ReadError, submission.InvoiceStateError) as error:
        return feedback.refuse(request, feedback.not_done("imported", error), "purchase_list", pk=seller.pk, year=year)

    _keep_left_by_import(request, seller, imported)
    feedback.notice(request, _imported_sentence(seller, imported))
    _name_filed_months(request, seller, imported.filed_months_changed)

    return redirect("purchase_list", pk=seller.pk, year=year)


def _imported_sentence(seller: Seller, imported: purchase_import.Imported) -> str:
    """How many purchases an import added, and how many invoices it left out without naming them."""
    if imported.added:
        said = [f"Added {len(imported.added)} purchase{pluralize(len(imported.added))}."]
    elif imported == purchase_import.NOTHING:
        said = ["Nothing new in KSeF."]
    else:
        said = ["No purchases added."]

    if imported.dated:
        said.append(f"Filled in {len(imported.dated)} payment date{pluralize(len(imported.dated))}.")
    if imported.without_vat:
        said.append(f"Left out {imported.without_vat} invoice{pluralize(imported.without_vat)} without VAT.")
    if imported.too_early:
        earliest = purchases.kept_from(seller)
        said.append(
            f"Left out {imported.too_early} invoice{pluralize(imported.too_early)} from before {earliest:%-d %B %Y}."
        )

    return " ".join(said)


# Where the session keeps what the last import of purchases left to do. Too long for a message, which
# rides in a cookie.
LEFT_BY_IMPORT = "purchases_left_by_import"


def _keep_left_by_import(request: AuthenticatedHttpRequest, seller: Seller, imported: purchase_import.Imported) -> None:
    """Keep for the Purchases tab the invoices an import found typed before, and those it couldn't add."""
    request.session[LEFT_BY_IMPORT] = {
        "seller": str(seller.pk),
        "same": [
            {
                "purchase": str(same.purchase.pk),
                "supplier": same.invoice.supplier_nip,
                "number": same.invoice.number,
                "issued_on": str(same.invoice.issued_on),
                "ksef_number": same.invoice.ksef_number,
                "currency": same.invoice.currency,
                "net": str(same.invoice.net),
                "vat": str(same.invoice.vat),
                "total": str(same.invoice.total),
            }
            for same in imported.same
        ],
        "not_imported": [
            {
                "number": invoice.number,
                "supplier": invoice.supplier_name,
                "ksef_number": invoice.ksef_number,
                "why": invoice.not_covered,
            }
            for invoice in imported.not_covered
        ]
        + [{"ksef_number": number} for number in imported.unread],
    }


def _left_by_import(request: AuthenticatedHttpRequest, seller: Seller) -> dict[str, Any]:
    """What the last import left to do on the seller's purchases, until the next one: the invoices not
    imported, and the purchases typed before that KSeF holds too, by their number (`same`) or only by their
    date and total (`alike`), each until a purchase has its KSeF number. One changed since to be alike in
    neither is left out, as the next import adds the invoice."""
    left = request.session.get(LEFT_BY_IMPORT)
    if left is None or left["seller"] != str(seller.pk):
        return {}

    added = set(seller.purchases.exclude(ksef_number="").values_list("ksef_number", flat=True))
    not_imported = [invoice for invoice in left["not_imported"] if invoice["ksef_number"] not in added]

    typed = {str(purchase.pk): purchase for purchase in seller.purchases.filter(from_ksef=False)}
    offered = {each["ksef_number"] for each in left["same"]}
    same: list[dict[str, Any]] = []
    alike: list[dict[str, Any]] = []
    for each in left["same"]:
        purchase = typed.get(each["purchase"])
        # One typed can be offered for two invoices. Saved as one of them, it is not the other.
        if purchase is None or each["ksef_number"] in added or purchase.ksef_number in offered:
            continue

        shown = {
            **each,
            **{name: decimal.Decimal(each[name]) for name in ("net", "vat", "total")},
            "purchase": purchase,
        }
        if purchase.invoice_number.casefold() == each["number"].casefold():
            same.append(shown)
        elif (
            purchase.supplier_vat_number,
            str(purchase.invoice_date),
            purchase.currency,
            purchase.amount,
        ) == (each["supplier"], each["issued_on"], each["currency"], shown["total"]):
            alike.append(shown)

    return {"not_imported": not_imported, "same": same, "alike": alike}


def purchase_create(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The form adding a purchase, and adding it. Saved, it goes to the Purchases tab of the year
    of its month."""
    if request.method != "POST":
        return _purchase_form(request, _vat_payer(request, pk), None)

    # Checked and saved under the write lock, the seller read there: a registration date or first
    # month saved since the form was opened is the one the dates are checked against.
    pdf, refusal = _pdf_sent(request)
    rate = purchases.rate_sent(request.POST)
    with transaction.atomic():
        purchase = Purchase(seller=_vat_payer(request, pk))
        filed = vat.filed_purchases(purchase.seller)
        errors = _store_purchase(request, purchase, pdf, refusal, rate)

    return _purchase_stored(request, purchase, None, errors, filed)


# How many PDFs one account may have read in an hour (`throttle.exceeded`): more than a year's invoices
# added in one go, each read a process of its own that can take seconds.
PURCHASE_READS = 60
TOO_MANY_READS = "Too many PDFs read. Enter the details below, or try again in an hour."


@require_POST
def purchase_read(request: AuthenticatedHttpRequest, pk: str) -> JsonResponse:
    """What the PDF posted fills in the form adding a purchase with, and what to say of the invoice
    (static/js/purchase-pdf.js). Nothing is stored. The form says in the query which note it showed of
    an add-on that reads PDFs. An account that has had too many read is told so in place of what its PDF
    says."""
    seller = _vat_payer(request, pk)
    pdf, refusal = _pdf_sent(request)
    if pdf is None:
        return JsonResponse({"errors": {"file": refusal or purchases.NOT_PDF}})

    if throttle.exceeded(request, "purchase_read", PURCHASE_READS, user=request.user):
        return JsonResponse(dataclasses.asdict(purchase_reading.Reading({}, [TOO_MANY_READS])), status=429)

    _, content = pdf

    reading = purchase_reading.read(seller, content, note_shown=request.GET.get("note", ""))

    return JsonResponse(dataclasses.asdict(reading))


def purchase_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """A purchase, as the form that changes it. Saved, it goes to the Purchases tab of the year of its
    month."""
    if request.method != "POST":
        purchase = vat_payers_purchase(request, pk)
        found = request.GET.get("ksef_number", "")
        # The number an import found the invoice under, filled in to be saved.
        typed = purchase.domestic and not purchase.from_ksef
        offered = found if typed and found != purchase.ksef_number and purchases.ksef_day(found) else ""
        return _purchase_form(request, purchase.seller, purchase, ksef_number=offered)

    pdf, refusal = _pdf_sent(request)
    rate = purchases.rate_sent(request.POST, vat_payers_purchase(request, pk))
    with transaction.atomic():
        purchase = vat_payers_purchase(request, pk)
        filed = vat.filed_purchases(purchase.seller)
        known = purchases.same_invoice(purchase)
        ended = purchase.service_end
        errors = _store_purchase(request, purchase, pdf, refusal, rate)
    response = _purchase_stored(request, purchase, purchase, errors, filed, known=known)

    if not errors and purchase.service_end != ended:
        for correction in purchases.corrections_dated_otherwise(purchase):
            link = format_html(
                '<a href="{}" class="link figures">{}</a>',
                reverse("purchase_edit", kwargs={"pk": correction.pk}),
                correction.invoice_number,
            )
            feedback.warn(
                request, format_html("Check Service period ends on correction {} too. It hasn't changed.", link)
            )

    return response


def _pdf_sent(request: AuthenticatedHttpRequest) -> tuple[tuple[str, bytes] | None, str]:
    """The PDF a form sent in its field `file`, by its name and content, or nothing with why it is
    refused, empty where none was chosen."""
    # Read first, which is when the body is: a file too large is cut off as it comes in
    # (wad/uploads.py), and arrives as none.
    chosen = request.FILES.get("file")
    refusal = uploads.refusal(request)
    if refusal or chosen is None:
        return None, refusal

    content = chosen.read()
    refusal = purchases.pdf_refusal(content)
    if refusal:
        return None, refusal

    return (chosen.name or "invoice.pdf", content), ""


def _store_purchase(
    request: AuthenticatedHttpRequest,
    purchase: Purchase,
    pdf: tuple[str, bytes] | None,
    refusal: str,
    rate: decimal.Decimal | None,
) -> dict[str, str]:
    """Save a purchase as its form sent it, with its PDF, or say what to enter in each field refused, its
    VAT in PLN checked by `rate`. A PDF kept before is replaced by one sent, and removed where the form says so."""
    fields, errors = purchases.submitted(purchase.seller, request.POST, purchase, rate)
    if refusal:
        errors["file"] = refusal
    elif errors and pdf is not None:
        # A browser comes back to the form without the file that was chosen.
        errors["file"] = "Choose the PDF again."
    elif pdf is not None and (no_room := purchases.no_room_for(purchase, pdf[1])):
        errors["file"] = no_room
    if errors:
        return {field: errors[field] for field in sorted(errors, key=purchases.FORM_ORDER.index)}

    purchases.store(purchase, fields)
    if pdf is not None:
        purchases.keep_pdf(purchase, *pdf)
    elif "remove_file" in request.POST:
        PurchaseFile.objects.filter(purchase=purchase).delete()

    return {}


def _purchase_stored(  # noqa: PLR0913
    request: AuthenticatedHttpRequest,
    purchase: Purchase,
    shown: Purchase | None,
    errors: dict[str, str],
    filed: dict[datetime.date, str],
    *,
    known: Sequence[Purchase] = (),
) -> HttpResponse:
    """Answer a purchase's form: the form again where it was refused (`shown` the purchase it
    changes), and otherwise its year's Purchases tab, the purchase converted to PLN once the
    write lock is let go, with a warning where its invoice is on another purchase too, but for those
    it was on before the change (`known`), and for each filed month it changed, `filed` being what those
    stated of purchases before (`vat.filed_purchases`)."""
    if errors:
        return _purchase_form(request, purchase.seller, shown, errors=errors)

    purchases.record_pln(purchase)

    if taxed_on := sorted({other.tax_point for other in purchases.same_invoice(purchase) if other not in known}):
        days = feedback.listed([f"{day:%-d %B %Y}" for day in taxed_on])
        invoice = f"Invoice {purchase.invoice_number} from {purchase.supplier_name}"
        feedback.warn(request, f"{invoice} is already taxed on {days}. If this is a duplicate, delete it.")
    _name_filed_months(request, purchase.seller, vat.filed_months_changed(purchase.seller, filed))

    return redirect("purchase_list", pk=purchase.seller.pk, year=purchase.vat_month.year)


def _purchase_form(
    request: AuthenticatedHttpRequest,
    seller: Seller,
    purchase: Purchase | None,
    *,
    errors: dict[str, str] | None = None,
    ksef_number: str = "",
) -> HttpResponse:
    """Render a purchase's form: as stored, empty for a new one, or as submitted where it was
    refused, with the KSeF number offered for one typed. Cancel goes back to the Purchases tab it was opened from."""
    stored = purchases.stored_form(purchase) if purchase else {}
    # A tick taken off is not sent, so a form refused is read from what was sent alone.
    shown = request.POST if errors else stored
    back_year = (purchase.vat_month.year if purchase else None) or _named_year(request) or today_in_poland().year
    reader = None if purchase else addons.purchase_reader(seller)

    return render(
        request,
        "wad/purchase_form.html",
        {
            "seller": seller,
            "purchase": purchase,
            "errors": errors or {},
            "form_data": request.POST if errors else None,
            **{field: shown.get(field, "") for field in ("deduct", "fixed_asset", "deducted_in")},
            "from_poland": shown.get("supplier_country") == POLAND,
            "ksef_number": ksef_number or stored.get("ksef_number", ""),
            "offered_ksef_number": ksef_number,
            "reader_note": reader.note if reader else "",
            # What the months offered depend on (static/js/purchase-form.js): those filed, the one that deducts
            # the purchase already, and the one that deducts the invoice a correction names.
            "filed": " ".join(f"{month:%Y-%m}" for month in sorted(purchases.months_filed(seller))),
            "stated_in": f"{purchase.vat_month:%Y-%m}" if purchase and purchase.deduct else "",
            "corrected_in": f"{purchase.corrects.vat_month:%Y-%m}" if purchase and purchase.corrects else "",
            "back": reverse("purchase_list", kwargs={"pk": seller.pk, "year": back_year}),
            "back_year": back_year,
            "countries": COUNTRIES,
            "currencies": CURRENCIES,
            "today": today_in_poland(),
        },
    )


@require_POST
def purchase_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Delete a purchase and its PDF, and go back to the Purchases tab of the year of its month."""
    with transaction.atomic():
        purchase = vat_payers_purchase(request, pk)
        if purchase.from_ksef:
            return feedback.refuse(request, purchases.KEPT_FROM_KSEF, "purchase_edit", pk=purchase.pk)
        filed = vat.filed_purchases(purchase.seller)
        purchase.delete()

    feedback.toast(request, f"Purchase {purchase.invoice_number} deleted.")
    _name_filed_months(request, purchase.seller, vat.filed_months_changed(purchase.seller, filed))

    return redirect("purchase_list", pk=purchase.seller.pk, year=purchase.vat_month.year)


@require_GET
def purchase_pdf(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The PDF kept with a purchase, unchanged, as a download: it is the user's file, so no browser
    is asked to open it here."""
    purchase = vat_payers_purchase(request, pk)
    kept = get_object_or_404(PurchaseFile, purchase=purchase)

    response = HttpResponse(bytes(kept.content), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=kept.name)

    return response


@require_GET
def vat_ue_list(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The year's VAT-UE returns, the VAT-UE tab of the year: each month with services to EU
    businesses or a return kept for it, what it comes to, when it is due and where it stands.

    Each month links to its own page, where its return is produced and recorded.
    """
    seller = taxpayer(request, pk)
    today = today_in_poland()
    holidays, stale = _return_holidays(year)

    months = [
        {"month": month, "standing": standing, **_month_chip(standing, today, correction="VAT-UEK due")}
        for month, standing in vatue.standings(seller, year, holidays, today).values()
    ]

    return render(
        request,
        "wad/vat_ue_list.html",
        {
            "seller": seller,
            "months": months,
            # A year that lists nothing states the Overview's reason in place of an empty list.
            "listed": obligations.lists(seller, year),
            "holidays_stale": stale,
            "today": today,
            **_tax_year_header(request, seller, year, "vat_ue_list"),
        },
    )


def _month_chip(standing: vatue.Standing | vat.Standing, today: datetime.date, *, correction: str) -> dict[str, str]:
    """The chip a month's VAT-UE or JPK_V7M is shown with: its class and its words, `correction` for
    one that has to be corrected."""
    filed = standing.filed
    words = {
        vatue.Status.NOTHING: "Nothing to report",
        vatue.Status.NOT_DUE: "Not due yet",
        vatue.Status.DUE: f"Due {standing.due_on:%-d %b}",
        vatue.Status.FILED: f"Filed {filed.filed_on:%-d %b}" if filed and filed.filed_on else "Filed",
        vatue.Status.CORRECTION: correction,
    }
    late = (today - standing.due_on).days
    text = words.get(standing.status, f"{late} day{pluralize(late)} late")

    return {"chip": MONTH_CHIPS[standing.status], "chip_text": text}


@require_GET
def vat_ue_month(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """One month's VAT-UE: the rows it states, its returns, and the steps to produce and file one.

    The return the page is about is the month's newest, unless an earlier one is still with the
    gateway. Before one is produced the page states the rows the month comes to now. Once one is
    filed and the month changes, it offers the VAT-UEK that takes what was filed to what the month
    is now.
    """
    seller = taxpayer(request, pk)
    _month_exists(month)
    today = today_in_poland()
    holidays, stale = _return_holidays(year)

    # A PLN figure that NBP has already published a rate for is filled in on the way, as the
    # register's page fills it, so a month is not refused for a gap nobody has to decide on.
    fill_gaps([sale for sale in vatue.sales(seller, year, month) if sale.is_issued], year, payments=False)

    release_lapsed_claims(VatUeReturn, seller.pk, year=year, month=month)
    read = vatue.month(seller, year, month)
    documents = list(seller.vat_ue_returns.filter(year=year, month=month))
    waiting = next((each for each in documents if each.is_in_flight), None)
    document = waiting or (documents[0] if documents else None)
    standing = vatue.standing(read, documents, due_on=vatue.due_on(year, month, holidays), today=today)

    produce_reason = _vat_ue_reason(seller, read, documents)
    correction = standing.filed is not None
    unfiled = document if document is not None and not document.is_filed else None
    registered_from = seller.vat_ue_registered_from

    return render(
        request,
        "wad/vat_ue_month.html",
        {
            "seller": seller,
            "year": year,
            "month": read,
            "standing": standing,
            "document": document,
            "purpose": _vat_ue_purpose(document) if document else "",
            "outdated": _vat_ue_outdated_notice(document, read) if document is not None else "",
            "filed_elsewhere": document is not None and document.is_filed and not document.is_accepted,
            # What the dialog deleting a record made by hand sends.
            "unrecords": {"vat_ue_return": document.pk, "after": document.pk, "unrecord": 1} if document else {},
            # What the month owes next: a VAT-UE, or a VAT-UEK once one is filed.
            "correction": correction,
            "form_name": vatue.FORMS[vatue.Purpose.CORRECTION if correction else vatue.Purpose.FIRST].code,
            "produce_reason": produce_reason,
            # Filing in e-Urząd Skarbowy is what is left to do, and not producing, once the month is over.
            "files_elsewhere": (
                today >= read.ends
                and not standing.is_settled
                and not read.waits
                and (bool(read.goes_elsewhere) or not vatue.has_form(year, month))
            ),
            # Shown beside Produce, which a return leaving out a buyer would be false data without.
            "uninvoiced": vatue.uninvoiced(seller, read) if not produce_reason else [],
            # A month with a sale to an EU business owed a registration before its first service.
            "unregistered": read.sold and (registered_from is None or registered_from >= read.ends),
            "registration_url": VAT_UE_REGISTRATION_URL,
            "vies_url": VIES_URL,
            # Not offered again once refused because a return for the month is filed, which a send
            # can only repeat.
            "refused_as_filed": document is not None and edeklaracje.refused_as_filed(document),
            # The year the authorising figure comes from, two before the one the return is sent in.
            "authorising_year": today.year - 2,
            # A return the gateway has held this long may be settled by hand.
            "waited_long": document is not None and waited_long(document),
            "earliest_filed_on": _month_earliest_filed_on(document, standing.filed, read),
            # A return filed elsewhere is recorded once the month is over, while one is owed, none
            # produced here stands unfiled, and no invoice is still to be issued, deleted or given a
            # PLN figure; a correction filed elsewhere, once one is filed. Where an invoice sends the
            # month elsewhere, Filed elsewhere stops tracking it, and is the only one offered.
            "record_offered": (
                today >= read.ends
                and not standing.is_settled
                and standing.is_tracked
                and unfiled is None
                and not read.waits
            ),
            # Where the month goes to e-Urząd Skarbowy and still owes a return, Filed elsewhere above
            # stops tracking it instead.
            "untrack_offered": (
                standing.filed is not None
                and standing.is_tracked
                and unfiled is None
                and not read.waits
                and (standing.is_settled or not read.goes_elsewhere)
            ),
            "returns": [(each, _vat_ue_purpose(each), _hand_label(each, documents)) for each in documents],
            # What the record that stopped tracking was, for the notice saying so.
            "untracked_as": _hand_label(standing.filed, documents) if standing.filed else "",
            "chip": _month_chip(standing, today, correction="VAT-UEK due"),
            "upo_title": f"UPO for VAT-UE for {read.name}",
            "shown": _vat_ue_shown(read.rows),
            "holidays_stale": stale,
            "today": today,
            **_tax_year_header(request, seller, year, "vat_ue_list"),
        },
    )


def _month_exists(month: int) -> None:
    """Find nothing for a month that is not one."""
    if not 1 <= month <= obligations.DECEMBER:
        raise Http404


def _vat_ue_purpose(document: VatUeReturn) -> str:
    """What a document is, in the words the page states it in. One recorded by hand holds no
    document to say."""
    if document.is_recorded_by_hand:
        return ""

    return vatue.FORMS[vatue.purpose_of(bytes(document.xml))].code


def _hand_label(document: VatUeReturn | VatReturn, documents: Sequence[VatUeReturn] | Sequence[VatReturn]) -> str:
    """What a document recorded by hand is called on the month's page: one recorded after another
    was filed is a correction filed elsewhere, any other a first one."""
    earlier = any(each.is_filed and each.created_at < document.created_at for each in documents)

    return "Corrected elsewhere" if earlier else "Filed elsewhere"


def _vat_ue_outdated(document: VatUeReturn, read: vatue.Month) -> bool:
    """Whether a document not yet filed no longer states what the month needs: its rows are not
    the month's now, or an invoice without a row or VIES's answer has come to send the month
    elsewhere, or it corrects a filed document another has superseded since, or it is a first
    return and one is filed since."""
    if not document.is_sendable or document.is_recorded_by_hand or document.may_have_arrived:
        return False

    if vatue.kept(document.rows) != read.rows or read.goes_elsewhere:
        return True

    if is_correction(document):
        return document.is_on_stale_baseline()

    return VatUeReturn.objects.filter(seller=document.seller, state=VatUeReturn.State.FILED, **document.period).exists()


def _vat_ue_outdated_notice(document: VatUeReturn, read: vatue.Month) -> str:
    """What a document the month moved on from says, or nothing for any other."""
    if not _vat_ue_outdated(document, read):
        return ""

    return OUTDATED_VAT_UE_ELSEWHERE if read.goes_elsewhere else OUTDATED_VAT_UE


def _vat_ue_reason(seller: Seller, read: vatue.Month, documents: list[VatUeReturn]) -> str:
    """Why the month's next return cannot be produced now, or nothing where it can.

    Said under the greyed button, which `vat_ue_create` refuses for the same reasons.
    """
    if today_in_poland() < read.ends:
        return f"From {read.ends:%-d %B %Y}."

    if any(document.is_in_flight for document in documents):
        return f"The Ministry is still processing a return for {read.name}."

    filed = vatue.latest_filed(documents)
    if filed is not None and filed.stops_tracking:
        return "File any correction in e-Urząd Skarbowy."

    # A month filed as it stands needs nothing, whatever VIES has said of a buyer since: its answer
    # comes later than the month, and a number gone invalid does not undo what was filed.
    if filed is not None and not read.waits and not read.elsewhere and vatue.kept(filed.rows) == read.rows:
        return _vat_ue_unneeded(read, filed)

    return vatue.refusal(seller, read) or _vat_ue_unneeded(read, filed)


def _vat_ue_unneeded(read: vatue.Month, filed: VatUeReturn | None) -> str:
    """Why the month needs no return now, or nothing where it needs one: nothing to report, or the
    month is what was filed."""
    if filed is None and not read.rows:
        return f"Nothing to report for {read.name}."

    if filed is not None and vatue.kept(filed.rows) == read.rows:
        return "Already filed, and nothing has changed since."

    return ""


@require_POST
def vat_ue_create(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Produce the month's next return and keep it: a VAT-UE where none is filed, otherwise the
    VAT-UEK taking the latest filed one to what the month is now.

    Validated against the published schema before anything is stored, as a PIT-28 is. Where a
    contract with an EU business has no invoice for the month yet, the form asks for a tick saying
    nothing else is to be reported (`complete`). The form names the document it was drawn beside
    (`after`), so a second press or another tab gets no second draft (`_store_vat_ue`).

    Each row's VAT number is checked in VIES again first, outside the transaction, where nothing
    else stands in the way (`vatue.recheck`); a number VIES says is not valid is then refused, and
    one it gave no answer for is produced and said on the page.
    """
    seller = taxpayer(request, pk)
    _month_exists(month)
    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    release_lapsed_claims(VatUeReturn, seller.pk, year=year, month=month)
    read = vatue.month(seller, year, month)
    documents = list(seller.vat_ue_returns.filter(year=year, month=month))
    # No answer does not stop the return: VIES and the member states' registers are down for hours at a
    # time, and the 25th does not move for them.
    if not _vat_ue_reason(seller, read, documents):
        vatue.recheck(read.lines)

    complete = request.POST.get("complete") is not None
    refusal = _store_vat_ue(
        seller, year, month, drawn_beside=str(request.POST.get("after", "")).strip(), complete=complete
    )
    if refusal == UNINVOICED_REFUSAL:
        return feedback.refuse(request, refusal, "vat_ue_month", **page, field="complete")
    if refusal:
        return feedback.refuse(request, refusal, "vat_ue_month", **page)

    return redirect("vat_ue_month", **page)


UNINVOICED_REFUSAL = "Tick the box to confirm there is nothing else to report."


def _store_vat_ue(seller: Seller, year: int, month: int, *, drawn_beside: str, complete: bool) -> str:
    """Produce the month's next return and keep it, or say why not, the whole sentence.

    Read and written inside one transaction, which on this database takes the write lock first:
    an invoice issued since, or a return filed or produced meanwhile, each decide what this one is,
    or whether there is one.
    """
    with transaction.atomic():
        read = vatue.month(seller, year, month)
        documents = list(seller.vat_ue_returns.filter(year=year, month=month))
        refusal = _vat_ue_reason(seller, read, documents)
        if refusal:
            return feedback.not_done("produced", refusal)

        newest = documents[0] if documents else None
        if (str(newest.pk) if newest else "") != drawn_beside or (newest is not None and not newest.is_filed):
            return (
                f"Not produced: VAT-UE for {read.name} has changed since you opened this page. Check it and try again."
            )

        if vatue.uninvoiced(seller, read) and not complete:
            return UNINVOICED_REFUSAL

        filed = vatue.latest_filed(documents)
        try:
            if filed is None:
                xml = vatue.render(seller, year, month, read.rows)
            else:
                xml = vatue.render_correction(seller, year, month, vatue.kept(filed.rows), read.rows)
            vatue.validate(xml)
        except vatue.UnfilableError as error:
            return feedback.not_done("produced", error)
        except SchemaValidationError as error:
            # The validator's message quotes what the return holds, the taxpayer's details among
            # it, so neither the log nor the page carries it.
            logger.error("A VAT-UE for seller %s failed its schema at %s", seller.pk, ", ".join(error.elements))  # noqa: TRY400
            return _return_schema_refusal(error)

        VatUeReturn.objects.create(
            seller=seller,
            year=year,
            month=month,
            xml=xml,
            xml_sha256=hashlib.sha256(xml).hexdigest(),
            produced_at=now_in_poland().astimezone(datetime.UTC),
            rows=vatue.stored(read.rows),
            based_on=filed,
        )

    return ""


def _taxpayers_vat_ue(request: AuthenticatedHttpRequest, pk: str) -> VatUeReturn:
    """The VAT-UE of this user's with that id, where its seller's taxes are kept here, as
    `_taxpayers_return` finds a PIT-28."""
    document = _owned(request, VatUeReturn, pk)
    if not document.seller.keeps_taxes:
        raise Http404

    return document


@require_GET
def vat_ue_download(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The stored bytes of a VAT-UE or a VAT-UEK produced here, unchanged. One recorded by hand has
    none."""
    document = _taxpayers_vat_ue(request, pk)
    if document.is_recorded_by_hand:
        raise Http404

    xml = bytes(document.xml)
    response = HttpResponse(xml, content_type="application/xml")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=vatue.filename(document.seller.nip, document.year, document.month, vatue.purpose_of(xml)),
    )

    return response


@require_POST
def vat_ue_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard a return produced by mistake (`_delete_return`)."""
    document = _taxpayers_vat_ue(request, pk)

    return _delete_return(request, document, "vat_ue_month", {"pk": document.seller.pk, **document.period})


@require_POST
def vat_ue_send(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Send this VAT-UE or VAT-UEK through e-Deklaracje, authorised with the taxpayer's own figures,
    as `tax_return_send` sends a PIT-28: only the month's newest, the przychód is the whole of what
    is asked for, and it is not kept.

    The gateway takes the return and processes it afterwards, so this ends with it in flight; what
    became of it is established by asking (`vat_ue_status`).
    """
    document = _taxpayers_vat_ue(request, pk)

    newest = VatUeReturn.objects.filter(seller=document.seller, **document.period).first()
    if newest is None or newest.pk != document.pk:
        message = f"{document.title} has changed since you opened this page. Check it and try again."
        return JsonResponse({**_filing_state(document), "error": message}, status=409)

    return _send_document(
        request,
        document,
        lambda revenue: edeklaracje.send(document, revenue=revenue, refusal=_vat_ue_outdated_refusal),
    )


def _vat_ue_outdated_refusal(document: VatUeReturn) -> str:
    """What stops a VAT-UE from being sent because the month moved since it was produced, or
    nothing, read under the lock that claims the send (`edeklaracje.send`)."""
    read = vatue.month(document.seller, document.year, document.month)

    return _vat_ue_outdated_notice(document, read)


@require_POST
def vat_ue_status(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Ask e-Deklaracje what became of a VAT-UE it is holding, and record the answer, as
    `tax_return_status` asks after a PIT-28."""
    document = _taxpayers_vat_ue(request, pk)

    return _ask_after(document, lambda: edeklaracje.resolve(document))


@require_POST
def vat_ue_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Record by hand that a month's return was filed elsewhere, and the UPO that came back.

    Elsewhere is e-Urząd Skarbowy, or the Ministry's own tool for sending the downloaded file.
    Naming the month's return (`vat_ue_return`) records that one as sent. Naming none records a
    return of which nothing is kept but the date, the UPO and the rows the month came to when it
    was recorded, which are what a later VAT-UEK corrects; or, with
    `untrack`, a correction filed elsewhere after which the month is no longer tracked here, its
    rows being ones this cannot state. No date takes the record off again: one recorded by hand
    goes, and one produced here is unfiled again.

    Refused while the gateway holds the return, and once it has accepted it, for the reasons
    `tax_return_record` is.
    """
    seller = taxpayer(request, pk)
    _month_exists(month)
    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    document = _named_document(seller.vat_ue_returns.filter(year=year, month=month), request.POST.get("vat_ue_return"))

    # The long-wait form names the send it was drawn for by its reference; no other form settles a
    # return in flight.
    sent = str(request.POST.get("reference", "")).strip()
    if document is not None and (
        (document.is_in_flight and not (sent and waited_long(document))) or document.is_accepted
    ):
        refusal = IN_FLIGHT_RETURN if document.is_in_flight else ACCEPTED_RETURN
        return feedback.refuse(request, refusal, "vat_ue_month", **page)

    # The form stopping the checks names its fields apart from the one beside it.
    field = "untrack_filed_on" if request.POST.get("untrack") is not None else "filed_on"
    typed = {field: str(request.POST.get("filed_on", "")).strip()}
    read = vatue.month(seller, year, month)
    documents = list(seller.vat_ue_returns.filter(year=year, month=month))
    standing = vatue.standing(read, documents, due_on=vatue.due_on(year, month, set()), today=today_in_poland())
    earliest = _month_earliest_filed_on(document, standing.filed, read)
    filed_on = None
    if request.POST.get("unrecord") is None:
        filed_on, refusal = _filing_date(typed[field], earliest)
        if refusal:
            return feedback.refuse(request, refusal, "vat_ue_month", **page, field=field, typed=typed)

    upo = str(request.POST.get("upo", "")).strip()[:MAX_UPO_LENGTH]
    drawn_beside = str(request.POST.get("after", "")).strip()
    if document is None:
        record = HandRecord(filed_on=filed_on, upo=upo, untrack=request.POST.get("untrack") is not None)
        refusal = _record_vat_ue_by_hand(
            seller, read, drawn_beside=drawn_beside, shown=str(request.POST.get("rows", "")), record=record
        )
    else:
        refusal = _record_vat_ue(document, drawn_beside=drawn_beside, sent=sent, filed_on=filed_on, upo=upo)

    if refusal:
        return feedback.refuse(request, refusal, "vat_ue_month", **page)

    return redirect("vat_ue_month", **page)


def _named_document[Document: TaxDocument](kept: QuerySet[Document], named: object) -> Document | None:
    """The document among a period's the form names by id, nothing where it names none; 404 for an
    id that is not one of them, or not an id at all."""
    if not named:
        return None

    try:
        key = uuid.UUID(str(named))
    except ValueError as error:
        raise Http404 from error

    return get_object_or_404(kept, pk=key)


def _filing_date(typed: str, earliest: datetime.date) -> tuple[datetime.date | None, str]:
    """The day a form says a document was filed on, or why it can't be one."""
    try:
        filed_on = _optional_date(typed)
    except ValueError:
        filed_on = None

    if filed_on is None:
        return None, "Enter a valid date."

    if not earliest <= filed_on <= today_in_poland():
        return None, f"Enter a date from {earliest:%-d %B %Y} to today."

    return filed_on, ""


def _month_earliest_filed_on(
    document: VatUeReturn | VatReturn | None, filed: VatUeReturn | VatReturn | None, read: vatue.Month | vat.Month
) -> datetime.date:
    """The earliest day a month's document can be recorded as filed on: the day it was produced; or,
    for one filed elsewhere, the first day after the month, and for a correction the day the one it
    corrects (`filed`) was filed, so the month's documents are filed in the order they were recorded."""
    if document is not None and document.produced_at and not document.is_filed:
        return _produced_on(document)

    return max(read.ends, filed.filed_on) if filed is not None and filed.filed_on else read.ends


def _vat_ue_changed(read: vatue.Month) -> str:
    return f"Not recorded: VAT-UE for {read.name} has changed since you opened this page. Check it and try again."


class HandRecord(NamedTuple):
    """A return filed elsewhere, as the form records it: the day, the UPO, and whether it is the
    correction after which the month is no longer tracked here."""

    filed_on: datetime.date | None
    upo: str
    untrack: bool


def _vat_ue_shown(rows: Sequence[vatue.Row]) -> str:
    """The rows a page was drawn with, as its form sends them back to be compared with the month's
    rows under the lock."""
    return json.dumps(vatue.stored(rows))


def _record_vat_ue_by_hand(
    seller: Seller, read: vatue.Month, *, drawn_beside: str, shown: str, record: HandRecord
) -> str:
    """Record a return filed elsewhere, or say why not: the month's first, a correction of its filed
    one, or with `untrack` one after which the month is no longer tracked here: a correction this
    cannot state, or any return of a month an invoice sends elsewhere, whose rows here are short of
    what was filed. Not while an invoice of the month is still to be issued, deleted or converted.

    Its rows are the month's as the page showed them (`shown`), read again under the lock: a month
    whose rows moved since the page was drawn is refused, as is one beside a return produced and
    not filed, which the form names instead.
    """
    filed_on = record.filed_on
    if filed_on is None:
        return ""

    with transaction.atomic():
        documents = list(seller.vat_ue_returns.filter(year=read.year, month=read.month))
        newest = documents[0] if documents else None
        now = vatue.month(seller, read.year, read.month)
        filed = vatue.latest_filed(documents)
        unfiled = any(not document.is_filed for document in documents)
        moved = filed is not None and filed.filed_on is not None and filed_on < filed.filed_on
        if unfiled or moved or _vat_ue_shown(now.rows) != shown or (str(newest.pk) if newest else "") != drawn_beside:
            return _vat_ue_changed(read)

        # An invoice still to be issued, deleted or converted is waited for. One that sends the
        # month elsewhere leaves its rows here short of what was filed, so the month is recorded as
        # no longer tracked here. Otherwise that needs a filed return for the correction filed
        # elsewhere to correct.
        if now.waits:
            return feedback.not_done("recorded", now.waits[0])
        if now.goes_elsewhere and not record.untrack:
            return feedback.not_done("recorded", now.goes_elsewhere[0])
        if record.untrack and filed is None and not now.goes_elsewhere:
            return _vat_ue_changed(read)

        VatUeReturn.objects.create(
            seller=seller,
            year=read.year,
            month=read.month,
            state=VatUeReturn.State.FILED,
            filed_on=filed_on,
            upo=record.upo,
            rows=None if record.untrack else vatue.stored(now.rows),
        )

    return ""


def _record_vat_ue(
    document: VatUeReturn, *, drawn_beside: str, sent: str, filed_on: datetime.date | None, upo: str
) -> str:
    """Record a return as filed elsewhere, or as not filed after all, or say why not, as
    `_record_return` records a PIT-28: only while it is still the month's newest, and conditional
    on its state, so a send or an acceptance meanwhile is not overwritten. A return the gateway has
    held for longer than `LONG_WAIT` is settled only by the form drawn for that send (`sent`)."""
    with transaction.atomic():
        newest = VatUeReturn.objects.filter(seller=document.seller, **document.period).first()
        if newest is None or str(newest.pk) != drawn_beside or newest.pk != document.pk:
            return _vat_ue_changed(vatue.Month(document.year, document.month))

        if sent:
            if not record_long_wait(document, sent=sent, filed_on=filed_on, upo=upo):
                return _vat_ue_changed(vatue.Month(document.year, document.month))
            return ""

        standing = (
            VatUeReturn.objects.filter(pk=document.pk)
            .exclude(state=VatUeReturn.State.SENDING)
            .exclude(VatUeReturn.accepted())
        )
        if filed_on is None and document.is_recorded_by_hand:
            recorded, _ = standing.delete()
        else:
            recorded = standing.update(
                filed_on=filed_on,
                upo=upo,
                state=VatUeReturn.State.FILED if filed_on else VatUeReturn.State.PRODUCED,
            )

    if recorded:
        return ""

    # Claimed for sending, or accepted, before the lock was taken.
    return ACCEPTED_RETURN if VatUeReturn.objects.get(pk=document.pk).is_accepted else IN_FLIGHT_RETURN


# The chip of a month whose filed JPK_V7M no longer states what the month comes to.
VAT_CORRECTION = "Correction needed"

# The declaration's fields in words, two of them naming the month before and the month after.
VAT_FIGURES = {
    "P_10": "VAT-exempt sales in Poland",
    "P_11": "Sales abroad",
    "P_12": "Of which to EU businesses",
    "P_19": "Sales in Poland with 23% VAT",
    "P_20": "VAT on sales in Poland",
    "P_27": "Purchases from outside the EU",
    "P_28": "VAT on purchases from outside the EU",
    "P_29": "Purchases from EU businesses",
    "P_30": "VAT on purchases from EU businesses",
    "P_37": "Total net",
    "P_38": "Total VAT",
    "P_39": "Excess carried over from {before}",
    "P_40": "Fixed assets deducted",
    "P_41": "VAT on fixed assets deducted",
    "P_42": "Purchases deducted",
    "P_43": "VAT on purchases deducted",
    "P_48": "Total VAT deducted",
    "P_51": "VAT to pay",
    "P_53": "Excess VAT",
    "P_54": "Refund to your bank account",
    "P_560": "Refund due within 40 days",
    "P_58": "Refund due within 180 days",
    "P_62": "Excess carried over to {after}",
}
# Beside fixed assets, which P_40 and P_41 state apart.
VAT_FIGURES_BESIDE_FIXED_ASSETS = {
    "P_42": "Other purchases deducted",
    "P_43": "VAT on other purchases deducted",
}


@require_GET
def vat_list(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The VAT tab of the year: each month up to the current one with a JPK_V7M to file, its VAT to
    pay, as filed or as the month stands until then, when it is due and where it stands, filed and
    paid."""
    seller = _vat_payer(request, pk)
    today = today_in_poland()
    holidays, stale = _return_holidays(year)
    owed = vat_payments.year_owed(seller, year, holidays, today)
    months = [{"owing": owing, "chips": _vat_chips(owing, today)} for owing in owed.values()]

    return render(
        request,
        "wad/vat_list.html",
        {
            "seller": seller,
            "months": months,
            "holidays_stale": stale,
            "today": today,
            **_tax_year_header(request, seller, year, "vat_list"),
        },
    )


def _vat_chips(owing: vat_payments.Owed, today: datetime.date) -> list[dict[str, str]]:
    """The chips a month's VAT is shown with: where its JPK_V7M stands, and its payment, once it is
    made or the file is filed."""
    chips = [_month_chip(owing.standing, today, correction=VAT_CORRECTION)]

    if owing.is_settled and owing.payments:
        chips.append({"chip": "chip-paid", "chip_text": "Paid"})
    elif owing.rest and owing.standing.filed:
        chips.append({"chip": "chip-overdue" if today > owing.due_on else "chip-due", "chip_text": "Unpaid"})

    return chips


@require_GET
def vat_month(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """One month's JPK_V7M: its sales and purchases, the declaration's figures, its files, and the
    steps to produce and file one and to pay its VAT. Nothing for a month not kept here that has no
    file."""
    seller = _vat_payer(request, pk)
    _month_exists(month)
    today = today_in_poland()
    holidays, stale = _return_holidays(year)

    release_lapsed_claims(VatReturn, seller.pk)
    documents = list(seller.vat_returns.filter(year=year, month=month))
    if not vat.has_page(seller, datetime.date(year, month, 1)):
        raise Http404

    _fill_vat_gaps(seller, year, month)
    read = vat.month(seller, year, month)
    document = next(iter(documents), None)
    standing = vat.standing(read, documents, due_on=vatue.due_on(year, month, holidays), today=today)
    filed = standing.filed
    produce_reason = vat.refusal(seller, read, documents)
    # A file not filed yet states the refund chosen for it, until the month moves on from it.
    if document and not document.is_filed and not any(vat.changed(read, document)):
        read = dataclasses.replace(read, refund=document.refund)
    # A month recorded by hand is not read here again, but for the VAT it takes over.
    carry_moved = filed is not None and filed.is_recorded_by_hand and standing.status is vatue.Status.CORRECTION
    owing = vat_payments.owed(read, standing, seller.vat_payments.filter(covers=read.date))

    return render(
        request,
        "wad/vat_month.html",
        {
            "seller": seller,
            "month": read,
            "standing": standing,
            "document": document,
            "form_name": _vat_form(document) if document else "",
            "outdated": _vat_outdated_notice(document, read, filed) if document else "",
            # A file the gateway has held this long may be settled by hand.
            "waited_long": document is not None and waited_long(document),
            # The year the authorising figure comes from, two before the one the file is sent in.
            "authorising_year": today.year - 2,
            "produce_reason": produce_reason,
            # Shown beside Produce, which a file leaving out a buyer or a purchase would be false data
            # without.
            "uninvoiced": [
                (contract, contract.invoiced_elsewhere(read.date)) for contract in vat.uninvoiced(seller, read)
            ]
            if not produce_reason
            else [],
            "payment_dates_missing": vat.payment_dates_missing(seller, read) if not produce_reason else [],
            # What the month's first file can carry over or ask back.
            "excess": read.excess if not produce_reason and filed is None else 0,
            "lines": vatue.lines(read.invoices),
            "charges_vat": any(invoice.vat_rate for invoice in read.invoices),
            "vies_url": VIES_URL,
            "asks_carry": vat.asks_carry(seller, read),
            "before": read.date - datetime.timedelta(days=1),
            "carry_moved": carry_moved,
            # Filing elsewhere is what is left to do, and not producing: not before the month is over,
            # nor before the VAT it takes over is known, which Produce asks for.
            "files_elsewhere": (
                today >= read.ends
                and read.carried_in is not None
                and not standing.is_settled
                and (bool(read.goes_elsewhere) or carry_moved)
            ),
            # What the dialog deleting a record made by hand sends.
            "unrecords": {"vat_return": document.pk, "after": document.pk, "unrecord": 1} if document else {},
            "earliest_filed_on": _month_earliest_filed_on(document, filed, read),
            # A first file or a correction filed elsewhere, once the month is over, the VAT it takes
            # over is known, and no file produced here is left to file.
            "record_offered": (
                vat.covers(seller, read.date)
                and today >= read.ends
                and read.carried_in is not None
                and all(each.is_filed for each in documents)
            ),
            "figures": _vat_figures(read, filed),
            "owing": owing,
            "interest_from": owing.interest_from(today),
            "transfer": {
                "symbol": tax_payments.VAT_SYMBOL,
                "title": tax_payments.transfer_title(seller, read.date, tax_payments.VAT_SYMBOL),
                # Ungrouped, as a bank's field takes it.
                "amount": f"{owing.rest:.2f}" if owing.rest else "",
            },
            "documents": [(each, _vat_form(each), _hand_label(each, documents)) for each in documents],
            "chip": _month_chip(standing, today, correction=VAT_CORRECTION),
            "holidays_stale": stale,
            "today": today,
            **_tax_year_header(request, seller, year, "vat_list"),
        },
    )


def _fill_vat_gaps(seller: Seller, year: int, month: int) -> None:
    """Convert the month's invoices and purchases without a PLN amount, where NBP has a rate by now.
    Asks NBP, so never inside a transaction."""
    sold = vatue.by_tax_month(Invoice.objects.filter(seller=seller, seller_country=POLAND), year).get(month, [])
    fill_gaps([invoice for invoice in sold if invoice.is_issued], year, payments=False)
    purchases.fill_gaps([each for each in purchases.in_year(seller, year) if each.vat_month.month == month])


def _vat_form(document: VatReturn) -> str:
    """What a file is, in the words the page names it in. One recorded by hand holds nothing to say."""
    if document.is_recorded_by_hand:
        return ""

    return "JPK_V7M correction" if is_correction(document) else "JPK_V7M"


# The declaration's fields that are a choice, stated as 1 and not as an amount.
VAT_CHOICES = ("P_560", "P_58")


def _vat_figures(read: vat.Month, filed: VatReturn | None) -> list[tuple[str, str, int | None]]:
    """The declaration's fields, each with its words and its amount, or none for a choice: as recorded
    for a month filed elsewhere, otherwise as the month stands, and none while something stands in the
    way. What VIES says of a buyer since does not take a filed month's away."""
    if filed is not None and filed.is_recorded_by_hand:
        recorded = {
            "P_39": filed.carried_in,
            "P_51": filed.to_pay,
            "P_54": filed.refund,
            "P_62": filed.carried_over,
        }
        stated = {field: amount for field, amount in recorded.items() if amount or field == "P_51"}
    else:
        in_the_way = (*read.waits, *read.elsewhere) if filed is not None else read.refusals
        stated = {} if in_the_way else read.declaration

    words = VAT_FIGURES | VAT_FIGURES_BESIDE_FIXED_ASSETS if "P_40" in stated else VAT_FIGURES
    named = {"before": f"{read.date - datetime.timedelta(days=1):%B}", "after": f"{read.ends:%B}"}

    return [
        (field, words[field].format(**named), None if field in VAT_CHOICES else amount)
        for field, amount in stated.items()
    ]


def _vat_outdated_notice(document: VatReturn, read: vat.Month, filed: VatReturn | None) -> str:
    """What a file not filed yet says where it should not be filed as it is, or nothing: the month
    moved on from it, stating something else now, going elsewhere or having another file filed
    since, or waits for something that may still change what it states, a file of the month before
    still with the Ministry among it."""
    if not document.is_sendable or document.is_recorded_by_hand:
        return ""

    if read.goes_elsewhere:
        return OUTDATED_VAT_ELSEWHERE

    superseded = document.based_on_id != (filed.pk if filed else None)

    if superseded or any(vat.changed(read, document)):
        return OUTDATED_VAT

    return WAITING_VAT.format(wait=read.waits[0]) if read.waits else vat.claim_refusal(document)


@require_POST
def vat_create(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Produce the month's next JPK_V7M, its first or a correction (`vat.produce`).

    The VAT number of each buyer in the EU is checked in VIES again first, as `vat_ue_create` does."""
    seller = _vat_payer(request, pk)
    _month_exists(month)
    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    # Only what was sent: the hidden amount is not, and keeps what it holds.
    fields = ("excess", "asked_back", "complete")
    typed = {name: str(request.POST[name]).strip() for name in fields if name in request.POST}
    asks_refund = typed.get("excess") == "refund"
    refund = _whole_zlote(typed.get("asked_back", "")) if asks_refund else 0
    if refund is None or (asks_refund and not refund):
        return feedback.refuse(request, vat.REFUND_REFUSAL, "vat_month", **page, field="asked_back", typed=typed)

    release_lapsed_claims(VatReturn, seller.pk)
    documents = list(seller.vat_returns.filter(year=year, month=month))
    read = vat.month(seller, year, month)
    if not vat.refusal(seller, read, documents):
        vatue.recheck(vatue.lines(read.invoices))

    try:
        refusal = vat.produce(
            seller,
            year,
            month,
            drawn_beside=str(request.POST.get("after", "")).strip(),
            complete="complete" in typed,
            refund=refund,
        )
    except SchemaValidationError as error:
        # The validator's message quotes what the file holds, the taxpayer's details among it, so
        # neither the log nor the page carries it.
        logger.error("A JPK_V7M for seller %s failed its schema at %s", seller.pk, ", ".join(error.elements))  # noqa: TRY400
        refusal = _schema_refusal()

    if refusal:
        field = {vat.UNCONFIRMED_REFUSAL: "complete", vat.REFUND_REFUSAL: "asked_back"}.get(refusal, "")
        return feedback.refuse(request, refusal, "vat_month", **page, field=field, typed=typed)

    return redirect("vat_month", **page)


@require_POST
def vat_carry(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Keep the excess VAT the last JPK_V7M filed elsewhere carried over, which the first month kept
    here takes over (`vat.asks_carry`)."""
    _month_exists(month)
    typed = {"vat_carried_in": str(request.POST.get("vat_carried_in", "")).strip()}
    carried_in = _whole_zlote(typed["vat_carried_in"])

    # Checked and saved under the write lock, the seller read there: a first month moved since the
    # page was read takes over another month's excess.
    with transaction.atomic():
        seller = _vat_payer(request, pk)
        if not vat.asks_carry(seller, vat.Month(year, month)):
            raise Http404

        if carried_in is not None:
            Seller.objects.filter(pk=seller.pk).update(vat_carried_in=carried_in)

    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
    if carried_in is None:
        return feedback.refuse(request, WHOLE_ZLOTE, "vat_month", **page, field="vat_carried_in", typed=typed)

    return redirect("vat_month", **page)


WHOLE_ZLOTE = "Enter an amount in whole złote."


# The amounts a month filed elsewhere is recorded with, in the form's order: P_39, P_51, P_54 and P_62.
VAT_AMOUNTS = ("carried_in", "to_pay", "refund", "carried_over")


def _whole_zlote(typed: str) -> int | None:
    """An amount typed in whole złote, its thousands parted by spaces or not, or nothing where it is
    not one, or has more digits than the form's TKwotaC takes."""
    digits = "".join(typed.split())

    return int(digits) if re.fullmatch(r"[0-9]{1,14}", digits) else None


@require_POST
def vat_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Record by hand that a month's JPK_V7M was filed elsewhere, and the UPO that came back.

    Naming a file produced here (`vat_return`) records that one, or with `unrecord` takes the record
    off it, or marks as not sent one the gateway has held for longer than `submission.LONG_WAIT`, whose
    send the form names (`reference`). Naming none records a file filed elsewhere, the month's first
    or a correction, with the VAT carried in, to pay, asked back and carried over it stated.
    """
    seller = _vat_payer(request, pk)
    _month_exists(month)
    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    kept = seller.vat_returns.filter(year=year, month=month)
    document = _named_document(kept, request.POST.get("vat_return"))
    drawn_beside = str(request.POST.get("after", "")).strip()
    upo = str(request.POST.get("upo", "")).strip()[:MAX_UPO_LENGTH]
    amount_names = () if document else VAT_AMOUNTS
    typed = {name: str(request.POST.get(name, "")).strip() for name in ("filed_on", *amount_names)}

    filed_on = None
    if document is None or request.POST.get("unrecord") is None:
        earliest = _month_earliest_filed_on(document, vat.latest_filed(kept), vat.Month(year, month))
        filed_on, refusal = _filing_date(typed["filed_on"], earliest)
        if refusal:
            return feedback.refuse(request, refusal, "vat_month", **page, field="filed_on", typed=typed)

    amounts: dict[str, int] = {}
    for name in amount_names:
        amount = _whole_zlote(typed[name])
        if amount is None:
            return feedback.refuse(request, WHOLE_ZLOTE, "vat_month", **page, field=name, typed=typed)

        amounts[name] = amount

    if document is None:
        refusal = vat.record_elsewhere(
            seller,
            year,
            month,
            drawn_beside=drawn_beside,
            filed_on=filed_on,  # ty: ignore[invalid-argument-type]
            upo=upo,
            **amounts,
        )
    else:
        sent = str(request.POST.get("reference", "")).strip()
        refusal = vat.record_filed(document, drawn_beside=drawn_beside, sent=sent, filed_on=filed_on, upo=upo)

    if refusal:
        return feedback.refuse(request, refusal, "vat_month", **page)

    return redirect("vat_month", **page)


@require_POST
def vat_payment_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Record a payment of a month's VAT, on the day and at the amount entered
    (`vat_payments.record`), the month read and the row written under the write lock, so that a
    second submission finds the first's payment. What was typed is kept only for a refusal of one of
    the fields, so that after any other the form offers what is left to pay."""
    _month_exists(month)
    typed = {
        "vat_paid_on": str(request.POST.get("paid_on", "")).strip(),
        "vat_amount": str(request.POST.get("amount", "")).strip(),
    }

    with transaction.atomic():
        seller = _vat_payer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
        owing = vat_payments.year_owed(seller, year, set(), today_in_poland(), numbers=[month]).get(month)
        if owing is None:
            raise Http404

        try:
            vat_payments.record(
                seller, owing, typed["vat_paid_on"], typed["vat_amount"], paid_before=request.POST.get("paid_before")
            )
        except tax_payments.RefusedError as error:
            if not error.field:
                return feedback.refuse(request, str(error), "vat_month", **page)

            return feedback.refuse(request, str(error), "vat_month", **page, field=f"vat_{error.field}", typed=typed)

    return redirect("vat_month", **page)


@require_POST
def vat_payment_remove(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Take everything recorded as paid of a month's VAT off again (`vat_payments.remove`)."""
    seller = _vat_payer(request, pk)
    _month_exists(month)
    vat_payments.remove(seller, datetime.date(year, month, 1))

    return redirect("vat_month", pk=seller.pk, year=year, month=month)


def _vat_payers_return(request: AuthenticatedHttpRequest, pk: str) -> VatReturn:
    """The JPK_V7M of this user's with that id, where its seller's VAT is kept here."""
    document = _owned(request, VatReturn, pk)
    if not document.seller.keeps_vat:
        raise Http404

    return document


@require_GET
def vat_return_download(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The stored bytes of a JPK_V7M produced here, unchanged. One recorded by hand has none."""
    document = _vat_payers_return(request, pk)
    if document.is_recorded_by_hand:
        raise Http404

    response = HttpResponse(bytes(document.xml), content_type="application/xml")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename=jpk_v7m.filename_of(document)
    )

    return response


@require_POST
def vat_return_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard a JPK_V7M produced by mistake (`_discard_file`)."""
    document = _vat_payers_return(request, pk)
    page: dict[str, Any] = {"pk": document.seller.pk, **document.period}

    if refusal := _discard_file(document):
        return feedback.refuse(request, refusal, "vat_month", **page)

    return redirect("vat_month", **page)


@require_POST
def vat_return_send(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Send a JPK_V7M through the JPK gateway, authorised with the taxpayer's own figures, as
    `filing_send` sends a JPK_EWP, but only while the month is what the file states."""
    document = _vat_payers_return(request, pk)

    return _send_document(
        request,
        document,
        lambda revenue: gateway.send(document, revenue=revenue, refusal=_vat_outdated_refusal),
    )


def _vat_outdated_refusal(document: VatReturn) -> str:
    """What stops a JPK_V7M from being sent because the month moved since it was produced, or nothing,
    read under the lock that claims the send (`gateway.send`)."""
    read = vat.month(document.seller, document.year, document.month)
    filed = VatReturn.latest_filed(document.seller, document.year, document.month).first()

    return _vat_outdated_notice(document, read, filed)


@require_POST
def vat_return_status(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Ask the JPK gateway what became of a JPK_V7M it is holding, and record the answer, as
    `filing_status` asks after a JPK_EWP."""
    document = _vat_payers_return(request, pk)

    return _ask_after(document, lambda: gateway.resolve(document))


@require_GET
def obligations_view(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """The Overview of a taxpayer's year: what each month owes, and what the year itself does.

    Deadlines move off Saturdays and days off work under art. 12 § 5 Ordynacji podatkowej, so
    Poland's holidays decide the dates and are fetched for the year and the one after it - the
    December payment, the return and the health settlement all fall in the following spring.
    """
    seller = taxpayer(request, pk)

    # Filled in on the way, as the Register fills them.
    fill_gaps(ewidencja.incomplete(seller), year)

    today = today_in_poland()
    holidays, stale = get_holidays_for_years(POLAND, [year, year + 1])
    schedule = obligations.schedule(seller, year, {holiday.date for holiday in holidays}, today=today)
    deadlines = {deadline.kind: deadline for deadline in schedule.deadlines}
    settlement_payments = list(seller.contribution_payments.filter(settles_year=year))
    filed = obligations.filed_return(seller, year)

    # The year being paid for right now, when it is not the year on the page. ZUS publishes
    # its bases each January and nothing here goes and fetches them, so an instance can be
    # months into a year it cannot place a contribution in without anybody opening that
    # year's page to find out - February being spent on last year, for the return.
    unpublished_year = today.year if today.year != year and not obligations.is_published(today.year) else None

    tax_return = seller.tax_returns.filter(year=year).first()
    application = schedule.holiday_application
    december = seller.contribution_payments.filter(covers=datetime.date(year, obligations.DECEMBER, 1))

    return render(
        request,
        "wad/obligations.html",
        {
            "seller": seller,
            "schedule": schedule,
            "exemption": vat_exemption.year(seller, year),
            "holidays_stale": stale,
            # None of them for a year with no months, which the page says instead of listing them.
            "return_deadline": deadlines.get(obligations.DeadlineKind.RETURN),
            "return_payment": deadlines.get(obligations.DeadlineKind.RETURN_PAYMENT),
            # The return that stands, which a correction produced since is shown beside.
            "return_filed": filed,
            "return_overpaid": _return_overpaid(schedule, filed),
            # Whether any of it is recorded as paid, which Mark as unpaid takes off.
            "return_paid": seller.tax_payments.filter(settles_year=year).exists(),
            # One produced before the year came to what it now does no longer states it, and is to be
            # deleted first (`_outdated`).
            "files_elsewhere": obligations.files_elsewhere(schedule),
            # A correction recorded by hand since, which a further payment is offered for.
            "return_corrected": filed is not None and obligations.return_paid(seller, year, filed).corrected,
            "filing_deadline": deadlines.get(obligations.DeadlineKind.FILING),
            "settlement_deadline": deadlines.get(obligations.DeadlineKind.SETTLEMENT),
            # What is recorded as paid of the settlement, and how much more that is than it comes to.
            "settlement_payments": settlement_payments,
            "settlement_overpaid": (
                max(sum(payment.total for payment in settlement_payments) - schedule.health_provision, 0)
                if settlement_payments and schedule.health_provision is not None
                else None
            ),
            "return_opens": datetime.date(year + 1, *obligations.RETURN_OPENS),
            "tax_return": tax_return,
            # The file that stands for the year, the newest of its files, and the day the last of
            # them to go was filed, which a correction produced since is shown beside.
            "filing": seller.filings.filter(year=year).first(),
            "filing_filed_on": (
                seller.filings.filter(year=year, filed_on__isnull=False)
                .order_by("-filed_on")
                .values_list("filed_on", flat=True)
                .first()
            ),
            # The month the wakacje składkowe application claims, the one after its last day.
            "holiday_month": application.on + datetime.timedelta(days=1) if application else None,
            "holiday_taken": seller.contribution_holidays.filter(month__year=year).first(),
            "unpublished_year": unpublished_year,
            # The year before the first month's year lists nothing, but its December's składki
            # and its settlement are paid in the year after, which deducts them, and are entered
            # here at what was paid.
            "year_before": obligations.is_year_before(seller, year),
            # On the first month's year, the year before it where its payments are entered.
            "earlier_year": year - 1 if obligations.is_year_before(seller, year - 1) else None,
            "settles_elsewhere": _settles_elsewhere(seller, year),
            # Whether the year has months handled elsewhere, whose DRAs a KEDU file can bring in.
            "imports_dras": any(month.handled_elsewhere for month in schedule.months),
            # December's składki paid in the year after, which Paid in lists, and whether they
            # were paid in that December instead, recorded while it was a month kept here.
            "december_paid": december.filter(joining.paid_after(year)).first(),
            "december_paid_before": december.exclude(joining.paid_after(year)).exists(),
            # On the first month's year, while the joining mid-year wizard has required steps not done.
            "joining_due": seller.taxes_from is not None
            and seller.taxes_from.year == year
            and joining.unfinished(seller) is not None,
            "today": today,
            **_tax_year_header(request, seller, year, "obligations"),
        },
    )


def _return_overpaid(schedule: obligations.Schedule, filed: TaxReturn | None) -> decimal.Decimal | None:
    """How much more was paid than the year's filed PIT-28, `filed`, comes to: the refund it claims, and
    what was paid of its balance, which a correction may lower. Nothing where it is not known: a return
    recorded by hand states no balance, and what is recorded as paid of it is the taxpayer's own figure."""
    if filed is None:
        return None

    paid = obligations.return_paid(schedule.seller, schedule.year, filed)
    if filed.balance is None and paid.paid_on is not None:
        return None

    balance = schedule.balance if filed.balance is None else filed.balance

    return None if balance is None else max(paid.amount - balance, decimal.Decimal(0))


@require_GET
def month_view(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """One month of a taxpayer's year: what it owes, and its steps, each recorded on its own.

    The year's table is a list of these and acts on none of them. Everything a month can be
    acted on is here: the DRA, then the składki transfer once it is filed, and the ryczałt
    transfer, which does not wait for the DRA; and the wakacje składkowe, recorded against the
    month they cover.
    """
    seller = taxpayer(request, pk)

    # Filled in on the way, as the Register fills them.
    fill_gaps(ewidencja.incomplete(seller), year)

    today = today_in_poland()
    schedule, due, stale = _scheduled_month(seller, year, month, today)
    ryczalt, skladki = due.obligations

    # Where each step stands: done, in hand, waiting on another step or on the month, or with
    # nothing to do. The first one in hand has the filled button.
    dra_owed = due.owes_declaration and not due.is_declared
    steps = {
        "dra": "done" if due.is_declared else "open" if today >= due.declarable_from else "waiting",
        "skladki": _transfer_step(skladki, due, today, waiting=dra_owed),
        "ryczalt": _transfer_step(
            ryczalt, due, today, waiting=False, in_wizard=tax_payments.ryczalt_in_wizard(seller, due)
        ),
    }
    # A month handled elsewhere filed its DRA elsewhere, and what is entered of it here is the
    # health contribution it declared.
    if due.handled_elsewhere:
        steps["dra"] = "done" if due.health_declared is not None else "elsewhere"
    elif not due.owes_declaration:
        del steps["dra"]

    # April's DRA carries the year before's health settlement, which its file states where the
    # year's figures can.
    settlement = dra.settlement(due, seller, today=today) if dra_owed else ""

    until = obligations.ryczalt_until(seller, due)
    regime = contributions.regime_on(seller, due.date)
    taken = seller.contribution_holidays.filter(month__year=year).exclude(month=due.date).first()
    granted = seller.contribution_holidays.filter(month=due.date).exists()

    # The month's VAT-UE, which has a page of its own, where the month has one to file: not one
    # handled elsewhere, unless a return for it is kept here.
    holidays, _ = _return_holidays(year)
    sold = vatue.month(seller, year, month)
    documents = list(seller.vat_ue_returns.filter(year=year, month=month))
    vat_ue = vatue.standing(sold, documents, due_on=vatue.due_on(year, month, holidays), today=today)
    vat_owed = vat_payments.year_owed(seller, year, holidays, today, numbers=[month]).get(month)

    return render(
        request,
        "wad/month.html",
        {
            "seller": seller,
            "schedule": schedule,
            "month": due,
            "year": year,
            "ryczalt": ryczalt,
            # The last day a transfer paid the month's ryczałt, where it has passed.
            "ryczalt_until": until if until is not None and until < today else None,
            "skladki": skladki,
            "steps": steps,
            "primary": next((name for name, state in steps.items() if state == "open"), ""),
            "dra_refusal": dra.refusal(due, seller, today=today, settlement=settlement) if dra_owed else "",
            "settlement": settlement if isinstance(settlement, dra.Settlement) else None,
            # The ryczałt's symbol and title, the title for a bank with no tax transfer form, and each transfer's amount
            # as a bank's field takes it, ungrouped.
            "ryczalt_symbol": tax_payments.RYCZALT_SYMBOL,
            "ryczalt_title": tax_payments.transfer_title(seller, due.date, tax_payments.RYCZALT_SYMBOL),
            "transfer_amounts": {
                obligation.kind.value: f"{obligation.to_transfer:.2f}"
                for obligation in due.obligations
                if obligation.amount
            },
            # Wakacje składkowe, for a month under a regime that owes składki społeczne at all, or one
            # recorded as granted before the seller's page said it owes none, to take it off again.
            "holiday_offered": granted or (regime is not None and regime.owes_social),
            "holiday_granted": granted,
            "holiday_taken": taken.month if taken else None,
            # The days on zasiłek chorobowy, for a month owing składki społeczne, which they reduce: not
            # one under wakacje składkowe, whose base they don't (art. 18d ustawy o sus).
            "sick_leave_offered": not granted and regime is not None and regime.owes_social,
            "sick_days": contributions.sick_days(seller).get(due.date, ""),
            "holiday_claimable": obligations.is_claimable(seller, due.date),
            "vat_ue": (
                _month_chip(vat_ue, today, correction="VAT-UEK due")
                if documents or (vat_ue.status is not vatue.Status.NOTHING and not due.handled_elsewhere)
                else None
            ),
            # The month's JPK_V7M, on a page of its own too.
            "vat": {"owing": vat_owed, "chips": _vat_chips(vat_owed, today)} if vat_owed else None,
            "holidays_stale": stale,
            "today": today,
        },
    )


def _transfer_step(
    obligation: obligations.Obligation,
    due: obligations.Month,
    today: datetime.date,
    *,
    waiting: bool,
    in_wizard: bool = False,
) -> str:
    """Where one of a month's transfers stands as a step of the month.

    Recorded once the month has begun; the składki wait for the month's DRA, ZUS dividing a
    payment up according to the last DRA it holds. A transfer with no figure, or one of nothing,
    has nothing to record.

    One not owed here, of a month handled elsewhere, says so, and is recorded at the amount that
    was paid: the ryczałt whatever its figure, unless the joining mid-year wizard's Ryczałt paid
    takes it in its total (`in_wizard`, `ryczalt_paid`); the składki once the month's DRA's health
    contribution is entered (`undeclared`), which the payment is divided by. Składki
    with no figure for another reason, such as a year whose wages aren't entered, are not recorded
    (`unstated`); where the reason is reliefs not chosen yet, the step gives it (`none`).

    A ryczałt never recorded as paid that the year's filed PIT-28 settles is not due (`returned`),
    but one paid before the filing can still be recorded.
    """
    if obligation.is_settled:
        return "done"

    if obligation.settled_in_return:
        return "returned"

    if not obligation.owed and (state := _elsewhere_step(obligation, due, in_wizard=in_wizard)):
        return state

    if not obligation.amount:
        return "none"

    if waiting or today < due.date:
        return "waiting"

    return "open"


def _elsewhere_step(obligation: obligations.Obligation, due: obligations.Month, *, in_wizard: bool) -> str:
    """Where a transfer of a month handled elsewhere, not recorded as paid, stands (`_transfer_step`),
    or nothing for składki waiting on the reliefs, which go on to say so as a month kept here does."""
    if obligation.kind is obligations.Kind.RYCZALT:
        return "ryczalt_paid" if in_wizard else "elsewhere"

    if obligation.amount is not None:
        return "elsewhere"

    if obligation.reason == obligations.NO_RELIEFS:
        return ""

    return "undeclared" if due.social is not None and due.undeclared else "unstated"


@require_GET
def declaration_file(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """A month's DRA as a KEDU file, for ePłatnik's Import KEDU.

    Rendered on each request and kept nowhere: ePłatnik keeps what was filed, and the month
    records the day it was. Dated today, which blok XIII states as the day it was filled in, and
    checked against ZUS's schema before it is handed over. The month's page offers it only where
    `dra.refusal` gives no reason, so a refusal here is reached from a page gone stale. April's
    carries the year before's health settlement in blok XII (`dra.settlement`).
    """
    seller = taxpayer(request, pk)

    today = today_in_poland()
    _, due, _ = _scheduled_month(seller, year, month, today)
    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    try:
        xml = dra.render(due, seller, produced_on=today, settlement=dra.settlement(due, seller, today=today))
        dra.validate(xml)
    except dra.UnfilableError as error:
        return feedback.refuse(request, feedback.not_done("produced", error), "month", **page)
    except SchemaValidationError as error:
        # As for JPK_EWP: the validator's message quotes the payer's details.
        logger.error("A DRA for seller %s failed its schema at %s", seller.pk, ", ".join(error.elements))  # noqa: TRY400
        return feedback.refuse(request, _schema_refusal(), "month", **page)

    response = HttpResponse(xml, content_type="application/xml")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=dra.filename(seller.nip, due.date),
    )

    return response


def _scheduled_month(
    seller: Seller, year: int, month: int, today: datetime.date
) -> tuple[obligations.Schedule, obligations.Month, bool]:
    """A month of the taxpayer's year, its schedule, and whether the holidays it was dated
    against are stale. A month the year does not run to is not found."""
    holidays, stale = get_holidays_for_years(POLAND, [year, year + 1])
    schedule = obligations.schedule(seller, year, {holiday.date for holiday in holidays}, today=today)

    due = next((each for each in schedule.months if each.month == month), None)
    if due is None:
        raise Http404

    return schedule, due, stale


@require_POST
def payments_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int, kind: str) -> HttpResponse:
    """Record one of a month's transfers (`tax_payments.record`): on the day entered, today unless
    it is being recorded afterwards, and at the amount entered for a month that asks for one.

    The seller and the month are read, and the row written, inside one transaction, which takes
    the write lock, so a second submission arriving while the first is in flight sees what the
    first wrote.
    """
    try:
        paying = obligations.Kind(kind)
    except ValueError:
        raise Http404 from None

    field = f"{paying}_paid_on"
    amount_field = f"{paying}_amount"
    typed = {field: str(request.POST.get("paid_on", "")).strip()}

    with transaction.atomic():
        seller = taxpayer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
        due = _taxpayer_month(seller, year, month)
        if due.handled_elsewhere:
            typed[amount_field] = str(request.POST.get("amount", "")).strip()

        try:
            tax_payments.record(seller, due, paying, typed[field], typed.get(amount_field))
        except tax_payments.RefusedError as error:
            if not error.field:
                return feedback.refuse(request, str(error), "month", **page)

            return feedback.refuse(request, str(error), "month", **page, field=f"{paying}_{error.field}", typed=typed)

    return redirect("month", pk=seller.pk, year=year, month=month)


# Why a DRA's składka zdrowotna typed into its form is refused.
DECLARED_REFUSED = "Enter the amount, such as 830.58."


def _taxpayer_month(seller: Seller, year: int, month: int) -> obligations.Month:
    """A month of the taxpayer's year, as its page finds it (`tax_payments.month_of`): one the
    year does not run to, such as a month before the business started, is not found."""
    found = tax_payments.month_of(seller, year, month)
    if found is None:
        raise Http404

    return found


@require_POST
def contribution_holiday_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Record that ZUS granted wakacje składkowe for a month, art. 17a ustawy o sus.

    The month is a choice made in an application ZUS grants or refuses, so it is recorded
    rather than worked out. What it changes is that month's pension, disability, accident and
    sickness contributions, which the state pays instead; the health contribution is not
    covered and the base is not reduced.

    Two refusals, and they are the ones the deadline is worked out from: a month has to be one
    art. 17a can be claimed for at all, which `obligations.is_claimable` decides for both, and
    one month a calendar year is the limit, so a year that already holds one says which. The
    year is read and the row written inside one transaction, so two presses racing each other
    cannot leave the year holding two.
    """
    seller = taxpayer(request, pk)

    try:
        granted = datetime.date(year, month, 1)
    except ValueError:
        raise Http404 from None

    # A month before the business started is not one of its year's, and has no page. One whose
    # regime is unknown, the reliefs not chosen, is not offered the relief on its page either.
    if contributions.regime_on(seller, granted) is None:
        raise Http404

    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}

    if not obligations.is_claimable(seller, granted):
        return feedback.refuse(request, HOLIDAY_NOT_CLAIMABLE, "month", **page)

    with transaction.atomic():
        if refusal := _holiday_taken(seller, granted):
            return feedback.refuse(request, refusal, "month", **page)

        ContributionHoliday.objects.get_or_create(seller=seller, month=granted)

    return redirect("month", pk=seller.pk, year=year, month=month)


@require_POST
def sick_leave_save(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Save how many days of a month were on zasiłek chorobowy (`SickLeave`), none taking them off.

    ZUS often grants the zasiłek after the month's DRA is filed and its składki paid in full, so the
    days are taken at any time, and a DRA already filed is then to be corrected. A payment recorded
    keeps what was transferred and its deduction: the page shows it as overpaid, and the overpayment
    comes off the payments recorded next (`contributions.credited`). One for a month handled elsewhere
    that was not the whole DRA without zasiłek is divided again, its DRA having declared the reduced
    składki.
    """
    typed = {"sick_days": str(request.POST.get("days", "")).strip()}

    with transaction.atomic():
        seller = taxpayer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
        before = _taxpayer_month(seller, year, month)
        regime = contributions.regime_on(seller, before.date)
        if regime is None or not regime.owes_social:
            return feedback.refuse(request, f"Not saved: no składki społeczne for {before.date:%B}.", "month", **page)

        most = contributions.insured_days(seller, before.date)
        days = int(typed["sick_days"]) if re.fullmatch(r"[0-9]{1,2}", typed["sick_days"]) else None
        if days is None or days > most:
            refusal = f"Enter a number of days from 0 to {most}."
            return feedback.refuse(request, refusal, "month", **page, field="sick_days", typed=typed)

        if days == contributions.sick_days(seller).get(before.date, 0):
            return redirect("month", pk=seller.pk, year=year, month=month)

        if days:
            entered = {"days": days, "entered_at": now_in_poland()}
            SickLeave.objects.update_or_create(seller=seller, month=before.date, defaults=entered)
        else:
            seller.sick_leaves.filter(month=before.date).delete()

        after = _taxpayer_month(seller, year, month)
        if (
            after.handled_elsewhere
            and after.contributions_paid_on is not None
            and after.social is not None
            and after.health is not None
            and not _paid_without_sick_leave(seller, after)
        ):
            obligations.resplit(seller, after.date, after.social, after.health)

        left = sum(max(each.total, decimal.Decimal(0)) for each in contributions.overpaid(seller).values())

    said = []
    if after.is_declared:
        said.append(f"If {after.date:%B}'s DRA was filed with other składki, correct it in ePłatnik.")
    if left:
        said.append(f"You overpaid {money(left)}. It comes off the next składki you pay.")
    if said:
        feedback.notice(request, " ".join(["Saved.", *said]))

    return redirect("month", pk=seller.pk, year=year, month=month)


def _paid_without_sick_leave(seller: Seller, paid: obligations.Month) -> bool:
    """Whether a month was paid the whole DRA it owes without its days on zasiłek chorobowy, with or
    without the FP and FS its payer's age leaves off (`contributions.Social.funds_past_age`)."""
    published = dataclasses.replace(contributions.Year.read(seller, paid.year), sick_days={})
    owed = contributions.social(seller, paid.year, paid.month, published)
    if owed is None or paid.health is None:
        return False

    whole = owed.total + paid.health

    return paid.contributions_paid in {whole, whole + owed.funds_past_age}


def _holiday_taken(seller: Seller, granted: datetime.date) -> str:
    """Why wakacje składkowe can't be recorded for a month, where its calendar year already holds
    them for another month, one month a year being the limit; nothing otherwise. Read inside the
    caller's write transaction, so two presses racing each other cannot leave the year holding two."""
    claimed = seller.contribution_holidays.filter(month__year=granted.year).exclude(month=granted).first()
    if claimed is None:
        return ""

    return f"Not recorded: wakacje składkowe already taken in {claimed.month:%B}. You can take one month a year."


# Why a month cannot be recorded as under wakacje składkowe (art. 17a ust. 1 pkt 4 ustawy o sus).
HOLIDAY_NOT_CLAIMABLE = (
    "Not recorded: wakacje składkowe need składki społeczne owed two months before. "
    "Months on ulga na start or insured elsewhere don't count."
)


@require_POST
def contribution_holiday_remove(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Take a granted month off again, for an application refused or recorded against the
    wrong month. The year is free to hold another one afterwards."""
    seller = taxpayer(request, pk)

    granted = _taxpayer_month(seller, year, month).date

    seller.contribution_holidays.filter(month=granted).delete()

    return redirect("month", pk=seller.pk, year=year, month=month)


@require_POST
def declaration_record(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Record that a month's ZUS DRA was filed, on which day, and the składka zdrowotna it
    declared.

    Usually pressed on the month's page straight after sending it in eZUS, with the day left
    at today and the figure at the one worked out here, which the KEDU file states. A DRA filed
    earlier is entered with the day it actually went, because that day is
    shown as fact everywhere the month is. Never a day that has not arrived, and never one before
    the month was over, when no DRA for it could have been filed.

    The figure is kept because the annual settlement takes off what the monthly DRAs declared
    (art. 81 ust. 2j ustawy o świadczeniach), and what is worked out here for the month can move
    after it was filed. A DRA filled in with ePłatnik's wizard, where the file cannot state the
    month, declares a figure typed there. A second press is the month already recorded and keeps
    what it was first recorded with.
    """
    seller = taxpayer(request, pk)

    page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
    declares = _taxpayer_month(seller, year, month)
    if not declares.owes_declaration:
        return feedback.refuse(request, f"Not recorded: no DRA is owed for {declares.date:%B}.", "month", **page)

    typed = {
        "dra_filed_on": str(request.POST.get("filed_on", "")).strip(),
        "dra_health": str(request.POST.get("health", "")).strip(),
    }
    try:
        filed_on = datetime.date.fromisoformat(typed["dra_filed_on"])
    except ValueError:
        return feedback.refuse(request, "Enter a valid date.", "month", **page, field="dra_filed_on", typed=typed)

    if not declares.declarable_from <= filed_on <= today_in_poland():
        return feedback.refuse(
            request,
            f"Enter a date from {declares.declarable_from:%-d %B %Y} to today.",
            "month",
            **page,
            field="dra_filed_on",
            typed=typed,
        )

    health = tax_payments.read_paid_amount(typed["dra_health"])
    if health is None:
        return feedback.refuse(request, DECLARED_REFUSED, "month", **page, field="dra_health", typed=typed)

    declaration, _ = ContributionDeclaration.objects.get_or_create(
        seller=seller, month=declares.date, defaults={"filed_on": filed_on, "health": health}
    )
    # One entered for its health contribution while the month was handled elsewhere has no day,
    # and its figure is that DRA's: the one filed now declares its own. Written only while it
    # still has no day, so of two presses racing each other the first stands.
    ContributionDeclaration.objects.filter(pk=declaration.pk, filed_on__isnull=True).update(
        filed_on=filed_on, health=health, worked_out=False, revenue=None
    )

    return redirect("month", pk=seller.pk, year=year, month=month)


@require_POST
def declaration_health(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Enter the health contribution a month's DRA declared: for a month handled elsewhere, or
    for one kept here whose DRA is recorded as filed, to correct it.

    The annual settlement takes off what the monthly DRAs declared (art. 81 ust. 2j ustawy o
    świadczeniach), so the figure is the one on the DRA rather than the one worked out here. A
    month kept here records it with its filing; it is entered again once a corrected DRA is
    filed, or where the one recorded was not the one filed.

    A month handled elsewhere filed its DRA elsewhere, at a figure worked out there, and the
    figure is also what the month's składki payment is divided by. Entering it again replaces
    it; Clear takes it off, for the one the month's składki give (`declaration_remove`). The
    składki recorded for the month are divided again by a figure other than the one kept, each
    payment keeping its total (`obligations.resplit`), as ZUS divides a payment by the last DRA it
    holds. The same figure again leaves them as they were divided, so a setting changed since moves
    no deduction. A month kept here records its składki at the month's whole figure, and the
    month's page states what a corrected figure leaves to pay.

    The month is read and the figure written inside one transaction, which takes the write lock as
    `payments_record` does, so a payment cannot be recorded in between at the figure replaced.
    """
    typed = {"dra_health": str(request.POST.get("health", "")).strip()}

    # The seller read under the write lock too, so a first month moved meanwhile is the one that
    # says whether the month was handled elsewhere, and its składki are to be divided again.
    with transaction.atomic():
        seller = taxpayer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
        declares = _taxpayer_month(seller, year, month)
        if not declares.handled_elsewhere and not declares.is_declared:
            message = f"Not saved: {declares.date:%B}'s DRA isn't recorded as filed. Reload the page."
            return feedback.refuse(request, message, "month", **page)

        health = tax_payments.read_paid_amount(typed["dra_health"])
        if health is None:
            return feedback.refuse(request, DECLARED_REFUSED, "month", **page, field="dra_health", typed=typed)

        resplits = declares.handled_elsewhere and declares.health_declared != health
        if resplits and declares.social is None and declares.contributions_paid_on is not None:
            return feedback.refuse(request, UNSPLIT, "month", **page)

        ContributionDeclaration.objects.update_or_create(
            seller=seller, month=declares.date, defaults={"health": health, "worked_out": False}
        )
        if declares.health_declared != health:
            # Another DRA's figure than the one imported, whose przychód goes with it.
            seller.contribution_declarations.filter(month=declares.date).update(revenue=None)
        if resplits and declares.social is not None:
            obligations.resplit(seller, declares.date, declares.social, health)

    return redirect("month", pk=seller.pk, year=year, month=month)


@require_POST
def declarations_import(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Record the DRAs of a KEDU file exported from ePłatnik for the months handled elsewhere, and
    go back to the Overview of the first month's year, saying what was recorded and what was not
    (`dra_import.import_dras`)."""
    seller = taxpayer(request, pk)
    kept_from = seller.taxes_from
    if kept_from is None:
        raise Http404

    imported = _import_dras(request, seller)
    if isinstance(imported, str):
        return feedback.refuse(request, imported, "obligations", pk=seller.pk, year=kept_from.year)

    feedback.notice(request, _imported_dras(imported))

    # The year the import filled, which a first month moved meanwhile may have changed.
    return redirect("obligations", pk=seller.pk, year=imported.year)


def _import_dras(request: AuthenticatedHttpRequest, seller: Seller) -> dra_import.Imported | str:
    """Import the KEDU file the request sent (`dra_import.import_dras`), or say why it is refused."""
    content = _imported_file(request)
    if isinstance(content, str):
        return content

    try:
        return dra_import.import_dras(seller, content)
    except dra_import.ImportRefusedError as error:
        return feedback.not_done("imported", error)
    except Seller.DoesNotExist:
        raise Http404 from None


def _imported_file(request: AuthenticatedHttpRequest) -> bytes | str:
    """The one file a request to import sent, or why none is taken."""
    # Read first, which is when the body is: a file too large is cut off as it comes in
    # (wad/uploads.py), and arrives as none.
    chosen = request.FILES.get("file")
    refusal = uploads.refusal(request, uploads.LARGEST_RECORDS)
    if refusal:
        return feedback.not_done("imported", refusal)

    if chosen is None:
        return "Not imported: choose a file."

    return chosen.read()


# Why a DRA figure for an earlier month whose składki are recorded is not saved, on the month page
# and by an import: they are split by the figure, and the month's social contributions to split
# them with can't be worked out.
UNSPLIT = "Not saved: the recorded składki can't be split by the new figure. Mark them as unpaid, then save again."
UNSPLIT_IMPORTED = "their recorded składki can't be split by the new figure. Mark them as unpaid, then import again."
UNCLEARED = (
    "Not cleared: the recorded składki can't be split without the DRA's figure. Mark them as unpaid, then clear again."
)


def _imported_dras(imported: dra_import.Imported) -> str:
    """What an import of DRAs says it did: how many it recorded, then what it left."""
    said = [f"Recorded {imported.recorded} {'DRA' if imported.recorded == 1 else 'DRAs'}."] if imported.recorded else []
    if imported.left_out:
        dras = "DRA" if imported.left_out == 1 else "DRAs"
        said.append(f"Left out {imported.left_out} {dras} for other months or replaced by a correction.")

    if imported.unsplit:
        months = feedback.listed([f"{month:%B}" for month in imported.unsplit])
        said.append(f"Składka zdrowotna not changed for {months}: {UNSPLIT_IMPORTED}")

    if imported.december_unrecorded:
        said.append(f"Nothing recorded from {imported.december_unrecorded:%B %Y}'s DRA.")

    if imported.no_health:
        months = feedback.listed([f"{month:%B}" for month in imported.no_health])
        if len(imported.no_health) == 1:
            said.append(
                f"{months}'s DRA has no składka zdrowotna for ryczałt. "
                "Check the DRA you filed, then enter its figure on the month's page."
            )
        else:
            said.append(
                f"The DRAs for {months} have no składka zdrowotna for ryczałt. "
                "Check the DRAs you filed, then enter each figure on its month's page."
            )

    return " ".join(said)


@require_POST
def declaration_remove(request: AuthenticatedHttpRequest, pk: str, year: int, month: int) -> HttpResponse:
    """Take a month's DRA off as filed again, for one recorded against the wrong month, with the
    figure it was recorded with, or the health contribution entered for a month handled elsewhere
    (Clear).

    Clear takes off the figure alone, and the row goes once no day is left either: a month moved
    to before the first month and back keeps the day its DRA was filed here. A month handled
    elsewhere with składki recorded takes in its place the figure they give
    (`obligations.health_paid_for`), worked out here, and they are divided by it, as ZUS divides
    them by the DRA it holds; refused where that can't be worked out, which would leave them
    divided by the figure taken off."""
    # As in `declaration_health`: the seller and the month read, and written, under one write lock.
    with transaction.atomic():
        seller = taxpayer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year, "month": month}
        declares = _taxpayer_month(seller, year, month)
        declaration = seller.contribution_declarations.filter(month=declares.date).first()
        paid = declares.handled_elsewhere and declares.contributions_paid_on is not None
        if declaration is not None and declaration.health is not None and paid:
            figure = obligations.health_paid_for(seller, declares)
            if figure is None or declares.social is None:
                return feedback.refuse(request, UNCLEARED, "month", **page)

            if figure != declaration.health:
                obligations.resplit(seller, declares.date, declares.social, figure)
            declaration.health = figure
            declaration.worked_out = True
            declaration.revenue = None
            declaration.save(update_fields=["health", "worked_out", "revenue"])
        elif declaration is not None:
            if declares.handled_elsewhere and declaration.filed_on is not None:
                declaration.health = None
                declaration.revenue = None
                declaration.save(update_fields=["health", "revenue"])
            else:
                declaration.delete()

    return redirect("month", pk=seller.pk, year=year, month=month)


@require_POST
def payments_remove(request: AuthenticatedHttpRequest, pk: str, year: int, month: int, kind: str) -> HttpResponse:
    """Take one of a month's transfers off as paid again (`tax_payments.remove`), the seller and
    the month read and written under the write lock."""
    try:
        paid = obligations.Kind(kind)
    except ValueError:
        raise Http404 from None

    with transaction.atomic():
        seller = taxpayer(request, pk)
        tax_payments.remove(seller, _taxpayer_month(seller, year, month), paid)

    return redirect("month", pk=seller.pk, year=year, month=month)


# What an admin page shows in place of itself, and an admin action is refused with, for staff
# without admin access: with neither an authenticator app nor a security key, or with neither
# given in this session (`accounts.has_admin_access`).
TWO_FACTOR_OFF = "Turn on two-factor authentication in Settings to use Admin."
SECOND_FACTOR_NEEDED = "Confirm with two-factor authentication to use Admin."
# Why the invitation form refuses an address: it has an account, or an invitation not yet taken up.
HAS_ACCOUNT = "This address already has an account."
INVITED_ALREADY = "This address already has an invitation. Use Invite again below."


def _staff(request: AuthenticatedHttpRequest) -> None:
    """Refuse anyone but staff, with a 404 rather than a 403: whether an admin page exists is not
    something to confirm."""
    if not request.user.is_staff:
        raise Http404


def staff_only(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """An admin page or action, refused as `_staff` refuses before anything else is looked at:
    the request's method, and its CSRF token, which is checked once the caller is known to be
    staff."""
    protected = csrf_protect(view)

    @csrf_exempt
    @functools.wraps(view)
    def checked(request: AuthenticatedHttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        _staff(request)

        return protected(request, *args, **kwargs)

    return checked


def _admin_missing(request: AuthenticatedHttpRequest) -> str:
    """What staff are told they lack for admin access, or nothing where they have it."""
    if accounts.has_admin_access(request):
        return ""

    return SECOND_FACTOR_NEEDED if accounts.has_two_factor(request.user) else TWO_FACTOR_OFF


def _admin_refusal(request: AuthenticatedHttpRequest, not_done: str, to: str, *args: object) -> HttpResponse | None:
    """Refuse an admin action to staff without admin access, sending them back to the page `to`
    and `args` name, saying what was `not_done` and why. Nothing for an account with admin access,
    which goes on. The action is `staff_only`, so nobody else gets this far."""
    missing = _admin_missing(request)
    if not missing:
        return None

    return feedback.refuse(request, feedback.not_done(not_done, missing), to, *args)


@staff_only
@require_GET
def admin(request: AuthenticatedHttpRequest) -> HttpResponse:  # noqa: ARG001
    """The Admin section, whose first page is Accounts."""
    return redirect("admin_accounts")


@staff_only
@require_GET
def admin_accounts(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Every account on the instance, newest first: what it logs in with and when it last did.

    Account data alone, never anything an account keeps here, which the admin has no use for.
    Below it, the form inviting an address and the invitations not yet taken up.
    """
    return _accounts_page(request)


def _accounts_page(request: AuthenticatedHttpRequest, *, invited: str = "", link: str = "") -> HttpResponse:
    """The Accounts page, opening on the link of the invitation just made for `invited` where
    its email was not sent.

    Staff without admin access get the page's title and what to do instead: with two-factor
    authentication on, a link to the page giving it again (`confirm_url`).
    """
    if not accounts.has_admin_access(request):
        confirm_url = accounts.second_factor_page(request.user) if accounts.has_two_factor(request.user) else ""
        return render(request, "wad/admin_accounts.html", {"confirm_url": confirm_url})

    two_factor = Authenticator.objects.filter(user=OuterRef("pk"), type__in=accounts.SECOND_FACTOR_TYPES)
    found = User.objects.annotate(two_factor=Exists(two_factor)).order_by("-date_joined", "-pk")
    # Where accounts have no daily email limit (EMAILS_PER_DAY), the page shows none.
    default_per_day = None
    if settings.EMAILS_PER_DAY is not None:
        default_per_day = default_emails_per_day()
        found = found.annotate(emails_per_day=Coalesce("mail_limit__per_day", Value(default_per_day)))

    return render(
        request,
        "wad/admin_accounts.html",
        {
            "accounts": found,
            "invitations": Invite.objects.filter(used_at__isnull=True).order_by("-created_at", "-pk"),
            "default_per_day": default_per_day,
            "now": now_in_poland(),
            "invited": invited,
            "link": link,
        },
    )


@staff_only
@require_POST
@never_cache
def admin_invite(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Invite an address to sign up, as `manage.py invite` does.

    An address that already has an account is refused: the account it would sign up is there
    already. So is one with an invitation not yet taken up, expired or not: Invite again on its
    row replaces it (`admin_invitation_resend`), so the form never replaces one by mistake. Both
    are checked in the transaction that makes the invitation, which holds the database's write
    lock, so of two sent at once for one address the second is refused.
    """
    if refused := _admin_refusal(request, "sent", "admin_accounts"):
        return refused

    typed = request.POST.get("email", "")
    email = typed.strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        return _invite_refused(request, "Enter a valid email address.", typed)

    with transaction.atomic():
        if User.objects.filter(email__iexact=email).exists():
            return _invite_refused(request, HAS_ACCOUNT, typed)

        if Invite.objects.filter(email=email, used_at__isnull=True).exists():
            return _invite_refused(request, INVITED_ALREADY, typed)

        token = accounts.invite(email)

    return _send_invitation(request, email, token)


@staff_only
@require_POST
@never_cache
def admin_invitation_resend(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    """Invite again: replace an invitation not yet taken up with a fresh one to its address, so
    its earlier link no longer signs anybody up.

    The invitation is looked up in the transaction that replaces it, which holds the database's
    write lock, so one taken up, revoked or replaced meanwhile, from another tab, is left at that.
    An address that has an account since, made without this invitation, is refused, as the form
    refuses it.
    """
    if refused := _admin_refusal(request, "sent", "admin_accounts"):
        return refused

    with transaction.atomic():
        invitation = Invite.objects.filter(pk=pk, used_at__isnull=True).first()
        if invitation is None:
            return redirect("admin_accounts")

        if User.objects.filter(email__iexact=invitation.email).exists():
            return feedback.refuse(request, feedback.not_done("sent", HAS_ACCOUNT), "admin_accounts")

        token = accounts.invite(invitation.email)

    return _send_invitation(request, invitation.email, token)


def _send_invitation(request: AuthenticatedHttpRequest, email: str, token: str) -> HttpResponse:
    """Email the invitation just made for `email` its link, which `token` makes.

    Sent, the Accounts page says so in a toast. Not sent, the invitation stands all the same, and
    the page is answered here rather than redirected to, as an API token is, to show the link this
    once so it can be sent another way: only the link's hash is kept.
    """
    link = accounts.signup_link(f"{request.scheme}://{request.get_host()}", token)

    if _mail_invitation(email, link):
        feedback.toast(request, f"Invitation sent to {email}.")
        return redirect("admin_accounts")

    return _accounts_page(request, invited=email, link=link)


def _mail_invitation(email: str, link: str) -> bool:
    """Email an invitation's link to its address, and say whether it went.

    Not sent on a deployed instance with no mail server, where it would only be
    printed to the server's output (`mail.mail_available`). A send refused or not answered is
    logged by the kind of error alone, since a refusal's text can name the address.
    """
    if not mail_available():
        return False

    try:
        accounts.mail_invite(email, link)
    # SMTP's refusals are OSErrors, as are a timeout and a connection that fails. Django refuses an
    # address with a ValueError.
    except (OSError, ValueError) as error:
        logger.error("An invitation email was not sent: %s", type(error).__name__)  # noqa: TRY400
        return False

    return True


def _invite_refused(request: AuthenticatedHttpRequest, message: str, typed: str) -> HttpResponse:
    """Send an address refused back to the invitation form's field, still holding what was typed."""
    return feedback.refuse(request, message, "admin_accounts", field="invite-email", typed={"invite-email": typed})


@staff_only
@require_POST
def admin_invitation_delete(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    """Revoke an invitation not yet taken up, so its link no longer signs anybody up. One taken up
    meanwhile stays, as the record of who its account was made by."""
    if refused := _admin_refusal(request, "revoked", "admin_accounts"):
        return refused

    Invite.objects.filter(pk=pk, used_at__isnull=True).delete()

    return redirect("admin_accounts")


@staff_only
@require_POST
def admin_account_delete(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    """Delete another account and everything it holds, once its address is typed in, as Settings
    asks for your own.

    Your own is refused: Settings deletes it, since that also logs you out. One deleted meanwhile,
    from another tab, is already gone. A document in flight is refused as Settings refuses it,
    except that staff cannot open another account's document, so they are told to try later.

    The account is looked up in the transaction that deletes it, which holds the database's write
    lock, so of two deletes of one account the second finds it gone.
    """
    if refused := _admin_refusal(request, "deleted", "admin_accounts"):
        return refused

    with transaction.atomic():
        account = User.objects.filter(pk=pk).first()
        if account is None:
            return redirect("admin_accounts")

        if account == request.user:
            return feedback.refuse(request, "Not deleted: delete your own account in Settings.", "admin_accounts")

        if not _typed_address_is(request, account.email):
            return feedback.refuse(request, "Not deleted: type the account's address.", "admin_accounts")

        try:
            accounts.delete_account(account)
        except accounts.InFlightError as error:
            return feedback.refuse(request, f"Not deleted: {error}. Try again later.", "admin_accounts")

    feedback.toast(request, f"{account.email} deleted.")

    return redirect("admin_accounts")


# The most a limit can be set to: far above any account's invoices, and a number the database holds.
PER_DAY_REFUSED = f"Not saved: enter a whole number from 0 to {settings.MOST_EMAILS_PER_DAY}."


@staff_only
@require_POST
@never_cache
def admin_account_mail_limit(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    """Set how many invoice and reminder emails an account can send its buyers in a day
    (`mail.daily_limit_reason`). Setting it back to the default removes the account's own, so a
    later change to the default reaches it. Zero stops it sending any. Only where there is a limit
    (EMAILS_PER_DAY)."""
    if settings.EMAILS_PER_DAY is None:
        raise Http404

    if refused := _admin_refusal(request, "saved", "admin_accounts"):
        return refused

    account = User.objects.filter(pk=pk).first()
    if account is None:
        return redirect("admin_accounts")

    per_day = _typed_per_day(request)
    if per_day is None:
        return feedback.refuse(request, PER_DAY_REFUSED, "admin_accounts")

    if per_day == default_emails_per_day():
        MailLimit.objects.filter(user=account).delete()
    else:
        MailLimit.objects.update_or_create(user=account, defaults={"per_day": per_day})

    feedback.toast(request, f"{account.email} can send {per_day} email{pluralize(per_day)} a day.")

    return redirect("admin_accounts")


@staff_only
@require_POST
@never_cache
def admin_mail_default(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Set how many invoice and reminder emails an account without its own limit can send its
    buyers in a day (`mail.default_emails_per_day`). Only where there is a limit (EMAILS_PER_DAY)."""
    if settings.EMAILS_PER_DAY is None:
        raise Http404

    if refused := _admin_refusal(request, "saved", "admin_accounts"):
        return refused

    per_day = _typed_per_day(request)
    if per_day is None:
        return feedback.refuse(request, PER_DAY_REFUSED, "admin_accounts")

    DefaultMailLimit.objects.update_or_create(pk=DefaultMailLimit.ONLY, defaults={"per_day": per_day})

    feedback.toast(request, f"Default set to {per_day} email{pluralize(per_day)} a day.")

    return redirect("admin_accounts")


def _typed_per_day(request: AuthenticatedHttpRequest) -> int | None:
    """The number of emails a day typed into a limit's dialog, or nothing where it is not a whole
    number from 0 to MOST_EMAILS_PER_DAY."""
    typed = request.POST.get("per_day", "").strip()
    if not (typed.isascii() and typed.isdigit() and int(typed) <= settings.MOST_EMAILS_PER_DAY):
        return None

    return int(typed)


def _bases_year_picker(year: int) -> list[TaxYearLink]:
    """The years the bases page can be read at.

    Every year somebody has entered either kind for, and the two that can be entered now: this
    one, whose figures are announced in January, and the next, announced before it starts.
    """
    years = set(HealthContributionYear.objects.values_list("year", flat=True))
    years.update(SocialContributionYear.objects.values_list("year", flat=True))
    years.update({today_in_poland().year, today_in_poland().year + 1, year})

    return [
        TaxYearLink(
            label=str(other),
            url=reverse("contribution_bases", kwargs={"year": other}),
            active=other == year,
        )
        for other in sorted(years, reverse=True)
    ]


@require_GET
def bases(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The year now, for a visitor who asked for the bases and named none.

    The year being worked out right now is the one its figures are read at, and the year's are
    announced in January, so the current year is where the section lands.
    """
    _bases_reader(request)

    return redirect("contribution_bases", year=today_in_poland().year)


def _bases_reader(request: AuthenticatedHttpRequest) -> None:
    """Refuse anyone with no use for the bases: an account keeping no taxes here, unless staff.

    The figures are national, so every account with Taxes reads them, and staff, who enter them,
    whether or not they keep taxes here themselves. A miss is a 404, as `_staff`'s is.
    """
    if not (request.user.is_staff or has_taxed_seller(request.user)):
        raise Http404


@require_GET
def contribution_bases(request: AuthenticatedHttpRequest, year: int) -> HttpResponse:
    """The announced figures a year's contributions are worked out from.

    National data rather than any taxpayer's: one row per year for the whole instance, from
    announcements nothing here can go and fetch. Read by every account with Taxes and staff, and
    entered by staff with admin access alone. What the page is for is checking a typed wage
    against what was published - the bases and the contributions they come to are stated back
    beside every field, and a wage taken from the wrong announcement reproduces neither.
    """
    _bases_reader(request)

    published = SocialContributionYear.objects.filter(year=year).first()
    announced = contributions.announced_bases(published, ACCIDENT_RATE) if published is not None else ()

    return render(
        request,
        "wad/contribution_bases.html",
        {
            "year": year,
            "year_links": _bases_year_picker(year),
            "brackets": obligations.brackets_for(year),
            "social": published,
            "announced_bases": announced,
            "social_columns": [f"{BASE_NAMES[base.regime]}{base.stretch}" for base in announced],
            "social_lines": _social_lines(announced),
            # Staff alone: one reader's typo would change every taxpayer's contributions.
            "editable": accounts.has_admin_access(request),
            # What each card's Clear asks, and what follows from it.
            "clearing": {
                kind: (
                    f"Clear the {year} {name} bases?",
                    (
                        f"{name.capitalize()} for {year} will not be calculated for any account until you enter "
                        "the bases again. Recorded payments keep their amounts."
                    ),
                )
                for kind, name in (("health", "składka zdrowotna"), ("social", "składki społeczne"))
            },
        },
    )


# What the social bases' columns are headed, by the regime each is set under.
BASE_NAMES = {contributions.Regime.PREFERENTIAL: "Preferencyjne", contributions.Regime.FULL: "Pełne"}


class BasesLine(NamedTuple):
    """One line of the social bases written out as sums: what each base comes to on it.

    A cell is an amount and, where the base does not charge the line at all, the rule that
    leaves it off, drawn as a dash.
    """

    label: str
    rate: decimal.Decimal | None
    cells: tuple[tuple[decimal.Decimal, str], ...]
    total: bool = False


def _social_lines(announced: tuple[contributions.AnnouncedBase, ...]) -> list[BasesLine]:
    """The social bases side by side, line by line: what everyone on a base owes and their sum,
    then chorobowe, which is elected, and the sum with it. Both sums are published."""
    if not announced:
        return []

    lines = [_bases_line(parts) for parts in zip(*(base.owed for base in announced), strict=True)]
    lines.append(
        BasesLine("Bez chorobowego", None, tuple((base.without_sickness, "") for base in announced), total=True)
    )
    lines += [_bases_line(parts) for parts in zip(*(base.elected for base in announced), strict=True)]
    lines.append(
        BasesLine(contributions.SOCIAL_AND_FUNDS, None, tuple((base.total, "") for base in announced), total=True)
    )

    return lines


def _bases_line(parts: tuple[contributions.Component, ...]) -> BasesLine:
    """One component across the bases, one part each: its name, the rate it is charged at, and
    what each base comes to on it, or the rule leaving it off where that base does not charge it."""
    charged = [part.rate for part in parts if part.rate is not None]

    return BasesLine(
        label=parts[0].label,
        rate=charged[0] if charged else None,
        cells=tuple((part.amount, "" if part.rate is not None else part.note) for part in parts),
    )


WAGE_REFUSED = "Enter the wage as announced, such as 8181.72."


def _announced_wage(value: object) -> decimal.Decimal | None:
    """A wage typed in as announced, or nothing where what was typed cannot be one: nothing, or a
    part of a grosz, which no announcement has and which would round each base differently."""
    try:
        wage = drafting.submitted_number(value, "Wage", maximum=tax_payments.MAX_PAYMENT)
    except InvoiceInputError:
        return None

    return wage if wage > 0 and wage == wage.quantize(GROSZ) else None


@staff_only
@require_POST
def health_bases_record(request: AuthenticatedHttpRequest, year: int) -> HttpResponse:
    """Enter the wage a year's three health contribution bases are worked out from.

    One announced figure decides all three, so the three are worked out rather than entered:
    typed separately they can disagree with each other and with the wage they came from, and
    nothing downstream would notice.
    """
    if refused := _admin_refusal(request, "saved", "contribution_bases", year):
        return refused

    wage = _announced_wage(request.POST.get("wage"))
    if wage is None:
        typed = {"wage": request.POST.get("wage", "")}
        return feedback.refuse(request, WAGE_REFUSED, "contribution_bases", year=year, field="wage", typed=typed)

    lower, middle, upper = HealthContributionYear.bases(wage)
    HealthContributionYear.objects.update_or_create(
        year=year,
        defaults={"lower_base": lower, "middle_base": middle, "upper_base": upper},
    )

    return redirect("contribution_bases", year=year)


@staff_only
@require_POST
def health_bases_remove(request: AuthenticatedHttpRequest, year: int) -> HttpResponse:
    """Take a year's health bases off, leaving it as one nobody has entered.

    The way back from a wage read off the wrong announcement, where entering the right one is
    not the answer: a year that should never have been entered at all, an instance being set up
    again. What a payment already recorded came to is not touched - it keeps the figure it was
    made at - so what goes is the year's ability to state a contribution, not its history.
    """
    if refused := _admin_refusal(request, "cleared", "contribution_bases", year):
        return refused

    HealthContributionYear.objects.filter(year=year).delete()

    return redirect("contribution_bases", year=year)


@staff_only
@require_POST
def social_bases_record(request: AuthenticatedHttpRequest, year: int) -> HttpResponse:
    """Enter the two announced wages a year's social contribution bases are worked out from.

    The July figure is optional and clearing it takes it off, because a year that was entered
    as stepping and does not step is a year charging the wrong base for six months.
    """
    if refused := _admin_refusal(request, "saved", "contribution_bases", year):
        return refused

    typed = {
        field: request.POST.get(field, "") for field in ("minimum_wage", "minimum_wage_from_july", "forecast_wage")
    }

    minimum = _announced_wage(typed["minimum_wage"])
    if minimum is None:
        return feedback.refuse(
            request, WAGE_REFUSED, "contribution_bases", year=year, field="minimum_wage", typed=typed
        )

    from_july = typed["minimum_wage_from_july"].strip()
    stepped = _announced_wage(from_july) if from_july else None
    if from_july and stepped is None:
        return feedback.refuse(
            request, WAGE_REFUSED, "contribution_bases", year=year, field="minimum_wage_from_july", typed=typed
        )

    forecast = _announced_wage(typed["forecast_wage"])
    if forecast is None:
        return feedback.refuse(
            request, WAGE_REFUSED, "contribution_bases", year=year, field="forecast_wage", typed=typed
        )

    SocialContributionYear.objects.update_or_create(
        year=year,
        defaults={
            "minimum_wage": minimum,
            "minimum_wage_from_july": stepped,
            "forecast_average_wage": forecast,
        },
    )

    return redirect("contribution_bases", year=year)


@staff_only
@require_POST
def social_bases_remove(request: AuthenticatedHttpRequest, year: int) -> HttpResponse:
    """Take a year's announced wages off, leaving it as one nobody has entered.

    What a payment already recorded came to is not touched, as with the health bases: a month
    stops stating what it owes rather than stopping having been paid.
    """
    if refused := _admin_refusal(request, "cleared", "contribution_bases", year):
        return refused

    SocialContributionYear.objects.filter(year=year).delete()

    return redirect("contribution_bases", year=year)


@require_POST
def settlement_record(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Record paying a year's annual health contribution settlement, on the day it was paid.

    It belongs to the year rather than to any of its months: it recomputes every insured month
    at the band the year ended in and charges the difference, riding in the DRA for April
    without being April's contribution. So it is recorded against the year, and the month
    pages neither state it nor settle it.

    The amount comes from the schedule rather than from the request, as a month's does: the
    difference is worked out here and there is nothing for a payer to type. One that rose after
    it was paid takes another payment, of what is left. It goes in as
    health alone, art. 11 ust. 1a deducting half of it on the cash basis the payment date
    decides - a settlement paid in May is deducted from the year it was paid in, not the year
    it settles. So the day is entered: never one before the year it settles is over, and never
    one that has not arrived.

    A settlement that comes out a refund is refused: money claimed back is not a payment, and
    the claim is made in the DRA rather than here. So is a year that has not ended - the band
    it settles at follows revenue to December, the DRA carrying it is the one for the following
    April, and half of what went in here would be deducted from the wrong year besides.

    The year before the seller's first month in Work Another Day (`obligations.is_year_before`)
    was settled elsewhere, at a figure worked out there, so its settlement is recorded at the
    amount typed in, which the year after deducts.
    """
    seller = taxpayer(request, pk)

    today = today_in_poland()
    page: dict[str, Any] = {"pk": seller.pk, "year": year}
    typed = {"settled_on": str(request.POST.get("settled_on", "")).strip()}

    with transaction.atomic():
        if _settles_elsewhere(seller, year):
            typed["settled_amount"] = str(request.POST.get("amount", "")).strip()
            settled = seller.contribution_payments.filter(settles_year=year).exists()
            left = None
        else:
            # Without holidays, which shift the date and bear on no figure: what is wanted is what
            # is left to pay, and whether the year is over enough for it to be a payment.
            schedule = obligations.schedule(seller, year, set(), today=today)
            if not schedule.settlement_payable:
                return feedback.refuse(
                    request,
                    f"Not recorded: no rozliczenie składki zdrowotnej is due for {year}.",
                    "obligations",
                    **page,
                )

            settlement = next(each for each in schedule.deadlines if each.kind is obligations.DeadlineKind.SETTLEMENT)
            settled = settlement.is_settled
            left = settlement.amount

        if settled:
            return feedback.refuse(
                request,
                f"Not recorded: {year}'s rozliczenie składki zdrowotnej is already paid.",
                "obligations",
                **page,
            )

        paid_on = tax_payments.read_paid_on(typed["settled_on"], datetime.date(year + 1, 1, 1))
        if isinstance(paid_on, str):
            return feedback.refuse(request, paid_on, "obligations", **page, field="settled_on", typed=typed)

        if left is None:
            left = tax_payments.read_paid_amount(typed["settled_amount"])
            if left is None:
                return feedback.refuse(
                    request, tax_payments.AMOUNT_REFUSED, "obligations", **page, field="settled_amount", typed=typed
                )

        ContributionPayment.objects.create(seller=seller, settles_year=year, paid_on=paid_on, health=left)

    return redirect("obligations", pk=seller.pk, year=year)


@require_POST
def return_payment_record(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Record what the year's filed PIT-28 leaves to pay as paid (`tax_payments.record_return_payment`),
    on the day entered and, for a return recorded by hand or corrected since, at the amount entered.
    The seller is read and the row written under the write lock, as `payments_record` does."""
    typed = {"return_paid_on": str(request.POST.get("paid_on", "")).strip()}
    amount = request.POST.get("amount")
    if amount is not None:
        typed["return_amount"] = str(amount).strip()

    with transaction.atomic():
        seller = taxpayer(request, pk)
        page: dict[str, Any] = {"pk": seller.pk, "year": year}

        try:
            tax_payments.record_return_payment(seller, year, typed["return_paid_on"], typed.get("return_amount"))
        except tax_payments.RefusedError as error:
            if not error.field:
                return feedback.refuse(request, str(error), "obligations", **page)

            return feedback.refuse(
                request, str(error), "obligations", **page, field=f"return_{error.field}", typed=typed
            )

    return redirect("obligations", pk=seller.pk, year=year)


@require_POST
def return_payment_remove(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Take what the year's PIT-28 left to pay off as paid again (`tax_payments.remove_return_payment`)."""
    seller = taxpayer(request, pk)

    tax_payments.remove_return_payment(seller, year)

    return redirect("obligations", pk=seller.pk, year=year)


def _settles_elsewhere(seller: Seller, year: int) -> bool:
    """Whether a year's health settlement was worked out elsewhere and is entered at what was paid:
    the year before the first month's, from the first year settled annually."""
    return obligations.is_year_before(seller, year) and year >= obligations.FIRST_SETTLED_YEAR


@require_POST
def december_record(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Record the składki for December of the year before the first month's year, paid in the year
    after, which deducts them (art. 11 ust. 1 and 1a).

    That year lists no months, having been handled elsewhere, so the payment is entered on its
    Overview: the day, the amount paid, and the health contribution December's DRA declared,
    which divides the payment as ZUS does (`obligations.split_paid`) with the social insurances
    worked out here. A payment made in December itself is the year's own and is not asked for.

    December under wakacje składkowe owed the health contribution alone (art. 17a ustawy o sus),
    and that year has no month page to record the grant on, so the form asks, and the grant is
    recorded with the payment as a month page records it (`ContributionHoliday`): the whole payment
    is then health, and the DRA's figure is not needed to divide it.
    """
    seller = taxpayer(request, pk)

    page: dict[str, Any] = {"pk": seller.pk, "year": year}
    holiday = request.POST.get("holiday") == "1"
    if refusal := _december_refusal(seller, year, holiday=holiday):
        return feedback.refuse(request, refusal, "obligations", **page)

    december = datetime.date(year, obligations.DECEMBER, 1)
    typed = {
        "december_paid_on": str(request.POST.get("paid_on", "")).strip(),
        "december_amount": str(request.POST.get("amount", "")).strip(),
        "december_health": str(request.POST.get("health", "")).strip(),
        "december_holiday": "1" if holiday else "",
    }

    with transaction.atomic():
        if seller.contribution_payments.filter(covers=december).exists():
            refusal = f"Not recorded: December {year}'s składki are already recorded. Reload the page."
        else:
            refusal = _holiday_taken(seller, december) if holiday else ""
        if refusal:
            return feedback.refuse(request, refusal, "obligations", **page)

        paid_on = tax_payments.read_paid_on(typed["december_paid_on"], datetime.date(year + 1, 1, 1))
        if isinstance(paid_on, str):
            return feedback.refuse(request, paid_on, "obligations", **page, field="december_paid_on", typed=typed)

        paid = tax_payments.read_paid_amount(typed["december_amount"])
        if paid is None:
            return feedback.refuse(
                request, tax_payments.AMOUNT_REFUSED, "obligations", **page, field="december_amount", typed=typed
            )

        parts = _december_parts(seller, year, paid, typed["december_health"], holiday=holiday)
        if parts is None:
            return feedback.refuse(
                request, DECLARED_REFUSED, "obligations", **page, field="december_health", typed=typed
            )

        social, funds, health = parts
        ContributionPayment.objects.create(
            seller=seller, covers=december, paid_on=paid_on, social=social, funds=funds, health=health
        )
        if holiday:
            ContributionHoliday.objects.get_or_create(
                seller=seller, month=december, defaults={"with_december_payment": True}
            )

    return redirect("obligations", pk=seller.pk, year=year)


def _december_refusal(seller: Seller, year: int, *, holiday: bool) -> str:
    """Why December's składki are not recorded on the Overview of `year`, or nothing where they
    are: a year that is not the one before the first month's, a December that could not be under
    wakacje składkowe (`obligations.is_claimable`), or one with no social figure to divide by. With
    the reliefs not chosen, neither of the last two is known, and the reason is that."""
    december = datetime.date(year, obligations.DECEMBER, 1)
    if not obligations.is_year_before(seller, year):
        return "Not recorded: your business start date or first month changed. Reload the page."

    if not seller.reliefs_chosen:
        return feedback.not_done("recorded", obligations.NO_RELIEFS)

    if holiday:
        return "" if obligations.is_claimable(seller, december) else HOLIDAY_NOT_CLAIMABLE

    if contributions.social(seller, year, obligations.DECEMBER) is None:
        return _no_december_social(year)

    return ""


def _no_december_social(year: int) -> str:
    """Why December's składki of `year` are not recorded where no social figure is worked out for
    that December."""
    return f"Not recorded: Work Another Day doesn't work out składki for December {year}."


def _december_parts(
    seller: Seller, year: int, paid: decimal.Decimal, typed_health: str, *, holiday: bool
) -> tuple[decimal.Decimal, decimal.Decimal, decimal.Decimal] | None:
    """December's payment as its social insurances, FP and FS, and health contribution: all health
    under wakacje składkowe, which owed no social ones, and otherwise divided by December's social
    figure and its DRA's health. Nothing where that health is not an amount."""
    if holiday:
        return obligations.ZERO, obligations.ZERO, paid

    owed = contributions.social(seller, year, obligations.DECEMBER)
    health = tax_payments.read_paid_amount(typed_health)
    if owed is None or health is None:
        return None

    return obligations.split_paid(paid, owed, health)


@require_POST
def december_remove(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Take December's składki off as paid again, on the Overview of the year before the first
    month's year (`december_record`), with the wakacje składkowe recorded with them."""
    # The seller read, and both taken off, under one write lock, so a payment recorded meanwhile
    # keeps the grant recorded with it.
    with transaction.atomic():
        seller = taxpayer(request, pk)

        # December of any other year is a month with a page of its own, taken off there.
        # A payment made in December itself, which the card doesn't list, stays.
        if obligations.is_year_before(seller, year):
            december = datetime.date(year, obligations.DECEMBER, 1)
            seller.contribution_payments.filter(joining.paid_after(year), covers=december).delete()
            _forget_december_grant(seller, december)

    return redirect("obligations", pk=seller.pk, year=year)


def _forget_december_grant(seller: Seller, december: datetime.date) -> None:
    """Take off the wakacje składkowe recorded with December's składki of the year before on its
    Overview, once those are taken off. A grant recorded on a month page stays."""
    seller.contribution_holidays.filter(month=december, with_december_payment=True).delete()


@require_POST
def settlement_remove(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Take a year's settlement payment off again, where it was recorded by mistake.

    The one the form names, of a settlement that rose and was paid in parts: the others stand, each
    on its own day, the year it was paid in being the year that deducts it.
    """
    seller = taxpayer(request, pk)

    for payment in seller.contribution_payments.filter(settles_year=year):
        if str(payment.pk) == request.POST.get("payment"):
            payment.delete()

    return redirect("obligations", pk=seller.pk, year=year)


@require_POST
def registration_record(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Record that the ZUS forms a change of regime asks for were filed, and on which day.

    Pressed on the year's Overview straight after filing them in eZUS, as a month's DRA is on its
    page. The change is the one the year carries (`obligations.registration_changes`) as the page
    showed it: the day it takes effect, which both forms are dated, the regimes it moves from and
    to, and their codes. A page shown before the start date, the reliefs, or a job or a pension
    were changed can name a change there no longer is, and is refused. Never a filing day before
    the change, and never one that has not arrived. A second press is the change already recorded
    and keeps what it was first recorded with.
    """
    seller = taxpayer(request, pk)

    page: dict[str, Any] = {"pk": seller.pk, "year": year}
    change = _posted_change(request, obligations.registration_changes(seller, year))
    if change is None:
        return feedback.refuse(
            request, "Not recorded: the forms due have changed. Check them and record again.", "obligations", **page
        )

    # The date's field as the page names it for this change, one of several there may be.
    field = f"registration_filed_on-{change.on:%Y-%m-%d}"
    typed = {field: str(request.POST.get("filed_on", "")).strip()}
    try:
        filed_on = datetime.date.fromisoformat(typed[field])
    except ValueError:
        return feedback.refuse(request, "Enter a valid date.", "obligations", **page, field=field, typed=typed)

    if not change.on <= filed_on <= today_in_poland():
        return feedback.refuse(
            request,
            f"Enter a date from {change.on:%-d %B %Y} to today.",
            "obligations",
            **page,
            field=field,
            typed=typed,
        )

    ZusRegistration.objects.get_or_create(
        seller=seller,
        effective_on=change.on,
        leaves=str(change.leaves),
        joins=str(change.joins),
        leaves_code=change.leaves_code,
        joins_code=change.joins_code,
        defaults={"filed_on": filed_on},
    )

    return redirect("obligations", pk=seller.pk, year=year)


@require_POST
def registration_remove(request: AuthenticatedHttpRequest, pk: str, year: int) -> HttpResponse:
    """Take a change's ZUS forms off as filed again, where they were recorded by mistake.

    The change as the page showed it, by its day, its regimes and their codes, so forms recorded for another
    change that day stay.
    """
    seller = taxpayer(request, pk)

    change = _posted_change(request, obligations.registration_changes(seller, year))
    if change is not None:
        seller.zus_registrations.filter(
            effective_on=change.on,
            leaves=str(change.leaves),
            joins=str(change.joins),
            leaves_code=change.leaves_code,
            joins_code=change.joins_code,
        ).delete()

    return redirect("obligations", pk=seller.pk, year=year)


def _posted_change(
    request: AuthenticatedHttpRequest, changes: tuple[contributions.Change, ...]
) -> contributions.Change | None:
    """The one of `changes` a form names by its day, its regimes and their codes, or nothing where none is."""
    names = ("effective_on", "leaves", "joins", "leaves_code", "joins_code")
    posted = tuple(str(request.POST.get(name, "")) for name in names)

    return next((change for change in changes if change.named == posted), None)


def _joiner(request: AuthenticatedHttpRequest, pk: str) -> Seller:
    """The seller of this user's with that id, where the joining mid-year wizard applies to it
    (`joining.applies`). For any other, the wizard's pages are not found."""
    seller = _owned(request, Seller, pk)
    if not joining.applies(seller):
        raise Http404

    return seller


@require_GET
def joining_hub(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's hub: its steps, each with its status, and how many of the
    required ones are done. Reachable by its address once they all are, to change an answer."""
    seller = _joiner(request, pk)

    return render(request, "wad/joining.html", {"seller": seller, "progress": joining.progress(seller)})


def _joining_step(
    seller: Seller, url_name: str, *, back: str = "", progress: joining.Progress | None = None
) -> dict[str, object]:
    """What every step page of the joining mid-year wizard draws (`_joining_step.html`): the list
    of steps, read afresh unless the page has read them (`progress`), the step in hand, and where
    Back goes: the step before, unless the page names another (`back`)."""
    progress = progress or joining.progress(seller)

    return {
        "seller": seller,
        "progress": progress,
        "step": next(step for step in progress.steps if step.url_name == url_name),
        "back": back or progress.before(url_name),
    }


@require_http_methods(["GET", "POST"])
def joining_first_month(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's First month: the seller's start date, shown, and its first
    month in Work Another Day, chosen from a menu (`joining.first_months`).

    Continue moves the first month, refused where it would strand an entry as the seller form
    refuses it, and opens the next step. A new month makes the wizard's answers about other months,
    so they are set aside, and those given for the new month before are taken up
    (`joining.set_aside`). The month the business started leaves nothing to bring over: the wizard
    ends, and the dashboard says so.
    """
    if request.method == "GET":
        return render(request, "wad/joining_first_month.html", _first_month_page(_joiner(request, pk)))

    # Checked and saved under the write lock, the seller read there: a start date, an entry or a
    # purchase saved since the page was read is the one checked.
    typed = str(request.POST.get("first_month", ""))
    with transaction.atomic():
        seller = _joiner(request, pk)
        chosen = next((month for month in joining.first_months(seller) if f"{month:%Y-%m}" == typed), None)
        if chosen is None:
            errors = {"first_month": "Choose a month from the list."}
            # Shown unchosen, so the menu does not show its first month as if it were the choice.
            typed = ""
        elif stranding := entries.stranding(seller, started=seller.business_started_on, first=chosen):
            errors = {"first_month": stranding.message}
        elif seller.keeps_vat and (
            stranded := purchases.stranding(seller, registered=seller.vat_registered_from, first_month=chosen)
        ):
            errors = {"first_month": next(iter(stranded.values()))}
        else:
            errors = {}
            if chosen != seller.taxes_from:
                given_for = (seller.business_started_on, seller.taxes_from)
                seller.first_month = chosen
                joining.set_aside(seller, given_for)

            seller.joining_first_month_confirmed = True
            seller.save(update_fields=["first_month", *joining.ANSWER_FIELDS])

    if errors:
        return render(
            request,
            "wad/joining_first_month.html",
            {**_first_month_page(seller), "errors": errors, "form_data": {"first_month": typed}},
        )

    if not joining.applies(seller):
        feedback.toast(request, "No earlier months to bring over.")
        return redirect("index")

    return redirect(joining.progress(seller).after("joining_first_month"), pk=seller.pk)


@require_http_methods(["GET", "POST"])
def joining_revenue_check(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's check of Earlier revenue: the entries of each month handled
    elsewhere, their count and przychód. Continue saves the check as passed (`joining.check_revenue`)
    and opens the next step. It is about the entries, what the DRAs declared and the months the page
    showed (`revision`, posted with it): sent from a page drawn before any of them, or the start
    date, changed, it is refused, and the check is drawn again as it stands. Not found for a first
    month in January, which leaves no month of its year handled elsewhere.
    """
    # Read, compared and saved under the write lock, the seller read there: an entry or an answer
    # saved meanwhile is in both what the page shows and its digest, or in neither.
    with transaction.atomic():
        seller = _revenue_joiner(request, pk)
        register = joining.earlier_rows(seller)
        entered = joining.revenue_revision(seller, register)
        revision = joining.shown_revision(seller, entered)
        passed = request.method == "POST" and request.POST.get("revision") == revision
        if passed:
            joining.check_revenue(seller, entered)
        else:
            shown = _revenue_check_figures(seller, register, revision)

    if passed:
        return redirect(joining.progress(seller).after("joining_revenue"), pk=seller.pk)

    if request.method == "POST":
        feedback.refuse_here(request, ENTRIES_CHANGED)

    back = "joining_revenue_entries" if seller.joining_register_kept in ENTRY_WAYS else "joining_revenue"

    return render(
        request, "wad/joining_revenue_check.html", {**_joining_step(seller, "joining_revenue", back=back), **shown}
    )


ENTRIES_CHANGED = "Not saved: your entries or DRAs changed since you opened this page. Check them again."


# Where Earlier revenue asks the register was kept, each answer's way in (`?from=`): a JPK_EWP the
# other app produced, the invoices in KSeF, or entries typed in (`ENTRY_WAYS`). The fourth, no
# revenue at all, has nothing to bring in.
ENTRY_WAYS = ("app", "ksef", "typed")
REVENUE_WAYS = (*ENTRY_WAYS, "none")

SENDS_ONLY_SAVED = (
    "Token saved, but it can only send invoices. "
    "To import, replace it with one that also has the Przeglądanie faktur permission."
)
SENDS_ONLY_NOT_IMPORTED = (
    "Not imported: your KSeF token can only send invoices. "
    "Replace it with one that also has the Przeglądanie faktur permission."
)


@require_http_methods(["GET", "POST"])
def joining_revenue(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Earlier revenue: where the register of the months handled
    elsewhere was kept (`REVENUE_WAYS`), the answer chosen shown as `?from=`, or else the one saved
    (`Seller.joining_register_kept`).

    Continue saves the answer sent and opens the page bringing the entries in for it
    (`joining_revenue_entries`); no revenue, or no answer, opens the check of the months. No revenue
    also passes the check for the entries held now (`joining.check_revenue`). No revenue
    is said of the months the page showed (`months`, posted with it): sent from a page drawn before
    the start date or the first month changed, which make them other months, it is refused, and the
    question is drawn again as it stands.
    """
    if request.method == "POST":
        sent = str(request.POST.get("from", ""))
        # Compared and saved under the write lock, the seller read there.
        with transaction.atomic():
            seller = _revenue_joiner(request, pk)
            moved = sent == "none" and request.POST.get("months") != _earlier_bounds(seller)
            if sent in REVENUE_WAYS and not moved:
                _keep_register_answer(seller, sent)
                if sent == "none":
                    joining.check_revenue(seller, joining.revenue_revision(seller))

        if moved:
            feedback.refuse_here(request, MONTHS_CHANGED)
            return _revenue_question(request, seller, way=sent)
        if sent in ENTRY_WAYS:
            return redirect("joining_revenue_entries", pk=seller.pk)
        return redirect("joining_revenue_check", pk=seller.pk)

    seller = _revenue_joiner(request, pk)

    return _revenue_question(request, seller, way=str(request.GET.get("from", "")) or seller.joining_register_kept)


MONTHS_CHANGED = "Not saved: the months to bring over changed since you opened this page. Answer again."


def _revenue_question(request: AuthenticatedHttpRequest, seller: Seller, *, way: str) -> HttpResponse:
    """Earlier revenue's question, at the answer given, with the months it is about."""
    return render(
        request,
        "wad/joining_revenue.html",
        {
            **_joining_step(seller, "joining_revenue"),
            "way": way if way in REVENUE_WAYS else "",
            "period": joining.earlier_period(seller),
            "months": _earlier_bounds(seller),
        },
    )


def _earlier_bounds(seller: Seller) -> str:
    """The months handled elsewhere as the question posts them: the first day an entry may be
    dated, and the first month, so a start date moved within its month changes them too."""
    return f"{entries.earliest(seller)}:{seller.taxes_from}"


@require_http_methods(["GET", "POST"])
def joining_revenue_entries(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Earlier revenue's second page: the way in its answer gives (`ENTRY_WAYS`), the answer the
    one sent as `?from=`, or else the one saved. Upload, Import, Save token and Add entry each post
    to their own address, save the answer their way in gives, and come back here. Continue opens
    the check of what came in. With no answer that brings entries in, Earlier revenue's question
    opens instead.

    The rate of an entry imported or typed in follows the year's contracts
    (`entries.year_contracts`): their one rate as text, with the menu for another folded under it,
    open where another rate was chosen; the menu at 12% where there is no contract; the menu with
    nothing chosen, and a notice, where they have several.
    """
    seller = _revenue_joiner(request, pk)
    if request.method == "POST":
        return redirect("joining_revenue_check", pk=seller.pk)

    page = _revenue_page(request, seller)
    if not page["way"]:
        return redirect("joining_revenue", pk=seller.pk)

    return render(request, "wad/joining_revenue_entries.html", page)


def _keep_register_answer(seller: Seller, way: str) -> None:
    """Save Earlier revenue's answer to where the register was kept, so the step shows it again.
    Another answer than the one the check was passed under undoes it (`joining.revenue_revision`):
    the register is to be brought in from somewhere else."""
    if seller.joining_register_kept != way:
        seller.joining_register_kept = way
        seller.save(update_fields=["joining_register_kept"])


@require_POST
def joining_upload(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Earlier revenue's Upload: the entries of the JPK_EWP(4) the other app produced, as the
    Register tab's upload adds them, back on the step saying what was added or, under the upload,
    why nothing was."""
    seller = _revenue_joiner(request, pk)
    _keep_register_answer(seller, "app")
    back = _revenue_url(seller, "app")

    try:
        uploaded = _upload_entries(request, seller)
    except entries.UploadError as error:
        return feedback.refuse(request, feedback.not_done("uploaded", error), back, field="upload")

    feedback.notice(request, uploaded)

    return redirect(back)


@require_POST
def joining_import(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Earlier revenue's Import from KSeF: the invoices issued there, at the rate sent, as the
    Register tab's import adds them, back on the step saying what was added or, under the import,
    why nothing was. A token that can only send, one KSeF refuses, or a request KSeF denies is said
    beside the field replacing it."""
    seller = _revenue_joiner(request, pk)
    _keep_register_answer(seller, "ksef")
    back = _revenue_url(seller, "ksef", request)

    data_key = keys.data_key(request)
    if data_key is None:
        return _log_in_again(request, "import from KSeF")

    try:
        imported = _import_entries(request, seller, data_key)
    except reading.ForbiddenError:
        return feedback.refuse(request, SENDS_ONLY_NOT_IMPORTED, back, field="token")
    except reading.TokenRefusedError:
        return feedback.refuse(request, "Not imported: KSeF refused your token. Enter a new one.", back, field="token")
    except reading.AccessDeniedError as error:
        return feedback.refuse(request, feedback.not_done("imported", error), back, field="token")
    except (reading.ReadError, entries.ImportRefusedError, submission.InvoiceStateError) as error:
        return feedback.refuse(request, feedback.not_done("imported", error), back, field="import")

    if _unpaid(seller):
        imported += " Enter the payment date on each foreign-currency invoice."
    feedback.notice(request, imported)

    return redirect(back)


@require_POST
def joining_entry(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Earlier revenue's Add entry: an invoice from a register kept in a spreadsheet or on paper,
    or an FX difference on an earlier invoice, with every column of the register at the rate sent,
    as the Register tab's form adds one. An invoice saves the answer Somewhere else; an FX
    difference leaves the answer saved as it is. Refused, the step comes back with Add entry's
    dialog open and its fields in error."""
    seller, entry, errors = _add_entry(request, pk, _revenue_joiner, kept_here=False)
    # An FX difference is added here whatever the answer, as the KSeF way in sends it here.
    if not request.POST.get("difference"):
        _keep_register_answer(seller, "typed")
    if entry is None:
        return render(
            request,
            "wad/joining_revenue_entries.html",
            {**_revenue_page(request, seller, way="typed"), "errors": errors, "form_data": request.POST},
        )

    feedback.notice(request, f"Entry {entry.document} added.")

    return redirect(_revenue_url(seller, "typed", request))


@require_POST
def joining_token(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Earlier revenue's Save token: the seller's KSeF token, checked at once with one small read
    (`reading.can_read`) and sealed as the seller form seals it.

    One KSeF refuses, or whose read it refuses for another reason, is not saved. One that can only
    send is saved, since it still sends, and the step says so beside the field replacing it. One KSeF
    could not be asked about, unreachable or limiting requests, is saved, and the step says it was
    not checked and why, as Import says it.
    """
    seller = _revenue_joiner(request, pk)
    _keep_register_answer(seller, "ksef")
    back = _revenue_url(seller, "ksef", request)

    token = str(request.POST.get("ksef_token", "")).strip()
    refusal = lengths.refusal(token, parties.KSEF_TOKEN_LENGTH) if token else "Enter the token."
    if refusal:
        return feedback.refuse(request, refusal, back, field="ksef_token")

    data_key = keys.data_key(request)
    if data_key is None:
        return _log_in_again(request, "save the KSeF token")

    # What the token is checked for, compared again under the write lock.
    checked_nip = seller.nip
    unchecked = None
    try:
        readable = reading.can_read(seller, token)
    except reading.UnavailableError as error:
        readable, unchecked = None, error
    except reading.ReadError as error:
        refused = (
            "KSeF refused this token. Check it or generate a new one."
            if isinstance(error, reading.TokenRefusedError)
            else "KSeF could not check this token. Make sure it's correct, or try again later."
        )
        return feedback.refuse(request, refused, back, field="ksef_token")

    # Saved under the write lock, the seller and its owner read there: a NIP saved while KSeF was
    # asked is not the one the token was checked for, and a password set since this session was
    # authenticated replaced the key the session holds, under which the token would be sealed.
    with transaction.atomic():
        seller = _revenue_joiner(request, pk)
        moved = seller.nip != checked_nip or not _same_password(request)
        if not moved:
            keys.seal(seller, token, data_key)
            seller.save(update_fields=["ksef_token_sealed"])

    if moved:
        message = "Not saved: your NIP or password changed while KSeF checked the token. Save it again."
        return feedback.refuse(request, message, back, field="ksef_token")

    if readable is False:
        return feedback.refuse(request, SENDS_ONLY_SAVED, back, field="token")

    if unchecked is not None:
        feedback.warn(request, f"Token saved. {feedback.not_done('checked', unchecked)}")
    else:
        feedback.notice(request, "Token saved.")

    return redirect(back)


def _same_password(request: AuthenticatedHttpRequest) -> bool:
    """Whether the user's password is still the one the session was authenticated with, which
    Django checks the session against as it loads the user: a password set since, by a reset say,
    replaced the data key the session holds (`keys.replace`)."""
    return User.objects.filter(pk=request.user.pk, password=request.user.password).exists()


def _revenue_url(seller: Seller, way: str, request: AuthenticatedHttpRequest | None = None) -> str:
    """The address of Earlier revenue's way in for one of its answers (`ENTRY_WAYS`), and the rate
    the request sent where it is one the menu holds, so coming back keeps the rate chosen."""
    url = f"{reverse('joining_revenue_entries', kwargs={'pk': seller.pk})}?from={way}"
    rate = ryczalt_rate_value(entries.chosen_rate(request.POST.get("rate"))) if request else ""

    return f"{url}&rate={rate}" if rate else url


def _revenue_page(request: AuthenticatedHttpRequest, seller: Seller, *, way: str = "") -> dict[str, object]:
    """What Earlier revenue's way in draws: the list of steps, Back opening the question, the answer
    whose way in it is, nothing where it brings no entries in, the months handled elsewhere, and
    the year's contracts with the rate an entry imported or typed in is offered at. Under it, every
    entry brought over (`joining.entries_brought_over`), each opening its entry, where the payment
    of one in another currency is recorded, and how many of those have none (`_unpaid`), and whether
    an invoice among them has no buyer's tax ID, which the register leaves empty only for an
    internal document or a fiscal report. An entry uploaded with no buyer's country is taken as one
    of those, or a sale to a private person, and left out.

    The rate chosen is the one sent: by the form drawn again, or carried back by an action
    (`_revenue_url`). Where it is not the contracts' one rate, the menu under their rate is open.
    """
    way = way or str(request.GET.get("from", "")) or seller.joining_register_kept
    way = way if way in ENTRY_WAYS else ""
    contracts = entries.year_contracts(seller)
    offered = ryczalt_rate_value(contracts.rate)
    sent = request.POST.get("rate") if request.method == "POST" else request.GET.get("rate")
    chosen = ryczalt_rate_value(entries.chosen_rate(sent))
    first = seller.taxes_from
    brought_over = joining.entries_brought_over(seller)
    without_tax_id = brought_over.filter(kind=RegisterEntry.Kind.DOCUMENT, buyer_tax_id="").exclude(
        source=RegisterEntry.Source.UPLOADED, buyer_country=""
    )

    return {
        **_joining_step(seller, "joining_revenue", back="joining_revenue"),
        # Continue posts here from a typed entry drawn again at Add entry's address too.
        "action": reverse("joining_revenue_entries", kwargs={"pk": seller.pk}),
        "way": way,
        "brought_over": brought_over,
        "unpaid": _unpaid(seller),
        "counted_twice": ewidencja.counted_twice(joining.earlier_rows(seller)),
        "no_buyer_tax_id": without_tax_id.exists(),
        "period": joining.earlier_period(seller),
        "earliest": entries.earliest(seller),
        "until": first - datetime.timedelta(days=1) if first else None,
        "contracts": contracts,
        "ryczalt_rates": ryczalt_rates(ENTRY_RYCZALT_RATES),
        "selected_ryczalt_rate": chosen or offered,
        "offered_rate": offered,
        "offered_percent": contracts.rates[0].percent if len(contracts.rates) == 1 else "",
        "other_rate": bool(chosen) and chosen != offered,
        "ksef_app_url": KSEF_APPS[settings.KSEF_ENVIRONMENT],
        "today": today_in_poland(),
        "currencies": CURRENCIES,
        "countries": COUNTRIES,
    }


def ryczalt_rate_value(rate: RyczaltRate | None, kinds: Mapping[RyczaltRate, str] = ENTRY_RYCZALT_RATES) -> str:
    """A rate as the menus of rates send it, which `entries.chosen_rate` reads: 12.00, or
    8.50-rising. Nothing for no rate, or one `kinds`, an entry's unless told otherwise, does not hold."""
    if rate is None or rate not in kinds:
        return ""

    return f"{rate.rate.quantize(GROSZ)}{entries.RISING if rate.rises else ''}"


def _revenue_joiner(request: AuthenticatedHttpRequest, pk: str) -> Seller:
    """The seller of this user's with that id, where the joining mid-year wizard asks it for Earlier
    revenue and Check DRAs: its first month is not January, so a month of its year was handled
    elsewhere."""
    seller = _joiner(request, pk)
    if not entries.takes_documents(seller):
        raise Http404

    return seller


def _revenue_check_figures(seller: Seller, register: list[ewidencja.Entry], revision: str) -> dict[str, object]:
    """What the check of Earlier revenue shows of the entries (`register`), read with its digest
    (`revision`) under the caller's write lock: each month handled elsewhere with its entries, any
    entries at a rate the year can't be worked out with or that may count revenue twice, whether any
    month's DRA is known and the first whose DRA declared another przychód, the foreign-currency
    invoices with no payment date, and those months as one period. The list of steps beside it, with
    Back opening the way in of the answer saved, or the question where it brings no entries in, is
    drawn after the lock."""
    months = joining.earlier_revenue(seller, register)

    return {
        "months": months,
        "revision": revision,
        "mismatch": joining.rate_mismatch(seller),
        "counted_twice": ewidencja.counted_twice(register),
        "period": joining.earlier_period(seller),
        "has_entries": any(each.count for each in months),
        "declares": any(each.declared is not None for each in months),
        "gap": next((each for each in months if each.gap), None),
        "unpaid": _unpaid(seller),
    }


@require_http_methods(["GET", "POST"])
def joining_dras(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Check DRAs, optional: a KEDU file exported from ePłatnik,
    imported on the page as the Overview's Import DRAs imports it (`_import_dras`), and what its
    DRAs declared beside what Work Another Day works out and holds (`joining.differences`), drawn in
    the answer, which the browser's tab keeps (`_kept_differences.html`); the server stores none of
    it. An import marks the step done (`Seller.joining_dras_checked`). Not found for a first month
    in January, which leaves no month of its year handled elsewhere.

    Import sends the step's form with the file. Continue sends it without, and opens the next step.
    """
    seller = _revenue_joiner(request, pk)
    if request.method == "GET":
        return render(request, "wad/joining_dras.html", _joining_step(seller, "joining_dras"))

    if "import" not in request.POST:
        return redirect(joining.progress(seller).after("joining_dras"), pk=seller.pk)

    imported = _import_dras(request, seller)
    if isinstance(imported, str):
        return render(request, "wad/joining_dras.html", {**_joining_step(seller, "joining_dras"), "refusal": imported})

    # As the import left it: it may have taken Earlier revenue's check back.
    seller = imported.seller
    Seller.objects.filter(pk=seller.pk).update(joining_dras_checked=True)
    seller.joining_dras_checked = True

    return render(
        request,
        "wad/joining_dras.html",
        {
            **_joining_step(seller, "joining_dras"),
            "imported": _imported_dras(imported),
            "differences": joining.differences(imported),
        },
    )


def _first_month_page(seller: Seller) -> dict[str, object]:
    """What First month draws: the list of steps, the months its menu offers, and last month, which
    its info box names."""
    today = today_in_poland()

    return {
        **_joining_step(seller, "joining_first_month"),
        "months": joining.first_months(seller),
        "last_month": (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1),
    }


# Why Paid for <year before> refuses an amount typed for December beside its tick for December paid
# in that December, or not paid.
DECEMBER_NONE_TYPED = "Clear the amount, or untick the box below."

# Why Paid for <year before> refuses a save that would leave December with neither a payment nor
# its tick, which leaves the step not done.
DECEMBER_NEEDED = "Enter the amount paid, or tick the box below."

# Why Paid for <year before> refuses a save sent from a page drawn before what it shows changed.
PAYMENTS_CHANGED = "Not saved: your payments changed since you opened this page. Check them again."

# Why a step of the joining mid-year wizard refuses a save sent after the start date or the first
# month changed so that the step no longer applies.
STEP_GONE = "Not saved: your business start date or first month changed."


@require_http_methods(["GET", "POST"])
def joining_year_before(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Paid for <year before>: December's składki of the year before
    the first month's year and its rozliczenie składki zdrowotnej, paid in the first month's year,
    which deducts them, each as the month paid and the amount. They are the records the year
    before's Overview keeps (`december_record`, `settlement_record`), shown as they stand. Not
    found where the business did not run in the year before.

    Continue checks what was typed, works out what it changes (`_year_before_changes`), and writes
    it under the write lock, then opens the next step. A tick for December paid in that December,
    or not paid, stands for its payment, there being none for the first month's year to deduct.
    Nothing is saved while any of it is refused. A page drawn before the seller's dates, its tick
    or the payments changed (`joining.PaidFor`) showed other records, so a save from it that would
    change anything is refused, and the step is drawn again as it stands; one that changes nothing,
    such as a second press of Continue, goes through. A save sent once the step no longer applies
    goes back to the hub, or the dashboard where the wizard is gone.
    """
    if request.method == "GET":
        seller, year = _year_before_joiner(request, pk)
        return render(
            request, "wad/joining_year_before.html", _year_before_page(seller, joining.paid_for(seller, year))
        )

    # Read, compared and saved under the write lock.
    with transaction.atomic():
        seller = _owned(request, Seller, pk)
        year = joining.year_before(seller) if joining.applies(seller) else None
        if year is not None:
            held = joining.paid_for(seller, year)
            # The tick is offered only beside a December row the step asks for, and stays as
            # stored beside one it leaves as it is.
            no_december = (
                bool(request.POST.get("december_none"))
                if held.editable(held.december)
                else seller.joining_no_december_payment
            )
            changes, errors = _year_before_changes(seller, held, request.POST, no_december=no_december)
            unchanged = (
                not errors
                and not changes
                and no_december == seller.joining_no_december_payment
                and seller.joining_year_before_saved
            )
            stale = request.POST.get("revision") != held.revision and not unchanged
            if not stale and not errors:
                for taken_off, payment in changes:
                    if taken_off is not None:
                        taken_off.delete()
                    if taken_off is not None and payment is None and taken_off.covers is not None:
                        _forget_december_grant(seller, taken_off.covers)
                    if payment is not None:
                        payment.save()

                seller.joining_year_before_saved = True
                seller.joining_no_december_payment = no_december
                seller.save(update_fields=["joining_year_before_saved", "joining_no_december_payment"])

    if year is None:
        if joining.applies(seller):
            return feedback.refuse(request, STEP_GONE, joining.HUB, pk=seller.pk)
        return feedback.refuse(request, STEP_GONE, "index")

    if stale:
        feedback.refuse_here(request, PAYMENTS_CHANGED)
        return render(request, "wad/joining_year_before.html", _year_before_page(seller, held))

    if errors:
        # Drawn with the digest checked above, of what the typing was checked against, so a page
        # sent again after a payment changed meanwhile is told apart. The tick is sent only ticked,
        # so an unticked one is kept unticked.
        form_data = {**request.POST.dict(), "december_none": "1" if no_december else ""}
        return render(
            request,
            "wad/joining_year_before.html",
            {**_year_before_page(seller, held), "errors": errors, "form_data": form_data},
        )

    return redirect(joining.progress(seller).after("joining_year_before"), pk=seller.pk)


def _year_before_joiner(request: AuthenticatedHttpRequest, pk: str) -> tuple[Seller, int]:
    """The seller of this user's with that id, where the joining mid-year wizard asks it for Paid
    for <year before>, and that year: its business ran in the year before the first month's."""
    seller = _joiner(request, pk)
    year = joining.year_before(seller)
    if year is None:
        raise Http404

    return seller, year


def _year_before_rows(seller: Seller, held: joining.PaidFor) -> list[tuple[str, tuple[ContributionPayment, ...]]]:
    """Paid for <year before>'s rows, each with the payments it holds: December's, and the
    rozliczenie's from the first year settled annually."""
    rows = [("december", held.december)]
    if _settles_elsewhere(seller, held.year):
        rows.append(("settlement", held.settlement))

    return rows


def _year_before_changes(
    seller: Seller, held: joining.PaidFor, post: QueryDict, *, no_december: bool
) -> tuple[list[tuple[ContributionPayment | None, ContributionPayment | None]], dict[str, str]]:
    """What saving Paid for <year before> changes, for each row it changes the payment to take off
    and the one to record, either of them none; or, where nothing is to be saved, why, by field.

    Everything typed is checked before anything is worked out from it. Only a row the step asks
    for is read (`joining.PaidFor.editable`). December asked for takes either an amount or the tick
    (`no_december`), so the step is never saved not done. Against the payment it holds: an amount
    left empty takes it off; the month and amount it shows keep it, its exact day included; its amount with
    another month keeps its split (`_year_before_parts`). Each is recorded on the 1st of the month
    paid, its day not known.
    """
    months = joining.paid_months(seller)
    asked = [(row, payments) for row, payments in _year_before_rows(seller, held) if held.editable(payments)]

    errors: dict[str, str] = {}
    typed = {row: _typed_transfer(post, row, months, errors) for row, _ in asked}
    december_typed = bool(str(post.get("december_amount", "")).strip())
    if "december" in typed and no_december == december_typed:
        errors["december_amount"] = DECEMBER_NONE_TYPED if no_december else DECEMBER_NEEDED
    if errors:
        return [], errors

    changes: list[tuple[ContributionPayment | None, ContributionPayment | None]] = []
    for row, payments in asked:
        payment = payments[0] if payments else None
        transfer = typed[row]
        if transfer is None:
            if payment is not None:
                changes.append((payment, None))
            continue

        month, paid = transfer
        if payment is not None and (payment.paid_on.replace(day=1), payment.total) == (month, paid):
            continue

        parts = _year_before_parts(seller, held.year, row, payment, paid)
        if isinstance(parts, str):
            errors[f"{row}_amount"] = parts
            continue

        social, funds, health = parts
        covering = (
            {"covers": datetime.date(held.year, obligations.DECEMBER, 1)}
            if row == "december"
            else {"settles_year": held.year}
        )
        recorded = ContributionPayment(
            seller=seller, paid_on=month, month_only=True, social=social, funds=funds, health=health, **covering
        )
        changes.append((payment, recorded))

    return ([], errors) if errors else (changes, errors)


def _typed_transfer(
    post: QueryDict, row: str, months: tuple[datetime.date, ...], errors: dict[str, str]
) -> tuple[datetime.date, decimal.Decimal] | None:
    """The month paid and the amount typed into one of Paid for <year before>'s rows, or nothing
    where the amount is left empty. Why either is refused goes into `errors`, by field, and what is
    returned then is not to be read."""
    typed_amount = str(post.get(f"{row}_amount", "")).strip()
    if not typed_amount:
        return None

    paid = tax_payments.read_paid_amount(typed_amount)
    if paid is None:
        errors[f"{row}_amount"] = tax_payments.AMOUNT_REFUSED

    typed_month = str(post.get(f"{row}_month", ""))
    month = next((each for each in months if f"{each:%Y-%m}" == typed_month), None)
    if month is None:
        errors[f"{row}_month"] = "Choose a month from the list."

    if paid is None or month is None:
        return None

    return month, paid


def _year_before_parts(
    seller: Seller, year: int, row: str, payment: ContributionPayment | None, paid: decimal.Decimal
) -> tuple[decimal.Decimal, decimal.Decimal, decimal.Decimal] | str:
    """A transfer typed into a row of Paid for <year before> as its social insurances, FP and FS,
    and health contribution, or why it is refused.

    The amount of the payment the row holds keeps that payment's split, as one recorded under
    wakacje składkowe or divided by its DRA on the Overview has. Otherwise the rozliczenie is all
    health, and December is taken as the whole of its DRA (`obligations.split_whole_dra`), refused
    where it is less than its składki społeczne, FP and FS, and for the reasons the Overview refuses it.
    """
    if payment is not None and payment.total == paid:
        return payment.social, payment.funds, payment.health

    if row == "settlement":
        return obligations.ZERO, obligations.ZERO, paid

    if refusal := _december_refusal(seller, year, holiday=False):
        return refusal

    owed = contributions.social(seller, year, obligations.DECEMBER)
    if owed is None:
        return _no_december_social(year)

    parts = obligations.split_whole_dra(paid, owed)
    if parts is None:
        return f"Enter the whole transfer. December's składki społeczne, FP and FS alone are {owed.total:.2f}."

    return parts


def _year_before_page(seller: Seller, held: joining.PaidFor) -> dict[str, object]:
    """What Paid for <year before> draws: the list of steps, the year, the months its menus offer,
    each row as `_shown_row` gives it, the tick, and the digest of what it shows. The tick is drawn
    as stored where December holds no payment."""
    months = joining.paid_months(seller)

    return {
        **_joining_step(seller, "joining_year_before"),
        "year": held.year,
        "months": months,
        "settles_elsewhere": _settles_elsewhere(seller, held.year),
        "december": _shown_row(held, held.december, due=months[0]),
        "settlement": _shown_row(held, held.settlement, due=min(datetime.date(held.year + 1, 5, 1), months[-1])),
        "no_december": seller.joining_no_december_payment and not held.december,
        "revision": held.revision,
    }


def _shown_row(
    held: joining.PaidFor, payments: tuple[ContributionPayment, ...], *, due: datetime.date
) -> dict[str, object]:
    """A row of Paid for <year before> as the page shows it: the month and the amount of the
    payment it holds, or the month it falls due in and no amount; or, for a row the step doesn't
    ask for, its payments as recorded."""
    if not held.editable(payments):
        return {"recorded": payments}

    if not payments:
        return {"month": f"{due:%Y-%m}", "amount": ""}

    return {"month": f"{payments[0].paid_on:%Y-%m}", "amount": f"{payments[0].total:.2f}"}


# Paid to ZUS's question, as its answers are sent: in the page's address while one is chosen, and
# with the form.
ZUS_ANSWERS = {"yes": True, "no": False}

# Why Paid to ZUS refuses a save sent from a page drawn before what it shows changed.
FIGURES_CHANGED = "Not saved: your figures changed since you opened this page. Check them again."


@require_http_methods(["GET", "POST"])
def joining_zus(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Paid to ZUS: each month handled elsewhere with what it was
    paid, worked out where nothing is recorded (`joining.paid_to`), and whether all of it was paid
    in full in the month shown. No offers to change each month's amount and month paid in a dialog
    of its own (`joining_zus_month`). The answer chosen and not yet saved is the page's `?paid=`,
    and under No so are the months changed in their dialogs (`_kept_zus`), dropped, and why said,
    where what the page shows changed since (`_kept_query`).

    Continue saves the answer with every month as shown, those changed under No as changed
    (`_save_zus`), then opens the next step.
    """
    if request.method == "GET":
        seller, year = _zus_joiner(request, pk)
        answer = ZUS_ANSWERS.get(str(request.GET.get("paid", "")), seller.joining_zus_answer)
        held = joining.paid_to(seller, year)
        # A month whose amount or month paid in the address is refused is drawn as it stands.
        kept = _kept_zus(held, request.GET, {}) if answer is False else {}
        # Any month's, as the months listed may have moved since.
        changed = any(key.startswith("amount_") for key in request.GET)
        if answer is False and changed and request.GET.get("revision") != held.revision:
            # Changed in dialogs on a page drawn before what it shows changed.
            feedback.refuse_here(request, FIGURES_CHANGED)
            kept = {}
        return render(request, "wad/joining_zus.html", _zus_page(seller, held, answer=answer, kept=kept))

    return _save_zus(request, pk, answer=ZUS_ANSWERS.get(str(request.POST.get("paid", ""))))


@require_POST
def joining_zus_month(request: AuthenticatedHttpRequest, pk: str, month: int) -> HttpResponse:
    """Paid to ZUS's Change for one month under No: the amount and month paid typed in its dialog,
    checked and kept with the months changed before it in the step's address (`_kept_zus`), back
    on the step under No. Nothing is saved until Continue.

    Refused, the step comes back with the month's dialog open on its fields in error. A dialog
    drawn before what the page shows changed, or for a month whose change the step no longer
    offers, is refused, and the step drawn again as it stands. One sent once the step no longer
    applies goes back to the hub, or the dashboard where the wizard is gone.
    """
    seller = _owned(request, Seller, pk)
    year = joining.earlier_year(seller) if joining.applies(seller) else None
    if year is None:
        return _step_gone(request, seller)

    held = joining.paid_to(seller, year)
    offered = any(each.month.month == month and each.editable for each in held.months)
    if held.reason or not offered or request.POST.get("revision") != held.revision:
        feedback.refuse_here(request, feedback.not_done("saved", held.reason) if held.reason else FIGURES_CHANGED)
        return render(request, "wad/joining_zus.html", _zus_page(seller, held, answer=False))

    errors: dict[str, str] = {}
    kept = _kept_zus(held, request.POST, errors)
    if errors:
        page = _zus_page(seller, held, answer=False, kept=kept, form_data=request.POST.dict(), errors=errors)
        return render(request, "wad/joining_zus.html", page)

    return redirect(f"{reverse('joining_zus', kwargs={'pk': seller.pk})}?{_kept_query(held, kept)}")


def _save_zus(request: AuthenticatedHttpRequest, pk: str, *, answer: bool | None) -> HttpResponse:
    """Save Paid to ZUS's answer with each month as shown, or under No with the amount and month
    paid typed for each month changed in its dialog (`_kept_zus`) in its place (`_zus_changes`),
    working out the DRA figures and payments it records (`joining.zus_changes`) and writing them
    under the write lock, then open the next step.

    Nothing is saved while any of it is refused, nor while the months can't be worked out, such as
    with the reliefs not chosen. A page drawn before the seller's dates, its answer or any figure it
    shows changed is refused where its save would change anything, and the step drawn again as it
    stands. A save sent once the step no longer applies goes back to the hub, or the dashboard where
    the wizard is gone. Not found for a first month in January, which leaves no month handled
    elsewhere.
    """
    # Read, compared and saved under the write lock.
    with transaction.atomic():
        seller = _owned(request, Seller, pk)
        year = joining.earlier_year(seller) if joining.applies(seller) else None
        if year is not None:
            held = joining.paid_to(seller, year)
            changes, errors = _zus_changes(seller, held, request.POST, answer=answer)
            unchanged = not held.reason and not errors and not changes and answer == seller.joining_zus_answer
            stale = request.POST.get("revision") != held.revision and not unchanged
            if not stale and not errors and not held.reason:
                for payment in changes.taken_off:
                    payment.delete()
                for payment in changes.saved:
                    payment.save()
                for month, health in changes.figures.items():
                    ContributionDeclaration.objects.update_or_create(
                        seller=seller, month=month, defaults={"health": health, "worked_out": True}
                    )
                for covers in {payment.covers for payment in changes.taken_off}:
                    obligations.take_off_worked_out(seller, covers)  # ty: ignore[invalid-argument-type]

                seller.joining_zus_answer = answer
                seller.save(update_fields=["joining_zus_answer"])

    if year is None:
        return _step_gone(request, seller)

    if held.reason or stale:
        feedback.refuse_here(request, feedback.not_done("saved", held.reason) if held.reason else FIGURES_CHANGED)
        return render(request, "wad/joining_zus.html", _zus_page(seller, held, answer=answer))

    if errors:
        # Drawn with the digest checked above, of what the typing was checked against.
        kept = _kept_zus(held, request.POST, {}) if answer is False else {}
        page = _zus_page(seller, held, answer=answer, kept=kept, form_data=request.POST.dict(), errors=errors)
        return render(request, "wad/joining_zus.html", page)

    return redirect(joining.progress(seller).after("joining_zus"), pk=seller.pk)


def _step_gone(request: AuthenticatedHttpRequest, seller: Seller) -> HttpResponse:
    """A step sent once it no longer applies: back to the hub, or the dashboard where the wizard
    is gone."""
    if joining.applies(seller):
        return feedback.refuse(request, STEP_GONE, joining.HUB, pk=seller.pk)

    return feedback.refuse(request, STEP_GONE, "index")


def _zus_joiner(request: AuthenticatedHttpRequest, pk: str) -> tuple[Seller, int]:
    """The seller of this user's with that id, where the joining mid-year wizard asks it for Paid
    to ZUS, and the year it asks about: its first month's year has months handled elsewhere."""
    seller = _joiner(request, pk)
    year = joining.earlier_year(seller)
    if year is None:
        raise Http404

    return seller, year


def _zus_fields(month: datetime.date) -> tuple[str, str]:
    """The names of the amount and the month paid Paid to ZUS's No offers for a month."""
    return f"amount_{month:%m}", f"paid_in_{month:%m}"


def _zus_changes(
    seller: Seller, held: joining.PaidTo, post: QueryDict, *, answer: bool | None
) -> tuple[joining.ZusChanges, dict[str, str]]:
    """What saving Paid to ZUS changes, or, where nothing is to be saved, why, by field.

    Every month is taken as shown, but under No those changed in their dialogs (`_kept_zus`): their
    amount and month paid as typed, an amount left empty saying the month isn't paid. What was typed
    is checked before anything is worked out from it. Nothing is worked out while the months can't
    be answered for (`joining.PaidTo.reason`).
    """
    nothing = joining.ZusChanges(figures={}, taken_off=(), saved=())
    if held.reason:
        return nothing, {}

    if answer is None:
        return nothing, {"paid": CHOOSE_YES_OR_NO}

    errors: dict[str, str] = {}
    typed = _kept_zus(held, post, errors) if answer is False else {}
    if errors:
        return nothing, errors

    return joining.zus_changes(seller, held, typed), {}


def _kept_zus(
    held: joining.PaidTo, data: QueryDict, errors: dict[str, str]
) -> dict[datetime.date, joining.Transfer | None]:
    """The months of Paid to ZUS's No changed in their dialogs and not saved yet, each with the
    amount and month paid typed (`_typed_zus`), nothing for an amount left empty: those the step
    offers to change whose amount `data` holds, sent with the page's forms and kept in its address
    (`_kept_fields`). A month whose amount or month paid is refused is left out, and why goes into
    `errors`, by field."""
    kept: dict[datetime.date, joining.Transfer | None] = {}
    for each in held.months:
        amount_field, _ = _zus_fields(each.month)
        if not each.editable or amount_field not in data:
            continue

        refused: dict[str, str] = {}
        typed = _typed_zus(data, each.month, refused)
        if refused:
            errors.update(refused)
        else:
            kept[each.month] = typed

    return kept


def _kept_fields(held: joining.PaidTo, kept: dict[datetime.date, joining.Transfer | None]) -> list[tuple[str, str]]:
    """The fields that send the months changed under No (`_kept_zus`) with the page's forms: each
    month's amount, empty where it isn't paid, and month paid."""
    fields = []
    for each in held.months:
        if each.month not in kept:
            continue

        typed = kept[each.month]
        amount_field, month_field = _zus_fields(each.month)
        fields.append((amount_field, f"{typed.paid:.2f}" if typed else ""))
        fields.append((month_field, f"{(typed.month if typed else each.paid_in):%Y-%m}"))

    return fields


def _kept_query(held: joining.PaidTo, kept: dict[datetime.date, joining.Transfer | None]) -> str:
    """The query of Paid to ZUS's address under No with the months changed in their dialogs
    (`_kept_fields`) and the digest of the page they were changed on, which the step checks before
    drawing them."""
    revision = {"revision": held.revision} if kept else {}

    return urlencode({"paid": "no", **revision, **dict(_kept_fields(held, kept))})


def _typed_zus(post: QueryDict, month: datetime.date, errors: dict[str, str]) -> joining.Transfer | None:
    """The amount and the month paid typed for a month of Paid to ZUS's No, or nothing where the
    amount is left empty. Why either is refused goes into `errors`, by field, and what is returned
    then is not to be read."""
    amount_field, month_field = _zus_fields(month)
    typed_amount = str(post.get(amount_field, "")).strip()
    if not typed_amount:
        return None

    paid = tax_payments.read_paid_amount(typed_amount)
    if paid is None:
        errors[amount_field] = tax_payments.AMOUNT_REFUSED

    typed_month = str(post.get(month_field, ""))
    paid_in = next((each for each in joining.paid_in_months(month) if f"{each:%Y-%m}" == typed_month), None)
    if paid_in is None:
        errors[month_field] = "Choose a month from the list."

    if paid is None or paid_in is None:
        return None

    return joining.Transfer(paid_in, paid)


def _zus_page(  # noqa: PLR0913
    seller: Seller,
    held: joining.PaidTo,
    *,
    answer: bool | None,
    kept: dict[datetime.date, joining.Transfer | None] | None = None,
    form_data: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, object]:
    """What Paid to ZUS draws: the list of steps, the period, the answer shown ("yes", "no" or
    nothing), each month with the names, values and menu of the fields of its dialog under No, a
    month changed in its dialog as typed there (`kept`), the fields sending those changes with
    the page's forms, why none can be answered for, and the digest of what it shows. A month's
    dialog opens on its fields in error."""
    kept = kept or {}
    rows = []
    for each in held.months:
        amount_field, month_field = _zus_fields(each.month)
        amount, paid_in, unpaid = each.amount, each.paid_in, each.unpaid
        if each.month in kept:
            typed = kept[each.month]
            amount = typed.paid if typed else None
            paid_in = typed.month if typed else paid_in
            unpaid = typed is None
        rows.append(
            {
                "month": each.month,
                "amount": amount,
                "paid_in": paid_in,
                "editable": each.editable,
                "unpaid": unpaid,
                "several": len(each.payments) > 1,
                "amount_field": amount_field,
                "month_field": month_field,
                "shown_amount": f"{amount:.2f}" if amount is not None else "",
                "shown_month": f"{paid_in:%Y-%m}",
                "months": joining.paid_in_months(each.month),
                "dialog_id": f"change-{each.month:%m}-dialog",
                "month_name": f"{each.month:%B %Y}",
            }
        )

    last = held.months[-1] if held.months else None
    last_amount = rows[-1]["amount"] if rows else None
    page: dict[str, object] = {
        **_joining_step(seller, "joining_zus"),
        # Continue posts here from a month's dialog drawn again at the dialog's address too.
        "action": reverse("joining_zus", kwargs={"pk": seller.pk}),
        "period": joining.earlier_period(seller),
        # The month whose składki may fall due only now, which No can clear, where it can.
        "unpaid_month": (
            last.month if last and not held.reason and last.editable and last_amount is not None else None
        ),
        "answer": "" if answer is None else ("yes" if answer else "no"),
        "rows": rows,
        "kept": _kept_fields(held, kept),
        # No drawn again keeps the months changed.
        "no_query": _kept_query(held, kept),
        "reason": held.reason,
        "revision": held.revision,
    }
    if form_data is not None:
        page.update(form_data=form_data, errors=errors or {})

    return page


# Why Ryczałt paid refuses a save sent from a page drawn before what it shows changed, and what it
# says of a question or a total left unanswered.
RYCZALT_CHANGED = "Not saved: the ryczałt changed since you opened this page. Check it again."
CHOOSE_YES_OR_NO = "Choose Yes or No."
TOTAL_REFUSED = "Enter the total paid, such as 1234.56."
TOTAL_TOO_LARGE = f"Not saved: the total can be at most {drafting.grouped(tax_payments.MAX_PAYMENT)}."
TOTAL_TOO_LARGE_IMPORTED = f"Not imported: the total can be at most {drafting.grouped(tax_payments.MAX_PAYMENT)}."


@require_http_methods(["GET", "POST"])
def joining_ryczalt(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Ryczałt paid: the ryczałt worked out for each month handled
    elsewhere, with the month it was due to be paid in, and the total paid for those of them with
    no payment recorded on their page, which is stored (`Seller.earlier_ryczalt_paid`) and counts
    towards the PIT-28's ryczałt paid (P_236). A month whose payment is recorded is shown as
    recorded and left out of the total, which the year counts already. Not found for a first month
    in January, which leaves no month handled elsewhere.

    Asked as Yes, paid as shown, which stores the total worked out, or No, which opens one Total
    paid field, filled in with the total stored or, before one is, the one worked out. The answer
    is a pair of links drawing the page again (`?paid=`). Continue checks the answer, works out the
    total under the write lock, and stores it with the digest of the months it was saved for
    (`joining.RyczaltPaid.figures`), then opens the next step. A page drawn before the seller's
    dates, its total or the months' figures changed (`joining.RyczaltPaid`) showed another total,
    so a save from it that would change the total, or save it for other figures, is refused, and
    the step is drawn again as it stands. A save sent once the step no longer applies goes back to
    the hub, or the dashboard where the wizard is gone.
    """
    if request.method == "GET":
        seller, held = _ryczalt_joiner(request, pk)
        return render(request, "wad/joining_ryczalt.html", _ryczalt_page(seller, held, request.GET.get("paid")))

    # Read, compared and saved under the write lock.
    with transaction.atomic():
        seller = _owned(request, Seller, pk)
        year = joining.earlier_year(seller) if joining.applies(seller) else None
        held = joining.ryczalt_paid(seller, year) if year is not None else None
        if held is not None:
            total, errors = _ryczalt_total(held, request.POST)
            unchanged = (
                total is not None
                and total == seller.earlier_ryczalt_paid
                and seller.joining_ryczalt_checked == held.figures
            )
            stale = request.POST.get("revision") != held.revision and not unchanged
            if total is not None and not stale and not unchanged:
                seller.earlier_ryczalt_paid = total
                seller.joining_ryczalt_checked = held.figures
                seller.save(update_fields=["earlier_ryczalt_paid", "joining_ryczalt_checked"])

    if held is None:
        return _step_gone(request, seller)

    if stale:
        feedback.refuse_here(request, RYCZALT_CHANGED)
        return render(request, "wad/joining_ryczalt.html", _ryczalt_page(seller, held, None))

    if errors:
        answer = request.POST.get("paid")
        return render(
            request,
            "wad/joining_ryczalt.html",
            {**_ryczalt_page(seller, held, answer), "errors": errors, "form_data": request.POST},
        )

    return redirect(joining.progress(seller, held).after("joining_ryczalt"), pk=seller.pk)


def _ryczalt_joiner(request: AuthenticatedHttpRequest, pk: str) -> tuple[Seller, joining.RyczaltPaid]:
    """The seller of this user's with that id, where the joining mid-year wizard asks it for
    Ryczałt paid, and the step's months: it has months handled elsewhere."""
    seller = _joiner(request, pk)
    year = joining.earlier_year(seller)
    if year is None:
        raise Http404

    return seller, joining.ryczalt_paid(seller, year)


def _ryczalt_total(held: joining.RyczaltPaid, post: QueryDict) -> tuple[decimal.Decimal | None, dict[str, str]]:
    """The total Ryczałt paid stores, or nothing and why, by field: the one worked out for Yes, the
    one typed for No, nothing at all where every month's payment is recorded on its page. Either is
    held to what a typed payment is (`tax_payments.MAX_PAYMENT`), which the stored total holds."""
    if not held.asked:
        return obligations.ZERO, {}

    answer = post.get("paid")
    if answer == "yes" and held.total > tax_payments.MAX_PAYMENT:
        return None, {"paid": TOTAL_TOO_LARGE}

    if answer == "yes":
        return held.total, {}

    if answer != "no":
        return None, {"paid": CHOOSE_YES_OR_NO}

    typed = str(post.get("total_paid", "")).strip()
    total = tax_payments.read_paid_amount(typed, none_paid=True)
    if total is None:
        return None, {"total_paid": TOTAL_TOO_LARGE if _over_payment_limit(typed) else TOTAL_REFUSED}

    return total, {}


def _over_payment_limit(typed: str) -> bool:
    """Whether an amount typed into a payment form is a number, but more than a payment holds
    (`tax_payments.MAX_PAYMENT`)."""
    try:
        return drafting.submitted_number(typed.replace(" ", "").replace(",", "."), "Amount") > tax_payments.MAX_PAYMENT
    except InvoiceInputError:
        return False


def _ryczalt_page(seller: Seller, held: joining.RyczaltPaid, answer: str | None) -> dict[str, object]:
    """What Ryczałt paid draws: the list of steps, the months handled elsewhere as one period, each
    month, the total worked out, the answer, the Total paid it opens and the digest of what it
    shows. The answer is the one chosen, or else Yes where the total stored is the one worked out,
    No where it is another, and none before one is stored."""
    stored = seller.earlier_ryczalt_paid
    if answer not in ("yes", "no"):
        answer = "" if stored is None else "yes" if stored == held.total else "no"

    return {
        **_joining_step(seller, "joining_ryczalt", progress=joining.progress(seller, held)),
        "period": joining.earlier_period(seller),
        "held": held,
        "answer": answer,
        "total_paid": f"{held.total if stored is None else stored:.2f}",
        "revision": held.revision,
    }


# Why Check e-Urząd Skarbowy refuses a file with no row for a month handled elsewhere.
NO_EARLIER_MONTH = "No row in the file is for a month before your first month in Work Another Day."


@require_http_methods(["GET", "POST"])
def joining_tax_office(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Check e-Urząd Skarbowy, optional: the XLSX file of the
    transactions on the seller's tax account (PPE) that e-Urząd Skarbowy exports, imported on the
    page (`ppe_import.read`). The tax office's figures are kept: Ryczałt paid's total becomes what
    it received for the months handled elsewhere (`joining.tax_office`). The file's Ryczałt and
    Wpłata for each month are drawn beside Work Another Day's in the answer, which the browser's tab
    keeps (`_kept_differences.html`); nothing else of the file is stored. Not found where Ryczałt
    paid isn't: for a first month in January.

    Import sends the step's form with the file. Continue sends it without, and opens the next step.
    The file is read first, then compared and the total stored under the write lock; an import sent
    once the step no longer applies goes back to the hub, or the dashboard where the wizard is gone.
    """
    if request.method == "GET" or "import" not in request.POST:
        seller, held = _ryczalt_joiner(request, pk)
        if request.method == "GET":
            return render(request, "wad/joining_tax_office.html", _tax_office_page(seller, held))
        return redirect(joining.progress(seller, held).after("joining_tax_office"), pk=seller.pk)

    return _import_tax_office(request, pk)


def _import_tax_office(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Check e-Urząd Skarbowy's Import: the file read, then checked against the step's months and
    the total stored under the write lock, and the step drawn with the result or why the file was
    refused."""
    # The seller's own, before its file is read.
    _owned(request, Seller, pk)
    statement = _read_statement(request)
    with transaction.atomic():
        seller = _owned(request, Seller, pk)
        year = joining.earlier_year(seller) if joining.applies(seller) else None
        held = joining.ryczalt_paid(seller, year) if year is not None else None
        checked: joining.TaxOffice | str | None = None
        if held is not None and not isinstance(statement, str):
            checked = _checked_statement(seller, held, statement)
            if isinstance(checked, joining.TaxOffice):
                seller.earlier_ryczalt_paid = checked.total
                seller.joining_ryczalt_checked = held.figures
                seller.joining_tax_office_checked = held.revision_for(checked.total)
                seller.save(
                    update_fields=["earlier_ryczalt_paid", "joining_ryczalt_checked", "joining_tax_office_checked"]
                )

    if held is None:
        return _step_gone(request, seller)

    page = _tax_office_page(seller, held)
    if isinstance(statement, str):
        return render(request, "wad/joining_tax_office.html", {**page, "refusal": statement})

    # The file was read, so it was checked against the step's months.
    if not isinstance(checked, joining.TaxOffice):
        return render(request, "wad/joining_tax_office.html", {**page, "refusal": checked})

    return render(
        request,
        "wad/joining_tax_office.html",
        {**page, "imported": _imported_statement(checked), "differences": checked.differences},
    )


def _read_statement(request: AuthenticatedHttpRequest) -> ppe_import.Statement | str:
    """The tax office's account the request's file holds (`ppe_import.read`), or why it is refused."""
    content = _imported_file(request)
    if isinstance(content, str):
        return content

    try:
        return ppe_import.read(content)
    except ppe_import.ImportRefusedError as error:
        return feedback.not_done("imported", error)


def _checked_statement(
    seller: Seller, held: joining.RyczaltPaid, statement: ppe_import.Statement
) -> joining.TaxOffice | str:
    """The tax office's account set against Ryczałt paid's months, or why it is refused: another
    taxpayer's, a payment for one of the months not booked, no row for any of the months, or a
    total more than a payment holds."""
    try:
        ppe_import.check_payer(statement, seller.nip)
        checked = joining.tax_office(held, statement)
    except ppe_import.ImportRefusedError as error:
        return feedback.not_done("imported", error)

    if checked is None:
        return feedback.not_done("imported", NO_EARLIER_MONTH)

    if checked.total > tax_payments.MAX_PAYMENT:
        return TOTAL_TOO_LARGE_IMPORTED

    return checked


def _imported_statement(checked: joining.TaxOffice) -> str:
    """What Check e-Urząd Skarbowy says it did: the total it stored, then the months it counted as
    not paid, and those it counted at the ryczałt worked out here."""
    said = [f"Ryczałt paid set to {money(checked.total)}."]
    if checked.unpaid:
        said.append(f"No payment in the file for {joining.named(checked.unpaid)}: counted as not paid.")

    if checked.missing:
        said.append(
            f"Nothing in the file for {joining.named(checked.missing)}: counted at the ryczałt worked out here."
        )

    if checked.several:
        said.append(f"Several payments for {joining.named(checked.several)}: counted at the ryczałt worked out here.")

    return " ".join(said)


def _tax_office_page(seller: Seller, held: joining.RyczaltPaid) -> dict[str, object]:
    """What Check e-Urząd Skarbowy draws: the list of steps, read from the months the page read."""
    return _joining_step(seller, "joining_tax_office", progress=joining.progress(seller, held))


@require_GET
def joining_done(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """The joining mid-year wizard's Done page, which the last step's Continue opens: the required
    steps not done yet, what was brought over from the months handled elsewhere
    (`joining.brought_over`), and what the first month's year has due next, its earliest month
    still open and its dates, moved off Poland's holidays as the Overview moves them."""
    seller = _joiner(request, pk)
    kept_from = joining.earlier_year(seller)
    held = joining.ryczalt_paid(seller, kept_from) if kept_from is not None else None
    progress = joining.progress(seller, held)

    today = today_in_poland()
    year = seller.taxes_from.year  # ty: ignore[missing-union-attribute]
    holidays, stale = get_holidays_for_years(POLAND, [year, year + 1])
    schedule = obligations.schedule(seller, year, {holiday.date for holiday in holidays}, today=today)

    return render(
        request,
        "wad/joining_done.html",
        {
            "seller": seller,
            "progress": progress,
            "back": progress.before(joining.DONE),
            "brought": joining.brought_over(seller, held),
            "year": year,
            "schedule": schedule,
            "dates": dashboard.year_dates(schedule, today),
            "holidays_stale": stale,
            "today": today,
        },
    )


@require_GET
def buyer_list(request: AuthenticatedHttpRequest) -> HttpResponse:
    """List the people this user invoices, with how many contracts each is billed on."""
    buyers = request.user.buyers.annotate(contract_count=Count("contracts")).order_by("name")  # ty: ignore[missing-attribute]

    return render(request, "wad/buyers.html", {"buyers": buyers})


def _party_form(request: AuthenticatedHttpRequest, *, is_seller: bool, party: Seller | Buyer | None) -> HttpResponse:
    """Serve and accept the form for a seller or a buyer.

    The two differ only in the fields they carry, so they share a template and a view
    rather than being written out twice.
    """
    context = _party_context(request, is_seller=is_seller, party=party)
    if request.method != "POST":
        return render(request, "wad/party_form.html", context)

    errors = parties.validate(request.POST, is_seller=is_seller)
    if errors:
        return render(request, "wad/party_form.html", {**context, "errors": errors, "form_data": request.POST})

    kind = "Seller" if is_seller else "Buyer"
    fields = parties.seller_fields(request.POST) if is_seller else parties.buyer_fields(request.POST)
    stored = party is not None
    if party is None:
        done = f"{kind} created."
        party = (Seller if is_seller else Buyer)(user=request.user, **fields)
    else:
        done = f"{kind} saved."
        for field, value in fields.items():
            setattr(party, field, value)

    refused = _ready_to_save(request, party, request.POST)
    if refused is not None:
        return refused

    # Saved with its contracts' switches and its drafts' copies of it, so nothing reads the party
    # as saved and a draft naming it as it was. Converting a moved draft's revenue asks NBP, so it
    # waits for the transaction to end.
    with transaction.atomic():
        # Under the write lock, as an entry or a purchase saved since the form was sent counts too.
        errors, form_data = _moved_dates(request.POST, party) if stored else ({}, request.POST)
        if stored and not errors:
            errors = _stranding(request, party)
        if errors:
            party.refresh_from_db()
            return render(request, "wad/party_form.html", {**context, "errors": errors, "form_data": form_data})

        before = None
        if stored and isinstance(party, Seller):
            before = Seller.objects.get(pk=party.pk)
            _carry_joining_answers(party)
            party.former_vat_registrations = vat_exemption.former_registrations(party, before)
        party.save()
        if isinstance(party, Seller):
            parties.follow_switches(party)
        moved = refresh_drafts(party)

    # As `fill_gaps` does: asking NBP only where the revenue date has arrived, and stopping at the
    # first draft left without a figure, NBP unreachable for one being NBP unreachable for the next.
    # What is left is converted when its page is opened. A draft moved abroad loses its figure
    # whatever its date, which asks NBP nothing.
    today = today_in_poland()
    for record in moved:
        if record.converts_to_pln and record.revenue_date > today:
            continue

        record_revenue(record)
        if record.converts_to_pln and record.revenue_pln is None:
            break

    feedback.toast(request, done)
    if isinstance(party, Seller) and before is not None:
        _warn_of_registration(request, party, before)

    return redirect(f"{kind.lower()}_edit", pk=party.pk)


def _warn_of_registration(request: AuthenticatedHttpRequest, seller: Seller, before: Seller) -> None:
    """Say what a change of the seller's VAT registration, or its VAT coming to be kept here, asks its owner
    to check: invoices whose VAT no month states, and the marks its contracts were not asked for until now."""
    if seller.vat_registered_from != before.vat_registered_from and (unstated := vat.unstated(seller)):
        feedback.warn(request, unstated)

    if not seller.keeps_vat or before.keeps_vat:
        return

    if seller.contracts.filter(invoicing_enabled=True, end_date__gte=seller.vat_registered_from).exists():
        feedback.warn(
            request,
            format_html(
                "If a contract's services are marked GTU_12, or its client is a related party, select that on the "
                "contract. " + GUIDE_LINK,
                f"{reverse('guide_chapter', args=['taxes'])}#vat-gtu-12",
            ),
        )


def _carry_joining_answers(seller: Seller) -> None:
    """Give a seller about to be saved from its form the joining mid-year wizard's answers as
    stored now, read under the caller's write lock: the form holds none of them, and one written
    since the form's seller was read stands. They were about the months before the first month, so
    a start date or first month other than the stored ones sets them aside, and takes up those
    given for the new dates before (`joining.set_aside`)."""
    stored = Seller.objects.get(pk=seller.pk)
    for answer in joining.ANSWER_FIELDS:
        setattr(seller, answer, getattr(stored, answer))

    given_for = (stored.business_started_on, stored.taxes_from)
    if (seller.business_started_on, seller.taxes_from) != given_for:
        joining.set_aside(seller, given_for)


def _ready_to_save(
    request: AuthenticatedHttpRequest, party: Seller | Buyer, post_data: QueryDict
) -> HttpResponse | None:
    """Make a seller or a buyer read from a submitted form ready to save, as the party's own form
    and the setup wizard both save one: nothing where it is, otherwise the answer sending its owner
    to log in again.

    A KSeF token is Polish, so a seller in another country drops the stored one. A token typed in
    is sealed under the owner's data key, which a session without one has to log in again for. An
    empty box keeps the stored token. A buyer's VAT number is checked in VIES, asked before the
    caller's transaction, so no write lock is held while VIES answers.
    """
    if isinstance(party, Seller) and party.country != POLAND:
        party.ksef_token_sealed = b""

    token = parties.entered_token(post_data) if isinstance(party, Seller) else ""
    if token:
        data_key = keys.data_key(request)
        if data_key is None:
            return _log_in_again(request, "save the KSeF token")

        keys.seal(party, token, data_key)  # ty: ignore[invalid-argument-type]

    if isinstance(party, Buyer):
        vies.check(party)

    return None


DATE_MOVED = "Changed since you opened this page. Check it and save again."


def _moved_dates(post_data: QueryDict, party: Seller | Buyer) -> tuple[dict[str, str], QueryDict]:
    """The seller form's errors where its start date or first month changed since it was drawn, in
    another tab or in Joining mid-year, and saving the one it was sent would undo that, with the
    form to show again: what was sent, but for those dates, shown as they are stored now. Neither
    is asked about where the form keeps it as stored, as the first month with taxes off. Nothing for
    a seller moved abroad, which has neither, or for a buyer."""
    if not isinstance(party, Seller) or party.country != POLAND:
        return {}, post_data

    stored = Seller.objects.get(pk=party.pk)
    sent = parties.seller_fields(post_data)
    errors: dict[str, str] = {}
    shown = post_data.copy()
    for field, shown_under in (("business_started_on", "business_started_on"), ("first_month", "first_month_month")):
        now = getattr(stored, field)
        now_drawn = now.isoformat() if now else ""
        if field not in sent or post_data.get(f"{field}_drawn", now_drawn) == now_drawn or sent[field] == now:
            continue

        errors[shown_under] = DATE_MOVED
        shown[f"{field}_drawn"] = now_drawn
        if field == "business_started_on":
            shown[field] = now_drawn
        else:
            shown["first_month_month"] = str(now.month) if now else ""
            shown["first_month_year"] = str(now.year) if now else ""

    return errors, shown


def _stranding(request: AuthenticatedHttpRequest, party: Seller | Buyer) -> dict[str, str]:
    """The seller form's error where the start date and first month it was sent would leave an
    entry kept elsewhere dated outside what its form takes (`entries.stranding`), the start date a
    payment or a DRA of a month before it (`tax_payments.stranding`), or the VAT registration and
    first month a purchase (`purchases.stranding`): it would still be read, unseen, beside what is
    kept here. Nothing for a seller turning taxes off, whose
    register is read nowhere, or for a buyer."""
    if not isinstance(party, Seller):
        return {}

    fields = parties.seller_fields(request.POST)
    first = fields.get("first_month")
    started = fields.get("business_started_on")
    registered = fields.get("vat_registered_from", party.vat_registered_from)
    if not fields.get("taxes_enabled"):
        return {}

    stranded = purchases.stranding(
        party,
        registered=registered if isinstance(registered, datetime.date) else None,
        first_month=first if isinstance(first, datetime.date) else None,
    )
    if stranded or not isinstance(first, datetime.date):
        return stranded

    started_on = started if isinstance(started, datetime.date) else None
    stranding = entries.stranding(party, started=started_on, first=first)
    if stranding is not None:
        # Said under the field at fault: the start date, where an entry is dated before it.
        return {"business_started_on" if stranding.of_start else "first_month_month": stranding.message}

    # Asked only as the start date changes or the taxes are turned on, the ways to leave a payment
    # behind. A seller holding one from before this was refused can still save the rest of its form.
    stored = Seller.objects.get(pk=party.pk)
    unchanged = stored.keeps_taxes and stored.business_started_on == started_on
    message = "" if started_on is None or unchanged else tax_payments.stranding(party, started=started_on)

    return {"business_started_on": message} if message else {}


@require_POST
def seller_quick_add(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Make a seller from the contract form's dialog, and answer with the option that chooses it."""
    return _quick_add(request, is_seller=True)


@require_POST
def buyer_quick_add(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Make a buyer from the contract form's dialog, and answer with the option that chooses it."""
    return _quick_add(request, is_seller=False)


def _quick_add(request: AuthenticatedHttpRequest, *, is_seller: bool) -> HttpResponse:
    """Make a party from what it requires, and what a contract's PDF filled in beside that, checked as its
    own form checks it.

    The contract form stays as it was typed while the dialog is open, so what comes back is the
    option the form adds to its dropdown and chooses, drawn by the partial the form draws its
    options with, so the two cannot read differently.
    """
    errors = parties.validate(request.POST, is_seller=is_seller)
    if errors:
        return JsonResponse({"errors": errors})

    if is_seller:
        party = Seller.objects.create(user=request.user, **parties.seller_fields(request.POST))
        option = render_to_string(
            "wad/_contract_seller_field.html#seller-option",
            {"option": party, "selected_seller": str(party.pk)},
        )
    else:
        party = Buyer(user=request.user, **parties.buyer_fields(request.POST))
        vies.check(party)
        party.save()
        option = render_to_string(
            "wad/_contract_buyer_field.html#buyer-option",
            {"option": party, "selected_buyer": str(party.pk), "country_currencies": COUNTRY_CURRENCIES},
        )

    return JsonResponse({"option": option})


# How many NIPs one address may look up in CEIDG in an hour (`throttle.exceeded`): a seller is set
# up with one or two, typos included, and the register allows a key 1,000 an hour in all.
CEIDG_LOOKUPS = 20
TOO_MANY_LOOKUPS = "Too many lookups. Try again in an hour."
CEIDG_NOT_FOUND = "No business found with this NIP."
CEIDG_UNREACHABLE = "Lookup unavailable. Try again later."
# What the seller form says beside the details it filled, for a business that is not trading now.
CEIDG_STATUS_NOTICES = {
    ceidg.Status.SUSPENDED: "Business suspended.",
    ceidg.Status.NOT_STARTED: "Business not started yet.",
    ceidg.Status.CLOSED: "Business closed.",
}
# The register's status of the business, as the setup wizard shows it beside the details filled.
CEIDG_STATUSES = {
    ceidg.Status.ACTIVE: "Active",
    ceidg.Status.SUSPENDED: "Suspended",
    ceidg.Status.NOT_STARTED: "Not started",
    ceidg.Status.CLOSED: "Closed",
}


@require_POST
def seller_lookup(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The details CEIDG holds under the NIP posted, by the seller form's field names, for its Find
    my business to put in the fields left empty, and the business's status; nothing is saved.

    The NIP comes in the body, out of the address that the access log and the error reports record:
    a sole trader's NIP names a person. Checked before it is sent anywhere, and counted per visitor
    (`throttle.client_ip`), so the key is nobody's free lookup service. Not served where the lookup
    is not offered (`ceidg.available`).

    A NIP the register was asked about and does not hold says so (`searched`), apart from one never
    sent for being no NIP, so the setup wizard knows the lookup was made.
    """
    if not ceidg.available():
        raise Http404

    if throttle.exceeded(request, "ceidg_lookup", CEIDG_LOOKUPS):
        return JsonResponse({"error": TOO_MANY_LOOKUPS}, status=429)

    written = request.POST.get("nip", "").strip()
    if not written:
        return JsonResponse({"errors": {"nip": "Enter the NIP."}})

    nip = bare_nip(written)
    if not valid_nip(nip):
        return JsonResponse({"errors": {"nip": parties.nip_refusal(nip)}})

    try:
        business = ceidg.lookup(nip)
    except ceidg.CeidgUnreachableError as error:
        logger.warning("A CEIDG lookup failed: %s", error)
        return JsonResponse({"error": CEIDG_UNREACHABLE}, status=502)

    if business is None:
        return JsonResponse({"errors": {"nip": CEIDG_NOT_FOUND}, "searched": True})

    fields = {
        "name": business.name,
        "address": business.address,
        # Fields of the setup wizard alone, for the home address it takes from the business's.
        "address_building": business.building,
        "address_unit": business.unit,
        "regon": business.regon,
        "first_name": business.first_name,
        "last_name": business.last_name,
        "business_started_on": business.started_on.isoformat() if business.started_on else "",
        # Hidden fields, the register's alone.
        "pkd_codes": " ".join(business.pkd),
        "pkd_version": business.pkd_version,
    }

    return JsonResponse(
        {
            "fields": {field: value for field, value in fields.items() if value},
            "notice": CEIDG_STATUS_NOTICES.get(business.status, ""),
            "status": CEIDG_STATUSES[business.status],
            # For the setup wizard, which sets a suspended business up without taxes and doesn't
            # set a closed one up at all.
            "state": business.status.name.lower(),
        }
    )


@require_GET
def address_options(request: AuthenticatedHttpRequest, field: str) -> HttpResponse:
    """The names the home address's `field` can be, from the TERYT register, for its dropdown to offer
    as the search in it is typed (`teryt.options`): under the fields above it, as the query names
    them, and with every word of `q` in them.

    A GET, its query string kept out of the access log and the error reports as every one is
    (`wad/access_log.py`, `wad/error_reports.py`). Answered from tables of this instance's own, so
    nothing leaves the server, and not counted: one answer is one query over at most a few thousand
    names, no more work than any page.
    """
    if field not in teryt.NARROWED:
        raise Http404

    return JsonResponse({"options": teryt.options(field, request.GET, request.GET.get("q", ""))})


@require_GET
def address_place(request: AuthenticatedHttpRequest) -> HttpResponse:
    """The województwo, powiat and gmina of the `town` given, with its `street`, as far as the TERYT
    register settles them (`teryt.place`), for the setup wizard's home address taken from the
    business's. A GET answered from this instance's own tables, as `address_options` is."""
    return JsonResponse({"place": teryt.place(request.GET.get("town", ""), request.GET.get("street", ""))})


def seller_create(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _party_form(request, is_seller=True, party=None)


def seller_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    return _party_form(request, is_seller=True, party=_owned(request, Seller, pk))


def buyer_create(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _party_form(request, is_seller=False, party=None)


def buyer_edit(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    return _party_form(request, is_seller=False, party=_owned(request, Buyer, pk))


@require_POST
def seller_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard a seller as `_delete_party` does, but never while one of its documents filed with the
    Ministry is with it: deleting it would lose the document sent and the reference its UPO is
    collected by.

    Checked in the transaction that deletes, which holds the database's write lock, so no send can
    claim a document between the check and the deletion, as account deletion does.
    """
    seller = _owned(request, Seller, pk)

    with transaction.atomic():
        # A send whose claim lapsed is put back to unsent first, as its tab would. A JPK_EWP whose
        # send died before the gateway gave it a session holds nothing then: nothing was uploaded.
        # An e-Deklaracje return is uploaded before its reference comes back, so one in that state
        # may have reached the Ministry, and keeps its seller until it is sent again to collect
        # the UPO.
        for model in DOCUMENTS:
            release_lapsed_claims(model, seller.pk)
            in_flight = model.objects.filter(seller=seller, state=model.State.SENDING).first()
            if in_flight is not None:
                message = f"Not deleted: the Ministry is still processing {in_flight.title}."
                return feedback.refuse(request, message, "seller_edit", pk=seller.pk)

        for model in EDEKLARACJE_DOCUMENTS:
            unsettled = (
                model.objects.filter(seller=seller, may_have_arrived=True).exclude(state=model.State.FILED).first()
            )
            if unsettled is not None:
                message = (
                    f"Not deleted: {unsettled.title} may have reached the Ministry. "
                    "Send it again from its tab to get the UPO."
                )
                return feedback.refuse(request, message, "seller_edit", pk=seller.pk)

        return _delete_party(request, seller, kind="seller")


@require_POST
def buyer_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    return _delete_party(request, _owned(request, Buyer, pk), kind="buyer")


def _delete_party(request: AuthenticatedHttpRequest, party: Seller | Buyer, *, kind: str) -> HttpResponse:
    """Discard a party, unless an invoice was issued naming it or a contract points at it.

    An invoice already issued keeps its own copy of the details, but the reference is how
    it is found again, and a legal record should not lose its counterparty. A contract holds
    the party under protection for the same reason, and says so rather than failing: a
    contract with nothing to invoice as, or nobody to invoice, is not a contract.
    """
    if party.invoices.exists():
        return feedback.refuse(request, f"Not deleted: {party.name} is on invoices.", f"{kind}_edit", pk=party.pk)

    # Asked twice, as for a contract: the dialog's Delete is pressed only once the name is typed in,
    # and checked again here, a post made without the dialog skipping it.
    typed = request.POST.get("name", "").strip()
    if not typed or typed.casefold() != party.name.strip().casefold():
        return feedback.refuse(
            request, f"Not deleted: type the {kind}'s name to delete it.", f"{kind}_edit", pk=party.pk
        )

    try:
        party.delete()
    except ProtectedError:
        return feedback.refuse(request, f"Not deleted: {party.name} is on a contract.", f"{kind}_edit", pk=party.pk)

    feedback.toast(request, f"{party.name} deleted.")

    return redirect(f"{kind}_list")


# How each kind of record that a URL names by id reaches the user it belongs to.
OWNERS: dict[type[Model], str] = {
    ApiToken: "user",
    Buyer: "user",
    Contract: "user",
    Filing: "seller__user",
    Invoice: "user",
    Purchase: "seller__user",
    RegisterEntry: "seller__user",
    Seller: "user",
    TaxReturn: "seller__user",
    VatReturn: "seller__user",
    VatUeReturn: "seller__user",
}


def taxpayer(request: AuthenticatedHttpRequest, pk: str) -> Seller:
    """The seller of this user's with that id, where its taxes are kept here.

    A seller established elsewhere, or with taxes off, has no tax pages, so asking for one finds
    nothing, as an id that does not exist does.
    """
    seller = _owned(request, Seller, pk)
    if not seller.keeps_taxes:
        raise Http404

    return seller


def _taxpayers_entry(request: AuthenticatedHttpRequest, pk: str) -> RegisterEntry:
    """The register entry of this user's with that id, where its seller's taxes are kept here,
    as `_taxpayers_filing` finds a filing."""
    entry = _owned(request, RegisterEntry, pk)
    if not entry.seller.keeps_taxes:
        raise Http404

    return entry


def _taxpayers_filing(request: AuthenticatedHttpRequest, pk: str) -> Filing:
    """The JPK_EWP of this user's with that id, where its seller's taxes are kept here.

    A filing is a tax page as much as the year it was made from, so a seller with taxes off has
    none to open, send or record, as `taxpayer` has no year to show. The export still holds it.
    """
    filing = _owned(request, Filing, pk)
    if not filing.seller.keeps_taxes:
        raise Http404

    return filing


def _taxpayers_return(request: AuthenticatedHttpRequest, pk: str) -> TaxReturn:
    """The PIT-28 of this user's with that id, where its seller's taxes are kept here, as
    `_taxpayers_filing` finds a JPK_EWP."""
    tax_return = _owned(request, TaxReturn, pk)
    if not tax_return.seller.keeps_taxes:
        raise Http404

    return tax_return


def _owned[M: Model](request: AuthenticatedHttpRequest, model: type[M], pk: str | int) -> M:
    """The record of this user's with that id, looked up through its owner.

    The owner is part of the query, so another user's id finds nothing, exactly as an id
    that does not exist.
    """
    return get_object_or_404(model.objects.filter(**{OWNERS[model]: request.user}), pk=pk)


@require_GET
def invoice_list(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """A contract's second tab: its invoices by year, with every month to invoice that has none yet."""
    contract = _owned(request, Contract, pk)

    return render(
        request,
        "wad/invoices.html",
        {
            **_contract_tabs(contract, "invoices"),
            "years": contract_page.invoice_years(contract_page.invoice_rows([contract], today_in_poland())),
            **_records_choices(contract),
        },
    )


@require_GET
def invoices(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Every invoice of every contract, by year, with each month to invoice that has none yet.

    Narrowed by contract, state and year, each chosen from what the list holds; the sums under each
    year follow what is shown. A value the lists do not offer is taken as all.
    """
    contracts = list(
        Contract.objects.filter(user=request.user)
        .select_related("seller", "buyer")
        .prefetch_related("time_off", "logged_hours")
        .order_by("name")
    )
    listed = contract_page.invoice_rows(contracts, today_in_poland())
    rows = listed.rows

    offered = {
        "contract": [
            (str(contract.pk), contract.name) for contract in contracts if any(row.contract == contract for row in rows)
        ],
        "state": [(kind, label) for kind, label in INVOICE_STATES if any(row.kind == kind for row in rows)],
        "year": [(str(year), str(year)) for year in sorted({row.month.year for row in rows}, reverse=True)],
    }
    chosen = {}
    for name, options in offered.items():
        value = request.GET.get(name, "")
        chosen[name] = value if value in dict(options) else ""

    shown = [
        row
        for row in rows
        if chosen["contract"] in ("", str(row.contract.pk))
        and chosen["state"] in ("", row.kind)
        and chosen["year"] in ("", str(row.month.year))
    ]

    return render(
        request,
        "wad/invoice_index.html",
        {
            "years": contract_page.invoice_years(listed._replace(rows=shown)),
            "any_rows": bool(rows),
            "filters": [_invoice_filter(request, spec, offered[spec[0]], chosen[spec[0]]) for spec in INVOICE_FILTERS],
        },
    )


# The Invoices list's states (`contract_page.Row.kind`).
INVOICE_STATES = (
    ("not-started", "Not invoiced"),
    ("draft", "Draft"),
    ("issued", "Issued"),
    ("late", "Late"),
    ("paid", "Paid"),
)

# The Invoices list's filters: the parameter, what it is about and what it says with nothing chosen.
INVOICE_FILTERS = (
    ("contract", "Contract", "All contracts"),
    ("state", "State", "All states"),
    ("year", "Year", "All years"),
)


class FilterOption(NamedTuple):
    label: str
    url: str
    chosen: bool


class InvoiceFilter(NamedTuple):
    label: str
    options: list[FilterOption]


def _invoice_filter(
    request: AuthenticatedHttpRequest, spec: tuple[str, str, str], offered: list[tuple[str, str]], chosen: str
) -> InvoiceFilter:
    """One of the Invoices list's filters (`INVOICE_FILTERS`): each choice the list as it is but for this one."""
    name, label, everything = spec

    def url(value: str) -> str:
        query = request.GET.copy()
        query.pop(name, None)
        if value:
            query[name] = value
        return f"{reverse('invoices')}?{query.urlencode()}" if query else reverse("invoices")

    options = [FilterOption(everything, url(""), not chosen)]
    options += [FilterOption(shown, url(value), value == chosen) for value, shown in offered]

    return InvoiceFilter(label, options)


def _latest_month_over() -> datetime.date:
    """The latest month whose last day has come, which is the latest a record is kept of.

    A month still under way has days in it nobody has worked yet, and a work record listing them
    would claim they were. Its invoice can come earlier (`drafting.work_is_done`).
    """
    today = today_in_poland()
    if today == drafting.month_end(today.year, today.month):
        return today.replace(day=1)

    return (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)


def _latest_recorded(contract: Contract) -> datetime.date:
    """The latest month a contract's records can be asked for: the latest over, or this one where its
    time is not tracked, as its records are its invoices alone."""
    return _latest_month_over() if contract.tracks_time else today_in_poland().replace(day=1)


def _records_months(contract: Contract) -> list[datetime.date]:
    """The months a contract's records can be asked for: those that are over, of its term where its
    time is tracked.

    And of any invoice issued for it, which stays on record however the term is edited
    afterwards.
    """
    latest = _latest_recorded(contract)
    months = {
        period_start.replace(day=1)
        for period_start in contract.invoices.filter(state__in=Invoice.ISSUED_STATES).values_list(
            "period_start", flat=True
        )
    }

    current = contract.start_date.replace(day=1)
    while contract.tracks_time and current <= contract.end_date.replace(day=1):
        months.add(current)
        current = (current + datetime.timedelta(days=31)).replace(day=1)

    return sorted(month for month in months if month <= latest)


def _records_choices(contract: Contract) -> dict[str, object]:
    """What the records dialog offers: whole years, or a range of the months on record.

    It starts out on last calendar year, the one a return has just been filed for. Where the
    contract did not run then - it started this year, or ended before last - it starts on
    the latest year it did run in instead, so the default never asks for a file with nothing
    in it. The range starts out on the same months, so choosing it begins from that year.
    """
    months = _records_months(contract)
    if not months:
        return {"records_months": []}

    years = sorted({month.year for month in months}, reverse=True)
    last_year = today_in_poland().year - 1
    year = last_year if last_year in years else years[0]
    in_year = [month for month in months if month.year == year]

    return {
        "records_months": months,
        "records_years": years,
        "records_year": year,
        "records_range": (in_year[0], in_year[-1]),
        "records_max_months": MAX_RECORDS_MONTHS,
        "records_note": "One PDF: each month's timesheet, followed by its issued invoices."
        if contract.tracks_time
        else "One PDF of the issued invoices.",
    }


@require_GET
def contract_records(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Hand over a stretch of a contract's invoices, with the days worked for each, as one PDF.

    What is asked for when the services an invoice bills have to be shown to have been
    supplied. The stretch is a whole year, given as `period`, or a range of months, given as
    `from` and `to` inclusive, because a month is what an invoice bills, of at most
    `MAX_RECORDS_MONTHS`. Either way it stops at the latest month on record (`_latest_recorded`).
    """
    contract = _owned(request, Contract, pk)

    period = request.GET.get("period", "custom")
    try:
        if period == "custom":
            first = _month_parameter(request.GET.get("from", ""))
            last = _month_parameter(request.GET.get("to", ""))
            name = f"{first:%Y-%m}_to_{last:%Y-%m}"
        else:
            first, last = _year_parameter(period)
            name = period
    except ValueError:
        return feedback.refuse(
            request, "Not produced: choose a year or a range of months.", "invoice_list", pk=contract.pk
        )

    if first > last:
        return feedback.refuse(
            request, "Not produced: the range ends before it starts.", "invoice_list", pk=contract.pk
        )

    if (last.year - first.year) * 12 + last.month - first.month + 1 > MAX_RECORDS_MONTHS:
        return feedback.refuse(
            request, f"Not produced: choose at most {MAX_RECORDS_MONTHS} months.", "invoice_list", pk=contract.pk
        )

    last = min(last, _latest_recorded(contract))
    if first > last:
        return feedback.refuse(
            request, "Not produced: no month of that period is over yet.", "invoice_list", pk=contract.pk
        )

    try:
        pdf = records_pdf(contract, first, last)
    except RenderError:
        logger.exception("No records could be produced for contract %s", contract.pk)
        return feedback.refuse(request, f"Not produced {_render_failed()}", "invoice_list", pk=contract.pk)

    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=f"{contract.name.replace(' ', '_')}_{name}.pdf",
    )

    return response


def _month_parameter(value: str) -> datetime.date:
    """The first day of a month given as YYYY-MM, which is what the month lists submit.

    Raises ValueError for anything else.
    """
    match = re.fullmatch(r"(\d{4})-(\d{2})", value)
    if match is None:
        message = f"{value!r} is not a month."
        raise ValueError(message)

    return datetime.date(int(match[1]), int(match[2]), 1)


def _year_parameter(value: str) -> tuple[datetime.date, datetime.date]:
    """The first and the last month of a year given as YYYY.

    Raises ValueError for anything else.
    """
    if re.fullmatch(r"\d{4}", value) is None:
        message = f"{value!r} is not a year."
        raise ValueError(message)

    year = int(value)

    return datetime.date(year, 1, 1), datetime.date(year, 12, 1)


@require_GET
def invoice_detail(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """An invoice's page, one for its whole life: the document as it prints, and its steps.

    The steps are KSeF (issuing by hand where the invoice does not go there), the email to the
    buyer where its contract emails invoices, and the payment, each with where it stands and the
    one thing to do next.
    """
    record = _owned(request, Invoice, pk)

    # A conversion that could not be made when the invoice was stored is made here instead,
    # so an NBP outage costs a page load rather than a permanently missing figure. Only when
    # it is missing: one already frozen stays frozen, which is the whole point of freezing it.
    if record.converts_to_pln and record.revenue_pln is None:
        record_revenue(record)
    if record.is_paid and record.payment_pln is None:
        convert_payment(record)

    # And the rate, for an invoice stored before its contract was on ryczalt. Both are what
    # the register needs of an invoice, and this is the only screen either can be filled in
    # from once it has been issued.
    record_ryczalt_rate(record)

    today = today_in_poland()
    chip, chip_class = contract_page.state_chip(record, today)
    issue = _issue_step(record, today)
    if issue.missing:
        chip, chip_class = "Blocked", "chip-blocked"

    email = _email_step(record)
    # Remind buyer, offered on an overdue invoice wherever its invoices are emailed, greyed with
    # why where the reminder cannot go, as `unremindable_reason` has it once the invoice is overdue
    # and mail can be sent.
    reminding = email is not None and overdue(record, today)
    remind_reason = undeliverable_reason(record) if reminding else ""

    corrections_apply = _corrections_apply(record)

    return render(
        request,
        "wad/invoice_detail.html",
        {
            **document_context(record),
            "contract": record.contract,
            "chip": chip,
            "chip_class": chip_class,
            "issue": issue,
            "exemption_note": _draft_exemption_note(record),
            "email": email,
            # Named in the dialog that confirms the email, and found only where that is drawn.
            "recipient": recipient(record) if email is not None and email.mark and email.fix is None else "",
            "payment": _payment_step(record, today, emailing=email is not None and email.mark != "done"),
            "reminding": reminding,
            "remind_reason": remind_reason,
            # Named in the dialog that confirms the reminder, and found only where that is drawn.
            "reminder_recipient": recipient(record) if reminding and not remind_reason else "",
            "reminders": _reminder_lines(record, today),
            "today": today,
            "rehearsal_environment": REHEARSAL_ENVIRONMENT,
            # Whether a correction may be drawn up against this document, and what stops one
            # where it may not. Only stated for something that has been issued: for anything
            # else the reason is that it has not been, which its own state already says. And
            # only where corrections are the document at all, there being nothing to say
            # about them on a contract they are not part of.
            "corrections_apply": corrections_apply,
            "uncorrectable_reason": _correctable(record) if record.is_issued else "",
            "corrections": list(record.corrections.all()),
        },
    )


@dataclasses.dataclass(frozen=True)
class InvoiceStep:
    """One step of an invoice's page: its mark, the line under its name, and what holds it up.

    `mark` is "" for a step still to come, "current" for the one in hand and "done". `blocked`
    is a sentence saying what stops it, `failed` whether that is something gone wrong, and `fix`
    where to go to put it right.
    """

    mark: str
    line: str = ""
    blocked: str = ""
    failed: bool = False
    fix: dashboard.Action | None = None
    missing: tuple[Missing, ...] = ()


def _short_day(day: datetime.date, today: datetime.date) -> str:
    """A date in a step's line: "2 Nov", with its year where that is not this one."""
    return f"{day.day} {day:%b}" if day.year == today.year else f"{day.day} {day:%b %Y}"


def _issue_step(record: Invoice, today: datetime.date) -> InvoiceStep:
    """KSeF, or for an invoice that does not go there, issuing it by hand.

    A rejected invoice is put right by editing it: saved, it is a draft to send again.
    """
    if record.is_issued:
        verb = "Accepted" if record.state == Invoice.State.ACCEPTED else "Issued"
        return InvoiceStep("done", f"{verb} {_short_day(record.issue_date, today)}.")

    if record.state == Invoice.State.REJECTED:
        edit = dashboard.Action("Edit", reverse("invoice_edit", kwargs={"pk": record.pk}), primary=True)
        return InvoiceStep("current", fix=edit)

    if record.state != Invoice.State.DRAFT:
        return InvoiceStep("current")

    return _draft_issue_step(record, today)


def _draft_issue_step(record: Invoice, today: datetime.date) -> InvoiceStep:
    """A draft's issue step.

    A draft to a private person is held up by that alone, as nothing added to it would get it issued,
    and says where to issue it instead. Any other is held up by a detail it
    or one of its lines lacks, each named with where to put it right; by whatever else stops it being
    issued; or by an issue date that has passed, an invoice being dated the day it is issued.
    """
    if refusal := sale_refusal(record):
        return InvoiceStep("current", blocked=f"{refusal} Issue this one {_elsewhere(record)}.")

    missing = tuple(draft_missing(record))
    unfinished = unfinished_lines(record)
    if missing or unfinished:
        return InvoiceStep(
            "current",
            blocked=missing_sentence(missing, unfinished),
            fix=dashboard.fix_draft(record, missing, unfinished),
            missing=missing,
        )

    refusal = _invoice_ksef_refusal(record) if record.goes_to_ksef else _invoice_unissuable_reason(record)
    if refusal:
        return InvoiceStep("current", blocked=refusal)

    if record.issue_date != today:
        edit = dashboard.Action("Edit", reverse("invoice_edit", kwargs={"pk": record.pk}), primary=True)
        return InvoiceStep("current", blocked=ISSUE_DATE_NOT_TODAY, fix=edit)

    return InvoiceStep("current")


def _email_step(record: Invoice) -> InvoiceStep | None:
    """The email to the buyer, or nothing where its contract does not email invoices.

    Nothing as well where the instance cannot send mail, which is the same for every invoice and
    nothing its owner can put right. Done once an attempt went, a later one that failed said
    beside it: sending again, to a corrected address say, did not reach anyone. On the demo, a
    buyer it will not mail is said in place of sending again.
    """
    if not record.contract.email_invoices or unconfigured_mail_reason():
        return None

    if not record.is_issued:
        return InvoiceStep("", "Once issued.")

    attempts = list(record.deliveries.all())
    sent = next((attempt for attempt in attempts if attempt.delivered), None)
    if sent is not None:
        today = today_in_poland()
        when = sent.attempted_at.astimezone(POLAND_TZ).date()
        line = f"Sent to {sent.recipient} on {_short_day(when, today)}."
        refusal = _demo_refusal(record, "done", line, failed=None if attempts[0] is sent else attempts[0])
        if refusal:
            return refusal
        if attempts[0] is sent:
            return InvoiceStep("done", line)
        return InvoiceStep("done", line, blocked=_failed_sentence(attempts[0], today), failed=True)

    return _email_held_up(record, attempts) or InvoiceStep("current", f"To {recipient(record)}.")


def _email_held_up(record: Invoice, attempts: list[Delivery]) -> InvoiceStep | None:
    """What stops an issued invoice's email going, or nothing.

    A party without an address is named with where to add it, as is a buyer the demo will not
    mail, and a failed attempt is said.
    """
    missing = tuple(
        Missing(party, "email address")
        for party, holder in (("seller", record.seller), ("buyer", record.buyer))
        if holder is not None and not holder.email
    )
    if missing and record.seller is not None and record.buyer is not None:
        return InvoiceStep(
            "current", blocked=missing_sentence(missing), fix=dashboard.fix(missing, record.seller, record.buyer)
        )

    refusal = _demo_refusal(record, "current", failed=attempts[0] if attempts else None)
    if refusal:
        return refusal

    reason = undeliverable_reason(record)
    if reason:
        return InvoiceStep("current", blocked=reason)

    if not attempts:
        return None

    return InvoiceStep("current", blocked=_failed_sentence(attempts[0], today_in_poland()), failed=True)


def _demo_refusal(record: Invoice, mark: str, line: str = "", *, failed: Delivery | None = None) -> InvoiceStep | None:
    """A buyer the demo will not mail, said with the buyer's page to change the address on, or nothing.

    The last attempt, where it failed, is said ahead of it, so its outcome is not lost.
    """
    reason = demo_recipient_reason(record)
    if not reason or record.buyer is None:
        return None

    if failed is not None:
        reason = f"{_failure(failed, today_in_poland())} {reason}"
    edit = dashboard.Action("Open buyer", reverse("buyer_edit", kwargs={"pk": record.buyer.pk}), primary=True)

    return InvoiceStep(mark, line, blocked=reason, failed=failed is not None, fix=edit)


def _render_failed() -> str:
    """Why a document was not produced. One that fails to render fails the same way when tried
    again: a stylesheet missing from the server or a fault inside the renderer. So the reader is
    told whom to write to, where there is someone, not to retry."""
    support = f" Write to {settings.SUPPORT_EMAIL}." if settings.SUPPORT_EMAIL else ""

    return f"because of an error on our side.{support}"


def _failure(attempt: Delivery, today: datetime.date) -> str:
    """That an email attempt failed: to where, and on which day."""
    when = attempt.attempted_at.astimezone(POLAND_TZ).date()
    return f"The email to {attempt.recipient} failed on {_short_day(when, today)}."


def _failed_sentence(attempt: Delivery, today: datetime.date) -> str:
    """An email attempt that failed, as its step says it."""
    support = f" If sending again fails too, write to {settings.SUPPORT_EMAIL}." if settings.SUPPORT_EMAIL else ""

    return f"{_failure(attempt, today)}{support}"


def _reminder_lines(record: Invoice, today: datetime.date) -> list[tuple[str, bool]]:
    """Each payment reminder of the invoice, as its Payment step lists them: what it says, and
    whether the attempt failed. The latest first."""
    lines = []
    for attempt in record.reminders.all():
        when = _short_day(attempt.attempted_at.astimezone(POLAND_TZ).date(), today)
        if attempt.delivered:
            lines.append((f"Reminder sent to {attempt.recipient} on {when}.", False))
        else:
            lines.append((f"Reminder to {attempt.recipient} failed on {when}.", True))

    return lines


def _payment_step(record: Invoice, today: datetime.date, *, emailing: bool) -> InvoiceStep | None:
    """The payment, or nothing for a correction, which is not settled on its own.

    In hand once the invoice is issued and the email, where there is one, has gone.
    """
    if record.is_correction:
        return None
    if not record.is_issued:
        return InvoiceStep("", "Once issued.")
    if record.paid_on is not None:
        return InvoiceStep("done", f"Paid {_short_day(record.paid_on, today)}.")

    return InvoiceStep("" if emailing else "current", _due_line(record, today))


def _due_line(record: Invoice, today: datetime.date) -> str:
    """When an issued invoice is to be paid, as its Payment step says it.

    A seller outside Poland has no payment recorded here, its revenue not being counted in PLN,
    so for one only the due date is said.
    """
    if record.due_date is None:
        return ""

    due = _short_day(record.due_date, today)
    days = (record.due_date - today).days
    if not record.converts_to_pln:
        return f"Due {due}."
    if days < 0:
        return f"Was due {due}."

    return f"Due {due}, today." if days == 0 else f"Due {due}, in {days} day{pluralize(days)}."


@require_GET
def invoice_document(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Hand over the invoice as a PDF, printed here rather than by the reader's browser.

    A browser's print command produces whatever that browser and its settings make of the
    page: its own margins, its own header and footer, background graphics dropped or kept.
    The document the buyer is given cannot vary that way, so it is printed on the server -
    and it is the same file that goes out by mail.

    Rendered on each request rather than kept. Everything the document is drawn from is
    frozen once the invoice is issued, so nothing about it moves; what is worth keeping is
    the copy that was actually delivered, and that is a record of an act rather than of a
    document.
    """
    record = _owned(request, Invoice, pk)

    try:
        pdf = invoice_pdf(record)
    except RenderError:
        # The reason is for whoever runs the instance rather than for the reader: it names a
        # file on the server or a fault inside the renderer, neither of which the reader can
        # act on.
        logger.exception("No document could be produced for invoice %s", record.number)
        return feedback.refuse(request, f"Not produced {_render_failed()}", "invoice_detail", pk=record.pk)

    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=f"{record.number}.pdf",
    )

    return response


@require_POST
def invoice_deliver(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Send the invoice to its buyer, which art. 106gb ust. 4 requires of it.

    Sending it to KSeF is not sending it to the buyer: a buyer with no Polish NIP cannot go
    and read it there, so the document has to reach them by the channel they agreed to.

    An attempt is recorded whichever way it goes, and the page's step says how the last one
    went: a failure is the reason the invoice is still undelivered rather than an error
    message lost on the way back.
    """
    record = _owned(request, Invoice, pk)

    reason = unconfigured_mail_reason() or undeliverable_reason(record)
    if reason:
        return feedback.refuse(
            request, feedback.not_done("sent", reason), "invoice_detail", pk=record.pk, field="email"
        )

    send_invoice(record)

    return redirect("invoice_detail", pk=record.pk)


@require_POST
def invoice_remind(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Remind the buyer to pay an overdue invoice, with the invoice attached again.

    Pressed by hand, from the invoice's page or the bell's line for it, and never for one with a
    payment recorded. An attempt is recorded whichever way it goes, and the Payment step lists it.
    """
    record = _owned(request, Invoice, pk)

    reason = unremindable_reason(record, today_in_poland())
    if reason:
        return feedback.refuse(
            request, feedback.not_done("sent", reason), "invoice_detail", pk=record.pk, field="remind"
        )

    send_reminder(record)

    return redirect("invoice_detail", pk=record.pk)


@require_POST
def invoice_delete(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Discard an invoice that is still the user's own to change (`drafting.delete`)."""
    record = _owned(request, Invoice, pk)
    contract = record.contract

    try:
        drafting.delete(record)
    except InvoiceInputError as error:
        return feedback.refuse(request, feedback.not_done("deleted", error), "invoice_detail", pk=record.pk)

    feedback.toast(request, f"{record.number} deleted.")

    return redirect("invoice_list", pk=contract.pk)


@require_POST
def invoice_mark_issued(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Record that an invoice outside KSeF has been issued.

    No other system returns a verdict on these, so the owner is the only one who can say an
    invoice has left their hands. Saying so puts it beyond changing: the buyer holds a copy
    from that moment, and the way to correct a document somebody else already has is a
    correction invoice against it.
    """
    record = _owned(request, Invoice, pk)

    # Checked and written in one transaction, which takes the write lock as it begins, so nothing
    # lands between the check and the write: neither another request issuing or sending it, nor a
    # party saved that moves it into KSeF or takes a detail it states off it.
    with transaction.atomic():
        record.refresh_from_db()
        # Before the route, as Send refuses it: no route issues it.
        refusal = sale_refusal(record)
        if record.state == Invoice.State.DRAFT and refusal:
            return feedback.refuse(
                request,
                feedback.not_done("issued", refusal),
                "invoice_detail",
                pk=record.pk,
                field="issue",
            )
        if record.goes_to_ksef:
            return feedback.refuse(
                request,
                "Not issued: this invoice is issued by sending it to KSeF.",
                "invoice_detail",
                pk=record.pk,
                field="issue",
            )
        if record.state != Invoice.State.DRAFT:
            return feedback.refuse(
                request,
                f"Not issued: invoice {record.number} {record.state_phrase}.",
                "invoice_detail",
                pk=record.pk,
                field="issue",
            )

        reason = _invoice_unissuable_reason(record)
        # A draft saved on an earlier day still states it, and a correction for a later event counts
        # in the month of its issue date.
        if not reason and record.issue_date != today_in_poland():
            reason = ISSUE_DATE_NOT_TODAY
        if reason:
            return feedback.refuse(
                request, feedback.not_done("issued", reason), "invoice_detail", pk=record.pk, field="issue"
            )

        # Conditional on the state as well, so it never issues what is no longer a draft.
        issued = Invoice.objects.filter(pk=record.pk, state=Invoice.State.DRAFT).update(state=Invoice.State.ISSUED)
        record.refresh_from_db()
        if not issued:
            return feedback.refuse(
                request,
                f"Not issued: invoice {record.number} {record.state_phrase}.",
                "invoice_detail",
                pk=record.pk,
                field="issue",
            )

    restate_payment(record)

    return redirect("invoice_detail", pk=record.pk)


def _payment_date(record: Invoice, typed: str) -> tuple[datetime.date | None, str]:
    """The day typed into an invoice's Payment step, and why it is not a date. Empty when it is."""
    try:
        paid_on = _optional_date(typed)
    except ValueError:
        return None, "Enter a valid date."

    # Empty only clears a payment already recorded. With none recorded, it is a date left out.
    if paid_on is None and record.paid_on is None:
        return None, "Enter the payment date."

    return paid_on, ""


@require_POST
def invoice_payment(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Record the day this invoice was paid, which is what the exchange difference needs.

    Recorded by `settle`, for an invoice `unsettleable_reason` finds nothing against. Submitting
    an empty date takes the payment off again.
    """
    record = _owned(request, Invoice, pk)

    unsettleable = unsettleable_reason(record)
    if unsettleable:
        return feedback.refuse(request, feedback.not_done("recorded", unsettleable), "invoice_detail", pk=record.pk)

    typed = {"paid_on": request.POST.get("paid_on", "").strip()}
    paid_on, error = _payment_date(record, typed["paid_on"])
    if error:
        return feedback.refuse(request, error, "invoice_detail", pk=record.pk, field="paid_on", typed=typed)

    try:
        settle(record, paid_on)
    except PaymentDateError as error:
        return feedback.refuse(request, str(error), "invoice_detail", pk=record.pk, field="paid_on", typed=typed)

    return redirect("invoice_detail", pk=record.pk)


@require_POST
def invoice_send_stored(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Send a draft to KSeF, back to its page, which follows it until KSeF answers.

    A draft can be saved one day and sent the next, and nothing on this path passes back
    through the form that made the dates agree. So the invariant is checked again here: an
    invoice dated before the day it is sent is one KSeF treats as issued offline, which
    needs a certificate and a second QR code this does not produce.
    """
    record = _owned(request, Invoice, pk)

    reason = _invoice_ksef_refusal(record)
    if reason:
        return _not_sent(request, record, reason)

    if record.state == Invoice.State.DRAFT and record.issue_date != today_in_poland():
        return _not_sent(request, record, ISSUE_DATE_NOT_TODAY)

    return _send(request, record)


def _not_sent(request: AuthenticatedHttpRequest, record: Invoice, reason: object) -> HttpResponse:
    """Back to the invoice's page, saying in its KSeF step why it was not sent."""
    return feedback.refuse(request, feedback.not_done("sent", reason), "invoice_detail", pk=record.pk, field="issue")


def _seller_token(record: Invoice, data_key: bytes) -> str:
    """The KSeF token of the invoice's seller, unsealed as `_unsealed_token` unseals it. Empty
    when it has none."""
    if record.seller is None:
        return ""

    return _unsealed_token(record.seller, data_key)


def _unsealed_token(seller: Seller, data_key: bytes) -> str:
    """The seller's KSeF token, unsealed. Empty when it has none.

    Raises InvoiceStateError for a token sealed under another key than the owner's, which no
    form of this application writes, so it is reported as a token to enter again.
    """
    try:
        return keys.unseal(seller, data_key)
    except InvalidTag as error:
        message = (
            f"The saved KSeF token for {seller.name} no longer works. "
            "Generate a new token in KSeF and enter it on the seller's page."
        )
        raise submission.InvoiceStateError(message) from error


def _log_in_again(request: HttpRequest, needed_to: str) -> HttpResponse:
    """Log out and send to log in, returning afterwards to the page the request was made from.

    For a request that needs the data key (wad/keys.py) without both halves of it: a session
    that began before the key existed, or a browser that lost the cookie. Only logging in with
    the password brings the two together again.

    Every such request is a form post or a fetch made from a page, which the Referer header
    names. htmx is told to go where the redirect leads by HtmxRedirectMiddleware.

    The login page says what the request was `needed_to` do. A fetch following the redirect
    would load the login page and use up the message before the page goes there, so a fetch
    answers with the redirect's address instead (invoice_status).
    """
    logout(request)

    login = redirect_to_login_from(request, request.headers.get("Referer", ""))

    return feedback.refuse(request, f"Log in again to {needed_to}.", login.url)


def _unrehearsable(record: Invoice) -> tuple[str, int]:
    """Why this invoice cannot be rehearsed, and what that is as a status.

    The reason is empty when it can be, which is the only case with no status to report.
    """
    reason = _invoice_ksef_refusal(record)
    if reason:
        return reason, 409

    if record.state != Invoice.State.DRAFT:
        return f"Invoice {record.number} {record.state_phrase}.", 409

    # The same date KSeF demands of a send, and demanded here for the sake of what the
    # rehearsal is for. A rehearsal freezes the bytes so the send that follows can reuse
    # them; an invoice dated some other day cannot be sent until it is redated, and
    # redating discards exactly those bytes - leaving production a rendering nothing
    # rehearsed. So an invoice is rehearsed only while it could be sent as it stands.
    if record.issue_date != today_in_poland():
        return "The issue date must be today. Edit the invoice first.", 409

    return "", 0


@require_POST
def invoice_rehearse_stored(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Put a stored draft through a KSeF that issues nothing, and report the verdict."""
    return _rehearse(_owned(request, Invoice, pk), _rehearsal_token(request))


@require_GET
def invoice_status(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    """Report where an invoice stands, asking KSeF about it while it is still in flight, and for its
    receipt once accepted without one."""
    record = _owned(request, Invoice, pk)

    if record.state == Invoice.State.SENDING:
        data_key = keys.data_key(request)
        if data_key is None:
            login = _log_in_again(request, "check the invoice in KSeF")
            return JsonResponse({"login": login["Location"]}, status=401)

        try:
            sending.resolve(record, _seller_token(record, data_key))
        except KSeFException as error:
            return JsonResponse({**_invoice_state(record), "error": sending.error_message(error)}, status=502)
        except submission.InvoiceStateError as error:
            return JsonResponse({**_invoice_state(record), "error": str(error)}, status=502)
    elif record.awaits_upo:
        _fetch_missing_upo(request, record)

    return JsonResponse(_invoice_state(record))


def _fetch_missing_upo(request: AuthenticatedHttpRequest, record: Invoice) -> None:
    """Ask KSeF again for an accepted invoice's receipt, which can lag behind the acceptance.

    Nobody waits for it, so a failure is logged and not said, the next visit to the invoice's page
    asks again, and a session that cannot unseal the token does not ask.
    """
    data_key = keys.data_key(request)
    if data_key is None:
        return

    try:
        sending.fetch_missing_upo(record, _seller_token(record, data_key))
    except KSeFException, submission.InvoiceStateError:
        logger.warning("No UPO fetched for invoice %s", record.pk, exc_info=True)


def monthly_summary(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    contract = _owned(request, Contract, pk)

    months = []
    for month_info in _month_summaries(contract):
        month = datetime.date(month_info["year"], month_info["month"], 1)
        can_invoice = (
            contract.invoicing_enabled
            and drafting.can_invoice_month(contract, month.year, month.month)
            and not contract.invoiced_elsewhere(month)
        )
        months.append(
            {
                "month_name": month.strftime("%B"),
                "year": month.year,
                "month": month.month,
                "summary": month_info,
                "can_invoice": can_invoice,
                "is_registered": can_invoice and drafting.is_registered(contract, month),
            }
        )

    return render(request, "wad/_monthly_summary.html", {"months": months, "contract": contract})


def _month_summaries(contract: Contract) -> list[MonthlySummary] | list[MonthlyHours]:
    """Each month of the term as its unit counts it: working days less days off, or hours logged. Where
    the time is not tracked, the page shows only the months (`_monthly_summary.html`)."""
    if contract.tracked_in_hours:
        return compute_monthly_hours(contract, list(contract.logged_hours.all()))

    return compute_monthly_summary(contract, list(contract.time_off.all()))


def holiday_comparison(request: AuthenticatedHttpRequest, pk: str) -> HttpResponse:
    contract = _owned(request, Contract, pk)

    context = _build_holiday_comparison_context(contract)
    return render(request, "wad/_holiday_comparison.html", context)


def _holiday_comparison_rows(
    holidays: ContractHolidays,
    booked_dates: set[str],
) -> list[HolidayComparisonEntry]:
    """The two countries' holidays laid side by side, a row per date either one marks."""
    home_dates = {h.date.isoformat(): (h.name, h.label) for h in holidays.home}
    client_dates = {h.date.isoformat(): (h.name, h.label) for h in holidays.client}
    overlapping = {d.isoformat() for d in get_overlapping_holidays(holidays.home, holidays.client)}

    rows: list[HolidayComparisonEntry] = []
    for date_str in sorted(set(home_dates) | set(client_dates)):
        date = datetime.date.fromisoformat(date_str)
        home_name, home_label = home_dates.get(date_str, ("", ""))
        client_name, client_label = client_dates.get(date_str, ("", ""))
        rows.append(
            {
                "date_str": date_str,
                "date": date,
                "home_name": home_name,
                "home_label": home_label,
                "client_name": client_name,
                "client_label": client_label,
                "is_overlap": date_str in overlapping and not is_weekend(date),
                "is_weekend": is_weekend(date),
                "is_booked": date_str in booked_dates,
            }
        )

    return rows


def _build_holiday_comparison_context(contract: Contract) -> HolidayComparisonContext:
    """Build minimal context for the holiday comparison table."""
    booked = {d.isoformat() for d in contract.time_off.values_list("date", flat=True)}
    holidays = contract_holidays(contract)

    return {
        "contract": contract,
        "holiday_comparison": _holiday_comparison_rows(holidays, booked),
        "holidays_stale": holidays.stale,
    }


def _validate_contract_form(
    post_data: QueryDict,
    contract: Contract | None,
    seller: Seller | None,
    buyer: Buyer | None,
) -> dict[str, str]:
    """What to enter in each field in error of a submitted contract form, by the field's id, for a
    new contract or the one being edited, in the order the fields stand on the form.

    Names the parties `_contract_parties` found. Every field the form shows is checked at once:
    fixing one at a time would mean saving, being turned back, and saving again to learn the rest.
    A field it hides is not checked, since its message would lead nowhere: nothing past the parties
    shows until both are chosen, and the rate and the email wording only while the contract is
    invoiced. Hidden, they are not saved either.
    """
    name = post_data.get("name", "").strip()
    errors = lengths.refusals(Contract, {"name": name})
    if not name:
        errors["name"] = "Enter a name."

    errors.update(_term_errors(post_data))

    # A choice that is not this user's is no choice.
    if seller is None:
        errors["seller"] = "Choose a seller."
    if buyer is None:
        errors["buyer"] = "Choose a buyer."
    if seller is None or buyer is None:
        return errors

    # What is recorded can fix the unit (`Contract.unit_lock_reason`).
    unit = _submitted_unit(post_data, contract)
    if unit not in TimeUnit.values:
        errors["unit"] = "Choose days, hours or not tracked."
    elif contract is not None and contract.unit_lock_reason(unit):
        errors["unit"] = (
            "You can't stop tracking time once days off or hours are recorded."
            if unit == TimeUnit.NONE
            else "You can't switch between days and hours once time or invoices are recorded."
        )
        # The form comes back in the unit kept, showing that unit's fields.
        unit = contract.unit

    errors.update(_cap_errors(post_data, unit))

    # A day of no hours divides into every statistic the calendar shows, so a contract
    # that got one would be created and then be unopenable for good.
    try:
        hours = int(_submitted_working_hours(post_data, contract))
    except ValueError:
        hours = 0
    if not 1 <= hours <= HOURS_IN_A_DAY:
        errors["working_hours_per_day"] = f"Enter hours from 1 to {HOURS_IN_A_DAY}."
    elif contract is not None and hours != contract.working_hours_per_day and contract.day_length_lock_reason:
        errors["working_hours_per_day"] = "You can't change this once a day off is booked."

    # The form asks before a change that deletes records, and sends back what it named. One opened
    # before those records were outside the term named nothing, or something else.
    if contract is not None and not errors.keys() & {"unit", "working_hours_per_day"}:
        named = contract_page.deleted_outside_term(contract)
        if timekeeping.deletes_outside_term(contract, unit, hours) and post_data.get("deletes") != named:
            field = "unit" if unit != contract.unit else "working_hours_per_day"
            errors[field] = f"{named} Save again to confirm."

    # Offered from a fixed list, so anything else did not come from the form.
    if seller.on_ryczalt and _submitted_ryczalt_rate(post_data) is None:
        errors["ryczalt_rate"] = "Choose a ryczałt rate."

    if not _contract_invoiced(post_data, seller):
        return errors

    errors.update(_rate_errors(post_data, unit))

    # Both are optional, and both are refused here rather than at sending time: a
    # placeholder nothing fills in would otherwise be found by an invoice that failed to
    # go out, in front of the one person who cannot go and correct it.
    if "email_invoices" in post_data:
        for field, (placeholders, longest) in MESSAGE_FIELDS.items():
            wording = _submitted_wording(post_data, field)
            if len(wording) > longest:
                errors[field] = f"Enter at most {longest} characters."
            elif template_error := message_template_error(wording, placeholders):
                errors[field] = template_error

    return errors


def _submitted_ryczalt_rate(post_data: QueryDict) -> RyczaltRate | None:
    """The statutory ryczałt rate a contract form chose, or nothing where it chose none of them."""
    rate = entries.chosen_rate(post_data.get("ryczalt_rate"))

    return rate if rate in RYCZALT_RATES else None


def _term_errors(post_data: QueryDict) -> dict[str, str]:
    """What is wrong with the term a contract form states. Both days are in years an address may
    name, as the calendar links to its months."""
    errors: dict[str, str] = {}
    dates: dict[str, datetime.date] = {}
    for field, missing in (("start_date", "Enter the start date."), ("end_date", "Enter the end date.")):
        typed = str(post_data.get(field, "")).strip()
        if not typed:
            errors[field] = missing
            continue

        try:
            day = datetime.date.fromisoformat(typed)
        except ValueError:
            errors[field] = "Enter a valid date."
            continue

        if FIRST_YEAR <= day.year <= LAST_YEAR:
            dates[field] = day
        else:
            errors[field] = f"Enter a date from {FIRST_YEAR} to {LAST_YEAR}."
    if len(dates) == 2 and dates["end_date"] <= dates["start_date"]:
        errors["end_date"] = "End date must be after the start date."

    return errors


def _cap_errors(post_data: QueryDict, unit: str) -> dict[str, str]:
    """What is wrong with the cap a contract form states in its unit, if it states one.

    Optional: left empty, the contract has no cap. The cap in the other unit is not read, since
    it is not kept, nor either where the time is not tracked.
    """
    if unit == TimeUnit.NONE:
        return {}
    if unit == TimeUnit.HOUR:
        field, label, most = "max_hours_per_month", "Hours a month", HOURS_IN_A_MONTH
    else:
        field, label, most = "max_working_days", "Working days", DAYS_IN_A_YEAR

    cap = str(post_data.get(field, "")).strip()
    if not cap:
        return {}

    try:
        count = int(cap)
    except ValueError:
        count = 0

    if count <= 0:
        return {field: f"{label} must be a whole number above 0."}
    if count > most:
        return {field: f"{label} must be at most {most}."}

    return {}


def _rate_errors(post_data: QueryDict, unit: str) -> dict[str, str]:
    """What is wrong with the rate a contract form states, if it states one.

    A rate is an amount of money, so one given without a currency is refused rather than
    stored as a number meaning nothing. A currency on its own is kept: it is what the
    contract bills in whether or not the rate is agreed yet.

    A figure finer than the column holds is refused rather than rounded into it. Stored, a
    rate of 750.999 comes back as 751.00 and 0.004 as 0.00 - a rate nobody agreed, and in the
    second case the very rate the positivity check exists to keep out, seeding every invoice
    after it.

    Where the time is not tracked there is no rate, and only the currency is read.
    """
    errors: dict[str, str] = {}
    label = "Hourly rate" if unit == TimeUnit.HOUR else "Day rate"

    rate = "" if unit == TimeUnit.NONE else str(post_data.get("rate", "")).strip()
    if rate:
        amount = figures.read(rate)
        if amount is None or amount <= 0:
            errors["rate"] = f"{label} must be a number above 0."
        elif amount > drafting.MAX_UNIT_PRICE:
            errors["rate"] = f"{label} must be at most {drafting.grouped(drafting.MAX_UNIT_PRICE)}."
        elif amount != amount.quantize(RATE_STEP):
            errors["rate"] = f"{label} can have at most 2 decimal places."

    currency = str(post_data.get("currency", "")).strip().upper()
    if (currency and currency not in CURRENCY_CODES) or (rate and not currency):
        errors["currency"] = "Choose a currency."

    return errors


def _named_seller(request: AuthenticatedHttpRequest, sellers: list[Seller]) -> Seller | None:
    """The seller of this user's, among `sellers`, that a new contract's address names
    (`?seller=`), chosen on its form. Nothing where it names none of them."""
    named = request.GET.get("seller", "")

    return next((seller for seller in sellers if str(seller.pk) == named), None)


def _first_contract_rate(seller: Seller) -> str:
    """The ryczałt rate a new contract is offered at where it is the seller's first: the one rate
    the entries of the months handled elsewhere hold (`joining.entries_rate`), whose rate the
    contract is likely to have. Nothing where the seller has a contract already."""
    if seller.contracts.exists():
        return ""

    return ryczalt_rate_value(joining.entries_rate(seller), RYCZALT_RATES)


def _contract_form_options(
    request: AuthenticatedHttpRequest,
    contract: Contract | None,
    *,
    submitted: bool,
) -> dict[str, object]:
    """What the contract form offers to choose from, and what is chosen already.

    Chosen as `submitted` where the form comes back refused, and as the contract stands
    otherwise. Every selection is compared as text, so a value read back from the database and
    one just submitted match each other rather than only themselves.
    """
    sellers = list(request.user.sellers.all())  # ty: ignore[missing-attribute]
    # A new contract follows its seller's first-contract rate as the seller is chosen
    # (static/js/contract-form.js), so each option carries it.
    if contract is None:
        for option in sellers:
            option.first_contract_rate = _first_contract_rate(option)

    named = _named_seller(request, sellers) if contract is None and not submitted else None
    initial = named or (sellers[0] if len(sellers) == 1 else None)
    if submitted:
        rate = request.POST.get("ryczalt_rate")
    elif contract is not None:
        rate = ryczalt_rate_value(RyczaltRate(contract.ryczalt_rate or RYCZALT_RATE, contract.rate_rises))
    else:
        rate = (initial.first_contract_rate if initial else "") or str(RYCZALT_RATE)  # ty: ignore[missing-union-attribute]
    this_year = today_in_poland().year
    unit_locks = {unit: contract.unit_lock_reason(unit) if contract is not None else "" for unit in TimeUnit.values}
    chosen_unit = _submitted_unit(request.POST, contract) if submitted else ""
    day_length_locked = contract.day_length_lock_reason if contract is not None else ""
    reader = contract_reading.reader(request.user) if contract is None else None

    return {
        "sellers": sellers,
        "default_ryczalt_rate": str(RYCZALT_RATE) if contract is None else "",
        "selected_seller": request.POST.get("seller", "")
        if submitted
        else (str(contract.seller.pk) if contract else (str(named.pk) if named else "")),
        "buyers": list(request.user.buyers.all()),  # ty: ignore[missing-attribute]
        "selected_buyer": request.POST.get("buyer", "") if submitted else (str(contract.buyer.pk) if contract else ""),
        # What the dialogs making a seller or a buyer offer.
        "countries": COUNTRIES,
        # Each buyer's option names the currency a new contract starts in once it is chosen.
        "country_currencies": COUNTRY_CURRENCIES,
        "currencies": CURRENCIES,
        "ryczalt_rates": ryczalt_rates(),
        "selected_ryczalt_rate": rate,
        "limit_misses_in": this_year if contract and ewidencja.issued_at_plain_rate(contract, this_year) else "",
        "gtu_12": "gtu_12" in request.POST if submitted else contract is not None and contract.gtu_12,
        "related_party": "related_party" in request.POST
        if submitted
        else contract is not None and contract.related_party,
        # Changing either corrects the months already filed, whose files state each invoice with it.
        "marks_filed": contract is not None and vat.is_filed_for(contract),
        # Both on for a new contract. A box left unticked is not submitted at all.
        "invoicing_enabled": (
            "invoicing_enabled" in request.POST if submitted else (contract is None or contract.invoicing_enabled)
        ),
        "email_invoices": "email_invoices" in request.POST
        if submitted
        else (contract is None or contract.email_invoices),
        # Named on the form rather than in prose beside it, so the list a message may use is
        # the list the form was checked against.
        "message_placeholders": PLACEHOLDERS,
        "reminder_placeholders": REMINDER_PLACEHOLDERS,
        # Each unit, and whether it is greyed, what is recorded keeping the contract from it.
        "units": [(value, label, bool(unit_locks[value])) for value, label in TimeUnit.choices],
        # What a new contract's unit and hours hold until chosen, which its PDF may replace.
        "default_unit": TimeUnit.DAY if contract is None else "",
        "default_working_hours": DEFAULT_WORKING_HOURS if contract is None else "",
        # The stored unit where the one chosen is greyed, which a form refused for choosing it would
        # otherwise show chosen.
        "selected_unit": chosen_unit
        if chosen_unit and not unit_locks.get(chosen_unit)
        else (contract.unit if contract else TimeUnit.DAY),
        "unit_locked": next(filter(None, unit_locks.values()), ""),
        # With every other unit greyed the choice sends nothing.
        "unit_fixed": contract is not None and all(unit_locks[unit] for unit in unit_locks if unit != contract.unit),
        # The stored hours wherever they are greyed, as for the unit.
        "working_hours": request.POST.get("working_hours_per_day", "")
        if submitted and not day_length_locked
        else (contract.working_hours_per_day if contract else DEFAULT_WORKING_HOURS),
        "day_length_locked": day_length_locked,
        # What a change of either deletes, which the form asks about first.
        "deletes": contract_page.deleted_outside_term(contract) if contract is not None else "",
        # What a cap typed in leaves off is said against this year's weekdays.
        "weekdays": contract_page.weekdays_this_year(today_in_poland()),
        "preview": _message_preview(contract),
        # What the form says of who reads a new contract's PDF, empty where nothing does.
        "reader_note": reader.note if reader else "",
    }


def _message_preview(contract: Contract | None) -> dict[str, object]:
    """What the email preview shows: the wording an empty subject and message send, and what the
    placeholders are filled in with, from the contract's latest invoice or the month just over.

    The parties' names are left to the page, which takes them from the seller and the buyer chosen.
    """
    latest = (
        contract.invoices.filter(corrects__isnull=True).order_by("-period_start", "-created_at").first()
        if contract is not None
        else None
    )
    if latest is not None:
        values = placeholder_values(latest)
    else:
        month = _latest_month_over()
        issued = drafting.month_end(month.year, month.month) + datetime.timedelta(days=1)
        series = SERIES.format(year=month.year, month=month.month)
        values = {
            "number": NUMBER.format(series=series, sequence=1),
            "period": f"{month:%B %Y}",
            "issue_date": f"{issued:%-d %B %Y}",
            "due_date": "",
            "corrected_number": "",
        }

    return {
        "values": values,
        "subject": DEFAULT_SUBJECT,
        "body": default_body(due=bool(values["due_date"])),
        "reminder_subject": REMINDER_SUBJECT,
        "reminder_body": REMINDER_BODY,
    }


def _contract_parties(request: AuthenticatedHttpRequest) -> tuple[Seller | None, Buyer | None]:
    """The seller and the buyer a submitted contract form names.

    Both parties are chosen rather than typed, so each identity lives in one place and is
    reused by every contract billing under it. A choice that is not this user's, or not an id,
    resolves to nothing, the same as choosing none.
    """

    def chosen[Party: (Seller, Buyer)](model: type[Party], field: str) -> Party | None:
        try:
            return model.objects.filter(pk=request.POST.get(field, "").strip(), user=request.user).first()
        except ValidationError:
            return None

    return chosen(Seller, "seller"), chosen(Buyer, "buyer")


def _contract_party_fields(
    request: AuthenticatedHttpRequest, seller: Seller | None, buyer: Buyer | None
) -> dict[str, object]:
    """The parties a submitted contract form names, and whether its invoices are made here and
    emailed.

    The email switch is saved as it was left even where invoicing hides it: it can only have been
    changed while shown, and an invoice already issued is emailed by it.
    """
    return {
        "seller": seller,
        "buyer": buyer,
        "invoicing_enabled": _contract_invoiced(request.POST, seller),
        "email_invoices": "email_invoices" in request.POST,
    }


def _contract_invoiced(post_data: QueryDict, seller: Seller | None) -> bool:
    """Whether a submitted contract form has the contract invoiced here.

    A contract is invoiced only under a seller that invoices, and always under one whose taxes are
    kept here, so all of its revenue reaches the register: whatever the form was submitted with,
    the box being greyed under either.
    """
    if seller is not None and seller.keeps_taxes:
        return True

    return "invoicing_enabled" in post_data and seller is not None and seller.invoicing_enabled


# The wording a contract form gives the covering message and the payment reminder, the subject of
# each then its message, with the placeholders each is checked against and the most characters it
# takes. A message's are several pages.
MESSAGE_FIELDS = {
    "invoice_email_subject": (PLACEHOLDERS, 200),
    "invoice_email_body": (PLACEHOLDERS, 10000),
    "reminder_email_subject": (REMINDER_PLACEHOLDERS, 200),
    "reminder_email_body": (REMINDER_PLACEHOLDERS, 10000),
}


def _submitted_wording(post_data: QueryDict, field: str) -> str:
    """What a submitted contract form gives one of MESSAGE_FIELDS.

    A textarea submits its line breaks as CRLF, which is read as the newlines everything
    else here writes: what is kept is the text that was typed, not the encoding a form
    posted it in.
    """
    return str(post_data.get(field, "")).replace("\r\n", "\n").strip()


def _contract_message_fields(request: AuthenticatedHttpRequest, seller: Seller | None) -> dict[str, object]:
    """Read the wording a submitted contract form gives the covering message and the payment
    reminder, where the form shows it: while the contract's invoices are emailed. Hidden, the
    stored wording is kept.

    Any left empty is the application's own wording rather than an empty subject or an
    empty message, so a contract that says nothing about one of them still sends a message
    that reads properly.
    """
    if not _contract_invoiced(request.POST, seller) or "email_invoices" not in request.POST:
        return {}

    return {field: _submitted_wording(request.POST, field) for field in MESSAGE_FIELDS}


def _contract_rate_fields(
    request: AuthenticatedHttpRequest,
    seller: Seller | None,
    contract: Contract | None = None,
    *,
    made_for: Buyer | None = None,
) -> dict[str, object]:
    """Read what a submitted contract form bills a day at, and in what currency, where the form
    shows them: while the contract is invoiced. Hidden, the stored ones are kept, and a contract
    being made for a buyer (`made_for`) bills in the buyer's currency, as the form would have it.

    Both are optional, because a contract can be kept for its calendar alone. Either left
    empty is a contract that states nothing about what it is worth, and the invoice form asks
    for it. One whose time is not tracked has no rate, whether or not it is invoiced.
    """
    tracked = _submitted_unit(request.POST, contract) != TimeUnit.NONE
    if not _contract_invoiced(request.POST, seller):
        kept: dict[str, object] = {} if made_for is None else {"currency": COUNTRY_CURRENCIES.get(made_for.country, "")}
        return kept if tracked else {**kept, "rate": None}

    return {
        "rate": figures.read(request.POST.get("rate", "")) if tracked else None,
        "currency": request.POST.get("currency", "").strip().upper(),
    }


def _contract_tax_fields(request: AuthenticatedHttpRequest, seller: Seller | None) -> dict[str, object]:
    """Read the ryczałt rate a submitted contract form states, and under an active VAT payer
    whether its services are GTU_12 and its client is a related party.

    The tax form is the seller's, so the form asks for a rate only under a seller taxed on
    ryczałt here; under any other the stored one is kept, unapplied, as it was. The rate is the
    contract's, following the kind of service, and stored as a number, so an invoice keeps the
    one it was issued under.
    """
    if seller is None or not seller.on_ryczalt:
        return {}

    chosen = _submitted_ryczalt_rate(request.POST)
    fields: dict[str, object] = {
        "ryczalt_rate": chosen.rate if chosen else None,
        "rate_rises": chosen is not None and chosen.rises,
    }
    if seller.keeps_vat:
        fields["gtu_12"] = "gtu_12" in request.POST
        fields["related_party"] = "related_party" in request.POST

    return fields


@login_not_required
@csrf_exempt
@require_POST
def mcp_endpoint(request: HttpRequest) -> HttpResponse:  # noqa: PLR0911
    """The Model Context Protocol endpoint: one JSON-RPC message per request.

    Answers GET and DELETE with 405 through `require_POST`, which is what the revision asks of
    a server holding no session and opening no stream.

    The credential is one of the account's API tokens, or the access token of an assistant connected
    by logging in (wad/oauth.py), presented as a bearer token, and it is the whole of the
    authentication: no session is opened and `request.user` is never consulted, which is what makes
    exempting this from CSRF safe. A cookie would be sent by a browser on any page's say-so, and
    that is the authority CSRF protects; an Authorization header is only ever set by the client that
    means to set it.
    """
    if not _mcp_origin_allowed(request):
        return JsonResponse(
            {"jsonrpc": "2.0", "error": {"code": -32600, "message": "Origin not allowed."}},
            status=403,
        )

    # The limits bound the work one caller can make an instance with one worker do. Posting rubbish
    # tokens is the cheapest way to ask for it, so an address that has sent too many is refused
    # before its token is looked up. A caller whose token works is counted by its account, as an
    # assistant on the web calls from its maker's servers, whose addresses all its users share.
    if throttle.refused_too_often(request):
        return HttpResponse(status=429)

    caller = _mcp_caller(request)
    if caller is None:
        throttle.count_refused(request)
        challenge = HttpResponse(status=401)
        challenge["WWW-Authenticate"] = oauth.challenge(request)
        return challenge

    if throttle.exceeded(request, "mcp", throttle.TOOL_CALLS, user=caller.user):
        return HttpResponse(status=429)

    try:
        message = json.loads(request.body)
    except UnicodeDecodeError, json.JSONDecodeError:
        return JsonResponse(
            {"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error."}},
            status=400,
        )

    status, body = protocol.answer(message, request.headers, caller=caller)
    if body is None:
        return HttpResponse(status=status)

    return JsonResponse(body, status=status, encoder=DjangoJSONEncoder)


def _mcp_origin_allowed(request: HttpRequest) -> bool:
    """Whether a request naming an origin is allowed to come from it.

    The binding requires this to stop a page in a browser reaching an endpoint through a name
    it has made resolve here. Nothing that speaks the protocol is a browser, so the header is
    absent on every legitimate request and its presence is what has to be accounted for.
    """
    origin = request.headers.get("Origin")

    return origin is None or settings.DEBUG or origin in settings.CSRF_TRUSTED_ORIGINS


def _mcp_caller(request: HttpRequest) -> protocol.Caller | None:
    """Who the token this request carries speaks for, or nothing where it carries none of an active account's.

    Marks an API token used today, writing only on the first request of the day.
    """
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None

    api_token = ApiToken.objects.filter(token_hash=hash_token(token.strip())).select_related("user").first()
    if api_token is None:
        return oauth.caller(request, token.strip())
    if not api_token.user.is_active:
        return None

    today = today_in_poland()
    if api_token.last_used_on != today:
        ApiToken.objects.filter(pk=api_token.pk).update(last_used_on=today)

    return protocol.Caller(api_token.user, can_write=api_token.can_write)
