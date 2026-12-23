"""Accounts: signing up, open to anyone or by invitation, logging in by email and password, and the
commands that make both possible."""

from __future__ import annotations

import datetime
import re
import smtplib
import threading
from io import StringIO
from queue import Queue
from unittest import mock

import pytest
import time_machine
from allauth.account.forms import default_token_generator
from allauth.account.models import EmailAddress
from allauth.account.utils import user_pk_to_url_str
from allauth.core import context
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.mail import EmailMessage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError
from django.shortcuts import resolve_url
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from wad import accounts as accounts_module
from wad import keys
from wad.accounts import (
    EMAIL_LENGTH,
    TOO_MANY_RESETS,
    TOO_MANY_SIGNUPS,
    UNCONFIRMED_ACCOUNT_KEPT,
    UNCONFIRMED_DELETED_PER_SIGNUP,
    InFlightError,
    MailNotSentError,
    after_answering,
    invite,
)
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.models import API_TOKEN_NAME_LENGTH, INVITE_LIFETIME, ApiToken, Invite, UserKey, hash_token
from wad.sessions import SessionStore
from wad.tests.clock import today_is
from wad.tests.emails import addresses_of, html_of, words_of
from wad.tests.factories import confirm_who_is_there, make_contract
from wad.tests.http import no_network

PASSWORD = "a-long-and-unusual-passphrase"
NEW_PASSWORD = "another-long-and-unusual-passphrase"
INVITED = "invited@example.com"


def _signup_url(token: str) -> str:
    return f"{reverse('account_signup')}?invite={token}"


class InviteSignupTests(TestCase):
    """The signup page, opened by an invitation and by anything else."""

    def _sign_up(self, token: str, email: str = INVITED):  # noqa: ANN202
        """Follow the invitation's link, then post the form it opens, as a browser would."""
        self.client.get(_signup_url(token))

        return self.client.post(reverse("account_signup"), {"email": email, "password1": PASSWORD})

    def test_a_valid_invite_makes_an_account_with_its_address_confirmed(self) -> None:
        """Following the link proves the address, so no confirmation is sent and the account is in."""
        response = self._sign_up(invite(INVITED))

        user = User.objects.get(email=INVITED)
        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert EmailAddress.objects.get(user=user, email=INVITED).verified
        assert EmailAddress.objects.get(user=user, email=INVITED).primary
        assert mail.outbox == []
        assert self.client.session["_auth_user_id"] == str(user.pk)

    def test_the_session_signing_up_ends_with_the_browser(self) -> None:
        """Signing up offers no choice to stay logged in, so nothing outlives the browser."""
        self._sign_up(invite(INVITED))

        assert self.client.session.get_expire_at_browser_close()

    def test_the_csrf_cookie_ends_with_the_browser(self) -> None:
        """No cookie outlives the browser unless the account holder chose to stay logged in."""
        self.client.get(reverse("account_login"))

        csrf = self.client.cookies[settings.CSRF_COOKIE_NAME]
        assert csrf.value
        assert not csrf["max-age"]
        assert not csrf["expires"]

    def test_the_invite_is_used_by_the_account(self) -> None:
        self._sign_up(invite(INVITED))

        used = Invite.objects.get(email=INVITED)
        assert used.used_by == User.objects.get(email=INVITED)
        assert used.used_at is not None

    def test_the_page_names_only_the_invites_address(self) -> None:
        """The address is said rather than offered as a field: the invite fixes it."""
        response = self.client.get(_signup_url(invite(INVITED)))

        body = response.content.decode()
        assert f'You will log in as <span class="font-semibold text-ink">{INVITED}</span>' in body
        assert re.search(r'<input[^>]*name="email"', body) is None

    def test_another_address_posted_in_its_place_is_not_the_accounts(self) -> None:
        self._sign_up(invite(INVITED), email="someone-else@example.com")

        assert not User.objects.filter(email="someone-else@example.com").exists()
        assert not EmailAddress.objects.filter(email="someone-else@example.com").exists()
        assert User.objects.get().email == INVITED

    def test_another_address_in_the_query_string_is_not_the_accounts(self) -> None:
        """allauth fills the address in from `?email=`, which outranks the field's own value."""
        self.client.get(_signup_url(invite(INVITED)))

        self.client.post(
            f"{reverse('account_signup')}?email=someone-else@example.com",
            {"email": "someone-else@example.com", "password1": PASSWORD},
        )

        assert not EmailAddress.objects.filter(email="someone-else@example.com").exists()
        assert User.objects.get().email == INVITED
        assert mail.outbox == []

    def _assert_confirmation_sent(self, response) -> None:  # noqa: ANN001
        """The account was made with its address not confirmed, and is not logged in: allauth mailed
        the address its link and shows the page saying so."""
        user = User.objects.get(email=INVITED)
        self.assertRedirects(response, reverse("account_email_verification_sent"), fetch_redirect_response=False)
        assert not EmailAddress.objects.get(user=user, email=INVITED).verified
        assert [message.to for message in mail.outbox] == [[INVITED]]
        assert "_auth_user_id" not in self.client.session

    def test_without_an_invite_the_address_is_typed_and_confirmed_by_email(self) -> None:
        page = self.client.get(reverse("account_signup"))

        self.assertContains(page, 'name="email"')
        self.assertNotContains(page, "You will log in as")
        self._assert_confirmation_sent(
            self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})
        )

    @override_settings(MAIL_CONFIGURED=False)
    def test_without_a_mail_server_signing_up_claims_no_email(self) -> None:
        page = self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD}, follow=True)

        self.assertContains(page, "Email is not available")
        self.assertNotContains(page, "Confirmation email sent")

    def test_a_used_invite_makes_no_second_account(self) -> None:
        """Its link opens the page for anyone, and the address, which has an account, is emailed so."""
        token = invite(INVITED)
        self._sign_up(token)
        self.client.logout()

        response = self._sign_up(token)

        assert User.objects.count() == 1
        assert response.status_code == 302
        assert [message.to for message in mail.outbox] == [[INVITED]]
        assert "already has one" in mail.outbox[0].body

    def test_an_expired_invite_confirms_nothing(self) -> None:
        """Its link opens the page for anyone, so the address is confirmed by email, and the invite
        stays unused."""
        token = invite(INVITED)
        Invite.objects.update(expires_at=timezone.now() - datetime.timedelta(seconds=1))

        self.assertNotContains(self.client.get(_signup_url(token)), "You will log in as")
        self._assert_confirmation_sent(
            self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})
        )
        assert Invite.objects.get().used_at is None

    def test_a_token_nobody_was_given_confirms_nothing(self) -> None:
        invite(INVITED)

        self._assert_confirmation_sent(self._sign_up("not-a-token-anybody-was-given"))
        assert Invite.objects.get().used_at is None

    def _sent_twice_at_once(self, email: str, link: str):  # noqa: ANN202
        """The answer to the second of two, both checked before the first makes the account."""
        first, second = Client(), Client()
        for browser in (first, second):
            browser.get(link)
        form = {"email": email, "password1": PASSWORD}

        def make_the_first(**_: object) -> None:
            deleting.side_effect = None
            first.post(reverse("account_signup"), form)
            # As if its email were still to be sent: nothing counted against the limit yet.
            cache.clear()

        with mock.patch("wad.accounts.delete_unconfirmed_accounts", side_effect=make_the_first) as deleting:
            return second.post(reverse("account_signup"), form)

    @override_settings(OPEN_SIGNUP=True)
    def test_a_form_sent_twice_at_once_makes_one_account(self) -> None:
        """The second is answered as the first is, and mails nothing."""
        response = self._sent_twice_at_once("twice@example.com", reverse("account_signup"))

        self.assertRedirects(response, reverse("account_email_verification_sent"))
        assert User.objects.filter(email="twice@example.com").count() == 1
        assert [message.subject for message in mail.outbox] == ["Confirm your email"]

    @override_settings(OPEN_SIGNUP=False)
    def test_an_invitation_s_form_sent_twice_at_once_makes_one_account(self) -> None:
        response = self._sent_twice_at_once(INVITED, _signup_url(invite(INVITED)))

        self.assertRedirects(response, reverse("account_email_verification_sent"))
        assert User.objects.filter(email=INVITED).count() == 1

    @override_settings(OPEN_SIGNUP=True)
    def test_an_address_too_long_to_keep_is_refused(self) -> None:
        email = f"{'a' * 60}@{'.'.join(['b' * 60] * 3)}.{'c' * 20}.example.com"
        assert len(email) > EMAIL_LENGTH

        response = self.client.post(reverse("account_signup"), {"email": email, "password1": PASSWORD})

        self.assertContains(response, "Enter at most 254 characters.")
        assert not User.objects.exists()

    @override_settings(ACCOUNT_RATE_LIMITS={"signup": "1/m/ip"})
    def test_a_sign_up_over_the_limit_says_to_wait(self) -> None:
        """The form again, holding the address typed, without an invite or with one. Each from a
        browser of its own, so the first holds no invite in its session."""
        self._sign_up(invite(INVITED))

        for token in (None, invite("second@example.com")):
            with self.subTest(invited=token is not None):
                browser = Client()
                if token is not None:
                    browser.get(_signup_url(token))

                response = browser.post(
                    reverse("account_signup"), {"email": "second@example.com", "password1": PASSWORD}
                )

                self.assertContains(response, TOO_MANY_SIGNUPS, status_code=429)
                self.assertContains(response, "second@example.com", status_code=429)
        assert not User.objects.filter(email="second@example.com").exists()

    @override_settings(ACCOUNT_RATE_LIMITS={"signup": "1/m/ip"})
    def test_over_the_limit_once_logged_in_no_form_is_drawn(self) -> None:
        """allauth counts before it looks at whether the visitor is logged in, so its own answer
        stands there: there is no sign-up form to draw."""
        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})
        self.client.force_login(User.objects.create_user(username="holder", email="holder@example.com"))

        response = self.client.post(reverse("account_signup"), {"email": "second@example.com", "password1": PASSWORD})

        assert response.status_code == 429
        self.assertNotContains(response, 'name="email"', status_code=429)
        assert not User.objects.filter(email="second@example.com").exists()


