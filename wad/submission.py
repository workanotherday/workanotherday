"""Moving a document filed with the Ministry of Finance through its states, whichever it is.

A JPK_EWP (`Filing`), a PIT-28 (`TaxReturn`), a VAT-UE (`VatUeReturn`) and a JPK_V7M (`VatReturn`)
are each a `TaxDocument`, claimed for sending, given the gateway's reference, and settled as filed or
refused, and what makes that safe is the same for all of them: every change is a single
conditional UPDATE, and what one send learns is written onto that send alone. Each function works
on the record it is handed, through its own model, and on the period the record says it is for
(`TaxDocument.period`): a year, or a year's month.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Exists, F, OuterRef

from wad import jpk, jpk_v7m, pit28, vatue
from wad.calendar_utils import POLAND_TZ, now_in_poland
from wad.models import EdeklaracjeDocument, Filing, TaxReturn, VatReturn, VatUeReturn

if TYPE_CHECKING:
    from types import ModuleType

    from django.db.models import QuerySet

    from wad.models import TaxDocument

# Longer than any send takes to get its reference from the gateway: a claim with no reference
# after this died on the way, and is released so its period and its document are not held by it.
CLAIM_LAPSES = datetime.timedelta(minutes=15)

# Longer than any document the gateway kept should take to settle, minutes on the test gateway. A
# document held longer may have a reference the gateway lost, which it answers "Brak dokumentu" for
# for good, so its reader may settle it by hand from what e-Urząd Skarbowy shows.
LONG_WAIT = datetime.timedelta(days=1)

# Longer than a session of the JPK gateway can still take the document it was opened for. The key that
# lets the document into the gateway's storage lives for the session's `TimeoutInSec`, 15 minutes in the
# specification's examples, and it is the send itself, over within minutes, that closes the session. One
# that stalled for this long is stopped before it does (`renew_claim`).
SESSION_LAPSES = datetime.timedelta(hours=1)


class FilingStateError(Exception):
    """Raised when a document is not in a state that allows what was asked of it."""


def lapsed(model: type[TaxDocument]) -> str:
    """What a document whose send lapsed says, put back to unsent."""
    return model.LAPSED


# The module that renders and reads each kind of document. The JPK gateway takes the kinds that are
# not e-Deklaracje's, and sends one by what its module states of the form: `FORM_CODE`, `SYSTEM_CODE`
# and `SCHEMA_VERSION`, `filename_of` the document, and what is `missing_for` its seller. The fake
# gateway checks one it receives against the module's `SCHEMA`, told by its `NAMESPACE`.
FORMS: dict[type[TaxDocument], ModuleType] = {
    Filing: jpk,
    TaxReturn: pit28,
    VatUeReturn: vatue,
    VatReturn: jpk_v7m,
}

# Every kind of document, and the ones e-Deklaracje takes: each is sent whole in the call that
# answers with its reference, so one whose send lost its answer may have arrived.
DOCUMENTS: tuple[type[TaxDocument], ...] = tuple(FORMS)
EDEKLARACJE_DOCUMENTS: tuple[type[EdeklaracjeDocument], ...] = (TaxReturn, VatUeReturn)


def is_correction(record: TaxDocument) -> bool:
    """Whether a document was produced as a correction, as its form says: by its CelZlozenia, or
    for a VAT-UE by being a VAT-UEK. One recorded by hand holds no document to say so, and counts
    as a first filing."""
    if not record.xml:
        return False

    form = FORMS[type(record)]

    return form.purpose_of(bytes(record.xml)) == form.Purpose.CORRECTION


def claim_for_sending(record: TaxDocument) -> None:
    """Take exclusive ownership of sending this document.

    The state change is a single conditional UPDATE, so when two requests arrive together
    exactly one of them proceeds. Row locking is not the guard because SQLite ignores it.

    It commits before the gateway is contacted, so a send that dies mid-flight leaves the
    record in SENDING to be resolved by asking the gateway what became of it rather than by
    sending the same document again - which is a second submission for a period, whatever it
    was meant to be.

    A document the gateway refused may be claimed again: a refusal is the outcome of a
    submission that did not take, so the reason it was refused is cleared along with the
    reference the refusal came under.

    The same UPDATE holds the period as a whole: no document is claimed while another of the
    period is with the gateway, whose fate decides what this one would be, and none whose purpose
    the period no longer has - a first filing once another was filed, here or by hand, or a
    correction of nothing filed - nor one its own model refuses (`claim_condition`): a month's
    correction produced against a filed document another has superseded since, or a JPK_V7M whose
    carried VAT has changed. The seller is read again in the same transaction, which on this database
    takes the write lock first, as which month a JPK_V7M carries from turns on its settings.

    Only what the claim wrote is set on the record, so it stays a record of this send
    (_this_send) whatever happens to the document once the UPDATE has committed.

    Raises FilingStateError when the document is not one that can be sent.
    """
    model = type(record)
    # In every period: a JPK_V7M's claim asks whether one of the month before is on its way too.
    release_lapsed_claims(model, record.seller.pk)  # ty: ignore[missing-attribute]

    period = {field: OuterRef(field) for field in record.period}
    others = model.objects.filter(seller=OuterRef("seller"), **period).exclude(pk=OuterRef("pk"))
    filed = Exists(others.filter(state=model.State.FILED))
    correction = is_correction(record)

    claim = {"state": model.State.SENDING, "sent_at": now_in_poland(), "reference_number": "", "error": ""}
    counted = {"sends": F("sends") + 1} if issubclass(model, EdeklaracjeDocument) else {}
    with transaction.atomic():
        record.seller.refresh_from_db()  # ty: ignore[missing-attribute]
        claimed = (
            model.objects.filter(pk=record.pk, state__in=model.SENDABLE_STATES)
            .exclude(Exists(others.filter(state=model.State.SENDING)))
            .filter(filed if correction else ~filed)
            .filter(record.claim_condition(correction=correction))
            .update(**claim, **counted)
        )

    if not claimed:
        record.refresh_from_db()
        raise FilingStateError(_unclaimable(record, correction=correction))

    for field, value in claim.items():
        setattr(record, field, value)


def _unclaimable(record: TaxDocument, *, correction: bool) -> str:  # noqa: PLR0911
    """Why a document could not be claimed for sending, read after the claim was refused."""
    model = type(record)
    if not record.is_sendable:
        return f"{record.title} {record.state_phrase}."

    period = model.objects.filter(seller=record.seller, **record.period).exclude(pk=record.pk)  # ty: ignore[missing-attribute]
    if period.filter(state=model.State.SENDING).exists():
        return f"The Ministry is still processing another {model.NOUN} for {record.period_name}."

    filed = period.filter(state=model.State.FILED).exists()
    if correction and filed and record.is_on_stale_baseline():
        return (
            f"Another {record.title} was filed after this correction was produced. Delete the correction and "
            "produce it again."
        )

    if correction == filed and (reason := record.claim_refusal()):
        return reason

    # Read again: another document may have been refused since it stood in the way.
    if correction == filed:
        return f"Another {model.NOUN} for {record.period_name} has changed in the meantime. Send it again."

    if correction:
        return (
            f"This {model.NOUN} is a correction, and nothing is filed for {record.period_name}. "
            "Delete it and produce it again."
        )

    return f"{record.title} is already filed. Delete this {model.NOUN} and produce it again as a correction."


def before_now(delta: datetime.timedelta) -> datetime.datetime:
    """`delta` before now, taken off in UTC: taken off Polish wall time, it would be an hour off
    across a change of summer time."""
    return now_in_poland().astimezone(datetime.UTC) - delta


def release_lapsed_claims(model: type[TaxDocument], seller_pk: object, **period: int) -> None:
    """Return the period's claims that never got a reference to being unsent, or the seller's in
    every period where `period` names none, as release_claim does for a send that failed before the
    gateway answered.

    A send whose worker died between its claim and the gateway's reference leaves its document
    with nothing to ask about; left in flight it could be neither asked after, sent, recorded
    nor deleted, and it would hold its period besides. A worker that comes back after its claim was
    released finds it gone when it records its reference, and stops before uploading.

    The lapse is taken off in UTC (`before_now`), so a claim made a moment ago is not released
    across a change of summer time.
    """
    claims = model.objects.filter(
        seller_id=seller_pk,
        state=model.State.SENDING,
        reference_number="",
        sent_at__lt=before_now(CLAIM_LAPSES),
        **period,
    )

    released: dict[str, object] = {"state": model.State.PRODUCED, "sent_at": None, "error": lapsed(model)}
    # An e-Deklaracje return goes whole in the call its reference answers, so one whose claim
    # lapsed may be with the Ministry.
    if issubclass(model, EdeklaracjeDocument):
        released["may_have_arrived"] = True

    claims.update(**released)


def record_reference(record: TaxDocument, *, reference_number: str) -> bool:
    """Store the reference the gateway gave, which is what makes an interrupted send resolvable.

    Written the moment it comes back and before anything is uploaded. Everything after this
    point can be asked about; anything that fails before it never reached the gateway at all.

    Only onto this send's own claim, still standing (_this_send): one released meanwhile
    (release_lapsed_claims) answers False, and nothing is uploaded under it, whether the
    document is unsent again or already claimed by a later send. Only the reference is set on
    the record, so it stays a record of this send for whatever its caller writes next.
    """
    if not _this_send(record).update(reference_number=reference_number):
        _reload(record)
        return False

    record.reference_number = reference_number

    return True


def renew_claim(record: TaxDocument) -> bool:
    """Date the send again as it is about to hand the document over, and say whether it still may.

    A JPK session left open for `SESSION_LAPSES` counts as broken off, and the file in it is unsent
    again, to delete or send again. A send that stalled for so long after its upload must not close
    the session after that, so it asks first; one still holding the file holds it for as long again.
    """
    now = now_in_poland()
    if not _this_send(record).update(sent_at=now):
        _reload(record)
        return False

    record.sent_at = now

    return True


def record_acceptance(
    record: TaxDocument, *, upo: str, filed_on: datetime.date | None = None, reference_number: str = ""
) -> None:
    """Record that the gateway processed the document and issued a receipt.

    The filing date is `filed_on` where the receipt states the day the document arrived, as
    e-Deklaracje's does. Otherwise it is the day the document was handed over rather than the day
    the receipt was collected: processing runs for as long as it runs, and a deadline is met by
    submitting. Taken in Polish civil time, which is the calendar every deadline here is on.

    There is a send time to read because only a document in flight can be accepted, and being
    in flight is what claiming it for sending stamped.

    `reference_number`, where given, replaces the one the send got: a document sent again is
    answered with the receipt of the original, whose reference is the one that stands.
    """
    fields: dict[str, object] = {"reference_number": reference_number} if reference_number else {}
    _settle(
        record,
        record.State.FILED,
        upo=upo,
        filed_on=filed_on or record.sent_at.astimezone(POLAND_TZ).date(),  # ty: ignore[missing-union-attribute]
        error="",
        **fields,
    )


def record_rejection(record: TaxDocument, *, error: str, **fields: object) -> None:
    """Record that the gateway refused the document, which means the period is still unfiled.

    The bytes stay exactly as they were. A refusal is usually about who is filing rather than
    about what is in the document - authorising data that do not match, most of all - so the
    same document is what goes again once the cause is fixed. `fields` are any others of the
    record's own model the refusal settles.
    """
    _settle(record, record.State.REJECTED, error=error, **fields)


def release_claim(record: TaxDocument, *, error: str, **fields: object) -> None:
    """Return a document to being unsent after an attempt that handed nothing over.

    Only correct when the gateway never gave a reference, as leaving it in flight would strand it,
    with nothing to resolve it by and nothing able to send it, or when the JPK gateway says the
    session it gave one for was never closed. For a JPK_EWP nothing was submitted then. An
    e-Deklaracje return goes whole in the request its reference answers, so one whose answer was
    lost is released marked as one that may have arrived (`fields`), and sending it again is safe
    because the gateway answers an identical return with the original's UPO.

    Deliberately silent when the record has already moved on, because this runs while
    handling a failure and must not replace the error that caused it. Moved on includes a
    later send of the document (_this_send), which this failure says nothing about. `fields`
    are any others of the record's own model the release sets.
    """
    _this_send(record).update(
        state=record.State.PRODUCED,
        sent_at=None,
        error=error,
        **fields,
    )

    _reload(record)


def waited_long(document: TaxDocument) -> bool:
    """Whether the gateway has held a document for longer than any send should take to settle
    (`LONG_WAIT`), which is when the reader may settle it by hand from what the tax office shows."""
    return document.is_in_flight and document.sent_at is not None and document.sent_at < before_now(LONG_WAIT)


def record_long_wait(document: TaxDocument, *, sent: str, filed_on: datetime.date | None, upo: str) -> bool:
    """Settle by hand a document the gateway has held for longer than `LONG_WAIT`: filed, as the tax
    office shows it, or not sent, to send again. Only the send the form was drawn for, which it
    names by its reference (`sent`), and only while it is still held. Says whether it was settled.

    What the gateway may still answer for the send is no longer asked about: the record is the
    reader's now, as a document sent elsewhere is.
    """
    model = type(document)
    settled: dict[str, object] = {
        "filed_on": filed_on,
        "upo": upo,
        "state": model.State.FILED if filed_on else model.State.PRODUCED,
        "reference_number": "",
        "sent_at": None,
        "error": "",
    }
    # e-Deklaracje gave the return a reference, so it has it: one marked as not sent goes again to
    # learn what became of it. The JPK gateway refuses a file identical to one it took (407, 411).
    if isinstance(document, EdeklaracjeDocument):
        settled["may_have_arrived"] = filed_on is None

    held = model.objects.filter(
        pk=document.pk,
        state=model.State.SENDING,
        reference_number=sent,
        sent_at__lt=before_now(LONG_WAIT),
    )

    return bool(held.update(**settled))


def record_unresolved_failure(record: TaxDocument, *, error: str) -> None:
    """Note an attempt that failed without revealing what the gateway made of the document.

    The record deliberately stays in flight. Losing the connection after the gateway gave a
    reference says nothing about whether the document was stored, and treating it as a failure
    would invite a second submission for the same period. Resolving it means asking for its
    status.

    Only onto its own send (_this_send): a later send of the document is a send of its own.
    """
    _this_send(record).update(error=error)

    _reload(record)


def _this_send(record: TaxDocument) -> QuerySet[TaxDocument]:
    """The document while it is still in the send this record was loaded in.

    A send is told apart from a later one by when it was claimed, or renewed (renew_claim). Getting a reference,
    uploading and asking for a status each take a while, and meanwhile the document can be
    released or settled and sent again; what was learnt about the earlier send must not be
    written onto the later one.
    """
    model = type(record)

    return model.objects.filter(pk=record.pk, state=model.State.SENDING, sent_at=record.sent_at)


def _settle(record: TaxDocument, state: str, **fields: object) -> None:
    settled = _this_send(record).update(state=state, **fields)

    reread(record)

    if not settled:
        message = f"{record.title} {record.state_phrase}."
        raise FilingStateError(message)


def reread(record: TaxDocument) -> None:
    """Read the document and its seller again, as they are now.

    Raises FilingStateError for a document deleted meanwhile.
    """
    if not _reload(record):
        message = f"{record.title} was deleted."
        raise FilingStateError(message)


def _reload(record: TaxDocument) -> bool:
    """Read the document again, and say whether it is still there: its seller can be deleted while a
    send whose claim lapsed is still waiting for the gateway."""
    try:
        record.refresh_from_db()
    except type(record).DoesNotExist:
        return False

    return True
