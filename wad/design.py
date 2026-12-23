"""/design/: every shared component in every state, drawn from the real templates and stylesheet,
and every email about an account as it is sent.

The pictures beside docs/design.md, which says when to use each. Served only in development, so it
is never something a user finds, and there to anyone, logged in or not: it holds no records, and
whoever is looking at the design need not have an account. Its buttons that would post somewhere
post here instead, naming in `?outcome=` the message each stands for (OUTCOMES), and come back
with it, so a toast or a notice is seen as the application draws it.
"""

from __future__ import annotations

import calendar
import datetime
import decimal
from typing import TYPE_CHECKING, cast

from allauth.account.adapter import get_adapter as get_account_adapter
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from wad import feedback
from wad.context_processors import ADMIN_NEEDS_APP, NavPage, NavSection
from wad.contract_page import days_month, days_summary, figure, hours_weeks, month_strip
from wad.dashboard import Action, Card, Foot, Term
from wad.guide import render_markdown
from wad.models import (
    INVITE_LIFETIME,
    Buyer,
    Contract,
    Holiday,
    Seller,
    TimeOff,
)
from wad.notifications import Kind, Notification, Reminder, Reminders, reminder_context
from wad.services import ContractHolidays
from wad.throttle import WRONG_CODES_PER_DAY
from wad.views import _holiday_comparison_rows

if TYPE_CHECKING:
    from django.core.mail import EmailMultiAlternatives
    from django.http import HttpRequest

# The specimen form's field the error summary and the field error are shown on.
ERRORS = {"specimen-amount": "Enter an amount, for example 1 200.00."}

# What each specimen button that would post somewhere comes back saying, by its `?outcome=`: a
# success notice, a refusal, or, for any other, a toast.
OUTCOMES = {
    "toast": "Seller saved.",
    "notice": "Contract created. Book your days off next.",
    "refuse": "Not deleted: the seller has 3 invoices.",
    "logout": "Logged out.",
    "payment": "Payment recorded.",
    "issue": "Invoice issued.",
    "invoice": "Invoice created.",
    "country": "Country added.",
}

# The month the calendar specimen draws, and the day it takes for today.
MONTH = (2026, 11)
TODAY = 20

# The month's holidays at home (Poland) and at the client's (Germany), by day of the month, and
# its days booked off on the contract in days, by the hours each takes off: a whole day, or half.
HOME_COUNTRY, CLIENT_COUNTRY = "Poland", "Germany"
HOME_HOLIDAYS = {1: "All Saints' Day", 11: "Independence Day", 25: "Example holiday", 27: "Example holiday"}
CLIENT_HOLIDAYS = {18: "Day of Prayer and Repentance", 27: "Example holiday"}
CLIENT_REGIONS = {18: ["DE-SN"]}
TIME_OFF = {6: 4, 12: 8, 13: 8, 25: 8}

# The hours logged on each weekday of the month in hours, up to the day before today: a working
# day's 8, a few short or long days, none on the holiday at home.
SHORT_DAYS = {6: decimal.Decimal("5.5"), 17: decimal.Decimal("9.5")}
# The year's other months, a little over the cap of 160 in March.
OTHER_MONTHS = {1: 152, 2: 160, 3: 172, 4: 144, 5: 152, 6: 168, 7: 96, 8: 120, 9: 176, 10: 168}

# The contract's working days a year at most: one that leaves days off, and one its days booked off
# already run past.
CAP, CAP_OVER = 216, 258

