import decimal

import pytest

from wad import figures

D = decimal.Decimal


@pytest.mark.parametrize(
    ("typed", "read"),
    [("1234.56", D("1234.56")), ("-5", D("-5")), ("5.", D("5")), (".5", D("0.5")), (" 7 ", D("7"))],
)
def test_digits_with_a_point_are_a_figure(typed: str, read: decimal.Decimal) -> None:
    assert figures.read(typed) == read


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "abc",
        "1e3",
        "1E3",
        "4e-2",
        "1_000",
        "+5",
        "1.2.3",
        "NaN",
        "sNaN",
        "Infinity",
        "inf",
        "\u0661\u0662",
        "9" * 101,
    ],
)
def test_anything_else_is_not(typed: str) -> None:
    """Decimal reads exponents, underscores, NaN, Infinity and other scripts' digits, none of which
    a person typing an amount means."""
    assert figures.read(typed) is None
