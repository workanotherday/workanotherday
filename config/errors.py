"""Which processes report their errors to Sentry: the web process (config/wsgi.py) and every command
but the shell (manage.py), as a command can run with nobody watching: the migrations as the
container starts. The shell and a script that sets Django up itself don't: whoever runs one sees its
error, whose text can hold anything typed there. A command that gives up with a CommandError is not
reported either: Django prints it and exits.

Started by the process rather than by the settings, which a script loads too, and before them, so an
instance they refuse to start is reported as well.
"""

import os


def report() -> None:
    """Report this process's errors to the Sentry project WAD_SENTRY_DSN names, as well as writing
    them to stderr. What an error sends is in wad/error_reports.py. A demo reports under an
    environment of its own, so it can share a project; an instance given no DSN reports nothing."""
    dsn = os.environ.get("WAD_SENTRY_DSN")
    if not dsn:
        return

    from wad import error_reports

    error_reports.start(dsn, environment="demo" if os.environ.get("WAD_DEMO") == "1" else "production")
