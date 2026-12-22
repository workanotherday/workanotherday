from __future__ import annotations

import datetime
import itertools
import re
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from wad import lengths, nrb, pkd, tax_offices, teryt
from wad.calendar_utils import FIRST_YEAR, today_in_poland
from wad.countries import COUNTRIES, EU_COUNTRY_CODES, vat_number_refusal
from wad.models import (
    DRA_SHORT_NAME_LENGTH,
    POLAND,
    RESIDENCE_LENGTHS,
    RYCZALT_RATE,
    Buyer,
    InsuredElsewhere,
    Seller,
    TaxForm,
)
from wad.nip import bare_nip, valid_nip

if TYPE_CHECKING:
    from django.http import QueryDict

DAY = datetime.timedelta(days=1)

# A Polish postcode, as PIT-28's KodPocztowy takes it.
POSTCODE_PATTERN = re.compile(r"\d{2}-\d{3}", re.ASCII)

# Where the taxpayer lives, as PIT-28 states it, by the field each part is typed into.
RESIDENCE_FIELDS = tuple(RESIDENCE_LENGTHS)

# More than any token KSeF generates.
KSEF_TOKEN_LENGTH = 1000

# PESEL's ten weights, the eleventh digit making the weighted sum a multiple of ten.
PESEL_WEIGHTS = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)

# The century of a PESEL's two-digit year, by how many twenties its month has added: none for
# 1900-1999, one more for each century after, and four for 1800-1899.
PESEL_CENTURIES = (1900, 2000, 2100, 2200, 1800)

# REGON's weights for its nine-digit form and for the fourteen-digit form of a local unit,
# whose first nine digits are the nine-digit REGON of the entity. In both the check digit is
# the weighted sum modulo 11, with 10 written as 0.
REGON_9_WEIGHTS = (8, 9, 2, 3, 4, 5, 6, 7)
REGON_14_WEIGHTS = (2, 4, 8, 5, 0, 9, 7, 3, 6, 1, 2, 4, 8)


VALID_COUNTRIES = frozenset(code for code, _ in COUNTRIES)


def validate(post_data: QueryDict, *, is_seller: bool, address_and_nip: bool = False) -> dict[str, str]:
    """Check a submitted seller or buyer: what to enter in each field in error, by its id.

    A party is a name and a country. A seller that invoices needs an address, and a Polish one
    its NIP, which the invoice states; the KSeF token may come later, an invoice not being
    issued without it. A buyer's address is optional, an invoice not being issued without it
    either. What is not allowed is a wrong NIP, because the invoice schema rejects it and the
    rejection arrives long after the typo. `address_and_nip` asks a seller for both whether or not
    it invoices, as the setup wizard does on its first step, before invoicing is chosen.

    The taxpayer and contributions fields are checked only while taxes are enabled, which is
    when they are asked for, and taxes are enabled only on a seller that invoices. REGON and the
    start date are checked whenever they are sent, as the setup wizard sends a JDG's with its taxes
    off too (`seller_fields` keeps them), though only taxes need a start date.

    Every text kept is held to its column's length.
    """
    errors = (
        lengths.refusals(Seller, seller_fields(post_data))
        if is_seller
        else lengths.refusals(Buyer, buyer_fields(post_data))
    )
    if not str(post_data.get("name", "")).strip():
        errors["name"] = "Enter a name."

    country = str(post_data.get("country", "")).strip().upper()
    if country not in VALID_COUNTRIES:
        errors["country"] = "Choose a country."

    invoicing = is_seller and _checked(post_data.get("invoicing_enabled"))
    if (invoicing or address_and_nip) and not str(post_data.get("address", "")).strip():
        errors["address"] = "Enter the address."

    # Optional, and checked only when given: a buyer's address is where invoices are sent
    # and a seller's is where replies go, so an address that is not one fails at the moment
    # an invoice is being sent rather than here.
    email = str(post_data.get("email", "")).strip()
    if email:
        try:
            validate_email(email)
        except ValidationError:
            errors["email"] = "Enter a valid email address."

    if is_seller and (refusal := lengths.refusal(entered_token(post_data), KSEF_TOKEN_LENGTH)):
        errors["ksef_token"] = refusal

    # A NIP, a VAT registration and a KSeF token are Polish, so they are neither asked for nor
    # checked for a seller established elsewhere.
    if is_seller and country == POLAND:
        if invoicing and post_data.get("vat_registered"):
            if _date(post_data.get("vat_registered_from")) is None:
                errors["vat_registered_from"] = "Enter the date."
            # JPK_V7M states the taxpayer's email, which no other return does.
            if not email and _checked(post_data.get("taxes_enabled")):
                errors["email"] = "Enter your email."

        # Whether a NIP was entered is read from what was typed: "PL" or "-" alone leave nothing
        # bare, and are refused rather than taken for no NIP.
        written = str(post_data.get("nip", "")).strip()
        nip = bare_nip(written)
        if not written and str(post_data.get("ksef_token", "")).strip():
            errors["nip"] = "Enter the NIP to use a KSeF token."
        elif (invoicing or address_and_nip) and not written:
            errors["nip"] = "Enter the NIP."
        elif written and not valid_nip(nip):
            errors["nip"] = nip_refusal(nip)

        if invoicing and _checked(post_data.get("taxes_enabled")):
            errors.update(_taxpayer_errors(post_data, nip=nip))
        else:
            # Who runs the business and since when, which the setup wizard sends a JDG's with its
            # taxes off and `seller_fields` keeps: wrong is refused, missing is not.
            errors.update(_start_date_errors(post_data, required=False) | _regon_errors(post_data))

    # A Polish buyer's tax number is its NIP, which the invoice prints as one. A business in
    # another member state's is its VAT number, which a VAT-UE reports, so it has to be built as
    # that state's are.
    tax_id = str(post_data.get("tax_id", "")).strip()
    if not is_seller and country == POLAND and tax_id and not valid_nip(bare_nip(tax_id)):
        errors["tax_id"] = nip_refusal(bare_nip(tax_id))
    elif not is_seller and country != POLAND and country in EU_COUNTRY_CODES and tax_id:
        refusal = vat_number_refusal(country, tax_id)
        if refusal:
            errors["tax_id"] = refusal

    return errors


