"""A fake of the Ministry's document gateway, and of the storage it hands uploads to.

It stands in at the wire: it is the transport of the `httpx` client
`wad.jpk_gateway.sending` opens, so what reaches it is the application's real requests and what
comes back is real responses. It holds the private half of the certificate the application seals
payloads to (`wad.jpk_gateway.payload.certificate` reads it from the fake with the fakes on), so
it opens what it is sent as the tax office would.

The conversation is the one the Specyfikacja interfejsów usług JPK describes: a session opened
with metadata, one part put where the session says, the session closed, and a status asked for
afterwards. By default it behaves as the gateway does. Storage keeps a part only at the address
the session gave and only with the MD5 sent alongside it. Closing the session processes the
document: the part is checked against the MD5 the metadata declared, decrypted with the key the
metadata seals to the fake, taken out of its archive, checked against the digest and size the
metadata declared, and then against the schema of its form. A document that passes is accepted
and given a UPO; one that fails is refused with the gateway's code for what failed. A reference
it does not hold gets code 300.

What it answers next for a document that opens can be chosen instead (`Outcome`), once: refuse
the authorising data, as the gateway does when they are not what the tax office holds, or keep
processing until settled (`Gateway.settle`), which /fake/ offers.

Everything it holds is in the fakes' database (`store.py`), its key included, each step
committed before it answers, so a worker restart or a second process finds the same key and
what the first one received. The authorising data are not kept: the revenue figure in them is a
credential, and this file leaves with the instance's data.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import enum
import functools
import hashlib
import io
import json
import re
import secrets
import uuid
import zipfile
import zlib
from typing import TYPE_CHECKING

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.x509.oid import NameOID
from lxml import etree

from wad import authorisation, schema, submission
from wad.calendar_utils import now_in_poland
from wad.fakes import store

if TYPE_CHECKING:
    import contextlib
    import sqlite3
    from pathlib import Path

    from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes

NAMESPACE = "http://e-dokumenty.mf.gov.pl"

# The storage accounts the gateway hands uploads to. Which of the hundred a session lands in is
# chosen per session, as the gateway does.
STORAGE = re.compile(r"taxdocumentstorage\d{2}tst\.blob\.core\.windows\.net")

# The codes the gateway reports a document's processing with, and what it says with each, in the
# specification's words.
OPEN = 100
RECEIVED = 101
PROCESSING = 120
ACCEPTED = 200
UNKNOWN = 300
NOT_AS_SCHEMA = 401
NOT_A_ZIP = 410
NOT_DECRYPTED = 412
# The specification has no code of the part's own.
DIGEST_DIFFERS = PART_DIFFERS = 413
AUTHORISATION_REFUSED = 419

DESCRIPTIONS = {
    OPEN: "Rozpoczęto sesję przesyłania plików",
    RECEIVED: "Odebrano 1 z 1 zadeklarowanych plików",
    PROCESSING: "Sesja została poprawnie zakończona. Dane zostały poprawnie zapisane. Trwa weryfikacja dokumentu",
    ACCEPTED: "Przetwarzanie dokumentu zakończone poprawnie, pobierz UPO",
    UNKNOWN: "Nieprawidłowy numer referencyjny",
    NOT_AS_SCHEMA: "Weryfikacja negatywna - dokument niezgodny ze schematem XSD",
    NOT_A_ZIP: "Przesłane pliki nie są prawidłowym archiwum ZIP",
    NOT_DECRYPTED: "Dokument nieprawidłowo zaszyfrowany",
    DIGEST_DIFFERS: "Suma kontrolna dokumentu niezgodna z deklarowaną wartością",
    AUTHORISATION_REFUSED: "Weryfikacja negatywna - błąd w danych autoryzujących",
}

# The forms the gateway takes, by the namespace of their documents.
FORMS = {
    form.NAMESPACE: form for model, form in submission.FORMS.items() if model not in submission.EDEKLARACJE_DOCUMENTS
}

# How long a session waits for its part, as the gateway gives it.
SESSION_TIMEOUT = 900

# AES has a 128-bit block whatever the key size, and PKCS#7 pads to it.
BLOCK_BITS = 128

# How long the fake's certificate is valid for, counted from when its key was made.
CERTIFICATE_LIFETIME = datetime.timedelta(days=3650)

SCHEMA = (
    # One row, the key the fake opens what it is sent with, and the certificate it is sealed to.
    """
    CREATE TABLE IF NOT EXISTS gateway_key (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        private_key BLOB NOT NULL,
        certificate BLOB NOT NULL
    )
    """,
    # A session, what its metadata declared, the part uploaded into it and the document it
    # carried once opened, and the status the gateway reports for it.
    """
    CREATE TABLE IF NOT EXISTS gateway_sessions (
        reference TEXT PRIMARY KEY,
        opened_at TEXT NOT NULL,
        document_name TEXT NOT NULL,
        content_length INTEGER NOT NULL,
        hash TEXT NOT NULL,
        sealed_key TEXT NOT NULL,
        iv TEXT NOT NULL,
        blob TEXT NOT NULL,
        upload_url TEXT NOT NULL,
        part_hash TEXT NOT NULL,
        part BLOB,
        finished_at TEXT,
        -- The order sessions were closed in, counting from one, so documents list in the order
        -- they were handed over.
        closed INTEGER,
        document BLOB,
        nip TEXT NOT NULL,
        code INTEGER NOT NULL,
        upo TEXT NOT NULL,
        -- The account that opened it, which is what /fake/ shows its document to, whether or not
        -- the document opened. Empty for a session opened by a test without an account.
        owner INTEGER
    )
    """,
    # One row, the answer chosen for the next document that opens.
    """
    CREATE TABLE IF NOT EXISTS gateway_next (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        outcome TEXT NOT NULL
    )
    """,
)


class Outcome(enum.StrEnum):
    """What the fake answers for the next document that opens, matches what was declared and conforms
    to its schema.

    Each but ACCEPT applies once; then the fake answers as the gateway would again.
    """

    # As the gateway would for a taxpayer whose authorising data match: a UPO.
    ACCEPT = "accept"
    # Code 419, which the gateway gives when the authorising data are not what the tax office holds.
    REFUSE = "refuse"
    # Code 120, until settled from /fake/.
    PROCESS = "process"

    @property
    def label(self) -> str:
        return OUTCOME_LABELS[self]


OUTCOME_LABELS = {
    Outcome.ACCEPT: "Accept",
    Outcome.REFUSE: "Refuse the authorising data",
    Outcome.PROCESS: "Keep processing",
}

# The code a document that opens is given, by the answer chosen.
CODES = {
    Outcome.ACCEPT: ACCEPTED,
    Outcome.REFUSE: AUTHORISATION_REFUSED,
    Outcome.PROCESS: PROCESSING,
}


# The sessions of the account named by the :owner parameter, or every account's when it is None.
_OWNED = "FROM gateway_sessions WHERE (:owner IS NULL OR owner = :owner)"


@dataclasses.dataclass(frozen=True)
class ReceivedDocument:
    """A document handed over by closing its session, and what the fake made of it."""

    reference: str
    name: str
    # Empty for a document that did not open.
    nip: str
    received_at: datetime.datetime
    code: int
    opened: bool

    @property
    def description(self) -> str:
        return DESCRIPTIONS.get(self.code, "")

    @property
    def status(self) -> str:
        """The code as a word, which is what /fake/ shows."""
        return {PROCESSING: "processing", ACCEPTED: "accepted"}.get(self.code, "refused")

    @property
    def processing(self) -> bool:
        return self.code == PROCESSING


class Gateway:
    """The fake gateway, holding its state in the fakes' database at `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def transport(self, owner: int | None = None) -> httpx.MockTransport:
        """What an `httpx` client reaches the gateway and its storage through, for the account `owner`."""
        return httpx.MockTransport(lambda request: self.handle(request, owner))

    def certificate(self) -> bytes:
        """The certificate payloads are sealed to, in PEM. Its key is made the first time it is asked for."""
        with self._transaction() as connection:
            return bytes(self._key(connection)["certificate"])

    def decrypt(self, sealed_key: str, iv: str, content: bytes) -> bytes:
        """Undo what the application did to a payload, with the key sealed to the fake and the vector beside it.

        Both as the metadata states them, in base64. Raises ValueError for content that was not
        encrypted to this fake's key.
        """
        with self._transaction() as connection:
            private_key = bytes(self._key(connection)["private_key"])

        return _decrypted(private_key, sealed_key, iv, content)

    def next(self) -> Outcome:
        """The answer chosen for the next document that opens."""
        with self._transaction() as connection:
            return self._next(connection)

    def answer_next(self, outcome: Outcome) -> None:
        """Choose what the fake answers for the next document that opens."""
        with self._transaction() as connection:
            self._choose(connection, outcome)

    def documents(self, owner: int | None = None) -> list[ReceivedDocument]:
        """Every document handed over, the latest first; only the account `owner`'s, when it is given."""
        return self._documents("ORDER BY closed DESC", {"owner": owner})

    def received(self, reference: str, *, owner: int | None) -> ReceivedDocument | None:
        """The document the account `owner` handed over under this reference, or None if it handed over none.
        An owner of None, a visitor not logged in, handed over nothing."""
        found = self._documents(
            "AND owner = :owner AND reference = :reference", {"owner": owner, "reference": reference}
        )

        return found[0] if found else None

    def _documents(self, clauses: str, parameters: dict[str, object]) -> list[ReceivedDocument]:
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT reference, document_name, nip, finished_at, code, document IS NOT NULL AS opened "
                f"{_OWNED} AND finished_at IS NOT NULL {clauses}",
                parameters,
            ).fetchall()

        return [
            ReceivedDocument(
                reference=row["reference"],
                name=row["document_name"],
                nip=row["nip"],
                received_at=datetime.datetime.fromisoformat(row["finished_at"]),
                code=row["code"],
                opened=bool(row["opened"]),
            )
            for row in rows
        ]

    def xml(self, reference: str, owner: int | None = None) -> bytes | None:
        """The document as the fake opened it, or None for a reference it holds no opened document for,
        or holds one for an account other than `owner`, when it is given."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT document {_OWNED} AND reference = :reference AND document IS NOT NULL",
                {"owner": owner, "reference": reference},
            ).fetchone()

        return bytes(row["document"]) if row else None

    def settle(self, reference: str, *, accepted: bool, owner: int | None = None) -> bool:
        """Accept a document kept processing, or refuse its authorising data. False if it is not one, or
        is another account's than `owner`, when it is given."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT * {_OWNED} AND reference = :reference AND code = :code",
                {"owner": owner, "reference": reference, "code": PROCESSING},
            ).fetchone()
            if row is None:
                return False

            if accepted:
                self._report(connection, reference, ACCEPTED, upo=_upo(row))
            else:
                self._report(connection, reference, AUTHORISATION_REFUSED)

        return True

    # The wire: the gateway's three calls and the storage's one, each a request and a response.

    def handle(self, request: httpx.Request, owner: int | None = None) -> httpx.Response:
        if STORAGE.fullmatch(request.url.host):
            return self.store(request)

        if request.url.path.endswith("/api/Storage/InitUploadSigned"):
            return self.open_session(request, owner)

        if request.url.path.endswith("/api/Storage/FinishUpload"):
            return self.finish(request)

        if "/api/Storage/Status/" in request.url.path:
            return self.status(request)

        return httpx.Response(404)

    def open_session(self, request: httpx.Request, owner: int | None = None) -> httpx.Response:
        """Open a session for the document the metadata declares, for the account `owner`, and say where
        its part goes.

        The Content-MD5 handed back is the part's digest as declared, which storage checks the
        arriving bytes against.
        """
        reference = secrets.token_hex(16)
        blob = str(uuid.uuid4())
        account = f"taxdocumentstorage{secrets.randbelow(100):02d}tst.blob.core.windows.net"
        upload_url = f"https://{account}/{reference}/{blob}?sig={secrets.token_urlsafe(16)}"

        try:
            declared = _Declared(request.content)
            session = {
                "reference": reference,
                "opened_at": now_in_poland().isoformat(),
                "document_name": declared.text("Document", "FileName"),
                "content_length": int(declared.text("Document", "ContentLength")),
                "hash": declared.text("Document", "HashValue"),
                "sealed_key": declared.text("EncryptionKey"),
                "iv": declared.text("IV"),
                "blob": blob,
                "upload_url": upload_url,
                "part_hash": declared.text("FileSignature", "HashValue"),
                "code": OPEN,
                "owner": owner,
            }
            part_name = declared.text("FileSignature", "FileName")
        except (etree.XMLSyntaxError, LookupError, ValueError) as error:
            return httpx.Response(400, json={"Message": f"The fake gateway cannot read this metadata: {error}"})

        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO gateway_sessions (reference, opened_at, document_name, content_length, hash, sealed_key, "
                "iv, blob, upload_url, part_hash, nip, code, upo, owner) VALUES (:reference, :opened_at, "
                ":document_name, :content_length, :hash, :sealed_key, :iv, :blob, :upload_url, :part_hash, '', :code, "
                "'', :owner)",
                session,
            )

        return httpx.Response(
            200,
            json={
                "ReferenceNumber": reference,
                "TimeoutInSec": SESSION_TIMEOUT,
                "RequestToUploadFileList": [
                    {
                        "BlobName": blob,
                        "FileName": part_name,
                        "Url": upload_url,
                        "Method": "PUT",
                        "HeaderList": [
                            {"Key": "Content-MD5", "Value": session["part_hash"]},
                            {"Key": "x-ms-blob-type", "Value": "BlockBlob"},
                        ],
                    }
                ],
            },
        )

    def store(self, request: httpx.Request) -> httpx.Response:
        """Keep a part, as storage does: only at the address a session gave, signature and all, and
        only when its bytes have the MD5 sent alongside them.

        Whether that MD5 is the one the metadata declared is the gateway's to check, once the
        session is closed.
        """
        if request.headers.get("Content-MD5", "") != _md5(request.content):
            return _storage_error(400, "Md5Mismatch")

        with self._transaction() as connection:
            stored = connection.execute(
                "UPDATE gateway_sessions SET part = ?, code = ? WHERE upload_url = ? AND finished_at IS NULL",
                (request.content, RECEIVED, str(request.url)),
            ).rowcount

        if not stored:
            return _storage_error(403, "AuthenticationFailed")

        return httpx.Response(201)

    def finish(self, request: httpx.Request) -> httpx.Response:
        """Close a session, which hands its document over, and process it.

        Processed here and committed before the answer, so the status asked for next is the
        verdict, unless the answer chosen is to keep processing.
        """
        closing = json.loads(request.content)
        reference = str(closing.get("ReferenceNumber", ""))

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM gateway_sessions WHERE reference = ? AND finished_at IS NULL", (reference,)
            ).fetchone()
            if row is None or row["part"] is None or closing.get("AzureBlobNameList") != [row["blob"]]:
                return httpx.Response(
                    400, json={"Message": f"The fake gateway holds no upload to close for {reference}."}
                )

            code, document = self._processed(connection, row)
            upo = _upo(row) if code == ACCEPTED else ""

            connection.execute(
                "UPDATE gateway_sessions SET finished_at = ?, closed = (SELECT COALESCE(MAX(closed), 0) + 1 "
                "FROM gateway_sessions), document = ?, nip = ?, code = ?, upo = ? WHERE reference = ?",
                (now_in_poland().isoformat(), document, _nip(document), code, upo, reference),
            )

        return httpx.Response(200, json={})

    def status(self, request: httpx.Request) -> httpx.Response:
        """What the gateway has made of a session's document so far, and its UPO once it has one."""
        reference = request.url.path.rstrip("/").rsplit("/", 1)[-1]

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT code, upo FROM gateway_sessions WHERE reference = ?", (reference,)
            ).fetchone()

        code, upo = (row["code"], row["upo"]) if row else (UNKNOWN, "")

        return httpx.Response(
            200,
            json={
                "Code": code,
                "Description": DESCRIPTIONS.get(code, ""),
                "Details": "",
                "Upo": upo,
                "Timestamp": now_in_poland().isoformat(),
            },
        )

    def _processed(self, connection: sqlite3.Connection, row: sqlite3.Row) -> tuple[int, bytes | None]:
        """The code a closed session's document is given, and the document if it opened."""
        if _md5(bytes(row["part"])) != row["part_hash"]:
            return PART_DIFFERS, None

        try:
            private_key = bytes(self._key(connection)["private_key"])
            archive = _decrypted(private_key, row["sealed_key"], row["iv"], bytes(row["part"]))
        except ValueError:
            return NOT_DECRYPTED, None

        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as opened:
                document = opened.read(opened.namelist()[0])
        except zipfile.BadZipFile, zlib.error, IndexError:
            return NOT_A_ZIP, None

        digest = base64.b64encode(hashlib.sha256(document).digest()).decode()
        if digest != row["hash"] or len(document) != row["content_length"]:
            return DIGEST_DIFFERS, document

        if not _conforms(document):
            return NOT_AS_SCHEMA, document

        chosen = self._next(connection)
        self._choose(connection, Outcome.ACCEPT)

        return CODES[chosen], document

    def _key(self, connection: sqlite3.Connection) -> sqlite3.Row:
        """The fake's key and certificate, made in this transaction if it has none yet."""
        row = connection.execute("SELECT private_key, certificate FROM gateway_key").fetchone()
        if row is not None:
            return row

        key = self._new_key()
        connection.execute(
            "INSERT INTO gateway_key (id, private_key, certificate) VALUES (1, ?, ?)",
            (
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
                certificate(key, CERTIFICATE_LIFETIME),
            ),
        )

        return connection.execute("SELECT private_key, certificate FROM gateway_key").fetchone()

    @staticmethod
    def _new_key() -> rsa.RSAPrivateKey:
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @staticmethod
    def _report(connection: sqlite3.Connection, reference: str, code: int, *, upo: str = "") -> None:
        connection.execute("UPDATE gateway_sessions SET code = ?, upo = ? WHERE reference = ?", (code, upo, reference))

    def _transaction(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return store.transaction(self.path, SCHEMA)

    @staticmethod
    def _next(connection: sqlite3.Connection) -> Outcome:
        row = connection.execute("SELECT outcome FROM gateway_next").fetchone()

        return Outcome(row["outcome"]) if row else Outcome.ACCEPT

    @staticmethod
    def _choose(connection: sqlite3.Connection, outcome: Outcome) -> None:
        connection.execute(
            "INSERT INTO gateway_next (id, outcome) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET outcome = excluded.outcome",
            (outcome.value,),
        )


def delete_account(connection: sqlite3.Connection, owner: int) -> None:
    """Delete every session the account `owner` opened, and the document each carried, in the
    transaction `connection` holds, which `wad.accounts` shares with the fake KSeF's."""
    connection.execute("DELETE FROM gateway_sessions WHERE owner = ?", (owner,))


def certificate(key: rsa.RSAPrivateKey, lifetime: datetime.timedelta) -> bytes:
    """A self-signed certificate for the key, in PEM, valid from two days ago for `lifetime` from now."""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fake JPK gateway")])
    now = datetime.datetime.now(tz=datetime.UTC)

    issued = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(now + lifetime)
        .sign(key, hashes.SHA256())
    )

    return issued.public_bytes(serialization.Encoding.PEM)


