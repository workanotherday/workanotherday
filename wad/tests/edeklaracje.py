"""The fake e-Deklaracje (`wad/fakes/edeklaracje.py`) installed for a test, and what a test asks it.

What it is worth over a canned response is that it reads what arrives as the gateway would: it
takes the authorisation off the return and checks the rest against the form's schema, so a test
can ask it what return arrived rather than asserting on base64.

The ways a conversation breaks that the fake does not offer on /fake/ are arranged here by patching
the fake's own handlers, as `wad/tests/gateway.py` does for the JPK gateway.
"""

from __future__ import annotations

import base64
import contextlib
import pathlib
import tempfile
from typing import TYPE_CHECKING
from unittest import mock

import httpx
from lxml import etree

from wad.fakes import edeklaracje
from wad.fakes.edeklaracje import Edeklaracje

if TYPE_CHECKING:
    from collections.abc import Generator


class _Edeklaracje(Edeklaracje):
    """The fake on a database of its own, kept for as long as the fake is, and every request it was sent."""

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory()

        super().__init__(pathlib.Path(self._directory.name) / "fakes.sqlite3")

        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request, owner: int | None = None) -> httpx.Response:
        self.requests.append(request)

        return super().handle(request, owner)

    def last(self, operation: str) -> httpx.Request:
        """The last request that asked for `operation`."""
        [*_, found] = [request for request in self.requests if f"<bra:{operation}>".encode() in request.content]

        return found

    def sent(self) -> bytes:
        """The last return as it was sent, its authorisation included, decoded from the request."""
        root = etree.fromstring(self.last("sendUnsignDocument").content)

        return base64.b64decode(root.findtext(f".//{{{edeklaracje.NAMESPACE}}}document") or "")

    def kept(self) -> bytes | None:
        """The last return as the fake kept it, without its authorisation."""
        return self.xml(self.returns()[0].reference)


@contextlib.contextmanager
def talking_to() -> Generator[_Edeklaracje]:
    """Put the fake where the application reaches e-Deklaracje, holding its state for this test alone."""
    fake = _Edeklaracje()

    with mock.patch("wad.edeklaracje.sending._transport", side_effect=fake.transport):
        yield fake


def answering(operation: str, status: int, said: str, **fields: str) -> contextlib.AbstractContextManager[object]:
    """Have the gateway answer `operation` ("send" or "upo") with this status, whatever it was sent."""
    response = f"{'sendUnsignDocument' if operation == 'send' else 'requestUPO'}Response"
    answer = edeklaracje._response(response, **fields, status=status, statusOpis=said)

    return mock.patch.object(Edeklaracje, operation, return_value=answer)


def faulting(operation: str) -> contextlib.AbstractContextManager[object]:
    """Have the gateway answer `operation` with a SOAP fault."""
    return mock.patch.object(Edeklaracje, operation, return_value=edeklaracje._fault("soapenv:Server", "Awaria"))


def unreachable(
    operation: str, error: type[httpx.HTTPError] = httpx.ConnectError
) -> contextlib.AbstractContextManager[object]:
    """Take one of the fake's operations off the air, failing as `error` does."""
    return mock.patch.object(Edeklaracje, operation, side_effect=error("No route to e-Deklaracje."))


def answer_lost_on_sending() -> contextlib.AbstractContextManager[object]:
    """Take the return and process it, and drop the connection before the answer gets back."""
    send = Edeklaracje.send

    def sent_then_lost(self: Edeklaracje, fields: dict[str, str], owner: int | None = None) -> httpx.Response:
        send(self, fields, owner)

        message = "Server disconnected without sending a response."
        raise httpx.RemoteProtocolError(message)

    return mock.patch.object(Edeklaracje, "send", sent_then_lost)
