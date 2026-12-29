"""The add-ons: Django apps that an instance switches on beside the application (WAD_ADDONS).

An add-on is an app whose config is an `Addon` with `default = True`, without which the instance
does not start (`check_installed`). It imports the application, and the application
never imports it: at each place an add-on adds something, the application goes through the ones
installed (`installed`) and calls the hook for that place. The hooks are not a stable interface: one
is added when an add-on needs it, and changes with it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from django.apps import AppConfig, apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    import datetime
    import threading
    from collections.abc import Callable, Iterable

    from django.contrib.auth.models import User
    from django.core.mail import EmailMessage
    from django.forms import Field
    from django.http import HttpRequest

    from wad import contract_reading, purchase_reading
    from wad.context_processors import NavPage, Section
    from wad.dashboard import DateDue
    from wad.mcp.tools import Tool
    from wad.models import EmailReminders, Invoice, Purchase, Seller
    from wad.notifications import Notification, Reminder


class EmailKind(NamedTuple):
    """A kind of reminder email, as Settings offers it: its checkbox's label, the sentence of the hint
    that says when it is sent, empty for one another kind's says, and why the account can't choose it
    now, which disables its checkbox, empty where it can."""

    label: str
    sent: str
    reason: str = ""


class SettingsCard(NamedTuple):
    """A card on Settings: its template, which also holds the card's dialogs and script, and what the
    template is given, as `card`."""

    template: str
    context: dict[str, object]


class PdfReader[Answer](NamedTuple):
    """What reads a kind of document from a PDF, to fill a form in: the note that the form shows under its
    file field before a file is chosen, and the function that takes the PDF's bytes. A reader without a
    note is given no PDF. A purchase's PDF chosen under another note, such as an older one, is not read, so
    the note changes only when what it says does. The function raises nothing: a read that failed answers
    without a document."""

    note: str
    read: Callable[[bytes], Answer]


class Addon(AppConfig):
    """An add-on, and its hooks, each of which adds nothing until the add-on says otherwise."""

    # Its URL module, served from the root of the site. Empty for an add-on without pages.
    urls: str = ""
    # Its pages for anyone that a search engine may read, by URL name: robots.txt allows them and the sitemap
    # lists them.
    public_pages: tuple[str, ...] = ()
    # The icons it draws beside the application's, by names neither the application nor another add-on has:
    # each the inner markup of its SVG, as `wad/templatetags/icons.py` has them.
    icons: dict[str, str] = {}  # noqa: RUF012 (AppConfig's attributes are plain)
    # The kinds of reminder email it sends, by the key the account's choice is kept under
    # (`EmailReminders.addon_kinds_off`), which neither the application nor another add-on may have.
    email_kinds: dict[str, EmailKind] = {}  # noqa: RUF012 (AppConfig's attributes are plain)
    # What `year_deadlines` adds to list_deadlines, as `catalogue` adds it to that tool's description.
    year_deadlines_described: str = ""
    # The template that says what `export_seller` gives, for the export format page: a list item for each
    # kind of record.
    export_format: str = ""
    # The templates that say the same of `export_user`: a list item for each of its keys, and one for
    # each kind of record under them.
    export_user_keys: str = ""
    export_user_format: str = ""
    # What it adds beside the logo in the footer of a visitor's page.
    footer_note: str = ""
    # Whether it has work for the night (`run_night`, `check_night`).
    runs_at_night: bool = False

    def home(self, app_origin: str) -> str:  # noqa: ARG002
        """The address of the site the instance belongs to, if any, where the logo leads a visitor, and the
        one in the footer everyone. `app_origin` is empty on the application's own pages. On a page the
        add-on builds for another site it is the application's address, which that page's links into the
        application begin with."""
        return ""

    def visitor_links(self, app_origin: str) -> list[tuple[str, str]]:  # noqa: ARG002
        """Its links before Guide in a visitor's header and footer, each a label and an address."""
        return []

    def footer_links(self, app_origin: str) -> list[tuple[str, str]]:  # noqa: ARG002
        """Its links at the end of every page's footer, each a label and an address."""
        return []

    def account_links(self) -> list[tuple[str, str]]:
        """Its links in the account menu, after Settings, each a label and an address."""
        return []

    def signup_fields(self) -> dict[str, Field]:
        """The fields it adds to the sign-up form, by name, which neither the form nor another add-on may
        have. Each is drawn above the button, by its own widget alone, and is checked with the form."""
        return {}

    def signed_up(self, user: User, answers: dict[str, Any]) -> None:
        """Its part of making an account, in the transaction that makes it, so an error here leaves no
        account. `answers` is what the add-ons' fields were sent, checked, by name."""

    def account_deleting(self, user: User) -> None:
        """Its part of deleting an account, in the transaction that deletes it, while what it keeps of the
        account is still there. Work outside the database goes in `transaction.on_commit`."""

    def sections(self, user: User) -> list[Section]:  # noqa: ARG002
        """Its sections of the sidebar, after Taxes."""
        return []

    def tax_pages(self, user: User, current: str | None) -> list[NavPage]:  # noqa: ARG002
        """Its pages under Taxes in the sidebar, `current` the URL name of the page being drawn."""
        return []

    def admin_pages(self, current: str | None) -> list[NavPage]:  # noqa: ARG002
        """Its pages under Admin in the sidebar."""
        return []

    def settings_cards(self, request: HttpRequest) -> list[SettingsCard]:  # noqa: ARG002
        """Its cards on Settings, after the application's. The request is the page's own, whose query can
        choose what a card shows."""
        return []

    def waiting_links(self, user: User) -> list[tuple[str, str]]:  # noqa: ARG002
        """Its buttons beside the dashboard's Waiting for payment, each a label and an address."""
        return []

    def dates_due(self, user: User, today: datetime.date) -> list[DateDue]:  # noqa: ARG002
        """Its dates under Taxes due on the dashboard."""
        return []

    def dated_notifications(self, user: User, today: datetime.date) -> list[Notification]:  # noqa: ARG002
        """Its lines of the bell sorted in among the tax dates."""
        return []

    def notifications(self, user: User, today: datetime.date) -> list[Notification]:  # noqa: ARG002
        """Its lines at the end of the bell."""
        return []

    def email_kinds_for(self, user: User) -> dict[str, EmailKind]:  # noqa: ARG002
        """Those of its kinds of reminder email offered to this account."""
        return self.email_kinds

    def before_reminders(self, stop: threading.Event | None) -> None:
        """Its work before a run of the reminder emails, which they depend on, stopping where `stop` is
        set. The emails go out whether or not it fails."""

    def reminders(
        self,
        user: User,  # noqa: ARG002
        today: datetime.date,  # noqa: ARG002
        choice: EmailReminders,  # noqa: ARG002
        address: str,  # noqa: ARG002
    ) -> list[tuple[str, list[Reminder]]]:
        """Its sections of the reminder email, each a heading and its lines, of the kinds the account
        gets by `choice`, whether or not they were emailed before. Links lead to the instance at
        `address`."""
        return []

    def emails(
        self,
        user: User,  # noqa: ARG002
        today: datetime.date,  # noqa: ARG002
        choice: EmailReminders,  # noqa: ARG002
        address: str,  # noqa: ARG002
    ) -> list[tuple[EmailMessage, list[str]]]:
        """Its emails apart from the reminder email, sent after it, of the kinds the account gets by
        `choice`, each with the keys of what it tells of. The keys are recorded as emailed once it is sent,
        and it leaves out what was emailed before (`notifications.emailed`). Links lead to the instance at
        `address`."""
        return []

    def payment_cleared(self, record: Invoice | Purchase) -> None:
        """Called when an invoice or a purchase is saved without a payment date, whether or not it had
        one."""

    def purchase_reader(self, seller: Seller) -> PdfReader[purchase_reading.Found] | None:  # noqa: ARG002
        """What reads the invoice of a purchase of the seller's where its PDF holds no file, so no XML
        (`wad.purchase_reading`), or None where it reads none for this seller. A read that failed
        answers a `Found` without an invoice. The first add-on that gives a reader is used."""
        return None

    def contract_reader(self, user: User) -> PdfReader[contract_reading.Found] | None:  # noqa: ARG002
        """What reads a contract of the account's from its PDF (`wad.contract_reading`), or None where it
        reads none for this account. A read that failed answers a `Found` without a contract. The first
        add-on that gives a reader is used."""
        return None

    def calendar_events(
        self,
        user: User,  # noqa: ARG002
        base_url: str,  # noqa: ARG002
        today: datetime.date,  # noqa: ARG002
    ) -> list[tuple[datetime.date, list[str]]]:
        """Its events among the tax dates of the calendar feed, each with its day. They have no DTSTAMP,
        which the feed gives every event."""
        return []

    def tools(self) -> tuple[Tool, ...]:
        """Its MCP tools, after the application's own."""
        return ()

    def year_deadlines(self, user: User, seller: Seller, year: int) -> dict[str, object]:  # noqa: ARG002
        """What it adds to the answer of the MCP tool list_deadlines."""
        return {}

    def export_seller(self, seller: Seller) -> dict[str, object]:  # noqa: ARG002
        """What it keeps of a seller, for the export, by keys that neither the application nor another
        add-on gives of one."""
        return {}

    def export_user(self, user: User) -> dict[str, object]:  # noqa: ARG002
        """What it keeps of the account beside its sellers, for the export, by keys that neither the
        application nor another add-on gives."""
        return {}

    def seed(self, user: User, seller: Seller, today: datetime.date) -> None:
        """Its development data for the account and the seller `seed_dev` makes, which the command can run
        for again."""

    def guide_part(self, place: str) -> str:  # noqa: ARG002
        """What it says in the guide at `place`, as Markdown (`guide.source_of`)."""
        return ""

    def run_night(self, stop: threading.Event) -> None:
        """Its work at `daily_run.NIGHT_AT` every night, stopping where `stop` is set."""

    def check_night(self, night: datetime.datetime) -> None:
        """Log at ERROR, which reaches Sentry, that its work of the night that began at `night` was
        not finished."""


