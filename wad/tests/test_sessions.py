"""Login sessions kept by a hash of their cookie's value (wad/sessions.py): what a copy of the
database holds, and every way a session is found, replaced and ended."""

from __future__ import annotations

import base64
import datetime
import hashlib

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from wad.sessions import SessionStore, stored_key

PASSWORD = "a-long-and-unusual-passphrase"
EMAIL = "owner@example.com"


def _logs_in(client: Client) -> bool:
    """Whether the client's cookies open a page only a logged-in user sees."""
    response = client.get(reverse("settings"))
    if response.status_code == 200:
        return True

    assert response.status_code == 302
    assert response["Location"].startswith(reverse("account_login"))

    return False


class LoggedInSessionTests(TestCase):
    """An account logged in with its password, as a browser is."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email=EMAIL, password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email=EMAIL, primary=True, verified=True)

        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})
        self.cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value

    def test_the_row_holds_the_hash_of_the_cookie_and_never_the_cookie(self) -> None:
        """The one row the login left is the user's, keyed by the first 160 bits of the SHA-256 of
        the cookie's value in lowercase base32, and the value itself is nowhere in it."""
        [session] = Session.objects.all()

        digest = hashlib.sha256(self.cookie.encode()).digest()[:20]
        assert session.session_key == base64.b32encode(digest).decode().lower()
        assert self.cookie not in session.session_key
        assert self.cookie not in session.session_data
        assert session.get_decoded()[SESSION_KEY] == str(self.user.pk)

    def test_the_stored_key_is_32_characters(self) -> None:
        """It fits Django's 40-character `session_key` column, as long as the cookie's own key."""
        [session] = Session.objects.all()

        assert len(session.session_key) == len(self.cookie) == 32

    def test_the_cookie_logs_in(self) -> None:
        assert _logs_in(self.client)

    def test_a_cookie_set_to_a_rows_key_logs_nobody_in(self) -> None:
        """What a copy of the database offers to put in a cookie, the row's key, is sent to log in,
        and the session it was copied from stays logged in."""
        [session] = Session.objects.all()
        holder = Client()
        holder.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

        assert not _logs_in(holder)
        assert _logs_in(self.client)

    def test_an_expired_session_logs_nobody_in(self) -> None:
        Session.objects.update(expire_date=timezone.now() - datetime.timedelta(seconds=1))

        assert not _logs_in(self.client)

    def test_a_key_exists_by_the_cookies_value(self) -> None:
        """A new session's key is drawn again while one with it exists, which is asked by the value
        the cookie would carry."""
        [session] = Session.objects.all()

        assert SessionStore().exists(self.cookie)
        assert not SessionStore().exists(session.session_key)

    def test_logging_out_deletes_the_row(self) -> None:
        self.client.post(reverse("account_logout"))

        assert not Session.objects.filter(session_key=stored_key(self.cookie)).exists()
        assert not _logs_in(self.client)

    def test_logging_in_replaces_the_session_held_before_it(self) -> None:
        """Logging in gives the session a new key, as Django does against session fixation: the row
        of the key held before it goes, and what the session held comes along."""
        client = Client()
        before = client.session
        before["kept"] = "across the login"
        before.save()
        cookie_before = client.cookies[settings.SESSION_COOKIE_NAME].value

        client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

        cookie_after = client.cookies[settings.SESSION_COOKIE_NAME].value
        assert cookie_after != cookie_before
        assert not Session.objects.filter(session_key=stored_key(cookie_before)).exists()
        assert Session.objects.get(session_key=stored_key(cookie_after)).get_decoded()["kept"] == "across the login"


class KeylessSessionTests(TestCase):
    def test_a_session_without_a_key_loads_empty(self) -> None:
        """As Django's own store does, a session that was never given a key has nothing to load."""
        assert SessionStore().load() == {}

    async def test_a_session_without_a_key_loads_empty_async(self) -> None:
        assert await SessionStore().aload() == {}


class AsyncSessionTests(TestCase):
    """The store's async methods keep sessions by the hash as the others do."""

    async def test_a_session_is_saved_loaded_and_deleted_by_its_keys_hash(self) -> None:
        store = SessionStore()
        store["kept"] = "value"
        await store.asave()
        key = store.session_key
        assert key is not None

        assert await Session.objects.filter(session_key=stored_key(key)).aexists()
        assert not await Session.objects.filter(session_key=key).aexists()
        assert await store.aexists(key)
        assert await SessionStore(key).aload() == {"kept": "value"}

        await store.adelete()

        assert not await Session.objects.aexists()
