"""The session store (SESSION_ENGINE): Django's database store, keeping each session by a hash of
its key.

The session key is the session cookie's value, and that cookie is all it takes to be logged in as
the session's user. So the browser alone holds the key, and `django_session` holds its hash: a
request's cookie is hashed to find its row, and a copy of the database names no cookie to set.

The hash is the first 160 bits of the key's SHA-256 in lowercase base32, 32 characters, which fits
the table's 40-character key. The key is 32 random characters (about 165 bits), so neither it nor a
second key with the same hash can be found from the hash, and the hash needs no salt.

Only these methods read or write a row by its key; the rest of Django's store goes through them.
"""

from __future__ import annotations

import base64
import hashlib
import logging
from typing import TYPE_CHECKING

from django.contrib.sessions.backends import db
from django.utils import timezone

if TYPE_CHECKING:
    from typing import Any

    from django.contrib.sessions.base_session import AbstractBaseSession

logger = logging.getLogger(__name__)

# Of the key's SHA-256, how many bytes are stored: 20 bytes are 32 characters of base32.
STORED_KEY_BYTES = 20


def stored_key(session_key: str) -> str:
    """What `django_session` keeps a session by, for the key its cookie carries."""
    digest = hashlib.sha256(session_key.encode()).digest()[:STORED_KEY_BYTES]

    return base64.b32encode(digest).decode().lower()


class SessionStore(db.SessionStore):
    def _get_session_from_db(self) -> AbstractBaseSession | None:
        if self.session_key is None:
            return None

        try:
            return self.model.objects.get(session_key=stored_key(self.session_key), expire_date__gt=timezone.now())
        except self.model.DoesNotExist:
            self._session_key = None

            return None

    async def _aget_session_from_db(self) -> AbstractBaseSession | None:
        if self.session_key is None:
            return None

        try:
            return await self.model.objects.aget(
                session_key=stored_key(self.session_key), expire_date__gt=timezone.now()
            )
        except self.model.DoesNotExist:
            self._session_key = None

            return None

    def exists(self, session_key: str) -> bool:
        return super().exists(stored_key(session_key))

    async def aexists(self, session_key: str) -> bool:
        return await super().aexists(stored_key(session_key))

    def create_model_instance(self, data: dict[str, Any]) -> AbstractBaseSession:
        session = super().create_model_instance(data)
        session.session_key = stored_key(session.session_key)

        return session

    async def acreate_model_instance(self, data: dict[str, Any]) -> AbstractBaseSession:
        session = await super().acreate_model_instance(data)
        session.session_key = stored_key(session.session_key)

        return session

    def delete(self, session_key: str | None = None) -> None:
        session_key = self.session_key if session_key is None else session_key
        if session_key is not None:
            super().delete(stored_key(session_key))

    async def adelete(self, session_key: str | None = None) -> None:
        session_key = self.session_key if session_key is None else session_key
        if session_key is not None:
            await super().adelete(stored_key(session_key))


def delete_expired() -> None:
    """Delete the sessions past their expiry, as Django's `clearsessions` does: nothing else
    deletes a session its browser never ends. Run by the daily run and at every sign-up. A failure
    is logged at ERROR by its type alone, so Sentry hears of it, and what called it goes on."""
    try:
        SessionStore.clear_expired()
    except Exception as error:  # noqa: BLE001
        logger.error("Expired sessions not deleted: %s", type(error).__name__)  # noqa: TRY400
