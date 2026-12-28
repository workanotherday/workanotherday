"""Signing up by invitation, or by anyone where sign-up is open (OPEN_SIGNUP), and the account's
data key through every change of password.

An invite is for one address and makes one account. The link an invitation is sent as opens the
signup page with the invite's token. The page keeps the invite in the session, so the form
posting back finds it, and offers the invite's address as the only one the account can be made
with. Following the link proves the address, so the account starts with it confirmed and no
confirmation is sent. Without a valid invite the page is closed, unless sign-up is open: anyone
then signs up with an address of their own, confirmed from the link allauth mails it before the
account can log in. One IP address signs up at most three times a day (ACCOUNT_RATE_LIMITS). On
the demo the account starts with a year of history (wad/seeding.py), seeded as it is made, or is
not made at all.

The data key that seals the account's KSeF tokens is wrapped under its password (wad/keys.py),
so allauth's forms that see a password are replaced to keep it so: signing up makes the key,
logging in opens it, changing the password rewraps it, and resetting the password, which comes
without the old one, replaces it and deletes the tokens sealed under it. A reset also ends what
would still reach the account without the password: its API tokens and its calendar address. A key
made or opened is held for the session only once the login is complete, the second factor included.

The pages and emails about logging in are allauth's, worded as the rest of the application: each
field labelled and refused in the application's words, one password field where allauth asks for
two, and every email from the instance's own address with nothing around what it has to say, in
the application's look with its text version beside it.

Deleting an account deletes everything it holds, down to its sessions.

Two-factor authentication is an authenticator app, security keys, or both, with recovery codes
for when they are lost. An account with either changes its two-factor authentication only with
a fresh second factor: adding, replacing or removing the app or a key, and showing or making
recovery codes, take a code from the app, a touch of a key or a recovery code given in the last
five minutes, never the password. One given at login counts for replacing the app and adding
a key; allauth's own pages ask for one again. A staff account keeps at least one app or key. The
app's secret and the recovery codes' seed are stored sealed under the server's two-factor key.

What gives access that outlives the session, an API token, a calendar address or an AI assistant
connected, and deleting the account ask again who is there (`confirmation_required`), so a session
somebody else has come by is not enough.

The Admin section is staff's, and only in a session that gave a second factor; on a local instance,
staff's alone.
"""

from __future__ import annotations

import contextvars
import datetime
import functools
import logging
import secrets
import threading
import time
from email.utils import formataddr, parseaddr
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from allauth.account import app_settings as account_settings
from allauth.account import forms
from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.authentication import get_authentication_records
from allauth.account.internal.flows.login import record_authentication
from allauth.account.internal.stagekit import clear_login, unstash_login
from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from allauth.account.utils import has_verified_email
from allauth.account.views import PasswordChangeView, PasswordResetDoneView, PasswordResetView, SignupView
from allauth.core import context
from allauth.core.exceptions import ReauthenticationRequired
from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.adapter import get_adapter as get_mfa_adapter
from allauth.mfa.base import forms as mfa_forms
from allauth.mfa.base.internal.flows import delete_and_cleanup
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.flows import auto_generate_recovery_codes
from allauth.mfa.recovery_codes.views import ViewRecoveryCodesView
from allauth.mfa.signals import authenticator_added, authenticator_reset
from allauth.mfa.totp import forms as totp_forms
from allauth.mfa.totp.internal.auth import SECRET_SESSION_KEY, TOTP, clear_totp_secret, generate_totp_secret
from allauth.mfa.totp.views import ActivateTOTPView, DeactivateTOTPView
from allauth.mfa.webauthn import forms as webauthn_forms
from allauth.mfa.webauthn.internal.auth import WebAuthn
from allauth.mfa.webauthn.views import AddWebAuthnView, ReauthenticateWebAuthnView, RemoveWebAuthnView
from allauth.utils import build_absolute_uri
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import SESSION_KEY as USER_SESSION_KEY
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import MaxLengthValidator
from django.db import connections, transaction
from django.dispatch import receiver
from django.forms import Form as DjangoForm
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.generic.edit import FormView

