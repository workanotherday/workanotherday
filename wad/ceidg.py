"""A sole trader's entry in CEIDG, the register of businesses run by people, found by its NIP.

One call to the register's data API (`GET /api/ceidg/v3/firma?nip=`),
under the key in `WAD_CEIDG_API_KEY`, which the seller form's Find my business answers from. Nothing it
finds is saved here: the form fills its empty fields with it, and the user saves.

With the fakes on (`WAD_FAKE_SUBMISSIONS`, which the demo sets) the register is the fake
(`wad/fakes/ceidg.py`), whatever the key says: the demo's visitors type NIPs that are random or a
stranger's, which are not sent out under the instance's key, and an instance explored with the fakes on has
no key.

The key is a JWT carrying the name and PESEL of the person it was issued to, so neither it nor a
NIP looked up goes into a message here: an exception's text reaches the error reports.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import logging

import httpx
from django.conf import settings

from wad import pkd, tls
from wad.fakes import ceidg as fake_ceidg

logger = logging.getLogger(__name__)

URL = "https://dane.biznes.gov.pl/api/ceidg/v3/firma"

# Runs while somebody is waiting on the form, holding one of the worker's few threads.
TIMEOUT = 5


class Status(enum.Enum):
    """What the register says of the business, by the entry chosen (`_chosen`)."""

    ACTIVE = "AKTYWNY"
    SUSPENDED = "ZAWIESZONY"
    NOT_STARTED = "OCZEKUJE_NA_ROZPOCZECIE_DZIALANOSCI"
    CLOSED = "WYKRESLONY"


# Which entry of several stands for the business: a NIP keeps one entry per time the business was
# registered, closed and reopened, and one NIP can have two active ones. The
# earlier a status here, the more it is the business as it is now. WYLACZNIE_W_FORMIE_SPOLKI, a
# partner in a spółka cywilna with no business of their own, is not one, nor is a status the
# register adds later, which nothing here could say anything true about.
PREFERRED = (Status.ACTIVE, Status.SUSPENDED, Status.NOT_STARTED, Status.CLOSED)


@dataclasses.dataclass(frozen=True)
class Business:
    """What the register holds that the seller form asks for, each as the register holds it,
    and empty where it holds nothing."""

    name: str
    first_name: str
    last_name: str
    regon: str
    # The invoice address as the form's two rows: street and number, then postcode and town.
    address: str
    # The address's building and unit apart, as the row joins them with a "/" that a building such
    # as 12/14 may hold too.
    building: str
    unit: str
    started_on: datetime.date | None
    # The first suspended day, of a business suspended now.
    suspended_on: datetime.date | None
    status: Status
    # The business's PKD codes, its main one first, as the register writes them ("6210B"), and the
    # version of PKD they are in ("2007" or "2025").
    pkd: tuple[str, ...]
    pkd_version: str


class CeidgUnreachableError(Exception):
    """The register could not be asked, refused, or said something that could not be read.

    Passes on its own as far as anything here can tell, so the answer is to ask again later. A
    refused key does not, and is logged as an error besides.
    """


def available() -> bool:
    """Whether the lookup is offered: with the fakes on, which answer from the fake, and anywhere
    else only with a key."""
    return settings.FAKE_SUBMISSIONS or bool(settings.CEIDG_API_KEY)


def lookup(nip: str) -> Business | None:
    """The business the register holds under a NIP, or nothing where it holds none.

    The NIP is taken as one already checked (`wad.nip.valid_nip`): the register answers a NIP that
    is not one with an error, which would read here as the register failing.

    Raises CeidgUnreachableError when the register cannot be asked or its answer cannot be read.
    """
    transport = fake_ceidg.Ceidg(settings.FAKES_DB_PATH).transport() if settings.FAKE_SUBMISSIONS else None
    headers = {"Authorization": f"Bearer {settings.CEIDG_API_KEY}"}
    try:
        with httpx.Client(timeout=TIMEOUT, verify=tls.context(), transport=transport) as client:
            response = client.get(URL, params={"nip": nip}, headers=headers)
    except httpx.HTTPError as e:
        message = "CEIDG could not be asked."
        raise CeidgUnreachableError(message) from e

    if response.status_code == httpx.codes.NO_CONTENT:
        return None

    if response.status_code in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
        logger.error("CEIDG refused the key with HTTP %s.", response.status_code)

    if response.status_code != httpx.codes.OK:
        message = f"CEIDG answered HTTP {response.status_code}."
        raise CeidgUnreachableError(message)

    try:
        entry = _chosen(response.json()["firma"])
        return _business(entry) if entry is not None else None
    except (ValueError, LookupError, TypeError, AttributeError) as e:
        message = "CEIDG's answer could not be read."
        raise CeidgUnreachableError(message) from e


def _chosen(entries: object) -> dict | None:
    """The entry that stands for the business, by `PREFERRED`, then the latest start date; of
    entries tied on both, the first the register lists. Nothing where none is a business.

    Raises TypeError where the register lists its entries as anything but a list: an empty object
    read as no entries would say the register holds nothing under the NIP.
    """
    if not isinstance(entries, list):
        message = "CEIDG's answer lists no entries."
        raise TypeError(message)

    known = {status.value: rank for rank, status in enumerate(PREFERRED)}
    candidates = [entry for entry in entries if entry.get("status") in known]
    if not candidates:
        return None

    # max() keeps the first of equals, which is the register's own order.
    return max(candidates, key=lambda entry: (-known[entry["status"]], entry.get("dataRozpoczecia") or ""))


def _business(entry: dict) -> Business:
    owner = entry.get("wlasciciel") or {}
    started = _text(entry.get("dataRozpoczecia"))
    status = Status(entry["status"])
    # An entry can also hold the day of a suspension since over.
    suspended = _text(entry.get("dataZawieszenia")) if status == Status.SUSPENDED else ""
    # The business's address, or where it names no town the one for correspondence (`_rows`).
    addresses = (entry.get("adresDzialalnosci"), entry.get("adresKorespondencyjny"))
    address = next((each for each in addresses if _rows(each)), None) or {}

    return Business(
        name=_text(entry.get("nazwa")),
        # The form asks for the first given name only, which is what a DRA and JPK_EWP take.
        first_name=next(iter(_text(owner.get("imie")).split()), ""),
        last_name=_text(owner.get("nazwisko")),
        regon=_text(owner.get("regon")),
        address=_rows(address),
        building=_text(address.get("budynek")),
        unit=_text(address.get("lokal")),
        started_on=datetime.date.fromisoformat(started) if started else None,
        suspended_on=datetime.date.fromisoformat(suspended) if suspended else None,
        status=status,
        pkd=_pkd(entry),
        pkd_version=_text(entry.get("rokPkd")),
    )


def _pkd(entry: dict) -> tuple[str, ...]:
    """The entry's PKD codes, its main one first, then the others in the register's order, each
    once: the register lists the main one among the others too. Only what is a PKD code
    (`pkd.valid`), so a business with none is one whose codes are not known."""
    listed = [entry.get("pkdGlowny") or {}, *(entry.get("pkd") or [])]
    codes = (_text(each.get("kod")) for each in listed)

    return tuple(dict.fromkeys(code for code in codes if pkd.valid(code)))


def _rows(address: dict | None) -> str:
    """An address of the register's as the form's two rows, or nothing where it names no town.

    Most sole traders working from home register no fixed business address, only one for
    correspondence, and an address of either kind may be left as empty parts. A place with no
    streets is addressed by its own name and number, as Polish post is.
    """
    address = address or {}
    town = _text(address.get("miasto"))
    if not town:
        return ""

    number = _text(address.get("budynek"))
    unit = _text(address.get("lokal"))
    if unit:
        number = f"{number}/{unit}"

    street = " ".join(part for part in (_text(address.get("ulica")) or town, number) if part)
    place = " ".join(part for part in (_text(address.get("kod")), town) if part)

    return f"{street}\n{place}"


def _text(value: object) -> str:
    """A value of the register's as text with its runs of whitespace collapsed, or nothing for none."""
    return " ".join(str(value).split()) if value is not None else ""
