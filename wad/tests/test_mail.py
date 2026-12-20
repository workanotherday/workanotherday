"""Sending the invoice to the buyer, which art. 106gb ust. 4 requires and KSeF does not do.

The message is built and sent here, with a real PDF attached. Nothing stands in for the mail
backend beyond Django's own in-memory one, and the failure tests fail for real reasons: no
stylesheet to render the document with, and a mail server that refuses the connection.
"""

from __future__ import annotations

import datetime
import hashlib
import smtplib
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from wad.calendar_utils import POLAND_TZ, today_in_poland
from wad.mail import (
    PLACEHOLDERS,
    _body,
    _subject,
    message_template_error,
    recipient,
    send_invoice,
    unconfigured_mail_reason,
    undeliverable_reason,
)
from wad.models import Buyer, Contract, DefaultMailLimit, Delivery, Invoice, MailLimit, PaymentReminder, Seller
from wad.tests.factories import chosen_parties, make_contract, seal_token, store_invoice
from wad.tests.http import no_network
from wad.tests.mail_limit import EMAILS_PER_DAY
from wad.tests.pages import refused
from wad.tests.test_documents import renderer_fails, without_stylesheet

TODAY = today_in_poland()
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)

SENDER = "tomasz@example.com"
INSTANCE = "invoices@workanother.example"


class MailTestCase(TestCase):
    """Django's test setup points every configured mailer at its in-memory backend, so
    nothing here asks for that: what the suite sends is captured rather than submitted.
    """

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner", password="pw")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1\n00-001 Warszawa",
            country="PL",
            nip="5206611611",
            email=SENDER,
        )
        seal_token(self.seller, "tok")
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1\n8001 Zurich",
            country="CH",
            tax_id="CHE-123.456.789",
            email="admin@example.net",
        )
        self.contract = make_contract(
            self.user,
            name="FENNWERK",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
        )
        self.client.force_login(self.user)

        self.invoice = store_invoice(self.contract, month=LAST_MONTH)
        self._issue()

    def _issue(self) -> None:
        """Put the invoice beyond changing, which is what makes it a document to send."""
        Invoice.objects.filter(pk=self.invoice.pk).update(state=Invoice.State.ISSUED)
        self.invoice.refresh_from_db()


