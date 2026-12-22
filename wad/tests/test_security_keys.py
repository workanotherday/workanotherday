"""Security keys as a second factor, beside or in place of the authenticator app.

A key is added, touched at login and touched again before two-factor authentication changes,
through allauth's WebAuthn pages. What the browser and the key do is out of reach here, so the
check of what a key answered (allauth's `complete_registration` and `complete_authentication`) is
stood in for: touched, it answers as the key named; refused, it raises what allauth raises. A key
is stored as allauth stores one, from a "none" attestation of a new P-256 key built with fido2, so
the pages that ask a browser for the account's keys read real ones.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from allauth.account.authentication import AUTHENTICATION_METHODS_SESSION_KEY
from allauth.mfa.adapter import get_adapter as get_mfa_adapter
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from allauth.mfa.webauthn.internal.auth import WebAuthn
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import NoReverseMatch, reverse
from fido2.cose import ES256
from fido2.webauthn import (
    Aaguid,
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorAttestationResponse,
    AuthenticatorData,
    CollectedClientData,
    RegistrationResponse,
)

from wad import accounts, feedback, keys, throttle
from wad.tests.emails import addresses_of, html_of
from wad.tests.pages import refused
from wad.tests.test_keys import EMAIL, PASSWORD, _halves_open, _owner
from wad.tests.test_two_factor import _code, _pending, _set_up
from wad.views import SECOND_FACTOR_NEEDED

if TYPE_CHECKING:
    from collections.abc import Generator

AUTH = "allauth.mfa.webauthn.internal.auth"
# What the page's script posts once a key answers. Its contents are allauth's to check, which the
# tests stand in for, so any will do.
ANSWER = {"credential": json.dumps({"id": "answer"})}


def _credential() -> dict:
    """What a new key answers when it is added, as allauth stores it: a "none" attestation, which
    carries no signature, of a fresh P-256 key under a random id."""
    credential_id = secrets.token_bytes(16)
    public_key = ES256.from_cryptography_key(ec.generate_private_key(ec.SECP256R1()).public_key())
    flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.AT
    auth_data = AuthenticatorData.create(
        hashlib.sha256(b"testserver").digest(),
        flags,
        0,
        AttestedCredentialData.create(Aaguid.NONE, credential_id, public_key),
    )
    response = AuthenticatorAttestationResponse(
        client_data=CollectedClientData.create("webauthn.create", b"challenge", "http://testserver"),
        attestation_object=AttestationObject.create("none", auth_data, {}),
    )

    return json.loads(json.dumps(dict(RegistrationResponse(raw_id=credential_id, response=response))))


def _add_key(user: User, name: str = "YubiKey") -> Authenticator:
    """Give the account a security key, as adding one does, and recovery codes if it has none."""
    key = WebAuthn.add(user, name, _credential()).instance
    if not Authenticator.objects.filter(user=user, type=Authenticator.Type.RECOVERY_CODES).exists():
        RecoveryCodes.activate(user)

    return key


def _add_through_page(client: Client, name: str = "YubiKey 5C"):  # noqa: ANN202
    """Open the page adding a key and send what a new key answers, which allauth's check takes."""
    client.get(reverse("mfa_add_webauthn"))
    with mock.patch(f"{AUTH}.complete_registration"):
        return client.post(reverse("mfa_add_webauthn"), {"name": name, "credential": json.dumps(_credential())})


def _add_app(user: User) -> str:
    """Give the account an authenticator app beside its keys, whose recovery codes it keeps: its secret."""
    secret = generate_totp_secret()
    TOTP.activate(user, secret)

    return secret


@contextlib.contextmanager
def _touched(key: Authenticator) -> Generator[None]:
    """The browser asked for a key, and this one answered."""
    with (
        mock.patch(f"{AUTH}.parse_authentication_response"),
        mock.patch(f"{AUTH}.complete_authentication", return_value=key),
    ):
        yield


