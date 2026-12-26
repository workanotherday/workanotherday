"""The revenue register's entries kept elsewhere: before the first month in Work Another Day, and
the invoices issued outside it since.

A taxpayer who joins mid-year brings the entries of the months before the first month over as
the records they are (`RegisterEntry`), so the year's register is one register again: the health
band, each month's ryczałt, the PIT-28, the settlement and the JPK_EWP read them as they read the
invoices issued here (`wad.ewidencja.register`). An invoice issued elsewhere from
the first month on, such as one to a private person, which no invoice here can be, is typed into
the Register tab's form, dated in the month it is for (`typed_in`).

What may be entered follows from what the other tool kept. A document is dated in the first
month's year, from the day the business started where that is later, and before the first month:
from then on the invoices are issued here. An FX difference on an earlier invoice paid later is
entered when the money lands, which can be after the first month, so it is dated up to today.

They come in three ways: typed into a form, read off the JPK_EWP(4) the other tool produced
(`upload`), or read off the invoices KSeF holds (`import_from_ksef`). An upload and an import each
take what is dated before the first month and replace what the last one of their kind brought in.
The other tool's register comes first: an invoice in KSeF it already holds is left out of an
import, and an upload replaces what an import brought in of the same invoices, keeping the payment
recorded on it.
"""

from __future__ import annotations

import calendar
import collections
import dataclasses
import datetime
import decimal
import re
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from lxml import etree

from wad import figures, jpk, nbp, schema, turns
from wad.calendar_utils import today_in_poland
from wad.countries import COUNTRY_NAMES
from wad.currencies import CURRENCY_CODES
from wad.ewidencja import NOTE_LENGTH, RATE_OVER_LIMIT, cut
from wad.jpk import NAMESPACE, RATES
from wad.ksef import reading
from wad.models import RISING_RATE, RYCZALT_RATE, Invoice, RegisterEntry, RyczaltRate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from django.db.models import QuerySet
    from django.http import QueryDict

    from wad.models import Contract, Seller

# JPK_EWP's TNumerKSeF: the seller's NIP, the day it was issued, and KSeF's own part.
KSEF_NUMBER = re.compile(
    r"([1-9]((\d[1-9])|([1-9]\d))\d{7}|M\d{9}|[A-Z]{3}\d{7})-(20[2-9][0-9]|2[1-9][0-9]{2}|[3-9][0-9]{3})"
    r"(0[1-9]|1[0-2])(0[1-9]|[1-2][0-9]|3[0-1])-(?P<first>[0-9A-F]{6})-?(?P<second>[0-9A-F]{6})-([0-9A-F]{2})",
    re.ASCII,
)


def ksef_number_as_issued(number: str) -> str:
    """A KSeF number as KSeF issues it, which JPK_EWP also takes with a hyphen between the two
    halves of KSeF's own part: without that hyphen, so one invoice's number is spelt one way.
    Anything other than a KSeF number is returned as it is."""
    match = KSEF_NUMBER.fullmatch(number)
    if match is None:
        return number

    return number[: match.end("first")] + number[match.start("second") :]


# The longest K_4 and K_7 the schema takes: TZnakowyJPK and TNrIdentyfikacjiPodatkowej.
DOCUMENT_LENGTH = 256
TAX_ID_LENGTH = 50

# K_8 is a TKwotowy of 18 digits, the column 14.
LARGEST_AMOUNT = decimal.Decimal("999999999999.99")

# The most entries a seller's year may hold. The register shows the year on one page, so a year of
# any number of them would take any time and memory to show.
MOST_ENTRIES = 5000

# How long before the first day an earlier entry may be dated the import from KSeF reads, for an
# invoice issued in advance: January's, issued in December. An invoice may be issued from the 60th
# day before the service is done (art. 106i ust. 7 of the VAT act), or earlier still where it states
# the period it bills (ust. 8), which is rare enough to be entered by hand.
IN_ADVANCE = datetime.timedelta(days=60)

# The rates the form offers, highest first: those the register's file takes, and the 8.5% that rises,
# which the file states as any other 8.5%.
ENTRY_RATES = tuple(sorted([*map(RyczaltRate, RATES), RISING_RATE], reverse=True))

# What a form's rate ends in where it is the one that rises.
RISING = "-rising"


def joined_late(seller: Seller) -> bool:
    """Whether the seller's first month in Work Another Day is after the month its business
    started, so a register was kept elsewhere before it."""
    return earliest(seller) is not None


def earliest(seller: Seller) -> datetime.date | None:
    """The first day an entry may be dated: 1 January of the first month's year, or the day the
    business started where that is later. Nothing for a seller whose first month is the month
    its business started, which kept no register elsewhere."""
    return _opens(seller.business_started_on, seller.taxes_from)


def _opens(started: datetime.date | None, first: datetime.date | None) -> datetime.date | None:
    """`earliest` for a business started on `started` whose first month is `first`."""
    if started is None or first is None or first <= started.replace(day=1):
        return None

    return max(datetime.date(first.year, 1, 1), started)


def takes_documents(seller: Seller) -> bool:
    """Whether a document can be entered at all: not where the first month is January, which
    leaves only an FX difference on an invoice of the year before paid since."""
    first = seller.taxes_from

    return first is not None and ran_before(seller, first.year)


@dataclasses.dataclass(frozen=True)
class Stranding:
    """Why a start date and a first month the seller form was sent are refused (`stranding`), and
    whether the start date is at fault rather than the first month."""

    message: str
    of_start: bool


def stranding(seller: Seller, *, started: datetime.date | None, first: datetime.date) -> Stranding | None:
    """Why a start date and a first month the seller form was sent are refused, or nothing: they
    would leave an entry the seller holds dated outside what the form takes. That is, in the order
    named, one dated before the business started, one with its revenue before the first day an
    earlier entry may be dated, or an earlier document from the first month on, which an invoice
    issued here would then repeat. An invoice issued elsewhere in a month kept here
    (`RegisterEntry.issued_elsewhere`) stays one wherever the first month moves."""
    held = seller.register_entries.all()
    if started is not None:
        count = held.filter(Q(entered_on__lt=started) | Q(revenue_date__lt=started)).count()
        if count:
            return Stranding(_dated_before(count, started), of_start=True)

    # The first day an earlier entry may be dated, or nothing where no month before the first month
    # was kept elsewhere: every earlier entry left is then dated from the first month on. With no
    # start date, none was kept elsewhere, and an entry before the first month is named as that.
    opens = _opens(started, first)
    cutoff = opens if started is not None else first
    if cutoff is not None:
        count = held.filter(revenue_date__lt=cutoff).count()
        if count:
            return Stranding(_dated_before(count, cutoff), of_start=False)

    late = held.exclude(issued_elsewhere=True, revenue_date__gte=first)
    if opens is not None:
        late = late.filter(kind=RegisterEntry.Kind.DOCUMENT, revenue_date__gte=first)

    count = late.count()
    if count:
        return Stranding(
            f"{_added(count)} dated {first:%B %Y} or later. Choose a later month or delete {_them(count)}.",
            of_start=False,
        )

    return None


def _added(count: int) -> str:
    """How a refusal opens on `count` entries the seller added."""
    return "1 entry you added is" if count == 1 else f"{count} entries you added are"


def _them(count: int) -> str:
    """How a refusal names `count` entries again."""
    return "it" if count == 1 else "them"


def _dated_before(count: int, day: datetime.date) -> str:
    """The refusal for `count` entries the seller added dated before `day`."""
    return f"{_added(count)} dated before {day.day} {day:%B %Y}. Change or delete {_them(count)} first."


def offered_in(seller: Seller, year: int) -> bool:
    """Whether the register of `year` offers to bring the months before the first month over: the
    year of the first month in Work Another Day, for a business that ran before it."""
    first = seller.taxes_from

    return joined_late(seller) and first is not None and first.year == year


def typed_in(seller: Seller, year: int) -> bool:
    """Whether the register of `year` offers to add an entry: any year from the first month's on.
    The form takes an invoice issued elsewhere in a month kept here, and for a business that ran
    before the first month, a document of the months before it and an FX difference on one paid
    later, whichever year it falls in."""
    first = seller.taxes_from

    return first is not None and first.year <= year


def ran_before(seller: Seller, year: int) -> bool:
    """Whether the business ran in `year` before the seller's first month in Work Another Day,
    so the year's register holds months kept elsewhere."""
    first = seller.taxes_from
    opens = earliest(seller)

    return opens is not None and first is not None and first.year == year and opens < first


