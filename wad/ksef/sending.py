from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import re
import time
from typing import TYPE_CHECKING, cast

from django.conf import settings
from ksef2 import (
    Client,
    Environment,
    ExceptionCode,
    FormSchema,
    KSeFApiError,
    KSeFException,
    KSeFPermissionDeniedError,
    KSeFTransportError,
)

from wad.calendar_utils import now_in_poland
from wad.fakes import ksef as fake_ksef
from wad.ksef import submission, verification
from wad.models import Invoice, KsefEnvironment

if TYPE_CHECKING:
    from ksef2.clients import AuthenticatedClient, OnlineSessionClient
    from ksef2.models import InvoiceStatusInfo, OnlineSessionResumeState, SessionInvoiceStatusResponse

    from wad.models import Seller

ACCEPTED_CODE = 200
DUPLICATE_CODE = 440
FIRST_ERROR_CODE = 400

# An online session as KSeF reports it: open, and processed. Closed, it reports a code between
# the two until every invoice in it is processed.
SESSION_OPEN_CODE = 100
SESSION_PROCESSED_CODE = 200

# Longer than any send takes: a send claimed this long ago with no failure recorded died on
# the way, together with the worker running it.
SEND_LAPSES = datetime.timedelta(minutes=15)

# What an invoice returned to a draft says, once it is certain KSeF does not hold it.
NOT_RECEIVED = "The send did not reach KSeF. Send it again."

# What a lost connection says where the connection's failure came with no message of its own.
UNREACHABLE = "KSeF could not be reached."

# How long a rehearsal waits for KSeF to make up its mind, as attempts with the interval
# between them, so the wait is one interval shorter than their product.
#
# The wait is synchronous and holds one of the worker's threads for its duration. The other
# threads go on serving, so it is the tab that asked that waits, and the rest of the site
# only has a thread fewer.
REHEARSAL_ATTEMPTS = 15
REHEARSAL_INTERVAL = 2

# How KSeF details a 403 for a token without the permission an operation needs, the permission to
# read invoices it lacks, and the permission to issue them, which such a token may still hold.
MISSING_PERMISSIONS = "missing-permissions"
INVOICE_READ = "InvoiceRead"
INVOICE_WRITE = "InvoiceWrite"

# How a token KSeF generated begins: its own reference number, then a "|". The Ministry documents
# nothing more of its format, which varies (a rev2 token, in TEST since 2026-11-25, reads
# reference|nip-NIP|exp-YYYYMMDD|secret), so nothing more is matched.
KSEF_TOKEN = re.compile(r"\d{8}-[A-Z]{2}-[0-9A-F]{10}-[0-9A-F]{10}-[0-9A-F]{2}\|")


def send(record: Invoice, ksef_token: str) -> None:
    """Send a prepared invoice to KSeF, recording each step as it is reached.

    Must not run inside a transaction. Every step is committed as it happens so that an
    interrupted send leaves behind what is needed to find out what KSeF did with the
    invoice; a surrounding transaction would roll exactly that evidence away.

    A failure part way through leaves the invoice in flight rather than failed, because
    losing the connection tells us nothing about whether KSeF accepted it. Finish such
    an invoice with resolve(), never by sending it again.

    Freezing before claiming means a retry sends the same bytes, so an invoice that was
    already accepted cannot be issued a second time under a different digest.

    The token is the seller's own, unsealed by the caller with its owner's data key. It is
    checked before either, because refusing after the claim would strand the invoice in flight
    over something that never left this machine.

    On the demo it goes to KSeF's test environment or to the fake KSeF (`_to_real_ksef`).
    """
    token = _issuing_token(record, ksef_token)

    submission.freeze(record)
    submission.claim_for_sending(record, demo_real_ksef=_to_real_ksef(record, token))

    with _invoice_client(record) as client:
        try:
            authenticated = _authenticate(client, record, token)
            session = authenticated.online_session(form_code=FormSchema.FA3)
            state = session.resume_state()
            submission.record_session(
                record,
                session_reference=state.reference_number,
                session_state=_storable_state(state),
            )

            sent = session.send_invoice(invoice_xml=bytes(record.xml))  # ty: ignore[invalid-argument-type]
            submission.record_session(record, invoice_reference=sent.reference_number)

            session.close()
        except KSeFException as error:
            _record_failure(record, error)
            raise


