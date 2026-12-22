"""The reminder emails (wad.notifications.send_reminders, `manage.py send_reminders`): each account
emailed once a run at most, about a tax date in its days before it and an invoice in its days after
its due date, each line once; and the Settings card that turns each kind off.

Every test names its day, and the dates are the real ones: November 2026's transfers and DRA fall
due on 21 December 2026, the 20th being a Sunday, so its line is emailed from 16 December.
"""

from __future__ import annotations

import datetime
import decimal
import fcntl
import os
import smtplib
import threading
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends import locmem
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from wad import accounts, addons, notifications
from wad.addons import Addon, EmailKind
from wad.models import POLAND, EmailReminders, Invoice, NotificationState, Seller, TaxPayment
from wad.tests.emails import addresses_of, html_of, words_of
from wad.tests.factories import make_contract
from wad.tests.test_notifications import (
    DECEMBER,
    NOVEMBER,
    NOVEMBER_DUE,
    NOVEMBER_LISTED,
    OCTOBER,
    NotificationsTestCase,
)

if TYPE_CHECKING:
    from django.core.mail import EmailMessage

D = decimal.Decimal
DAY = datetime.timedelta(days=1)

OWNER = "owner@example.com"
STRANGER = "stranger@example.com"
HOST = "https://wad.example.com"
SETTINGS_LINK = f"{HOST}/settings/#email-reminders"

# November's line in the body, the same in the subject without its month, and the day after its
# window an invoice due then is emailed on.
NOVEMBER_LINE = "Ryczałt, składki and DRA for November 2026 due 21 December 2026"
NOVEMBER_SUBJECT = "Ryczałt, składki and DRA due 21 December 2026"
INVOICE_DUE = datetime.date(2026, 11, 30)

# The lock file as the application names it, before each test points it at one of its own.
LOCK_PATH = notifications.lock_path

SENDS = "django.core.mail.backends.locmem.EmailBackend.send_messages"


@pytest.fixture(autouse=True)
def _lock_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold each test's runs to a lock file of its own: `make test` runs the suite in several
    processes at once, which would otherwise find each other's lock held."""
    monkeypatch.setattr(notifications, "lock_path", lambda: tmp_path / "send_reminders.lock")


@override_settings(CANONICAL_HOST="wad.example.com")
class RemindersTestCase(NotificationsTestCase):
    """The bell's account, in business from November 2026, with a login address, and Poland's
    holidays known to be none."""

    def setUp(self) -> None:
        super().setUp()

        self.user.email = OWNER
        self.user.save()
        for year in range(2025, 2030):
            self.publisher.add_country_year(POLAND, year)

    def _run(self, today: datetime.date, stop: threading.Event | None = None) -> notifications.Run:
        return notifications.send_reminders(today, stop)

    def _sent(self) -> EmailMessage:
        (message,) = mail.outbox

        return message

    def _emailed(self, user: User | None = None) -> set[str]:
        return set(
            NotificationState.objects.filter(user=user or self.user, emailed_at__isnull=False).values_list(
                "key", flat=True
            )
        )

    def _overdue(self, number: int, due: datetime.date) -> Invoice:
        """An October invoice of a contract of its own, 20 days at 1000.00 CHF, unpaid and due on `due`."""
        contract = make_contract(
            self.user,
            name=f"Contract {number}",
            seller=self.seller,
            buyer=self.buyer,
            max_working_days=216,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 10, 31),
            rate=D("1000.00"),
            currency="CHF",
        )

        return self._issued(OCTOBER, contract=contract, due_date=due, number=f"202610-{number}")

    def _stranger(self) -> User:
        """Another account, in business from November 2026, so its November is due with the owner's."""
        stranger = User.objects.create_user(username="stranger", email=STRANGER)
        self._seller("Bravo Software", started=NOVEMBER, user=stranger)

        return stranger


