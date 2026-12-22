"""Two-factor authentication: an authenticator app and recovery codes, asked for after the password.

The password opens the account's data key, but the key goes into the session and the cookie only
once the second factor is passed. Until then it is held in the process's memory alone, so a login
that stops at the code leaves no part of the key with the session or the browser.
"""

from __future__ import annotations

import base64
import datetime
import json
import time
from unittest import mock

import allauth.mfa.urls
import pytest
from allauth.account.authentication import AUTHENTICATION_METHODS_SESSION_KEY
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import (
    SECRET_SESSION_KEY,
    TOTP,
    format_hotp_value,
    generate_totp_secret,
    hotp_value,
)
from cryptography.exceptions import InvalidTag
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import URLPattern, URLResolver, reverse
from django.utils import timezone

from wad import keys, throttle
from wad.accounts import TOO_MANY_CODES, AccountAdapter, ResetPasswordKeyForm
from wad.models import Seller, WrongCodes
from wad.tests.clock import today_is
from wad.tests.emails import addresses_of, html_of, words_of
from wad.tests.factories import seal_token
from wad.tests.http import no_network
from wad.tests.test_keys import EMAIL, PASSWORD, TOKEN, _halves_open, _owner


def _code(secret: str) -> str:
    """What the authenticator app shows for this secret now."""
    return format_hotp_value(hotp_value(secret, int(time.time()) // 30))


def _wrong_code(secret: str) -> str:
    """A code the app does not show for this secret in the minute either side of now, so no
    tolerance and no step passing while the test runs makes it right."""
    step = int(time.time()) // 30
    shown = {format_hotp_value(hotp_value(secret, step + offset)) for offset in range(-2, 3)}

    return next(code for code in (f"{number:06d}" for number in range(6)) if code not in shown)


def _pending(client: Client) -> str:
    """The secret of the authenticator app the setup page shows, which the session keeps sealed."""
    return keys.unseal_two_factor_secret(client.session[SECRET_SESSION_KEY])


def _set_up(user: User) -> tuple[str, list[str]]:
    """Give the account an authenticator app and recovery codes, as Settings does: the secret, and the codes."""
    secret = generate_totp_secret()
    TOTP.activate(user, secret)

    return secret, RecoveryCodes.activate(user).get_unused_codes()


def _patterns(
    patterns: list[URLPattern | URLResolver], ids: frozenset[str] = frozenset()
) -> list[tuple[str | None, frozenset[str]]]:
    """Each page under these patterns by its name, with the ids its address takes, its own and
    those of the patterns it is included under."""
    found = []
    for pattern in patterns:
        taken = ids | frozenset(pattern.pattern.converters)
        if isinstance(pattern, URLResolver):
            found.extend(_patterns(pattern.url_patterns, taken))
        else:
            found.append((pattern.name, taken))

    return found


# A code stays good for the period either side of the one it was made in, so that one made just
# before the period turns is not refused when it is checked just after.
@override_settings(MFA_TOTP_TOLERANCE=1)
class TwoFactorTestCase(TestCase):
    def setUp(self) -> None:
        self.user = _owner()
        self.data_key = keys.create(self.user, PASSWORD)
        self.secret, self.recovery_codes = _set_up(self.user)

    def _log_in(self, password: str = PASSWORD):  # noqa: ANN202
        return self.client.post(reverse("account_login"), {"login": EMAIL, "password": password})

    def _second_factor(self, code: str):  # noqa: ANN202
        return self.client.post(reverse("mfa_authenticate"), {"code": code})

    def _logged_in(self) -> bool:
        return self.client.get(reverse("settings")).status_code == 200


class SecondFactorTests(TwoFactorTestCase):
    def test_the_password_alone_does_not_log_in(self) -> None:
        response = self._log_in()

        self.assertRedirects(response, reverse("mfa_authenticate"), fetch_redirect_response=False)
        assert not self._logged_in()

    def test_the_code_from_the_app_completes_the_login(self) -> None:
        self._log_in()

        response = self._second_factor(_code(self.secret))

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert self._logged_in()

    def test_a_wrong_code_does_not_log_in(self) -> None:
        self._log_in()
        wrong = format_hotp_value((int(_code(self.secret)) + 500_000) % 1_000_000)

        response = self._second_factor(wrong)

        assert response.status_code == 200
        assert not self._logged_in()

    def test_an_account_without_an_authenticator_app_logs_in_with_the_password(self) -> None:
        Authenticator.objects.filter(user=self.user).delete()

        self._log_in()

        assert self._logged_in()

    def test_the_page_asking_for_the_code_says_who_to_write_to(self) -> None:
        """Where the instance has an address for it (SUPPORT_EMAIL)."""
        self._log_in()

        with override_settings(SUPPORT_EMAIL="help@example.com"):
            self.assertContains(self.client.get(reverse("mfa_authenticate")), "Write to help@example.com.")
        with override_settings(SUPPORT_EMAIL=""):
            self.assertNotContains(self.client.get(reverse("mfa_authenticate")), "Write to")

    def test_the_page_asking_for_the_code_is_the_applications(self) -> None:
        """In the application's layout, with its controls, and a way back out."""
        self._log_in()

        body = self.client.get(reverse("mfa_authenticate")).content.decode()

        assert "<title>Two-factor code - Work Another Day</title>" in body
        assert 'class="w-full field figures tracking-[0.2em]"' in body
        assert 'class="btn btn-primary mt-1 w-full"' in body
        assert f'<form method="post" action="{reverse("account_logout")}"' in body
        assert "Back to log in" in body

    def test_a_wrong_code_is_refused(self) -> None:
        self._log_in()

        response = self._second_factor("000000")

        self.assertContains(response, "Wrong code.")


class WrongCodesTests(TwoFactorTestCase):
    """An account takes so many wrong codes a day, whatever becomes of the cache allauth counts in."""

    def _wrong(self, count: int, page: str = "mfa_authenticate") -> None:
        """Give wrong codes, with allauth's own count lost before each, as a restart loses it."""
        for _ in range(count):
            cache.clear()
            self.assertContains(self.client.post(reverse(page), {"code": _wrong_code(self.secret)}), "Wrong code.")
        cache.clear()

    def _reset_password(self, password: str) -> None:
        # Read again, as the link's page reads it: the hash has changed since.
        form = ResetPasswordKeyForm({"password1": password}, user=User.objects.get(pk=self.user.pk), temp_key="key")
        assert form.is_valid()
        form.save()

    def test_mistyping_up_to_the_limit_still_logs_in(self) -> None:
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY - 1)

        self._second_factor(_code(self.secret))

        assert self._logged_in()

    def test_past_the_limit_no_code_logs_in(self) -> None:
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY)

        for code in (_code(self.secret), self.recovery_codes[0]):
            with self.subTest(code=code):
                self.assertContains(self._second_factor(code), TOO_MANY_CODES)
        assert not self._logged_in()

    def test_the_page_asking_again_shares_the_count(self) -> None:
        self._log_in()
        self._wrong(1)
        self._second_factor(_code(self.secret))
        self._wrong(throttle.WRONG_CODES_PER_DAY - 1, "mfa_reauthenticate")

        response = self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

        self.assertContains(response, TOO_MANY_CODES)

    def test_a_code_allauth_refuses_unchecked_does_not_count(self) -> None:
        """Five wrong in five minutes are, so a burst of them does not use up the day."""
        self._log_in()
        for _ in range(throttle.WRONG_CODES_PER_DAY):
            self._second_factor(_wrong_code(self.secret))

        assert WrongCodes.objects.get().count == 5

    def test_the_next_day_starts_again_and_forgets_the_day_before(self) -> None:
        other = _owner("other", "other@example.com")
        throttle.count_wrong_code(other)
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY)

        tomorrow = throttle._day() + datetime.timedelta(days=1)
        with mock.patch.object(throttle, "_day", return_value=tomorrow):
            self._wrong(1)
            self._second_factor(_code(self.secret))

        assert self._logged_in()
        assert list(WrongCodes.objects.values_list("user", "day", "count")) == [(self.user.pk, tomorrow, 1)]

    def test_a_password_reset_starts_the_count_again_once_a_day(self) -> None:
        """So its holder gets back in at once, and someone reading the account's mail gets no more than
        one more count by it."""
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY)

        self._reset_password("the-second-password")
        self.client = Client()
        self._log_in("the-second-password")
        self._wrong(throttle.WRONG_CODES_PER_DAY)
        self._reset_password("the-third-password")
        self.client = Client()
        self._log_in("the-third-password")

        self.assertContains(self._second_factor(_code(self.secret)), TOO_MANY_CODES)

    def test_a_login_started_with_the_old_password_ends_at_a_reset(self) -> None:
        """Its codes are not checked, so it neither uses up the new count nor logs in."""
        self._log_in()
        self._wrong(1)
        self._reset_password("the-second-password")

        for code in (_wrong_code(self.secret), _code(self.secret)):
            with self.subTest(code=code):
                response = self._second_factor(code)

                self.assertRedirects(response, reverse("account_login"), fetch_redirect_response=False)
        assert WrongCodes.objects.get().count == 0
        assert not self._logged_in()
        self.assertContains(self.client.get(reverse("account_login")), "Forgot password?")

    def _notices(self) -> list[mail.EmailMessage]:
        return [message for message in mail.outbox if message.subject == "Too many wrong two-factor codes"]

    def test_the_account_holder_is_emailed_once_by_the_code_that_reaches_the_limit(self) -> None:
        """In the text and the HTML version: when, what it means and where to reset the password."""
        with mock.patch.object(
            timezone, "now", return_value=datetime.datetime(2026, 11, 26, 11, 5, tzinfo=datetime.UTC)
        ):
            self._log_in()
            self._wrong(throttle.WRONG_CODES_PER_DAY - 1)
            assert self._notices() == []

            self._wrong(1)
            self._second_factor(_wrong_code(self.secret))
            self._second_factor(_code(self.secret))

        (sent,) = self._notices()
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert sent.to == [EMAIL]
        assert sent.body == (
            "20 wrong two-factor codes were entered for your Work Another Day account, the last on 26 November 2026 at "
            "12:05 (Polish time). No code will work until the next day or until you reset your password.\n\n"
            f"If this was not you, somebody else may know your password. Reset it now:\n{reset}"
        )
        assert addresses_of(html_of(sent)) == [reset, reset]

    def test_codes_asked_for_again_in_a_session_email_too(self) -> None:
        self._log_in()
        self._second_factor(_code(self.secret))
        self._wrong(throttle.WRONG_CODES_PER_DAY, "mfa_reauthenticate")
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

        assert [message.to for message in self._notices()] == [[EMAIL]]

    def test_reached_again_after_a_reset_it_no_longer_offers_one_for_the_codes(self) -> None:
        """Only the day's first reset starts the count again."""
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY)
        self._reset_password("the-second-password")
        self.client = Client()
        self._log_in("the-second-password")
        self._wrong(throttle.WRONG_CODES_PER_DAY)

        first, second = self._notices()
        assert "No code will work until the next day or until you reset your password.\n" in first.body
        assert "No code will work until the next day.\n" in second.body

    @override_settings(
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {"host": "127.0.0.1", "port": 1, "timeout": 5},
            }
        }
    )
    def test_a_mail_server_refusing_the_notice_changes_neither_the_page_nor_the_count(self) -> None:
        self._log_in()
        self._wrong(throttle.WRONG_CODES_PER_DAY - 1)

        with no_network(), self.assertLogs("wad.accounts", "ERROR") as logged:
            self._wrong(1)

        assert "mfa/email/too_many_codes notification" in logged.output[0]
        self.assertContains(self._second_factor(_code(self.secret)), TOO_MANY_CODES)

    def test_one_accounts_wrong_codes_do_not_stop_another(self) -> None:
        stranger = _owner("stranger", "stranger@example.com")
        for _ in range(throttle.WRONG_CODES_PER_DAY):
            throttle.count_wrong_code(stranger)

        self._log_in()
        self._second_factor(_code(self.secret))

        assert self._logged_in()


