"""The NIP, the Polish tax identifier, and what makes ten digits one."""

from __future__ import annotations

import re

# The pattern the invoice schema enforces for a Polish tax identifier, in ASCII digits: a digit
# of another script (a fullwidth four, say) is a digit to `\d` and not to the schema.
PATTERN = re.compile(r"[1-9]((\d[1-9])|([1-9]\d))\d{7}", re.ASCII)

# NIP's weights, the tenth digit being the weighted sum of the nine before it modulo 11, which
# no NIP is issued with where that comes to 10.
WEIGHTS = (6, 5, 7, 2, 3, 4, 5, 6, 7)


# What a NIP is written with besides its digits: spaces and dashes between them, as CEIDG prints
# one, and PL before them, a NIP being Poland's VAT number as well.
SEPARATORS = re.compile(r"[\s-]")
PREFIX = "PL"


def bare_nip(value: str) -> str:
    """A NIP however it was typed, without its spaces, dashes and PL prefix. Anything else in it
    is left for `valid_nip` to refuse."""
    value = value.strip()
    number = value[len(PREFIX) :] if value[: len(PREFIX)].upper() == PREFIX else value

    return SEPARATORS.sub("", number)


def valid_nip(value: str) -> bool:
    """Whether value is a NIP as the invoice schema takes one, with its check digit holding."""
    if not PATTERN.fullmatch(value):
        return False

    body, check = value[:-1], int(value[-1])
    weighted = sum(int(digit) * weight for digit, weight in zip(body, WEIGHTS, strict=True))

    return weighted % 11 == check
