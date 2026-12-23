import re
from typing import cast
from unittest import mock
from urllib.parse import urlsplit

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils.html import escape
from lxml.html import HtmlElement, document_fromstring, fragment_fromstring
from PIL import Image

from wad import addons, guide
from wad.addons import Addon
from wad.glossary import SECTIONS
from wad.mcp import tools

# The instance's address a chapter is drawn for.
ORIGIN = "https://app.example.com"


def _parse(html: str) -> HtmlElement:
    """Rendered HTML, a chapter's or a part of one, as the children of one element."""
    return fragment_fromstring(html, create_parent="div")


def _page(content: bytes) -> HtmlElement:
    return document_fromstring(content.decode())


def _all(element: HtmlElement, path: str) -> list[HtmlElement]:
    return cast("list[HtmlElement]", element.xpath(path))


def _classed(element: HtmlElement, name: str) -> list[HtmlElement]:
    """The elements under this one with the class."""
    return _all(element, f".//*[contains(concat(' ', normalize-space(@class), ' '), ' {name} ')]")


def _marked(html: str) -> list[tuple[str, str]]:
    """Each marked term, as written and by its English name, in the order they come."""
    return [
        (" ".join(_classed(term, "term-written")[0].text_content().split()), _all(term, ".//strong")[0].text_content())
        for term in _classed(_parse(html), "term")
    ]


class GuidePageTests(TestCase):
    """The guide is read by anyone, without the sidebar: the header, the chapters and the chapter."""

    def test_a_visitor_who_is_not_logged_in_reads_every_chapter(self) -> None:
        """Served rather than sent to log in, with a way to log in in the header."""
        for chapter in guide.CHAPTERS:
            with self.subTest(chapter=chapter.name):
                response = self.client.get(chapter.url)

                assert response.status_code == 200
                self.assertContains(response, f"<title>{escape(chapter.title)} - Guide - Work Another Day</title>")
                self.assertContains(response, f'href="{reverse("account_login")}" class="btn btn-secondary"')

    def test_a_logged_in_user_gets_the_account_menu_and_no_sidebar(self) -> None:
        """The guide is the same page for everyone; the logo leads back into the application."""
        self.client.force_login(User.objects.create_user(username="reader"))

        response = self.client.get(reverse("guide"))

        self.assertContains(response, 'id="account-menu"')
        self.assertNotContains(response, 'id="sidebar"')
        self.assertNotContains(response, "data-opens-drawer")
        self.assertNotContains(response, reverse("account_login"))

    def test_the_first_chapter_is_at_the_guides_own_address_only(self) -> None:
        assert guide.CHAPTERS[0].url == reverse("guide")
        assert self.client.get(reverse("guide_chapter", kwargs={"name": guide.CHAPTERS[0].name})).status_code == 404

    def test_a_chapter_that_does_not_exist_is_not_found(self) -> None:
        assert self.client.get(reverse("guide_chapter", kwargs={"name": "nothing"})).status_code == 404

    def test_it_takes_no_post(self) -> None:
        assert self.client.post(reverse("guide")).status_code == 405

    def test_the_chapter_being_read_is_marked_and_open_to_its_sections(self) -> None:
        """Only it: the other chapters are listed by name alone."""
        taxes = guide.chapter_named("taxes")
        assert taxes is not None

        response = self.client.get(taxes.url)
        toc = _all(_page(response.content), "//nav[@aria-label='Guide']")[0]

        assert [link.text_content() for link in _all(toc, ".//a[@aria-current='page']")] == ["Taxes"]
        assert [link.get("href") for link in _all(_classed(toc, "guide-toc-sections")[0], ".//a")] == [
            f"#{section.anchor}" for section in guide.render(taxes, ORIGIN).sections
        ]
        assert len(_classed(toc, "guide-toc-sections")) == 1
        assert [link.text_content() for link in _all(toc, "./a")] == [chapter.title for chapter in guide.CHAPTERS]

    def test_the_glossary_is_listed_under_the_chapters(self) -> None:
        """On every chapter, as the last link in the list."""
        for chapter in guide.CHAPTERS:
            with self.subTest(chapter=chapter.name):
                toc = _all(_page(self.client.get(chapter.url).content), "//nav[@aria-label='Guide']")[0]
                last = _all(toc, ".//a")[-1]

                assert last.get("href") == reverse("glossary")
                assert last.text_content() == "Glossary"


