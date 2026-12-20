"""A fake of e-Deklaracje, the Ministry's gateway for returns sent from software.

It stands in at the wire: it is the transport of the `httpx` client `wad.edeklaracje.sending`
opens, so what reaches it is the application's real SOAP requests and what comes back is real
SOAP responses, `sendUnsignDocument` and `requestUPO` as GateService 4.0 defines them. It takes a
PIT-28, a VAT-UE and a VAT-UEK, told apart by the namespace of the return.

By default it behaves as the gateway does. A return is processed as it arrives, and the status
asked for afterwards is the verdict: one whose last element is not DaneAutoryzujace is refused
with 409; the rest of it is checked against the stored schema of its form (401, with the
validator's message); an authorisation naming someone other than the return's taxpayer gets 412;
an identical return accepted before is answered 200 with the original's UPO, and a first PIT-28
for a NIP and year that already has one accepted gets 411. Whether the gateway answers 411 to a
second VAT-UE for a month is undocumented, and its catalog takes several for one, so the fake does
not. A reference it does not hold gets 300. Each of these is counted within the account that sent
the return.

What it answers for a return that passes can be chosen instead (`Outcome`), once: refuse the
authorising data, with 414 as the gateway does for a kwota the tax office does not hold, or keep
processing until settled (`Edeklaracje.settle`), which /fake/ offers. The UPO an accepted return
gets is shaped as the Ministry's Potwierdzenie and says it is the fake's.

Everything it holds is in the fakes' database (`store.py`), each return committed before it
answers. Each return is kept without its authorisation: the revenue figure in it is a credential,
and this file leaves with the instance's data.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import dataclasses
import datetime
import enum
import hashlib
import hmac
import secrets
from typing import TYPE_CHECKING

import httpx
from django.conf import settings
from lxml import etree

from wad import authorisation, pit28, schema, vatue
from wad.calendar_utils import now_in_poland
from wad.edeklaracje import NAMESPACE, SOAP
from wad.fakes import store
from wad.schema import SchemaValidationError

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Generator
    from pathlib import Path

# The statuses the gateway reports a return's processing with, and what it says with each, in
# the specification's words.
ACCEPTED = 200
UNKNOWN = 300
PROCESSING = 301
NOT_VALID = 401
WRONG_ELEMENTS = 409
ALREADY_FILED = 411
SOMEONE_ELSE = 412
AUTHORISATION_REFUSED = 414

DESCRIPTIONS = {
    ACCEPTED: "Przetwarzanie dokumentu zakończone poprawnie, pobierz UPO",
    UNKNOWN: "Brak dokumentu",
    PROCESSING: "Dokument w trakcie przetwarzania, sprawdź wynik następnej weryfikacji dokumentu",
    NOT_VALID: "Dokument niezgodny ze schematem xsd",
    WRONG_ELEMENTS: "Dokument zawiera niewłaściwą ilość i/lub rodzaj elementów",
    ALREADY_FILED: "W systemie jest już złożony dokument z takim identyfikatorem podatkowym",
    SOMEONE_ELSE: "Niezgodność danych autoryzujących z danymi w dokumencie (NIP, PESEL, data, nazwisko, imię)",
    AUTHORISATION_REFUSED: "Błąd w danych autoryzujących",
}

DUPLICATE = "Przesłałeś duplikat, pobrane UPO dotyczy oryginału dokumentu"

# The form a return is, as its KodFormularza names it: a PIT-28, or one of the two VAT-UE forms by
# their namespaces.
PIT_28 = "PIT-28"
VAT_UE_FORMS = {form.namespace: form for form in vatue.FORMS.values()}

SCHEMA = (
    # A return received, without its authorisation, and what the fake made of it. The document is
    # empty for one that could not be read at all. Its digest is of the document as it arrived,
    # authorisation included, which is what the gateway tells an identical return by (FAQ question
    # 44, "wartość kanoniczną tego pliku"). Keyed with the instance's secret: everything else the
    # authorisation states is in the document kept, so a plain digest would give the kwota away to
    # anyone trying the amounts it can be.
    """
    CREATE TABLE IF NOT EXISTS edeklaracje_returns (
        reference TEXT PRIMARY KEY,
        received_at TEXT NOT NULL,
        -- The order returns arrived in, counting from one.
        received INTEGER NOT NULL,
        document BLOB,
        digest TEXT NOT NULL,
        nip TEXT NOT NULL,
        -- The form, as its KodFormularza names it, and the period it is for: a year, and for a
        -- VAT-UE its month.
        form TEXT NOT NULL,
        year INTEGER,
        month INTEGER,
        purpose TEXT NOT NULL,
        kod_urzedu TEXT NOT NULL,
        code INTEGER NOT NULL,
        description TEXT NOT NULL,
        upo TEXT NOT NULL,
        -- The account that sent it, which is what /fake/ shows it to. Empty for a return sent by a
        -- test without an account.
        owner INTEGER
    )
    """,
    # One row, the answer chosen for the next return that passes.
    """
    CREATE TABLE IF NOT EXISTS edeklaracje_next (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        outcome TEXT NOT NULL
    )
    """,
)


class Outcome(enum.StrEnum):
    """What the fake answers for the next return that passes its checks.

    Each but ACCEPT applies once; then the fake answers as the gateway would again.
    """

    # As the gateway would for a taxpayer whose authorising data match: a UPO.
    ACCEPT = "accept"
    # Status 414, which the gateway gives when the authorising data are not what the tax office holds.
    REFUSE = "refuse"
    # Status 301, until settled from /fake/.
    PROCESS = "process"

    @property
    def label(self) -> str:
        return OUTCOME_LABELS[self]


OUTCOME_LABELS = {
    Outcome.ACCEPT: "Accept",
    Outcome.REFUSE: "Refuse the authorising data",
    Outcome.PROCESS: "Keep processing",
}

# The status a return that passes is given, by the answer chosen.
CODES = {
    Outcome.ACCEPT: ACCEPTED,
    Outcome.REFUSE: AUTHORISATION_REFUSED,
    Outcome.PROCESS: PROCESSING,
}

# The returns of the account named by the :owner parameter, or every account's when it is None.
_OWNED = "FROM edeklaracje_returns WHERE (:owner IS NULL OR owner = :owner)"


@dataclasses.dataclass(frozen=True)
class ReceivedReturn:
    """A return the fake received, and what it made of it."""

    reference: str
    # Empty for a return that could not be read.
    nip: str
    form: str
    year: int | None
    month: int | None
    purpose: str
    received_at: datetime.datetime
    code: int
    description: str
    opened: bool

    @property
    def name(self) -> str:
        """What /fake/ calls it: the form and its period, and for a PIT-28 what it was filed as."""
        if self.year is None:
            return "Unreadable document"

        if self.month is not None:
            return f"{self.form} {datetime.date(self.year, self.month, 1):%B %Y}"

        corrected = " correction" if self.purpose == pit28.Purpose.CORRECTION else ""

        return f"{self.form} {self.year}{corrected}"

    @property
    def status(self) -> str:
        """The status as a word, which is what /fake/ shows."""
        return {PROCESSING: "processing", ACCEPTED: "accepted"}.get(self.code, "refused")

    @property
    def processing(self) -> bool:
        return self.code == PROCESSING


class Edeklaracje:
    """The fake gateway, holding its state in the fakes' database at `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def transport(self, owner: int | None = None) -> httpx.MockTransport:
        """What an `httpx` client reaches the gateway through, for the account `owner`."""
        return httpx.MockTransport(lambda request: self.handle(request, owner))

    def next(self) -> Outcome:
        """The answer chosen for the next return that passes."""
        with self._transaction() as connection:
            return self._next(connection)

    def answer_next(self, outcome: Outcome) -> None:
        """Choose what the fake answers for the next return that passes."""
        with self._transaction() as connection:
            self._choose(connection, outcome)

    def returns(self, owner: int | None = None) -> list[ReceivedReturn]:
        """Every return received, the latest first; only the account `owner`'s, when it is given."""
        return self._returns("ORDER BY received DESC", {"owner": owner})

    def received(self, reference: str, *, owner: int | None) -> ReceivedReturn | None:
        """The return the account `owner` sent under this reference, or None if it sent none. An owner
        of None, a visitor not logged in, sent nothing."""
        found = self._returns("AND owner = :owner AND reference = :reference", {"owner": owner, "reference": reference})

        return found[0] if found else None

    def xml(self, reference: str, owner: int | None = None) -> bytes | None:
        """A return as the fake kept it, without its authorisation, or None for a reference it holds no
        readable return for, or holds one for an account other than `owner`, when it is given."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT document {_OWNED} AND reference = :reference AND document IS NOT NULL",
                {"owner": owner, "reference": reference},
            ).fetchone()

        return bytes(row["document"]) if row else None

    def settle(self, reference: str, *, accepted: bool, owner: int | None = None) -> bool:
        """Accept a return kept processing, or refuse its authorising data. False if it is not one, or
        is another account's than `owner`, when it is given."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT * {_OWNED} AND reference = :reference AND code = :code",
                {"owner": owner, "reference": reference, "code": PROCESSING},
            ).fetchone()
            if row is None:
                return False

            settled = {"code": AUTHORISATION_REFUSED, "description": DESCRIPTIONS[AUTHORISATION_REFUSED], "upo": ""}
            if accepted:
                settled = self._against_history(connection, dict(row), row["owner"]) or {
                    "code": ACCEPTED,
                    "description": DESCRIPTIONS[ACCEPTED],
                    "upo": _upo(row),
                }

            connection.execute(
                "UPDATE edeklaracje_returns SET code = :code, description = :description, upo = :upo "
                "WHERE reference = :reference",
                {**settled, "reference": reference},
            )

        return True

    def _returns(self, clauses: str, parameters: dict[str, object]) -> list[ReceivedReturn]:
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT reference, nip, form, year, month, purpose, received_at, code, description, "
                f"document IS NOT NULL AS opened {_OWNED} {clauses}",
                parameters,
            ).fetchall()

        return [
            ReceivedReturn(
                reference=row["reference"],
                nip=row["nip"],
                form=row["form"],
                year=row["year"],
                month=row["month"],
                purpose=row["purpose"],
                received_at=datetime.datetime.fromisoformat(row["received_at"]),
                code=row["code"],
                description=row["description"],
                opened=bool(row["opened"]),
            )
            for row in rows
        ]

    # The wire: the gateway's two operations, each a SOAP request and a SOAP response.

    def handle(self, request: httpx.Request, owner: int | None = None) -> httpx.Response:
        try:
            operation, fields = _request(request.content)
        except etree.XMLSyntaxError, LookupError:
            return _fault("soapenv:Client", "Błędny komunikat SOAP")

        if operation == "sendUnsignDocument":
            return self.send(fields, owner)

        if operation == "requestUPO":
            return self.upo(fields, owner)

        return _fault("soapenv:Client", f"Nieznana operacja {operation}")

    def send(self, fields: dict[str, str], owner: int | None = None) -> httpx.Response:
        """Take a return, process it, and answer with its reference.

        Processed here and committed before the answer, so the status asked for next is the
        verdict, unless the answer chosen is to keep processing.
        """
        reference = secrets.token_hex(16)

        with self._transaction() as connection:
            row = {
                **self._processed(connection, fields.get("document", ""), owner),
                "reference": reference,
                "received_at": now_in_poland().isoformat(),
                "owner": owner,
            }
            if row["code"] == ACCEPTED and not row["upo"]:
                row["upo"] = _upo(row)

            connection.execute(
                "INSERT INTO edeklaracje_returns (reference, received_at, received, document, digest, nip, form, "
                "year, month, purpose, kod_urzedu, code, description, upo, owner) VALUES (:reference, :received_at, "
                "(SELECT COALESCE(MAX(received), 0) + 1 FROM edeklaracje_returns), :document, :digest, :nip, :form, "
                ":year, :month, :purpose, :kod_urzedu, :code, :description, :upo, :owner)",
                row,
            )

        return _response(
            "sendUnsignDocumentResponse", refId=reference, status=PROCESSING, statusOpis=DESCRIPTIONS[PROCESSING]
        )

    def upo(self, fields: dict[str, str], owner: int | None = None) -> httpx.Response:
        """What the gateway has made of a return so far, and its UPO once it has one; a return another
        account than `owner` sent is one it does not hold."""
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT code, description, upo {_OWNED} AND reference = :reference",
                {"owner": owner, "reference": fields.get("refId", "").strip()},
            ).fetchone()

        if row is None:
            return _response("requestUPOResponse", status=UNKNOWN, statusOpis=DESCRIPTIONS[UNKNOWN])

        if row["code"] == ACCEPTED:
            return _response("requestUPOResponse", upo=row["upo"], status=ACCEPTED, statusOpis=row["description"])

        return _response("requestUPOResponse", status=row["code"], statusOpis=row["description"])

    def _processed(self, connection: sqlite3.Connection, encoded: str, owner: int | None) -> dict[str, object]:
        """What a return comes to, as the row that keeps it: the document without its authorisation,
        who it names, and the status it is given, by itself and then beside what the account sent
        before."""
        kept = _checked(encoded)
        if kept["code"] != ACCEPTED:
            return kept

        answered = self._against_history(connection, kept, owner)
        if answered is not None:
            return {**kept, **answered}

        chosen = self._next(connection)
        self._choose(connection, Outcome.ACCEPT)

        return {**kept, "code": CODES[chosen], "description": DESCRIPTIONS[CODES[chosen]]}

    @staticmethod
    def _against_history(
        connection: sqlite3.Connection, kept: dict[str, object], owner: object
    ) -> dict[str, object] | None:
        """What a return that passed its own checks is answered for what the account had accepted
        before, whether it arrives or is accepted after processing: the original's UPO for an
        identical return, 411 for a second first PIT-28 of a NIP and year. Nothing where neither."""
        parameters = {
            "owner": owner,
            "reference": kept.get("reference", ""),
            "digest": kept["digest"],
            "nip": kept["nip"],
            "year": kept["year"],
            "code": ACCEPTED,
            "form": PIT_28,
        }

        original = connection.execute(
            f"SELECT upo {_OWNED} AND reference != :reference AND digest = :digest AND code = :code "
            "ORDER BY received LIMIT 1",
            parameters,
        ).fetchone()
        if original is not None:
            return {"code": ACCEPTED, "description": DUPLICATE, "upo": original["upo"]}

        if kept["form"] != PIT_28 or kept["purpose"] != pit28.Purpose.FIRST:
            return None

        filed = connection.execute(
            f"SELECT 1 {_OWNED} AND reference != :reference AND form = :form AND nip = :nip AND year = :year "
            "AND code = :code",
            parameters,
        ).fetchone()
        if filed is not None:
            return {"code": ALREADY_FILED, "description": DESCRIPTIONS[ALREADY_FILED], "upo": ""}

        return None

    @contextlib.contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with store.transaction(self.path, SCHEMA) as connection:
            yield connection

    @staticmethod
    def _next(connection: sqlite3.Connection) -> Outcome:
        row = connection.execute("SELECT outcome FROM edeklaracje_next").fetchone()

        return Outcome(row["outcome"]) if row else Outcome.ACCEPT

    @staticmethod
    def _choose(connection: sqlite3.Connection, outcome: Outcome) -> None:
        connection.execute(
            "INSERT INTO edeklaracje_next (id, outcome) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET outcome = excluded.outcome",
            (outcome.value,),
        )