class UndeliverableReasonTests(MailTestCase):
    """What stops an invoice being sent, each named so its owner can go and fix it."""

    def test_an_issued_invoice_with_somewhere_to_go_can_be_sent(self) -> None:
        assert undeliverable_reason(self.invoice) == ""

    def test_a_draft_is_not_a_document_to_send(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(state=Invoice.State.DRAFT)
        self.invoice.refresh_from_db()

        assert undeliverable_reason(self.invoice) == f"Invoice {self.invoice.number} is a draft."

    def test_a_buyer_with_no_address_is_said_so(self) -> None:
        self.buyer.email = ""
        self.buyer.save()

        assert "no email address" in undeliverable_reason(self.invoice)

    def test_a_seller_with_no_address_is_said_so(self) -> None:
        """A reply goes to the seller's address, so without one the buyer could not answer."""
        self.seller.email = ""
        self.seller.save()

        assert undeliverable_reason(self.invoice) == "The seller has no email address."

    def test_a_contract_whose_invoices_are_not_emailed_mails_none(self) -> None:
        """Email invoices off, its invoices are sent by hand, so none is mailed to the buyer."""
        self.contract.email_invoices = False
        self.contract.save()

        response = self.client.post(reverse("invoice_deliver", kwargs={"pk": self.invoice.pk}))

        page = reverse("invoice_detail", kwargs={"pk": self.invoice.pk})
        assert refused(response, to=page, field="email") == "Not sent: invoices for this contract are not emailed."
        assert not mail.outbox
        assert not Delivery.objects.exists()


class MessageTests(MailTestCase):
    def test_the_invoice_travels_as_a_pdf(self) -> None:
        send_invoice(self.invoice)

        (message,) = mail.outbox
        (name, content, content_type) = message.attachments[0]

        assert name == f"{self.invoice.number}.pdf"
        assert content_type == "application/pdf"
        assert content.startswith(b"%PDF-")

    def test_the_note_goes_as_text_alone(self) -> None:
        """The emails about an account have an HTML version; the covering note has none."""
        send_invoice(self.invoice)

        (message,) = mail.outbox

        assert message.content_subtype == "plain"
        assert getattr(message, "alternatives", []) == []

    def test_it_goes_to_the_buyer(self) -> None:
        send_invoice(self.invoice)

        assert mail.outbox[0].to == [self.buyer.email]

    @override_settings(DEFAULT_FROM_EMAIL=INSTANCE)
    def test_it_comes_from_the_instance_under_the_seller_s_name(self) -> None:
        """The instance's address is the one its mail provider signs for; the name is the
        one the invoice was issued in, so the buyer sees who it is from."""
        send_invoice(self.invoice)

        message = mail.outbox[0]

        assert message.from_email == f"{self.seller.name} <{INSTANCE}>"

    @override_settings(DEFAULT_FROM_EMAIL=f"Work Another Day <{INSTANCE}>")
    def test_a_sender_configured_with_a_name_takes_the_seller_s_instead(self) -> None:
        """The setting may name the instance, as its own mail does; on an invoice the address
        alone is kept, so the From header and the Message-ID stay well-formed."""
        delivery = send_invoice(self.invoice)

        message = mail.outbox[0]

        assert message.from_email == f"{self.seller.name} <{INSTANCE}>"
        assert delivery.message_id.endswith("@workanother.example>")

    def test_a_reply_goes_to_the_seller(self) -> None:
        send_invoice(self.invoice)

        assert mail.outbox[0].reply_to == [f"{self.seller.name} <{SENDER}>"]

    def test_the_subject_names_the_invoice(self) -> None:
        send_invoice(self.invoice)

        assert self.invoice.number in mail.outbox[0].subject
        assert self.seller.name in mail.outbox[0].subject

    def test_the_note_does_not_restate_the_invoice(self) -> None:
        """The terms are the document's to state; a covering note can only disagree with it."""
        send_invoice(self.invoice)

        body = mail.outbox[0].body

        assert self.invoice.number in body
        assert "IBAN" not in body


class DeliveryRecordTests(MailTestCase):
    def test_sending_records_that_it_went(self) -> None:
        delivery = send_invoice(self.invoice)

        assert delivery.delivered
        assert delivery.recipient == self.buyer.email
        assert delivery.error == ""

    def test_the_digest_is_of_the_document_that_was_sent(self) -> None:
        delivery = send_invoice(self.invoice)

        (_, content, _) = mail.outbox[0].attachments[0]

        assert delivery.pdf_sha256 == hashlib.sha256(content).hexdigest()

    @override_settings(DEFAULT_FROM_EMAIL=INSTANCE)
    def test_the_message_is_recorded_under_the_identifier_it_was_sent_with(self) -> None:
        """Django mints a new one every time it builds a message, so this cannot be read back."""
        delivery = send_invoice(self.invoice)

        assert delivery.message_id == mail.outbox[0].extra_headers["Message-ID"]
        # Stamped with the sending domain rather than the machine's own hostname, which for a
        # container is a string nobody can trace a message back through.
        assert delivery.message_id.endswith("@workanother.example>")

    def test_sending_again_is_another_attempt_rather_than_a_correction(self) -> None:
        send_invoice(self.invoice)
        send_invoice(self.invoice)

        assert self.invoice.deliveries.count() == 2
        assert len(mail.outbox) == 2

    def test_the_address_is_kept_as_it_was_at_the_time(self) -> None:
        """Editing the buyer afterwards must not move where an invoice is recorded as gone."""
        delivery = send_invoice(self.invoice)
        self.buyer.email = "somebody.else@example.net"
        self.buyer.save()

        delivery.refresh_from_db()

        assert delivery.recipient == "admin@example.net"


class SendFailureTests(MailTestCase):
    """A failure is recorded rather than raised: it is why an invoice is still undelivered."""

    def test_a_document_that_could_not_be_printed_is_not_sent(self) -> None:
        with without_stylesheet():
            delivery = send_invoice(self.invoice)

        assert not delivery.delivered
        assert mail.outbox == []

    def test_a_renderer_that_fails_partway_still_records_the_attempt(self) -> None:
        """What WeasyPrint raised is the reason the row gives for nothing having gone."""
        with renderer_fails(), self.assertLogs("wad.mail", level="ERROR"):
            delivery = send_invoice(self.invoice)

        assert not delivery.delivered
        assert "list index out of range" in delivery.error
        assert mail.outbox == []

    def test_a_failed_render_still_records_the_attempt(self) -> None:
        with without_stylesheet():
            send_invoice(self.invoice)

        assert self.invoice.deliveries.count() == 1

    @override_settings(
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {"host": "127.0.0.1", "port": 1, "timeout": 5},
            }
        }
    )
    def test_a_mail_server_that_refuses_the_connection_is_recorded(self) -> None:
        """And logged by the invoice's number and the error's type alone."""
        with no_network(), self.assertLogs("wad.mail", "ERROR") as logged:
            delivery = send_invoice(self.invoice)

        assert logged.output == [f"ERROR:wad.mail:Invoice {self.invoice.number} not sent: OSError"]
        assert not delivery.delivered
        assert delivery.error
        # The document was made before the send was attempted, so its digest is known even
        # though nothing went: what failed is the sending, not the invoice.
        assert delivery.pdf_sha256

    def test_a_refusal_naming_the_buyer_s_address_is_logged_without_it(self) -> None:
        """The buyer's address is in the Delivery, which the page shows; the log has the invoice's
        number and the error's type, never the refusal's text."""
        refusal = smtplib.SMTPRecipientsRefused({self.buyer.email: (550, b"5.1.1 no such user")})

        with (
            mock.patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=refusal),
            self.assertLogs("wad.mail", "ERROR") as logged,
        ):
            delivery = send_invoice(self.invoice)

        assert delivery.recipient == self.buyer.email
        assert logged.output == [f"ERROR:wad.mail:Invoice {self.invoice.number} not sent: SMTPRecipientsRefused"]

    def test_a_name_no_header_can_carry_is_recorded_rather_than_raised(self) -> None:
        """The seller's name goes into the subject and the From header, and only leading and
        trailing whitespace is stripped from it when it is stored - so a name with a newline
        in it is storable and refused as the message is built. That is an attempt like any
        other: the page has to be able to say the send did not go."""
        Invoice.objects.filter(pk=self.invoice.pk).update(seller_name="Sarniecki\nSoftware")
        self.invoice.refresh_from_db()

        delivery = send_invoice(self.invoice)

        assert not delivery.delivered
        assert delivery.error
        assert mail.outbox == []
        assert self.invoice.deliveries.count() == 1


LIMIT_REACHED = (
    f"Daily limit of {EMAILS_PER_DAY} emails reached. "
    "Try again tomorrow, or write to help@example.com for a higher limit."
)


