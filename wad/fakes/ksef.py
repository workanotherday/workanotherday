"""A fake KSeF, standing in for every KSeF environment at once.

It stands in at the library's boundary rather than at the wire: it is what
`wad.ksef.sending.open_client` opens in place of a `ksef2` client, and it answers the part of that
client the application uses. Authenticating with KSeF means fetching its certificates,
encrypting a token against one of them and polling until it is redeemed; a fake of all that
would be an emulation of somebody else's protocol, and what it would exercise is the emulation.
It answers with `ksef2`'s own response models, so a field named wrongly fails here rather than
passing something the real KSeF would not.

By default it behaves as KSeF does. Any token opens a session for any NIP. An invoice sent is
accepted and given a KSeF number and a UPO, unless the account sending it already had an invoice
of the same seller, kind and number accepted in that environment, which makes it a duplicate of
that one. KSeF tells taxpayers apart by their tokens; the fake takes any token, so it tells them
apart by account, and two accounts that type in the same NIP never duplicate each other.
A session lists what it received, and once closed it takes nothing more. A reference it does not
hold is refused. TEST, DEMO and PRODUCTION each hold their own invoices. An export of a taxpayer's
own invoices is ready at once, and holds the ones the account had accepted for that NIP, whatever
sent them; one of its suppliers' invoices holds the ones accepted for any NIP that name it as the
buyer. Suppliers' invoices are the account's too, sent for the supplier's NIP
(`wad.fakes.fa3.issued_elsewhere`). Either covers the range it asked for, by the date it asked for:
the invoice's own, or the day it was received here. A query of their metadata answers an empty page. One it
accepted downloads by its KSeF number as the bytes it arrived as.

What it answers next can be chosen instead (`Outcome`), once: the answer after that is KSeF's
own again. /fake/ chooses it for an instance, and the tests for themselves. An invoice kept
processing stays so until it is settled (`Ksef.settle`), which /fake/ offers.

Everything it holds is in the fakes' database (`store.py`), each step committed before it
answers, so a worker restart or a second worker finds what the first one received.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import enum
import hashlib
import io
import json
import re
import secrets
import zipfile
from typing import TYPE_CHECKING, Self

from ksef2 import (
    ExceptionCode,
    KSeFApiError,
    KSeFAuthError,
    KSeFClientClosedError,
    KSeFExportTimeoutError,
    KSeFPermissionDeniedError,
    KSeFRateLimitError,
    KSeFTransportError,
)
from ksef2.clients import ExportedInvoices
from ksef2.models import (
    ExportStatusInfo,
    FormSchema,
    InvoiceExportStatusResponse,
    InvoicePackage,
    InvoicesFilter,
    InvoiceStatusInfo,
    OnlineSessionResumeState,
    PackagePart,
    QueryInvoicesMetadataResponse,
    SendInvoiceResponse,
    SessionInvoicesResponse,
    SessionInvoiceStatusResponse,
    SessionStatusResponse,
    StatusInfo,
)
from ksef2.raw import spec
from lxml import etree

from wad import schema
from wad.calendar_utils import POLAND_TZ, now_in_poland
from wad.fakes import store
from wad.ksef import fa3

if TYPE_CHECKING:
    import contextlib
    import sqlite3
    from pathlib import Path

    from ksef2.models import InvoiceMetadataParams

# The codes KSeF reports an invoice's processing with, and what it says with each.
PROCESSING = 150
ACCEPTED = 200
DUPLICATE = 440
REFUSED = 450

DESCRIPTIONS = {
    PROCESSING: "Trwa przetwarzanie",
    ACCEPTED: "Sukces",
    DUPLICATE: "Duplikat faktury",
    REFUSED: "Błąd weryfikacji semantyki dokumentu faktury",
}

# What KSeF reports an export ready with.
EXPORTED = 200

# The codes KSeF reports an online session with, and what it says with each. A closed session
# stays CLOSED until every invoice in it is processed, and is then one of the last three.
SESSION_OPEN = 100
SESSION_CLOSED = 170
SESSION_PROCESSED = 200
SESSION_EMPTY = 440
SESSION_FAILED = 445

SESSION_DESCRIPTIONS = {
    SESSION_OPEN: "Sesja interaktywna otwarta",
    SESSION_CLOSED: "Sesja interaktywna zamknięta",
    SESSION_PROCESSED: "Sesja interaktywna przetworzona pomyślnie",
    SESSION_EMPTY: "Sesja anulowana",
    SESSION_FAILED: "Błąd weryfikacji, brak poprawnych faktur",
}

# The page sizes KSeF lists a session's invoices in.
PAGE_SIZES = range(10, 1001)

# What a refusal gives as its detail when it was given no reason of its own.
DEFAULT_REASON = "Refused by the fake KSeF."

# The key material every session is encrypted with, Base64-encoded as KSeF's state holds it: a
# 32-byte AES key and a 16-byte initialization vector. Distinctive, so a test can tell it was stored.
AES_KEY = base64.b64encode(b"fake-ksef-aes-key".ljust(32, b"-")).decode()
IV = base64.b64encode(b"fake-ksef-iv".ljust(16, b"-")).decode()

# How long after an invoice is taken in it gets its KSeF number.
NUMBERED_AFTER = datetime.timedelta(seconds=1)

# How long a session stays open, as KSeF gives one.
SESSION_LIFETIME = datetime.timedelta(hours=12)

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS ksef_sessions (
        reference TEXT PRIMARY KEY,
        environment TEXT NOT NULL,
        nip TEXT NOT NULL,
        token_digest TEXT NOT NULL,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        -- The account that opened it, which is what /fake/ shows its invoices to and what its
        -- invoices are judged duplicates within. Empty for a session opened by a test without an
        -- account.
        owner INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ksef_invoices (
        reference TEXT PRIMARY KEY,
        session_reference TEXT NOT NULL REFERENCES ksef_sessions (reference),
        environment TEXT NOT NULL,
        nip TEXT NOT NULL,
        kind TEXT NOT NULL,
        number TEXT NOT NULL,
        xml BLOB NOT NULL,
        hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        code INTEGER NOT NULL,
        reason TEXT NOT NULL,
        ksef_number TEXT NOT NULL,
        original_ksef_number TEXT NOT NULL,
        original_session_reference TEXT NOT NULL
    )
    """,
    # The exports as kept before suppliers' invoices could be asked for: gone, as they name an account.
    "DROP TABLE IF EXISTS ksef_exports",
    # An export of a taxpayer's invoices: its role on them, and the range of days, by which date, it covers.
    """
    CREATE TABLE IF NOT EXISTS ksef_invoice_exports (
        reference TEXT PRIMARY KEY,
        environment TEXT NOT NULL,
        nip TEXT NOT NULL,
        owner INTEGER,
        role TEXT NOT NULL,
        date_type TEXT NOT NULL,
        first_day TEXT NOT NULL,
        last_day TEXT NOT NULL
    )
    """,
    # One row, the answer chosen for what comes next.
    """
    CREATE TABLE IF NOT EXISTS ksef_next (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        outcome TEXT NOT NULL,
        reason TEXT NOT NULL
    )
    """,
)


