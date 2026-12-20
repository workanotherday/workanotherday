"""How an amount is written, and the one place that decides it.

Not the reader's locale, and the tests say why: an invoice is a document two parties read as one
document, and digits that regroup themselves per browser would make two of it. What the server
prints and what the live preview prints therefore have to be the same string, which
`OneConventionTests` checks.
"""

from __future__ import annotations

import decimal
import pathlib
import re
from unittest import TestCase

from wad.templatetags.money import GAP, magnitude, money
from wad.tests.served import template_files

D = decimal.Decimal

STATIC = pathlib.Path(__file__).resolve().parent.parent.parent / "static"

# What `_coloured_by_sign` walks a template by: its if tags, and the red and green text classes.
SIGN_COLOUR_TOKENS = re.compile(r"\{% (if|elif|else|endif)\b([^%]*)%\}|text-(?:red|green)-")
SIGN_CONDITION = re.compile(r"[<>] 0$")

# Tags that never hold anything, so one of them is never what an amount is written inside.
VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "source"}
# An amount in an attribute's value, such as an option's data-money, which is read by a script
# rather than printed, and so wraps nowhere.
IN_ATTRIBUTE = re.compile(r'="[^"]*\|money[^"]*"')


class MoneyTests(TestCase):
    def test_thousands_are_grouped_in_threes(self) -> None:
        assert money(D("1234567.05")) == f"1{GAP}234{GAP}567.05"

    def test_the_groups_are_parted_by_a_thin_space(self) -> None:
        """Asserted as the codepoint, because every candidate is invisible on the page.

        They differ only in width and in whether a line may break at them, and this one is three
        quarters of a word space. A line may break at it, which is what `.money` is for.
        """
        assert GAP == "\u2009"
        assert money(D("1000")) == f"1{GAP}000.00"

    def test_the_decimals_are_parted_by_a_dot(self) -> None:
        """A comma here is what a reader outside Poland takes for the grouping mark."""
        assert money(D("1234.05")).endswith(".05")

    def test_the_decimals_are_always_there(self) -> None:
        """A column where some rows carry them and some do not does not read as a column.

        There is no way to ask for fewer. A figure the statute rounds to whole złote - the
        ryczałt under art. 63 § 1, the revenue thresholds art. 81 ust. 2e states - is a whole
        number already, and printing its two zeros states it rather than inventing anything.
        """
        assert money(D(4727)) == f"4{GAP}727.00"
        assert money(D("0")) == "0.00"
        assert money(D("300000")) == f"300{GAP}000.00"

    def test_halves_round_up(self) -> None:
        assert money(D("8532.145")) == f"8{GAP}532.15"

    def test_a_negative_amount_keeps_its_sign(self) -> None:
        """A negative exchange difference reduces revenue, and reads as one that does."""
        assert money(D("-1000")) == f"-1{GAP}000.00"

    def test_a_magnitude_drops_the_sign_and_keeps_the_rest(self) -> None:
        """For a line of a sum, whose operator carries the sign."""
        assert magnitude(D("-1000")) == f"1{GAP}000.00"
        assert magnitude(D("1000")) == f"1{GAP}000.00"

    def test_nothing_is_not_zero(self) -> None:
        """A figure that was never established has to look unlike one that came to nothing."""
        assert money(None) == ""
        assert money("") == ""

    def test_an_amount_no_float_can_hold_is_printed_as_stored(self) -> None:
        """Formatted from the Decimal, so the digits are the ones the database holds."""
        assert money(D("12345678901234.56")) == f"12{GAP}345{GAP}678{GAP}901{GAP}234.56"

    def test_something_that_is_not_a_number_is_passed_through(self) -> None:
        """A template filter that raises takes the whole page down with it."""
        assert money("n/a") == "n/a"


