"""The settings the tests run with: a deployed instance's, the same whatever the shell that starts them exports.

Only two of the shell's own variables count: the add-ons the suite runs with, and where `make static`
collected the static files. The environment is put back once the settings are read, so an add-on's
tests find the variables it reads itself.
"""

import os
from unittest import mock

from wad.tests.deployment import DEPLOYED
from wad.tests.mail_limit import EMAILS_PER_DAY

with mock.patch.dict(os.environ):
    for name in list(os.environ):
        if name.startswith("WAD_") and name not in {"WAD_ADDONS", "WAD_STATIC_ROOT"}:
            del os.environ[name]

    # Sign-up open to anyone and a daily email limit. The tests of an instance without them turn them
    # off themselves.
    os.environ.update(DEPLOYED, WAD_OPEN_SIGNUP="1", WAD_EMAILS_PER_DAY=str(EMAILS_PER_DAY))

    from config.settings import *  # noqa: F403

# The test client speaks http, and a deployment answers http with a redirect to https, so leaving
# this on turns every request in the suite into a 301.
SECURE_SSL_REDIRECT = False

# There is a mail server to submit through: Django points every configured mailer at its in-memory
# backend, so what the tests send is captured rather than submitted. The classes that want the other
# answer override it themselves.
MAIL_CONFIGURED = True
