"""Handing a produced return to e-Deklaracje, and asking what became of it: a PIT-28, or a VAT-UE
or VAT-UEK, each an `EdeklaracjeDocument`.

`send` posts `sendUnsignDocument` and records the reference the gateway answers with, leaving the
return in flight; `resolve` posts `requestUPO` for that reference and settles the return by the
status it answers (Specyfikacja We-Wy v2.4, 4.2.2 and 4.4.2):

- 200 is filed, with the UPO, on the day the UPO says the return arrived, provided the UPO says
  it was accepted (Przyjeto);
- 3xx is still being processed, 300 ("Brak dokumentu") included, which the specification files
  under processing: a refusal would invite a second filing of a return that may be on its way;
  and so is 102, which asks for the UPO to be asked for again;
- 4xx is refused, in the gateway's words and with its code, and the return can go again, except
  after 411, which a resend can only repeat; 414 says to check the authorising przychód and the
  seller's details, and 461 to check the buyers' VAT numbers or file elsewhere;
- 100, a SOAP fault or no answer settles nothing and says so.

A send that gets no reference back, whether refused with 100 or 101 or lost on the way, puts the
return back to unsent. Unlike the JPK gateway's, this conversation leaves no reference to ask
about before the answer, so a send that went out and lost its answer may have delivered the
return: it is marked as such (`EdeklaracjeDocument.may_have_arrived`), and deleted only once the
reader confirms that e-Urząd Skarbowy doesn't show it. Sending it again is how its fate is learnt:
the gateway answers an identical return it accepted with the original's UPO, and a second first
return with 411. What it answers for a return sent again while the original is still being
processed is not documented.
"""

from __future__ import annotations

import base64
import datetime
import logging
import re
from typing import TYPE_CHECKING, NamedTuple, NoReturn

import httpx
from django.conf import settings
from django.db import transaction
from lxml import etree

from wad import authorisation, schema, submission
from wad.calendar_utils import POLAND_TZ
from wad.edeklaracje import NAMESPACE, SOAP
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.models import EdeklaracjeDocument

if TYPE_CHECKING:
    import decimal
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# The gateway is reached while somebody waits for a page, and the send carries the whole return.
# As long as the JPK gateway is given, for that reason.
TIMEOUT = 60

# The declaration the specification requires (2.7), written out rather than left to the
# serializer, which writes single quotes.
DECLARATION = b'<?xml version="1.0" encoding="UTF-8"?>\n'

# The statuses settled on, by the hundreds they group in: 2xx done, 3xx still being processed and
# 4xx refused. Anything else is an answer that settles nothing.
ACCEPTED = 200
PROCESSING = range(300, 400)
REFUSED = range(400, 500)

# What a send is answered with where the gateway did not take the return, and gives no reference:
# 100 a message it could not read, 101 asking for the return to be sent again.
NOT_TAKEN = (100, 101)

# "Proszę o ponowne przesłanie żądania UPO": the asking failed, not the return, and the
# specification's answer to it is to ask again, as for a return still being processed.
ASK_AGAIN = 102

# A first return for a period that already has one: one is filed, which may be this one, sent
# before and its answer lost, or another.
ALREADY_FILED = 411

# The authorising data are not what the tax office holds: most often a przychód from the wrong
# year, which moves on every January.
WRONG_AUTHORISING_DATA = 414
WRONG_AUTHORISING_HINT = (
    "Check the przychód from your PIT return for the year the form names, and your name, date of birth and NIP on "
    "the seller's page."
)

# A VAT number of the wrong structure, or none. The specification documents it for the MOSS forms
# only, but it names the field a VAT-UE's every row carries. Producing has checked each number's
# structure and asked VIES about it, so a refusal the numbers do not explain goes elsewhere.
VAT_NUMBER_REFUSED = 461
VAT_NUMBER_HINT = "Check the buyers' VAT numbers. If they are right, file this month's VAT-UE in e-Urząd Skarbowy."

