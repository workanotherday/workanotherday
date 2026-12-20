from __future__ import annotations

import datetime
import hashlib
import logging
import smtplib
import string
from email.utils import formataddr, make_msgid, parseaddr
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.mail import EmailMessage

from wad.calendar_utils import POLAND_TZ, today_in_poland
from wad.contract_page import late
from wad.documents import RenderError, invoice_pdf
from wad.models import DefaultMailLimit, Delivery, Invoice, InvoiceEmail, MailLimit, PaymentReminder

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from django.contrib.auth.models import User

logger = logging.getLogger(__name__)


def mail_available() -> bool:
    """Whether a message sent from this instance reaches its recipient.

    An instance given no mail server to submit through falls back to printing the message,
    which is a way of seeing what would go out rather than a way of delivering it. On a local
    instance that is what is wanted, so it counts as sending; anywhere else nothing reaches the
    recipient, and the message only ever reaches a log.
    """
    return settings.MAIL_CONFIGURED or settings.LOCAL


def unconfigured_mail_reason() -> str:
    """Why this instance cannot send any invoice at all. Empty when it can.

    Without mail (`mail_available`) the invoice would be recorded as delivered on the strength
    of a message that only ever reached a log.

    That is the same answer for every invoice on the instance and it is settled by whoever
    deploys it, which is why the invoice's page then shows no email step at all rather than
    another thing wrong with this invoice; a send that reaches the server anyway is refused with
    this reason.
    """
    if not mail_available():
        return "Email is not available. Send the PDF to the buyer yourself."

    return ""


def undeliverable_reason(record: Invoice) -> str:
    """Why this invoice cannot be sent to its buyer. Empty when it can.

    Each is something its owner can go and put right, or wait out, so each is named rather than
    the button simply being absent.
    """
    if not record.is_issued:
        return f"Invoice {record.number} {record.state_phrase}."
    if not record.contract.email_invoices:
        return "Invoices for this contract are not emailed."
    if record.buyer is None or not record.buyer.email:
        return "The buyer has no email address."
    if record.seller is None or not record.seller.email:
        return "The seller has no email address."

    return demo_recipient_reason(record) or daily_limit_reason(record.user)


def default_emails_per_day() -> int:
    """How many invoice and reminder emails an account without its own limit can send in a day: the
    default staff set (`DefaultMailLimit`), or until then EMAILS_PER_DAY. Only where there is a limit.

    Each email goes from the instance's address under a name the account writes, to an address
    nobody confirmed, so the limit is what keeps an account from sending spam as the instance.
    """
    kept = DefaultMailLimit.objects.filter(pk=DefaultMailLimit.ONLY).values_list("per_day", flat=True).first()

    return settings.EMAILS_PER_DAY if kept is None else kept


def emails_per_day(user: User) -> int:
    """How many invoice and reminder emails the account can send in a day."""
    limit = MailLimit.objects.filter(user=user).first()

    return default_emails_per_day() if limit is None else limit.per_day


def sent_today(user: User) -> int:
    """How many invoice and reminder emails the account has sent since midnight in Poland.

    Only those handed over count: an attempt that failed reached nobody.
    """
    midnight = datetime.datetime.combine(today_in_poland(), datetime.time(), tzinfo=POLAND_TZ)

    return sum(
        kind.objects.filter(invoice__user=user, attempted_at__gte=midnight, error="").count()
        for kind in (Delivery, PaymentReminder)
    )


def daily_limit_reason(user: User) -> str:
    """Why the account cannot send another email today. Empty when it can, and always where there
    is no limit (EMAILS_PER_DAY)."""
    if settings.EMAILS_PER_DAY is None:
        return ""

    limit = emails_per_day(user)
    if sent_today(user) < limit:
        return ""

    if settings.SUPPORT_EMAIL:
        return (
            f"Daily limit of {limit} emails reached. "
            f"Try again tomorrow, or write to {settings.SUPPORT_EMAIL} for a higher limit."
        )

    return f"Daily limit of {limit} emails reached. Try again tomorrow."


def overdue(record: Invoice, today: datetime.date) -> bool:
    """Whether a reminder is for this invoice: its page shows it late, which is one whose payment
    can be recorded here, with something still owed on it once corrected."""
    return late(record, today) and record.total_after_corrections > 0


