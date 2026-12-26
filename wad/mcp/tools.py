"""What a model may ask this application, and the answers it gets back.

Most tools here read. The ones that write (`Tool.writes`) change only records kept in this
application: they book days off, log hours, draw up, edit and discard invoice drafts, record
when an issued invoice was paid, keep purchases, and record a month's ryczalt, ZUS and VAT payments or
take them off. An add-on's tools (`addons.Addon.tools`) join them, under the same rules. None of them issues
an invoice, or reaches KSeF, the Ministry's gateway or
anyone's inbox, and that is a property of the catalogue rather than of the caller's credential:
what reaches those has legal effect and is undone only by issuing a correction or filing again, so
it stays behind the pages where a person presses the button. A token sees and runs the tools that write
only where it was created to (`ApiToken.can_write`).

A tool that writes follows the rules the page making the same change does, through the same
function (`timekeeping` for the calendar's, `drafting` and `invoicing` for an invoice's, `purchases`
for a purchase's, `tax_payments` and `vat_payments` for a month's payments), and answers with the
changed records as the matching read tool states them. A change it refuses is told to the model,
saying that nothing was saved: its transaction has rolled back, or, for a tool that is not
`Tool.atomic`, the refusal came before anything was written.

The answers are built from the same modules the pages are - the register from `ewidencja`, the
schedule from `obligations`, the day counts from `calendar_utils` - so what a model is told is
what the site shows rather than a second account of it.

A figure this application cannot work out comes back as null beside a field saying why. That
distinction matters more here than on a page, where a dash and a sentence sit next to each
other and are read together: a month whose contribution base nobody has entered owes an
unknown amount, and an unknown rendered as zero is a wrong answer rather than a missing one.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import json
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.urls import reverse

from wad import (
    accounts,
    addons,
    contributions,
    drafting,
    ewidencja,
    feedback,
    invoicing,
    nbp,
    obligations,
    purchases,
    services,
    submission,
    tax_payments,
    timekeeping,
    vat,
    vat_payments,
    vatue,
)
from wad.calendar_utils import (
    FIRST_YEAR,
    HOURS_IN_A_DAY,
    LAST_YEAR,
    compute_monthly_hours,
    compute_monthly_summary,
    compute_stats,
    is_weekend,
    today_in_poland,
)
from wad.invoicing import InvoiceInputError, NumberTakenError
from wad.ksef.fa3 import MAX_DESCRIPTION_LENGTH
from wad.models import (
    POLAND,
    Contract,
    ContributionPayment,
    Invoice,
    LineUnit,
    Purchase,
    Seller,
    TaxPayment,
    TimeUnit,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from django.contrib.auth.models import User

    from wad.models import Filing, InvoiceEmail, LoggedHours, TaxReturn, TimeOff, VatReturn, VatUeReturn


class ToolError(Exception):
    """A failure the model that called can do something about.

    A year that holds nothing, a contract belonging to somebody else, a date that will not
    parse. The protocol hands these back as a result rather than as an error response, because
    the caller is expected to read them and try again.
    """


class Group(enum.Enum):
    """What a tool is about, as the guide heads its list of them. An add-on's tools have groups of its
    own."""

    CONTRACTS = "Contracts and time"
    INVOICES = "Invoices"
    TAXES = "Taxes"


@dataclasses.dataclass(frozen=True)
class Tool:
    """One question this server answers, and how it is asked.

    `title` is what a client shows a person approving the call; `description` is what the model
    reads when deciding whether this is the tool it wants, so it says what comes back rather
    than only what goes in. `group` and `summary` are for a person: the heading the guide lists the
    tool under, and the line it says it in.

    `staff` marks a tool that only staff's accounts are offered, with the second factor the Admin
    section asks of them (`accounts.ready_for_admin`), the rest being told there is no such tool. An
    account with one gives it at every login from then on; a token made before the account had one
    reaches these tools too.

    `in_guide` is whether the guide lists it, which lists no staff's tool either.

    `writes` marks a tool that changes the account's records, which only a token created to
    change them is offered. `destructive` marks one that removes or replaces what was recorded, and
    `idempotent` one that called twice with the same arguments leaves things as once does.

    A tool that writes runs in one transaction, unless it is not `atomic`: one making a single
    change that commits on its own before asking NBP for a rate, as the page making it does, or
    before reading holidays to answer with, so the database's write lock is not held while NBP or
    the holiday API answers.
    """

    name: str
    title: str
    group: enum.Enum
    summary: str
    description: str
    schema: dict
    answer: Callable[[User, dict], dict]
    staff: bool = False
    in_guide: bool = True
    writes: bool = False
    destructive: bool = False
    idempotent: bool = True
    atomic: bool = True

    @property
    def definition(self) -> dict:
        """The tool as `tools/list` states it."""
        # Hints rather than guarantees as far as a client is concerned: the token's permission
        # is what keeps a tool that writes from a client that may only read. The protocol takes
        # a tool that is not read-only to be destructive unless told otherwise, so a tool that
        # writes says which it is.
        annotations: dict[str, bool] = {"readOnlyHint": not self.writes, "idempotentHint": self.idempotent}
        if self.writes:
            annotations["destructiveHint"] = self.destructive

        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.schema,
            "annotations": annotations,
        }

    def run(self, user: User, arguments: dict) -> dict:
        """Answer this tool for one account. Arguments the schema does not name are refused.

        A tool that writes runs in a transaction (`atomic`), so one refused or failing part way
        through a list of changes leaves none of them made. A refusal names the day it is about.
        """
        names = self.schema["properties"]
        unknown = sorted(arguments.keys() - names.keys())
        if unknown:
            takes = feedback.listed(list(names)) if names else "no arguments"
            named = f"{self.name} does not take {feedback.listed(unknown)}. It takes {takes}."
            raise ToolError(named)

        if not self.writes:
            return self.answer(user, arguments)

        try:
            if not self.atomic:
                return self.answer(user, arguments)

            with transaction.atomic():
                return self.answer(user, arguments)
        except timekeeping.RefusedError as error:
            message = f"{error.described()} Nothing was saved."
            raise ToolError(message) from error
        except InvoiceInputError as error:
            message = f"{error} Nothing was saved."
            raise ToolError(message) from error
        except tax_payments.RefusedError as error:
            message = f"{error.described()} Nothing was saved."
            raise ToolError(message) from error


def serialised(value: object) -> str:
    """A result as the text block beside it carries it.

    Money keeps its own encoding: `DjangoJSONEncoder` writes a Decimal as a string, so a figure
    in grosze survives the trip instead of being rounded into a float on the way.
    """
    return json.dumps(value, cls=DjangoJSONEncoder, indent=2, ensure_ascii=False)


def input_schema(properties: dict | None = None, required: Sequence[str] = ()) -> dict:
    """An input schema that accepts what it names and nothing else."""
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


CONTRACT_ID = {"type": "string", "description": "The contract's id, as list_contracts gives it."}
SELLER_ID = {"type": "string", "description": "The seller's id, as list_sellers gives it."}
INVOICE_ID = {"type": "string", "description": "The invoice's id, as list_invoices gives it."}
PURCHASE_ID = {"type": "string", "description": "The purchase's id, as list_purchases gives it."}
# What the purchase tools take, named as the purchase's form does.
PURCHASE_FIELDS = {
    "supplier_name": {"type": "string", "description": "The supplier's name, as on the invoice."},
    "supplier_country": {"type": "string", "description": "The supplier's country, as its ISO code, such as IE."},
    "supplier_vat_number": {
        "type": "string",
        "description": "The supplier's VAT or tax number, in Poland its NIP. Required for a supplier in the EU.",
    },
    "description": {"type": "string", "description": "What was bought."},
    "invoice_number": {"type": "string", "description": "The invoice's number."},
    "invoice_date": {"type": "string", "description": "The invoice's date, as YYYY-MM-DD."},
    "received_on": {
        "type": "string",
        "description": "The day the invoice came in, as YYYY-MM-DD, only if later than its date.",
    },
    "service_end": {
        "type": "string",
        "description": (
            "The last day of the period billed, or the day a one-off was delivered, as YYYY-MM-DD. For phone, "
            "energy, rent, leasing or similar from Poland, the invoice's date."
        ),
    },
    "paid_on": {"type": "string", "description": "The day it was paid, as YYYY-MM-DD. Left out until it is paid."},
    "amount": {
        "type": ["number", "string"],
        "description": (
            "The invoice's total, to 2 decimal places. From Poland, with its VAT. From abroad, with any foreign "
            "VAT on it but no Polish VAT."
        ),
    },
    "currency": {"type": "string", "description": "The ISO 4217 code, such as USD."},
    "deduct": {
        "type": "boolean",
        "description": "Whether to deduct its VAT: the purchase is used for the business alone, or for a car.",
    },
    "car": {
        "type": "boolean",
        "description": "Whether it is for a car also used privately, whose VAT is deducted by half.",
    },
    "net": {
        "type": ["number", "string"],
        "description": "The net of the lines with VAT, to 2 decimal places. Required for a supplier in Poland.",
    },
    "vat_charged": {
        "type": ["number", "string"],
        "description": "The VAT on the invoice, to 2 decimal places. Required for a supplier in Poland.",
    },
    "vat_charged_pln": {
        "type": ["number", "string"],
        "description": "The VAT in PLN, as on the invoice. Required for a supplier in Poland if currency isn't PLN.",
    },
    "amounts_confirmed": {
        "type": "boolean",
        "description": (
            "Whether the user confirms that the amounts are as on the invoice. Give it only once they were "
            "refused under this name, and the user has checked them."
        ),
    },
    "ksef_number": {
        "type": "string",
        "description": "The KSeF number of an invoice from Poland, if it has one. Its date replaces received_on.",
    },
    "fixed_asset": {
        "type": "boolean",
        "description": "From Poland: whether it is a fixed asset in the wykaz środków trwałych.",
    },
    "deducted_in": {
        "type": "string",
        "description": (
            "The month to deduct the VAT of an invoice from Poland in, as YYYY-MM: one of the three after the "
            "usual one, or for a correction that lowers the VAT, the later month that deducts the invoice it "
            "corrects. Left out for the usual one."
        ),
    },
}
# Which of them are amounts.
PURCHASE_AMOUNTS = frozenset({"amount", "net", "vat_charged", "vat_charged_pln"})
PURCHASE_REQUIRED = (
    "supplier_name",
    "supplier_country",
    "invoice_number",
    "invoice_date",
    "service_end",
    "amount",
    "currency",
    "deduct",
)

# What a year the contract does not run through is answered with. Said rather than answered
# with an empty list, which reads as a fact about the year - no working days, no holidays -
# where what is true is that the question does not apply to it.
OUTSIDE_TERM = "The contract does not run through that year. Call list_contracts for its term."

# What the day cap's tool answers for a contract that has none, its time kept in hours.
IN_HOURS = (
    "The contract is tracked in hours, so it has no day cap. Call get_monthly_summary for its hours month by "
    "month, or list_logged_hours for each day's."
)

# What the tools counting days or hours answer for a contract with neither.
NOT_TRACKED = "The contract's time is not tracked, so it has no days or hours. Call list_invoices for what it billed."

YEAR = {
    "type": "integer",
    "minimum": FIRST_YEAR,
    "maximum": LAST_YEAR,
    "description": "A calendar year. Defaults to the current year in Poland.",
}
MONTH = {"type": "integer", "minimum": 1, "maximum": 12, "description": "A month of the year, 1 to 12."}
# Which of a month's transfers a payment tool acts on, named as get_month states each one's kind.
TRANSFER_KIND = {
    "type": "string",
    "enum": [*(str(kind) for kind in obligations.Kind), vat_payments.KIND],
    "description": (
        "Which transfer: ryczalt, or skladki for the ZUS contributions, as get_month states each one's "
        "kind, or vat for an active VAT payer's VAT."
    ),
}
# What an invoice states of its VAT (`_invoice`).
INVOICE_VAT_FIELDS = (
    "vat_treatment is zw for a sale in Poland exempt from VAT, 23 for one taxed there, np II for services "
    "to a business elsewhere in the EU, np I for a buyer outside it, and empty for a private person or a "
    "seller outside Poland. net_total is without VAT, vat_total the VAT, gross_total both together, and "
    "vat_pln the VAT in PLN."
)
# What a month states of an active VAT payer's JPK_V7M and VAT (`_monthly_state`).
VAT_FIELDS = (
    "For an active VAT payer, jpk_v7m_due_on, jpk_v7m_filed_on and jpk_v7m_needs_correction say the "
    "same of the month's JPK_V7M, and vat_due_on, the same day, when its VAT is due: vat_to_pay is the "
    "month's VAT, vat_paid what is recorded as paid of it, vat_left_to_pay the rest, and vat_paid_on "
    "the day nothing was left. vat_to_pay is null while it is not known yet, and vat_due_on is null "
    "for a month with nothing to pay."
)
# How a ryczalt no payment is recorded for reads once the return covers it (`Obligation.settled_in_return`).
SETTLED_IN_RETURN = (
    "A month's ryczalt not recorded as paid is no longer due once the year's PIT-28 is filed and the "
    "month's due_on has passed, or the PIT-28 payment is recorded in full: the PIT-28 payment covers it, "
    "its settled_in_return is true, and the month's is_settled does not wait for it. "
    "Where the month changed after the filing, a correction of the PIT-28 covers the change (list_deadlines)."
)
# The most days one call of a calendar tool changes: a year's. Each is written in the call's
# transaction, which holds the database's one write lock until the last is.
MOST_DAYS = 366

DATES = {
    "type": "array",
    "minItems": 1,
    "maxItems": MOST_DAYS,
    "items": {"type": "string", "description": "A day, as YYYY-MM-DD."},
    "description": "The days to change.",
}


def _owned_contract(user: User, arguments: dict) -> Contract:
    """The caller's contract named by `contract_id`."""
    found = _one(Contract.objects.filter(user=user).select_related("seller", "buyer"), arguments, "contract_id")
    if found is None:
        raise ToolError("No such contract. Call list_contracts for the ones this account has.")

    return found


