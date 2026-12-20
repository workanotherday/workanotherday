"""Reading a rendered page the way a reader sees it rather than the way it is indented."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from django.contrib.messages import constants, get_messages
from django.test import Client

from wad.feedback import refused_field

if TYPE_CHECKING:
    from django.contrib.messages.storage.base import Message
    from django.test.client import _MonkeyPatchedWSGIResponse as Response


def button_labelled(page: str, label: str) -> bool:
    """Whether the page carries a button reading exactly this.

    A label sits on its own line in a template, so the page is read with its whitespace
    collapsed rather than matched against the indentation it happens to be written at. Exact,
    because "Send" and "Send again" are two different offers.
    """
    return f"> {label} <" in " ".join(page.split())


def button_disabled(page: str, button_id: str) -> bool:
    """Whether the button with this id carries the disabled attribute.

    By id rather than by label, an invoice's page carrying two buttons reading "Send" - one for
    KSeF and one for the buyer - and on the attribute rather than the word anywhere on the page:
    every button here is styled `disabled:opacity-40`, so "disabled" appears in the class list
    whether or not anything is disabled.

    Absent is not the same answer as enabled, so a button that is not there at all is a broken
    test rather than a passing one.
    """
    tag = re.search(rf'<button[^>]*\sid="{re.escape(button_id)}"[^>]*>', " ".join(page.split()))
    assert tag is not None, f"no button with id {button_id!r} on this page"

    return re.search(r"\sdisabled[\s>]", tag.group()) is not None


def current_step(page: str) -> str | None:
    """The heading of the step the page's list of steps marks as the current one, or None where it
    marks none."""
    found = re.findall(r'<li class="step step-current".*?<h2[^>]*>(.*?)</h2>', page, re.DOTALL)
    assert len(found) <= 1, found

    return found[0] if found else None


def confirm_unrecord(client: Client, page: str, says: str) -> Response:
    """The answer to confirming Mark as not filed on a filing recorded by hand, which deletes it: the
    button opens the dialog, which says what is lost, and its form alone on the page sends it."""
    found = re.search(r'<dialog id="unrecord-dialog".*?</dialog>', page, re.DOTALL)
    assert found is not None
    dialog = found.group()
    assert 'data-opens="unrecord-dialog">Mark as not filed</button>' in page
    assert page.count('name="unrecord"') == dialog.count('name="unrecord"') == 1
    assert says in dialog

    action = re.search(r'<form method="post" action="([^"]+)"', dialog)
    assert action is not None
    sent = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', dialog))

    return client.post(action.group(1), sent)


def refused(response: Response, *, to: str, field: str = "") -> str:
    """What a refused action said, sent back to the page it was pressed on (wad/feedback.py).

    The one message it left for that page, a red notice at its top, or the message of the field
    on it the refusal is about where `field` names one.
    """
    assert response.status_code == 302, response.status_code
    assert response["Location"] == to, response["Location"]

    errors = [message for message in _left_by(response) if message.level == constants.ERROR]
    assert len(errors) == 1, [message.message for message in errors]
    assert refused_field(errors[0]) == field, errors[0].extra_tags

    return errors[0].message


def said(response: Response) -> list[str]:
    """Everything a request left for the page after it to say (wad/feedback.py)."""
    return [message.message for message in _left_by(response)]


def _left_by(response: Response) -> list[Message]:
    """The messages this request added, apart from any an earlier one left that no page has
    shown yet: the test client keeps them in its cookie until a page is fetched."""
    return list(get_messages(response.wsgi_request)._queued_messages)  # ty: ignore[missing-attribute]


TERM = re.compile(
    r'<span class="term"><button [^>]*aria-controls="[a-z-]*term-\d+">'
    r'(?P<opening>[^<]*)<span class="term-written">(?P<term>[^<]*)</span>'
    r'(?P<closing>[^<]*)</button><span [^>]*class="term-panel">.*?</span></span></span>',
    re.DOTALL,
)


def unmarked(page: str) -> str:
    """The page with each glossary term it marks (wad/templatetags/terms.py) written as it was before."""
    return TERM.sub(r"\g<opening>\g<term>\g<closing>", page)


def marked_terms(page: str) -> list[str]:
    """The glossary terms the page marks, as written, in order."""
    return [match.group("term") for match in TERM.finditer(page)]


def read_unmarked() -> None:
    """Have the test client answer with each page in the application's shell unmarked, for the whole run.

    Every sentence naming a Polish term holds a button and the term's entry, so a test of what a page
    says would otherwise have to take them out first, or pass until the term enters the glossary. The
    page as it was drawn is the response's `as_drawn`.
    """
    request = Client.request

    def requested(self: Client, **environ: object) -> Response:
        response = request(self, **environ)
        if not response.streaming and response.get("Content-Type", "").startswith("text/html"):
            drawn = response.content.decode()
            response.as_drawn = drawn  # ty: ignore[missing-attribute]
            if 'id="sidebar"' in drawn or response.wsgi_request.headers.get("HX-Request"):
                response.content = unmarked(drawn).encode()

        return response

    Client.request = requested