# A wizard's differences table (Joining mid-year's Check DRAs): a DRA's figures against the ones
# worked out here, a row that differs for each kind of reason its Details give, one that agrees, and
# one with no figure here.
DIFFERENCES = [
    {
        "month": datetime.date(2026, 3, 1),
        "what": "Składka zdrowotna",
        "theirs": decimal.Decimal("830.58"),
        "ours": decimal.Decimal("498.35"),
        "details": "The DRA uses a different przychód band. Check Earlier revenue.",
    },
    {
        "month": datetime.date(2026, 4, 1),
        "what": "Społeczne + FP + FS",
        "theirs": decimal.Decimal("1773.96"),
        "ours": decimal.Decimal("1646.47"),
        "details": "Check the reliefs, chorobowe and wakacje in your ZUS settings.",
    },
    {
        "month": datetime.date(2026, 5, 1),
        "what": "Paid",
        "theirs": decimal.Decimal("2272.31"),
        "ours": decimal.Decimal("2200.00"),
        "details": "The amount paid differs from the DRA's total. Check Paid to ZUS.",
    },
    {
        "month": datetime.date(2026, 6, 1),
        "what": "Składka zdrowotna",
        "theirs": decimal.Decimal("498.35"),
        "ours": decimal.Decimal("498.35"),
        "details": "",
    },
    {
        "month": datetime.date(2026, 6, 1),
        "what": "Paid",
        "theirs": decimal.Decimal("2144.82"),
        "ours": None,
        "details": "No payment recorded. Check Paid to ZUS.",
    },
]

# A page of the guide, its prose, a list, a table, code and a glossary term the guide marks.
GUIDE = """
## Section heading

The ryczałt is a flat tax on revenue, paid by the 20th of the next month. A [link](#guide).

### Subsection heading

- A list item
- Another

| Month   | Revenue    |
| ------- | ---------- |
| October | 12 345.00  |

Code: `PL61109010140000071219812874`.
"""

# What a change to how the account logs in, or too many wrong codes, is said with
# (wad.accounts.AccountAdapter.send_notification_mail).
NOTIFICATION = {
    "when": "26 November 2026 at 14:05 (Polish time)",
    "password_reset_url": "https://app.example.com/accounts/password/reset/",
}

# A reminder email's lines (wad.notifications.reminders): a month's taxes coming due, an invoice
# overdue.
REMINDERS = Reminders(
    [
        (
            "Taxes",
            [
                Reminder(
                    key="specimen-month",
                    headline="Ryczałt, składki and DRA for November 2026 due 21 December 2026",
                    subject="Ryczałt, składki and DRA due 21 December 2026",
                    details="DRA to file in eZUS. To pay: ryczałt 1104.00 PLN, składki 1926.76 PLN.",
                    url="https://app.example.com/sellers/0b7c9a52-3f1e-4d8a-9c26-5e1f0a7d4b83/taxes/2026/months/11/",
                ),
            ],
        ),
        (
            "Invoices",
            [
                Reminder(
                    key="specimen-invoice",
                    headline="Invoice 202610-1 to Beispiel GmbH overdue",
                    subject="Invoice 202610-1 to Beispiel GmbH overdue",
                    details="18400.00 EUR, due 15 December 2026.",
                    url="https://app.example.com/invoices/6d2e8f41-a937-4c0b-b5e2-91c4f3a0d7e6/",
                ),
            ],
        ),
    ]
)

# Every email about an account, by its templates' prefix, with sample values for what it says.
EMAILS: dict[str, dict[str, object]] = {
    "account/email/invitation": {
        "link": "https://app.example.com/accounts/signup/?invite=Xq3rT0bJm2vYc8LpW5nKs7DfHa1ZuE4gR6oNiQ9yB0w",
        "days": INVITE_LIFETIME.days,
    },
    "account/email/email_confirmation": {
        "activate_url": "https://app.example.com/accounts/confirm-email/MQ:1vKx2c:Ht5nQe0RbWm4Jy7LzFa3sCkP9dGu/",
    },
    "account/email/email_confirmation_signup": {
        "activate_url": "https://demo.example.com/accounts/confirm-email/Mg:1vKx3d:Qm7pLa2RcXn5Ty8KzWb4sDfH0gJu/",
    },
    "account/email/account_already_exists": {
        "password_reset_url": "https://demo.example.com/accounts/password/reset/",
    },
    "account/email/password_reset_key": {
        "password_reset_url": "https://app.example.com/accounts/password/reset/key/1-czq8vb-5f0e1a9c3d7b2e64/",
    },
    "account/email/password_changed": NOTIFICATION,
    "account/email/password_reset": NOTIFICATION,
    "mfa/email/totp_activated": NOTIFICATION,
    "mfa/email/totp_deactivated": NOTIFICATION,
    "mfa/email/totp_replaced": NOTIFICATION,
    "mfa/email/webauthn_added": NOTIFICATION,
    # A key removed beside the app or another key, which leaves two-factor authentication on.
    "mfa/email/webauthn_removed": {**NOTIFICATION, "second_factors": 1},
    "mfa/email/recovery_codes_generated": NOTIFICATION,
    "mfa/email/too_many_codes": {**NOTIFICATION, "wrong_codes": WRONG_CODES_PER_DAY, "reset_restarts": True},
    # The link to Settings written out: reversing a URL here would read the URLconf this module is
    # imported by.
    "account/email/reminders": reminder_context(REMINDERS, "https://app.example.com/settings/#email-reminders"),
}