@override_settings(SUPPORT_EMAIL="help@example.com")
class DailyLimitTests(MailTestCase):
    """At most `EMAILS_PER_DAY` invoice and reminder emails an account sends its buyers in a Polish
    day, unless staff set its own (`MailLimit`): each goes from the instance's address to one nobody
    confirmed."""

    def _sent(self, count: int, *, user: User | None = None, **fields: object) -> None:
        """`count` emails already sent today, invoices and reminders taking turns, of another
        invoice of the account's, or of `user`'s."""
        contract = self.contract
        if user is not None:
            contract = make_contract(
                user,
                name="Kernfeld Systeme",
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2030, 12, 31),
            )
        invoice = store_invoice(contract, month=LAST_MONTH.replace(year=LAST_MONTH.year - 1), number="EARLIER/1")

        for index in range(count):
            kind = Delivery if index % 2 == 0 else PaymentReminder
            kind.objects.create(invoice=invoice, recipient=self.buyer.email, **fields)

    def _deliver(self):  # noqa: ANN202
        return self.client.post(reverse("invoice_deliver", kwargs={"pk": self.invoice.pk}))

    def test_the_last_email_of_the_day_can_still_be_sent(self) -> None:
        self._sent(EMAILS_PER_DAY - 1)

        assert undeliverable_reason(self.invoice) == ""

        self._deliver()

        assert len(mail.outbox) == 1

    @override_settings(EMAILS_PER_DAY=None)
    def test_an_instance_without_a_limit_sends_any_number(self) -> None:
        MailLimit.objects.create(user=self.user, per_day=0)
        self._sent(EMAILS_PER_DAY * 2)

        assert undeliverable_reason(self.invoice) == ""

    def test_invoices_and_reminders_sent_today_count_together(self) -> None:
        self._sent(EMAILS_PER_DAY)

        assert undeliverable_reason(self.invoice) == LIMIT_REACHED

    @override_settings(SUPPORT_EMAIL="")
    def test_an_instance_with_no_address_to_write_to_says_only_to_try_again(self) -> None:
        self._sent(EMAILS_PER_DAY)

        assert undeliverable_reason(self.invoice) == (
            f"Daily limit of {EMAILS_PER_DAY} emails reached. Try again tomorrow."
        )

    def test_sending_past_the_limit_is_refused_and_sends_nothing(self) -> None:
        self._sent(EMAILS_PER_DAY)

        response = self._deliver()

        page = reverse("invoice_detail", kwargs={"pk": self.invoice.pk})
        assert refused(response, to=page, field="email") == (
            f"Not sent: daily limit of {EMAILS_PER_DAY} emails reached. "
            "Try again tomorrow, or write to help@example.com for a higher limit."
        )
        assert mail.outbox == []
        assert Delivery.objects.count() == EMAILS_PER_DAY // 2

    def test_the_invoice_page_says_why_it_cannot_be_sent(self) -> None:
        self._sent(EMAILS_PER_DAY)

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert LIMIT_REACHED in page
        assert 'data-opens="email-dialog"' not in page

    def test_send_invoice_refuses_too(self) -> None:
        """Whoever calls it, the page's check is not the only one."""
        self._sent(EMAILS_PER_DAY)

        with pytest.raises(ValueError, match="Daily limit"):
            send_invoice(self.invoice)

        assert mail.outbox == []

    def test_a_failed_attempt_reached_nobody_and_does_not_count(self) -> None:
        self._sent(EMAILS_PER_DAY, error="SMTP 550")

        assert undeliverable_reason(self.invoice) == ""

    def test_emails_sent_before_midnight_in_poland_do_not_count(self) -> None:
        """The day starts at midnight in Poland, an hour or two before it does in UTC, where the
        server keeps time."""
        self._sent(EMAILS_PER_DAY)
        midnight = datetime.datetime.combine(TODAY, datetime.time(), tzinfo=POLAND_TZ)
        before = midnight - datetime.timedelta(minutes=1)
        Delivery.objects.update(attempted_at=before)
        PaymentReminder.objects.update(attempted_at=before)

        assert undeliverable_reason(self.invoice) == ""

        PaymentReminder.objects.update(attempted_at=midnight)

        assert undeliverable_reason(self.invoice) == ""

        Delivery.objects.update(attempted_at=midnight)

        assert undeliverable_reason(self.invoice) == LIMIT_REACHED

    def test_another_accounts_emails_do_not_count(self) -> None:
        self._sent(EMAILS_PER_DAY, user=User.objects.create_user(username="other", password="pw"))

        assert undeliverable_reason(self.invoice) == ""

    def test_an_account_given_more_can_send_more(self) -> None:
        limit = MailLimit.objects.create(user=self.user, per_day=EMAILS_PER_DAY + 5)
        self._sent(EMAILS_PER_DAY + 5)

        assert undeliverable_reason(self.invoice) == (
            f"Daily limit of {EMAILS_PER_DAY + 5} emails reached. "
            "Try again tomorrow, or write to help@example.com for a higher limit."
        )

        limit.per_day += 1
        limit.save()

        assert undeliverable_reason(self.invoice) == ""

    def test_a_default_staff_set_applies_to_an_account_without_its_own(self) -> None:
        DefaultMailLimit.objects.create(per_day=EMAILS_PER_DAY + 5)
        self._sent(EMAILS_PER_DAY)

        assert undeliverable_reason(self.invoice) == ""

        DefaultMailLimit.objects.update(per_day=EMAILS_PER_DAY)

        assert undeliverable_reason(self.invoice) == LIMIT_REACHED

    def test_an_accounts_own_limit_wins_over_the_default(self) -> None:
        DefaultMailLimit.objects.create(per_day=EMAILS_PER_DAY + 5)
        MailLimit.objects.create(user=self.user, per_day=EMAILS_PER_DAY)
        self._sent(EMAILS_PER_DAY)

        assert undeliverable_reason(self.invoice) == LIMIT_REACHED

    def test_an_account_given_none_can_send_none(self) -> None:
        MailLimit.objects.create(user=self.user, per_day=0)

        assert undeliverable_reason(self.invoice).startswith("Daily limit of 0 emails reached.")


