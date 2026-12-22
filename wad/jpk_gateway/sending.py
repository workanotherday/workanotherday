from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import httpx
from django.conf import settings
from django.db import transaction
from lxml import etree

from wad import authorisation, schema, submission
from wad.fakes import gateway as fake_gateway
from wad.feedback import listed
from wad.jpk_gateway import metadata, payload

if TYPE_CHECKING:
    import decimal
    from collections.abc import Callable

    from wad.models import TaxDocument

logger = logging.getLogger(__name__)

# The gateway is reached while somebody waits for a page, and one of these calls carries the
# whole document. Generous next to the rest of this application's timeouts for that reason.
TIMEOUT = 60

INIT = "{base}/api/Storage/InitUploadSigned"
FINISH = "{base}/api/Storage/FinishUpload"
STATUS = "{base}/api/Storage/Status/{reference}"

# Statuses group by hundreds: 1xx while the session is open, 2xx once the document has been
# processed and a receipt issued, and anything above that is a document that will not be
# accepted. 300 says the reference is unknown, which is not a phase to wait through either.
ACCEPTED_CODE = 200

# A session opened, and one that has received some or all of its parts. Neither has been closed, and one
# never closed counts as broken off (Specyfikacja interfejsów usług JPK 5.8.0, 2.2.3 and 2.2.4): its
# document was not handed over.
UNCLOSED_CODES = (100, 101)

# What the reader is told where the gateway did not answer in words of its own. How it failed is
# for the log: nothing in it is something the reader can act on.
UNREACHABLE = "Could not reach the Ministry."
LOST = "Connection lost while sending. Reload the page to see whether it was sent."
UNREADABLE = "Could not read the Ministry's answer."


class GatewayError(Exception):
    """Raised when the gateway could not be reached, or refused what it was sent.

    One raised inside this module goes to the log, so its message carries no more than an HTTP
    status and the gateway's numbered code: what an answer says can quote the taxpayer.
    """


class RefusalError(GatewayError):
    """The gateway refused a request, in its own words, which are what the reader is shown."""


def send[D: TaxDocument](record: D, *, revenue: decimal.Decimal, refusal: Callable[[D], str] | None = None) -> None:
    """Hand a produced file to the gateway, recording each step as it is reached.

    Must not run inside a transaction. Every step commits as it happens, so an interrupted
    send leaves behind the reference needed to find out what became of the document; a
    surrounding transaction would roll exactly that evidence away.

    A failure part way through leaves the file in flight rather than failed, because losing
    the connection says nothing about whether the gateway stored the document. Finish such a
    file with resolve(), never by sending it again: a second submission for a period is a
    correction of the first whatever it was meant to be.

    The document is not rendered here. What goes is the bytes on the record, which is the
    whole point of keeping them - the register moves, and what was filed has to be what was
    produced. `refusal` says what else stops it from going, or nothing: the caller's reading of the
    period it states. It is read with the document, the seller and the claim in one transaction,
    which on this database takes the write lock first, so nothing recorded between the check and the
    claim goes unseen.

    Raises FilingStateError before anything is claimed, PackagingError for a document that
    cannot be made ready, and GatewayError for anything the gateway said or failed to say.
    """
    with transaction.atomic():
        submission.reread(record)
        seller = record.seller  # ty: ignore[missing-attribute]
        _refuse_unsendable(record)
        if refusal is not None and (refused := refusal(record)):
            raise submission.FilingStateError(refused)

        form = submission.FORMS[type(record)]
        document_name = form.filename_of(record)
        package = payload.package(bytes(record.xml), name=document_name)
        init = metadata.render(
            package,
            document_name=document_name,
            part_name=f"{document_name}.zip.aes",
            authorising_data=metadata.authorising_data(seller, revenue),
            form=form,
        )

        submission.claim_for_sending(record)

    with httpx.Client(timeout=TIMEOUT, transport=_transport(seller.user.pk)) as client:
        try:
            session = _open_session(client, init)
        except (httpx.HTTPError, GatewayError, LookupError, ValueError) as error:
            said = _said(error, otherwise=f"{UNREACHABLE} Try again later.", stage="opening a session", record=record)
            submission.release_claim(record, error=said)
            raise GatewayError(said) from error

        # A claim released while the session was opening is no longer this send's, nor is a later
        # send's claim of the file: nothing is uploaded, and the session opened at the gateway
        # holds no document.
        if not submission.record_reference(record, reference_number=str(session["ReferenceNumber"])):
            raise GatewayError(submission.lapsed(type(record)))

        try:
            uploaded = _upload(client, session, package.encrypted)

            # Nor is the session closed for a claim released since: the file is unsent again.
            held = submission.renew_claim(record)
            if held:
                _finish(client, reference=str(session["ReferenceNumber"]), blobs=uploaded)
        except (httpx.HTTPError, GatewayError, LookupError, ValueError) as error:
            said = _said(error, otherwise=LOST, stage="sending the document", record=record)
            submission.record_unresolved_failure(record, error=said)
            raise GatewayError(said) from error

        if not held:
            raise GatewayError(submission.lapsed(type(record)))


