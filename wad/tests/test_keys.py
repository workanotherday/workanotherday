"""KSeF tokens sealed per user: the data key, where it is while logged in, and every way a
password is set."""

from __future__ import annotations

import base64
import datetime
from unittest import mock

import pytest
from allauth.account.forms import default_token_generator
from allauth.account.models import EmailAddress
from allauth.account.utils import user_pk_to_url_str
from cryptography.exceptions import InvalidTag
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.http import HttpRequest
from django.shortcuts import resolve_url
from django.test import TestCase
from django.urls import reverse

from wad import keys
from wad.accounts import ChangePasswordForm
from wad.calendar_utils import today_in_poland
from wad.fakes.ksef import token_digest
from wad.models import Buyer, Invoice, Seller, UserKey
from wad.tests.emails import addresses_of, html_of
from wad.tests.factories import make_contract, seal_token, store_invoice
from wad.tests.ksef import talking_to, tokens
from wad.tests.pages import refused

PASSWORD = "a-long-and-unusual-passphrase"
NEW_PASSWORD = "another-long-and-unusual-passphrase"
EMAIL = "owner@example.com"
TOKEN = "the-real-ksef-token"
LAST_MONTH = (today_in_poland().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
# A token as the seller form receives it.
TYPED = {"ksef_token": "typed-into-the-seller-form"}
# The rest of a Polish seller as its form submits it.
SELLER_FORM = {
    "name": "Sarniecki Software",
    "address": "ul. Przykladowa 1",
    "country": "PL",
    "nip": "5206611611",
    "business_started_on": "2020-01-01",
    "first_month_month": "1",
    "first_month_year": "2020",
    "invoicing_enabled": "1",
    "taxes_enabled": "1",
}


def _owner(username: str = "owner", email: str = EMAIL) -> User:
    """An account that logs in with its address and PASSWORD, as signing up leaves one."""
    user = User.objects.create_user(username=username, email=email, password=PASSWORD)
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)

    return user


def _seller(user: User) -> Seller:
    return Seller.objects.create(
        user=user, name="Sarniecki Software", address="ul. Przykladowa 1", country="PL", nip="5206611611"
    )


def _halves_open(kept: str, carried: str, user: User) -> bytes | None:
    """The data key a request carrying these two halves would put together."""
    request = HttpRequest()
    request.user = user
    request.session = {keys.SESSION_FIELD: kept} if kept else {}  # ty: ignore[invalid-assignment]
    if carried:
        request.COOKIES[keys.COOKIE_NAME] = carried

    return keys.data_key(request)


def _change_password(old: str, new: str) -> None:
    """Change the password as the form does, from another session."""
    user = User.objects.get(email=EMAIL)
    keys.rewrap(user, old, new)
    user.set_password(new)
    user.save()


