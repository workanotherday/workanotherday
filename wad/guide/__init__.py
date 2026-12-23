"""The user guide: one chapter per Markdown file in this directory, rendered into the guide's page.

What the application works out and how, and what is done outside it, for anyone to read, logged in
or not. A chapter is ordinary Markdown with tables, fenced code and raw HTML, and a few rules of
the guide's own:

- Every section is a `##` heading and names its anchor, `## Paying {#paying}`, as does a `###`
  heading inside it and a `####` heading inside that. The anchors are what a card's hint links
  to, so they stay as they are once linked; the chapters' list shows the `##` ones.
- Another chapter is linked by its address, `/guide/ksef/#token`; a section of the same chapter by
  its anchor alone. An outside source is linked from the words of the sentence it backs, and opens
  in a new tab.
- A screenshot of the application is an image alone in its paragraph, its address `screenshot:`
  and its name, its text what it shows: `![The tax year's Overview](screenshot:taxes-year)`. The
  picture is static/screenshots/<name>.webp, which `make screenshots` takes; a name with no picture
  is drawn as nothing.
- The glossary's terms (wad/glossary.py) are marked where a section first uses each. The glossary
  is a page of its own, /glossary/, drawn from it as the guide draws a chapter (`render_glossary`).
- What holds only on the demo (WAD_DEMO) is written inside `<div class="on-demo" markdown>`, and
  what holds everywhere else inside `<div class="off-demo" markdown>`, each with a blank line
  after the opening tag and before the closing one. Each is drawn only where it holds. So is what
  holds only where there is an address to write to, inside `<div class="with-support" markdown>`, where
  accounts have a daily email limit, inside `<div class="with-email-limit" markdown>`, and where the
  instance sends email or does not, inside `with-email` or `without-email`:
  `{{ support }}`, the address, is inside the first.
  A block given several of them is drawn where all hold.
- `{{ mcp_address }}` is where an AI assistant connects to this instance, `{{ mcp_name }}` the name
  it is added under, the demo's its own so that both can be added, and `{{ tools }}` the tools it
  finds there, drawn from the catalogue (wad/mcp/tools.py).
- What an add-on says goes where a chapter names the place, `{{ addons account-bell }}`, on a line of its own or
  in a sentence, and is nothing without one (`addons.Addon.guide_part`).
"""

from __future__ import annotations

import functools
import itertools
import re
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from xml.etree.ElementTree import Element, SubElement

from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import SafeString, mark_safe
from markdown import Markdown
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor
from PIL import Image

from wad import addons, glossary
from wad.mail import mail_available
from wad.mcp import tools
from wad.templatetags.icons import icon

if TYPE_CHECKING:
    from collections.abc import Iterator

CHAPTERS_DIR = Path(__file__).parent

# A place in a chapter for what the add-ons say, on a line of its own or in a sentence.
ADDONS_PLACE = re.compile(
    r"^(?P<indent>[ \t]*)\{\{ addons (?P<line>[\w-]+) \}\}[ \t]*\n|\{\{ addons (?P<inline>[\w-]+) \}\}", re.MULTILINE
)

# The glossary's terms are not marked inside these: a heading, a link, code, a table's heading.
UNMARKED = frozenset({"a", "button", "code", "figure", "h1", "h2", "h3", "h4", "pre", "th"})


class Chapter(NamedTuple):
    """A chapter: the file it is written in, which names its address too, its title in the list, and
    what a search engine shows of it."""

    name: str
    title: str
    description: str

    @property
    def url(self) -> str:
        if self == CHAPTERS[0]:
            return reverse("guide")
        return reverse("guide_chapter", kwargs={"name": self.name})