def resolve(record: TaxDocument) -> bool:
    """Ask the gateway what became of a file in flight and settle it accordingly.

    Returns False while the document is still being processed, so a caller can ask again. A session
    still not closed long after the send opened it (`submission.SESSION_LAPSES`) never will be: the
    connection was lost before the document was handed over, and it is unsent again.

    Raises FilingStateError for a file the gateway has never been told about, and
    GatewayError when it cannot be asked.
    """
    if not record.reference_number:
        # Claimed, and the gateway has not yet given the send a session to ask about.
        raise submission.FilingStateError("Still being sent.")

    owner = record.seller.user.pk  # ty: ignore[missing-attribute]
    try:
        with httpx.Client(timeout=TIMEOUT, transport=_transport(owner)) as client:
            reported = _status(client, record.reference_number)
    except (httpx.HTTPError, GatewayError) as error:
        raise GatewayError(_said(error, otherwise=UNREACHABLE, stage="asking for a status", record=record)) from error

    # Its type alone, here and below: an answer can carry the taxpayer's receipt.
    if not isinstance(reported, dict):
        logger.warning("The gateway's status for %s is a %s", _named(record), type(reported).__name__)
        raise GatewayError(UNREADABLE)

    try:
        code = int(reported["Code"])
    except (KeyError, TypeError, ValueError) as error:
        logger.warning("The gateway's status for %s has no code: %s", _named(record), type(error).__name__)
        raise GatewayError(UNREADABLE) from error

    if code in UNCLOSED_CODES and record.sent_at < submission.before_now(submission.SESSION_LAPSES):  # ty: ignore[unsupported-operator]
        submission.release_claim(record, error=submission.lapsed(type(record)), reference_number="")
        return True

    if code < ACCEPTED_CODE:
        return False

    if code == ACCEPTED_CODE:
        submission.record_acceptance(record, upo=str(reported.get("Upo", "")))
        return True

    submission.record_rejection(record, error=_reason(code, reported))

    return True


def _transport(owner: int) -> httpx.BaseTransport | None:
    """What the client reaches the gateway and its storage through, for the account `owner`: the
    network, as `httpx` opens it.

    With WAD_FAKE_SUBMISSIONS on, the fake gateway's transport, whichever gateway is named,
    which files what it receives under the account, so /fake/ shows it to that account alone.
    """
    if settings.FAKE_SUBMISSIONS:
        return fake_gateway.Gateway(settings.FAKES_DB_PATH).transport(owner)

    return None


def _refuse_unsendable(record: TaxDocument) -> None:
    """Say what stops this file from being handed over, before anything is claimed.

    The taxpayer is checked again rather than trusted from the day the file was produced.
    Both the file and the authorising data name them, and a seller edited in between would
    put one identity in the document and another in the authorisation, which the gateway
    reports as inconsistent data long afterwards.

    One in no state to be sent is refused here too, before the caller's `refusal` is asked: a claim
    that stands now may lapse by the time the send is claimed, and the file would go unchecked.
    """
    if not record.is_sendable:
        message = f"{record.title} {record.state_phrase}."
        raise submission.FilingStateError(message)

    seller = record.seller  # ty: ignore[missing-attribute]
    missing = submission.FORMS[type(record)].missing_for(seller)
    if missing:
        message = f"Enter the seller's {listed(missing)}."
        raise submission.FilingStateError(message)

    stated = authorisation.taxpayer_nip(etree.fromstring(bytes(record.xml), schema.parser()))
    if stated != seller.nip:
        message = (
            f"This {record.NOUN} names NIP {stated}, and {seller.name} now has NIP {seller.nip}. "
            f"Restore the NIP, or delete this {record.NOUN} and produce it again."
        )
        raise submission.FilingStateError(message)


