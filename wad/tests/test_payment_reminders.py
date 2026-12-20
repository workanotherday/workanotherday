"""Reminding the buyer of an overdue invoice by hand: Remind buyer on the invoice's page and on
the bell's line for it.

A reminder goes the way the invoice did (test_mail.py), with the invoice attached again, in the
contract's own wording where it has any. Nothing stands in for the mail backend beyond Django's
in-memory one.
"""

from __future__ import annotations

import datetime
import hashlib

from django.core import mail
from django.test import override_settings
from django.urls import reverse

from wad import notifications
from wad.mail import _reminder_subject, send_reminder, unremindable_reason
from wad.models import Contract, Delivery, Invoice, PaymentReminder
from wad.tests.factories import chosen_parties, store_invoice
from wad.tests.mail_limit import EMAILS_PER_DAY
from wad.tests.pages import refused
from wad.tests.test_documents import without_stylesheet
from wad.tests.test_mail import INSTANCE, SENDER, TODAY, MailTestCase

DUE = TODAY - datetime.timedelta(days=5)


class ReminderTestCase(MailTestCase):
    """The invoice of `MailTestCase`, issued last month by a seller in Poland, five days late."""

    def setUp(self) -> None:
        super().setUp()

        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=DUE)
        self.invoice.refresh_from_db()

    def _page(self) -> str:
        return reverse("invoice_detail", kwargs={"pk": self.invoice.pk})

    def _drawn(self) -> str:
        return self.client.get(self._page()).content.decode()

    def _remind(self):  # noqa: ANN202
        return self.client.post(reverse("invoice_remind", kwargs={"pk": self.invoice.pk}))


class UnremindableReasonTests(ReminderTestCase):
    """Only an overdue invoice, with something owed on it, whose buyer its invoices are mailed to."""

    def test_an_overdue_invoice_can_be_reminded(self) -> None:
        assert unremindable_reason(self.invoice, TODAY) == ""

    def test_a_paid_invoice_is_never_reminded(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(paid_on=TODAY)
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == f"Invoice {self.invoice.number} is paid."

    def test_an_invoice_not_due_yet_is_not_overdue(self) -> None:
        """Due today is not late yet, as the page's chip has it."""
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=TODAY)
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == f"Invoice {self.invoice.number} is not overdue."

    def test_an_invoice_with_no_due_date_is_not_overdue(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=None)
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == f"Invoice {self.invoice.number} is not overdue."

    def test_a_seller_outside_poland_records_no_payment_so_nothing_is_overdue(self) -> None:
        """A payment can be recorded only for a seller in Poland, so another's invoice would
        stay late for good."""
        Invoice.objects.filter(pk=self.invoice.pk).update(seller_country="DE")
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == f"Invoice {self.invoice.number} is not overdue."

    def test_an_invoice_corrected_to_nothing_is_owed_nothing(self) -> None:
        self.invoice.lines.update(unit_net_price=0)
        self.invoice = Invoice.objects.get(pk=self.invoice.pk)

        assert unremindable_reason(self.invoice, TODAY) == f"Invoice {self.invoice.number} is not overdue."

    def test_a_contract_whose_invoices_are_not_emailed_sends_no_reminder(self) -> None:
        self.contract.email_invoices = False
        self.contract.save()
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == "Invoices for this contract are not emailed."

    def test_a_buyer_with_no_address_is_said_so(self) -> None:
        self.buyer.email = ""
        self.buyer.save()
        self.invoice.refresh_from_db()

        assert unremindable_reason(self.invoice, TODAY) == "The buyer has no email address."


