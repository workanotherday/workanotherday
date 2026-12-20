import re
from pathlib import Path
from unittest import TestCase

from wad.tests.served import template_files, template_name

TEMPLATES = template_files()

# What a request that destroys something posts to: a URL name this application deletes through,
# or the one such address handed to a template as a variable instead of resolved in it, or the name
# handed to it as one (`delete`, of wad/_month_documents.html). With them,
# sending an invitation from the Accounts page, which asks first as every change there does.
DESTRUCTIVE = re.compile(r"'(\w*_delete|clear_time_off|admin_invite|admin_invitation_resend)'|delete_url|url delete ")

# How far past the opening of a tag its attributes may run before the question is taken to be
# absent. Every form here fits well inside it, and reading to the end of the file instead
# would find a question belonging to some later tag.
TAG_LINES = 6


class CommentSyntaxTests(TestCase):
    """Django's {# #} spans one line only, so a wrapped one is printed as body text.

    Checked against the sources rather than against rendered pages, so a template no test
    happens to render is covered too.
    """

    def test_every_short_comment_closes_on_its_own_line(self) -> None:
        wrapped = [
            f"{path.name}:{number}: {line.strip()}"
            for path in TEMPLATES
            for number, line in enumerate(path.read_text().splitlines(), start=1)
            if "{#" in line and "#}" not in line
        ]

        assert not wrapped, "Wrap these in {% comment %} instead: " + "; ".join(wrapped)

    def test_the_scan_reaches_the_templates(self) -> None:
        """A glob matching nothing would make the check above pass without looking."""
        assert len(TEMPLATES) > 10


class DestructiveActionTests(TestCase):
    """Nothing is destroyed without being asked about first.

    Checked against the sources for the same reason the comment scan is: a destructive action
    added to a page no test happens to exercise is exactly the one that would go unasked.

    Three ways of asking. A form goes through the submit listener in `static/js/ui.js` and
    carries `data-confirm`; a request off a button is htmx's and carries `hx-confirm`; and a form
    in a dialog (wad/_dialog.html) is sent from the question the dialog puts. A form is in a
    dialog when its address, resolved `as` a variable, is the `action` of a `wad/_confirm.html` or
    `wad/_delete_account.html` dialog included in the lines after it, or when the template
    holding it is only ever included as a dialog's `content_template`.
    """

    @staticmethod
    def _unasked(sources: dict[str, str]) -> list[str]:
        """Each destructive line of these templates, by name, that nothing asks about first."""
        found = []
        for name, text in sources.items():
            if _only_in_dialogs(name, sources):
                continue

            lines = text.splitlines()
            for number, line in enumerate(lines, start=1):
                if not DESTRUCTIVE.search(line):
                    continue

                tag = "\n".join(lines[number - 1 : number - 1 + TAG_LINES])
                if "data-confirm=" not in tag and "hx-confirm=" not in tag and not _confirmed_in_dialog(line, tag):
                    found.append(f"{Path(name).name}:{number}")

        return found

    def test_every_destructive_action_asks_first(self) -> None:
        unasked = self._unasked({template_name(path): path.read_text() for path in TEMPLATES})

        assert not unasked, "Ask in a dialog, or give these a data-confirm or hx-confirm question: " + "; ".join(
            unasked
        )

    def test_the_scan_finds_the_destructive_actions(self) -> None:
        """A pattern matching nothing would make the check above pass without looking."""
        matched = [line for path in TEMPLATES for line in path.read_text().splitlines() if DESTRUCTIVE.search(line)]

        assert len(matched) > 5

    def test_a_dialog_nearby_asks_nothing_for_a_form_it_does_not_send(self) -> None:
        unasked = self._unasked(
            {
                "wad/page.html": (
                    '<form method="post" action="{% url \'seller_delete\' pk=1 %}">\n'
                    "{% url 'reset_calendar_token' as reset_url %}\n"
                    '{% include "wad/_dialog.html" with dialog_id="reset" content_template="wad/_confirm.html" '
                    "action=reset_url %}\n"
                )
            }
        )

        assert unasked == ["page.html:1"]

    def test_a_dialog_asks_for_the_address_it_is_handed(self) -> None:
        unasked = self._unasked(
            {
                "wad/page.html": (
                    "{% url 'seller_delete' pk=1 as delete_seller_url %}\n"
                    '{% include "wad/_dialog.html" with dialog_id="delete" content_template="wad/_confirm.html" '
                    "action=delete_seller_url %}\n"
                )
            }
        )

        assert unasked == []

    def test_a_dialogs_contents_shown_outside_a_dialog_are_unasked(self) -> None:
        contents = '<form method="post" action="{% url \'account_delete\' %}">\n'
        dialog = '{% include "wad/_dialog.html" with dialog_id="delete" content_template="wad/_delete.html" %}\n'

        assert self._unasked({"wad/_delete.html": contents, "wad/settings.html": dialog}) == []
        assert self._unasked(
            {
                "wad/_delete.html": contents,
                "wad/settings.html": dialog,
                "wad/other.html": '{% include "wad/_delete.html" %}\n',
            }
        ) == ["_delete.html:1"]


def _confirmed_in_dialog(line: str, tag: str) -> bool:
    """Whether this line resolves an address `as` a variable that a confirming dialog in the lines
    after it posts to."""
    resolved = re.search(r"\bas (\w+) %}", line)
    if resolved is None:
        return False

    dialog = re.compile(
        rf'"wad/_dialog\.html".*content_template="wad/_(confirm|delete_account)\.html".*\baction={resolved.group(1)}\b'
    )

    return any(dialog.search(each) for each in tag.splitlines()[1:])


def _only_in_dialogs(name: str, sources: dict[str, str]) -> bool:
    """Whether the template `name` is included somewhere, and every time as a dialog's contents."""
    mentions = [line for text in sources.values() for line in text.splitlines() if f'"{name}"' in line]

    return bool(mentions) and all(
        '"wad/_dialog.html"' in line and f'content_template="{name}"' in line for line in mentions
    )
