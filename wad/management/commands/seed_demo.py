from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from wad import accounts, keys
from wad.calendar_utils import today_in_poland
from wad.management.commands.invite import invite_locally
from wad.management.commands.seed_dev import INVITED_EMAIL, PASSWORD

USERNAME = "demo"
EMAIL = "demo@example.com"


class Command(BaseCommand):
    help = (
        "On a local demo, make an account with the history a sign-up on the demo starts with, and an "
        "invitation to sign up with. make run runs it on a new demo database."
    )

    def handle(self, *args: str, **options: str | None) -> None:  # noqa: ARG002
        if not (settings.DEMO and settings.LOCAL):
            raise CommandError(
                "seed_demo only runs on a local demo (WAD_DEMO=1 with WAD_LOCAL=1): its password is public knowledge."
            )

        if User.objects.filter(email=EMAIL).exists():
            message = f"{EMAIL} has an account already."
            raise CommandError(message)

        # The steps of a sign-up on the demo (`accounts.SignupForm.save`), with the account made as
        # allauth makes one from an invitation: unable to log in until it is seeded, its address
        # confirmed.
        today = today_in_poland()
        try:
            accounts.fetch_rates(today)
            user = User.objects.create_user(USERNAME, EMAIL, PASSWORD, is_active=False)
            EmailAddress.objects.create(user=user, email=EMAIL, primary=True, verified=True)
            accounts.seed(user, keys.create(user, PASSWORD), today)
        except accounts.SeedFailedError as error:
            message = f"No account made: its history could not be seeded. {error.__cause__}"
            raise CommandError(message) from error

        invite_locally(INVITED_EMAIL, self.stderr)