def delete_account(connection: sqlite3.Connection, owner: int) -> None:
    """Delete every return the account `owner` sent, in the transaction `connection` holds, which
    `wad.accounts` shares with the other fakes'."""
    connection.execute("DELETE FROM edeklaracje_returns WHERE owner = ?", (owner,))


def _checked(encoded: str) -> dict[str, object]:
    """A return as received, checked as the gateway checks one by itself: readable, ending in its
    authorisation, valid against its form's schema without it, and authorised by its taxpayer. One
    that passes is given ACCEPTED, for what the account sent before to decide."""
    try:
        sent = etree.fromstring(base64.b64decode(encoded, validate=True), schema.parser())
    except (binascii.Error, ValueError, etree.XMLSyntaxError) as error:
        return _kept(None, code=NOT_VALID, description=f"{DESCRIPTIONS[NOT_VALID]}: {error}")

    # Of the document as it arrived, before the authorisation is taken off.
    digest = hmac.new(settings.SECRET_KEY.encode(), etree.tostring(sent, method="c14n"), hashlib.sha256).hexdigest()

    # Exactly one authorisation, the last element. Every one is taken off before anything of the
    # return is kept, so no kwota is kept with a return refused for carrying two.
    signatures = sent.findall(f"{{{authorisation.NAMESPACE}}}DaneAutoryzujace")
    last = sent[-1] if len(sent) else None
    for each in signatures:
        sent.remove(each)
    if len(signatures) != 1 or last is not signatures[0]:
        return _kept(sent, digest=digest, code=WRONG_ELEMENTS)

    signature = signatures[0]
    document = etree.tostring(sent, method="c14n")

    try:
        _validate(sent, document)
    except (SchemaValidationError, ValueError) as error:
        return _kept(
            sent, digest=digest, document=document, code=NOT_VALID, description=f"{DESCRIPTIONS[NOT_VALID]}: {error}"
        )

    if authorisation.person(signature) != authorisation.taxpayer(sent):
        return _kept(sent, digest=digest, document=document, code=SOMEONE_ELSE)

    return _kept(sent, digest=digest, document=document, code=ACCEPTED)


