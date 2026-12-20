"""The longest text each field takes, which SQLite does not hold a column to."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import models

if TYPE_CHECKING:
    from collections.abc import Mapping

# For a column that states no length: several lines, such as a party's other tax numbers.
LONGEST_TEXT = 1000


def longest(model: type[models.Model], name: str) -> int:
    """The longest text a column states it holds."""
    field = model._meta.get_field(name)  # noqa: SLF001

    return (field.max_length if isinstance(field, models.Field) else None) or LONGEST_TEXT


def refusal(text: str, most: int) -> str:
    """What to enter in a field sent longer than `most`, or nothing."""
    return f"Enter at most {most} characters." if len(text) > most else ""


def refusals(model: type[models.Model], fields: Mapping[str, object]) -> dict[str, str]:
    """What to enter in each field too long for its column, of a form read into `fields`."""
    return {
        name: message
        for name, text in fields.items()
        if isinstance(text, str) and (message := refusal(text, longest(model, name)))
    }