@dataclasses.dataclass(frozen=True)
class Conversion:
    """NBP's rates a document the form sent in another currency is converted at, asked before the
    entry is checked under the write lock (`conversion`): for the date of the przychód, and for the
    day it was paid where the form sent one. What to enter in a field NBP had no rate for is under
    the field's id. Empty for an amount in PLN, or a form whose currency or dates are no dates."""

    rate: nbp.Rate | None = None
    payment: nbp.Rate | None = None
    refusals: dict[str, str] = dataclasses.field(default_factory=dict)


NBP_UNREACHABLE = "NBP's exchange rate could not be fetched. Try again later."


def conversion(seller: Seller, post_data: QueryDict, entry: RegisterEntry | None, *, kept_here: bool) -> Conversion:
    """NBP's rates for the working day before the date of the przychód the form sent (art. 11a
    ust. 1 PIT) and before the day it was paid (art. 24c ust. 4 PIT), for an amount in another
    currency, as an invoice issued here is converted. `entry` is the one being changed, whose
    currency is taken even where the list does not hold it, as an imported entry's may not. A date
    the form is refused for (`submitted`, with the same `kept_here`) is not asked about, nor is an
    uploaded row keeping the amount filed (`_keeps_filed_amount`)."""
    currency = _currency(post_data)
    revenue_date = _sent_date(post_data, "revenue_date")
    if (
        _keeps_filed_amount(post_data, entry)
        or not currency
        or (currency not in CURRENCY_CODES and currency != getattr(entry, "currency", None))
        or revenue_date is None
        or _revenue_date_refusal(seller, RegisterEntry.Kind.DOCUMENT, revenue_date, kept_here=kept_here)
    ):
        return Conversion()

    refusals = {}
    rate = None
    try:
        rate = nbp.rate_before(currency, revenue_date)
    except nbp.DateNotArrivedError:
        refusals["revenue_date"] = "Enter today or earlier."
    except nbp.RateUnavailableError:
        refusals["amount"] = NBP_UNREACHABLE

    # A day outside the payment's bounds is refused with them (`payment_refusal`).
    payment = None
    paid_on = _sent_date(post_data, "paid_on")
    entered_on = _sent_date(post_data, "entered_on") or revenue_date
    if (
        paid_on is not None
        and not _entered_on_refusal(seller, entered_on)
        and min(entered_on, revenue_date) <= paid_on <= today_in_poland()
    ):
        try:
            payment = nbp.rate_before(currency, paid_on)
        except nbp.RateUnavailableError as error:
            refusals["paid_on"] = _no_payment_rate(error)

    return Conversion(rate=rate, payment=payment, refusals=refusals)


def _no_payment_rate(error: nbp.RateUnavailableError) -> str:
    """What to say of a payment's day NBP gave no rate for: whether asking again later can help."""
    if isinstance(error, nbp.NoTablePublishedError):
        return "NBP has no exchange rate for this date."

    return NBP_UNREACHABLE


def _sent_date(post_data: QueryDict, field: str) -> datetime.date | None:
    """A date the form sent, or nothing where it sent none or no date."""
    try:
        return datetime.date.fromisoformat(str(post_data.get(field, "")).strip())
    except ValueError:
        return None


def _currency(post_data: QueryDict) -> str:
    """The currency the form sent, blank for PLN, which needs no rate."""
    currency = str(post_data.get("currency", "")).strip().upper()

    return "" if currency == nbp.PLN else currency


def submitted(
    seller: Seller,
    post_data: QueryDict,
    entry: RegisterEntry | None,
    converted: Conversion,
    *,
    kept_here: bool,
) -> tuple[dict[str, object], dict[str, str]]:
    """An entry's columns as the form sent them, and what to enter in each field refused, in the
    order the fields stand on the form. `entry` is the one being changed, whose country is kept
    even where the form's list does not hold it, as an uploaded entry's may not. Where `kept_here`,
    as on the Register tab, a document may be dated in a month kept here, issued elsewhere; Joining
    mid-year's Earlier revenue takes only the months before the first month.

    An amount in another currency is converted at the rate `converted` holds (`conversion`). A
    payment recorded on `entry` holds its currency, and the day it was entered or that of the
    przychód to the day it was paid at the latest. A new entry may come with the day it was paid
    (`_payment`).
    """
    errors: dict[str, str] = {}
    difference = post_data.get("difference") or not (kept_here or takes_documents(seller))
    kind = RegisterEntry.Kind.DIFFERENCE if difference else RegisterEntry.Kind.DOCUMENT
    document = " ".join(str(post_data.get("document", "")).split())
    ksef_number = ksef_number_as_issued(str(post_data.get("ksef_number", "")).strip().upper())
    invoices = _difference_invoices(seller, getattr(entry, "pk", None), document, ksef_number)

    revenue_date = submitted_date(post_data, "revenue_date", errors, "Enter the date of the przychód.")
    if revenue_date is not None:
        refusal = (
            _revenue_date_refusal(seller, kind, revenue_date, kept_here=kept_here)
            or _before_invoice_refusal(kind, invoices, revenue_date)
            or _full_year_refusal(seller, entry, revenue_date.year)
        )
        if refusal:
            errors["revenue_date"] = refusal

    # Left blank, an entry is entered on the day its revenue arose, as an FX difference is.
    entered_on = revenue_date
    if str(post_data.get("entered_on", "")).strip():
        entered_on = submitted_date(post_data, "entered_on", errors, "")
        refusal = _entered_on_refusal(seller, entered_on) if entered_on is not None else ""
        if refusal:
            errors["entered_on"] = refusal

    if (
        not errors
        and entry is not None
        and entry.paid_on is not None
        and entered_on is not None
        and revenue_date is not None
        and min(entered_on, revenue_date) > entry.paid_on
    ):
        # Paid before its revenue arose, it was the day it was entered that allowed the payment.
        field = "entered_on" if entry.revenue_date > entry.paid_on else "revenue_date"
        errors[field] = f"Enter the payment date, {entry.paid_on.day} {entry.paid_on:%B %Y}, or earlier."

    if not document:
        errors["document"] = (
            "Enter the invoice number." if kind == RegisterEntry.Kind.DIFFERENCE else "Enter the document number."
        )
    elif refusal := _text_refusal(document, DOCUMENT_LENGTH):
        errors["document"] = refusal
    elif seller.invoices.filter(number=document, state__in=Invoice.ISSUED_STATES).exists():
        # Its entries are in the register already: the invoice's own, and its FX difference once
        # its payment is recorded on it.
        errors["document"] = (
            f"Invoice {document} is issued here. Record its payment on it."
            if kind == RegisterEntry.Kind.DIFFERENCE
            else f"Invoice {document} is issued here, so it is in the register already."
        )
    elif kind == RegisterEntry.Kind.DIFFERENCE and (paid := invoices.filter(paid_on__isnull=False).first()):
        # Its FX difference is worked out from the payment recorded on its entry. One with no
        # payment recorded, such as an invoice corrected later, takes its difference typed in.
        errors["document"] = (
            f"Invoice {paid.document} has a payment date, so its FX difference is in the register already."
        )
    elif (
        kind == RegisterEntry.Kind.DOCUMENT
        and entry is not None
        and entry.paid_on is not None
        and typed_differences(seller, document).exists()
    ):
        # Its payment gives it an FX difference, which one typed in would count twice.
        errors["document"] = f"Invoice {document} already has an FX difference entry. Delete it first."

    if ksef_number and not KSEF_NUMBER.fullmatch(ksef_number):
        errors["ksef_number"] = "Enter a valid KSeF number."

    # Kept once set, as the first month may since have moved past it (`stranding`).
    issued_elsewhere = kind == RegisterEntry.Kind.DOCUMENT and (
        (entry is not None and entry.issued_elsewhere)
        or (
            kept_here
            and revenue_date is not None
            and seller.taxes_from is not None
            and revenue_date >= seller.taxes_from
        )
    )
    buyer_country, buyer_tax_id = _buyer(post_data, entry, errors, issued_elsewhere=issued_elsewhere)

    amount, currency_amount, converted_at = _amounts(post_data, kind, entry, converted, errors)

    rate = chosen_rate(post_data.get("rate"))
    if rate is None:
        errors["rate"] = "Choose a rate."

    note = " ".join(str(post_data.get("note", "")).split())
    if refusal := _text_refusal(note, NOTE_LENGTH):
        errors["note"] = refusal

    if rate and not errors and not str(post_data.get("entered_on", "")).strip():
        # Its VAT may be due in the month it was issued in (`vat.months`), which nothing else here states.
        sent = RegisterEntry(
            seller=seller,
            kind=kind,
            rate=rate.rate,
            buyer_country=buyer_country,
            buyer_tax_id=buyer_tax_id,
            revenue_date=revenue_date,
        )
        if sent.needs_issue_date:
            errors["entered_on"] = "Enter the invoice's issue date."

    fields = {
        "kind": kind,
        "issued_elsewhere": issued_elsewhere,
        "entered_on": entered_on,
        "revenue_date": revenue_date,
        "document": document,
        "ksef_number": ksef_number,
        "buyer_country": buyer_country,
        "buyer_tax_id": buyer_tax_id,
        "amount": amount,
        "rate": rate.rate if rate else None,
        "rate_rises": rate is not None and rate.rises,
        "note": note,
        "currency": _currency(post_data) if currency_amount is not None else "",
        "currency_amount": currency_amount,
        "revenue_rate": converted_at.mid if converted_at else None,
        "revenue_rate_date": converted_at.effective_date if converted_at else None,
    }
    if entry is None:
        fields |= _payment(seller, post_data, fields, converted, errors)

    return fields, errors or _entered_refusal(RegisterEntry(seller=seller, **fields), entry)