def _kept(
    sent: etree._Element | None,
    *,
    code: int,
    digest: str = "",
    document: bytes | None = None,
    description: str = "",
) -> dict[str, object]:
    """A row of edeklaracje_returns for a return as received, `document` being what is kept of it
    and `digest` that of the whole of it as it arrived."""
    row: dict[str, object] = {
        "document": document,
        "digest": digest,
        "nip": "",
        "form": "",
        "year": None,
        "month": None,
        "purpose": "",
        "code": code,
        "description": description or DESCRIPTIONS[code],
        "kod_urzedu": "",
        "upo": "",
    }
    if sent is None:
        return row

    year = _header(sent, "Rok")
    month = _header(sent, "Miesiac")
    vat_ue = VAT_UE_FORMS.get(etree.QName(sent).namespace)

    return {
        **row,
        "nip": authorisation.taxpayer(sent)[0],
        "form": vat_ue.code if vat_ue else PIT_28,
        "year": int(year) if year.isdigit() else None,
        "month": int(month) if month.isdigit() else None,
        # Both VAT-UE forms state CelZlozenia 1, so a VAT-UE's purpose is which form it is.
        "purpose": vatue.purpose_of(etree.tostring(sent)) if vat_ue else _header(sent, "CelZlozenia"),
        "kod_urzedu": _header(sent, "KodUrzedu"),
    }


