from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from django.conf import settings
from django.urls import reverse

from wad import addons
from wad.accounts import has_admin_access, ready_for_admin
from wad.calendar_utils import today_in_poland
from wad.mail import mail_available
from wad.models import Contract, has_taxed_seller

if TYPE_CHECKING:
    from uuid import UUID

    from django.http import HttpRequest


class NavPage(TypedDict):
    """A page listed under a section of the sidebar, such as a running contract."""

    label: str
    url: str
    # Beside the name, in a smaller grey: "Invoicing off" for a contract that doesn't invoice.
    note: str
    current: bool


class NavSection(TypedDict):
    key: str
    label: str
    url: str
    # The Lucide icon drawn before the label (wad/templatetags/icons.py).
    icon: str
    # The page you are on is this section's own, or one of the pages listed under it.
    current: bool
    holds_current: bool
    pages: list[NavPage]
    # What the button that folds the list away calls the pages in it.
    pages_name: str
    pages_open: bool
    # Whether the list can be folded away: not while it shows the page you are on under a section
    # with no page of its own (`Section.own_page`), which would leave the section marked alone.
    foldable: bool
    # Why the section cannot be opened, drawn greyed with this under its label; empty for one that can.
    reason: str


@dataclass(frozen=True)
class Section:
    """What a section of the sidebar is, whoever is looking at it."""

    key: str
    label: str
    url_name: str
    icon: str
    # The URL names it covers, so a page nested under a section keeps that section marked.
    url_names: frozenset[str]
    pages_name: str = ""
    # False for a section with no page of its own, whose link is the first page listed under it
    # (Admin's Accounts). Its list then shows, and cannot be folded, whenever you are on one of its
    # pages, so the section is never marked with the page it holds out of sight.
    own_page: bool = True


# A new account's Dashboard leads to setting up (`setup`).
DASHBOARD = Section("dashboard", "Dashboard", "index", "layout-dashboard", frozenset({"index", "setup"}))
# Every invoice's page is under Invoices, wherever it was opened from.
INVOICES = Section(
    "invoices",
    "Invoices",
    "invoices",
    "file-text",
    frozenset({"invoices", "invoice_detail", "invoice_edit", "invoice_correct", "correction_edit"}),
)
CONTRACTS = Section(
    "contracts",
    "Contracts",
    "contract_list",
    "calendar",
    frozenset(
        {
            "contract_list",
            "contract_create",
            "contract_settings",
            "calendar",
            "invoice_list",
        }
    ),
    "active contracts",
)
BUYERS = Section("buyers", "Buyers", "buyer_list", "building", frozenset({"buyer_list", "buyer_create", "buyer_edit"}))
SELLERS = Section(
    "sellers", "Sellers", "seller_list", "user", frozenset({"seller_list", "seller_create", "seller_edit"})
)
TAXES = Section(
    "taxes",
    "Taxes",
    "taxes",
    "percent",
    frozenset(
        {
            "taxes",
            "obligations",
            "month",
            "ewidencja",
            "register_entry_create",
            "register_entry_edit",
            "filing_list",
            "tax_return_list",
            "vat_ue_list",
            "vat_ue_month",
            "vat_list",
            "vat_month",
            "purchase_list",
            "purchase_create",
            "purchase_edit",
        }
    ),
    "tax pages",
)
# Settings covers what it opens about logging in: allauth's pages for the password and for
# two-factor authentication, and the password or code asked for again on the way to them.
SETTINGS = Section(
    "settings",
    "Settings",
    "settings",
    "sliders-horizontal",
    frozenset(
        {
            "settings",
            "api_token_create",
            "account_change_password",
            "mfa_activate_totp",
            "mfa_replace_totp",
            "mfa_deactivate_totp",
            "mfa_add_webauthn",
            "mfa_edit_webauthn",
            "mfa_remove_webauthn",
            "mfa_view_recovery_codes",
            "mfa_generate_recovery_codes",
            "account_reauthenticate",
            "mfa_reauthenticate",
            "mfa_reauthenticate_webauthn",
        }
    ),
)
# Every component in every state, served only in development (wad/design.py), so listed only there.
DESIGN = Section("design", "Design", "design", "palette", frozenset({"design"}))
BASES_PAGES = frozenset({"bases", "contribution_bases"})
# Accounts, also as the invitation actions answer it to show a link whose email was not sent.
ACCOUNTS_PAGES = frozenset({"admin_accounts", "admin_invite", "admin_invitation_resend"})
# What runs the instance rather than one account, for staff only, at the foot above Settings. It
# has no page of its own: its link is Accounts, the first of the pages listed under it. Greyed,
# with this under it, for staff without two-factor authentication (`accounts.ready_for_admin`).
ADMIN = Section("admin", "Admin", "admin_accounts", "shield", ACCOUNTS_PAGES, "admin pages", own_page=False)
ADMIN_NEEDS_APP = "Requires two-factor authentication."

# The pages of one contract, which the contract's entry in the sidebar marks as the page you are
# on. Each names the contract by its pk in the URL.
ONE_CONTRACT_PAGES = frozenset({"calendar", "contract_settings", "invoice_list"})