class GlossaryPageTests(TestCase):
    """The glossary is a page of its own, read by anyone, its bands down the side."""

    def test_a_visitor_who_is_not_logged_in_reads_it(self) -> None:
        response = self.client.get(reverse("glossary"))

        assert response.status_code == 200
        self.assertContains(response, "<title>Glossary - Work Another Day</title>")

    def test_it_takes_no_post(self) -> None:
        assert self.client.post(reverse("glossary")).status_code == 405

    def test_its_bands_are_listed_down_the_side(self) -> None:
        toc = _all(_page(self.client.get(reverse("glossary")).content), "//nav[@aria-label='Glossary']")[0]

        assert [link.get("href") for link in _all(toc, ".//a")] == [
            f"#{section.anchor}" for section in guide.render_glossary().sections
        ]

    def test_it_is_not_a_chapter_of_the_guide(self) -> None:
        assert self.client.get(reverse("guide_chapter", kwargs={"name": "glossary"})).status_code == 404


class HintTests(TestCase):
    """A card's hint ends in a link to the guide's section on it, opened in a new tab."""

    def test_the_settings_cards_lead_to_their_sections(self) -> None:
        self.client.force_login(User.objects.create_user(username="reader", email="reader@example.com"))

        response = self.client.get(reverse("settings"))

        for name, anchor in (("account", "two-factor"), ("assistants", "connecting"), ("account", "calendar")):
            with self.subTest(chapter=name, anchor=anchor):
                chapter = guide.chapter_named(name)
                assert chapter is not None
                anchors = {
                    element.get("id") for element in _all(_parse(guide.render(chapter, ORIGIN).html), ".//*[@id]")
                }

                assert anchor in anchors
                self.assertContains(response, f'<a href="{chapter.url}#{anchor}" target="_blank" class="hint-more">')