@override_settings(MFA_TOTP_TOLERANCE=1)
class WrongCodesNoticeTests(TransactionTestCase):
    """Outside a test's own transaction, to see whether the request holds one."""

    def test_it_is_sent_with_the_count_saved_and_the_database_free(self) -> None:
        user = _owner()
        secret, _ = _set_up(user)
        for _ in range(throttle.WRONG_CODES_PER_DAY - 1):
            throttle.count_wrong_code(user)
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})
        held = []

        with mock.patch.object(
            AccountAdapter,
            "send_notification_mail",
            side_effect=lambda *_: held.append((connection.in_atomic_block, WrongCodes.objects.get().count)),
        ):
            self.client.post(reverse("mfa_authenticate"), {"code": _wrong_code(secret)})

        assert held == [(False, throttle.WRONG_CODES_PER_DAY)]


class KeyHalvesTests(TwoFactorTestCase):
    """The data key is opened at the password and held for the session only after the code."""

    def test_no_key_half_before_the_second_factor(self) -> None:
        """Neither the session nor the browser holds any part of it: the session only the name it is held by."""
        response = self._log_in()

        session = dict(self.client.session)
        stored = json.dumps(session)
        assert keys.COOKIE_NAME not in response.cookies
        assert keys.COOKIE_NAME not in self.client.cookies
        assert keys.SESSION_FIELD not in session
        assert keys._held[session[keys.HELD_FIELD]][1] == self.data_key
        assert base64.b64encode(self.data_key).decode() not in stored
        assert base64.urlsafe_b64encode(self.data_key).decode() not in stored

    def test_the_second_factor_puts_both_halves_in_place(self) -> None:
        """And holds the key nowhere else any more."""
        self._log_in()
        held = self.client.session[keys.HELD_FIELD]

        response = self._second_factor(_code(self.secret))

        kept = self.client.session[keys.SESSION_FIELD]
        carried = response.cookies[keys.COOKIE_NAME].value
        assert _halves_open(kept, carried, self.user) == self.data_key
        assert keys.HELD_FIELD not in self.client.session
        assert held not in keys._held

    def test_a_wrong_code_puts_no_half_in_place(self) -> None:
        self._log_in()
        wrong = format_hotp_value((int(_code(self.secret)) + 500_000) % 1_000_000)

        response = self._second_factor(wrong)

        assert keys.COOKIE_NAME not in response.cookies
        assert keys.SESSION_FIELD not in self.client.session

    def test_a_login_abandoned_at_the_code_leaves_nothing_once_it_runs_out(self) -> None:
        """Held as long as allauth gives a login to pass its stages, and dropped then."""
        with override_settings(ACCOUNT_LOGIN_TIMEOUT=0.2):
            self._log_in()
            held = self.client.session[keys.HELD_FIELD]
            assert held in keys._held

            time.sleep(0.5)
            response = self._second_factor(_code(self.secret))

        assert held not in keys._held
        self.assertRedirects(response, reverse("account_login"), fetch_redirect_response=False)
        assert keys.SESSION_FIELD not in self.client.session
        assert not self._logged_in()

    def test_cancelling_at_the_code_holds_no_half(self) -> None:
        self._log_in()

        response = self.client.post(reverse("account_logout"), {"next": reverse("account_login")})

        assert keys.COOKIE_NAME not in response.cookies
        assert keys.SESSION_FIELD not in self.client.session
        assert not self._logged_in()

    def test_a_key_held_for_one_account_is_not_given_to_another(self) -> None:
        """The name in the session finds the key only for the account whose login opened it."""
        self._log_in()
        request = HttpRequest()
        request.session = self.client.session
        held = request.session[keys.HELD_FIELD]

        found = keys.release(request, User.objects.create_user(username="stranger"))

        assert found is None
        assert held not in keys._held

    def test_sending_works_after_the_second_factor(self) -> None:
        """The key in place is the one the tokens are sealed under."""
        seller = Seller.objects.create(
            user=self.user, name="Sarniecki Software", address="ul. Przykladowa 1", country="PL", nip="5206611611"
        )
        seal_token(seller, TOKEN, self.data_key)
        self._log_in()
        self._second_factor(_code(self.secret))

        found = _halves_open(
            self.client.session[keys.SESSION_FIELD], self.client.cookies[keys.COOKIE_NAME].value, self.user
        )

        assert found is not None
        assert keys.unseal(seller, found) == TOKEN