def _owned_seller(user: User, arguments: dict) -> Seller:
    """The caller's seller named by `seller_id`."""
    found = _one(Seller.objects.filter(user=user), arguments, "seller_id")
    if found is None:
        raise ToolError("No such seller. Call list_sellers for the ones this account has.")

    return found


def _owned_taxpayer(user: User, arguments: dict) -> Seller:
    """The caller's seller named by `seller_id`, where its Polish taxes are kept here.

    As the web's tax pages are found only for such a seller, the tools stating its taxes answer
    only for one.
    """
    seller = _owned_seller(user, arguments)
    if seller.country != POLAND:
        raise ToolError("That seller is not established in Poland, so it owes no ryczalt or ZUS contributions.")
    if not seller.taxes_enabled:
        raise ToolError("That seller has taxes switched off, so its ryczalt and ZUS contributions are not kept here.")

    return seller


def _one(queryset: Any, arguments: dict, key: str) -> Any:  # noqa: ANN401
    """One row of a queryset already narrowed to the caller, by the id named in `key`.

    An id that is not a UUID is the same answer as one that is: nothing of the caller's is
    called that. Telling the two apart would say whether a well-formed id exists on somebody
    else's account.
    """
    identifier = arguments.get(key)
    if not isinstance(identifier, str) or not identifier:
        missing = f"{key} is required."
        raise ToolError(missing)

    try:
        return queryset.filter(pk=identifier).first()
    except ValidationError, ValueError:
        return None


def _year(arguments: dict) -> int:
    """The year asked about, or the current one in Poland where none was."""
    asked = arguments.get("year")
    if asked is None:
        return today_in_poland().year

    if not isinstance(asked, int) or isinstance(asked, bool):
        raise ToolError("year must be a whole number.")

    if not FIRST_YEAR <= asked <= LAST_YEAR:
        out_of_range = f"year must be between {FIRST_YEAR} and {LAST_YEAR}."
        raise ToolError(out_of_range)

    return asked


def _year_of_term(arguments: dict, contract: Contract) -> int | None:
    """The year of a contract's term asked about, or None where none was."""
    if arguments.get("year") is None:
        return None

    year = _year(arguments)
    if not contract.start_date.year <= year <= contract.end_date.year:
        raise ToolError(OUTSIDE_TERM)

    return year


def _given_year(arguments: dict) -> int:
    """The year a tool that writes acts on, which has to be named."""
    if arguments.get("year") is None:
        raise ToolError("year is required.")

    return _year(arguments)


def _month(arguments: dict) -> int:
    """The month asked about, which has to be named."""
    asked = arguments.get("month")
    if not isinstance(asked, int) or isinstance(asked, bool) or not 1 <= asked <= 12:
        raise ToolError("month is required, as a number from 1 to 12.")

    return asked


def _date(arguments: dict, key: str) -> datetime.date | None:
    """An optional ISO-8601 day."""
    asked = arguments.get(key)
    if asked is None:
        return None

    return _day(asked, key)


def _day(asked: object, key: str) -> datetime.date:
    """An ISO-8601 day, as `key` names it in the arguments."""
    malformed = f"{key} must be a date written as YYYY-MM-DD."
    if not isinstance(asked, str):
        raise ToolError(malformed)

    try:
        return datetime.date.fromisoformat(asked)
    except ValueError as error:
        raise ToolError(malformed) from error


def _list(arguments: dict, key: str) -> list:
    """A list the tool requires at least one item of, and at most `MOST_DAYS`."""
    asked = arguments.get(key)
    if not isinstance(asked, list) or not asked:
        empty = f"{key} is required, as a list of at least one."
        raise ToolError(empty)

    if len(asked) > MOST_DAYS:
        long = f"{key} takes at most {MOST_DAYS} at once."
        raise ToolError(long)

    return asked


def _dates(arguments: dict) -> list[datetime.date]:
    """The days a calendar tool changes, each once and in order."""
    return sorted({_day(asked, "Each entry of dates") for asked in _list(arguments, "dates")})


def _span(contract: Contract, days: Sequence[datetime.date]) -> dict:
    """The arguments a read tool takes to state these days of the contract: from the first to the last."""
    return {"contract_id": str(contract.id), "from_date": min(days).isoformat(), "to_date": max(days).isoformat()}


def list_contracts(user: User, arguments: dict) -> dict:
    """Every contract on the account."""
    del arguments

    contracts = Contract.objects.filter(user=user).select_related("seller", "buyer").order_by("name")

    return {"contracts": [_contract(contract) for contract in contracts]}


def _contract(contract: Contract) -> dict:
    """One contract as both the list and the detail tools state it."""
    return {
        "id": contract.id,
        "name": contract.name,
        "home_country": contract.home_country,
        "client_country": contract.client_country,
        "start_date": contract.start_date,
        "end_date": contract.end_date,
        # What its time is tracked and billed in, "day" or "hour", and so what the rate is per
        # and which cap applies. "none" where its time is not tracked, which has neither.
        "unit": contract.unit,
        "max_working_days": contract.max_working_days,
        "max_hours_per_month": contract.max_hours_per_month,
        "working_hours_per_day": contract.working_hours_per_day,
        "rate": contract.rate,
        "currency": contract.currency,
        # The rate stored, and the one applied, which is nothing unless the seller is on ryczałt.
        "ryczalt_rate": contract.ryczalt_rate,
        "taxed_at": contract.taxed_at,
        "invoicing_enabled": contract.invoicing_enabled,
        "email_invoices": contract.email_invoices,
        "issues_through_ksef": contract.issues_through_ksef,
        "seller": {"id": contract.seller.id, "name": contract.seller.name},
        "buyer": {"id": contract.buyer.id, "name": contract.buyer.name, "country": contract.buyer.country},
    }


def get_contract_year(user: User, arguments: dict) -> dict:
    """The day cap and what has been spent against it, year by year."""
    contract = _owned_contract(user, arguments)

    if not contract.tracks_time:
        raise ToolError(NOT_TRACKED)
    if contract.tracked_in_hours:
        raise ToolError(IN_HOURS)

    wanted = _year_of_term(arguments, contract)
    holidays = services.contract_holidays(contract, wanted)
    time_off = list(contract.time_off.all())
    stats = compute_stats(contract, time_off, holidays.home, holidays.client)

    if wanted is not None:
        stats = [entry for entry in stats if entry["year"] == wanted]

    return {
        "contract": _contract(contract),
        # The cap is annual, and a year the contract covers only part of carries that part of
        # it, so the years are stated apart rather than added up.
        "years": [dict(year) for year in stats],
        "holidays_stale": holidays.stale,
    }


def get_monthly_summary(user: User, arguments: dict) -> dict:
    """Working days, or hours logged, month by month across the contract's whole term."""
    contract = _owned_contract(user, arguments)
    if not contract.tracks_time:
        raise ToolError(NOT_TRACKED)
    wanted = _year_of_term(arguments, contract)

    if contract.tracked_in_hours:
        months = compute_monthly_hours(contract, list(contract.logged_hours.all()))
    else:
        months = compute_monthly_summary(contract, list(contract.time_off.all()))
    if wanted is not None:
        months = [entry for entry in months if entry["year"] == wanted]

    return {"contract": _contract(contract), "months": [dict(month) for month in months]}


def list_time_off(user: User, arguments: dict) -> dict:
    """The days booked off against a contract, and what they come to in days."""
    contract = _owned_contract(user, arguments)

    entries = contract.time_off_in_term
    since = _date(arguments, "from_date")
    until = _date(arguments, "to_date")
    if since is not None:
        entries = entries.filter(date__gte=since)
    if until is not None:
        entries = entries.filter(date__lte=until)

    booked = list(entries.order_by("date"))
    full_day = contract.working_hours_per_day or 8

    return {
        "contract_id": contract.id,
        "working_hours_per_day": full_day,
        "days": [_day_off(entry, full_day) for entry in booked],
        "total_hours": sum(entry.hours for entry in booked),
        "total_days": decimal.Decimal(sum(entry.hours for entry in booked)) / decimal.Decimal(full_day),
    }


def _day_off(entry: TimeOff, full_day: int) -> dict:
    return {
        "date": entry.date,
        "hours": entry.hours,
        "portion": decimal.Decimal(entry.hours) / decimal.Decimal(full_day),
        "is_full_day": entry.hours >= full_day,
    }


def list_logged_hours(user: User, arguments: dict) -> dict:
    """The hours logged on a contract tracked in hours, day by day."""
    contract = _owned_contract(user, arguments)

    entries = contract.logged_hours_in_term
    since = _date(arguments, "from_date")
    until = _date(arguments, "to_date")
    if since is not None:
        entries = entries.filter(date__gte=since)
    if until is not None:
        entries = entries.filter(date__lte=until)

    logged = list(entries.order_by("date"))

    return {
        "contract_id": contract.id,
        "unit": contract.unit,
        "days": [_day_logged(entry) for entry in logged],
        "total_hours": sum((entry.hours for entry in logged), start=decimal.Decimal(0)),
    }


def _day_logged(entry: LoggedHours) -> dict:
    return {"date": entry.date, "hours": entry.hours}


def book_time_off(user: User, arguments: dict) -> dict:
    """Book whole or half days off on a contract tracked in days."""
    contract = _owned_contract(user, arguments)
    days = _dates(arguments)

    half = arguments.get("half_day", False)
    if not isinstance(half, bool):
        raise ToolError("half_day must be true or false.")

    timekeeping.ensure_tracked_in(contract, TimeUnit.DAY)
    hours = timekeeping.day_off_hours(contract, half=half)
    for day in days:
        timekeeping.set_day_off(contract, day, hours)

    return list_time_off(user, _span(contract, days))


def remove_time_off(user: User, arguments: dict) -> dict:
    """Make days booked off on a contract tracked in days working days again."""
    contract = _owned_contract(user, arguments)
    days = _dates(arguments)

    timekeeping.ensure_tracked_in(contract, TimeUnit.DAY)
    for day in days:
        timekeeping.set_day_off(contract, day, None)

    return list_time_off(user, _span(contract, days))


def log_hours(user: User, arguments: dict) -> dict:
    """Set the hours worked on days of a contract tracked in hours, zero clearing a day."""
    contract = _owned_contract(user, arguments)
    timekeeping.ensure_tracked_in(contract, TimeUnit.HOUR)

    logged: dict[datetime.date, str] = {}
    for entry in _list(arguments, "entries"):
        if not isinstance(entry, dict):
            raise ToolError("Each entry of entries must be an object with a date and hours.")

        unknown = sorted(entry.keys() - {"date", "hours"})
        if unknown:
            named = f"An entry does not take {feedback.listed(unknown)}. It takes date and hours."
            raise ToolError(named)

        day = _day(entry.get("date"), "Each entry's date")
        if day in logged:
            twice = f"{day} is given twice. Give each day once."
            raise ToolError(twice)

        hours = entry.get("hours")
        if not isinstance(hours, int | float) or isinstance(hours, bool):
            raise ToolError("Each entry's hours must be a number.")

        logged[day] = _figure(hours, "Each entry's hours")

    for day, hours in logged.items():
        timekeeping.log_hours(contract, day, hours)

    return list_logged_hours(user, _span(contract, list(logged)))


