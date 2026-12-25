"""What the dashboard shows: where each contract's month stands, what is waiting to be paid, and what is owed.

A card for each contract still in hand says where the month just over stands for it - nothing
invoiced yet, a draft, with KSeF, issued, late, paid - and the one thing to do next, with how
much of the contract's limit is left beneath it. A contract that has ended stays until its last
month's invoice is paid, and one that has not started yet is there so its days off can be planned.

Below the cards, every issued invoice still waiting for its money, and for a seller whose taxes
are kept here, the next month to pay and file and the dates its years carry.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from dataclasses import replace
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlencode

from django.urls import reverse

from wad import addons, joining, obligations, vat_payments, vatue
from wad.calendar_utils import compute_monthly_summary, compute_stats, month_hours, worked_in
from wad.contributions import Regime
from wad.countries import bare_vat_number
from wad.invoicing import BUYER_TYPE, Missing, contract_missing, draft_missing, missing_sentence, unfinished_lines
from wad.mail import unconfigured_mail_reason, undeliverable_reason
from wad.models import (
    POLAND,
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Delivery,
    Holiday,
    Invoice,
    InvoiceLine,
    RegisterEntry,
    Seller,
    TaxReturn,
)
from wad.services import get_holidays_for_years

if TYPE_CHECKING:
    from collections.abc import Container

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from wad.obligations import Schedule

# How near a contract's start or end has to be for its card to say when it is.
NEAR = datetime.timedelta(days=61)

PERCENT = 100

# How long before its date a month's transfers and DRA, or a year's date, are listed as coming:
# five days before the 20th leaves at least three working days, the due day counted, whatever
# holidays fall in them.
LEAD = datetime.timedelta(days=5)


@dataclasses.dataclass(frozen=True)
class Action:
    """The one thing a card offers to do next."""

    label: str
    url: str
    primary: bool = False
    # Pressing it posts to the URL, as Create invoice does, rather than following a link.
    posts: bool = False


@dataclasses.dataclass(frozen=True)
class Foot:
    """The foot of a card: how much of the contract's limit is left, or what was worked with no limit.

    Past the limit, `figure` is by how much and `over` draws it in red with the bar empty on a
    red ground, so the card keeps its height. `of` and `bar` are nothing where there is no limit.
    """

    label: str
    figure: str
    of: int | None = None
    bar: int | None = None
    over: bool = False


class Term(NamedTuple):
    """One thing said under a contract's name, an amount in its currency where it carries one."""

    text: str
    amount: decimal.Decimal | None = None
    currency: str = ""


@dataclasses.dataclass(frozen=True)
class Card:
    """One contract as the dashboard shows it: the month the card is about, and where it stands.

    `state` is one of: `calendar` (invoicing off), `starts` (not started yet), `started` (started
    after the month), `elsewhere` (invoiced elsewhere: before the seller's first month in Work Another
    Day, or its invoices can't be issued here, `Contract.invoiced_elsewhere`), `unissuable` (invoiced
    elsewhere for good: its invoices can't be issued here, and its seller's taxes are kept elsewhere),
    `registered` (its invoices can't be issued here, and the month's is in the register,
    `_registered`), `not_started` (worked, or its time not tracked, and not
    invoiced), `no_work`, `draft`, `sending`, `rejected`, `issued`, `late` and `paid`. `blocked` is
    said apart, because a month blocked for a missing detail is still not started or a draft
    underneath.
    """

    contract: Contract
    month: datetime.date
    state: str
    terms: tuple[Term, ...] = ()
    invoice: Invoice | None = None
    # What the invoice comes to with its corrections, the last of them, and what that one changed.
    total: decimal.Decimal | None = None
    correction: Invoice | None = None
    correction_difference: decimal.Decimal | None = None
    # What the month comes to in the contract's unit, and the days booked off in it.
    worked: float = 0
    off: float = 0
    # What the month would be invoiced at, where it is not invoiced yet and the contract has a rate.
    estimate: decimal.Decimal | None = None
    # What a party lacks before the month can be issued, or an issued invoice emailed.
    missing: tuple[Missing, ...] = ()
    # What the draft's lines lack (`invoicing.unfinished_lines`), which holds it back as a missing detail does.
    unfinished: str = ""
    late_days: int = 0
    # The last attempt at emailing the issued invoice, where every one failed.
    failed_delivery: Delivery | None = None
    action: Action | None = None
    foot: Foot | None = None
    first_year_days_off: int | None = None

    @property
    def blocked(self) -> bool:
        """Whether the month cannot be issued until a party's detail is added or a line filled in."""
        return bool(self.missing or self.unfinished) and self.state in {"not_started", "draft"}

    @property
    def missing_sentence(self) -> str:
        """What the parties lack, a sentence a party: "The seller has no NIP or KSeF token." Then
        what the draft's lines do."""
        return missing_sentence(self.missing, self.unfinished)