def unremindable_reason(record: Invoice, today: datetime.date) -> str:
    """Why the buyer cannot be reminded to pay this invoice. Empty when they can.

    Only an invoice that is `overdue`. A reminder goes the way the invoice itself does, so
    whatever stops the invoice being mailed stops it too.
    """
    if record.paid_on is not None:
        return f"Invoice {record.number} is paid."
    if not overdue(record, today):
        return f"Invoice {record.number} is not overdue."

    return unconfigured_mail_reason() or undeliverable_reason(record)


def demo_recipient_reason(record: Invoice) -> str:
    """Why the demo will not mail this invoice's buyer. Empty when it will, and off the demo.

    The demo mails nobody but the account itself. The only address an account has is the one it logs
    in with, which its invitation proved, so a buyer anywhere else is an address nobody on the demo
    has shown is theirs. A plus-address of it ("you+buyer@example.com") reaches the same mailbox, so
    both are compared without their "+tag", and in lower case, as allauth keeps the login address.
    """
    if not settings.DEMO or record.buyer is None:
        return ""

    own = record.user.email
    if _mailbox(record.buyer.email) == _mailbox(own):
        return ""

    return f"The demo emails only you. Change the buyer's email to {own}."


def _mailbox(address: str) -> str:
    """The address in lower case with any "+tag" taken off its local part."""
    local, _, domain = address.lower().rpartition("@")

    return f"{local.split('+', 1)[0]}@{domain}"


def recipient(record: Invoice) -> str:
    """Where the invoice's email goes: the buyer's address, or on the demo the account's own.

    On the demo it is the login address as the account logs in with it, whatever the buyer's
    is: a buyer's that differs in case alone is another spelling of it, which a mail server may
    tell apart. Only a plus-address of it (`demo_recipient_reason`) goes as typed, so the
    visitor can filter it.
    """
    address = record.buyer.email if record.buyer else ""
    if not settings.DEMO:
        return address

    own = record.user.email
    if _mailbox(address) == _mailbox(own) and address.lower() != own.lower():
        return address

    return own


class MessageError(ValueError):
    """A covering message that cannot be written out for this invoice."""


def placeholder_values(record: Invoice) -> dict[str, str]:
    """What each placeholder in a contract's message stands for on this invoice.

    Every value is the invoice's own frozen copy rather than the party or contract as it now
    stands, so a message written today for an invoice issued last year names what that invoice
    named. `due_date` is empty where the invoice has no terms to state, which is a line the
    message is written without rather than one saying nothing. `corrected_number` is empty on
    an invoice that corrects nothing, for the same reason.
    """
    return {
        "number": record.number,
        "period": f"{record.period_start:%B %Y}",
        "issue_date": f"{record.issue_date:%-d %B %Y}",
        "due_date": f"{record.due_date:%-d %B %Y}" if record.due_date else "",
        "seller_name": record.seller_name,
        "buyer_name": record.buyer_name,
        # The originally issued document rather than the one immediately corrected, which is
        # what a korekta of a korekta still names and what the generated subject says.
        "corrected_number": record.original.number if record.is_correction else "",
    }


# In the order the help text lists them, which is the order they are most likely wanted in.
PLACEHOLDERS = (
    "number",
    "period",
    "issue_date",
    "due_date",
    "seller_name",
    "buyer_name",
    "corrected_number",
)

# What a reminder's wording may use. A correction is never reminded, so the number of the invoice
# one corrects would always be empty.
REMINDER_PLACEHOLDERS = tuple(name for name in PLACEHOLDERS if name != "corrected_number")