class RecoveryCodeTests(TwoFactorTestCase):
    def test_a_recovery_code_stands_in_for_the_app(self) -> None:
        self._log_in()

        response = self._second_factor(self.recovery_codes[0])

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert self._halves_open_to_the_key(response)

    def test_a_recovery_code_works_once(self) -> None:
        self._log_in()
        self._second_factor(self.recovery_codes[0])
        self.client.post(reverse("account_logout"))
        self._log_in()

        response = self._second_factor(self.recovery_codes[0])

        assert response.status_code == 200
        assert not self._logged_in()
        assert self._second_factor(self.recovery_codes[1]).status_code == 302

    def _halves_open_to_the_key(self, response) -> bool:  # noqa: ANN001
        kept = self.client.session[keys.SESSION_FIELD]

        return _halves_open(kept, response.cookies[keys.COOKIE_NAME].value, self.user) == self.data_key


# A recovery codes' seed as allauth makes one: 40 random bytes in hex.
SEED = "5eed" * 20
OTHER_KEY = b"another-two-factor-key-32-bytes!"


@override_settings(MFA_TOTP_TOLERANCE=1)
class StoredSecretsTests(TestCase):
    """The app's secret and the recovery codes' seed, which the database holds only sealed under
    the server's two-factor key."""

    def setUp(self) -> None:
        self.user = _owner()
        self.secret = generate_totp_secret()
        TOTP.activate(self.user, self.secret)
        with mock.patch.object(RecoveryCodes, "generate_seed", return_value=SEED):
            self.codes = RecoveryCodes.activate(self.user).get_unused_codes()

    def test_the_database_holds_neither_the_secret_nor_the_seed(self) -> None:
        """Neither appears anywhere in what the account's authenticators store."""
        stored = json.dumps(list(Authenticator.objects.filter(user=self.user).values_list("data", flat=True)))

        assert self.secret not in stored
        assert SEED not in stored

    def test_the_app_s_codes_and_the_recovery_codes_still_verify(self) -> None:
        assert TOTP(self._stored(Authenticator.Type.TOTP)).validate_code(_code(self.secret))
        assert RecoveryCodes(self._stored(Authenticator.Type.RECOVERY_CODES)).validate_code(self.codes[0])

    def test_under_another_key_neither_opens(self) -> None:
        """A copy of the database on a server with any other key cannot check a code."""
        with override_settings(TWO_FACTOR_KEY=OTHER_KEY), pytest.raises(InvalidTag):
            TOTP(self._stored(Authenticator.Type.TOTP)).validate_code(_code(self.secret))
        with override_settings(TWO_FACTOR_KEY=OTHER_KEY), pytest.raises(InvalidTag):
            RecoveryCodes(self._stored(Authenticator.Type.RECOVERY_CODES)).validate_code(self.codes[0])

    def _stored(self, kind: str) -> Authenticator:
        return Authenticator.objects.get(user=self.user, type=kind)