class _Declared:
    """What an InitUpload document declares, as the gateway reads it."""

    def __init__(self, content: bytes) -> None:
        self._root = etree.fromstring(content, schema.parser())

    def text(self, *names: str) -> str:
        """The text of the first element at the path of names, anywhere in the document.

        Raises LookupError when it declares none.
        """
        path = "/".join(f"{{{NAMESPACE}}}{name}" for name in names)

        found = self._root.find(f".//{path}")
        if found is None or not found.text:
            message = f"no {'/'.join(names)}"
            raise LookupError(message)

        return found.text


def _decrypted(private_key: bytes, sealed_key: str, iv: str, content: bytes) -> bytes:
    """AES-256-CBC undone under the key sealed with RSA PKCS#1 v1.5 to the private key, in PEM."""
    key = _private_key(private_key).decrypt(  # ty: ignore[missing-union-attribute]
        base64.b64decode(sealed_key), asymmetric_padding.PKCS1v15()
    )

    decryptor = Cipher(algorithms.AES(key), modes.CBC(base64.b64decode(iv))).decryptor()
    padded = decryptor.update(content) + decryptor.finalize()

    unpadder = padding.PKCS7(BLOCK_BITS).unpadder()

    return unpadder.update(padded) + unpadder.finalize()


def _upo(row: sqlite3.Row) -> str:
    """The receipt for an accepted document, standing in for the signed one the gateway issues."""
    return (
        f"<Potwierdzenie>"
        f"<Opis>Fake gateway receipt, not a UPO.</Opis>"
        f"<NumerReferencyjny>{row['reference']}</NumerReferencyjny>"
        f"<NazwaPlikuDokumentu>{row['document_name']}</NazwaPlikuDokumentu>"
        f"<SkrotDokumentu>{row['hash']}</SkrotDokumentu>"
        f"<DataWplywu>{now_in_poland().isoformat()}</DataWplywu>"
        f"</Potwierdzenie>"
    )


