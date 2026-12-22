"""The Admin section: what runs the instance rather than one account.

Staff alone reach it, and only with an authenticator app set up and a code from it or a recovery
code given in the session, since a stolen password alone must not open it; on a local instance,
staff alone. Anyone else gets a 404 on every admin
URL, GET or POST, before its method or its CSRF token is looked at; a visitor is sent to log in.
Staff without admin access see the section, but every admin page says what to do instead of
showing itself, and every admin action is refused. Entering the contribution bases is one of
those actions: the bases page is editable only with admin access. Inviting an address, revoking
an invitation and deleting another account, on the Accounts page, are others.
"""

from __future__ import annotations

import datetime
import re
import smtplib
import time
from typing import TYPE_CHECKING
from unittest import mock

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, format_hotp_value, generate_totp_secret, hotp_value
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from wad.accounts import invite
from wad.models import (
    Contract,
    DefaultMailLimit,
    HealthContributionYear,
    Invite,
    Invoice,
    MailLimit,
    SocialContributionYear,
)
from wad.tests.factories import give_admin_access, make_contract, store_invoice
from wad.tests.http import no_network
from wad.tests.pages import refused, said
from wad.tests.served import served_patterns
from wad.tests.test_keys import EMAIL, PASSWORD, _owner
from wad.views import INVITED_ALREADY, SECOND_FACTOR_NEEDED, TWO_FACTOR_OFF

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as Response

YEAR = 2027

# What an admin page says in place of itself to staff without two-factor authentication, and to
# staff with it who have not given it in this session: an account with the app gives a code.
TWO_FACTOR_OFF_NOTICE = (
    'Turn on two-factor authentication in <a href="/settings/" class="link">Settings</a> to use Admin.'
)
SECOND_FACTOR_LINK = f'<a href="{reverse("mfa_reauthenticate")}?next=/admin/accounts/" class="link">'

# The admin pages.
ADMIN_PAGES = [reverse("admin"), reverse("admin_accounts")]

# Every admin action, what each says it did not do when refused, and the page it goes back to:
# entering and clearing the bases, inviting an address, inviting one again, revoking an invitation
# and deleting an account, changing an account's email limit and the default one. The bases are
# entered for YEAR, which holds none, and cleared for CLEARED, which holds both. The invitation
# sent again and revoked is the one `_open_invitation` makes, and the account deleted and limited
# the one `_other_account` makes.
CLEARED = YEAR + 1
INVITED = "invited@example.com"
OPEN_INVITATION = 7
OTHER = "other@example.com"
OTHER_ACCOUNT = 9
ACCOUNTS_PAGE = reverse("admin_accounts")
ADMIN_ACTIONS = {
    reverse("health_bases_record", kwargs={"year": YEAR}): (
        "saved",
        {"wage": "9700.00"},
        reverse("contribution_bases", kwargs={"year": YEAR}),
    ),
    reverse("health_bases_remove", kwargs={"year": CLEARED}): (
        "cleared",
        {},
        reverse("contribution_bases", kwargs={"year": CLEARED}),
    ),
    reverse("social_bases_record", kwargs={"year": YEAR}): (
        "saved",
        {"minimum_wage": "4806.00", "forecast_wage": "9420.00"},
        reverse("contribution_bases", kwargs={"year": YEAR}),
    ),
    reverse("social_bases_remove", kwargs={"year": CLEARED}): (
        "cleared",
        {},
        reverse("contribution_bases", kwargs={"year": CLEARED}),
    ),
    reverse("admin_invite"): ("sent", {"email": "someone@example.com"}, ACCOUNTS_PAGE),
    reverse("admin_invitation_resend", kwargs={"pk": OPEN_INVITATION}): ("sent", {}, ACCOUNTS_PAGE),
    reverse("admin_invitation_delete", kwargs={"pk": OPEN_INVITATION}): ("revoked", {}, ACCOUNTS_PAGE),
    reverse("admin_account_delete", kwargs={"pk": OTHER_ACCOUNT}): ("deleted", {"email": OTHER}, ACCOUNTS_PAGE),
    reverse("admin_account_mail_limit", kwargs={"pk": OTHER_ACCOUNT}): ("saved", {"per_day": "50"}, ACCOUNTS_PAGE),
    reverse("admin_mail_default"): ("saved", {"per_day": "50"}, ACCOUNTS_PAGE),
}

# The link of an invitation just made, in its email or on the page.
LINK = re.compile(r"http://testserver(/accounts/signup/\?invite=[\w-]+)")

# A sending mail server that is not there, so every email sent fails.
NO_MAIL_SERVER = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {"host": "127.0.0.1", "port": 1, "timeout": 5},
    }
}


def _dialog_title(dialog: str) -> str:
    """The title a dialog's markup opens with (wad/_dialog.html), markup and all."""
    title = re.search(r'class="min-w-0 break-words text-lg font-semibold">(.*?)</h2>', dialog)
    assert title is not None

    return title.group(1)


def _not_done(what: str, reason: str) -> str:
    return f"Not {what}: {reason[0].lower()}{reason[1:]}"