def _validate(sent: etree._Element, document: bytes) -> None:
    """Check a return without its authorisation against the schema of its form, which its namespace
    names: a VAT-UE's or a VAT-UEK's, and any other a PIT-28's."""
    if etree.QName(sent).namespace in VAT_UE_FORMS:
        vatue.validate(document)
    else:
        pit28.validate(document)


def _header(sent: etree._Element, name: str) -> str:
    """What a return's Naglowek states for `name`."""
    return sent.findtext(f"{{*}}Naglowek/{{*}}{name}") or ""


def _upo(row: dict[str, object] | sqlite3.Row) -> str:
    """The receipt for an accepted return: the Potwierdzenie the test gateway answers with, without
    the signature around it, and saying it is the fake's."""
    received_at = datetime.datetime.fromisoformat(str(row["received_at"]))
    root = etree.Element("Potwierdzenie", wersjaSchemy="6-0")
    for name, value in (
        ("NazwaPodmiotuPrzyjmujacego", "Fake e-Deklaracje, not a UPO"),
        ("NumerReferencyjny", row["reference"]),
        ("SkrotDokumentu", f"[{str(row['digest'])[:32].upper()}]"),
        ("NazwaStrukturyLogicznej", _structure(row["form"], row["year"])),
        ("DataWplyniecia", received_at.isoformat(timespec="milliseconds")),
        ("NIP1", row["nip"]),
        ("KodUrzedu", row["kod_urzedu"]),
        ("KodFormularza", row["form"]),
        ("Przyjeto", "true"),
    ):
        etree.SubElement(root, name).text = str(value or "")

    return etree.tostring(root, encoding="UTF-8", xml_declaration=True).decode()