# The invoices of the account named by the :owner parameter, or every account's when it is None.
_OWNED = (
    "FROM ksef_invoices i JOIN ksef_sessions s ON s.reference = i.session_reference "
    "WHERE (:owner IS NULL OR s.owner = :owner)"
)


class Outcome(enum.StrEnum):
    """What the fake answers next.

    Each but ACCEPT applies once, to the next invoice sent, for REFUSE_TOKEN to the next
    authentication, a status asked for included, and for those of reading (`READING`) to the next
    export, metadata query or invoice download; then the fake answers as KSeF would again.
    """

    # As KSeF would: accepted, or a duplicate of one accepted before.
    ACCEPT = "accept"
    REFUSE = "refuse"
    # Received and left processing, until settled from /fake/.
    PROCESS = "process"
    # The token is refused, so the connection fails before a session opens and nothing is sent.
    REFUSE_TOKEN = "refuse-token"  # noqa: S105
    # The invoice arrives and is processed as KSeF would, and the connection drops before the
    # answer gets back, so the sender cannot know what happened to it.
    DROP = "drop"
    # The connection drops while the invoice is on its way, so it never arrives, and the sender
    # cannot know that either.
    LOSE = "lose"
    # The token is one that can issue invoices and not read them, so an export, a metadata query or
    # an invoice's download is refused.
    REFUSE_READ = "refuse-read"
    # The connection fails before an export, a metadata query or an invoice's download reaches KSeF.
    UNREACHABLE = "unreachable"
    # KSeF answers an export, a metadata query or an invoice's download with HTTP 429, as it does
    # past its limits.
    LIMIT_REQUESTS = "limit-requests"

    @property
    def label(self) -> str:
        return OUTCOME_LABELS[self]


OUTCOME_LABELS = {
    Outcome.ACCEPT: "Accept",
    Outcome.REFUSE: "Refuse",
    Outcome.PROCESS: "Keep processing",
    Outcome.REFUSE_TOKEN: "Refuse the token",
    Outcome.DROP: "Drop the connection after the invoice arrives",
    Outcome.LOSE: "Drop the connection before the invoice arrives",
    Outcome.REFUSE_READ: "Refuse reading invoices",
    Outcome.UNREACHABLE: "Unreachable for reading invoices",
    Outcome.LIMIT_REQUESTS: "Limit requests for reading invoices",
}

# The outcomes that wait for an export, a metadata query or an invoice's download.
READING = frozenset({Outcome.REFUSE_READ, Outcome.UNREACHABLE, Outcome.LIMIT_REQUESTS})

# The outcomes that wait for something other than an invoice sent.
NOT_ON_SENDING = frozenset({Outcome.REFUSE_TOKEN}) | READING

# How long KSeF tells a client limited to wait before asking again, in seconds (Retry-After).
RETRY_AFTER = 30

# What `ksef2` says where a request got no answer it could use.
TRANSPORT_FAILED = "The HTTP request failed before the SDK could use a response from KSeF."


@dataclasses.dataclass(frozen=True)
class Next:
    """The answer chosen for what comes next, and the reason a refusal gives."""

    outcome: Outcome
    reason: str


@dataclasses.dataclass(frozen=True)
class OpenedSession:
    """A session the fake opened, and a digest of the token it was opened with."""

    reference: str
    environment: str
    nip: str
    token_digest: str
    opened_at: datetime.datetime
    closed: bool


@dataclasses.dataclass(frozen=True)
class ReceivedInvoice:
    """An invoice the fake received, and what it made of it."""

    reference: str
    session_reference: str
    environment: str
    nip: str
    number: str
    received_at: datetime.datetime
    code: int
    reason: str
    # Empty unless accepted; a duplicate's is the number of the invoice it repeats.
    ksef_number: str

    @property
    def status(self) -> str:
        """The code as a word, which is what /fake/ shows."""
        return {PROCESSING: "processing", ACCEPTED: "accepted", DUPLICATE: "duplicate"}.get(self.code, "refused")

    @property
    def processing(self) -> bool:
        return self.code == PROCESSING