def message_template_error(template: str, placeholders: tuple[str, ...] = PLACEHOLDERS) -> str:
    """Why this subject or body cannot be filled in for an invoice with `placeholders`. Empty when
    it can.

    Checked where the template is written rather than where it is used: a misspelt name found
    at sending time is found by an invoice that did not go out, and the only person who can
    put it right is not the one waiting for it.
    """
    try:
        parsed = [(name, spec or conversion) for _, name, spec, conversion in string.Formatter().parse(template)]
    except ValueError:
        return "Unmatched brace. To show a brace, type {{ or }}."

    fields = [name for name, _ in parsed if name is not None]
    named = ", ".join(f"{{{name}}}" for name in placeholders)

    if any(name == "" for name in fields):
        return "Put a placeholder name inside {}, such as {number}."

    unknown = sorted({name for name in fields if name not in placeholders})
    if unknown:
        spelt = ", ".join(f"{{{name}}}" for name in unknown)
        kind = "placeholder" if len(unknown) == 1 else "placeholders"
        return f"Unknown {kind} {spelt}. Use one of: {named}."

    # A name is only half of a replacement field. What can follow it - a conversion, a format
    # specification, a nested field of its own - is refused whole, and nothing is filled in to find
    # out what one does: every value is text already written out, and a width could ask for as much
    # text as the machine has memory. Wording without any fills in whatever the values are.
    formatted = ", ".join(f"{{{name}}}" for name in dict.fromkeys(name for name, extra in parsed if extra))
    if formatted:
        return f"Placeholders can't take a format. Write them as {formatted}."

    return ""


def _render(template: str, record: Invoice) -> str:
    """Fill a contract's own wording in for this invoice."""
    reason = message_template_error(template)
    if reason:
        raise MessageError(reason)

    return template.format_map(placeholder_values(record))


# What the message is called where the contract gives no wording of its own, filled in as its own
# wording is. The contract form shows the first as what an empty subject sends.
DEFAULT_SUBJECT = "Invoice {number} from {seller_name}"
CORRECTION_SUBJECT = "Correction invoice {number} to invoice {corrected_number}"


def default_body(*, due: bool, correction: bool = False) -> str:
    """The message where the contract gives no wording of its own, filled in as its own wording is.

    Deliberately short: the invoice states its own terms and they have to be read off the
    document rather than off a covering note, which carries no legal weight and can only come to
    disagree with it. The due date is a line only where the invoice states one. The contract form
    shows it as what an empty message sends.
    """
    lines = [f"{'Correction invoice' if correction else 'Invoice'} {{number}} is attached.", "", "Issued: {issue_date}"]
    if due:
        lines.append("Due: {due_date}")
    lines += ["", "{seller_name}"]

    return "\n".join(lines)


def _subject(record: Invoice) -> str:
    """What the message is called, in the contract's own words where it gives any."""
    default = CORRECTION_SUBJECT if record.is_correction else DEFAULT_SUBJECT

    return _render(record.contract.invoice_email_subject or default, record)


def _body(record: Invoice) -> str:
    """What the message says, the document itself being the attachment.

    A contract can carry its own wording, which is what a client who has asked for a reference
    or an addressee in the covering note is answered with. What it says is the contract's
    business; what the invoice is owed for and by when is the document's, and remains so.
    Where the contract says nothing, `default_body`.
    """
    default = default_body(due=record.due_date is not None, correction=record.is_correction)

    return _render(record.contract.invoice_email_body or default, record)


def send_invoice(record: Invoice) -> Delivery:
    """Mail the invoice to its buyer, and record that it went.

    One row per attempt, written whichever way the attempt went: a failure is why an invoice
    is still undelivered, and losing it would leave the page unable to say so.

    Nothing here reports that the buyer read it, or even that any server past the first one
    accepted it. What is recorded is that this application handed the message over and
    nothing objected, which is as much as SMTP can be asked.
    """
    reason = unconfigured_mail_reason() or undeliverable_reason(record)
    if reason:
        raise ValueError(reason)

    return _mail(record, Delivery(invoice=record, recipient=recipient(record)), _subject, _body)


# What a reminder is called and says where the contract gives no wording of its own, filled in as
# its own wording is. The contract form shows both as what an empty field sends. Short, as the
# invoice's own message is: the invoice attached states what is owed, by when and where to pay it.
# Payments are recorded here by hand, so the message allows for one that crossed it.
# Late-payment interest and the EUR 40 compensation are left out: whether they apply depends on the law of
# the contract, so claiming them is for the user to write.
REMINDER_SUBJECT = "Payment reminder: invoice {number}"
REMINDER_BODY = (
    "Invoice {number} is overdue. Please arrange payment. A copy is attached.\n\n"
    "If you have already paid, please ignore this email.\n\n"
    "{seller_name}"
)