from wad import addons, feedback, keys, sessions, throttle
from wad import submission as filing_submission
from wad.calendar_utils import POLAND_TZ, now_in_poland, today_in_poland
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.fakes import elsewhere as fake_elsewhere
from wad.fakes import gateway as fake_gateway
from wad.fakes import ksef as fake_ksef
from wad.fakes import store as fake_store
from wad.ksef import sending as ksef_sending
from wad.models import (
    INVITE_LIFETIME,
    ApiToken,
    CalendarToken,
    Contract,
    Invite,
    Invoice,
    hash_token,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from django import forms as django_forms
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import QuerySet
    from django.http import HttpRequest, HttpResponse, HttpResponseBase

logger = logging.getLogger(__name__)

# Where the signup page keeps the hash of the invite it was opened with.
SESSION_KEY = "wad_invite"

# Where a login keeps the digest of the password it was given (`same_password_required`), the one Django
# keeps for a session that is logged in.
LOGIN_DIGEST_KEY = "wad_login_digest"

# How long an invitation not taken up is kept after it expires, before it is deleted
# (delete_stale_invitations).
UNUSED_INVITE_KEPT = datetime.timedelta(days=30)

# How long an account whose address was never confirmed is kept after signing up, before it is
# deleted (delete_unconfirmed_accounts).
UNCONFIRMED_ACCOUNT_KEPT = datetime.timedelta(days=3)
# The most a sign-up deletes of them, so a backlog is not cleared inside one visitor's request.
UNCONFIRMED_DELETED_PER_SIGNUP = 10

# Where the page asking for a reset link keeps the address it was asked for, for the page after.
RESET_SENT_TO_KEY = "wad_reset_sent_to"

# Set once a new set of recovery codes is made, so the page they are shown on next says to save them.
CODES_MADE_KEY = "wad_recovery_codes_made"

# How many seconds after a request its answer is taken to have been sent (`after_answering`).
ANSWERED_AFTER = 1

# What a change of the password is refused with when another was saved first.
JUST_CHANGED = "Not saved: your password was changed a moment ago."

# What a password set from a reset link is said with, on the login page it ends on.
RESET_NOTICE = "Password set. Log in with your new password."

# Why Settings does not remove a staff account's last authenticator app or security key: under its
# greyed Remove, and as the refusal of a removal posted all the same.
STAFF_KEEPS_FACTOR = "Required for staff accounts."
STAFF_KEEPS_FACTOR_REFUSAL = "Not removed: staff accounts need two-factor authentication."

# The kinds of authenticator that are a second factor of their own; recovery codes only stand in.
SECOND_FACTOR_TYPES = (Authenticator.Type.TOTP, Authenticator.Type.WEBAUTHN)

# What every code is refused with once the account was given too many wrong ones that day
# (`throttle.too_many_wrong_codes`). Someone who did not type them learns that another person has the
# password or a session, which resetting the password puts right.
TOO_MANY_CODES = "Too many wrong codes. Reset your password or try again tomorrow."

# What a security key that did not answer as one of the account's is refused with, at login or
# asked for again, and a key that could not be added.
KEY_REFUSED = "Security key not recognised."
KEY_NOT_ADDED = "Not added. Try again."

# The longest address an account can have.
EMAIL_LENGTH = 254

# What the signup page says on the demo when the account's history could not be seeded.
SEED_FAILED = "Account not created. Try again in a few minutes."

# What the signup page says to a visitor over the limit on sign-ups from one address, three a day.
TOO_MANY_SIGNUPS = "Too many tries. Try again in 24 hours."

# What the page asking for a reset link says over either of its limits, by the minute and by the day.
TOO_MANY_RESETS = "Too many tries. Try again later."


def sender() -> str:
    """Who the emails about an account come from: the instance's own address, under its name."""
    return formataddr(("Work Another Day", parseaddr(settings.DEFAULT_FROM_EMAIL)[1]))


def _word(field: django_forms.Field, label: str, required: str) -> None:
    """Label a field as its page names it, say what to enter in it when left empty, and give it
    no placeholder: the label says what goes there."""
    field.label = label
    field.error_messages["required"] = required
    field.help_text = ""
    field.widget.attrs.pop("placeholder", None)


def _word_code(field: django_forms.Field, label: str) -> None:
    """A field for a code from the authenticator app: six figures, typed or filled in by the phone."""
    _word(field, label, "Enter the code.")
    field.widget.attrs.update({"placeholder": "123456", "inputmode": "numeric", "autocomplete": "one-time-code"})


@transaction.atomic
def invite(email: str) -> str:
    """Invite this address, replacing any invite of its own not yet taken up, and give the token.

    The token is what the link carries, and is not kept anywhere: this is the only time it exists.
    One transaction, which holds the database's write lock, so two inviting the same address at
    once leave one invite rather than two.
    """
    email = email.strip().lower()
    token = secrets.token_urlsafe(32)

    Invite.objects.filter(email=email, used_at__isnull=True).delete()
    # Added in UTC: added to Polish wall time, it would be an hour off across a change of summer time.
    expires_at = now_in_poland().astimezone(datetime.UTC) + INVITE_LIFETIME
    Invite.objects.create(email=email, token_hash=hash_token(token), expires_at=expires_at)

    return token


def delete_stale_invitations() -> int:
    """Delete the invitations not taken up too long after they expired, and give how many went.

    Run every day by the daily run (`wad.daily_run`), and by `manage.py delete_stale_invitations`. An
    invitation taken up stays with the account it made.
    """
    invites, _ = Invite.objects.filter(
        used_at__isnull=True, expires_at__lt=now_in_poland() - UNUSED_INVITE_KEPT
    ).delete()

    return invites


def unconfirmed_accounts() -> QuerySet[User]:
    """The accounts signed up for whose address was not confirmed.

    An account made by a command is not one of them: it has no allauth address, or one allauth
    recorded since, at a login or a request for a reset link, which is not primary until it is
    confirmed.
    """
    return User.objects.filter(emailaddress__primary=True).exclude(emailaddress__verified=True).distinct()


def delete_unconfirmed_accounts(most: int | None = None) -> tuple[int, int]:
    """Delete the accounts whose address was not confirmed within UNCONFIRMED_ACCOUNT_KEPT of signing
    up (`unconfirmed_accounts`), and give how many went and how many could not be deleted.

    Anyone can sign up with any address, so an account nobody confirmed may hold a stranger's
    address, and nobody can log in to delete it. Compared with the real clock, which Django stamps
    `date_joined` with.

    Run every day by the daily run (`wad.daily_run`), and at every sign-up for the `most`
    oldest (`InviteSignupView.form_valid`), which is what runs it on the demo. One that cannot be
    deleted is logged, which reports it, and the rest go on.
    """
    stale = (
        unconfirmed_accounts()
        .filter(date_joined__lt=timezone.now() - UNCONFIRMED_ACCOUNT_KEPT)
        .order_by("date_joined", "pk")[:most]
    )

    deleted = failed = 0
    for user in stale:
        try:
            delete_account(user)
        except Exception:
            logger.exception("Unconfirmed account %s not deleted", user.pk)
            failed += 1
            continue
        deleted += 1

    return deleted, failed


def local_address() -> str:
    """Where a local instance that has not been told its own address is reached.

    On the port it is served on (`WAD_LOCAL_PORT`): at localhost in development, which DEBUG
    lets through with no host named and where a browser takes a security key, as it does at no IP
    address, and otherwise at a host the instance answers to, so a link it hands out names a host
    it accepts. `localhost` or 127.0.0.1 before any other, since `make run` serves on IPv4 alone.
    """
    reachable = [host for host in ("localhost", "127.0.0.1") if host in settings.ALLOWED_HOSTS]
    host = (reachable or settings.ALLOWED_HOSTS or ["localhost"])[0]

    return f"http://{host}:{settings.LOCAL_PORT}"


def instance_address() -> str:
    """Where this instance is reached, which a link mailed from outside a request points at: an
    invitation's, and a reminder's."""
    if settings.CANONICAL_HOST:
        return f"https://{settings.CANONICAL_HOST}"

    if settings.LOCAL:
        return local_address()

    raise ImproperlyConfigured("WAD_CANONICAL_HOST must be set: the links are built from it.")


def signup_link(address: str, token: str) -> str:
    """The link an invite is sent as, on the instance reached at this address."""
    return f"{address}{reverse('account_signup')}?{urlencode({'invite': token})}"


def mail_invite(email: str, link: str) -> None:
    """Email the invited address its link to sign up with, from the templates the other emails
    about an account are sent from (account/email/invitation_*)."""
    context = {"link": link, "days": INVITE_LIFETIME.days}
    get_account_adapter().render_mail("account/email/invitation", email, context).send()


def current_invite(request: HttpRequest) -> Invite | None:
    """The invite this visitor arrived with, while it can still be taken up."""
    token_hash = request.session.get(SESSION_KEY)

    return _open_invite(token_hash) if token_hash else None


def _open_invite(token_hash: str) -> Invite | None:
    """The invite with this token, unless it was taken up or expired."""
    return Invite.objects.filter(token_hash=token_hash, used_at__isnull=True, expires_at__gt=now_in_poland()).first()


class MailNotSentError(Exception):
    """Raised for an email about an account that could not be sent, naming the kind of error."""


class AccountAdapter(DefaultAccountAdapter):
    # Logging in refused, and a password refused where it is asked for again.
    error_messages = {  # noqa: RUF012
        **DefaultAccountAdapter.error_messages,
        "email_password_mismatch": "Wrong email or password.",
        "too_many_login_attempts": "Too many tries. Try again in a few minutes.",
        "enter_current_password": "Wrong password.",
        "incorrect_password": "Wrong password.",
        "rate_limited": "Too many tries. Try again in a few minutes.",
    }

    def get_from_email(self) -> str:
        return sender()

    def authenticate(self, request: HttpRequest, **credentials: Any) -> AbstractBaseUser | None:  # noqa: ANN401
        # Kept for `reauthenticate`: the account as the check left it, with the hash it checked or made.
        self.checked_user = super().authenticate(request, **credentials)

        return self.checked_user

    def reauthenticate(self, user: AbstractBaseUser, password: str) -> bool:
        """Check the password given again, keeping the session logged in if checking it hashed it again.

        A hash made at another cost, or with PBKDF2, is made again when the password is checked
        (wad/passwords.py). The session stores a digest of the hash, and one that no longer
        matches logs the session out, so it is given the digest of the hash the check made. That
        is the hash of the password just given: a password set by anything else in the meantime
        still logs the session out.
        """
        if not super().reauthenticate(user, password):
            return False

        # Passed, so the check found the account.
        checked = cast("AbstractBaseUser", self.checked_user)
        if checked.password != user.password:
            update_session_auth_hash(self.request, checked)

        return True

    def _get_login_attempts_cache_key(self, request: HttpRequest, **credentials: Any) -> str:  # noqa: ANN401, ARG002
        """What failed logins are counted by: the email address, in lower case."""
        return credentials.get("email", "").lower()

    def send_mail(self, template_prefix: str, email: str, context: dict[str, Any]) -> None:
        """allauth's, but where the mail server refuses the email or does not answer, or Django refuses
        the address, only the kind of error is raised: the text can name the address, and an error is
        reported outside the application with its text (wad/error_reports.py)."""
        try:
            super().send_mail(template_prefix, email, context)
        # SMTP's refusals are OSErrors, as are a timeout and a connection that fails. Django refuses an
        # address with a ValueError.
        except (OSError, ValueError) as error:
            raise MailNotSentError(type(error).__name__) from None

    def send_notification_mail(
        self,
        template_prefix: str,
        user: AbstractBaseUser,
        context: dict[str, Any] | None = None,
        email: str | None = None,
    ) -> None:
        """A change to how the account logs in, or too many wrong codes (`DailyCodeLimit`), said with
        when, in Poland's time, and where to reset the password if it was not the account holder.
        With how many authenticator apps and security keys the account has since the change
        (`second_factors`), so an app or a key added or removed says whether it turned two-factor
        authentication on or off.

        Sent once the change or the count is saved, so a mail server that refuses it or does not
        answer is logged rather than raised: what was saved stands, and the page after it is still
        shown.
        """
        # The real time: logins keep the real clock on an instance with a business clock (wad/fakes/clock.py).
        now = timezone.localtime(timezone=POLAND_TZ)
        said = {
            "when": f"{now.day} {now:%B %Y} at {now:%H:%M} (Polish time)",
            "password_reset_url": build_absolute_uri(self.request, reverse("account_reset_password")),
            "second_factors": _second_factors(user).count(),
        }

        try:
            super().send_notification_mail(template_prefix, user, {**said, **(context or {})}, email)
        except MailNotSentError as error:
            logger.error("The %s notification to user %s was not sent: %s", template_prefix, user.pk, error)  # noqa: TRY400

    def add_message(  # noqa: PLR0913, PLR0917
        self,
        request: HttpRequest,
        level: int,
        message_template: str | None = None,
        message_context: dict | None = None,
        extra_tags: str = "",
        message: str | None = None,
    ) -> None:
        """allauth's messages, but a password set from a reset link, which is said on the login page
        the visitor is sent to as a green notice. Told by the page it was set on, as a visitor
        logged in to the account follows the link too.

        The recovery codes made with the authenticator app or the first security key come with the
        app or the key, which says it; only a set made in place of the last is said on its own.
        Those about two-factor authentication know whether it is still on (`two_factor_on`), so
        removing the app or a key says whether it turned it off.
        """
        resolved = request.resolver_match
        url_name = resolved.url_name if resolved is not None else ""
        if (
            message_template == "account/messages/password_changed.txt"
            and url_name == "account_reset_password_from_key"
        ):
            feedback.notice(request, RESET_NOTICE)
            return

        if message_template == "mfa/messages/recovery_codes_generated.txt" and url_name in {
            "mfa_activate_totp",
            "mfa_add_webauthn",
        }:
            return

        if message_template is not None and message_template.startswith("mfa/messages/"):
            message_context = {**(message_context or {}), "two_factor_on": has_two_factor(request.user)}

        super().add_message(request, level, message_template, message_context, extra_tags, message)

    def get_password_change_redirect_url(self, request: HttpRequest) -> str:  # noqa: ARG002
        """Settings, where the password is changed from, says it was with a toast."""
        return reverse("settings")

    def is_open_for_signup(self, request: HttpRequest) -> bool:
        """With an invite, or for anyone where sign-up is open (OPEN_SIGNUP)."""
        return settings.OPEN_SIGNUP or current_invite(request) is not None

    def new_user(self, request: HttpRequest) -> AbstractBaseUser:
        """A user to sign up, which on the demo cannot log in until its history is seeded (`seed`)."""
        user = cast("User", super().new_user(request))
        user.is_active = not settings.DEMO

        return user

    def is_email_verified(self, request: HttpRequest, email: str) -> bool:
        """Whether this is the address the visitor's invite was sent to, which following it proved.

        Any other address, signed up without an invite, is confirmed from the link allauth mails
        it before the account can log in.
        """
        found = current_invite(request)

        return found is not None and found.email == email.lower()

    def login(self, request: HttpRequest, user: AbstractBaseUser) -> None:
        """Log in, once every stage is passed, and hold the data key the login opened for the session.

        Taken from where it is held before logging in, which empties a session another account
        was logged in on.
        """
        data_key = keys.release(request, user)
        super().login(request, user)

        if data_key is not None:
            keys.admit(request, data_key)

    def get_reauthentication_methods(self, user: AbstractBaseUser | AnonymousUser) -> list[dict]:
        """allauth's ways of confirming who is there before two-factor authentication changes: the
        password, or a code from the app, a security key or a recovery code. An account with the
        app or a key is offered its second factor alone (`code_required`), so allauth sends it
        straight to the page asking for it, and its page asking for the password sends there too.

        allauth sends to the first, the page asking for a code, which for an account with keys and
        no app takes only a recovery code: such an account is sent to the page asking for a key,
        with the code as the other way. Each is named as the link to it on the other's page."""
        methods = super().get_reauthentication_methods(user)
        if not user.is_authenticated or not has_two_factor(user):
            return methods

        has_app = Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).exists()
        by_id = {method["id"]: method for method in methods}
        code = by_id.get("mfa_reauthenticate")
        key = by_id.get("mfa_reauthenticate:webauthn")
        if code is not None:
            code = {**code, "description": "Use authenticator app" if has_app else "Use recovery code"}
        if key is not None:
            key = {**key, "description": "Use security key"}

        # A key-only account whose recovery codes were deleted by hand is offered the key alone.
        return [method for method in ((code, key) if has_app else (key, code)) if method is not None]

    def get_client_ip(self, request: HttpRequest) -> str:
        """The address allauth's rate limits count against: the visitor's, as the proxy the settings
        name a header of saw it (`throttle.client_ip`).

        allauth's own reading takes the connection's address, which behind a proxy is the proxy's.
        Every visitor would then share one count, and a few failed logins would lock everybody out.
        """
        return throttle.client_ip(request)