class AdminTestCase(TestCase):
    def _enforce_csrf(self) -> None:
        """Check every POST from here on for its CSRF token, as a browser's is, so a refusal for a
        missing one is seen where it would come."""
        self.client.handler.enforce_csrf_checks = True

    def _staff(self, *, admin_access: bool = True) -> User:
        """A staff account the client is logged in as, with admin access or with no
        authenticator app set up."""
        user = User.objects.create_user(username="staff", email="staff@example.com", is_staff=True)
        self.client.force_login(user)
        if admin_access:
            give_admin_access(self.client, user)

        return user

    @staticmethod
    def _open_invitation() -> None:
        """The invitation not yet taken up that the walk's Invite again and Revoke name."""
        Invite.objects.create(
            pk=OPEN_INVITATION,
            email=INVITED,
            token_hash="0" * 64,
            expires_at=timezone.now() + datetime.timedelta(days=14),
        )

    @staticmethod
    def _other_account() -> User:
        """The account, not the caller's, that the walk's Delete names."""
        return User.objects.create_user(pk=OTHER_ACCOUNT, username="other", email=OTHER)

    @staticmethod
    def _assert_nobody_invited() -> None:
        """The walk's invitation is still there, and nobody else was invited or emailed."""
        assert list(Invite.objects.values_list("pk", "token_hash")) == [(OPEN_INVITATION, "0" * 64)]
        assert mail.outbox == []


class AccessTests(AdminTestCase):
    def test_every_admin_url_is_a_page_or_an_action_walked_here(self) -> None:
        """So the walks below cover everything: a pattern added under /admin/ fails this until it
        joins them."""
        walked = {resolve(url).url_name for url in [*ADMIN_PAGES, *ADMIN_ACTIONS]}

        assert {pattern.name for pattern in served_patterns() if str(pattern.pattern).startswith("admin/")} <= walked

    def test_every_admin_page_is_a_404_for_an_account_that_is_not_staff(self) -> None:
        """GET or POST alike, a POST without a CSRF token too: whether an admin page exists is
        not something to confirm."""
        self.client.force_login(User.objects.create_user(username="holder", email="holder@example.com"))
        self._enforce_csrf()

        for url in ADMIN_PAGES:
            assert self.client.get(url).status_code == 404, url
            assert self.client.post(url).status_code == 404, url

    def test_every_admin_action_is_a_404_for_an_account_that_is_not_staff(self) -> None:
        """Without a CSRF token too, and asked for by GET."""
        self._open_invitation()
        self._other_account()
        self.client.force_login(User.objects.create_user(username="holder", email="holder@example.com"))
        self._enforce_csrf()

        for url, (_, posted, _) in ADMIN_ACTIONS.items():
            assert self.client.get(url).status_code == 404, url
            assert self.client.post(url, posted).status_code == 404, url

        assert not HealthContributionYear.objects.filter(year=YEAR).exists()
        assert not SocialContributionYear.objects.filter(year=YEAR).exists()
        self._assert_nobody_invited()
        assert User.objects.filter(pk=OTHER_ACCOUNT).exists()
        assert not MailLimit.objects.exists()
        assert not DefaultMailLimit.objects.exists()

    def test_a_visitor_is_sent_to_log_in(self) -> None:
        self._enforce_csrf()

        for url in [*ADMIN_PAGES, *ADMIN_ACTIONS]:
            for response in (self.client.get(url), self.client.post(url)):
                assert response.status_code == 302, url
                assert response["Location"].startswith(reverse("account_login")), url

    def test_staff_still_need_the_csrf_token(self) -> None:
        """Checked once the caller is known to be staff, so a forged post saves nothing."""
        self._staff()
        self._enforce_csrf()

        response = self.client.post(reverse("health_bases_record", kwargs={"year": YEAR}), {"wage": "9700.00"})

        assert response.status_code == 403
        assert not HealthContributionYear.objects.filter(year=YEAR).exists()

    def test_the_section_opens_on_accounts(self) -> None:
        self._staff()

        self.assertRedirects(self.client.get(reverse("admin")), reverse("admin_accounts"))


