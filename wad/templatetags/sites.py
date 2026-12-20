"""The address of the demo a page links to (DEMO_URL), the address a user writes to (SUPPORT_EMAIL), and the
one the application was asked at. An instance given no demo leaves out the link to it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import template
from django.conf import settings

if TYPE_CHECKING:
    from django.http import HttpRequest

register = template.Library()


@register.simple_tag
def demo_url() -> str:
    return settings.DEMO_URL


@register.simple_tag
def support_email() -> str:
    return settings.SUPPORT_EMAIL


def request_origin(request: HttpRequest) -> str:
    """The address the application was asked at, which its public pages, the guide's, are named by."""
    return request.build_absolute_uri("/").removesuffix("/")


@register.simple_tag(takes_context=True)
def app_url(context: template.Context) -> str:
    return request_origin(context["request"])
