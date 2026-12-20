"""PKD codes, of the Polish classification of activities a business registers its trades under in
CEIDG: the classification's versions, and how a code is written.

A code is a division (two digits, 62), a group (a third, 62.1), a class (a fourth, 62.10) or a
subclass (a class and a letter, 62.10.B). GUS writes it with dots and CEIDG without ("6210B"), so a
code is compared without them.
"""

from __future__ import annotations

import re

# PKD 2007, and PKD 2025, which every business registered in CEIDG is in by 31 January 2027.
VERSIONS = ("2007", "2025")

# A code written without dots.
CODE = re.compile(r"\d{2}(\d(\d[A-Z]?)?)?", re.ASCII)


def bare(code: str) -> str:
    """A code as CEIDG writes it: without dots or spaces, its letter in capitals."""
    return re.sub(r"[.\s]", "", code).upper()


def valid(code: str) -> bool:
    """Whether a code, written either way, is one of a division, a group, a class or a subclass."""
    return CODE.fullmatch(bare(code)) is not None