def _taxpayer_errors(post_data: QueryDict, *, nip: str) -> dict[str, str]:
    """What is wrong with the taxpayer and contributions fields of a Polish seller keeping its taxes here."""
    errors: dict[str, str] = {}

    # Wrong is refused; missing is not. The taxpayer's own identity is only needed to
    # produce a JPK_EWP, and a seller can exist long before that, so an absent field is
    # reported there rather than blocking the form.
    # A PESEL opens with its holder's date of birth, which the tax office holds too, so a date of
    # birth it contradicts would have a filing refused.
    born = str(post_data.get("date_of_birth", "")).strip()
    pesel = str(post_data.get("pesel", "")).strip()
    pesel_birth = pesel_born(pesel) if valid_pesel(pesel) else None
    if born and _date(born) is None:
        errors["date_of_birth"] = "Enter a valid date."
    elif born and pesel_birth is not None and pesel_birth != _date(born):
        errors["date_of_birth"] = f"Doesn't match your PESEL, which says {pesel_birth:%-d %B %Y}."

    registered = str(post_data.get("vat_ue_registered_from", "")).strip()
    if registered and _date(registered) is None:
        errors["vat_ue_registered_from"] = "Enter a valid date."

    # Required, unlike the identity fields around it, because what it decides is arithmetic
    # rather than a field on a document. Absent, the insured months of a year can only be
    # guessed at from the revenue, and a guess that comes out low understates the health
    # settlement without anything looking wrong. Refused here so there is nothing to guess.
    errors.update(_start_date_errors(post_data, required=True))

    started = str(post_data.get("business_started_on", "")).strip()
    first_month_error = _first_month_error(post_data, started=_date(started))
    if first_month_error:
        errors["first_month_month"] = first_month_error

    # Chosen from PIT-28's list of offices, so a code a return would refuse is refused here. The
    # office is the one for where the taxpayer lives (art. 17 of the Ordynacja podatkowa), so once
    # the home address names its województwo, an office in another one is refused too.
    voivodeship = str(post_data.get("residence_voivodeship", "")).strip()
    kod_urzedu = str(post_data.get("kod_urzedu", "")).strip()
    if kod_urzedu and kod_urzedu not in tax_offices.CODES:
        errors["kod_urzedu"] = "Choose a tax office from the list."
    elif (
        kod_urzedu
        and voivodeship in tax_offices.VOIVODESHIPS.values()
        and tax_offices.VOIVODESHIPS[kod_urzedu[:2]] != voivodeship
    ):
        errors["kod_urzedu"] = "Choose an office in your województwo."

    # The home address's województwo is chosen from the sixteen, as the office is from its list.
    if voivodeship and voivodeship not in tax_offices.VOIVODESHIPS.values():
        errors["residence_voivodeship"] = "Choose a województwo from the list."

    # Its powiat and gmina are chosen from the TERYT register's, each under the one above it, and
    # one the register puts under another is refused as the office is. A name the register does
    # not hold was typed before the lists, and is kept.
    errors.update(teryt.elsewhere(post_data))

    postcode = str(post_data.get("residence_postcode", "")).strip()
    if postcode and not POSTCODE_PATTERN.fullmatch(postcode):
        errors["residence_postcode"] = "Enter the postcode as 00-000."

    # The same for who the payer is to ZUS, which only a DRA asks for. Both numbers carry a
    # check digit, so a typo is caught here rather than by ePłatnik, which reads a number
    # it does not hold as a change to the payer's registration. In the order the form asks for
    # them, as every message here is.
    errors.update(_regon_errors(post_data))

    if pesel and not valid_pesel(pesel):
        errors["pesel"] = _refusal(pesel, name="PESEL", length=11)

    short_name = _spaced(post_data.get("short_name"))
    if len(short_name) > DRA_SHORT_NAME_LENGTH:
        errors["short_name"] = f"Nazwa skrócona must be at most {DRA_SHORT_NAME_LENGTH} characters."

    # Wrong is refused, and there is a lot that can be wrong about an account number: a
    # typo the check digits catch, a number belonging to somebody else's NIP, and a number
    # that is not a ZUS account at all, which is what a letter demanding contributions
    # somewhere else would carry.
    zus_account = str(post_data.get("zus_account", "")).strip()
    if zus_account and not nrb.valid_zus_account(zus_account, nip=nip):
        errors["zus_account"] = "Enter the ZUS account ZUS gave you: 26 digits, ending with the NIP."

    errors.update(_insured_elsewhere_errors(post_data))
    errors.update(_suspension_errors(post_data, started=_date(started)))

    return errors