class OneConventionTests(TestCase):
    """The server and the browser have to write an amount the same way.

    The browser writes only the total an invoice's form keeps as lines are typed, and the setup
    wizard's Check step. Intl.NumberFormat would follow the reader's locale, so neither uses it.
    """

    def test_the_forms_total_parts_the_groups_with_the_mark_the_server_writes(self) -> None:
        """Read off `GAP` rather than spelled out, so moving the convention moves this with it
        instead of leaving the form behind on another mark."""
        source = (STATIC / "js" / "invoice-form.js").read_text()

        assert rf"/\B(?=(\d{{3}})+(?!\d))/g, '\u{ord(GAP):04x}'" in source

    def test_the_forms_total_has_two_decimals(self) -> None:
        source = (STATIC / "js" / "invoice-form.js").read_text()

        assert "padStart(2, '0')" in source

    def test_every_amount_is_printed_inside_an_element_that_does_not_wrap(self) -> None:
        """The gap between two groups is breakable, so the element around it has to hold it.

        `.money` is what carries `white-space: nowrap`, and an amount printed outside one is an
        amount free to arrive as two numbers with a line end between them. Checked against the
        template sources, because the split only shows up at the column widths that provoke it.
        """
        loose = []
        for path in template_files():
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if "|money" not in IN_ATTRIBUTE.sub('=""', line):
                    continue
                if not self._enclosing_tag_holds_amounts(path, number):
                    loose.append(f"{path.name}:{number}")

        assert not loose, 'Print these inside an element with class="money": ' + "; ".join(loose)

    def test_no_amount_is_coloured_by_its_sign(self) -> None:
        """The sign says which way an amount goes. Red and green are status colours, wrong and
        done, and an exchange loss or a lowered total is neither. Caught as a class added by the
        condition and as an element of its own in either branch of it."""
        coloured = []
        for path in template_files():
            coloured += [f"{path.name}:{line}" for line in _coloured_by_sign(path.read_text())]

        assert not coloured, "Coloured by sign: " + "; ".join(coloured)

    def test_the_sign_colour_check_catches_a_class_and_an_element(self) -> None:
        """Every way a template could do it, on a later line or past an inner if, and not a colour
        that waits for the condition to end or follows a condition that is not on a sign."""
        added = '<span class="money{% if x < 0 %} text-red-700{% endif %}">'
        branched = '{% if x < 0 %}{{ x }}{% else %}<span class="money text-green-700">{{ x }}</span>{% endif %}'
        below = '{% if x < 0 %}\n    <span class="money text-red-700">{{ x }}</span>\n{% endif %}'
        nested = '{% if x > 0 %}\n{% if y %}y{% endif %}\n<span class="text-red-700">{{ x }}</span>\n{% endif %}'
        after = '{% if x < 0 %}-{% endif %}\n<span class="text-red-700">late</span>'
        status = '{% if over %}<span class="text-red-700">{{ x }}</span>{% endif %}'

        assert _coloured_by_sign(added) == [1]
        assert _coloured_by_sign(branched) == [1]
        assert _coloured_by_sign(below) == [2]
        assert _coloured_by_sign(nested) == [3]
        assert _coloured_by_sign(after) == []
        assert _coloured_by_sign(status) == []

    @staticmethod
    def _enclosing_tag_holds_amounts(path: pathlib.Path, number: int) -> bool:
        """Whether the innermost element still open where line `number` prints an amount carries
        the `money` class.

        Read backwards from the amount itself rather than from the end of its line, so that a cell
        opening and closing on one line is not read as closed before the amount inside it. Template
        tags come out first, so that a `>` inside an `{% if %}` is not mistaken for the end of an
        opening tag - which is how a class list built by a condition goes missing.
        """
        lines = [IN_ATTRIBUTE.sub('=""', re.sub(r"\{%.*?%\}", "", line)) for line in path.read_text().splitlines()]
        lines[number - 1] = lines[number - 1].split("|money")[0]

        depth = 0
        for line in reversed(lines[:number]):
            for match in reversed(list(re.finditer(r"<(/?)(\w+)([^>]*?)(/?)>", line))):
                closing, tag, attributes, self_closing = match.groups()
                if tag in VOID_TAGS or self_closing:
                    continue
                if closing:
                    depth += 1
                elif depth:
                    depth -= 1
                else:
                    classes = re.search(r'class="([^"]*)"', attributes)
                    return bool(classes) and "money" in classes.group(1).split()

        return False

    def test_no_template_prints_an_amount_any_other_way(self) -> None:
        """`stringformat:".2f"` prints 119596.79 rather than a grouped figure."""
        found = [
            f"{path.name}:{number}"
            for path in template_files()
            for number, line in enumerate(path.read_text().splitlines(), start=1)
            if re.search(r'stringformat:"\.\d?f"', line)
        ]

        assert not found, "Use the money filter instead: " + "; ".join(found)


def _coloured_by_sign(source: str) -> list[int]:
    """The lines of a template where text turns red or green inside a condition on a sign.

    The if tags are followed with their nesting, so a branch of a condition on `< 0` or `> 0`
    runs to that condition's own endif, past any if inside it, and a colour anywhere in it
    counts - a class the condition adds, or an element of its own in either branch.
    """
    lines = []
    open_conditions: list[bool] = []
    for match in SIGN_COLOUR_TOKENS.finditer(source):
        tag, condition = match.group(1), match.group(2).strip() if match.group(2) else ""
        if tag == "if":
            open_conditions.append(bool(SIGN_CONDITION.search(condition)))
        elif tag == "elif":
            open_conditions[-1] = open_conditions[-1] or bool(SIGN_CONDITION.search(condition))
        elif tag == "endif":
            open_conditions.pop()
        elif tag is None and any(open_conditions):
            lines.append(source.count("\n", 0, match.start()) + 1)

    return lines