@method_decorator(login_not_required, name="dispatch")
class InviteSignupView(SignupView):
    """allauth's signup page, opened by an invite and fixed to the invite's address, or open to any
    address where sign-up is open."""

    def dispatch(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseBase:
        token = request.GET.get("invite")
        if token:
            found = _open_invite(hash_token(token))
            # Only an open one is kept: anything else would store a session for every address made up.
            if found is not None:
                request.session[SESSION_KEY] = found.token_hash
            else:
                request.session.pop(SESSION_KEY, None)

        response = super().dispatch(request, *args, **kwargs)
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            return self._too_many_tries(response)

        return response

    def _too_many_tries(self, refused: HttpResponseBase) -> HttpResponseBase:
        """The page again, saying this visitor has signed up too often, in place of allauth's bare
        answer to a sign-up over its limit. The form is drawn as it was opened, holding the address
        typed, and its fields unchecked: whatever was posted was not looked at.

        allauth counts before it looks at whether the page is open, so where it is not, without an
        invite or once logged in, its own answer stands: there is no form to draw.
        """
        if self.request.user.is_authenticated or not get_account_adapter(self.request).is_open_for_signup(self.request):
            return refused

        feedback.refuse_here(self.request, TOO_MANY_SIGNUPS)
        form = self.get_form_class()(initial={"email": self.request.POST.get("email", ""), **self.get_initial()})

        context = self.get_context_data(form=self._fixed(form))

        return self.render_to_response(context, status=HTTPStatus.TOO_MANY_REQUESTS)

    def get_initial(self) -> dict[str, Any]:
        """The invite's address as the form's, whatever else would fill it in.

        allauth fills it from an `email` in the query string, and the form's initial values
        outrank the field's own, so it is set here.
        """
        initial = super().get_initial()

        found = current_invite(self.request)
        if found is not None:
            initial["email"] = found.email

        return initial

    def get_form(self, form_class: Any = None) -> Any:  # noqa: ANN401
        return self._fixed(super().get_form(form_class))

    def _fixed(self, form: Any) -> Any:  # noqa: ANN401
        """The form, with an invite's address shown and not editable.

        A disabled field is cleaned from its initial value whatever is posted, so another
        address posted in its place is not the one the account is made with.
        """
        if current_invite(self.request) is not None:
            form.fields["email"].disabled = True

        return form

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        """Make the account, or on the demo say it was not made where its history could not be seeded.

        The oldest of the accounts left unconfirmed too long are deleted first
        (`delete_unconfirmed_accounts`), and the sessions past their expiry (`sessions.delete_expired`),
        which is what deletes them on the demo, where the daily run does not go.
        """
        delete_unconfirmed_accounts(most=UNCONFIRMED_DELETED_PER_SIGNUP)
        sessions.delete_expired()

        try:
            return super().form_valid(form)
        except InviteGoneError:
            return render(self.request, "account/signup_closed.html")
        except SeedFailedError:
            form.add_error(None, SEED_FAILED)
            return self.form_invalid(form)


class SignupForm(forms.SignupForm):
    """allauth's signup form, which also gives the account its data key, held for the login that follows.

    The address is the invite's, said on the page rather than drawn as a field. Without an invite
    it is typed in, and the account logs in only once it is confirmed, with the
    password, which opens the key then: none is held for a login that cannot follow.

    An add-on may add fields of its own (`addons.Addon.signup_fields`).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["email"], "Email", "Enter your email.")
        # The form takes 320 characters, and allauth records no address longer than it keeps.
        self.fields["email"].validators.append(
            MaxLengthValidator(EMAIL_LENGTH, f"Enter at most {EMAIL_LENGTH} characters.")
        )
        _word(self.fields["password1"], "Password", "Enter a password.")

        own = self.fields
        self.fields = addons.joined(own, (addon.signup_fields() for addon in addons.installed()))
        # As the page draws them, above its button.
        self.addon_fields = [self[name] for name in self.fields if name not in own]

    def try_save(self, request: HttpRequest) -> tuple[AbstractBaseUser | None, HttpResponseBase | None]:
        """allauth's, which answers a taken address with the page after signing up, also where it was
        taken since the form was checked, as by the same form sent twice at once. Then with no
        email, as the other sign-up mails the address, and one more could take its place in the limit.
        """
        try:
            return super().try_save(request)
        except AddressTakenError:
            return None, get_account_adapter(request).respond_email_verification_sent(request, None)

    def save(self, request: HttpRequest) -> AbstractBaseUser:
        # Read once, so the rates kept and the history seeded are for the same day.
        today = today_in_poland()
        if settings.DEMO:
            fetch_rates(today)

        # The account, what the add-ons keep of it and its key are made together or not at all, so a
        # failure leaves no account an address could not sign up again over.
        with transaction.atomic():
            user = cast("User", super().save(request))
            # allauth records no address that another account has. Before the invitation, which the
            # other sign-up took up.
            if not EmailAddress.objects.filter(user=user).exists():
                raise AddressTakenError
            if not _take_up_invite(request, user) and not settings.OPEN_SIGNUP:
                raise InviteGoneError
            answers = {field.name: self.cleaned_data[field.name] for field in self.addon_fields}
            for addon in addons.installed():
                addon.signed_up(user, answers)
            data_key = keys.create(user, self.cleaned_data["password1"])

        if settings.DEMO:
            seed(user, data_key, today)

        if has_verified_email(user):
            keys.hold(request, user, data_key)

        return user


class SeedFailedError(Exception):
    """Raised when a demo account could not be given its history, and so was not created."""


class AddressTakenError(Exception):
    """Raised when another sign-up took the address since the form was checked, so the account was
    not created."""


class InviteGoneError(Exception):
    """Raised where sign-up is not open when the invite the account was being made with was taken
    up, revoked or expired since the page was opened, so the account was not created."""


def _take_up_invite(request: HttpRequest, user: User) -> bool:
    """Mark the visitor's invite used by this account, in the transaction that makes it, and say
    whether there was one to take up: for the account's own address, still open and unexpired. One
    update, so two sign-ups cannot both take it up. Where sign-up is open, an account is made
    without one too."""
    taken = Invite.objects.filter(
        token_hash=request.session.get(SESSION_KEY, ""),
        email__iexact=user.email,
        used_at__isnull=True,
        expires_at__gt=now_in_poland(),
    ).update(used_at=now_in_poland(), used_by=user)

    return taken == 1


def fetch_rates(today: datetime.date) -> None:
    """Have every NBP rate a demo account's history converts at, before the account is made.

    Usually kept already (`wad.seeding.keep_rates`), so this asks NBP nothing. Where NBP does not
    answer, nothing is made and SeedFailedError raised for the signup page, or `seed_demo`, to
    say so; the invitation still holds.
    """
    # Here rather than at the top: wad.seeding draws up through wad.views, which imports this module.
    from wad import nbp, seeding

    try:
        seeding.keep_rates(today)
    except nbp.RateUnavailableError as error:
        logger.warning("No account made: NBP did not answer for a rate its history needs", exc_info=True)
        raise SeedFailedError from error


def seed(user: User, data_key: bytes, today: datetime.date) -> None:
    """Give a new demo account the year of history it starts with (`wad.seeding`), then let it log in.

    Whatever stops the seed, the account it left part built is deleted, fakes included, and
    SeedFailedError raised for the signup page, or `seed_demo`, to say so. The invitation it was
    made with is given back (`_delete_unseeded`), so the same link signs up again.
    """
    from wad import seeding

    try:
        seeding.seed_account(user, data_key, today)
    except Exception as error:
        logger.exception("Account %s was not seeded, and is deleted", user.pk)
        _delete_unseeded(user)
        raise SeedFailedError from error

    user.is_active = True
    user.save(update_fields=["is_active"])


@transaction.atomic
def _delete_unseeded(user: User) -> None:
    """Delete an account whose seed failed.

    Every invoice of the seed went to the fake KSeF, where nothing has legal effect, so one it left
    in flight is returned to a draft first: `delete_account` keeps an account holding one.

    A deletion that fails is raised as it is, so the page does not say the account was not made:
    it stays, unable to log in, and Admin lists it, its invoices as the seed left them.
    """
    Invoice.objects.filter(user=user, state=Invoice.State.SENDING).update(state=Invoice.State.DRAFT)
    # The invitation the account took up, which deleting it would delete with it.
    Invite.objects.filter(used_by=user).update(used_at=None, used_by=None)
    delete_account(user)


class LoginForm(forms.LoginForm):
    """allauth's login form, which also opens the account's data key.

    The key is opened only on a correct password, the one moment the server sees it, and held
    for the session only once the login is complete (`AccountAdapter.login`): a login that
    stops at a stage (the second factor, an address still to confirm) holds it in memory until
    the stage is passed, or drops it once the login has run out of time.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["login"], "Email", "Enter your email.")
        _word(self.fields["password"], "Password", "Enter your password.")
        self.fields["remember"].label = "Stay logged in"

    def clean(self) -> dict[str, Any]:
        """Open the key once the password is checked, as the password can be changed between the two:
        it is then a wrong one."""
        cleaned = super().clean()
        if self.errors:
            return cleaned

        try:
            self.data_key = keys.unlock(self._checked_user, self.cleaned_data["password"])
        except keys.PasswordChangedError:
            raise get_account_adapter().validation_error("email_password_mismatch") from None

        return cleaned

    @property
    def _checked_user(self) -> AbstractBaseUser:
        """The account, set by allauth's clean() on every login made with a password, which is the only
        kind there is."""
        return self.user  # ty: ignore[invalid-explicit-return]

    def login(self, request: HttpRequest, redirect_url: str | None = None) -> HttpResponse:
        user = self._checked_user
        keys.hold(request, user, self.data_key)
        request.session[LOGIN_DIGEST_KEY] = user.get_session_auth_hash()

        return super().login(request, redirect_url)


