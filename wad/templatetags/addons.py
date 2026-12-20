"""What the add-ons add to the frame of every page."""

from __future__ import annotations

from django import template
from django.urls import reverse

from wad import addons

register = template.Library()


@register.simple_tag
def footer_notes() -> list[str]:
    """What the add-ons say beside the logo in a visitor's footer. A tag rather than a context processor, as a
    server error's page is drawn without a request."""
    return [addon.footer_note for addon in addons.installed() if addon.footer_note]


def _app_origin(context: template.Context) -> str:
    """The application's address on a page built for another site, and empty on the application's own."""
    return context.get("app_origin") or ""


@register.simple_tag(takes_context=True)
def home_url(context: template.Context) -> str:
    """Where the footer's logo leads, and a visitor's in the header: the site the instance belongs to, or
    the application's home where no add-on names one."""
    app_origin = _app_origin(context)
    homes = (addon.home(app_origin) for addon in addons.installed())

    return next(filter(None, homes), f"{app_origin}{reverse('index')}")


@register.simple_tag(takes_context=True)
def visitor_links(context: template.Context) -> list[tuple[str, str]]:
    return [link for addon in addons.installed() for link in addon.visitor_links(_app_origin(context))]


@register.simple_tag(takes_context=True)
def footer_links(context: template.Context) -> list[tuple[str, str]]:
    return [link for addon in addons.installed() for link in addon.footer_links(_app_origin(context))]


@register.simple_tag
def account_links() -> list[tuple[str, str]]:
    return [link for addon in addons.installed() for link in addon.account_links()]