@dataclasses.dataclass(frozen=True)
class Waiting:
    """An issued invoice whose payment has not been recorded, and how far it is from its due date."""

    invoice: Invoice
    total: decimal.Decimal
    late_days: int
    days_left: int


@dataclasses.dataclass(frozen=True)
class MonthDue:
    """A seller's month to pay and file, once the month is over."""

    seller: Seller
    month: obligations.Month
    late_days: int

    @property
    def under_ulga(self) -> bool:
        return self.month.social is not None and self.month.social.regime is Regime.ULGA

    @property
    def ryczalt(self) -> obligations.Obligation:
        return self.month.obligations[0]

    @property
    def skladki(self) -> obligations.Obligation:
        return self.month.obligations[1]

    @property
    def only_dra(self) -> bool:
        """Whether the DRA is all that is left: no transfer with a figure to pay."""
        return self.month.owes_declaration and not self.month.is_declared and not self.month.is_payable


@dataclasses.dataclass(frozen=True)
class DateDue:
    """A date a year carries, or one an add-on lists (`addons.Addon.dates_due`), one line for every
    seller it falls to."""

    what: str
    # None for something to do by no date.
    on: datetime.date | None
    sellers: tuple[str, ...]
    late_days: int = 0
    # Said before the date: an application is made by the day, a return filed on it.
    by: bool = False
    # Due at once rather than by a date, as a correction is: `on` is then today, which orders it among
    # the others, and the line says it is due now.
    due_now: bool = False
    # Where the line leads, for one of an add-on's: the page it is done from.
    url: str = ""


@dataclasses.dataclass(frozen=True)
class TaxedSeller:
    """A seller whose taxes are kept here, and the years read for it."""

    seller: Seller
    # Its years still open, and last year whether open or not, earliest first. None before the
    # year of its first month in Work Another Day, and none at all without a start date.
    years: tuple[int, ...]
    open_years: frozenset[int]


@dataclasses.dataclass(frozen=True)
class TaxesDue:
    months: list[MonthDue]
    dates: list[DateDue]
    # Several sellers keep their taxes here, so each line names whose it is.
    several: bool
    # Poland's holidays could not be refreshed, so a date may not have moved off one.
    holidays_stale: bool

    @property
    def anything_due(self) -> bool:
        """Whether there is a month or a date to list."""
        return bool(self.months or self.dates)


@dataclasses.dataclass(frozen=True)
class JoiningDue:
    """A seller whose joining mid-year wizard has required steps not done, and its steps."""

    seller: Seller
    progress: joining.Progress


def joining_due(user: User) -> list[JoiningDue]:
    """The account's sellers whose joining mid-year wizard has required steps not done
    (`joining.unfinished`), for the dashboard's and the welcome page's cards. The bell and the
    reminder emails leave the wizard out."""
    found = ((seller, joining.unfinished(seller)) for seller in user.sellers.all())  # ty: ignore[missing-attribute]

    return [JoiningDue(seller, progress) for seller, progress in found if progress is not None]


def cards(user: User, today: datetime.date, month_over: datetime.date) -> list[Card]:
    """A card for each contract still in hand, about `month_over`, the latest month that is over.

    Contracts invoiced here first, then those invoiced elsewhere, then those yet to start, each
    by name.
    """
    # A contract's seller is named where more than one seller invoices.
    sellers = user.sellers.filter(invoicing_enabled=True).count()  # ty: ignore[missing-attribute]
    contracts = Contract.objects.filter(user=user).select_related("seller", "buyer").order_by("name")

    shown = [card for contract in contracts if (card := _card(contract, today, month_over, sellers)) is not None]

    return sorted(shown, key=lambda card: _rank(card.contract, today))


def _rank(contract: Contract, today: datetime.date) -> int:
    """Invoiced here, then invoiced elsewhere, then not started yet, whether invoiced or not."""
    if contract.start_date > today:
        return 2

    return 0 if contract.invoicing_enabled else 1