def list_holidays(user: User, arguments: dict) -> dict:
    """Both countries' public holidays over the contract's term, and where they coincide."""
    contract = _owned_contract(user, arguments)
    holidays = services.contract_holidays(contract, _year_of_term(arguments, contract))
    overlapping = services.get_overlapping_holidays(holidays.home, holidays.client)

    home = {holiday.date: holiday.name for holiday in holidays.home}
    client = {holiday.date: holiday.name for holiday in holidays.client}
    booked = set(contract.time_off.values_list("date", flat=True))

    return {
        "contract_id": contract.id,
        "home_country": contract.home_country,
        "client_country": contract.client_country,
        "holidays": [
            {
                "date": date,
                "home_name": home.get(date, ""),
                "client_name": client.get(date, ""),
                # Whether both countries mark the date, and nothing more. A weekend is read
                # off `is_weekend` beside it: folding the two together here would report a
                # date both calendars carry as no overlap because it fell on a Saturday,
                # which is a row contradicting the two names printed above it.
                "is_overlap": date in overlapping,
                "is_weekend": is_weekend(date),
                "is_booked_off": date in booked,
            }
            for date in sorted(set(home) | set(client))
        ],
        "holidays_stale": holidays.stale,
    }


def list_sellers(user: User, arguments: dict) -> dict:
    """Every taxpayer the account issues invoices as."""
    del arguments

    return {"sellers": [_seller(seller) for seller in Seller.objects.filter(user=user)]}


def _seller(seller: Seller) -> dict:
    """One seller, with what it still needs before the tax pages can say anything."""
    return {
        "id": seller.id,
        "name": seller.name,
        "country": seller.country,
        "nip": seller.nip,
        "invoicing_enabled": seller.invoicing_enabled,
        "taxes_enabled": seller.taxes_enabled,
        "tax_form": seller.tax_form,
        "vat_registered_from": seller.vat_registered_from,
        "business_started_on": seller.business_started_on,
        "pkd_codes": seller.pkd_codes,
        "pkd_version": seller.pkd_version,
        "first_month": seller.taxes_from,
        "ulga_na_start": seller.ulga_na_start,
        "preferential_contributions": seller.preferential_contributions,
        "reliefs_chosen": seller.reliefs_chosen,
        "chorobowe": seller.chorobowe,
        "contribution_sequence": contributions.sequence(seller) if seller.business_started_on else "",
        "zus_account": seller.zus_account,
        "mikrorachunek": seller.mikrorachunek,
        "can_reach_ksef": seller.can_reach_ksef,
        "missing_for_jpk": seller.missing_for_jpk,
        "missing_for_dra": seller.missing_for_dra,
        "missing_for_contributions": seller.missing_for_contributions,
    }


def _schedule(seller: Seller, year: int) -> tuple[obligations.Schedule, bool]:
    """A seller's year, and whether the holidays its dates were worked out from are current.

    The year after is fetched too: December's payment, the return, the file and the health
    settlement all fall in the following spring, and art. 12 § 5 Ordynacji podatkowej moves any
    of them off a Saturday or a day off work.

    Staleness comes back with the schedule because it is a fact about every date in it. A
    holiday API that could not be reached leaves the dates moved off weekends alone, so a newly
    declared day off work is missing and a deadline can be stated on one - which is a thing the
    caller has to be told rather than a thing this can correct.
    """
    holidays, stale = services.get_holidays_for_years(POLAND, [year, year + 1])
    built = obligations.schedule(seller, year, {holiday.date for holiday in holidays})

    return built, stale


def _missing_revenue(seller: Seller, year: int, month: int | None = None) -> list[dict]:
    """Issued invoices of a year whose revenue, or the exchange difference on whose payment, the
    register - and so the schedule - is without.

    An invoice with no PLN figure is left out of the register, and everything downstream is a
    sum over what the register holds, so a month whose only invoice is unconverted states no
    revenue and no tax. That is indistinguishable from a month that billed nothing unless the
    invoices behind it are named, which is what this does. `get_register` finds the same ones,
    but somebody asking what they owe has no reason to have called it.
    """
    short = ewidencja.unconverted(ewidencja.incomplete(seller), year)
    if month is not None:
        first = datetime.date(year, month, 1)
        short = [invoice for invoice in short if any(day.replace(day=1) == first for day in ewidencja.gaps(invoice))]

    return [{"id": invoice.id, "number": invoice.number, "reason": _why_short(invoice)} for invoice in short]


def get_tax_year(user: User, arguments: dict) -> dict:
    """A taxpayer's year: what each month owes, and what the year itself comes to."""
    seller = _owned_taxpayer(user, arguments)
    year = _year(arguments)
    schedule, stale = _schedule(seller, year)
    missing = _missing_revenue(seller, year)

    return {
        "seller": _seller(seller),
        "year": year,
        # Every figure below is a sum over the register, so an invoice missing from it makes
        # all of them understatements rather than making any of them wrong-looking.
        "revenue_complete": not missing,
        "missing_revenue": missing,
        "holidays_stale": stale,
        "revenue": schedule.revenue,
        "ryczalt_rate": schedule.rate,
        "mixed_rates": schedule.mixed_rates,
        "monthly_tax_total": schedule.tax,
        "annual_tax": schedule.annual_tax,
        "ryczalt_paid": schedule.paid,
        "balance": schedule.balance,
        "bracket": _bracket(schedule.bracket),
        "bracket_revenue": schedule.bracket_revenue,
        "to_next_threshold": schedule.to_next_threshold,
        "health_monthly": schedule.health_monthly,
        # The band the settlement recomputes the year at, read off its final revenue, which can be
        # below `bracket` where the year fell back under a threshold it crossed.
        "settled_bracket": _bracket(schedule.settled_bracket),
        "health_settled": schedule.health_settled,
        "health_provision": schedule.health_provision,
        # Why health_monthly and health_provision are null: a month handled elsewhere whose DRA's figure is not entered,
        # or the year's health bases not entered.
        "health_unknown_because": schedule.health_reason,
        "settlement_payable": schedule.settlement_payable,
        "social_monthly": schedule.social_monthly,
        "next_due_month": schedule.next_due.month if schedule.next_due else None,
        "months": [_month_state(month) for month in schedule.months],
        "deadlines": [_deadline(deadline) for deadline in schedule.deadlines],
        "holiday_application": _deadline(schedule.holiday_application),
        "registrations": [_deadline(deadline) for deadline in schedule.registrations],
    }


def get_month(user: User, arguments: dict) -> dict:
    """One month of a taxpayer's year, with both transfers stated in full."""
    seller = _owned_taxpayer(user, arguments)
    year = _year(arguments)
    month = _month(arguments)

    schedule, stale = _schedule(seller, year)
    due = next((each for each in schedule.months if each.month == month), None)
    if due is None:
        raise _no_obligations(seller, year, month)

    missing = _missing_revenue(seller, year, month)

    return {
        "seller_id": seller.id,
        # The month's revenue, and so its ryczalt, is a sum over the register. An invoice of
        # this month that never reached it leaves both understated, and a month whose only
        # invoice is missing reads exactly like a month that billed nothing.
        "revenue_complete": not missing,
        "missing_revenue": missing,
        "holidays_stale": stale,
        **_month_state(due),
        "social_components": (
            [
                {
                    "label": component.label,
                    "amount": component.amount,
                    "rate": component.rate,
                    "note": component.note,
                    "voluntary": component.voluntary,
                }
                for component in due.social.components
            ]
            if due.social
            else []
        ),
        "zus_account": seller.zus_account,
        "mikrorachunek": seller.mikrorachunek,
    }


def _no_obligations(seller: Seller, year: int, month: int) -> ToolError:
    """What a month the seller's year does not run to is answered with."""
    return ToolError(f"{seller.name} has no obligations in {month:02d}/{year}.")


def _month_state(month: obligations.Month) -> dict:
    """One month of the schedule: revenue, what it owes, and what has been recorded against it."""
    return {
        "year": month.year,
        "month": month.month,
        "revenue": month.revenue,
        "deducted": month.deducted,
        "taxable": month.taxable,
        "base": month.base,
        "tax": month.tax,
        "cumulative_revenue": month.cumulative,
        "bracket": _bracket(month.bracket),
        "health": month.health,
        # What the month's DRA declared, entered for a month handled elsewhere or recorded with the
        # filing of one kept here, which `health` is where present; and what is worked out here,
        # which a DRA filed here may no longer match once the band moves: a correction may be due.
        "health_declared": month.health_declared,
        "health_worked_out": None if month.handled_elsewhere else month.health_worked_out,
        "social": _social(month.social),
        "contributions_total": month.dra_total,
        "contributions_unknown_because": month.dra_reason,
        "due_on": month.due_on,
        "is_settled": month.is_settled,
        "handled_elsewhere": month.handled_elsewhere,
        # A month before 2022 owed no DRA of its own, and neither does one handled elsewhere, so
        # its missing filing date is not one owed.
        "dra_owed": month.owes_declaration,
        "dra_filed_on": month.dra_filed_on,
        **_monthly_state(month),
        "obligations": [
            {
                "kind": str(obligation.kind),
                "label": obligation.kind.label,
                "amount": obligation.amount,
                "unknown_because": obligation.reason,
                # What of the figure ZUS counts towards it from a month overpaid for zasiłek chorobowy, and
                # what the transfer comes to without it.
                "credited": obligation.credited,
                "to_transfer": obligation.to_transfer,
                # Not owed here for a month handled elsewhere, whose figure is still stated.
                "owed": obligation.owed,
                "paid": obligation.paid,
                "paid_on": obligation.paid_on,
                # A payment recorded by the month it was made in alone: paid_on is its first.
                "month_only": obligation.month_only,
                "is_settled": obligation.is_settled,
                # Not recorded as paid and not to pay either, the filed PIT-28's own payment covering it.
                "settled_in_return": obligation.settled_in_return,
            }
            for obligation in month.obligations
        ],
    }


def _monthly_state(month: obligations.Month) -> dict:
    """Where a month's VAT-UE, JPK_V7M and VAT stand."""
    found = {each.kind: each for each in month.deadlines}

    return {
        **_document_state("vat_ue", found.get(obligations.DeadlineKind.VAT_UE)),
        **_document_state("jpk_v7m", found.get(obligations.DeadlineKind.JPK_V7M)),
        **_vat_state(month, found.get(obligations.DeadlineKind.VAT)),
    }


def _document_state(name: str, deadline: obligations.Deadline | None) -> dict:
    """Where a month's VAT-UE or JPK_V7M stands: its date, the day the document that stands was filed,
    and whether the month changed since and needs a correction. All empty for a month with none."""
    return {
        f"{name}_due_on": deadline.on if deadline else None,
        f"{name}_filed_on": deadline.settled_on if deadline else None,
        f"{name}_needs_correction": deadline.correction if deadline else False,
    }


def _vat_state(month: obligations.Month, deadline: obligations.Deadline | None) -> dict:
    """A month's VAT to pay: its date, the amount, and what is paid of it and left. A month that owes 0
    has a JPK_V7M and no date to pay by, whatever was paid of it before. All empty for a month with no JPK_V7M."""
    if deadline is None:
        owes_nothing = any(each.kind is obligations.DeadlineKind.JPK_V7M for each in month.deadlines)
        nothing = vat_payments.NOTHING if owes_nothing else None

        return {
            "vat_due_on": None,
            "vat_to_pay": nothing,
            "vat_paid": nothing,
            "vat_paid_on": None,
            "vat_left_to_pay": nothing,
        }

    return {
        "vat_due_on": None if deadline.amount == 0 else deadline.on,
        "vat_to_pay": deadline.amount,
        "vat_paid": deadline.paid,
        "vat_paid_on": deadline.settled_on,
        "vat_left_to_pay": deadline.left,
    }


def _social(social: contributions.Social | None) -> dict | None:
    """A month's social contributions, or nothing where they could not be worked out."""
    if social is None:
        return None

    return {
        "regime": str(social.regime),
        "regime_label": social.regime.label,
        "base": social.base,
        # The days on zasiłek chorobowy, which the base is reduced by.
        "sick_days": social.sick_days,
        "pension": social.pension,
        "disability": social.disability,
        "accident": social.accident,
        "accident_rate": social.accident_rate,
        "sickness": social.sickness,
        "funds": social.funds,
        "total": social.total,
        "exempt": social.exempt,
        "not_charged": social.not_charged,
    }


def _bracket(bracket: obligations.Bracket | None) -> dict | None:
    """The band the health contribution is charged in, where the year's bases are known."""
    if bracket is None:
        return None

    return {
        "share": bracket.share,
        "base": bracket.base,
        "threshold": bracket.threshold,
        "amount": bracket.amount,
    }


def _deadline(deadline: obligations.Deadline | None) -> dict | None:
    """One dated obligation, and what became of it."""
    if deadline is None:
        return None

    return {
        "on": deadline.on,
        "what": deadline.what,
        "note": deadline.note,
        "amount": deadline.amount,
        "kind": str(deadline.kind) if deadline.kind else None,
        "settled_as": deadline.settled_as,
        "settled_on": deadline.settled_on,
        # Paid in that month, its day not known: settled_on is its first.
        "month_only": deadline.month_only,
        "is_settled": deadline.is_settled,
    }