def _record_failure(record: Invoice, error: KSeFException) -> None:
    """Decide whether a failed send left the invoice's fate in doubt.

    Failing before a session exists - a rejected credential, an unreachable host - means
    nothing was submitted, so the invoice goes back to being a draft and can simply be
    sent again once the cause is fixed.

    Once a session is open the outcome is genuinely unknown, so the invoice stays in
    flight and is settled by asking KSeF what happened rather than by sending it twice.
    """
    if record.session_reference:
        submission.record_unresolved_failure(record, error=error_message(error))
        return

    submission.release_claim(record, error=error_message(error))


def sends_only(error: KSeFPermissionDeniedError) -> bool:
    """Whether KSeF refused a read for the token lacking the permission to read invoices while
    holding the one to issue them, as its answer details (ForbiddenProblemDetails), naming both:
    a token that still sends."""
    if getattr(error.response, "reasonCode", "") != MISSING_PERMISSIONS:
        return False

    security = getattr(error.response, "security", None) or {}

    return INVOICE_READ in security.get("requiredAnyOfPermissions", ()) and INVOICE_WRITE in security.get(
        "presentPermissions", ()
    )


def error_message(error: KSeFException) -> str:
    """What a failure says to the seller: KSeF's own answer, or what the connection failed with.

    The library's hint is left out: it tells a developer which of the library's methods to call.
    Every ksef2 exception holds its message alone in `args[0]`, the hint being added by `str()`.
    """
    if isinstance(error, KSeFTransportError):
        return error.cause_message or UNREACHABLE

    return str(error.args[0])


def resolve(record: Invoice, ksef_token: str) -> bool:
    """Ask KSeF what became of an invoice in flight and settle it accordingly.

    Returns False while the invoice is still in flight, so a caller can poll.

    An invoice KSeF reports as a duplicate settles as accepted under the number of the
    original where the original is this same invoice. That is the outcome of a send that
    succeeded without us hearing about it, and treating it as a failure would be wrong.
    Where the number belongs to another invoice, this one was refused (_duplicate_refusal).

    An invoice whose send got no answer has no reference to ask about, and is looked for
    in its session instead (_resolve_unanswered).

    An invoice whose send stopped before its session was recorded never reached KSeF: the
    send records its session before it uploads, so it is returned to a draft once it has
    stopped. A send still running finds its claim gone, or taken by a later send of the invoice,
    when it records its session, and stops before uploading.

    The token is the seller's own, as for send().
    """
    if not record.invoice_reference and _still_sending(record):
        return False

    if not record.session_state:
        return _returned_to_draft(record)

    with _invoice_client(record) as client:
        authenticated = _authenticate(client, record, _issuing_token(record, ksef_token))
        session = _resumed(authenticated, record)

        if not record.invoice_reference:
            return _resolve_unanswered(authenticated, session, record)

        # The KSeF number sits on the response, alongside the status rather than inside it.
        reported = session.get_invoice_status(invoice_reference_number=record.invoice_reference)

        return _settle(authenticated, session, record, reported)


def _resolve_unanswered(authenticated: AuthenticatedClient, session: OnlineSessionClient, record: Invoice) -> bool:
    """Settle an invoice whose send got no answer, so KSeF may or may not hold it.

    The session lists every invoice it took, failed ones included, and the invoice is
    recognised in it by its digest, which KSeF takes over exactly the bytes it received.
    Found, its reference is kept and it settles as any other invoice does.

    Not found, it is safe to send again only once the session can take nothing more: a
    request whose answer was lost may still be on its way in. So the session is closed
    first, and KSeF refuses an invoice sent into a closed session. Until KSeF has finished
    processing the session, what it lists is not final, so the invoice stays in flight.

    Only for a send that has stopped (_still_sending).
    """
    status = session.get_status().status
    if status.code == SESSION_OPEN_CODE:
        # Through a client of its own: the library answers nothing more on one it has closed.
        _resumed(authenticated, record).close()
        status = session.get_status().status

    reported = _listed(session, record)
    if reported is not None:
        submission.record_session(record, invoice_reference=reported.reference_number)
        return _settle(authenticated, session, record, reported)

    if status.code < SESSION_PROCESSED_CODE:
        return False

    return _returned_to_draft(record)