def _card(contract: Contract, today: datetime.date, month_over: datetime.date, sellers: int) -> Card | None:
    ended = contract.end_date < today
    # An ended contract is about its last month, once that is over.
    last = contract.end_date.replace(day=1)
    month = min(month_over, last)
    if _nothing_to_show(contract, month, ended=ended):
        return None

    base = Card(
        contract=contract,
        month=month,
        state="",
        terms=_terms(contract, today, sellers),
        foot=None if ended or contract.start_date > today else _foot(contract, today),
    )

    if contract.start_date > today:
        return replace(
            base, state="starts", action=_open_calendar(contract), first_year_days_off=_first_year_days_off(contract)
        )
    if contract.start_date > _month_end(month):
        return replace(base, state="started", action=_open_calendar(contract))

    if not contract.invoicing_enabled:
        return _worked(base, "calendar")

    invoice = _month_invoice(contract, month)
    closing = ended and month == last
    if invoice:
        card = _invoiced(base, invoice, today)
    elif closing and not contract.tracks_time and month < month_over:
        # Nothing says whether an untracked month is to be invoiced, so an ended contract's last one is
        # offered only until the month after it is over.
        card = None
    elif not contract.invoiced_elsewhere(month):
        card = _not_invoiced(base)
    elif closing:
        # An ended contract whose last month was invoiced elsewhere has nothing left to do here.
        card = None
    elif contract.unissuable and not contract.seller.keeps_taxes:
        card = _worked(base, "unissuable") if contract.tracks_time else None
    else:
        card = _worked(base, "elsewhere")
        # A month whose invoice can't be issued here, from a seller whose taxes are kept here, is
        # invoiced elsewhere and added to the register, where its taxes read it (`entries.typed_in`).
        if contract.unissuable and not contract.seller.handled_elsewhere(month):
            card = replace(card, state="registered") if _registered(contract, month) else _add_to_register(card)

    # An ended contract also leaves once there is nothing more to do about its last month: paid,
    # or issued by a seller whose payments are not recorded here. Until that month is over the
    # card is about an earlier one, and stays.
    if card is None or (closing and _settled(card)):
        return None

    return _with_corrections(card, card.invoice) if card.invoice else card


def _nothing_to_show(contract: Contract, month: datetime.date, *, ended: bool) -> bool:
    """Whether a contract has no card whatever was invoiced: with invoicing off, once it has ended or
    where its time is not tracked; and before its first month is over, where its time is not tracked and
    it is invoiced elsewhere for good, its seller's taxes kept elsewhere too."""
    if not contract.invoicing_enabled:
        return ended or not contract.tracks_time

    elsewhere = contract.unissuable and not contract.seller.keeps_taxes

    return elsewhere and not contract.tracks_time and contract.start_date > _month_end(month)


def _month_invoice(contract: Contract, month: datetime.date) -> Invoice | None:
    """The latest invoice of the contract's month, if any.

    A contract billing a buyer in Poland or a private person is invoiced elsewhere, so the drafts that
    bill one too, which can't be issued here (`Invoice.unissuable`), are passed over for an invoice
    issued before the buyer changed. They stay on the Invoices list.
    """
    invoices = contract.invoices.filter(
        corrects__isnull=True, period_start__year=month.year, period_start__month=month.month
    )

    return next(
        (
            each
            for each in invoices.prefetch_related("lines", "deliveries").order_by("-created_at")
            if not (contract.unissuable and each.state == Invoice.State.DRAFT and each.unissuable)
        ),
        None,
    )


def _settled(card: Card) -> bool:
    """Whether nothing more is to be done about the card's month: paid, without work, or issued by a
    seller whose payments are not recorded here."""
    unpayable = card.invoice is not None and not card.invoice.converts_to_pln

    return card.state in {"paid", "no_work"} or (card.state == "issued" and unpayable)


def _worked(base: Card, state: str) -> Card:
    """A card with nothing to invoice here: the month's work and days off, and its calendar."""
    contract = base.contract
    month = base.month

    return replace(
        base,
        state=state,
        worked=worked_in(contract, month.year, month.month),
        off=_days_off(contract, month),
        action=_open_calendar(contract),
    )


def _registered(contract: Contract, month: datetime.date) -> bool:
    """Whether the month's invoice to the contract's buyer is in the register: a document dated in
    the month, for more than nothing, naming the buyer's tax number however it was typed. An entry
    names no contract, so one for the buyer counts for each of the seller's contracts with that buyer,
    and one naming no buyer for each of its contracts invoiced elsewhere.

    A buyer without a tax number can't be told from another in its country, so its invoice counts as
    entered once the month has as many entries naming that country and no number as such buyers are to
    be invoiced elsewhere for it: this one, and each other with work in it, or whose time is not tracked,
    and no invoice here."""
    country = contract.buyer.country
    entered = contract.seller.register_entries.filter(
        kind=RegisterEntry.Kind.DOCUMENT,
        amount__gt=0,
        buyer_country__in=("", country),
        revenue_date__year=month.year,
        revenue_date__month=month.month,
    ).values_list("buyer_tax_id", flat=True)

    if not contract.buyer.tax_id:
        ran = contract.seller.contracts.filter(
            invoicing_enabled=True,
            start_date__lte=_month_end(month),
            end_date__gte=month,
            buyer__country=country,
            buyer__tax_id="",
        )
        others = {
            each.buyer_id
            for each in ran.exclude(buyer=contract.buyer).select_related("seller", "buyer")
            if each.unissuable
            and _month_invoice(each, month) is None
            and (not each.tracks_time or worked_in(each, month.year, month.month))
        }

        return entered.filter(buyer_country=country, buyer_tax_id="").count() > len(others)

    number = bare_vat_number(country, contract.buyer.tax_id)

    return any(not tax_id or (number and bare_vat_number(country, tax_id) == number) for tax_id in entered)