class ChangePasswordForm(forms.ChangePasswordForm):
    """allauth's password change, which also rewraps the data key: the same tokens still open. Refused
    with `keys.PasswordChangedError` where another change got there first (`ChangePasswordView`).

    The new password is typed once, in a field that can show it.
    """

    password2 = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["oldpassword"], "Current password", "Enter your current password.")
        _word(self.fields["password1"], "New password", "Enter a new password.")

    def save(self) -> None:
        with transaction.atomic():
            keys.rewrap(self.user, self.cleaned_data["oldpassword"], self.cleaned_data["password1"])  # ty: ignore[invalid-argument-type]
            super().save()


class ResetPasswordKeyForm(forms.ResetPasswordKeyForm):
    """allauth's password reset, which also replaces the data key the old password wrapped and ends
    every other way into the account.

    Without the old password the old key cannot be unwrapped, so the tokens sealed under it
    cannot be opened again and are deleted with it. A reset is also how an account is taken back
    from somebody who knew the password or had a session, so the API tokens and the calendar address
    they may have made go too, and the day's count of wrong two-factor codes starts again. The
    sessions and the AI assistants connected by logging in end with the old password itself. The page
    says so before the reset is made. Changing the password, which takes the old one, keeps the API
    tokens and the calendar address: they are the account holder's own, and Settings lists them to
    remove.

    An address not confirmed yet is confirmed by it (`_confirm_address`).

    The new password is typed once, in a field that can show it.
    """

    password2 = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["password1"], "New password", "Enter a new password.")

    def save(self) -> None:
        with transaction.atomic():
            super().save()
            keys.replace(self.user, self.cleaned_data["password1"])
            # `manage.py changepassword` does not come through here: it leaves the API tokens and the calendar
            # address working, and the KSeF tokens go at the next login (`keys.unlock`).
            ApiToken.objects.filter(user=self.user).delete()
            CalendarToken.objects.filter(user=self.user).delete()
            throttle.forgive_wrong_codes(self.user)
            self._confirm_address()

    def _confirm_address(self) -> None:
        """Following the link confirms the address it was mailed to, as a confirmation link does.

        The link holds only while the account's addresses are those it was made with, so an account's
        one address is where it went. With several, which one is not known, and none is confirmed.
        """
        addresses = list(EmailAddress.objects.filter(user=self.user))
        if len(addresses) == 1 and addresses[0].set_verified():
            addresses[0].set_as_primary(conditional=True)