@contextlib.contextmanager
def _refused() -> Generator[None]:
    """The browser asked for a key, and what answered is not one of the account's."""
    error = get_mfa_adapter().validation_error("incorrect_code")
    with (
        mock.patch(f"{AUTH}.parse_authentication_response"),
        mock.patch(f"{AUTH}.complete_authentication", side_effect=error),
    ):
        yield


class KeyTestCase(TestCase):
    def setUp(self) -> None:
        self.user = _owner()
        self.data_key = keys.create(self.user, PASSWORD)
        self.key = _add_key(self.user)
        self.recovery_codes = RecoveryCodes(
            Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)
        ).get_unused_codes()

    def _log_in(self):  # noqa: ANN202
        return self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

    def _touch_at_login(self, key: Authenticator | None = None):  # noqa: ANN202
        with _touched(key or self.key):
            return self.client.post(reverse("mfa_authenticate"), ANSWER)

    def _touch_again(self, key: Authenticator | None = None, *, next_url: str = ""):  # noqa: ANN202
        url = reverse("mfa_reauthenticate_webauthn") + (f"?next={next_url}" if next_url else "")
        with _touched(key or self.key):
            return self.client.post(url, ANSWER)

    def _logged_in(self) -> bool:
        return self.client.get(reverse("settings")).status_code == 200

    def _logged_in_with_key(self) -> None:
        self._log_in()
        assert self._touch_at_login().status_code == 302


class LoginTests(KeyTestCase):
    """An account with keys and no authenticator app."""

    def test_the_password_alone_does_not_log_in(self) -> None:
        self.assertRedirects(self._log_in(), reverse("mfa_authenticate"), fetch_redirect_response=False)
        assert not self._logged_in()

    def test_the_page_offers_the_key_first_and_a_recovery_code_under_it(self) -> None:
        """allauth's scripts load from this origin, deferred; the blocks they read are data."""
        self._log_in()

        body = self.client.get(reverse("mfa_authenticate")).content.decode()

        assert "<title>Security key - Work Another Day</title>" in body
        assert '<button type="button" id="use-security-key" class="btn btn-primary mt-5 w-full">' in body
        assert body.index("use-security-key") < body.index('name="code"')
        assert '<label for="id_code">Recovery code</label>' in body
        assert "Lost your phone?" not in body
        assert '<script id="js_data" type="application/json">' in body
        assert 'data-allauth-onload="allauth.webauthn.forms.authenticateForm" type="application/json"' in body
        for script in ("mfa/js/webauthn-json", "mfa/js/webauthn.", "account/js/onload."):
            assert f'<script src="/static/{script}' in body

    def test_the_key_completes_the_login_and_puts_the_data_key_in_place(self) -> None:
        self._log_in()

        response = self._touch_at_login()

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        kept = self.client.session[keys.SESSION_FIELD]
        assert _halves_open(kept, response.cookies[keys.COOKIE_NAME].value, self.user) == self.data_key

    def test_the_key_is_recorded_as_the_second_factor_by_its_id(self) -> None:
        """allauth records a key as it records a code, "mfa" with the authenticator's id, which is
        what `accounts._factors_given` reads."""
        self._logged_in_with_key()

        records = self.client.session[AUTHENTICATION_METHODS_SESSION_KEY]

        assert [(r["method"], r.get("id"), r.get("type")) for r in records][-1] == ("mfa", self.key.pk, "webauthn")
        assert "passwordless" not in records[-1]

    def test_a_key_not_the_accounts_is_refused(self) -> None:
        self._log_in()

        with _refused():
            response = self.client.post(reverse("mfa_authenticate"), ANSWER)

        self.assertContains(response, "Security key not recognised.")
        assert keys.SESSION_FIELD not in self.client.session
        assert not self._logged_in()

    def test_a_recovery_code_stands_in_for_the_key(self) -> None:
        self._log_in()

        response = self.client.post(reverse("mfa_authenticate"), {"code": self.recovery_codes[0]})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    def test_the_key_still_logs_in_past_the_days_wrong_codes(self) -> None:
        """So someone who has the password cannot lock out an account with a key."""
        for _ in range(throttle.WRONG_CODES_PER_DAY):
            throttle.count_wrong_code(self.user)
        self._log_in()
        refusal = self.client.post(reverse("mfa_authenticate"), {"code": self.recovery_codes[0]})
        self.assertContains(refusal, accounts.TOO_MANY_CODES)

        self._touch_at_login()

        assert self._logged_in()

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_with_the_app_too_the_code_comes_first_and_the_key_under_it(self) -> None:
        secret = _add_app(self.user)
        self._log_in()

        body = self.client.get(reverse("mfa_authenticate")).content.decode()

        assert "<title>Two-factor code - Work Another Day</title>" in body
        assert '<label for="id_code">Code from your authenticator app</label>' in body
        assert '<button type="button" id="use-security-key" class="btn btn-secondary mt-4 w-full">' in body
        assert body.index('name="code"') < body.index("use-security-key")
        assert self.client.post(reverse("mfa_authenticate"), {"code": _code(secret)}).status_code == 302

    def test_with_the_app_alone_no_key_is_offered(self) -> None:
        Authenticator.objects.filter(user=self.user).delete()
        _set_up(self.user)
        self._log_in()

        body = self.client.get(reverse("mfa_authenticate")).content.decode()

        assert "use-security-key" not in body
        assert "webauthn" not in body

    def test_no_login_without_the_password(self) -> None:
        """Passkey login is off: a key is a second factor only."""
        with pytest.raises(NoReverseMatch):
            reverse("mfa_login_webauthn")