@override_settings(MFA_TOTP_TOLERANCE=1)
class SetUpTests(TestCase):
    """Setting up the app from Settings, through allauth's pages in the application's style."""

    def setUp(self) -> None:
        self.user = _owner()
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

    def _confirm_access(self) -> None:
        """Give the password again, as allauth asks before the app is set up."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

    def _confirm_with_code(self, code: str) -> None:
        """Give a code again, as an account with the app is asked before it changes or its codes are shown."""
        assert self.client.post(reverse("mfa_reauthenticate"), {"code": code}).status_code == 302

    def test_settings_offers_to_set_it_up(self) -> None:
        body = self.client.get(reverse("settings")).content.decode()

        assert "Two-factor authentication" in body
        assert f'href="{reverse("mfa_activate_totp")}"' in body
        assert reverse("mfa_deactivate_totp") not in body

    def test_settings_shows_it_set_up_and_the_codes_left(self) -> None:
        _, codes = _set_up(self.user)
        RecoveryCodes(Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)).validate_code(
            codes[0]
        )

        body = self.client.get(reverse("settings")).content.decode()

        assert "Set up " in body
        assert f"{len(codes) - 1} of {len(codes)} left." in body
        assert f'href="{reverse("mfa_view_recovery_codes")}"' in body
        assert f'action="{reverse("mfa_deactivate_totp")}"' in body
        assert reverse("mfa_activate_totp") not in body

    def test_the_qr_code_is_drawn_inline(self) -> None:
        """The policy takes images from this origin only, so a data: image would not be shown."""
        self._confirm_access()

        response = self.client.get(reverse("mfa_activate_totp"))
        body = response.content.decode()

        assert response.status_code == 200
        assert "<svg" in body
        assert "data:" not in body
        assert "img-src" not in response.headers["Content-Security-Policy"]
        assert "<title>Set up authenticator app - Work Another Day</title>" in body

    def test_settings_stands_in_for_allauths_overview(self) -> None:
        """allauth goes there after removing the app; Settings has its card."""
        self.assertRedirects(self.client.get(reverse("mfa_index")), reverse("settings"))

    def test_the_codes_opened_later_are_those_left(self) -> None:
        secret, codes = _set_up(self.user)
        self._confirm_with_code(_code(secret))

        body = self.client.get(reverse("mfa_view_recovery_codes")).content.decode()

        assert "<h1" in body
        assert "Recovery codes</h1>" in body
        assert f'<span class="figures">{len(codes)}</span> of <span class="figures">{len(codes)}</span> left.' in body
        assert f'data-copies="{chr(10).join(codes)}"' in body
        assert 'data-opens="generate-dialog"' in body
        assert f'action="{reverse("mfa_generate_recovery_codes")}"' in body

    def test_removing_the_app_goes_back_to_settings_saying_so(self) -> None:
        secret, _ = _set_up(self.user)
        self._confirm_with_code(_code(secret))

        response = self.client.post(reverse("mfa_deactivate_totp"), follow=True)

        assert response.redirect_chain[-1][0] == reverse("settings")
        self.assertContains(response, "Two-factor authentication is off.")
        self.assertContains(response, f'href="{reverse("mfa_activate_totp")}"')

    def test_the_account_holder_is_emailed_that_it_was_turned_off(self) -> None:
        """In the text and the HTML version, each with the link to reset the password."""
        secret, _ = _set_up(self.user)
        self._confirm_with_code(_code(secret))

        self.client.post(reverse("mfa_deactivate_totp"))

        sent = next(message for message in mail.outbox if message.subject == "Two-factor authentication turned off")
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert sent.to == [EMAIL]
        assert sent.body.startswith("Two-factor authentication was turned off for your Work Another Day account on ")
        assert sent.body.endswith(f"If this was not you, reset your password now:\n{reset}")
        assert addresses_of(html_of(sent)) == [reset, reset]

    def test_setting_it_up_asks_for_the_password_first(self) -> None:
        """allauth's own rule: the way the account logs in is changed only with the password given again."""
        response = self.client.get(reverse("mfa_activate_totp"))

        assert response["Location"].startswith(reverse("account_reauthenticate"))
        assert self.client.get(response["Location"]).status_code == 200

    def test_a_code_mailed_to_the_address_is_not_a_way_to_confirm(self) -> None:
        """Only the password, or with the app the second factor: whoever reads the mailbox from a
        session left open could otherwise remove the app."""
        without_app = self.client.get(reverse("account_reauthenticate")).content.decode()
        _set_up(self.user)
        with_app = self.client.get(reverse("account_reauthenticate"), follow=True).content.decode()

        assert 'name="password"' in without_app
        assert 'name="code"' in with_app
        for body in (without_app, with_app):
            assert reverse("account_request_reauthentication_code") not in body