def _buyer(
    post_data: QueryDict, entry: RegisterEntry | None, errors: dict[str, str], *, issued_elsewhere: bool
) -> tuple[str, str]:
    """The buyer's country and tax number the form sent. A country an entry holds already is kept,
    whatever it is. What to enter in a field refused goes into `errors`."""
    buyer_country = str(post_data.get("buyer_country", "")).strip().upper()
    if buyer_country and buyer_country not in COUNTRY_NAMES and (entry is None or buyer_country != entry.buyer_country):
        errors["buyer_country"] = "Choose a country."

    buyer_tax_id = " ".join(str(post_data.get("buyer_tax_id", "")).split())
    if refusal := _text_refusal(buyer_tax_id, TAX_ID_LENGTH):
        errors["buyer_tax_id"] = refusal

    if issued_elsewhere and buyer_tax_id and not buyer_country:
        # It says whether the invoice belongs in the month's VAT-UE (`vatue.month`).
        errors["buyer_country"] = "Choose the buyer's country."

    return buyer_country, buyer_tax_id


def _text_refusal(text: str, longest: int) -> str:
    """What to enter instead of a text JPK_EWP cannot state, or nothing where it can."""
    if len(text) > longest:
        return f"Enter at most {longest} characters."

    return "Remove the hidden character, or type the text again." if schema.UNWRITABLE.search(text) else ""


def _entered_refusal(sent: RegisterEntry, entry: RegisterEntry | None) -> dict[str, str]:
    """The document field's error where `sent`, an entry the form sent with nothing else refused,
    is a document the register holds already, typed in, uploaded or imported, or nothing. Entered
    again, it would count its przychód, and its FX difference, twice. `entry`, the one being
    changed, is refused for an entry in the month of its przychód, or one its change makes it the
    same as: an uploaded invoice may hold a row in each month its lines arose in, and each row
    stays open to change."""
    held = _same_document(sent).exclude(pk=getattr(entry, "pk", None))
    if entry is not None:
        kept_matches = _same_document(entry).exclude(revenue_date__month=sent.revenue_date.month)
        held = held.exclude(pk__in=kept_matches.values("pk"))

    return {"document": f"Invoice {sent.document} is already in the register."} if held.exists() else {}


def _same_document(sent: RegisterEntry) -> QuerySet[RegisterEntry]:
    """The entries of the register that are the same document as `sent`: of its number, at its
    rate, with its przychód in the same year, whatever its day. An invoice taxed at two rates has a
    row at each, so its row at the other rate is not the same document.

    A correction lowering an invoice may carry the invoice's number: it is the same document only
    where its amount is the same, in its currency, or in PLN against a correction stated only in
    PLN, as an uploaded one is. Whether an entry lowers an invoice is told by its amount in its
    currency where it has one."""
    if sent.kind != RegisterEntry.Kind.DOCUMENT:
        return RegisterEntry.objects.none()

    held = sent.seller.register_entries.filter(
        kind=RegisterEntry.Kind.DOCUMENT,
        document=sent.document,
        rate=sent.rate,
        revenue_date__year=sent.revenue_date.year,
    ).annotate(typed=Coalesce("currency_amount", "amount"))
    typed = sent.currency_amount if sent.currency_amount is not None else sent.amount
    if typed >= 0:
        return held.filter(typed__gte=0)

    return held.filter(
        Q(currency=sent.currency, typed=typed) | Q(currency_amount__isnull=True, amount__lt=0, amount=sent.amount)
    )


def _payment(
    seller: Seller,
    post_data: QueryDict,
    fields: dict[str, object],
    converted: Conversion,
    errors: dict[str, str],
) -> dict[str, object]:
    """The payment a form adding a document in another currency sent with it, as its columns:
    the day it was paid, refused as a payment recorded on its entry is (`payment_refusal`), at
    NBP's rate `converted` holds. Nothing where the form sent no date or the rest was refused.
    What to enter in a field refused goes into `errors`."""
    if not str(post_data.get("paid_on", "")).strip():
        return {}

    paid_on = submitted_date(post_data, "paid_on", errors, "")
    if paid_on is None or errors.keys() - {"paid_on"}:
        return {}

    refusal = _new_payment_refusal(RegisterEntry(seller=seller, **fields), paid_on, converted)
    if refusal or converted.payment is None:
        errors["paid_on"] = refusal or NBP_UNREACHABLE
        return {}

    return {
        "paid_on": paid_on,
        "payment_rate": converted.payment.mid,
        "payment_rate_date": converted.payment.effective_date,
    }


def _amounts(
    post_data: QueryDict,
    kind: str,
    entry: RegisterEntry | None,
    converted: Conversion,
    errors: dict[str, str],
) -> tuple[decimal.Decimal | None, decimal.Decimal | None, nbp.Rate | None]:
    """The PLN amount the form sent, converted at `converted` where it is in another currency,
    with the amount in that currency and NBP's rate it was converted at, or nothing for one in
    PLN. What to enter in a field refused goes into `errors`.

    An uploaded row in another currency keeps the PLN amount the other tool filed while its
    currency, net amount and date stay as they are (`_keep_payments`)."""
    currency = _currency(post_data)
    if currency and currency not in CURRENCY_CODES and (entry is None or currency != entry.currency):
        errors["currency"] = "Choose a currency."
    elif currency and kind == RegisterEntry.Kind.DIFFERENCE:
        errors["currency"] = "Enter an FX difference in PLN."
    elif entry is not None and entry.paid_on is not None and currency != entry.currency:
        errors["currency"] = "Remove the payment date first."

    amount = submitted_amount(post_data, errors)
    if entry is not None and entry.paid_on is not None and amount is not None and amount < 0:
        # A negative amount takes no payment (`RegisterEntry.takes_payment`).
        errors["amount"] = "Remove the payment date first."
    if not currency or amount is None or {"currency", "revenue_date"} & errors.keys():
        return amount, None, None

    if entry is not None and _keeps_filed_amount(post_data, entry):
        return entry.amount, amount, None

    refused = converted.refusals.keys() & {"revenue_date", "amount"}
    if refused:
        errors.update({field: converted.refusals[field] for field in refused})
        return amount, None, None

    if converted.rate is None:
        # NBP was not asked, the form's date or currency having been refused before the write
        # lock and taken under it: the seller's dates or the entry changed meanwhile.
        errors["amount"] = "Not converted. Try again."
        return amount, None, None

    pln = (amount * converted.rate.mid).quantize(nbp.GROSZ, rounding=decimal.ROUND_HALF_UP)
    if abs(pln) > LARGEST_AMOUNT:
        errors["amount"] = "Enter a smaller amount."

    return pln, amount, converted.rate


def _keeps_filed_amount(post_data: QueryDict, entry: RegisterEntry | None) -> bool:
    """Whether the form leaves an uploaded row in another currency (`_keep_payments`) with the PLN
    amount the other tool filed, not converted here: sent with the entry's own currency, net
    amount and date. NBP is then not asked."""
    if entry is None or entry.currency_amount is None or entry.revenue_rate is not None:
        return False

    sent = (_currency(post_data), submitted_amount(post_data, {}), _sent_date(post_data, "revenue_date"))
    return sent == (entry.currency, entry.currency_amount, entry.revenue_date)


def _entered_on_refusal(seller: Seller, entered_on: datetime.date) -> str:
    """What is wrong with the day an entry was entered, or nothing."""
    started = seller.business_started_on
    if entered_on > today_in_poland():
        return "Enter today or earlier."
    if started is not None and entered_on < started:
        return f"Enter {started.day} {started:%B %Y} or later."

    return ""