def after_answering(work: Callable[[], object]) -> None:
    """Do this in a thread of its own once the request is answered, so the time the answer takes does
    not depend on it.

    Started a moment later rather than at once, as Python runs one thread at a time and this would
    take its share of the time the answer is still being made in. The process waits for it before it
    exits.
    """
    context = contextvars.copy_context()

    def run() -> None:
        try:
            context.run(work)
        finally:
            connections.close_all()

    threading.Timer(ANSWERED_AFTER, run).start()


class ResetPasswordForm(forms.ResetPasswordForm):
    """allauth's form asking for a reset link, which is made and mailed once the request is answered:
    the page says the same, after the same time, whether or not the address has an account."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["email"], "Email", "Enter your email.")

    def save(self, request: HttpRequest, **kwargs: Any) -> str:  # noqa: ANN401
        after_answering(lambda: self._mail_link(request, **kwargs))

        return self.cleaned_data["email"]

    def _mail_link(self, request: HttpRequest, **kwargs: Any) -> None:  # noqa: ANN401
        """Mail the address its link, where it has an account."""
        try:
            super().save(request, **kwargs)
        except MailNotSentError as error:
            logger.error("A password reset email was not sent: %s", error)  # noqa: TRY400


class ReauthenticateForm(forms.ReauthenticateForm):
    """allauth's form asking for the password again."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["password"], "Password", "Enter your password.")


def _word_factor_code(form: mfa_forms.BaseAuthenticateForm) -> tuple[bool, bool]:
    """Word the field of a form taking a code as the second factor, and give whether the account
    has the authenticator app and whether it has security keys, which the page offers beside it.

    A code from the app, or a recovery code in its place; for an account with keys and no app, a
    recovery code alone."""
    kinds = set(Authenticator.objects.filter(user=form.user).values_list("type", flat=True))
    has_app = Authenticator.Type.TOTP in kinds
    if has_app:
        _word_code(form.fields["code"], "Code from your authenticator app")
    else:
        _word(form.fields["code"], "Recovery code", "Enter the code.")
        form.fields["code"].widget.attrs["inputmode"] = "numeric"

    return has_app, Authenticator.Type.WEBAUTHN in kinds


class DailyCodeLimit(mfa_forms.BaseAuthenticateForm):
    """A form taking a code as the second factor, which refuses every code, the right one too, once the
    account was given too many wrong ones that day. allauth's own limit, on codes in a few minutes, is
    looked at after, and a code it refuses unchecked does not count. The account holder is emailed by the
    code that reaches the limit, and not by those refused after it."""

    def clean_code(self) -> str:
        counted = None

        # The transaction takes the database's write lock, so of two codes sent at once the second
        # waits for the first to be counted. The refusal is raised after it, or the count would be
        # rolled back.
        with transaction.atomic():
            if throttle.too_many_wrong_codes(self.user):
                raise ValidationError(TOO_MANY_CODES)

            try:
                return super().clean_code()
            except ValidationError as error:
                if error.code == "incorrect_code":
                    counted = throttle.count_wrong_code(self.user)
                refusal = error

        # Only now, so a slow mail server does not hold the database's write lock.
        if counted is not None and counted.count == throttle.WRONG_CODES_PER_DAY:
            get_account_adapter(context.request).send_notification_mail(
                "mfa/email/too_many_codes",
                self.user,
                {"wrong_codes": counted.count, "reset_restarts": not counted.forgiven},
            )

        raise refusal


class AuthenticateForm(DailyCodeLimit, mfa_forms.AuthenticateForm):
    """The second step of logging in: a code from the app, or a recovery code in its place. Beside
    it, for an account with keys, the key."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self.has_app, self.has_keys = _word_factor_code(self)


class ReauthenticateWithCodeForm(DailyCodeLimit, mfa_forms.ReauthenticateForm):
    """A code from the app, or a recovery code, given in place of the password before two-factor
    authentication changes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self.has_app, self.has_keys = _word_factor_code(self)


class AddKeyForm(webauthn_forms.AddWebAuthnForm):
    """Adding a security key: its name, and what the key answers once touched, which the page's
    script puts in the hidden `credential` and sends. Sent without it, as by Enter in the name, it
    says what to do; an answer that does not hold, as from a page opened before another, is
    refused in the application's words."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["name"], "Name", "Enter a name.")
        self.fields["credential"].error_messages["required"] = "Select Add, then touch your key."

    def clean(self) -> dict:
        try:
            return super().clean()
        except ValidationError as error:
            if error.code != "incorrect_code":
                raise

            raise ValidationError(KEY_NOT_ADDED) from error


class RenameKeyForm(webauthn_forms.EditWebAuthnForm):
    """Renaming a security key."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        _word(self.fields["name"], "Name", "Enter a name.")

    def save(self) -> Authenticator:
        """Write the name onto the key as it is stored, if it still is. allauth saves the key as it
        read it, which for a key removed meanwhile, from another page, would store it again."""
        data = {**self.instance.data, "name": self.cleaned_data["name"]}
        Authenticator.objects.filter(pk=self.instance.pk).update(data=data)

        return self.instance


class AuthenticateWithKeyForm(webauthn_forms.AuthenticateWebAuthnForm):
    """A security key as the second step of logging in: what it answers once touched, which the
    page's script sends. A key that is not one of the account's is refused in the application's
    words; too many tries are refused as a wrong code is."""

    def clean_credential(self) -> Authenticator:
        try:
            return super().clean_credential()
        except ValidationError as error:
            if error.code != "incorrect_code":
                raise

            raise ValidationError(KEY_REFUSED) from error