class TaxDateTests(RemindersTestCase):
    def test_a_month_is_emailed_from_the_first_day_of_its_window_with_its_amounts(self) -> None:
        """Not the day before. The line names the date in full, says what the DRA and each transfer
        come to as the calendar feed does, and leads to the month's page. The subject names the
        date without the month, which the body names."""
        assert self._run(NOVEMBER_LISTED - DAY).sent == 0
        assert mail.outbox == []

        run = self._run(NOVEMBER_LISTED)

        assert (run.sent, run.skipped, run.stopped) == (1, 0, "")
        message = self._sent()
        page = reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": 11})
        assert message.to == [OWNER]
        assert message.subject == NOVEMBER_SUBJECT
        assert message.body == (
            f"{NOVEMBER_LINE}\n"
            "DRA to file in eZUS. To pay: składki 2286.64 PLN. No ryczałt to pay.\n"
            f"{HOST}{page}\n"
            "\n"
            "Turn these emails off in Settings.\n"
            f"{SETTINGS_LINK}"
        )
        assert self._emailed() == {self._month_key(NOVEMBER, "soon")}

    def test_a_line_is_emailed_once(self) -> None:
        """Neither again the same day nor on the next day of its window."""
        self._run(NOVEMBER_LISTED)
        mail.outbox.clear()

        assert self._run(NOVEMBER_LISTED).sent == 0
        assert self._run(NOVEMBER_LISTED + DAY).sent == 0
        assert mail.outbox == []

    def test_a_tax_date_is_emailed_up_to_its_date_and_never_once_it_is_late(self) -> None:
        """A month never emailed in its window (the emails were off) is emailed on its date, and
        not the day after, when the bell shows it late."""
        assert self._run(NOVEMBER_DUE + DAY).sent == 0
        assert self._run(NOVEMBER_DUE).sent == 1

    def test_a_month_settled_is_not_emailed(self) -> None:
        self._settle(NOVEMBER)

        assert self._run(NOVEMBER_LISTED).sent == 0

    def test_the_pit_28_is_emailed_with_what_it_comes_to(self) -> None:
        """2025's return, five days before 30 April 2026. Its months, all late, are not emailed."""
        self.seller.business_started_on = datetime.date(2025, 1, 1)
        self.seller.save()

        self._run(datetime.date(2026, 4, 25))

        message = self._sent()
        page = reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2025})
        assert message.subject == "PIT-28 for 2025 due 30 April 2026"
        assert message.body.startswith(f"PIT-28 for 2025 due 30 April 2026\nNothing to pay.\n{HOST}{page}\n\n")

    def test_a_pit_28_for_an_overpaid_year_says_what_comes_back(self) -> None:
        """More ryczałt paid for 2025 than the year came to: the return is a refund, said in words
        rather than as a negative amount."""
        self.seller.business_started_on = datetime.date(2025, 1, 1)
        self.seller.save()
        TaxPayment.objects.create(
            seller=self.seller, covers=datetime.date(2025, 3, 1), paid_on=datetime.date(2025, 4, 20), amount=D("310.00")
        )

        self._run(datetime.date(2026, 4, 25))

        assert self._sent().body.startswith("PIT-28 for 2025 due 30 April 2026\nRefund of 310.00 PLN.\n")

    def test_the_re_registration_is_emailed_on_the_day_of_the_change(self) -> None:
        """Ulga na start from January 2026: full contributions from 1 July, ZWUA and ZUA due 8 July.
        Nothing to pay, so under the line why they are filed and where, then its link."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()

        assert self._run(datetime.date(2026, 6, 30)).sent == 0

        self._run(datetime.date(2026, 7, 1))

        page = reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026})
        assert self._sent().body.startswith(
            "ZUS ZWUA and ZUS ZUA due 8 July 2026\n"
            "Ulga na start ended on 30 June 2026. To file in eZUS. "
            "If the ZUS ZWUA deregistered insured family members, register them again on ZUS ZCNA.\n"
            f"{HOST}{page}\n\n"
        )

    def test_the_re_registration_as_a_job_starts_says_the_insurance_changed(self) -> None:
        """No relief ended. While the job lasts the form is ZUS ZZA, for the składka zdrowotna alone."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = datetime.date(2026, 7, 1)
        self.seller.save()

        self._run(datetime.date(2026, 7, 1))

        assert self._sent().body.startswith(
            "ZUS ZWUA and ZUS ZZA due 8 July 2026\nYour ZUS insurance changed on 1 July 2026. To file in eZUS. "
            "If the ZUS ZWUA deregistered insured family members, register them again on ZUS ZCNA.\n"
        )

    def test_the_re_registration_names_the_relief_that_ended(self) -> None:
        """Ulga na start from January 2024 and then preferencyjne składki for 24 months, so full
        contributions from 1 July 2026, ZWUA and ZUA due 8 July."""
        self.seller.business_started_on = datetime.date(2024, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.preferential_contributions = True
        self.seller.save()

        self._run(datetime.date(2026, 7, 1))

        assert self._sent().body.startswith(
            "ZUS ZWUA and ZUS ZUA due 8 July 2026\nPreferencyjne składki ended on 30 June 2026. To file in eZUS. "
        )

    def test_the_registration_after_a_suspension_says_when_the_business_resumed(self) -> None:
        """Ulga na start from January 2026 ended while suspended, so ZUS, which took the seller off
        itself, has only the ZUS ZUA to be sent, and nothing to be told of the family."""
        self.seller.business_started_on = datetime.date(2026, 1, 1)
        self.seller.ulga_na_start = True
        self.seller.save()
        self.seller.suspensions.create(suspended_on=datetime.date(2026, 6, 1), resumed_on=datetime.date(2026, 9, 1))

        self._run(datetime.date(2026, 9, 1))

        page = reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026})
        assert self._sent().body.startswith(
            "ZUS ZUA due 8 September 2026\n"
            "Your business resumed on 1 September 2026. To file in eZUS.\n"
            f"{HOST}{page}\n\n"
        )

    def test_the_seller_is_named_where_the_account_keeps_taxes_for_several(self) -> None:
        """First in each line, so two sellers' lines for the same month read apart, and in the
        subject, which is the first line's."""
        self._seller("Bravo Software", started=NOVEMBER, nip="7010012345")

        self._run(NOVEMBER_LISTED)

        lines = self._sent().body.splitlines()
        assert lines[lines.index(f"Sarniecki Software: {NOVEMBER_LINE}") + 1].startswith("DRA to file in eZUS.")
        assert lines[lines.index(f"Bravo Software: {NOVEMBER_LINE}") + 1].startswith("DRA to file in eZUS.")
        assert self._sent().subject == f"Bravo Software: {NOVEMBER_SUBJECT}, and 1 more reminder"


