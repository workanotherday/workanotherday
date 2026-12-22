"""The keys a user's KSeF tokens are sealed under, and where they are while the user is logged in.

A KSeF token is the standing power to issue invoices under a NIP, so it is stored sealed under
a key of its owner's that the server cannot open on its own:

- Each account has a random **data key**, which seals its tokens. It is stored only wrapped
  under a key derived from the account's password (`UserKey`), so the database alone opens
  nothing: the password is needed too, and the server sees it only at login.
- **While logged in** the data key is split in two. A random session key goes to the browser in
  a cookie, and the session row keeps the data key encrypted under it. A request that needs a
  token puts the two together; neither the database nor the browser alone holds the data key.
- **Between the password and the second factor** the data key is open but the login is not
  complete. It is held in this process's memory alone, and split between session and cookie
  only once the second factor is passed, so a login abandoned there leaves no part of it in the
  session or the browser.
- **Each sealed value names what it belongs to** in its associated data: a wrapped key its
  user, a sealed token its seller. A value copied onto another row does not open there.

This protects a copy of the database, not against whoever runs the server: it receives the password
and the cookie, so modified code could open a token.

The authenticator app's secret and the recovery codes' seed are sealed too, under one key the
server holds outside the database (`settings.TWO_FACTOR_KEY`), as they are needed before the
password's key is open (`wad.accounts.TwoFactorAdapter`). A copy of the database alone then
cannot make an account's codes.

Every cipher is AES-256-GCM with a random 96-bit nonce stored in front of what it encrypts.
"""

from __future__ import annotations

import base64
import os
import secrets
import threading
from typing import TYPE_CHECKING

from allauth.account import app_settings as account_settings
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import User
from django.db import transaction

from wad.models import Seller, UserKey

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser
    from django.http import HttpRequest

KEY_LENGTH = 32
NONCE_LENGTH = 12
SALT_LENGTH = 16

# OWASP's minimum for Argon2id: 19 MiB, two passes, one lane. RFC 9106's 64 MiB would have four
# logins at once, one per gunicorn thread, take 256 MiB. Logins are rate limited, so what
# these defend against is guessing offline at a copy of the database.
#
# Stored with each wrapped key, by these names, and a key is unwrapped at the cost it was wrapped
# at. A key wrapped at another cost is wrapped again at this one when its owner next logs in, so
# changing it costs nobody their key.
#
# Passwords are hashed at this cost too (wad/passwords.py), so a password's hash is no cheaper to
# guess at than its key.
ARGON2_COST = {"argon2_memory_kib": 19 * 1024, "argon2_iterations": 2, "argon2_lanes": 1}

# Where the two halves of a logged-in data key are kept: the session key in the browser, and the
# data key encrypted under it in the session.
COOKIE_NAME = "wad_key"
SESSION_FIELD = "wad_data_key"

# Where a login on its way through its stages keeps the name of the data key held for it.
HELD_FIELD = "wad_held_key"

# What every two-factor secret is sealed as belonging to. allauth hands over the secret alone, so
# a secret is not bound to its account: whoever could copy it onto another account's row could as
# well remove that account's second factor.
TWO_FACTOR_PURPOSE = "two-factor authentication"

# The data keys opened by a login whose stages are not all passed yet, by a random name the
# session keeps: whose each is, the key, and what drops it once the login has run out of time.
# In this process's memory alone, so that a login abandoned at its second factor leaves no part
# of a key in its session or its browser. The application runs as one process (run.sh); a key
# lost to a restart between the two steps makes a login without one, which is sent to log in
# again when it needs a token.
_held: dict[str, tuple[object, bytes, threading.Timer]] = {}


def _encrypt(key: bytes, plaintext: bytes, belongs_to: object) -> bytes:
    nonce = os.urandom(NONCE_LENGTH)

    return nonce + AESGCM(key).encrypt(nonce, plaintext, str(belongs_to).encode())


def _decrypt(key: bytes, sealed: bytes, belongs_to: object) -> bytes:
    """What `_encrypt` was given. Raises InvalidTag for a wrong key, or a value of something else's."""
    return AESGCM(key).decrypt(sealed[:NONCE_LENGTH], sealed[NONCE_LENGTH:], str(belongs_to).encode())


def _key_encryption_key(password: str, salt: bytes, cost: dict[str, int]) -> bytes:
    return Argon2id(
        salt=salt,
        length=KEY_LENGTH,
        iterations=cost["argon2_iterations"],
        lanes=cost["argon2_lanes"],
        memory_cost=cost["argon2_memory_kib"],
    ).derive(password.encode())


def _wrap(user: AbstractBaseUser, data_key: bytes, password: str) -> None:
    """Store the data key wrapped under this password, in place of whatever was stored before."""
    salt = os.urandom(SALT_LENGTH)
    wrapped = _encrypt(_key_encryption_key(password, salt, ARGON2_COST), data_key, user.pk)

    UserKey.objects.update_or_create(user=user, defaults={"salt": salt, "wrapped": wrapped, **ARGON2_COST})


def create(user: AbstractBaseUser, password: str) -> bytes:
    """Give the account a new data key, wrapped under its password, and return it."""
    data_key = AESGCM.generate_key(bit_length=KEY_LENGTH * 8)
    _wrap(user, data_key, password)

    return data_key


def replace(user: AbstractBaseUser, password: str) -> bytes:
    """Give the account a new data key, deleting every token sealed under the one it replaces.

    For a password set without the old one, after which the old data key cannot be unwrapped
    and nothing sealed under it can be opened again. A KSeF token can be generated again in KSeF.
    """
    with transaction.atomic():
        Seller.objects.filter(user=user).update(ksef_token_sealed=b"")

        return create(user, password)