def _returned_to_draft(record: Invoice) -> bool:
    """Return an invoice KSeF does not hold to a draft, and say whether it is out of flight.

    Still in flight, it is left alone: a session was recorded since it was read, which the
    invoice may have been uploaded into, or it is a later send of it.
    """
    submission.release_claim(record, error=NOT_RECEIVED)

    return record.state != Invoice.State.SENDING


def _still_sending(record: Invoice) -> bool:
    """Whether the send of an invoice with no invoice reference may still be running.

    It looks the same as one whose answer was lost, so its session is left alone until the
    send has recorded its failure, or has been claimed for longer than any send takes.
    Closing it sooner would refuse an invoice that was about to go through, and returning an
    invoice with no session yet to a draft would stop a send about to record one.

    The time since the claim is measured in UTC: measured in Polish wall time, it would be an hour
    off across a change of summer time.
    """
    return not record.error and now_in_poland().astimezone(datetime.UTC) - record.sent_at < SEND_LAPSES  # ty: ignore[unsupported-operator]


def _settle(
    authenticated: AuthenticatedClient,
    session: OnlineSessionClient,
    record: Invoice,
    reported: SessionInvoiceStatusResponse,
) -> bool:
    """Settle an invoice as KSeF reports it, or return False while KSeF is still processing it."""
    status = reported.status

    if status.code < FIRST_ERROR_CODE and status.code != ACCEPTED_CODE:
        return False

    if status.code == ACCEPTED_CODE:
        submission.record_acceptance(
            record,
            ksef_number=_accepted_number(reported),
            upo=_fetch_upo(session, record),
        )
        return True

    if status.code == DUPLICATE_CODE:
        refusal = _duplicate_refusal(authenticated, session, record, reported, "KSeF")
        if refusal:
            submission.record_rejection(record, error=refusal)
        else:
            submission.record_duplicate(record, ksef_number=_accepted_number(reported))
        return True

    submission.record_rejection(record, error=_rejection(status))
    return True


def _duplicate_refusal(
    authenticated: AuthenticatedClient,
    session: OnlineSessionClient,
    record: Invoice,
    reported: SessionInvoiceStatusResponse,
    named: str,
) -> str:
    """Why an invoice KSeF reports as a duplicate was refused. Empty when KSeF holds this very invoice.

    KSeF takes for duplicates two invoices of the same seller, kind and number, whatever else they
    say (https://github.com/CIRFMF/ksef-docs/blob/main/faktury/weryfikacja-faktury.md), so the
    original can be another invoice, issued elsewhere under this number. It is this one where it was
    accepted in this invoice's own session, or where its bytes, downloaded by its KSeF number, are
    the frozen ones.

    Downloading needs the permission to read invoices, which a token that only sends lacks. The two
    are then not compared, and the refusal says so. `named` is what it calls the KSeF asked.

    Raises KSeFException when the original could not be downloaded for any other reason, another
    403 among them (sends_only), which says nothing about the invoice.
    """
    original_number = _accepted_number(reported)
    if not original_number:
        return _rejection(reported.status)

    extensions = reported.status.extensions or {}
    if extensions.get("originalSessionReferenceNumber") == session.resume_state().reference_number:
        return ""

    try:
        original = authenticated.invoices.download(original_number)
    except KSeFPermissionDeniedError as error:
        if not sends_only(error):
            raise

        return (
            f"{named} already has an invoice {record.number}, KSeF number {original_number}. "
            "Your token can't read it to check that it is this one."
        )

    if hashlib.sha256(original).hexdigest() == record.xml_sha256:
        return ""

    return f"{named} already has a different invoice {record.number}, KSeF number {original_number}."