def _conforms(document: bytes) -> bool:
    """Whether a document is XML that conforms to the schema of its form, which its root's namespace
    names. One in a namespace of no form here has no schema to be checked against, and passes."""
    try:
        root = etree.fromstring(document, schema.parser())
    except etree.XMLSyntaxError:
        return False

    form = FORMS.get(etree.QName(root).namespace)

    return form is None or schema.conforms(document, name=form.SCHEMA)


def _nip(document: bytes | None) -> str:
    """The taxpayer a document names, or nothing for one that did not open or names none."""
    if document is None:
        return ""

    try:
        return authorisation.taxpayer_nip(etree.fromstring(document, schema.parser()))
    except etree.XMLSyntaxError:
        return ""


def _md5(content: bytes) -> str:
    """The digest storage and the metadata state a part by: MD5, in base64."""
    return base64.b64encode(hashlib.md5(content).digest()).decode()  # noqa: S324


def _storage_error(status: int, code: str) -> httpx.Response:
    """Storage's answer for a part it will not keep: a status and an XML error naming why."""
    return httpx.Response(status, content=f"<?xml version='1.0'?><Error><Code>{code}</Code></Error>".encode())


@functools.cache
def _private_key(pem: bytes) -> PrivateKeyTypes:
    """The private key in `pem`, loaded once: checking an RSA key as it is loaded takes 35ms."""
    return serialization.load_pem_private_key(pem, None)