class LostKeyTests(KeyTestCase):
    """The only key lost, and the login made with the last recovery code: no key or code is left
    to give again, so the one given at login counts for adding a key, as it does for replacing the
    app, and the new key then counts for the rest."""

    def setUp(self) -> None:
        super().setUp()
        codes = RecoveryCodes(Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES))
        for code in self.recovery_codes[:-1]:
            assert codes.validate_code(code)
        self._log_in()
        assert self.client.post(reverse("mfa_authenticate"), {"code": self.recovery_codes[-1]}).status_code == 302

    def test_a_new_key_is_added_and_the_lost_one_removed(self) -> None:
        response = _add_through_page(self.client, "Spare")

        self.assertRedirects(response, reverse("mfa_index"), fetch_redirect_response=False)
        spare = Authenticator.objects.get(user=self.user, type=Authenticator.Type.WEBAUTHN, data__name="Spare")
        self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))
        assert list(Authenticator.objects.filter(user=self.user, type=Authenticator.Type.WEBAUTHN)) == [spare]

        assert self.client.post(reverse("mfa_generate_recovery_codes")).status_code == 302
        codes = Authenticator.objects.get(user=self.user, type=Authenticator.Type.RECOVERY_CODES)
        assert len(codes.wrap().get_unused_codes()) == len(self.recovery_codes)