@override_settings(MFA_TOTP_TOLERANCE=1)
class CodesJustMadeTests(TransactionTestCase):
    """The recovery codes just made, with the app or in place of the last set.

    allauth notes them, and says two-factor authentication is on, once the transaction commits,
    which it does inside the request only outside a test's own transaction.
    """

    def setUp(self) -> None:
        self.user = _owner()
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

    def test_the_session_keeps_the_app_being_set_up_only_sealed(self) -> None:
        """The secret the setup page shows is in the session only sealed, and a code made from it
        sets the app up."""
        shown = self.client.get(reverse("mfa_activate_totp")).context["form"].secret

        assert shown not in json.dumps(dict(self.client.session))
        assert _pending(self.client) == shown

        response = self.client.post(reverse("mfa_activate_totp"), {"code": _code(shown)})

        self.assertRedirects(response, reverse("mfa_view_recovery_codes"), fetch_redirect_response=False)

    def test_after_a_wrong_code_the_app_shown_still_sets_up_and_stays_sealed(self) -> None:
        """A refused code keeps the same secret, still sealed, so the code the app shows next works. It is
        not one of the day's wrong codes: there is nothing yet to guess at."""
        shown = self.client.get(reverse("mfa_activate_totp")).context["form"].secret

        refused = self.client.post(reverse("mfa_activate_totp"), {"code": _wrong_code(shown)})

        self.assertContains(refused, "Wrong code.")
        assert not WrongCodes.objects.exists()
        assert shown not in json.dumps(dict(self.client.session))
        assert _pending(self.client) == shown

        response = self.client.post(reverse("mfa_activate_totp"), {"code": _code(shown)})

        self.assertRedirects(response, reverse("mfa_view_recovery_codes"), fetch_redirect_response=False)

    def test_the_code_from_the_app_sets_it_up_and_then_it_is_asked_for(self) -> None:
        """The code it is set up with counts as given, so the codes shown next ask for no other;
        a login from then on asks for one."""
        self.client.get(reverse("mfa_activate_totp"))
        secret = _pending(self.client)

        response = self.client.post(reverse("mfa_activate_totp"), {"code": _code(secret)})

        self.assertRedirects(response, reverse("mfa_view_recovery_codes"), fetch_redirect_response=False)
        assert Authenticator.objects.filter(user=self.user, type=Authenticator.Type.TOTP).exists()
        assert self.client.get(reverse("mfa_view_recovery_codes")).status_code == 200

        self.client.post(reverse("account_logout"))
        login = self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})
        self.assertRedirects(login, reverse("mfa_authenticate"), fetch_redirect_response=False)

    def test_set_up_the_codes_ask_to_be_saved_and_settings_says_it_is_on(self) -> None:
        """The codes made with the app are shown to be saved, Done going back to Settings, which
        is where it is said that two-factor authentication is on."""
        self.client.get(reverse("mfa_activate_totp"))
        self.client.post(reverse("mfa_activate_totp"), {"code": _code(_pending(self.client))})

        codes = self.client.get(reverse("mfa_view_recovery_codes"))

        self.assertContains(codes, "Save your recovery codes")
        self.assertContains(codes, f'<a href="{reverse("settings")}" class="btn btn-primary">Done</a>')
        self.assertNotContains(codes, "Two-factor authentication is on.")
        self.assertNotContains(codes, "Generate new codes")
        settings_page = self.client.get(reverse("settings"))
        self.assertContains(settings_page, "Two-factor authentication is on.")
        self.assertNotContains(settings_page, "New recovery codes generated.")

    def test_on_a_business_day_the_app_takes_the_real_clocks_code_and_is_dated_that_day(self) -> None:
        """The code is the real clock's, as the app on the phone reads it, and Settings dates the
        app by the business clock, as it dates everything else on the page."""
        day = datetime.date(2031, 6, 9)

        with today_is(day):
            self.client.get(reverse("mfa_activate_totp"))
            self.client.post(reverse("mfa_activate_totp"), {"code": _code(_pending(self.client))})

            settings_page = self.client.get(reverse("settings"))

        self.assertContains(settings_page, f"Set up {day:%-d %b %Y}.")

    def test_the_codes_opened_again_are_listed_as_those_left(self) -> None:
        """Asked to be saved once only: a reload, or Show codes later, lists them."""
        self.client.get(reverse("mfa_activate_totp"))
        self.client.post(reverse("mfa_activate_totp"), {"code": _code(_pending(self.client))})
        self.client.get(reverse("mfa_view_recovery_codes"))

        self.assertContains(self.client.get(reverse("mfa_view_recovery_codes")), "Recovery codes</h1>")

    def test_new_codes_ask_to_be_saved_and_settings_says_they_were_made(self) -> None:
        _, codes = _set_up(self.user)
        self.client.post(reverse("mfa_reauthenticate"), {"code": codes[0]})

        self.client.post(reverse("mfa_generate_recovery_codes"))

        codes = self.client.get(reverse("mfa_view_recovery_codes"))
        self.assertContains(codes, "Save your recovery codes")
        self.assertNotContains(codes, "New recovery codes generated.")
        self.assertContains(self.client.get(reverse("settings")), "<span>New recovery codes generated.</span>")

    def test_the_account_holder_is_emailed_that_new_codes_were_made(self) -> None:
        """In the text and the HTML version, each with the link to reset the password."""
        _, codes = _set_up(self.user)
        self.client.post(reverse("mfa_reauthenticate"), {"code": codes[0]})

        self.client.post(reverse("mfa_generate_recovery_codes"))

        sent = next(message for message in mail.outbox if message.subject == "New recovery codes")
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert sent.to == [EMAIL]
        assert sent.body.startswith("New recovery codes were generated for your Work Another Day account on ")
        assert addresses_of(html_of(sent)) == [reset, reset]

    def test_the_account_holder_is_emailed_that_it_was_turned_on(self) -> None:
        """From the instance's own address, saying when and where to reset the password, and
        nothing about where it was done from."""
        self.client.get(reverse("mfa_activate_totp"))
        self.client.post(reverse("mfa_activate_totp"), {"code": _code(_pending(self.client))})

        sent = next(message for message in mail.outbox if message.subject == "Two-factor authentication turned on")
        assert sent.to == [EMAIL]
        assert sent.from_email == f"Work Another Day <{settings.DEFAULT_FROM_EMAIL}>"
        assert sent.body.startswith("Two-factor authentication was turned on for your Work Another Day account on ")
        assert sent.body.endswith(
            f"If this was not you, reset your password now:\nhttp://testserver{reverse('account_reset_password')}"
        )
        assert "IP address" not in sent.body
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert addresses_of(html_of(sent)) == [reset, reset]

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_the_email_that_it_was_turned_on_says_who_to_write_to(self) -> None:
        """A new password does not log in past two-factor authentication somebody else turned on."""
        self.client.get(reverse("mfa_activate_totp"))
        self.client.post(reverse("mfa_activate_totp"), {"code": _code(_pending(self.client))})

        sent = next(message for message in mail.outbox if message.subject == "Two-factor authentication turned on")
        assert sent.body.endswith("If you still can't log in, write to help@example.com.")
        assert "If you still can't log in, write to help@example.com." in words_of(html_of(sent))


