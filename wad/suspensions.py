"""The suspensions of a business, as the seller form saves them, and what else moves with them: what was
recorded for a month while it was suspended, or before it was, may no longer fit it. Nothing recorded
is deleted, and what needs another look is said."""

from __future__ import annotations

import calendar
import dataclasses
import datetime
from typing import TYPE_CHECKING

from django.db import transaction
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from wad import contributions, joining, obligations

if TYPE_CHECKING:
    import decimal
    from collections.abc import Collection, Iterable, Sequence

    from django.utils.safestring import SafeString

    from wad.models import Seller

DAY = datetime.timedelta(days=1)


@dataclasses.dataclass(frozen=True)
class _State:
    """What the seller's suspensions make of what is recorded, before or after they change."""

    # Which days of each month recorded for or handled elsewhere were suspended.
    days: dict[datetime.date, tuple[bool, ...]]
    # The months with a ZUS payment, a DRA or wakacje składkowe recorded.
    recorded: frozenset[datetime.date]
    # The months with a DRA recorded that were suspended whole.
    whole: frozenset[datetime.date]
    # The steps of Joining mid-year, where it applies.
    steps: tuple[joining.Step, ...]
    # The changes of ZUS registration recorded as filed.
    registered: dict[contributions.Change, datetime.date]
    # The revenue of suspended days, by the year of each PIT-28.
    returns: dict[int, decimal.Decimal]


def store(seller: Seller, periods: Collection[tuple[datetime.date, datetime.date | None]]) -> list[SafeString]:
    """Make `periods`, each checked (`parties.validate`), the suspensions of a stored seller, and say
    what recorded before needs another look. Nothing changes, and nothing is said, where they are the
    ones stored.

    A DRA recorded with no składka zdrowotna because its month was suspended whole loses that zero once
    the month isn't, or it would read as what the month's DRA declared. Whether the months handled
    elsewhere were paid to ZUS (`Seller.joining_zus_answer`) is asked again where any of them
    changed, as a suspended one was not asked about. The payments and DRAs recorded stay.
    """
    with transaction.atomic():
        seller.refresh_from_db()
        stored = {(each.suspended_on, each.resumed_on): each.pk for each in seller.suspensions.all()}
        if stored.keys() == set(periods):
            return []

        before = _state(seller)
        # Deleted first: one whose end changed is another row of the same first day.
        gone = [pk for period, pk in stored.items() if period not in periods]
        seller.suspensions.filter(pk__in=gone).delete()
        for suspended_on, resumed_on in periods:
            if (suspended_on, resumed_on) not in stored:
                seller.suspensions.create(suspended_on=suspended_on, resumed_on=resumed_on)
        # What was read of them is kept with the seller (`contributions.suspended`).
        seller.refresh_from_db()

        zeroed = _clear_zeros(seller, before.whole)
        _ask_again(seller, before)
        after = _state(seller)

    moved = [month for month in before.recorded if month not in zeroed and before.days[month] != _days(seller, month)]
    returns = [year for year, revenue in after.returns.items() if revenue != before.returns[year]]
    registrations = {_shown_in(seller, change) for change in before.registered if change not in after.registered}
    undone = {step.name for step in before.steps if not step.done}
    steps = [step for step in after.steps if step.required and not step.done and step.name not in undone]

    return [
        *_said(
            "Check {}. The suspended days changed after you recorded składki, a DRA or wakacje.", _months(seller, moved)
        ),
        *_said(
            "Check {}. You recorded a DRA with no składka zdrowotna for a suspended month, which it no longer is.",
            _months(seller, zeroed),
        ),
        *_said(
            "Check ZUS registration for {}. The change you filed forms for is no longer the same.",
            [(str(year), reverse("obligations", args=(seller.pk, year))) for year in sorted(registrations)],
        ),
        *_said(
            "Check your PIT-28 for {}. Your przychód while suspended changed.",
            [(str(year), reverse("tax_return_list", args=(seller.pk, year))) for year in sorted(returns)],
        ),
        *_said(
            "Your earlier months changed. Check {} in Joining mid-year.",
            [(step.name, reverse(step.url_name, args=(seller.pk,))) for step in steps],
        ),
    ]


def _state(seller: Seller) -> _State:
    declared = set(seller.contribution_declarations.values_list("month", flat=True))
    recorded = declared.union(
        seller.contribution_payments.filter(covers__isnull=False).values_list("covers", flat=True),
        seller.contribution_holidays.values_list("month", flat=True),
    )
    returns = set(seller.tax_returns.values_list("year", flat=True))

    return _State(
        days={month: _days(seller, month) for month in recorded.union(joining.earlier_months(seller))},
        recorded=frozenset(recorded),
        whole=frozenset(month for month in declared if contributions.suspended_throughout(seller, month)),
        steps=joining.progress(seller).steps if joining.applies(seller) else (),
        registered=obligations.filed_registrations(seller, contributions.changes(seller)),
        returns={year: obligations.schedule(seller, year, set()).suspended_revenue for year in returns},
    )


def _days(seller: Seller, month: datetime.date) -> tuple[bool, ...]:
    """Whether the business was suspended on each day of a month."""
    length = calendar.monthrange(month.year, month.month)[1]

    return tuple(contributions.suspended(seller, month.replace(day=day)) for day in range(1, length + 1))


def _clear_zeros(seller: Seller, months: Iterable[datetime.date]) -> list[datetime.date]:
    """Clear the zero of each DRA recorded with no składka zdrowotna for one of `months`, suspended
    whole until now, that no longer is, and say for which. One recorded for that zero alone, with no day
    it was filed, is then no record of anything, and goes."""
    ran = [month for month in sorted(months) if not contributions.suspended_throughout(seller, month)]
    zeros = seller.contribution_declarations.filter(month__in=ran, health=0)
    cleared = sorted(zeros.values_list("month", flat=True))
    zeros.filter(filed_on__isnull=True).delete()
    zeros.update(health=None)

    return cleared


def _ask_again(seller: Seller, before: _State) -> None:
    """Forget whether the months handled elsewhere were paid to ZUS where the suspended days of one of
    them changed, and in the answers set aside for other dates (`joining.set_aside`), whichever
    months those are about."""
    if any(before.days[month] != _days(seller, month) for month in joining.earlier_months(seller)):
        seller.joining_zus_answer = None
    for aside in seller.joining_set_aside:
        aside["answers"]["joining_zus_answer"] = None
    seller.save(update_fields=["joining_zus_answer", "joining_set_aside"])


def _shown_in(seller: Seller, change: contributions.Change) -> int:
    """The year whose Overview lists a change of ZUS registration."""
    return max((change.on - DAY).year, seller.taxes_from.year if seller.taxes_from else change.on.year)


def _months(seller: Seller, months: Iterable[datetime.date]) -> list[tuple[str, str]]:
    """Each month's name and page: the Overview's of its year before the first month's year, whose
    December is recorded there."""
    first = seller.taxes_from
    pages = []
    for month in sorted(months):
        if first is not None and month.year < first.year:
            page = reverse("obligations", args=(seller.pk, month.year))
        else:
            page = reverse("month", args=(seller.pk, month.year, month.month))
        pages.append((f"{month:%B %Y}", page))

    return pages


def _said(text: str, links: Sequence[tuple[str, str]]) -> list[SafeString]:
    """`text` with the pages named in it linked, or nothing where there are none."""
    if not links:
        return []

    *rest, last = [format_html('<a href="{}" class="link">{}</a>', url, name) for name, url in links]
    named = format_html("{} and {}", format_html_join(", ", "{}", [(each,) for each in rest]), last) if rest else last

    return [format_html(text, named)]
