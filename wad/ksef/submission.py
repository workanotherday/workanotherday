from __future__ import annotations

import datetime
import hashlib
from typing import TYPE_CHECKING

from django.db import transaction
from ksef2 import KSeFValidationError

from wad import vat_exemption
from wad.calendar_utils import now_in_poland
from wad.invoicing import restate_payment, sale_refusal, to_domain, unfinished_lines
from wad.ksef import fa3
from wad.ksef.validation import validate
from wad.models import Invoice
from wad.schema import SchemaValidationError

if TYPE_CHECKING:
    from django.db.models import QuerySet


class InvoiceStateError(Exception):
    """Raised when an invoice is not in a state that allows what was asked of it."""


def freeze(record: Invoice) -> None:
    """Render the invoice to FA(3) and keep the bytes, so retries send the same invoice.

    The timestamp inside the XML is stored the first time and reused afterwards. Taking a
    fresh one per attempt would change the bytes, and with them the digest the
    verification code resolves to - which is how one invoice quietly becomes two.

    Already-frozen invoices are left alone, except a draft KSeF never got, whose bytes were made
    before the application changed what a file states (`_frozen`). Validation happens here because a rejected
    invoice is not an issued one, and KSeF explains its rejections poorly.

    Other requests run meanwhile, on other threads. The bytes are stored only
    where the invoice still has none to keep and still renders to them, checked under the write lock
    the transaction takes: another request may have frozen it first, in which case its bytes
    are the ones kept, or edited it, in which case these describe an invoice that no longer
    exists.

    Raises InvoiceStateError when the invoice changed while it was being frozen, or has a line
    without a description or at 0, which it is not issued with, and SchemaValidationError when FA(3)
    cannot state it.
    """
    if _frozen(record):
        return

    # In UTC, as the invoice states when it was made.
    frozen_at = now_in_poland().astimezone(datetime.UTC)
    xml = _rendered(record, frozen_at)
    validate(xml)

    with transaction.atomic():
        current = Invoice.objects.get(pk=record.pk)
        if not _frozen(current):
            # Asked of the lines the bytes are checked against, under the same lock: a line
            # saved at 0 since the page refused it would otherwise go out in both renders.
            unfinished = unfinished_lines(current)
            if unfinished:
                raise InvoiceStateError(unfinished)

            if _rendered(current, frozen_at) != xml:
                message = f"Invoice {record.number} changed while it was being prepared. Try again."
                raise InvoiceStateError(message)

            Invoice.objects.filter(pk=record.pk).update(
                xml=xml,
                xml_sha256=hashlib.sha256(xml).hexdigest(),
                frozen_at=frozen_at,
            )

    record.refresh_from_db()


def _frozen(record: Invoice) -> bool:
    """Whether the invoice has the bytes it is to be sent with.

    Bytes KSeF may hold are kept whatever the invoice now renders to (`Invoice.keeps_file`). Those of
    any other draft are kept only while it still renders to them. Replacing them issues nothing twice,
    as KSeF never got them: the draft was not sent, its send did not reach KSeF (`release_claim`), or
    it was only rehearsed, in another KSeF.
    """
    if not record.xml or record.frozen_at is None:
        return False

    return record.keeps_file or _rendered(record, record.frozen_at) == bytes(record.xml)


def _rendered(record: Invoice, frozen_at: datetime.datetime) -> bytes:
    """The invoice as FA(3) XML. The library's own refusal to build it is raised as the schema's is,
    so it is never taken for an answer from KSeF, which has not been asked."""
    try:
        return fa3.render(to_domain(record), frozen_at)
    except KSeFValidationError as error:
        raise SchemaValidationError(str(error), (error.field_path,) if error.field_path else ()) from error


def claim_for_sending(record: Invoice, *, demo_real_ksef: bool = False) -> None:
    """Take exclusive ownership of sending this invoice, to the KSeF the caller chose for it.

    The state change is a single conditional UPDATE, so when two requests arrive
    together exactly one of them proceeds. Row locking is not used as the guard because
    SQLite ignores it.

    The change commits before KSeF is contacted, so a send that dies mid-flight leaves
    the record in SENDING, waiting to be resolved by asking KSeF what became of it.

    Only the bytes this record holds can be claimed. An edit landing between the freeze and
    the claim discards them, and what would go to KSeF then is not what was validated, or
    nothing at all. Nor can an invoice that can't be issued here since it was checked (`sale_refusal`), its
    buyer said to be a private person or its contract's ryczałt rate changed, which its bytes don't show.

    The references of an earlier send are cleared with the claim, such as those of a refused
    invoice edited back to a draft. This send is resolved by its own references alone, and
    one it failed to get must not be stood in for by an earlier send's.

    An exempt invoice's limit is asked about again under the write lock the claim is made under, counting
    those being sent, so of two sent at the same time only one can take the last of it.

    Which KSeF it goes to, on the demo (`Invoice.demo_real_ksef`), is written with the claim, so
    no send is in flight without the KSeF it is in flight to.

    Only what the claim wrote is set on the record, so it stays a record of this send
    (_this_send) whatever happens to the invoice once the UPDATE has committed.

    Raises InvoiceStateError when the invoice is not waiting to be sent, no longer holds
    the bytes this record was frozen with, can't be issued here, or is over that limit.
    """
    claim = {
        "state": Invoice.State.SENDING,
        "sent_at": now_in_poland(),
        "error": "",
        "session_reference": "",
        "invoice_reference": "",
        "session_state": "",
        "demo_real_ksef": demo_real_ksef,
    }
    with transaction.atomic():
        stored = Invoice.objects.get(pk=record.pk)
        if refusal := sale_refusal(stored) or vat_exemption.refusal(stored):
            raise InvoiceStateError(refusal)

        claimed = Invoice.objects.filter(pk=record.pk, state=Invoice.State.DRAFT, xml_sha256=record.xml_sha256).update(
            **claim
        )

    if not claimed:
        record.refresh_from_db()
        if record.state == Invoice.State.DRAFT:
            message = f"Invoice {record.number} changed while it was being sent. Try again."
            raise InvoiceStateError(message)

        message = f"Invoice {record.number} {record.state_phrase}."
        raise InvoiceStateError(message)

    for field, value in claim.items():
        setattr(record, field, value)