class AccountsTests(AdminTestCase):
    """One table of accounts, newest first, with account data alone."""

    def setUp(self) -> None:
        self.staff = self._staff()

    def _rows(self) -> list[str]:
        body = self.client.get(reverse("admin_accounts")).content.decode()
        table = body[body.index("<tbody>") : body.index("</tbody>")]

        return table.split("<tr")[1:]

    def _row(self, email: str) -> str:
        return next(row for row in self._rows() if f">{email}<" in row)

    def test_every_account_is_listed_newest_first(self) -> None:
        older = User.objects.create_user(username="older", email="older@example.com")
        User.objects.filter(pk=older.pk).update(date_joined=timezone.now() - datetime.timedelta(days=30))
        newer = User.objects.create_user(username="newer", email="newer@example.com")

        rows = self._rows()

        assert len(rows) == 3
        for row, email in zip(rows, (newer.email, self.staff.email, older.email), strict=True):
            assert f">{email}<" in row, email

    def test_a_row_says_when_it_signed_up_and_last_logged_in(self) -> None:
        """In Poland's time, as tables write a date; an account that never logged in says so."""
        holder = User.objects.create_user(username="holder", email="holder@example.com")
        User.objects.filter(pk=holder.pk).update(
            date_joined=datetime.datetime(2025, 3, 14, 23, 30, tzinfo=datetime.UTC),
            last_login=datetime.datetime(2025, 6, 2, 9, 0, tzinfo=datetime.UTC),
        )
        User.objects.create_user(username="idle", email="idle@example.com")

        assert ">15 Mar 2025<" in self._row("holder@example.com")
        assert ">2 Jun 2025<" in self._row("holder@example.com")
        assert "Never" in self._row("idle@example.com")
        assert "Never" not in self._row("holder@example.com")

    def test_a_row_says_whether_two_factor_is_on_and_marks_staff(self) -> None:
        User.objects.create_user(username="holder", email="holder@example.com")

        assert ">On<" in self._row("staff@example.com")
        assert ">Staff<" in self._row("staff@example.com")
        assert ">Off<" in self._row("holder@example.com")
        assert ">Staff<" not in self._row("holder@example.com")

    def test_the_table_carries_nothing_an_account_keeps(self) -> None:
        """Sellers, buyers, contracts and invoices are the account holder's, not the admin's."""
        holder = User.objects.create_user(username="holder", email="holder@example.com")
        contract = make_contract(
            holder,
            name="Kernfeld Systeme",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        record = store_invoice(contract, month=datetime.date(2026, 1, 1), number="HOLDER/1/2026")

        body = self.client.get(reverse("admin_accounts")).content.decode()
        main = body[body.index("<main") :]

        assert "holder@example.com" in main
        for kept in (
            contract.name,
            contract.seller.name,
            contract.buyer.name,
            record.number,
            str(contract.pk),
            str(record.pk),
        ):
            assert kept not in main, kept


class TwoFactorTests(AdminTestCase):
    """Admin access is staff with two-factor authentication on and a second factor given in the session."""

    def _bases_for_clearing(self) -> None:
        HealthContributionYear.objects.create(year=CLEARED, lower_base=5820, middle_base=9700, upper_base=17460)
        SocialContributionYear.objects.create(year=CLEARED, minimum_wage=4806, forecast_average_wage=9420)

    def _assert_refused_every_action(self, reason: str) -> None:
        """Each sent back to its page, saying what was not done and why, with nothing entered for
        the empty year, nothing cleared from the full one, nobody invited, nothing revoked
        and nobody deleted."""
        self._bases_for_clearing()
        self._open_invitation()
        self._other_account()

        for url, (not_done, posted, page) in ADMIN_ACTIONS.items():
            assert refused(self.client.post(url, posted), to=page) == _not_done(not_done, reason), url

        assert not HealthContributionYear.objects.filter(year=YEAR).exists()
        assert not SocialContributionYear.objects.filter(year=YEAR).exists()
        assert HealthContributionYear.objects.get(year=CLEARED).middle_base == 9700
        assert SocialContributionYear.objects.get(year=CLEARED).minimum_wage == 4806
        self._assert_nobody_invited()
        assert User.objects.filter(pk=OTHER_ACCOUNT).exists()
        assert not MailLimit.objects.exists()
        assert not DefaultMailLimit.objects.exists()

    def test_staff_without_it_get_the_notice_on_every_admin_page(self) -> None:
        """The page's title and the notice, and nothing of the page itself: no table, and no form
        to invite with."""
        self._staff(admin_access=False)

        for url in ADMIN_PAGES:
            response = self.client.get(url, follow=True)

            self.assertContains(response, TWO_FACTOR_OFF_NOTICE)
            self.assertNotContains(response, "<table")
            self.assertNotContains(response, 'name="email"')

    def test_staff_without_it_are_refused_every_admin_action(self) -> None:
        self._staff(admin_access=False)

        self._assert_refused_every_action(TWO_FACTOR_OFF)

    def test_staff_without_it_read_the_bases_as_any_account_with_taxes(self) -> None:
        """No field, Save or Clear."""
        HealthContributionYear.objects.create(year=YEAR, lower_base=5820, middle_base=9700, upper_base=17460)
        self._staff(admin_access=False)

        response = self.client.get(reverse("contribution_bases", kwargs={"year": YEAR}))

        assert response.status_code == 200
        self.assertNotContains(response, 'name="wage"')
        self.assertNotContains(response, reverse("health_bases_remove", kwargs={"year": YEAR}))
        self.assertNotContains(response, ">Save<")

    def test_staff_with_it_get_the_pages_and_the_actions(self) -> None:
        self._staff()

        response = self.client.get(reverse("admin_accounts"))
        self.assertContains(response, "<table")
        self.assertNotContains(response, "to use Admin.")
        self.assertContains(self.client.get(reverse("contribution_bases", kwargs={"year": YEAR})), 'name="wage"')

        self.client.post(reverse("health_bases_record", kwargs={"year": YEAR}), {"wage": "9700.00"})

        assert HealthContributionYear.objects.filter(year=YEAR).exists()

    def test_a_session_logged_in_before_it_was_turned_on_has_to_give_the_code(self) -> None:
        """Turning it on asks no code of a session already logged in with the password alone,
        so that session is refused until it gives one, and then let in."""
        user = self._staff(admin_access=False)
        secret = generate_totp_secret()
        TOTP.activate(user, secret)

        response = self.client.get(reverse("admin_accounts"))
        self.assertContains(response, SECOND_FACTOR_LINK)
        self.assertContains(response, "Confirm with two-factor authentication</a> to use Admin.")
        self.assertNotContains(response, "<table")
        self.assertNotContains(self.client.get(reverse("contribution_bases", kwargs={"year": YEAR})), 'name="wage"')
        self._assert_refused_every_action(SECOND_FACTOR_NEEDED)

        with override_settings(MFA_TOTP_TOLERANCE=1):
            response = self.client.post(
                f"{reverse('mfa_reauthenticate')}?next=/admin/accounts/",
                {"code": format_hotp_value(hotp_value(secret, int(time.time()) // 30))},
            )

        self.assertRedirects(response, reverse("admin_accounts"))
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_a_recovery_code_opens_it(self) -> None:
        """Settings shows the recovery codes only for a code given again, never for the password,
        so one of them proves the second factor as the app's code does."""
        user = self._staff(admin_access=False)
        TOTP.activate(user, generate_totp_secret())
        code = RecoveryCodes.activate(user).get_unused_codes()[0]

        response = self.client.post(reverse("mfa_reauthenticate"), {"code": code})

        assert response.status_code == 302
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_a_code_from_an_app_or_codes_since_replaced_does_not_open_it(self) -> None:
        """The code was the old app's, or from the old set of recovery codes, and says nothing
        about those set up now: replacing a lost phone's app takes the access from a session that
        gave its codes."""
        user = self._staff(admin_access=False)
        TOTP.activate(user, generate_totp_secret())
        codes = RecoveryCodes.activate(user)
        self.client.post(reverse("mfa_reauthenticate"), {"code": codes.get_unused_codes()[0]})
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

        for kind in (Authenticator.Type.RECOVERY_CODES, Authenticator.Type.TOTP):
            Authenticator.objects.filter(user=user, type=kind).delete()
        TOTP.activate(user, generate_totp_secret())
        RecoveryCodes.activate(user)

        self.assertContains(self.client.get(reverse("admin_accounts")), SECOND_FACTOR_LINK)

    def test_settings_does_not_turn_it_off_so_access_stays(self) -> None:
        """Through Settings' own way of removing the authenticator app, in the same session, with
        a code given again: refused for staff."""
        user = _owner()
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})
        give_admin_access(self.client, user)

        self.client.post(reverse("mfa_deactivate_totp"))

        assert Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).exists()
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_the_app_gone_takes_access_away_at_once(self) -> None:
        """Removed from the shell, the only way a staff account loses it."""
        user = self._staff()

        Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).delete()

        self.assertContains(self.client.get(reverse("admin_accounts")), TWO_FACTOR_OFF_NOTICE)
        refused(
            self.client.post(reverse("health_bases_record", kwargs={"year": YEAR}), {"wage": "9700.00"}),
            to=reverse("contribution_bases", kwargs={"year": YEAR}),
        )


