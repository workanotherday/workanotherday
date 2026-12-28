import sys
import tempfile
from typing import IO, cast

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError, CommandParser

from wad import accounts
from wad.account_import import LARGEST_ZIP, MEGABYTE, Imported, RefusedError, ensure_empty, import_account


class Command(BaseCommand):
    help = (
        "Import an account's export, the zip from Settings, into an account that has no records yet: "
        "import_account you@example.com < export.zip"
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email", help="The address the account logs in with.")

    def handle(self, *args: str, **options: str | None) -> None:  # noqa: ARG002
        email = cast("str", options["email"]).strip()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            message = f"No account logs in with {email}. Invite the address and sign up first."
            raise CommandError(message)
        if accounts.unconfirmed_accounts().filter(pk=user.pk).exists():
            message = (
                f"{user.email} is not confirmed yet. Open the link in the email sent to it first: an account left "
                "unconfirmed is deleted, with its records."
            )
            raise CommandError(message)

        try:
            ensure_empty(user)
            with tempfile.TemporaryFile() as file:
                self._receive(sys.stdin.buffer, file)
                imported = import_account(user, file)
        except RefusedError as error:
            message = f"Nothing was imported. {error}"
            raise CommandError(message) from error

        self._report(user, imported)

    @staticmethod
    def _receive(sent: IO[bytes], file: IO[bytes]) -> None:
        """Keep the zip in a temporary file, as it is read from its end, which its input can't be."""
        if sent.isatty():
            raise RefusedError("Send the export to the command: import_account you@example.com < export.zip.")

        while chunk := sent.read(MEGABYTE):
            file.write(chunk)
            if file.tell() > LARGEST_ZIP:
                message = f"The export is over {LARGEST_ZIP // MEGABYTE} MB, the most an import takes."
                raise RefusedError(message)

        if not file.tell():
            raise RefusedError("The command received nothing. Run docker exec with -i, and check the export's path.")

        file.seek(0)

    def _report(self, user: User, imported: Imported) -> None:
        self.stdout.write(
            f"Imported into {user.email}. Sellers: {imported.sellers}, buyers: {imported.buyers}, "
            f"contracts: {imported.contracts}, invoices: {imported.invoices}."
        )

        left_out = []
        if imported.ksef_tokens:
            left_out.append("KSeF tokens. Enter them again on each seller's page.")
        if imported.calendar_address:
            left_out.append(
                "The calendar address. Create a new one in Settings, and choose again which dates it carries."
            )
        if imported.unknown:
            left_out.append(f"Records of add-ons: {', '.join(imported.unknown)}.")
        if left_out:
            self.stdout.write("Not imported:")
            for each in left_out:
                self.stdout.write(f"- {each}")