@override_settings(OPEN_SIGNUP=False)
class ClosedSignupTests(TestCase):
    """Where sign-up is not open (WAD_OPEN_SIGNUP), only someone invited signs up."""

    def test_the_signup_page_without_an_invitation_says_one_is_needed(self) -> None:
        response = self.client.get(reverse("account_signup"))

        self.assertTemplateUsed(response, "account/signup_closed.html")
        assert "Invitation needed" in response.content.decode()

    def test_only_an_open_invitation_is_kept_in_a_session(self) -> None:
        for token in ("made-up", self._expired()):
            response = self.client.get(_signup_url(token))

            self.assertTemplateUsed(response, "account/signup_closed.html")
            assert not Session.objects.exists()

        self.client.get(_signup_url(invite(INVITED)))

        assert Session.objects.count() == 1

    def test_a_link_that_no_longer_works_does_not_open_the_invitation_followed_before(self) -> None:
        self.client.get(_signup_url(invite(INVITED)))

        response = self.client.get(_signup_url("made-up"))

        self.assertTemplateUsed(response, "account/signup_closed.html")

    def _expired(self) -> str:
        token = invite("late@example.com")
        Invite.objects.filter(token_hash=hash_token(token)).update(expires_at=now_in_poland())

        return token

    def test_a_sign_up_without_an_invitation_makes_no_account(self) -> None:
        self.client.post(reverse("account_signup"), {"email": "anyone@example.com", "password1": PASSWORD})

        assert not User.objects.exists()

    def test_an_invitation_signs_up(self) -> None:
        token = invite(INVITED)
        self.client.get(_signup_url(token))

        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        assert User.objects.filter(email=INVITED).exists()

    def test_an_invitation_gone_while_the_account_is_made_makes_none(self) -> None:
        """Revoked or taken up after the page let the form through, but before the account is
        written: nothing the sign-up made is kept."""
        token = invite(INVITED)
        self.client.get(_signup_url(token))

        def revoke(**_: object) -> tuple[int, int]:
            Invite.objects.all().delete()
            return 0, 0

        with mock.patch("wad.accounts.delete_unconfirmed_accounts", side_effect=revoke):
            response = self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        self.assertTemplateUsed(response, "account/signup_closed.html")
        assert not User.objects.exists()
        assert not EmailAddress.objects.exists()
        assert not UserKey.objects.exists()

    def test_an_invitation_is_taken_up_by_the_account_it_makes(self) -> None:
        token = invite(INVITED)
        self.client.get(_signup_url(token))

        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        assert Invite.objects.get().used_by == User.objects.get(email=INVITED)

    def test_the_login_page_offers_no_sign_up(self) -> None:
        body = self.client.get(reverse("account_login")).content.decode()

        assert "No account?" not in body
        assert f'href="{reverse("account_signup")}"' not in body

    @override_settings(DEMO_URL="https://demo.example.com")
    def test_the_login_page_offers_only_the_demo_where_there_is_one(self) -> None:
        body = " ".join(self.client.get(reverse("account_login")).content.decode().split())

        demo = f"https://demo.example.com{reverse('account_signup')}"
        assert f'No account? <a href="{demo}" class="text-ink link">Try the demo</a>.' in body