def _revenue_date_refusal(seller: Seller, kind: str, revenue_date: datetime.date, *, kept_here: bool) -> str:
    """What is wrong with the day an entry's revenue arose, or nothing. A document issued elsewhere
    in a month kept here (`kept_here`) is dated from the first month, and not before the business
    started, to today; any other entry as one of the register kept elsewhere
    (`_earlier_date_refusal`)."""
    kept_from = seller.taxes_from
    if not (kept_here and kind == RegisterEntry.Kind.DOCUMENT and kept_from is not None):
        return _earlier_date_refusal(seller, kind, revenue_date)

    # The first day such an invoice may be dated: the first month's, or the day the business
    # started where that is later in the month.
    started = seller.business_started_on
    opens = max(kept_from, started) if started is not None else kept_from
    if revenue_date >= kept_from or earliest(seller) is None:
        if revenue_date < opens:
            return f"Enter {opens.day} {opens:%B %Y} or later."
        return "Enter today or earlier." if revenue_date > today_in_poland() else ""

    return _earlier_date_refusal(seller, kind, revenue_date)


def _earlier_date_refusal(seller: Seller, kind: str, revenue_date: datetime.date) -> str:
    """What is wrong with the day the revenue of an entry of the register kept elsewhere arose, or
    nothing: a document before the first month, from the first day an entry may be dated, and an
    FX difference from then to today."""
    opens = earliest(seller)
    kept_from = seller.taxes_from
    if opens is None or kept_from is None:
        return "No earlier invoices to add an FX difference to."

    if revenue_date < opens:
        return f"Enter {opens.day} {opens:%B %Y} or later."

    if kind == RegisterEntry.Kind.DIFFERENCE:
        return "Enter today or earlier." if revenue_date > today_in_poland() else ""

    if revenue_date >= kept_from:
        return f"Enter a date before {kept_from:%B %Y}."

    return ""


def _difference_invoices(seller: Seller, pk: object, document: str, ksef_number: str) -> QuerySet[RegisterEntry]:
    """The documents an FX difference typed as on invoice `document`, with `ksef_number`, is on,
    the entry `pk` being changed left out: those with its KSeF number; failing that, those with
    its invoice number (only those without a KSeF number when the difference has one). An invoice
    number names one invoice, so the difference is on them whatever its date."""
    documents = seller.register_entries.filter(kind=RegisterEntry.Kind.DOCUMENT).exclude(pk=pk)
    if not ksef_number:
        return documents.filter(document=document)

    by_ksef_number = documents.filter(ksef_number=ksef_number)
    if by_ksef_number.exists():
        return by_ksef_number

    return documents.filter(document=document, ksef_number="")


def _before_invoice_refusal(kind: str, invoices: QuerySet[RegisterEntry], revenue_date: datetime.date) -> str:
    """What is wrong with the day of an FX difference on `invoices` (`_difference_invoices`) dated
    before the earliest of them, or nothing: it arises on the invoice's payment, or on its przychód
    where the payment came first. They count whether or not they take their payment here, as one
    uploaded in PLN does not. One on an invoice whose payment is recorded is refused whatever its
    date (`submitted`)."""
    if kind != RegisterEntry.Kind.DIFFERENCE:
        return ""

    invoice = invoices.order_by("revenue_date").first()
    if invoice is None or revenue_date >= invoice.revenue_date or invoices.filter(paid_on__isnull=False).exists():
        return ""

    return f"Enter {invoice.revenue_date.day} {invoice.revenue_date:%B %Y} or later."


def _full_year_refusal(seller: Seller, entry: RegisterEntry | None, year: int) -> str:
    """Why a new entry, or `entry` moved from another year, does not fit in the year
    (`MOST_ENTRIES`), or nothing."""
    if entry is not None and entry.revenue_date.year == year:
        return ""

    count = seller.register_entries.filter(revenue_date__year=year).count()

    return f"The register of {year} is full, with {count:,} entries." if count >= MOST_ENTRIES else ""


def submitted_date(
    post_data: QueryDict | Mapping[str, str], field: str, errors: dict[str, str], empty: str
) -> datetime.date | None:
    """A date the form sent, or nothing, with what to enter where it sent none or no date."""
    value = str(post_data.get(field, "")).strip()
    if not value:
        errors[field] = empty
        return None

    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        errors[field] = "Enter a valid date."
        return None


def submitted_amount(
    post_data: QueryDict | Mapping[str, str],
    errors: dict[str, str],
    field: str = "amount",
    empty: str = "Enter the amount.",
    *,
    zero: bool = False,
) -> decimal.Decimal | None:
    """An amount the form sent, to two places, with what to enter where it sent none (`empty`): below
    nothing for a correction lowering an invoice or a loss on exchange, but never nothing, which is no
    entry at all, unless `zero` takes it."""
    value = str(post_data.get(field, "")).strip().replace(" ", "")
    if not value:
        errors[field] = empty
        return None

    amount = figures.read(value.replace(",", "."))
    if amount is None:
        errors[field] = "Enter an amount such as 1234.56."
        return None

    if not amount and not zero:
        errors[field] = "Enter an amount other than 0."
        return None

    if abs(amount) > LARGEST_AMOUNT:
        errors[field] = "Enter a smaller amount."
        return None

    to_grosz = amount.quantize(nbp.GROSZ)
    if amount != to_grosz:
        errors[field] = "Enter an amount such as 1234.56."
        return None

    return to_grosz


@dataclasses.dataclass(frozen=True)
class YearContracts:
    """The seller's contracts with a ryczałt rate whose term overlaps the first month's year, which
    the rate of an entry imported or typed in follows, oldest first, and their rates, highest first.
    """

    contracts: tuple[Contract, ...]
    rates: tuple[RyczaltRate, ...]

    @property
    def rate(self) -> RyczaltRate | None:
        """The rate an entry imported or typed in is offered at: the contracts' one rate, or 12% where
        there is no contract. Nothing where they have several, which leaves the choice to the seller."""
        if len(self.rates) > 1:
            return None

        return self.rates[0] if self.rates else RyczaltRate(RYCZALT_RATE)

    @property
    def currency(self) -> str:
        """The currency an entry typed in is offered in: the contracts' one currency, or PLN where
        they state none or several."""
        currencies = {contract.currency for contract in self.contracts if contract.currency}

        return currencies.pop() if len(currencies) == 1 else nbp.PLN


def year_contracts(seller: Seller) -> YearContracts:
    """The seller's contracts with a ryczałt rate whose term overlaps the year of its first month,
    each with its buyer. None where it has no first month."""
    first = seller.taxes_from
    if first is None:
        return YearContracts(contracts=(), rates=())

    contracts = tuple(
        seller.contracts.exclude(ryczalt_rate=None)
        .filter(start_date__lte=datetime.date(first.year, 12, 31), end_date__gte=datetime.date(first.year, 1, 1))
        .select_related("buyer")
        .order_by("start_date", "pk")
    )

    return YearContracts(
        contracts=contracts,
        rates=tuple(
            sorted(
                {RyczaltRate(contract.ryczalt_rate, contract.rate_rises) for contract in contracts},  # ty: ignore[invalid-argument-type]
                reverse=True,
            )
        ),
    )


def chosen_rate(value: object) -> RyczaltRate | None:
    """The ryczałt rate a form sent, one an entry takes, or nothing."""
    sent = str(value)
    rate = figures.read(sent.removesuffix(RISING))
    if rate is None:
        return None

    chosen = RyczaltRate(rate, sent.endswith(RISING))

    return chosen if chosen in ENTRY_RATES else None


def _most_entries_refusal(seller: Seller, year: int) -> str:
    """Why the entries just added to a year are too many (`MOST_ENTRIES`), or nothing. Asked in the
    transaction that added them, which the refusal then undoes."""
    count = seller.register_entries.filter(revenue_date__year=year).count()

    return (
        f"The register of {year} can hold {MOST_ENTRIES:,} entries. This would make {count:,}."
        if count > MOST_ENTRIES
        else ""
    )


class UploadError(Exception):
    """Raised for a file the register's entries cannot be read off, saying why."""


@dataclasses.dataclass(frozen=True)
class Uploaded:
    """What an upload did: the entries it added, how many of the last upload's entries it removed
    for no row of the file being alike, how many rows of the file it left out for being dated
    outside the months kept elsewhere or being in the register already, the numbers of the
    invoices whose payment date it could not keep (`_keep_payments`), whether it added entries at
    the 8.5% that rises (`_file_rises`), whether it put the other 8.5% in place of that one, and
    whether it added invoices whose issue date is needed (`RegisterEntry.needs_issue_date`), which the
    file doesn't state: its K_2 is the day each was entered."""

    added: int
    removed: int
    left_out: int
    payments_dropped: tuple[str, ...]
    rises: bool
    stopped_rising: bool
    needs_issue_dates: bool


# What K_10 says on an FX difference, as this application notes one and as the other tools are
# expected to: the row is otherwise a document like any other.
DIFFERENCE_NOTE = re.compile(r"r[óo]żnic[a-z]* kursow", re.IGNORECASE)