def _insured_elsewhere_errors(post_data: QueryDict) -> dict[str, str]:
    """What is wrong with a submitted job or pension beside the business: which it is and its first
    day are required, its last is not. The form sends none of the three without one."""
    names = ("insured_elsewhere", "insured_elsewhere_from", "insured_elsewhere_until")
    if not any(name in post_data for name in names):
        return {}

    by, first, last = (str(post_data.get(name, "")) for name in names)
    errors: dict[str, str] = {}
    if by not in InsuredElsewhere.values:
        errors["insured_elsewhere"] = "Choose a job or a pension."

    if not first:
        errors["insured_elsewhere_from"] = "Enter the first day."
    elif refusal := _day_refusal(first):
        errors["insured_elsewhere_from"] = refusal

    started, ended = _date(first), _date(last)
    if last and (refusal := _day_refusal(last)):
        errors["insured_elsewhere_until"] = refusal
    elif started is not None and ended is not None and ended < started:
        errors["insured_elsewhere_until"] = f"Enter {started:%-d %B %Y} or later."

    return errors


# The shortest suspension there is (art. 23 ust. 1 Prawo przedsiębiorców). One of all of February and
# nothing else is as long as that February (ust. 3).
SUSPENSION_DAYS = 30


def suspension_rows(post_data: QueryDict) -> tuple[tuple[str, str], ...]:
    """The suspensions a form sent, a row of it each: the first suspended day and the day the business
    resumed, as typed. None where the box over them was not ticked, which sends no row."""
    return tuple(
        itertools.zip_longest(post_data.getlist("suspended_on"), post_data.getlist("resumed_on"), fillvalue="")
    )


def suspensions(post_data: QueryDict) -> tuple[tuple[datetime.date, datetime.date | None], ...]:
    """Read the suspensions a form sent, once `validate` has nothing against them."""
    periods = ((_date(suspended), _date(resumed)) for suspended, resumed in suspension_rows(post_data))

    return tuple((suspended, resumed) for suspended, resumed in periods if suspended is not None)