class BasesTests(RemindersTestCase):
    """A staff account, told of 2027's social bases not entered from 1 December 2026, when it has
    nothing else due."""

    def setUp(self) -> None:
        super().setUp()

        self.user.is_staff = True
        self.user.save()

    def test_bases_not_entered_are_emailed_once_leading_to_their_page(self) -> None:
        assert self._run(DECEMBER).sent == 1

        message = self._sent()
        page = reverse("contribution_bases", kwargs={"year": 2027})
        assert message.subject == "2027 składki społeczne bases not entered"
        assert message.body.startswith(f"2027 składki społeczne bases not entered\n{HOST}{page}\n\n")
        assert self._emailed() == {"bases:social:2027"}

        mail.outbox.clear()
        assert self._run(DECEMBER + DAY).sent == 0

    def test_a_run_missed_on_the_first_day_sends_them_on_the_next(self) -> None:
        assert self._run(DECEMBER + DAY).sent == 1
        assert self._emailed() == {"bases:social:2027"}

    def test_they_go_with_the_tax_dates(self) -> None:
        EmailReminders.objects.create(user=self.user, tax_dates=False)

        assert self._run(DECEMBER).sent == 0


class InvoiceTests(RemindersTestCase):
    """The seller keeps no taxes here, so an email holds nothing but invoices."""

    def setUp(self) -> None:
        super().setUp()

        self.seller.taxes_enabled = False
        self.seller.save()

    def test_an_overdue_invoice_is_emailed_the_day_after_its_due_date(self) -> None:
        """Naming its buyer, what it is owed and since when, and leading to the invoice."""
        record = self._overdue(1, INVOICE_DUE)

        assert self._run(INVOICE_DUE).sent == 0
        self._run(INVOICE_DUE + DAY)

        message = self._sent()
        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert message.subject == "Invoice 202610-1 to Example AG overdue"
        assert message.body.startswith(
            f"Invoice 202610-1 to Example AG overdue\n20000.00 CHF, due 30 November 2026.\n{HOST}{page}\n\n"
        )
        assert self._emailed() == {f"invoice:{record.pk}:late"}

    def test_it_is_emailed_up_to_five_days_after_its_due_date_and_not_after(self) -> None:
        """An invoice never emailed in those days (the emails were off) is not emailed on the sixth."""
        self._overdue(1, INVOICE_DUE)

        assert self._run(INVOICE_DUE + 6 * DAY).sent == 0
        assert self._run(INVOICE_DUE + 5 * DAY).sent == 1

    def test_a_paid_invoice_is_not_emailed(self) -> None:
        record = self._overdue(1, INVOICE_DUE)
        Invoice.objects.filter(pk=record.pk).update(paid_on=INVOICE_DUE)

        assert self._run(INVOICE_DUE + DAY).sent == 0

    def test_each_invoice_has_a_line_where_the_bell_has_one_for_several(self) -> None:
        """Four overdue: one line in the bell, four in the email, the longest overdue first."""
        for number in range(1, 5):
            self._overdue(number, INVOICE_DUE - number * DAY)

        self._run(INVOICE_DUE + DAY)

        overdue = {notifications.Kind.INVOICE, notifications.Kind.INVOICES}
        assert [line.kind for line in self._current(INVOICE_DUE + DAY) if line.kind in overdue] == [
            notifications.Kind.INVOICES
        ]
        headlines = [line for line in self._sent().body.splitlines() if line.startswith("Invoice ")]
        assert headlines == [f"Invoice 202610-{number} to Example AG overdue" for number in (4, 3, 2, 1)]
        assert self._sent().subject == "Invoice 202610-4 to Example AG overdue, and 3 more reminders"

    def test_an_invoice_not_issued_or_rejected_is_never_emailed(self) -> None:
        """Both in the bell on 1 December: November's invoice not issued, and October's rejected."""
        self._issued(OCTOBER, state=Invoice.State.REJECTED)
        today = datetime.date(2026, 12, 1)

        kinds = {line.kind for line in self._current(today)}
        assert kinds == {notifications.Kind.UNISSUED, notifications.Kind.REJECTED}
        assert self._run(today).sent == 0

    def test_the_seller_is_named_where_several_invoice(self) -> None:
        self._seller("Bravo Software", started=NOVEMBER, nip="7010012345", taxes_enabled=False)
        self._overdue(1, INVOICE_DUE)

        self._run(INVOICE_DUE + DAY)

        assert self._sent().body.startswith(
            "Sarniecki Software: Invoice 202610-1 to Example AG overdue\n20000.00 CHF, due 30 November 2026.\n"
        )