def upload(seller: Seller, xml: bytes) -> Uploaded:
    """Add the entries of a JPK_EWP(4) the seller's other tool produced, dated before the first
    month in Work Another Day, in place of those the last upload added. Such a file can cover part of a
    year: wFirma and Fakturownia produce one for a chosen period, though what is filed covers the year.

    Checked against the published schema first, so every column is one the file could have been
    filed with, and refused where it names another taxpayer. A row dated outside the months kept
    elsewhere is left out: from the first month on, the invoices are issued here, and a row
    before the first month's year belongs to a year kept elsewhere. So is a row the register
    holds already: an invoice issued here, or a document typed in. Entries typed in stay, an
    upload replacing only what an upload brought in, so a file produced again after a correction
    in the other tool can be uploaded again. An entry in another currency it replaces passes its
    payment on to the file's row (`_keep_payments`). An entry the last upload brought in that a row
    is alike in every column stays as it is (`_unchanged`), so the same file uploaded again leaves
    the register, and Earlier revenue's check of it (`joining.revenue_revision`), as they were.

    The file doesn't tell the 8.5% that rises over 100,000 zł a year from any other, so which its
    rows are at is taken from the seller's records (`_file_rises`), and returned for the seller to
    check. It is the same for every row, and is taken afresh by each upload: like any other change to
    an uploaded entry, a rate changed on one since is replaced with the file's.

    Raises UploadError saying what is wrong with the file, or that it holds nothing new, leaving
    the register as it was.
    """
    try:
        nip, columns = turns.read(_file_rows, xml)
    except turns.BusyError as error:
        raise UploadError(str(error)) from error

    rows = [RegisterEntry(seller=seller, **each) for each in columns]

    # Read and written in one transaction, which takes the write lock as it begins, so an entry
    # typed in meanwhile is seen and not repeated, and the seller read afresh in it: a start date
    # or first month saved since the file was chosen is the one its rows are dated against.
    with transaction.atomic():
        seller.refresh_from_db()
        opens = earliest(seller)
        kept_from = seller.taxes_from
        if opens is None or kept_from is None or not takes_documents(seller):
            message = "No months before your first month in Work Another Day."
            raise UploadError(message)

        if nip != seller.nip:
            message = f"The file is for NIP {nip}, not yours ({seller.nip})."
            raise UploadError(message)

        nothing_new = f"Nothing to add. The file's {_rows(len(rows))} from other months or already in the register."
        kept = _new_rows(seller, rows, opens=opens, kept_from=kept_from)
        if not kept:
            raise UploadError(nothing_new)

        for position, row in kept:
            if abs(row.amount) > LARGEST_AMOUNT:
                message = f"The amount in row {position} is too large."
                raise UploadError(message)

        previous = seller.register_entries.filter(source=RegisterEntry.Source.UPLOADED)
        rises = _file_rises(seller, rows)
        for _, row in kept:
            row.rate_rises = rises and row.rate == RISING_RATE.rate

        replaced = _replaced_imports(seller, kept)
        _refuse_paid_differences(seller, kept, replaced)
        dropped = _keep_payments(seller, [row for _, row in kept], replaced)
        unchanged, added = _unchanged(previous, [row for _, row in kept])
        removed = previous.exclude(pk__in=unchanged)
        removed_count = removed.count()
        if not added and not replaced and not removed_count:
            raise UploadError(nothing_new)

        imports = seller.register_entries.filter(pk__in=replaced)
        stopped_rising = (
            not rises
            and any(row.rate == RISING_RATE.rate for row in added)
            and (removed | imports).filter(rate_rises=True).exists()
        )
        _keep_vat_months([*imports, *removed], added)
        imports.delete()
        removed.delete()
        RegisterEntry.objects.bulk_create(added)
        if refusal := _most_entries_refusal(seller, kept_from.year):
            raise UploadError(refusal)

    return Uploaded(
        added=len(added),
        removed=removed_count,
        left_out=len(rows) - len(added),
        payments_dropped=dropped,
        rises=any(row.rate_rises for row in added),
        stopped_rising=stopped_rising,
        needs_issue_dates=any(row.needs_issue_date for row in added),
    )


def _file_rises(seller: Seller, rows: list[RegisterEntry]) -> bool:
    """Whether a file's rows at 8.5% are taken as the 8.5% that rises: where it has rows at 12.5%,
    or a contract of the year is at that rate, or no contract is at 8.5% but an entry of the months
    kept elsewhere, which the file covers, is at it."""
    if any(row.rate == RATE_OVER_LIMIT for row in rows):
        return True

    at_that_rate = [each for each in year_contracts(seller).rates if each.rate == RISING_RATE.rate]
    if at_that_rate:
        return RISING_RATE in at_that_rate

    return seller.register_entries.filter(rate_rises=True, revenue_date__lt=seller.taxes_from).exists()


# The columns an uploaded entry is compared on with the file's row that would replace it: all but
# who it is of, its identity and when it was saved or changed.
COMPARED_COLUMNS = tuple(
    field.attname
    for field in RegisterEntry._meta.concrete_fields  # noqa: SLF001
    if field.name not in {"id", "seller", "created_at", "vat_months_changed_at"}
)


def _unchanged(previous: QuerySet[RegisterEntry], rows: list[RegisterEntry]) -> tuple[set[object], list[RegisterEntry]]:
    """The pks of the last upload's entries that a row of the file, its payment kept
    (`_keep_payments`), is alike in every column, and the rows alike in none, which the upload
    adds. Each entry stands for one row, so a row the file repeats is added as often as it repeats
    beyond the entries alike."""
    held = collections.defaultdict(list)
    for entry in previous:
        held[_columns(entry)].append(entry.pk)

    unchanged = set()
    added = []
    for row in rows:
        alike = held[_columns(row)]
        if alike:
            unchanged.add(alike.pop())
        else:
            added.append(row)

    return unchanged, added


def _columns(entry: RegisterEntry) -> tuple[object, ...]:
    """An entry's `COMPARED_COLUMNS`, saved or not."""
    return tuple(getattr(entry, column) for column in COMPARED_COLUMNS)


def _new_rows(
    seller: Seller, rows: list[RegisterEntry], *, opens: datetime.date, kept_from: datetime.date
) -> list[tuple[int, RegisterEntry]]:
    """The file's rows to add, each with its position in the file: those dated in the months kept
    elsewhere that the register does not hold already.

    It holds an invoice issued here, with its FX difference once paid, and each entry typed in. A
    typed entry stands for one row of the file alike in document, date, amount and rate, whatever
    the row's note says it is, so an invoice's second rate or second difference still comes in.

    A row left over that names a document or KSeF number typed in as the same kind of entry is
    refused rather than added: it may be the same invoice with other figures, a correction in the
    other tool say, which would otherwise be counted beside the typed one. An invoice's row and
    an FX difference typed in on it are two entries. A row is read as a document unless its note
    says it is an FX difference, so one dated as an FX difference typed in on the same invoice is
    refused too: it may be that difference, unlabelled.

    Raises UploadError naming the first such row.
    """
    issued = set(seller.invoices.filter(state__in=Invoice.ISSUED_STATES).values_list("number", flat=True))
    held = list(seller.register_entries.filter(source=RegisterEntry.Source.TYPED))
    typed = collections.Counter((entry.document, entry.revenue_date, entry.amount, entry.rate) for entry in held)
    documents = {(entry.kind, entry.document) for entry in held}
    ksef_numbers = {(entry.kind, entry.ksef_number) for entry in held if entry.ksef_number}
    difference_days = {
        (entry.document, entry.revenue_date) for entry in held if entry.kind == RegisterEntry.Kind.DIFFERENCE
    }

    kept = []
    for position, row in enumerate(rows, start=1):
        if not opens <= row.revenue_date < kept_from or row.document in issued:
            continue

        key = (row.document, row.revenue_date, row.amount, row.rate)
        if typed[key]:
            typed[key] -= 1
            continue

        if (
            (row.kind, row.document) in documents
            or (row.kind, row.ksef_number) in ksef_numbers
            or (row.document, row.revenue_date) in difference_days
        ):
            message = (
                f"Row {position}, {row.document}, differs from the entry typed in for it. "
                "Change or delete that entry, then upload again."
            )
            raise UploadError(message)

        kept.append((position, row))

    return kept


