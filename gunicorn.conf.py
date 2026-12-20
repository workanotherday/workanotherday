"""gunicorn's access log and the daily runs, for run.sh's gunicorn; the rest of its settings are
there.

The access log has one line per request: the method, the path, the status, the bytes sent, the
time taken and the user agent. It is what tells apart whatever reaches the machine - a calendar
polling its feed, the MCP connector, a crawler. A health check every 30 seconds is about 2,880
lines a day, most of the log.

The daily runs (wad/daily_run.py), the reminders at 08:00 and the add-ons' night at 01:00, are threads
in the worker, started once the worker has loaded the application and stopped as it exits. The
hooks import Django inside them: this file is read by gunicorn's arbiter, which never sets Django
up.
"""

accesslog = "-"
access_log_format = '%(m)s %(U)s %(s)s %(b)s %(M)sms "%(a)s"'
logger_class = "wad.access_log.AccessLogger"


def post_worker_init(worker):  # noqa: ANN001, ANN201
    """Start the daily runs in the worker: never on the demo, whose visitors' addresses are real and
    whose business is not, nor on a local instance, where `manage.py send_reminders` runs the
    reminders by hand."""
    from django.conf import settings

    if settings.LOCAL or settings.DEMO:
        return

    from wad.daily_run import runs

    worker.daily_runs = runs()
    for run in worker.daily_runs:
        run.start()


def worker_exit(server, worker):  # noqa: ANN001, ANN201, ARG001
    """Stop the daily runs as the worker exits, which on a deploy's SIGTERM is once the requests in
    progress have finished. Each stops where it can (`daily_run.DailyRun.stop`)."""
    for run in getattr(worker, "daily_runs", []):
        run.stop()