def _structure(code: object, year: object) -> str:
    """The form a return is, as a UPO names it."""
    vat_ue = next((form for form in VAT_UE_FORMS.values() if form.code == code), None)
    if vat_ue is not None:
        return (
            f"{vat_ue.namespace}schemat.xsd dla {vat_ue.code} wariant {vatue.VARIANT} schemat {vat_ue.schema_version}"
        )

    form = pit28.FORMS.get(year)
    if form is None:
        return PIT_28

    return f"{form.namespace}schemat.xsd dla PIT-28 wariant {form.variant} schemat {form.schema_version}"


def _request(content: bytes) -> tuple[str, dict[str, str]]:
    """The operation a SOAP request asks for, and its fields by name.

    Raises LookupError for an envelope with no operation in its body.
    """
    root = etree.fromstring(content, schema.parser())
    body = root.find(f"{{{SOAP}}}Body")
    if body is None or not len(body):
        message = "no operation"
        raise LookupError(message)

    operation = body[0]

    return etree.QName(operation).localname, {etree.QName(field).localname: field.text or "" for field in operation}


def _response(name: str, **fields: object) -> httpx.Response:
    """A SOAP 1.1 response carrying one of GateService's answers, its fields in the order given."""
    envelope = etree.Element(f"{{{SOAP}}}Envelope", nsmap={"soapenv": SOAP})
    body = etree.SubElement(envelope, f"{{{SOAP}}}Body")
    answer = etree.SubElement(body, f"{{{NAMESPACE}}}{name}", nsmap={None: NAMESPACE})
    for field, value in fields.items():
        etree.SubElement(answer, f"{{{NAMESPACE}}}{field}").text = str(value)

    return httpx.Response(
        200,
        content=etree.tostring(envelope, encoding="UTF-8", xml_declaration=True),
        headers={"Content-Type": "text/xml; charset=utf-8"},
    )


def _fault(code: str, message: str) -> httpx.Response:
    """A SOAP 1.1 fault, which comes with HTTP 500."""
    envelope = etree.Element(f"{{{SOAP}}}Envelope", nsmap={"soapenv": SOAP})
    body = etree.SubElement(envelope, f"{{{SOAP}}}Body")
    fault = etree.SubElement(body, f"{{{SOAP}}}Fault")
    etree.SubElement(fault, "faultcode").text = code
    etree.SubElement(fault, "faultstring").text = message

    return httpx.Response(
        500,
        content=etree.tostring(envelope, encoding="UTF-8", xml_declaration=True),
        headers={"Content-Type": "text/xml; charset=utf-8"},
    )
