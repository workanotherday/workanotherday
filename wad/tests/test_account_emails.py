"""Every email about an account goes with an HTML version in the application's look, which says
what its text version says, draws its link as a button, and loads nothing. An email that lists
items links each item instead, its address written under it in the text version.

Rendered by allauth's adapter, which sends each of them, the invitation included, from the sample
values /design/ draws them with (wad.design.EMAILS). The flows that send them are tested where
they are: test_accounts.py, test_two_factor.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from allauth.account.adapter import get_adapter
from django.test import SimpleTestCase

from wad.design import EMAILS
from wad.tests.emails import addresses_of, html_of, words_of

if TYPE_CHECKING:
    from collections.abc import Mapping

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"

# What the button an email draws its link as reads.
LABELS = {
    "account/email/invitation": "Create account",
    "account/email/email_confirmation": "Confirm email address",
    "account/email/email_confirmation_signup": "Confirm email address",
    "account/email/account_already_exists": "Reset password",
    "account/email/password_reset_key": "Reset password",
    "account/email/password_changed": "Reset password",
    "account/email/password_reset": "Reset password",
    "mfa/email/totp_activated": "Reset password",
    "mfa/email/totp_deactivated": "Reset password",
    "mfa/email/totp_replaced": "Reset password",
    "mfa/email/webauthn_added": "Reset password",
    "mfa/email/webauthn_removed": "Reset password",
    "mfa/email/recovery_codes_generated": "Reset password",
    "mfa/email/too_many_codes": "Reset password",
}

# The emails that list items, each linked, rather than drawing one link as a button.
LISTS = {"account/email/reminders"}

# What an HTML email may not hold: anything that loads, runs or styles from elsewhere.
LOADERS = ["<img", "<script", "<link", "<style", "<iframe", "<object", "<embed", "@import", "src="]


def _link(context: Mapping[str, object]) -> str:
    """The one address an email's sample values give it."""
    (link,) = (value for value in context.values() if isinstance(value, str) and value.startswith("https://"))

    return link


class AccountEmailTests(SimpleTestCase):
    def _render(self, prefix: str):  # noqa: ANN202
        return get_adapter().render_mail(prefix, "you@example.com", EMAILS[prefix])

    def test_every_account_email_has_an_html_version_drawn_on_the_design_page(self) -> None:
        """Every text email under account/email/ and mfa/email/ but the bases, found on disk, so
        an email added without its HTML version, or left off /design/, fails here."""
        prefixes = {
            str(path.relative_to(TEMPLATES)).removesuffix("_message.txt")
            for folder in ("account/email", "mfa/email")
            for path in (TEMPLATES / folder).glob("*_message.txt")
            if not path.name.startswith("base_")
        }

        missing = [prefix for prefix in sorted(prefixes) if not (TEMPLATES / f"{prefix}_message.html").exists()]

        assert prefixes == set(EMAILS) == set(LABELS) | LISTS
        assert not missing, f"No HTML version: {missing}"

    def test_each_is_a_text_body_with_an_html_version_carrying_its_link(self) -> None:
        """The link in the text, and in the HTML twice, as the button and written out under it."""
        for prefix in LABELS:
            with self.subTest(prefix=prefix):
                message = self._render(prefix)
                link = _link(EMAILS[prefix])

                assert link in message.body
                assert addresses_of(html_of(message)) == [link, link]

    def test_the_html_says_what_the_text_says(self) -> None:
        """Word for word, with the wordmark at its head and the button's label before the link."""
        for prefix, label in LABELS.items():
            with self.subTest(prefix=prefix):
                message = self._render(prefix)
                link = _link(EMAILS[prefix])
                said = message.body.replace(link, f"{label} {link}")

                assert words_of(html_of(message)) == " ".join(f"Work Another Day {said}".split())

    def test_a_list_links_each_item_in_the_html_and_writes_its_address_under_it_in_the_text(self) -> None:
        """The HTML links the items in the order the text lists them, each address once, and the
        text writes each on a line of its own after the item's."""
        for prefix in LISTS:
            with self.subTest(prefix=prefix):
                message = self._render(prefix)
                lines = message.body.splitlines()
                written = [line for line in lines if line.startswith("https://")]

                assert written
                assert addresses_of(html_of(message)) == written
                assert all(lines[lines.index(address) - 1] for address in written)

    def test_a_lists_html_says_what_its_text_says_without_the_addresses(self) -> None:
        """Word for word, with the wordmark at its head: the text's addresses are the HTML's links."""
        for prefix in LISTS:
            with self.subTest(prefix=prefix):
                message = self._render(prefix)
                said = "\n".join(line for line in message.body.splitlines() if not line.startswith("https://"))

                assert words_of(html_of(message)) == " ".join(f"Work Another Day {said}".split())


class EmailLookTests(SimpleTestCase):
    """What holds for every email, which an add-on's suite checks of its own."""

    emails: Mapping[str, dict[str, object]] = EMAILS

    def _render(self, prefix: str):  # noqa: ANN202
        return get_adapter().render_mail(prefix, "you@example.com", self.emails[prefix])

    def test_the_html_loads_nothing(self) -> None:
        """No image, script, stylesheet or frame, so opening it fetches nothing from anywhere."""
        for prefix in self.emails:
            with self.subTest(prefix=prefix):
                document = html_of(self._render(prefix)).lower()

                assert [loader for loader in LOADERS if loader in document] == []

    def test_the_html_is_in_a_light_colour_scheme_at_most_600_pixels_wide(self) -> None:
        for prefix in self.emails:
            with self.subTest(prefix=prefix):
                document = html_of(self._render(prefix))

                assert '<meta name="color-scheme" content="light only">' in document
                assert "max-width:600px;" in document