def _add_to_register(card: Card) -> Card:
    """The card asking for the month's invoice issued elsewhere, its form naming the contract's buyer
    and going back to the register of the month's year."""
    contract = card.contract
    buyer = contract.buyer
    query = urlencode({"year": card.month.year, "buyer_country": buyer.country, "buyer_tax_id": buyer.tax_id})
    url = f"{reverse('register_entry_create', kwargs={'pk': contract.seller.pk})}?{query}"

    return replace(card, action=Action("Add invoice to register", url))


def _with_corrections(card: Card, invoice: Invoice) -> Card:
    """The card's invoice as its corrections leave it: the total, the last of them and what that one changed.

    Each correction in the chain costs a query, so it is walked only for a card that is shown.
    """
    corrections = invoice.issued_corrections
    if not corrections:
        return card

    correction = corrections[-1]

    return replace(
        card,
        total=correction.gross_total,
        correction=correction,
        correction_difference=correction.gross_difference,
    )


def _terms(contract: Contract, today: datetime.date, sellers: int) -> tuple[Term, ...]:
    """What is said under the contract's name.

    Its rate, its seller where several invoice, and its start or end where near.
    """
    if not contract.invoicing_enabled:
        terms = [Term("Invoicing off")]
    elif contract.rate is not None:
        terms = [Term("an hour" if contract.tracked_in_hours else "a day", contract.rate, contract.currency)]
    else:
        terms = []

    if contract.invoicing_enabled and sellers > 1:
        terms.append(Term(contract.seller.name))

    dated = (
        ("since", contract.start_date if contract.start_date <= today < contract.start_date + NEAR else None),
        ("ends", contract.end_date if today <= contract.end_date < today + NEAR else None),
        ("ended", contract.end_date if contract.end_date < today else None),
    )
    terms.extend(Term(f"{word} {day.day} {day:%b %Y}") for word, day in dated if day is not None)

    return tuple(terms)


def _not_invoiced(base: Card) -> Card:
    contract = base.contract
    month = base.month

    worked = worked_in(contract, month.year, month.month)
    if contract.tracks_time and not worked:
        return replace(base, state="no_work")

    missing = tuple(contract_missing(contract))
    create = Action(
        "Create invoice",
        reverse("invoice_create", kwargs={"pk": contract.pk, "year": month.year, "month": month.month}),
        posts=True,
    )

    return replace(
        base,
        state="not_started",
        worked=worked,
        estimate=_estimate(contract, worked),
        missing=missing,
        action=fix(missing, contract.seller, contract.buyer) if missing else create,
    )


def _estimate(contract: Contract, worked: float) -> decimal.Decimal | None:
    """What the month's first line would come to: the work, to the hundredth, at the contract's rate."""
    if contract.rate is None:
        return None

    quantity = decimal.Decimal(str(worked)).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)

    return InvoiceLine(quantity=quantity, unit_net_price=contract.rate).net_value


def _invoiced(base: Card, invoice: Invoice, today: datetime.date) -> Card:
    page = reverse("invoice_detail", kwargs={"pk": invoice.pk})
    base = replace(base, invoice=invoice, worked=_first_line(invoice, base.contract), total=invoice.gross_total)

    if invoice.state == Invoice.State.DRAFT:
        missing = tuple(draft_missing(invoice))
        unfinished = unfinished_lines(invoice)
        action = fix_draft(invoice, missing, unfinished) if missing or unfinished else None

        return replace(
            base,
            state="draft",
            missing=missing,
            unfinished=unfinished,
            action=action
            or Action("Review and send" if invoice.goes_to_ksef else "Review and issue", page, primary=True),
        )
    if invoice.state == Invoice.State.SENDING:
        return replace(base, state="sending")
    if invoice.state == Invoice.State.REJECTED:
        return replace(base, state="rejected", action=Action("Fix and send again", page, primary=True))
    if invoice.is_paid:
        return replace(base, state="paid")

    late = invoice.converts_to_pln and invoice.due_date is not None and invoice.due_date < today
    return replace(
        _issued(base, invoice, page),
        state="late" if late else "issued",
        late_days=(today - invoice.due_date).days if late and invoice.due_date else 0,
    )