class FreshKeyTests(KeyTestCase):
    """For an account with keys and no app, every page changing two-factor authentication or
    showing the codes takes a key, or a recovery code, given in the last five minutes, never the
    password. Logged in with the key, which counts for no page of allauth's own."""

    # Each such page, by how it is asked for.
    PAGES = (
        ("get", "mfa_activate_totp", {}),
        ("get", "mfa_add_webauthn", {}),
        ("get", "mfa_view_recovery_codes", {}),
        ("get", "mfa_edit_webauthn", {"pk": "key"}),
        ("post", "mfa_remove_webauthn", {"pk": "key"}),
        ("post", "mfa_generate_recovery_codes", {}),
    )

    def setUp(self) -> None:
        super().setUp()
        self._logged_in_with_key()
        # Logged in long enough ago that the key given at login no longer counts.
        session = self.client.session
        records = session[AUTHENTICATION_METHODS_SESSION_KEY]
        for record in records:
            record["at"] -= 301
        session[AUTHENTICATION_METHODS_SESSION_KEY] = records
        session.save()

    def _url(self, name: str, kwargs: dict) -> str:
        return reverse(name, kwargs=dict.fromkeys(kwargs, self.key.pk))

    def _assert_asked_for_the_key(self) -> None:
        before = list(Authenticator.objects.filter(user=self.user).values())

        for method, name, kwargs in self.PAGES:
            with self.subTest(name=name):
                response = getattr(self.client, method)(self._url(name, kwargs))

                assert response.status_code == 302
                assert response["Location"].startswith(reverse("mfa_reauthenticate_webauthn"))

        assert list(Authenticator.objects.filter(user=self.user).values()) == before

    def test_each_page_asks_for_the_key(self) -> None:
        self._assert_asked_for_the_key()

    def test_without_recovery_codes_the_key_alone_is_asked_for(self) -> None:
        """Codes deleted by hand: allauth then offers no page asking for a code."""
        Authenticator.objects.filter(user=self.user, type=Authenticator.Type.RECOVERY_CODES).delete()

        self._assert_asked_for_the_key()
        assert (
            reverse("mfa_reauthenticate")
            not in self.client.get(reverse("mfa_reauthenticate_webauthn")).content.decode()
        )

    def test_the_password_given_again_is_not_taken(self) -> None:
        response = self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        assert response["Location"].startswith(reverse("mfa_reauthenticate_webauthn"))
        self._assert_asked_for_the_key()

    def test_the_page_asking_for_the_key_offers_a_recovery_code_and_no_password(self) -> None:
        response = self.client.get(reverse("mfa_reauthenticate_webauthn"))
        body = response.content.decode()

        assert response.status_code == 200
        assert "<title>Confirm with your security key - Work Another Day</title>" in body
        assert '<button type="button" id="use-security-key" class="btn btn-primary">Use security key</button>' in body
        assert f'href="{reverse("mfa_reauthenticate")}' in body
        assert ">Use recovery code</a>" in body
        assert reverse("account_reauthenticate") not in body

    def test_the_page_asking_for_a_code_offers_the_key(self) -> None:
        body = self.client.get(reverse("mfa_reauthenticate")).content.decode()

        assert '<label for="id_code">Recovery code</label>' in body
        assert f'href="{reverse("mfa_reauthenticate_webauthn")}' in body
        assert ">Use security key</a>" in body

    def test_the_key_given_again_opens_each_page(self) -> None:
        self._touch_again()

        for name in ("mfa_activate_totp", "mfa_add_webauthn", "mfa_view_recovery_codes"):
            with self.subTest(name=name):
                assert self.client.get(reverse(name)).status_code == 200
        assert self.client.get(reverse("mfa_edit_webauthn", kwargs={"pk": self.key.pk})).status_code == 200

    def test_a_recovery_code_given_again_opens_them_too(self) -> None:
        self.client.post(reverse("mfa_reauthenticate"), {"code": self.recovery_codes[0]})

        assert self.client.get(reverse("mfa_add_webauthn")).status_code == 200

    def test_a_removal_asked_for_the_key_goes_through_once_it_is_given(self) -> None:
        """As from Settings' dialog: the post is held while the key is asked for, and resumed."""
        asked = self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))

        with _touched(self.key):
            response = self.client.post(asked["Location"], ANSWER, follow=True)

        assert response.redirect_chain[-1][0] == reverse("settings")
        assert not Authenticator.objects.filter(user=self.user).exists()

    def test_a_key_refused_is_said_on_the_page_to_try_again(self) -> None:
        """allauth's own page would send to its login page, which goes on to the dashboard."""
        with _refused():
            response = self.client.post(reverse("mfa_reauthenticate_webauthn"), ANSWER)

        assert response.status_code == 200
        self.assertContains(response, "Security key not recognised.")
        self.assertContains(response, 'id="use-security-key"')
        self._assert_asked_for_the_key()

    def test_a_key_since_removed_does_not_count(self) -> None:
        """Given in this session, then removed from another: it proves nothing about the keys there now."""
        self._touch_again()
        other = _add_key(self.user, "Backup")
        self.key.delete()
        self.key = other

        self._assert_asked_for_the_key()