class Ksef:
    """The fake KSeF, holding its state in the fakes' database at `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def client(self, environment: str, owner: int | None = None) -> Client:
        """A client for one of the environments, standing in for `ksef2.Client`, for the account `owner`."""
        return Client(self, environment, owner)

    def next(self) -> Next:
        """The answer chosen for what comes next."""
        with self._transaction() as connection:
            return self._next(connection)

    def answer_next(self, outcome: Outcome, reason: str = "") -> None:
        """Choose what the fake answers next. The reason is what a refusal gives."""
        with self._transaction() as connection:
            self._choose(connection, outcome, reason)

    def sessions(self) -> list[OpenedSession]:
        """Every session opened, in the order they were."""
        with self._transaction() as connection:
            rows = connection.execute("SELECT * FROM ksef_sessions ORDER BY rowid").fetchall()

        return [
            OpenedSession(
                reference=row["reference"],
                environment=row["environment"],
                nip=row["nip"],
                token_digest=row["token_digest"],
                opened_at=datetime.datetime.fromisoformat(row["opened_at"]),
                closed=row["closed_at"] is not None,
            )
            for row in rows
        ]

    def invoices(self, owner: int | None = None) -> list[ReceivedInvoice]:
        """Every invoice received, the latest first; only the account `owner`'s, when it is given."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT i.reference, i.session_reference, i.environment, i.nip, i.number, i.received_at, i.code, "
                f"i.reason, i.ksef_number, i.original_ksef_number {_OWNED} ORDER BY i.rowid DESC",
                {"owner": owner},
            ).fetchall()

        return [_received(row) for row in rows]

    def received(self, reference: str, *, owner: int | None) -> ReceivedInvoice | None:
        """The invoice the account `owner` sent under this reference, or None if it sent none. An owner of
        None, a visitor not logged in, sent nothing."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT i.reference, i.session_reference, i.environment, i.nip, i.number, i.received_at, i.code, "
                "i.reason, i.ksef_number, i.original_ksef_number FROM ksef_invoices i "
                "JOIN ksef_sessions s ON s.reference = i.session_reference "
                "WHERE s.owner = :owner AND i.reference = :reference",
                {"owner": owner, "reference": reference},
            ).fetchone()

        return _received(row) if row else None

    def xml(self, reference: str, owner: int | None = None) -> bytes | None:
        """The bytes an invoice arrived as, or None for a reference the fake does not hold, or holds
        for an account other than `owner`, when it is given."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT i.xml {_OWNED} AND i.reference = :reference", {"owner": owner, "reference": reference}
            ).fetchone()

        return bytes(row["xml"]) if row else None

    def settle(self, reference: str, *, accepted: bool, reason: str = "", owner: int | None = None) -> bool:
        """Accept or refuse an invoice kept processing. False if it is not one, or is another account's
        than `owner`, when it is given.

        Accepted, it is what it would have been on arrival: given a KSeF number, or a duplicate of
        the same invoice accepted since.
        """
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT i.* {_OWNED} AND i.reference = :reference AND i.code = :code",
                {"owner": owner, "reference": reference, "code": PROCESSING},
            ).fetchone()
            if row is None:
                return False

            original = _original(connection, row["session_reference"], row["kind"], row["number"])
            if accepted and original is not None:
                connection.execute(
                    "UPDATE ksef_invoices SET code = ?, original_ksef_number = ?, original_session_reference = ? "
                    "WHERE reference = ?",
                    (DUPLICATE, original["ksef_number"], original["session_reference"], reference),
                )
            elif accepted:
                connection.execute(
                    "UPDATE ksef_invoices SET code = ?, ksef_number = ? WHERE reference = ?",
                    (
                        ACCEPTED,
                        _ksef_number(row["nip"], datetime.datetime.fromisoformat(row["received_at"])),
                        reference,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE ksef_invoices SET code = ?, reason = ? WHERE reference = ?",
                    (REFUSED, reason or DEFAULT_REASON, reference),
                )

        return True

    # What the client below asks of KSeF, one request each.

    def authenticate(self) -> None:
        """Accept the token, whatever it is, unless the next answer is to refuse it."""
        with self._transaction() as connection:
            refused = self._next(connection).outcome == Outcome.REFUSE_TOKEN
            if refused:
                self._choose(connection, Outcome.ACCEPT, "")

        if refused:
            raise KSeFAuthError(401, "The token was refused.")

    def open_session(self, environment: str, nip: str, token: str, owner: int | None = None) -> str:
        """Open a session as a taxpayer, for the account `owner`, and give its reference.

        The token is kept as a digest. A token typed into a rehearsal, or a sandbox token exported
        for the seed, is a real credential, and this file leaves with the instance's data.
        """
        reference = _reference("SO")

        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO ksef_sessions (reference, environment, nip, token_digest, opened_at, owner) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (reference, environment, nip, token_digest(token), now_in_poland().isoformat(), owner),
            )

        return reference

    def state(self, session: Session) -> OnlineSessionResumeState:
        """What the library serializes a session as, so it can be resumed."""
        with self._transaction() as connection:
            row = _session(connection, session)

        return OnlineSessionResumeState(
            reference_number=session.reference,
            aes_key=AES_KEY,
            iv=IV,
            form_code=FormSchema.FA3,
            valid_until=datetime.datetime.fromisoformat(row["opened_at"]) + SESSION_LIFETIME,
        )

    def receive(self, session: Session, xml: bytes) -> str:
        """Take an invoice into a session, settle it as the answer chosen says, and give its reference.

        Committed before it answers, dropped connection or not: what KSeF received, it holds.
        """
        reference = _reference("EE")

        with self._transaction() as connection:
            _open_session(connection, session, "wysyłkę faktur")

            chosen = self._next(connection)
            if chosen.outcome not in NOT_ON_SENDING:
                self._choose(connection, Outcome.ACCEPT, "")

            if chosen.outcome != Outcome.LOSE:
                _store(connection, session, reference, xml, chosen)

        if chosen.outcome == Outcome.LOSE:
            raise _send_failed(session, "WriteError", "[Errno 104] Connection reset by peer")

        if chosen.outcome == Outcome.DROP:
            raise _send_failed(session, "RemoteProtocolError", "Server disconnected without sending a response.")

        return reference

    def close_session(self, session: Session) -> None:
        """Close a session. What was sent in it stays as it was settled."""
        with self._transaction() as connection:
            _open_session(connection, session, "jej zamknięcie")
            connection.execute(
                "UPDATE ksef_sessions SET closed_at = ? WHERE reference = ?",
                (now_in_poland().isoformat(), session.reference),
            )

    def session_status(self, session: Session) -> SessionStatusResponse:
        """What KSeF says about a session, with how many invoices it took and how they went."""
        with self._transaction() as connection:
            row = _session(connection, session)
            codes = [
                invoice["code"]
                for invoice in connection.execute(
                    "SELECT code FROM ksef_invoices WHERE session_reference = ?", (session.reference,)
                )
            ]

        opened_at = datetime.datetime.fromisoformat(row["opened_at"])
        closed_at = datetime.datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None
        code = _session_code(closed=closed_at is not None, codes=codes)

        return SessionStatusResponse(
            status=StatusInfo(
                code=code,
                description=SESSION_DESCRIPTIONS[code],
                details=["Nie przesłano faktur"] if code == SESSION_EMPTY else None,
            ),
            date_created=opened_at,
            date_updated=closed_at or opened_at,
            valid_until=opened_at + SESSION_LIFETIME,
            invoice_count=len(codes),
            successful_invoice_count=codes.count(ACCEPTED),
            failed_invoice_count=sum(each not in {PROCESSING, ACCEPTED} for each in codes),
        )

    def session_invoices(
        self, session: Session, page_size: int, continuation_token: str | None
    ) -> SessionInvoicesResponse:
        """One page of the invoices a session received, in the order it did, failed ones included.

        The continuation token is how many invoices the pages before held.
        """
        if page_size not in PAGE_SIZES:
            raise KSeFApiError(
                400, ExceptionCode.VALIDATION_ERROR, f"pageSize must be {PAGE_SIZES.start} to {PAGE_SIZES.stop - 1}."
            )

        before = int(continuation_token or 0)

        with self._transaction() as connection:
            _session(connection, session)
            rows = connection.execute(
                "SELECT * FROM ksef_invoices WHERE session_reference = ? ORDER BY rowid LIMIT ? OFFSET ?",
                (session.reference, page_size + 1, before),
            ).fetchall()

        page = rows[:page_size]
        more = len(rows) > page_size

        return SessionInvoicesResponse(
            continuation_token=str(before + page_size) if more else None,
            invoices=[_reported(row, before + position) for position, row in enumerate(page, start=1)],
        )

    def status(self, session: Session, invoice_reference: str) -> SessionInvoiceStatusResponse:
        """What KSeF says about an invoice in a session."""
        row = self._invoice(session, invoice_reference)

        return _reported(row, row["ordinal"])

    def upo(self, session: Session, invoice_reference: str) -> bytes:
        """The receipt for an accepted invoice. Any other has none."""
        row = self._invoice(session, invoice_reference)
        if row["code"] != ACCEPTED:
            raise KSeFApiError(
                400, ExceptionCode.UPO_NOT_FOUND, f"No UPO for invoice {invoice_reference}: it was not accepted."
            )

        return (
            f"<Potwierdzenie>"
            f"<Opis>Fake KSeF receipt, not a UPO.</Opis>"
            f"<NumerKSeFDokumentu>{row['ksef_number']}</NumerKSeFDokumentu>"
            f"<NumerReferencyjnySesji>{session.reference}</NumerReferencyjnySesji>"
            f"<SkrotDokumentu>{row['hash']}</SkrotDokumentu>"
            f"<DataPrzyjecia>{row['received_at']}</DataPrzyjecia>"
            f"</Potwierdzenie>"
        ).encode()

    def schedule_export(self, environment: str, nip: str, owner: int | None, filters: InvoicesFilter) -> str:
        """Take an export of the taxpayer's invoices, as their seller or their buyer, in the filters'
        range, and give its reference, unless the next answer is one of reading's (`READING`)."""
        with self._transaction() as connection:
            failure = self._read_failure(connection)
            if failure is None:
                reference = _reference("EH")
                connection.execute(
                    "INSERT INTO ksef_invoice_exports "
                    "(reference, environment, nip, owner, role, date_type, first_day, last_day) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        reference,
                        environment,
                        nip,
                        owner,
                        filters.role,
                        filters.date_type,
                        _day(filters.date_from),
                        _day(filters.date_to),
                    ),
                )

        if failure is not None:
            raise failure

        return reference

    def search(self) -> QueryInvoicesMetadataResponse:
        """One page of the metadata of the taxpayer's own invoices, unless the next answer is one of
        reading's (`READING`). The page is empty: the application asks only whether it may read
        (`wad.ksef.reading.can_read`)."""
        with self._transaction() as connection:
            failure = self._read_failure(connection)

        if failure is not None:
            raise failure

        return QueryInvoicesMetadataResponse(has_more=False, is_truncated=False, invoices=[])

    def download(self, environment: str, nip: str, owner: int | None, ksef_number: str) -> bytes:
        """The bytes of an invoice the account had accepted for that NIP, by its KSeF number, unless
        the next answer is one of reading's (`READING`)."""
        with self._transaction() as connection:
            failure = self._read_failure(connection)
            row = connection.execute(
                "SELECT i.xml FROM ksef_invoices i JOIN ksef_sessions s ON s.reference = i.session_reference "
                "WHERE i.environment = ? AND i.nip = ? AND s.owner IS ? AND i.ksef_number = ?",
                (environment, nip, owner, ksef_number),
            ).fetchone()

        if failure is not None:
            raise failure

        if row is None:
            what = f"invoice {ksef_number}"
            raise _not_held(what)

        return bytes(row["xml"])

    def export_status(self, environment: str, nip: str, reference: str) -> InvoiceExportStatusResponse:
        """An export, ready: one part holding its invoices, or none where it holds none."""
        package = self.package(environment, nip, reference)
        now = now_in_poland()
        parts = (
            [
                PackagePart(
                    ordinal_number=1,
                    part_name=f"{reference}-001.zip.aes",
                    method="GET",
                    url=f"https://fake-ksef.invalid/{reference}-001.zip.aes",
                    part_size=len(package),
                    part_hash=_digest(package),
                    encrypted_part_size=len(package),
                    encrypted_part_hash=_digest(package),
                    expiration_date=now + SESSION_LIFETIME,
                )
            ]
            if package
            else []
        )

        return InvoiceExportStatusResponse(
            status=ExportStatusInfo(code=EXPORTED, description="Eksport faktur zakończony sukcesem"),
            completed_date=now,
            package=InvoicePackage(
                invoice_count=len(_package_invoices(package)), size=len(package), parts=parts, is_truncated=False
            ),
        )

    def package(self, environment: str, nip: str, reference: str) -> bytes:
        """The ZIP archive an export's parts make up, empty where it holds no invoice: each invoice
        as `{ksefNumber}.xml`, beside `_metadata.json`."""
        with self._transaction() as connection:
            export = connection.execute(
                "SELECT * FROM ksef_invoice_exports WHERE reference = ? AND environment = ? AND nip = ?",
                (reference, environment, nip),
            ).fetchone()
            if export is None:
                what = f"export {reference}"
                raise _not_held(what)

            rows = connection.execute(
                "SELECT i.nip, i.ksef_number, i.kind, i.number, i.xml, i.hash, i.received_at FROM ksef_invoices i "
                "JOIN ksef_sessions s ON s.reference = i.session_reference "
                "WHERE i.environment = ? AND s.owner IS ? AND i.code = ? ORDER BY i.rowid",
                (environment, export["owner"], ACCEPTED),
            ).fetchall()

        def held(row: sqlite3.Row) -> bool:
            xml = bytes(row["xml"])
            party = row["nip"] if export["role"] == "seller" else _buyer_nip(xml)
            day = _issue_date(xml) if export["date_type"] == "issue_date" else _day(_numbered_at(row))

            return party == nip and export["first_day"] <= day <= export["last_day"]

        exported = [row for row in rows if held(row)]
        if not exported:
            return b""

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for row in exported:
                archive.writestr(f"{row['ksef_number']}.xml", bytes(row["xml"]))
            archive.writestr("_metadata.json", json.dumps({"invoices": [_metadata(row) for row in exported]}))

        return buffer.getvalue()

    def _invoice(self, session: Session, invoice_reference: str) -> sqlite3.Row:
        """An invoice in a session, with where it came in that session, counting from one.

        Only in the session's own environment and for its own taxpayer: a session resumed in
        another KSeF, or as another NIP, holds nothing there.
        """
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT *, (SELECT COUNT(*) FROM ksef_invoices AS earlier "
                "WHERE earlier.session_reference = invoice.session_reference AND earlier.rowid <= invoice.rowid) "
                "AS ordinal FROM ksef_invoices AS invoice "
                "WHERE reference = ? AND session_reference = ? AND environment = ? AND nip = ?",
                (invoice_reference, session.reference, session.environment, session.nip),
            ).fetchone()

        if row is None:
            what = f"invoice {invoice_reference} in session {session.reference}"
            raise _not_held(what)

        return row

    def _transaction(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return store.transaction(self.path, SCHEMA)

    def _read_failure(self, connection: sqlite3.Connection) -> Exception | None:
        """What a read fails with where the answer chosen is one of reading's, which it uses up, or
        nothing where it is not. Raised once the transaction is committed, so the answer is given once."""
        outcome = self._next(connection).outcome
        if outcome not in READING:
            return None

        self._choose(connection, Outcome.ACCEPT, "")

        return READ_FAILURES[outcome]()

    @staticmethod
    def _next(connection: sqlite3.Connection) -> Next:
        row = connection.execute("SELECT outcome, reason FROM ksef_next").fetchone()

        return Next(Outcome(row["outcome"]), row["reason"]) if row else Next(Outcome.ACCEPT, "")

    @staticmethod
    def _choose(connection: sqlite3.Connection, outcome: Outcome, reason: str) -> None:
        connection.execute(
            "INSERT INTO ksef_next (id, outcome, reason) VALUES (1, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET outcome = excluded.outcome, reason = excluded.reason",
            (outcome.value, reason),
        )


class Client:
    """Stands in for `ksef2.Client`, opened against one environment."""

    def __init__(self, ksef: Ksef, environment: str, owner: int | None) -> None:
        self._ksef = ksef
        self.environment = environment
        self._owner = owner

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    @property
    def authentication(self) -> Self:
        return self

    def with_token(self, *, ksef_token: str, nip: str) -> Authenticated:
        self._ksef.authenticate()

        return Authenticated(self._ksef, self.environment, nip, ksef_token, self._owner)


class Authenticated:
    """Stands in for `ksef2`'s authenticated client: a taxpayer's credential, accepted."""

    def __init__(self, ksef: Ksef, environment: str, nip: str, token: str, owner: int | None) -> None:
        self._ksef = ksef
        self._environment = environment
        self._nip = nip
        self._token = token
        self._owner = owner

    def online_session(
        self, *, form_code: FormSchema | None = None, state: OnlineSessionResumeState | str | None = None
    ) -> Session:
        """Open a session, or resume the one `state` saved, as the library does: given one of the two."""
        if state is not None:
            resumed = OnlineSessionResumeState.from_json(state) if isinstance(state, str) else state
            return Session(self._ksef, resumed.reference_number, self._environment, self._nip)

        del form_code

        reference = self._ksef.open_session(self._environment, self._nip, self._token, self._owner)

        return Session(self._ksef, reference, self._environment, self._nip)

    @property
    def invoices(self) -> Invoices:
        return Invoices(self._ksef, self._environment, self._nip, self._owner)


class Invoices:
    """Stands in for `ksef2`'s invoices service: the export of the taxpayer's invoices, a query
    of their metadata, and the download of one."""

    def __init__(self, ksef: Ksef, environment: str, nip: str, owner: int | None) -> None:
        self._ksef = ksef
        self._environment = environment
        self._nip = nip
        self._owner = owner

    def export(self, filters: InvoicesFilter) -> Export:
        reference = self._ksef.schedule_export(self._environment, self._nip, self._owner, filters)

        return Export(self._ksef, self._environment, self._nip, reference)

    def search(self, filters: InvoicesFilter, params: InvoiceMetadataParams | None = None) -> Search:
        del filters, params

        return Search(self._ksef)

    def download(self, ksef_number: str) -> bytes:
        return self._ksef.download(self._environment, self._nip, self._owner, ksef_number)


class Export:
    """Stands in for `ksef2`'s export job: an export the fake took, and its package."""

    def __init__(self, ksef: Ksef, environment: str, nip: str, reference: str) -> None:
        self._ksef = ksef
        self._environment = environment
        self._nip = nip
        self.reference_number = reference

    def get_status(self) -> InvoiceExportStatusResponse:
        return self._ksef.export_status(self._environment, self._nip, self.reference_number)

    def wait(self, *, timeout: float = 120.0, poll_interval: float = 2.0) -> ExportedInvoices:
        """The export's invoices, which the fake has ready at once. One reported still being
        prepared is given up on at once, as the library gives up on one past its timeout."""
        del poll_interval

        status = self.get_status()
        if status.status.code < EXPORTED:
            raise KSeFExportTimeoutError(reference_number=self.reference_number, timeout=timeout)

        if status.package is None or not status.package.parts:
            return ExportedInvoices([], package=status.package)

        return ExportedInvoices(
            [self._ksef.package(self._environment, self._nip, self.reference_number)], package=status.package
        )


class Search:
    """Stands in for `ksef2`'s search of invoice metadata, of which the application reads one page."""

    def __init__(self, ksef: Ksef) -> None:
        self._ksef = ksef

    def first_response(self) -> QueryInvoicesMetadataResponse:
        return self._ksef.search()


class Session:
    """Stands in for `ksef2`'s online session.

    Closed, it answers nothing more, as the library's own refuses every request once it has closed
    its session. Another one resumed from the same state still can.
    """

    def __init__(self, ksef: Ksef, reference: str, environment: str, nip: str) -> None:
        self._ksef = ksef
        self.reference = reference
        # Which KSeF it was opened or resumed in, and as whom.
        self.environment = environment
        self.nip = nip
        self._closed = False

    def resume_state(self) -> OnlineSessionResumeState:
        return self._ksef.state(self)

    def send_invoice(self, *, invoice_xml: bytes) -> SendInvoiceResponse:
        self._ensure_open()

        return SendInvoiceResponse(reference_number=self._ksef.receive(self, invoice_xml))

    def close(self) -> None:
        if self._closed:
            return

        self._ksef.close_session(self)
        self._closed = True

    def get_status(self) -> SessionStatusResponse:
        self._ensure_open()

        return self._ksef.session_status(self)

    def list_invoices(self, *, page_size: int = 10, continuation_token: str | None = None) -> SessionInvoicesResponse:
        self._ensure_open()

        return self._ksef.session_invoices(self, page_size, continuation_token)

    def get_invoice_status(self, *, invoice_reference_number: str) -> SessionInvoiceStatusResponse:
        self._ensure_open()

        return self._ksef.status(self, invoice_reference_number)

    def download_invoice_upo(self, *, reference_number: str) -> bytes:
        self._ensure_open()

        return self._ksef.upo(self, reference_number)

    def _ensure_open(self) -> None:
        if self._closed:
            message = "Session client is closed."
            raise KSeFClientClosedError(message)


def delete_account(connection: sqlite3.Connection, owner: int) -> None:
    """Delete every session the account `owner` opened, every invoice sent in them and every export
    it asked for, in the transaction `connection` holds, which `wad.accounts` shares with the
    gateway's."""
    connection.execute(
        "DELETE FROM ksef_invoices WHERE session_reference IN (SELECT reference FROM ksef_sessions WHERE owner = ?)",
        (owner,),
    )
    connection.execute("DELETE FROM ksef_sessions WHERE owner = ?", (owner,))
    connection.execute("DELETE FROM ksef_invoice_exports WHERE owner = ?", (owner,))


def token_digest(token: str) -> str:
    """What the fake keeps of a token: enough to tell which one opened a session."""
    return hashlib.sha256(token.encode()).hexdigest()


def _session(connection: sqlite3.Connection, session: Session) -> sqlite3.Row:
    """A session as the fake opened it, refused when asked for in another environment or as another NIP."""
    row = connection.execute(
        "SELECT * FROM ksef_sessions WHERE reference = ? AND environment = ? AND nip = ?",
        (session.reference, session.environment, session.nip),
    ).fetchone()

    if row is None:
        what = f"session {session.reference}"
        raise _not_held(what)

    return row


def _open_session(connection: sqlite3.Connection, session: Session, operation: str) -> sqlite3.Row:
    """A session as `_session` finds it, refused as KSeF refuses an operation on one already closed.

    The operation is what KSeF names in the refusal: the sending of invoices, or the closing.
    """
    row = _session(connection, session)

    if row["closed_at"] is not None:
        message = f"Status sesji {SESSION_CLOSED} uniemożliwia {operation}."
        raise KSeFApiError(400, ExceptionCode.UNKNOWN_ERROR, message)

    return row


def _store(connection: sqlite3.Connection, session: Session, reference: str, xml: bytes, chosen: Next) -> None:
    """Keep an invoice that arrived, settled as the answer chosen says."""
    received_at = now_in_poland()
    document = etree.fromstring(xml, schema.parser())
    kind = document.findtext(f".//{{{fa3.NAMESPACE}}}RodzajFaktury") or ""
    number = document.findtext(f".//{{{fa3.NAMESPACE}}}P_2") or ""

    original = _original(connection, session.reference, kind, number)

    code, reason, ksef_number = ACCEPTED, "", _ksef_number(session.nip, received_at)
    duplicated = ("", "")
    if chosen.outcome == Outcome.REFUSE:
        code, reason, ksef_number = REFUSED, chosen.reason or DEFAULT_REASON, ""
    elif chosen.outcome == Outcome.PROCESS:
        code, ksef_number = PROCESSING, ""
    elif original is not None:
        code, ksef_number = DUPLICATE, ""
        duplicated = (original["ksef_number"], original["session_reference"])

    connection.execute(
        "INSERT INTO ksef_invoices (reference, session_reference, environment, nip, kind, number, xml, hash, "
        "received_at, code, reason, ksef_number, original_ksef_number, original_session_reference) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            reference,
            session.reference,
            session.environment,
            session.nip,
            kind,
            number,
            xml,
            _digest(xml),
            received_at.isoformat(),
            code,
            reason,
            ksef_number,
            *duplicated,
        ),
    )