@override_settings(CANONICAL_HOST="wad.example.com")
class InviteCommandTests(TestCase):
    def _invite(self, email: str = INVITED) -> str:
        out = StringIO()
        call_command("invite", email, stdout=out)

        return out.getvalue()

    def test_the_link_is_emailed_to_the_address_and_printed(self) -> None:
        printed = self._invite()

        link = re.search(r"https://wad\.example\.com/accounts/signup/\?invite=\S+", printed)
        assert link is not None
        assert [message.to for message in mail.outbox] == [[INVITED]]
        assert link.group() in mail.outbox[0].body
        assert addresses_of(html_of(mail.outbox[0])) == [link.group(), link.group()]
        assert mail.outbox[0].from_email == f"Work Another Day <{settings.DEFAULT_FROM_EMAIL}>"

    @override_settings(MAIL_CONFIGURED=False, DEBUG=False)
    def test_with_no_mail_server_it_prints_the_link_and_claims_no_email(self) -> None:
        printed = self._invite()

        assert "/accounts/signup/?invite=" in printed
        assert "Not emailed" in printed
        assert mail.outbox == []

    def test_an_email_refused_leaves_the_link_printed(self) -> None:
        """It is kept nowhere else."""
        for refused in (
            smtplib.SMTPRecipientsRefused({INVITED: (550, b"No such user")}),
            ValueError(f"Invalid address '{INVITED}'"),
        ):
            with self.subTest(refused=type(refused).__name__):
                out, err = StringIO(), StringIO()

                with mock.patch("wad.management.commands.invite.mail_invite", side_effect=refused):
                    call_command("invite", INVITED, stdout=out, stderr=err)

                assert "/accounts/signup/?invite=" in out.getvalue()
                assert "Emailed" not in out.getvalue()
                assert "Not emailed" in err.getvalue()

    def test_the_email_says_how_long_the_link_lasts(self) -> None:
        """In its text and in its HTML version, both from the invite's own lifetime."""
        self._invite()

        said = f"Create your account within {INVITE_LIFETIME.days} days:"
        assert said in mail.outbox[0].body
        assert said in words_of(html_of(mail.outbox[0]))

    def test_the_printed_link_opens_the_signup_form(self) -> None:
        link = re.search(r"https://wad\.example\.com(\S+)", self._invite())
        assert link is not None

        response = self.client.get(link.group(1))

        self.assertContains(response, f'You will log in as <span class="font-semibold text-ink">{INVITED}</span>')

    def test_the_invite_lasts_two_weeks(self) -> None:
        self._invite()

        made = Invite.objects.get()
        assert abs(made.expires_at - made.created_at - datetime.timedelta(days=14)) < datetime.timedelta(seconds=1)

    def test_an_invite_made_before_the_change_to_summer_time_still_lasts_two_weeks(self) -> None:
        """Not an hour less, as two weeks on Polish wall time would be."""
        with today_is(datetime.date(2027, 3, 20)):
            self._invite()

        made = Invite.objects.get()
        assert abs(made.expires_at - made.created_at - datetime.timedelta(days=14)) < datetime.timedelta(seconds=1)

    def test_inviting_again_replaces_the_unused_invite(self) -> None:
        first = re.search(r"invite=(\S+)", self._invite())
        second = re.search(r"invite=(\S+)", self._invite())
        assert first is not None
        assert second is not None

        assert list(Invite.objects.values_list("token_hash", flat=True)) == [hash_token(second.group(1))]

    def test_a_replacement_that_fails_keeps_the_unused_invite(self) -> None:
        """The earlier invite is deleted and the next made in one transaction, so a replacement
        the database refuses leaves the earlier one, and its link, as they were. Refused here by
        a token that an invite for another address already has."""
        Invite.objects.create(
            email="other@example.com", token_hash=hash_token("taken"), expires_at=timezone.now() + INVITE_LIFETIME
        )
        token = invite(INVITED)

        with mock.patch("wad.accounts.secrets.token_urlsafe", return_value="taken"), pytest.raises(IntegrityError):
            invite(INVITED)

        assert Invite.objects.get(email=INVITED).token_hash == hash_token(token)

    def test_a_used_invite_is_kept_when_the_address_is_invited_again(self) -> None:
        """It records who the account was made by; only an invite still open is replaced."""
        user = User.objects.create_user(username="earlier")
        self._invite()
        Invite.objects.update(used_at=timezone.now(), used_by=user)

        self._invite()

        assert Invite.objects.count() == 2

    def test_the_address_is_stored_as_lowercase(self) -> None:
        self._invite("Invited@Example.COM")

        assert Invite.objects.get().email == INVITED

    def test_something_that_is_not_an_address_is_refused(self) -> None:
        with pytest.raises(CommandError, match=r"^Enter a valid email address\.$"):
            self._invite("not an address")

        assert not Invite.objects.exists()

    @override_settings(CANONICAL_HOST="", DEBUG=False)
    def test_an_instance_that_does_not_know_its_address_refuses(self) -> None:
        with pytest.raises(CommandError):
            self._invite()

        assert not Invite.objects.exists()