# Refusals of the authorisation rather than of the return: the dane autoryzujące name someone
# other than the return does (412), or are not what the tax office holds (414). The kwota is typed
# again on every send, so a return sent again with another one is not the identical document the
# gateway answers with the original's UPO, and such a refusal says nothing of whether the
# original arrived.
AUTHORISATION_REFUSED = (412, 414)

# The code a refusal states, as `_coded` writes it, which rewording the text around it leaves.
STATED_CODE = re.compile(r"\b[Cc]ode (\d+)\b")

# What the reader is told where the gateway did not answer in words of its own. How it failed is
# for the log: nothing in it is something the reader can act on.
UNREACHABLE = "Could not reach the Ministry. Try again later."
UNREADABLE = "Could not read the Ministry's answer."
# A send that went out and got no answer it can read: the return went whole in the request.
LOST = f"Connection lost while sending. {EdeklaracjeDocument.LAPSED}"
LATE = "The return took too long to send. Send it again."
NOT_ACCEPTED = "The UPO does not confirm the return was accepted. Check e-Urząd Skarbowy."
CHANGED = (
    "The seller's NIP, name or date of birth changed since this return was produced. "
    "Restore them, or delete this return and produce it again."
)


class GatewayError(Exception):
    """Raised when the gateway could not be reached, refused what it was sent, or answered
    something that settles nothing.

    Its message is what the reader is shown. One raised to be logged carries no more than an HTTP
    status, a SOAP fault code or the gateway's numbered status: what an answer says can quote the
    taxpayer.
    """


class Answer(NamedTuple):
    """What the gateway answered an operation with: its status and what it said, the reference a
    send was given, and the UPO an accepted return has."""

    status: int
    said: str
    reference: str
    upo: str


def send[D: EdeklaracjeDocument](record: D, *, revenue: decimal.Decimal, refusal: Callable[[D], str]) -> None:
    """Hand a produced return to the gateway, authorised with `revenue`, and record its reference.

    Must not run inside a transaction: the claim commits before the gateway is called, so a send
    that dies on the way is released by its lapse rather than rolled away with the evidence.

    What goes is the bytes on the record, with the authorisation appended (`signed`): the period
    moves, and what was filed has to be what was produced. `refusal` says what else stops the
    return from going, or nothing: the caller's reading of the period it states. It is read with the
    return, the seller and the claim in one transaction, which on this database takes the write lock
    first, so nothing recorded between the check and the claim goes unseen.

    Raises FilingStateError before anything is claimed, and GatewayError for anything the gateway
    said or failed to say.
    """
    with transaction.atomic():
        submission.reread(record)
        _refuse_unsendable(record)
        refused = refusal(record)
        if refused:
            raise submission.FilingStateError(refused)
        document = signed(record, revenue)

        submission.claim_for_sending(record)

    try:
        answer = _sent(record, document)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
        # No connection was made, so nothing went.
        _put_back(record, error, otherwise=UNREACHABLE)
    except httpx.HTTPError as error:
        _put_back(record, error, otherwise=LOST, may_have_arrived=True)
    except GatewayError as error:
        _put_back(record, error, otherwise=EdeklaracjeDocument.LAPSED, may_have_arrived=True)

    if not answer.reference:
        if answer.status in NOT_TAKEN:
            said = _coded(answer.said, answer.status)
            submission.release_claim(record, error=said)
            raise GatewayError(said)

        # Any other answer without a reference came after the return went whole in the request.
        logger.warning("e-Deklaracje answered status %s with no reference for return %s", answer.status, record.pk)
        submission.release_claim(record, error=EdeklaracjeDocument.LAPSED, may_have_arrived=True)
        raise GatewayError(EdeklaracjeDocument.LAPSED)

    # A claim that lapsed while the gateway answered (submission.CLAIM_LAPSES) is no longer this
    # send's, and its release marked the return as one that may have arrived. Sending it again is
    # how its fate is learnt; the reference is logged, being the original's should it be asked for.
    if not submission.record_reference(record, reference_number=answer.reference):
        logger.warning(
            "e-Deklaracje answered reference %s after the claim on return %s lapsed", answer.reference, record.pk
        )
        raise GatewayError(LATE)