class ChapterTests(SimpleTestCase):
    """What every chapter's file holds, rendered."""

    def test_every_section_has_an_anchor_of_its_own(self) -> None:
        """Hints link to the sections by their anchors, so none may be missing or used twice."""
        for chapter in guide.CHAPTERS:
            with self.subTest(chapter=chapter.name):
                article = _parse(guide.render(chapter, ORIGIN).html)
                headings = _all(article, ".//h2 | .//h3 | .//h4")
                anchors = [element.get("id") for element in _all(article, ".//*[@id]")]

                assert headings
                assert all(heading.get("id") for heading in headings)
                assert len(anchors) == len(set(anchors))

    def test_every_heading_links_to_its_own_section(self) -> None:
        for chapter in guide.CHAPTERS:
            for heading in _all(_parse(guide.render(chapter, ORIGIN).html), ".//h2 | .//h3 | .//h4"):
                with self.subTest(chapter=chapter.name, heading=heading.get("id")):
                    link = _classed(heading, "heading-link")[0]

                    assert link.get("href") == f"#{heading.get('id')}"
                    assert link.get("aria-label") == f"Link to {heading.text_content().strip()}"

    def test_every_link_within_the_guide_leads_to_a_section_that_is_there(self) -> None:
        """A chapter renamed or a section's anchor changed would otherwise leave a link to nowhere."""
        self._check_links()

    @override_settings(MAIL_CONFIGURED=False)
    def test_every_link_leads_somewhere_where_no_email_is_sent(self) -> None:
        """The sections about email are left out there."""
        self._check_links()

    def _check_links(self) -> None:
        anchors = {
            chapter.url: {
                element.get("id") for element in _all(_parse(guide.render(chapter, ORIGIN).html), ".//*[@id]")
            }
            for chapter in guide.CHAPTERS
        }

        for chapter in guide.CHAPTERS:
            for link in _all(_parse(guide.render(chapter, ORIGIN).html), ".//a[@href]"):
                href = link.attrib["href"]
                if href.startswith(("https://", "http://")):
                    continue

                with self.subTest(chapter=chapter.name, href=href):
                    url = urlsplit(href)
                    page = url.path or chapter.url
                    if not page.startswith(reverse("guide")):
                        resolve(page)
                        continue

                    assert page in anchors
                    assert not url.fragment or url.fragment in anchors[page]

    def test_an_outside_source_opens_in_a_new_tab_and_the_guide_does_not(self) -> None:
        for chapter in guide.CHAPTERS:
            for link in _all(_parse(guide.render(chapter, ORIGIN).html), ".//a[@href]"):
                with self.subTest(chapter=chapter.name, href=link.get("href")):
                    outside = link.attrib["href"].startswith(("https://", "http://"))

                    assert (link.get("target") == "_blank") == outside

    def test_the_address_to_write_to_is_the_instance_s(self) -> None:
        """And what says to write is left out where there is none."""
        for chapter in (chapter for chapter in guide.CHAPTERS if chapter.name in {"account", "invoices"}):
            with self.subTest(chapter=chapter.name):
                with override_settings(SUPPORT_EMAIL="help@example.com"):
                    assert "write to help@example.com" in guide.render(chapter, ORIGIN).html
                assert "write to" not in guide.render(chapter, ORIGIN).html

    @override_settings(SUPPORT_EMAIL="")
    def test_a_block_s_condition_holds_beside_other_classes(self) -> None:
        source = '<div class="note with-support" markdown>\n\nWrite to us.\n\n</div>\n'

        assert "Write to us." not in guide.render_markdown(source, marks_terms=False).html

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_block_shown_beside_other_classes_keeps_them(self) -> None:
        source = '<div class="note with-support" markdown>\n\nWrite to us.\n\n</div>\n'

        assert '<div class="note">' in guide.render_markdown(source, marks_terms=False).html

    @override_settings(DEMO=False, SUPPORT_EMAIL="")
    def test_a_block_inside_another_is_drawn_by_its_own_condition(self) -> None:
        source = (
            '<div class="off-demo" markdown>\n\nEverywhere.\n\n'
            '<div class="with-support" markdown>\n\nWrite to us.\n\n</div>\n\n</div>\n'
        )
        html = guide.render_markdown(source, marks_terms=False).html

        assert "Everywhere." in html
        assert "Write to us." not in html

    def test_the_email_limit_is_said_only_where_there_is_one(self) -> None:
        """And whom to write to for a higher one only where there is both a limit and an address."""
        invoices = next(chapter for chapter in guide.CHAPTERS if chapter.name == "invoices")
        for limit, support, said, written in (
            (10, "help@example.com", True, True),
            (10, "", True, False),
            (None, "help@example.com", False, False),
        ):
            with (
                self.subTest(limit=limit, support=support),
                override_settings(EMAILS_PER_DAY=limit, SUPPORT_EMAIL=support),
            ):
                html = guide.render(invoices, ORIGIN).html

                assert ("daily limit" in html) == said
                assert ("higher limit" in html) == written

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_email_is_described_only_where_it_is_sent(self) -> None:
        """An instance without a mail server says what to do instead."""
        with_email = {
            "account": ("you'll be sent a link", "If it is not there, write to", 'id="email-reminders"'),
            "invoices": ("emails the PDF", "daily limit", "higher limit", "Remind buyer"),
        }
        without_email = {
            "account": ("ask the person who", "To ask for it, write to"),
            "invoices": ("send it to the buyer yourself", "remind the buyer yourself"),
        }
        for chapter in (chapter for chapter in guide.CHAPTERS if chapter.name in with_email):
            for configured in (True, False):
                with self.subTest(chapter=chapter.name, configured=configured):
                    with override_settings(MAIL_CONFIGURED=configured):
                        html = guide.render(chapter, ORIGIN).html

                    for said in with_email[chapter.name]:
                        assert (said in html) == configured, said
                    for said in without_email[chapter.name]:
                        assert (said in html) != configured, said

    def test_the_demo_does_not_offer_email_reminders(self) -> None:
        account = next(chapter for chapter in guide.CHAPTERS if chapter.name == "account")
        for demo in (True, False):
            with self.subTest(demo=demo), override_settings(DEMO=demo):
                assert ('id="email-reminders"' in guide.render(account, ORIGIN).html) != demo

    @override_settings(SUPPORT_EMAIL="_support_@example.com")
    def test_the_address_to_write_to_is_written_as_it_is(self) -> None:
        """Not read as Markdown, which would take its underscores for emphasis."""
        account = next(chapter for chapter in guide.CHAPTERS if chapter.name == "account")

        assert "write to _support_@example.com" in guide.render(account, ORIGIN).html

    def test_the_glossary_has_every_entry(self) -> None:
        """Drawn from wad/glossary.py: every band a section, every term with its anchor and entry."""
        article = _parse(guide.render_glossary().html)

        assert [heading.text_content() for heading in _all(article, ".//h2")] == [section.title for section in SECTIONS]
        for section in SECTIONS:
            for term in section.terms:
                with self.subTest(term=term.term):
                    entry = article.get_element_by_id(term.anchor)
                    polish = _all(entry, "./span")

                    assert entry.tag == "dt"
                    assert entry.text == term.term
                    assert [span.text for span in polish] == ([term.polish] if term.polish else [])
                    assert _all(entry, "following-sibling::dd[1]")[0].text_content() == term.meaning

    def test_the_glossary_marks_none_of_its_own_terms(self) -> None:
        assert not _marked(guide.render_glossary().html)

    def test_a_band_named_as_a_term_takes_an_anchor_of_its_own(self) -> None:
        """ZUS is a band of the glossary and one of its terms."""
        sections = [section.anchor for section in guide.render_glossary().sections]

        assert "zus-terms" in sections
        assert "the-business" in sections

    def test_a_chapter_marks_the_glossarys_terms(self) -> None:
        taxes = guide.chapter_named("taxes")
        assert taxes is not None

        assert ("ryczałt", "Flat-rate tax on revenue") in _marked(guide.render(taxes, ORIGIN).html)