class LoginTests(TestCase):
    """Logging in is by email and password, and returns to the page that sent the visitor here."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email="owner@example.com", primary=True, verified=True)
        self.contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.calendar = reverse("calendar", kwargs={"pk": self.contract.pk})

    def _log_in(self, login_url: str):  # noqa: ANN202
        return self.client.post(login_url, {"login": "owner@example.com", "password": PASSWORD})

    def test_logging_in_and_out_each_say_so_in_a_toast(self) -> None:
        """allauth's own messages, drawn at the foot of the page each lands on."""
        logged_in = self.client.post(
            resolve_url(settings.LOGIN_URL), {"login": "owner@example.com", "password": PASSWORD}, follow=True
        )
        logged_out = self.client.post(reverse("account_logout"), follow=True)

        assert "<span>Logged in.</span>" in logged_in.content.decode()
        assert "<span>Logged out.</span>" in logged_out.content.decode()

    def test_there_is_no_login_page_outside_accounts(self) -> None:
        assert self.client.get("/login/").status_code == 404

    def test_a_deep_link_returns_there_once_logged_in(self) -> None:
        login_url = self.client.get(self.calendar, follow=True).redirect_chain[-1][0]

        response = self._log_in(login_url)

        assert login_url == f"{resolve_url(settings.LOGIN_URL)}?next={self.calendar}"
        self.assertRedirects(response, self.calendar, fetch_redirect_response=False)

    def test_a_day_clicked_after_the_session_ran_out_returns_to_its_calendar(self) -> None:
        """The click is an htmx POST, and logging in comes back to the page it was made on."""
        clicked = self.client.post(
            reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "2026-03-02"}),
            HTTP_HX_REQUEST="true",
            HTTP_HX_CURRENT_URL=f"http://testserver{self.calendar}",
        )

        response = self._log_in(clicked["HX-Redirect"])

        self.assertRedirects(response, self.calendar, fetch_redirect_response=False)

    @override_settings(ALLOWED_HOSTS=["wad.example.com", "wad.example.org"])
    def test_failed_logins_are_counted_by_the_address(self) -> None:
        """However it is typed, and together for an instance reached at two hosts: after five wrong
        passwords the right one is refused at both."""
        typed = (
            "owner@example.com",
            "Owner@Example.com",
            " owner@example.com",
            "OWNER@EXAMPLE.COM ",
            "owner@example.COM",
        )
        for login in typed:
            refused = self.client.post(
                reverse("account_login"), {"login": login, "password": NEW_PASSWORD}, HTTP_HOST="wad.example.com"
            )
            self.assertContains(refused, "Wrong email or password.")

        for host in ("wad.example.com", "wad.example.org"):
            with self.subTest(host=host):
                response = self.client.post(
                    reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD}, HTTP_HOST=host
                )

                self.assertContains(response, "Too many tries. Try again in a few minutes.")
                assert "_auth_user_id" not in self.client.session

    def test_a_login_with_the_right_password_is_not_counted(self) -> None:
        """Four wrong passwords leave one more try, which logging in does not use up."""
        for _ in range(4):
            self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": NEW_PASSWORD})

        for _ in range(2):
            browser = Client()
            browser.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD})

            assert browser.session["_auth_user_id"] == str(self.user.pk)

    def test_an_unconfirmed_address_is_mailed_five_confirmations_a_day(self) -> None:
        """One at each login, three minutes apart at least, and again a day after the first."""
        EmailAddress.objects.update(verified=False)
        start = timezone.now()

        for tried in range(7):
            with time_machine.travel((start + datetime.timedelta(minutes=4 * tried)).timestamp()):
                self._log_in(reverse("account_login"))
        assert [message.to for message in mail.outbox] == [["owner@example.com"]] * 5

        with time_machine.travel((start + datetime.timedelta(days=1, minutes=1)).timestamp()):
            self._log_in(reverse("account_login"))
        assert len(mail.outbox) == 6

    def test_signing_up_again_with_a_taken_address_counts_as_a_confirmation(self) -> None:
        """The email that the address has an account comes out of the same five a day. Each sign-up from
        an IP address of its own, as one makes three a day."""
        start = timezone.now()

        for tried in range(7):
            with time_machine.travel((start + datetime.timedelta(minutes=4 * tried)).timestamp()):
                Client(REMOTE_ADDR=f"203.0.113.{tried}").post(
                    reverse("account_signup"), {"email": "Owner@example.com", "password1": PASSWORD}
                )

        assert [message.subject for message in mail.outbox] == ["You already have a Work Another Day account"] * 5

    def test_an_unconfirmed_address_does_not_log_in(self) -> None:
        EmailAddress.objects.update(verified=False)

        self._log_in(reverse("account_login"))

        assert "_auth_user_id" not in self.client.session

    def test_an_unconfirmed_address_logs_in_once_confirmed_by_the_link_mailed(self) -> None:
        EmailAddress.objects.update(verified=False)
        self._log_in(reverse("account_login"))
        link = re.search(r"https?://\S+(/accounts/confirm-email/\S+/)", str(mail.outbox[-1].body))
        assert link is not None
        assert addresses_of(html_of(mail.outbox[-1])) == [link.group(), link.group()]

        self.client.post(link.group(1))
        response = self._log_in(reverse("account_login"))

        assert EmailAddress.objects.get().verified
        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    def test_a_confirmation_link_asks_to_confirm_the_address(self) -> None:
        EmailAddress.objects.update(verified=False)
        self._log_in(reverse("account_login"))
        link = re.search(r"https?://\S+(/accounts/confirm-email/\S+/)", str(mail.outbox[-1].body))
        assert link is not None

        response = self.client.get(link.group(1))

        self.assertContains(response, "Confirm that owner@example.com is your address.")
        # The page signs the key again, its timestamp the second it is drawn in, so only the
        # address it names is compared: the part before the first colon.
        self.assertContains(response, f'action="{link.group(1).split(":")[0]}:')

    def test_a_dead_confirmation_link_sends_to_log_in_for_a_new_one(self) -> None:
        response = self.client.get(reverse("account_confirm_email", kwargs={"key": "expired-or-invalid"}))

        self.assertContains(response, "This link has expired or is invalid.")
        self.assertContains(response, f'href="{reverse("account_login")}"')
        self.assertNotContains(response, "/accounts/email/")

    def test_logging_out_ends_the_session(self) -> None:
        self.client.force_login(self.user)

        self.client.post(reverse("account_logout"))

        assert "_auth_user_id" not in self.client.session

    @override_settings(CLIENT_IP_HEADER="X-Forwarded-For")
    def test_failed_logins_are_counted_per_visitor_behind_the_proxy(self) -> None:
        """Every request arrives from the proxy, which adds the visitor to X-Forwarded-For.

        Counted against the proxy's own address, one visitor's failures would lock out everybody
        else, as would the owner's address that the guesser writes in the header itself. Each
        failure names a different address, so only the count per visitor is what runs out.
        """
        guesser = {"X-Forwarded-For": "203.0.113.2, 203.0.113.1"}
        owner = {"X-Forwarded-For": "203.0.113.2"}

        for attempt in range(10):
            self.client.post(
                reverse("account_login"),
                {"login": f"nobody{attempt}@example.com", "password": "wrong"},
                headers=guesser,
            )
        refused = self.client.post(
            reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD}, headers=guesser
        )
        response = self.client.post(
            reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD}, headers=owner
        )

        assert refused.status_code != 302
        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    def test_a_reset_asked_for_an_address_with_no_account_mails_nothing(self) -> None:
        """Otherwise anyone could have the instance's mail account write to any address."""
        self.client.post(reverse("account_reset_password"), {"email": "stranger@example.com"})

        assert mail.outbox == []

    def test_a_reset_asked_for_the_accounts_address_mails_it(self) -> None:
        """The link to set a new password, in the text and the HTML version alike."""
        self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        assert [message.to for message in mail.outbox] == [["owner@example.com"]]
        link = re.search(r"http://testserver/accounts/password/reset/key/\S+/", str(mail.outbox[0].body))
        assert link is not None
        assert addresses_of(html_of(mail.outbox[0])) == [link.group(), link.group()]


class MailRefusedTests(TestCase):
    """The mail server does not take an email about an account. What is logged and raised is reported
    outside the application, so it names the kind of error and never the address."""

    REFUSED = smtplib.SMTPRecipientsRefused({"owner@example.com": (550, b"5.1.1 <owner@example.com>: no such user")})

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        self.address = EmailAddress.objects.create(
            user=self.user, email="owner@example.com", primary=True, verified=True
        )
        refusing = mock.patch.object(EmailMessage, "send", side_effect=self.REFUSED)
        refusing.start()
        self.addCleanup(refusing.stop)

    def test_a_reset_link_not_sent_is_logged(self) -> None:
        with self.assertLogs("wad.accounts", level="ERROR") as logged:
            response = self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        self.assertRedirects(response, reverse("account_reset_password_done"))
        assert logged.output == ["ERROR:wad.accounts:A password reset email was not sent: SMTPRecipientsRefused"]

    def test_an_address_django_refuses_is_not_named_either(self) -> None:
        refused = ValueError("Invalid address 'owner@example.com'")

        with (
            mock.patch.object(EmailMessage, "send", side_effect=refused),
            self.assertLogs("wad.accounts", level="ERROR") as logged,
        ):
            self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        assert logged.output == ["ERROR:wad.accounts:A password reset email was not sent: ValueError"]

    def test_a_notification_not_sent_is_logged_and_the_change_stands(self) -> None:
        self.client.force_login(self.user)
        keys.create(self.user, PASSWORD)

        with self.assertLogs("wad.accounts", level="ERROR") as logged:
            self.client.post(reverse("account_change_password"), {"oldpassword": PASSWORD, "password1": NEW_PASSWORD})

        (said,) = logged.output
        assert f"notification to user {self.user.pk} was not sent: SMTPRecipientsRefused" in said
        assert "Traceback" not in said
        assert User.objects.get().check_password(NEW_PASSWORD)

    def test_a_confirmation_link_not_sent_raises_the_kind_of_error_alone(self) -> None:
        EmailAddress.objects.update(verified=False)

        with pytest.raises(MailNotSentError) as raised:
            self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD})

        assert str(raised.value) == "SMTPRecipientsRefused"


class AfterAnsweringTests(TestCase):
    """What a request leaves for after its answer."""

    def test_asking_for_a_link_does_the_same_whether_or_not_there_is_an_account(self) -> None:
        user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=user, email="owner@example.com", primary=True, verified=True)

        for email, sent in (("owner@example.com", 1), ("stranger@example.com", 0)):
            with self.subTest(email=email), mock.patch("wad.accounts.after_answering") as after:
                mail.outbox.clear()

                response = self.client.post(reverse("account_reset_password"), {"email": email})

                self.assertRedirects(response, reverse("account_reset_password_done"))
                assert mail.outbox == []
                (work,) = after.call_args.args
                with context.request_context(response.wsgi_request):
                    work()
                assert len(mail.outbox) == sent

    def test_it_is_done_in_a_thread_of_its_own_which_the_process_waits_for(self) -> None:
        done: Queue[tuple[threading.Thread, object]] = Queue()
        request = RequestFactory().get("/")

        with mock.patch("wad.accounts.ANSWERED_AFTER", 0), context.request_context(request):
            after_answering(lambda: done.put((threading.current_thread(), context.request)))

        thread, seen = done.get(timeout=10)
        assert thread is not threading.current_thread()
        assert not thread.daemon
        assert seen is request