class EmailTests(RemindersTestCase):
    def test_one_email_lists_everything_under_a_heading_for_each_kind(self) -> None:
        """A month in its window and an invoice the day after its due date: one email, taxes first."""
        self._overdue(1, NOVEMBER_LISTED - DAY)

        self._run(NOVEMBER_LISTED)

        message = self._sent()
        assert message.subject == f"{NOVEMBER_SUBJECT}, and 1 more reminder"
        lines = message.body.splitlines()
        assert lines[0] == "Taxes"
        assert lines[2] == NOVEMBER_LINE
        assert lines[lines.index("Invoices") + 2] == "Invoice 202610-1 to Example AG overdue"

    def test_it_is_marked_as_sent_by_a_machine_and_unsubscribes_in_settings(self) -> None:
        """Auto-Submitted, so no out-of-office reply comes back, and List-Unsubscribe leading to the
        checkboxes, both on the instance's own host, as every link in it is."""
        self._run(NOVEMBER_LISTED)

        message = self._sent()
        assert message.extra_headers == {"Auto-Submitted": "auto-generated", "List-Unsubscribe": f"<{SETTINGS_LINK}>"}
        assert message.from_email == accounts.sender()
        links = [line for line in message.body.splitlines() if line.startswith("http")]
        assert links
        assert all(link.startswith(f"{HOST}/") for link in links)

    def test_the_html_links_each_line_and_says_what_the_text_says(self) -> None:
        """The email as sent, under test_account_emails.py's checks of a list: each address the text
        writes out is linked in the HTML, in order, and the words are the same."""
        self._overdue(1, NOVEMBER_LISTED - DAY)
        self._run(NOVEMBER_LISTED)

        message = self._sent()
        lines = message.body.splitlines()
        written = [line for line in lines if line.startswith("https://")]
        said = "\n".join(line for line in lines if not line.startswith("https://"))
        assert addresses_of(html_of(message)) == written
        assert words_of(html_of(message)) == " ".join(f"Work Another Day {said}".split())

    def test_an_account_with_nothing_due_is_sent_nothing(self) -> None:
        assert self._run(NOVEMBER_LISTED - DAY) == notifications.Run()
        assert mail.outbox == []

    def test_each_account_is_sent_its_own_records_alone(self) -> None:
        stranger = self._stranger()
        self._overdue(1, NOVEMBER_LISTED - DAY)

        run = self._run(NOVEMBER_LISTED)

        assert run.sent == 2
        theirs = next(message for message in mail.outbox if message.to == [STRANGER])
        assert theirs.subject == NOVEMBER_SUBJECT
        assert "Invoices" not in theirs.body
        assert self._emailed(stranger) == {f"month:{Seller.objects.get(user=stranger).pk}:2026-11:soon"}


class ChoiceTests(RemindersTestCase):
    """The two checkboxes in Settings. A month in its window and an invoice the day after its due
    date are both due."""

    def setUp(self) -> None:
        super().setUp()

        self._overdue(1, NOVEMBER_LISTED - DAY)

    def _sections(self) -> list[str]:
        return [line for line in self._sent().body.splitlines() if line in {"Taxes", "Invoices"}]

    def test_an_account_with_no_choice_saved_gets_both(self) -> None:
        self._run(NOVEMBER_LISTED)

        assert self._sections() == ["Taxes", "Invoices"]

    def test_tax_dates_off_stops_only_the_tax_dates(self) -> None:
        EmailReminders.objects.create(user=self.user, tax_dates=False)

        self._run(NOVEMBER_LISTED)

        assert self._sent().subject == "Invoice 202610-1 to Example AG overdue"
        assert self._emailed()
        assert all(key.startswith("invoice:") for key in self._emailed())

    def test_overdue_invoices_off_stops_only_the_invoices(self) -> None:
        EmailReminders.objects.create(user=self.user, overdue_invoices=False)

        self._run(NOVEMBER_LISTED)

        assert self._sent().subject == NOVEMBER_SUBJECT
        assert self._emailed() == {self._month_key(NOVEMBER, "soon")}

    def test_both_off_sends_nothing(self) -> None:
        EmailReminders.objects.create(user=self.user, tax_dates=False, overdue_invoices=False)

        assert self._run(NOVEMBER_LISTED).sent == 0