class AssistantsChapterTests(SimpleTestCase):
    """Where an AI assistant connects, and the tools it finds there."""

    def article(self) -> HtmlElement:
        chapter = guide.chapter_named("assistants")
        assert chapter is not None

        return _parse(guide.render(chapter, ORIGIN).html)

    def listed(self) -> list[tuple[str, str]]:
        """Each tool listed, by name, and its access."""
        return [
            (_all(row, "./td[1]")[0].text_content(), _all(row, "./td[3]")[0].text_content())
            for row in _all(self.article(), ".//tbody/tr")
        ]

    def test_every_address_is_the_one_this_instance_answers_at(self) -> None:
        """Without a slash at the end: /mcp/ is not found."""
        addresses = re.findall(r"https?://[^\s\"]+", self.article().text_content())

        assert addresses
        assert set(addresses) == {f"{ORIGIN}{reverse('mcp')}"}

    def test_the_page_names_the_address_it_was_asked_at(self) -> None:
        response = self.client.get(reverse("guide_chapter", kwargs={"name": "assistants"}))

        assert f"http://testserver{reverse('mcp')}" in response.content.decode()

    def test_the_demo_is_added_under_a_name_of_its_own(self) -> None:
        for demo, name in ((False, "wad"), (True, "wad-demo")):
            with self.subTest(demo=demo), override_settings(DEMO=demo):
                assert f"[mcp_servers.{name}]" in self.article().text_content()

    def test_the_tools_everyone_has_are_listed_with_their_access(self) -> None:
        assert sorted(self.listed()) == sorted(
            (tool.name, "Read and change" if tool.writes else "Read") for tool in tools.catalogue()
        )


