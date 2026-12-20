"""How passwords are hashed, and Django's password validators in the application's words.

What the validators check is Django's; only what they say is changed, to tell what a password
needs in the way every other field's message does.
"""

from __future__ import annotations

from django.contrib.auth import hashers, password_validation

from wad import keys


class Argon2PasswordHasher(hashers.Argon2PasswordHasher):
    """Django's Argon2id, at the cost the data key is wrapped at (`keys.ARGON2_COST`).

    A copy of the database is then as costly to guess a password from by its hash as by its
    wrapped key, and a guessed password opens both. Django's own cost of 100 MiB would have four
    logins at once take 400 MiB. Read when hashing, not when this is defined,
    so the tests' lower cost applies to both alike. A hash at another cost is made again at this
    one at its owner's next login.
    """

    @property
    def memory_cost(self) -> int:  # ty: ignore[incompatible-property-override]
        return keys.ARGON2_COST["argon2_memory_kib"]

    @property
    def time_cost(self) -> int:  # ty: ignore[incompatible-property-override]
        return keys.ARGON2_COST["argon2_iterations"]

    @property
    def parallelism(self) -> int:  # ty: ignore[incompatible-property-override]
        return keys.ARGON2_COST["argon2_lanes"]


class MinimumLengthValidator(password_validation.MinimumLengthValidator):
    def get_error_message(self) -> str:
        return "Password must be at least %(min_length)d characters."


class UserAttributeSimilarityValidator(password_validation.UserAttributeSimilarityValidator):
    def get_error_message(self) -> str:
        return "Password is too similar to your %(verbose_name)s."


class CommonPasswordValidator(password_validation.CommonPasswordValidator):
    def get_error_message(self) -> str:
        return "Password is too common."


class NumericPasswordValidator(password_validation.NumericPasswordValidator):
    def get_error_message(self) -> str:
        return "Password must not be only digits."