class RunTests(RemindersTestCase):
    def test_poland_s_holidays_are_refreshed_for_this_year_and_the_next(self) -> None:
        self._run(NOVEMBER_LISTED)

        asked = {request.url.path for request in self.publisher.requests if request.url.host == "date.nager.at"}
        assert asked == {"/api/v3/PublicHolidays/2026/PL", "/api/v3/PublicHolidays/2027/PL"}

    def test_a_holiday_refresh_that_fails_still_sends(self) -> None:
        """Nager.Date not answering for 2027: the stored days stand, and the email goes."""
        self.publisher._holidays.pop((POLAND, 2027))

        with self.assertLogs("wad.services", "WARNING"):
            assert self._run(NOVEMBER_LISTED).sent == 1

    @override_settings(DEMO=True)
    def test_the_demo_is_refused(self) -> None:
        with self.assertLogs("wad.notifications", "WARNING") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert run == notifications.Run(stopped="Not sent on the demo.")
        assert logged.output == ["WARNING:wad.notifications:Reminders not sent: this is the demo"]
        assert mail.outbox == []
        assert self.publisher.requests == []

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_no_mail_server_is_refused_without_an_error_logged(self) -> None:
        """An instance can run without one, so the daily run has nothing to report."""
        with self.assertLogs("wad.notifications", "INFO") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert run.stopped == "Not sent: no mail server is configured."
        assert logged.output == ["INFO:wad.notifications:Reminders not sent: no mail server is configured"]
        assert mail.outbox == []

    @override_settings(MAIL_CONFIGURED=False, MAIL_HALF_SET=True, DEBUG=False)
    def test_a_mail_server_half_set_is_refused_with_an_error_logged(self) -> None:
        with self.assertLogs("wad.notifications", "ERROR") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert run.stopped == "Not sent: the mail server's settings are incomplete."
        assert logged.output == [
            "ERROR:wad.notifications:Reminders not sent: the mail server's settings are incomplete"
        ]
        assert mail.outbox == []

    @override_settings(CANONICAL_HOST="")
    def test_no_host_to_link_to_is_refused(self) -> None:
        with pytest.raises(ImproperlyConfigured, match="WAD_CANONICAL_HOST must be set"):
            self._run(NOVEMBER_LISTED)

    def test_a_run_while_another_holds_the_lock_sends_nothing(self) -> None:
        """Held by a descriptor of the test's own, as another run's would be, in this process or another."""
        with _Held(notifications.lock_path()), self.assertLogs("wad.notifications", "WARNING") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert run == notifications.Run(stopped="Not sent: another run is going.")
        assert logged.output == ["WARNING:wad.notifications:Reminders not sent: another run is going"]
        assert mail.outbox == []

        assert self._run(NOVEMBER_LISTED).sent == 1

    def test_a_lock_file_the_run_cannot_write_to_still_locks(self) -> None:
        """Left by a run as another user: opened for reading, it locks all the same."""
        path = notifications.lock_path()
        path.touch(mode=0o444)

        assert self._run(NOVEMBER_LISTED).sent == 1
        with _Held(notifications.lock_path()), self.assertLogs("wad.notifications", "WARNING"):
            assert self._run(NOVEMBER_LISTED).stopped == "Not sent: another run is going."

    def test_an_account_whose_reminders_cannot_be_worked_out_is_skipped(self) -> None:
        """Logged by its id and the error's type, and the next account is still emailed."""
        stranger = self._stranger()
        worked_out = notifications.reminders

        def failing_for_the_owner(user: User, *args: object) -> notifications.Reminders:
            if user == self.user:
                raise ValueError(OWNER)
            return worked_out(user, *args)  # ty: ignore[invalid-argument-type]

        with (
            mock.patch.object(notifications, "reminders", failing_for_the_owner),
            self.assertLogs("wad.notifications", "ERROR") as logged,
        ):
            run = self._run(NOVEMBER_LISTED)

        assert (run.sent, run.skipped, run.failed) == (1, 1, True)
        assert logged.output == [
            f"ERROR:wad.notifications:Reminders for account {self.user.pk} not worked out: ValueError"
        ]
        assert [message.to for message in mail.outbox] == [[STRANGER]]
        assert self._emailed(stranger)

    def test_a_refused_message_is_logged_not_recorded_and_sent_at_the_next_run(self) -> None:
        """The others are still emailed. Logged by the account's id and the error's type, never the
        address, which the refusal's text names."""
        self._stranger()
        sent = locmem.EmailBackend.send_messages
        refusal = smtplib.SMTPRecipientsRefused({OWNER: (550, b"5.1.1 no such user")})

        def refusing_the_owner(backend: locmem.EmailBackend, messages: list) -> int:
            if messages[0].to == [OWNER]:
                raise refusal
            return sent(backend, messages)

        with mock.patch(SENDS, refusing_the_owner), self.assertLogs("wad.notifications", "ERROR") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert (run.sent, run.skipped) == (1, 1)
        assert logged.output == [
            f"ERROR:wad.notifications:Reminders for account {self.user.pk} refused: SMTPRecipientsRefused"
        ]
        assert [message.to for message in mail.outbox] == [[STRANGER]]
        assert self._emailed() == set()

        mail.outbox.clear()
        assert self._run(NOVEMBER_LISTED + DAY).sent == 1
        assert self._sent().to == [OWNER]

    def test_a_message_rejected_for_its_content_is_skipped_too(self) -> None:
        self._stranger()
        sent = locmem.EmailBackend.send_messages

        def rejecting_the_owner(backend: locmem.EmailBackend, messages: list) -> int:
            if messages[0].to == [OWNER]:
                raise smtplib.SMTPDataError(554, b"5.7.1 rejected by policy")
            return sent(backend, messages)

        with mock.patch(SENDS, rejecting_the_owner), self.assertLogs("wad.notifications", "ERROR") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert (run.sent, run.skipped, run.stopped) == (1, 1, "")
        assert logged.output == [f"ERROR:wad.notifications:Reminders for account {self.user.pk} refused: SMTPDataError"]

    def test_a_mail_server_that_cannot_be_reached_stops_the_run(self) -> None:
        """At the first account, which is not recorded: every message after it would fail the same way."""
        self._stranger()

        with (
            mock.patch(SENDS, side_effect=ConnectionRefusedError(111, f"Connection refused for {OWNER}")),
            self.assertLogs("wad.notifications", "ERROR") as logged,
        ):
            run = self._run(NOVEMBER_LISTED)

        assert run == notifications.Run(stopped="Stopped: a message could not be sent.")
        assert logged.output == [
            f"ERROR:wad.notifications:Reminders stopped at account {self.user.pk}: ConnectionRefusedError"
        ]
        assert NotificationState.objects.filter(emailed_at__isnull=False).count() == 0

    def test_a_stop_asked_for_ends_the_run_between_accounts(self) -> None:
        """Asked for while the first account's email goes: that one is recorded, and the next is
        left for the next run."""
        stranger = self._stranger()
        stop = threading.Event()
        recorded = notifications.mark_emailed

        def recorded_then_stopped(*args: object) -> None:
            recorded(*args)  # ty: ignore[invalid-argument-type]
            stop.set()

        with (
            mock.patch.object(notifications, "mark_emailed", recorded_then_stopped),
            self.assertLogs("wad.notifications", "INFO") as logged,
        ):
            run = self._run(NOVEMBER_LISTED, stop)

        assert run == notifications.Run(sent=1, stopped="Stopped before every account was done.")
        assert logged.output == [f"INFO:wad.notifications:Reminders stopped before account {stranger.pk}"]
        assert [message.to for message in mail.outbox] == [[OWNER]]
        assert self._emailed(stranger) == set()

    def test_an_inactive_account_is_not_emailed(self) -> None:
        self.user.is_active = False
        self.user.save()

        assert self._run(NOVEMBER_LISTED).sent == 0


