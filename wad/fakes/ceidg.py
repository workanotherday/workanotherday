"""A fake of CEIDG's data API, which `wad.ceidg.lookup` asks with the fakes on, the demo included.

A demo's sign-up can be open and its sellers' NIPs are random, so a real lookup there would send
strangers' NIPs out under the instance's key and could fill a demo seller with a real business; an instance
explored with the fakes on has no key at all. This one answers every NIP whose check digit holds
with a made-up sole trader, active, the same one for the same NIP every time, shaped as the
register's answer is, so what reads it is what reads the register's. A seeded persona's NIP
(`elsewhere.py`) is answered with that persona's own entry instead: its name, address, REGON and
start date.

What it answers next can be chosen instead (`Outcome`), once: the answer after that is the
business found again. /fake/ chooses it for an instance, and the tests for themselves; the demo,
which serves no /fake/, always finds the business. The answer chosen is kept in the fakes'
database (`store.py`), so every worker gives it.
"""

from __future__ import annotations

import datetime
import enum
from typing import TYPE_CHECKING

import httpx

from wad.calendar_utils import today_in_poland
from wad.fakes import elsewhere, store
from wad.nip import valid_nip
from wad.parties import REGON_9_WEIGHTS

if TYPE_CHECKING:
    import contextlib
    import sqlite3
    from pathlib import Path

FIRST_NAMES = ("Anna", "Piotr", "Magdalena", "Krzysztof", "Joanna", "Tomasz", "Ewa", "Michał", "Agnieszka", "Paweł")
# Each is the same for a man and a woman, and none is a seeded business's.
LAST_NAMES = (
    "Klonowiak",
    "Grabiniak",
    "Świerkowiak",
    "Jaworowiak",
    "Topolniak",
    "Olszyniak",
    "Wierzbowiak",
    "Leszczyniak",
)
TRADES = ("Software", "IT Consulting", "Data Services", "Systems", "Digital")

# The trade of every business it answers with, a persona's too, as the register writes it: programming,
# in PKD 2025.
PROGRAMMING = {"kod": "6210B", "nazwa": "Pozostała działalność w zakresie programowania"}
PKD = {"rokPkd": "2025", "pkd": [PROGRAMMING], "pkdGlowny": PROGRAMMING}

# Street, then postcode and town.
PLACES = (
    ("ul. Długa", "00-238", "Warszawa"),
    ("ul. Świętojańska", "81-368", "Gdynia"),
    ("al. Grunwaldzka", "80-309", "Gdańsk"),
    ("ul. Piotrkowska", "90-406", "Łódź"),
    ("ul. Szewska", "50-122", "Wrocław"),
    ("ul. Karmelicka", "31-128", "Kraków"),
    ("ul. Półwiejska", "61-888", "Poznań"),
)

SCHEMA = (
    # One row, the answer chosen for the next lookup.
    """
    CREATE TABLE IF NOT EXISTS ceidg_next (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        outcome TEXT NOT NULL
    )
    """,
)


class Outcome(enum.StrEnum):
    """What the fake answers the next lookup of a NIP whose check digit holds.

    Each but FOUND applies once; then the fake finds the business again.
    """

    # The made-up sole trader, active.
    FOUND = "found"
    # HTTP 204, as the register answers a NIP it holds nothing under.
    NOT_FOUND = "not-found"
    # The connection fails, so the register is not asked.
    UNREACHABLE = "unreachable"
    # The same sole trader, suspended since the first of this month.
    SUSPENDED = "suspended"
    # The same sole trader, closed at the end of last month and deleted from the register since.
    CLOSED = "closed"

    @property
    def label(self) -> str:
        return OUTCOME_LABELS[self]


OUTCOME_LABELS = {
    Outcome.FOUND: "Found",
    Outcome.NOT_FOUND: "Not found",
    Outcome.UNREACHABLE: "Unreachable",
    Outcome.SUSPENDED: "Suspended",
    Outcome.CLOSED: "Closed",
}


