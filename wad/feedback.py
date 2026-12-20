"""What the application says back about something done or refused, once the page has moved on.

Said through `django.contrib.messages`, and shown by the page that comes next (docs/design.md):

- `toast`: something done that the page does not show, such as a seller saved. A pale green box
  at the foot of the page, gone after four seconds.
- `notice`: something just done that the page goes on to explain, such as a contract created. A
  green notice at the top of the page, kept until closed or left.
- `warn`: something to be aware of after what was done, such as earlier records to bring over. An
  amber notice at the top of the page, kept until closed or left.
- `refuse`: something refused or gone wrong, sent back to the page it was pressed on. A red
  notice at the top of it, kept until closed or left, or the message of the field on it the
  refusal is about. `refuse_here` says it on the page answered in place.
- `refused_change`: something saved as it changes, refused. The page leaves it as it was and a
  red toast says so.

A form the server would not save is not one of these: it comes back with its fields in error
(`wad/templatetags/feedback.py`). Asked for by htmx, what is said rides back on the answer itself
(`wad.middleware.HtmxMessagesMiddleware`) and the page shows it as a toast.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from django.contrib import messages
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import resolve_url

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from django.contrib.messages.storage.base import Message
    from django.http import HttpRequest

# The tag that keeps something done as a notice at the top of the page; anything else done is a
# toast. allauth's own messages carry no tag of ours, so what it says it did is a toast.
NOTICE = "notice"

# The tag before the id of the field a refusal is about.
FIELD = "field:"

# The tag before what was typed into a field of the form refused, as `<id>=<quoted value>`.
TYPED = "typed:"

# The tag before the path of the page a refusal goes back to, the one page its field and what
# was typed are drawn on.
AT = "at:"

# How much of what was typed into one field is carried back. The fields carried are dates,
# amounts and short names, the longest an OPP's purpose on a PIT-28, which takes 240 characters;
# the messages ride in a cookie.
TYPED_LENGTH = 240


def listed(items: Sequence[str]) -> str:
    """Items named in a sentence: "a, b and c"."""
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def not_done(what: str, reason: object) -> str:
    """What a refusal says: what was not done, then why, as "Not recorded: the month is paid."

    The reason is a sentence of its own elsewhere, so its first word loses its capital, unless
    the word is a name written in capitals, such as KSeF or NIP.
    """
    reason = str(reason)
    if reason[:1].isupper() and not reason[1:2].isupper():
        reason = reason[0].lower() + reason[1:]

    return f"Not {what}: {reason}"


def toast(request: HttpRequest, text: str) -> None:
    """Say that something was done, in a toast on the page that comes next."""
    messages.success(request, text)


def notice(request: HttpRequest, text: str) -> None:
    """Say that something was just done, in a green notice at the top of the page that comes next."""
    messages.success(request, text, extra_tags=NOTICE)


def warn(request: HttpRequest, text: str) -> None:
    """Say something to be aware of, in an amber notice at the top of the page that comes next."""
    messages.warning(request, text, extra_tags=NOTICE)


def refuse(
    request: HttpRequest,
    text: str,
    to: str,
    *args: object,
    field: str = "",
    typed: Mapping[str, object] | None = None,
    **kwargs: object,
) -> HttpResponse:
    """Send back to the page `to` names, with a red notice at its top saying what was refused.

    `to` and the arguments after it are what `redirect` takes: a URL name with its arguments, or
    an address. Given a `field`, the id of the field on that page the refusal is about, it is
    that field's message instead, as a form the server would not save shows it. `typed` maps the
    ids of the form's fields to what was typed into them, which the page draws them holding
    (the `typed` tag in wad/templatetags/feedback.py) rather than what is stored. Both are drawn
    only on the page the refusal goes back to, so another tab's page with a field of the same id
    is not filled in from it.
    """
    to = resolve_url(to, *args, **kwargs)

    tags = [f"{AT}{quote(urlsplit(to).path)}"]
    if field:
        tags.append(f"{FIELD}{field}")
    tags += [f"{TYPED}{key}={quote(str(value)[:TYPED_LENGTH])}" for key, value in (typed or {}).items()]
    messages.error(request, text, extra_tags=" ".join(tags))

    return HttpResponseRedirect(to)


def refuse_here(request: HttpRequest, text: str) -> None:
    """Say something was refused in a red notice at the top of the page drawn in answer to this
    request, for a page that answers in place rather than sending back to another."""
    messages.error(request, text)


def refused_at(message: Message) -> str:
    """The path of the page a refusal goes back to, or nothing for a message no refusal left."""
    return next((unquote(tag.removeprefix(AT)) for tag in message.extra_tags.split() if tag.startswith(AT)), "")


def refused_field(message: Message) -> str:
    """The id of the field a refusal is about, or nothing where it is about none."""
    return next((tag.removeprefix(FIELD) for tag in message.extra_tags.split() if tag.startswith(FIELD)), "")


def typed_into(message: Message) -> dict[str, str]:
    """What a refusal says was typed into each field of the form it refused."""
    pairs = [tag.removeprefix(TYPED).partition("=") for tag in message.extra_tags.split() if tag.startswith(TYPED)]

    return {key: unquote(value) for key, _, value in pairs}


def refused_change(text: str, status: int = 409) -> HttpResponse:
    """Refuse something saved as it changes, such as a day booked off: the page leaves it as it
    was, and shows `text` in a red toast until closed (static/js/feedback.js)."""
    return HttpResponse(text, status=status, content_type="text/plain; charset=utf-8")