def _issued(base: Card, invoice: Invoice, page: str) -> Card:
    """What is left of an issued invoice: putting it in the buyer's hands, then recording the money.

    Emailing is the step only while the instance can send mail. A party without an address is
    sent to add it, as the invoice's page refuses to send until it has. A seller outside Poland has
    no payment to record here, the revenue not being counted in PLN.
    """
    attempts = list(invoice.deliveries.all())
    delivered = any(attempt.delivered for attempt in attempts)

    if invoice.contract.email_invoices and not delivered and not unconfigured_mail_reason():
        if undeliverable_reason(invoice):
            missing = tuple(
                Missing(party, "email address")
                for party, record in (("seller", invoice.seller), ("buyer", invoice.buyer))
                if record is not None and not record.email
            )
            if missing and invoice.seller and invoice.buyer:
                return replace(base, missing=missing, action=fix(missing, invoice.seller, invoice.buyer))
            return replace(base, action=Action("Open invoice", page))

        failed = attempts[0] if attempts else None
        return replace(base, failed_delivery=failed, action=Action("Email again" if failed else "Email to buyer", page))

    if invoice.converts_to_pln:
        return replace(base, action=Action("Record payment", page))

    return replace(base, action=Action("Open invoice", page))


def fix(missing: tuple[Missing, ...], seller: Seller, buyer: Buyer) -> Action:
    """Where to add what is missing: the party's page, the seller's first, named for the detail where there is one."""
    party = "seller" if any(detail.party == "seller" for detail in missing) else "buyer"
    url = reverse(f"{party}_edit", kwargs={"pk": seller.pk if party == "seller" else buyer.pk})

    if len(missing) == 1:
        verb = "Choose" if missing[0] == BUYER_TYPE else "Add"
        return Action(f"{verb} {missing[0].detail}", url, primary=True)

    return Action(f"Open {party}", url, primary=True)


def fix_draft(invoice: Invoice, missing: tuple[Missing, ...], unfinished: str = "") -> Action | None:
    """Where to put right what holds a draft back: a party's page, the seller's first, or its own
    form, for a detail of its own or a line's."""
    parties = tuple(each for each in missing if each.party != "invoice")
    if parties:
        if invoice.seller is None or invoice.buyer is None:
            return None
        return fix(parties, invoice.seller, invoice.buyer)

    edit = reverse("invoice_edit", kwargs={"pk": invoice.pk})
    if len(missing) == 1 and not unfinished:
        return Action(f"Add {missing[0].detail}", edit, primary=True)

    return Action("Edit", edit, primary=True)


def _first_line(invoice: Invoice, contract: Contract) -> float:
    """What the invoice bills of the contract's unit: its first line, the month's own work. 0
    without one, where it is in another unit, or where the contract's time is not tracked."""
    lines = sorted(invoice.lines.all(), key=lambda line: line.position)

    return float(lines[0].quantity) if lines and lines[0].unit == contract.unit else 0


def _open_calendar(contract: Contract) -> Action | None:
    """The way to the contract's calendar, or nothing where it has none, its time not being tracked."""
    if not contract.tracks_time:
        return None

    return Action("Open calendar", reverse("calendar", kwargs={"pk": contract.pk}))


def _days_off(contract: Contract, month: datetime.date) -> float:
    if contract.tracked_in_hours:
        return 0

    summary = compute_monthly_summary(contract, list(contract.time_off.all()))

    return next((m["time_off_days"] for m in summary if (m["year"], m["month"]) == (month.year, month.month)), 0)


def _first_year_days_off(contract: Contract) -> int | None:
    """The days off a contract not started yet has in its first year, where it has a yearly limit."""
    if contract.tracked_in_hours or contract.max_working_days is None:
        return None

    first = compute_stats(contract, [], [], [])[0]

    return first["budget"]


def _foot(contract: Contract, today: datetime.date) -> Foot | None:
    """What is left of the contract's limit now: this month's hours, or this year's days off. Nothing
    where its time is not tracked."""
    if not contract.tracks_time:
        return None

    return _hours_foot(contract, today) if contract.tracked_in_hours else _days_foot(contract, today)


def _hours_foot(contract: Contract, today: datetime.date) -> Foot:
    entries = contract.logged_hours.filter(date__year=today.year, date__month=today.month)
    hours = month_hours(contract, entries, today.year, today.month)
    name = f"{today:%B}"
    cap = hours["max_hours_per_month"]
    left = hours["hours_over_or_under"]

    if cap is None or left is None:
        return Foot(f"Hours in {name}", _number(hours["hours"]))
    if left < 0:
        return Foot(f"Over the limit in {name}", f"{_number(-left)} hours", over=True, bar=0)

    return Foot(f"Hours left in {name}", _number(left), of=cap, bar=_share(left, cap))


