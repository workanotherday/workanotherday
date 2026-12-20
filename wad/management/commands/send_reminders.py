from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError

from wad.calendar_utils import today_in_poland
from wad.dashboard import LEAD
from wad.notifications import send_reminders


class Command(BaseCommand):
    help = (
        "Have the add-ons do their work before the emails, then email every account "
        f"what falls due: tax dates in the {LEAD.days} days before them, and invoices in the {LEAD.days} days "
        "after their due date, each once, and the add-ons' own. Fails if it "
        "was refused, another run is going, or an account was skipped or the run stopped; the log says why."
    )

    def handle(self, *args: str, **options: object) -> None:  # noqa: ARG002
        try:
            run = send_reminders(today_in_poland())
        except ImproperlyConfigured as error:
            raise CommandError(str(error)) from error

        self.stdout.write(f"Accounts emailed: {run.sent}. Skipped: {run.skipped}.")
        if run.failed:
            raise CommandError(run.stopped or f"Accounts skipped: {run.skipped}.")