def list_deadlines(user: User, arguments: dict) -> dict:
    """The dates a taxpayer's year carries, and whether each has been dealt with."""
    seller = _owned_taxpayer(user, arguments)
    year = _year(arguments)
    schedule, stale = _schedule(seller, year)

    return {
        "seller_id": seller.id,
        "year": year,
        # Every date here has been moved off a Saturday or a day off work. Where the holidays
        # could not be refreshed, only the weekends are certain.
        "holidays_stale": stale,
        "deadlines": [_deadline(deadline) for deadline in schedule.deadlines],
        "holiday_application": _deadline(schedule.holiday_application),
        "registrations": [_deadline(deadline) for deadline in schedule.registrations],
        "monthly": [
            {
                "year": month.year,
                "month": month.month,
                "due_on": month.due_on,
                "is_settled": month.is_settled,
                "handled_elsewhere": month.handled_elsewhere,
                "dra_owed": month.owes_declaration,
                "dra_filed_on": month.dra_filed_on,
                **_monthly_state(month),
            }
            for month in schedule.months
        ],
        **{
            key: value
            for addon in addons.installed()
            for key, value in addon.year_deadlines(user, seller, year).items()
        },
    }


def get_register(user: User, arguments: dict) -> dict:
    """A year of the ewidencja przychodów, entry by entry."""
    seller = _owned_taxpayer(user, arguments)
    year = _year(arguments)

    register = ewidencja.register(seller, year)
    short = ewidencja.unconverted(ewidencja.incomplete(seller), year)

    return {
        "seller_id": seller.id,
        "year": year,
        "revenue": register.revenue,
        "rates": list(register.rates),
        "revenue_by_rate": {str(rate): register.revenue_at(rate) for rate in register.rates},
        "social_paid": register.social_paid,
        "health_paid": register.health_paid,
        "health_deduction": register.health_deduction,
        "deductions": register.deductions,
        "taxable": register.taxable,
        "base": register.base,
        "tax": register.tax,
        "entries": [
            {
                "position": entry.position,
                "kind": entry.kind,
                "entered_on": entry.entered_on,
                "revenue_date": entry.revenue_date,
                "document": entry.document,
                "amount": entry.amount,
                "rate": entry.rate,
                "ksef_number": entry.ksef_number,
                "counterparty_country": entry.counterparty_country,
                "counterparty_tax_id": entry.counterparty_tax_id,
                "note": entry.note,
                # The invoice issued here an entry is based on: none for an entry kept elsewhere.
                "invoice_id": entry.invoice_id,
            }
            for entry in register.entries
        ],
        # Issued invoices the register is short a row for, their revenue or the exchange difference
        # on their payment, which the year is without until it is dealt with.
        "missing_rows": [
            {"id": invoice.id, "number": invoice.number, "reason": _why_short(invoice)} for invoice in short
        ],
        # What the Register tab warns of. Every figure above counts these entries.
        "counted_twice": [
            {
                "month": each.entry.revenue_date.month,
                "position": each.entry.position,
                "document": each.entry.document,
                "amount": each.amount,
                "repeats": [{"documents": list(documents), "amount": amount} for documents, amount in each.others],
            }
            for each in ewidencja.counted_twice(register.entries)
        ],
    }


def _why_short(invoice: Invoice) -> str:
    """Why the register is short a row for an issued invoice."""
    if invoice.ryczalt_rate is None:
        return "The invoice carries no ryczalt rate, so nothing places it in the register."

    if invoice.revenue_pln is None:
        return "The invoice has no PLN figure, NBP not having been reached for its rate."

    return "Its exchange difference is missing, NBP not having been reached for the payment's rate."


def list_invoices(user: User, arguments: dict) -> dict:
    """Invoices on the account, narrowed by contract, seller, year or state."""
    invoices = Invoice.objects.filter(user=user).select_related("contract").prefetch_related("lines", "deliveries")

    if arguments.get("contract_id") is not None:
        invoices = invoices.filter(contract=_owned_contract(user, arguments))
    if arguments.get("seller_id") is not None:
        invoices = invoices.filter(seller=_owned_seller(user, arguments))
    if arguments.get("year") is not None:
        invoices = invoices.filter(period_end__year=_year(arguments))

    state = arguments.get("state")
    if state is not None:
        if state not in Invoice.State.values:
            unknown = f"state must be one of: {', '.join(Invoice.State.values)}."
            raise ToolError(unknown)
        invoices = invoices.filter(state=state)

    return {"invoices": [_invoice(invoice) for invoice in invoices]}


def _invoice(invoice: Invoice) -> dict:
    """One invoice as the list states it."""
    return {
        "id": invoice.id,
        "number": invoice.number,
        "state": invoice.state,
        "is_correction": invoice.is_correction,
        "issue_date": invoice.issue_date,
        "due_date": invoice.due_date,
        "period_start": invoice.period_start,
        "period_end": invoice.period_end,
        "revenue_date": invoice.revenue_date,
        "currency": invoice.currency,
        "vat_treatment": invoice.vat_treatment,
        "net_total": invoice.net_total,
        "vat_total": invoice.vat_total,
        "gross_total": invoice.gross_total,
        "buyer_name": invoice.buyer_name,
        "buyer_country": invoice.buyer_country,
        "buyer_tax_id": invoice.buyer_tax_id,
        "revenue_pln": invoice.revenue_pln,
        "vat_pln": invoice.vat_pln,
        "paid_on": invoice.paid_on,
        "delivered_at": invoice.delivered_at,
        "ksef_number": invoice.ksef_number,
    }


def get_invoice(user: User, arguments: dict) -> dict:
    """One invoice in full: its lines, its parties, its corrections and what it was paid."""
    return _invoice_detail(_owned_invoice(user, arguments, "lines", "deliveries", "reminders"))


def _owned_invoice(user: User, arguments: dict, *prefetched: str) -> Invoice:
    """The caller's invoice named by `invoice_id`, with the relations named fetched alongside."""
    found = _one(Invoice.objects.filter(user=user).prefetch_related(*prefetched), arguments, "invoice_id")
    if found is None:
        raise ToolError("No such invoice. Call list_invoices for the ones this account has.")

    return found


def _invoice_detail(invoice: Invoice) -> dict:
    """One invoice as get_invoice states it, which is how the account's export states it too."""
    return {
        **_invoice(invoice),
        "seller": {
            "name": invoice.seller_name,
            "address": invoice.seller_address,
            "nip": invoice.seller_nip,
            "country": invoice.seller_country,
            "tax_ids": invoice.seller_tax_ids,
        },
        "buyer": {
            "name": invoice.buyer_name,
            "address": invoice.buyer_address,
            "country": invoice.buyer_country,
            "tax_id": invoice.buyer_tax_id,
            "tax_ids": invoice.buyer_tax_ids,
        },
        "lines": [
            {
                "position": line.position,
                "description": line.description,
                "quantity": line.quantity,
                "unit": line.unit,
                "unit_net_price": line.unit_net_price,
                "net_value": line.net_value,
            }
            for line in invoice.lines.all()
        ],
        "vat_note": invoice.vat_note,
        "payment": {
            "iban": invoice.iban,
            "bic": invoice.bic,
            "account_holder": invoice.account_holder,
            "reference": invoice.payment_reference,
        },
        "correction": (
            {
                "corrects_id": invoice.corrects_id,
                "corrects_number": invoice.corrects.number if invoice.corrects else None,
                "original_number": invoice.original.number,
                "reason": invoice.correction_reason,
                "cause": invoice.correction_cause,
                "difference": invoice.difference,
            }
            if invoice.is_correction
            else None
        ),
        "corrections": [
            {"id": correction.id, "number": correction.number, "difference": correction.difference}
            for correction in invoice.issued_corrections
        ],
        "total_after_corrections": invoice.total_after_corrections,
        "revenue_after_corrections": invoice.revenue_after_corrections,
        # What the revenue was booked at and what it was worth when the money landed. The two
        # differ by an exchange difference, which art. 24c makes revenue in its own right.
        "conversion": {
            "ryczalt_rate": invoice.ryczalt_rate,
            "revenue_pln": invoice.revenue_pln,
            "revenue_rate": invoice.revenue_rate,
            "revenue_rate_table": invoice.revenue_rate_table,
            "revenue_rate_date": invoice.revenue_rate_date,
            "payment_pln": invoice.payment_pln,
            "payment_rate": invoice.payment_rate,
            "payment_rate_table": invoice.payment_rate_table,
            "payment_rate_date": invoice.payment_rate_date,
            "exchange_difference": invoice.exchange_difference,
        },
        "deliveries": [_delivery(delivery) for delivery in invoice.deliveries.all()],
        "reminders": [_delivery(reminder) for reminder in invoice.reminders.all()],
        "ksef": {
            "number": invoice.ksef_number,
            "session_reference": invoice.session_reference,
            "has_upo": bool(invoice.upo),
            "error": invoice.error,
        },
    }


def _delivery(delivery: InvoiceEmail) -> dict:
    """One attempt to mail an invoice, or a payment reminder of it, as get_invoice states it."""
    return {
        "recipient": delivery.recipient,
        "attempted_at": delivery.attempted_at,
        "delivered": delivery.delivered,
        "error": delivery.error,
    }


# The fields of a draft's form update_invoice_draft takes as text, in the order they stand on it.
# The issue date is not one: saved, a draft is dated today, as the form dates it. Neither are the
# payment terms, which only move the due date on the form.
DRAFT_TEXT_FIELDS = ("number", "currency", "due_date", "vat_note", "account_holder", "iban", "bic", "payment_reference")


def create_invoice_draft(user: User, arguments: dict) -> dict:
    """Draw up a month's invoice as a draft, or return the month's draft where it has one."""
    contract = _owned_contract(user, arguments)
    year = _given_year(arguments)
    month = _month(arguments)
    address = accounts.instance_address()

    drafting.ensure_invoiced_here(contract)
    record = drafting.create(contract, year, month, confirmed=arguments.get("confirmed") is True)

    return _draft(user, record, address)


def update_invoice_draft(user: User, arguments: dict) -> dict:
    """Save a draft's form with the fields given changed, as Save on the page does."""
    record = _owned_invoice(user, arguments)
    address = accounts.instance_address()

    drafting.ensure_editable(record)
    if record.is_correction:
        correction = f"Invoice {record.number} is a correction, which is edited on its page."
        raise InvoiceInputError(correction)

    form = drafting.stored_form(record)
    for name in DRAFT_TEXT_FIELDS:
        if name in arguments:
            form[name] = _text(arguments[name], name)
    if "lines" in arguments:
        typed_lines = _typed_lines(arguments["lines"], record.contract)
        for column, typed in zip(("description", "quantity", "unit", "price"), typed_lines, strict=True):
            form.setlist(column, typed)

    fields, lines, errors = drafting.submitted(form)
    if not errors:
        try:
            drafting.save(record, fields, lines)
        except NumberTakenError as error:
            errors = {"number": str(error)}
    if errors:
        _refuse_fields(errors)

    return _draft(user, record, address)


def _text(value: object, name: str) -> str:
    """A field of the draft's form, which is text."""
    if not isinstance(value, str):
        not_text = f"{name} must be a string."
        raise ToolError(not_text)

    return value


def _typed_lines(asked: object, contract: Contract) -> tuple[list[str], list[str], list[str], list[str]]:
    """The lines given, as the form's four columns: descriptions, quantities, units and prices.

    A line without a unit is in the contract's (`Contract.line_unit`). A figure may be given as a
    number or as text, which the form's rules then read as typed. Too many lines are passed on as
    blank ones, which those rules refuse with what else is wrong.
    """
    if isinstance(asked, list) and len(asked) > drafting.MAX_LINES:
        blank = [""] * (drafting.MAX_LINES + 1)
        return blank, blank, blank, blank

    malformed = "lines must be a list of objects, each with a description, quantity and price."
    if not isinstance(asked, list) or not all(isinstance(line, dict) for line in asked):
        raise ToolError(malformed)

    unknown = [
        f"line {position} {key}"
        for position, line in enumerate(asked, start=1)
        for key in sorted(line.keys() - {"description", "quantity", "unit", "price"})
    ]
    if unknown:
        named = f"These cannot be set: {feedback.listed(unknown)}. A line takes description, quantity, unit and price."
        raise ToolError(named)

    descriptions = [_text(line.get("description", ""), "Each line's description") for line in asked]
    quantities = [_figure(line.get("quantity", ""), "Each line's quantity") for line in asked]
    units = [_text(line.get("unit", contract.line_unit), "Each line's unit") for line in asked]
    prices = [_figure(line.get("price", ""), "Each line's price") for line in asked]

    return descriptions, quantities, units, prices


def _figure(value: object, name: str) -> str:
    """A number as a form would have it typed: a float written out in full, so 5e-05 is read as
    the figure it is."""
    if isinstance(value, float):
        return format(decimal.Decimal(repr(value)), "f")
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)

    if not isinstance(value, str):
        not_figure = f"{name} must be a number."
        raise ToolError(not_figure)

    return value