def _days_foot(contract: Contract, today: datetime.date) -> Foot | None:
    stats = compute_stats(contract, contract.time_off.all(), [], [])
    year = next((each for each in stats if each["year"] == today.year), None)
    if year is None:
        return None

    budget = year["budget"]
    left = year["budget_remaining"]
    if budget is None or left is None:
        return Foot(f"Working days in {today.year}", _number(year["effective_working_days"]))

    # A contract ending this year counts its days off until it ends.
    end = year["period_end"]
    period = f"in {today.year}" if end == datetime.date(today.year, 12, 31) else f"until {end.day} {end:%b %Y}"
    if left < 0:
        return Foot(f"Days off over the limit {period}", _number(-left), over=True, bar=0)

    return Foot(f"Days off left {period}", _number(left), of=budget, bar=_share(left, budget))


def _share(part: float | decimal.Decimal, whole: int) -> int:
    return round(float(part) / whole * PERCENT) if whole > 0 else 0


def _number(value: float | decimal.Decimal) -> str:
    """A count of days or hours, with a decimal only where there is one: 10, 10.5."""
    return f"{decimal.Decimal(str(value)).normalize():f}"


def _month_end(month: datetime.date) -> datetime.date:
    following = (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)

    return following - datetime.timedelta(days=1)


def waiting_for_payment(user: User, today: datetime.date) -> list[Waiting]:
    """Every issued invoice whose payment has not been recorded, the soonest due first.

    Only a seller in Poland's: a payment is recorded for an invoice whose revenue is counted in
    PLN, so one from a seller elsewhere would wait here for good.
    """
    ordered = sorted(unpaid_invoices(user), key=lambda invoice: (invoice.due_date or datetime.date.max, invoice.number))

    return [
        Waiting(
            invoice=invoice,
            total=invoice.total_after_corrections,
            late_days=max((today - invoice.due_date).days, 0) if invoice.due_date else 0,
            days_left=max((invoice.due_date - today).days, 0) if invoice.due_date else 0,
        )
        for invoice in ordered
    ]


def unpaid_invoices(user: User) -> QuerySet[Invoice]:
    """The account's issued invoices with no payment recorded, of a seller in Poland, corrections
    left out: each is counted with its corrections."""
    return (
        Invoice.objects.filter(
            user=user,
            state__in=Invoice.ISSUED_STATES,
            corrects__isnull=True,
            paid_on__isnull=True,
            seller_country=POLAND,
        )
        .select_related("contract")
        .prefetch_related("lines")
    )


def taxes_due(user: User, today: datetime.date) -> TaxesDue | None:
    """For the sellers whose taxes are kept here, the next month to pay and file, the years' dates and
    the add-ons' (`addons.Addon.dates_due`), those with no date last.

    Every year still open is read, so a month or a return left behind long ago is still what is
    offered first, and last year, whose health settlement and re-registrations are listed whether
    the year is open or not. Nothing for an account with no such seller.

    Poland's holidays are refreshed for this year and the next, which the dates still ahead fall
    in. An earlier year's are fetched only where none are kept yet, a holiday never moving once
    it has passed.
    """
    taxed = taxed_sellers(user, today)
    if not taxed:
        return None

    earliest = min((year for each in taxed for year in each.years), default=today.year)

    cached = list(Holiday.objects.filter(country_code=POLAND, year__gte=earliest, year__lt=today.year))
    unkept = sorted(set(range(earliest, today.year)) - {holiday.year for holiday in cached})
    fetched, stale = get_holidays_for_years(POLAND, [*unkept, today.year, today.year + 1])
    days = {holiday.date for holiday in (*fetched, *cached)}

    months = []
    dates: dict[tuple[str, datetime.date | None], DateDue] = {}

    for each in taxed:
        schedules = tax_schedules(each, days, today)

        # The earliest month left undone once it is over, and any month in its days before its date
        # whatever is left before it, as the bell lists them.
        undone = undone_months(each, schedules)
        months.extend(
            MonthDue(
                seller=each.seller,
                month=month,
                late_days=days_late(month.due_on, today),
            )
            for month in undone
            if (month is undone[0] and month.declarable_from <= today) or is_coming(month, today)
        )

        for schedule in schedules:
            for date in [*year_dates(schedule, today), *_monthly_dates(schedule, today)]:
                found = dates.get((date.what, date.on))
                sellers_of = (*found.sellers, each.seller.name) if found else (each.seller.name,)
                dates[(date.what, date.on)] = replace(date, sellers=sellers_of)

    of_addons = [date for addon in addons.installed() for date in addon.dates_due(user, today)]

    return TaxesDue(
        months=months,
        dates=sorted([*dates.values(), *of_addons], key=lambda date: date.on or datetime.date.max),
        several=len(taxed) > 1,
        holidays_stale=stale,
    )


