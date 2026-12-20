"""A figure typed into a form, read by the same rule wherever a form asks for one.

Each form first takes out what it lets a figure carry besides, such as grouping spaces or a
decimal comma, and then holds what comes back to its own range and places.
"""

import decimal
import re

# ASCII digits with a point, and a minus sign read so a form can refuse it as one. Decimal reads
# more: "1e3" as 1000, "1_000", "NaN", "Infinity" and other scripts' digits, none of which a person
# typing an amount means. NaN and Infinity would also store happily and then raise on the arithmetic
# that draws a document, turning one bad submission into an invoice nobody can open again.
FIGURE = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")

# Longer than any figure meant. Arithmetic raises on one of a million digits.
LONGEST = 100


def read(typed: str) -> decimal.Decimal | None:
    """The figure typed, or nothing where it is not one."""
    typed = typed.strip()

    return decimal.Decimal(typed) if len(typed) <= LONGEST and FIGURE.fullmatch(typed) else None
