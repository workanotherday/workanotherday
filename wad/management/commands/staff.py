from typing import cast

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError, CommandParser

from wad.accounts import ready_for_admin


class Command(BaseCommand):
    help = (
        "Make an account staff, which opens the Admin section to it, or take staff away with --remove. "
        "Only an account with two-factor authentication on is made staff, except on a local instance."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email", help="The address the account logs in with.")
        parser.add_argument("--remove", action="store_true", help="Take staff away from the account.")

    def handle(self, *args: str, **options: str | bool | None) -> None:  # noqa: ARG002
        email = cast("str", options["email"]).strip()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            message = f"No account logs in with {email}."
            raise CommandError(message)

        if options["remove"]:
            user.is_staff = False
            user.save(update_fields=["is_staff"])
            self.stdout.write(f"{user.email} is no longer staff.")
            return

        if not ready_for_admin(user):
            message = f"{user.email} has no two-factor authentication. Turn it on in Settings first."
            raise CommandError(message)

        user.is_staff = True
        user.save(update_fields=["is_staff"])
        self.stdout.write(f"{user.email} is staff.")