def taxed_sellers(user: User, today: datetime.date) -> list[TaxedSeller]:
    """The account's sellers whose taxes are kept here, each with the years to read for it.

    The years are the open ones (`_open_years`) and last year, from the year of the seller's first
    month in Work Another Day, so a seller whose first month is this year has no last year to read.
    """
    taxed = []
    for seller in user.sellers.all():  # ty: ignore[missing-attribute]
        if not seller.keeps_taxes:
            continue

        filed = frozenset(seller.tax_returns.filter(state=TaxReturn.State.FILED).values_list("year", flat=True))
        open_years = _open_years(seller, today, filed)
        kept_from = seller.taxes_from
        last = today.year - 1
        years = {*open_years, last} if kept_from is not None and kept_from.year <= last else set(open_years)
        taxed.append(TaxedSeller(seller=seller, years=tuple(sorted(years)), open_years=frozenset(open_years)))

    return taxed


def tax_schedules(taxed: TaxedSeller, holidays: Container[datetime.date], today: datetime.date) -> list[Schedule]:
    """A taxed seller's schedules for its years, earliest first, with its dates moved off `holidays`."""
    return [obligations.schedule(taxed.seller, year, holidays, today=today) for year in taxed.years]


def undone_months(taxed: TaxedSeller, schedules: list[Schedule]) -> list[obligations.Month]:
    """Every month of the seller's open years with something left to do, earliest first.

    What `obligations.Month.is_open` asks: the DRA, or a transfer with a figure that is not
    recorded as paid, or not in full. A transfer with no figure has nothing to record. In a year
    whose PIT-28 is filed, the return settled the ryczałt, so only the DRA and the składki are
    asked for.
    """
    return [
        month
        for schedule in schedules
        if schedule.year in taxed.open_years
        for month in schedule.months
        if month.is_open
    ]


def is_coming(month: obligations.Month, today: datetime.date) -> bool:
    """Whether a month is in its days before its date, `LEAD` of them, its date included."""
    return month.due_on - LEAD <= today <= month.due_on


def _open_years(seller: Seller, today: datetime.date, returned: frozenset[int]) -> list[int]:
    """The years from the seller's first month in Work Another Day still open.

    This one, and each past year with its return, or its file where one applies, not recorded,
    with a month whose DRA or składki are not recorded, with a month's VAT-UE or JPK_V7M, or the
    correction of one, left to file, or its VAT left to pay, with a filed return that needs a
    correction or leaves something to pay not recorded as paid, or with a change of regime whose ZUS
    ZWUA and ZUS ZUA or ZZA are not recorded as filed; the filed return settles the year's ryczałt,
    but December's only once its own date has passed, until when last year is open. A year with all of
    them recorded is done, so the years settled before the first still open are not read again on every
    visit. `returned` are the years whose PIT-28 is filed.
    """
    kept_from = seller.taxes_from
    if kept_from is None:
        return []

    filed = set(seller.filings.filter(filed_on__isnull=False).values_list("year", flat=True))

    def done(year: int) -> bool:
        filings_done = year in returned and (year in filed or not obligations.lists_jpk_ewp(seller, year, today))
        return (
            filings_done
            and today > obligations.december_due(year, set())
            and _months_recorded(seller, year, kept_from)
            and not vatue.owes(seller, year, today)
            and not vat_payments.owes(seller, year, today)
            and not obligations.needs_correction(seller, year)
            and _return_paid(seller, year, today)
            and _registrations_recorded(seller, year)
        )

    return [year for year in range(kept_from.year, today.year + 1) if year == today.year or not done(year)]


def _return_paid(seller: Seller, year: int, today: datetime.date) -> bool:
    """Whether what a year's filed PIT-28 leaves to pay is recorded as paid, or it leaves nothing.

    Read off the payments recorded where they settle it (`obligations.ReturnPaid`), or fail to
    cover the balance the return states. Otherwise the return was recorded by hand, stating none,
    and the year is worked out for the figure (`obligations.DeadlineKind.RETURN_PAYMENT`).
    """
    filed = obligations.filed_return(seller, year)
    if filed is None:
        return True

    paid = obligations.return_paid(seller, year, filed)
    if paid.settled or filed.balance is not None:
        return paid.settled

    deadlines = obligations.schedule(seller, year, set(), today=today).deadlines

    return not any(
        deadline.kind is obligations.DeadlineKind.RETURN_PAYMENT and not deadline.is_settled for deadline in deadlines
    )