def delete_invoice_draft(user: User, arguments: dict) -> dict:
    """Discard a draft, or an invoice KSeF rejected, as Delete on its page does."""
    record = _owned_invoice(user, arguments)
    if record.is_correction:
        correction = f"Invoice {record.number} is a correction, which is deleted on its page."
        raise InvoiceInputError(correction)

    drafting.delete(record)

    return {"deleted": {"id": record.id, "number": record.number}}


def record_invoice_payment(user: User, arguments: dict) -> dict:
    """Record the day an issued invoice was paid, which converts the payment at NBP's rate."""
    record = _owned_invoice(user, arguments)
    paid_on = _day(arguments.get("paid_on"), "paid_on")

    return _settled(user, record, paid_on)


def clear_invoice_payment(user: User, arguments: dict) -> dict:
    """Take the payment off an issued invoice."""
    return _settled(user, _owned_invoice(user, arguments), None)


def _settled(user: User, record: Invoice, paid_on: datetime.date | None) -> dict:
    """Record or clear an invoice's payment as the Payment step on its page does, and state the invoice."""
    unsettleable = invoicing.unsettleable_reason(record)
    if unsettleable:
        raise InvoiceInputError(unsettleable)

    invoicing.settle(record, paid_on)

    return get_invoice(user, {"invoice_id": str(record.id)})


def _draft(user: User, record: Invoice, address: str) -> dict:
    """A draft as get_invoice states it, with the address of its page, where it is issued.

    `address` is the instance's (`accounts.instance_address`), which a tool asks for before it
    writes: an instance that has none fails the call with nothing changed.
    """
    url = f"{address}{reverse('invoice_detail', kwargs={'pk': record.pk})}"

    return {**get_invoice(user, {"invoice_id": str(record.id)}), "url": url}


def list_filings(user: User, arguments: dict) -> dict:
    """The JPK_EWP files made for a taxpayer, and the PIT-28, VAT-UE and JPK_V7M produced or recorded as
    filed."""
    return filings_of(_owned_taxpayer(user, arguments), arguments)


def filings_of(seller: Seller, arguments: dict) -> dict:
    """What list_filings states of a seller, whatever its taxes are now: the export holds it all."""
    filings = seller.filings.all()
    returns = seller.tax_returns.all()
    vat_ue_returns = seller.vat_ue_returns.all()
    vat_returns = seller.vat_returns.all()
    if arguments.get("year") is not None:
        year = _year(arguments)
        filings = filings.filter(year=year)
        returns = returns.filter(year=year)
        vat_ue_returns = vat_ue_returns.filter(year=year)
        vat_returns = vat_returns.filter(year=year)

    return {
        "seller_id": seller.id,
        "filings": [
            {
                "id": filing.id,
                "year": filing.year,
                "state": filing.state,
                "purpose": _purpose(filing),
                "produced_at": filing.produced_at,
                "revenue": filing.revenue,
                "entry_count": filing.entry_count,
                "reference_number": filing.reference_number,
                "sent_at": filing.sent_at,
                "filed_on": filing.filed_on,
                "has_upo": bool(filing.upo),
                "error": filing.error,
            }
            for filing in filings
        ],
        "tax_returns": [
            {
                "id": each.id,
                "year": each.year,
                "state": each.state,
                # A return recorded by hand holds no document to say what it was filed as.
                "purpose": _purpose(each) if each.xml else None,
                "produced_at": each.produced_at,
                "revenue": each.revenue,
                "ryczalt": each.ryczalt,
                "balance": each.balance,
                "reference_number": each.reference_number,
                "sent_at": each.sent_at,
                "filed_on": each.filed_on,
                "has_upo": bool(each.upo),
                "error": each.error,
                "may_have_arrived": each.may_have_arrived,
            }
            for each in returns
        ],
        "vat_ue_returns": [_vat_ue_return(each) for each in vat_ue_returns],
        "vat_returns": [_vat_return(each) for each in vat_returns],
    }


def _vat_ue_return(document: VatUeReturn) -> dict:
    """One VAT-UE or VAT-UEK as list_filings states it: the month, the rows the month stood at after
    it, and what became of it."""
    rows = vatue.kept(document.rows)

    return {
        "id": document.id,
        "year": document.year,
        "month": document.month,
        "state": document.state,
        # A return recorded by hand holds no document to say what it was filed as.
        "purpose": _purpose(document) if document.xml else None,
        "produced_at": document.produced_at,
        # None for a return filed elsewhere after which the month is no longer tracked here.
        "rows": None
        if document.stops_tracking
        else [{"country": row.country, "vat_number": row.number, "amount": row.amount} for row in rows],
        "total": None if document.stops_tracking else sum(row.amount for row in rows),
        "reference_number": document.reference_number,
        "sent_at": document.sent_at,
        "filed_on": document.filed_on,
        "has_upo": bool(document.upo),
        "error": document.error,
        "may_have_arrived": document.may_have_arrived,
    }


def _vat_return(document: VatReturn) -> dict:
    """One JPK_V7M as list_filings states it: the month's figures as it stood after it, and what
    became of it."""
    return {
        "id": document.id,
        "year": document.year,
        "month": document.month,
        "state": document.state,
        # One recorded by hand holds no document to say what it was filed as.
        "purpose": _purpose(document) if document.xml else None,
        "produced_at": document.produced_at,
        "output_vat": document.output_vat,
        "input_vat": document.input_vat,
        "to_pay": document.to_pay,
        "refund": document.refund,
        "carried_in": document.carried_in,
        "carried_over": document.carried_over,
        "reference_number": document.reference_number,
        "sent_at": document.sent_at,
        "filed_on": document.filed_on,
        "has_upo": bool(document.upo),
        "error": document.error,
    }


def _purpose(document: Filing | TaxReturn | VatReturn | VatUeReturn) -> str:
    """What a document was produced as: its period's first, or a correction of what was filed."""
    return "correction" if submission.is_correction(document) else "first"


def list_payments(user: User, arguments: dict) -> dict:
    """The transfers recorded against a taxpayer: ZUS contributions and ryczalt.

    A contribution is listed under the year it was paid in, because that is the year art. 11
    deducts it from. A ryczalt payment is listed under the year of the month it covers, because
    that is the year whose return it settles, and what a filed return left to pay under the year
    it settles.
    """
    return payments_of(_owned_taxpayer(user, arguments), arguments)


def payments_of(seller: Seller, arguments: dict) -> dict:
    """What list_payments states of a seller, whatever its taxes are now: the export holds it all."""
    contributions_made = ContributionPayment.objects.filter(seller=seller)
    taxes_paid = TaxPayment.objects.filter(seller=seller)
    vat_paid = seller.vat_payments.all()
    granted = seller.contribution_holidays.all()
    sick_days = contributions.sick_days(seller)

    if arguments.get("year") is not None:
        year = _year(arguments)
        contributions_made = contributions_made.filter(paid_on__year=year)
        taxes_paid = taxes_paid.filter(Q(covers__year=year) | Q(settles_year=year))
        vat_paid = vat_paid.filter(covers__year=year)
        # Narrowed with the rest. A granted month from another year listed in a year-specific
        # answer reads as this year's contribution having been waived, which is a month the
        # taxpayer would then not pay.
        granted = granted.filter(month__year=year)
        sick_days = {month: days for month, days in sick_days.items() if month.year == year}

    return {
        "seller_id": seller.id,
        "contributions": [
            {
                "id": payment.id,
                "paid_on": payment.paid_on,
                # Recorded by the month it was made in alone: paid_on is its first.
                "month_only": payment.month_only,
                "covers": payment.covers,
                "settles_year": payment.settles_year,
                "social": payment.social,
                "funds": payment.funds,
                "health": payment.health,
                "total": payment.total,
                # What an overpayment for zasiłek chorobowy covered besides, and how much of health is
                # the overpaid month's.
                "credited_social": payment.credited_social,
                "credited_funds": payment.credited_funds,
                "credited_health": payment.credited_health,
            }
            for payment in contributions_made
        ],
        "ryczalt": [
            {
                "id": payment.id,
                "covers": payment.covers,
                "settles_year": payment.settles_year,
                "paid_on": payment.paid_on,
                "amount": payment.amount,
            }
            for payment in taxes_paid
        ],
        "vat": [
            {"id": payment.id, "covers": payment.covers, "paid_on": payment.paid_on, "amount": payment.amount}
            for payment in vat_paid
        ],
        "contribution_holidays": [{"month": holiday.month} for holiday in granted],
        "sick_leaves": [{"month": month, "days": days} for month, days in sick_days.items()],
    }


def record_tax_payment(user: User, arguments: dict) -> dict:
    """Record one of a month's transfers as paid, as Record payment on the month's page does."""
    year = _given_year(arguments)
    month = _month(arguments)
    kind = _transfer_kind(arguments)
    paid_on = _day(arguments.get("paid_on"), "paid_on")
    amount = _figure(arguments["amount"], "amount") if "amount" in arguments else None

    if kind == vat_payments.KIND:
        with transaction.atomic():
            seller, owing = _vat_month(user, arguments, year, month)
            vat_payments.record(seller, owing, paid_on.isoformat(), amount)

        return _paid_month(user, seller, year, month, cleared=False)

    # The seller read under the write lock with the month, as the page reads them, so a first
    # month moved meanwhile is the one that decides whether the month asks for the amount.
    with transaction.atomic():
        seller, due = _taxpayer_month(user, arguments, year, month)
        cleared = tax_payments.record(seller, due, kind, paid_on.isoformat(), amount)

    return _paid_month(user, seller, year, month, cleared=cleared)


def remove_tax_payment(user: User, arguments: dict) -> dict:
    """Take one of a month's transfers off as paid, as Mark as unpaid on the month's page does."""
    year = _given_year(arguments)
    month = _month(arguments)
    kind = _transfer_kind(arguments)

    if kind == vat_payments.KIND:
        seller, owing = _vat_month(user, arguments, year, month)
        vat_payments.remove(seller, owing.month)

        return _paid_month(user, seller, year, month, cleared=False)

    with transaction.atomic():
        seller, due = _taxpayer_month(user, arguments, year, month)
        cleared = tax_payments.remove(seller, due, kind)

    return _paid_month(user, seller, year, month, cleared=cleared)


def _paid_month(user: User, seller: Seller, year: int, month: int, *, cleared: bool) -> dict:
    """The month as get_month states it, and whether the change cleared the total the joining
    wizard's Ryczalt paid stored, which no read tool states."""
    return {
        **get_month(user, {"seller_id": str(seller.id), "year": year, "month": month}),
        "ryczalt_paid_total_cleared": cleared,
    }


def _vat_month(user: User, arguments: dict, year: int, month: int) -> tuple[Seller, vat_payments.Owed]:
    """The caller's active VAT payer named by `seller_id`, and what the month's VAT comes to. The month
    is one of its year's, as the answer is `get_month`'s."""
    seller, _ = _taxpayer_month(user, arguments, year, month)
    _vat_payer(seller)
    owing = vat_payments.year_owed(seller, year, set(), today_in_poland(), numbers=[month]).get(month)
    if owing is None:
        not_kept = f"{seller.name} has no JPK_V7M for {month:02d}/{year} here."
        raise ToolError(not_kept)

    return seller, owing


def _transfer_kind(arguments: dict) -> obligations.Kind | Literal["vat"]:
    """Which of a month's transfers a tool acts on."""
    asked = arguments.get("kind")
    if not isinstance(asked, str) or asked not in TRANSFER_KIND["enum"]:
        raise ToolError("kind must be ryczalt, skladki or vat.")

    return vat_payments.KIND if asked == vat_payments.KIND else obligations.Kind(asked)


def _taxpayer_month(user: User, arguments: dict, year: int, month: int) -> tuple[Seller, obligations.Month]:
    """The caller's taxpayer named by `seller_id`, and the month of its year a payment tool acts on."""
    seller = _owned_taxpayer(user, arguments)
    due = tax_payments.month_of(seller, year, month)
    if due is None:
        raise _no_obligations(seller, year, month)

    return seller, due


def list_purchases(user: User, arguments: dict) -> dict:
    """A year's purchases, by the year of the JPK_V7M that states each."""
    seller = _vat_payer(_owned_taxpayer(user, arguments))
    year = _year(arguments)

    return {
        "seller": seller.name,
        "year": year,
        "purchases": [_dated_purchase(purchase) for purchase in purchases.in_year(seller, year)],
    }


def _vat_payer(seller: Seller) -> Seller:
    """The seller, refused where its VAT is not kept here."""
    if not seller.keeps_vat:
        not_registered = f"{seller.name} is not an active VAT payer. That is set on its page in the app."
        raise ToolError(not_registered)

    return seller


