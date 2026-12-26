from __future__ import annotations

from typing import TYPE_CHECKING

from django import template
from django.urls import reverse
from django.utils import formats
from django.utils.html import format_html, format_html_join

from wad import nrb
from wad.calendar_utils import today_in_poland
from wad.countries import country_name
from wad.ewidencja import EntryKind
from wad.invoicing import formatted_iban
from wad.models import LineUnit, Purchase

if TYPE_CHECKING:
    import datetime
    import decimal

    from django.forms import BoundField

    from wad.models import Invoice, InvoiceLine

register = template.Library()

# What a register entry is, as a month's Ryczałt card names it before the document it is based on.
ENTRY_LABELS = {
    EntryKind.INVOICE: "Invoice",
    EntryKind.CORRECTION: "Correction",
    EntryKind.DIFFERENCE: "FX difference on",
    EntryKind.EARLIER: "Document",
}


@register.filter
def lookup(dictionary: object, key: str) -> object:
    """Look up a key in a dictionary."""
    if isinstance(dictionary, dict):
        return dictionary.get(key, "")
    return ""


@register.filter
def quantity(value: decimal.Decimal) -> str:
    """A line's quantity as a document prints it: whole, or with two decimals, or as many more of
    the six it is kept to as it has, so the buyer can multiply it by the price to its amount."""
    whole, _, fraction = f"{value.normalize():f}".partition(".")

    return f"{whole}.{fraction.ljust(2, '0')}" if fraction else whole


@register.filter
def nbp_rate(value: decimal.Decimal) -> str:
    """An NBP rate with four decimals, or as many more of the six it is kept to as it has: NBP quotes some
    currencies, such as the forint, per 100."""
    whole, _, fraction = f"{value.normalize():f}".partition(".")

    return f"{whole}.{fraction.ljust(4, '0')}"


@register.filter
def unit(line: InvoiceLine) -> str:
    """The unit of a line, as a document prints it after the quantity: 18 days, 1 day, 3 items."""
    return f"{line.unit}s" if line.unit in LineUnit and line.quantity != 1 else line.unit


@register.filter
def days_late(due: datetime.date, today: datetime.date) -> int:
    """How many days a date has gone by on `today`, none for one still to come.

    {{ month.due_on|days_late:today }}
    """
    return max((today - due).days, 0)


@register.filter
def short_date(value: datetime.date) -> str:
    """A date as tables and running text print it: 20 Nov, with the year where it is not this one
    (20 Nov 2025)."""
    written = f"{value.day} {value:%b}"
    if value.year != today_in_poland().year:
        written += f" {value.year}"

    return written


# The layout of the month a payment recorded by month alone is named by, for each layout its day
# would be written in.
MONTH_LAYOUTS = {"j M": "F", "j M Y": "F Y"}


@register.simple_tag
def paid_day(day: datetime.date | None, month_only: bool, layout: str) -> str:  # noqa: FBT001
    """The day a payment was made, in the date `layout`, or for one recorded by its month alone
    (`month_only`) that month, in the matching layout (`MONTH_LAYOUTS`). Nothing for one not made.

    {% paid_day payment.paid_on payment.month_only "j M" %}
    """
    if day is None:
        return ""

    return formats.date_format(day, MONTH_LAYOUTS[layout] if month_only else layout)


@register.simple_tag
def paid_when(day: datetime.date | None, month_only: bool, layout: str) -> str:  # noqa: FBT001
    """When a payment was made, as running text puts it after "Paid": on its day, or in its month
    for one recorded by its month alone (`paid_day`). Nothing for one not made.

    Paid {{ payment.total|money }} {% paid_when payment.paid_on payment.month_only "j M Y" %}.
    """
    if day is None:
        return ""

    return f"{'in' if month_only else 'on'} {paid_day(day, month_only, layout)}"


@register.filter
def country(code: str) -> str:
    """The name of the country a code stands for, as a document writes it."""
    return country_name(code)


@register.filter
def split(value: str, separator: str) -> list[str]:
    """Split a string by separator."""
    return value.split(separator)


@register.filter
def sentence(value: str) -> str:
    """Text from elsewhere, such as KSeF's reason for a rejection, ended with a full stop where it
    has no closing mark of its own."""
    text = value.rstrip()

    return text if text.endswith((".", "!", "?")) else f"{text}."


@register.filter
def linked(reason: str) -> str:
    """Why a month can't be filed (`vat.Reason`), each document it names linked to its page."""
    documents: tuple[Invoice | Purchase, ...] = getattr(reason, "documents", ())
    parts, rest = [], str(reason)
    for document in documents:
        bought = isinstance(document, Purchase)
        number = document.invoice_number if bought else document.number
        before, _, rest = rest.partition(number)
        url = reverse("purchase_edit" if bought else "invoice_detail", kwargs={"pk": document.pk})
        parts += [before, format_html('<a href="{}" class="link figures">{}</a>', url, number)]

    return format_html_join("", "{}", ((part,) for part in [*parts, rest]))


@register.filter
def percent(rate: decimal.Decimal) -> str:
    """A rate in percent, its decimals only where it has them: 12%, 8.5%."""
    return f"{rate.normalize():f}%"


@register.filter
def account(value: str | None) -> str:
    """A bank account number written out in the groups a transfer form breaks it into.

    Empty for nothing, which is what a form being drawn for a party that does not exist yet
    has where the stored number would be.
    """
    return nrb.formatted(value) if value else ""


@register.filter
def iban(value: str | None) -> str:
    """An IBAN written out in the groups of four it is printed in. Empty for nothing."""
    return formatted_iban(value) if value else ""


@register.filter
def as_field(field: BoundField, classes: str = "") -> str:
    """A form field's box drawn as the application's `.field`, keeping what its widget asks for,
    with any `classes` beside it.

    One in error is described by its message under it (wad/_field_error.html); Django marks it
    invalid itself.
    """
    attrs = {"class": f"w-full field {classes}".strip()}
    if field.errors:
        attrs["aria-describedby"] = f"{field.id_for_label}-error"

    return field.as_widget(attrs=attrs)


@register.filter
def as_check(field: BoundField) -> str:
    """A form's checkbox drawn as the application's `.check`, keeping what its widget asks for."""
    return field.as_widget(attrs={"class": "check"})


@register.filter
def in_fours(value: str) -> str:
    """A key to be typed in by hand, such as an authenticator app's, spaced into groups of four."""
    return " ".join(value[at : at + 4] for at in range(0, len(value), 4))


@register.filter
def entry_label(kind: EntryKind) -> str:
    """What a register entry of this kind is, put before its document."""
    return ENTRY_LABELS[kind]