class SealingTests(TestCase):
    """A sealed token opens with its owner's data key, on its own seller, and nowhere else."""

    def setUp(self) -> None:
        self.user = _owner()
        self.seller = _seller(self.user)
        self.data_key = keys.create(self.user, PASSWORD)

    def test_a_sealed_token_unseals_with_its_owners_key(self) -> None:
        seal_token(self.seller, TOKEN, self.data_key)

        assert keys.unseal(Seller.objects.get(pk=self.seller.pk), self.data_key) == TOKEN

    def test_another_users_key_does_not_open_it(self) -> None:
        seal_token(self.seller, TOKEN, self.data_key)
        theirs = keys.create(_owner("other", "other@example.com"), PASSWORD)

        with pytest.raises(InvalidTag):
            keys.unseal(self.seller, theirs)

    def test_a_sealed_value_copied_to_another_seller_does_not_open(self) -> None:
        """The seller's id is the associated data, so the value is bound to the row it was sealed for."""
        seal_token(self.seller, TOKEN, self.data_key)
        other = _seller(self.user)
        other.ksef_token_sealed = self.seller.ksef_token_sealed
        other.save()

        with pytest.raises(InvalidTag):
            keys.unseal(other, self.data_key)

    def test_a_seller_without_a_token_unseals_to_nothing(self) -> None:
        assert keys.unseal(self.seller, self.data_key) == ""

    def test_the_password_opens_the_key_it_wrapped(self) -> None:
        assert keys.unlock(self.user, PASSWORD) == self.data_key

    def test_the_cost_it_was_wrapped_at_is_stored_with_it(self) -> None:
        stored = UserKey.objects.get(user=self.user)

        assert {field: getattr(stored, field) for field in keys.ARGON2_COST} == keys.ARGON2_COST

    def test_a_key_wrapped_at_another_cost_opens_and_is_wrapped_again_at_this_one(self) -> None:
        """Changing the cost loses nobody their key or their tokens."""
        another = {"argon2_memory_kib": 16, "argon2_iterations": 1, "argon2_lanes": 1}
        with mock.patch.dict(keys.ARGON2_COST, another):
            data_key = keys.create(self.user, PASSWORD)
        seal_token(self.seller, TOKEN, data_key)

        assert keys.unlock(self.user, PASSWORD) == data_key
        stored = UserKey.objects.get(user=self.user)
        assert {field: getattr(stored, field) for field in keys.ARGON2_COST} == keys.ARGON2_COST
        assert keys.unlock(self.user, PASSWORD) == data_key
        assert keys.unseal(Seller.objects.get(pk=self.seller.pk), data_key) == TOKEN

    def test_the_wrapped_key_is_not_the_data_key(self) -> None:
        stored = UserKey.objects.get(user=self.user)

        assert self.data_key not in bytes(stored.wrapped)
        assert len(bytes(stored.salt)) == keys.SALT_LENGTH

    def test_a_wrapped_key_copied_to_another_user_does_not_open_for_them(self) -> None:
        """The user's id is the associated data: the same password does not open another's key."""
        other = _owner("other", "other@example.com")
        stored = UserKey.objects.get(user=self.user)
        UserKey.objects.create(user=other, salt=stored.salt, wrapped=stored.wrapped, **keys.ARGON2_COST)

        assert keys.unlock(other, PASSWORD) != self.data_key

    def test_the_halves_open_only_together(self) -> None:
        kept, carried = keys.split(self.user, self.data_key)

        assert _halves_open(kept, carried, self.user) == self.data_key
        assert _halves_open(kept, "", self.user) is None
        assert _halves_open("", carried, self.user) is None
        assert self.data_key not in base64.b64decode(kept)
        assert base64.urlsafe_b64decode(carried) != self.data_key

    def test_halves_split_for_one_user_do_not_open_for_another(self) -> None:
        kept, carried = keys.split(self.user, self.data_key)

        assert _halves_open(kept, carried, _owner("other", "other@example.com")) is None

    def test_a_cookie_that_is_not_a_key_opens_nothing(self) -> None:
        kept, _ = keys.split(self.user, self.data_key)

        assert _halves_open(kept, "not-a-key", self.user) is None


class SignupTests(TestCase):
    def test_signing_up_makes_a_data_key_and_holds_it_for_the_session(self) -> None:
        from wad.accounts import invite

        self.client.get(f"{reverse('account_signup')}?invite={invite(EMAIL)}")
        self.client.post(reverse("account_signup"), {"email": EMAIL, "password1": PASSWORD})

        user = User.objects.get(email=EMAIL)
        kept = self.client.session[keys.SESSION_FIELD]
        carried = self.client.cookies[keys.COOKIE_NAME].value
        assert UserKey.objects.filter(user=user).exists()
        assert _halves_open(kept, carried, user) == keys.unlock(user, PASSWORD)