def _session_code(*, closed: bool, codes: list[int]) -> int:
    """The code a session is reported with, given whether it is closed and the codes of its invoices."""
    if not closed:
        return SESSION_OPEN

    if PROCESSING in codes:
        return SESSION_CLOSED

    if not codes:
        return SESSION_EMPTY

    if ACCEPTED not in codes:
        return SESSION_FAILED

    return SESSION_PROCESSED


def _reported(row: sqlite3.Row, ordinal: int) -> SessionInvoiceStatusResponse:
    """An invoice as KSeF reports it, given where it came in its session, counting from one."""
    extensions = None
    if row["code"] == DUPLICATE:
        extensions = {
            "originalKsefNumber": row["original_ksef_number"],
            "originalSessionReferenceNumber": row["original_session_reference"],
        }

    return SessionInvoiceStatusResponse(
        ordinal_number=ordinal,
        invoice_number=row["number"],
        ksef_number=row["ksef_number"] or None,
        reference_number=row["reference"],
        invoice_hash=row["hash"],
        invoicing_date=datetime.datetime.fromisoformat(row["received_at"]),
        status=InvoiceStatusInfo(
            code=row["code"],
            description=DESCRIPTIONS[row["code"]],
            details=[row["reason"]] if row["reason"] else None,
            extensions=extensions,
        ),
    )