CHAPTERS = (
    Chapter(
        "start",
        "Getting started",
        "Setting up Work Another Day for your JDG and your contracts, from Poland or another country, and what "
        "to do each month.",
    ),
    Chapter(
        "starting-a-jdg",
        "Starting a JDG",
        "Registering a JDG in Poland as a foreigner, explained in English: who may, PESEL, CEIDG, ryczałt, ZUS, "
        "VAT-UE and KSeF.",
    ),
    Chapter(
        "contracts",
        "Contracts and days off",
        "Billing by the day or by the hour, a limit on days off, both countries' public holidays and your rate.",
    ),
    Chapter(
        "invoices",
        "Invoices",
        "Issuing invoices to clients abroad: numbers, reverse charge, przychód in PLN, payments, reminders and "
        "corrections.",
    ),
    Chapter(
        "ksef",
        "KSeF",
        "KSeF in English: who must use it, how to get a token, and sending invoices for clients abroad.",
    ),
    Chapter(
        "taxes",
        "Taxes",
        "Ryczałt, składki, the DRA in ePłatnik, VAT-UE, PIT-28 and JPK_EWP for a JDG, explained in English.",
    ),
    Chapter(
        "assistants",
        "AI assistants",
        "Connect Claude, Codex, Cursor or another AI assistant to your contracts, invoices and taxes through MCP, and "
        "what it can do.",
    ),
    Chapter(
        "account",
        "Your account and privacy",
        "Two-factor sign-in, AI assistants, calendar subscription, email reminders, export and deleting your account.",
    ),
)


class Section(NamedTuple):
    """A `##` section of a chapter, as the chapters' list names it."""

    anchor: str
    title: str


class Page(NamedTuple):
    html: SafeString
    sections: list[Section]


def chapter_named(name: str) -> Chapter | None:
    """The chapter at /guide/<name>/: any but the first, which is the guide's own address."""
    return next((chapter for chapter in CHAPTERS[1:] if chapter.name == name), None)


def source_of(name: str) -> str:
    """A chapter's Markdown, with what the add-ons say in it."""
    return fill_places((CHAPTERS_DIR / f"{name}.md").read_text(encoding="utf-8"))


def fill_places(source: str) -> str:
    """Put what the add-ons say in its places. On a line of its own a place may be indented, as what is put
    there then is, and the line is left out where nobody fills it."""

    def filled(place: re.Match[str]) -> str:
        name = place["line"] or place["inline"]
        parts = [addon.guide_part(name).strip("\n") for addon in addons.installed()]
        said = "\n".join(part for part in parts if part)

        return f"{textwrap.indent(said, place['indent'])}\n" if said and place["line"] else said

    return ADDONS_PLACE.sub(filled, source)


def render(chapter: Chapter, origin: str) -> Page:
    """The chapter as HTML, and its sections, for the instance at this origin."""
    source = source_of(chapter.name)
    drawn = {
        # Where an AI assistant connects: this instance, as a token it creates works nowhere else.
        "{{ mcp_address }}": f"{origin}{reverse('mcp')}",
        "{{ mcp_name }}": "wad-demo" if settings.DEMO else "wad",
        "{{ tools }}": _tools_tables(),
    }
    for mark, value in drawn.items():
        source = source.replace(mark, value)

    page = render_markdown(source, marks_terms=True)

    # The address after Markdown has read the text, which would take an underscore in it for emphasis.
    return page._replace(html=mark_safe(page.html.replace("{{ support }}", escape(settings.SUPPORT_EMAIL))))  # noqa: S308


def render_glossary() -> Page:
    """The glossary's page below its title, and its sections: one to each band, none of its terms marked."""
    return render_markdown(_glossary_entries(), marks_terms=False)


def render_markdown(source: str, *, marks_terms: bool) -> Page:
    """A chapter's Markdown as the guide draws it, the glossary's terms marked if asked."""
    # A chapter keeps words together with &nbsp;, which Markdown would set aside as markup, out of
    # reach of the terms, so it is read as the space it is: ZUS&nbsp;ZZA is still ZUS ZZA.
    source = source.replace("&nbsp;", "\N{NO-BREAK SPACE}")

    extension = GuideExtension(marks_terms=marks_terms)
    # A Markdown instance holds the state of one conversion, so each page gets its own. The chapters
    # indent a list inside an item by the item's own marker, 2 or 3 spaces, not Markdown's 4.
    markdown = Markdown(
        extensions=["tables", "attr_list", "fenced_code", "md_in_html", extension],
        output_format="html",
        tab_length=2,
    )
    html = markdown.convert(source)

    # The chapters are files of this repository, so their raw HTML is the guide's own.
    return Page(mark_safe(html), extension.sections)  # noqa: S308


