"""Reading an email about an account: its HTML version, and what that version says and loads."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.core.mail import EmailMessage


class _Reader(HTMLParser):
    """The words of an HTML document as a reader sees them, and every address it names."""

    def __init__(self) -> None:
        super().__init__()
        self.words: list[str] = []
        self.addresses: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        self.addresses.extend(value or "" for name, value in attrs if name in {"href", "src", "srcset", "background"})

    def handle_data(self, data: str) -> None:
        self.words.append(data)


def html_of(message: EmailMessage) -> str:
    """The message's HTML version: its one alternative to the text body, which stays the body."""
    alternatives = getattr(message, "alternatives", [])
    assert len(alternatives) == 1, f"{len(alternatives)} alternatives"
    content, mimetype = alternatives[0]
    assert mimetype == "text/html"
    assert message.content_subtype == "plain"

    return str(content)


def words_of(document: str) -> str:
    """What the HTML says, its whitespace collapsed: the text of every element, with the
    comments Outlook reads left out."""
    reader = _Reader()
    reader.feed(document)

    return " ".join("".join(reader.words).split())


def addresses_of(document: str) -> list[str]:
    """Every address the HTML links to or loads from, as attributes and as CSS's url()."""
    reader = _Reader()
    reader.feed(document)

    return reader.addresses + re.findall(r"url\(([^)]*)\)", document)
