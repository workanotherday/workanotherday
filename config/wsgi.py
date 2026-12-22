"""
WSGI config for wad project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import os

from django.conf import settings
from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# Errors are reported to Sentry from here alone, the web process and the daily runs in it, and not from
# the settings, which a command and a script load too: whoever runs one sees its error. A demo reports
# under an environment of its own, so it can share a project.
if settings.SENTRY_DSN:
    from wad import error_reports

    error_reports.start(settings.SENTRY_DSN, environment="demo" if settings.DEMO else "production")

application = get_wsgi_application()
