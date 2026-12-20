from django.test import SimpleTestCase

from wad.glossary import SECTIONS, anchor_for


class GlossaryContentTests(SimpleTestCase):
    """What the module holds, checked without rendering it.

    A glossary is a list somebody edits by hand, and the two ways of getting that wrong - an
    entry added twice under slightly different words, and an entry left half written - are
    invisible on the page itself.
    """

    def test_no_term_is_defined_twice(self) -> None:
        terms = [term.term for section in SECTIONS for term in section.terms]

        assert len(terms) == len(set(terms)), "Defined more than once: " + ", ".join(
            sorted({term for term in terms if terms.count(term) > 1})
        )

    def test_every_entry_says_what_the_thing_is(self) -> None:
        """The Polish name is optional - some of these decipher into nothing - the sentence is not."""
        silent = [term.term for section in SECTIONS for term in section.terms if not term.meaning.strip()]

        assert not silent, "No explanation for: " + ", ".join(silent)

    def test_every_entry_has_an_english_name(self) -> None:
        """What the guide's mark on a term shows first."""
        unnamed = [term.term for section in SECTIONS for term in section.terms if not term.english.strip()]

        assert not unnamed, "No English name for: " + ", ".join(unnamed)

    def test_no_two_terms_share_an_anchor(self) -> None:
        """Each is linked to by its anchor on the glossary's page, so two alike would lead to one."""
        anchors = [term.anchor for section in SECTIONS for term in section.terms]

        assert all(anchors)
        assert len(anchors) == len(set(anchors))

    def test_no_two_terms_are_written_alike(self) -> None:
        """A chapter's word would otherwise be marked as whichever term came first.

        One term may list a form twice in different case, a capital past the first letter being
        matched only as written.
        """
        terms_by_form: dict[str, set[str]] = {}
        for section in SECTIONS:
            for term in section.terms:
                for form in term.written:
                    terms_by_form.setdefault(form.lower(), set()).add(term.term)

        assert not [form for form, terms in terms_by_form.items() if len(terms) > 1]

    def test_a_term_is_written_as_its_own_name_and_its_other_forms(self) -> None:
        terms = {term.term: term for section in SECTIONS for term in section.terms}

        assert terms["Ryczałt"].written == ("Ryczałt", "ryczałtu")
        assert terms["JPK_V7M, JPK_V7K"].written == ("JPK_V7M", "JPK_V7K", "JPK-V7M")


class AnchorTests(SimpleTestCase):
    """An anchor is the words in plain lowercase letters, hyphenated."""

    def test_the_polish_letters_lose_their_marks(self) -> None:
        assert anchor_for("Różnica kursowa") == "roznica-kursowa"
        assert anchor_for("FGŚP") == "fgsp"

    def test_l_with_a_stroke_is_spelled_out(self) -> None:
        """Ł is a letter of its own rather than L with a mark, so dropping marks would drop it."""
        assert anchor_for("Ryczałt") == "ryczalt"
        assert anchor_for("Łódź") == "lodz"

    def test_anything_but_a_letter_or_a_digit_is_one_hyphen(self) -> None:
        assert anchor_for("JPK_V7M, JPK_V7K") == "jpk-v7m-jpk-v7k"
        assert anchor_for("FA(3)") == "fa-3"
        assert anchor_for("e-Urząd Skarbowy") == "e-urzad-skarbowy"
