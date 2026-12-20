"""What a control and a field look like, and the one place that decides each.

A page has two things to offer: something to press and something to fill in. Each kind is defined
once, in `assets/tailwind.css`: `.btn` and its modifiers, and `.field`. These tests refuse either
styled from loose utilities instead, as a difference is invisible until two land in the same row.
"""

from __future__ import annotations

import pathlib
import re
from html.parser import HTMLParser
from unittest import TestCase

from wad.tests.served import template_files

TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates"
STYLESHEET = pathlib.Path(__file__).resolve().parent.parent.parent / "assets" / "tailwind.css"

# The controls. Everything else on a page may carry these utilities - a card is entitled to a
# border and a heading to a weight - so the search is for the tags a reader presses.
#
# A `select` is one of them where it stands on its own: the year a tax page is read at is chosen
# from one, and what the reader sees is a button that opens a list. A `select` inside a form is a
# field instead, and `is_a_field` below is what tells the two apart.
CONTROLS = re.compile(r"<(?:button|a|summary|select)\b[^>]*?>", re.DOTALL)

# What the kinds are built from. A control spelling any of these out is one that has drifted:
# the border and the fill belong to `.btn-primary`, `.btn-secondary` and `.btn-danger`, and the
# underline to `.link`.
DRIFTED = {
    "bg-[#333]": "btn-primary",
    "border-transparent": "btn-primary",
    "border-[#ddd]": "btn-secondary",
    "border-[#bbb]": "btn-secondary",
    "border-red-600": "btn-danger",
    "underline": "link",
    "hover:no-underline": "link",
    "rounded-[10px]": "btn",
}

# A sidebar entry is not one of the kinds: it says which page you are on, and the fill it says
# it with is the one the primary button uses. `.nav-item` carries its geometry and the colours
# stay per entry, so the fill is expected there.
NOT_A_BUTTON = "nav-item"

# Preflight sets `border: 0`, `margin: 0` and `padding: 0` on everything and a transparent
# background on `button`, and `assets/tailwind.css` gives every control a pointer cursor. A
# control restating any of that is saying nothing, and the next one copied from it says nothing
# at greater length.
REDUNDANT = ["bg-transparent", "border-none", "cursor-pointer", "text-inherit"]

# The tags a form takes an answer from, and the answers that are not typed into a box: a checkbox
# and a radio are drawn by the browser, a file input opens a picker, and a hidden one is not on
# the page at all. None of those is a field, and none of them takes the field's border.
ANSWERS = re.compile(r"<(?:input|select|textarea)\b[^>]*?>", re.DOTALL)
NOT_A_FIELD = re.compile(r'type="(?:hidden|checkbox|radio|file)"')

# What a field is built from. The width and what the answer is written in stay at the call site;
# everything here is the box, and a field spelling any of it out has left the one definition.
FIELD_DRIFTED = ["border-[#ddd]", "py-2.5", "focus:ring-2", "focus:border-[#999]", "rounded-[10px]"]


def classes_of(tag: str) -> list[str]:
    """The class list of an opening tag, with template conditionals dropped.

    A class set by an `{% if %}` is still a class, but the tag names around it are not, so the
    tags come out and what they wrapped stays.
    """
    found = re.search(r'class="([^"]*)"', tag, re.DOTALL)
    if not found:
        return []

    return re.sub(r"\{%.*?%\}", " ", found.group(1), flags=re.DOTALL).split()


def is_a_field(classes: list[str]) -> bool:
    """Whether a tag is a box a form takes an answer from, as against a control.

    Only a `select` can be either - a `button` is always a control, an `input` always a field -
    and it says which it is by the class it carries.
    """
    return "field" in classes


class Links(HTMLParser):
    """The links of a template, as (line, classes, the classes of the elements each is in)."""

    VOID = frozenset({"br", "col", "hr", "img", "input", "link", "meta"})

    def __init__(self, source: str) -> None:
        super().__init__()
        self.found: list[tuple[int, list[str], set[str]]] = []
        self._open: list[tuple[str, list[str]]] = []
        # The template tags come out and their lines stay, so a link's line is the file's.
        self.feed(re.sub(r"\{%.*?%\}|\{#.*?#\}", lambda tag: "\n" * tag[0].count("\n") or " ", source, flags=re.DOTALL))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = str(dict(attrs).get("class") or "").split()
        if tag == "a":
            self.found.append((self.getpos()[0], classes, {each for _, outer in self._open for each in outer}))
        if tag not in self.VOID:
            self._open.append((tag, classes))

    def handle_endtag(self, tag: str) -> None:
        """Close the nearest such element, with whatever a branch of the template left open in it."""
        for depth in reversed(range(len(self._open))):
            if self._open[depth][0] == tag:
                del self._open[depth:]
                return