class PasswordChangedError(Exception):
    """Raised when the account's password was changed since the one given was checked."""


def _confirm_unchanged(user: AbstractBaseUser, password: str) -> None:
    """Raise PasswordChangedError unless this is still the account's password, in the transaction that
    opens its key with it.

    Compared by the hash it was checked against, which costs nothing. Another hash can still be of the
    same password, hashed again by another login (wad/passwords.py), so only then is it checked again.
    """
    stored = User.objects.get(pk=user.pk).password
    if stored != user.password and not check_password(password, stored):
        raise PasswordChangedError


def unlock(user: AbstractBaseUser, password: str) -> bytes:
    """The data key this password opens, for the password the user has just logged in with.

    Raises PasswordChangedError where the password was changed since it was checked: it no longer opens
    the key, which is then the new password's and must be left alone.

    An account without one gets one: one made before keys existed, or one whose password never
    passed through a form that makes one. A key the password does not open was wrapped under a
    password set some other way since (`manage.py changepassword`), so it is replaced, and the
    tokens sealed under it with it.

    One transaction from reading the key to storing one. The database runs in IMMEDIATE mode, which
    takes the write lock at the start of it, so a second login of the same account waits and opens
    the key the first one stored, rather than storing one of its own over it and leaving the first
    session holding a key nothing is wrapped under any more.
    """
    with transaction.atomic():
        _confirm_unchanged(user, password)

        stored = UserKey.objects.filter(user=user).first()
        if stored is None:
            return create(user, password)

        cost = {field: getattr(stored, field) for field in ARGON2_COST}
        try:
            data_key = _decrypt(_key_encryption_key(password, bytes(stored.salt), cost), bytes(stored.wrapped), user.pk)
        except InvalidTag:
            return replace(user, password)

        if cost != ARGON2_COST:
            _wrap(user, data_key, password)

        return data_key


def rewrap(user: AbstractBaseUser, old_password: str, new_password: str) -> None:
    """Wrap the data key under a new password, so every token sealed under it still opens. Raises
    PasswordChangedError as `unlock` does."""
    with transaction.atomic():
        _wrap(user, unlock(user, old_password), new_password)


def split(user: AbstractBaseUser, data_key: bytes) -> tuple[str, str]:
    """The data key as its two halves: what the session keeps, and what the cookie carries."""
    session_key = AESGCM.generate_key(bit_length=KEY_LENGTH * 8)
    kept = _encrypt(session_key, data_key, user.pk)

    return base64.b64encode(kept).decode(), base64.urlsafe_b64encode(session_key).decode()


def admit(request: HttpRequest, data_key: bytes) -> None:
    """Hold the data key for the rest of this login, split between the session and a cookie.

    The cookie goes out with the response (`wad.middleware.KeyCookieMiddleware`).
    """
    kept, carried = split(request.user, data_key)  # ty: ignore[invalid-argument-type]

    request.session[SESSION_FIELD] = kept
    request.key_cookie = carried  # ty: ignore[missing-attribute]


def hold(request: HttpRequest, user: AbstractBaseUser, data_key: bytes) -> None:
    """Hold the data key a login opened until the login completes, for `release` to give back.

    Held as long as allauth gives a login to pass its stages, and dropped then by a timer of its
    own, so that a login abandoned at its second factor leaves the key in memory for no longer
    than that, however long it is until the next login.
    """
    name = secrets.token_urlsafe(16)
    lapse = threading.Timer(account_settings.LOGIN_TIMEOUT, _held.pop, (name, None))
    lapse.daemon = True

    _held[name] = (user.pk, data_key, lapse)
    lapse.start()

    request.session[HELD_FIELD] = name


def release(request: HttpRequest, user: AbstractBaseUser) -> bytes | None:
    """Stop holding the data key the session's login opened, and give it back.

    None when nothing is held, it lapsed, or it is another user's.
    """
    name = request.session.pop(HELD_FIELD, None)
    if name is None:
        return None

    found = _held.pop(name, None)
    if found is None:
        return None

    owner, data_key, lapse = found
    lapse.cancel()

    return data_key if owner == user.pk else None


def data_key(request: HttpRequest) -> bytes | None:
    """The logged-in user's data key, from the two halves. None when either is missing or wrong."""
    carried = request.COOKIES.get(COOKIE_NAME)
    kept = request.session.get(SESSION_FIELD)
    if not carried or not kept:
        return None

    try:
        return _decrypt(base64.urlsafe_b64decode(carried), base64.b64decode(kept), request.user.pk)
    except InvalidTag, ValueError:
        return None


def seal(seller: Seller, token: str, data_key: bytes) -> None:
    """Set the seller's KSeF token, sealed under its owner's data key. Saving is the caller's."""
    seller.ksef_token_sealed = _encrypt(data_key, token.encode(), seller.pk)


def unseal(seller: Seller, data_key: bytes) -> str:
    """The seller's KSeF token. Empty when it has none; InvalidTag when the key is not its owner's."""
    if not seller.ksef_token_sealed:
        return ""

    return _decrypt(data_key, bytes(seller.ksef_token_sealed), seller.pk).decode()


def seal_two_factor_secret(secret: str) -> str:
    """The secret sealed under the server's two-factor key, as text for allauth to store."""
    return base64.b64encode(_encrypt(settings.TWO_FACTOR_KEY, secret.encode(), TWO_FACTOR_PURPOSE)).decode()


def unseal_two_factor_secret(sealed: str) -> str:
    """What `seal_two_factor_secret` was given. InvalidTag under any other key."""
    return _decrypt(settings.TWO_FACTOR_KEY, base64.b64decode(sealed), TWO_FACTOR_PURPOSE).decode()