class LoginTests(TestCase):
    """Logging in opens the data key and splits it between the session and a cookie."""

    def setUp(self) -> None:
        self.user = _owner()

    def _log_in(self, password: str = PASSWORD, *, remember: bool = False):  # noqa: ANN202
        data = {"login": EMAIL, "password": password}
        if remember:
            data["remember"] = "on"

        return self.client.post(reverse("account_login"), data)

    def test_the_session_and_the_cookie_each_hold_one_half(self) -> None:
        data_key = keys.create(self.user, PASSWORD)

        response = self._log_in()

        kept = self.client.session[keys.SESSION_FIELD]
        cookie = response.cookies[keys.COOKIE_NAME]
        assert _halves_open(kept, cookie.value, self.user) == data_key
        assert data_key not in base64.b64decode(kept)
        assert base64.urlsafe_b64decode(cookie.value) != data_key

    def test_the_cookie_is_out_of_scripts_reach_and_stays_on_this_site(self) -> None:
        cookie = self._log_in().cookies[keys.COOKIE_NAME]

        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        assert bool(cookie["secure"]) == settings.SESSION_COOKIE_SECURE

    def test_without_remember_me_the_login_and_the_cookie_end_with_the_browser(self) -> None:
        """Neither cookie is given an age, so the browser drops both when it closes."""
        response = self._log_in()

        assert self.client.session.get_expire_at_browser_close()
        assert response.cookies[keys.COOKIE_NAME]["max-age"] == ""
        assert response.cookies[settings.SESSION_COOKIE_NAME]["max-age"] == ""

    def test_with_remember_me_the_login_and_the_cookie_last_two_weeks(self) -> None:
        """Django's two weeks, for the session and the cookie carrying the key alike."""
        response = self._log_in(remember=True)

        assert self.client.session.get_expiry_age() == settings.SESSION_COOKIE_AGE == 14 * 24 * 60 * 60
        assert response.cookies[keys.COOKIE_NAME]["max-age"] == settings.SESSION_COOKIE_AGE
        assert response.cookies[settings.SESSION_COOKIE_NAME]["max-age"] == settings.SESSION_COOKIE_AGE

    def test_an_account_without_a_key_gets_one(self) -> None:
        """An account made before keys existed is given one the first time it logs in."""
        self._log_in()

        assert keys.unlock(self.user, PASSWORD) == _halves_open(
            self.client.session[keys.SESSION_FIELD], self.client.cookies[keys.COOKIE_NAME].value, self.user
        )

    def test_a_password_set_without_the_old_one_replaces_the_key_and_its_tokens(self) -> None:
        """A password set outside the forms (`changepassword`) cannot open the key, so it is lost."""
        seller = _seller(self.user)
        old_key = seal_token(seller, TOKEN, keys.create(self.user, PASSWORD))
        self.user.set_password(NEW_PASSWORD)
        self.user.save()

        self._log_in(NEW_PASSWORD)

        seller.refresh_from_db()
        assert not seller.ksef_token_sealed
        assert keys.unlock(self.user, NEW_PASSWORD) != old_key

    def test_a_password_changed_while_logging_in_is_refused(self) -> None:
        """Between the check of the password and the opening of the key: the key and its tokens stay."""
        seller = _seller(self.user)
        old_key = seal_token(seller, TOKEN, keys.create(self.user, PASSWORD))
        unlock = keys.unlock

        def changed_first(user: User, password: str) -> bytes:
            with mock.patch("wad.keys.unlock", unlock):
                _change_password(PASSWORD, NEW_PASSWORD)
            return unlock(user, password)

        with mock.patch("wad.keys.unlock", changed_first):
            response = self._log_in()

        self.assertContains(response, "Wrong email or password.")
        assert keys.SESSION_FIELD not in self.client.session
        seller.refresh_from_db()
        assert keys.unlock(self.user, NEW_PASSWORD) == old_key
        assert keys.unseal(seller, old_key) == TOKEN

    def test_a_password_hashed_again_while_logging_in_is_not_refused(self) -> None:
        """The hash is another, of the same password."""
        unlock = keys.unlock

        def hashed_again(user: User, password: str) -> bytes:
            User.objects.filter(pk=user.pk).update(password=make_password(password))
            return unlock(user, password)

        with mock.patch("wad.keys.unlock", hashed_again):
            self._log_in()

        assert UserKey.objects.filter(user=self.user).exists()

    def test_a_login_stopped_to_confirm_the_address_holds_no_key(self) -> None:
        EmailAddress.objects.update(verified=False)

        response = self._log_in()

        assert keys.SESSION_FIELD not in self.client.session
        assert keys.COOKIE_NAME not in response.cookies

    def test_a_failed_login_makes_no_key(self) -> None:
        self._log_in("wrong")

        assert not UserKey.objects.exists()

    def test_logging_out_drops_both_halves(self) -> None:
        self._log_in()

        response = self.client.post(reverse("account_logout"))

        assert keys.SESSION_FIELD not in self.client.session
        assert response.cookies[keys.COOKIE_NAME].value == ""
        assert response.cookies[keys.COOKIE_NAME]["max-age"] == 0