def _suspension_errors(post_data: QueryDict, *, started: datetime.date | None) -> dict[str, str]:
    """What is wrong with the submitted suspensions, by the id of each row's field: a day missing, not
    one, or before the business `started`, a suspension shorter than the law's, or one that overlaps
    the one before it. Only the last may have no day the business resumed."""
    errors: dict[str, str] = {}
    periods = []
    for number, (first, last) in enumerate(suspension_rows(post_data), start=1):
        suspended, resumed = _date(first), _date(last)
        if not first:
            errors[f"suspended_on-{number}"] = "Enter the first suspended day."
        elif refusal := _day_refusal(first):
            errors[f"suspended_on-{number}"] = refusal
        elif suspended is not None and started is not None and suspended < started:
            errors[f"suspended_on-{number}"] = f"Enter {started:%-d %B %Y}, when the business started, or later."

        if last and (refusal := _day_refusal(last) or _too_short(suspended, resumed)):
            errors[f"resumed_on-{number}"] = refusal
        if suspended is not None:
            periods.append((suspended, number, resumed))

    for (suspended, number, resumed), (following, next_number, _) in itertools.pairwise(sorted(periods)):
        if suspended == following:
            errors.setdefault(f"suspended_on-{next_number}", "Enter another day: two suspensions start on this one.")
        elif resumed is None:
            errors.setdefault(
                f"resumed_on-{number}", f"Enter a day before {following:%-d %B %Y}, when the next suspension starts."
            )
        elif following <= resumed:
            errors.setdefault(
                f"suspended_on-{next_number}",
                f"Enter a day after {resumed:%-d %B %Y}, when the business resumed.",
            )

    return errors


def _too_short(suspended: datetime.date | None, resumed: datetime.date | None) -> str:
    """What is wrong with the day the business resumed where the suspension would be shorter than the
    law's (`SUSPENSION_DAYS`), or nothing."""
    if suspended is None or resumed is None:
        return ""

    february = suspended.replace(month=3, day=1) if (suspended.month, suspended.day) == (2, 1) else None
    if resumed == february:
        return ""

    earliest = february if february is not None and resumed < february else suspended + SUSPENSION_DAYS * DAY
    if resumed >= earliest:
        return ""

    return f"Enter {earliest:%-d %B %Y} or later: a suspension lasts at least {(earliest - suspended).days} days."


def _day_refusal(value: str) -> str:
    """What is wrong with a submitted day no later than `latest_start`, or nothing."""
    if _date(value) is None:
        return "Enter a valid date."

    if started_on(value) is None:
        return f"Enter a date before {latest_start().year + 1}."

    return ""


def nip_refusal(nip: str) -> str:
    """What to do about a NIP, taken bare (`bare_nip`), that is not one (`valid_nip`)."""
    return _refusal(nip, name="NIP", length=10)


def _refusal(value: str, *, name: str, length: int) -> str:
    """What to do about a number with a check digit that is not one: one of the right length has a
    digit typed wrong, and any other is not the number at all."""
    if _digits(value, length):
        return f"Check the {name} for a typo."

    return f"Enter a valid {name}: {length} digits."


def _start_date_errors(post_data: QueryDict, *, required: bool) -> dict[str, str]:
    """What is wrong with a submitted business start date: missing where `required`, not a date,
    or later than `latest_start`."""
    started = str(post_data.get("business_started_on", "")).strip()
    if not started:
        return {"business_started_on": "Enter the business start date."} if required else {}

    refusal = _day_refusal(started)

    return {"business_started_on": refusal} if refusal else {}


def _regon_errors(post_data: QueryDict) -> dict[str, str]:
    """What is wrong with a submitted REGON: only that it is not one, where one is given."""
    regon = str(post_data.get("regon", "")).strip()
    if regon and not valid_regon(regon):
        return {"regon": "Enter a valid REGON: 9 or 14 digits."}

    return {}


def _first_month_error(post_data: QueryDict, *, started: datetime.date | None) -> str:
    """What is wrong with the first month in Work Another Day, or nothing.

    Required as the start date is, deciding which months are listed as owing anything. Never
    before the month the business started, whose earlier months owe nothing anyway, and never
    after this month or that one, whichever is later: a month still to come has not been handled
    anywhere, and a year mistyped into the future would leave nothing listed as due at all.
    """
    year = str(post_data.get("first_month_year", "")).strip()
    if not year:
        return "Enter the year."

    if not re.fullmatch(r"\d{4}", year, re.ASCII):
        return "Enter a valid year."

    first = first_month(post_data)
    if first is None:
        return "Enter a valid month."

    earliest = earliest_first_month(started)
    if first < earliest:
        return f"Enter {earliest:%B %Y} or later."

    latest = latest_first_month(started)
    if first > latest:
        return f"Enter {latest:%B %Y} or earlier."

    return ""