class ResetTests(TestCase):
    """A forgotten password: the link asked for, and the password set from it."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email="owner@example.com", primary=True, verified=True)
        keys.create(self.user, PASSWORD)

    def _link(self) -> str:
        """The link the reset email carries, which allauth turns into its set-password page."""
        user = User.objects.get(pk=self.user.pk)

        return reverse(
            "account_reset_password_from_key",
            kwargs={"uidb36": user_pk_to_url_str(user), "key": default_token_generator.make_token(user)},
        )

    def _set(self):  # noqa: ANN202
        page = self.client.get(self._link(), follow=True).redirect_chain[-1][0]

        return self.client.post(page, {"password1": NEW_PASSWORD}, follow=True)

    def test_the_page_after_asking_names_the_address_once(self) -> None:
        """Read once: opened again, it says the same without the address."""
        self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        self.assertContains(
            self.client.get(reverse("account_reset_password_done")),
            'If <span class="font-semibold text-ink">owner@example.com</span> has an account',
        )
        self.assertContains(self.client.get(reverse("account_reset_password_done")), "If that address has an account")

    @override_settings(MAIL_CONFIGURED=False)
    def test_without_a_mail_server_the_page_after_asking_claims_no_email(self) -> None:
        self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        page = self.client.get(reverse("account_reset_password_done"))

        self.assertContains(page, "Email is not available")
        self.assertNotContains(page, "on its way")

    @override_settings(ACCOUNT_RATE_LIMITS={"reset_password": "1/m/key"})
    def test_a_request_over_the_limit_names_no_address(self) -> None:
        """allauth sends nothing for it, so the page does not say a link is on its way to it."""
        self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})
        self.client.get(reverse("account_reset_password_done"))

        refused = self.client.post(reverse("account_reset_password"), {"email": "owner@example.com"})

        assert refused.status_code == 429
        self.assertNotContains(self.client.get(reverse("account_reset_password_done")), "owner@example.com")

    def _ask(self, email: str, browser: Client | None = None):  # noqa: ANN202
        return (browser or self.client).post(reverse("account_reset_password"), {"email": email})

    def _set_from_the_email(self) -> None:
        """Set the password from the last email's link, in a browser of its own."""
        link = re.search(r"http://testserver(/accounts/password/reset/key/\S+/)", str(mail.outbox[-1].body))
        assert link is not None
        browser = Client()
        page = browser.get(link.group(1), follow=True).redirect_chain[-1][0]
        browser.post(page, {"password1": NEW_PASSWORD})

    def _logs_in(self, email: str, password: str) -> bool:
        browser = Client()
        browser.post(reverse("account_login"), {"login": email, "password": password})

        return "_auth_user_id" in browser.session

    def test_a_password_set_confirms_the_address(self) -> None:
        """From the last link of the day too. The new password logs in at once, and the old one does not."""
        EmailAddress.objects.update(verified=False)

        for _ in range(5):
            self._ask("owner@example.com")
        assert len(mail.outbox) == 5
        assert not EmailAddress.objects.get().verified
        self._set_from_the_email()

        assert EmailAddress.objects.filter(email="owner@example.com", verified=True, primary=True).exists()
        assert not self._logs_in("owner@example.com", PASSWORD)
        assert self._logs_in("owner@example.com", NEW_PASSWORD)

    def test_a_password_set_confirms_the_address_of_an_account_with_no_address_record(self) -> None:
        """As a command makes one."""
        User.objects.create_superuser(username="made", email="made@example.com", password=PASSWORD)

        self._ask("made@example.com")
        self._set_from_the_email()

        assert EmailAddress.objects.filter(email="made@example.com", verified=True, primary=True).exists()
        assert self._logs_in("made@example.com", NEW_PASSWORD)

    def test_a_password_set_confirms_none_of_several_addresses(self) -> None:
        """Which of them the link went to is not known."""
        EmailAddress.objects.update(verified=False)
        EmailAddress.objects.create(user=self.user, email="other@example.com", primary=False, verified=False)

        self._ask("other@example.com")
        self._set_from_the_email()

        assert not EmailAddress.objects.filter(verified=True).exists()

    def test_reset_links_do_not_come_out_of_the_confirmations(self) -> None:
        """An address sent its five confirmations for the day is still sent a reset link."""
        EmailAddress.objects.update(verified=False)
        start = timezone.now()
        for tried in range(6):
            with time_machine.travel((start + datetime.timedelta(minutes=4 * tried)).timestamp()):
                self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD})
        assert len(mail.outbox) == 5

        with time_machine.travel((start + datetime.timedelta(minutes=30)).timestamp()):
            self._ask("owner@example.com")

        assert len(mail.outbox) == 6
        assert "http://testserver/accounts/password/reset/key/" in mail.outbox[-1].body

    def test_the_answer_is_the_same_whatever_the_address(self) -> None:
        """Confirmed, not confirmed and of no account: the same page after asking, and the same refusal
        over the limit."""
        unconfirmed = User.objects.create_user(username="new", email="new@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=unconfirmed, email="new@example.com", primary=True, verified=False)

        def said(response) -> str:  # noqa: ANN001
            """The page, but for the address and what is made for each page: the CSRF token and the nonce."""
            page = response.content.decode().replace(email, "")
            return re.sub(
                r"""nonce="[^"]*"|name="csrfmiddlewaretoken" value="[^"]*"|'X-CSRFToken'] = '[^']*'""", "", page
            )

        answers = set()
        for email in ("owner@example.com", "new@example.com", "nobody@example.com"):
            browser = Client()
            statuses = [self._ask(email, browser).status_code for _ in range(5)]
            page = said(browser.get(reverse("account_reset_password_done")))
            refused = self._ask(email, browser)
            answers.add((*statuses, page, refused.status_code, said(refused)))

        assert len(answers) == 1

    def test_an_address_is_sent_five_reset_links_a_day(self) -> None:
        """However it is typed, and again a day after the first. Over the limit the page says to wait,
        holding the address."""
        start = timezone.now()
        typed = (
            "owner@example.com",
            "Owner@Example.com",
            " owner@example.com",
            "OWNER@EXAMPLE.COM ",
            "owner@example.COM",
        )
        for minute, email in enumerate(typed):
            with time_machine.travel((start + datetime.timedelta(minutes=2 * minute)).timestamp()):
                self._ask(email)
        assert [message.to for message in mail.outbox] == [["owner@example.com"]] * 5

        with time_machine.travel((start + datetime.timedelta(hours=23)).timestamp()):
            refused = self._ask("owner@example.com")
        self.assertContains(refused, TOO_MANY_RESETS, status_code=429)
        self.assertContains(refused, 'value="owner@example.com"', status_code=429)
        assert len(mail.outbox) == 5

        with time_machine.travel((start + datetime.timedelta(days=1, minutes=1)).timestamp()):
            self._ask("owner@example.com")
        assert len(mail.outbox) == 6

    def test_a_password_set_starts_the_count_of_failed_logins_again(self) -> None:
        for _ in range(5):
            self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD + "!"})
        refused = self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD})
        self.assertContains(refused, "Too many tries. Try again in a few minutes.")

        self._set()
        self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": NEW_PASSWORD})

        assert self.client.session["_auth_user_id"] == str(self.user.pk)

    def test_a_password_set_goes_to_log_in_saying_so(self) -> None:
        response = self._set()

        assert response.redirect_chain[-1][0] == reverse("account_login")
        self.assertContains(response, "Password set. Log in with your new password.")
        self.assertNotContains(response, "Password changed.")

    def test_a_password_set_while_logged_in_goes_to_log_in_saying_so(self) -> None:
        """The account's own link opened where it is logged in: allauth logs out only another
        account, and the session ends with the old password."""
        self.client.post(reverse("account_login"), {"login": "owner@example.com", "password": PASSWORD})

        response = self._set()

        self.assertContains(response, "Password set. Log in with your new password.")
        self.assertNotContains(response, "Password changed.")

    def test_the_account_holder_is_emailed_that_the_password_was_changed(self) -> None:
        self._set()

        sent = [message for message in mail.outbox if message.subject == "Your password was changed"]
        assert [message.to for message in sent] == [["owner@example.com"]]
        assert sent[0].body.startswith("The password for your Work Another Day account was changed on ")
        assert sent[0].body.endswith(
            f"If this was not you, reset it now:\nhttp://testserver{reverse('account_reset_password')}"
        )
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert addresses_of(html_of(sent[0])) == [reset, reset]

    @override_settings(
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {"host": "127.0.0.1", "port": 1, "timeout": 5},
            }
        }
    )
    def test_a_mail_server_refusing_the_notice_does_not_undo_the_page(self) -> None:
        """The password is set before the notice goes, so a notice not sent is logged and the
        visitor still goes on to log in."""
        with no_network(), self.assertLogs("wad.accounts", "ERROR") as logged:
            response = self._set()

        assert response.redirect_chain[-1][0] == reverse("account_login")
        assert User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD)
        assert "account/email/password_reset notification" in logged.output[0]