def _purchase(purchase: Purchase) -> dict:
    """One purchase, with the tax point and the VAT worked out from it."""
    return {
        "id": purchase.id,
        "supplier_name": purchase.supplier_name,
        "supplier_country": purchase.supplier_country,
        "supplier_vat_number": purchase.supplier_vat_number,
        "description": purchase.description,
        "invoice_number": purchase.invoice_number,
        "invoice_date": purchase.invoice_date,
        "received_on": purchase.received_on,
        "service_end": purchase.service_end,
        "stated_service_end": purchase.stated_service_end,
        "paid_on": purchase.paid_on,
        "tax_point": purchase.tax_point,
        "vat_month": purchase.vat_month,
        "deducted_in": purchase.deducted_in,
        "ksef_number": purchase.ksef_number,
        "from_ksef": purchase.from_ksef,
        "corrects_id": purchase.corrects_id,
        "corrects_date": purchase.corrects_date,
        "corrects_number": purchase.corrects_number,
        "corrects_ksef_number": purchase.corrects_ksef_number,
        "amount": purchase.amount,
        "currency": purchase.currency,
        "net": purchase.net,
        "vat_charged": purchase.vat_charged,
        "deduct": purchase.deduct,
        "car": purchase.car,
        "fixed_asset": purchase.fixed_asset,
        "amount_pln": purchase.amount_pln,
        "net_pln": purchase.net_pln,
        "vat_charged_pln": purchase.vat_charged_pln,
        "rate": purchase.rate,
        "rate_table": purchase.rate_table,
        "rate_date": purchase.rate_date,
        "vat": purchase.vat,
        "pdf": purchase.file.name if hasattr(purchase, "file") else None,
    }


def _dated_purchase(purchase: Purchase) -> dict:
    """One purchase, with whether its payment date is missing, which the export leaves out."""
    return {**_purchase(purchase), "payment_date_missing": purchase.payment_date_missing}


def _saved_purchase(purchase: Purchase, filed: dict[datetime.date, str]) -> dict:
    """A purchase just saved, converted to PLN, with the ids of any others its invoice is on, and the filed
    months it changed, `filed` being what those stated of purchases before (`vat.filed_purchases`)."""
    purchases.record_pln(purchase)

    return {
        **_dated_purchase(purchase),
        "same_invoice_ids": [other.id for other in purchases.same_invoice(purchase)],
        "filed_months_changed": vat.filed_months_changed(purchase.seller, filed),
    }


def create_purchase(user: User, arguments: dict) -> dict:
    """Add a purchase, as Add purchase on the page does."""
    form = _purchase_form({}, arguments)
    rate = purchases.rate_sent(form)
    with transaction.atomic():
        purchase = Purchase(seller=_vat_payer(_owned_taxpayer(user, arguments)))
        filed = vat.filed_purchases(purchase.seller)
        _save_purchase(purchase, form, arguments, rate)

    return _saved_purchase(purchase, filed)


def update_purchase(user: User, arguments: dict) -> dict:
    """Save a purchase's form with the fields given changed, as Save on the page does."""
    stored = _owned_purchase(user, arguments)
    rate = purchases.rate_sent(_purchase_form(purchases.stored_form(stored), arguments), stored)
    with transaction.atomic():
        purchase = _owned_purchase(user, arguments)
        filed = vat.filed_purchases(purchase.seller)
        form = _purchase_form(purchases.stored_form(purchase), arguments)
        _save_purchase(purchase, form, arguments, rate)

    return _saved_purchase(purchase, filed)


def delete_purchase(user: User, arguments: dict) -> dict:
    """Delete a purchase and its PDF, as Delete purchase on the page does."""
    purchase = _owned_purchase(user, arguments)
    if purchase.from_ksef:
        raise ToolError(purchases.KEPT_FROM_KSEF)
    deleted = {"id": purchase.id, "invoice_number": purchase.invoice_number}
    filed = vat.filed_purchases(purchase.seller)
    purchase.delete()

    return {"deleted": deleted, "filed_months_changed": vat.filed_months_changed(purchase.seller, filed)}


def _owned_purchase(user: User, arguments: dict) -> Purchase:
    """The caller's purchase named by `purchase_id`, where its seller's VAT is kept here."""
    owned = purchases.with_pdf_names(Purchase.objects.filter(seller__user=user)).select_related("seller")
    purchase = _one(owned, arguments, "purchase_id")
    if purchase is None:
        raise ToolError("No such purchase. Call list_purchases for the ones a seller has.")
    _vat_payer(purchase.seller)

    return purchase


def _purchase_form(stored: dict[str, str], arguments: dict) -> dict[str, str]:
    """A purchase as its form would send it: as `stored`, with the fields given put over it."""
    form = dict(stored)
    answers: dict[str, bool] = {}
    for name in PURCHASE_FIELDS.keys() & arguments.keys():
        value = arguments[name]
        if PURCHASE_FIELDS[name]["type"] == "boolean":
            if not isinstance(value, bool):
                not_boolean = f"{name} must be true or false."
                raise ToolError(not_boolean)
            answers[name] = value
        else:
            form[name] = _figure(value, name) if name in PURCHASE_AMOUNTS else _text(value, name)

    # The form sends whether half is deducted, for a car, as one answer with whether anything is.
    deduct, car = purchases.DEDUCT.get(form.get("deduct", ""), (None, False))
    form["deduct"] = purchases.deduct_answer(answers.pop("deduct", deduct), car=answers.pop("car", car))

    return form | {name: "1" if answer else "" for name, answer in answers.items()}


def _save_purchase(purchase: Purchase, form: dict[str, str], arguments: dict, rate: decimal.Decimal | None) -> None:
    """Save a purchase as its form would send it, its VAT in PLN checked by `rate`, or refuse with what to
    enter in each field."""
    if purchase.from_ksef and (stated := PURCHASE_FIELDS.keys() & arguments.keys() - purchases.ANSWERS):
        _refuse_fields(dict.fromkeys(sorted(stated), "An invoice imported from KSeF states this."))

    fields, errors = purchases.submitted(purchase.seller, form, purchase, rate)
    # The VAT in PLN stored is of the VAT and the currency it was stored with. Of an imported purchase, neither changes.
    if not purchase.from_ksef:
        moved = (fields["vat_charged"], fields["currency"]) != (purchase.vat_charged, purchase.currency)
        in_pln = fields["supplier_country"] != POLAND or fields["currency"] == nbp.PLN
        if moved and not in_pln and "vat_charged_pln" not in arguments:
            errors.setdefault("vat_charged_pln", purchases.NO_VAT_IN_PLN)
            # The amounts are checked with the new one.
            errors.pop("amounts_confirmed", None)
    if errors:
        _refuse_fields(errors)

    purchases.store(purchase, fields)


def _refuse_fields(errors: dict[str, str]) -> NoReturn:
    """Refuse a form's fields, each with what to enter in it."""
    refused = "\n".join([*(f"{field}: {message}" for field, message in errors.items()), "Nothing was saved."])
    raise ToolError(refused)