class Parcels(Addon):
    """A stand-in that fetches its parcels before the emails, and emails each account of its own about
    them, apart, while it gets that kind."""

    def __init__(self) -> None:
        self.name = "parcels"
        self.email_kinds = {"parcels": EmailKind("Parcels", "Parcels: as they arrive.")}
        self.fetched = False

    def before_reminders(self, stop: threading.Event | None) -> None:  # noqa: ARG002
        self.fetched = True

    def emails(
        self, user: User, today: datetime.date, choice: EmailReminders, address: str
    ) -> list[tuple[EmailMessage, list[str]]]:
        if not (self.fetched and choice.gets("parcels")) or notifications.emailed(user, ["parcel:1"]):
            return []

        message = notifications.reminder_email(
            user,
            "account/email/reminders",
            {"sections": [], "first": f"A parcel on {notifications.written(today)}", "more": 0},
            notifications.email_settings_url(address),
        )

        return [(message, ["parcel:1", "parcel:2"])]


class AddonTests(RemindersTestCase):
    """An add-on's work before the emails, and its emails beside the reminder email."""

    def setUp(self) -> None:
        super().setUp()

        self.addon = Parcels()
        self.installed = [self.addon]
        self.enterContext(mock.patch.object(addons, "installed", return_value=self.installed))

    def test_its_email_follows_the_reminder_email_and_is_sent_once(self) -> None:
        """It is worked out from what the add-on did before the emails, and what it tells of is
        recorded."""
        run = self._run(NOVEMBER_LISTED)

        assert run == notifications.Run(sent=1)
        assert [(message.to, message.subject) for message in mail.outbox] == [
            ([OWNER], NOVEMBER_SUBJECT),
            ([OWNER], f"A parcel on {NOVEMBER_LISTED:%-d %B %Y}"),
        ]
        assert mail.outbox[1].extra_headers["List-Unsubscribe"] == (
            "<https://wad.example.com/settings/#email-reminders>"
        )
        assert self._emailed() == {self._month_key(NOVEMBER, "soon"), "parcel:1", "parcel:2"}

        mail.outbox.clear()
        assert self._run(NOVEMBER_LISTED).sent == 0

    def _choose(self, **choice: object) -> None:
        none = {"tax_dates": False, "overdue_invoices": False}
        EmailReminders.objects.create(user=self.user, **none, **choice)

    def test_an_account_that_gets_its_kind_alone_is_emailed(self) -> None:
        self._choose()

        assert self._run(NOVEMBER_LISTED).sent == 1
        assert self._emailed() == {"parcel:1", "parcel:2"}

    def test_an_account_that_gets_no_kind_is_passed_over(self) -> None:
        """Nothing is worked out for it."""
        self._choose(addon_kinds_off=["parcels"])

        with mock.patch.object(self.addon, "emails", side_effect=RuntimeError):
            assert self._run(NOVEMBER_LISTED) == notifications.Run()

    def test_one_that_fails_before_the_emails_stops_neither_the_others_nor_the_emails(self) -> None:
        """Logged by its name and the error's type, as the error's text can hold an address."""
        failing = mock.Mock(wraps=Addon, spec=Addon)
        failing.name = "failing"
        failing.before_reminders.side_effect = ValueError(OWNER)
        failing.email_kinds_for.side_effect = lambda _user: {}
        failing.reminders.side_effect = failing.emails.side_effect = lambda *_: []
        self.installed.insert(0, failing)

        with self.assertLogs("wad.notifications", "ERROR") as logged:
            run = self._run(NOVEMBER_LISTED)

        assert run == notifications.Run(sent=1)
        assert len(mail.outbox) == 2
        assert logged.output == ["ERROR:wad.notifications:Add-on failing failed before the reminders: ValueError"]

    def test_no_other_works_before_the_emails_once_a_stop_is_asked_for(self) -> None:
        stop = threading.Event()
        other = Parcels()
        self.installed.append(other)

        with (
            mock.patch.object(self.addon, "before_reminders", side_effect=lambda given: given.set()),
            self.assertLogs("wad.notifications", "INFO"),
        ):
            run = self._run(NOVEMBER_LISTED, stop)

        assert run == notifications.Run(stopped="Stopped before every account was done.")
        assert not other.fetched
        assert mail.outbox == []

    def test_an_account_whose_emails_it_cannot_work_out_is_skipped(self) -> None:
        """Its reminder email too, and the next account is emailed."""
        stranger = self._stranger()
        for hook in ("emails", "email_kinds_for"):
            own = getattr(self.addon, hook)

            def failing_for_the_owner(user: User, *args: object, own=own) -> object:  # noqa: ANN001
                if user == self.user:
                    raise ValueError(OWNER)
                return own(user, *args)

            EmailReminders.objects.all().delete()
            self._choose()
            NotificationState.objects.all().delete()
            mail.outbox.clear()
            with (
                self.subTest(hook=hook),
                mock.patch.object(self.addon, hook, failing_for_the_owner),
                self.assertLogs("wad.notifications", "ERROR") as logged,
            ):
                run = self._run(NOVEMBER_LISTED)

                assert (run.sent, run.skipped) == (1, 1)
                assert {address for message in mail.outbox for address in message.to} == {STRANGER}
                assert self._emailed() == set()
                assert "parcel:1" in self._emailed(stranger)
                assert logged.output == [
                    f"ERROR:wad.notifications:Reminders for account {self.user.pk} not worked out: ValueError"
                ]


