"""The logo, which carries the demo's mark on every page of the demo, and the band that says on
the dashboard that the demo is for testing only, with no real data.

Read off settings rather than the request's context, so a page drawn without a request, such as
500.html, carries the mark too.

The logo leads home for an account holder, and for a visitor, whose home would be the login page
again, to the site the instance belongs to, where an add-on names one. A page drawn without a request
knows no visitor, and leads home.
"""

from __future__ import annotations

from django import template
from django.conf import settings
from django.urls import reverse

from wad.templatetags.addons import home_url

register = template.Library()


@register.inclusion_tag("wad/_logo.html", takes_context=True)
def logo(context: template.Context, *, in_drawer: bool = False) -> dict[str, object]:
    user = context.get("user")
    visitor = user is not None and not user.is_authenticated

    return {
        "demo": settings.DEMO,
        "in_drawer": in_drawer,
        "home": home_url(context) if visitor else reverse("index"),
    }


@register.inclusion_tag("wad/_demo_band.html")
def demo_band() -> dict[str, bool]:
    return {"demo": settings.DEMO}