def fetch_missing_upo(record: Invoice, ksef_token: str) -> None:
    """Ask KSeF again for the receipt of an accepted invoice that has none (`Invoice.awaits_upo`).

    An invoice accepted as a duplicate before such a one lost its reference (record_duplicate) has it
    dropped here, KSeF having no receipt to give for it. The token is the seller's own, as for send().

    Raises KSeFException when KSeF gives none, as while it has none to give yet.
    """
    with _invoice_client(record) as client:
        authenticated = _authenticate(client, record, _issuing_token(record, ksef_token))
        session = _resumed(authenticated, record)

        try:
            upo = _downloaded_upo(session, record)
        except KSeFApiError as error:
            if error.exception_code != ExceptionCode.UPO_NOT_FOUND:
                raise

            reported = session.get_invoice_status(invoice_reference_number=record.invoice_reference)
            if reported.status.code != DUPLICATE_CODE:
                raise

            submission.record_no_upo(record)
            return

    submission.record_upo(record, upo)


def _listed(session: OnlineSessionClient, record: Invoice) -> SessionInvoiceStatusResponse | None:
    """The invoice as its session lists it, or None if the session holds no such invoice.

    Recognised by its digest, the SHA-256 of the frozen bytes in base64 as KSeF reports it,
    which names exactly the bytes that were sent.
    """
    digest = base64.b64encode(bytes.fromhex(record.xml_sha256)).decode()
    continuation_token = None

    while True:
        page = session.list_invoices(continuation_token=continuation_token)

        for listed in page.invoices:
            if listed.invoice_hash == digest:
                return listed

        continuation_token = page.continuation_token
        if not continuation_token:
            return None


def _resumed(authenticated: AuthenticatedClient, record: Invoice) -> OnlineSessionClient:
    """The session the invoice was sent in, resumed under a fresh authentication."""
    return authenticated.online_session(state=record.session_state)


@dataclasses.dataclass(frozen=True)
class Rehearsal:
    """What a KSeF that issues nothing made of an invoice.

    Held rather than recorded on the invoice: a rehearsal is an answer to a question about
    the document, and the document is still a draft once it has been answered.
    """

    environment: str
    accepted: bool
    ksef_number: str
    # Where the rehearsed invoice can be read in that KSeF, which is what makes the verdict
    # checkable rather than merely reported. Empty unless it was accepted, an invoice that
    # was refused not being held anywhere, and on the demo, where the fake KSeF took it.
    verification_url: str
    error: str


def rehearse(record: Invoice, environment: str, ksef_token: str) -> Rehearsal:
    """Send a draft to a KSeF that issues nothing, and report what that KSeF made of it.

    This is the dress rehearsal for a send: the same bytes, the same schema, the same
    authentication and the same submission, against an environment where an accepted
    invoice has no legal effect. It is the only way to find out that KSeF refuses a
    document the schema accepts, which is the failure that would otherwise be discovered
    at the counter on the day the invoice has to go.

    Nothing is written to the invoice. It stays a draft, so no revenue query, register or
    JPK_EWP can ever see a rehearsal, and the send that follows is the invoice's first.

    The bytes are frozen here, and the send that follows reuses them, so what production
    receives is what was rehearsed rather than a second rendering of the same invoice (unless the
    application has since changed what a file states: `submission.freeze`).

    The token is handed in rather than read off the seller, because the KSeF a rehearsal
    goes to clears its credentials along with its data: one kept beside the seller's own
    would be stale by the time it was wanted. It is used and dropped.

    The environment is the caller's to name, and naming production is refused: an invoice
    accepted there is issued, which is the one thing a rehearsal must not do.

    Raises InvoiceStateError when the rehearsal cannot be attempted, and KSeFException when it
    could not be carried out - none of which is a verdict on the invoice.
    """
    named = KsefEnvironment(environment).label.lower()

    if environment == KsefEnvironment.PRODUCTION:
        message = f"Invoice {record.number} cannot be sent to production as a test: it would be issued."
        raise submission.InvoiceStateError(message)

    if not ksef_token:
        message = f"Enter your KSeF {named} token to send invoice {record.number} to {named}."
        raise submission.InvoiceStateError(message)

    _issuing_nip(record)
    submission.freeze(record)

    with open_client(environment, record.user.pk) as client:
        authenticated = _authenticate(client, record, ksef_token)
        session = authenticated.online_session(form_code=FormSchema.FA3)

        try:
            sent = session.send_invoice(invoice_xml=bytes(record.xml))  # ty: ignore[invalid-argument-type]

            # Asked while the session is open, which is where a per-invoice status settles,
            # and asked here rather than left to the caller because there is no stored
            # reference to come back to: a rehearsal that is not waited for has no verdict.
            return _rehearsal_outcome(authenticated, session, record, environment, sent.reference_number)
        finally:
            # Closed however it went, unlike a send, where a session outliving a failure is
            # what makes an invoice in flight resolvable. A rehearsal leaves nothing to come
            # back for, so an open session in demo would be abandoned rather than kept.
            session.close()


