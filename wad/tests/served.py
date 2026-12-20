"""What the application and its add-ons serve: their URLs, but for those of config/urls.py itself, and
their templates."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path

from django.apps import apps
from django.urls import URLPattern

from wad import addons, urls


def served_patterns() -> list[URLPattern]:
    """Every pattern of `wad.urls` and of each add-on's URL module."""
    found = list(urls.urlpatterns)
    for addon in addons.installed():
        if addon.urls:
            found.extend(import_module(addon.urls).urlpatterns)

    assert all(isinstance(pattern, URLPattern) for pattern in found)

    return found


def template_files() -> list[Path]:
    """Every template of the application and of each add-on."""
    directories = [Path(config.path) / "templates" for config in (apps.get_app_config("wad"), *addons.installed())]

    return [path for directory in directories for path in sorted(directory.rglob("*.html"))]


def template_name(path: Path) -> str:
    """The name a template is included by, such as "wad/_dialog.html"."""
    return str(path).rpartition("/templates/")[2]