class StateTests(RemindersTestCase):
    def test_seen_and_emailed_keep_each_other_s_field(self) -> None:
        """Each writer upserts its own field alone, so whichever writes second leaves the first's."""
        line = self._line(NOVEMBER_LISTED, self._month_key(NOVEMBER, "soon"))
        seen_at = timezone.now()
        emailed_at = seen_at + DAY

        notifications.mark_seen(self.user, {line.key}, seen_at)
        notifications.mark_emailed(self.user, [line.key], emailed_at)
        notifications.mark_seen(self.user, {line.key}, seen_at)

        state = NotificationState.objects.get(user=self.user, key=line.key)
        assert (state.seen_at, state.emailed_at) == (seen_at, emailed_at)

    def test_an_emailed_line_is_still_new_in_the_bell(self) -> None:
        self._run(NOVEMBER_LISTED)

        found = self._current(NOVEMBER_LISTED)
        assert notifications.unread(self.user, found) == {line.key for line in found}


class CommandTests(RemindersTestCase):
    def _command(self) -> str:
        out = StringIO()
        call_command("send_reminders", stdout=out)

        return out.getvalue()

    def test_it_says_how_many_accounts_it_emailed(self) -> None:
        with mock.patch("wad.management.commands.send_reminders.today_in_poland", return_value=NOVEMBER_LISTED):
            said = self._command()

        assert said == "Accounts emailed: 1. Skipped: 0.\n"
        assert self._sent().to == [OWNER]

    def test_it_fails_when_another_run_holds_the_lock(self) -> None:
        with (
            _Held(notifications.lock_path()),
            self.assertLogs("wad.notifications", "WARNING"),
            pytest.raises(CommandError, match="another run is going"),
        ):
            self._command()

    def test_it_fails_when_an_account_was_skipped(self) -> None:
        with (
            mock.patch("wad.management.commands.send_reminders.today_in_poland", return_value=NOVEMBER_LISTED),
            mock.patch.object(notifications, "reminders", side_effect=ValueError),
            self.assertLogs("wad.notifications", "ERROR"),
            pytest.raises(CommandError, match="Accounts skipped: 1"),
        ):
            self._command()

    @override_settings(CANONICAL_HOST="")
    def test_it_fails_without_a_host_to_link_to(self) -> None:
        with pytest.raises(CommandError, match="WAD_CANONICAL_HOST must be set"):
            self._command()


