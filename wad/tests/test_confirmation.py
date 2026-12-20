"""What a session somebody else has come by cannot be turned into: access that outlives it, or the
account deleted, without the password or the second factor (`accounts.confirmation_required`). And
what a password reset ends of the access already made."""

from __future__ import annotations

import json
import re
import time
from unittest import mock

from allauth.account.forms import default_token_generator
from allauth.account.models import EmailAddress
from allauth.account.utils import user_pk_to_url_str
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client, TestCase
from django.urls import reverse

from wad import keys, throttle
from wad.accounts import TOO_MANY_CODES
from wad.models import ApiToken, CalendarToken, WrongCodes, generate_api_token, generate_calendar_token, hash_token
from wad.tests.factories import confirm_who_is_there, log_in
from wad.tests.test_security_keys import ANSWER, _add_key, _touched

PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "another correct horse battery staple"

TOKEN = {"name": "Claude", "can_write": "1"}


class ConfirmationTestCase(TestCase):
    """An account whose session gave nothing lately, as one stolen."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email=self.user.email, primary=True, verified=True)
        log_in(self.client, self.user, keys.create(self.user, PASSWORD))

    def _password(self, asked, password: str = PASSWORD):  # noqa: ANN001, ANN202
        return self.client.post(asked["Location"], {"password": password})


class AskedAgainTests(ConfirmationTestCase):
    def test_each_asks_for_the_password_and_does_nothing_before(self) -> None:
        for name, sent in (
            ("api_token_create", TOKEN),
            ("create_calendar_token", {}),
            ("reset_calendar_token", {}),
            ("account_delete", {"email": self.user.email}),
        ):
            with self.subTest(name=name):
                response = self.client.post(reverse(name), sent)

                assert response["Location"].startswith(reverse("account_reauthenticate"))

        assert not ApiToken.objects.exists()
        assert not CalendarToken.objects.exists()
        assert User.objects.filter(pk=self.user.pk).exists()

    def test_a_token_is_made_as_asked_once_the_password_is_given_and_shown_once(self) -> None:
        response = self._password(self.client.post(reverse("api_token_create"), TOKEN))

        shown = re.search(r'data-copies="(wad_\w+)"', response.content.decode())
        assert shown is not None
        made = ApiToken.objects.get()
        assert (made.name, made.can_write, made.token_hash) == ("Claude", True, hash_token(shown.group(1)))
        assert "no-store" in response["Cache-Control"]
        self.assertNotContains(self.client.get(reverse("settings")), shown.group(1))
        assert shown.group(1) not in json.dumps([each.get_decoded() for each in Session.objects.all()])

    def test_a_wrong_password_makes_nothing(self) -> None:
        self._password(self.client.post(reverse("api_token_create"), TOKEN), "wrong")

        assert not ApiToken.objects.exists()

    def test_the_account_is_deleted_once_the_password_is_given(self) -> None:
        response = self._password(self.client.post(reverse("account_delete"), {"email": self.user.email}))

        self.assertRedirects(response, reverse("account_login"))
        assert not User.objects.exists()
        assert not Session.objects.filter(session_key=self.client.session.session_key).exists()

    def test_a_login_counts_for_five_minutes(self) -> None:
        self.client.logout()
        self.client.post(reverse("account_login"), {"login": self.user.email, "password": PASSWORD})

        assert self.client.post(reverse("api_token_create"), TOKEN).status_code == 200

        with mock.patch("time.time", return_value=time.time() + 301):
            assert self.client.post(reverse("api_token_create"), TOKEN).status_code == 302

    def test_what_waits_in_the_session_holds_no_cookie_and_no_address(self) -> None:
        """Which together would be all it takes to log in and open the KSeF tokens."""
        for name in ("api_token_create", "mfa_activate_totp"):
            with self.subTest(name=name):
                self.client.post(
                    reverse(name),
                    TOKEN,
                    REMOTE_ADDR="203.0.113.9",
                    headers={"Fly-Client-IP": "203.0.113.9", "X-Forwarded-For": "203.0.113.9"},
                )

                kept = json.dumps(dict(self.client.session.items()))
                assert "Claude" in kept
                assert self.client.cookies["sessionid"].value not in kept
                assert self.client.cookies[keys.COOKIE_NAME].value not in kept
                assert "203.0.113.9" not in kept

    def test_a_form_sent_by_htmx_is_led_to_the_password_too(self) -> None:
        response = self.client.post(reverse("api_token_create"), TOKEN, headers={"HX-Request": "true"})

        assert response["HX-Redirect"].startswith(reverse("account_reauthenticate"))

    def test_the_address_shown_after_waiting_is_the_sites_own(self) -> None:
        """Behind a proxy that ends HTTPS, which a header says."""
        secure = {"Host": "testserver", "X-Forwarded-Proto": "https"}
        asked = self.client.post(reverse("create_calendar_token"), headers=secure)

        response = self.client.post(asked["Location"], {"password": PASSWORD}, headers=secure)

        self.assertContains(response, "https://testserver/calendar/")


class SecondFactorTests(ConfirmationTestCase):
    def setUp(self) -> None:
        super().setUp()
        TOTP.activate(self.user, generate_totp_secret())
        self.code = RecoveryCodes.activate(self.user).get_unused_codes()[0]

    def test_it_is_asked_for_and_the_password_never_counts(self) -> None:
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        asked = self.client.post(reverse("api_token_create"), TOKEN)

        assert asked["Location"].startswith(reverse("mfa_reauthenticate"))
        self.assertContains(self.client.post(asked["Location"], {"code": self.code}), "created-token-dialog")
        assert ApiToken.objects.count() == 1

    def test_the_account_is_deleted_once_it_is_given(self) -> None:
        asked = self.client.post(reverse("account_delete"), {"email": self.user.email})
        self.client.post(asked["Location"], {"code": "wrong"})
        assert User.objects.exists()
        assert WrongCodes.objects.get().count == 1

        self.assertRedirects(self.client.post(asked["Location"], {"code": self.code}), reverse("account_login"))
        assert not User.objects.exists()

    def test_past_the_days_wrong_codes_no_code_confirms(self) -> None:
        for _ in range(throttle.WRONG_CODES_PER_DAY):
            throttle.count_wrong_code(self.user)

        asked = self.client.post(reverse("api_token_create"), TOKEN)

        self.assertContains(self.client.post(asked["Location"], {"code": self.code}), TOO_MANY_CODES)
        assert not ApiToken.objects.exists()

    def test_an_account_with_a_key_alone_touches_it(self) -> None:
        Authenticator.objects.all().delete()
        key = _add_key(self.user)

        asked = self.client.post(reverse("api_token_create"), TOKEN)

        assert asked["Location"].startswith(reverse("mfa_reauthenticate_webauthn"))
        with _touched(key):
            self.assertContains(self.client.post(asked["Location"], ANSWER), "created-token-dialog")
        assert ApiToken.objects.get().name == "Claude"

    def test_a_password_given_before_it_was_set_up_does_not_count(self) -> None:
        Authenticator.objects.all().delete()
        confirm_who_is_there(self.client, self.user)
        TOTP.activate(self.user, generate_totp_secret())

        assert self.client.post(reverse("api_token_create"), TOKEN).status_code == 302


class NewPasswordTests(ConfirmationTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.api_token = generate_api_token()
        self.calendar_token = generate_calendar_token()
        self._keep(self.user, self.api_token, self.calendar_token)

    @staticmethod
    def _keep(user: User, api_token: str, calendar_token: str) -> None:
        ApiToken.objects.create(user=user, name="Claude", token_hash=hash_token(api_token), can_write=True)
        CalendarToken.objects.create(user=user, token_hash=hash_token(calendar_token))

    @staticmethod
    def _answers(api_token: str, calendar_token: str) -> tuple[int, int]:
        """What /mcp and the calendar's address answer somebody holding no session."""
        visitor = Client()
        mcp = visitor.post(
            reverse("mcp"),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {api_token}",
        )

        return mcp.status_code, visitor.get(reverse("calendar_feed", kwargs={"token": calendar_token})).status_code

    def test_a_reset_ends_the_accounts_access_and_nobody_elses(self) -> None:
        other = User.objects.create_user(username="other", email="other@example.com", password=PASSWORD)
        others = generate_api_token(), generate_calendar_token()
        self._keep(other, *others)
        for account in (self.user, other):
            throttle.count_wrong_code(account)
        self.user.refresh_from_db()
        link = reverse(
            "account_reset_password_from_key",
            kwargs={"uidb36": user_pk_to_url_str(self.user), "key": default_token_generator.make_token(self.user)},
        )
        visitor = Client()

        visitor.post(visitor.get(link)["Location"], {"password1": NEW_PASSWORD})

        assert User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD)
        assert self._answers(self.api_token, self.calendar_token) == (401, 404)
        assert self._answers(*others) == (200, 200)
        assert self.client.get(reverse("settings")).status_code == 302
        # A reset lets its holder back in too, where somebody else used up the day's wrong codes.
        assert dict(WrongCodes.objects.values_list("user", "count")) == {self.user.pk: 0, other.pk: 1}

    def test_a_change_in_settings_keeps_them(self) -> None:
        self.client.post(reverse("account_change_password"), {"oldpassword": PASSWORD, "password1": NEW_PASSWORD})

        assert User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD)
        assert self._answers(self.api_token, self.calendar_token) == (200, 200)