def _rehearsal_outcome(
    authenticated: AuthenticatedClient,
    session: OnlineSessionClient,
    record: Invoice,
    environment: str,
    invoice_reference: str,
) -> Rehearsal:
    """Wait for a rehearsed invoice to be accepted or refused, and say which.

    A duplicate of the same frozen bytes counts as accepted, the way it does for a real send:
    rehearsed twice, they are an invoice KSeF already holds. A draft edited since its last
    rehearsal is a duplicate of what it was then, and KSeF did not judge it (_duplicate_refusal).
    """
    named = KsefEnvironment(environment).label.lower()

    for attempt in range(REHEARSAL_ATTEMPTS):
        if attempt:
            time.sleep(REHEARSAL_INTERVAL)

        reported = session.get_invoice_status(invoice_reference_number=invoice_reference)
        status = reported.status

        if status.code == DUPLICATE_CODE:
            refusal = _duplicate_refusal(authenticated, session, record, reported, f"KSeF {named}")
            if refusal:
                return _no_verdict(environment, error=refusal)

        if status.code in (ACCEPTED_CODE, DUPLICATE_CODE):
            return Rehearsal(
                environment=environment,
                accepted=True,
                ksef_number=_accepted_number(reported),
                verification_url=_rehearsed_at(record, environment),
                error="",
            )

        if status.code >= FIRST_ERROR_CODE:
            return _no_verdict(environment, error=_rejection(status))

    error = f"KSeF {named} is still processing invoice {record.number}. Send it to {named} again."
    return _no_verdict(environment, error=error)


def _no_verdict(environment: str, *, error: str) -> Rehearsal:
    """A rehearsal that came to nothing, carrying why."""
    return Rehearsal(environment=environment, accepted=False, ksef_number="", verification_url="", error=error)


def _rehearsed_at(record: Invoice, environment: str) -> str:
    """Where to read the rehearsed invoice in the KSeF that took it.

    Addressed to the sandbox holding the rehearsal rather than to the KSeF this deployment
    sends to, which is what the link on the document itself will point at.

    Taken over the frozen digest, so it resolves to the same bytes production will get.

    Empty on the demo, where a rehearsal goes to the fake KSeF: the Ministry's site would find
    nothing.
    """
    if settings.DEMO:
        return ""

    return verification.verification_url(
        record.seller_nip,
        record.issue_date,
        record.xml_sha256,
        verification.BASE_URLS[environment],
    )


def _rejection(status: InvoiceStatusInfo) -> str:
    """Why KSeF refused an invoice, as fully as it said so.

    The details carry what is actually wrong with the document - which field, which rule -
    and the description alone is rarely enough to act on.
    """
    reason = "; ".join((status.description or "", *(status.details or ()))).strip("; ")

    return f"{status.code} {reason}"


def _to_real_ksef(record: Invoice, ksef_token: str) -> bool:
    """On the demo, whether an invoice goes to KSeF's test environment rather than to the fake KSeF.

    A correction goes where the document it corrects went, so one KSeF holds the whole chain: the
    one that accepted the KSeF number it refers to. Any other invoice goes to KSeF's test
    environment when the seller's token is one KSeF generated (`KSEF_TOKEN`), and to the fake
    otherwise, which takes any token. A real token KSeF refuses is refused there, as on
    production.
    """
    if not settings.DEMO:
        return False

    corrected = record.corrects
    if corrected is not None and corrected.ksef_number:
        return corrected.demo_real_ksef

    return KSEF_TOKEN.match(ksef_token) is not None


def _invoice_client(record: Invoice) -> Client:
    """Open a client against the KSeF this invoice was claimed for: on the demo, KSeF's test
    environment for one sent with a real token (`Invoice.demo_real_ksef`), the fakes notwithstanding."""
    if record.demo_real_ksef:
        return Client(environment=Environment[settings.KSEF_ENVIRONMENT])

    return open_client(settings.KSEF_ENVIRONMENT, record.user.pk)


