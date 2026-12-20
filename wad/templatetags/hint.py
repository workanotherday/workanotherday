"""The mark beside a field's or a card's name that opens what it means.

One sentence, and for a card a link on to the guide's section on it, opened in a new tab. Written
where the name is, inside its `.field-head` or `.card-head`:

    <div class="field-head"><label for="nip">NIP</label>
        {% hint "nip-hint" about="About the NIP" %}The seller's tax number.{% endhint %}</div>

    <div class="card-head"><div class="flex items-center gap-1.5"><h2>API tokens</h2>
        {% hint "tokens-hint" about="About API tokens" guide=guide_url %}Read-only access for AI
        assistants, through MCP.{% endhint %}</div></div>

`about` names the mark for a screen reader; `guide`, when given, is where the link goes.
static/js/hint.js opens and closes it.
"""

from __future__ import annotations

from django import template
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

register = template.Library()


@register.simple_block_tag
def hint(content: str, panel_id: str, *, about: str, guide: str = "") -> str:
    """Put everything up to {% endhint %} behind a mark beside the name it is written after."""
    # The content arrives rendered, every variable in it escaped, so the sentence is the markup it
    # was written as; trimmed, it is a plain string again and has to be said to be safe.
    text = mark_safe(content.strip())  # noqa: S308

    return render_to_string("wad/_hint.html", {"id": panel_id, "about": about, "guide": guide, "text": text})