def _tools_tables() -> str:
    """The tools an AI assistant finds, a table to each group, in the catalogue's order. Those for staff
    alone (`Tool.staff`) are left out, and so are those kept out of the guide (`Tool.in_guide`)."""
    listed = [tool for tool in tools.catalogue() if tool.in_guide and not tool.staff]
    tables = []
    for group in dict.fromkeys(tool.group for tool in listed):
        rows = "\n".join(_tool_row(tool) for tool in listed if tool.group is group)
        anchor = f"tools-{group.name.lower().replace('_', '-')}"
        tables.append(
            f"### {group.value} {{#{anchor}}}\n\n| Tool | What it does | Access |\n| --- | --- | --- |\n{rows}\n"
        )

    return "\n".join(tables)


def _tool_row(tool: tools.Tool) -> str:
    """A tool's row. Its name may break after each underscore, which a phone needs."""
    name = tool.name.replace("_", "_<wbr>")
    access = "Read and change" if tool.writes else "Read"

    return f"| <code>{name}</code> | {tool.summary} | {access} |"


def _section_anchor(section: glossary.Section) -> str:
    """A band's anchor, kept apart from its terms': ZUS is a band and a term."""
    anchor = glossary.anchor_for(section.title)
    if any(term.anchor == anchor for band in glossary.SECTIONS for term in band.terms):
        anchor += "-terms"

    return anchor


def _glossary_entries() -> str:
    """The glossary as its page's sections, each a list of its terms under a heading."""
    sections = []
    for section in glossary.SECTIONS:
        entries = format_html_join(
            "\n",
            '<dt id="{}">{}{}</dt>\n<dd>{}</dd>',
            (
                (
                    term.anchor,
                    term.term,
                    format_html("<span>{}</span>", term.polish) if term.polish else "",
                    term.meaning,
                )
                for term in section.terms
            ),
        )
        sections.append(
            f'## {section.title} {{#{_section_anchor(section)}}}\n\n<dl class="glossary">\n{entries}\n</dl>\n'
        )

    return "\n".join(sections)


def _as_written(form: str) -> bool:
    """Whether a form is found only as written: one with a capital past its first letter (an acronym, a name)."""
    return any(letter.isupper() for letter in form[1:])


TERMS_BY_FORM = {form: term for section in glossary.SECTIONS for term in section.terms for form in term.written}
TERMS_BY_ANY_CASE = {form.lower(): term for form, term in TERMS_BY_FORM.items() if not _as_written(form)}


def _alternative(form: str) -> str:
    """A form as the pattern finds it: whatever the space between its words, a line's end included."""
    pattern = re.escape(form).replace(r"\ ", r"\s+")

    return f"(?-i:{pattern})" if _as_written(form) else pattern


# The longest form first, so a term inside a longer one (składki in składki społeczne) gives way.
# The punctuation written against a term is matched with it, to be put inside its button: a browser
# may break a line before or after a button, and would end a line with an opening bracket or start
# the next with a possessive or a comma.
TERMS_PATTERN = re.compile(
    r"(?P<opening>[(\[]?)(?<!\w)(?P<term>"
    + "|".join(_alternative(form) for form in sorted(TERMS_BY_FORM, key=len, reverse=True))
    + r")(?!\w)(?P<closing>(?:'s)?[,.;:!?)\]]*)",
    re.IGNORECASE,
)


def term_written(text: str) -> glossary.Term | None:
    """The term a match is.

    None for a letter the pattern takes for another in any case but lowercasing does not, as
    Turkish İ, which matches i and lowercases to i and a dot.
    """
    text = " ".join(text.split())

    return TERMS_BY_FORM.get(text) or TERMS_BY_ANY_CASE.get(text.lower())


