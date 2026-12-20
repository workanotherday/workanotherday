from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from wad import nbp, seeding
from wad.calendar_utils import today_in_poland


class Command(BaseCommand):
    help = (
        "On the demo, fetch from NBP every rate a new account's history and its first invoice convert "
        "at, and keep them, so neither waits on NBP. run.sh runs it as the demo starts."
    )

    def handle(self, *args: str, **options: str | None) -> None:  # noqa: ARG002
        if not settings.DEMO:
            raise CommandError("fetch_demo_rates only runs with WAD_DEMO=1: rates are kept only on the demo.")

        try:
            first_invoice = seeding.keep_rates(today_in_poland())
        except nbp.RateUnavailableError as error:
            message = f"Not every rate was fetched: {error} Signing up fetches what is missing."
            raise CommandError(message) from error

        if not first_invoice:
            self.stdout.write(
                "Every rate a new account's history converts at is kept. Last month's was not fetched: "
                "the first invoice fetches it."
            )