class DeliverViewTests(MailTestCase):
    def _url(self) -> str:
        return reverse("invoice_deliver", kwargs={"pk": self.invoice.pk})

    def _page(self) -> str:
        return reverse("invoice_detail", kwargs={"pk": self.invoice.pk})

    def test_sending_records_it_and_goes_back_to_the_page(self) -> None:
        response = self.client.post(self._url())

        self.assertRedirects(response, self._page(), fetch_redirect_response=False)
        attempt = Delivery.objects.get()
        assert (attempt.delivered, attempt.recipient) == (True, self.buyer.email)
        assert len(mail.outbox) == 1

    def test_a_failure_is_recorded_and_said_in_the_step(self) -> None:
        """A failed attempt is kept, and the step says it failed rather than an error being lost."""
        with without_stylesheet():
            response = self.client.post(self._url())

        self.assertRedirects(response, self._page(), fetch_redirect_response=False)
        assert not Delivery.objects.get().delivered
        page = self.client.get(self._page()).content.decode()
        assert f"The email to {self.buyer.email} failed on" in page

    def test_a_draft_is_refused(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(state=Invoice.State.DRAFT)

        response = self.client.post(self._url())

        assert "is a draft" in refused(response, to=self._page(), field="email")
        assert mail.outbox == []

    def test_a_buyer_with_no_address_is_refused(self) -> None:
        self.buyer.email = ""
        self.buyer.save()

        response = self.client.post(self._url())

        assert "no email address" in refused(response, to=self._page(), field="email")
        assert Delivery.objects.count() == 0

    def test_sending_is_not_something_a_page_load_does(self) -> None:
        assert self.client.get(self._url()).status_code == 405

    def test_somebody_elses_invoice_cannot_be_sent(self) -> None:
        intruder = User.objects.create_user(username="intruder", password="pw")
        self.client.force_login(intruder)

        assert self.client.post(self._url()).status_code == 404
        assert mail.outbox == []


class InvoicePageTests(MailTestCase):
    """The page's Email to buyer step, after KSeF and before the payment."""

    def _page(self) -> str:
        url = reverse("invoice_detail", kwargs={"pk": self.invoice.pk})

        return self.client.get(url).content.decode()

    def test_an_issued_invoice_offers_to_send_itself(self) -> None:
        page = self._page()

        assert f"To {self.buyer.email}." in page
        assert 'data-opens="email-dialog"' in page
        assert ">Send</button>" in page
        assert f"Email {self.invoice.number} to {self.buyer.email}?" in page

    def test_an_invoice_already_sent_says_where_it_went_and_offers_to_send_again(self) -> None:
        Delivery.objects.create(invoice=self.invoice, recipient=self.buyer.email)

        page = self._page()

        assert f"Sent to {self.buyer.email} on {TODAY.day} {TODAY:%b}." in page
        assert ">Send again</button>" in page

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_an_invoice_whose_last_attempt_failed_says_so(self) -> None:
        Delivery.objects.create(invoice=self.invoice, recipient=self.buyer.email, error="SMTP 550")

        page = self._page()

        assert (
            f"The email to {self.buyer.email} failed on {TODAY.day} {TODAY:%b}. "
            "If sending again fails too, write to help@example.com."
        ) in page
        assert ">Send again</button>" in page
        assert "SMTP 550" not in page

    def test_a_failed_attempt_names_no_address_where_the_instance_has_none(self) -> None:
        Delivery.objects.create(invoice=self.invoice, recipient=self.buyer.email, error="SMTP 550")

        page = self._page()

        assert f"The email to {self.buyer.email} failed on {TODAY.day} {TODAY:%b}." in page
        assert "write to" not in page

    def test_a_failed_attempt_after_one_that_went_is_said_beside_it(self) -> None:
        """Sent again, to a corrected address say, it reached nobody, which the success must not hide."""
        failed = Delivery.objects.create(invoice=self.invoice, recipient="new@example.com", error="SMTP 550")
        sent = Delivery.objects.create(invoice=self.invoice, recipient=self.buyer.email)
        # Earlier than the failure, by less than a day so both read as today.
        Delivery.objects.filter(pk=sent.pk).update(attempted_at=failed.attempted_at - datetime.timedelta(seconds=1))

        page = self._page()

        assert f"Sent to {self.buyer.email} on {TODAY.day} {TODAY:%b}." in page
        assert f"The email to new@example.com failed on {TODAY.day} {TODAY:%b}." in page
        assert ">Send again</button>" in page

    def test_what_stops_it_being_sent_is_said_with_where_to_put_it_right(self) -> None:
        self.buyer.email = ""
        self.buyer.save()

        page = self._page()

        assert "The buyer has no email address." in page
        assert f'href="{reverse("buyer_edit", kwargs={"pk": self.buyer.pk})}"' in page
        assert "Add email address" in page
        assert 'data-opens="email-dialog"' not in page

    def test_a_draft_is_not_offered_to_the_client(self) -> None:
        """Its document says NOT ISSUED across the top, and must not reach a buyer."""
        Invoice.objects.filter(pk=self.invoice.pk).update(state=Invoice.State.DRAFT)

        page = self._page()

        assert "Email to buyer" in page
        assert 'data-opens="email-dialog"' not in page

    def test_a_contract_whose_invoices_are_not_emailed_has_no_email_step(self) -> None:
        self.contract.email_invoices = False
        self.contract.save()

        assert "Email to buyer" not in self._page()


@override_settings(MAIL_CONFIGURED=False, DEBUG=False)
class UnconfiguredMailTests(MailTestCase):
    """A deployment given no mail server, which leaves it printing invoices to its own log.
    Nothing on the invoice is wrong, and nothing its owner can put right, so the page has no
    email step.
    """

    def test_an_instance_with_no_mail_server_says_so(self) -> None:
        assert unconfigured_mail_reason() == "Email is not available. Send the PDF to the buyer yourself."

    def test_the_invoice_itself_is_still_deliverable(self) -> None:
        """What is missing is the instance's, so it is not another thing wrong with this invoice."""
        assert undeliverable_reason(self.invoice) == ""

    def test_sending_is_refused_before_a_document_is_printed(self) -> None:
        with pytest.raises(ValueError, match="Email is not available"):
            send_invoice(self.invoice)

        assert Delivery.objects.count() == 0
        assert mail.outbox == []

    def test_the_endpoint_refuses_too(self) -> None:
        """No step offering it is not what stops it: a post arriving anyway is answered."""
        response = self.client.post(reverse("invoice_deliver", kwargs={"pk": self.invoice.pk}))

        page = reverse("invoice_detail", kwargs={"pk": self.invoice.pk})
        assert (
            refused(response, to=page, field="email")
            == "Not sent: email is not available. Send the PDF to the buyer yourself."
        )
        assert mail.outbox == []

    def test_the_page_has_no_email_step(self) -> None:
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert "Email to buyer" not in page


@override_settings(MAIL_CONFIGURED=False, DEBUG=False, LOCAL=True)
class LocalMailTests(MailTestCase):
    """A local instance prints what would go out, which is the point of it: nothing has to exist
    for a message to be read, so the step sends as usual. Without DEBUG too, as the local demo
    (`make run`) runs.
    """

    def test_printing_the_message_is_not_a_missing_mail_server(self) -> None:
        assert unconfigured_mail_reason() == ""

    def test_the_step_still_sends(self) -> None:
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert 'data-opens="email-dialog"' in page


class ConfiguredMailTests(MailTestCase):
    """The suite's own mailer, which names one."""

    def test_a_mail_server_that_is_named_stops_nothing(self) -> None:
        assert unconfigured_mail_reason() == ""

    def test_the_step_offers_to_send(self) -> None:
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert 'data-opens="email-dialog"' in page


@override_settings(DEMO=True)
class DemoRecipientTests(MailTestCase):
    """The demo mails nobody but the account itself: an invoice goes out only to a buyer whose
    email is the address the account logs in with, or a plus-address of it.
    """

    OWN = "visitor@example.com"
    REASON = f"The demo emails only you. Change the buyer's email to {OWN}."
    # As the page draws it, its apostrophe escaped.
    SHOWN = REASON.replace("'", "&#x27;")

    def setUp(self) -> None:
        super().setUp()

        self.user.email = self.OWN
        self.user.save()

    def test_a_buyer_anywhere_else_is_refused(self) -> None:
        assert undeliverable_reason(self.invoice) == self.REASON

    def test_sending_to_a_buyer_anywhere_else_is_refused_before_anything_is_recorded(self) -> None:
        with pytest.raises(ValueError, match="The demo emails only you"):
            send_invoice(self.invoice)

        assert mail.outbox == []
        assert not Delivery.objects.exists()

    def test_the_endpoint_refuses_it_with_the_reason(self) -> None:
        response = self.client.post(reverse("invoice_deliver", kwargs={"pk": self.invoice.pk}))

        page = reverse("invoice_detail", kwargs={"pk": self.invoice.pk})
        assert (
            refused(response, to=page, field="email")
            == f"Not sent: the demo emails only you. Change the buyer's email to {self.OWN}."
        )
        assert mail.outbox == []
        assert not Delivery.objects.exists()

    def test_the_page_says_why_with_the_buyer_to_change(self) -> None:
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert self.SHOWN in page
        assert f'href="{reverse("buyer_edit", kwargs={"pk": self.buyer.pk})}"' in page
        assert ">Open buyer</a>" in page
        assert 'data-opens="email-dialog"' not in page

    def test_the_account_s_own_address_on_the_buyer_is_mailed_as_the_account_logs_in_with_it(self) -> None:
        """Typed on the buyer with capitals, it is accepted, and the message goes to the login
        address as it is spelt: a mail server may tell the two spellings apart."""
        self.buyer.email = self.OWN.upper()
        self.buyer.save()

        delivery = send_invoice(self.invoice)

        assert undeliverable_reason(self.invoice) == ""
        assert delivery.delivered
        assert delivery.recipient == self.OWN
        assert mail.outbox[0].to == [self.OWN]

    def test_the_page_names_the_login_address_as_where_the_email_goes(self) -> None:
        """In the step and in the dialog that confirms the send, whatever the buyer's spelling."""
        self.buyer.email = self.OWN.upper()
        self.buyer.save()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert f"To {self.OWN}." in page
        assert f"Email {self.invoice.number} to {self.OWN}?" in page
        assert self.OWN.upper() not in page

    def test_a_plus_address_of_the_login_address_is_mailed_as_typed(self) -> None:
        """you+buyer@ reaches you@'s mailbox; it is accepted, and the message goes to it as typed,
        so the visitor can filter it."""
        self.buyer.email = "Visitor+Buyer@example.com"
        self.buyer.save()

        delivery = send_invoice(self.invoice)

        assert undeliverable_reason(self.invoice) == ""
        assert delivery.delivered
        assert delivery.recipient == "Visitor+Buyer@example.com"
        assert mail.outbox[0].to == ["Visitor+Buyer@example.com"]

    def test_a_login_address_with_a_tag_accepts_the_address_without_one_and_with_another(self) -> None:
        """Logged in as visitor+wad@, a buyer at visitor@ or visitor+buyer@ is the same mailbox."""
        self.user.email = "visitor+wad@example.com"
        self.user.save()

        for address in ("visitor@example.com", "visitor+buyer@example.com"):
            self.buyer.email = address
            self.buyer.save()
            self.invoice.refresh_from_db()

            assert undeliverable_reason(self.invoice) == ""
            assert recipient(self.invoice) == address

    def test_a_tagged_login_address_in_another_case_is_mailed_as_the_account_logs_in_with_it(self) -> None:
        """The same tag differing in case alone is the login address itself, mailed as it is spelt."""
        self.user.email = "visitor+wad@example.com"
        self.user.save()
        self.buyer.email = "VISITOR+WAD@example.com"
        self.buyer.save()

        assert undeliverable_reason(self.invoice) == ""
        assert recipient(self.invoice) == "visitor+wad@example.com"

    def test_the_page_names_the_plus_address_as_where_the_email_goes(self) -> None:
        """In the step and in the dialog that confirms the send."""
        self.buyer.email = "visitor+buyer@example.com"
        self.buyer.save()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert "To visitor+buyer@example.com." in page
        assert f"Email {self.invoice.number} to visitor+buyer@example.com?" in page

    def test_a_plus_address_of_another_local_part_is_refused(self) -> None:
        self.buyer.email = "other+visitor@example.com"
        self.buyer.save()

        assert undeliverable_reason(self.invoice) == self.REASON

    def test_a_plus_address_at_another_domain_is_refused(self) -> None:
        self.buyer.email = "visitor+buyer@example.org"
        self.buyer.save()

        assert undeliverable_reason(self.invoice) == self.REASON

    def test_a_buyer_anywhere_else_is_never_named_as_where_the_email_goes(self) -> None:
        """Should anything mail the invoice without asking whether it may, it still reaches only the account."""
        assert recipient(self.invoice) == self.OWN

    def test_an_address_equal_only_once_case_folded_is_another_mailbox(self) -> None:
        """straße.example and strasse.example are two domains; only lower case is ignored."""
        self.user.email = "visitor@straße.example"
        self.user.save()
        self.buyer.email = "visitor@strasse.example"
        self.buyer.save()

        assert (
            undeliverable_reason(self.invoice)
            == "The demo emails only you. Change the buyer's email to visitor@straße.example."
        )

    def test_after_a_send_a_buyer_changed_to_another_address_is_not_offered_a_send_again(self) -> None:
        """The email that went is still said, with the refusal and the buyer to change in place of Send again."""
        self.buyer.email = self.OWN
        self.buyer.save()
        send_invoice(self.invoice)
        self.buyer.email = "admin@example.net"
        self.buyer.save()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        assert f"Sent to {self.OWN} on {TODAY.day} {TODAY:%b}." in page
        assert self.SHOWN in page
        assert ">Open buyer</a>" in page
        assert "Send again" not in page
        assert 'data-opens="email-dialog"' not in page

    def test_off_the_demo_the_same_buyer_is_mailed(self) -> None:
        """So what the tests above refuse is the demo's doing."""
        with override_settings(DEMO=False):
            delivery = send_invoice(self.invoice)

        assert delivery.delivered
        assert mail.outbox[0].to == [self.buyer.email]

    def test_a_failed_attempt_is_still_said_beside_the_refusal(self) -> None:
        """Sent, sent again and failed, and the buyer then changed: the last attempt's outcome is not lost."""
        sent = Delivery.objects.create(invoice=self.invoice, recipient=self.OWN)
        failed = Delivery.objects.create(invoice=self.invoice, recipient=self.OWN, error="SMTP 550")
        Delivery.objects.filter(pk=sent.pk).update(attempted_at=failed.attempted_at - datetime.timedelta(seconds=1))

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        failure = f"The email to {self.OWN} failed on {TODAY.day} {TODAY:%b}."
        assert f"Sent to {self.OWN} on {TODAY.day} {TODAY:%b}." in page
        assert f'<p class="notice notice-error">{failure} {self.SHOWN}</p>' in page
        assert ">Open buyer</a>" in page
        assert "Send again" not in page

    def test_a_failed_attempt_with_none_sent_is_said_beside_the_refusal(self) -> None:
        Delivery.objects.create(invoice=self.invoice, recipient=self.OWN, error="SMTP 550")

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.invoice.pk})).content.decode()

        failure = f"The email to {self.OWN} failed on {TODAY.day} {TODAY:%b}."
        assert f'<p class="notice notice-error">{failure} {self.SHOWN}</p>' in page
        assert ">Open buyer</a>" in page
        assert "Send again" not in page