class ReauthenticateWithKeyForm(AuthenticateWithKeyForm):
    """A security key, given in place of the password before two-factor authentication changes."""

    reauthenticated = True


class ActivateTOTPForm(totp_forms.ActivateTOTPForm):
    """Setting up the authenticator app: the code it shows once the QR code is scanned.

    The app's secret is the one allauth's form would take, but kept in the session sealed
    (`pending_app_secret`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        # allauth's form sets the user and a secret it keeps in the session in the clear, so this
        # one sets both itself and starts from Django's form.
        self.user = kwargs.pop("user")
        DjangoForm.__init__(self, *args, **kwargs)
        self.secret = pending_app_secret(regenerate=not self.is_bound)

        _word_code(self.fields["code"], "Code")


def pending_app_secret(*, regenerate: bool) -> str:
    """The secret of the authenticator app being set up: a new one each time the setup page is
    opened, and the same one for the code posted from it. The session keeps it sealed, as the
    database keeps an app's, until the app is added and allauth's `clear_totp_secret` drops it."""
    session = context.request.session
    if not regenerate and SECRET_SESSION_KEY in session:
        return keys.unseal_two_factor_secret(session[SECRET_SESSION_KEY])

    secret = generate_totp_secret()
    session[SECRET_SESSION_KEY] = keys.seal_two_factor_secret(secret)

    return secret


class RemoveAppForm(totp_forms.DeactivateTOTPForm):
    """Removing the authenticator app, which notes whether that turns two-factor authentication
    off (`turns_off`): with no security key, logging in takes only the password after."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self.turns_off = is_last_factor(self.authenticator)


class TwoFactorAdapter(DefaultMFAAdapter):
    # A code refused, and a staff account's last authenticator app or security key kept.
    error_messages = {  # noqa: RUF012
        **DefaultMFAAdapter.error_messages,
        "incorrect_code": "Wrong code.",
        "cannot_delete_authenticator": STAFF_KEEPS_FACTOR_REFUSAL,
    }

    def encrypt(self, text: str) -> str:
        """The authenticator app's secret or the recovery codes' seed, sealed for the database."""
        return keys.seal_two_factor_secret(text)

    def decrypt(self, encrypted_text: str) -> str:
        return keys.unseal_two_factor_secret(encrypted_text)

    def can_delete_authenticator(self, authenticator: Authenticator) -> bool:
        """Every authenticator but a staff account's last authenticator app or security key.
        Setting up the first takes the password alone, so on a staff account without either a
        stolen password could set up an app or a key of its own and open the Admin section
        (`has_admin_access`). Staff replace the app instead (`ReplaceAppView`), or add a key
        before removing the app, and taking staff away first (`manage.py staff --remove`) lets
        the last one go."""
        return not (authenticator.user.is_staff and is_last_factor(authenticator))

    def generate_authenticator_name(self, user: AbstractBaseUser, type: Authenticator.Type) -> str:  # noqa: A002
        """The name a new security key is offered: the first of Security key, Security key 2 and on
        that none of the account's keys has, so no two are offered the same name."""
        taken = {key.wrap().name for key in Authenticator.objects.filter(user_id=user.pk, type=type)}
        name = "Security key"
        number = 1
        while name in taken:
            number += 1
            name = f"Security key {number}"

        return name


class ChangePasswordView(PasswordChangeView):
    """allauth's page changing the password, which says so where another change of it, from another
    session or by the same form sent twice, was saved since the old password was checked."""

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        try:
            return super().form_valid(form)
        except keys.PasswordChangedError:
            form.add_error(None, JUST_CHANGED)
            return self.form_invalid(form)


class ResetLinkView(PasswordResetView):
    """allauth's page asking for a reset link, which keeps the address for the page saying it was sent.

    Kept only once the link was asked for: allauth answers a request over its rate limit with a
    429 in place of the redirect, having sent nothing. The page is then drawn again, saying so.
    """

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        response = super().form_valid(form)
        if isinstance(response, HttpResponseRedirect):
            self.request.session[RESET_SENT_TO_KEY] = form.cleaned_data["email"]
        elif response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            feedback.refuse_here(self.request, TOO_MANY_RESETS)
            return self.render_to_response(self.get_context_data(form=form), status=HTTPStatus.TOO_MANY_REQUESTS)

        return response


class ResetLinkSentView(PasswordResetDoneView):
    """allauth's page saying a reset link was sent, naming the address it was asked for, once."""

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**super().get_context_data(**kwargs), "sent_to": self.request.session.pop(RESET_SENT_TO_KEY, "")}


class RecoveryCodesView(ViewRecoveryCodesView):
    """allauth's page of the recovery codes, which asks for them to be saved when they were just made.

    Then its messages ("Two-factor authentication is on.") wait for Settings, which Done goes
    back to: they are left out of this page's context, so nothing reads them here.
    """

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        context = super().get_context_data(**kwargs)
        # What Copy puts on the clipboard: the codes, one to a line.
        context["codes_text"] = "\n".join(context["unused_codes"])
        if self.request.session.pop(CODES_MADE_KEY, False):
            context.update({"just_made": True, "messages": ()})

        return context