class AccountPageTests(TestCase):
    """allauth's pages: which are open to a visitor who is not logged in, and how they look."""

    PUBLIC = ("account_login", "account_signup", "account_reset_password", "account_reset_password_done")
    PRIVATE = ("account_change_password",)

    def test_the_pages_for_getting_in_are_open(self) -> None:
        for name in self.PUBLIC:
            with self.subTest(name=name):
                assert self.client.get(reverse(name)).status_code == 200

    def test_the_pages_for_managing_an_account_send_a_visitor_to_log_in(self) -> None:
        for name in self.PRIVATE:
            with self.subTest(name=name):
                response = self.client.get(reverse(name))

                self.assertRedirects(
                    response, f"{resolve_url(settings.LOGIN_URL)}?next={reverse(name)}", fetch_redirect_response=False
                )

    def test_the_login_page_is_drawn_with_the_applications_controls(self) -> None:
        body = self.client.get(reverse("account_login")).content.decode()

        for name in ("login", "password"):
            answer = re.search(rf'<input[^>]*name="{name}"[^>]*>', body)
            assert answer is not None
            assert "field" in answer.group()
        assert 'class="btn btn-primary mt-1 w-full"' in body
        assert "Work Another Day" in body

    def test_the_login_page_asks_for_the_email_and_password_and_offers_to_stay_logged_in(self) -> None:
        """Staying logged in is a box left unticked, and no field is marked as needed, every one being so."""
        body = self.client.get(reverse("account_login")).content.decode()

        remember = re.search(r'<label class="choice">(<input[^>]*>)Stay logged in</label>', body)
        assert remember is not None
        assert 'type="checkbox" name="remember" class="check"' in remember.group(1)
        assert "checked" not in remember.group(1)
        assert "*" not in "".join(re.findall(r"<label[^>]*>.*?</label>", body, re.DOTALL))

    def test_a_password_can_be_shown_with_the_eye_in_its_field(self) -> None:
        body = self.client.get(reverse("account_login")).content.decode()

        assert 'data-shows-password aria-label="Show password"' in body

    @override_settings(DEMO_URL="https://demo.example.com")
    def test_the_login_page_offers_its_sign_up_or_the_demo(self) -> None:
        body = " ".join(self.client.get(reverse("account_login")).content.decode().split())

        assert (
            f'No account? <a href="{reverse("account_signup")}" class="text-ink link">Sign up</a> '
            f'or <a href="https://demo.example.com{reverse("account_signup")}" class="text-ink link">try the demo</a>.'
        ) in body

    def test_the_login_page_offers_only_its_sign_up_where_there_is_no_demo(self) -> None:
        body = " ".join(self.client.get(reverse("account_login")).content.decode().split())

        assert f'No account? <a href="{reverse("account_signup")}" class="text-ink link">Sign up</a>.' in body

    @override_settings(DEMO=True)
    def test_the_demo_s_login_page_offers_its_sign_up(self) -> None:
        """Open to anyone."""
        body = " ".join(self.client.get(reverse("account_login")).content.decode().split())

        assert f'No account? <a href="{reverse("account_signup")}" class="text-ink link">Sign up</a>.' in body


class LoginAddressTests(TestCase):
    """The address an account logs in with cannot be changed: allauth's page for an account's
    addresses, which adds one and makes one the primary, is not served."""

    PAGE = "/accounts/email/"

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email="owner@example.com", primary=True, verified=True)
        self.client.force_login(self.user)

    def _addresses(self) -> list[tuple[str, bool, bool]]:
        return list(EmailAddress.objects.order_by("email").values_list("email", "primary", "verified"))

    def test_the_page_has_no_name_to_link_to(self) -> None:
        with pytest.raises(NoReverseMatch):
            reverse("account_email")

    def test_the_page_is_not_found_by_get_or_post(self) -> None:
        for method in (self.client.get, self.client.post):
            with self.subTest(method=method.__name__):
                assert method(self.PAGE).status_code == 404

    def test_a_visitor_not_logged_in_finds_it_neither(self) -> None:
        self.client.logout()

        assert self.client.get(self.PAGE).status_code == 404

    def test_no_address_is_added(self) -> None:
        before = self._addresses()

        response = self.client.post(self.PAGE, {"action_add": "", "email": "another@example.com"})

        assert response.status_code == 404
        assert self._addresses() == before
        assert mail.outbox == []

    def test_no_other_address_is_made_the_primary(self) -> None:
        EmailAddress.objects.create(user=self.user, email="another@example.com", primary=False, verified=True)
        before = self._addresses()

        response = self.client.post(self.PAGE, {"action_primary": "", "email": "another@example.com"})

        assert response.status_code == 404
        assert self._addresses() == before
        self.user.refresh_from_db()
        assert self.user.email == "owner@example.com"

    def test_the_accounts_root_does_not_send_to_it(self) -> None:
        """allauth sends a logged-in user from /accounts/ to the address page wherever that has a name."""
        assert self.client.get("/accounts/").status_code == 404


