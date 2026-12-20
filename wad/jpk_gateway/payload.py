"""The document as the gateway takes it: zipped, encrypted, and its key sealed to the Ministry.

Nothing about the shape here is a choice. The Specyfikacja interfejsów usług JPK sets every
parameter of it: one ZIP holding one document, AES-256 in CBC with PKCS#7 padding under a key
generated on this side, and that key sealed with RSA PKCS#1 v1.5 to the certificate the
Ministry publishes. The metadata declares each of those back to the gateway, so the two have
to agree element by element or the document is refused after it has been stored.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import io
import logging
import pathlib
import secrets
import zipfile
from typing import NamedTuple

from cryptography import x509
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from django.conf import settings

from wad.fakes import gateway as fake_gateway

logger = logging.getLogger(__name__)

# What the reader is told where nothing they can do here will get the file sent: the details are
# the operator's, in the log.
UNSENDABLE = "Cannot send to the Ministry from here. Download the file, send it with Klient JPK_WEB and record its UPO."

# The Ministry's public key certificates, downloaded from the JPK downloads page and kept
# here because a key is what the payload is sealed to: fetching it over the network on each
# send would make the seal only as good as whatever answered. One per environment, since the
# test gateway holds a different private key and a document sealed to the wrong one is
# accepted and then rejected hours later as improperly encrypted. They are published at
# https://www.podatki.gov.pl/podatki-firmowe/jednolity-plik-kontrolny/jpk_vat-z-deklaracja/pliki-do-pobrania
CERTIFICATES = pathlib.Path(__file__).parent / "certificates"

KEY_BYTES = 32
IV_BYTES = 16

# AES has a 128-bit block whatever the key size, and PKCS#7 pads to it.
BLOCK_BITS = 128

# 60MB, the largest part the gateway takes. A document over it is split binarily into parts
# of this size; a year's revenue register is far smaller.
MAX_PART_BYTES = 62_914_560


class PackagingError(Exception):
    """Raised when the document cannot be made into something the gateway would take."""


class Package(NamedTuple):
    """One document ready to be handed over, and everything the metadata has to declare."""

    document: bytes
    encrypted: bytes
    key: bytes
    iv: bytes
    sealed_key: bytes


def certificate() -> x509.Certificate:
    """The Ministry's public key certificate for the gateway this deployment talks to.

    An expired one refuses rather than being used. The Ministry reissues these every two
    years, and a key that has been rotated seals a payload nothing at the other end can open
    - which arrives as a status hours after the deadline rather than as a refusal here.

    With WAD_FAKE_SUBMISSIONS on, the fake gateway's own, read from the key it holds, so the
    two always agree.
    """
    if settings.FAKE_SUBMISSIONS:
        issued = fake_gateway.Gateway(settings.FAKES_DB_PATH).certificate()
    else:
        issued = pathlib.Path(settings.JPK_GATEWAY_CERTIFICATE).read_bytes()

    loaded = x509.load_pem_x509_certificate(issued)

    if loaded.not_valid_after_utc < datetime.datetime.now(tz=datetime.UTC):
        logger.error(
            "The Ministry's encryption certificate expired on %s. Download the current one from the JPK_PD "
            "downloads page and name its file in WAD_JPK_GATEWAY_CERTIFICATE.",
            f"{loaded.not_valid_after_utc:%-d %B %Y}",
        )
        raise PackagingError(UNSENDABLE)

    return loaded


def package(document: bytes, *, name: str) -> Package:
    """Compress, encrypt and seal one document.

    The key and the initialisation vector are fresh per package. They travel with it - the
    key sealed to the Ministry, the vector in the clear in the metadata - so reusing either
    would buy nothing and make two sends of the same file look alike to anyone holding both.

    Raises PackagingError for a document the gateway would need split into parts, which
    nothing this application produces comes near.
    """
    key = secrets.token_bytes(KEY_BYTES)
    iv = secrets.token_bytes(IV_BYTES)
    encrypted = encrypt(_zipped(document, name=name), key=key, iv=iv)

    if len(encrypted) > MAX_PART_BYTES:
        logger.error(
            "A document comes to %s bytes once packaged, over the %s a part may be.", len(encrypted), MAX_PART_BYTES
        )
        raise PackagingError(
            "Too large to send from here. Download the file, send it with Klient JPK_WEB and record its UPO."
        )

    return Package(
        document=document,
        encrypted=encrypted,
        key=key,
        iv=iv,
        sealed_key=certificate().public_key().encrypt(key, asymmetric_padding.PKCS1v15()),  # ty: ignore[missing-union-attribute]
    )


def encrypt(plaintext: bytes, *, key: bytes, iv: bytes) -> bytes:
    """AES-256-CBC with PKCS#7 padding, which is the only encryption the gateway reads."""
    padder = padding.PKCS7(BLOCK_BITS).padder()
    padded = padder.update(plaintext) + padder.finalize()

    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()

    return encryptor.update(padded) + encryptor.finalize()


def sha256(content: bytes) -> str:
    """The digest the metadata states for the document, base64 rather than hex."""
    return base64.b64encode(hashlib.sha256(content).digest()).decode()


def md5(content: bytes) -> str:
    """The digest the metadata states for an uploaded part, base64 rather than hex.

    MD5 because Azure Blob Storage checks the upload against it as `Content-MD5`, which is
    what it offers; nothing here relies on it for anything but transport integrity.
    """
    return base64.b64encode(hashlib.md5(content).digest()).decode()  # noqa: S324


def _zipped(document: bytes, *, name: str) -> bytes:
    """The document in a ZIP of its own, deflated.

    One archive holding one file, without the splitting some ZIP tools do on their own: what
    the gateway splits, it splits binarily afterwards.
    """
    buffer = io.BytesIO()

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, document)

    return buffer.getvalue()
