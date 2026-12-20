"""What a page says back: its fields in error, and the messages `wad/feedback.py` left for it.

A form the server would not save comes back with `errors` in its context, a dict from each field's
id to what to enter there, in the order the fields stand on the form. Each field says so itself:

    <input id="nip" name="nip" class="field w-full" {% invalid "nip" %}>
    {% field_error "nip" %}

`invalid` outlines the field in red and ties it to its message; `field_error` writes the message
under it. `wad/_error_summary.html` lists every message at the form's head. A field an action
refused (`wad.feedback.refuse` with a `field`) is drawn the same way on the page it goes back to.
The form comes back with a 200, so that the browser logs no failed request.

The messages are shown by `wad/_notices.html`, after a page's heading, and by the toasts
`wad/base.html` draws at the foot of every page. A page that shows no notices still loses none:
they are drawn as toasts instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import template
from django.contrib.messages import constants
from django.template.loader import render_to_string
from django.utils.html import format_html

from wad.feedback import NOTICE, refused_at, refused_field, typed_into

if TYPE_CHECKING:
    from django.contrib.messages.storage.base import Message

register = template.Library()

# The notice each level of message is drawn as. Something to act on is amber, the notice's own.
NOTICE_KINDS = {
    constants.ERROR: "notice-error",
    constants.SUCCESS: "notice-success",
    constants.WARNING: "",
    constants.INFO: "notice-neutral",
    constants.DEBUG: "notice-neutral",
}


def _refusals_here(context: template.Context) -> list[Message]:
    """The refusals that came back to this page, rather than to one another tab is opening."""
    request = context.get("request")
    path = request.path if request is not None else ""

    return [message for message in (context.get("messages") or ()) if refused_at(message) == path]


def _errors(context: template.Context) -> dict[str, str]:
    """The fields in error: those of the form the page came back with, and those an action
    refused on the page before this one (`wad.feedback.refuse`)."""
    refused = {refused_field(message): message.message for message in _refusals_here(context) if refused_field(message)}

    return {**refused, **(context.get("errors") or {})}


def _drawn(context: template.Context) -> set[str]:
    """The ids of the fields this page has drawn a message under, noted on its request."""
    request = context.get("request")
    if request is None:
        return set()

    if not hasattr(request, "fields_drawn"):
        request.fields_drawn = set()

    return request.fields_drawn


def _is_field(message: Message) -> bool:
    return bool(refused_field(message))


@register.simple_tag(takes_context=True)
def invalid(context: template.Context, field: str) -> str:
    """The attributes marking a field the server refused, and naming its message; nothing otherwise."""
    if field not in _errors(context):
        return ""

    return format_html(' aria-invalid="true" aria-describedby="{}-error"', field)


@register.simple_tag(takes_context=True)
def field_error(context: template.Context, field: str) -> str:
    """The line under a field the server refused, saying what to enter; nothing otherwise."""
    message = _errors(context).get(field)
    if not message:
        return ""

    _drawn(context).add(field)

    return render_to_string("wad/_field_error.html", {"field": field, "message": message})


@register.simple_tag(takes_context=True)
def refusal(context: template.Context, place: str) -> str:
    """What an action refused about one place on the page, such as a step, for the page to draw
    there in its own way; nothing otherwise.

        {% refusal "issue" as refused %}{% if refused %}<p class="notice notice-error">{{ refused }}</p>{% endif %}

    Refused with `wad.feedback.refuse(..., field="issue")`. Drawn there, it is not a toast too.
    """
    message = _errors(context).get(place, "")
    if message:
        _drawn(context).add(place)

    return message


def _is_toast(message: Message) -> bool:
    return message.level == constants.SUCCESS and NOTICE not in message.extra_tags.split()


@register.simple_tag(takes_context=True)
def notices(context: template.Context) -> list[Message]:
    """The messages for the top of this page: everything but a toast.

    Noted on the request, so the toasts know the page had a place for them.
    """
    request = context.get("request")
    if request is not None:
        request.notices_shown = True

    return [message for message in (context.get("messages") or ()) if not _is_toast(message) and not _is_field(message)]


@register.simple_tag(takes_context=True)
def toasts(context: template.Context) -> list[Message]:
    """The messages for the foot of this page: its toasts, its notices where it showed none, and a
    field's message where the page did not draw the field, such as a form a second tab has
    since made unnecessary."""
    request = context.get("request")
    shown = getattr(request, "notices_shown", False)
    drawn = _drawn(context)
    here = _refusals_here(context)

    def at_the_foot(message: Message) -> bool:
        if _is_field(message):
            return message not in here or refused_field(message) not in drawn

        return _is_toast(message) or not shown

    return [message for message in (context.get("messages") or ()) if at_the_foot(message)]


@register.simple_tag(takes_context=True)
def typed(context: template.Context, field: str, stored: object = "") -> object:
    """What a field holds: what was typed into it where an action refused its form, otherwise
    what is stored.

        <input id="paid_on" ... value="{% typed "paid_on" today|date:'Y-m-d' %}">
    """
    for message in _refusals_here(context):
        found = typed_into(message)
        if field in found:
            return found[field]

    return stored


@register.simple_tag(takes_context=True)
def kept(context: template.Context, field: str, stored: object = "") -> object:
    """What a field holds on a form the server would not save: what was submitted in it, even
    empty, and what is stored where nothing was, as for a field hidden and so not sent.

        <input id="email" name="email" ... value="{% kept "email" party.email %}">
    """
    submitted = context.get("form_data")
    if submitted is not None and field in submitted:
        return submitted[field]

    return stored


@register.filter
def notice_kind(message: Message) -> str:
    """The class drawing a message as a notice of its kind."""
    return NOTICE_KINDS.get(message.level, "")


@register.filter
def is_error(message: Message) -> bool:
    return message.level == constants.ERROR