def resolve(record: EdeklaracjeDocument) -> bool:
    """Ask the gateway what became of a return in flight and settle it accordingly.

    Returns False while the return is still being processed, so a caller can ask again.

    Raises FilingStateError for a return the gateway has not given a reference for yet, and
    GatewayError when it cannot be asked or its answer settles nothing.
    """
    if not record.reference_number:
        # Claimed, and the gateway has not yet answered the send.
        raise submission.FilingStateError("Still being sent.")

    try:
        with _client(record) as client:
            answer = _call(client, "requestUPO", refId=record.reference_number, language="pl")
    except httpx.HTTPError as error:
        said = _failed(error, otherwise=UNREACHABLE, stage="asking for the UPO", record=record)
        raise GatewayError(said) from error
    except GatewayError as error:
        said = _failed(error, otherwise=UNREADABLE, stage="asking for the UPO", record=record)
        raise GatewayError(said) from error

    if answer.status == ACCEPTED:
        receipt = _receipt(answer.upo)
        if receipt is None:
            logger.warning("e-Deklaracje answered 200 for return %s with no UPO saying it was accepted", record.pk)
            raise GatewayError(NOT_ACCEPTED)
        if receipt.arrived is None:
            logger.warning("The UPO for return %s states no day it arrived", record.pk)
        submission.record_acceptance(
            record, upo=answer.upo, filed_on=receipt.arrived, reference_number=receipt.reference
        )
        return True

    if answer.status in PROCESSING or answer.status == ASK_AGAIN:
        return False

    if answer.status in REFUSED:
        # A refusal of the authorisation leaves the return as it found it (AUTHORISATION_REFUSED).
        # Any other is of the return itself, which its original would have got too, sent as it
        # was; 411 says a return for the period is filed, which the reader is told to look up before
        # anything goes.
        fields = {} if answer.status in AUTHORISATION_REFUSED else {"may_have_arrived": False}
        submission.record_rejection(record, error=_reason(record, answer), **fields)
        return True

    logger.warning("e-Deklaracje answered status %s for return %s", answer.status, record.pk)
    raise GatewayError(_coded(answer.said, answer.status) if answer.said else UNREADABLE)


def _sent(record: EdeklaracjeDocument, document: bytes) -> Answer:
    """What the gateway answered the return with."""
    with _client(record) as client:
        return _call(
            client,
            "sendUnsignDocument",
            document=base64.b64encode(document).decode(),
            language="pl",
            signatureType="PIT",
        )


def _put_back(
    record: EdeklaracjeDocument, error: Exception, *, otherwise: str, may_have_arrived: bool = False
) -> NoReturn:
    """Return a send that got no answer to unsent, saying `otherwise`, and raise it as a GatewayError.

    `may_have_arrived` where the request went out: the return went whole in it.
    """
    said = _failed(error, otherwise=otherwise, stage="sending the return", record=record)
    fields = {"may_have_arrived": True} if may_have_arrived else {}
    submission.release_claim(record, error=said, **fields)

    raise GatewayError(said) from error


def signed(record: EdeklaracjeDocument, revenue: decimal.Decimal) -> bytes:
    """The return as it is sent: the stored one with the authorisation as its last element (spec
    4.2.1), in canonical form after the declaration.

    The stored return holds no authorisation, so the figure never reaches the database.
    """
    root = etree.fromstring(bytes(record.xml), schema.parser())
    root.append(authorisation.element(record.seller, revenue))

    return DECLARATION + etree.tostring(root, method="c14n")


class Receipt(NamedTuple):
    """What a UPO says of the return it was issued for: the reference the Ministry filed it under,
    and the day it arrived, where it states one that can be read."""

    reference: str
    arrived: datetime.date | None