class MessageWordingTests(MailTestCase):
    """The covering message a contract writes for itself.

    Built without printing anything, the wording being settled before the document is: a
    contract holding words that cannot be filled in has to be found out before the PDF is
    made, and said as the reason nothing went.
    """

    def _write(self, *, subject: str = "", body: str = "") -> None:
        self.contract.invoice_email_subject = subject
        self.contract.invoice_email_body = body
        self.contract.save()
        self.invoice.refresh_from_db()

    def test_a_contract_that_says_nothing_gets_the_message_written_for_it(self) -> None:
        assert _body(self.invoice).startswith(f"Invoice {self.invoice.number} is attached.")
        assert _subject(self.invoice) == f"Invoice {self.invoice.number} from {self.seller.name}"

    def test_the_contract_s_own_words_are_what_is_said(self) -> None:
        self._write(subject="Fennwerk invoice", body="Hello,\n\nThe invoice is attached.")

        assert _subject(self.invoice) == "Fennwerk invoice"
        assert _body(self.invoice) == "Hello,\n\nThe invoice is attached."

    def test_the_period_is_the_month_the_invoice_bills(self) -> None:
        self._write(subject="Invoice for {period}", body="Services for {period}.")

        month = f"{self.invoice.period_start:%B %Y}"

        assert _subject(self.invoice) == f"Invoice for {month}"
        assert _body(self.invoice) == f"Services for {month}."

    def test_every_placeholder_stands_for_what_the_invoice_says(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=TODAY + datetime.timedelta(days=30))
        self.invoice.refresh_from_db()
        self._write(body="{number}|{issue_date}|{due_date}|{seller_name}|{buyer_name}")

        assert _body(self.invoice) == "|".join(
            [
                self.invoice.number,
                f"{self.invoice.issue_date:%-d %B %Y}",
                f"{self.invoice.due_date:%-d %B %Y}",
                self.invoice.seller_name,
                self.invoice.buyer_name,
            ]
        )

    def test_an_invoice_with_no_terms_leaves_its_due_date_empty(self) -> None:
        """Nothing to state rather than a date to invent, which the wording is written around."""
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=None)
        self.invoice.refresh_from_db()
        self._write(body="Due: {due_date}")

        assert _body(self.invoice) == "Due: "

    def test_the_invoice_names_itself_as_it_was_issued(self) -> None:
        """Editing the seller afterwards must not change what an issued invoice said it was."""
        self._write(body="{seller_name}")
        self.seller.name = "Somebody Else"
        self.seller.save()

        assert _body(self.invoice) == "Sarniecki Software"

    def test_braces_meant_as_braces_are_written_twice(self) -> None:
        self._write(body="Reference {{REF}} for {period}")

        assert _body(self.invoice).startswith("Reference {REF} for ")

    def test_the_wording_is_what_reaches_the_buyer(self) -> None:
        self._write(subject="Invoice for {period}", body="Dear {buyer_name},\n\n{number} attached.")

        send_invoice(self.invoice)

        (message,) = mail.outbox

        assert message.subject == f"Invoice for {self.invoice.period_start:%B %Y}"
        assert message.body == f"Dear {self.buyer.name},\n\n{self.invoice.number} attached."

    def test_wording_nothing_can_fill_in_is_recorded_as_a_failed_attempt(self) -> None:
        """A template can only reach this state by being saved before a placeholder was
        withdrawn, the form refusing the rest. It is still an attempt, and the page has to be
        able to say it is why the invoice is undelivered."""
        Contract.objects.filter(pk=self.contract.pk).update(invoice_email_body="Yours, {director}")
        self.invoice.refresh_from_db()

        delivery = send_invoice(self.invoice)

        assert not delivery.delivered
        assert "{director}" in delivery.error
        assert mail.outbox == []