def _refuse_paid_differences(seller: Seller, kept: list[tuple[int, RegisterEntry]], replaced: set[object]) -> None:
    """Refuse a file holding an FX difference on an invoice whose payment is recorded on an entry
    the upload keeps, which already gives it one, whatever the difference's date
    (`_difference_invoices`): found
    by KSeF number, or by number where either states none (`_by_invoice`).

    Raises UploadError naming the first such row.
    """
    paid = paid_here(seller).filter(paid_on__isnull=False).exclude(source=RegisterEntry.Source.UPLOADED)
    invoices_of = _by_invoice(entry for entry in paid if entry.pk not in replaced)

    for position, row in kept:
        if row.kind == RegisterEntry.Kind.DIFFERENCE and invoices_of(row):
            message = (
                f"Row {position} is an FX difference on invoice {row.document}, which has a payment date. "
                "Remove the payment date or the row, then upload again."
            )
            raise UploadError(message)


def _replaced_imports(seller: Seller, kept: list[tuple[int, RegisterEntry]]) -> set[object]:
    """The entries imported from KSeF that the file's rows stand in for, the other
    tool's own figure and rate being what was filed: found by KSeF number, or by number where
    either states none, as an import finds the other tool's entries. An imported entry changed into
    an FX difference is found as a typed one is, alike in document, date, amount and rate.

    Raises UploadError for a row naming an imported invoice's number under another KSeF number:
    one of the two is wrong, and only the seller can say which.
    """
    imported = seller.register_entries.filter(source=RegisterEntry.Source.KSEF)
    by_ksef_number = collections.defaultdict(list)
    by_document = collections.defaultdict(list)
    differences = []
    for entry in imported:
        if entry.kind == RegisterEntry.Kind.DIFFERENCE:
            differences.append(entry)
            continue
        by_ksef_number[entry.ksef_number].append(entry)
        by_document[entry.document].append(entry)

    replaced = set()
    for position, row in kept:
        if row.kind != RegisterEntry.Kind.DOCUMENT:
            # An imported entry changed into an FX difference, which the file may hold as filed.
            replaced |= {
                entry.pk
                for entry in differences
                if (entry.document, entry.revenue_date, entry.amount, entry.rate)
                == (row.document, row.revenue_date, row.amount, row.rate)
            }
            continue

        named = by_document[row.document]
        if row.ksef_number and any(entry.ksef_number not in {"", row.ksef_number} for entry in named):
            message = (
                f"Row {position} ({row.document}) has a different KSeF number from the entry imported from KSeF. "
                "Correct the file or delete that entry, then upload again."
            )
            raise UploadError(message)

        if row.ksef_number and row.ksef_number in by_ksef_number:
            replaced |= {entry.pk for entry in by_ksef_number[row.ksef_number]}
        else:
            replaced |= {entry.pk for entry in named}

    return replaced


def _keep_payments(seller: Seller, rows: list[RegisterEntry], replaced: set[object]) -> tuple[str, ...]:
    """Give each invoice's row of the file the currency, net amount and payment of the entry in
    another currency it replaces, imported from KSeF (`replaced`) or uploaded before, so the
    register still works out its FX difference, as importing again keeps it (`_carry_payments`).
    The row keeps the amount the other tool filed, which the difference is measured from.

    A row stands for the entries with its KSeF number, or else for those it is the same invoice as
    (`_by_invoice`), and takes from one only where it stands for that one alone and is its only
    row. Where the file holds an FX difference on the invoice (`_filed_difference`), the row takes
    nothing: the other tool filed the difference already.

    Otherwise a payment that cannot be kept, on an invoice the file splits over several rows, one
    paid before the date its row gives, or one whose row stands for another entry, is dropped, and
    the invoice's number returned, for the seller to add its FX difference.
    """
    owed = list(paid_here(seller).filter(Q(pk__in=replaced) | Q(source=RegisterEntry.Source.UPLOADED)))
    owed_of = _by_invoice(owed)
    rows_of = _by_invoice(row for row in rows if row.kind == RegisterEntry.Kind.DOCUMENT)
    differences = [row for row in rows if row.kind == RegisterEntry.Kind.DIFFERENCE]

    owed_ksef_numbers = collections.Counter(entry.ksef_number for entry in owed if entry.ksef_number)

    def stood_for(row: RegisterEntry) -> int:
        """How many entries a row stands for."""
        return owed_ksef_numbers[row.ksef_number] or len(owed_of(row))

    dropped = []
    for entry in owed:
        same = rows_of(entry)
        if not same:
            # A previous upload's entry the file no longer holds, gone with its invoice.
            continue

        # The rows that stand for the entry. A row with a KSeF number some entry has stands for the
        # entries of that number alone, and any other for every entry of the same invoice.
        claimed = [
            row for row in same if row.ksef_number == entry.ksef_number or row.ksef_number not in owed_ksef_numbers
        ]
        if _filed_difference(entry, claimed, differences):
            continue

        row = None
        if len(claimed) == 1 and claimed[0].amount > 0 and stood_for(claimed[0]) == 1:
            row = claimed[0]
            row.currency, row.currency_amount = entry.currency, entry.currency_amount

        if entry.paid_on is None:
            continue

        if row is not None and row.payable_from <= entry.paid_on:
            row.paid_on = entry.paid_on
            row.payment_rate = entry.payment_rate
            row.payment_rate_date = entry.payment_rate_date
        else:
            dropped.append((entry.document, entry.ksef_number))

    # An invoice of two entries, or of rows at two rates, is named once, and two invoices of one
    # number by their KSeF numbers too.
    named = list(dict.fromkeys(dropped))
    numbers = collections.Counter(document for document, _ in named)
    return tuple(
        f"{document} ({ksef_number})" if numbers[document] > 1 and ksef_number else document
        for document, ksef_number in named
    )


def _filed_difference(entry: RegisterEntry, rows: list[RegisterEntry], differences: list[RegisterEntry]) -> bool:
    """Whether the file holds an FX difference on the invoice of an entry and the rows standing for
    it, whatever its date (`_difference_invoices`): one stating a KSeF number either of them states, or else the
    number of either, where it states no KSeF number or they state none."""
    invoice = [entry, *rows]
    ksef_numbers = {each.ksef_number for each in invoice} - {""}
    documents = {each.document for each in invoice}

    return any(
        difference.ksef_number in ksef_numbers
        if difference.ksef_number and ksef_numbers
        else difference.document in documents
        for difference in differences
    )


def _by_invoice(entries: Iterable[RegisterEntry]) -> Callable[[RegisterEntry], list[RegisterEntry]]:
    """What finds, among `entries`, those of the same invoice as another entry: by KSeF number, or by
    number where either states none. Grouped beforehand, as comparing each entry of a full year with
    each row of its file takes a minute, with the write lock held."""
    by_ksef_number = collections.defaultdict(list)
    by_document = collections.defaultdict(list)
    without_ksef_number = collections.defaultdict(list)
    for entry in entries:
        by_document[entry.document].append(entry)
        if entry.ksef_number:
            by_ksef_number[entry.ksef_number].append(entry)
        else:
            without_ksef_number[entry.document].append(entry)

    def same_invoice(other: RegisterEntry) -> list[RegisterEntry]:
        if other.ksef_number:
            return by_ksef_number.get(other.ksef_number, []) + without_ksef_number.get(other.document, [])

        return by_document.get(other.document, [])

    return same_invoice


def _rows(count: int) -> str:
    """The file's rows, as the sentence about them begins."""
    return "only row is" if count == 1 else f"{count} rows are"


def _read(xml: bytes) -> etree._Element:
    """The file's root, once it is known to be a JPK_EWP(4) the schema takes.

    Read without its comments and processing instructions, which can part an element's text
    without changing the value the schema checks: an amount read off the first part alone would
    be another amount.
    """
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True, remove_pis=True
    )
    try:
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as error:
        message = "Choose a JPK_EWP(4) file."
        raise UploadError(message) from error

    # A document type could declare entities, which part an element's text as a comment would;
    # none is any part of a JPK_EWP.
    if root.tag != f"{{{NAMESPACE}}}JPK" or root.getroottree().docinfo.doctype:
        message = "Choose a JPK_EWP(4) file."
        raise UploadError(message)

    # Asked only whether it conforms: what the schema refused is not said, so nothing is spent
    # finding it.
    if not schema.conforms(xml, name=jpk.SCHEMA):
        message = "The file is not a valid JPK_EWP(4) file."
        raise UploadError(message)

    return root


def _file_rows(xml: bytes) -> tuple[str, list[dict[str, Any]]]:
    """The NIP a JPK_EWP(4) names, and the columns of each of its rows. There is at least one: the
    schema wants LiczbaWierszy above nothing."""
    root = _read(xml)

    # A sole trader's NIP is in the etd namespace, an organisation's in the file's own.
    nip = str(root.xpath("string((jpk:Podmiot1//*[local-name()='NIP'])[1])", namespaces={"jpk": NAMESPACE}))

    return nip, [_row(row) for row in root.iterfind(f"{{{NAMESPACE}}}EWPWiersz")]