def earliest_first_month(started: datetime.date | None) -> datetime.date:
    """The earliest first month in Work Another Day a business started on `started` can have: the
    month it started, or January 1991 where that is later, as the year before the first month's has
    a page too (`obligations.is_year_before`)."""
    start_month = started.replace(day=1) if started is not None else datetime.date.min

    return max(datetime.date(FIRST_YEAR + 1, 1, 1), start_month)


def latest_first_month(started: datetime.date | None) -> datetime.date:
    """The latest first month in Work Another Day a business started on `started` can have: this
    month, or the month the business started where that is later."""
    start_month = started.replace(day=1) if started is not None else datetime.date.min

    return max(today_in_poland().replace(day=1), start_month)


def latest_start() -> datetime.date:
    """The latest day a business can be said to start: the end of the tenth year from now. Far
    enough ahead for any business registered now, and near enough for the months every relief
    counted from it runs to (`contributions.stretches`) to be dates."""
    return datetime.date(today_in_poland().year + 10, 12, 31)


def started_on(value: object) -> datetime.date | None:
    """A submitted business start date, or nothing where it is not a date or starts after
    `latest_start`."""
    started = _date(value)

    return started if started is not None and started <= latest_start() else None


def _digits(value: str, length: int) -> bool:
    """Whether value is `length` digits, in ASCII as the documents that state it take them: a digit
    of another script (a fullwidth four, say) is a digit to `str.isdigit` and not to them."""
    return len(value) == length and value.isascii() and value.isdigit()


def valid_pesel(value: str) -> bool:
    """Whether value is eleven digits opening with a date of birth (`pesel_born`) and ending with
    PESEL's check digit for the ten before it."""
    if not _digits(value, 11):
        return False

    weighted = sum(int(digit) * weight for digit, weight in zip(value, PESEL_WEIGHTS, strict=False))

    return (10 - weighted % 10) % 10 == int(value[-1]) and pesel_born(value) is not None


def pesel_born(value: str) -> datetime.date | None:
    """The date of birth a PESEL opens with, as YYMMDD whose month carries the century
    (`PESEL_CENTURIES`), or nothing where those digits are no date."""
    try:
        twenties, month = divmod(int(value[2:4]), 20)
        year = PESEL_CENTURIES[twenties] + int(value[:2])

        return datetime.date(year, month, int(value[4:6]))
    except ValueError:
        return None


def pesel_of_woman(value: str) -> bool:
    """Whether a valid PESEL is a woman's: its tenth digit is even, and a man's odd
    (https://www.gov.pl/web/gov/czym-jest-numer-pesel)."""
    return int(value[9]) % 2 == 0


def valid_regon(value: str) -> bool:
    """Whether value is a nine- or fourteen-digit REGON whose check digits hold.

    A fourteen-digit one names a local unit of the entity whose nine-digit REGON it opens with,
    so that opening has to hold as well.
    """
    if _digits(value, 9):
        return _regon_check(value, REGON_9_WEIGHTS)

    if _digits(value, 14):
        return _regon_check(value[:9], REGON_9_WEIGHTS) and _regon_check(value, REGON_14_WEIGHTS)

    return False


def _regon_check(value: str, weights: tuple[int, ...]) -> bool:
    weighted = sum(int(digit) * weight for digit, weight in zip(value, weights, strict=False))

    return weighted % 11 % 10 == int(value[-1])


def _spaced(value: object) -> str:
    """A submitted line of text with its runs of whitespace collapsed to single spaces."""
    return " ".join(str(value or "").split())


def address(post_data: QueryDict) -> str:
    """Read a submitted address, keeping the rows it was written on.

    Each row is tidied on its own and empty rows are dropped, so the address is stored
    laid out as it was entered.
    """
    rows = [" ".join(row.split()) for row in str(post_data.get("address", "")).splitlines()]

    return "\n".join(row for row in rows if row)