class ConditionalBlocks(Treeprocessor):
    """What is written only for the demo, or only for everywhere else, or only where there is
    an address to write to or a daily email limit, or where email is sent or is not, drawn where it holds.

    Each is a `<div>` around the Markdown it holds, which is drawn where every condition among its
    classes holds: in its place without the `<div>`, or in it where it has other classes too.
    """

    def run(self, root: Element) -> None:
        holds = {
            "on-demo": settings.DEMO,
            "off-demo": not settings.DEMO,
            "with-support": bool(settings.SUPPORT_EMAIL),
            "with-email-limit": settings.EMAILS_PER_DAY is not None,
            "with-email": mail_available(),
            "without-email": not mail_available(),
        }
        # The innermost first, so a block moved up out of one unwrapped is never passed over.
        for parent in reversed(list(root.iter())):
            for block in list(parent):
                classes = block.get("class", "").split()
                conditions = [name for name in classes if name in holds]
                if not conditions:
                    continue

                others = [name for name in classes if name not in holds]
                if not all(holds[condition] for condition in conditions):
                    parent.remove(block)
                elif others:
                    block.set("class", " ".join(others))
                else:
                    position = list(parent).index(block)
                    parent[position : position + 1] = list(block)


class HeadingLinks(Treeprocessor):
    """A link on every heading with an anchor to its own section, and the `##` ones listed."""

    def __init__(self, md: Markdown, sections: list[Section]) -> None:
        super().__init__(md)
        self.stash = md.htmlStash
        self.sections = sections

    def run(self, root: Element) -> None:
        for heading in [element for element in root.iter() if element.tag in {"h2", "h3", "h4"}]:
            anchor = heading.get("id")
            if not anchor:
                continue

            title = "".join(heading.itertext()).strip()
            if heading.tag == "h2":
                self.sections.append(Section(anchor, title))

            link = SubElement(
                heading, "a", {"href": f"#{anchor}", "class": "heading-link", "aria-label": f"Link to {title}"}
            )
            link.text = self.stash.store(icon("link"))


class OutsideLinks(Treeprocessor):
    """An outside source opens in a new tab, leaving the guide where it was being read."""

    def run(self, root: Element) -> None:
        for link in root.iter("a"):
            href = link.get("href", "")
            if href.startswith(("https://", "http://")):
                link.set("target", "_blank")


class Screenshots(Treeprocessor):
    """A screenshot's paragraph, one of the chapter's own, drawn as its picture, or left out while it has none."""

    def run(self, root: Element) -> None:
        for paragraph in list(root):
            images = list(paragraph)
            is_screenshot = (
                paragraph.tag == "p"
                and len(images) == 1
                and images[0].tag == "img"
                and images[0].get("src", "").startswith("screenshot:")
                and not (paragraph.text or "").strip()
                and not (images[0].tail or "").strip()
            )
            if not is_screenshot:
                continue

            image = images[0]
            picture = screenshot(image.get("src", "").removeprefix("screenshot:"))
            if picture is None:
                root.remove(paragraph)
                continue

            paragraph.tag = "figure"
            paragraph.set("class", "screenshot")
            image.set("src", picture.url)
            image.set("width", str(picture.width))
            image.set("height", str(picture.height))
            image.set("loading", "lazy")


class Picture(NamedTuple):
    """A screenshot's address, and the size it is drawn at."""

    url: str
    width: int
    height: int