class AddTests(KeyTestCase):
    """Adding a key from Settings, through allauth's page in the application's style."""

    def setUp(self) -> None:
        super().setUp()
        Authenticator.objects.filter(user=self.user).delete()
        self._log_in()

    def test_settings_offers_to_add_one(self) -> None:
        body = self.client.get(reverse("settings")).content.decode()

        assert "Security keys" in body
        assert "None added." in body
        assert f'<a href="{reverse("mfa_add_webauthn")}" class="btn btn-secondary">Add key</a>' in body

    def test_adding_the_first_asks_for_the_password_first(self) -> None:
        """allauth's own rule, as for setting up the app."""
        response = self.client.get(reverse("mfa_add_webauthn"))

        assert response["Location"].startswith(reverse("account_reauthenticate"))

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_with_the_app_adding_one_asks_for_a_code_not_the_password(self) -> None:
        secret, _ = _set_up(self.user)
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        response = self.client.get(reverse("mfa_add_webauthn"))

        assert response["Location"].startswith(reverse("mfa_reauthenticate"))
        self.client.post(reverse("mfa_reauthenticate"), {"code": _code(secret)})
        assert self.client.get(reverse("mfa_add_webauthn")).status_code == 200

    def test_the_page_names_the_key_and_asks_for_it_lightly(self) -> None:
        """Offered a name, and asking the key for a touch alone (MFA_WEBAUTHN_USER_VERIFICATION),
        as for a second factor: no PIN, nothing kept on the key."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        response = self.client.get(reverse("mfa_add_webauthn"))
        body = response.content.decode()
        selection = response.context["js_data"]["creation_options"]["publicKey"]["authenticatorSelection"]

        assert "<title>Add security key - Work Another Day</title>" in body
        assert 'value="Security key"' in body
        assert '<button type="button" id="add-security-key" class="btn btn-primary">Add</button>' in body
        assert 'data-allauth-onload="allauth.webauthn.forms.addForm" type="application/json"' in body
        assert selection["userVerification"] == "discouraged"
        assert selection["residentKey"] == "discouraged"

    def test_the_account_holder_is_emailed(self) -> None:
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        _add_through_page(self.client)

        sent = next(message for message in mail.outbox if message.subject == "Security key added")
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert sent.to == [EMAIL]
        assert sent.body.startswith("A security key was added to your Work Another Day account on ")
        assert addresses_of(html_of(sent)) == [reset, reset]

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_the_email_about_the_first_says_who_to_write_to(self) -> None:
        """It turned two-factor authentication on, which a new password does not log in past. A second
        key changes nothing for whoever has the first."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        _add_through_page(self.client)

        (sent,) = [message for message in mail.outbox if message.subject == "Security key added"]
        assert sent.body.endswith("If you still can't log in, write to help@example.com.")

        mail.outbox.clear()
        self._touch_again(Authenticator.objects.get(type=Authenticator.Type.WEBAUTHN))
        _add_through_page(self.client)

        (sent,) = [message for message in mail.outbox if message.subject == "Security key added"]
        assert "help@example.com" not in sent.body

    def test_a_second_is_offered_the_next_name(self) -> None:
        key = _add_key(self.user, "Security key")
        self._touch_again(key)

        self.assertContains(self.client.get(reverse("mfa_add_webauthn")), 'value="Security key 2"')

    def test_a_name_freed_by_a_removal_is_offered_again_and_none_twice(self) -> None:
        """Security key removed, Security key 2 kept: the next is offered Security key, not a
        second Security key 2."""
        first = _add_key(self.user, "Security key")
        second = _add_key(self.user, "Security key 2")
        first.delete()
        self._touch_again(second)

        self.assertContains(self.client.get(reverse("mfa_add_webauthn")), 'value="Security key"')

    def test_the_page_says_when_the_browser_could_not_use_the_key(self) -> None:
        """Hidden until allauth's script reports it (static/js/security-key.js), which the page loads."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        body = self.client.get(reverse("mfa_add_webauthn")).content.decode()

        assert (
            '<p id="security-key-error" class="notice notice-error mt-6 max-w-md" role="alert" '
            'data-text="Not added. Try again." data-already-added="Key already added." hidden>'
            "Not added. Try again.</p>" in body
        )
        assert '<script src="/static/js/security-key.' in body

    def test_an_answer_that_does_not_hold_adds_nothing(self) -> None:
        """As from a page opened before another: allauth's check refuses it."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})
        self.client.get(reverse("mfa_add_webauthn"))
        error = get_mfa_adapter().validation_error("incorrect_code")

        with mock.patch(f"{AUTH}.complete_registration", side_effect=error):
            response = self.client.post(
                reverse("mfa_add_webauthn"), {"name": "YubiKey", "credential": json.dumps(_credential())}
            )

        self.assertContains(response, "Not added. Try again.")
        assert not Authenticator.objects.filter(user=self.user).exists()

    def test_sent_without_a_key_says_what_to_do(self) -> None:
        """As by Enter in the name, which sends the form before any key is asked for."""
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        response = self.client.post(reverse("mfa_add_webauthn"), {"name": "YubiKey"})

        self.assertContains(response, "Select Add, then touch your key.")
        assert not Authenticator.objects.filter(user=self.user).exists()