def seller_fields(post_data: QueryDict) -> dict[str, object]:
    """Read a submitted seller, but for its KSeF token (entered_token).

    A NIP and the taxpayer's own identity belong to a Polish taxpayer. A seller established
    elsewhere carries none of them, so naming another country drops them rather than keeping
    them where the form no longer shows them. Its taxes go with them.

    Taxes are kept only for a seller that invoices, the NIP they are filed under being asked for
    with the invoicing: with invoicing off they are off whatever is submitted, the box being
    greyed then.

    A switch turned off keeps what was filled in under it: the form hides and stops sending
    those fields, and what is not read here is left as it is stored, for when the switch is
    turned on again.
    """
    country = str(post_data.get("country", "")).strip().upper()
    in_poland = country == POLAND
    invoicing = _checked(post_data.get("invoicing_enabled"))
    taxes = in_poland and invoicing and _checked(post_data.get("taxes_enabled"))
    tax_form = str(post_data.get("tax_form", ""))

    fields: dict[str, object] = {
        "name": str(post_data.get("name", "")).strip(),
        "country": country,
        "invoicing_enabled": invoicing,
        "taxes_enabled": taxes,
        "tax_form": tax_form if tax_form in TaxForm.values else TaxForm.RYCZALT,
    }

    # What issuing an invoice needs, read while the seller invoices. With invoicing off the seller
    # form hides these and sends none of them, but the setup wizard asks for the address and the NIP
    # on its first step, before invoicing is chosen, so whatever is sent is read all the same.
    invoicing_fields = {
        "address": address(post_data),
        "email": str(post_data.get("email", "")).strip(),
        "nip": bare_nip(str(post_data.get("nip", ""))),
        "tax_ids": str(post_data.get("tax_ids", "")).strip(),
    }
    fields |= {field: value for field, value in invoicing_fields.items() if invoicing or field in post_data}

    # The VAT choice and its date, which the seller form asks for and the setup wizard and the
    # contract form's dialog don't.
    if invoicing and "vat_registered" in post_data:
        registered = bool(post_data.get("vat_registered"))
        fields["vat_registered_from"] = _date(post_data.get("vat_registered_from")) if registered else None
    if not in_poland:
        fields |= {"nip": "", "vat_registered_from": None}

    # Who runs a Polish sole trader's business and since when, which the seller form asks under
    # its taxes and the setup wizard asks of a JDG on its first step, before taxes are chosen: read
    # with the taxes, and where the wizard sends them without, so they are there once taxes are on.
    owner_fields = {
        # Who the taxpayer is as a person, which JPK_EWP asks for and an invoice does not.
        "first_name": str(post_data.get("first_name", "")).strip(),
        "last_name": str(post_data.get("last_name", "")).strip(),
        "regon": str(post_data.get("regon", "")).strip(),
        "business_started_on": started_on(post_data.get("business_started_on")),
    }
    if in_poland:
        fields |= {field: value for field, value in owner_fields.items() if taxes or field in post_data}

    # The business's PKD codes and their version, which Find my business puts into hidden fields
    # beside the NIP: read only where sent, as a form without the lookup sends none, which must not
    # empty those kept.
    if in_poland and "pkd_codes" in post_data:
        version = str(post_data.get("pkd_version", ""))
        fields |= {
            "pkd_codes": [
                code for code in dict.fromkeys(str(post_data.get("pkd_codes", "")).split()) if pkd.valid(code)
            ],
            "pkd_version": version if version in pkd.VERSIONS else "",
        }

    if taxes:
        fields |= {
            "date_of_birth": _date(post_data.get("date_of_birth")),
            "kod_urzedu": str(post_data.get("kod_urzedu", "")).strip(),
            # When the taxpayer's VAT-UE registration took effect, which their VAT-UE page reads.
            "vat_ue_registered_from": _date(post_data.get("vat_ue_registered_from")),
            # Where the taxpayer lives, which PIT-28 asks for.
            **{field: _spaced(post_data.get(field)) for field in RESIDENCE_FIELDS},
            # Who the taxpayer is to ZUS, which a DRA asks for.
            "pesel": str(post_data.get("pesel", "")).strip(),
            "short_name": _spaced(post_data.get("short_name")),
            "first_month": first_month(post_data),
            # The digits alone, so one number written two ways is one number stored.
            "zus_account": nrb.digits(str(post_data.get("zus_account", ""))),
            # What the payer is insured under. Sent with the taxes, the reliefs are an answer
            # whichever are ticked (`Seller.reliefs_chosen`).
            "ulga_na_start": _checked(post_data.get("ulga_na_start")),
            "preferential_contributions": _checked(post_data.get("preferential_contributions")),
            "reliefs_chosen": True,
            "chorobowe": _checked(post_data.get("chorobowe")),
            # What insures the payer beside the business, sent only where something does.
            "insured_elsewhere": str(post_data.get("insured_elsewhere", "")),
            "insured_elsewhere_from": _date(post_data.get("insured_elsewhere_from")),
            "insured_elsewhere_until": _date(post_data.get("insured_elsewhere_until")),
        }
    elif not in_poland:
        # A taxpayer established elsewhere pays no ZUS contributions and files nothing here, so
        # naming another country takes all of it off rather than leaving it set where the form
        # no longer shows it.
        fields |= {
            "first_name": "",
            "last_name": "",
            "date_of_birth": None,
            "kod_urzedu": "",
            "vat_ue_registered_from": None,
            **dict.fromkeys(RESIDENCE_FIELDS, ""),
            "pesel": "",
            "regon": "",
            "short_name": "",
            "pkd_codes": [],
            "pkd_version": "",
            "business_started_on": None,
            "first_month": None,
            "zus_account": "",
            "ulga_na_start": False,
            "preferential_contributions": False,
            "chorobowe": False,
            "insured_elsewhere": "",
            "insured_elsewhere_from": None,
            "insured_elsewhere_until": None,
        }

    return fields