class Ceidg:
    """The fake register, keeping the answer chosen for the next lookup in the fakes' database at `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def transport(self) -> httpx.MockTransport:
        """The fake as the transport of the client `wad.ceidg.lookup` opens."""
        return httpx.MockTransport(self.handle)

    def next(self) -> Outcome:
        """The answer chosen for the next lookup."""
        with self._transaction() as connection:
            return self._next(connection)

    def answer_next(self, outcome: Outcome) -> None:
        """Choose what the fake answers the next lookup."""
        with self._transaction() as connection:
            self._choose(connection, outcome)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """The register's answer to `GET firma?nip=`: 400 for a NIP that is not one, which leaves the
        answer chosen for the next lookup, and otherwise the answer chosen."""
        nip = request.url.params.get("nip", "")
        if not valid_nip(nip):
            return httpx.Response(400, json={"kod": "NIEPOPRAWNY_NUMER_NIP"}, request=request)

        with self._transaction() as connection:
            outcome = self._next(connection)
            if outcome != Outcome.FOUND:
                self._choose(connection, Outcome.FOUND)

        if outcome == Outcome.UNREACHABLE:
            message = "[Errno 111] Connection refused"
            raise httpx.ConnectError(message, request=request)

        if outcome == Outcome.NOT_FOUND:
            return httpx.Response(204, request=request)

        registered = elsewhere.Elsewhere(self.path).registered(nip)
        found = {**registered, **PKD} if registered is not None else made_up(nip)

        return httpx.Response(200, json={"firma": [with_status(found, outcome)]}, request=request)

    def _transaction(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return store.transaction(self.path, SCHEMA)

    @staticmethod
    def _next(connection: sqlite3.Connection) -> Outcome:
        row = connection.execute("SELECT outcome FROM ceidg_next").fetchone()

        return Outcome(row["outcome"]) if row else Outcome.FOUND

    @staticmethod
    def _choose(connection: sqlite3.Connection, outcome: Outcome) -> None:
        connection.execute(
            "INSERT INTO ceidg_next (id, outcome) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET outcome = excluded.outcome",
            (outcome.value,),
        )


def entry(nip: str, outcome: Outcome = Outcome.FOUND) -> dict:
    """The made-up register entry for a NIP, with the status and dates the outcome gives it."""
    return with_status(made_up(nip), outcome)


def made_up(nip: str) -> dict:
    """A made-up sole trader for a NIP, picked by its digits, without its status."""
    digits = [int(digit) for digit in nip]
    first_name = FIRST_NAMES[digits[0] % len(FIRST_NAMES)]
    last_name = LAST_NAMES[digits[1] % len(LAST_NAMES)]
    street, postcode, town = PLACES[digits[2] % len(PLACES)]

    return {
        "nazwa": f"{first_name} {last_name} {TRADES[digits[3] % len(TRADES)]}",
        "wlasciciel": {"imie": first_name, "nazwisko": last_name, "nip": nip, "regon": regon(nip)},
        "adresDzialalnosci": {},
        "adresKorespondencyjny": {
            "ulica": street,
            "budynek": str(10 + digits[4] * 10 + digits[5]),
            "lokal": str(1 + digits[6]),
            "kod": postcode,
            "miasto": town,
            "kraj": "PL",
        },
        "dataRozpoczecia": f"{2016 + digits[7] % 9}-{1 + digits[8] % 12:02d}-01",
        **PKD,
    }


def with_status(found: dict, outcome: Outcome) -> dict:
    """A register entry with the status and dates the outcome gives it: active, or the day it was
    suspended, or the days it closed and left the register."""
    this_month = today_in_poland().replace(day=1)

    if outcome == Outcome.SUSPENDED:
        return {**found, "dataZawieszenia": this_month.isoformat(), "status": "ZAWIESZONY"}

    if outcome == Outcome.CLOSED:
        closed_on = this_month - datetime.timedelta(days=1)
        return {
            **found,
            "dataZakonczenia": closed_on.isoformat(),
            "dataWykreslenia": this_month.isoformat(),
            "status": "WYKRESLONY",
        }

    return {**found, "status": "AKTYWNY"}


def regon(nip: str) -> str:
    """A nine-digit REGON made from the NIP's first eight digits, with its check digit holding."""
    body = nip[:8]
    check = sum(int(digit) * weight for digit, weight in zip(body, REGON_9_WEIGHTS, strict=True)) % 11 % 10

    return f"{body}{check}"