def _months_recorded(seller: Seller, year: int, kept_from: datetime.date) -> bool:
    """Whether every month of a past year whose PIT-28 is filed has its DRA, where one is owed,
    and its składki recorded, from the seller's first month in Work Another Day.

    Read as counts of the months each is recorded for. The monthly ryczałt is not asked for: the
    return settles the year's ryczałt, its balance being the year's tax less what was paid, and a
    month that owed no ryczałt never gets a payment. Składki recorded and since risen, by a
    corrected DRA, count as recorded: telling would mean building the schedule of every closed
    year on every visit, and the tax year's page still shows the month as due.
    """
    first = kept_from.month if kept_from.year == year else 1
    months = set(range(first, 13))
    owing = {month for month in months if datetime.date(year, month, 1) >= obligations.DRA_REQUIRED_FROM}

    # A DRA filed elsewhere, entered for its health contribution alone, has no day and was not
    # filed here.
    declarations = ContributionDeclaration.objects.filter(seller=seller, month__year=year, filed_on__isnull=False)
    declared = _months_of(declarations, "month")
    contributed = _months_of(ContributionPayment.objects.filter(seller=seller, covers__year=year), "covers")

    return owing <= declared and months <= contributed


def _registrations_recorded(seller: Seller, year: int) -> bool:
    """Whether every change of regime a year carries has its forms recorded as filed."""
    changes = obligations.registration_changes(seller, year)

    return len(obligations.filed_registrations(seller, changes)) == len(changes)


def _months_of(records: QuerySet, field: str) -> set[int]:
    """The months a year's records name in `field`."""
    return {day.month for day in records.values_list(field, flat=True)}


def registration_forms(registration: obligations.Deadline) -> str:
    """The forms a change of regime asks for, as a line of its own."""
    return f"ZUS ZWUA and {registration.joins.form}" if registration.joins is not None else registration.what


def days_late(day: datetime.date, today: datetime.date) -> int:
    """How many days ago `day` was, nothing where it has not come yet."""
    return max((today - day).days, 0)


def year_dates(schedule: obligations.Schedule, today: datetime.date) -> list[DateDue]:
    """The wakacje składkowe application, the return, or its correction, and the file still to go for a
    year the business ran in, what its filed return leaves to pay where that is not recorded as paid, last
    year's health settlement where it is a payment not recorded, and the re-registrations not
    recorded as filed."""
    found = []

    application = schedule.holiday_application
    if application is not None:
        claimed = application.on + datetime.timedelta(days=1)
        found.append(DateDue(what=f"Wakacje składkowe for {claimed:%B}", on=application.on, sellers=(), by=True))

    if not schedule.months:
        return found

    kinds = {obligations.DeadlineKind.RETURN, obligations.DeadlineKind.FILING}
    open_dates = [deadline for deadline in schedule.deadlines if deadline.kind in kinds and not deadline.is_settled]

    # The return and the file fall on the same day, so both still to go are one line. A correction is
    # due at once.
    if len(open_dates) == len(kinds) and not any(deadline.correction for deadline in open_dates):
        on = open_dates[0].on
        found.append(
            DateDue(what=f"PIT-28 and JPK_EWP for {schedule.year}", on=on, sellers=(), late_days=days_late(on, today))
        )
    else:
        found.extend(_date_due(deadline, today) for deadline in open_dates)

    found.extend(
        _date_due(deadline, today)
        for deadline in schedule.deadlines
        if deadline.kind is obligations.DeadlineKind.RETURN_PAYMENT and not deadline.is_settled
    )

    settlement = last_years_settlement(schedule, today)
    if settlement is not None:
        found.append(
            DateDue(what=settlement.what, on=settlement.on, sellers=(), late_days=days_late(settlement.on, today))
        )

    found.extend(
        DateDue(
            what=registration_forms(registration),
            on=registration.on,
            sellers=(),
            late_days=days_late(registration.on, today),
        )
        for registration in schedule.registrations
        if not registration.is_settled
    )

    return found


def _monthly_dates(schedule: obligations.Schedule, today: datetime.date) -> list[DateDue]:
    """Each month's VAT-UE, and an active VAT payer's JPK_V7M and VAT, not filed or paid yet once the
    month is over, and each correction a filed month needs, which is due at once and so never late."""
    return [
        _date_due(deadline, today)
        for month in schedule.months
        for deadline in month.deadlines
        if not deadline.is_settled and today >= month.declarable_from
    ]


def _date_due(deadline: obligations.Deadline, today: datetime.date) -> DateDue:
    """An open date as the dashboard lists it: a correction as due today, and so never late."""
    on = today if deadline.correction else deadline.on

    return DateDue(what=deadline.what, on=on, due_now=deadline.correction, sellers=(), late_days=days_late(on, today))


def last_years_settlement(schedule: obligations.Schedule, today: datetime.date) -> obligations.Deadline | None:
    """The year's rozliczenie składki zdrowotnej, where the year is last year and the settlement a
    payment not recorded yet, or one with no figure until a DRA filed elsewhere is entered, which
    the year's page says. Nothing for an older year: read off every open year, a settlement never
    recorded would stand for good."""
    if schedule.year != today.year - 1 or not schedule.settlement_due:
        return None

    settlement = next(each for each in schedule.deadlines if each.kind is obligations.DeadlineKind.SETTLEMENT)

    return None if settlement.is_settled else settlement