@override_settings(MFA_TOTP_TOLERANCE=1)
class IsolationTests(TestCase):
    """Nothing of one account's two-factor authentication is reachable by another.

    Both accounts have the app and recovery codes. The stranger is logged in with its own, and has
    given a code again, so allauth's pages for managing them answer it.
    """

    def setUp(self) -> None:
        self.owner = _owner()
        self.owner_secret, self.owner_codes = _set_up(self.owner)
        self.stranger = _owner("stranger", "stranger@example.com")
        self.stranger_secret, self.stranger_codes = _set_up(self.stranger)

        self.client.post(reverse("account_login"), {"login": "stranger@example.com", "password": PASSWORD})
        self.client.post(reverse("mfa_authenticate"), {"code": _code(self.stranger_secret)})
        # Its last recovery code, as the app's code was just used to log in.
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.stranger_codes[-1]})

    def test_only_a_security_keys_pages_name_an_authenticator(self) -> None:
        """Every other page acts on the caller's own, so there is no id of another's to put in a
        URL. A key's pages find the caller's keys alone (test_security_keys.py)."""
        naming = {name for name, ids in _patterns(allauth.mfa.urls.urlpatterns) if ids}

        assert naming == {"mfa_remove_webauthn", "mfa_edit_webauthn"}

    def test_the_strangers_pages_show_its_own_and_nothing_of_the_owners(self) -> None:
        for name in ("settings", "mfa_view_recovery_codes", "mfa_download_recovery_codes"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                body = response.content.decode()

                assert response.status_code == 200
                assert not any(code in body for code in self.owner_codes)
                assert self.owner_secret not in body

        assert self.stranger_codes[0] in self.client.get(reverse("mfa_view_recovery_codes")).content.decode()

    def test_the_stranger_changes_nothing_of_the_owners(self) -> None:
        """Generating codes and removing the app act on the stranger's own."""
        before = list(Authenticator.objects.filter(user=self.owner).values())

        self.client.post(reverse("mfa_generate_recovery_codes"))
        self.client.post(reverse("mfa_deactivate_totp"))

        assert not Authenticator.objects.filter(user=self.stranger).exists()
        assert list(Authenticator.objects.filter(user=self.owner).values()) == before

    def test_the_owners_codes_do_not_complete_the_strangers_login(self) -> None:
        self.client.post(reverse("account_logout"))
        self.client.post(reverse("account_login"), {"login": "stranger@example.com", "password": PASSWORD})

        for code in (_code(self.owner_secret), self.owner_codes[0]):
            with self.subTest(code=code):
                assert self.client.post(reverse("mfa_authenticate"), {"code": code}).status_code == 200

        assert self.client.get(reverse("settings")).status_code == 302


# Every page that changes the authenticator app or shows the recovery codes, by how it is asked for.
GUARDED_PAGES = (
    ("get", "mfa_view_recovery_codes"),
    ("get", "mfa_download_recovery_codes"),
    ("get", "mfa_replace_totp"),
    ("post", "mfa_generate_recovery_codes"),
    ("post", "mfa_deactivate_totp"),
)
# allauth's own among them, which ask for a code given again even right after one given at login.
ALLAUTHS_PAGES = tuple(page for page in GUARDED_PAGES if page[1] != "mfa_replace_totp")


@override_settings(MFA_TOTP_TOLERANCE=1)
class FreshCodeTests(TwoFactorTestCase):
    """For an account with the app, removing or replacing it and showing or making recovery codes
    take a code from the current app or one of the current recovery codes given in the last five
    minutes, never the password. Logged in with the app's code, so a recovery code is what is given
    again: the app's code is not taken twice in its period."""

    def setUp(self) -> None:
        super().setUp()
        self._log_in()
        self._second_factor(_code(self.secret))

    def _assert_asked_for_a_code(self, pages: tuple[tuple[str, str], ...] = GUARDED_PAGES) -> None:
        """Every one of these pages sends to the page asking for a code, and nothing changes."""
        before = list(Authenticator.objects.filter(user=self.user).values())

        for method, name in pages:
            with self.subTest(name=name):
                response = getattr(self.client, method)(reverse(name))

                assert response.status_code == 302
                assert response["Location"].startswith(reverse("mfa_reauthenticate"))

        assert list(Authenticator.objects.filter(user=self.user).values()) == before

    def test_a_code_given_at_login_opens_replace_alone(self) -> None:
        """So a lost phone can be replaced with the last recovery code; allauth's own pages ask
        for one again all the same."""
        self._assert_asked_for_a_code(ALLAUTHS_PAGES)

        assert self.client.get(reverse("mfa_replace_totp")).status_code == 200

    def test_the_password_given_again_is_not_taken(self) -> None:
        """allauth's page asking for the password sends to the one asking for a code, having
        recorded nothing."""
        response = self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        assert response["Location"].startswith(reverse("mfa_reauthenticate"))
        self._assert_asked_for_a_code(ALLAUTHS_PAGES)

    def test_a_code_from_an_app_or_codes_replaced_since_does_not_count(self) -> None:
        """Replaced from another session: what this session gave proves nothing about them."""
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

        Authenticator.objects.filter(user=self.user).delete()
        self.secret, self.recovery_codes = _set_up(self.user)

        self._assert_asked_for_a_code()

    def test_a_password_given_before_the_app_was_set_up_does_not_count(self) -> None:
        """Given again a moment ago, which allauth would count for five minutes, and the app set
        up since, as from another session."""
        self.client.logout()
        Authenticator.objects.filter(user=self.user).delete()
        self._log_in()
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})
        self.secret, self.recovery_codes = _set_up(self.user)

        self._assert_asked_for_a_code()

    def test_a_code_given_more_than_five_minutes_ago_is_asked_for_again(self) -> None:
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})
        session = self.client.session
        records = session[AUTHENTICATION_METHODS_SESSION_KEY]
        for record in records:
            record["at"] -= 301
        session[AUTHENTICATION_METHODS_SESSION_KEY] = records
        session.save()

        self._assert_asked_for_a_code()

    def test_a_recovery_code_given_again_opens_each_page(self) -> None:
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

        for name in ("mfa_view_recovery_codes", "mfa_download_recovery_codes", "mfa_replace_totp"):
            with self.subTest(name=name):
                assert self.client.get(reverse(name)).status_code == 200

        self.client.post(reverse("mfa_deactivate_totp"))

        assert not Authenticator.objects.filter(user=self.user).exists()

    def test_a_removal_asked_for_a_code_goes_through_once_it_is_given(self) -> None:
        """As from Settings' dialog: the post is held while the code is asked for, and resumed."""
        asked = self.client.post(reverse("mfa_deactivate_totp"))

        response = self.client.post(asked["Location"], {"code": self.recovery_codes[0]}, follow=True)

        assert response.redirect_chain[-1][0] == reverse("settings")
        assert not Authenticator.objects.filter(user=self.user).exists()

    def test_a_code_from_the_app_given_again_opens_them_too(self) -> None:
        """The next period's, as the app shows a new code every 30 seconds."""
        next_code = format_hotp_value(hotp_value(self.secret, int(time.time()) // 30 + 1))
        self.client.post(reverse("mfa_reauthenticate"), {"code": next_code})

        assert self.client.get(reverse("mfa_view_recovery_codes")).status_code == 200

    def test_the_page_asking_for_a_code_offers_no_password(self) -> None:
        body = self.client.get(reverse("mfa_reauthenticate")).content.decode()

        assert 'name="code"' in body
        assert reverse("account_reauthenticate") not in body


@override_settings(MFA_TOTP_TOLERANCE=1)
class ReplaceTests(TwoFactorTestCase):
    """Putting a new app in place of the one set up, as for a lost phone: logged in with a recovery
    code, which is all it takes."""

    def setUp(self) -> None:
        super().setUp()
        self._log_in()
        self._second_factor(self.recovery_codes[0])

    def _replace(self):  # noqa: ANN202
        """Open the page and give a code from the new app: its secret, and the answer."""
        self.client.get(reverse("mfa_replace_totp"))
        secret = _pending(self.client)

        return secret, self.client.post(reverse("mfa_replace_totp"), {"code": _code(secret)})

    def test_the_page_is_the_setup_page_replacing(self) -> None:
        body = self.client.get(reverse("mfa_replace_totp")).content.decode()

        assert "<title>Replace authenticator app - Work Another Day</title>" in body
        assert f'action="{reverse("mfa_replace_totp")}"' in body
        assert "<svg" in body
        assert ">Replace</button>" in body

    def test_the_new_app_logs_in_and_the_old_one_does_not(self) -> None:
        """The recovery codes stay as they were, the one given still used."""
        codes_before = Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)

        secret, response = self._replace()

        self.assertRedirects(response, reverse("settings"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("settings")), "Authenticator app replaced.")
        codes_after = Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)
        assert (codes_after.pk, len(codes_after.wrap().get_unused_codes())) == (codes_before.pk, 9)

        self.client.logout()
        self._log_in()
        assert self._second_factor(_code(self.secret)).status_code == 200
        self._second_factor(_code(secret))
        assert self._logged_in()

    def test_logged_in_with_the_last_recovery_code_it_is_replaced_all_the_same(self) -> None:
        """No code is left to give again, so the one given at login counts."""
        self.client.logout()
        codes = RecoveryCodes(Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES))
        for code in self.recovery_codes[1:-1]:
            assert codes.validate_code(code)
        self._log_in()
        self._second_factor(self.recovery_codes[-1])

        _, response = self._replace()

        self.assertRedirects(response, reverse("settings"), fetch_redirect_response=False)
        assert (
            not Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)
            .wrap()
            .get_unused_codes()
        )

    def test_the_account_holder_is_emailed(self) -> None:
        self._replace()

        sent = next(message for message in mail.outbox if message.subject == "Authenticator app replaced")
        assert sent.to == [EMAIL]
        assert sent.body.startswith("The authenticator app for your Work Another Day account was replaced on ")
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert addresses_of(html_of(sent)) == [reset, reset]

    def test_a_wrong_code_replaces_nothing(self) -> None:
        before = list(Authenticator.objects.filter(user=self.user).values())
        self.client.get(reverse("mfa_replace_totp"))

        response = self.client.post(reverse("mfa_replace_totp"), {"code": "000000"})

        self.assertContains(response, "Wrong code.")
        assert list(Authenticator.objects.filter(user=self.user).values()) == before
        assert not mail.outbox

    def test_an_account_without_the_app_is_sent_to_set_one_up(self) -> None:
        Authenticator.objects.filter(user=self.user).delete()

        self.assertRedirects(
            self.client.get(reverse("mfa_replace_totp")), reverse("mfa_activate_totp"), fetch_redirect_response=False
        )

    def test_the_session_keeps_admin_access_with_the_new_app(self) -> None:
        """The new app's code counts as given in the session (`accounts.has_admin_access`)."""
        User.objects.filter(pk=self.user.pk).update(is_staff=True)

        self._replace()

        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")