class ReminderMessageTests(ReminderTestCase):
    def test_it_goes_to_the_buyer_with_the_invoice_attached(self) -> None:
        send_reminder(self.invoice)

        (message,) = mail.outbox
        (name, content, content_type) = message.attachments[0]

        assert message.to == [self.buyer.email]
        assert name == f"{self.invoice.number}.pdf"
        assert content_type == "application/pdf"
        assert content.startswith(b"%PDF-")
        assert len(message.attachments) == 1

    def test_a_corrected_invoice_goes_with_its_issued_corrections(self) -> None:
        """What is owed is the invoice as corrected, which the invoice alone no longer states: a
        reduction still leaves something owed, so the reminder goes, the correction after it."""
        response = self.client.post(
            reverse("invoice_correct", kwargs={"pk": self.invoice.pk}),
            {
                "reason": "Day count corrected",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["10"],
                "rate": ["800.00"],
            },
        )
        assert response.status_code == 302, response.content
        correction = Invoice.objects.get(corrects=self.invoice)
        Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.ISSUED)
        self.invoice = Invoice.objects.get(pk=self.invoice.pk)

        reminder = send_reminder(self.invoice)

        (message,) = mail.outbox
        names = [name for name, _, _ in message.attachments]

        assert names == [f"{self.invoice.number}.pdf", f"{correction.number}.pdf"]
        # The digest is the invoice's own document's, as a delivery's is.
        assert reminder.pdf_sha256 == hashlib.sha256(message.attachments[0][1]).hexdigest()

    def test_a_correction_still_a_draft_is_not_attached(self) -> None:
        """Only an issued correction changes what is owed."""
        self.client.post(
            reverse("invoice_correct", kwargs={"pk": self.invoice.pk}),
            {
                "reason": "Day count corrected",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["10"],
                "rate": ["800.00"],
            },
        )
        assert Invoice.objects.filter(corrects=self.invoice, state=Invoice.State.DRAFT).exists()

        send_reminder(self.invoice)

        assert len(mail.outbox[0].attachments) == 1

    @override_settings(DEFAULT_FROM_EMAIL=INSTANCE)
    def test_it_comes_from_the_instance_under_the_seller_s_name_and_replies_go_to_the_seller(self) -> None:
        send_reminder(self.invoice)

        (message,) = mail.outbox

        assert message.from_email == f"{self.seller.name} <{INSTANCE}>"
        assert message.reply_to == [f"{self.seller.name} <{SENDER}>"]

    def test_a_contract_that_says_nothing_gets_the_reminder_written_for_it(self) -> None:
        send_reminder(self.invoice)

        (message,) = mail.outbox

        assert message.subject == f"Payment reminder: invoice {self.invoice.number}"
        assert message.body == (
            f"Invoice {self.invoice.number} is overdue. Please arrange payment. A copy is attached.\n\n"
            "If you have already paid, please ignore this email.\n\n"
            f"{self.seller.name}"
        )

    def test_the_contract_s_own_words_are_what_is_said(self) -> None:
        """Filled in with the same placeholders as the invoice email."""
        self.contract.reminder_email_subject = "Overdue: {number}"
        self.contract.reminder_email_body = "Dear {buyer_name},\n\n{number} was due {due_date}."
        self.contract.save()
        self.invoice.refresh_from_db()

        send_reminder(self.invoice)

        (message,) = mail.outbox

        assert message.subject == f"Overdue: {self.invoice.number}"
        assert message.body == f"Dear {self.buyer.name},\n\n{self.invoice.number} was due {DUE:%-d %B %Y}."

    def test_the_invoice_email_s_wording_is_not_the_reminder_s(self) -> None:
        self.contract.invoice_email_subject = "Invoice for {period}"
        self.contract.save()
        self.invoice.refresh_from_db()

        assert _reminder_subject(self.invoice) == f"Payment reminder: invoice {self.invoice.number}"

    def test_wording_nothing_can_fill_in_is_recorded_as_a_failed_attempt(self) -> None:
        """Saved before a placeholder was withdrawn, the form refusing the rest: still an attempt,
        which the page lists as failed."""
        Contract.objects.filter(pk=self.contract.pk).update(reminder_email_body="Yours, {director}")
        self.invoice.refresh_from_db()

        with self.assertLogs("wad.mail", "ERROR") as logged:
            reminder = send_reminder(self.invoice)

        assert logged.output[0].startswith(
            f"ERROR:wad.mail:No covering message to send for invoice {self.invoice.number}"
        )
        assert not reminder.delivered
        assert "{director}" in reminder.error
        assert mail.outbox == []