@login_not_required
@require_http_methods(["GET", "POST"])
def design(request: HttpRequest) -> HttpResponse:
    """The page, or a press on one of its buttons answered with the message it stands for."""
    if not settings.DEBUG:
        raise Http404

    if request.method == "POST":
        return _answer(request, request.GET.get("outcome", ""))

    emails = emails_drawn(request, EMAILS)

    return render(
        request,
        "wad/design.html",
        {
            "errors": ERRORS,
            "sidebar": _sidebar(),
            "calendar": _calendar(),
            "dashboard_cards": _dashboard_cards(),
            "notifications": _notifications(),
            # The late return and the overdue invoice are new, the rest seen.
            "notifications_unread": {"specimen-return", "specimen-invoice"},
            # A line in each state, more than three invoices overdue, and nothing to do.
            "notification_panels": [_notifications(), _overdue_collapsed(), []],
            "differences": DIFFERENCES,
            "guide": render_markdown(GUIDE, marks_terms=False).html,
            "emails": emails,
            "invitation": next(email for email in emails if email["prefix"] == "account/email/invitation"),
        },
    )


def _answer(request: HttpRequest, outcome: str) -> HttpResponse:
    said = OUTCOMES.get(outcome, OUTCOMES["toast"])
    if outcome == "notice":
        feedback.notice(request, said)
    elif outcome == "refuse":
        return feedback.refuse(request, said, "design")
    else:
        feedback.toast(request, said)

    return HttpResponseRedirect(request.path)


def _nav_section(key: str, label: str, icon: str, *, current: bool = False, reason: str = "") -> NavSection:
    """A section of the sidebar with no list of pages under it, greyed where there is a `reason`."""
    return NavSection(
        key=f"specimen-{key}",
        label=label,
        url="#navigation",
        icon=icon,
        current=current,
        holds_current=False,
        pages=[],
        pages_name="",
        pages_open=False,
        foldable=True,
        reason=reason,
    )


def _nav_list(section: NavSection, pages_name: str, pages: list[NavPage], *, pages_open: bool) -> NavSection:
    """A section of the sidebar given its list of pages, open or folded."""
    section.update(
        holds_current=any(page["current"] for page in pages),
        pages=pages,
        pages_name=pages_name,
        pages_open=pages_open,
    )

    return section


def _nav_page(label: str, note: str = "", *, current: bool = False) -> NavPage:
    return NavPage(label=label, url="#navigation", note=note, current=current)


def _sidebar() -> dict[str, list[NavSection]]:
    """One sidebar drawing every state of an entry: plain, the page you are on (Invoices, a
    section, and Beispiel GmbH, a page in a list, both marked so both looks are seen, where the
    application marks one), an open list holding it (Contracts, which folding shows marked), a
    folded list (Admin, as staff see it at the foot), and a section that cannot be opened (Admin
    again, as staff without two-factor authentication see it, in a foot of its own)."""
    return {
        "sections": [
            _nav_section("dashboard", "Dashboard", "layout-dashboard"),
            _nav_section("invoices", "Invoices", "file-text", current=True),
            _nav_list(
                _nav_section("contracts", "Contracts", "calendar"),
                "active contracts",
                [_nav_page("Beispiel GmbH", "EUR", current=True), _nav_page("Muster AG", "CHF")],
                pages_open=True,
            ),
            _nav_section("buyers", "Buyers", "building"),
            _nav_section("sellers", "Sellers", "user"),
            _nav_section("taxes", "Taxes", "percent"),
        ],
        "foot": [
            _nav_list(
                _nav_section("admin", "Admin", "shield"),
                "admin pages",
                [_nav_page("Accounts"), _nav_page("Contribution bases")],
                pages_open=False,
            ),
            _nav_section("settings", "Settings", "sliders-horizontal"),
        ],
        # The foot again, as staff without two-factor authentication see it: Admin greyed.
        "foot_greyed": [
            _nav_section("admin-greyed", "Admin", "shield", reason=ADMIN_NEEDS_APP),
            _nav_section("settings-greyed", "Settings", "sliders-horizontal"),
        ],
    }