def controls() -> list[tuple[str, int, str, list[str]]]:
    """Every pressable tag in every template, as (file, line, tag, classes)."""
    found = []
    for path in template_files():
        source = path.read_text()
        for match in CONTROLS.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            found.append((path.name, line, match.group(), classes_of(match.group())))

    return found


class ButtonTests(TestCase):
    def test_the_kinds_are_defined(self) -> None:
        """Named here so that a rename breaks this list rather than every template quietly."""
        stylesheet = STYLESHEET.read_text()

        for kind in (".btn", ".btn-primary", ".btn-secondary", ".btn-danger", ".link"):
            assert f"\n{kind} {{" in stylesheet, f"{kind} is not defined"

    def test_no_control_spells_a_kind_out_in_utilities(self) -> None:
        """The whole point: one definition per kind, and every control pointing at it."""
        drifted = []
        for name, line, _, classes in controls():
            if NOT_A_BUTTON in classes or is_a_field(classes):
                continue
            for utility, kind in DRIFTED.items():
                if utility in classes:
                    drifted.append(f"{name}:{line} has {utility}, use {kind}")

        assert not drifted, "Controls styled by hand: " + "; ".join(drifted)

    def test_a_select_says_whether_it_is_a_field_or_a_button(self) -> None:
        """The year a tax page is read at is chosen from a select, and it is a control.

        Drawn as one by hand, it drifts from the buttons beside it in its padding, its colour and
        its fill. A select is one thing or the other and takes the classes of the one it is.
        """
        undeclared = [
            f"{name}:{line}"
            for name, line, tag, classes in controls()
            if tag.startswith("<select") and not {"btn", "field"} & set(classes)
        ]

        assert not undeclared, "Selects that are neither: " + "; ".join(undeclared)

    def test_no_control_restates_what_the_reset_already_says(self) -> None:
        found = [
            f"{name}:{line} has {utility}"
            for name, line, _, classes in controls()
            for utility in REDUNDANT
            if utility in classes
        ]

        assert not found, "Already applied to every control: " + "; ".join(found)

    def test_every_button_class_carries_the_base_with_it(self) -> None:
        """`.btn-primary` alone is a colour with no shape: the padding and the radius are `.btn`."""
        loose = [
            f"{name}:{line}"
            for name, line, _, classes in controls()
            if any(c.startswith("btn-") for c in classes) and "btn" not in classes
        ]

        assert not loose, "Add btn beside the modifier: " + "; ".join(loose)

    def test_a_button_is_one_kind(self) -> None:
        """Two kinds on one control is two answers to what pressing it does."""
        confused = [
            f"{name}:{line}"
            for name, line, _, classes in controls()
            if len({"btn-primary", "btn-secondary", "btn-danger"} & set(classes)) > 1
        ]

        assert not confused, "Pick one kind: " + "; ".join(confused)

    def test_every_link_is_visible_as_one(self) -> None:
        """Preflight strips an anchor's colour and underline, so one styled by nothing is prose.

        A link is exempt where it is a button by appearance, where an element it is in carries the
        styling for the links inside it, or where the whole element is the target.
        """
        styled = {
            "btn",
            "link",
            "nav-item",
            "header-control",
            "menu-item",
            "explainer-button",
            "hint-more",
            "tab",
            "icon-button",
        }
        # Containers that style the links inside them (the guide's chapters as the sidebar's
        # sections), and a page that is not application chrome: a document under print.
        # `_missing_bases.html` is a fragment both of whose callers wrap it in a `.notice`, so its
        # wrapper is in another file and cannot be seen from here.
        exempt_parents = {"notice", "explainer-panel", "guide-toc", "segmented"}
        exempt_files = {
            "_invoice_document.html",
            "_missing_bases.html",
        }

        # An email (account/email/, mfa/email/) carries its look in inline styles, as mail clients
        # strip classes.
        bare = []
        for path in template_files():
            if path.name in exempt_files or path.parent.name == "email":
                continue
            for line, classes, parents in Links(path.read_text()).found:
                if styled & set(classes):
                    continue
                # Anything that colours, weights or transforms the anchor is deliberate.
                if any(c.startswith(("text-", "font-", "hover:", "bg-", "block")) for c in classes):
                    continue
                if exempt_parents & parents:
                    continue
                bare.append(f"{path.name}:{line}")

        assert not bare, "Links with nothing marking them as links: " + "; ".join(bare)