@functools.cache
def screenshot(name: str) -> Picture | None:
    """static/screenshots/<name>.webp, as `make screenshots` took it, or None if it has not.

    Taken at twice the pixel density, so drawn at half its size in pixels. Kept for the process,
    as the pictures change only with a deploy: a server running while they are retaken or added
    shows them once restarted.
    """
    path = f"screenshots/{name}.webp"
    found = finders.find(path)
    if not isinstance(found, str):
        return None

    with Image.open(found) as picture:
        width, height = picture.size

    return Picture(static(path), width // 2, height // 2)


class Terms(Treeprocessor):
    """Each glossary term's first use in a section, marked to show what it is.

    The text before the first section counts as one. A marked term is a button opening its English
    name, its Polish name and its entry (static/js/terms.js).
    """

    ids: Iterator[int]

    def run(self, root: Element) -> None:
        self.ids = itertools.count(1)
        seen: set[str] = set()
        for block in root:
            if block.tag == "h2":
                seen = set()
            elif block.tag not in UNMARKED:
                self._mark(block, seen)

    def _mark(self, element: Element, seen: set[str]) -> None:
        """Mark the terms in the element's text and its children's, in the order they are read."""
        children = list(element)

        if element.text:
            element.text, marked = split_terms(element.text, seen, self.ids)
            for position, term in enumerate(marked):
                element.insert(position, term)

        for child in children:
            if child.tag not in UNMARKED:
                self._mark(child, seen)
            if child.tail:
                child.tail, marked = split_terms(child.tail, seen, self.ids)
                position = list(element).index(child) + 1
                for offset, term in enumerate(marked):
                    element.insert(position + offset, term)


def new_terms(text: str, seen: set[str]) -> Iterator[tuple[glossary.Term, re.Match[str]]]:
    """Each term's first use in the text but those in `seen`, to which each one found is added."""
    for match in TERMS_PATTERN.finditer(text):
        term = term_written(match.group("term"))
        if term is None or term.anchor in seen:
            continue

        seen.add(term.anchor)
        yield term, match


def split_terms(text: str, seen: set[str], ids: Iterator[int]) -> tuple[str, list[Element]]:
    """The text up to its first new term, and each new term marked, the text after it its tail.

    A term in `seen` is not new, and each one marked is added to it. Each panel is numbered from
    `ids`, so a page numbering every panel from one counter gives each an id of its own.
    """
    lead = text
    marked: list[Element] = []
    end = 0
    for term, match in new_terms(text, seen):
        if marked:
            marked[-1].tail = text[end : match.start()]
        else:
            lead = text[: match.start()]
        marked.append(term_element(term, match, f"term-{next(ids)}"))
        end = match.end()

    if marked:
        marked[-1].tail = text[end:]

    return lead, marked


def term_element(term: glossary.Term, match: re.Match[str], panel_id: str) -> Element:
    """The term's button, holding the term as written between the punctuation written against it,
    which flows with the words next to it however the button wraps, and the term's panel."""
    element = Element("span", {"class": "term"})
    button = SubElement(
        element,
        "button",
        {"type": "button", "class": "term-button", "aria-expanded": "false", "aria-controls": panel_id},
    )
    button.text = match.group("opening")
    written = SubElement(button, "span", {"class": "term-written"})
    written.text = match.group("term")
    written.tail = match.group("closing")
    panel = SubElement(element, "span", {"id": panel_id, "hidden": "hidden", "class": "term-panel"})
    SubElement(panel, "strong").text = term.english
    if term.polish:
        SubElement(panel, "span", {"class": "term-polish"}).text = term.polish
    SubElement(panel, "span", {"class": "term-meaning"}).text = term.meaning

    return element


class GuideExtension(Extension):
    """The guide's own rules on top of Markdown's, run once the text is parsed and its anchors set."""

    def __init__(self, *, marks_terms: bool) -> None:
        super().__init__()
        self.marks_terms = marks_terms
        self.sections: list[Section] = []

    def extendMarkdown(self, md: Markdown) -> None:  # noqa: N802
        # Below attr_list (8), which sets the headings' anchors, and above unescape (0).
        md.treeprocessors.register(ConditionalBlocks(md), "conditional_blocks", 7.5)
        md.treeprocessors.register(Screenshots(md), "screenshots", 7)
        md.treeprocessors.register(OutsideLinks(md), "outside_links", 6)
        md.treeprocessors.register(HeadingLinks(md, self.sections), "heading_links", 5)
        if self.marks_terms:
            md.treeprocessors.register(Terms(md), "terms", 4)
