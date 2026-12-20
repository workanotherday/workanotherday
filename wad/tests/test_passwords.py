"""How passwords are hashed: Argon2id at the data key's cost, a hash at any other made again at login."""

from __future__ import annotations

from unittest import mock

from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.models import EmailAddress
from django.contrib.auth import hashers
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad import keys
from wad.models import UserKey

PASSWORD = "a-long-and-unusual-passphrase"
EMAIL = "owner@example.com"


def _owner() -> User:
    """An account that logs in with its address and PASSWORD, as signing up leaves one."""
    user = User.objects.create_user(username="owner", email=EMAIL, password=PASSWORD)
    EmailAddress.objects.create(user=user, email=EMAIL, primary=True, verified=True)

    return user


def _hash_with_pbkdf2(user: User) -> None:
    """Hash the account's password with PBKDF2, Django's default.

    At few iterations, for speed: the hasher checks a hash at the iterations it states.
    """
    pbkdf2 = hashers.PBKDF2PasswordHasher()
    user.password = pbkdf2.encode(PASSWORD, pbkdf2.salt(), iterations=1000)
    user.save()


def _cost(encoded: str) -> tuple[str, int, int, int]:
    """The variety and the cost a hash was made at, in the order of `keys.ARGON2_COST`."""
    decoded = hashers.identify_hasher(encoded).decode(encoded)

    return decoded["variety"], decoded["memory_cost"], decoded["time_cost"], decoded["parallelism"]


class HashingTests(TestCase):
    def test_a_password_is_hashed_with_argon2id_at_the_data_keys_cost(self) -> None:
        user = _owner()

        assert user.password.startswith("argon2$argon2id$")
        assert _cost(user.password) == ("argon2id", *keys.ARGON2_COST.values())
        assert user.check_password(PASSWORD)

    def test_the_cost_is_read_when_hashing(self) -> None:
        """A change to the data key's cost applies to the next hash, and makes the earlier one due again."""
        user = _owner()

        with mock.patch.dict(keys.ARGON2_COST, {"argon2_memory_kib": 16, "argon2_iterations": 2}):
            assert _cost(hashers.make_password(PASSWORD)) == ("argon2id", 16, 2, 1)
            assert hashers.get_hasher().must_update(user.password)


class RehashAtLoginTests(TestCase):
    """A hash made with Django's default hasher logs in too, and is replaced by an Argon2id one."""

    def setUp(self) -> None:
        self.user = _owner()
        self.data_key = keys.create(self.user, PASSWORD)
        _hash_with_pbkdf2(self.user)

    def _log_in(self, password: str = PASSWORD):  # noqa: ANN202
        return self.client.post(reverse("account_login"), {"login": EMAIL, "password": password})

    def test_a_pbkdf2_hash_logs_in_and_is_replaced_by_argon2id(self) -> None:
        response = self._log_in()

        self.user.refresh_from_db()
        assert response.status_code == 302
        assert self.client.session.get("_auth_user_id") == str(self.user.pk)
        assert _cost(self.user.password) == ("argon2id", *keys.ARGON2_COST.values())
        assert self.user.check_password(PASSWORD)

    def test_the_data_key_is_untouched_by_the_rehash(self) -> None:
        """The key is wrapped under the password itself, so the same key opens and stays wrapped as it was."""
        wrapped = bytes(UserKey.objects.get(user=self.user).wrapped)

        self._log_in()

        assert bytes(UserKey.objects.get(user=self.user).wrapped) == wrapped
        assert keys.unlock(self.user, PASSWORD) == self.data_key

    def test_a_wrong_password_leaves_the_pbkdf2_hash(self) -> None:
        before = self.user.password

        self._log_in("wrong")

        self.user.refresh_from_db()
        assert self.user.password == before


class RehashAtReauthenticationTests(TestCase):
    """A session logged in on a PBKDF2 hash stays logged in when giving the password again hashes it again."""

    def test_the_session_stays_logged_in(self) -> None:
        """The session stores a digest of the hash it logged in on, which the rehash replaces."""
        user = _owner()
        _hash_with_pbkdf2(user)
        self.client.force_login(user)

        response = self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        user.refresh_from_db()
        assert response.status_code == 302
        assert _cost(user.password) == ("argon2id", *keys.ARGON2_COST.values())
        assert self.client.get(reverse("settings")).status_code == 200

    def test_a_password_reset_meanwhile_still_logs_the_session_out(self) -> None:
        """A password set between the check and the session's update is not taken for the rehash.

        The reset is written right after allauth's check passes, before the session is given a
        digest: the session keeps one of the hash the check made, which the reset replaced.
        """
        user = _owner()
        _hash_with_pbkdf2(user)
        self.client.force_login(user)
        check = DefaultAccountAdapter.reauthenticate

        def check_then_reset(adapter: DefaultAccountAdapter, account: User, password: str) -> bool:
            passed = check(adapter, account, password)
            if passed:
                User.objects.filter(pk=user.pk).update(password=hashers.make_password("a-password-set-by-a-reset"))

            return passed

        with mock.patch.object(DefaultAccountAdapter, "reauthenticate", check_then_reset):
            response = self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        assert response.status_code == 302
        assert self.client.get(reverse("settings")).status_code == 302