# K_9 as the file states it, back to the rate.
RATES_STATED = {stated: rate for rate, stated in RATES.items()}


def _row(row: etree._Element) -> dict[str, Any]:
    """An EWPWiersz as an entry's columns. The schema has checked every one already."""

    def column(number: int) -> str:
        return (row.findtext(f"{{{NAMESPACE}}}K_{number}") or "").strip()

    note = " ".join(column(10).split())

    return {
        "source": RegisterEntry.Source.UPLOADED,
        "kind": RegisterEntry.Kind.DIFFERENCE if DIFFERENCE_NOTE.search(note) else RegisterEntry.Kind.DOCUMENT,
        "entered_on": datetime.date.fromisoformat(column(2)),
        "revenue_date": datetime.date.fromisoformat(column(3)),
        "document": " ".join(column(4).split()),
        "ksef_number": ksef_number_as_issued(column(5)),
        "buyer_country": column(6),
        "buyer_tax_id": " ".join(column(7).split()),
        "amount": decimal.Decimal(column(8)),
        "rate": RATES_STATED[column(9)],
        "note": note,
    }


class ImportRefusedError(Exception):
    """Raised for an import from KSeF that would add nothing, or could not be entered, saying why."""


@dataclasses.dataclass(frozen=True)
class Imported:
    """What an import from KSeF did: the entries it added, how many invoices it left out for being
    dated outside the months kept elsewhere or being in the register already, and the numbers of
    those the seller is to enter: corrections, advance invoices, and any it could not read."""

    added: int
    left_out: int
    to_enter: tuple[str, ...]


def import_from_ksef(seller: Seller, ksef_token: str, rate: RyczaltRate) -> Imported:
    """Add the invoices the seller issued in KSeF before the first month in Work Another Day, from
    whatever software, in place of those the last import added, each at `rate`.

    An invoice is dated and converted to PLN as one issued here is: on the last day of the period
    it bills, at NBP's rate for the working day before (art. 11a ust. 1 PIT). It is left out where
    its revenue is dated outside the months kept elsewhere, or where the register holds it already:
    issued here, or entered from the other tool, typed or uploaded, found by its KSeF number and
    then by its number. The other tool's entry stands, its amount and rate being what was filed.
    A correction or an advance invoice is left to the seller to enter (`reading.ENTERED_KINDS`).

    Read for the issue dates from `IN_ADVANCE` before the first day an entry may be dated, but not
    before the business started, to the end of the first month: an invoice for a month kept elsewhere
    is issued by the 15th of the next (art. 106i ust. 1 of the VAT act). One issued before that first
    day counts only where its revenue is dated in the months kept elsewhere (`_concerns`).

    Raises reading.ReadError where KSeF could not be read, and ImportRefusedError where nothing
    would be added or an invoice could not be entered, leaving the register as it was.
    """
    opens = earliest(seller)
    kept_from = seller.taxes_from
    if opens is None or kept_from is None or not takes_documents(seller):
        message = "No months before your first month in Work Another Day."
        raise ImportRefusedError(message)

    month_end = kept_from.replace(day=calendar.monthrange(kept_from.year, kept_from.month)[1])
    issued_to = min(month_end, today_in_poland())
    issued_from = max(opens - IN_ADVANCE, seller.business_started_on)  # ty: ignore[invalid-argument-type]
    read = reading.sales(seller, ksef_token, issued_from=issued_from, issued_to=issued_to)
    sales = [sale for sale in read if _concerns(sale, opens, kept_from)]
    if not sales:
        # Said only of the range KSeF was read for, which a start date or first month saved
        # meanwhile moves.
        _refuse_moved(seller, opens, kept_from)
        message = f"KSeF has no invoices you issued from {opens.day} {opens:%B} to {issued_to.day} {issued_to:%B %Y}."
        raise ImportRefusedError(message)

    def dated(sale: reading.Sale) -> bool:
        """Whether it is an invoice the register enters, of the months kept elsewhere."""
        return sale.entered and opens <= sale.revenue_date < kept_from  # ty: ignore[unsupported-operator]

    # NBP asked outside the transaction, which holds the write lock while it lasts, for the
    # invoices of the months kept elsewhere that the register does not hold.
    held = _held(seller)
    amounts, unconverted = _in_pln([sale for sale in sales if dated(sale) and not held.holds(sale)])

    # Asked again in the transaction, which takes the write lock as it begins, so an entry typed in
    # meanwhile is seen and not repeated. The seller is read again in it too: a start date or first
    # month saved since KSeF was read moves the months the invoices are dated against.
    with transaction.atomic():
        _refuse_moved(seller, opens, kept_from)
        held = _held(seller)
        new = [sale for sale in sales if not held.holds(sale)]
        # One the register held a moment ago, an entry deleted meanwhile, has no PLN figure.
        asked = amounts.keys() | unconverted
        if any(dated(sale) and sale.ksef_number not in asked for sale in new):
            message = "The register changed while importing. Import again."
            raise ImportRefusedError(message)

        to_enter = tuple(
            sale.number or sale.ksef_number for sale in new if not sale.entered or sale.ksef_number in unconverted
        )
        added = [
            _imported(seller, sale, *amounts[sale.ksef_number], rate) for sale in new if sale.ksef_number in amounts
        ]
        if not added:
            # The invoices listed to enter by hand are said apart, as an import that adds some says them.
            message = f"Nothing to add.{left_out_sentence(len(sales) - len(to_enter))}"
            raise ImportRefusedError(message + to_enter_sentence(to_enter))

        replaced = seller.register_entries.filter(source=RegisterEntry.Source.KSEF, changed=False)
        _carry_payments(replaced, added)
        _keep_vat_months(replaced, added)
        replaced.delete()
        RegisterEntry.objects.bulk_create(added)
        if refusal := _most_entries_refusal(seller, kept_from.year):
            raise ImportRefusedError(refusal)

    return Imported(added=len(added), left_out=len(sales) - len(added) - len(to_enter), to_enter=to_enter)


def _concerns(sale: reading.Sale, opens: datetime.date, kept_from: datetime.date) -> bool:
    """Whether an import of the months from `opens` to `kept_from` says anything of an invoice read
    for it: one issued from `opens` on, or before it with its revenue in those months. One that could
    not be read has only its KSeF number, which holds the day KSeF took it (`KSEF_NUMBER`)."""
    if sale.issued_on is None:
        return sale.ksef_number[11:19] >= f"{opens:%Y%m%d}"

    return sale.issued_on >= opens or (sale.revenue_date is not None and opens <= sale.revenue_date < kept_from)


def _carry_payments(replaced: QuerySet[RegisterEntry], added: list[RegisterEntry]) -> None:
    """Give each entry an import adds the payment recorded on the entry it replaces, the same
    invoice found by its KSeF number, so importing again keeps the payment dates entered."""
    payments = {entry.ksef_number: entry for entry in replaced.filter(paid_on__isnull=False).exclude(ksef_number="")}

    for entry in added:
        paid = payments.get(entry.ksef_number)
        if paid is not None and entry.takes_payment:
            entry.paid_on = paid.paid_on
            entry.payment_rate = paid.payment_rate
            entry.payment_rate_date = paid.payment_rate_date


def _keep_vat_months(replaced: Iterable[RegisterEntry], added: list[RegisterEntry]) -> None:
    """Give each entry added `vat_months_changed_at` of the entry it replaces, the same invoice
    (`_by_invoice`), unless it is in the VAT of a month that one wasn't in: a month filed since then
    was filed beside it, and has nothing to correct."""
    same_invoice = _by_invoice(replaced)
    for entry in added:
        changed_at = [each.vat_months_changed_at for each in same_invoice(entry) if entry.vat_months <= each.vat_months]
        if changed_at:
            entry.vat_months_changed_at = min(changed_at)


def _refuse_moved(seller: Seller, opens: datetime.date, kept_from: datetime.date) -> None:
    """Read the seller again, and refuse an import whose months handled elsewhere moved since KSeF
    was read for those from `opens` to `kept_from`.

    Raises ImportRefusedError where the start date or the first month changed meanwhile.
    """
    seller.refresh_from_db()
    if (earliest(seller), seller.taxes_from) != (opens, kept_from):
        message = "Your business start date or first month changed while importing. Import again."
        raise ImportRefusedError(message)


def to_enter_sentence(to_enter: tuple[str, ...]) -> str:
    """The invoices an import leaves the seller to enter, as a sentence following another, or
    nothing where there are none."""
    if not to_enter:
        return ""
    if len(to_enter) == 1:
        return f" This invoice could not be imported. Add it yourself: {to_enter[0]}."
    return f" These could not be imported. Add them yourself: {', '.join(to_enter)}."