class LocalInstanceTests(AdminTestCase):
    """A local instance (`settings.LOCAL`) gives staff Admin without two-factor authentication;
    a deployment, the demo included, does not."""

    @override_settings(LOCAL=True)
    def test_staff_without_the_app_get_the_pages_and_the_actions_locally(self) -> None:
        self._staff(admin_access=False)

        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")
        self.client.post(reverse("health_bases_record", kwargs={"year": YEAR}), {"wage": "9700.00"})

        assert HealthContributionYear.objects.filter(year=YEAR).exists()

    @override_settings(LOCAL=True)
    def test_everyone_else_still_gets_a_404_locally(self) -> None:
        self.client.force_login(User.objects.create_user(username="holder", email="holder@example.com"))

        for url in ADMIN_PAGES:
            assert self.client.get(url).status_code == 404, url

    def test_a_deployment_asks_staff_for_the_app_the_demo_too_even_run_locally(self) -> None:
        self._staff(admin_access=False)

        for demo, local in ((False, False), (True, False), (True, True)):
            with override_settings(DEMO=demo, LOCAL=local):
                self.assertContains(self.client.get(reverse("admin_accounts")), TWO_FACTOR_OFF_NOTICE)


class InvitationTests(AdminTestCase):
    """Inviting an address from the Accounts page, as `manage.py invite` does, and the invitations
    not yet taken up, each with Invite again and Revoke."""

    def setUp(self) -> None:
        self.staff = self._staff()

    def _invite(self, email: str = INVITED) -> str:
        """Invite the address from the form, and give the path of the link its email carries."""
        response = self.client.post(reverse("admin_invite"), {"email": email})

        self.assertRedirects(response, ACCOUNTS_PAGE)

        return self._emailed_link()

    @staticmethod
    def _emailed_link() -> str:
        """The path of the link in the last email sent."""
        link = LINK.search(str(mail.outbox[-1].body))
        assert link is not None

        return link.group(1)

    @staticmethod
    def _resend_url() -> str:
        """Where the open invitation's Invite again posts."""
        return reverse("admin_invitation_resend", kwargs={"pk": Invite.objects.get(used_at__isnull=True).pk})

    @staticmethod
    def _sign_up(path: str, email: str = INVITED):  # noqa: ANN205
        """Follow the link and sign up with it, as the invited person's browser would."""
        browser = Client()
        browser.get(path)

        return browser.post(reverse("account_signup"), {"email": email, "password1": PASSWORD})

    def _rows(self) -> list[str]:
        body = self.client.get(ACCOUNTS_PAGE).content.decode()
        table = body[body.index('<caption class="sr-only">Invitations</caption>') :]

        return table[: table.index("</tbody>")].split("<tr")[2:]

    def _assert_link_shown_once(self, response: Response) -> str:
        """The page is answered in place, opening on the dialog that says the email was not sent
        and holds the link, and a reload of it is a plain visit to Accounts, without the link.
        The sidebar marks Accounts under Admin, as on the page itself. Gives the link's path."""
        self.assertContains(response, f"Email to {INVITED} not sent. Send the link another way.")
        admin = response.context["nav_foot"][0]
        assert (admin["label"], admin["pages_open"], admin["pages"][0]["current"]) == ("Admin", True, True)
        self.assertContains(response, "document.getElementById('invitation-dialog').showModal();")
        self.assertContains(response, f"history.replaceState(null, '', '{ACCOUNTS_PAGE}');")
        assert "no-store" in response["Cache-Control"]
        link = LINK.search(response.content.decode())
        assert link is not None
        self.assertNotContains(self.client.get(ACCOUNTS_PAGE), link.group(1))

        return link.group(1)

    def test_inviting_makes_the_invitation_and_emails_its_link(self) -> None:
        """Sent, a toast says so and the page shows no link: the email delivers it."""
        response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        self.assertRedirects(response, ACCOUNTS_PAGE, fetch_redirect_response=False)
        assert said(response) == [f"Invitation sent to {INVITED}."]
        assert Invite.objects.get().email == INVITED
        assert [message.to for message in mail.outbox] == [[INVITED]]
        assert mail.outbox[0].subject == "You are invited to Work Another Day"
        page = self.client.get(ACCOUNTS_PAGE)
        self.assertNotContains(page, self._emailed_link())
        self.assertNotContains(page, 'id="invitation-dialog"')

    def test_the_link_emailed_signs_up_the_invited_address(self) -> None:
        response = self._sign_up(self._invite())

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert Invite.objects.get().used_by == User.objects.get(email=INVITED)

    @override_settings(MAILERS=NO_MAIL_SERVER)
    def test_the_link_is_shown_once_when_sending_fails(self) -> None:
        """The invitation stands, and the page says the email was not sent, so the link can be
        sent another way. No toast says it was."""
        with no_network(), self.assertLogs("wad.views", "ERROR") as logged:
            response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        assert logged.output == ["ERROR:wad.views:An invitation email was not sent: OSError"]
        assert said(response) == []
        link = self._assert_link_shown_once(response)
        self.assertRedirects(self._sign_up(link), reverse("index"), fetch_redirect_response=False)

    def test_a_refused_address_is_not_logged(self) -> None:
        """A mail server refusing the recipient names it in its answer, which stays out of the log."""
        refusal = smtplib.SMTPRecipientsRefused({INVITED: (550, b"5.1.1 <invited@example.com>: no such user")})

        with (
            mock.patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=refusal),
            self.assertLogs("wad.views", "ERROR") as logged,
        ):
            response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        assert logged.output == ["ERROR:wad.views:An invitation email was not sent: SMTPRecipientsRefused"]
        self.assertContains(response, f"Email to {INVITED} not sent. Send the link another way.")

    def test_an_address_django_refuses_still_shows_the_link(self) -> None:
        refusal = ValueError(f"Invalid address '{INVITED}'")

        with (
            mock.patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=refusal),
            self.assertLogs("wad.views", "ERROR") as logged,
        ):
            response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        assert logged.output == ["ERROR:wad.views:An invitation email was not sent: ValueError"]
        self._assert_link_shown_once(response)

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_an_instance_with_no_mail_server_sends_nothing(self) -> None:
        """Its mail would only print the link to the server's output, so the link is shown to be
        sent another way."""
        response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        assert mail.outbox == []
        assert Invite.objects.get().email == INVITED
        self._assert_link_shown_once(response)

    def test_a_second_invitation_from_the_form_is_refused(self) -> None:
        """Whatever its case, and once the first has expired too: the form points to Invite again,
        and the first invitation and its link stay as they were."""
        link = self._invite()
        first = Invite.objects.get()

        for typed in (INVITED, " Invited@Example.com "):
            response = self.client.post(reverse("admin_invite"), {"email": typed})

            assert refused(response, to=ACCOUNTS_PAGE, field="invite-email") == INVITED_ALREADY

        Invite.objects.update(expires_at=timezone.now() - datetime.timedelta(days=1))
        response = self.client.post(reverse("admin_invite"), {"email": INVITED})

        assert refused(response, to=ACCOUNTS_PAGE, field="invite-email") == INVITED_ALREADY
        assert list(Invite.objects.values_list("pk", "token_hash")) == [(first.pk, first.token_hash)]
        assert len(mail.outbox) == 1
        Invite.objects.update(expires_at=first.expires_at)
        self.assertRedirects(self._sign_up(link), reverse("index"), fetch_redirect_response=False)

    def test_invite_again_replaces_the_earlier_invitation_whose_link_then_no_longer_works(self) -> None:
        """An expired one too. Its fresh link is emailed, and a toast says so."""
        earlier = self._invite()
        Invite.objects.update(expires_at=timezone.now() - datetime.timedelta(days=1))

        response = self.client.post(self._resend_url())

        self.assertRedirects(response, ACCOUNTS_PAGE, fetch_redirect_response=False)
        assert said(response) == [f"Invitation sent to {INVITED}."]
        assert Invite.objects.count() == 1
        assert [message.to for message in mail.outbox] == [[INVITED], [INVITED]]
        later = self._emailed_link()
        assert later != earlier
        self.assertNotContains(Client().get(earlier), "You will log in as")
        self.assertRedirects(self._sign_up(later), reverse("index"), fetch_redirect_response=False)

    @override_settings(MAILERS=NO_MAIL_SERVER)
    def test_invite_again_shows_the_link_once_when_sending_fails(self) -> None:
        invite(INVITED)

        with no_network(), self.assertLogs("wad.views", "ERROR") as logged:
            response = self.client.post(self._resend_url())

        assert logged.output == ["ERROR:wad.views:An invitation email was not sent: OSError"]
        link = self._assert_link_shown_once(response)
        self.assertRedirects(self._sign_up(link), reverse("index"), fetch_redirect_response=False)

    def test_invite_again_for_an_address_with_an_account_is_refused(self) -> None:
        """`manage.py invite` does not check for one, so its invitation can stand beside an
        account, and a link for it could not sign anybody up."""
        invite(INVITED)
        before = Invite.objects.get()
        User.objects.create_user(username="holder", email="Invited@example.com")

        response = self.client.post(self._resend_url())

        assert refused(response, to=ACCOUNTS_PAGE) == "Not sent: this address already has an account."
        assert list(Invite.objects.values_list("pk", "token_hash")) == [(before.pk, before.token_hash)]
        assert mail.outbox == []

    def test_invite_again_on_an_invitation_gone_meanwhile_is_left_at_that(self) -> None:
        """Taken up, or revoked, from another tab: nobody is invited or emailed, and nothing is said."""
        self._sign_up(self._invite())
        used = Invite.objects.get()

        for pk in (used.pk, used.pk + 1):
            response = self.client.post(reverse("admin_invitation_resend", kwargs={"pk": pk}))

            self.assertRedirects(response, ACCOUNTS_PAGE, fetch_redirect_response=False)
            assert said(response) == []

        assert list(Invite.objects.all()) == [used]
        assert len(mail.outbox) == 1

    def test_every_button_that_changes_something_asks_first(self) -> None:
        """Every form on the page that posts is inside a dialog. Send invitation's form opens one
        naming the address typed into it, and each row's buttons open their own, naming the
        row's address. Only the dialogs that delete or revoke have a red button."""
        self._other_account()
        invite(INVITED)
        pk = Invite.objects.get().pk
        body = " ".join(self.client.get(ACCOUNTS_PAGE).content.decode().split())
        main = body[body.index("<main") : body.index("</main>")]
        dialogs = re.findall(r"<dialog .*?</dialog>", main)
        outside = re.sub(r"<dialog .*?</dialog>", "", main)

        assert 'method="post"' not in outside
        assert '<form method="dialog" data-asks="invite-dialog" class="p-5" novalidate>' in outside
        for opens in (
            f"delete-account-{OTHER_ACCOUNT}",
            f"mail-limit-{OTHER_ACCOUNT}",
            f"mail-limit-{self.staff.pk}",
            "mail-default",
            f"resend-invitation-{pk}",
            f"revoke-invitation-{pk}",
        ):
            assert f'data-opens="{opens}-dialog"' in outside, opens

        titled = {_dialog_title(dialog): dialog for dialog in dialogs}
        send = titled.pop('Send invitation to <span data-echoes="invite-email"></span>?')
        resend = titled.pop(f"Invite {INVITED} again?")
        revoke = titled.pop(f"Revoke invitation for {INVITED}?")
        delete = titled.pop(f"Delete account {OTHER}?")
        limits = [titled.pop(f"Change email limit for {email}") for email in (OTHER, self.staff.email)]
        default = titled.pop("Change default email limit")

        assert titled == {}
        assert f'action="{reverse("admin_invite")}"' in send
        assert '<input type="hidden" data-echoes="invite-email">' in send
        assert '<button type="submit" class="btn btn-primary">Send invitation</button>' in send
        assert f'action="{reverse("admin_invitation_resend", kwargs={"pk": pk})}"' in resend
        assert "The earlier link stops working." in resend
        assert '<button type="submit" class="btn btn-primary">Invite again</button>' in resend
        assert '<button type="submit" class="btn btn-danger">Revoke</button>' in revoke
        assert 'class="btn btn-danger" disabled>Delete account</button>' in delete
        for limit, account in zip(limits, (OTHER_ACCOUNT, self.staff.pk), strict=True):
            assert f'action="{reverse("admin_account_mail_limit", kwargs={"pk": account})}"' in limit
            assert '<button type="submit" class="btn btn-primary">Save</button>' in limit
            assert "Default: 10</p>" in limit
        assert f'action="{reverse("admin_mail_default")}"' in default
        assert '<button type="submit" class="btn btn-primary">Save</button>' in default
        assert "Default:" not in default

    def test_revoke_makes_its_link_unusable(self) -> None:
        link = self._invite()
        revoke = reverse("admin_invitation_delete", kwargs={"pk": Invite.objects.get().pk})

        self.assertRedirects(self.client.post(revoke), ACCOUNTS_PAGE)

        assert not Invite.objects.exists()
        self.assertNotContains(Client().get(link), "You will log in as")
        self._sign_up(link)
        assert not EmailAddress.objects.filter(email=INVITED, verified=True).exists()

    def test_revoking_an_invitation_taken_up_meanwhile_keeps_it(self) -> None:
        """It records who its account was made by."""
        self._sign_up(self._invite())

        self.client.post(reverse("admin_invitation_delete", kwargs={"pk": Invite.objects.get().pk}))

        assert Invite.objects.get().used_by == User.objects.get(email=INVITED)

    def test_the_invitations_not_yet_taken_up_are_listed_newest_first(self) -> None:
        """With when each was made and expires, an expired one marked so. One taken up is not
        listed: its account is."""
        invite("expired@example.com")
        Invite.objects.filter(email="expired@example.com").update(
            created_at=datetime.datetime(2025, 3, 1, 12, 0, tzinfo=datetime.UTC),
            expires_at=datetime.datetime(2025, 3, 15, 12, 0, tzinfo=datetime.UTC),
        )
        self._sign_up(self._invite("taken@example.com"), email="taken@example.com")
        invite(INVITED)

        rows = self._rows()

        assert len(rows) == 2
        assert f">{INVITED}<" in rows[0]
        assert ">Expired<" not in rows[0]
        assert ">expired@example.com<" in rows[1]
        assert ">1 Mar 2025<" in rows[1]
        assert ">15 Mar 2025<" in rows[1]
        assert ">Expired<" in rows[1]

    def test_an_address_that_is_not_one_is_refused(self) -> None:
        """At the form's field, which still holds what was typed."""
        response = self.client.post(reverse("admin_invite"), {"email": "not an address"})

        assert refused(response, to=ACCOUNTS_PAGE, field="invite-email") == "Enter a valid email address."
        self.assertContains(self.client.get(ACCOUNTS_PAGE), 'value="not an address"')
        assert not Invite.objects.exists()
        assert mail.outbox == []

    def test_an_address_with_an_account_is_refused(self) -> None:
        """Whatever its case: the account it would sign up is there already."""
        User.objects.create_user(username="holder", email="holder@example.com")

        response = self.client.post(reverse("admin_invite"), {"email": " Holder@Example.com "})

        assert refused(response, to=ACCOUNTS_PAGE, field="invite-email") == "This address already has an account."
        assert not Invite.objects.exists()
        assert mail.outbox == []

    def test_the_address_is_invited_in_lowercase(self) -> None:
        self._invite(" Invited@Example.COM ")

        assert Invite.objects.get().email == INVITED
        assert [message.to for message in mail.outbox] == [[INVITED]]