class SettingsPageTests(TestCase):
    """The account's settings: how it logs in, its API tokens, and its calendar subscription."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com")
        self.client.force_login(self.user)
        confirm_who_is_there(self.client, self.user)

    def _mcp(self, token: str) -> int:
        """The status /mcp answers a bearer token with."""
        return self.client.post(
            reverse("mcp"),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        ).status_code

    def _create(self, name: str, can_write: str = "") -> str:
        """Create a token from the page, and read it off the page that answers."""
        response = self.client.post(reverse("api_token_create"), {"name": name, "can_write": can_write})

        dialog = re.search(r'<dialog id="created-token-dialog".*?</dialog>', response.content.decode(), re.DOTALL)
        assert dialog is not None
        shown = re.search(r'data-copies="([A-Za-z0-9_]+)"', dialog.group())
        assert shown is not None

        return shown.group(1)

    def _remove(self, name: str):  # noqa: ANN202
        return self.client.post(reverse("api_token_delete", kwargs={"pk": ApiToken.objects.get(name=name).pk}))

    def test_it_says_who_logs_in_and_where_to_change_the_password(self) -> None:
        response = self.client.get(reverse("settings"))

        self.assertContains(response, "owner@example.com")
        self.assertContains(response, reverse("account_change_password"))
        self.assertNotContains(response, "/accounts/email/")

    def test_a_created_token_is_shown_once_and_reaches_mcp(self) -> None:
        token = self._create("Claude, laptop")

        assert self._mcp(token) == 200
        assert ApiToken.objects.get(user=self.user, name="Claude, laptop").token_hash == hash_token(token)
        self.assertNotContains(self.client.get(reverse("settings")), token)

    def test_a_created_token_is_in_the_scanners_format(self) -> None:
        assert re.fullmatch(r"wad_[0-9A-Za-z]{36}", self._create("Claude, laptop"))

    def test_a_token_is_found_by_its_hash_whatever_its_format(self) -> None:
        """20 letters and digits with no prefix or checksum."""
        ApiToken.objects.create(user=self.user, name="Claude, desktop", token_hash=hash_token("Ab3dEf6hIj9lMn2pQr5t"))

        assert self._mcp("Ab3dEf6hIj9lMn2pQr5t") == 200

    def test_several_tokens_each_reach_mcp(self) -> None:
        laptop = self._create("Claude, laptop")
        phone = self._create("Claude, phone")

        assert self._mcp(laptop) == 200
        assert self._mcp(phone) == 200
        assert ApiToken.objects.filter(user=self.user).count() == 2

    def test_removing_a_token_stops_it_and_leaves_the_others(self) -> None:
        laptop = self._create("Claude, laptop")
        phone = self._create("Claude, phone")

        response = self._remove("Claude, laptop")

        self.assertRedirects(response, reverse("settings"))
        assert self._mcp(laptop) == 401
        assert self._mcp(phone) == 200
        self.assertNotContains(self.client.get(reverse("settings")), "Claude, laptop")

    def test_the_list_names_each_token_with_its_access_and_when_it_was_created_and_last_used(self) -> None:
        """Newest first. A token not used yet says so; one used gives the day, as the created date
        does."""
        self._create("Claude, laptop")
        self._create("Claude, phone", can_write="1")
        ApiToken.objects.filter(name="Claude, phone").update(last_used_on=datetime.date(2026, 11, 3))

        body = self.client.get(reverse("settings")).content.decode()
        table = body[body.index("<tbody>") : body.index("</tbody>")]
        rows = [
            [" ".join(cell.split()) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)[:4]]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.DOTALL)
        ]

        created = ApiToken.objects.get(name="Claude, laptop").created_at.astimezone(POLAND_TZ)
        assert rows == [
            ["Claude, phone", "Read and change", f"{created.day} {created:%b %Y}", "3 Nov 2026"],
            ["Claude, laptop", "Read", f"{created.day} {created:%b %Y}", "never"],
        ]

    def test_a_token_reads_only_unless_created_to_change_records(self) -> None:
        """Read is the answer the dialog starts on, and a form that sends no choice gets it too."""
        self.client.post(reverse("api_token_create"), {"name": "Unsaid"})
        self._create("Reads")
        self._create("Changes", can_write="1")

        assert dict(ApiToken.objects.values_list("name", "can_write")) == {
            "Unsaid": False,
            "Reads": False,
            "Changes": True,
        }

        body = self.client.get(reverse("settings")).content.decode()
        choice = re.search(
            r'<div class="segmented"[^>]*data-sets="api-token-access" data-resets-to="">.*?</div>', body, re.DOTALL
        )
        assert choice is not None
        assert '<button type="button" data-value="" aria-current="true">Read</button>' in choice.group()

    def test_a_name_refused_keeps_the_access_chosen(self) -> None:
        body = self.client.post(reverse("api_token_create"), {"name": "", "can_write": "1"}).content.decode()

        assert '<input type="hidden" id="api-token-access" name="can_write" value="1">' in body
        assert '<button type="button" data-value="1" aria-current="true">Read and change</button>' in body
        assert not ApiToken.objects.exists()

    def test_a_token_used_today_says_so(self) -> None:
        self._create("Claude, laptop")
        ApiToken.objects.update(last_used_on=today_in_poland())

        body = self.client.get(reverse("settings")).content.decode()

        assert ">today</td>" in body

    def test_removing_asks_first(self) -> None:
        """Removing cuts off everything connected with the token, so the bin opens a dialog
        saying so, and the form that removes it is in that dialog."""
        self._create("Claude, laptop")
        token = ApiToken.objects.get()

        body = self.client.get(reverse("settings")).content.decode()
        dialog = re.search(rf'<dialog id="remove-token-{token.pk}-dialog".*?</dialog>', body, re.DOTALL)

        assert f'data-opens="remove-token-{token.pk}-dialog" aria-label="Remove Claude, laptop"' in body
        assert dialog is not None
        assert "Anything using it loses access." in dialog.group()
        assert f'action="{reverse("api_token_delete", kwargs={"pk": token.pk})}"' in dialog.group()

    def test_once_created_another_can_be_created(self) -> None:
        """The token is shown in a dialog of its own, which the page opens, so New token still
        offers its form."""
        body = self.client.post(reverse("api_token_create"), {"name": "Claude"}).content.decode()

        form = re.search(r'<dialog id="new-token-dialog".*?</dialog>', body, re.DOTALL)
        assert form is not None
        assert f'action="{reverse("api_token_create")}"' in form.group()
        assert "data-copies" not in form.group()
        assert "getElementById('created-token-dialog').showModal()" in body

    def test_the_dialog_opens_on_its_name(self) -> None:
        """A dialog opened puts the focus on what it marks `autofocus`, or else on its close cross."""
        body = self.client.get(reverse("settings")).content.decode()

        field = re.search(r'<input[^>]*id="api-token-name"[^>]*>', body)
        assert field is not None
        assert "autofocus" in field.group()

    def test_a_name_refused_opens_in_the_dialog_with_what_was_typed(self) -> None:
        """The page answering opens the New token dialog again, the field outlined and holding
        the name."""
        name = "x" * (API_TOKEN_NAME_LENGTH + 1)

        body = self.client.post(reverse("api_token_create"), {"name": name}).content.decode()

        field = re.search(r'<input[^>]*id="api-token-name"[^>]*>', body)
        assert field is not None
        assert f'value="{name}"' in field.group()
        assert 'aria-invalid="true"' in field.group()
        assert "getElementById('new-token-dialog').showModal()" in body

    def test_a_token_is_created_only_with_a_name(self) -> None:
        """Of at most the length kept, the page saying so."""
        for name in ("", "   ", "x" * (API_TOKEN_NAME_LENGTH + 1)):
            with self.subTest(length=len(name)):
                response = self.client.post(reverse("api_token_create"), {"name": name})

                self.assertContains(response, "Enter a name of up to 100 characters.")

        assert not ApiToken.objects.exists()

    def test_reloading_the_page_showing_the_token_does_not_create_another(self) -> None:
        """The page moves the address bar to the settings page, so a reload is a visit there.

        Left on the address the token was posted to, a reload offers to post again, which would
        create another token.
        """
        body = self.client.post(reverse("api_token_create"), {"name": "Claude"}).content.decode()

        assert f"history.replaceState(null, '', '{reverse('settings')}')" in body

    def test_the_page_showing_the_token_is_not_cached(self) -> None:
        response = self.client.post(reverse("api_token_create"), {"name": "Claude"})

        assert "no-store" in response["Cache-Control"]

    def test_creating_and_removing_take_a_post(self) -> None:
        token = ApiToken.objects.create(user=self.user, name="Claude", token_hash=hash_token("tok"))

        assert self.client.get(reverse("api_token_create")).status_code == 405
        assert self.client.get(reverse("api_token_delete", kwargs={"pk": token.pk})).status_code == 405
        assert ApiToken.objects.count() == 1

    def test_the_calendar_subscription_is_here(self) -> None:
        self.assertContains(self.client.get(reverse("settings")), reverse("create_calendar_token"))

    def test_the_sidebar_leads_here(self) -> None:
        self.assertContains(self.client.get(reverse("contract_list")), f'href="{reverse("settings")}"')


class UnconfirmedAccountTests(TestCase):
    """An account whose address was not confirmed within 3 days of signing up is deleted, by the
    daily run (test_daily_run) and at every sign-up."""

    def _account(self, email: str, age: datetime.timedelta, *, verified: bool) -> User:
        user = User.objects.create_user(username=email, email=email)
        User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - age)
        EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)

        return user

    @staticmethod
    def _delete() -> tuple[int, int]:
        return accounts_module.delete_unconfirmed_accounts()

    def test_an_account_unconfirmed_past_its_time_is_deleted(self) -> None:
        """With what it holds; one younger, or confirmed, stays."""
        stale = self._account(
            "stale@example.com", UNCONFIRMED_ACCOUNT_KEPT + datetime.timedelta(minutes=1), verified=False
        )
        keys.create(stale, PASSWORD)
        self._account("recent@example.com", UNCONFIRMED_ACCOUNT_KEPT - datetime.timedelta(minutes=1), verified=False)
        self._account("confirmed@example.com", UNCONFIRMED_ACCOUNT_KEPT * 10, verified=True)

        assert self._delete() == (1, 0)
        assert sorted(User.objects.values_list("email", flat=True)) == ["confirmed@example.com", "recent@example.com"]
        assert not EmailAddress.objects.filter(email="stale@example.com").exists()

    @override_settings(OPEN_SIGNUP=True)
    def test_an_account_signed_up_for_is_deleted(self) -> None:
        self.client.post(reverse("account_signup"), {"email": "new@example.com", "password1": PASSWORD})
        User.objects.update(date_joined=timezone.now() - UNCONFIRMED_ACCOUNT_KEPT * 2)

        assert self._delete() == (1, 0)
        assert not User.objects.exists()

    def test_an_account_with_a_confirmed_address_beside_an_unconfirmed_one_stays(self) -> None:
        user = self._account("old@example.com", UNCONFIRMED_ACCOUNT_KEPT * 10, verified=True)
        EmailAddress.objects.create(user=user, email="new@example.com", verified=False, primary=False)

        self._delete()

        assert User.objects.filter(pk=user.pk).exists()

    def test_an_account_made_with_no_address_record_stays(self) -> None:
        """As a command makes one, which nobody signed up for."""
        user = User.objects.create_user(username="made", email="made@example.com")
        User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - UNCONFIRMED_ACCOUNT_KEPT * 10)

        self._delete()

        assert User.objects.filter(pk=user.pk).exists()

    def test_an_account_made_with_no_address_record_stays_once_a_reset_link_is_asked_for(self) -> None:
        """Which has allauth record its address, not confirmed."""
        user = User.objects.create_user(username="made", email="made@example.com")
        User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - UNCONFIRMED_ACCOUNT_KEPT * 10)
        self.client.post(reverse("account_reset_password"), {"email": "made@example.com"})
        assert not EmailAddress.objects.get(user=user).verified

        assert self._delete() == (0, 0)
        assert User.objects.filter(pk=user.pk).exists()

    def test_a_sign_up_deletes_them_first(self) -> None:
        """What deletes them where there is no daily run."""
        self._account("stale@example.com", UNCONFIRMED_ACCOUNT_KEPT + datetime.timedelta(minutes=1), verified=False)

        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        assert list(User.objects.values_list("email", flat=True)) == [INVITED]

    def test_one_that_cannot_be_deleted_is_logged_and_the_rest_go(self) -> None:
        """The oldest first, so one stuck account is reported every run without keeping the others."""
        stuck = self._account("stuck@example.com", UNCONFIRMED_ACCOUNT_KEPT * 3, verified=False)
        self._account("later@example.com", UNCONFIRMED_ACCOUNT_KEPT * 2, verified=False)
        delete_account = accounts_module.delete_account

        def refuse_stuck(user: User) -> None:
            if user.pk == stuck.pk:
                raise InFlightError("invoice 1/2026 is still being sent to KSeF")
            delete_account(user)

        with (
            mock.patch.object(accounts_module, "delete_account", side_effect=refuse_stuck),
            self.assertLogs("wad.accounts", level="ERROR") as logged,
        ):
            assert self._delete() == (1, 1)

        assert list(User.objects.values_list("email", flat=True)) == ["stuck@example.com"]
        assert logged.output[0].startswith(f"ERROR:wad.accounts:Unconfirmed account {stuck.pk} not deleted")

    def test_a_sign_up_deletes_only_the_oldest_few(self) -> None:
        """A backlog is cleared over several sign-ups rather than inside one visitor's request."""
        for index in range(UNCONFIRMED_DELETED_PER_SIGNUP + 1):
            self._account(
                f"stale{index}@example.com",
                UNCONFIRMED_ACCOUNT_KEPT * 2 - datetime.timedelta(minutes=index),
                verified=False,
            )

        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        newest = f"stale{UNCONFIRMED_DELETED_PER_SIGNUP}@example.com"
        assert sorted(User.objects.values_list("email", flat=True)) == sorted([INVITED, newest])

    def test_a_sign_up_deletes_the_expired_sessions(self) -> None:
        """What deletes them where there is no daily run."""
        expired = SessionStore()
        expired.set_expiry(datetime.timedelta(seconds=-1))
        expired.create()

        self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        assert not Session.objects.filter(expire_date__lte=timezone.now()).exists()

    def test_a_sign_up_goes_on_when_the_sessions_cannot_be_deleted(self) -> None:
        """The failure is logged, and the visitor's account is made all the same."""
        with (
            mock.patch.object(SessionStore, "clear_expired", side_effect=OperationalError("database is locked")),
            self.assertLogs("wad.sessions", "ERROR") as logged,
        ):
            self.client.post(reverse("account_signup"), {"email": INVITED, "password1": PASSWORD})

        assert User.objects.filter(email=INVITED).exists()
        assert logged.output == ["ERROR:wad.sessions:Expired sessions not deleted: OperationalError"]
