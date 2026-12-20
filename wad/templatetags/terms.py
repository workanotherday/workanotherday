"""The glossary's terms marked in a page's text, as the guide's chapters mark them (wad/guide).

The base template marks the whole page of everyone logged in (wad/base.html). A page without the
sidebar marks what it names, its markup included:

    <li>{% terms %}Ryczałt and składki, each month{% endterms %}</li>
    <div>{% terms %}<p>File the DRA in <a href="https://www.zus.pl/">eZUS</a>.</p>{% endterms %}</div>

Each term is marked at its first use inside the tag, and afresh in each card and dialog, which are
read on their own. Left as written: what a button cannot sit in (a link, another button), figures
and codes, an invoice, a hint's, an explainer's or another term's panel, a field's error, what only a screen reader
meets, and what is inside an element with `data-unmarked`. So is the term written in `skip`, for
one whose mark in every cell of a table would be noise:

    {% terms skip="VAT" %}{{ cell.text }}{% endterms %}

A label is marked when the term's button cannot be taken for the field it names: when it names one
by `for`, or holds one before the text. Pressed, the term leaves the field as it is.

A tag inside another marks its own text afresh, as for one of two sentences shown in turn, and the
other does not mark its terms again after it. With `when` false, nothing is marked.

The panels are numbered across the page, so a page may hold as many as it needs; a part of a page
drawn by itself, to be put into one, gives its own a `prefix`. static/js/terms.js opens and closes
them.
"""

from __future__ import annotations

import html
import itertools
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING, NamedTuple, cast
from xml.etree.ElementTree import tostring

from django import template
from django.utils.safestring import mark_safe

from wad import guide

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from django.utils.safestring import SafeString

register = template.Library()

UNMARKED = frozenset(
    {"a", "button", "code", "option", "pre", "script", "select", "style", "summary", "svg", "textarea"}
)
UNMARKED_CLASSES = frozenset(
    {"explainer", "field-error", "figures", "hint", "invoice-page", "money", "sr-only", "term"}
)
UNMARKED_ROLES = frozenset({"button", "link"})
VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})


@dataclass
class OpenElement:
    """An element whose end is still to come."""

    tag: str
    unmarked: bool
    # A label naming no field by `for`, before the field it holds: it would name the term's button.
    awaits_field: bool
    # Whether it is a marked term's words, and the terms marked before it, around it.
    is_term: bool
    seen_outside: set[str]


class Text(NamedTuple):
    """A run of text, or a reference (&nbsp;), which is written whole or not at all."""

    says: str
    written: str
    is_reference: bool


class TermMarker(HTMLParser):
    """The markup as written, the glossary's terms in its text marked where they may be."""

    def __init__(self, skipped: Iterable[str], ids: Iterator[str]) -> None:
        # References are handed over apart from the text around them, to be written as they came.
        super().__init__(convert_charrefs=False)
        self.skipped = frozenset(skipped)
        self.seen = set(self.skipped)
        self.ids = ids
        self.open: list[OpenElement] = []
        self.written: list[str] = []
        # The text that may be marked since the last tag.
        self.text: list[Text] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._write(self.get_starttag_text() or "")
        if tag in VOID:
            if tag == "input":
                for element in self.open:
                    element.awaits_field = False
            return

        named = dict(attrs)
        classes = set((named.get("class") or "").split())
        self.open.append(
            OpenElement(
                tag=tag,
                unmarked=(
                    tag in UNMARKED
                    or bool(classes & UNMARKED_CLASSES)
                    or named.get("role") in UNMARKED_ROLES
                    or named.get("aria-hidden") == "true"
                    or "data-unmarked" in named
                ),
                awaits_field=tag == "label" and not named.get("for"),
                is_term="term-written" in classes,
                seen_outside=self.seen,
            )
        )
        if "card" in classes or tag == "dialog":
            self.seen = set(self.skipped)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        self._write(self.get_starttag_text() or "")

    def handle_endtag(self, tag: str) -> None:
        self._write(f"</{tag}>")
        # An element left open inside this one closes with it.
        for depth in range(len(self.open) - 1, -1, -1):
            if self.open[depth].tag == tag:
                self.seen = self.open[depth].seen_outside
                del self.open[depth:]
                break

    def handle_data(self, data: str) -> None:
        self._handle_text(Text(data, data, is_reference=False))

    def handle_entityref(self, name: str) -> None:
        self._handle_reference(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._handle_reference(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self._write(f"<!--{data}-->")

    def marked(self, content: str) -> str:
        """The content, its terms marked."""
        self.feed(content)
        self.close()
        self._write("")

        return "".join(self.written)

    def _handle_reference(self, reference: str) -> None:
        self._handle_text(Text(html.unescape(reference), reference, is_reference=True))

    def _handle_text(self, text: Text) -> None:
        if self.open and self.open[-1].is_term:
            # Marked by a tag inside this one, before what contains it closed.
            term = guide.term_written(text.says)
            if term is not None:
                self.seen.add(term.anchor)

        if any(element.unmarked or element.awaits_field for element in self.open):
            self.written.append(text.written)
        else:
            self.text.append(text)

    def _write(self, markup: str) -> None:
        """Write the text gathered, its terms marked, and the markup after it."""
        text = "".join(piece.says for piece in self.text)
        end = 0
        for term, match in guide.new_terms(text, self.seen):
            element = guide.term_element(term, match, next(self.ids))
            self.written.append(self._source(end, match.start()))
            self.written.append(tostring(element, encoding="unicode", method="html"))
            end = match.end()
        self.written.append(self._source(end, len(text)))
        self.written.append(markup)
        self.text.clear()

    def _source(self, start: int, end: int) -> str:
        """The text gathered as it is written, between two places in what it says."""
        written = []
        place = 0
        for piece in self.text:
            if not piece.is_reference:
                # The part of the run between them, if any.
                written.append(piece.written[max(start - place, 0) : max(end - place, 0)])
            elif start <= place < end:
                written.append(piece.written)
            place += len(piece.says)

        return "".join(written)


@register.simple_block_tag(takes_context=True)
def terms(
    context: template.Context, content: str, *, skip: str = "", when: object = True, prefix: str = ""
) -> SafeString:
    """Mark the glossary's terms in everything up to {% endterms %}, but the one written in `skip`."""
    if not when:
        return mark_safe(content)  # noqa: S308

    # Kept in the page's own scope of the render context: the one its render opens above the base,
    # which its included templates share and which closes once the page is drawn. The stubs type
    # the scopes by Django's own entries alone.
    numbers = context.render_context.dicts[1].setdefault("terms", itertools.count(1))  # ty: ignore[no-matching-overload]
    ids = (f"{prefix}term-{number}" for number in cast("Iterator[int]", numbers))
    skipped = guide.term_written(skip) if skip else None

    # The content arrives rendered, every variable in it escaped.
    return mark_safe(TermMarker([skipped.anchor] if skipped else [], ids).marked(content))  # noqa: S308