def _receipt(upo: str) -> Receipt | None:
    """What a UPO says, or None for one that is not there, does not say the return was accepted
    (Przyjeto, spec 3.5), or names no reference: the one it is the receipt of may be another
    send's, an original's answered to a duplicate."""
    confirmation = _confirmation(upo)
    if confirmation is None or _stated(confirmation, "Przyjeto") not in {"true", "1"}:
        return None

    # Stripped: the specification's own example of a reference carries a trailing space.
    reference = _stated(confirmation, "NumerReferencyjny")
    if not reference:
        return None

    return Receipt(reference=reference, arrived=_day(confirmation))


def received_on(upo: str) -> datetime.date | None:
    """The day a UPO says the return arrived (DataWplyniecia), in Polish civil time, or None where
    it says none that can be read."""
    confirmation = _confirmation(upo)

    return None if confirmation is None else _day(confirmation)


def _confirmation(upo: str) -> etree._Element | None:
    """A UPO's Potwierdzenie, or None where there is none to read.

    Read, never validated: the UPO's schema fixes the receiving party to the Ministry, which the
    test gateway's and the fake's are not.
    """
    try:
        root = etree.fromstring(upo.encode(), schema.parser())
    except etree.XMLSyntaxError, ValueError:
        return None

    # Potwierdzenie is the whole of the fake's UPO, and inside the signature of the gateway's.
    found = root.xpath("descendant-or-self::*[local-name()='Potwierdzenie']")

    return found[0] if found else None


def _stated(confirmation: etree._Element, name: str) -> str:
    """What a Potwierdzenie states for `name`, stripped."""
    return str(confirmation.xpath(f"string(*[local-name()='{name}'])")).strip()


def _day(confirmation: etree._Element) -> datetime.date | None:
    """The day a Potwierdzenie says the return arrived, in Polish civil time."""
    try:
        arrived = datetime.datetime.fromisoformat(_stated(confirmation, "DataWplyniecia"))
    except ValueError:
        return None

    # A time with no offset is the gateway's own, which is Polish.
    if arrived.tzinfo is None:
        return arrived.date()

    return arrived.astimezone(POLAND_TZ).date()


def _refuse_unsendable(record: EdeklaracjeDocument) -> None:
    """Say what stops this return from being handed over, before anything is claimed.

    The authorisation names the taxpayer from the seller as it is now, and the gateway refuses it
    (412) where it names someone other than the return does, so the two are compared here first.
    """
    if record.is_recorded_by_hand:
        message = f"{record.title} {record.state_phrase}."
        raise submission.FilingStateError(message)

    if refused_as_filed(record):
        raise submission.FilingStateError(filed_already(record))

    seller = record.seller
    now = (
        seller.nip,
        seller.first_name,
        seller.last_name,
        seller.date_of_birth.isoformat() if seller.date_of_birth else "",
    )
    if authorisation.taxpayer(etree.fromstring(bytes(record.xml), schema.parser())) != now:
        raise submission.FilingStateError(CHANGED)


def _client(record: EdeklaracjeDocument) -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, transport=_transport(record.seller.user.pk))


def _transport(owner: int) -> httpx.BaseTransport | None:
    """What the client reaches the gateway through, for the account `owner`: the network, as
    `httpx` opens it.

    With WAD_FAKE_SUBMISSIONS on, the fake gateway's transport, which files what it receives
    under the account, so /fake/ shows it to that account alone.
    """
    if settings.FAKE_SUBMISSIONS:
        return fake_edeklaracje.Edeklaracje(settings.FAKES_DB_PATH).transport(owner)

    return None


def _call(client: httpx.Client, operation: str, **fields: str) -> Answer:
    """Post one operation to the gateway, its fields in the order the schema gives them, and read
    the answer."""
    response = client.post(
        settings.EDEKLARACJE_URL,
        content=_envelope(operation, fields),
        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"urn:{operation}"'},
    )

    return _answer(response, operation)