def answers() -> list[tuple[str, int, str, list[str]]]:
    """Every tag a form takes a typed answer from, as (file, line, tag, classes).

    A checkbox, a radio, a file picker and a hidden input are left out: the browser draws the
    first three itself and the fourth is not on the page, so none of them is a box with a border.
    """
    found = []
    for path in template_files():
        source = path.read_text()
        for match in ANSWERS.finditer(source):
            if NOT_A_FIELD.search(match.group()):
                continue
            line = source.count("\n", 0, match.start()) + 1
            found.append((path.name, line, match.group(), classes_of(match.group())))

    return found


class FieldTests(TestCase):
    def test_the_field_is_defined(self) -> None:
        stylesheet = STYLESHEET.read_text()

        assert "\n.field {" in stylesheet, ".field is not defined"

    def test_every_answer_is_drawn_as_a_field_or_as_a_button(self) -> None:
        """A box with nothing on it is the browser's own, which is not what any other one looks
        like."""
        bare = [f"{name}:{line}" for name, line, _, classes in answers() if not {"btn", "field"} & set(classes)]

        assert not bare, "Add field: " + "; ".join(bare)

    def test_no_field_spells_the_box_out_in_utilities(self) -> None:
        """The box is the class's, so no field can lose its focus ring or its disabled fill on its own."""
        drifted = [
            f"{name}:{line} has {utility}"
            for name, line, _, classes in answers()
            for utility in FIELD_DRIFTED
            if utility in classes
        ]

        assert not drifted, "Fields styled by hand: " + "; ".join(drifted)

    def test_a_field_and_a_button_are_the_same_height(self) -> None:
        """So a row carrying both is a row, not two rows a couple of pixels apart.

        Neither can be got there by padding - their borders differ by a pixel each side, and a
        browser drawing the arrow on a select forces a line height no author rule overrides - so
        both say the height outright, and it has to be the same height.
        """
        stylesheet = STYLESHEET.read_text()
        heights = re.findall(r"^(?:\.btn|input\.field,\nselect\.field) \{\n  @apply ([^;]+);", stylesheet, re.MULTILINE)

        assert len(heights) == 2, "the button and the field no longer both state a height"
        assert all("h-9" in rule for rule in heights), f"heights have parted: {heights}"

    def test_hours_typed_into_a_day_are_18_px(self) -> None:
        """A class at the call site loses to `.field`'s own text size, so the bare field says it."""
        stylesheet = STYLESHEET.read_text()
        rule = re.search(r"^\.field\.field-bare \{ @apply ([^;]+);", stylesheet, re.MULTILINE)

        assert rule is not None, ".field.field-bare is not defined"
        assert "text-lg" in rule.group(1).split()


def tags(pattern: str) -> list[tuple[str, int, str]]:
    """Every tag in every template matching the pattern, as (file, line, tag)."""
    found = []
    for path in template_files():
        source = path.read_text()
        for match in re.finditer(pattern, source, re.DOTALL):
            line = source.count("\n", 0, match.start()) + 1
            found.append((path.name, line, match.group()))

    return found


class ChoiceTests(TestCase):
    """A select and a checkbox are drawn in the look, not by the browser.

    The browser's own select and checkbox are the one control on a page that looks like neither
    the fields beside it nor any other browser's, so each says it is drawn in the look: a select
    by `data-dropdown`, which static/js/dropdown.js draws over it, and a checkbox by `.check`.
    """

    def test_every_select_is_drawn_as_a_dropdown(self) -> None:
        bare = [f"{name}:{line}" for name, line, tag in tags(r"<select\b[^>]*>") if "data-dropdown" not in tag]

        assert not bare, "Add data-dropdown: " + "; ".join(bare)

    def test_every_checkbox_is_drawn_in_the_look(self) -> None:
        bare = [
            f"{name}:{line}"
            for name, line, tag in tags(r'<input\b[^>]*type="checkbox"[^>]*>')
            if "check" not in classes_of(tag)
        ]

        assert not bare, "Add check: " + "; ".join(bare)