# Whether a folding list in the sidebar was last left open, kept in a cookie the shell's script
# writes, so the page arrives drawn as it was left.
PAGES_OPEN_COOKIE = "wad-nav-{key}"


def feature_flags(request: HttpRequest) -> dict[str, bool]:  # noqa: ARG001
    """Expose feature flags to all templates.

    `demo` is whether this instance is the demo (WAD_DEMO), whose pages say what holds there,
    `open_signup` whether anyone may sign up (WAD_OPEN_SIGNUP), `email_limit` whether accounts
    have a daily email limit (WAD_EMAILS_PER_DAY) and `mail_available` whether the instance's
    emails reach anybody (`mail.mail_available`).
    """
    return {
        "demo": settings.DEMO,
        "open_signup": settings.OPEN_SIGNUP,
        "email_limit": settings.EMAILS_PER_DAY is not None,
        "mail_available": mail_available(),
    }


def admin(request: HttpRequest) -> dict[str, bool]:
    """Whether the Admin section, and entering the contribution bases, are open to this account
    (`has_admin_access`)."""
    return {"admin_access": has_admin_access(request)}


def _section(
    request: HttpRequest, section: Section, pages: list[NavPage] | None = None, *, reason: str = ""
) -> NavSection:
    current = request.resolver_match.url_name if request.resolver_match else None
    pages = pages or []
    holds_current = any(page["current"] for page in pages)
    held_open = holds_current and not section.own_page

    return NavSection(
        key=section.key,
        label=section.label,
        url=reverse(section.url_name),
        icon=section.icon,
        current=current in section.url_names and not holds_current,
        holds_current=holds_current,
        pages=pages,
        pages_name=section.pages_name,
        pages_open=held_open or request.COOKIES.get(PAGES_OPEN_COOKIE.format(key=section.key)) == "open",
        foldable=not held_open,
        reason=reason,
    )


def _shown_contract(request: HttpRequest) -> UUID | None:
    """The contract the page is about, where it is about one."""
    match = request.resolver_match
    if match is None:
        return None
    if match.url_name in ONE_CONTRACT_PAGES:
        return match.kwargs["pk"]

    return None


def _running_contracts(request: HttpRequest) -> list[NavPage]:
    """The contracts running today, each leading to its calendar."""
    shown = _shown_contract(request)
    today = today_in_poland()
    contracts = Contract.objects.filter(user=request.user, start_date__lte=today, end_date__gte=today).order_by("name")

    return [
        NavPage(
            label=contract.name,
            url=reverse("calendar", kwargs={"pk": contract.pk}),
            note="" if contract.invoicing_enabled else "Invoicing off",
            current=contract.pk == shown,
        )
        for contract in contracts
    ]


def navigation(request: HttpRequest) -> dict[str, list[NavSection]]:
    """Build the sidebar's sections for a logged-in user: the main ones, those at the bottom of
    their list, and those at its foot under a rule.

    A visitor who is not logged in reaches only the public pages, which are drawn without the
    sidebar, so they get no sections.
    """
    if not request.user.is_authenticated:
        return {"nav_sections": [], "nav_bottom": [], "nav_foot": []}

    current = request.resolver_match.url_name if request.resolver_match else None
    staff = request.user.is_staff  # ty: ignore[missing-attribute]
    admin_open = staff and ready_for_admin(request.user)  # ty: ignore[invalid-argument-type]
    sections = [
        _section(request, DASHBOARD),
        _section(request, INVOICES),
        _section(request, CONTRACTS, _running_contracts(request)),
        _section(request, BUYERS),
        _section(request, SELLERS),
    ]
    bases = NavPage(label="Contribution bases", url=reverse("bases"), note="", current=current in BASES_PAGES)

    # A ryczałt year is a Polish taxpayer's, so Taxes goes to a user who keeps one's taxes here -
    # an account whose sellers are all established elsewhere, or have taxes switched off, has no
    # ewidencja to keep here, and the section would lead nowhere it could act on. The announced
    # bases are national and apply to every taxpayer on the instance: a page under Taxes for every
    # account with Taxes, and under Admin instead for staff who can open it, so it is listed once
    # either way. The add-ons' pages follow it.
    if has_taxed_seller(request.user):
        tax_pages = [] if admin_open else [bases]
        for addon in addons.installed():
            tax_pages += addon.tax_pages(request.user, current)  # ty: ignore[invalid-argument-type]
        sections.append(_section(request, TAXES, tax_pages))
    for addon in addons.installed():
        sections += [_section(request, section) for section in addon.sections(request.user)]  # ty: ignore[invalid-argument-type]

    foot = []
    if admin_open:
        accounts = NavPage(label="Accounts", url=reverse("admin_accounts"), note="", current=current in ACCOUNTS_PAGES)
        of_addons = [page for addon in addons.installed() for page in addon.admin_pages(current)]
        foot.append(_section(request, ADMIN, [accounts, bases, *of_addons]))
    elif staff:
        foot.append(_section(request, ADMIN, reason=ADMIN_NEEDS_APP))
    foot.append(_section(request, SETTINGS))

    return {
        "nav_sections": sections,
        "nav_bottom": [_section(request, DESIGN)] if settings.DEBUG else [],
        "nav_foot": foot,
    }