def _original(connection: sqlite3.Connection, session_reference: str, kind: str, number: str) -> sqlite3.Row | None:
    """The invoice accepted before that one of this kind and number, sent in this session, would duplicate, if any.

    Only one sent by the same account, in the same environment and as the same seller. Sessions
    opened without an account, by tests, count as one account.
    """
    return connection.execute(
        "SELECT i.ksef_number, i.session_reference FROM ksef_invoices i "
        "JOIN ksef_sessions s ON s.reference = i.session_reference "
        "JOIN ksef_sessions sending ON sending.reference = ? "
        "WHERE s.environment = sending.environment AND s.nip = sending.nip AND s.owner IS sending.owner "
        "AND i.kind = ? AND i.number = ? AND i.code = ?",
        (session_reference, kind, number, ACCEPTED),
    ).fetchone()


def _day(moment: datetime.datetime | str) -> str:
    """A bound of an export's range as the day it falls on in Poland."""
    if isinstance(moment, str):
        moment = datetime.datetime.fromisoformat(moment)

    return moment.astimezone(POLAND_TZ).date().isoformat()


def _numbered_at(row: sqlite3.Row) -> datetime.datetime:
    """When an invoice got its KSeF number, whose date is that of when it was taken in, a moment before."""
    return datetime.datetime.fromisoformat(row["received_at"]) + NUMBERED_AFTER


