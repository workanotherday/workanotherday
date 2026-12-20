"""The controls every page draws from one place: the hint mark, the icons, a value to copy, a
dialog, and the classes the stylesheet defines for the rest."""

from __future__ import annotations

from pathlib import Path
from unittest import TestCase

import pytest
from django.template import Context, Template, TemplateSyntaxError
from django.template.loader import render_to_string

STYLESHEET = Path(__file__).resolve().parent.parent.parent / "assets" / "tailwind.css"


def render(source: str, **context: object) -> str:
    return Template(source).render(Context(context))


class HintTests(TestCase):
    def test_the_mark_opens_one_sentence(self) -> None:
        page = render('{% load hint %}{% hint "nip-hint" about="About the NIP" %} The tax number. {% endhint %}')

        assert 'aria-controls="nip-hint"' in page
        assert 'aria-expanded="false"' in page
        assert 'aria-label="About the NIP"' in page
        assert '<span id="nip-hint" hidden class="hint-panel">The tax number.</span>' in page
        assert "hint-more" not in page

    def test_a_cards_mark_ends_in_a_link_to_the_guide_in_a_new_tab(self) -> None:
        page = render(
            '{% load hint %}{% hint "tokens" about="About API tokens" guide=url %}Read-only.{% endhint %}',
            url="/guide/account/#api-tokens",
        )

        assert '<a href="/guide/account/#api-tokens" target="_blank" class="hint-more">More in the guide' in page

    def test_the_sentence_is_escaped_as_it_is_written(self) -> None:
        page = render('{% load hint %}{% hint "x" about="About" %}{{ name }}{% endhint %}', name="<b>")

        assert "&lt;b&gt;" in page

    def test_the_mark_needs_its_name(self) -> None:
        """A mark with no name is a button a screen reader announces as nothing."""
        with pytest.raises(TemplateSyntaxError):
            Template('{% load hint %}{% hint "x" %}Text.{% endhint %}')

    def test_it_takes_nothing_it_does_not_draw(self) -> None:
        with pytest.raises(TemplateSyntaxError):
            Template('{% load hint %}{% hint "x" about="About" title="T" %}Text.{% endhint %}')


class IconTests(TestCase):
    def test_an_icon_is_drawn_inline_and_hidden_from_screen_readers(self) -> None:
        page = render('{% load icons %}{% icon "copy" %}')

        assert page.startswith('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"')
        assert 'aria-hidden="true"' in page
        assert 'class="size-4"' in page
        assert "<rect" in page

    def test_its_size_stroke_and_other_attributes_are_the_callers(self) -> None:
        page = render(
            '{% load icons %}{% icon "loader-circle" class="h-3 w-3 animate-spin" stroke_width=3 data_spins="" %}'
        )

        assert 'stroke-width="3"' in page
        assert 'class="h-3 w-3 animate-spin"' in page
        assert 'data-spins=""' in page

    def test_an_unknown_icon_is_an_error_rather_than_nothing(self) -> None:
        with pytest.raises(KeyError):
            render('{% load icons %}{% icon "no-such-icon" %}')


class SpinnerTests(TestCase):
    def test_it_is_drawn_turning_or_hidden(self) -> None:
        turning = render_to_string("wad/_spinner.html", {"id": "ksef-spinner", "spinning": True})
        still = render_to_string("wad/_spinner.html", {"id": "ksef-spinner", "spinning": False})

        assert 'id="ksef-spinner"' in turning
        assert "display:none" not in turning
        assert 'style="display:none"' in still


class CopyValueTests(TestCase):
    def test_the_value_is_shown_and_copied(self) -> None:
        page = render_to_string(
            "wad/_copy_value.html",
            {"value": "17101000712221", "shown": "17 1010 0071 2221", "about": "Copy the account number"},
        )

        assert '<span class="figures">17 1010 0071 2221</span>' in page
        assert 'data-copies="17101000712221"' in page
        assert 'aria-label="Copy the account number"' in page
        assert "data-copy-icon" in page
        assert "data-copied" in page


class DialogTests(TestCase):
    def test_the_title_names_the_dialog(self) -> None:
        page = render_to_string(
            "wad/_dialog.html",
            {"dialog_id": "records-dialog", "dialog_title": "Records", "dialog_class": "dialog-wide"},
        )

        assert '<dialog id="records-dialog" class="dialog dialog-wide" aria-labelledby="records-dialog-title"' in page
        assert '<h2 id="records-dialog-title"' in page
        assert "data-closes-dialog" in page


class StylesheetTests(TestCase):
    def test_the_shared_controls_are_defined(self) -> None:
        """Named here so a rename breaks this list rather than every page that draws one."""
        stylesheet = STYLESHEET.read_text()

        for name in (
            ".card",
            ".card-head",
            ".label",
            ".chip",
            ".tabs",
            ".tab",
            ".segmented",
            ".soon",
            ".check",
            ".choice",
            ".field-note",
            ".reason",
            ".static-value",
            ".icon-button",
            ".form-label",
            ".field-head",
            ".hint",
            ".hint-panel",
            ".dropdown-field",
            ".dropdown-list",
            ".dialog",
            ".steps",
            ".step",
            ".step-mark",
            ".notice-success",
        ):
            assert f"\n{name} {{" in stylesheet, f"{name} is not defined"