class AddonPlacesTests(SimpleTestCase):
    """The places a chapter leaves for the add-ons (`guide.source_of`)."""

    def test_without_an_add_on_no_place_shows(self) -> None:
        for chapter in guide.CHAPTERS:
            source = guide.source_of(chapter.name)

            assert "{{ addons" not in source, chapter.name

    def test_a_line_nobody_fills_is_left_out(self) -> None:
        """A blank line in its place would split the list or the paragraph it is in."""
        account = guide.source_of("account")

        assert "until you issue it;\n- an invoice KSeF rejected.\n" in account
        assert "change;\n- overdue invoices, the day after the due date.\n" in account
        assert "resend the invoice.\nA date you miss stays" in account

    def test_an_indented_place_indents_what_is_put_there(self) -> None:
        source = "- An item:\n  {{ addons here }}\n- Another, said{{ addons there }}.\n"
        parts = {"here": "- one\n- two\n", "there": " twice\n"}

        assert guide.fill_places(source) == "- An item:\n- Another, said.\n"
        with mock.patch.object(addons, "installed", return_value=[mock.Mock(spec=Addon, guide_part=parts.get)]):
            assert guide.fill_places(source) == "- An item:\n  - one\n  - two\n- Another, said twice.\n"

    def test_each_add_on_says_its_part_in_order(self) -> None:
        one = mock.Mock(spec=Addon, guide_part=lambda place: f"- one at {place}\n")
        two = mock.Mock(spec=Addon, guide_part=lambda place: f"- two at {place}\n")

        with mock.patch.object(addons, "installed", return_value=[one, two]):
            source = guide.source_of("account")

        assert "\n- one at account-bell\n- two at account-bell\n- an invoice KSeF rejected.\n" in source


class MarkdownTests(SimpleTestCase):
    """The guide's own rules on top of Markdown's."""

    def test_a_list_indented_by_its_items_marker_is_inside_the_item(self) -> None:
        """Markdown asks for 4 spaces, and would number an error listed under a step as the next step."""
        for source in ("1. Send it.\n   - Error 414.\n2. Pay.\n", "- Send it.\n  - Error 414.\n- Pay.\n"):
            with self.subTest(source=source):
                steps = fragment_fromstring(str(guide.render_markdown(source, marks_terms=False).html))

                assert len(steps) == 2
                assert [item.text for item in steps[0].iterfind("ul/li")] == ["Error 414."]

    def test_a_screenshot_is_drawn_as_its_picture(self) -> None:
        """A figure of its own, the image's text its alt text, at the size the picture is drawn at."""
        page = guide.render_markdown("![The tax year](screenshot:taxes-year)\n", marks_terms=False)
        picture = guide.screenshot("taxes-year")
        assert picture is not None

        figure = fragment_fromstring(str(page.html))
        image = figure.find("img")
        assert image is not None
        assert (figure.tag, figure.get("class")) == ("figure", "screenshot")
        assert dict(image.attrib) == {
            "alt": "The tax year",
            "src": picture.url,
            "width": str(picture.width),
            "height": str(picture.height),
            "loading": "lazy",
        }

    def test_a_screenshot_is_drawn_at_half_its_pixels(self) -> None:
        """It is taken at twice the pixel density, so it stays sharp on a screen of that density."""
        path = finders.find("screenshots/taxes-year.webp")
        assert isinstance(path, str)
        with Image.open(path) as picture:
            width, height = picture.size

        assert guide.screenshot("taxes-year") == guide.Picture(
            static("screenshots/taxes-year.webp"), width // 2, height // 2
        )

    def test_a_screenshot_is_drawn_as_nothing_until_there_is_a_picture(self) -> None:
        page = guide.render_markdown("Before.\n\n![Nothing yet](screenshot:not-taken)\n\nAfter.\n", marks_terms=False)

        assert guide.screenshot("not-taken") is None
        assert str(page.html) == "<p>Before.</p>\n<p>After.</p>"

    def test_every_screenshot_a_chapter_names_has_its_picture(self) -> None:
        names = {
            name
            for chapter in guide.CHAPTERS
            for name in re.findall(
                r"\]\(screenshot:([\w-]+)\)", (guide.CHAPTERS_DIR / f"{chapter.name}.md").read_text()
            )
        }

        assert len(names) == 13
        assert all(guide.screenshot(name) for name in names)

    def test_an_image_that_is_not_a_screenshot_is_kept(self) -> None:
        page = guide.render_markdown("![A picture](/static/favicon.png)\n", marks_terms=False)

        assert '<img alt="A picture" src="/static/favicon.png">' in page.html

    def test_the_sections_are_the_second_level_headings(self) -> None:
        page = guide.render_markdown(
            "# Chapter\n\n## First {#first}\n\n### Inside {#inside}\n\n## Second {#second}\n", marks_terms=False
        )

        assert page.sections == [guide.Section("first", "First"), guide.Section("second", "Second")]

    def test_a_non_breaking_space_is_kept(self) -> None:
        page = guide.render_markdown("10&nbsp;000 zł\n", marks_terms=False)

        assert page.html == "<p>10\N{NO-BREAK SPACE}000 zł</p>"


