"""What the forms that make a contract are filled in with from its PDF, which an add-on reads
(`Addon.contract_reader`), and what the user is told of that contract. Nothing is stored, and what is
filled in is checked as typed values are on saving.

The ryczałt rate is never filled in, as it depends on how the services are classified, which the user decides.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from wad import addons, figures, lengths, models, purchase_reading
from wad.countries import BRITISH_CODES, COUNTRY_NAMES, EU_COUNTRY_CODES, bare_vat_number
from wad.currencies import CURRENCY_CODES
from wad.models import Buyer, Seller, TimeUnit
from wad.nip import bare_nip, valid_nip
from wad.purchase_reading import LONGEST_SOURCE, UNREADABLE, Reading

if TYPE_CHECKING:
    import datetime
    import decimal
    from collections.abc import Container

    from django.contrib.auth.models import User

    from wad.addons import PdfReader

# What an add-on answers as its only note where it has no turn free to read the PDF in.
BUSY = purchase_reading.BUSY
OTHER_NIP = "The contract names another NIP than your sellers'."
SEVERAL_BUYERS = "The contract's buyer is not filled in. More than one of your buyers has its tax number."

# The field of `Contract` each of the forms' fields is read from, whose words it shows.
READ_FROM = {
    "nip": "seller_nip",
    "seller": "seller_nip",
    "buyer": "buyer_tax_id",
    "buyer-name": "buyer_name",
    "buyer-address": "buyer_address",
    "buyer-country": "buyer_country",
    "buyer-type": "buyer_business",
    "buyer-tax_id": "buyer_tax_id",
    "buyer-email": "buyer_email",
    "name": "buyer_name",
    "start_date": "start_date",
    "end_date": "end_date",
    "unit": "unit",
    "max_working_days": "max_working_days",
    "max_hours_per_month": "max_hours_per_month",
    "currency": "currency",
    "rate": "rate",
    "working_hours_per_day": "hours_per_day",
}


@dataclasses.dataclass(frozen=True)
class Contract:
    """What a contract states, each field empty or None where it doesn't. The seller is the party that
    does the work, and the buyer the one that pays for it."""

    # As the contract writes it, as is the buyer's tax number.
    seller_nip: str = ""
    buyer_name: str = ""
    # One row to a line.
    buyer_address: str = ""
    # Its two-letter code.
    buyer_country: str = ""
    # False for a private person.
    buyer_business: bool | None = None
    buyer_tax_id: str = ""
    buyer_email: str = ""
    start_date: datetime.date | None = None
    end_date: datetime.date | None = None
    # What the rate is for: `day` or `hour`.
    unit: str = ""
    rate: decimal.Decimal | None = None
    # Its three-letter code.
    currency: str = ""
    hours_per_day: int | None = None
    # The most that may be worked in a calendar year or month. An expected number is no cap.
    max_working_days: int | None = None
    max_hours_per_month: int | None = None


@dataclasses.dataclass(frozen=True)
class Found:
    """What an add-on read in a PDF: the contract, or None where it read none, the words of the PDF each
    of the contract's fields was read from, by the field's name, and what to tell the user, a sentence
    or two each."""

    contract: Contract | None
    sources: dict[str, str] = dataclasses.field(default_factory=dict)
    notes: list[str] = dataclasses.field(default_factory=list)


def reader(user: User) -> PdfReader[Found] | None:
    """The reader of the first add-on that gives one for the account's contracts. None where it has no
    note: the forms, which offer an upload only where there is a reader, would not say who reads it."""
    found = next(filter(None, (addon.contract_reader(user) for addon in addons.installed())), None)

    return found if found and found.note else None


def read(user: User, pdf: bytes) -> Reading:
    """Read a contract of the account's from its PDF. A field is left out where the contract doesn't
    state it, or states what the forms don't offer."""
    asked = reader(user)
    found = asked.read(pdf) if asked else Found(None)
    contract = found.contract
    if contract is None:
        return Reading({}, found.notes or [UNREADABLE])

    seller, seller_note = _seller(user, contract)
    buyer, buyer_note = _buyer(user, contract)
    stated = {**seller, **buyer, **_terms(contract)}
    fields = {name: value for name, value in stated.items() if value}
    sources = {name: words[:LONGEST_SOURCE] for name in fields if (words := found.sources.get(READ_FROM[name]))}

    return Reading(fields, [note for note in (*found.notes, seller_note, buyer_note) if note], sources)


