from django.core.management.base import BaseCommand

from wad.accounts import UNUSED_INVITE_KEPT, delete_stale_invitations


class Command(BaseCommand):
    help = (
        f"Delete the invitations not taken up {UNUSED_INVITE_KEPT.days} days after they expired, as the "
        "daily run does: for just before a backup, so that it holds none of them."
    )

    # The checks import every view, about 100 MB more than the command needs.
    requires_system_checks = ()

    def handle(self, *args: str, **options: object) -> None:  # noqa: ARG002
        invites = delete_stale_invitations()
        self.stdout.write(f"Deleted {invites} invitations.")