class ReminderRecordTests(ReminderTestCase):
    def test_sending_records_a_reminder_and_no_delivery(self) -> None:
        """A reminder is not the invoice reaching the buyer, which its Email to buyer step says."""
        reminder = send_reminder(self.invoice)

        assert reminder.delivered
        assert reminder.recipient == self.buyer.email
        assert reminder.message_id == mail.outbox[0].extra_headers["Message-ID"]
        assert reminder.pdf_sha256
        assert list(self.invoice.reminders.all()) == [reminder]
        assert not Delivery.objects.exists()

    def test_sending_again_is_another_reminder(self) -> None:
        send_reminder(self.invoice)
        send_reminder(self.invoice)

        assert self.invoice.reminders.count() == 2
        assert len(mail.outbox) == 2

    def test_a_document_that_could_not_be_printed_is_a_failed_reminder(self) -> None:
        with without_stylesheet():
            reminder = send_reminder(self.invoice)

        assert not reminder.delivered
        assert mail.outbox == []
        assert self.invoice.reminders.count() == 1

    def test_a_paid_invoice_is_refused_before_anything_is_recorded(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(paid_on=TODAY)
        self.invoice.refresh_from_db()

        with self.assertRaisesMessage(ValueError, "is paid"):
            send_reminder(self.invoice)

        assert mail.outbox == []
        assert not PaymentReminder.objects.exists()


class RemindViewTests(ReminderTestCase):
    def test_reminding_sends_it_and_goes_back_to_the_page(self) -> None:
        response = self._remind()

        self.assertRedirects(response, self._page(), fetch_redirect_response=False)
        assert PaymentReminder.objects.get().delivered
        assert len(mail.outbox) == 1

    def test_a_paid_invoice_is_refused_in_its_payment_step(self) -> None:
        """Paid in another tab since the page was drawn, say."""
        Invoice.objects.filter(pk=self.invoice.pk).update(paid_on=TODAY)

        response = self._remind()

        assert refused(response, to=self._page(), field="remind") == f"Not sent: invoice {self.invoice.number} is paid."
        assert mail.outbox == []
        assert not PaymentReminder.objects.exists()

    def test_the_refusal_is_drawn_in_the_payment_step(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=TODAY)

        self._remind()
        page = self._drawn()

        assert f"Not sent: invoice {self.invoice.number} is not overdue." in page

    def test_a_reminder_past_the_daily_limit_is_refused(self) -> None:
        """Reminders count towards it with the invoices (`DailyLimitTests` in test_mail)."""
        for _ in range(EMAILS_PER_DAY):
            PaymentReminder.objects.create(invoice=self.invoice, recipient=self.buyer.email)

        response = self._remind()

        assert refused(response, to=self._page(), field="remind").startswith(
            f"Not sent: daily limit of {EMAILS_PER_DAY} emails reached."
        )
        assert mail.outbox == []
        assert PaymentReminder.objects.count() == EMAILS_PER_DAY

    def test_only_a_post_reminds(self) -> None:
        assert self.client.get(reverse("invoice_remind", kwargs={"pk": self.invoice.pk})).status_code == 405


class InvoicePageTests(ReminderTestCase):
    """Remind buyer in the Payment step, and the reminders sent listed under its line."""

    def test_an_overdue_invoice_offers_remind_buyer_and_its_dialog(self) -> None:
        page = self._drawn()

        assert 'data-opens="remind-dialog">Remind buyer</button>' in page
        assert f"Email a payment reminder to {self.buyer.email}?" in page
        assert reverse("invoice_remind", kwargs={"pk": self.invoice.pk}) in page

    def test_an_invoice_not_overdue_offers_none(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=TODAY + datetime.timedelta(days=3))

        page = self._drawn()

        assert "Remind buyer" not in page
        assert "remind-dialog" not in page

    def test_a_paid_invoice_offers_none(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(paid_on=TODAY)

        assert "Remind buyer" not in self._drawn()

    def test_a_contract_whose_invoices_are_not_emailed_offers_none(self) -> None:
        """Its invoices are sent by hand, so is a reminder: there is no Email to buyer step either."""
        self.contract.email_invoices = False
        self.contract.save()

        assert "Remind buyer" not in self._drawn()

    def test_a_buyer_with_no_address_greys_it_with_why(self) -> None:
        self.buyer.email = ""
        self.buyer.save()

        page = self._drawn()

        assert 'data-opens="remind-dialog" disabled>Remind buyer</button>' in page
        assert '<span class="reason">The buyer has no email address.</span>' in page
        assert "remind-dialog-title" not in page

    def test_each_reminder_is_listed_with_how_it_went(self) -> None:
        send_reminder(self.invoice)
        with without_stylesheet():
            send_reminder(self.invoice)

        page = self._drawn()
        day = f"{TODAY.day} {TODAY:%b}"

        assert f"Reminder sent to {self.buyer.email} on {day}." in page
        assert f"Reminder to {self.buyer.email} failed on {day}." in page

    def test_reminders_stay_listed_once_paid(self) -> None:
        send_reminder(self.invoice)
        Invoice.objects.filter(pk=self.invoice.pk).update(paid_on=TODAY)

        assert f"Reminder sent to {self.buyer.email}" in self._drawn()


class BellTests(ReminderTestCase):
    """The bell's line for an overdue invoice offers Remind buyer, leading to its page."""

    def _line(self) -> notifications.Notification:
        (line,) = [each for each in notifications.current(self.user, TODAY) if each.kind == notifications.Kind.INVOICE]
        return line

    def test_an_overdue_invoice_s_line_leads_to_its_reminder(self) -> None:
        assert self._line().remind_url == f"{self._page()}#remind"

    def test_a_buyer_with_no_address_gets_no_remind_buyer(self) -> None:
        self.buyer.email = ""
        self.buyer.save()

        assert self._line().remind_url == ""

    def test_the_list_draws_it_under_the_line(self) -> None:
        body = self.client.get(reverse("notifications")).content.decode()

        assert (
            f'<a href="{self._page()}#remind" role="menuitem" class="btn btn-secondary btn-row">Remind buyer</a>'
            in body
        )

    def test_several_overdue_invoices_in_one_line_offer_none(self) -> None:
        """More than three are one line leading to the dashboard, which names no invoice."""
        for months_back in range(1, notifications.OVERDUE_LINES + 1):
            month = (self.invoice.period_start - datetime.timedelta(days=28 * months_back)).replace(day=1)
            earlier = store_invoice(self.contract, month=month)
            Invoice.objects.filter(pk=earlier.pk).update(state=Invoice.State.ISSUED, due_date=DUE)

        (line,) = [each for each in notifications.current(self.user, TODAY) if each.kind == notifications.Kind.INVOICES]

        assert line.remind_url == ""


class ContractWordingFormTests(MailTestCase):
    """The reminder's wording on the contract, written as the invoice email's is."""

    def _edit(self, *, emailed: bool = True, **overrides: str):  # noqa: ANN202
        data = {
            "name": "FENNWERK",
            **chosen_parties(self.user, "PL", "CH"),
            "max_working_days": "220",
            "working_hours_per_day": "8",
            "start_date": "2020-01-01",
            "end_date": "2030-12-31",
            "invoicing_enabled": "1",
            **({"email_invoices": "1"} if emailed else {}),
            **overrides,
        }
        return self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), data=data)

    def test_the_form_offers_both_fields_with_the_wording_an_empty_one_sends(self) -> None:
        page = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert 'name="reminder_email_subject"' in page
        assert 'name="reminder_email_body"' in page
        assert 'placeholder="Payment reminder: invoice {number}"' in page

    def test_its_hint_names_the_placeholders_but_a_corrected_invoice_s_number(self) -> None:
        """A reminder is never of a correction."""
        response = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        page = response.content.decode()
        hint = page[page.index('id="hint-reminder-body"') :]
        hint = hint[: hint.index("</div>")]

        assert "{buyer_name}" in hint
        assert "{corrected_number}" not in hint

    def test_wording_is_stored_as_typed(self) -> None:
        """A textarea posts CRLF, which is stored as the newlines that were typed."""
        self._edit(
            reminder_email_subject="Overdue: {number}", reminder_email_body="Dear {buyer_name},\r\n\r\nPlease pay."
        )

        self.contract.refresh_from_db()

        assert self.contract.reminder_email_subject == "Overdue: {number}"
        assert self.contract.reminder_email_body == "Dear {buyer_name},\n\nPlease pay."

    def test_a_placeholder_nothing_fills_in_is_refused(self) -> None:
        response = self._edit(reminder_email_subject="Overdue: {reference}", reminder_email_body="Yours, {director}")

        self.contract.refresh_from_db()

        assert {"reminder_email_subject", "reminder_email_body"} <= response.context["errors"].keys()
        assert self.contract.reminder_email_subject == ""
        assert self.contract.reminder_email_body == ""

    def test_a_corrected_invoice_s_number_is_refused_in_a_reminder_but_not_in_the_invoice_email(self) -> None:
        """A reminder is never of a correction, so it would always be empty there."""
        response = self._edit(
            invoice_email_body="Corrects {corrected_number}.", reminder_email_body="Corrects {corrected_number}."
        )

        errors = response.context["errors"]

        assert "invoice_email_body" not in errors
        assert errors["reminder_email_body"].startswith("Unknown placeholder {corrected_number}.")
        assert "{corrected_number}" not in errors["reminder_email_body"].partition("Use one of:")[2]

    def test_wording_hidden_with_email_invoices_off_is_kept(self) -> None:
        self.contract.reminder_email_body = "Please pay {number}."
        self.contract.save()

        self._edit(emailed=False, reminder_email_body="")

        self.contract.refresh_from_db()

        assert self.contract.reminder_email_body == "Please pay {number}."