# Deterministic order, because a client is entitled to cache the list and a model is shown it
# on every turn: the same set of tools listed the same way twice is what makes that worth doing.
# The application's own tools. `catalogue` has the add-ons' too.
TOOLS: tuple[Tool, ...] = (
    Tool(
        name="list_contracts",
        title="List contracts",
        group=Group.CONTRACTS,
        summary="Your contracts, with their dates, rates and caps.",
        description=(
            "Every contract on the account, with its two countries, its term, the unit its time "
            "is tracked and billed in (day or hour, or none where its time is not tracked, which then "
            "has no cap or rate), its cap in that unit (max_working_days a "
            "year, or max_hours_per_month; null for none), what a day or an hour of it is billed "
            "at, who it bills for and whether its invoices go through KSeF. Start here: the ids it "
            "returns are what the other contract tools take."
        ),
        schema=input_schema(),
        answer=list_contracts,
    ),
    Tool(
        name="get_contract_year",
        title="Day cap for a contract's year",
        group=Group.CONTRACTS,
        summary="A year's working days and days off against the contract's cap.",
        description=(
            "How a contract stands against its day cap, one entry per calendar year it runs "
            "through. Gives the weekdays in the term, the cap as pro-rated to that year, the "
            "days booked off, the effective working days, how far over or under the cap that "
            "leaves it, and how much of the time-off budget remains. A year the contract "
            "covers only part of carries only that part of the cap. For a contract with no cap, "
            "max_working_days, budget, budget_remaining and days_over_or_under are null. A "
            "contract tracked in hours, or not tracked, has no day cap and is refused."
        ),
        schema=input_schema({"contract_id": CONTRACT_ID, "year": YEAR}, required=["contract_id"]),
        answer=get_contract_year,
    ),
    Tool(
        name="get_monthly_summary",
        title="Working days month by month",
        group=Group.CONTRACTS,
        summary="The working days left after days off, or the hours logged, each month.",
        description=(
            "A contract's term broken into months. In days, each month has its weekdays, the "
            "days booked off in it and the net working days left; in hours, the hours logged in "
            "it, the monthly cap (null for none) and hours_over_or_under, the cap less the hours, "
            "negative once past it. This is what a month's invoice is built from. A contract whose "
            "time is not tracked is refused."
        ),
        schema=input_schema({"contract_id": CONTRACT_ID, "year": YEAR}, required=["contract_id"]),
        answer=get_monthly_summary,
    ),
    Tool(
        name="list_time_off",
        title="List booked time off",
        group=Group.CONTRACTS,
        summary="The days off booked on a contract.",
        description=(
            "The days booked off against a contract, with the hours on each and what they "
            "come to as a fraction of a working day, so half days are visible as halves. "
            "Optionally narrowed to a date range."
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "from_date": {"type": "string", "description": "Earliest day to include, as YYYY-MM-DD."},
                "to_date": {"type": "string", "description": "Latest day to include, as YYYY-MM-DD."},
            },
            required=["contract_id"],
        ),
        answer=list_time_off,
    ),
    Tool(
        name="list_logged_hours",
        title="List logged hours",
        group=Group.CONTRACTS,
        summary="The hours logged on a contract.",
        description=(
            "The hours logged on a contract tracked in hours, one entry per day with any, "
            "weekends included, in half hours, and their total. Optionally narrowed to a date "
            "range. A contract tracked in days logs no hours: its days off are list_time_off's."
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "from_date": {"type": "string", "description": "Earliest day to include, as YYYY-MM-DD."},
                "to_date": {"type": "string", "description": "Latest day to include, as YYYY-MM-DD."},
            },
            required=["contract_id"],
        ),
        answer=list_logged_hours,
    ),
    Tool(
        name="book_time_off",
        title="Book time off",
        group=Group.CONTRACTS,
        summary="Book whole or half days off.",
        description=(
            "Books days off on a contract tracked in days, each a whole day or, with half_day, a "
            "half day; a day already booked takes the length given. Only weekdays of the contract's "
            "term can be booked, and a contract tracked in hours is refused: its hours are "
            "log_hours'. One date refused leaves every date as it was. Answers with list_time_off "
            "from the first date given to the last."
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "dates": DATES,
                "half_day": {"type": "boolean", "description": "Book half days. Defaults to false, whole days."},
            },
            required=["contract_id", "dates"],
        ),
        answer=book_time_off,
        writes=True,
        destructive=True,
    ),
    Tool(
        name="remove_time_off",
        title="Remove booked time off",
        group=Group.CONTRACTS,
        summary="Remove booked days off.",
        description=(
            "Makes days booked off on a contract tracked in days working days again; a day not "
            "booked off is left as it is. Only weekdays of the contract's term are taken, and one "
            "date refused leaves every date as it was. Answers with list_time_off from the first "
            "date given to the last."
        ),
        schema=input_schema({"contract_id": CONTRACT_ID, "dates": DATES}, required=["contract_id", "dates"]),
        answer=remove_time_off,
        writes=True,
        destructive=True,
    ),
    Tool(
        name="log_hours",
        title="Log hours",
        group=Group.CONTRACTS,
        summary="Set or clear the hours worked on a day.",
        description=(
            "Sets the hours worked on days of a contract tracked in hours, weekends included, "
            "replacing what a day held. Hours are rounded to the nearest half hour, at least half "
            "an hour; zero clears the day. Only days of the contract's term are taken, and a "
            "contract tracked in days is refused: its days off are book_time_off's. One entry "
            "refused leaves every day as it was. Answers with list_logged_hours from the first "
            "date given to the last."
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "entries": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MOST_DAYS,
                    "description": "The days to set, one entry each.",
                    "items": input_schema(
                        {
                            "date": {"type": "string", "description": "The day, as YYYY-MM-DD."},
                            "hours": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": HOURS_IN_A_DAY,
                                "description": "The hours worked that day, 0 to clear it.",
                            },
                        },
                        required=["date", "hours"],
                    ),
                },
            },
            required=["contract_id", "entries"],
        ),
        answer=log_hours,
        writes=True,
        destructive=True,
    ),
    Tool(
        name="list_holidays",
        title="Compare the two holiday calendars",
        group=Group.CONTRACTS,
        summary="Both countries' public holidays during a contract.",
        description=(
            "Both countries' public holidays over a contract's term, one row per date either "
            "marks, saying which country marks it, whether both do, whether it falls on a "
            "weekend and whether it is already booked off. A date where is_overlap is true "
            "and is_weekend is false is one neither side expects to be worked. It still counts "
            "as a working day until it is booked off. Holidays of some regions only, and days "
            "that are not public holidays, are listed too and not told apart."
        ),
        schema=input_schema({"contract_id": CONTRACT_ID, "year": YEAR}, required=["contract_id"]),
        answer=list_holidays,
    ),
    Tool(
        name="list_invoices",
        title="List invoices",
        group=Group.INVOICES,
        summary="Your invoices, with their totals and whether each is paid.",
        description=(
            "Invoices on the account, newest first, optionally narrowed by contract, seller, "
            "the year their period ends in, or state (draft, sending, accepted, rejected, "
            "issued). Each gives its number, dates, period, currency, net total, VAT and gross total, PLN "
            "revenue where it has one, and whether it has been paid and delivered. " + INVOICE_VAT_FIELDS
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "seller_id": SELLER_ID,
                "year": YEAR,
                "state": {
                    "type": "string",
                    "enum": list(Invoice.State.values),
                    "description": "Only invoices in this state.",
                },
            }
        ),
        answer=list_invoices,
    ),
    Tool(
        name="get_invoice",
        title="Get one invoice",
        group=Group.INVOICES,
        summary="One invoice in full, with its lines, NBP rate, payment and corrections.",
        description=(
            "One invoice in full: both parties as they stood when it was drawn up, its lines, "
            "its PLN conversion with the NBP rate and table used, the exchange difference once "
            "it has been paid, any corrections issued against it, delivery attempts, payment "
            "reminders sent and its KSeF number. " + INVOICE_VAT_FIELDS + " total_after_corrections is what "
            "the buyer owes, with VAT. The difference of a correction, all revenue and payment_pln are without it."
        ),
        schema=input_schema({"invoice_id": INVOICE_ID}, required=["invoice_id"]),
        answer=get_invoice,
    ),
    Tool(
        name="create_invoice_draft",
        title="Create an invoice draft",
        group=Group.INVOICES,
        summary="Draft a month's invoice for a contract.",
        description=(
            "Draws up a month's invoice for a contract as a draft, as Create invoice in the app does: "
            "numbered next in the month's series, dated today, its first line the month's work as "
            "the calendar counts it at the contract's rate, and the rest carried over from the "
            "contract's last invoice, that line's description and the month named in each included. "
            "Where the contract's time is not tracked, every line is carried over whole. A contract's "
            "first invoice has one line without a description, which update_invoice_draft has to give "
            "before it can be issued. A month that already has a draft returns that draft. Refused "
            "for a contract with invoicing off, a Polish seller's contract with a private person, "
            "a month invoiced elsewhere before the seller's first month here, a month with 23% VAT of a "
            "contract at the 5.5% ryczałt rate, a month whose invoice to a buyer in Poland is already in the "
            "register unless confirmed, a month the contract was not running in, and a "
            "month with working days still to come: one can be invoiced from its last working day, "
            "or for an active VAT payer or a Polish taxpayer's buyer in the EU from the last day it bills. "
            "Answers with get_invoice for the draft and the url of its page, where it is checked and issued; "
            "nothing is issued or sent."
        ),
        schema=input_schema(
            {
                "contract_id": CONTRACT_ID,
                "year": {**YEAR, "description": "The year of the month."},
                "month": MONTH,
                "confirmed": {
                    "type": "boolean",
                    "description": "Whether to draft it though the month has an invoice to this buyer in the "
                    "register. Ask the user first.",
                },
            },
            required=["contract_id", "year", "month"],
        ),
        answer=create_invoice_draft,
        writes=True,
        idempotent=False,
        atomic=False,
    ),
    Tool(
        name="update_invoice_draft",
        title="Edit an invoice draft",
        group=Group.INVOICES,
        summary="Edit a draft, or an invoice KSeF rejected.",
        description=(
            "Changes the fields given on a draft, or on an invoice KSeF rejected, and saves it as "
            "Save on its form in the app does, the fields not given staying as they are. Saving "
            "dates it today, and moves the due date with it by its payment terms unless due_date "
            "is given; lines replaces every line. A correction is refused. A field the form would "
            "not take is answered with each such field and what to enter in it, a line's as "
            "line-N-description, line-N-quantity, line-N-unit or line-N-price counting from 1, and nothing "
            "saved. Answers with get_invoice for the draft and the url of its page, where it is "
            "issued."
        ),
        schema=input_schema(
            {
                "invoice_id": INVOICE_ID,
                "number": {"type": "string", "description": "The invoice number, unused by any other invoice."},
                "currency": {"type": "string", "description": "The ISO 4217 code, such as EUR."},
                "due_date": {"type": "string", "description": "The due date, as YYYY-MM-DD."},
                "vat_note": {
                    "type": "string",
                    "maxLength": MAX_DESCRIPTION_LENGTH,
                    "description": "The note printed on the invoice.",
                },
                "account_holder": {"type": "string", "description": "The bank account's holder."},
                "iban": {"type": "string", "description": "The IBAN paid into."},
                "bic": {"type": "string", "description": "The BIC or SWIFT code."},
                "payment_reference": {"type": "string", "description": "The reference the buyer pays with."},
                "lines": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": drafting.MAX_LINES,
                    "description": "Every line of the invoice, in order, replacing the ones it has.",
                    "items": input_schema(
                        {
                            "description": {"type": "string", "description": "What the line bills."},
                            "quantity": {
                                "type": ["number", "string"],
                                "description": "How many units, from 0, to 6 decimal places.",
                            },
                            "unit": {
                                "type": "string",
                                "enum": list(LineUnit.values),
                                "description": (
                                    "What the quantity counts. Left out, the contract's unit, or item where its "
                                    "time is not tracked."
                                ),
                            },
                            "price": {
                                "type": ["number", "string"],
                                "description": "The net price of one unit, from 0, to 2 decimal places.",
                            },
                        },
                        required=["description", "quantity", "price"],
                    ),
                },
            },
            required=["invoice_id"],
        ),
        answer=update_invoice_draft,
        writes=True,
        destructive=True,
        atomic=False,
    ),
    Tool(
        name="delete_invoice_draft",
        title="Delete an invoice draft",
        group=Group.INVOICES,
        summary="Delete a draft, or an invoice KSeF rejected.",
        description=(
            "Deletes a draft, or an invoice KSeF rejected, as Delete on its page in the app does. "
            "An invoice sent, issued or accepted is refused, and so is a correction. Answers with "
            "the id and number deleted."
        ),
        schema=input_schema({"invoice_id": INVOICE_ID}, required=["invoice_id"]),
        answer=delete_invoice_draft,
        writes=True,
        destructive=True,
    ),
    Tool(
        name="record_invoice_payment",
        title="Record an invoice's payment",
        group=Group.INVOICES,
        summary="Record the day an invoice was paid.",
        description=(
            "Records the day an issued invoice was paid, replacing a day recorded before, and "
            "converts the payment at NBP's rate for the working day before it, which gives the "
            "exchange difference. Only for an issued invoice whose revenue is counted in PLN, and "
            "not a correction: its invoice is paid. The day must be from the invoice's issue "
            "date or revenue date, whichever is earlier, to today. Answers with get_invoice."
        ),
        schema=input_schema(
            {"invoice_id": INVOICE_ID, "paid_on": {"type": "string", "description": "The day paid, as YYYY-MM-DD."}},
            required=["invoice_id", "paid_on"],
        ),
        answer=record_invoice_payment,
        writes=True,
        destructive=True,
        atomic=False,
    ),
    Tool(
        name="clear_invoice_payment",
        title="Clear an invoice's payment",
        group=Group.INVOICES,
        summary="Remove an invoice's recorded payment.",
        description=(
            "Takes the recorded payment off an issued invoice, with its conversion and exchange "
            "difference; an invoice with none recorded is left as it is. Refused as "
            "record_invoice_payment is. Answers with get_invoice."
        ),
        schema=input_schema({"invoice_id": INVOICE_ID}, required=["invoice_id"]),
        answer=clear_invoice_payment,
        writes=True,
        destructive=True,
    ),
    Tool(
        name="list_sellers",
        title="List sellers",
        group=Group.TAXES,
        summary="Your sellers, with their tax and ZUS details and what is missing.",
        description=(
            "Every taxpayer the account issues invoices as, with its PKD codes as CEIDG holds them, "
            "the reliefs elected, the contribution regime each month falls under and any job or pension "
            "that leaves only the health contribution due, where contributions "
            "and ryczalt are paid, and what each seller still needs before a register, a DRA file or "
            "a contribution can be worked out. The ids it returns are what the tax tools take."
        ),
        schema=input_schema(),
        answer=list_sellers,
    ),
    Tool(
        name="get_tax_year",
        title="A taxpayer's year of obligations",
        group=Group.TAXES,
        summary="A year's przychód, ryczałt and składki, month by month.",
        description=(
            "What a Polish seller owes across one year: each month's revenue, the "
            "contributions deducted from it, the ryczalt on what is left, the ZUS "
            "contributions with the health band they fall in, the day both fall due, what "
            "has been recorded as paid and the day the month's ZUS DRA was recorded as filed. "
            "Then the year itself - its revenue, the balance the return settles, and the "
            "annual health settlement due the following May. Check revenue_complete: where it "
            "is false, missing_revenue names issued invoices the register is short a row for, their "
            "revenue or the exchange difference on their payment, and every figure here is without it. "
            "A price cut agreed after the invoice (a correction for a later event) that is larger than "
            "its month's revenue is taken off the months after it, so a month's taxable can be less than "
            "revenue minus deducted. What December leaves of it, the return takes off. "
            "In a year at several ryczalt rates (mixed_rates), what is deducted is split between the rates by "
            "their revenue, each rate's base is rounded on its own, and a correction comes off its own "
            "invoice's rate alone, so a month's taxable can also be more than revenue minus deducted. "
            "A month before the seller's "
            "first_month was handled elsewhere (handled_elsewhere) and owes nothing here, and a "
            "year before it has no months and no dates. Such a month's health is the one its DRA "
            "declared, or the one its band gives where it was left unpaid with no DRA figure entered, "
            "and its payments are what was paid. A month whose DRA is recorded as filed "
            "takes its health from that DRA (health_declared) too; where health_worked_out differs, "
            "the band moved after filing and a corrected DRA may be due, by 30 June of the next year "
            "or the next working day after it. health_settled is the year at settled_bracket, the band of "
            "its final revenue, which is below bracket where the year fell back under a threshold it "
            "crossed. health_monthly and health_provision are "
            "null while such a DRA's figure is not entered, or while the year's health bases are "
            "not, and health_unknown_because says which. " + SETTLED_IN_RETURN
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=get_tax_year,
    ),
    Tool(
        name="get_month",
        title="One month's obligations",
        group=Group.TAXES,
        summary="One month's ryczałt, składki, VAT-UE and VAT, with the accounts to pay to.",
        description=(
            "A single month of a taxpayer's year, with the ZUS contributions broken into the "
            "components that make them up, each against the rate that charged it, and the "
            "accounts both transfers go to. taxable is revenue less deducted, less what an earlier "
            "month left of a price cut larger than its revenue. Also where the month's VAT-UE stands: its due date, "
            "when it was filed, and whether the month changed since and needs a VAT-UEK. "
            + VAT_FIELDS
            + " "
            + SETTLED_IN_RETURN
            + " Pay to_transfer, not amount: it is lower by credited, what an earlier month overpaid for zasilek "
            "chorobowy, which ZUS counts towards this one."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR, "month": MONTH}, required=["seller_id", "month"]),
        answer=get_month,
    ),
    Tool(
        name="get_register",
        title="The revenue register for a year",
        group=Group.TAXES,
        summary="A year of the ewidencja przychodów, and revenue in it that may be counted twice.",
        description=(
            "A year of the ewidencja przychodow: one entry per thing that gave rise to "
            "revenue, in the order it arose, which is what JPK_EWP is produced from. An invoice at "
            "several rates has an entry per rate, all with the same position. Invoices "
            "and corrections, exchange differences on payment, and the entries kept elsewhere before the seller's "
            "first_month, typed in by the user (kind earlier, or difference with no invoice_id). "
            "Also names any issued invoice the register is short a row "
            "for (missing_rows), its revenue or the exchange difference on its payment, which the "
            "year is without until it is dealt with. counted_twice names each entry typed in or uploaded "
            "that may count revenue of its month again, as the Register tab in the app does. Its repeats are "
            "the same invoice under its number written another way (FV 3/2026 and FV/03/2026), one to an "
            "item, or, for a month's total, the month's other documents in one item with what they come to. "
            "These are only possible duplicates: tell the user which entry may repeat which, and to check them "
            "against the documents. The user deletes any that does repeat the revenue of others on the Register "
            "tab, as no tool does. If none does, nothing needs doing and it stays listed. An invoice in "
            "missing_rows for its revenue is not compared. Opening the Register tab fills in what it can, which "
            "may change counted_twice."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=get_register,
    ),
    Tool(
        name="list_deadlines",
        title="What falls due, and when",
        group=Group.TAXES,
        summary="A year's payment and filing dates, and what is done.",
        description=(
            "The dates a taxpayer's year carries and what became of each: PIT-28 and JPK_EWP "
            "by 30 April (a filed PIT-28 whose year changed since is open again as its correction, due "
            "now, with an amount of how much its balance rises or, negative, falls, a refund being a "
            "negative balance), the annual health settlement by 20 May, the wakacje skladkowe "
            "application where one can still be made, the ZUS ZWUA and the ZUA or ZZA a change of "
            "contribution regime asks for, the day each month's two transfers and its ZUS DRA "
            "fall due, and for a month with services to EU businesses the day its VAT-UE is due "
            "(the 25th of the next month), when it was filed, and whether a VAT-UEK is needed. " + VAT_FIELDS + " "
            "Dates are already moved off Saturdays and days off work. Nothing before the "
            "seller's first_month is due here."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=list_deadlines,
    ),
    Tool(
        name="list_filings",
        title="List filings and returns",
        group=Group.TAXES,
        summary="Your JPK_EWP, PIT-28, VAT-UE and JPK_V7M, and whether each is filed.",
        description=(
            "The JPK_EWP files produced for a taxpayer and the PIT-28, VAT-UE and JPK_V7M, each with its state "
            "(produced, sending, filed or rejected), its purpose (first, or correction of what was "
            "filed), whether it reached the Ministry's gateway, whether a UPO came back and the "
            "gateway's refusal if it was refused. A JPK_EWP states what the year came to; a PIT-28 "
            "produced here states revenue, ryczalt due and the balance (to pay, or negative where "
            "overpaid). A PIT-28 recorded as filed elsewhere states none of them and no purpose. "
            "may_have_arrived is true for a PIT-28 or a VAT-UE a send may have delivered without an "
            "answer coming back: sending it again gets its UPO. A VAT-UE is "
            "for a month, its purpose first for a VAT-UE and correction for a VAT-UEK; its rows "
            "are the month's buyers by country and VAT number with their totals in whole zloty, "
            "as they stood after it, and are null for a return filed elsewhere after which the "
            "month is no longer tracked. A JPK_V7M (vat_returns, of an active VAT payer) is for a "
            "month, with the month's VAT in whole zloty as it stood after the file: output_vat due, "
            "input_vat deducted, carried_in from the month before included, to_pay, refund asked back "
            "to the bank account, and carried_over to the next month. output_vat, input_vat and purpose "
            "are null for one filed elsewhere."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=list_filings,
    ),
    Tool(
        name="list_payments",
        title="List payments made",
        group=Group.TAXES,
        summary="The ryczałt, ZUS and VAT payments you recorded.",
        description=(
            "The transfers recorded against a taxpayer: ZUS contributions split into the social "
            "insurances, FP and FS together, and health, ryczalt payments against the months they cover or, "
            "for what a filed PIT-28 left to pay, the year they settle (settles_year), an active "
            "VAT payer's VAT payments against the months they cover (vat), any wakacje skladkowe month "
            "ZUS has granted, and the months with days on zasilek chorobowy (sick_leaves). Where a month was "
            "paid before those days lowered it, ZUS counts the overpayment towards the next contributions. They "
            "are listed as transferred, without credited_social and credited_funds, which it covered of them; "
            "credited_health is how much of their health was the overpaid month's. A contribution with month_only "
            "true was recorded by the month it was paid in alone, and its paid_on is the first of that month."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=list_payments,
    ),
    Tool(
        name="record_tax_payment",
        title="Record a ryczalt, ZUS or VAT payment",
        group=Group.TAXES,
        summary="Record a month's ryczałt, ZUS or VAT payment.",
        description=(
            "Records a month's ryczalt or ZUS transfer as paid on the day given, as Record payment on "
            "the month's page in the app does. It is recorded at the figure get_month states for it. "
            "Give amount, what was paid, only for a month before the seller's first_month "
            "(handled_elsewhere). The day must be from the first of the month to today, or, for the ryczalt of a "
            "year whose PIT-28 is filed, to the day it was filed or the month's due_on, the later: the PIT-28 "
            "payment covers what was unpaid then, and is recorded in the app. Refused for a "
            "transfer already recorded, one with no figure, an amount where none is asked for, and the "
            "ryczalt of a month before the first_month while the joining wizard's Ryczalt paid takes it. "
            "Recording the ryczalt of a month before the first_month clears a total entered in Ryczalt "
            "paid before; once the joining wizard offers that step again, the user checks and enters the "
            "total for the months it then lists, which no longer include this one. "
            "Answers with get_month, and ryczalt_paid_total_cleared, true where it cleared that total. "
            "The VAT of an active VAT payer (kind vat) is recorded at what is left to pay of it, which after "
            "a correction is the difference, or at the amount given where another was paid, as before a "
            "correction. It is refused while its amount is not known yet, and where the month already has a "
            "payment of the same day and amount given: a second one like it is recorded in the app."
        ),
        schema=input_schema(
            {
                "seller_id": SELLER_ID,
                "year": {**YEAR, "description": "The year of the month."},
                "month": MONTH,
                "kind": TRANSFER_KIND,
                "paid_on": {"type": "string", "description": "The day paid, as YYYY-MM-DD."},
                "amount": {
                    "type": ["number", "string"],
                    "description": "The amount paid in PLN, to 2 decimal places, only where asked for or for VAT.",
                },
            },
            required=["seller_id", "year", "month", "kind", "paid_on"],
        ),
        answer=record_tax_payment,
        writes=True,
        destructive=True,
        atomic=False,
    ),
    Tool(
        name="remove_tax_payment",
        title="Remove a ryczalt, ZUS or VAT payment",
        group=Group.TAXES,
        summary="Remove a month's ryczałt, ZUS or VAT payment.",
        description=(
            "Takes a month's ryczalt, ZUS or VAT transfer off as paid, as Mark as unpaid on the month's page "
            "in the app does: every payment of that kind recorded against the month is deleted, and the "
            "month owes it again. A month with none recorded is left as it is. Removing the ryczalt of a "
            "month before the seller's first_month clears the total entered in the joining wizard's "
            "Ryczalt paid; once the wizard offers that step again, the user checks and enters the total for "
            "the months it then lists, which include this one again. Answers with get_month, and "
            "ryczalt_paid_total_cleared, true where it cleared that total."
        ),
        schema=input_schema(
            {
                "seller_id": SELLER_ID,
                "year": {**YEAR, "description": "The year of the month."},
                "month": MONTH,
                "kind": TRANSFER_KIND,
            },
            required=["seller_id", "year", "month", "kind"],
        ),
        answer=remove_tax_payment,
        writes=True,
        destructive=True,
        atomic=False,
    ),
    Tool(
        name="list_purchases",
        title="List purchases",
        group=Group.TAXES,
        summary="A year's purchases, with their VAT.",
        description=(
            "What an active VAT payer bought, by the year of vat_month, the first of the month whose JPK_V7M "
            "states it. tax_point is paid_on where that is before service_end, service_end otherwise. "
            "For services from a supplier outside Poland the seller accounts for the Polish VAT itself: "
            "amount_pln is the amount at NBP's rate for the last working day before tax_point, vat is 23% of it, "
            "and with deduct true the same VAT is deducted in the same month. A supplier in Poland charges the "
            "VAT: net, vat_charged and vat_charged_pln are what the invoice states, net_pln is net at NBP's rate, or "
            "at the invoice's own, which has no rate_table, vat is null, and with deduct true vat_charged_pln is "
            "deducted in vat_month. That is the later of the "
            "months of tax_point and received_on, received_on's alone for a correction that lowers the VAT, or "
            "deducted_in where the user chose one. With car true half the VAT is deducted. fixed_asset is stated "
            "apart in the JPK_V7M. Negative amounts are a supplier's correction. The amounts in PLN are null until "
            "NBP's rate is known: once tax_point has come, the user opens the year's Purchases tab in the app to "
            "convert the amount. payment_date_missing is true where paid_on is null and paying before service_end "
            "may move the purchase to an earlier month. deduct is null until the user answers it. from_ksef is true "
            "for one imported from KSeF, of which only deduct, car, fixed_asset, service_end, paid_on and "
            "deducted_in change, and corrects_id is the purchase such a correction corrects, deducted as that one "
            "is, null until it is here. Where that one's service_end is its invoice_date, a correction raising the VAT "
            "needs its own deduct and service_end, and keeps them when that one's change. stated_service_end is what "
            "an imported invoice states as service_end. corrects_date (its issue date), corrects_number and "
            "corrects_ksef_number are what the correction names it by. pdf is the name of the invoice's PDF kept "
            "with it, or null. "
            "Refused for a seller whose vat_registered_from is null."
        ),
        schema=input_schema({"seller_id": SELLER_ID, "year": YEAR}, required=["seller_id"]),
        answer=list_purchases,
    ),
    Tool(
        name="create_purchase",
        title="Add a purchase",
        group=Group.TAXES,
        summary="Add a purchase.",
        description=(
            "Adds an active VAT payer's purchase, of services from a supplier outside Poland or of anything "
            "from one in Poland, as Add purchase in the app does. Ask the user whether the purchase is used for "
            "the business alone, or for a car also used privately, before giving deduct and car, and when it was "
            "paid where service_end is after invoice_date. The VAT on hotels and restaurants in Poland can't be "
            "deducted. A supplier in the EU must have a VAT number. From Poland, net and vat_charged are required, "
            "and a supplier's correction is a purchase with the differences, negative where it lowers the "
            "invoice. An invoice from Poland without VAT, a negative amount from abroad, and a purchase taxed "
            "before the seller's vat_registered_from or first_month are refused. Amounts refused under "
            "amounts_confirmed can be right: ask the user to compare them with the invoice. Each field "
            "refused is answered with what to enter in it, and nothing saved. "
            "Calling it twice adds two. Answers with the purchase as list_purchases states it, and in "
            "same_invoice_ids the seller's other purchases with the same supplier and invoice number: tell "
            "the user, as it may be a duplicate. filed_months_changed has the first day of each month whose JPK_V7M "
            "is filed and now needs a correction: tell the user. Its PDF is added in the app."
        ),
        schema=input_schema({"seller_id": SELLER_ID, **PURCHASE_FIELDS}, required=["seller_id", *PURCHASE_REQUIRED]),
        answer=create_purchase,
        writes=True,
        idempotent=False,
        atomic=False,
    ),
    Tool(
        name="update_purchase",
        title="Edit a purchase",
        group=Group.TAXES,
        summary="Edit a purchase.",
        description=(
            "Changes the fields given on a purchase list_purchases lists, as Save on its form in the app "
            "does, the fields not given staying as they are. An empty string clears an optional field. A "
            "change to the amount, the net, the currency or the tax point converts it to PLN again, but never the "
            "VAT: give vat_charged_pln with a new vat_charged or currency, unless the currency is PLN. Refused as "
            "create_purchase is, with nothing saved. Answers as create_purchase does: same_invoice_ids lists "
            "every match, those the user knows of already included."
        ),
        schema=input_schema({"purchase_id": PURCHASE_ID, **PURCHASE_FIELDS}, required=["purchase_id"]),
        answer=update_purchase,
        writes=True,
        destructive=True,
        atomic=False,
    ),
    Tool(
        name="delete_purchase",
        title="Delete a purchase",
        group=Group.TAXES,
        summary="Delete a purchase.",
        description=(
            "Deletes a purchase with its PDF, as Delete purchase on its form in the app does. Answers with "
            "the id and invoice number deleted, and filed_months_changed as create_purchase does. Refused where "
            "from_ksef is true."
        ),
        schema=input_schema({"purchase_id": PURCHASE_ID}, required=["purchase_id"]),
        answer=delete_purchase,
        writes=True,
        destructive=True,
    ),
)


def catalogue() -> tuple[Tool, ...]:
    """Every tool this instance offers: its own, then its add-ons'. The description of list_deadlines
    says what the add-ons put in its answer."""
    installed = addons.installed()
    added = "".join(f" {addon.year_deadlines_described}" for addon in installed if addon.year_deadlines_described)
    own = [
        dataclasses.replace(tool, description=tool.description + added) if tool.name == "list_deadlines" else tool
        for tool in TOOLS
    ]

    return (*own, *(tool for addon in installed for tool in addon.tools()))


def find(name: object) -> Tool | None:
    """The tool by that name, or nothing where the catalogue holds none."""
    return next((tool for tool in catalogue() if tool.name == name), None)