def entered_token(post_data: QueryDict) -> str:
    """The KSeF token typed into a submitted seller. Empty where none was, or it is not Polish.

    The token is write-only: never rendered back, so an empty box means keep the stored one
    rather than clear it. Sealing it takes its owner's data key, and clearing it for a seller
    established elsewhere is part of storing it, so both are the caller's.
    """
    if str(post_data.get("country", "")).strip().upper() != POLAND:
        return ""

    return str(post_data.get("ksef_token", "")).strip()


def _checked(value: object) -> bool:
    """Whether a checkbox was ticked. An unticked one is not submitted at all."""
    return value is not None


def first_month(post_data: QueryDict) -> datetime.date | None:
    """The first of the first month in Work Another Day a submitted seller names, a month of the
    year and a year of four digits. Nothing where either is missing or not one."""
    month = str(post_data.get("first_month_month", "")).strip()
    year = str(post_data.get("first_month_year", "")).strip()
    if not (re.fullmatch(r"\d{1,2}", month, re.ASCII) and re.fullmatch(r"\d{4}", year, re.ASCII)):
        return None

    try:
        return datetime.date(int(year), int(month), 1)
    except ValueError:
        return None


def _date(value: object) -> datetime.date | None:
    """A submitted date, or nothing where it was left blank or is not one.

    Nothing rather than an error, the way an unrecognised choice resolves to nothing
    elsewhere. What it holds up is producing a JPK_EWP, which says what it is missing.
    """
    try:
        return datetime.date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def follow_switches(seller: Seller) -> None:
    """Bring a seller's contracts in line with its switches, as just saved.

    A contract is invoiced only under a seller that invoices, and always under one whose taxes are
    kept here, so all of its revenue reaches the register. Under a seller taxed on ryczałt every
    contract has a rate: one without starts at the rate for services related to software,
    which the contract's form changes. Turning taxes off leaves the rates where they were,
    unapplied (`Contract.taxed_at`), for when they are turned on again.
    """
    if not seller.invoicing_enabled:
        seller.contracts.update(invoicing_enabled=False)

    if seller.keeps_taxes:
        seller.contracts.update(invoicing_enabled=True)

    if seller.on_ryczalt:
        seller.contracts.filter(ryczalt_rate__isnull=True).update(ryczalt_rate=RYCZALT_RATE)


def buyer_fields(post_data: QueryDict) -> dict[str, str]:
    """Read a submitted buyer. A Polish buyer's tax number is its NIP, stored bare as the invoice
    states it."""
    country = str(post_data.get("country", "")).strip().upper()
    tax_id = str(post_data.get("tax_id", "")).strip()

    return {
        "name": str(post_data.get("name", "")).strip(),
        "address": address(post_data),
        "country": country,
        "email": str(post_data.get("email", "")).strip(),
        "tax_id": bare_nip(tax_id) if country == POLAND else tax_id,
        "tax_ids": str(post_data.get("tax_ids", "")).strip(),
    }