def _seller(user: User, contract: Contract) -> tuple[dict[str, str], str]:
    """The seller's fields, and what to say of it. It is chosen by its NIP alone, and where no seller has
    a NIP, there is none for the contract's to differ from."""
    nip = bare_nip(contract.seller_nip)
    if not valid_nip(nip):
        return {}, ""

    sellers = list(Seller.objects.filter(user=user))
    same = [seller for seller in sellers if bare_nip(seller.nip) == nip]
    other = not same and any(seller.nip for seller in sellers)

    return {"nip": nip, "seller": str(same[0].pk) if len(same) == 1 else ""}, OTHER_NIP if other else ""


def _buyer(user: User, contract: Contract) -> tuple[dict[str, str], str]:
    """The buyer's fields, and what to say of it. It is chosen by its country and tax number alone, and
    where several have those, nothing of it is filled in, so that no form offers to add it once more."""
    country = _code(contract.buyer_country, COUNTRY_NAMES)
    number = _comparable(country, contract.buyer_tax_id)
    same = (
        [
            buyer
            for buyer in Buyer.objects.filter(user=user, country=country)
            if _comparable(country, buyer.tax_id) == number
        ]
        if country and number
        else []
    )
    if len(same) > 1:
        return {}, SEVERAL_BUYERS

    # The form asks for an EU country's without its prefix, and has none for a private person
    # (`parties._tax_id`).
    tax_id = number if country in EU_COUNTRY_CODES else _line(contract.buyer_tax_id)
    if contract.buyer_business is False:
        tax_id = ""

    return {
        "buyer": str(same[0].pk) if same else "",
        "buyer-name": _line(contract.buyer_name),
        "buyer-address": contract.buyer_address.strip(),
        "buyer-country": country,
        "buyer-type": {True: "business", False: "private", None: ""}[contract.buyer_business],
        "buyer-tax_id": tax_id,
        "buyer-email": _line(contract.buyer_email),
    }, ""


def _terms(contract: Contract) -> dict[str, str]:
    """What is agreed: the term, the unit with its cap, and the rate where its unit and currency are
    known, without which it means nothing."""
    name = _line(contract.buyer_name)
    unit = contract.unit if contract.unit in {TimeUnit.DAY, TimeUnit.HOUR} else ""
    currency = _code(contract.currency, CURRENCY_CODES)

    return {
        "name": "" if lengths.refusals(models.Contract, {"name": name}) else name,
        "start_date": contract.start_date.isoformat() if contract.start_date else "",
        "end_date": contract.end_date.isoformat() if contract.end_date else "",
        "unit": unit,
        "max_working_days": _count(contract.max_working_days) if unit == TimeUnit.DAY else "",
        "max_hours_per_month": _count(contract.max_hours_per_month) if unit == TimeUnit.HOUR else "",
        "currency": currency,
        "rate": _rate(contract.rate) if unit and currency else "",
        "working_hours_per_day": _count(contract.hours_per_day),
    }


def _line(text: str) -> str:
    """A text for a field of one row, however many the contract writes it on."""
    return " ".join(text.split())


def _code(text: str, known: Container[str]) -> str:
    """A country's or a currency's code in capitals, empty where the forms don't have it."""
    code = text.strip().upper()

    return code if code in known else ""


def _count(number: int | None) -> str:
    return "" if number is None else str(number)


def _rate(rate: decimal.Decimal | None) -> str:
    """The rate in full, empty where that is longer than any figure the forms take: a misread exponent
    could fill the memory with digits."""
    return "" if rate is None or abs(rate.adjusted()) > figures.LONGEST else f"{rate:f}"


def _comparable(country: str, number: str) -> str:
    """A buyer's tax number as it is compared with another of its country, in capitals: an EU country's
    without its prefix, keeping the + and * it may have, and any other's letters and digits alone, a
    British one's without its prefix."""
    if country in EU_COUNTRY_CODES:
        return bare_vat_number(country, number).upper()

    bare = "".join(character for character in number if character.isalnum()).upper()

    return bare[2:] if country in BRITISH_CODES and bare.startswith(BRITISH_CODES) else bare