class CorrectionWordingTests(MailTestCase):
    """What a faktura korygujaca goes out saying.

    A correction reaches the buyer through the same panel as the invoice it corrects, so a
    contract with wording of its own writes that message too. Which is why the wording has a
    way of naming the corrected document: without one, a contract that has been given words
    could not say which of the two it was sending.
    """

    def _correction(self) -> Invoice:
        """A correction of the invoice, drawn up the way the page draws one."""
        self.client.post(
            reverse("invoice_correct", kwargs={"pk": self.invoice.pk}),
            {
                "reason": "Day count corrected to the days worked",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["16"],
                "rate": ["800.00"],
            },
        )

        correction = Invoice.objects.get(corrects=self.invoice)
        Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.ISSUED)
        correction.refresh_from_db()

        return correction

    def _write(self, *, subject: str = "", body: str = "") -> None:
        self.contract.invoice_email_subject = subject
        self.contract.invoice_email_body = body
        self.contract.save()

    def test_a_contract_that_says_nothing_has_the_distinction_written_for_it(self) -> None:
        correction = self._correction()

        assert _subject(correction) == f"Correction invoice {correction.number} to invoice {self.invoice.number}"
        assert _body(correction).startswith(f"Correction invoice {correction.number} is attached.")

    def test_the_corrected_document_is_what_the_placeholder_names(self) -> None:
        self._write(subject="{number} correcting {corrected_number}", body="{corrected_number}")
        correction = self._correction()

        assert _subject(correction) == f"{correction.number} correcting {self.invoice.number}"
        assert _body(correction) == self.invoice.number

    def test_an_invoice_that_corrects_nothing_leaves_it_empty(self) -> None:
        """Nothing to name rather than a document to invent, as an absent due date is."""
        self._write(body="Corrects: {corrected_number}")

        assert _body(self.invoice) == "Corrects: "

    def test_the_contract_s_own_words_are_what_a_correction_goes_out_under(self) -> None:
        """The wording is the contract's, so a reference in it is on a correction too."""
        self._write(subject="FEN invoice - PO 1234", body="Attached.")
        correction = self._correction()

        assert _subject(correction) == "FEN invoice - PO 1234"
        assert _body(correction) == "Attached."


