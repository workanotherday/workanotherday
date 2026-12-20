from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import tempfile
from typing import TYPE_CHECKING
from unittest import mock

from ksef2 import Client, Environment

from wad.fakes.ksef import Ksef
from wad.seeding import random_nip

if TYPE_CHECKING:
    from collections.abc import Generator

    from ksef2.models import TokenPermission


class _Ksef(Ksef):
    """The fake KSeF on a database of its own, kept for as long as the fake is.

    So a test can ask it what it received after it was taken out of the application's way.
    """

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory()

        super().__init__(pathlib.Path(self._directory.name) / "fakes.sqlite3")


@contextlib.contextmanager
def talking_to() -> Generator[Ksef]:
    """Put the fake KSeF where the application opens its KSeF client, holding its state for this test alone."""
    ksef = _Ksef()

    with mock.patch("wad.ksef.sending.open_client", side_effect=ksef.client):
        yield ksef


def tokens(ksef: Ksef) -> list[str]:
    """Digests of the tokens the fake opened sessions with (`token_digest`), in the order it did."""
    return [session.token_digest for session in ksef.sessions()]


def sent(ksef: Ksef) -> bytes | None:
    """The bytes of the last invoice the fake received, or None if it received none."""
    received = ksef.invoices()

    return ksef.xml(received[0].reference) if received else None


@dataclasses.dataclass(frozen=True)
class SandboxTaxpayer:
    """A taxpayer of KSeF's test environment, and a token for it."""

    nip: str
    token: str = dataclasses.field(repr=False)


@contextlib.contextmanager
def sandbox_taxpayer(*permissions: TokenPermission) -> Generator[SandboxTaxpayer]:
    """Make up a taxpayer in KSeF's own test environment, with a token holding these permissions.

    For the live tests. The test environment lets anyone log in as any NIP with a certificate they
    signed themselves, so this needs no secrets, only the network. The token is revoked afterwards.
    """
    nip = random_nip()

    with Client(environment=Environment.TEST) as client:
        owner = client.authentication.with_test_certificate(nip=nip)
        generated = owner.tokens.generate(permissions=list(permissions), description="wad live test")

        try:
            # KSeF refuses a token it has not activated yet.
            generated.wait()

            yield SandboxTaxpayer(nip=nip, token=generated.token)
        finally:
            owner.tokens.revoke(reference_number=generated.reference_number)