class AccountDeletionTests(AdminTestCase):
    """Deleting another account from its row, once its address is typed in, as Settings asks for
    your own. Your own row has no Delete: Settings deletes it, logging you out too."""

    def setUp(self) -> None:
        self.staff = self._staff()
        self.other = self._other_account()
        self.contract = make_contract(
            self.other,
            name="Kernfeld Systeme",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def _delete(self, email: str = OTHER, pk: int = OTHER_ACCOUNT):  # noqa: ANN202
        return self.client.post(reverse("admin_account_delete", kwargs={"pk": pk}), {"email": email})

    def _assert_kept(self) -> None:
        """The other account is still there, with what it holds."""
        assert User.objects.filter(pk=OTHER_ACCOUNT).exists()
        assert Contract.objects.filter(pk=self.contract.pk).exists()

    def test_staff_delete_another_account_after_typing_its_address(self) -> None:
        """The account goes with what it holds and its sessions, and the page says so; the staff
        account stays logged in, on the Accounts page."""
        elsewhere = Client()
        elsewhere.force_login(self.other)

        response = self._delete()

        assert response["Location"] == ACCOUNTS_PAGE
        assert said(response) == [f"{OTHER} deleted."]
        assert not User.objects.filter(pk=OTHER_ACCOUNT).exists()
        assert not Contract.objects.filter(pk=self.contract.pk).exists()
        assert elsewhere.get(reverse("settings")).status_code == 302
        self.assertNotContains(self.client.get(ACCOUNTS_PAGE), f">{OTHER}<")

    def test_the_address_is_compared_as_typed_by_a_person(self) -> None:
        """Around spaces and in any case, as the address is the same address."""
        self._delete(f"  {OTHER.upper()} ")

        assert not User.objects.filter(pk=OTHER_ACCOUNT).exists()

    def test_a_wrong_or_missing_address_deletes_nothing(self) -> None:
        """Nothing typed, spaces, the staff account's own address, another one, or no field."""
        for typed in ("", "   ", self.staff.email, "someone@example.com"):
            with self.subTest(typed=typed):
                response = self._delete(typed)

                assert refused(response, to=ACCOUNTS_PAGE) == "Not deleted: type the account's address."

        response = self.client.post(reverse("admin_account_delete", kwargs={"pk": OTHER_ACCOUNT}))

        assert refused(response, to=ACCOUNTS_PAGE) == "Not deleted: type the account's address."
        self._assert_kept()

    def test_an_address_equal_only_when_case_folded_is_another(self) -> None:
        """Case folding takes "strasse" for "straße", another domain, so typing it deletes nothing."""
        User.objects.filter(pk=OTHER_ACCOUNT).update(email="other@straße.example")

        response = self._delete("other@strasse.example")

        assert refused(response, to=ACCOUNTS_PAGE) == "Not deleted: type the account's address."
        self._assert_kept()

    def test_an_account_with_a_submission_in_flight_is_refused(self) -> None:
        """Naming the document as Settings does, and the account goes once it is through."""
        invoice = store_invoice(self.contract, month=datetime.date(2026, 1, 1), number="OTHER/1/2026")
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.SENDING)

        response = self._delete()

        assert refused(response, to=ACCOUNTS_PAGE) == (
            "Not deleted: invoice OTHER/1/2026 is still being sent to KSeF. Try again later."
        )
        self._assert_kept()

        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.DRAFT)
        self._delete()

        assert not User.objects.filter(pk=OTHER_ACCOUNT).exists()

    def test_your_own_row_has_no_delete_and_posting_for_it_is_refused(self) -> None:
        """Every other row opens a dialog asking for its address, which posts to its own Delete."""
        body = self.client.get(ACCOUNTS_PAGE).content.decode()
        other_url = reverse("admin_account_delete", kwargs={"pk": OTHER_ACCOUNT})
        dialog = re.search(rf'<dialog id="delete-account-{OTHER_ACCOUNT}-dialog".*?</dialog>', body, re.DOTALL)

        assert f'data-opens="delete-account-{OTHER_ACCOUNT}-dialog"' in body
        assert f'data-opens="delete-account-{self.staff.pk}-dialog"' not in body
        assert reverse("admin_account_delete", kwargs={"pk": self.staff.pk}) not in body
        assert dialog is not None
        assert f"Delete account {OTHER}?" in dialog.group()
        assert f'action="{other_url}"' in dialog.group()
        assert f'data-expected="{OTHER}"' in dialog.group()

        response = self._delete(self.staff.email, pk=self.staff.pk)

        assert refused(response, to=ACCOUNTS_PAGE) == "Not deleted: delete your own account in Settings."
        assert User.objects.filter(pk=self.staff.pk).exists()
        assert self.client.get(ACCOUNTS_PAGE).status_code == 200

    def test_an_account_already_gone_is_left_at_that(self) -> None:
        """Deleted meanwhile, from another tab: back to the page, with nothing more to say."""
        self._delete()

        response = self._delete()

        assert response["Location"] == ACCOUNTS_PAGE
        assert said(response) == []