class SettingsTests(KeyTestCase):
    """Settings lists the keys, renames them and removes them."""

    def setUp(self) -> None:
        super().setUp()
        self._logged_in_with_key()
        self._touch_again()

    def test_each_key_is_listed_with_rename_and_remove_and_the_codes_with_it(self) -> None:
        body = self.client.get(reverse("settings")).content.decode()

        assert "YubiKey" in body
        assert "Added " in body
        assert (
            f'href="{reverse("mfa_edit_webauthn", kwargs={"pk": self.key.pk})}" class="btn btn-secondary">Rename</a>'
            in body
        )
        assert f'data-opens="remove-key-{self.key.pk}-dialog"' in body
        assert f'action="{reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk})}"' in body
        assert f"{len(self.recovery_codes)} of {len(self.recovery_codes)} left." in body
        assert "None added." not in body

    def test_removing_the_only_key_is_said_to_turn_it_off(self) -> None:
        body = self.client.get(reverse("settings")).content.decode()

        assert "Remove YubiKey?" in body
        assert "Logging in will take only your password. Your recovery codes are removed too." in body

    def test_removing_one_of_two_says_only_that_it_stops_working(self) -> None:
        _add_key(self.user, "Backup")

        body = self.client.get(reverse("settings")).content.decode()

        assert "The key will stop working." in body
        assert "Logging in will take only your password." not in body

    def test_renaming_goes_back_to_settings(self) -> None:
        url = reverse("mfa_edit_webauthn", kwargs={"pk": self.key.pk})
        self.assertContains(self.client.get(url), "<title>Rename security key - Work Another Day</title>")

        response = self.client.post(url, {"name": "Keychain"}, follow=True)

        assert response.redirect_chain[-1][0] == reverse("settings")
        self.assertContains(response, "Keychain")
        self.key.refresh_from_db()
        assert self.key.wrap().name == "Keychain"

    def test_a_name_left_empty_is_refused(self) -> None:
        response = self.client.post(reverse("mfa_edit_webauthn", kwargs={"pk": self.key.pk}), {"name": ""})

        self.assertContains(response, "Enter a name.")

    def test_removing_the_only_key_turns_it_off_and_says_so(self) -> None:
        """The recovery codes go with it, and the account holder is emailed."""
        response = self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}), follow=True)

        assert response.redirect_chain[-1][0] == reverse("settings")
        self.assertContains(response, "Two-factor authentication is off.")
        assert not Authenticator.objects.filter(user=self.user).exists()
        sent = next(message for message in mail.outbox if message.subject == "Two-factor authentication turned off")
        assert sent.body.startswith("Two-factor authentication was turned off for your Work Another Day account on ")

    def test_removing_one_of_two_keeps_it_on(self) -> None:
        _add_key(self.user, "Backup")

        response = self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}), follow=True)

        self.assertContains(response, "Security key removed.")
        assert accounts.has_two_factor(self.user)
        assert Authenticator.objects.filter(user=self.user, type=Authenticator.Type.RECOVERY_CODES).exists()
        sent = next(message for message in mail.outbox if message.subject == "Security key removed")
        assert sent.body.startswith("A security key was removed from your Work Another Day account on ")

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_removing_the_app_beside_a_key_keeps_it_on(self) -> None:
        """Said and emailed as the app removed, not two-factor authentication turned off."""
        _add_app(self.user)
        self._touch_again()

        body = self.client.get(reverse("settings")).content.decode()
        response = self.client.post(reverse("mfa_deactivate_totp"), follow=True)

        assert "Codes from the app will stop working." in body
        self.assertContains(response, "Authenticator app removed.")
        assert Authenticator.objects.filter(user=self.user, type=Authenticator.Type.RECOVERY_CODES).exists()
        sent = next(message for message in mail.outbox if message.subject == "Authenticator app removed")
        assert sent.body.startswith("The authenticator app was removed from your Work Another Day account on ")

    def test_a_key_removed_while_it_was_renamed_stays_removed(self) -> None:
        """Renamed from a page opened before the key was removed from another: the rename writes
        onto the stored key alone, and stores none again."""
        form = accounts.RenameKeyForm({"name": "Keychain"}, instance=self.key)
        assert form.is_valid()
        Authenticator.objects.filter(pk=self.key.pk).delete()

        form.save()

        assert not Authenticator.objects.filter(pk=self.key.pk).exists()

    def test_a_delete_request_removes_nothing(self) -> None:
        """Only the posted form removes a key, past the adapter and with the recovery codes."""
        response = self.client.delete(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))

        assert response.status_code == 405
        assert Authenticator.objects.filter(pk=self.key.pk).exists()

    def test_another_accounts_key_is_not_found(self) -> None:
        """Its id in the address finds nothing: each page looks among the caller's keys alone."""
        stranger = _owner("stranger", "stranger@example.com")
        theirs = _add_key(stranger, "Theirs")

        for name in ("mfa_edit_webauthn", "mfa_remove_webauthn"):
            with self.subTest(name=name):
                url = reverse(name, kwargs={"pk": theirs.pk})
                assert self.client.get(url).status_code == 404
                assert self.client.post(url, {"name": "Mine"}).status_code == 404

        theirs.refresh_from_db()
        assert theirs.wrap().name == "Theirs"