def same_password_required(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
    """allauth's page taking the second factor at login, which sends a login back to its start once the
    password it was given is no longer the account's. allauth keeps a login waiting there for 15
    minutes, a password reset or change regardless, so someone with the old password could go on
    from it."""

    @functools.wraps(view)
    def checked(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseBase:
        login = unstash_login(request, peek=True)
        if login is not None and login.user is not None:
            given = request.session.get(LOGIN_DIGEST_KEY)
            if given != login.user.get_session_auth_hash():
                clear_login(request)
                return redirect("account_login")

        return view(request, *args, **kwargs)

    return checked


def _factors_given(request: HttpRequest, user: AbstractBaseUser | AnonymousUser) -> list[dict]:
    """The second factors this session gave from the account's current authenticator app, security
    keys and recovery codes, at login or since, each with when it was given (`at`). allauth records
    each as "mfa" with the authenticator's id, a key's as a code's. A code from an app, a key or a
    set of codes since removed or replaced is left out: it proves nothing about those there now."""
    current = set(Authenticator.objects.filter(user=user).values_list("pk", flat=True))

    return [
        record
        for record in get_authentication_records(request, user)  # ty: ignore[invalid-argument-type]
        if record.get("method") == "mfa" and record.get("id") in current
    ]


def gave_code_recently(request: HttpRequest) -> bool:
    """Whether this session gave a code from the current authenticator app, a touch of one of the
    current security keys, or one of the current recovery codes, within allauth's reauthentication
    timeout (five minutes): at login, on allauth's pages asking for one again, or by setting up the
    app or adding the key."""
    return _any_recent(_factors_given(request, request.user))


def confirmed_recently(request: HttpRequest) -> bool:
    """Whether this session confirmed who is there within allauth's reauthentication timeout (five
    minutes), at login or since: an account with two-factor authentication by its second factor
    (`gave_code_recently`) and never by the password, any other by the password."""
    if has_two_factor(request.user):
        return gave_code_recently(request)

    given = get_authentication_records(request, request.user)  # ty: ignore[invalid-argument-type]

    return _any_recent([record for record in given if record.get("method") == "password"])


def _any_recent(records: list[dict]) -> bool:
    """Whether any of these was given within allauth's reauthentication timeout."""
    now = time.time()

    return any(now - record["at"] < account_settings.REAUTHENTICATION_TIMEOUT for record in records)


def confirmation_required(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
    """A view that takes the password, or with two-factor authentication on the second factor, given
    in the last five minutes (`confirmed_recently`). Asked for, and the request resumed, as by
    `code_required`."""

    @functools.wraps(view)
    def checked(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseBase:
        if not confirmed_recently(request):
            raise ReauthenticationRequired

        return view(request, *args, **kwargs)

    return checked


def code_required(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
    """One of allauth's pages that set up, replace or remove the authenticator app, add, rename or
    remove a security key, or show or make the recovery codes, which for an account with the app
    or a key takes a second factor given in the last five minutes (`gave_code_recently`). allauth
    would take the password too, which would let a stolen password take the app or a key away or
    put one of its own beside or in its place.

    Asked for by raising allauth's own ReauthenticationRequired, which its middleware answers by
    sending to the page asking for the second factor, the one way the adapter offers such an
    account, and back once it is given, a POST resumed as it was sent. A code given at login
    counts, so someone who lost their phone and logged in with their last recovery code can still
    replace the app; allauth's own pages ask for one again all the same.
    """

    @functools.wraps(view)
    def checked(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponseBase:
        if has_two_factor(request.user) and not gave_code_recently(request):
            raise ReauthenticationRequired

        return view(request, *args, **kwargs)

    return checked


@method_decorator(code_required, name="dispatch")
class ReplaceAppView(ActivateTOTPView):
    """Put a new authenticator app in place of the one set up, as for a new or lost phone: a code
    from the current app, or a recovery code, then the new app's QR code and a code from it. The
    recovery codes stay as they are, and the account holder is emailed. An account without the app
    is sent to set one up.

    allauth's own page leaves an account with the app nothing but removing it, which a staff
    account cannot (`TwoFactorAdapter.can_delete_authenticator`).
    """

    extra_context = {"replacing": True}  # noqa: RUF012

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:  # noqa: ANN401
        if not Authenticator.objects.filter(user=request.user, type=Authenticator.Type.TOTP).exists():
            return redirect("mfa_activate_totp")

        # Past allauth's own, which sends an account with the app to remove it.
        return FormView.dispatch(self, request, *args, **kwargs)

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        user = self.request.user
        with transaction.atomic():
            Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).delete()
            app = TOTP.activate(user, form.secret).instance  # ty: ignore[invalid-argument-type]

        clear_totp_secret(self.request)
        authenticator_added.send(sender=Authenticator, request=self.request, user=user, authenticator=app)
        get_account_adapter(self.request).send_notification_mail("mfa/email/totp_replaced", user)  # ty: ignore[invalid-argument-type]
        feedback.toast(self.request, "Authenticator app replaced.")

        return redirect("settings")


class AddKeyView(AddWebAuthnView):
    """allauth's page adding a security key, which draws a key refused as the form it was sent
    from: allauth's own drops the form it is given, and with it what was refused.

    An account with two-factor authentication on adds a key for a second factor given in the last
    five minutes (`code_required`), one given at login included, as the app is replaced
    (`ReplaceAppView`): someone who lost their only key and logged in with their last recovery
    code adds another, and the new key then counts for the rest (`count_code_given`). allauth's
    own page would ask again for a key or a code they no longer have. Without two-factor
    authentication, allauth asks for the password again, as for setting up the app.
    """

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:  # noqa: ANN401
        if has_two_factor(request.user):
            # Past allauth's own, which asks for a second factor given on its pages.
            return FormView.dispatch(self, request, *args, **kwargs)

        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**super().get_context_data(**kwargs), **kwargs}

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        """Add the key as allauth does, said and emailed, with recovery codes if the account has
        none, without asking again (`dispatch` did)."""
        user = self.request.user
        key = WebAuthn.add(user, form.cleaned_data["name"], form.cleaned_data["credential"]).instance  # ty: ignore[invalid-argument-type]
        authenticator_added.send(sender=Authenticator, request=self.request, user=user, authenticator=key)
        adapter = get_account_adapter(self.request)
        adapter.add_message(self.request, messages.SUCCESS, "mfa/messages/webauthn_added.txt")
        adapter.send_notification_mail("mfa/email/webauthn_added", user)  # ty: ignore[invalid-argument-type]
        self.did_generate_recovery_codes = bool(auto_generate_recovery_codes(self.request))

        return HttpResponseRedirect(self.get_success_url())


class ReauthenticateWithKeyView(ReauthenticateWebAuthnView):
    """allauth's page asking for a security key in place of the password before two-factor
    authentication changes. A key refused is said on it, to be tried again: allauth's own drops
    it and sends to its login page, which for an account logged in goes on to the dashboard."""

    def form_invalid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        return FormView.form_invalid(self, form)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**super().get_context_data(**kwargs), **kwargs}


def _remove_second_factor(request: HttpRequest, authenticator: Authenticator, notice: str) -> bool:
    """Remove the authenticator app or a security key, and the recovery codes with the last of
    them, unless the adapter keeps it (`TwoFactorAdapter.can_delete_authenticator`): False then,
    removing nothing. Said and emailed by `notice`, allauth's message and email for it.

    Asked and removed in one transaction, which holds the database's write lock, so of two
    removals at once, of two keys or of a key and the app, the second sees the first's: a staff
    account keeps one.
    """
    with transaction.atomic():
        if not get_mfa_adapter().can_delete_authenticator(authenticator):
            return False

        delete_and_cleanup(request, authenticator)

    adapter = get_account_adapter(request)
    adapter.add_message(request, messages.SUCCESS, f"mfa/messages/{notice}.txt")
    adapter.send_notification_mail(f"mfa/email/{notice}", request.user)  # ty: ignore[invalid-argument-type]

    return True


class RemoveAppView(DeactivateTOTPView):
    """allauth's page removing the authenticator app, which a staff account's last app or key keeps
    (`_remove_second_factor`). Its form says so before the removal is posted."""

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        if not _remove_second_factor(self.request, self.authenticator, "totp_deactivated"):
            form.add_error(None, get_mfa_adapter().error_messages["cannot_delete_authenticator"])
            return self.form_invalid(form)

        return HttpResponseRedirect(self.get_success_url())


class RemoveKeyView(RemoveWebAuthnView):
    """allauth's page removing a security key, which a staff account's last key, without the app,
    keeps (`_remove_second_factor`). Settings asks in a dialog and posts here; the page itself
    shows only for a removal refused, or opened by its address. Removed by a POST alone: Django's
    DELETE would delete the key past the adapter and leave the recovery codes behind."""

    http_method_names = ["get", "post"]  # noqa: RUF012

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**super().get_context_data(**kwargs), "turns_off": is_last_factor(self.object)}

    def form_valid(self, form: Any) -> HttpResponse:  # noqa: ANN401
        if not _remove_second_factor(self.request, self.object, "webauthn_removed"):
            form.add_error(None, get_mfa_adapter().error_messages["cannot_delete_authenticator"])
            return self.form_invalid(form)

        return HttpResponseRedirect(self.get_success_url())


@receiver(authenticator_added)
@receiver(authenticator_reset)
def note_codes_made(request: HttpRequest, authenticator: Authenticator, **kwargs: object) -> None:  # noqa: ARG001
    """Note a new set of recovery codes, made with the authenticator app or in place of the last set."""
    if authenticator.type == Authenticator.Type.RECOVERY_CODES:
        request.session[CODES_MADE_KEY] = True


@receiver(authenticator_added)
@receiver(authenticator_reset)
def count_code_given(request: HttpRequest, user: User, authenticator: Authenticator, **kwargs: object) -> None:  # noqa: ARG001
    """Count an authenticator this session just set up or made anew as one it gave a code from
    (`gave_code_recently`), recorded as allauth's page asking for one records it. The app is set up
    with a code from it, a security key is added with a touch of it, and new recovery codes are
    made only for a fresh code, which may have been one of the set just replaced and counts no
    longer. So the codes shown next ask for no other."""
    record_authentication(request, user, "mfa", id=authenticator.pk, type=authenticator.type, reauthenticated=True)


@receiver(authenticator_added)
def date_set_up(request: HttpRequest, authenticator: Authenticator, **kwargs: object) -> None:  # noqa: ARG001
    """Date a new authenticator by the business clock (wad/fakes/clock.py), as everything else on
    Settings is. allauth stamps it with the real one, and Settings shows the day it was set up."""
    Authenticator.objects.filter(pk=authenticator.pk).update(created_at=now_in_poland())


@receiver(user_signed_up)
def forget_invite(request: HttpRequest, user: User, **kwargs: object) -> None:  # noqa: ARG001
    """Forget the invite the visitor arrived with, which the account took up as it was made
    (`SignupForm.save`)."""
    request.session.pop(SESSION_KEY, None)


class InFlightError(Exception):
    """Raised for an account holding a document KSeF or one of the Ministry's gateways has, with its outcome not
    yet known.

    Its message names the document and where it is, to follow "Not deleted: ": "invoice 202611-1
    is still being sent to KSeF".
    """


@transaction.atomic
def delete_account(user: User) -> None:
    """Delete the account and every row it owns, its sessions included.

    Refused, with InFlightError, while an invoice or a document filed with the Ministry (a JPK_EWP,
    a JPK_V7M, a PIT-28 or a VAT-UE) is in flight. Sending one records that it is before going out
    and what became of it afterwards, so deleting it in between would leave a document with legal effect
    that nothing here records, and that its owner has no copy of. Checked in this transaction,
    which holds the database's write lock, so no send can start between the check and the
    deletion. On the demo, where nothing sent has legal effect, a document keeps the account only
    while its send may still be running (`sending.SEND_LAPSES`, `submission.CLAIM_LAPSES`): an
    invoice in KSeF's test environment can stay in flight for good once the Ministry clears that
    environment, and a document whose send stopped part way stays with the fake gateway. Off the
    demo, an e-Deklaracje return whose send may have reached the Ministry
    (`EdeklaracjeDocument.may_have_arrived`) keeps the account too, as it keeps its seller: its
    bytes may be the return filed for the period.

    Most of it goes with the user, by cascade: sellers and everything recorded against them,
    buyers, the data key, the API tokens and the calendar token, the invites it used and allauth's
    addresses. What does not are the records kept from deletion on purpose, behind seven
    `PROTECT` foreign keys: an invoice protects its owner, its contract, its seller, its buyer
    and the invoice it corrects, and a contract protects its seller and its buyer. Those go
    first, each before what it protects: invoices no correction points at, round after round
    until none are left, then contracts.

    A session names its user only inside its encoded data, so every session is read for it.

    With the fakes on, what they hold for the account goes too. They keep a database of their own,
    outside this transaction, so they are cleared last, both in one transaction of theirs: a failure
    before leaves them as they were, and a failure clearing them leaves them as they were and rolls
    the rest back.

    The add-ons do their part just before the user goes (`addons.Addon.account_deleting`).
    """
    invoices = Invoice.objects.filter(user=user, state=Invoice.State.SENDING)
    if settings.DEMO:
        # In UTC: taken off Polish wall time, a lapse is an hour off across a change of the clocks.
        invoices = invoices.filter(sent_at__gt=filing_submission.before_now(ksef_sending.SEND_LAPSES))

    sending = invoices.first()
    if sending is not None:
        message = f"invoice {sending.number} is still being sent to KSeF"
        raise InFlightError(message)

    for model in filing_submission.DOCUMENTS:
        documents = model.objects.filter(seller__user=user, state=model.State.SENDING)
        if settings.DEMO:
            documents = documents.filter(sent_at__gt=filing_submission.before_now(filing_submission.CLAIM_LAPSES))
        document = documents.first()
        if document is not None:
            message = f"the Ministry is still processing {document.title}"
            raise InFlightError(message)

    if not settings.DEMO:
        for model in filing_submission.EDEKLARACJE_DOCUMENTS:
            unsettled = (
                model.objects.filter(seller__user=user, may_have_arrived=True).exclude(state=model.State.FILED).first()
            )
            if unsettled is not None:
                message = f"{unsettled.title} may have reached the Ministry"
                raise InFlightError(message)

    while (uncorrected := Invoice.objects.filter(user=user, corrections__isnull=True)).exists():
        uncorrected.delete()

    Contract.objects.filter(user=user).delete()

    for addon in addons.installed():
        addon.account_deleting(user)

    pk = user.pk
    for session in Session.objects.iterator():
        if session.get_decoded().get(USER_SESSION_KEY) == str(pk):
            session.delete()

    user.delete()

    if settings.FAKE_SUBMISSIONS:
        delete_fakes(pk)


def delete_fakes(owner: int) -> None:
    """Delete what every fake holds for the account `owner`, in one transaction of the fakes'
    database: a failure leaves them all as they were."""
    schemas = (*fake_ksef.SCHEMA, *fake_gateway.SCHEMA, *fake_edeklaracje.SCHEMA, *fake_elsewhere.SCHEMA)
    with fake_store.transaction(settings.FAKES_DB_PATH, schemas) as connection:
        fake_ksef.delete_account(connection, owner)
        fake_gateway.delete_account(connection, owner)
        fake_edeklaracje.delete_account(connection, owner)
        fake_elsewhere.delete_account(connection, owner)


def _second_factors(user: AbstractBaseUser | AnonymousUser) -> QuerySet[Authenticator]:
    """The account's authenticator app and security keys: each a second factor of its own. The
    recovery codes stand in for them, and go with the last."""
    return Authenticator.objects.filter(user_id=user.pk, type__in=SECOND_FACTOR_TYPES)


def has_two_factor(user: AbstractBaseUser | AnonymousUser) -> bool:
    """Whether the account has an authenticator app or a security key, so every login asks for one."""
    return _second_factors(user).exists()


def second_factor_page(user: AbstractBaseUser | AnonymousUser) -> str:
    """The page an account with two-factor authentication gives it again on: the one asking for a
    code, or for an account with security keys and no app the one asking for a key
    (`AccountAdapter.get_reauthentication_methods`)."""
    return get_account_adapter().get_reauthentication_methods(user)[0]["url"]


def is_last_factor(authenticator: Authenticator) -> bool:
    """Whether this is the account's only authenticator app or security key, so removing it turns
    two-factor authentication off and takes the recovery codes with it."""
    return not _second_factors(authenticator.user).exclude(pk=authenticator.pk).exists()


def _two_factor_waived() -> bool:
    """Whether this instance asks staff for no second factor before the Admin section: a local
    one, which answers on this machine only. The demo is a deployment, and asks for it even run
    locally."""
    return settings.LOCAL and not settings.DEMO


def ready_for_admin(user: User) -> bool:
    """Whether the account has what the Admin section asks of staff besides a second factor in the
    session: an authenticator app or a security key, or nothing on a local instance
    (`has_admin_access`). Only such an account is made staff (`manage.py staff`), and staff
    without it find Admin greyed."""
    return _two_factor_waived() or has_two_factor(user)


def has_admin_access(request: HttpRequest) -> bool:
    """Whether this session may use the Admin section: staff, with an authenticator app or a
    security key, and a code from the app, a touch of a key or a recovery code given in this
    session.

    Staff can delete any account from it, so a stolen password alone must not be enough. A session
    logged in with the password before the app or a key was set up was never asked for one, so it
    has to give one (allauth's `mfa_reauthenticate`) before it is let in. A recovery code counts as
    the app's code does: the codes are shown only for a second factor given again
    (`code_required`), never for the password. Only the account's current app, keys and codes
    count (`_factors_given`), so replacing a lost phone's app, removing a key, or making new codes,
    takes the access from a session that gave the old ones.

    On a local instance staff alone (`_two_factor_waived`).
    """
    user = request.user
    if not user.is_staff:  # ty: ignore[missing-union-attribute]
        return False

    if _two_factor_waived():
        return True

    return has_two_factor(user) and bool(_factors_given(request, user))