def _open_session(client: httpx.Client, init: bytes) -> dict[str, Any]:
    """Start a session, which is what the gateway checks the metadata and the authorisation in.

    Everything wrong with the metadata surfaces here as a numbered refusal, and nothing has
    been submitted when one does.
    """
    response = client.post(
        INIT.format(base=settings.JPK_GATEWAY_URL),
        content=init,
        headers={"Content-Type": "application/xml"},
    )
    if response.status_code != httpx.codes.OK:
        raise _refusal(response)

    session = response.json()
    if not isinstance(session, dict) or "ReferenceNumber" not in session:
        message = f"The gateway opened no session: answered a {type(session).__name__}"
        raise GatewayError(message)

    return session


def _upload(client: httpx.Client, session: dict[str, Any], part: bytes) -> list[str]:
    """Put the document where the session says, and name the blobs it went into.

    The address, the method and the headers all come from the session rather than being built
    here: it is a storage address carrying a signature good for this one upload, and the
    Content-MD5 the gateway hands back is the digest the metadata declared, which storage
    checks the arriving bytes against.
    """
    blobs = []

    for wanted in session["RequestToUploadFileList"]:
        response = client.request(
            wanted["Method"],
            wanted["Url"],
            content=part,
            headers={header["Key"]: header["Value"] for header in wanted["HeaderList"]},
        )
        if response.status_code != httpx.codes.CREATED:
            message = f"Storage answered {response.status_code}"
            raise GatewayError(message)

        blobs.append(str(wanted["BlobName"]))

    return blobs


def _finish(client: httpx.Client, *, reference: str, blobs: list[str]) -> None:
    """Close the session, which is what hands the document over to be processed.

    A session left open is treated as abandoned, so this is the call that decides whether
    anything was filed at all.
    """
    response = client.post(
        FINISH.format(base=settings.JPK_GATEWAY_URL),
        json={"ReferenceNumber": reference, "AzureBlobNameList": blobs},
    )
    if response.status_code != httpx.codes.OK:
        raise _refusal(response)


def _status(client: httpx.Client, reference: str) -> object:
    """What the gateway has made of a document so far, and its receipt once it has one, as the
    JSON it answered with, which the caller checks is an object."""
    response = client.get(STATUS.format(base=settings.JPK_GATEWAY_URL, reference=reference))
    if response.status_code != httpx.codes.OK:
        raise _refusal(response)

    try:
        return response.json()
    except ValueError as error:
        message = f"The gateway answered {response.status_code} with something that is not JSON"
        raise GatewayError(message) from error


def _refusal(response: httpx.Response) -> GatewayError:
    """What the gateway said about a request it would not carry out.

    It answers in Polish, and the message is what somebody has to act on, so it is passed
    through as it came, a RefusalError. An answer with no message in it is a GatewayError carrying
    the status and the gateway's code, which is for the log.
    """
    answered = f"The gateway answered {response.status_code}"

    try:
        reported = response.json()
    except ValueError:
        return GatewayError(answered)

    if not isinstance(reported, dict):
        return GatewayError(answered)

    stated = [str(reported.get("Message", "")), *map(str, reported.get("Errors") or ())]
    said = " ".join(part for part in stated if part)
    if not said:
        code = reported.get("Code")
        return GatewayError(_coded(answered, code) if isinstance(code, int) else answered)

    return RefusalError(_coded(said, reported.get("Code")))


def _reason(code: int, reported: dict[str, Any]) -> str:
    """Why a document was not accepted, as the gateway put it.

    The details carry the reference of the original where the refusal is that this document
    has already been filed, so they are kept alongside the description rather than dropped.
    """
    stated = [str(reported.get("Description", "")), str(reported.get("Details", ""))]

    return _coded(" ".join(part for part in stated if part), code)


def _coded(said: str, code: object) -> str:
    """The gateway's words with its code after them, which is what its help pages explain."""
    if code in (None, ""):
        return said

    return f"{said} (code {code})" if said else f"Code {code}"


def _named(record: TaxDocument) -> str:
    """Which record the log is about: its model and its key ("filing 1f0c...")."""
    return f"{record._meta.verbose_name} {record.pk}"  # noqa: SLF001


def _said(error: Exception, *, otherwise: str, stage: str, record: TaxDocument) -> str:
    """What the reader is told of a failed request: the gateway's own words where it refused,
    and `otherwise` where it did not answer in words, which is logged instead.

    The log has the message of a GatewayError raised here, which is a status and a code, and of
    anything else its type alone: an HTTP library's message can quote a signed storage address.
    """
    if isinstance(error, RefusalError):
        return str(error)

    detail = f"{type(error).__name__}: {error}" if type(error) is GatewayError else type(error).__name__
    logger.warning("The JPK gateway failed %s for %s: %s", stage, _named(record), detail)

    return otherwise