def _reminder_subject(record: Invoice) -> str:
    """What a reminder is called, in the contract's own words where it gives any."""
    return _render(record.contract.reminder_email_subject or REMINDER_SUBJECT, record)


def _reminder_body(record: Invoice) -> str:
    """What a reminder says, in the contract's own words where it gives any."""
    return _render(record.contract.reminder_email_body or REMINDER_BODY, record)


def send_reminder(record: Invoice) -> PaymentReminder:
    """Remind the buyer to pay an overdue invoice, with the invoice attached again, and record
    that it went: one row per attempt, as for the invoice itself (`send_invoice`).

    The corrections issued against it go along after it, in the order they were issued: what is
    owed is the invoice as corrected, which the invoice alone no longer states.
    """
    reason = unremindable_reason(record, today_in_poland())
    if reason:
        raise ValueError(reason)

    attempt = PaymentReminder(invoice=record, recipient=recipient(record))

    return _mail(record, attempt, _reminder_subject, _reminder_body, also=record.issued_corrections)


def _mail[Attempt: InvoiceEmail](
    record: Invoice,
    attempt: Attempt,
    subject_of: Callable[[Invoice], str],
    body_of: Callable[[Invoice], str],
    *,
    also: Sequence[Invoice] = (),
) -> Attempt:
    """Mail the buyer the message `subject_of` and `body_of` write for the invoice, with the
    invoice attached and the documents `also` names after it, and save `attempt` saying how it
    went. Its digest is the invoice's own document's."""
    reply_address = record.seller.email if record.seller else ""
    # The setting may carry a display name of its own ("Work Another Day <invoices@...>"), which
    # the seller's name replaces here.
    sender = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]

    # Written before the document is printed, both because it is the cheaper of the two and
    # because a contract holding wording that cannot be filled in is an attempt like any
    # other: the page has to be able to say that is why nothing went.
    try:
        subject = subject_of(record)
        body = body_of(record)
    except MessageError as error:
        logger.exception("No covering message to send for invoice %s", record.number)
        attempt.error = str(error)
        attempt.save()
        return attempt

    try:
        pdf = invoice_pdf(record)
        documents = [(document.number, invoice_pdf(document)) for document in also]
    except RenderError as error:
        logger.exception("No document to send for invoice %s", record.number)
        attempt.error = str(error)
        attempt.save()
        return attempt

    # Minted here rather than read back afterwards. Django builds a fresh message every time
    # it is asked for one and stamps a new identifier on each, so an identifier read after
    # sending would be one that was never sent - useless for finding the message again.
    message_id = make_msgid(domain=sender.rpartition("@")[2])

    message = EmailMessage(
        subject=subject,
        body=body,
        # From the instance's own address, which is the one its mail provider can sign for,
        # under the name the invoice was issued in. Reply-To is the seller's own address, so a
        # reply reaches a person rather than this application.
        #
        # formataddr quotes the display name, which is free text: a comma in it ("Kowalski,
        # Jan") would otherwise read as two addresses and fail while the header is built,
        # past the point where a failed send is recorded as one.
        from_email=formataddr((record.seller_name, sender)),
        reply_to=[formataddr((record.seller_name, reply_address))],
        to=[attempt.recipient],
        headers={"Message-ID": message_id},
    )
    message.attach(f"{record.number}.pdf", pdf, "application/pdf")
    for number, document in documents:
        message.attach(f"{number}.pdf", document, "application/pdf")

    attempt.pdf_sha256 = hashlib.sha256(pdf).hexdigest()

    # ValueError is what a header the message cannot carry comes out as: a party name holding a
    # newline is refused as BadHeaderError, and one that will not parse as a display name is
    # refused while the address is built. Both happen inside send(), so a name nobody validated
    # is an attempt like any other rather than a 500 with no record that it was made.
    #
    # Logged by the invoice's number and the error's type alone: the buyer's address is in the
    # attempt, and an SMTP error's text can name it too.
    try:
        message.send()
    except (smtplib.SMTPException, OSError, ValueError) as error:
        logger.error("Invoice %s not sent: %s", record.number, type(error).__name__)  # noqa: TRY400
        attempt.error = f"{type(error).__name__}: {error}"
        attempt.save()
        return attempt

    attempt.message_id = message_id
    attempt.save()

    return attempt