def installed() -> list[Addon]:
    """The add-ons this instance runs with, in the order WAD_ADDONS names them."""
    return [config for config in apps.get_app_configs() if isinstance(config, Addon)]


def check_installed() -> None:
    """Refuse to start where an app of WAD_ADDONS is not an add-on: Django falls back to a plain
    config without a word, and the instance would run without the add-on's work. Refuse too where two
    icons have one name, which would fail every page, the error page included."""
    from wad.templatetags import icons

    names = {addon.name for addon in installed()}
    for name in settings.ADDONS:
        if name not in names:
            message = f"WAD_ADDONS names {name}, whose app config is not an add-on (wad.addons.Addon)."
            raise ImproperlyConfigured(message)

    icons.known()


def joined[T](own: dict[str, T], added: Iterable[dict[str, T]]) -> dict[str, T]:
    """The application's own, by name, with what a hook of each add-on adds. Two of one name stop here, as
    one would replace the other without a word."""
    found = dict(own)
    for each in added:
        if taken := found.keys() & each.keys():
            message = f"An add-on adds what is there already: {', '.join(sorted(taken))}."
            raise ImproperlyConfigured(message)

        found.update(each)

    return found


def email_kinds_for(user: User) -> dict[str, EmailKind]:
    """The add-ons' kinds of reminder email offered to this account, by their keys."""
    return joined({}, (addon.email_kinds_for(user) for addon in installed()))


def purchase_reader(seller: Seller) -> PdfReader[purchase_reading.Found] | None:
    """The reader of the first add-on that gives one for a purchase of the seller's."""
    return next(filter(None, (addon.purchase_reader(seller) for addon in installed())), None)