class TokenUseTestCase(TestCase):
    """An owner logged in through the login page, with a seller holding a sealed token and a
    draft dated today, ready to send."""

    def setUp(self) -> None:
        self.user = _owner()
        self.seller = _seller(self.user)
        seal_token(self.seller, TOKEN, keys.create(self.user, PASSWORD))
        self.contract = make_contract(
            self.user,
            name="FENNWERK",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=self.seller,
            buyer=Buyer.objects.create(
                user=self.user, name="Example AG", address="Bahnhofstrasse 1", country="CH", tax_id="CHE-123.456.789"
            ),
        )
        self.record = store_invoice(self.contract, month=LAST_MONTH)
        self.page = reverse("invoice_detail", kwargs={"pk": self.record.pk})
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

    def _send(self, **headers: str):  # noqa: ANN202
        return self.client.post(
            reverse("invoice_send_stored", kwargs={"pk": self.record.pk}),
            headers={"Referer": f"http://testserver{self.page}", **headers},
        )

    def _forget_cookie(self) -> None:
        del self.client.cookies[keys.COOKIE_NAME]


class SendingWithTheKeyTests(TokenUseTestCase):
    def test_a_send_authenticates_with_the_unsealed_token(self) -> None:
        with talking_to() as ksef:
            response = self._send()

        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        assert tokens(ksef) == [token_digest(TOKEN)]

    def test_a_token_sealed_under_another_key_is_reported_and_nothing_is_sent(self) -> None:
        seal_token(self.seller, TOKEN)

        with talking_to() as ksef:
            response = self._send()

        assert refused(response, to=self.page, field="issue") == (
            f"Not sent: the saved KSeF token for {self.seller.name} no longer works. "
            "Generate a new token in KSeF and enter it on the seller's page."
        )
        assert tokens(ksef) == []
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT


class LogInAgainTests(TokenUseTestCase):
    """A request that needs the token without both halves logs out and goes to log in, coming
    back afterwards to the page it was made from."""

    def _login_returning_to(self, page: str) -> str:
        return f"{resolve_url(settings.LOGIN_URL)}?next={page}"

    def test_a_send_without_the_cookie(self) -> None:
        self._forget_cookie()

        with talking_to() as ksef:
            response = self._send()

        self.assertRedirects(response, self._login_returning_to(self.page), fetch_redirect_response=False)
        self.assertContains(self.client.get(response["Location"]), "Log in again to send the invoice.")
        assert "_auth_user_id" not in self.client.session
        assert tokens(ksef) == []
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT

    def test_a_send_from_a_session_older_than_its_key(self) -> None:
        """A session logged in before keys existed holds no half of one."""
        self.client.logout()
        self.client.force_login(self.user)

        with talking_to() as ksef:
            response = self._send()

        self.assertRedirects(response, self._login_returning_to(self.page), fetch_redirect_response=False)
        assert "_auth_user_id" not in self.client.session
        assert tokens(ksef) == []

    def test_asking_about_an_invoice_in_flight_comes_back_to_its_page(self) -> None:
        """The status is asked for by the page, which is where logging in returns to, not the status itself.

        The page asks with a fetch, which would spend the notice on a login page it loaded, so the
        status answers with the login page's address for the page to go to, and the notice waits
        there."""
        with talking_to() as ksef:
            self._send()
            self._forget_cookie()

            response = self.client.get(
                reverse("invoice_status", kwargs={"pk": self.record.pk}),
                headers={"Referer": f"http://testserver{self.page}"},
            )

        assert response.status_code == 401
        assert response.json() == {"login": self._login_returning_to(self.page)}
        assert "_auth_user_id" not in self.client.session
        self.assertContains(self.client.get(response.json()["login"]), "Log in again to check the invoice in KSeF.")
        assert tokens(ksef) == [token_digest(TOKEN)], "KSeF was asked about the invoice without the key."
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.SENDING

    def test_asking_about_a_settled_invoice_needs_no_key(self) -> None:
        self._forget_cookie()

        response = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))

        assert response.status_code == 200
        assert "_auth_user_id" in self.client.session

    def test_htmx_is_told_where_to_go(self) -> None:
        """htmx would swap the login page into the panel; it is told to navigate instead."""
        self._forget_cookie()

        response = self._send(**{"HX-Request": "true"})

        assert response.status_code == 204
        assert response["HX-Redirect"] == self._login_returning_to(self.page)

    def test_a_page_on_another_site_is_not_returned_to(self) -> None:
        self._forget_cookie()

        response = self._send(Referer="https://elsewhere.example/invoices/")

        self.assertRedirects(response, resolve_url(settings.LOGIN_URL), fetch_redirect_response=False)

    def test_a_token_typed_into_the_seller_form_without_the_cookie(self) -> None:
        form = reverse("seller_edit", kwargs={"pk": self.seller.pk})
        sealed = bytes(self.seller.ksef_token_sealed)
        self._forget_cookie()

        response = self.client.post(
            form,
            {**SELLER_FORM, "name": "Renamed", "ksef_token": "another"},
            headers={"Referer": f"http://testserver{form}"},
        )

        self.assertRedirects(response, self._login_returning_to(form), fetch_redirect_response=False)
        self.assertContains(self.client.get(response["Location"]), "Log in again to save the KSeF token.")
        self.seller.refresh_from_db()
        assert self.seller.name == "Sarniecki Software"
        assert bytes(self.seller.ksef_token_sealed) == sealed

    def test_logging_in_again_sends(self) -> None:
        self._forget_cookie()
        login = self._send()["Location"]

        response = self.client.post(login, {"login": EMAIL, "password": PASSWORD})
        with talking_to() as ksef:
            sent = self._send()

        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        self.assertRedirects(sent, self.page, fetch_redirect_response=False)
        assert tokens(ksef) == [token_digest(TOKEN)]


class PasswordChangeTests(TokenUseTestCase):
    def test_the_same_tokens_open_under_the_new_password(self) -> None:
        old_key = keys.unlock(self.user, PASSWORD)

        self.client.post(
            reverse("account_change_password"),
            {"oldpassword": PASSWORD, "password1": NEW_PASSWORD},
        )

        self.seller.refresh_from_db()
        assert keys.unlock(self.user, NEW_PASSWORD) == old_key
        assert keys.unseal(self.seller, old_key) == TOKEN

    def test_a_password_changed_in_the_meantime_is_not_changed_again(self) -> None:
        """Between the check of the old password and the save: the first change stands, with the tokens."""
        old_key = keys.unlock(self.user, PASSWORD)
        save = ChangePasswordForm.save

        def changed_first(form: ChangePasswordForm) -> None:
            _change_password(PASSWORD, NEW_PASSWORD)
            save(form)

        with mock.patch.object(ChangePasswordForm, "save", changed_first):
            response = self.client.post(
                reverse("account_change_password"),
                {"oldpassword": PASSWORD, "password1": "a-third-long-and-unusual-passphrase"},
            )

        self.assertContains(response, "Not saved: your password was changed a moment ago.")
        assert User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD)
        self.seller.refresh_from_db()
        assert keys.unlock(self.user, NEW_PASSWORD) == old_key
        assert keys.unseal(self.seller, old_key) == TOKEN
        assert not mail.outbox

    def test_the_session_goes_on_sending(self) -> None:
        self.client.post(
            reverse("account_change_password"),
            {"oldpassword": PASSWORD, "password1": NEW_PASSWORD},
        )

        with talking_to() as ksef:
            response = self._send()

        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        assert tokens(ksef) == [token_digest(TOKEN)]

    def test_the_account_holder_is_emailed_that_it_was_changed(self) -> None:
        """In the text and the HTML version, each with the link to reset the password."""
        self.client.post(
            reverse("account_change_password"),
            {"oldpassword": PASSWORD, "password1": NEW_PASSWORD},
        )

        (sent,) = mail.outbox
        reset = f"http://testserver{reverse('account_reset_password')}"
        assert sent.subject == "Your password was changed"
        assert sent.to == [EMAIL]
        assert sent.body.startswith("The password for your Work Another Day account was changed on ")
        assert addresses_of(html_of(sent)) == [reset, reset]

    def test_a_wrong_old_password_changes_nothing(self) -> None:
        stored = bytes(UserKey.objects.get(user=self.user).wrapped)

        self.client.post(
            reverse("account_change_password"),
            {"oldpassword": "wrong", "password1": NEW_PASSWORD},
        )

        assert bytes(UserKey.objects.get(user=self.user).wrapped) == stored