# What a control holds when the whole of it is a glyph: an icon, drawn by the tag or inline, or
# the cross character, whichever a template's conditions choose. Anything left once these are
# taken out is words, and a control with words is a button.
GLYPHS = re.compile(
    r"\{%\s*icon\b.*?%\}|\{%\s*(?:if|elif|else|endif)\b.*?%\}|<svg\b.*?</svg>|&times;|\s",
    re.DOTALL,
)

# A size given to an icon button where it is used: a second size beside the one it has, under any
# variants and marked important either end, which is the form that beats the unlayered class. A
# margin places the button and is the caller's.
SIZED = re.compile(r"(?:[^:\s]+:)*!?(?:size|(?:min-|max-)?[hw]|p[xytblrse]?)-\S+")

# The classes a template hands the copy button, the one icon button taking classes from its caller.
COPY_BUTTON_CLASSES = re.compile(r'\{%\s*include\s+"wad/_copy_button\.html"[^%]*?\bbutton_class="([^"]*)"')


class IconButtonTests(TestCase):
    """A control that is a glyph alone, one size wherever it is.

    `.icon-button` is the one size, and every control drawn as a glyph alone takes it: a dialog's
    cross, a notice's, a hint, the invoice form's bin and the copy buttons.
    """

    def test_the_icon_button_is_28_px_square(self) -> None:
        stylesheet = STYLESHEET.read_text()
        rule = re.search(r"^\.icon-button \{ @apply ([^;]+);", stylesheet, re.MULTILINE)

        assert rule is not None, ".icon-button is not defined"
        assert {"h-7", "w-7"} <= set(rule.group(1).split())

    def test_every_control_that_is_a_glyph_alone_is_an_icon_button(self) -> None:
        bare = []
        for name, line, tag in tags(r"<(button|a)\b[^>]*>.*?</\1>"):
            content = tag[tag.index(">") + 1 : tag.rindex("<")]
            if not GLYPHS.sub("", content) and "icon-button" not in classes_of(tag):
                bare.append(f"{name}:{line}")

        assert not bare, "Add icon-button: " + "; ".join(bare)

    def test_a_tip_in_a_table_cell_ends_at_its_button(self) -> None:
        """A table scrolls sideways on a phone, so a tip centred on a button at a row's end reaches
        past the table's edge and scrolls it under the pointer. Each such tip is right-aligned."""
        centred = [
            f"{name}:{line}"
            for name, line, tag in tags(r"<td\b[^>]*>\s*<button\b[^>]*\bdata-tip=[^>]*>")
            if "data-tip-end" not in tag
        ]

        assert tags(r"<td\b[^>]*>\s*<button\b[^>]*\bdata-tip=[^>]*>"), "no tip in a table cell to check"
        assert not centred, "Add data-tip-end: " + "; ".join(centred)

    def test_no_icon_button_is_sized_where_it_is_used(self) -> None:
        given = [(name, line, classes) for name, line, _, classes in controls() if "icon-button" in classes]
        for path in template_files():
            source = path.read_text()
            for match in COPY_BUTTON_CLASSES.finditer(source):
                line = source.count("\n", 0, match.start()) + 1
                given.append((path.name, line, match.group(1).split()))

        sized = [
            f"{name}:{line} has {utility}"
            for name, line, classes in given
            for utility in classes
            if SIZED.fullmatch(utility)
        ]

        assert not sized, "Sized by hand: " + "; ".join(sized)

    def test_the_copy_buttons_classes_are_read_where_they_are_given(self) -> None:
        """`_copy_value.html` hands its button classes, which the check above has to see."""
        given = [
            match.group(1)
            for match in COPY_BUTTON_CLASSES.finditer((TEMPLATES / "wad" / "_copy_value.html").read_text())
        ]

        assert given == ["shrink-0 !my-0"]

    def test_the_size_check_knows_a_size_from_a_place(self) -> None:
        sizes = ("h-8", "!h-8", "h-8!", "md:hover:min-w-10", "@md:w-10!", "max-[600px]:h-8", "data-[state=open]:w-9")
        for utility in (*sizes, "[&.x]:h-8", "ps-10", "pe-2", "size-5", "p-0"):
            assert SIZED.fullmatch(utility), utility
        for utility in ("-mr-1.5", "!my-0", "ml-auto", "relative", "place-items-center", "shrink-0"):
            assert not SIZED.fullmatch(utility), utility