def _calendar() -> dict[str, object]:
    """The specimen month in days and in hours, as a contract's calendar draws each, built by the
    calendar's own functions for a contract never saved, its holidays laid side by side as the
    Compare holidays dialog lists them. Its links lead back to the specimen."""
    year, month = MONTH
    first = datetime.date(year, month, 1)
    today = datetime.date(year, month, TODAY)
    contract = _contract(max_working_days=CAP)
    holidays = (
        [Holiday(date=datetime.date(year, month, day), name=name) for day, name in HOME_HOLIDAYS.items()],
        [
            Holiday(
                date=datetime.date(year, month, day),
                name=name,
                kind=Holiday.Kind.REGIONAL if day in CLIENT_REGIONS else Holiday.Kind.NATIONWIDE,
                regions=CLIENT_REGIONS.get(day, []),
            )
            for day, name in CLIENT_HOLIDAYS.items()
        ],
    )

    time_off = [TimeOff(date=datetime.date(year, month, day), hours=hours) for day, hours in TIME_OFF.items()]
    # The contract ends with the specimen month, so the month after it is outside it.
    after = (first + datetime.timedelta(days=31)).replace(day=1)
    months = [days_month(contract, each, time_off, holidays, today) for each in (first, after)]
    comparison = _holiday_comparison_rows(
        ContractHolidays(*holidays, stale=False), {each.date.isoformat() for each in time_off}
    )

    logged = {
        datetime.date(year, month, day): SHORT_DAYS.get(day, decimal.Decimal(8))
        for day, weekday in calendar.Calendar().itermonthdays2(year, month)
        if day and day < TODAY and weekday < calendar.SATURDAY and day not in HOME_HOLIDAYS
    }
    totals = {each: decimal.Decimal(hours) for each, hours in OTHER_MONTHS.items()}
    totals[month] = sum(logged.values(), decimal.Decimal(0))

    strip = month_strip(contract, totals, year, month)
    for each in strip:
        each["url"] = "#calendar"

    return {
        "home_country": HOME_COUNTRY,
        "client_country": CLIENT_COUNTRY,
        "months": months,
        "summary": days_summary(contract, year, time_off),
        "summary_over": days_summary(_contract(max_working_days=CAP_OVER), year, time_off),
        "comparison": comparison,
        "contract": contract,
        "month": first,
        "weeks": hours_weeks(contract, logged, holidays, first, today),
        # Written by static/js/calendar.js on the calendar, which /design/ does not load.
        "month_total": f"{figure(totals[month])} of {figure(contract.max_hours_per_month)} hours",  # ty: ignore[invalid-argument-type]
        "strip": strip,
    }


def _contract(**fields: object) -> Contract:
    """A contract never saved, from Poland to Germany, running from the specimen year's start to
    the end of the specimen month."""
    year, month = MONTH
    defaults = {
        "name": "Beispiel GmbH",
        "currency": "EUR",
        "rate": decimal.Decimal(650),
        "start_date": datetime.date(year, 1, 1),
        "end_date": datetime.date(year, month, calendar.monthrange(year, month)[1]),
        "max_hours_per_month": 160,
        "working_hours_per_day": 8,
    }
    contract = Contract(**(defaults | fields))
    contract.seller = Seller(name="Sarniecki Software", country="PL")
    contract.buyer = Buyer(name="Beispiel GmbH", country="DE")

    return contract