def _envelope(operation: str, fields: dict[str, str]) -> bytes:
    """A SOAP 1.1 envelope carrying one operation of GateService."""
    envelope = etree.Element(f"{{{SOAP}}}Envelope", nsmap={"soapenv": SOAP, "bra": NAMESPACE})
    body = etree.SubElement(envelope, f"{{{SOAP}}}Body")
    request = etree.SubElement(body, f"{{{NAMESPACE}}}{operation}")
    for name, value in fields.items():
        etree.SubElement(request, f"{{{NAMESPACE}}}{name}").text = value

    return etree.tostring(envelope, encoding="UTF-8", xml_declaration=True)


def _answer(response: httpx.Response, operation: str) -> Answer:
    """What an operation's response says, or GatewayError where it says nothing this can read.

    A SOAP 1.1 fault comes with HTTP 500, an answer with 200; the error names only the status, the
    fault's code or what was missing.
    """
    answered = f"The gateway answered {response.status_code}"

    try:
        root = etree.fromstring(response.content, schema.parser())
    except etree.XMLSyntaxError as error:
        message = f"{answered} with something that is not XML"
        raise GatewayError(message) from error

    fault = root.find(f"{{{SOAP}}}Body/{{{SOAP}}}Fault")
    if fault is not None:
        message = f"{answered} with a SOAP fault {fault.findtext('faultcode') or ''}".rstrip()
        raise GatewayError(message)

    found = root.find(f"{{{SOAP}}}Body/{{{NAMESPACE}}}{operation}Response")
    if found is None:
        message = f"{answered} with no {operation}Response"
        raise GatewayError(message)

    try:
        status = int(found.findtext(f"{{{NAMESPACE}}}status") or "")
    except ValueError as error:
        message = f"{answered} with no status"
        raise GatewayError(message) from error

    return Answer(
        status=status,
        said=(found.findtext(f"{{{NAMESPACE}}}statusOpis") or "").strip(),
        reference=(found.findtext(f"{{{NAMESPACE}}}refId") or "").strip(),
        upo=found.findtext(f"{{{NAMESPACE}}}upo") or "",
    )


def refused_as_filed(record: EdeklaracjeDocument) -> bool:
    """Whether a return was refused because a first return for its period is already filed (411),
    which sending it again can only repeat. Read off the code the refusal states."""
    if record.state != record.State.REJECTED:
        return False

    stated = STATED_CODE.search(record.error)

    return stated is not None and int(stated.group(1)) == ALREADY_FILED


def filed_already(record: EdeklaracjeDocument) -> str:
    """What to do about a return refused because one for its period is filed (411)."""
    return (
        f"A {record.title} is already filed. Find it in e-Urząd Skarbowy and record it under Filed elsewhere. If it "
        "isn't this return, delete this one first."
    )


def _reason(record: EdeklaracjeDocument, answer: Answer) -> str:
    """Why a return was refused, as the gateway put it, and what to do where the code says more:
    for a second first return, for authorising data the tax office does not hold, and for a VAT
    number refused."""
    said = _coded(answer.said, answer.status)

    if answer.status == ALREADY_FILED:
        return f"{said}. {filed_already(record)}"

    if answer.status == WRONG_AUTHORISING_DATA:
        # The form's year rather than the year itself: the refusal is shown, and read over MCP,
        # until the return goes again, which after New Year takes another year's przychód.
        return f"{said}. {WRONG_AUTHORISING_HINT}"

    if answer.status == VAT_NUMBER_REFUSED:
        return f"{said}. {VAT_NUMBER_HINT}"

    return said


def _coded(said: str, code: int) -> str:
    """The gateway's words with its code after them, which is what its help pages explain."""
    return f"{said} (code {code})" if said else f"Code {code}"


def _failed(error: Exception, *, otherwise: str, stage: str, record: EdeklaracjeDocument) -> str:
    """What the reader is told of a failed request, `otherwise`, and what goes to the log: the
    message of a GatewayError raised here, and of anything else its type alone, an HTTP library's
    message being able to quote what was sent."""
    detail = f"{type(error).__name__}: {error}" if type(error) is GatewayError else type(error).__name__
    logger.warning("e-Deklaracje failed %s for return %s: %s", stage, record.pk, detail)

    return otherwise