def record_session(
    record: Invoice,
    *,
    session_reference: str = "",
    invoice_reference: str = "",
    session_state: str = "",
) -> None:
    """Store what KSeF handed back, which is what makes an interrupted send resolvable.

    Only the parts supplied are written, so a later step does not erase an earlier one.

    Only onto the send this record was loaded in (_this_send), which is what the references
    belong to. Only the written fields are set on the record, so it stays a record of that send
    for whatever its caller writes next.

    Raises InvoiceStateError when that send is over, and writes nothing. The record is
    refreshed first, so the caller reports where the invoice stands now.
    """
    supplied = {
        field: value
        for field, value in (
            ("session_reference", session_reference),
            ("invoice_reference", invoice_reference),
            ("session_state", session_state),
        )
        if value
    }
    if not _this_send(record).update(**supplied):
        record.refresh_from_db()
        message = f"Invoice {record.number} changed while it was with KSeF. Nothing was recorded."
        raise InvoiceStateError(message)

    for field, value in supplied.items():
        setattr(record, field, value)


def record_acceptance(record: Invoice, *, ksef_number: str, upo: str) -> None:
    """Record that KSeF accepted the invoice and assigned it a number.

    Acceptance is what issues a correction, so it is also the moment the invoice it corrects
    is owed a different amount than before. Restating the payment afterwards rather than as
    part of settling, because the outcome has to be recorded whatever comes of the arithmetic
    that follows it.
    """
    _settle(record, Invoice.State.ACCEPTED, ksef_number=ksef_number, upo=upo, error="")
    restate_payment(record)


def record_duplicate(record: Invoice, *, ksef_number: str) -> None:
    """Record an invoice KSeF already held, under the number it was accepted with before.

    KSeF gives the repeated send no receipt, so the reference one is asked for by is dropped
    (`Invoice.awaits_upo`).
    """
    _settle(record, Invoice.State.ACCEPTED, ksef_number=ksef_number, invoice_reference="", error="")
    restate_payment(record)


def record_upo(record: Invoice, upo: str) -> None:
    """Keep the receipt of an accepted invoice that had none."""
    Invoice.objects.filter(pk=record.pk, state=Invoice.State.ACCEPTED, upo="").update(upo=upo)

    record.refresh_from_db()


def record_no_upo(record: Invoice) -> None:
    """Drop the reference of an accepted invoice KSeF has no receipt for, so none is asked for again."""
    Invoice.objects.filter(pk=record.pk, state=Invoice.State.ACCEPTED, upo="").update(invoice_reference="")

    record.refresh_from_db()


def record_rejection(record: Invoice, *, error: str) -> None:
    """Record that KSeF refused the invoice, which means it was never issued.

    Saving it again, changed or not, returns it to a draft, to be sent again.
    """
    _settle(record, Invoice.State.REJECTED, error=error)


def release_claim(record: Invoice, *, error: str) -> None:
    """Return an invoice to DRAFT after a send that did not reach KSeF.

    Only correct when KSeF cannot hold the invoice: the send recorded no session, which it
    does before uploading, or the one it recorded is closed and holds nothing of it. Sending
    it again then risks nothing, and leaving it in flight would strand it: nothing could
    resolve it and nothing could send it.

    Deliberately silent when the invoice has already moved on, because this runs while
    handling a failure and must not replace the error that caused it. Moved on includes a
    later send of it (_this_send), which this failure says nothing about, and a session
    recorded since this record was loaded, which the invoice may have been uploaded into.
    """
    _this_send(record).filter(session_reference=record.session_reference).update(
        state=Invoice.State.DRAFT,
        error=error,
        sent_at=None,
    )

    record.refresh_from_db()


def record_unresolved_failure(record: Invoice, *, error: str) -> None:
    """Note a send that failed without revealing whether KSeF accepted the invoice.

    The record deliberately stays in SENDING. A transport failure says nothing about
    what KSeF did with the invoice, and treating it as a failure would invite a resend
    that issues the invoice twice. Resolving it means querying KSeF.

    Only onto its own send (_this_send): a recorded failure is what lets resolving close a
    send's session, and a later send of the invoice may still be using its own.
    """
    _this_send(record).update(error=error)

    record.refresh_from_db()


def _this_send(record: Invoice) -> QuerySet[Invoice]:
    """The invoice while it is still in the send this record was loaded in.

    A send is told apart from a later one by when it was claimed. Asking KSeF takes a while,
    and meanwhile the invoice can be released and sent again; what was learnt about the
    earlier send must not be written onto the later one.
    """
    return Invoice.objects.filter(pk=record.pk, state=Invoice.State.SENDING, sent_at=record.sent_at)


def _settle(record: Invoice, state: str, **fields: str) -> None:
    settled = _this_send(record).update(
        state=state,
        settled_at=now_in_poland(),
        **fields,
    )

    record.refresh_from_db()
    if not settled:
        message = f"Invoice {record.number} {record.state_phrase}."
        raise InvoiceStateError(message)