class StaffTests(KeyTestCase):
    """A key counts as the app does for staff: at least one of the two is kept, and either opens Admin."""

    def setUp(self) -> None:
        super().setUp()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)

    def test_a_key_alone_makes_an_account_ready_for_staff(self) -> None:
        assert accounts.ready_for_admin(self.user)

    def test_the_key_given_at_login_opens_admin(self) -> None:
        self._logged_in_with_key()

        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_a_session_from_before_the_key_has_to_give_it(self) -> None:
        """Logged in with the password before the key was added: Admin asks for the key, on the
        page asking for it, and opens once it is given."""
        self.key.delete()
        Authenticator.objects.filter(user=self.user).delete()
        self._log_in()
        self.key = _add_key(self.user)

        response = self.client.get(reverse("admin_accounts"))

        self.assertContains(response, f'<a href="{reverse("mfa_reauthenticate_webauthn")}?next=/admin/accounts/"')
        self.assertContains(response, "Confirm with two-factor authentication</a> to use Admin.")
        invited = self.client.post(reverse("admin_invite"), {"email": "new@example.com"})
        assert refused(invited, to=reverse("admin_accounts")) == feedback.not_done("sent", SECOND_FACTOR_NEEDED)

        self.assertRedirects(self._touch_again(next_url="/admin/accounts/"), reverse("admin_accounts"))
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_a_row_says_two_factor_is_on_for_a_key(self) -> None:
        self._logged_in_with_key()

        body = self.client.get(reverse("admin_accounts")).content.decode()
        table = body[body.index("<tbody>") : body.index("</tbody>")]
        (row,) = (row for row in table.split("<tr")[1:] if f">{EMAIL}<" in row)

        assert ">On<" in row

    def test_removing_the_key_takes_access_from_the_session_that_gave_it(self) -> None:
        self._logged_in_with_key()
        other = _add_key(self.user, "Backup")

        self.key.delete()

        self.assertNotContains(self.client.get(reverse("admin_accounts")), "<table")
        self._touch_again(other)
        self.assertContains(self.client.get(reverse("admin_accounts")), "<table")

    def test_the_only_key_cannot_be_removed(self) -> None:
        """Remove is greyed saying why, and a removal posted all the same is refused."""
        self._logged_in_with_key()
        self._touch_again()

        body = self.client.get(reverse("settings")).content.decode()
        response = self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))

        assert (
            '<button type="button" class="btn btn-danger" disabled>Remove</button>'
            '<span class="reason">Required for staff accounts.</span>'
        ) in body
        assert f'data-opens="remove-key-{self.key.pk}-dialog"' not in body
        self.assertContains(response, "Not removed: staff accounts need two-factor authentication.")
        assert Authenticator.objects.filter(pk=self.key.pk).exists()

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_with_the_app_either_goes_and_then_the_other_stays(self) -> None:
        """The app replaced by a key: the app goes while the key stays, and then the key is the last."""
        _add_app(self.user)
        self._logged_in_with_key()
        self._touch_again()

        body = self.client.get(reverse("settings")).content.decode()
        assert 'data-opens="remove-app-dialog"' in body
        assert f'data-opens="remove-key-{self.key.pk}-dialog"' in body

        self.client.post(reverse("mfa_deactivate_totp"))
        assert not Authenticator.objects.filter(user=self.user, type=Authenticator.Type.TOTP).exists()

        response = self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))
        self.assertContains(response, "Not removed: staff accounts need two-factor authentication.")
        assert Authenticator.objects.filter(pk=self.key.pk).exists()

    def test_once_staff_is_taken_away_the_last_key_can_go(self) -> None:
        self._logged_in_with_key()
        self._touch_again()
        User.objects.filter(pk=self.user.pk).update(is_staff=False)

        self.client.post(reverse("mfa_remove_webauthn", kwargs={"pk": self.key.pk}))

        assert not Authenticator.objects.filter(user=self.user).exists()