class PasswordResetTests(TokenUseTestCase):
    """A reset comes without the old password, so the key it wrapped and the tokens it sealed go."""

    def setUp(self) -> None:
        super().setUp()
        self.client.post(reverse("account_logout"))

    def _reset_page(self):  # noqa: ANN202
        """Follow the emailed link, which allauth turns into its set-password page."""
        # As it stands now, logging in having changed what the token is made from.
        user = User.objects.get(pk=self.user.pk)
        link = reverse(
            "account_reset_password_from_key",
            kwargs={"uidb36": user_pk_to_url_str(user), "key": default_token_generator.make_token(user)},
        )

        return self.client.get(link, follow=True)

    def test_the_page_says_what_a_reset_costs(self) -> None:
        response = self._reset_page()

        self.assertContains(
            response,
            "Your KSeF tokens, API tokens and calendar address will be deleted, and your AI assistants disconnected. "
            "Enter the KSeF tokens again on each seller's page.",
        )

    def test_a_reset_leaves_a_new_key_and_no_tokens(self) -> None:
        old_key = keys.unlock(self.user, PASSWORD)
        page = self._reset_page().redirect_chain[-1][0]

        self.client.post(page, {"password1": NEW_PASSWORD})

        self.seller.refresh_from_db()
        assert not self.seller.ksef_token_sealed
        assert keys.unlock(self.user, NEW_PASSWORD) != old_key
        assert User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD)


class PlaintextTests(TokenUseTestCase):
    """The token typed in is in no table, no page and no form afterwards."""

    def setUp(self) -> None:
        super().setUp()
        self.form = reverse("seller_edit", kwargs={"pk": self.seller.pk})
        self.client.post(
            self.form,
            {**SELLER_FORM, **TYPED},
        )

    def test_the_form_sealed_what_was_typed(self) -> None:
        self.seller.refresh_from_db()

        assert keys.unseal(self.seller, keys.unlock(self.user, PASSWORD)) == TYPED["ksef_token"]

    def test_no_table_holds_it(self) -> None:
        typed = TYPED["ksef_token"].encode()
        found = []

        with connection.cursor() as cursor:
            for table in connection.introspection.table_names(cursor):
                cursor.execute(f'SELECT * FROM "{table}"')  # noqa: S608
                for row in cursor.fetchall():
                    found += [
                        table for value in row if typed in (value if isinstance(value, bytes) else str(value).encode())
                    ]

        assert found == []

    def test_no_page_shows_it(self) -> None:
        pages = [
            self.form,
            reverse("seller_list"),
            self.page,
            self.form,
            reverse("settings"),
        ]

        for page in pages:
            response = self.client.get(page)

            assert response.status_code == 200, page
            assert TYPED["ksef_token"] not in response.content.decode(), page