class MailLimitTests(AdminTestCase):
    """How many invoice and reminder emails an account can send its buyers in a day, shown on its
    row and changed in the dialog its Change limit opens, your own too; and the default for an
    account with no number of its own, under the table, changed with Change default."""

    def setUp(self) -> None:
        self.staff = self._staff()
        self.other = self._other_account()

    def _set(self, typed: str, pk: int = OTHER_ACCOUNT):  # noqa: ANN202
        return self.client.post(reverse("admin_account_mail_limit", kwargs={"pk": pk}), {"per_day": typed})

    def _shown(self, email: str = OTHER) -> str:
        """The number the account's row shows, and its dialog's field holds."""
        body = self.client.get(ACCOUNTS_PAGE).content.decode()
        row = next(row for row in body.split("<tr")[1:] if f">{email}<" in row)
        shown = re.search(r'figures">(\d+)</td>', row)
        field = re.search(r'name="per_day"[^>]*value="(\d+)"', body[body.index(f"Change email limit for {email}") :])
        assert shown is not None
        assert field is not None
        assert shown.group(1) == field.group(1)

        return shown.group(1)

    def test_an_account_has_the_default_until_it_is_changed(self) -> None:
        assert self._shown() == "10"
        assert self._shown(self.staff.email) == "10"

    def test_a_limit_set_is_kept_shown_and_said(self) -> None:
        response = self._set(" 50 ")

        assert response["Location"] == ACCOUNTS_PAGE
        assert said(response) == [f"{OTHER} can send 50 emails a day."]
        assert MailLimit.objects.get(user=self.other).per_day == 50
        assert self._shown() == "50"

    def test_your_own_limit_can_be_changed(self) -> None:
        self._set("20", pk=self.staff.pk)

        assert MailLimit.objects.get(user=self.staff).per_day == 20

    def test_zero_stops_the_account_sending_any(self) -> None:
        response = self._set("0")

        assert said(response) == [f"{OTHER} can send 0 emails a day."]
        assert MailLimit.objects.get(user=self.other).per_day == 0

    def test_setting_the_default_removes_the_accounts_own(self) -> None:
        """So a later change to the default reaches it."""
        self._set("50")

        response = self._set("10")

        assert said(response) == [f"{OTHER} can send 10 emails a day."]
        assert not MailLimit.objects.exists()
        assert self._shown() == "10"

    def test_a_number_that_is_not_a_whole_one_up_to_the_most_is_refused(self) -> None:
        """Nothing, words, a negative or a fraction, a digit that is not an ASCII one, or past 1000."""
        self._set("50")

        for typed in ("", "abc", "-1", "1.5", "\u00b2", "1001"):
            with self.subTest(typed=typed):
                response = self._set(typed)

                assert refused(response, to=ACCOUNTS_PAGE) == "Not saved: enter a whole number from 0 to 1000."

        assert MailLimit.objects.get(user=self.other).per_day == 50

    def test_the_most_is_accepted(self) -> None:
        self._set("1000")

        assert MailLimit.objects.get(user=self.other).per_day == 1000

    def test_an_account_already_gone_is_left_at_that(self) -> None:
        self.other.delete()

        response = self._set("50")

        assert response["Location"] == ACCOUNTS_PAGE
        assert said(response) == []
        assert not MailLimit.objects.exists()

    def _set_default(self, typed: str):  # noqa: ANN202
        return self.client.post(reverse("admin_mail_default"), {"per_day": typed})

    def _default_shown(self) -> str:
        """The default the Email limit card states, and its dialog's field holds."""
        body = self.client.get(ACCOUNTS_PAGE).content.decode()
        shown = re.search(r'Default: <span class="figures">(\d+)</span>', body)
        dialog = body[body.index('<dialog id="mail-default-dialog"') :]
        field = re.search(r'name="per_day"[^>]*value="(\d+)"', dialog)
        assert shown is not None
        assert field is not None
        assert shown.group(1) == field.group(1)

        return shown.group(1)

    def test_the_default_is_ten_until_it_is_changed(self) -> None:
        assert self._default_shown() == "10"
        assert not DefaultMailLimit.objects.exists()

    def test_a_default_set_reaches_every_account_without_its_own(self) -> None:
        """The account with its own keeps it."""
        self._set("50", pk=self.staff.pk)

        response = self._set_default(" 20 ")

        assert response["Location"] == ACCOUNTS_PAGE
        assert said(response) == ["Default set to 20 emails a day."]
        assert DefaultMailLimit.objects.get().per_day == 20
        assert self._default_shown() == "20"
        assert self._shown() == "20"
        assert self._shown(self.staff.email) == "50"
        self.assertContains(self.client.get(ACCOUNTS_PAGE), "Default: 20</p>")

    def test_setting_an_account_to_a_changed_default_removes_its_own(self) -> None:
        self._set_default("20")
        self._set("50")

        self._set("20")

        assert not MailLimit.objects.exists()

        self._set("10")

        assert MailLimit.objects.get(user=self.other).per_day == 10

    def test_a_default_that_is_not_a_whole_number_up_to_the_most_is_refused(self) -> None:
        self._set_default("20")

        for typed in ("", "abc", "-1", "1.5", "\u00b2", "1001"):
            with self.subTest(typed=typed):
                response = self._set_default(typed)

                assert refused(response, to=ACCOUNTS_PAGE) == "Not saved: enter a whole number from 0 to 1000."

        assert DefaultMailLimit.objects.get().per_day == 20


@override_settings(EMAILS_PER_DAY=None)
class NoMailLimitTests(AdminTestCase):
    """Where accounts have no daily email limit (WAD_EMAILS_PER_DAY), the Accounts page shows
    none and nothing sets one."""

    def setUp(self) -> None:
        self._staff()
        self._other_account()

    def test_the_page_shows_no_limit(self) -> None:
        body = self.client.get(ACCOUNTS_PAGE).content.decode()

        assert "Emails a day" not in body
        assert "Change limit" not in body
        assert "<h2>Email limit</h2>" not in body

    def test_no_limit_can_be_set(self) -> None:
        account = self.client.post(reverse("admin_account_mail_limit", kwargs={"pk": OTHER_ACCOUNT}), {"per_day": "5"})
        default = self.client.post(reverse("admin_mail_default"), {"per_day": "5"})

        assert (account.status_code, default.status_code) == (404, 404)
        assert not MailLimit.objects.exists()
        assert not DefaultMailLimit.objects.exists()