class CommittedTests(TransactionTestCase):
    """What allauth does once the transaction commits: the recovery codes made with the first key
    noted, and the email about the app. It commits inside the request only outside a test's own
    transaction."""

    def setUp(self) -> None:
        self.user = _owner()
        keys.create(self.user, PASSWORD)

    def _log_in(self):  # noqa: ANN202
        return self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

    def test_the_first_key_turns_it_on_and_its_codes_ask_to_be_saved(self) -> None:
        """Settings, which Done goes back to, says it was added and lists it; a login from then on
        asks for it."""
        self._log_in()
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        response = _add_through_page(self.client)

        self.assertRedirects(response, reverse("mfa_view_recovery_codes"), fetch_redirect_response=False)
        codes = self.client.get(reverse("mfa_view_recovery_codes"))
        self.assertContains(codes, "Save your recovery codes")
        self.assertNotContains(codes, "New recovery codes generated.")
        settings_page = self.client.get(reverse("settings"))
        self.assertContains(settings_page, "Security key added.")
        self.assertContains(settings_page, "YubiKey 5C")
        assert accounts.has_two_factor(self.user)

        self.client.post(reverse("account_logout"))
        self.assertRedirects(self._log_in(), reverse("mfa_authenticate"), fetch_redirect_response=False)

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_setting_up_the_app_beside_a_key_is_emailed_as_added(self) -> None:
        key = _add_key(self.user)
        self._log_in()
        with _touched(key):
            self.client.post(reverse("mfa_authenticate"), ANSWER)
            self.client.post(reverse("mfa_reauthenticate_webauthn"), ANSWER)
        self.client.get(reverse("mfa_activate_totp"))
        secret = _pending(self.client)

        self.client.post(reverse("mfa_activate_totp"), {"code": _code(secret)})

        sent = next(message for message in mail.outbox if message.subject == "Authenticator app added")
        assert sent.body.startswith("An authenticator app was added to your Work Another Day account on ")