class TermTests(SimpleTestCase):
    """A glossary term's first use in each section, marked to show what it is."""

    def test_the_first_use_in_each_section_is_marked(self) -> None:
        """The text before the first section counts as one."""
        page = guide.render_markdown(
            "NIP first, NIP again.\n\n## One {#one}\n\nThe NIP. The NIP.\n\n## Two {#two}\n\nNIP.\n", marks_terms=True
        )

        assert _marked(page.html) == [("NIP", "Tax number")] * 3

    def test_the_entry_is_in_the_panel_the_term_opens(self) -> None:
        page = guide.render_markdown("Pay the ryczałt.\n", marks_terms=True)
        term = _classed(_parse(page.html), "term")[0]
        button = _classed(term, "term-button")[0]
        panel = _classed(term, "term-panel")[0]

        assert button.get("type") == "button"
        assert button.get("aria-expanded") == "false"
        assert button.get("aria-controls") == panel.get("id")
        assert panel.get("hidden") is not None
        assert _all(panel, "./strong")[0].text == "Flat-rate tax on revenue"
        assert _classed(panel, "term-polish")[0].text == "Ryczałt od przychodów ewidencjonowanych"
        assert (_classed(panel, "term-meaning")[0].text or "").startswith("Tax on revenue rather than on profit.")

    def test_the_punctuation_written_against_a_term_is_kept_with_it(self) -> None:
        """Put inside its button around the term, which is all that is underlined, so a line does not
        end with an opening bracket or start with a comma or a possessive, however the button wraps.
        Punctuation set apart from a term by a space stays outside it."""
        page = guide.render_markdown("The NIP, the REGON (PESEL). KSeF's (or ZUS).\n", marks_terms=True)
        terms = _classed(_parse(page.html), "term")
        buttons = [_classed(term, "term-button")[0] for term in terms]
        written = [_classed(button, "term-written")[0] for button in buttons]

        assert [button.text for button in buttons] == [None, None, "(", None, None]
        assert [term.text for term in written] == ["NIP", "REGON", "PESEL", "KSeF", "ZUS"]
        assert [term.tail for term in written] == [",", None, ").", "'s", ")."]
        assert terms[1].tail == " "
        assert terms[3].tail == " (or "

    def test_a_term_with_no_polish_name_shows_none(self) -> None:
        """Przychód is its own Polish name."""
        page = guide.render_markdown("The przychód.\n", marks_terms=True)

        assert not _classed(_parse(page.html), "term-polish")

    def test_each_panel_has_an_id_of_its_own(self) -> None:
        page = guide.render_markdown("NIP, REGON and PESEL.\n", marks_terms=True)
        root = _parse(page.html)

        assert [panel.get("id") for panel in _classed(root, "term-panel")] == ["term-1", "term-2", "term-3"]

    def test_a_term_is_found_in_its_other_forms_and_in_any_case(self) -> None:
        page = guide.render_markdown("Wakacji składkowych and the RYCZAŁTU.\n", marks_terms=True)

        assert _marked(page.html) == [
            ("Wakacji składkowych", "Contribution holiday"),
            ("RYCZAŁTU", "Flat-rate tax on revenue"),
        ]

    def test_the_english_short_name_finds_its_polish_term(self) -> None:
        """The pages say FX difference, which the glossary files under różnica kursowa."""
        page = guide.render_markdown("An FX difference.\n\n## Later\n\nTwo FX differences.\n", marks_terms=True)

        assert _marked(page.html) == [("FX difference", "FX difference"), ("FX differences", "FX difference")]

    def test_an_acronym_or_a_name_is_found_only_as_written(self) -> None:
        """US is the tax office; us is not."""
        page = guide.render_markdown("Write to us, or to the US. Zus and ZUS.\n", marks_terms=True)

        assert _marked(page.html) == [("US", "Tax office"), ("ZUS", "Social Insurance Institution")]

    def test_a_longer_term_in_the_wrong_case_leaves_the_shorter_one_found(self) -> None:
        """ZUS ZUA is found only as written, so ZUS zua is ZUS and a word."""
        page = guide.render_markdown("File ZUS zua.\n", marks_terms=True)

        assert _marked(page.html) == [("ZUS", "Social Insurance Institution")]

    def test_a_letter_that_lowercases_to_two_marks_nothing(self) -> None:
        """Turkish İ matches i in any case, and lowercases to i and a dot, which is no term's."""
        page = guide.render_markdown("The LİNİOWY and the PRZYCHÓD.\n", marks_terms=True)

        assert _marked(page.html) == [("PRZYCHÓD", "Revenue")]

    def test_the_longest_term_written_wins(self) -> None:
        """Składki społeczne is a term, and so is składki."""
        page = guide.render_markdown("The składki społeczne.\n", marks_terms=True)

        assert _marked(page.html) == [("składki społeczne", "Social contributions")]

    def test_a_term_is_found_across_a_line_and_a_non_breaking_space(self) -> None:
        page = guide.render_markdown("The składka\nzdrowotna, on ZUS&nbsp;ZZA.\n", marks_terms=True)

        assert _marked(page.html) == [
            ("składka zdrowotna", "Health contribution"),
            ("ZUS ZZA", "Health insurance registration"),
        ]

    def test_a_term_is_not_found_inside_a_word(self) -> None:
        page = guide.render_markdown("NIPs and PITCH.\n", marks_terms=True)

        assert not _marked(page.html)

    def test_headings_links_code_and_table_headings_are_left_as_they_are(self) -> None:
        source = (
            "## The NIP {#nip}\n\n[NIP](https://example.com), `NIP`\n\n| NIP | REGON |\n| --- | --- |\n| PESEL | x |\n"
        )

        assert _marked(guide.render_markdown(source, marks_terms=True).html) == [("PESEL", "Personal ID number")]

    def test_a_term_inside_emphasis_is_marked_and_the_text_around_it_kept(self) -> None:
        page = guide.render_markdown("Before **the NIP** after, then REGON.\n", marks_terms=True)

        assert _marked(page.html) == [("NIP", "Tax number"), ("REGON", "Statistical number")]
        assert page.html.startswith('<p>Before <strong>the <span class="term">')
        assert '</span></span></strong> after, then <span class="term">' in page.html


class TermsInTheApplicationTests(TestCase):
    """The marks are the guide's: the application's own pages carry none."""

    def test_a_page_of_the_application_marks_no_term(self) -> None:
        self.client.force_login(User.objects.create_user(username="reader"))

        self.assertNotContains(self.client.get(reverse("contract_list")), 'class="term"')