class _Held:
    """The run's lock at `path`, held for a `with` block through a descriptor of its own."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> None:
        self.descriptor = os.open(self.path, os.O_RDONLY | os.O_CREAT, 0o644)
        fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, *exc: object) -> None:
        os.close(self.descriptor)


class LockPathTests(SimpleTestCase):
    def test_the_lock_is_beside_the_database(self) -> None:
        """In the directory the application's user owns."""
        with mock.patch.dict(settings.DATABASES["default"], NAME=Path("/app/data/db.sqlite3")):
            assert LOCK_PATH() == Path("/app/data/send_reminders.lock")


class InstanceAddressTests(SimpleTestCase):
    @override_settings(CANONICAL_HOST="wad.example.com")
    def test_the_canonical_host_over_https(self) -> None:
        assert accounts.instance_address() == HOST

    @override_settings(CANONICAL_HOST="", LOCAL=True, ALLOWED_HOSTS=["localhost"], LOCAL_PORT=8080)
    def test_a_local_instance_without_one_is_where_it_is_served(self) -> None:
        assert accounts.instance_address() == "http://localhost:8080"

    @override_settings(CANONICAL_HOST="", LOCAL=False)
    def test_anywhere_else_without_one_is_a_misconfiguration(self) -> None:
        with pytest.raises(ImproperlyConfigured):
            accounts.instance_address()


@override_settings(CANONICAL_HOST="wad.example.com")
class SettingsTests(RemindersTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.client.force_login(self.user)

    def _page(self) -> str:
        return self.client.get(reverse("settings")).content.decode()

    def _save(self, kind: str, *, on: bool, **headers: str):  # noqa: ANN202
        data = {"kind": kind, **({"on": "1"} if on else {})}

        return self.client.post(reverse("save_email_reminders"), data, headers=headers)

    def test_the_card_has_both_kinds_ticked_where_nothing_is_saved(self) -> None:
        page = self._page()

        assert 'id="email-reminders"' in page
        assert "Tax dates: 5 days before. Overdue invoices: the day after the due date." in page
        assert '<input type="checkbox" id="tax_dates" name="on" value="1" class="check" checked>Tax dates' in page
        assert (
            '<input type="checkbox" id="overdue_invoices" name="on" value="1" class="check" checked>Overdue invoices'
            in page
        )

    def test_the_card_shows_what_is_saved(self) -> None:
        EmailReminders.objects.create(user=self.user, overdue_invoices=False)

        assert 'id="overdue_invoices" name="on" value="1" class="check">Overdue invoices' in self._page()

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_no_card_without_mail(self) -> None:
        assert 'id="email-reminders"' not in self._page()

    @override_settings(DEMO=True)
    def test_no_card_on_the_demo(self) -> None:
        assert 'id="email-reminders"' not in self._page()

    def test_a_checkbox_saves_its_own_kind_alone(self) -> None:
        """Unticking one leaves the other on; ticking it again puts it back. htmx needs nothing back."""
        response = self._save("tax_dates", on=False, **{"HX-Request": "true"})

        assert response.status_code == 204
        choice = EmailReminders.objects.get(user=self.user)
        assert (choice.tax_dates, choice.overdue_invoices) == (False, True)

        self._save("overdue_invoices", on=False, **{"HX-Request": "true"})
        self._save("tax_dates", on=True, **{"HX-Request": "true"})

        choice.refresh_from_db()
        assert (choice.tax_dates, choice.overdue_invoices) == (True, False)

    def test_a_form_sent_without_htmx_goes_back_to_settings(self) -> None:
        self.assertRedirects(self._save("tax_dates", on=False), reverse("settings"), fetch_redirect_response=False)

    def test_an_unknown_kind_is_refused(self) -> None:
        response = self._save("is_staff", on=True, **{"HX-Request": "true"})

        assert response.status_code == 400
        assert not EmailReminders.objects.exists()

    def test_only_the_caller_s_choice_is_saved(self) -> None:
        stranger = self._stranger()
        EmailReminders.objects.create(user=stranger)

        self._save("tax_dates", on=False, **{"HX-Request": "true"})

        assert EmailReminders.objects.get(user=stranger).tax_dates
        assert not EmailReminders.objects.get(user=self.user).tax_dates

    @override_settings(DEMO=True)
    def test_the_demo_saves_nothing(self) -> None:
        assert self._save("tax_dates", on=False).status_code == 404
        assert not EmailReminders.objects.exists()

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_nothing_is_saved_without_mail(self) -> None:
        assert self._save("tax_dates", on=False).status_code == 404

    def test_the_save_is_posted(self) -> None:
        assert self.client.get(reverse("save_email_reminders")).status_code == 405