def _dashboard_cards() -> list[Card]:
    """Two contracts as the dashboard shows them: last month worked and not invoiced, with days off
    left; one with invoicing off, in hours, over its limit this month; and one whose time is not
    tracked."""
    year, month = MONTH
    october = datetime.date(year, month - 1, 1)
    hourly = _contract(name="Muster AG", currency="CHF", unit="hour", invoicing_enabled=False)
    untracked = _contract(name="Exemple SARL", unit="none", rate=None)

    return [
        Card(
            contract=_contract(),
            month=october,
            state="not_started",
            terms=(Term("a day", decimal.Decimal(650), "EUR"),),
            worked=20.5,
            estimate=decimal.Decimal("13325.00"),
            action=Action("Create invoice", reverse("design") + "?outcome=invoice", posts=True),
            foot=Foot(f"Days off left in {year}", "36.5", of=40, bar=91),
        ),
        Card(
            contract=hourly,
            month=october,
            state="calendar",
            terms=(Term("Invoicing off"),),
            worked=168,
            action=Action("Open calendar", "#calendar"),
            foot=Foot(f"Over the limit in {datetime.date(year, month, 1):%B}", "12 hours", over=True, bar=0),
        ),
        Card(
            contract=untracked,
            month=october,
            state="not_started",
            action=Action("Create invoice", reverse("design") + "?outcome=invoice", posts=True),
        ),
    ]


def _notifications() -> list[Notification]:
    """The bell's list with a line in each state: a month due, a return late, an invoice overdue
    from one of two sellers with its Remind buyer, a month not issued and an invoice rejected. Each
    leads back here."""
    year, month = MONTH
    november = datetime.date(year, month, 1)

    return [
        Notification(
            key="specimen-return",
            kind=Kind.RETURN,
            title=f"PIT-28 for {year - 1}",
            url="#notifications",
            due=datetime.date(year, 4, 30),
            late_days=204,
        ),
        Notification(
            key="specimen-month",
            kind=Kind.MONTH,
            title=f"Ryczałt, składki and DRA for {november:%B %Y}",
            url="#notifications",
            due=datetime.date(year, 12, 21),
        ),
        Notification(
            key="specimen-invoice",
            kind=Kind.INVOICE,
            title=f"Invoice {year}{month - 1:02d}-1 overdue",
            url="#notifications",
            due=datetime.date(year, month, 6),
            late_days=14,
            about="Beispiel GmbH",
            seller="Sarniecki Software",
            remind_url="#notifications",
        ),
        Notification(
            key="specimen-rejected",
            kind=Kind.REJECTED,
            title=f"Invoice {year}{month - 1:02d}-2 rejected by KSeF",
            url="#notifications",
            about="Muster AG",
        ),
        Notification(
            key="specimen-unissued",
            kind=Kind.UNISSUED,
            title=f"Invoice for {datetime.date(year, month - 1, 1):%B %Y} not issued",
            url="#notifications",
            about="Beispiel GmbH",
        ),
    ]


def _overdue_collapsed() -> list[Notification]:
    """More than three invoices overdue, which are one line."""
    return [Notification(key="specimen-overdue", kind=Kind.INVOICES, title="5 invoices overdue", url="#notifications")]


def emails_drawn(request: HttpRequest, emails: dict[str, dict[str, object]]) -> list[dict[str, str]]:
    """Emails as they are sent, by their templates' prefix, with what each says: its subject, its text and its
    HTML, rendered by the adapter that sends it. The HTML opens its links in a new window, which the sandboxed frame
    it is drawn in allows none of, so pressing one leaves the email in place."""
    adapter = get_account_adapter(request)
    drawn = []

    for prefix, context in emails.items():
        # With a text and an HTML template, allauth renders the HTML as the one alternative.
        message = cast("EmailMultiAlternatives", adapter.render_mail(prefix, "you@example.com", context))
        html, _ = message.alternatives[0]
        preview = str(html).replace("<head>", '<head>\n<base target="_blank">', 1)
        drawn.append({"prefix": prefix, "subject": str(message.subject), "text": str(message.body), "html": preview})

    return drawn