def left_out_sentence(count: int) -> str:
    """The invoices found in KSeF that an import left out, as a sentence following another, or
    nothing where there are none."""
    if count == 0:
        return ""
    invoices = "invoice" if count == 1 else "invoices"
    return f" Left out {count} {invoices} from other months or already in the register."


def _in_pln(sales: list[reading.Sale]) -> tuple[dict[str, tuple[decimal.Decimal, nbp.Rate | None]], set[str]]:
    """Each sale's net amount in PLN with NBP's rate it was converted at, nothing for one in PLN,
    under its KSeF number, and the KSeF numbers of those in a currency NBP's table A does not quote,
    which the seller enters. NBP is asked once for each currency and day: a month's invoices share
    the day their revenue arose.

    Raises ImportRefusedError where NBP could not be asked, or an amount is too large to enter.
    """
    rates: dict[tuple[str, datetime.date], nbp.Rate | None] = {}
    amounts = {}
    unconverted = set()
    for sale in sales:
        if sale.net is None or sale.revenue_date is None:
            continue

        rate = None
        if sale.currency != nbp.PLN:
            key = (sale.currency, sale.revenue_date)
            if key not in rates:
                rates[key] = _rate(sale, sale.revenue_date)
            rate = rates[key]
            if rate is None:
                unconverted.add(sale.ksef_number)
                continue

        amount = (sale.net * (rate.mid if rate else 1)).quantize(nbp.GROSZ, rounding=decimal.ROUND_HALF_UP)
        if max(abs(amount), abs(sale.net)) > LARGEST_AMOUNT:
            message = f"The amount of invoice {sale.number} is too large to import. Check it in KSeF."
            raise ImportRefusedError(message)
        amounts[sale.ksef_number] = (amount, rate)

    return amounts, unconverted


def _rate(sale: reading.Sale, revenue_date: datetime.date) -> nbp.Rate | None:
    """NBP's table A rate a sale in another currency is converted at, or nothing for a currency
    the table does not quote.

    Raises ImportRefusedError where NBP could not be asked.
    """
    try:
        return nbp.rate_before(sale.currency, revenue_date)
    except nbp.NoTablePublishedError:
        return None
    except nbp.RateUnavailableError as error:
        message = f"NBP's exchange rate for invoice {sale.number} could not be fetched. Try again later."
        raise ImportRefusedError(message) from error


@dataclasses.dataclass(frozen=True)
class _Held:
    """What the register holds already that an invoice in KSeF may be: the numbers and KSeF
    numbers of the invoices issued here, and of the documents entered from the other tool, typed or
    uploaded, or imported and changed since, each document's number with the KSeF numbers entered
    for it."""

    issued_numbers: frozenset[str]
    ksef_numbers: frozenset[str]
    documents: dict[str, frozenset[str]]

    def holds(self, sale: reading.Sale) -> bool:
        """Whether the register holds this invoice already.

        Raises ImportRefusedError for an invoice whose number the other tool entered under another
        KSeF number: one of the two is wrong, and only the seller can say which.
        """
        if sale.ksef_number in self.ksef_numbers or sale.number in self.issued_numbers:
            return True

        if sale.number not in self.documents:
            return False

        if self.documents[sale.number] - {""}:
            message = (
                f"Invoice {sale.number} is in the register with a different KSeF number. "
                "Correct or delete its entry, then import again."
            )
            raise ImportRefusedError(message)

        return True


def _held(seller: Seller) -> _Held:
    issued = seller.invoices.filter(state__in=Invoice.ISSUED_STATES)
    # Documents only: an FX difference names the invoice it arose on, which it does not stand for.
    # An imported entry changed since is the seller's, and kept.
    entered = seller.register_entries.filter(kind=RegisterEntry.Kind.DOCUMENT).exclude(
        source=RegisterEntry.Source.KSEF, changed=False
    )
    documents = collections.defaultdict(set)
    for document, ksef_number in entered.values_list("document", "ksef_number"):
        documents[document].add(ksef_number)

    return _Held(
        issued_numbers=frozenset(issued.values_list("number", flat=True)),
        ksef_numbers=frozenset(
            number
            for number in (
                *issued.values_list("ksef_number", flat=True),
                *entered.values_list("ksef_number", flat=True),
            )
            if number
        ),
        documents={document: frozenset(numbers) for document, numbers in documents.items()},
    )


def _imported(
    seller: Seller, sale: reading.Sale, amount: decimal.Decimal, conversion: nbp.Rate | None, rate: RyczaltRate
) -> RegisterEntry:
    """A sale as an entry, unsaved: entered on the day it was issued, as an invoice issued here is,
    and noting the services it bills. One in another currency keeps its net amount in it and the
    rate `conversion` it was converted at."""
    return RegisterEntry(
        seller=seller,
        source=RegisterEntry.Source.KSEF,
        kind=RegisterEntry.Kind.DOCUMENT,
        entered_on=sale.issued_on,
        revenue_date=sale.revenue_date,
        document=sale.number[:DOCUMENT_LENGTH],
        ksef_number=sale.ksef_number,
        buyer_country=sale.buyer_country,
        buyer_tax_id=sale.buyer_tax_id if len(sale.buyer_tax_id) <= TAX_ID_LENGTH else "",
        amount=amount,
        rate=rate.rate,
        rate_rises=rate.rises,
        note=cut("; ".join(sale.services)),
        currency=sale.currency if conversion else "",
        currency_amount=sale.net if conversion else None,
        revenue_rate=conversion.mid if conversion else None,
        revenue_rate_date=conversion.effective_date if conversion else None,
    )


def _new_payment_refusal(owed: RegisterEntry, paid_on: datetime.date, converted: Conversion) -> str:
    """What is wrong with `paid_on` as the day a document being added was paid, or nothing."""
    if not owed.currency:
        return "Leave empty for an invoice in PLN."

    if not owed.takes_payment:
        return "Leave empty for a negative amount."

    return payment_refusal(owed, paid_on) or converted.refusals.get("paid_on", "")


class PaymentRefusedError(Exception):
    """Raised where a payment date could not be recorded on an entry, saying why and what to do."""


def paid_here(seller: Seller) -> QuerySet[RegisterEntry]:
    """The seller's entries whose payment is recorded on them (`RegisterEntry.takes_payment`):
    documents for an amount owed in a currency other than PLN, the earliest first."""
    return (
        seller.register_entries.filter(kind=RegisterEntry.Kind.DOCUMENT, currency_amount__gt=0)
        .exclude(currency__in=("", nbp.PLN))
        .order_by("revenue_date", "document")
    )


def typed_differences(seller: Seller, document: str) -> QuerySet[RegisterEntry]:
    """The FX differences typed in on invoice `document`, whatever their date
    (`_difference_invoices`)."""
    differences = seller.register_entries.filter(kind=RegisterEntry.Kind.DIFFERENCE)

    return differences.filter(document=document)


def payment_refusal(entry: RegisterEntry, paid_on: datetime.date | None) -> str:
    """What is wrong with recording `paid_on` as the day the entry's invoice was paid, or nothing.
    Nothing clears a payment recorded.

    Dated from the day it was entered or its revenue arose, whichever is earlier, to today. Refused
    for an invoice that has an FX difference typed in, which would count twice.
    """
    if paid_on is None:
        return ""

    if paid_on > today_in_poland() or paid_on < entry.payable_from:
        return f"Enter a date from {entry.payable_from.day} {entry.payable_from:%B %Y} to today."

    if typed_differences(entry.seller, entry.document).exists():
        return f"Invoice {entry.document} already has an FX difference entry. Delete it, then record the payment."

    return ""


def payment_rate(entry: RegisterEntry, paid_on: datetime.date) -> nbp.Rate:
    """NBP's rate the entry's invoice paid on `paid_on` is converted at: the working day before's
    (art. 24c ust. 4 PIT).

    Raises PaymentRefusedError where NBP could not be asked or has no rate for it.
    """
    try:
        return nbp.rate_before(entry.currency, paid_on)
    except nbp.RateUnavailableError as error:
        message = _no_payment_rate(error)
        raise PaymentRefusedError(message) from error


def record_payment(entry: RegisterEntry, paid_on: datetime.date | None, rate: nbp.Rate | None) -> None:
    """Save `paid_on` as the day the entry's invoice was paid, at NBP's `rate` (`payment_rate`),
    or clear the payment where both are nothing. An entry an import replaced meanwhile is gone,
    and nothing is saved for it."""
    RegisterEntry.objects.filter(pk=entry.pk).update(
        paid_on=paid_on,
        payment_rate=rate.mid if rate else None,
        payment_rate_date=rate.effective_date if rate else None,
    )