def open_client(environment: str, owner: int) -> Client:
    """Open a client against one KSeF, for the account `owner`.

    The environment is always stated, because the library defaults to production and an
    invoice sent there has legal effect the moment it is accepted.

    With WAD_FAKE_SUBMISSIONS on, every environment is the fake KSeF, which answers the part
    of the client this module uses, and files what it receives under the account, so /fake/
    shows it to that account alone. The real KSeF knows the taxpayer by the token.
    """
    if settings.FAKE_SUBMISSIONS:
        return cast("Client", fake_ksef.Ksef(settings.FAKES_DB_PATH).client(environment, owner))

    return Client(environment=Environment[environment])


def _seller(record: Invoice) -> Seller:
    """The taxpayer this invoice is issued by.

    Raises InvoiceStateError, which callers must let happen before anything is claimed.
    """
    if record.seller is None:
        message = f"Invoice {record.number} has no seller."
        raise submission.InvoiceStateError(message)

    return record.seller


def _issuing_nip(record: Invoice) -> str:
    """The NIP this invoice must be submitted as, whichever KSeF it is going to.

    The invoice's own snapshot, which is what the XML says and therefore the only identity
    it can be submitted under.

    That leaves one thing to check: the seller row must still belong to the taxpayer the
    invoice names. Editing a seller's NIP after an invoice was written leaves a token that
    opens a session for somebody else, and the mismatch has to stop the send rather than
    arrive as a rejection with no obvious cause. Neither the contract nor the seller row is
    asked who the invoice is from, because both can be re-pointed after it was written.

    Raises InvoiceStateError, which callers must let happen before anything is claimed.
    """
    seller = _seller(record)

    if not record.seller_nip:
        message = f"Invoice {record.number} has no seller NIP."
        raise submission.InvoiceStateError(message)

    if seller.nip != record.seller_nip:
        message = (
            f"Invoice {record.number} was drawn up for NIP {record.seller_nip}, "
            f"but {seller.name} now has NIP {seller.nip}. Restore the NIP or issue a new invoice."
        )
        raise submission.InvoiceStateError(message)

    return record.seller_nip


def _issuing_token(record: Invoice, ksef_token: str) -> str:
    """The credential this invoice is issued with, once it is known there is one to issue as.

    Held on the seller rather than snapshotted on the invoice, a token being revoked and
    reissued out there rather than here.

    Raises InvoiceStateError, which callers must let happen before anything is claimed.
    """
    _issuing_nip(record)
    seller = _seller(record)

    if not ksef_token:
        message = f"Add a KSeF token to {seller.name} to send invoices."
        raise submission.InvoiceStateError(message)

    return ksef_token


def _authenticate(client: Client, record: Invoice, ksef_token: str) -> AuthenticatedClient:
    """Open an authenticated session as the taxpayer this invoice was drawn up under."""
    return client.authentication.with_token(ksef_token=ksef_token, nip=_issuing_nip(record))


def _storable_state(state: OnlineSessionResumeState) -> str:
    """Serialize a session so an interrupted send can be resumed and asked about.

    With its key material, which the library's model dumps mask. It holds no access token:
    resuming rebinds the session to a freshly authenticated client.
    """
    return state.to_json()


def _accepted_number(reported: SessionInvoiceStatusResponse) -> str:
    """Read the KSeF number KSeF assigned.

    A duplicate carries no number of its own and reports the original's under the status
    extensions instead. Read by attribute rather than by getattr with a fallback: a
    misremembered field name should fail loudly, not store an empty number.
    """
    extensions = reported.status.extensions or {}
    return reported.ksef_number or extensions.get("originalKsefNumber", "") or ""


def _fetch_upo(session: OnlineSessionClient, record: Invoice) -> str:
    """Download the receipt, tolerating its absence.

    The receipt for an accepted invoice is generated after the session closes, so it can lag
    behind acceptance. That is no reason to leave the invoice unsettled: it is asked for again
    later (fetch_missing_upo).
    """
    try:
        return _downloaded_upo(session, record)
    except KSeFException:
        return ""


def _downloaded_upo(session: OnlineSessionClient, record: Invoice) -> str:
    return session.download_invoice_upo(reference_number=record.invoice_reference).decode()
