from typing import cast

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser, OutputWrapper
from django.core.validators import validate_email

from wad.accounts import instance_address, invite, local_address, mail_invite, signup_link
from wad.mail import mail_available
from wad.models import INVITE_LIFETIME


def invite_locally(email: str, stderr: OutputWrapper) -> None:
    """Invite an address of a local instance's seed.

    Mailed when mail goes to a local catcher, so the invitation can be followed from the inbox. A
    real provider is not mailed: the address is on a domain that takes no mail, and every run would
    bounce off it. A catcher that cannot be reached is reported and the seed goes on, since the
    server starts only once the seed is done.
    """
    link = signup_link(local_address(), invite(email))
    if settings.MAIL_CATCHER:
        try:
            mail_invite(email, link)
        except OSError as error:
            stderr.write(f"The invitation was not mailed to {email}: {error}")


class Command(BaseCommand):
    help = (
        "Invite one email address to sign up: prints a single-use link, good for "
        f"{INVITE_LIFETIME.days} days, and emails it too where the instance has a mail server. "
        "Inviting an address again replaces its invitation if it has not been taken up."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email", help="The address the account will have.")

    def handle(self, *args: str, **options: str | None) -> None:  # noqa: ARG002
        email = cast("str", options["email"]).strip().lower()
        try:
            validate_email(email)
        except ValidationError as e:
            raise CommandError("Enter a valid email address.") from e

        try:
            address = instance_address()
        except ImproperlyConfigured as error:
            raise CommandError(str(error)) from error
        link = signup_link(address, invite(email))

        # First, as it is kept nowhere: an email that fails leaves it to be sent another way.
        self.stdout.write(f"Invited {email}. Link:\n{link}")

        if not mail_available():
            self.stdout.write("Not emailed, as no mail server is set up. Send the link yourself.")
            return

        try:
            mail_invite(email, link)
        # Django refuses an address with a ValueError.
        except (OSError, ValueError) as error:
            self.stderr.write(f"Not emailed: {error}. Send the link yourself.")
        else:
            self.stdout.write("Emailed too.")