@override_settings(MFA_TOTP_TOLERANCE=1)
class StaffKeepsAppTests(TwoFactorTestCase):
    """A staff account cannot remove its app in Settings, and can replace it."""

    def setUp(self) -> None:
        super().setUp()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self._log_in()
        self._second_factor(_code(self.secret))
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

    def test_settings_greys_remove_saying_why_and_offers_replace(self) -> None:
        body = self.client.get(reverse("settings")).content.decode()

        assert (
            '<button type="button" class="btn btn-danger" disabled>Remove</button>'
            '<span class="reason">Required for staff accounts.</span>'
        ) in body
        assert f'href="{reverse("mfa_replace_totp")}" class="btn btn-secondary">Replace</a>' in body
        assert 'data-opens="remove-app-dialog"' not in body
        assert reverse("mfa_deactivate_totp") not in body

    def test_a_removal_posted_all_the_same_is_refused(self) -> None:
        response = self.client.post(reverse("mfa_deactivate_totp"))

        self.assertContains(response, "Not removed: staff accounts need two-factor authentication.")
        assert Authenticator.objects.filter(user=self.user, type=Authenticator.Type.TOTP).exists()

    def test_once_staff_is_taken_away_the_app_can_go(self) -> None:
        User.objects.filter(pk=self.user.pk).update(is_staff=False)

        assert 'data-opens="remove-app-dialog"' in self.client.get(reverse("settings")).content.decode()
        self.client.post(reverse("mfa_deactivate_totp"))

        assert not Authenticator.objects.filter(user=self.user).exists()