class MessageTemplateErrorTests(SimpleTestCase):
    """What the contract form refuses, so that a send is never what finds it out."""

    def test_wording_that_uses_no_placeholders_is_accepted(self) -> None:
        assert message_template_error("The invoice is attached.") == ""

    def test_every_placeholder_offered_is_accepted(self) -> None:
        template = " ".join(f"{{{name}}}" for name in PLACEHOLDERS)

        assert message_template_error(template) == ""

    def test_a_placeholder_nothing_fills_in_is_named(self) -> None:
        reason = message_template_error("Yours, {director}")

        assert "{director}" in reason
        assert "{period}" in reason

    def test_a_misspelt_placeholder_is_not_taken_for_the_one_meant(self) -> None:
        assert "{periodd}" in message_template_error("For {periodd}")

    def test_an_empty_placeholder_stands_for_nothing(self) -> None:
        assert "{}" in message_template_error("Invoice {} is attached.")

    def test_reaching_into_a_placeholder_is_refused(self) -> None:
        """Only the values offered, rather than whatever can be got at through them."""
        assert message_template_error("{number.__class__}") != ""

    def test_a_brace_that_never_closes_is_refused(self) -> None:
        assert "Unmatched brace" in message_template_error("Invoice {number is attached.")

    def test_braces_written_twice_are_read_as_braces(self) -> None:
        assert message_template_error("Reference {{REF}}") == ""

    def test_a_format_the_value_cannot_be_asked_for_is_refused(self) -> None:
        """A date is handed over already written out, so a reader trying to reformat it is
        writing something that can only fail. Found here rather than at send time, which is
        the whole point of checking the wording where it is written."""
        reason = message_template_error("Due: {due_date:%-d %B}")

        assert "can't take a format" in reason
        assert "{due_date}" in reason

    def test_a_conversion_nothing_answers_to_is_refused(self) -> None:
        assert "can't take a format" in message_template_error("Invoice {number!q}")

    def test_a_placeholder_nested_in_a_format_is_refused(self) -> None:
        """The name reads as a placeholder that exists, whatever its format specification hides."""
        for template in ("Invoice {number:{director}}", "Invoice {number:{period}}", "Invoice {number:>{period}}"):
            with self.subTest(template):
                assert "can't take a format" in message_template_error(template)

    def test_a_format_a_string_accepts_is_refused_too(self) -> None:
        """A width is as much text as it asks for, so it is refused without being applied: this one
        would take 400 GB."""
        for template in ("Invoice {number:>20}", "Invoice {number!r}", "Invoice {number:>400000000000}"):
            with self.subTest(template):
                assert message_template_error(template) == "Placeholders can't take a format. Write them as {number}."


