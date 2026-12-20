"""The fake gateway (`wad/fakes/gateway.py`) installed for a test, and what a test asks it.

What makes it worth having over a canned response is the key. The fake holds the private half of
the certificate the application seals payloads to, so a test can ask it what document arrived
rather than asserting on ciphertext - which is the only way to tell a payload that would open at
the other end from one that merely looks like it.

The ways a conversation breaks that the fake does not offer on /fake/ are arranged here by
patching the fake's own handlers, as the tests of KSeF patch the fake KSeF's.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import functools
import json
import pathlib
import tempfile
from typing import TYPE_CHECKING, Any
from unittest import mock

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import override_settings
from lxml import etree

from wad.fakes import gateway
from wad.fakes.gateway import NAMESPACE, Gateway

if TYPE_CHECKING:
    from collections.abc import Generator


@functools.cache
def _key() -> rsa.RSAPrivateKey:
    """One key for every fake of the run, because making one costs more than most tests do."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@functools.cache
def expired() -> pathlib.Path:
    """A certificate that ran out yesterday, which is what a rotated one looks like from here."""
    written = pathlib.Path(tempfile.mkdtemp()) / "expired.pem"
    written.write_bytes(gateway.certificate(_key(), -datetime.timedelta(days=1)))

    return written


class _Gateway(Gateway):
    """The fake gateway on a database of its own, kept for as long as the fake is, and every request it was sent."""

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        directory = pathlib.Path(self._directory.name)

        super().__init__(directory / "fakes.sqlite3")

        self.certificate_path = directory / "gateway.pem"
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request, owner: int | None = None) -> httpx.Response:
        self.requests.append(request)

        return super().handle(request, owner)

    def metadata(self) -> bytes:
        """The InitUpload document the last session was opened with."""
        return self._last("/api/Storage/InitUploadSigned").content

    def declares(self, *names: str) -> str:
        """What the metadata stated for one element, the first at that path, as the gateway reads it."""
        path = "/".join(f"{{{NAMESPACE}}}{name}" for name in names)

        found = etree.fromstring(self.metadata()).find(f".//{path}")
        if found is None:
            message = f"The metadata declares no {'/'.join(names)}."
            raise AssertionError(message)

        return found.text or ""

    def uploaded(self) -> httpx.Request:
        """The request that put the last part into storage."""
        [*_, put] = [request for request in self.requests if gateway.STORAGE.fullmatch(request.url.host)]

        return put

    def finished(self) -> dict[str, Any]:
        """What the last session was closed with."""
        return json.loads(self._last("/api/Storage/FinishUpload").content)

    def authorisation(self) -> bytes:
        """The authorising data that came with the last document, decrypted.

        Under the same key as the document, which is what ties the authorisation to this
        submission rather than to any other. The fake keeps none of it; this reads the request.
        """
        content = base64.b64decode(self.declares("AuthData"))

        return self.decrypt(self.declares("EncryptionKey"), self.declares("IV"), content)

    def document(self) -> bytes | None:
        """The last document handed over, as the fake opened it."""
        return self.xml(self.documents()[0].reference)

    def reported(self, reference: str) -> dict[str, Any]:
        """What the gateway says when asked about a reference, as the application asks it."""
        return self.status(
            httpx.Request("GET", f"https://test-e-dokumenty.mf.gov.pl/api/Storage/Status/{reference}")
        ).json()

    def _last(self, path: str) -> httpx.Request:
        [*_, last] = [request for request in self.requests if request.url.path.endswith(path)]

        return last

    @staticmethod
    def _new_key() -> rsa.RSAPrivateKey:
        return _key()


@contextlib.contextmanager
def talking_to() -> Generator[_Gateway]:
    """Put the fake gateway where the application reaches the gateway, holding its state for this test alone.

    Its certificate is the one payloads are sealed to while it is, as the switch arranges for an
    instance.
    """
    fake = _Gateway()
    fake.certificate_path.write_bytes(fake.certificate())

    with (
        mock.patch("wad.jpk_gateway.sending._transport", side_effect=fake.transport),
        override_settings(JPK_GATEWAY_CERTIFICATE=str(fake.certificate_path)),
    ):
        yield fake


def refusing_sessions(code: int, message: str) -> contextlib.AbstractContextManager[object]:
    """Have the gateway refuse to open a session, as it does for metadata it will not take."""
    refusal = httpx.Response(400, json={"Code": code, "Message": message, "RequestId": "17-2d-c3"})

    return mock.patch.object(Gateway, "open_session", return_value=refusal)


def unreachable(handler: str) -> contextlib.AbstractContextManager[object]:
    """Take one of the fake's calls off the air, such as `store` (storage) or `status`."""
    lost = httpx.ConnectError(f"No route to {handler}.")

    return mock.patch.object(Gateway, handler, side_effect=lost)


def answering_status(answer: object) -> contextlib.AbstractContextManager[object]:
    """Have the gateway answer a status request with this JSON as it stands, whatever its shape."""
    # Encoded here because httpx sends no body at all for `json=None`, and null is an answer.
    answered = httpx.Response(200, content=json.dumps(answer).encode(), headers={"Content-Type": "application/json"})

    return mock.patch.object(Gateway, "status", return_value=answered)


def answer_lost_on_closing() -> contextlib.AbstractContextManager[object]:
    """Close the session and process its document, and drop the connection before the answer gets back."""
    finish = Gateway.finish

    def finished_then_lost(self: Gateway, request: httpx.Request) -> httpx.Response:
        finish(self, request)

        message = "Server disconnected without sending a response."
        raise httpx.RemoteProtocolError(message)

    return mock.patch.object(Gateway, "finish", finished_then_lost)