def _metadata(row: sqlite3.Row) -> dict[str, object]:
    """What an export's `_metadata.json` says of an invoice, its times in UTC as KSeF gives them."""
    xml = bytes(row["xml"])
    document = etree.fromstring(xml, schema.parser())
    totals = {
        name: sum(
            float(each.text or 0) for each in document.iter("{*}*") if re.fullmatch(name, etree.QName(each).localname)
        )
        for name in (r"P_13_\d+(_\d+)?", r"P_14_\d+", "P_15")
    }
    net, vat, gross = totals.values()
    taken_in = datetime.datetime.fromisoformat(row["received_at"]).astimezone(datetime.UTC).isoformat()
    numbered = _numbered_at(row).astimezone(datetime.UTC).isoformat()
    buyer_nip = _buyer_nip(xml)

    return {
        "ksefNumber": row["ksef_number"],
        "invoiceNumber": row["number"],
        "issueDate": _issue_date(xml),
        "invoicingDate": taken_in,
        "acquisitionDate": numbered,
        "permanentStorageDate": numbered,
        "seller": {"nip": row["nip"]},
        "buyer": {"identifier": {"type": "Nip", "value": buyer_nip} if buyer_nip else {"type": "None"}},
        "netAmount": net,
        "grossAmount": gross,
        "vatAmount": vat,
        "currency": document.findtext(f".//{{{fa3.NAMESPACE}}}KodWaluty"),
        "invoicingMode": "Online",
        "invoiceType": "".join(part.capitalize() for part in row["kind"].split("_")),
        "formCode": {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"},
        "isSelfInvoicing": False,
        "hasAttachment": False,
        "invoiceHash": row["hash"],
    }


def _issue_date(xml: bytes) -> str:
    """The day an invoice says it was issued (P_1)."""
    return etree.fromstring(xml, schema.parser()).findtext(f".//{{{fa3.NAMESPACE}}}P_1") or ""


def _buyer_nip(xml: bytes) -> str:
    """The NIP an invoice names its buyer by, empty for a buyer without one."""
    buyer = f"{{{fa3.NAMESPACE}}}Podmiot2/{{{fa3.NAMESPACE}}}DaneIdentyfikacyjne/{{{fa3.NAMESPACE}}}NIP"

    return etree.fromstring(xml, schema.parser()).findtext(buyer) or ""


def _package_invoices(package: bytes) -> list[str]:
    """The invoices an export's archive holds."""
    if not package:
        return []

    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        return [name for name in archive.namelist() if name.endswith(".xml")]


def _received(row: sqlite3.Row) -> ReceivedInvoice:
    return ReceivedInvoice(
        reference=row["reference"],
        session_reference=row["session_reference"],
        environment=row["environment"],
        nip=row["nip"],
        number=row["number"],
        received_at=datetime.datetime.fromisoformat(row["received_at"]),
        code=row["code"],
        reason=row["reason"],
        ksef_number=row["ksef_number"] or row["original_ksef_number"],
    )


def _reference(kind: str) -> str:
    """A reference number shaped as KSeF's are: the date, what it refers to, and random hex."""
    first, second, check = (secrets.token_hex(size).upper() for size in (5, 5, 1))

    return f"{now_in_poland():%Y%m%d}-{kind}-{first}-{second}-{check}"


def _ksef_number(nip: str, received_at: datetime.datetime) -> str:
    """A KSeF number: the seller's NIP, the day it was received, twelve hex digits, and a CRC-8 of the rest."""
    body = f"{nip}-{received_at:%Y%m%d}-{secrets.token_hex(6).upper()}"

    return f"{body}-{_crc8(body.encode()):02X}"


def _crc8(data: bytes) -> int:
    """CRC-8 with the polynomial 0x07 and nothing to start from, which is what a KSeF number ends in."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF

    return crc


def _digest(xml: bytes) -> str:
    """The invoice's hash as KSeF reports it: SHA-256, in base64."""
    return base64.b64encode(hashlib.sha256(xml).digest()).decode()


def _cannot_read() -> KSeFPermissionDeniedError:
    """The 403 KSeF answers a token that can issue invoices and not read them with, detailed as
    KSeF details it."""
    details = spec.ForbiddenProblemDetails(
        title="Forbidden",
        status=403,
        detail="Brak wymaganych uprawnień.",
        reasonCode="missing-permissions",
        security={"requiredAnyOfPermissions": ["InvoiceRead"], "presentPermissions": ["InvoiceWrite"]},
        timestamp=now_in_poland(),
    )

    return KSeFPermissionDeniedError(403, "missing-permissions: InvoiceRead required, InvoiceWrite present.", details)


def _unreachable() -> KSeFTransportError:
    """What `ksef2` raises where the connection to KSeF fails before a request reaches it."""
    return KSeFTransportError(
        TRANSPORT_FAILED, cause_type="ConnectError", cause_message="[Errno 111] Connection refused"
    )


def _send_failed(session: Session, cause_type: str, cause_message: str) -> KSeFTransportError:
    """What `ksef2` raises where the connection drops while an invoice is sent: KSeF may or may not
    have it."""
    return KSeFTransportError(
        TRANSPORT_FAILED,
        hint="Check `session.list_invoices()` before resending the invoice.",
        method="POST",
        path=f"/sessions/online/{session.reference}/invoices",
        cause_type=cause_type,
        cause_message=cause_message,
        outcome_ambiguous=True,
    )


def _limited() -> KSeFRateLimitError:
    """The 429 KSeF answers past its limits with, with its Retry-After, as `ksef2` raises it."""
    answer = spec.TooManyRequestsResponse(
        status=spec.Status(
            code=429,
            description="Too Many Requests",
            details=[f"Przekroczono limit żądań. Spróbuj ponownie po {RETRY_AFTER} sekundach."],
        )
    )

    return KSeFRateLimitError(RETRY_AFTER, "KSeF rate limit exceeded: Too Many Requests", answer)


# What a read fails with, by the answer of reading's chosen.
READ_FAILURES = {Outcome.REFUSE_READ: _cannot_read, Outcome.UNREACHABLE: _unreachable, Outcome.LIMIT_REQUESTS: _limited}


def _not_held(what: str) -> KSeFApiError:
    """KSeF's answer for a reference it does not hold: a 400, which the library raises as KSeFApiError."""
    return KSeFApiError(400, ExceptionCode.VALIDATION_ERROR, f"No {what}.")