class ContractWordingFormTests(MailTestCase):
    """Writing that message on the contract, which is where a client's own wording belongs."""

    def _edit(self, **overrides: str):  # noqa: ANN202
        data = {
            "name": "FENNWERK",
            **chosen_parties(self.user, "PL", "CH"),
            "max_working_days": "220",
            "working_hours_per_day": "8",
            "start_date": "2020-01-01",
            "end_date": "2030-12-31",
            "invoicing_enabled": "1",
            "email_invoices": "1",
            **overrides,
        }
        return self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), data=data)

    def test_the_form_offers_both_fields(self) -> None:
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert 'name="invoice_email_subject"' in page
        assert 'name="invoice_email_body"' in page

    def test_the_placeholders_are_named_on_the_form(self) -> None:
        """What the form offers is what the server checks against, so it says which they are."""
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        for placeholder in PLACEHOLDERS:
            assert f"{{{placeholder}}}" in page

    def test_wording_is_stored(self) -> None:
        self._edit(invoice_email_subject="Invoice for {period}", invoice_email_body="Services for {period}.")

        self.contract.refresh_from_db()

        assert self.contract.invoice_email_subject == "Invoice for {period}"
        assert self.contract.invoice_email_body == "Services for {period}."

    def test_wording_comes_back_to_be_edited(self) -> None:
        self.contract.invoice_email_body = "Services for {period}."
        self.contract.save()

        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert "Services for {period}." in page

    def test_a_placeholder_nothing_fills_in_is_refused(self) -> None:
        response = self._edit(invoice_email_body="Yours, {director}")

        self.contract.refresh_from_db()

        self.assertContains(response, "{director}")
        assert self.contract.invoice_email_body == ""

    def test_a_subject_is_checked_as_well_as_a_body(self) -> None:
        response = self._edit(invoice_email_subject="Invoice {reference}")

        self.contract.refresh_from_db()

        assert "invoice_email_subject" in response.context["errors"]
        assert self.contract.invoice_email_subject == ""

    def test_wording_too_long_is_refused(self) -> None:
        """A line break counts once, as the browser counts it, though it is sent as two characters."""
        longest = "x\r\n" * 4999 + "xx"

        for field, limit, taken in (
            ("invoice_email_subject", 200, "x" * 200),
            ("invoice_email_body", 10000, longest),
            ("reminder_email_subject", 200, "x" * 200),
            ("reminder_email_body", 10000, longest),
        ):
            with self.subTest(field):
                refused = self._edit(**{field: taken + "x"})
                self._edit(**{field: taken})
                self.contract.refresh_from_db()

                assert refused.context["errors"] == {field: f"Enter at most {limit} characters."}
                assert getattr(self.contract, field) == taken.replace("\r\n", "\n")

    def test_the_line_breaks_stored_are_the_ones_that_were_typed(self) -> None:
        """A textarea posts CRLF, which would otherwise travel into the message as it stands."""
        self._edit(invoice_email_body="Dear buyer,\r\n\r\nAttached.")

        self.contract.refresh_from_db()

        assert self.contract.invoice_email_body == "Dear buyer,\n\nAttached."

    def test_wording_can_be_taken_back_out(self) -> None:
        self.contract.invoice_email_body = "Services for {period}."
        self.contract.save()

        self._edit(invoice_email_body="")

        self.contract.refresh_from_db()

        assert self.contract.invoice_email_body == ""
