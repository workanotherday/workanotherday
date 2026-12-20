"""Deleting the invitations not taken up past their time (`manage.py delete_stale_invitations`)."""

from __future__ import annotations

import datetime
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from wad.accounts import UNUSED_INVITE_KEPT, invite
from wad.calendar_utils import now_in_poland
from wad.models import Invite


class StaleInvitationTests(TestCase):
    """An invitation not taken up 30 days after it expired is deleted, by this command as by the
    daily run (test_daily_run)."""

    def _invite(self, email: str, expired: datetime.timedelta) -> Invite:
        invite(email)
        Invite.objects.filter(email=email).update(expires_at=now_in_poland() - expired)

        return Invite.objects.get(email=email)

    def _delete(self) -> str:
        out = StringIO()
        call_command("delete_stale_invitations", stdout=out)

        return out.getvalue()

    def test_an_invitation_not_taken_up_past_its_time_is_deleted(self) -> None:
        self._invite("old@example.com", UNUSED_INVITE_KEPT + datetime.timedelta(minutes=1))
        self._invite("recent@example.com", UNUSED_INVITE_KEPT - datetime.timedelta(minutes=1))

        printed = self._delete()

        assert list(Invite.objects.values_list("email", flat=True)) == ["recent@example.com"]
        assert printed == "Deleted 1 invitations.\n"

    def test_an_invitation_taken_up_stays_with_its_account(self) -> None:
        """It is the account's record of how it was let in, deleted with the account."""
        user = User.objects.create_user(username="taken", email="taken@example.com")
        taken = self._invite("taken@example.com", UNUSED_INVITE_KEPT * 10)
        Invite.objects.filter(pk=taken.pk).update(used_at=timezone.now(), used_by=user)

        self._delete()

        assert Invite.objects.filter(pk=taken.pk).exists()
